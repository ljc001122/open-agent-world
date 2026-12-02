"""Versioned model connections, sharing the application's encrypted secret storage."""
from __future__ import annotations

import json
import os
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.errors import ResourceValidationError, RevisionConflictError
from backend.agents.models import RuntimeModelConnection
from backend.security.llm_settings import LlmSettingsStore

MODEL_REF_PREFIX = "oaw:model:"
_KEY = "model_connections"
DEFAULT_CONTEXT_WINDOW = 128_000
DEFAULT_MAX_OUTPUT_TOKENS = 8192
DEFAULT_MODEL_BASE_URLS = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com",
                          "gemini": "https://generativelanguage.googleapis.com/v1beta"}


class ModelEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    name: str = Field(min_length=1, max_length=120)
    model_id: str = Field(min_length=1, max_length=200)
    enabled: bool = True
    context_window: int = Field(default=DEFAULT_CONTEXT_WINDOW, strict=True, ge=1024, le=2_147_483_647)
    max_output_tokens: int = Field(default=DEFAULT_MAX_OUTPUT_TOKENS, strict=True, ge=1, le=2_147_483_646)

    use_provider_context_window: bool = False
    use_provider_max_output: bool = False

    # Providers and OpenAI-compatible proxies cannot be identified reliably
    # from a model name. This explicit declaration keeps image tools opt-in.
    supports_images: bool = False

    @model_validator(mode="after")
    def validate_limits(self):
        if not (self.use_provider_context_window or self.use_provider_max_output) and self.max_output_tokens >= self.context_window:
            raise ValueError("Maximum output tokens must be smaller than the context window.")
        return self


class ModelConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    name: str = Field(min_length=1, max_length=120)
    adapter: Literal["openai", "anthropic", "gemini", "typesafe", "legacy"] = "openai"
    base_url: str = Field(default="", max_length=2000)
    enabled: bool = True
    api_key_configured: bool = False
    auth_mode: Literal["api_key", "none", "environment"] = "api_key"
    environment_variable: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
    models: list[ModelEntry] = Field(default_factory=list, max_length=100)

    @field_validator("base_url")
    @classmethod
    def validate_url(cls, value):
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError("Use an HTTP(S) base URL without credentials, query or fragment")
        return value.rstrip("/")


class ConnectionEdit(ModelConnection):
    api_key: str | None = Field(default=None, max_length=16000, repr=False)
    clear_api_key: bool = False


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(default=0, ge=0)
    connections: list[ModelConnection] = Field(default_factory=list, max_length=100)
    default_model: str | None = None


class CatalogEdit(ModelCatalog):
    connections: list[ConnectionEdit] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_references(self):
        connections = [c.id for c in self.connections]
        models = [m.id for c in self.connections for m in c.models]
        if len(set(connections)) != len(connections) or len(set(models)) != len(models):
            raise ValueError("Connection and model IDs must be unique")
        available = {MODEL_REF_PREFIX + m.id for c in self.connections if c.enabled for m in c.models if m.enabled}
        if self.default_model is not None and self.default_model not in available:
            raise ValueError("Choose an enabled model as the default")
        for connection in self.connections:
            if connection.api_key and not connection.clear_api_key:
                # Entering a key is sufficient; callers need not also change
                # an old environment/no-key selection to activate that key.
                connection.auth_mode = "api_key"
            if connection.id == "legacy" and connection.adapter != "legacy":
                raise ValueError("The previous connection must retain automatic routing. Add a new connection for a different API format.")
            if connection.auth_mode == "none" and not connection.base_url:
                raise ValueError("A service without authentication needs an explicit base URL")
            if connection.api_key and connection.clear_api_key:
                raise ValueError("Choose either replacing or removing the API key")
        return self


class ModelConnectionStore:
    def __init__(self, secrets: LlmSettingsStore):
        self.secrets = secrets
        self.database = secrets.database

    @property
    def source(self):
        return getattr(self.secrets, "model_source", None)

    def _fernet(self, *, create: bool):
        if self.source is not None:
            if create:
                raise ResourceValidationError("Shared models are managed by your administrator.")
            return self.source.cipher
        return self.secrets._fernet(create=create)

    def _read(self, db):
        if self.source is not None:
            return self.source.read()
        row = db.execute("SELECT value_json FROM application_settings WHERE key = ?", (_KEY,)).fetchone()
        if row:
            return json.loads(row["value_json"])
        # Import only the old connection here. Model names live in the old browser
        # and are imported explicitly by the settings editor on first save.
        legacy = self.secrets.read()
        connections = []
        if legacy.base_url or legacy.api_key:
            connections = [dict(id="legacy", name="Default connection", adapter="legacy", auth_mode="api_key",
                                base_url=legacy.base_url, enabled=True, models=[],
                                api_key_encrypted=self.secrets._fernet(create=True).encrypt(legacy.api_key.encode()).decode() if legacy.api_key else None)]
        return dict(revision=0, connections=connections, default_model=None)

    @staticmethod
    def _public(raw):
        return ModelCatalog(revision=raw["revision"], default_model=raw["default_model"], connections=[
            ModelConnection(**{k: v for k, v in c.items() if k != "api_key_encrypted"},
                            api_key_configured=bool(c.get("api_key_encrypted"))) for c in raw["connections"]
        ])

    def read(self):
        with self.database.locked() as db:
            return self._public(self._read(db))

    def discovery_key(self, edit: ConnectionEdit) -> str | None:
        """Resolve a draft's credentials without saving it or retargeting a saved secret."""
        if self.source is not None:
            raise ResourceValidationError("Shared models are managed by your administrator.")
        if edit.api_key and not edit.clear_api_key:
            return edit.api_key
        if edit.auth_mode == "none":
            return None
        if edit.auth_mode == "environment":
            key = os.environ.get(edit.environment_variable or _provider_environment_variable(edit.adapter))
            if not key:
                raise ResourceValidationError("Backend credentials are unavailable. Enter an API key or configure the server environment.")
            return key
        with self.database.locked() as db:
            previous = next((c for c in self._read(db)["connections"] if c["id"] == edit.id), None)
        if previous and not edit.clear_api_key and previous.get("api_key_encrypted"):
            if (previous["adapter"], previous["base_url"]) != (edit.adapter, edit.base_url):
                raise ResourceValidationError("Enter the API key again to check a changed service address or API format.")
            return self._fernet(create=False).decrypt(previous["api_key_encrypted"].encode()).decode()
        raise ResourceValidationError("Enter an API key to connect to this service.")

    def context_limits(self, reference: str) -> tuple[int | None, int | None] | None:
        """Per-connection overrides; None in a pair delegates that limit.

        Raw legacy runtime model strings have no catalog entry. Do not match
        them by model ID: two connections can host the same ID at different limits.
        """
        if reference != "oaw:default" and not reference.startswith(MODEL_REF_PREFIX):
            return None
        catalog = self.read()
        if reference == "oaw:default":
            reference = catalog.default_model
        for connection in catalog.connections:
            for model in connection.models:
                if MODEL_REF_PREFIX + model.id == reference:
                    if not connection.enabled or not model.enabled:
                        raise ResourceValidationError("Selected model or connection is disabled. Choose another model in Settings.")
                    return (None if model.use_provider_context_window else model.context_window,
                            None if model.use_provider_max_output else model.max_output_tokens)
        raise ResourceValidationError("Selected model connection is missing on this backend. Choose a model in Settings.")

    def save(self, edit: CatalogEdit):
        if self.source is not None:
            raise ResourceValidationError("Shared models are managed by your administrator.")
        with self.database.transaction(immediate=True) as db:
            old = self._read(db)
            if old["revision"] != edit.revision:
                raise RevisionConflictError("Model settings changed in another window. Reload before saving.")
            previous = {c["id"]: c for c in old["connections"]}
            incoming = {c.id: c for c in edit.connections}
            for cid, connection in previous.items():
                if cid not in incoming or not {m["id"] for m in connection["models"]}.issubset({m.id for m in incoming[cid].models}):
                    raise ResourceValidationError("Disable saved connections and models instead of removing them; existing references must be preserved.")
            connections = []
            for item in edit.connections:
                encrypted = previous.get(item.id, {}).get("api_key_encrypted")
                if item.clear_api_key:
                    encrypted = None
                elif item.api_key:
                    encrypted = self.secrets._fernet(create=True).encrypt(item.api_key.encode()).decode()
                connection = item.model_dump(exclude={"api_key", "clear_api_key", "api_key_configured"})
                connection["api_key_encrypted"] = encrypted
                connections.append(connection)
            raw = dict(revision=old["revision"] + 1, connections=connections, default_model=edit.default_model)
            db.execute("INSERT INTO application_settings (key, value_json) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                       (_KEY, json.dumps(raw)))
            # Keep legacy readers consistent, including key removal. There is no
            # second independently editable copy once the catalog is saved.
            for connection in connections:
                if connection["id"] == "legacy":
                    db.execute("INSERT INTO application_settings (key, value_json) VALUES ('llm_connection', ?) ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json",
                               (json.dumps({"base_url": connection["base_url"], "api_key_encrypted": connection["api_key_encrypted"]}),))
            return self._public(raw)

    def legacy_options(self):
        with self.database.locked() as db:
            raw = self._read(db)
        if not raw["revision"]:
            return None
        for connection in raw["connections"]:
            if connection["id"] == "legacy":
                if not connection["enabled"]:
                    raise ResourceValidationError("The legacy model connection is disabled. Choose a configured model.")
                options = {}
                if connection["base_url"]:
                    options["api_base"] = connection["base_url"]
                encrypted = connection.get("api_key_encrypted")
                if encrypted and connection.get("auth_mode") == "api_key":
                    options["api_key"] = self._fernet(create=False).decrypt(encrypted.encode()).decode()
                if connection.get("auth_mode") == "environment" and connection.get("environment_variable"):
                    variable = connection["environment_variable"]
                    key = os.environ.get(variable)
                    if not key:
                        raise ResourceValidationError(f"Backend environment variable {variable!r} is not set for this connection.")
                    options["api_key"] = key
                if connection.get("auth_mode") == "api_key" and not encrypted:
                    raise ResourceValidationError("This connection needs an API key. Add one in Settings.")
                if connection.get("auth_mode") == "none":
                    options["api_key"] = "oaw-no-auth"
                return options
        return None

    def resolve(self, reference: str):
        with self.database.locked() as db:
            raw = self._read(db)
        for connection in raw["connections"]:
            for model in connection["models"]:
                if MODEL_REF_PREFIX + model["id"] != reference:
                    continue
                if not connection["enabled"] or not model["enabled"]:
                    raise ResourceValidationError("Selected model or connection is disabled. Choose another model in Settings.")
                auth_mode = connection.get("auth_mode", "api_key")
                encrypted = connection.get("api_key_encrypted")
                key = self._fernet(create=False).decrypt(encrypted.encode()).decode() if encrypted and auth_mode == "api_key" else None
                if auth_mode == "api_key" and not key:
                    raise ResourceValidationError("This connection needs an API key. Add one in Settings.")
                if auth_mode == "environment":
                    variable = connection.get("environment_variable") or _provider_environment_variable(connection["adapter"])
                    key = os.environ.get(variable)
                    if not key:
                        raise ResourceValidationError(f"Backend environment variable {variable!r} is not set for this connection.")
                if auth_mode == "none":
                    key = "oaw-no-auth"
                return connection["adapter"], model["model_id"], connection["base_url"], key
        raise ResourceValidationError("Selected model connection is missing on this backend. Choose a model in Settings.")

    def resolve_runtime(self, model_reference: str) -> RuntimeModelConnection:
        """Resolve an OAW model reference for a trusted runtime provider."""
        reference = model_reference
        if reference == "oaw:default":
            reference = self.read().default_model or ""
            if not reference:
                raise ResourceValidationError("Choose a default model and configure its connection in Settings / Models.")
        adapter, model_id, base_url, api_key = self.resolve(reference)
        with self.database.locked() as db:
            raw = self._read(db)
        supports_images = any(
            MODEL_REF_PREFIX + model["id"] == reference and bool(model.get("supports_images", False))
            for connection in raw["connections"]
            for model in connection["models"]
        )
        window, output = self.context_limits(reference) or (None, None)
        return RuntimeModelConnection(adapter, model_id, base_url, api_key, supports_images=supports_images,
                                      context_window=window, max_output_tokens=output,
                                      use_provider_context_window=window is None, use_provider_max_output=output is None)


def _provider_environment_variable(adapter: str) -> str:
    return {
        "openai": "OPENAI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "gemini": "GEMINI_API_KEY",
        "typesafe": "TYPESAFE_API_KEY",
    }.get(adapter, "OPENAI_API_KEY")

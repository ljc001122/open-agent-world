from concurrent.futures import ThreadPoolExecutor
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from backend.agents import GoogleAdkAgentRuntime
from backend.errors import ResourceValidationError
from backend.persistence.database import Database
from backend.security.llm_settings import LlmSettingsStore, SecretStorageError
from backend.security.model_connections import CatalogEdit, ConnectionEdit, ModelConnectionStore


def connection(cid="work", **changes):
    return dict(id=cid, name=cid, adapter="openai", base_url=f"https://{cid}.example/v1",
                api_key=f"secret-{cid}", models=[dict(id=cid, name="Assistant", model_id="same-model")], **changes)


def test_catalog_api_encrypts_keeps_and_clears_keys(client):
    initial = client.get("/api/settings/models").json()
    assert initial == dict(revision=0, connections=[], default_model=None)
    payload = {**initial, "connections": [connection(), connection("personal")], "default_model": "oaw:model:work"}
    response = client.put("/api/settings/models", json=payload)
    assert response.status_code == 200, response.text
    assert "secret-" not in response.text
    public = response.json()
    assert all(c["api_key_configured"] for c in public["connections"])
    kept = client.put("/api/settings/models", json=public).json()
    assert all(c["api_key_configured"] for c in kept["connections"])
    kept["connections"][0]["clear_api_key"] = True
    cleared = client.put("/api/settings/models", json=kept).json()
    assert not cleared["connections"][0]["api_key_configured"]
    assert cleared["connections"][1]["api_key_configured"]


@pytest.mark.parametrize("reader", ["runtime", "discovery", "legacy"])
def test_missing_credential_key_reports_recovery_without_replacing_it(tmp_path, reader):
    db = Database(tmp_path / "state.db")
    try:
        secrets = LlmSettingsStore(db, tmp_path)
        store = ModelConnectionStore(secrets)
        item = connection("legacy")
        item["adapter"] = "legacy"
        saved = store.save(CatalogEdit(connections=[item], default_model="oaw:model:legacy"))
        secrets.key_path.unlink()
        with pytest.raises(SecretStorageError, match="re-enter the API key in Settings / Models") as error:
            if reader == "runtime":
                store.resolve_runtime("oaw:default")
            elif reader == "discovery":
                store.discovery_key(ConnectionEdit(**saved.connections[0].model_dump()))
            else:
                store.legacy_options()
        assert str(tmp_path) not in str(error.value)
        assert not secrets.key_path.exists()
        assert store.read() == saved
    finally:
        db.close()


def test_reentering_model_api_key_recovers_after_key_file_loss(client):
    saved = client.put("/api/settings/models", json=dict(
        revision=0, connections=[connection()], default_model="oaw:model:work",
    )).json()
    secrets = client.app.state.services.llm_settings
    secrets.key_path.unlink()
    # Settings must remain readable so the user can explicitly replace the key.
    assert client.get("/api/settings/models").json() == saved
    saved["connections"][0]["api_key"] = "replacement-secret"
    response = client.put("/api/settings/models", json=saved)
    assert response.status_code == 200, response.text
    assert "replacement-secret" not in response.text
    assert ModelConnectionStore(secrets).resolve_runtime("oaw:default").api_key == "replacement-secret"


def test_runtime_connection_carries_the_explicit_image_capability(client):
    payload = {"revision": 0, "connections": [connection()], "default_model": "oaw:model:work"}
    payload["connections"][0]["models"][0]["supports_images"] = True
    assert client.put("/api/settings/models", json=payload).status_code == 200
    store = ModelConnectionStore(client.app.state.services.llm_settings)
    assert store.resolve_runtime("oaw:model:work").supports_images is True


def test_catalog_rejects_stale_edits_and_preserves_references(client):
    payload = dict(revision=0, connections=[connection()], default_model="oaw:model:work")
    saved = client.put("/api/settings/models", json=payload).json()
    assert client.put("/api/settings/models", json=payload).status_code == 409
    assert client.put("/api/settings/models", json={**saved, "connections": [], "default_model": None}).status_code == 422
    saved["connections"][0]["enabled"] = False
    assert client.put("/api/settings/models", json=saved).status_code == 422
    saved["default_model"] = None
    assert client.put("/api/settings/models", json=saved).status_code == 200


def test_model_limit_defaults_upgrade_old_catalog_and_edits_survive_restart(tmp_path):
    db = Database(tmp_path / "limits.db")
    # Existing persisted JSON predates the two new fields.
    old = dict(revision=1, default_model="oaw:model:work", connections=[connection(), connection("personal")])
    for item in old["connections"]:
        item.pop("api_key")
        item['auth_mode'] = 'none'
    with db.transaction() as sql:
        sql.execute("INSERT INTO application_settings VALUES (?,?)", ("model_connections", json.dumps(old)))
    store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
    assert store.context_limits("oaw:default") == (128000, 8192)
    assert store.context_limits("openai/same-model") is None
    draft = store.read().model_dump()
    draft["connections"][0]["models"][0].update(context_window=1_000_000, max_output_tokens=16384)
    draft["connections"][1]["models"][0].update(context_window=32000, max_output_tokens=2048)
    store.save(CatalogEdit.model_validate(draft))
    db.close()
    db = Database(tmp_path / "limits.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        runtime = GoogleAdkAgentRuntime(None, model_connections=store)
        assert store.context_limits("oaw:default") == (1_000_000, 16384)
        assert store.context_limits("oaw:model:personal") == (32000, 2048)
        assert runtime._context_budget("oaw:model:work", "openai/same-model").output == 16384
        assert runtime._context_budget("oaw:model:personal", "openai/same-model").limit == 32000
        from types import SimpleNamespace
        from backend.capabilities.provider import WorldAgentCapabilityProvider
        provider = WorldAgentCapabilityProvider(SimpleNamespace(llm_settings=store.secrets))
        selected = provider.resolve_model('oaw:default')
        assert (selected.context_window, selected.max_output_tokens) == (1_000_000, 16384)
        other = provider.resolve_model('oaw:model:personal')
        assert (other.context_window, other.max_output_tokens) == (32000, 2048)
    finally:
        db.close()


@pytest.mark.parametrize("limits", [
    dict(context_window=0), dict(context_window=1023), dict(context_window=128000.5),
    dict(max_output_tokens=0), dict(max_output_tokens=True), dict(max_output_tokens=None),
    dict(context_window=8192, max_output_tokens=8192), dict(max_output_tokens=128001),
])
def test_model_limits_reject_invalid_values_without_echoing_secrets(client, limits):
    item = connection()
    item["models"][0].update(limits)
    response = client.put("/api/settings/models", json=dict(revision=0, connections=[item]))
    assert response.status_code == 422
    assert "secret-work" not in response.text


def test_model_limit_api_defaults_and_updates(client):
    response = client.put("/api/settings/models", json=dict(revision=0, connections=[connection()]))
    assert response.status_code == 200
    draft = response.json()
    assert draft["connections"][0]["models"][0]["context_window"] == 128000
    assert draft["connections"][0]["models"][0]["max_output_tokens"] == 8192
    draft["connections"][0]["models"][0].update(context_window=65536, max_output_tokens=16384)
    assert client.put("/api/settings/models", json=draft).status_code == 200
    saved = client.get("/api/settings/models").json()["connections"][0]["models"][0]
    assert (saved["context_window"], saved["max_output_tokens"]) == (65536, 16384)


@pytest.mark.parametrize("use_window,use_output", [(True, False), (False, True), (True, True)])
def test_provider_default_limits_survive_save_with_manual_values_intact(client, use_window, use_output):
    item = connection()
    item["models"][0].update(context_window=4096, max_output_tokens=8192,
                            use_provider_context_window=use_window, use_provider_max_output=use_output)
    response = client.put("/api/settings/models", json=dict(revision=0, connections=[item], default_model="oaw:model:work"))
    assert response.status_code == 200, response.text
    saved = client.get("/api/settings/models").json()["connections"][0]["models"][0]
    assert (saved["context_window"], saved["max_output_tokens"]) == (4096, 8192)
    assert (saved["use_provider_context_window"], saved["use_provider_max_output"]) == (use_window, use_output)
    store = ModelConnectionStore(client.app.state.services.llm_settings)
    resolved = store.resolve_runtime("oaw:default")
    assert (resolved.context_window, resolved.max_output_tokens) == (
        None if use_window else 4096, None if use_output else 8192)
    assert (resolved.use_provider_context_window, resolved.use_provider_max_output) == (use_window, use_output)


def test_validation_never_echoes_secret_input(client):
    payload = dict(revision=0, connections=[connection()], default_model="missing")
    response = client.put("/api/settings/models", json=payload)
    assert response.status_code == 422
    assert "secret-work" not in response.text
    payload["connections"][0]["base_url"] = "https://user:secret-work@example.com"
    response = client.put("/api/settings/models", json=payload)
    assert response.status_code == 422
    assert "secret-work" not in response.text


def test_connections_survive_restart_and_are_isolated(tmp_path):
    database_path = tmp_path / "state.db"
    db = Database(database_path)
    secrets = LlmSettingsStore(db, tmp_path)
    store = ModelConnectionStore(secrets)
    store.save(CatalogEdit(connections=[connection(), connection("personal")]))
    db.close()
    assert b"secret-work" not in database_path.read_bytes()
    assert b"secret-personal" not in database_path.read_bytes()
    db = Database(database_path)
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        runtime = GoogleAdkAgentRuntime(None, model_connections=store)
        with ThreadPoolExecutor(max_workers=2) as executor:
            models = list(executor.map(runtime._adk_model, ["oaw:model:work", "oaw:model:personal"]))
        assert models[0].model == models[1].model == "openai/same-model"
        assert models[0]._additional_args == dict(api_base="https://work.example/v1", api_key="secret-work")
        assert models[1]._additional_args == dict(api_base="https://personal.example/v1", api_key="secret-personal")
        update = store.read().model_dump()
        update["connections"][0]["api_key"] = "replacement"
        store.save(CatalogEdit.model_validate(update))
        assert models[0]._additional_args["api_key"] == "secret-work"
        assert runtime._adk_model("oaw:model:work")._additional_args["api_key"] == "replacement"
        assert runtime._adk_model("oaw:model:personal")._additional_args["api_key"] == "secret-personal"
    finally:
        db.close()


def test_legacy_migration_preserves_native_routing_and_clears_old_key(tmp_path):
    db = Database(tmp_path / "state.db")
    try:
        secrets = LlmSettingsStore(db, tmp_path)
        secrets.save(base_url="https://legacy.example/v1", api_key="legacy-secret")
        store = ModelConnectionStore(secrets)
        draft = store.read().model_dump()
        assert draft["connections"][0]["api_key_configured"]
        assert draft["connections"][0]["auth_mode"] == "api_key"
        draft["connections"][0]["models"] = [dict(id="native", name="Native", model_id="gemini-3.7-flash")]
        store.save(CatalogEdit.model_validate(draft))
        runtime = GoogleAdkAgentRuntime(None, model_connections=store)
        assert runtime._adk_model("oaw:model:native") == "gemini-3.7-flash"
        assert runtime._adk_model("openai/old-model")._additional_args["api_key"] == "legacy-secret"
        draft = store.read().model_dump()
        draft["connections"][0]["clear_api_key"] = True
        store.save(CatalogEdit.model_validate(draft))
        assert secrets.read().api_key is None
        assert store.read().connections[0].auth_mode == "api_key"
        with pytest.raises(ResourceValidationError, match="needs an API key"):
            runtime._adk_model("openai/old-model")
    finally:
        db.close()


def test_legacy_connection_without_a_key_defaults_to_key_entry(tmp_path):
    db = Database(tmp_path / "state.db")
    try:
        secrets = LlmSettingsStore(db, tmp_path)
        secrets.save(base_url="https://legacy.example/v1")
        connection = ModelConnectionStore(secrets).read().connections[0]
        assert connection.auth_mode == "api_key"
        assert not connection.api_key_configured
    finally:
        db.close()


def test_missing_disabled_and_unbound_models_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "unrelated-environment-key")
    db = Database(tmp_path / "state.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        item = connection()
        item.pop("api_key")
        store.save(CatalogEdit(connections=[item]))
        with pytest.raises(ResourceValidationError, match="needs an API key"):
            store.resolve("oaw:model:work")
        with pytest.raises(ResourceValidationError, match="missing"):
            store.resolve("oaw:model:missing")
        draft = store.read().model_dump()
        draft["connections"][0]["enabled"] = False
        store.save(CatalogEdit.model_validate(draft))
        with pytest.raises(ResourceValidationError, match="disabled"):
            store.resolve("oaw:model:work")
    finally:
        db.close()


def test_environment_authentication_uses_the_connection_variable_not_a_saved_key(tmp_path, monkeypatch):
    db = Database(tmp_path / "state.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        store.save(CatalogEdit(connections=[connection()]))
        draft = store.read().model_dump()
        draft["connections"][0]["auth_mode"] = "environment"
        draft["connections"][0]["environment_variable"] = "WORK_CONNECTION_KEY"
        store.save(CatalogEdit.model_validate(draft))
        monkeypatch.setenv("WORK_CONNECTION_KEY", "server-only-secret")
        adapter, model_id, base_url, api_key = store.resolve("oaw:model:work")
        assert (adapter, model_id, base_url) == ("openai", "same-model", "https://work.example/v1")
        assert api_key == "server-only-secret"
    finally:
        db.close()


def test_typesafe_connection_uses_encrypted_key_and_provider_environment(tmp_path, monkeypatch):
    from backend.agents.typesafe import TypeSafeModel
    db = Database(tmp_path / "state.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        item = connection("jev")
        item.update(adapter="typesafe", base_url="https://api.typesafe.ai", models=[dict(id="jev", name="Jev", model_id="jev-1.13.0")])
        public = store.save(CatalogEdit(connections=[item]))
        assert "secret-jev" not in public.model_dump_json()
        assert store.resolve("oaw:model:jev") == ("typesafe", "jev-1.13.0", "https://api.typesafe.ai", "secret-jev")
        runtime = GoogleAdkAgentRuntime(None, model_connections=store)
        assert isinstance(runtime._adk_model("oaw:model:jev"), TypeSafeModel)
        edit = public.model_dump()
        edit["connections"][0]["auth_mode"] = "environment"
        store.save(CatalogEdit.model_validate(edit))
        monkeypatch.setenv("TYPESAFE_API_KEY", "typesafe-environment-secret")
        monkeypatch.setenv("OPENAI_API_KEY", "wrong-provider-key")
        assert store.resolve("oaw:model:jev")[3] == "typesafe-environment-secret"
        monkeypatch.delenv("TYPESAFE_API_KEY")
        with pytest.raises(ResourceValidationError, match="TYPESAFE_API_KEY"):
            store.resolve("oaw:model:jev")
    finally:
        db.close()


@pytest.mark.parametrize("auth_mode", ["none", "environment"])
@pytest.mark.parametrize("legacy", [False, True])
def test_entered_key_activates_without_a_separate_mode_change(tmp_path, auth_mode, legacy):
    db = Database(tmp_path / "state.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        item = connection("legacy" if legacy else "work", auth_mode=auth_mode)
        item.pop("api_key")
        if legacy:
            item["adapter"] = "legacy"
        store.save(CatalogEdit(connections=[item]))
        edit = store.read().model_dump()
        edit["connections"][0]["api_key"] = "entered-directly"
        saved = store.save(CatalogEdit.model_validate(edit))
        assert saved.connections[0].auth_mode == "api_key"
        assert store.resolve("oaw:model:" + item["id"])[3] == "entered-directly"
        assert "entered-directly" not in saved.model_dump_json()
        if legacy:
            assert store.legacy_options()["api_key"] == "entered-directly"
    finally:
        db.close()


@pytest.mark.asyncio
async def test_adk_sends_each_connection_key_to_its_own_endpoint(tmp_path):
    from google.adk.models.llm_request import LlmRequest
    from google.genai import types
    captured = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            captured.append((self.path, self.headers.get("Authorization"), body["model"]))
            response = json.dumps(dict(id="test", object="chat.completion", created=1, model="gpt-4o-mini",
                                       choices=[dict(index=0, message=dict(role="assistant", content="ok"), finish_reason="stop")],
                                       usage=dict(prompt_tokens=1, completion_tokens=1, total_tokens=2))).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    db = Database(tmp_path / "state.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        connections = [connection(), connection("personal")]
        for item in connections:
            item["base_url"] = f"http://127.0.0.1:{server.server_port}/{item['id']}/v1"
            item["models"][0]["model_id"] = "gpt-4o-mini"
        store.save(CatalogEdit(connections=connections))
        runtime = GoogleAdkAgentRuntime(None, model_connections=store)

        async def call(cid):
            model = runtime._adk_model("oaw:model:" + cid)
            request = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text="hello")])])
            return [response async for response in model.generate_content_async(request, stream=False)]

        responses = await asyncio.wait_for(asyncio.gather(call("work"), call("personal")), timeout=20)
        assert all(result[0].content.parts[0].text == "ok" for result in responses)
        assert sorted(captured) == [("/personal/v1/chat/completions", "Bearer secret-personal", "gpt-4o-mini"),
                                    ("/work/v1/chat/completions", "Bearer secret-work", "gpt-4o-mini")]
    finally:
        db.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_agent_defaults_follow_saved_model(client):
    from backend.world.models import AgentConfig as WorldAgentConfig
    from backend.agents.models import AgentConfig
    from backend.agents.models import AgentStateError
    assert WorldAgentConfig().model == AgentConfig(agent_id="test", name="Test").model == "oaw:default"
    store = ModelConnectionStore(client.app.state.services.llm_settings)
    runtime = GoogleAdkAgentRuntime(capability_provider=None, model_connections=store)
    with pytest.raises(AgentStateError, match="default model"):
        runtime._adk_model("oaw:default")
    store.save(CatalogEdit(revision=0, connections=[connection()], default_model="oaw:model:work"))
    assert runtime._adk_model("oaw:default").model == "openai/same-model"


def test_resource_handlers_resolve_models_only_for_the_node_that_still_owns_the_call(tmp_path):
    """``resource_model_resolver`` is the plugin-facing twin of the secret resolver:
    it hands a trusted handler the connection for a model reference (``oaw:default``
    included) and refuses once the node it was created for has been replaced."""
    from types import SimpleNamespace

    from backend.security.resource_credentials import resource_model_resolver

    db = Database(tmp_path / "models.db")
    try:
        store = ModelConnectionStore(LlmSettingsStore(db, tmp_path))
        store.save(CatalogEdit.model_validate(dict(revision=0, connections=[connection()], default_model=None)))
        cards = {"node-1": SimpleNamespace(id="node-1", created_at="2026-01-01T00:00:00Z")}
        services = SimpleNamespace(llm_settings=store.secrets,
                                   world=SimpleNamespace(get_card=lambda node_id: cards[node_id]))
        resolve = resource_model_resolver(services, cards["node-1"])

        explicit = resolve("oaw:model:work")
        assert (explicit.adapter, explicit.model_id, explicit.base_url, explicit.api_key) == \
            ("openai", "same-model", "https://work.example/v1", "secret-work")
        # No default model chosen yet: the host's own validation error comes through.
        with pytest.raises(ResourceValidationError):
            resolve("oaw:default")
        draft = store.read().model_dump()
        draft["default_model"] = "oaw:model:work"
        store.save(CatalogEdit.model_validate(draft))
        assert resolve("").model_id == "same-model"  # blank means the default

        # A replacement node must not inherit the connection through an older resolver.
        cards["node-1"] = SimpleNamespace(id="node-1", created_at="2026-02-01T00:00:00Z")
        with pytest.raises(ValueError):
            resolve("oaw:model:work")
    finally:
        db.close()

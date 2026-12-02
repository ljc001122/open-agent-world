"""Shared ADK execution for an ordinary Agent or a Pack-supplied role graph."""
from __future__ import annotations

import asyncio
import importlib.metadata
from collections.abc import Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass
from typing import Any

from .context import ContextBudget
from .model_observation import ModelTrace, model_stream_disconnected, multiplex_adk_events
from .models import AgentDependencyError, AgentEvent, AgentEventType, AgentRuntimeError


@dataclass(frozen=True, slots=True)
class AdkBindings:
    Agent: Any
    App: Any
    Runner: Any
    InMemorySessionService: Any
    types: Any


def load_adk_bindings() -> AdkBindings:
    try:
        version = importlib.metadata.version("google-adk")
        major, minor, *_ = (int(part) for part in version.split(".")[:2])
        if major != 2 or minor < 8:
            raise AgentDependencyError(
                f"Google ADK >=2.8,<3 is required; installed version is {version}"
            )
        from google.adk.agents import Agent
        from google.adk.apps import App
        from google.adk.runners import Runner
        from google.adk.sessions import InMemorySessionService
        from google.genai import types
    except (ImportError, importlib.metadata.PackageNotFoundError) as exc:
        raise AgentDependencyError(
            "Google ADK runtime selected but google-adk>=2.8,<3 is not installed"
        ) from exc
    return AdkBindings(Agent, App, Runner, InMemorySessionService, types)


def adk_connection_model(connection, *, bindings=None, allow_typesafe=False):
    if connection.adapter == "typesafe":
        if not allow_typesafe:
            raise AgentRuntimeError("This Agent requires a model connection that supports ADK tool calls; TypeSafe uses a separate runtime adapter.")
        from .typesafe import TypeSafeModel
        return TypeSafeModel(model=connection.model_id, base_url=connection.base_url, api_key=connection.api_key or "")
    from google.adk.models import LLMRegistry
    from google.adk.models.lite_llm import LiteLlm
    from .resilient_litellm import ResilientLiteLlm

    registry = getattr(bindings, "LLMRegistry", LLMRegistry)
    lite = getattr(bindings, "LiteLlm", LiteLlm)
    factory = getattr(bindings, "ResilientLiteLlm", getattr(bindings, "LiteLlm", ResilientLiteLlm))
    model_id = connection.model_id
    if connection.adapter == "legacy":
        if not isinstance(registry.new_llm(model_id), lite):
            return model_id
    elif not model_id.startswith(connection.adapter + "/"):
        model_id = connection.adapter + "/" + model_id
    options = {key: value for key, value in {"api_base": connection.base_url, "api_key": connection.api_key}.items() if value}
    return factory(model_id, **options)


def adk_context_budget(resolver, reference, model):
    reader = getattr(resolver, "context_limits", None)
    limits = reader(reference) if callable(reader) else None
    return ContextBudget.for_catalog(*limits) if limits is not None else ContextBudget.for_model(model)


def apply_adk_output_limit(request, *ceilings, default=None):
    """An explicit per-request cap survives; domain roles may lower it."""
    config = getattr(request, "config", None)
    if config is None:
        return
    explicit = getattr(config, "max_output_tokens", None)
    limits = [value for value in (explicit, *ceilings) if value is not None]
    config.max_output_tokens = min(limits) if limits else default


@asynccontextmanager
async def adk_context_lock(store, agent_id, context_id):
    if store is None:
        yield
    else:
        async with store.lock(agent_id, context_id or ""):
            yield


class AdkSessions:
    """Own in-memory SDK sessions; OAW still owns durable Conversation history."""

    def __init__(self, app_name, user_id, session_id, *, lock=None):
        self.app_name, self.user_id, self.session_id = app_name, user_id, session_id
        self.ids = {}
        self.lock = asyncio.Lock() if lock is None else lock

    def address(self, agent_id, session_id):
        return dict(app_name=self.app_name, user_id=self.user_id(agent_id), session_id=session_id)

    async def create(self, service, agent_id, scope):
        session = await service.create_session(**self.address(agent_id, self.session_id(agent_id, scope)))
        self.ids[(agent_id, scope)] = session.id
        return session.id

    async def delete_agent(self, service, agent_id):
        async with self.lock:
            for key in list(self.ids):
                if key[0] == agent_id:
                    await service.delete_session(**self.address(agent_id, self.ids[key]))
                    self.ids.pop(key)

    async def get(self, service, agent_id, scope):
        async with self.lock:
            key = (agent_id, scope)
            if key not in self.ids:
                await self.create(service, agent_id, scope)
            return self.ids[key]

    async def delete(self, service, agent_id, scope):
        async with self.lock:
            key = (agent_id, scope)
            if key in self.ids:
                await service.delete_session(**self.address(agent_id, self.ids[key]))
                self.ids.pop(key)

    async def restart(self, service, agent_id, session_id):
        address = self.address(agent_id, session_id)
        previous = await service.get_session(**address)
        await service.delete_session(**address)
        await service.create_session(**address, state=getattr(previous, "state", {}))


class AdkRunCapabilities:
    """Track calls crossing the host capability boundary for safe recovery."""

    def __init__(self, provider, database, run_id, *, stopped=None):
        self.provider, self.database, self.stopped = provider, database, stopped
        from backend.runs.tool_receipts import RunToolReceipts
        self.receipt_baseline = len(RunToolReceipts(database).list_run(run_id)) if database is not None else 0
        self.invocations = 0

    async def list_tools(self, agent_id):
        return await self.provider.list_tools(agent_id)

    async def invoke_tool(self, agent_id, capability_id, arguments):
        if self.stopped is not None and self.stopped.is_set():
            raise asyncio.CancelledError()
        self.invocations += 1
        return await self.provider.invoke_tool(agent_id, capability_id, arguments)


class AdkRunStream:
    """Project one SDK stream into native Run events, including tool identity."""

    def __init__(self, trace: ModelTrace, agent_id, run_id, *, managed=None, root_author=None,
                 role_notice=None, stopped=None, summarize=None, message_ids=False):
        self.trace, self.agent_id, self.run_id = trace, agent_id, run_id
        self.managed, self.root_author = managed or {}, root_author
        self.role_notice, self.stopped = role_notice, stopped
        self.summarize = summarize or _json_safe
        self.message_ids = message_ids
        self.pending = {}
        self.final_seen = False
        self.final_text = ""
        self.last_author = ""
        self.completed_tools = 0

    def event(self, kind, payload):
        return AgentEvent(self.agent_id, self.run_id, kind, payload)

    @property
    def unreturned(self):
        result = {}
        for (_, name), ids in self.pending.items():
            if ids:
                result.setdefault(name, []).extend(ids)
        return result

    def _tool_id(self, role, name, call_id):
        exact = self.pending.get((role, name), [])
        if call_id:
            candidates = [exact] if call_id in exact else [ids for (owner, tool), ids in self.pending.items()
                                                            if tool == name and call_id in ids]
            if len(candidates) == 1:
                candidates[0].remove(call_id)
            return call_id
        # ADK may emit a result under a different author. Only a unique
        # pending call can be identified without an explicit response ID.
        candidates = [(ids, candidate) for (_, tool), ids in self.pending.items() if tool == name
                      for candidate in ids]
        if len(candidates) == 1:
            ids, candidate = candidates[0]
            ids.remove(candidate)
            return candidate
        return None

    async def run(self, bindings, root, sessions, address, message):
        from google.adk.agents.run_config import RunConfig, StreamingMode

        address = dict(address)
        app = bindings.App(name=address.pop("app_name"), root_agent=root)
        async with bindings.Runner(app=app, session_service=sessions) as runner:
            stream = runner.run_async(**address, new_message=message,
                                      run_config=RunConfig(streaming_mode=StreamingMode.SSE))
            async with aclosing(multiplex_adk_events(stream, self.trace.queue, self.trace, self.stopped)) as events:
                async for kind, item in events:
                    if self.stopped is not None and self.stopped.is_set():
                        raise AgentRuntimeError("Agent Run was stopped")
                    if kind == "progress":
                        yield self.event(AgentEventType.PROGRESS, item)
                        continue
                    author = getattr(item, "author", "")
                    role = author if self.root_author is not None else self.trace.primary_role
                    content = getattr(item, "content", None)
                    if getattr(item, "partial", False):
                        self.trace.note_activity(role, content)
                        self.trace.observe_partial(role, content)
                        continue
                    final = bool(item.is_final_response())
                    is_root = self.root_author is None or author == self.root_author
                    if final and is_root:
                        self.final_seen = True
                    if self.role_notice and role in self.role_notice and role != self.last_author:
                        self.last_author = role
                        yield self.event(AgentEventType.PROGRESS, {"kind": "status", "role": role, "text": self.role_notice[role]})
                    # Repair IDs before the working checkpoint sees the event.
                    translated = []
                    for index, part in enumerate(getattr(content, "parts", None) or ()):
                        call = getattr(part, "function_call", None)
                        if call is not None:
                            call_id = getattr(call, "id", None)
                            if isinstance(call_id, str) and call_id:
                                self.pending.setdefault((role, call.name), []).append(call_id)
                            args = getattr(call, "args", {})
                            archive_id = self.trace.archive_tool_start(role, call_id, call.name, args)
                            translated.append(self._tool_event(AgentEventType.TOOL_STARTED, role, call.name, call_id,
                                                               archive_id, arguments=self.summarize(args)))
                        response = getattr(part, "function_response", None)
                        if response is not None:
                            self.completed_tools += 1
                            response_id = self._tool_id(role, response.name, getattr(response, "id", None))
                            if response_id and not getattr(response, "id", None):
                                try:
                                    response.id = response_id
                                except (AttributeError, TypeError, ValueError):
                                    pass
                            value = getattr(response, "response", {})
                            archive_id = (self.trace.archive_tool_response(role, response_id, response.name, value)
                                          if response_id else None)
                            translated.append(self._tool_event(AgentEventType.TOOL_COMPLETED, role, response.name,
                                                               response_id, archive_id, response=self.summarize(value)))
                        text = getattr(part, "text", None)
                        if is_root and text and not getattr(part, "thought", False):
                            self.final_text = text
                            payload = {"text": text, "final": final}
                            if self.message_ids and getattr(item, "id", None):
                                payload["provider_message_id"] = f"{item.id}:{index}"
                            translated.append(self.event(AgentEventType.MESSAGE, payload))
                    if role in self.managed:
                        self.managed[role].observe(item)
                    for event in translated:
                        yield event

    def _tool_event(self, kind, role, name, call_id, archive_id, **payload):
        return self.event(kind, {"role": role, "run_attempt": self.trace.run_attempt, "name": name,
                                 "call_id": call_id, **({"archive_id": archive_id} if archive_id else {}), **payload})

    async def interrupted(self, error, invocation: AdkRunCapabilities):
        waiting = self.trace.waiting()
        exhausted = getattr(error, "request_recovery_exhausted", False)
        if not waiting or waiting.get("phase") != "model" or not (exhausted or model_stream_disconnected(error)):
            return None
        role = waiting["role"]
        from backend.runs.recovery import recovery_state
        classification, receipts = await recovery_state(
            invocation.database, getattr(invocation.provider, "services", None), self.agent_id, self.run_id,
            receipt_baseline=invocation.receipt_baseline, capability_invocations=invocation.invocations)
        retry = not exhausted and classification == "read_only" and self.trace.run_attempt == 0
        events = []
        preview = self.trace.interrupted_reasoning(role)
        if preview is not None:
            events.append(self.event(AgentEventType.PROGRESS, preview))
        for (owner, name), ids in self.pending.items():
            for call_id in ids:
                events.append(self.event(AgentEventType.TOOL_COMPLETED, {
                    "name": name, "call_id": call_id, "role": owner, "success": False,
                    "response": {"error": "Interrupted before a confirmed tool result; outcome unknown"}}))
        events.append(self.event(AgentEventType.PROGRESS, {
            "kind": "model_stream_retry" if retry else "model_stream_interrupted",
            "role": role, "model_request": waiting["model_request"],
            "completed_tool_count": self.completed_tools, "recovery_classification": classification,
            "recovery_receipts": receipts,
            "text": ("Model connection interrupted; no mutating capability was dispatched. Restarting once from retained context."
                     if retry else "Model connection interrupted. Inspect completed actions before continuing."),
        }))
        return retry, exhausted, events


def _json_safe(value: Any, *, max_length: int = 8192) -> Any:
    """Keep operational event payloads serializable and reasonably bounded."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:max_length]
    if isinstance(value, Mapping):
        return {
            str(key)[:128]: _json_safe(item, max_length=max_length)
            for key, item in list(value.items())[:100]
        }
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, max_length=max_length) for item in value[:100]]
    return repr(value)[:max_length]

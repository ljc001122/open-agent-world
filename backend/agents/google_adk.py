"""Google ADK 2.x adapter behind the RuntimeProvider boundary."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Mapping
from contextlib import aclosing
from typing import Any

from ._state import AgentRecord, validate_agent_config
from .base import AgentCapabilityProvider, RuntimeProvider
from .context import ContextBudget, ContextStore
from .model_observation import ModelTrace
from .adk_runtime import (AdkBindings as _AdkBindings, load_adk_bindings as _load_adk_bindings,
                          AdkRunCapabilities, AdkRunStream, AdkSessions, adk_connection_model, adk_context_budget, adk_context_lock)
from .models import (
    AgentConfig,
    AgentEvent,
    AgentEventType,
    AgentInfo,
    AgentNotFoundError,
    AgentRuntimeError,
    AgentStateError,
    AgentStatus,
)
from .tools import build_scoped_adk_tools
from .adk_tool_errors import on_tool_error
from backend.runs.models import InvocationContext, RunStatus, RuntimeInput


class GoogleAdkAgentRuntime(RuntimeProvider):
    """Independent ADK state per Agent and optional conversation context.

    Tools are reconstructed from the graph at the beginning of every run.  Each
    generated callable also delegates back to the capability provider at call
    time, so a capability snapshot is never an authorization token.
    """

    supports_managed_execution = True

    @property
    def uses_managed_conversation(self):
        return self.context_store is not None

    def __init__(
        self,
        capability_provider: AgentCapabilityProvider,
        *,
        app_name: str = "open-agent-world",
        adk_bindings: _AdkBindings | None = None,
        model_connections: Any = None,
        context_store: ContextStore | None = None,
    ) -> None:
        self._provider = capability_provider
        self._app_name = app_name
        self._adk = adk_bindings or _load_adk_bindings()
        self._sessions = self._adk.InMemorySessionService()
        self._records: dict[str, AgentRecord] = {}
        self._records_lock = asyncio.Lock()
        self._adk_sessions = AdkSessions(app_name, self._user_id, self._session_id, lock=self._records_lock)
        self._context_sessions = self._adk_sessions.ids
        self._litellm_connection: dict[str, str] = {}
        self.model_connections = model_connections
        self.context_store = context_store
        self.reasoning_store = None

    def configure_litellm_connection(
        self, *, api_base: str | None = None, api_key: str | None = None
    ) -> None:
        """Keep ADK LiteLLM connection overrides in runtime memory only."""

        if api_base:
            self._litellm_connection["api_base"] = api_base
        else:
            self._litellm_connection.pop("api_base", None)
        if api_key:
            self._litellm_connection["api_key"] = api_key
        else:
            self._litellm_connection.pop("api_key", None)

    async def create_agent(self, config: AgentConfig) -> AgentInfo:
        validate_agent_config(config)
        async with self._records_lock:
            if config.agent_id in self._records:
                raise AgentStateError(f"agent already exists: {config.agent_id}")
            session_id = await self._adk_sessions.create(self._sessions, config.agent_id, None)
            record = AgentRecord(config=config, session_id=session_id)
            self._records[config.agent_id] = record
            return record.info()

    async def update_agent(self, config: AgentConfig) -> AgentInfo:
        validate_agent_config(config)
        record = await self._record(config.agent_id)
        async with record.lock:
            if record.status == AgentStatus.RUNNING:
                raise AgentStateError("cannot update a running agent")
            record.config = config
            record.last_error = None
            return record.info()

    async def delete_agent(self, agent_id: str) -> None:
        record = await self._record(agent_id)
        await self._adk_sessions.delete_agent(self._sessions, agent_id)
        async with self._records_lock:
            if self._records.get(agent_id) is record:
                del self._records[agent_id]

    async def delete_context(self, agent_id: str, context_id: str) -> None:
        await self._adk_sessions.delete(self._sessions, agent_id, context_id)

    async def execute(
        self,
        config: AgentConfig,
        context: InvocationContext,
        runtime_input: RuntimeInput,
    ) -> AsyncIterator[AgentEvent]:
        async with adk_context_lock(self.context_store, context.agent_id, context.context_id):
            async with aclosing(self._execute(config, context, runtime_input)) as events:
                async for event in events:
                    yield event

    async def _execute(
        self,
        config: AgentConfig,
        context: InvocationContext,
        runtime_input: RuntimeInput,
        _network_retry: int = 0,
    ) -> AsyncIterator[AgentEvent]:
        agent_id = context.agent_id
        prompt = runtime_input.prompt
        if not isinstance(prompt, str) or not prompt.strip():
            raise AgentStateError("prompt must not be empty")
        record = await self._record(agent_id)
        session_id = await self._context_session(record, context.context_id)
        if self.context_store is not None:
            # The durable OAW checkpoint owns replay. Keep ADK's transient event
            # log bounded between invocations without discarding session state.
            session_args = self._adk_sessions.address(agent_id, session_id)
            from open_agent_world.context.adk import reset_transient_session
            await reset_transient_session(self._sessions, **session_args)

        async with record.lock:
            record.config = config
            record.last_error = None
        run_id = context.run_id
        run_secret = None
        managed = None
        try:
            definitions = tuple(await self._provider.list_tools(agent_id))
            selected_model = self._adk_model(record.config.model)
            from .typesafe import TypeSafeModel, execute_typesafe
            if isinstance(selected_model, TypeSafeModel):
                run_secret = selected_model.api_key
                from backend.security.redaction import redact
                async with aclosing(execute_typesafe(
                    self._provider, config, context, selected_model, definitions
                )) as stream:
                    async for event in stream:
                        yield AgentEvent(
                            event.agent_id, event.run_id, event.type,
                            redact(dict(event.payload), [run_secret]),
                            timestamp=event.timestamp, run_status=event.run_status,
                        )
                return
            database = getattr(self.context_store, "database", None) or getattr(self.reasoning_store, "database", None)
            invocation = AdkRunCapabilities(self._provider, database, run_id)
            tools = build_scoped_adk_tools(invocation, agent_id, definitions)
            run_secret = getattr(selected_model, "_additional_args", {}).get("api_key")
            from backend.runs.model_checkpoints import RunModelCheckpoints
            checkpoint_store = (RunModelCheckpoints(database, run_id, api_key=run_secret,
                                                   state_store=self.reasoning_store)
                                if database is not None else None)
            trace_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            trace = ModelTrace(trace_queue, run_secret, run_attempt=_network_retry,
                               checkpoint_store=checkpoint_store)
            traced = trace.callbacks("agent")
            from .request_window import RequestWindow, ContextCapabilities
            resolved = getattr(selected_model, "model", record.config.model)
            budget = self._context_budget(record.config.model, resolved)
            window = RequestWindow(budget, trace, "agent",
                                   capabilities=ContextCapabilities.for_model(selected_model))
            if trace.invocations is not None:
                from google.adk.tools import FunctionTool
                tools.append(FunctionTool(window.read_tool_result))
            if self.context_store is not None:
                from google.adk.models import LLMRegistry
                from .context import ManagedContext
                model = LLMRegistry.new_llm(selected_model) if isinstance(selected_model, str) else selected_model
                selected_model = model
                managed = ManagedContext(self.context_store, agent_id, context.context_id or "",
                                         run_id, model, prompt.strip(),
                                         budget=budget if model.model == resolved else self._context_budget(record.config.model, model.model),
                                         input_provider=self._provider if hasattr(self._provider, "pending_conversation_input") else None)
                managed.trace, managed.trace_role = trace, "agent"
                window.reducer = getattr(managed, "reduce_final_request", None)
            injected = []
            async def before_model(callback_context: Any, llm_request: Any) -> None:
                if managed is not None:
                    trace.begin("agent", llm_request, phase="context")
                    await managed.before_model(callback_context, llm_request)
                    if "agent" not in trace.context_windows:
                        trace.model_ready("agent", llm_request)
                else:
                    if hasattr(self._provider, "pending_conversation_input"):
                        pending = await self._provider.pending_conversation_input(agent_id, run_id)
                        injected.extend(self._adk.types.Content(role="user", parts=[
                            self._adk.types.Part.from_text(text=message["text"])]) for message in pending)
                        llm_request.contents.extend(injected)
                        if pending:
                            await self._provider.acknowledge_conversation_input(
                                agent_id, run_id, [message["id"] for message in pending])
                    await trace.callbacks("agent", prepare_only="agent" in trace.context_windows)["before_model_callback"](callback_context, llm_request)

            async def after_model(callback_context: Any, llm_response: Any) -> None:
                if managed is not None:
                    await managed.after_model(callback_context, llm_response)
                await traced["after_model_callback"](callback_context, llm_response)

            context_options = {"before_model_callback": before_model,
                               "after_model_callback": after_model,
                               "on_tool_error_callback": on_tool_error}
            from .tool_observation import archived_tool_callbacks
            context_options = archived_tool_callbacks(trace, "agent", context_options)
            if managed is not None:
                context_options["include_contents"] = "none"
            from .request_recovery import recoverable_model
            selected_model = recoverable_model(selected_model, trace, "agent", context_window=window)
            agent = self._adk.Agent(
                name=self._adk_agent_name(agent_id),
                description=record.config.name,
                model=selected_model,
                instruction=record.config.system_instruction,
                tools=tools,
                **context_options,
            )
            message = self._adk.types.Content(role="user", parts=[self._adk.types.Part.from_text(text=prompt.strip())])
            address = self._adk_sessions.address(agent_id, session_id)
            execution = AdkRunStream(trace, agent_id, run_id, managed={"agent": managed} if managed else None,
                                     message_ids=True)
            try:
                async with aclosing(execution.run(self._adk, agent, self._sessions, address, message)) as events:
                    async for event in events:
                        yield event
            except Exception as exc:
                recovery = await execution.interrupted(exc, invocation)
                if recovery is None:
                    raise
                retry, exhausted, notices = recovery
                for event in notices:
                    yield event
                if not retry:
                    if exhausted:
                        raise
                    raise AgentRuntimeError(
                        "Model stream disconnected after a partial response. Earlier tools may have changed resources; inspect current state before continuing."
                    ) from exc
                await self._adk_sessions.restart(self._sessions, agent_id, session_id)
                async with aclosing(self._execute(config, context, runtime_input, _network_retry=1)) as events:
                    async for event in events:
                        yield event
                return

            if not execution.final_seen:
                raise AgentRuntimeError(trace.missing_final_error())
            yield AgentEvent(agent_id, run_id, AgentEventType.COMPLETED,
                             {"text": execution.final_text}, run_status=RunStatus.SUCCEEDED)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error_message = _runtime_error_message(exc)
            if run_secret:
                from backend.security.redaction import redact
                error_message = redact(error_message, [run_secret])
            raise RuntimeError(error_message) from None

    async def stop(self, run_id: str) -> None:
        del run_id

    async def get_agent(self, agent_id: str) -> AgentInfo:
        return (await self._record(agent_id)).info()

    async def _record(self, agent_id: str) -> AgentRecord:
        async with self._records_lock:
            try:
                return self._records[agent_id]
            except KeyError as exc:
                raise AgentNotFoundError(f"agent not found: {agent_id}") from exc

    async def _context_session(
        self, record: AgentRecord, context_id: str | None
    ) -> str:
        if not context_id:
            return record.session_id
        return await self._adk_sessions.get(self._sessions, record.config.agent_id, context_id)

    def _context_budget(self, configured_model: str, resolved_model: str) -> ContextBudget:
        return adk_context_budget(self.model_connections, configured_model, resolved_model)

    def _adk_model(self, configured_model: str) -> Any:
        """Return a configured LiteLlm object only when ADK selects that adapter."""

        from backend.security.model_connections import MODEL_REF_PREFIX
        if configured_model == "oaw:default":
            configured_model = self.model_connections.read().default_model if self.model_connections else None
            if not configured_model:
                raise AgentStateError("Choose a default model and configure its connection in Settings / Models.")
        if configured_model.startswith(MODEL_REF_PREFIX):
            if self.model_connections is None:
                raise AgentStateError("Model connections are not configured on this runtime")
            return adk_connection_model(self.model_connections.resolve_runtime(configured_model), allow_typesafe=True)

        from google.adk.models import LLMRegistry
        from google.adk.models.lite_llm import LiteLlm

        resolved = LLMRegistry.new_llm(configured_model)
        if isinstance(resolved, LiteLlm):
            connection = self.model_connections.legacy_options() if self.model_connections else None
            from .resilient_litellm import ResilientLiteLlm
            return ResilientLiteLlm(configured_model, **(connection if connection is not None else self._litellm_connection))
        return configured_model

    @staticmethod
    def _digest(agent_id: str) -> str:
        return hashlib.sha256(agent_id.encode("utf-8")).hexdigest()[:24]

    @classmethod
    def _adk_agent_name(cls, agent_id: str) -> str:
        return f"agent_{cls._digest(agent_id)}"

    @classmethod
    def _user_id(cls, agent_id: str) -> str:
        return f"agent-user-{cls._digest(agent_id)}"

    @classmethod
    def _session_id(cls, agent_id: str, context_id: str | None = None) -> str:
        scope = agent_id if context_id is None else f"{agent_id}:{context_id}"
        return f"agent-session-{cls._digest(scope)}"


def _runtime_error_message(error: BaseException) -> str:
    """Expose the most actionable provider failure, not ADK's wrapper error."""

    pending = [error]
    seen: set[int] = set()
    messages: list[str] = []
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        message = str(current).strip()
        if message:
            messages.append(message)
            if "missing credentials" in message.lower() or "api_key" in message.lower():
                return message
        for nested in (
            current.__cause__,
            current.__context__,
            getattr(current, "error", None),
        ):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return messages[0] if messages else type(error).__name__

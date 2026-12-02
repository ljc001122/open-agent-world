"""Bound output-limit recovery to one retry per observed action.

Hold complete responses until clean EOF. Never commit truncated tool calls,
restart delegations, or replay already executed capabilities.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping
from contextlib import aclosing
from typing import Any

from open_agent_world.plugin_api import AgentRuntimeError


RECOVERY_INSTRUCTION = """HOST OUTPUT-LIMIT RECOVERY: the previous model response exhausted its
output allowance before producing a usable action. That response was not committed;
no tool from it was dispatched. Existing tool receipts and the original request
remain authoritative. This is the only output-limit retry for this action.
Do not repeat the long derivation or enumerate alternative algorithms. Use the next
authorized tool to collect a pending receipt or measure the single condition
that determines the next step. Use confirmed artifact handoffs as inputs. For
uncertain counts, parameters or invariants, submit a small Sandbox calculation
whose result decides what to do next. Keep user constraints unchanged. If you cannot take
an authorized next step, report the actual blocker concisely via your normal delivery
path. Do not claim unexecuted construction or validation succeeded."""


DELEGATION_RECOVERY_INSTRUCTION = """HOST DELEGATION RECOVERY: the first coordinator
response was truncated before a delegation. Choose one advertised specialist
and pass the original request unchanged. Use Builder for a concrete modelling
task, Planner for a plan or measured review that is needed, and Materials Project
for a lookup. Leave calculations, plan details, and typed parameter proposals
to the next stage. If the request cannot be delegated, report the blocker briefly."""


def _reason(response: Any) -> str:
    value = getattr(response, "finish_reason", None) or getattr(response, "error_code", None)
    return str(getattr(value, "name", None) or getattr(value, "value", value)).rsplit(".", 1)[-1].upper()


def _failure_source_excerpt(source, path, stderr):
    """Locate a native failure in the exact saved script without another tool turn."""
    lines = source.splitlines()
    locations = [int(line) for target, line in re.findall(r'File "([^"\n]+)", line (\d+)', stderr.replace("\\", "/"))
                 if target == path or target.endswith("/" + path)]
    if not locations:
        # An explicit assertion/exit may report a literal message without a traceback.
        message = stderr.strip().split("\n")[-1]
        if len(message) >= 12:
            matches = [i for i, text in enumerate(lines, 1) if message in text]
            if len(matches) == 1:
                locations = matches
    if not locations or not 1 <= locations[-1] <= len(lines):
        return None
    line = locations[-1]
    start, stop = max(1, line - 4), min(len(lines), line + 4)
    return {"line": line, "start_line": start, "end_line": stop,
            "text": "\n".join(lines[start - 1:stop])[:1500]}


def _finished_execution_recovery(evidence, declarations):
    """Focus a retry that still owes an assessment of a finished command."""
    if (not evidence.working_decision()["current_subtask"]["required_previous_assessment"] or evidence.workflow.current not in {"probe", "build"}
            or evidence.executions or evidence.pending or evidence.inline_pending or evidence.skill_operations
            or evidence.steps.pending_input_check() or evidence.steps.argument_issue
            or evidence.steps.target_recovery(evidence)):
        return None
    latest = evidence.latest_experiment()
    if latest is None or not latest.command_id:
        return None
    assessment = evidence.experiment_observations.get(latest.execution_sequence)
    if assessment and assessment["plan_revision"] == evidence.workflow.plan_revision:
        return None
    allowed = {"advance_modelling_stage", "finish_task", "patch_modelling_step",
               "read_modelling_source", "read_tool_result"} & declarations.keys()
    measured = evidence.measurement_reports.get(latest.execution_sequence, {})
    summary = evidence.measurement_summary(latest.execution_sequence) or {}
    scalar_values = list(summary.get("values", {}).items())[:16]
    checks = measured.get("metadata", {}).get("checks", {})
    failed_script_checks = [key[:160] for key, value in checks.items() if value is False] if isinstance(checks, Mapping) else []
    from .measurements import constraint_failures

    execution = evidence.current_experiment(compact=True)
    receipt = evidence.execution_receipts.get(latest.execution_sequence, {})
    stderr = str(receipt.get("stderr") or "")
    source = evidence.script_sources.get((latest.sandbox, latest.path))
    failure_location = (_failure_source_excerpt(source, latest.path, stderr)
                        if latest.exit_code and source and stderr else None)
    if failure_location and "patch_modelling_step" in allowed:
        # The immediate decision needs the observed failure and its exact source.
        # Observe can request a later diagnostic if this excerpt is insufficient.
        allowed -= {"read_modelling_source", "read_tool_result"}
    saved_inputs = [artifact for artifact in reversed(evidence.artifact_handoffs.values())
                    if artifact["sandbox"] == latest.sandbox]
    retained_artifacts = []
    for artifact in saved_inputs[:4]:
        sequence = artifact.get("execution_sequence")
        producer_checks = constraint_failures(evidence.measurement_reports.get(sequence, {}))
        retained_artifacts.append({"path": artifact["path"], "command_id": artifact.get("command_id"),
            "execution_sequence": sequence, "candidate_eligible": artifact.get("candidate_eligible"),
            "producer_failed_checks": [row["name"][:160] for row in producer_checks[:4]]})
    stage = evidence.workflow.plan[evidence.workflow.index]
    return allowed, {
        "stage": evidence.workflow.current, "plan_revision": evidence.workflow.plan_revision,
        "command_id": latest.command_id, "sandbox": latest.sandbox, "script_path": latest.path,
        "script_version": latest.version, "exit_code": latest.exit_code, "measurement_kind": measured.get("kind"),
        "failed_constraints": [row["name"][:160] for row in constraint_failures(measured)[:8]],
        "failed_script_checks": failed_script_checks[:8],
        "measured_values": {key[:160]: value[:240] if isinstance(value, str) else value
                            for key, value in scalar_values},
        "measurement_reference": execution["native_measurement_reference"],
        "command_result_reference": execution["result_reference"],
        "stdout_preview": str(receipt.get("stdout") or "")[:1400] if not measured else "",
        "stderr_tail": stderr[-1000:],
        **({"failure_source": failure_location} if failure_location else {}),
        "stage_goal": stage["goal"], "stage_checks": stage["checks"],
        "confirmed_artifact_paths": evidence.workflow.execution_artifact_paths(evidence, latest)[:8],
        "retained_artifacts": retained_artifacts,
    }


def _recent_read_exchanges(contents, types):
    """Keep complete read batches after the last action in the native request window."""
    from .actions import READ_DEPENDENCIES
    batches = []
    for index in range(len(contents) - 1, 0, -1):
        results = [p for p in contents[index].parts or [] if p.function_response]
        if not results:
            continue
        calls = [p for p in contents[index - 1].parts or [] if p.function_call]
        names = [(p.function_call.name, p.function_call.id) for p in calls]
        if not names or names != [(p.function_response.name, p.function_response.id) for p in results]:
            break
        if any(name not in READ_DEPENDENCIES for name, _ in names):
            rejections = [(p.function_response.response or {}).get("error") for p in results]
            if all(isinstance(error, Mapping) and error.get("command_dispatched") is False for error in rejections):
                continue  # A rejected write does not erase already collected pages.
            break
        batches.append((types.Content(role="model", parts=calls), types.Content(role="user", parts=results)))
    return [content for batch in reversed(batches) for content in batch]


def _project_action(request, evidence, role, bindings, *, recovering_output, delegation_tools=()):
    """Project the next action on an outbound request copy."""
    action_mode = evidence.actions.enabled(evidence, role)
    if request.config is None:
        return request
    # The initial custom Builder has not activated a plan yet. Its output
    # recovery still owes a first action, even across successful reads.
    unplanned = (role == "structure_builder" and evidence.workflow.required
                 and evidence.workflow.current == "unplanned" and not evidence.workflow.blocked
                 and evidence.workflow.routed_operation is None)
    planner_submission = (role == "planner" and evidence.workflow.requires_plan_result and
                          (recovering_output or evidence.output_recovery_used(role)))
    if not (action_mode or unplanned or delegation_tools or planner_submission):
        return request
    preparation = evidence.actions.preparation_tool if action_mode else None
    declarations = {d.name: d for tool in request.config.tools or []
                    for d in tool.function_declarations or []}
    advance = declarations.get("advance_modelling_stage")
    properties = (advance.parameters_json_schema or {}).get("properties", {}) if advance else {}
    pending = evidence.workflow.pending_experiment or {}
    native_pending = evidence.has_pending_native_work()
    retained = (evidence.steps.target_recovery(evidence) if action_mode and not native_pending
                and not evidence.closing_reason and "resume_modelling_step" in declarations else None)
    if retained:
        # ExecutionActions already projected the authorized recovery routes.
        # Keep reads/refine, task history and system guidance in the actual wire request.
        return request
    # The free-form Builder has no plan yet, so ExecutionActions has not selected
    # preparation. Use native tool selectors and observed state for this path too.
    if unplanned and not native_pending and not evidence.closing_reason and not evidence.correction_feedback:
        for declaration in declarations.values():
            operation = evidence.semantic_tool(declaration.name)
            if operation not in {"inspect_sandbox", "start_sandbox"}:
                continue
            selector = (declaration.parameters_json_schema or {}).get("properties", {}).get("sandbox", {})
            targets = selector.get("enum", [])
            if len(targets) != 1:
                continue
            state = evidence.actions.sandbox_states.get(targets[0])
            if operation == "start_sandbox" and state == "stopped":
                preparation = operation
                break
    execute_refined = bool(action_mode and not preparation and not native_pending and evidence.steps.available
        and evidence.output_recovery_used(role) and pending.get("origin") == "refinement"
        and evidence.workflow.current in {"probe", "build"})
    focus_pending = (recovering_output or evidence.output_recovery_used(role)) and not evidence.closing_reason
    initial = (unplanned and not preparation and focus_pending and not native_pending and "run_modelling_step" in declarations)
    finished = (_finished_execution_recovery(evidence, declarations)
                if action_mode and focus_pending and not native_pending and not preparation
                and evidence.steps.available else None)
    refine = (action_mode and recovering_output and not finished and not execute_refined and not preparation and not native_pending
              and evidence.steps.available and evidence.workflow.current in {"probe", "build"} and "advance_modelling_stage" in declarations)
    focused_action = action_mode and focus_pending and not native_pending
    if not (retained or preparation or refine or finished or initial or execute_refined or delegation_tools or planner_submission or focused_action):
        return request
    from open_agent_world.plugin_api.model_runtime import signed_history, snapshot_request

    if planner_submission:
        if "finish_task" not in declarations:
            return request
        allowed = {"finish_task"}
    elif delegation_tools:
        allowed = set(delegation_tools)
    elif finished:
        allowed, facts = finished
    elif initial:
        from .actions import READ_DEPENDENCIES

        allowed = READ_DEPENDENCIES | {"run_modelling_step", "run_skill_script", "finish_task",
                                       "start_sandbox", "wait_sandbox_operation", "install_python_packages"}
    elif execute_refined:
        from .actions import READ_DEPENDENCIES
        from .execution_steps import STEP_TOOL_MODES
        allowed = {"finish_task", "resume_modelling_step", *STEP_TOOL_MODES, *READ_DEPENDENCIES}
    elif refine:
        allowed = {"finish_task", "advance_modelling_stage", "run_modelling_step"}
    elif preparation:
        allowed = {"finish_task", *(name for name in declarations if evidence.semantic_tool(name) == preparation)}
    else:
        allowed = declarations.keys()
    if not (planner_submission or focused_action) and not (declarations.keys() & (allowed - {"finish_task"})):
        return request
    projected = snapshot_request(request)
    selected = []
    for tool in projected.config.tools or []:
        tool.function_declarations = [d for d in tool.function_declarations or [] if d.name in allowed]
        if tool.function_declarations:
            selected.append(tool)
    projected.config.tools = selected
    if planner_submission:
        projected.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=(
            "Submit the executable plan now with finish_task. Put unresolved calculations in the first Builder "
            "experiment with a measurable stopping condition. Preserve user requirements and existing review facts. "
            "If an essential prerequisite cannot be obtained by Builder, return the actual blocker."))]))
        return projected
    if delegation_tools:
        return projected
    window = getattr(evidence.trace, "context_windows", {}).get(role)
    protected_history = (signed_history(request) or getattr(request, "previous_interaction_id", None)
            or getattr(request.config, "cached_content", None) or getattr(request, "cache_config", None)
            or getattr(getattr(window, "capabilities", None), "preserve_tool_reasoning", False))
    if preparation:
        # Preparation is one action within the original delegation, not a new
        # system task. Keep history and signed/provider reasoning intact.
        projected.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
            text="HOST SANDBOX ACTION\n" + json.dumps({"action": preparation,
                 "observed_sandbox_states": evidence.actions.sandbox_states}, ensure_ascii=False)
                 + "\nPerform this preparation action, then continue the same original task. Preparation alone does not complete the delegation; finish_task is for the task result or a concrete blocker.")]))
        return projected
    if initial:
        if not protected_history:
            projected.contents = [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
                text="Original user request (verbatim):\n" + evidence.original_request)])] + _recent_read_exchanges(
                    request.contents, bindings.types)
        projected.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=(
            "HOST INITIAL ACTION RECOVERY: the task has no accepted custom plan. Use the original request and "
            "reads already in this conversation to choose the first executable action. Submit one runnable "
            "run_modelling_step with its advertised initial_plan and a concrete first script, or use a directly "
            "applicable Skill if it can perform that action. If preparation or a particular input is missing, "
            "use its advertised tool. Leave dependent work for the result and finish with a concrete blocker "
            "if no authorized action is possible."))]))
        return projected
    if finished:
        actions = ("Call advance_modelling_stage(stage='observe') with a brief assessment of this command. "
                   "If one measured failure has a small fix and patch_modelling_step is advertised, submit the patch "
                   "with previous_assessment instead. Use an advertised reader for one specific missing fact. "
                   "If blocked or a measured contradiction needs plan review, report it through finish_task. "
                   "Command output excerpts and retained artifacts are evidence only; existing acceptance and validation still apply.")
        read_exchange = [] if protected_history else _recent_read_exchanges(request.contents, bindings.types)
        if not protected_history:
            # Start the retry from current host facts. Later read-only turns
            # keep their native tool exchanges, including newly obtained pages.
            projected.contents = [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
                text="Original user request (verbatim):\n" + evidence.original_request)])] + read_exchange
        if "failure_source" in facts and not allowed.intersection({"read_modelling_source", "read_tool_result"}):
            actions = ("Use the matching saved source excerpt and stderr to submit one local patch with "
                       "previous_assessment. If the failure exposes an untested modelling assumption, use the saved input for one small executable test. Record the observed failure "
                       "with advance_modelling_stage(stage='observe') and name the exact missing measurement, "
                       "or use finish_task for an actual blocker. Treat excerpts as evidence; preserve the original checks.")
        else:
            actions += " If a required fact is absent, read the exact native receipt or current source."
        facts["correction_feedback"] = evidence.recovery_feedback(role)
        projected.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
            text="HOST FINISHED EXECUTION RECOVERY\n" + json.dumps(facts, ensure_ascii=False) + "\n" + actions)]))
        return projected
    if focused_action and not (preparation or refine or execute_refined):
        facts = {"stage": evidence.workflow.current, "plan_revision": evidence.workflow.plan_revision,
                 "current_experiment": evidence.current_experiment(compact=True),
                 "next_action": evidence.actions.last_action,
                 "current_subtask": evidence.working_decision()["current_subtask"],
                 "checkpoints": evidence.workflow.snapshot(execution_focus=True)["checkpoints"],
                 "document_confirmations": evidence.confirmed,
                 "correction_feedback": evidence.recovery_feedback(role)}
        if not protected_history:
            projected.contents = [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
                text="Original user request (verbatim):\n" + evidence.original_request)])] + _recent_read_exchanges(
                    request.contents, bindings.types)
        projected.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
            text=evidence.actions.recovery_instruction() + " For a failed scientific assumption, measure one distinguishing observable on the saved input before rebuilding." + "\nHOST PENDING ACTION RECOVERY\n" +
                 json.dumps(facts, ensure_ascii=False))]))
        return projected
    for tool in selected:
        for declaration in tool.function_declarations:
            if declaration.name == "finish_task":
                declaration.parameters = None
                declaration.parameters_json_schema = {"type": "object", "properties": {"result": {
                    "type": "object", "properties": {
                        "status": {"type": "string", "enum": ["blocked"]}, "reason": {"type": "string"}},
                    "required": ["status", "reason"], "additionalProperties": False}},
                    "required": ["result"], "additionalProperties": False}
            elif declaration.name == "advance_modelling_stage" and not execute_refined:
                declaration.parameters = None
                declaration.parameters_json_schema = {"type": "object", "properties": {
                    "stage": {"type": "string", "enum": ["refine"]}, "reason": properties["reason"],
                    "next_experiment": properties["next_experiment"], "sandbox": properties["sandbox"]},
                    "required": ["stage", "reason", "next_experiment"], "additionalProperties": False}
    focus = None
    if execute_refined:
        decision = evidence.working_decision()
        paths = set(pending.get("input_paths", []))
        facts = {"stage": decision["stage"], "plan_revision": decision["plan_revision"],
                 "current_subtask": decision["current_subtask"], "retained_facts": decision["retained_facts"],
                 "stage_checks": evidence.workflow.plan[evidence.workflow.index]["checks"],
                 "sandbox_states": evidence.actions.sandbox_states,
                 "input_artifacts": [a for a in evidence.artifact_handoffs.values() if a["path"] in paths],
                 "helper_module": evidence.steps.helper_module, "current_experiment": evidence.current_experiment(compact=True),
                 "argument_issue": evidence.steps.argument_issue,
                 "target_recovery": evidence.steps.target_recovery(evidence)}
        focus = ("HOST REFINED ACTION: the small next experiment is already selected. Submit runnable source/edits "
                 "for this action through its advertised modelling tool, or use one reader for a specific missing input. "
                 "Do not plan the whole task again or repeat code in reasoning. A model decision alone has executed nothing. "
                 "Keep the original user requirements and stage checks; report an actual blocker if needed.\n" +
                 json.dumps(facts, ensure_ascii=False))
    if protected_history:
        # Provider-bound histories stay intact; a factual focus may be appended.
        if focus:
            projected.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=focus)]))
        return projected
    if focus:
        projected.contents = [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(
            text="Original user request (verbatim):\n" + evidence.original_request)])] + _recent_read_exchanges(
                request.contents, bindings.types) + [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=focus)])]
        return projected
    instruction = ("Submit one small executable test of the unresolved assumption on the saved input. "
                   "Measure an observable that distinguishes the alternatives before rebuilding the candidate. "
                   "Use stage=refine if the script target must change. Preserve the user's stage checks.")
    decision = evidence.working_decision()
    facts = {"stage": decision["stage"], "current_subtask": decision["current_subtask"],
             "sandbox_states": evidence.actions.sandbox_states,
             "last_execution": evidence.current_experiment(compact=True),
             "retained_artifact_paths": [a["path"] for a in evidence.artifact_handoffs.values()]}
    if evidence.latest_experiment() is None:
        instruction = ("Execute the current planned first action using the authorized sandbox in HOST ACTION STATE. "
                       "No earlier execution or saved input is implied. Submit runnable source through the advertised tool.")
    projected.config.system_instruction = instruction
    projected.contents = [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=
        "HOST ACTION STATE\n" + json.dumps(facts, ensure_ascii=False) +
        "\nOriginal user request (verbatim):\n" + evidence.original_request)])]
    return projected


def bounded_output_model(model: Any, trace: Any, role: str, evidence: Any,
                         bindings: Any, output_limit: int | None) -> Any:
    if not callable(getattr(model, "generate_content_async", None)):
        return model
    from google.adk.models.base_llm import BaseLlm
    from pydantic import Field
    from open_agent_world.plugin_api.model_runtime import snapshot_request as _snapshot

    class BoundedOutputModel(BaseLlm):
        delegate: Any = Field(exclude=True)

        @property
        def capabilities(self):
            return self.delegate.capabilities

        async def generate_content_async(self, llm_request, stream=False):
            request = _snapshot(llm_request)
            recovering_action = False
            recovering_output = False
            recovering_unavailable = False
            recovering_plan_submission = False
            delegation_tools = set()
            while True:
                responses = []
                action_mode = evidence.actions.enabled(evidence, role)
                # Recovery allowance applies only to this request, never later
                # actions. A retry retains at least the ordinary reasoning time.
                # The cumulative action recovery count is telemetry, not a fuse.
                seconds = evidence.limits.model_action_seconds if action_mode else None
                if seconds is not None and recovering_action:
                    seconds = max(seconds, evidence.limits.action_recovery_seconds or seconds)
                deadline = asyncio.timeout(seconds)
                timed_out = False
                outbound = _project_action(request, evidence, role, bindings,
                                           recovering_output=recovering_output, delegation_tools=delegation_tools)
                from .tool_catalog import prepare_provider_request
                outbound = prepare_provider_request(evidence, role, outbound)
                try:
                    async with deadline:
                        if seconds is not None:
                            trace.recovery_deadlines[role] = (deadline, seconds)
                        try:
                            async with aclosing(self.delegate.generate_content_async(outbound, stream=stream)) as source:
                                async for response in source:
                                    if getattr(response, "partial", False):
                                        yield response  # Preview only; ADK never dispatches partial calls.
                                    else:
                                        evidence.mark_rejection_feedback(role, outbound)
                                        responses.append(response)
                        finally:
                            trace.recovery_deadlines.pop(role, None)
                except TimeoutError:
                    if not deadline.expired():
                        raise  # A provider TimeoutError belongs to transport recovery.
                    timed_out = True
                    preview = trace.interrupted_reasoning(role)
                    if preview:
                        trace.queue.put_nowait(("progress", preview))
                    pending = trace.pending.pop(role, None)
                    now = time.monotonic()
                    last = trace._last_activity.get(role)
                    evidence.notice(role, f"Model request hard ceiling reached ({seconds}s); "
                        "response incomplete, no tools dispatched",
                        phase="model", model_request=pending[0] if pending else None,
                        model_attempt=trace.request_attempts.get(role, 1), run_attempt=trace.run_attempt,
                        elapsed_ms=round((now - pending[1]) * 1000) if pending else seconds * 1000,
                        input_tokens=None, output_tokens=None,
                        finish_reason="HOST_ACTION_TIMEOUT", interrupted=True,
                        timeout_kind="request_wall_clock", deadline_seconds=seconds,
                        received_content=last is not None,
                        idle_seconds=round(now - (last if last is not None else pending[1]), 3) if pending else None)
                evidence.actions.deduplicate_starts(evidence, role, responses)
                truncated = any(_reason(r) in {"MAX_TOKENS", "LENGTH"} for r in responses)
                parts = [p for r in responses for p in getattr(getattr(r, "content", None), "parts", None) or ()]
                calls = any(getattr(p, "function_call", None) is not None for p in parts)
                usable = calls or any(not getattr(p, "thought", False) and bool(getattr(p, "text", None)) for p in parts)
                provider_error = any(getattr(r, "error_code", None) for r in responses)
                if (role == "planner" and evidence.workflow.requires_plan_result and not calls
                        and not truncated and not provider_error and responses
                        and any(d.name == "finish_task" for tool in getattr(outbound.config, "tools", None) or []
                                for d in tool.function_declarations or [])):
                    for response in responses:
                        evidence.after_model(response)
                        await trace.callbacks(role)["after_model_callback"](None, response)
                    if recovering_plan_submission:
                        evidence.stop("Planner did not submit finish_task after the bounded plan submission correction")
                    recovering_plan_submission = True
                    evidence.notice(role, "Planner returned without a tool action; retrying the plan submission",
                                    recovery_event="model_action_recovery", recovery_scope="model_response",
                                    retrying=True, reason="plan_submission_required")
                    request.contents.append(bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=(
                        "HOST PLAN SUBMISSION REQUIRED: no plan or revision was committed. Call finish_task once "
                        "with result as an object matching the advertised schema. Preserve the original requirements "
                        "and current plan revision. If blocked, submit status=blocked and the actual reason. "
                        "Use the tool arguments for the plan; ordinary text is not a submission."))]))
                    evidence.before_model(role, request, bindings, output_limit)
                    await trace.callbacks(role)["before_model_callback"](None, request)
                    continue
                if action_mode:
                    # Output exhaustion uses its own recovery below. It is not
                    # a permission/action error or a stream timeout.
                    action_failure = timed_out or (not truncated and not provider_error and not calls)
                    if action_failure:
                        for response in responses:
                            evidence.after_model(response)
                            if not timed_out:
                                await trace.callbacks(role)["after_model_callback"](None, response)
                        reason = "request_deadline" if timed_out else "no_tool_action"
                        messages = {
                            "request_deadline": "The model response exceeded this request's hard ceiling; no calls were dispatched.",
                            "no_tool_action": "This stage needs an authorized tool action or an actual blocker reported through finish_task.",
                        }
                        rejected = evidence.workflow.error(reason, messages[reason])
                        proposed = [p.function_call for p in parts if getattr(p, "function_call", None)]
                        rejected["error"]["calls"] = [{"call_id": c.id, "tool": c.name} for c in proposed]
                        if timed_out:
                            if recovering_action:
                                evidence.stop("Builder made no permitted executable action (request_deadline) "
                                              "after the bounded action recovery; current stage=" + evidence.workflow.current)
                        else:
                            # Reuse the native unchanged-rejection detector. Call IDs
                            # change on retries; tool semantics/arguments and host facts
                            # identify the action that has actually received feedback.
                            evidence.record_rejection(role, "model_response", {"calls": [
                                {"tool": evidence.semantic_tool(c.name), "arguments": c.args} for c in proposed]}, rejected)
                            if evidence.block_reason:
                                evidence.stop(evidence.block_reason)
                        evidence.actions.recoveries += 1
                        recovering_action = True
                        evidence.notice(role, "Correcting the rejected response; no tools dispatched or replayed",
                            recovery_event="model_action_recovery", recovery_scope="model_response", retrying=True,
                            reason=reason, error=rejected["error"])
                        request.contents.append(bindings.types.Content(role="user", parts=[
                            bindings.types.Part.from_text(text=evidence.actions.recovery_instruction(rejected["error"]))]))
                        evidence.before_model(role, request, bindings, output_limit)
                        await trace.callbacks(role)["before_model_callback"](None, request)
                        continue
                if not truncated and usable:
                    parts = [p for r in responses for p in getattr(getattr(r, "content", None), "parts", None) or ()]
                    # The SDK raises before tool callbacks for an unregistered
                    # name. Correct that response here, before ANY call from
                    # the response can execute, including before a custom plan.
                    advertised = {d.name for tool in getattr(outbound.config, "tools", None) or []
                                  for d in getattr(tool, "function_declarations", None) or []}
                    unavailable = sorted({p.function_call.name for p in parts
                        if getattr(p, "function_call", None) and p.function_call.name not in advertised})
                    if role == "structure_builder" and unavailable:
                        for response in responses:
                            evidence.after_model(response)
                            await trace.callbacks(role)["after_model_callback"](None, response)
                        if recovering_unavailable:
                            evidence.stop("Model requested unavailable tools after correction; no calls dispatched: "
                                          + ", ".join(unavailable))
                        recovering_unavailable = True
                        evidence.notice(role, "Correcting unavailable tool names before SDK dispatch",
                            recovery_event="model_action_recovery", recovery_scope="model_response", retrying=True,
                            reason="unavailable_tool", unavailable_tools=unavailable, allowed_tools=sorted(advertised))
                        request.contents.append(bindings.types.Content(role="user", parts=[
                            bindings.types.Part.from_text(text="HOST TOOL AVAILABILITY: No calls in the previous response "
                                "were dispatched. Unavailable names: " + ", ".join(unavailable) +
                                ". Use the current advertised tool schema. Available tools: " +
                                ", ".join(sorted(advertised)) + ". Preserve the task and saved work; "
                                "correct only the tool choice, or report the actual blocker through finish_task.")]))
                        evidence.before_model(role, request, bindings, output_limit)
                        await trace.callbacks(role)["before_model_callback"](None, request)
                        continue
                    if role == "structure_builder":
                        evidence.actions.prepare_response(evidence, parts, outbound, role)
                    called_tools = [p.function_call.name for p in parts if getattr(p, "function_call", None)]
                    try:
                        if delegation_tools and called_tools and (
                                len(called_tools) != 1 or called_tools[0] not in delegation_tools):
                            route_error = evidence.workflow.error("delegation_recovery_action",
                                "The initial delegation retry accepts one advertised specialist call or a brief blocker.")
                        else:
                            route_error = evidence.workflow.accept_delegations(evidence, role, parts)
                    except AgentRuntimeError:
                        # A capability/budget rejection discards this call before
                        # SDK dispatch, but its actual model usage still happened.
                        for response in responses:
                            evidence.after_model(response)
                            await trace.callbacks(role)["after_model_callback"](None, response)
                        raise
                    if route_error is not None:
                        for response in responses:
                            evidence.after_model(response)
                            await trace.callbacks(role)["after_model_callback"](None, response)
                        if delegation_tools or evidence.workflow.routing_recoveries:
                            evidence.stop("The modelling route could not be dispatched: " + route_error["error"]["message"])
                        evidence.workflow.routing_recoveries += 1
                        evidence.notice(role, "Correcting the modelling route once; no tools dispatched",
                            workflow_event="modelling_route_recovery", error=route_error["error"])
                        request.contents.append(bindings.types.Content(role="user", parts=[
                            bindings.types.Part.from_text(text="HOST MODELLING ROUTE: " + route_error["error"]["message"])]))
                        evidence.before_model(role, request, bindings, output_limit)
                        await trace.callbacks(role)["before_model_callback"](None, request)
                        continue
                if not truncated and (usable or provider_error):
                    for response in responses:
                        yield response
                    return
                # ADK will never see this discarded response, so settle its
                # actual usage/trace here. The next accepted one uses callbacks.
                pending = trace.pending.get(role)
                discarded_request = pending[0] if pending else None
                discarded_attempt = trace.request_attempts.get(role, 1)
                for response in responses:
                    evidence.after_model(response)
                    await trace.callbacks(role)["after_model_callback"](None, response)
                if truncated and not calls and evidence.claim_output_recovery(role):
                    recovering_output = True
                    if role == "atom_sculptor" and not evidence.direct_builder and discarded_request == 1:
                        delegation_tools = {
                            d.name for tool in getattr(request.config, "tools", None) or []
                            for d in tool.function_declarations or []
                            if d.name in {"structure_builder", "planner", "materials_project"}
                        }
                    instruction = DELEGATION_RECOVERY_INSTRUCTION if delegation_tools else RECOVERY_INSTRUCTION
                    if action_mode:
                        instruction += "\n" + evidence.actions.recovery_instruction()
                    request.contents.append(bindings.types.Content(role="user", parts=[
                        bindings.types.Part.from_text(text=instruction)]))
                    evidence.before_model(role, request, bindings, output_limit)
                    await trace.callbacks(role)["before_model_callback"](None, request)
                    retry_request = trace.pending[role][0]
                    evidence.notice(role, f"{role.replace('_', ' ')} · request {discarded_request} discarded at the "
                        f"output limit; retrying as request {retry_request}. No tools dispatched.",
                        recovery_event="model_output_recovery", recovery_scope="model_response", retrying=True,
                        run_attempt=trace.run_attempt, source_model_request=discarded_request,
                        source_model_attempt=discarded_attempt, recovery_model_request=retry_request,
                        response_disposition="discarded_output_limit")
                    continue
                reason = ("model output reached its token limit; truncated tool calls were not dispatched"
                          if truncated and calls else
                          "model output reached its token limit after the single bounded recovery"
                          if truncated else "model returned no final text or tool call")
                if truncated:
                    evidence.notice(role, f"{role.replace('_', ' ')} · request {discarded_request} discarded at the "
                        "output limit. No tools dispatched.",
                        recovery_event="model_output_discarded", run_attempt=trace.run_attempt,
                        source_model_request=discarded_request, source_model_attempt=discarded_attempt,
                        response_disposition="discarded_output_limit", retrying=False)
                if truncated and evidence.output_recovery_used(role):
                    # Reuse native unfinished-checkpoint closeout. The discarded
                    # response contains no confirmed action or task completion.
                    evidence.stop(f"{role.replace('_', ' ')}: {reason}")
                raise AgentRuntimeError(f"AtomSculptor {role.replace('_', ' ')} stopped: {reason}. "
                    "Completed tools were not replayed; inspect existing Sandbox files and document state before continuing.")

    return BoundedOutputModel(model=model.model, delegate=model)

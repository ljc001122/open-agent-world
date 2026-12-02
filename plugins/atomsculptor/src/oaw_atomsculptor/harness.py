"""Run-local evidence and limits. Tool success alone is not task completion."""
from __future__ import annotations

import json
import posixpath
import time
from copy import deepcopy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator
from open_agent_world.plugin_api import AgentRuntimeError
from .workflow import ModellingWorkflow, PLAN_LIMITS, PLAN_REJECTION_LIMIT
from .actions import ExecutionActions, READ_DEPENDENCIES, inline_python
from open_agent_world.plugin_api.model_runtime import RequestRetryPolicy
from open_agent_world.plugin_api.tool_execution import tool_payload as _payload


def _command_result_reference(sandbox, command_id):
    if not all(isinstance(value, str) and value.strip() for value in (sandbox, command_id)):
        return None
    return {"reader": "wait_sandbox_operation", "arguments": {
        "sandbox": sandbox, "operation_id": command_id, "wait_seconds": 0}}


class HarnessStopped(AgentRuntimeError):
    harness_stopped = True


class HarnessBudgetReached(HarnessStopped):
    budget_closeout = True


class HarnessLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    max_model_requests: int | None = Field(default=None, ge=4, le=256,
        description="Optional total request budget; null disables the former default 32-call cutoff.")
    # None inherits OAW's selected model output limit; role caps are opt-in.
    specialist_output_tokens: int | None = Field(default=None, ge=1024, le=262144)
    coordinator_output_tokens: int | None = Field(default=None, ge=512, le=65536,
        description="Optional coordinator ceiling. Null inherits the selected model output limit.")
    max_run_seconds: int | None = Field(default=None, ge=30, le=14400,
        description="Total Run wall-clock limit; null disables it.")
    closeout_reserve_seconds: int = Field(default=180, ge=0, le=1800)
    unexecuted_write_limit: int = Field(default=2, ge=2, le=10)
    repeated_error_limit: int = Field(default=3, ge=2, le=10)
    # OAW's shared first-content/idle watchdog owns stream health detection.
    model_action_seconds: int | None = Field(default=None, ge=1, le=3600,
        description="Optional per-provider-attempt wall-clock ceiling; null uses native OAW stream watchdogs without an additional action deadline.")
    action_recovery_seconds: int | None = Field(default=None, ge=1, le=3600,
        description="Optional recovery allowance when model_action_seconds is set; null inherits it. Recovery never shortens that ceiling.")
    request_recovery: RequestRetryPolicy = Field(default_factory=RequestRetryPolicy,
        description="Native OAW model-request retry policy; recover only unpublished responses, never replay completed tools.")
    script_execution_seconds: int = Field(default=120, ge=1, le=3600)
    recovered_action_output_tokens: int | None = Field(default=None, ge=1024, le=262144)
    model_requests_without_progress: int | None = Field(default=None, ge=2, le=20,
        description="Optional no-progress request brake; null disables it. The former persisted default 6 migrates to null.")
    inline_probe_limit: int = Field(default=2, ge=1, le=6, description="Advisory threshold for saving repeated inline checks; not an execution cutoff.")
    inline_probe_chars: int = Field(default=1600, ge=128, le=8192, description="Advisory size for saving an inline input check as a reusable script.")
    # Working-memory knobs from the 2026-10 architecture review. Defaults keep
    # established behaviour except the bounded reasoning tail, which replaces
    # "drop every unsigned thought" with "keep a bounded recent tail".
    retained_thought_chars: int = Field(default=4096, ge=0, le=32768,
        description="Chars of a specialist's own unsigned reasoning kept between its consecutive requests; 0 restores full omission.")

    @model_validator(mode="before")
    @classmethod
    def upgrade_legacy_defaults(cls, value):
        # OAW serializes defaults into existing Agent cards. Updating only
        # Field defaults would leave those cards on the former fixed deadlines.
        # Upgrade the exact legacy pairs; preserve other custom ceilings and
        # validate their types/ranges normally. Do not mutate caller config.
        if not isinstance(value, Mapping):
            return value
        upgraded = dict(value)
        if type(value.get("max_model_requests")) is int and value["max_model_requests"] == 32:
            upgraded["max_model_requests"] = None
        # Serialized defaults mark every field as explicitly set. Do not
        # mistake the old six-request default for a user-selected brake.
        if type(value.get("model_requests_without_progress")) is int and value["model_requests_without_progress"] == 6:
            upgraded["model_requests_without_progress"] = None
        # Persisted cards carry the former 20-minute default. Retire that
        # policy on validation too, without directly editing stored cards.
        if type(value.get("max_run_seconds")) is int and value["max_run_seconds"] == 1200:
            upgraded["max_run_seconds"] = None
        if (type(value.get("model_action_seconds")) is int
                and type(value.get("action_recovery_seconds")) is int
                and (value["model_action_seconds"], value["action_recovery_seconds"]) in {(60, 30), (600, 600)}):
            upgraded.update(model_action_seconds=None, action_recovery_seconds=None)
        # Old cards serialized the coordinator ceiling even when untouched.
        if type(value.get("coordinator_output_tokens")) is int and value["coordinator_output_tokens"] == 4096:
            upgraded["coordinator_output_tokens"] = None
        # Migrate the exact old specialist output policy together.
        if (type(value.get("max_output_tokens")) is int and value["max_output_tokens"] == 65536
                and type(value.get("specialist_output_tokens")) is int and value["specialist_output_tokens"] == 16384
                and ("recovered_action_output_tokens" not in value or
                     type(value.get("recovered_action_output_tokens")) is int and value["recovered_action_output_tokens"] == 4096)):
            upgraded.update(specialist_output_tokens=None,
                            recovered_action_output_tokens=None)
        for field in ("max_output_tokens", "closeout_reserve_tokens", "incremental_edit_hint", "working_history_chars"):
            upgraded.pop(field, None)
        return upgraded


@dataclass
class ScriptEvidence:
    sandbox: str
    path: str
    version: int = 1
    unexecuted_writes: int = 1
    phase: str = "written"
    command_id: str | None = None
    exit_code: int | None = None
    execution_sequence: int = 0


class RunEvidence:
    def __init__(self, trace: Any, original_request: str, limits: HarnessLimits | None = None,
                 selection_snapshot: Any = None, *, direct_builder: bool = False):
        self.trace = trace
        self.original_request = original_request
        self.selection_snapshot = deepcopy(selection_snapshot or [])
        self.limits = limits or HarnessLimits()
        self.direct_builder = direct_builder
        self.started = time.monotonic()
        self.model_requests = 0
        self.closing_reason = None
        self.script_sources = {}
        self._excerpt_source_versions = set()
        self.current_script_key = None
        self.output_tokens = 0
        self.reasoning_tokens = None
        self.output_recoveries: dict[str, int] = {}
        self._output_recovery_keys = set()
        self.workflow = ModellingWorkflow(original_request, direct=direct_builder)
        self.actions = ExecutionActions()
        from .execution_steps import ExecutionSteps
        self.steps = ExecutionSteps()
        self.tool_semantics: dict[str, str] = {}
        self.tool_fields: dict[str, set[str]] = {}
        self.execution_sequence = 0
        self.execution_inputs = {}
        self.last_execution_inputs = {}
        self._verified_execution_inputs = {}
        self.environment_revisions = {}
        self.measured_objectives = {}
        self.measurement_reports = {}
        self.measurement_issues = {}
        self.execution_receipts = {}
        self._context_role = "structure_builder"
        self._rejected_actions = {}
        self._reference_cache = None
        self._source_reference_cache = {}
        self.artifact_handoffs = {}
        self.execution_observations: dict[tuple[str, str], str] = {}
        self.experiment_records: dict[tuple[int, int], dict[str, Any]] = {}
        self.scripts: dict[tuple[str, str], ScriptEvidence] = {}
        self.executions: dict[str, list[tuple[tuple[str, str], str]]] = {}
        self.pending: dict[str, list[tuple[tuple[str, str], str]]] = {}
        self.inline_executions: dict[str, dict[str, Any]] = {}
        self.inline_source_versions: dict[tuple[str, str], int] = {}
        self.inline_pending: dict[str, dict[str, Any]] = {}
        self._host_evidence_texts: set[str] = set()
        self._host_static_texts: set[str] = set()
        from .working_context import RetrievalProgress
        self.retrieval_progress = RetrievalProgress()
        self.skill_operations: dict[str, Mapping[str, Any]] = {}
        self.outputs: dict[tuple[str, str], dict[str, Any]] = {}
        self.receipt_issues: dict[tuple[str, str], dict[str, Any]] = {}
        self.sandbox_environments: dict[str, dict[str, Any]] = {}
        self.delivery_uncertainty = {}
        self.delivery_issue = None
        self.delivery_receipts = {}
        self.imports: dict[str, Any] = {}
        self.import_details: dict[str, Mapping[str, Any]] = {}
        self.confirmed: dict[str, Any] = {}
        self.failures: dict[tuple[str, str, str], tuple[str, int]] = {}
        self.correction_feedback: dict[str, Any] | None = None
        self.block_reason: str | None = None
        self.continuation = None
        self._continuation_repair = None

    @property
    def experiment_history(self) -> list[dict[str, Any]]:
        """Chronological view of the canonical native execution assessments."""
        return list(self.experiment_records.values())

    @property
    def experiment_observations(self) -> dict[int, dict[str, Any]]:
        """Latest assessment per execution; prior plan assessments stay auditable."""
        return {row["execution_sequence"]: row for row in self.experiment_records.values()}

    @property
    def remaining_seconds(self) -> float | None:
        if self.limits.max_run_seconds is None:
            return None
        return max(0.001, self.limits.max_run_seconds - (time.monotonic() - self.started))

    def notice(self, role: str, text: str, **details: Any) -> None:
        self.trace.queue.put_nowait(("progress", {
            "kind": "status", "role": role, "text": text,
            **details,
        }))

    def sandbox_wait_progress(self, payload, *, sandbox, workflow_event):
        """Forward native preparation/execution facts without another model turn."""
        from open_agent_world.tool_activity import public_tool_payload
        python = payload.get("shared_python")
        python = python if isinstance(python, dict) else {}
        preparing = payload.get("phase") == "preparing_python" or payload.get("waiting_for_shared_python") is True
        details = {k: payload[k] for k in ("phase", "command_started", "started_at") if k in payload}
        if preparing:
            text = "Preparing shared Python dependencies; requested command has not started"
            details["installer"] = {k: python[k] for k in ("phase", "last_install_state", "seconds_without_progress") if k in python}
            lines = str(python.get("output_tail") or "").strip().splitlines()
            if lines:
                details["installer"]["latest_output"] = lines[-1].strip()[-240:]
                text += ". Latest installer log: " + details["installer"]["latest_output"]
            if python.get("seconds_without_progress") is not None:
                # This age comes from log/cache mtimes. A recent update is an
                # observation of activity, not an installer-stall diagnosis.
                text += f" (last observed installer/cache activity {python['seconds_without_progress']}s ago)"
        elif payload.get("phase") == "executing" and payload.get("command_started") is not False:
            text = "Sandbox command is running"
        else:
            text = "Waiting for Sandbox operation"
        safe = public_tool_payload({"name": "wait_sandbox_operation", "response": details})["response"]
        self.notice("structure_builder", text, workflow_event=workflow_event,
                    operation_id=payload.get("operation_id"), sandbox=sandbox, operation_progress=safe)

    def recovery_feedback(self, role):
        feedback = self.correction_feedback or {}
        return {k: v for k, v in feedback.items() if k != "current_experiment"} if (
            feedback.get("role") == role and feedback.get("plan_revision") == self.workflow.plan_revision) else None

    def stop(self, reason: str) -> None:
        raise HarnessStopped(f"AtomSculptor stopped before completion: {reason}. "
                                "Inspect Sandbox files and document state before retrying; "
                                "successful writes do not prove execution or validation.")

    def has_pending_native_work(self, *, include_unknown_import=True):
        return any((self.steps.active, self.executions, self.pending, self.inline_executions,
                    self.inline_pending, self.skill_operations,
                    include_unknown_import and self.delivery_uncertainty, self.steps.pending_input_check()))

    def protocol_progress(self):
        """Native changes only; new requests/delegations and prose are not progress."""
        return json.dumps({
            "plan_revision": self.workflow.plan_revision, "stage": self.workflow.current,
            "execution_sequence": self.execution_sequence, "anchor": self.workflow.anchor,
            "environment": self.environment_revisions,
            "scripts": [(key, item.version, item.command_id) for key, item in self.scripts.items()],
            "assessments": self.experiment_observations,
            "outputs": [(key, row.get("phase"), row.get("execution_sequence"), row.get("command_id"),
                         row.get("version_id"), row.get("validation")) for key, row in self.outputs.items()],
            "imports": self.imports, "confirmed": self.confirmed,
        }, sort_keys=True, default=str)

    def record_rejection(self, role, name, args, rejected):
        """Bound protocol failures in one native state, including across delegations."""
        error = rejected.get("error", {})
        if not isinstance(error, Mapping):
            return
        if error.get("code") in {"unchanged_delivery_check", "unchanged_delivery_mode"}:
            return
        if (self.semantic_tool(name) in READ_DEPENDENCIES
                or error.get("kind") not in {"argument_validation", "workflow_state", "step_contract"}
                or error.get("command_dispatched") is True or self.has_pending_native_work()):
            return
        if name == "resume_modelling_step" and self.steps._target_rejection is not None:
            args = self.steps._target_rejection["arguments"]
        progress = self.protocol_progress()
        fingerprint = json.dumps({"role": role, "tool": name, "arguments": args,
                                  "error": error.get("code"), "progress": progress}, sort_keys=True, default=str)
        # Count the same blocked operation even if error codes alternate or the
        # model changes dummy values. No feedback, no repeated-failure increment.
        key = (role, name)
        counters = self.__dict__.setdefault("_protocol_failures", {})
        chain = counters.get(key)
        if not chain or chain["progress"] != progress:
            chain = counters[key] = {"progress": progress, "count": 0, "handed_off": False}
        last = next((r for r in reversed(list(self._rejected_actions.values()))
                     if r["role"] == role and r["tool"] == name and r.get("progress") == progress), None)
        if chain["count"] == 0 or last and last["feedback_offered"]:
            chain["count"] += 1
        if chain["count"] >= self.limits.repeated_error_limit:
            if name != "finish_task" or role not in {"structure_builder", "planner"}:
                message = f"Repeated rejected {name} without native progress ({error.get('code')}); no native work dispatched"
                if chain["handed_off"] or role not in {"structure_builder", "planner"} or self.direct_builder:
                    self.block_reason = message + "; coordinator recovery did not resolve the retained blocker"
                    if chain["handed_off"] and role in {"structure_builder", "planner"} and not self.direct_builder:
                        self._terminal_protocol_issue = {"role": role, "tool": name, "code": error.get("code"),
                            "message": self.block_reason, "progress": progress, "terminal": True,
                            "next_action": "Report the unresolved protocol blocker and retained files; no further delegation or execution."}

                else:
                    self._protocol_handoff = {"role": role, "tool": name, "code": error.get("code"),
                        "message": error.get("message", message),
                        "missing_fields": error.get("missing_fields", []),
                        "remove_fields": error.get("remove_fields", error.get("unexpected_fields", [])),
                        "retry_arguments": error.get("retry_arguments"),
                        "next_action": "Delegate a correction of these exact fields using retained evidence, or report the blocker and saved files. Do not ask Planner to reinterpret a protocol error. A further unchanged recovery failure will stop this run."}
                self.notice(role, message, workflow_event="protocol_repair_stalled", error_code=error.get("code"))
        self._rejected_actions.pop(fingerprint, None)
        self._rejected_actions[fingerprint] = {"role": role, "feedback_offered": False,
            "code": error.get("code"), "tool": name, "progress": progress,
            "arguments": deepcopy(args) if name == "finish_task" else None,
            "plan_revision": self.workflow.plan_revision, "stage": self.workflow.current,
            "execution_sequence": self.execution_sequence}

    def protocol_handoff_result(self, role, call_id, issue):
        chain = self.__dict__.get("_protocol_failures", {}).get((role, issue.get("tool")))
        if chain and chain["progress"] == self.protocol_progress():
            if chain["handed_off"]:
                self.block_reason = "Coordinator recovery returned to the same protocol blocker without native progress: " + str(issue.get("message") or issue.get("code"))
            chain["handed_off"] = True
            chain["count"] = 0
        value = {"status":"blocked", "reason":"This specialist delegation could not repair a repeated protocol rejection; coordinator action is needed.",
                 "host_handoff":{"scope":"delegation", **issue}, "files":self.saved_file_receipts()}
        encoded = json.dumps(value, ensure_ascii=False)
        self.__dict__.setdefault("_host_handoff_calls", {})[call_id] = (role, encoded)
        return encoded

    def protocol_handoff_response(self, role, bindings):
        issue = self.__dict__.get("_protocol_handoff")
        terminal = self.__dict__.get("_terminal_protocol_issue")
        if terminal and terminal["progress"] == self.protocol_progress() and terminal["role"] == role:
            issue = {key: value for key, value in terminal.items() if key != "progress"}
        if not issue or issue["role"] != role or bindings is None or self.has_pending_native_work():
            return None
        from uuid import uuid4
        from google.adk.models.llm_response import LlmResponse
        call_id = "host-handoff-" + uuid4().hex
        result = self.protocol_handoff_result(role, call_id, issue)
        self._protocol_handoff = None
        self.notice(role, "Returning retained protocol-repair evidence to coordinator through native finish_task",
                    workflow_event="specialist_handoff_fallback", error_code=issue.get("code"), host_generated=True)
        return LlmResponse(content=bindings.types.Content(role="model", parts=[bindings.types.Part(
            function_call=bindings.types.FunctionCall(id=call_id, name="finish_task", args={"result":result}))]))

    def mark_rejection_feedback(self, role, request):
        """A provider response confirms this outbound feedback was reachable."""
        latest = next((r for r in reversed(list(self._rejected_actions.values())) if r["role"] == role), None)
        if latest is None:
            return
        names = {self.semantic_tool(d.name) for tool in getattr(request.config, "tools", None) or []
                 for d in tool.function_declarations or []}
        repair_tools = READ_DEPENDENCIES | {latest["tool"], "resume_modelling_step", "advance_modelling_stage",
            "run_modelling_step", "patch_modelling_step", "rewrite_modelling_step"}
        text = request.model_dump_json()
        if names & repair_tools and latest["code"] and latest["code"] in text:
            latest["feedback_offered"] = True

    def closeout_checkpoint(self, reason):
        current = self.scripts.get(self.current_script_key)
        if current is None or self.execution_receipts.get(current.execution_sequence, {}).get("purpose") == "supporting_check":
            current = self.latest_experiment()
        repair_source = ({"sandbox": current.sandbox, "script_path": current.path, "command_id": current.command_id,
                          "source": self.script_sources.get((current.sandbox, current.path))}
                         if current and self.workflow.current in {"probe", "build"}
                         and (current.phase == "written" or current.phase == "executed"
                              and current.execution_sequence > self.workflow.anchor) else None)
        return {"status": "unfinished", "reason": str(reason), "stage": self.workflow.current,
                "repair_source": repair_source,
                "plan_revision": self.workflow.plan_revision,
                "scripts": [vars(item).copy() for item in self.scripts.values()],
                "last_assessments": self.experiment_history[-3:],
                "plan": {**self.workflow.snapshot(), "pending_experiment": deepcopy(self.workflow.pending_experiment)},
                "inline_measurements": deepcopy(self.actions.inline_measurements[-2:]),
                "inline_attempts": self.actions.inline_attempts,
                "selection_snapshot": deepcopy(self.selection_snapshot),
                "continuation_evidence": deepcopy(self.continuation),
                "validated_files": list(self.outputs.values()), "document_import_revisions": dict(self.imports),
                "document_confirmations": dict(self.confirmed),
                "delivery_receipts": deepcopy(self.delivery_receipts),
                "pending_operations": [*self.pending, *self.inline_pending], "pending_skill_operations": list(self.skill_operations),
                "unknown_executions": [*self.executions, *self.inline_executions], "unknown_imports": dict(self.delivery_uncertainty),
                "model_requests": self.model_requests, "output_tokens": self.output_tokens,
                "pending_model_action": self.actions.last_action,
                "output_limit_recoveries": dict(self.output_recoveries),
                "argument_issue": self.steps.argument_issue,
                "execution_steps": self.steps.snapshot(),
                "current_experiment": self.current_experiment(), "correction_feedback": self.correction_feedback,
                "artifact_handoffs": deepcopy(list(self.artifact_handoffs.values())),
                "requirement_coverage": self.workflow.requirement_coverage(self),
                "output_budget": self.output_budget(),
                "working_decision": self.working_decision(),
                "continuation": "Inspect these saved artifacts and native receipts before continuing; never replay unknown commands."}

    def restore_continuation(self, checkpoint, source_run_id):
        """Reuse native planning history; live validation and read-back stay fresh."""
        if not isinstance(checkpoint, Mapping) or not self.workflow.required:
            return False
        saved = checkpoint.get("plan")
        if not isinstance(saved, Mapping):
            return False
        from .workflow import validate_plan
        parsed, issues = validate_plan({"status": "planned", "delivery": saved.get("delivery"),
            "stages": saved.get("plan"), "assumptions": saved.get("assumptions", [])})
        if issues or not parsed:
            return False
        stage = saved.get("current_stage")
        if stage == "complete":
            stage = "deliver"  # Reconfirm the live document before closing again.
        revision = saved.get("plan_revision", 1)
        if type(revision) is not int or revision < 1:
            return False
        ids = [s["id"] for s in parsed["stages"]]
        if stage not in ids:
            return False
        # A changed turn-start selection may describe a different document/task.
        if "selection_snapshot" in checkpoint and checkpoint["selection_snapshot"] != self.selection_snapshot:
            return False
        workflow = self.workflow
        workflow.plan = deepcopy(parsed["stages"])
        workflow.quoted_requirements = {key: quote for key, quote in (saved.get("quoted_requirements") or {}).items()
                                        if isinstance(key, str) and isinstance(quote, str)}
        workflow.expected_pbc = saved.get("expected_pbc")
        workflow.plan_source = saved.get("plan_source") or "planner"
        workflow.active = bool(saved.get("active"))
        workflow.delivery = parsed["delivery"]
        workflow.assumptions = deepcopy(parsed.get("assumptions", []))
        workflow.index = ids.index(stage)
        workflow.plan_revision = revision
        workflow.checkpoints = [deepcopy(row) for row in saved.get("checkpoints", [])
                                if row.get("stage") in ids[:workflow.index]]
        workflow.review_request = deepcopy(saved.get("review_request"))
        workflow.review_history = deepcopy(saved.get("review_history", []))
        workflow.checkpoint_history = deepcopy(saved.get("checkpoint_history", []))
        # Do not copy active dispatches, validation, source caches or confirmations.
        # Those describe past resource states, not current admission/acceptance.
        self.continuation = {"source_run_id": source_run_id, "stage": stage,
            "scripts": deepcopy(checkpoint.get("scripts", []))[-8:],
            "current_experiment": {k: deepcopy(v) for k, v in (checkpoint.get("current_experiment") or {}).items()
                if k not in {"measurements", "measurement_issues", "execution_inputs", "native_measurement_reference"}},
            "artifact_handoffs": deepcopy(checkpoint.get("artifact_handoffs", []))[-8:],
            "pending_operations": deepcopy(checkpoint.get("pending_operations", [])),
            "pending_skill_operations": deepcopy(checkpoint.get("pending_skill_operations", [])),
            "unknown_executions": deepcopy(checkpoint.get("unknown_executions", [])),
            "unknown_imports": deepcopy(checkpoint.get("unknown_imports", {})),
            "delivery_receipts": deepcopy(checkpoint.get("delivery_receipts", {})),
            "policy": "Historical evidence only. Read saved files/results before reuse; validate current files and read back current document revisions. Never replay unresolved effects."}
        experiment = self.continuation["current_experiment"]
        measured = (checkpoint.get("current_experiment") or {}).get("measurements")
        if experiment.get("command_id") and isinstance(measured, dict):
            summary = self._project_measurements(measured)
            from .measurements import constraint_failures
            failed = constraint_failures(measured)
            experiment["historical_measurements"] = {
                "source_run_id": source_run_id,
                "scope": "Prior command's reported measurements. Current file validity and acceptance are separate.",
                **{key: summary[key] for key in ("kind", "objective", "values", "saved_data_keys", "saved_metadata_keys",
                    "assumption_invalid", "contradiction") if key in summary},
                "failed_checks": [{key: row[key] for key in ("name", "check_ids", "passed", "reason") if key in row}
                                  for row in failed],
            }
        input_check = (checkpoint.get("execution_steps") or {}).get("pending_input_check")
        if isinstance(input_check, Mapping):
            self.continuation["input_check"] = {**deepcopy(input_check),
                "result_reference": _command_result_reference(input_check.get("sandbox"), input_check.get("operation_id"))}
        experiment = self.continuation["current_experiment"]
        if experiment.get("command_id") and experiment.get("sandbox"):
            experiment["result_reference"] = _command_result_reference(experiment["sandbox"], experiment["command_id"])
        prior = checkpoint.get("continuation_evidence") or {}
        if not self.continuation["delivery_receipts"]:
            self.continuation["delivery_receipts"] = deepcopy(prior.get("delivery_receipts", {}))
        for field in ("scripts", "current_experiment", "artifact_handoffs"):
            missing = (not self.continuation[field].get("command_id") if field == "current_experiment"
                       else not self.continuation.get(field))
            if missing and prior.get(field):
                self.continuation[field] = deepcopy(prior[field])
        experiment = self.continuation["current_experiment"]
        self.actions.inline_measurements = deepcopy(checkpoint.get("inline_measurements", []))[-2:]
        attempts = checkpoint.get("inline_attempts")
        self.actions.inline_attempts = attempts if type(attempts) is int and attempts >= 0 else len(self.actions.inline_measurements)
        for row in self.actions.inline_measurements:
            row.setdefault("source_run_id", source_run_id)
            row["evidence_kind"] = "exploratory_command_output_not_scientifically_validated"
            for key in ("stdout", "stderr"):
                # Legacy previews did not save completeness; do not invent it.
                row.setdefault(key + "_chars", None)
                row.setdefault(key + "_truncated", None)
            row["result_reference"] = _command_result_reference(row.get("sandbox"), row.get("command_id"))
            if row.get("exit_code") == 0:
                self.actions.successful_measurements.add((row["sandbox"], row["source_version"]))
        # Preserve completed import identities, but require a new live read-back.
        self.imports = deepcopy(checkpoint.get("document_import_revisions", {}))
        self.import_details = {target: deepcopy(checkpoint.get("delivery_receipts", {}).get(target, {}).get("import", {})) for target in self.imports}
        self.delivery_uncertainty = deepcopy(checkpoint.get("unknown_imports", {}))
        if stage == "deliver":
            build = next((row for row in workflow.checkpoints if row.get("stage") == "build"), {})
            script = next((row for row in checkpoint.get("scripts", []) if row.get("sandbox") == build.get("sandbox")
                           and row.get("path") == build.get("script_path")), None)
            if script:
                self._continuation_repair = {"script": {**deepcopy(script), "phase": "written", "command_id": None}, "source": None}
        if stage in {"probe", "build"}:
            action = saved.get("pending_experiment") or workflow.plan[workflow.index]["experiment"]
            workflow.schedule_experiment(action, origin="continuation")
            candidate = next((row for row in self.continuation["scripts"]
                if row.get("sandbox") == experiment.get("sandbox") and row.get("path") == experiment.get("script_path")
                and row.get("command_id") == experiment.get("command_id") and row.get("phase") == "executed"), None)
            if (candidate and type(experiment.get("exit_code")) is int
                    and isinstance(experiment.get("command_id"), str) and experiment["command_id"]
                    and candidate.get("exit_code") == experiment["exit_code"]
                    and not any(row.get("sandbox") == candidate["sandbox"]
                        and row.get("command_id") == candidate["command_id"] for row in workflow.checkpoints)):
                self._continuation_repair = {"script": candidate, "source": deepcopy(checkpoint.get("repair_source"))}
            else:
                candidate = next((row for row in reversed(self.continuation["scripts"])
                    if row.get("path") == action.get("artifact") and row.get("phase") == "written"), None)
                if candidate:
                    self._continuation_repair = {"script": candidate, "source": deepcopy(checkpoint.get("repair_source"))}
            if self._continuation_repair:
                self.continuation["repair_state"] = "awaiting current source and native command receipt"
                self.continuation["script_restored"] = False
            if any(action.get(key) for key in ("depends_on", "evidence_refs", "input_paths")):
                # Historical execution IDs are not current-Run prerequisites.
                # Ask for an explicit reconciliation, rather than advertise IDs
                # that this Run's dependency validator would inevitably reject.
                workflow.review_request = workflow.review_request or {
                    "reason": "Reconcile the saved input artifacts in HOST continuation before reusing cross-Run dependencies. Preserve the construction method and all acceptance checks; this is not a scientific probe.",
                    "stage": stage, "source_run_id": source_run_id}
        self.notice("atom_sculptor", "Restored committed plan from native Run checkpoint",
                    workflow_event="continuation_restored", source_run_id=source_run_id, stage=stage)
        return True

    async def reconcile_continuation(self, definitions, invoke, stopped):
        """Recover unfinished saved work through authorized native reads only.

        Completed scientific checks are never restored. Changed or legacy
        (source-less) checkpoints expose the live file for editing, without
        attributing a historical failure to its current bytes.
        """
        import asyncio
        pending = self._continuation_repair
        if not self.continuation:
            return
        # Historical delivery evidence is context, never a live confirmation.
        historical = self.continuation.get("delivery_receipts", {})
        if historical:
            operations = {self.semantic_tool(d.name): d for d in definitions}
            if "inspect_atom_structure" in operations:
                from open_agent_world.plugin_api.tool_execution import execute_tool
                for target, receipt in historical.items():
                    if stopped.is_set():
                        raise asyncio.CancelledError()
                    if target in self.delivery_uncertainty:
                        continue
                    observed = _payload((await execute_tool(lambda: invoke(operations["inspect_atom_structure"].capability_id, {"target": target}))).response)
                    if not isinstance(observed, Mapping):
                        continue
                    revision = receipt.get("revision")
                    row = {"target": target, "historical_revision": revision, "observed_revision": observed.get("revision"),
                           "source": "native live inspect", "revision_match": type(revision) is int and type(observed.get("revision")) is int
                           and observed["revision"] == revision and not observed.get("error") and observed.get("ok") is not False}
                    self.continuation.setdefault("delivery_reconciliation", {})[target] = row
                    if row["revision_match"] and self.imports.get(target) == revision:
                        self.confirmed[target] = revision
                        self.delivery_receipts[target] = {**deepcopy(receipt), "continuation_source_run_id": self.continuation["source_run_id"],
                            "confirmation": {"revision_match": True, "scope": "Live revision reconfirmed; historical file/checker evidence is not fresh validation."}}
        if not pending:
            return
        self._continuation_repair = None
        history = self.continuation
        if any(history.get(k) for k in ("pending_operations", "pending_skill_operations", "unknown_executions", "unknown_imports")):
            history["repair_state"] = "unresolved effects; collect native receipts before any replay"
            return
        operations = {self.semantic_tool(d.name): d for d in definitions}
        item = pending["script"]
        needs_receipt = item["phase"] == "executed"
        required = {"read_sandbox_file"} | ({"wait_sandbox_operation"} if needs_receipt else set())
        if not required <= operations.keys():
            history["repair_state"] = "current read/result capabilities required; saved source not restored"
            return
        from open_agent_world.plugin_api.tool_execution import execute_tool
        async def native(name, args):
            if stopped.is_set():
                raise asyncio.CancelledError()
            return _payload((await execute_tool(lambda: invoke(operations[name].capability_id, args))).response)
        sandbox, path, command = item["sandbox"], item["path"], item["command_id"]
        receipt = {}
        if needs_receipt:
            receipt = await native("wait_sandbox_operation", {"sandbox": sandbox, "operation_id": command, "wait_seconds": 1})
            if (receipt.get("command_id") != command or type(receipt.get("exit_code")) is not int
                    or receipt.get("exit_code") != item.get("exit_code")):
                history["repair_state"] = "historical command could not be reconfirmed; inspect native receipts, do not replay"
                return
        chunks, offset, total = [], 0, None
        while True:
            page = await native("read_sandbox_file", {"sandbox": sandbox, "path": path, "offset": offset, "limit": 8000})
            if (page.get("state") != "text" or page.get("path") != path or page.get("offset") != offset
                    or not isinstance(page.get("text"), str) or type(page.get("total_chars")) is not int
                    or total is not None and page["total_chars"] != total):
                history["repair_state"] = "saved source unavailable or changed during read; inspect the current file"
                return
            total = page["total_chars"]
            chunks.append(page["text"])
            offset += len(page["text"])
            if not page.get("truncated"):
                break
            if page.get("next_offset") != offset or not page["text"]:
                history["repair_state"] = "saved source read incomplete; inspect the current file"
                return
        source = "".join(chunks)
        if len(source) != total or not source.strip():
            history["repair_state"] = "saved source read incomplete or empty"
            return
        expected = pending["source"] or {}
        same = (expected.get("sandbox") == sandbox and expected.get("script_path") == path
                and expected.get("command_id") == command and expected.get("source") == source)
        version = item.get("version", 1)
        version = version if type(version) is int and version >= 1 else 1
        key = (sandbox, path)
        script = ScriptEvidence(sandbox, path, version=version if same else version + 1, unexecuted_writes=0)
        self.scripts[key], self.script_sources[key], self.current_script_key = script, source, key
        if needs_receipt:
            self.execution_observations[key] = "Historical command (exit=" + str(receipt["exit_code"]) + "):\n" + str(receipt.get("stderr", ""))[:3000]
        failed_source_confirmed = same and needs_receipt and receipt["exit_code"] != 0
        if failed_source_confirmed:
            self.execution_sequence += 1
            script.phase, script.exit_code, script.command_id = "executed", receipt["exit_code"], command
            script.execution_sequence = self.execution_sequence
            self.execution_receipts[script.execution_sequence] = {
                "command_id": command, "sandbox": sandbox, "script_path": path, "source_version": script.version,
                "plan_revision": self.workflow.plan_revision, "stage": self.workflow.current,
                "source_run_id": history["source_run_id"], "stderr": str(receipt.get("stderr", "")),
                "stdout": str(receipt.get("stdout", ""))}
        history["repair_state"] = ("saved source restored for patch/rerun; no execution result is promoted" if not needs_receipt else
            "failed execution and current source reconfirmed; patch the reported cause" if failed_source_confirmed else
            "saved source and completed command reconfirmed; source is editable, but historical measurements and acceptance are not restored" if same else
            "live saved source restored for patch/rerun; historical output is context only, current bytes were not confirmed as the executed version")
        history["script_restored"] = True
        self.notice("structure_builder", history["repair_state"], workflow_event="continuation_script_restored",
                    source_run_id=history["source_run_id"], sandbox=sandbox, script_path=path, failed_source_confirmed=failed_source_confirmed)

    def semantic_tool(self, name):
        from .execution_steps import STEP_TOOL_MODES
        if name in STEP_TOOL_MODES:
            return "run_modelling_step"
        return self.tool_semantics.get(name, name)

    async def inspect_initial_sandbox(self, definitions, invoke, stopped):
        """Observe a uniquely bound Sandbox through the existing authorized Run API."""
        from types import SimpleNamespace
        from uuid import uuid4
        from open_agent_world.plugin_api.tool_execution import execute_tool, tool_payload
        choices = []
        for definition in definitions:
            if self.semantic_tool(definition.name) != "inspect_sandbox":
                continue
            field = (definition.input_schema or {}).get("properties", {}).get("sandbox", {})
            targets = field.get("enum", [])
            if len(targets) == 1 and isinstance(targets[0], str):
                choices.append((definition, targets[0]))
        # Never choose the first of multiple graph targets or invent a reference.
        if len(choices) != 1 or stopped.is_set():
            return
        definition, sandbox = choices[0]
        if sandbox in self.actions.sandbox_states:
            return
        args = {"sandbox": sandbox}
        props = (definition.input_schema or {}).get("properties", {})
        if "history_limit" in props:
            args["history_limit"] = 0
        context = SimpleNamespace(function_call_id="host-sandbox:" + uuid4().hex)
        outcome = await execute_tool(lambda: invoke(definition.capability_id, args))
        response = outcome.response
        await self.tool_callbacks("structure_builder")["after_tool_callback"](
            SimpleNamespace(name=definition.name), args, context, response)
        payload = tool_payload(response) or {}
        self.notice("structure_builder", "Observed authorized Sandbox state before modelling",
                    workflow_event="sandbox_state_observed", source="host native invocation",
                    sandbox=sandbox, state=payload.get("state"), task_workspace=payload.get("task_workspace"),
                    error=response.get("error") if isinstance(response, dict) else None)

    def latest_experiment(self):
        return max((item for item in self.scripts.values() if item.phase == "executed"
                    and item.execution_sequence > self.workflow.anchor
                    and self.execution_receipts.get(item.execution_sequence, {}).get("purpose") != "supporting_check"),
                   key=lambda item: item.execution_sequence, default=None)

    def current_experiment(self, *, compact=False):
        """One native execution identity and its assessment state, without copying source or thoughts."""
        item = self.latest_experiment()
        if item is None:
            return {"assessment_status": "none", "plan_revision": self.workflow.plan_revision}
        observation = self.experiment_observations.get(item.execution_sequence)
        recorded = observation is not None and observation["plan_revision"] == self.workflow.plan_revision
        return {"assessment_status": "recorded" if recorded else "pending",
                "plan_revision": self.workflow.plan_revision, "execution_sequence": item.execution_sequence,
                "command_id": item.command_id, "sandbox": item.sandbox, "script_path": item.path,
                "script_version": item.version, "exit_code": item.exit_code,
                "execution_inputs": dict(self.last_execution_inputs.get((item.sandbox, item.path), {})),
                "execution_result": self.execution_observations.get((item.sandbox, item.path), "")[-1600:],
                "result_reference": (self.measurement_reference(item.execution_sequence) if self.measurement_reference(item.execution_sequence).get("invocation_id") else _command_result_reference(item.sandbox, item.command_id)),
                "measurements": self.measurement_summary(item.execution_sequence) if compact else deepcopy(self.measurement_reports.get(item.execution_sequence)),
                "measurement_issues": deepcopy(self.measurement_issues.get(item.execution_sequence, [])),
                "native_measurement_reference": self.measurement_reference(item.execution_sequence),
                "recorded_outcome": observation["outcome"] if recorded else None,
                "next_step": observation["next_step"][:1000] if recorded else "Record the actual result once."}

    def measurement_summary(self, sequence):
        measured = self.measurement_reports.get(sequence)
        if measured is None:
            return None
        return {**self._project_measurements(measured), "native_measurement_reference": self.measurement_reference(sequence)}

    @staticmethod
    def _project_measurements(measured):
        # Keep verdicts and scalar facts; arrays remain available in the native record.
        result = {k: deepcopy(measured[k]) for k in ("kind", "measurement_revision", "objective", "coverage",
                  "constraints", "assumption_invalid", "contradiction") if k in measured}
        values = measured.get("values", measured.get("measurements", {}))
        result["values"] = {k: v for k, v in values.items() if v is None or type(v) in {str, int, float, bool}}
        result["saved_data_keys"] = [k for k, v in values.items() if isinstance(v, (list, dict))]
        metadata = measured.get("metadata", {})
        result["metadata"] = {k: deepcopy(v) for k, v in metadata.items() if
            v is None or type(v) in {str, int, float, bool} or
            isinstance(v, list) and len(v) <= 8 and all(x is None or type(x) in {str, int, float, bool} for x in v)}
        result["saved_metadata_keys"] = [k for k in metadata if k not in result["metadata"]]
        return result

    def artifact_input_feedback(self, sandbox, missing, script_path=None):
        available = [row["path"] for row in self.saved_file_receipts() if row["sandbox"] == sandbox]
        latest = None if script_path else self.latest_experiment()
        if latest is not None and latest.sandbox == sandbox:
            script_path = latest.path
        return {"sandbox": sandbox, "missing_input_paths": list(missing)[:8],
                "available_input_paths": sorted(available)[:16],
                **({"latest_producer_script": script_path} if script_path else {}),
                "input_recovery": (
                    "These paths lack native file receipts, not necessarily files. Use read_sandbox_file "
                    "with this exact sandbox and missing path; a small successful text window is sufficient for a file receipt (not scientific acceptance). The byte guard still checks the file. Then call "
                    "resume_modelling_step with the retained IDs and no input changes. The native input guard "
                    "will still verify the actual bytes before execution. If a path is wrong, correct "
                    "corrections.input_artifacts=[{path: ...}]. An explicit list, including [], replaces planned "
                    "input_paths for this action; omission or null inherits them. Remove a dependency only if "
                    "the script does not need it. Do not resend unchanged corrections while receipts are missing. "
                    "If the file does not exist, the consumer remains unexecuted; select the producer via refine first. "
                    "Directory listing alone is not a file receipt; ordinary JSON needs no scientific artifact registration.")}

    def saved_file_receipts(self):
        """Project existing native file evidence; no new file or publication store."""
        paths = set(self.artifact_handoffs) | set(self.scripts)
        for receipt in self.execution_receipts.values():
            paths.update((receipt["sandbox"], row["path"]) for row in receipt.get("saved_outputs", []) if row.get("path"))
        logs = getattr(self.trace, "invocations", None)
        for row in logs.records("tools").values() if logs else []:
            args = row.get("effective_arguments", row.get("arguments", {}))
            if (row.get("state") == "returned" and isinstance(args, Mapping)
                    and isinstance(args.get("sandbox"), str) and isinstance(args.get("path"), str)
                    and self.semantic_tool(row.get("name", "")) in {"read_sandbox_file", "write_sandbox_text_file"}):
                paths.add((args["sandbox"], args["path"]))
        projected = []
        window = getattr(self.trace, "context_windows", {}).get(self._context_role)
        native_rows = logs.records("tools") if logs else {}
        for box, path in sorted(paths):
            receipt = self.input_receipt(box, path)
            if receipt is None:
                continue
            saved = {"sandbox": box, **{key: deepcopy(value) for key, value in receipt.items()
                if key in {"path", "source", "version_id", "artifact_id", "source_version", "command_id", "execution_sequence"}}}
            # File evidence handed to another role uses the same explicit,
            # scoped native reference issuance as measurement evidence.
            identity = receipt.get("read_invocation_id") or receipt.get("write_invocation_id")
            row = native_rows.get(identity)
            if window is not None and row:
                reference = window.issue_reference(identity, source_role=row["role"])
                if reference:
                    result = row.get("response") or {}
                    field = next((k for k in ("text", "content", "data_base64") if isinstance(result.get(k), str)), None)
                    saved["result_reference"] = {**reference, "reader": "read_tool_result",
                        "pointer": "/" + field if field else ""}
                    if field:
                        saved["observed_file_window"] = {"offset": result.get("offset", 0),
                            "returned_chars": len(result[field]), "next_offset": result.get("next_offset"),
                            "scope": "Only this observed window is archived; unread file bytes require read_sandbox_file."}
            projected.append(saved)
        return projected

    @staticmethod
    def _measurement_pointers(row, receipt):
        response = row.get("response")
        if not isinstance(response, dict):
            return {}
        def stdout_pointer(value, pointer=""):
            if not isinstance(value, dict):
                return None
            if isinstance(value.get("stdout"), str) and value.get("command_id") == receipt.get("command_id"):
                return pointer + "/stdout"
            for key, child in value.items():
                segment = key.replace("~", "~0").replace("/", "~1")
                found = stdout_pointer(child, pointer + "/" + segment)
                if found:
                    return found
            return None

        pointer = stdout_pointer(response)
        if pointer is None:
            return {}
        value = response
        for segment in pointer.strip("/").split("/")[:-1]:
            value = value[segment.replace("~1", "/").replace("~0", "~")]
        result = {"pointer": pointer, "stdout_pointer": pointer, "stdout_chars": len(value["stdout"])}
        if isinstance(value.get("stderr"), str):
            result.update(stderr_pointer=pointer.rsplit("/", 1)[0] + "/stderr", stderr_chars=len(value["stderr"]))
        if "exit_code" in value:
            result["exit_code"] = value["exit_code"]
        measured = response.get("measurements")
        if isinstance(measured, dict):
            key = "values" if "values" in measured else "measurements"
            if isinstance(measured.get(key), dict):
                result["values_pointer"] = "/measurements/" + key
        return result

    def measurement_reference(self, sequence, *, role=None):
        role = self._context_role if role is None else role
        if role == self._context_role and self._reference_cache is not None and sequence in self._reference_cache:
            return deepcopy(self._reference_cache[sequence])
        receipt = self.execution_receipts.get(sequence, {})
        logs = getattr(self.trace, "invocations", None)
        window = getattr(self.trace, "context_windows", {}).get(role)
        if logs is not None and window is not None:
            matches = [row for row in logs.records("tools").values()
                       if row.get("call_id") == receipt.get("archive_call_id", receipt.get("call_id")) and row.get("role") == receipt.get("role")
                       and row.get("run_attempt", 0) == receipt.get("run_attempt", 0)]
            if len(matches) == 1:
                row = matches[0]
                reference = window.issue_reference(row["id"], source_role=receipt["role"])
                if reference:
                    pointers = self._measurement_pointers(row, receipt)
                    if pointers:
                        return {**reference, **pointers, "execution_sequence": sequence,
                                "reader": "read_tool_result", "source": "native tool invocation"}
        return {"execution_sequence": sequence, "availability": "unavailable",
                "source": "native tool invocation stdout", "reason": "No complete scoped native invocation has been archived yet"}

    def confirmed_deliveries(self):
        result = []
        for target, receipt in self.delivery_receipts.items():
            revision = receipt["revision"]
            if self.imports.get(target) != revision or self.confirmed.get(target) != revision:
                continue
            row = deepcopy(receipt)
            sequence = row.pop("execution_sequence", None)
            measured = self.measurement_reports.get(sequence)
            if measured:
                summary = self._project_measurements(measured)
                reference = self.measurement_reference(sequence)
                row["candidate_evidence"] = {
                    "values": summary["values"], "saved_data_keys": summary["saved_data_keys"],
                    "saved_report_file": summary["metadata"].get("oaw_report_file"),
                    "result_reference": reference,
                }
                if "candidate_comparison" in summary["saved_data_keys"] and reference.get("values_pointer"):
                    row["candidate_evidence"]["comparison_pointer"] = reference["values_pointer"] + "/candidate_comparison"
            result.append(row)
        return result

    def relevant_measurements(self):
        """Rank dependencies and current checks before recency."""
        pending = self.workflow.pending_experiment or {}
        paths = set(pending.get("input_paths", []))
        dependencies = set(pending.get("evidence_refs", []))
        current_ids = {r["id"] for r in self.workflow.requirements() if r["stage"] == self.workflow.current}
        artifact_sequences = {r.get("execution_sequence") for r in self.artifact_handoffs.values() if r["path"] in paths}
        def relevance(pair):
            seq, report = pair
            checks = {key for c in report.get("constraints", []) for key in c.get("check_ids", [])}
            return (seq in artifact_sequences or f"execution:{seq}" in dependencies, bool(checks & current_ids), seq)
        return sorted(self.measurement_reports.items(), key=relevance, reverse=True)

    def working_decision(self):
        """A bounded host ledger of decisions, not a reconstruction of thoughts."""
        from .measurements import constraint_failures
        rows = [row for row in self.experiment_history if row["plan_revision"] == self.workflow.plan_revision
                and row["execution_sequence"] > self.workflow.anchor]
        latest = rows[-1] if rows else None
        step = next((s for s in reversed(self.steps.records) if s.get("plan_revision") == self.workflow.plan_revision
                     and s.get("stage") == self.workflow.current), None)
        current = self.latest_experiment()
        pending = bool(current and (not latest or latest["execution_sequence"] != current.execution_sequence))
        experiment = (self.workflow.plan[self.workflow.index].get("experiment", {})
            if self.workflow.plan and self.workflow.current in {"probe", "build"} else {})
        planned = self.workflow.pending_experiment
        if planned and (planned["plan_revision"] != self.workflow.plan_revision or planned["stage"] != self.workflow.current):
            planned = None
        from .execution_steps import step_field_defaults
        inherited = step_field_defaults(self)
        return {"plan_revision": self.workflow.plan_revision, "stage": self.workflow.current,
                "stage_goal": (self.workflow.plan[self.workflow.index]["goal"]
                    if self.workflow.plan and self.workflow.current in {"probe", "build"} else None),
                "current_subtask": {"state": "execute_planned_step" if planned and planned.get("origin") != "stage" else
                    "assess_result" if pending else "execute_planned_step" if planned else "choose_one_experiment",
                    "subtask_id": planned.get("subtask_id") if planned else step.get("subtask_id") if step else latest.get("subtask_id") if latest else None,
                    "scope": planned.get("scope") if planned else experiment.get("scope"),
                    "artifact": planned["artifact"] if planned else step["script_path"] if step else experiment.get("artifact"),
                    "question": inherited["question"][:600] if "question" in inherited else
                        latest["next_step"][:600] if latest else experiment.get("question"),
                    "method": planned.get("method") if planned else None,
                    "expected_output": inherited.get("expected_output", "Measure only the current unknown; save intermediate data")[:600],
                    "stop_condition": inherited.get("stop_condition", experiment.get("stop_condition", ""))[:600],
                    "depends_on": planned.get("depends_on", []) if planned else [],
                    "evidence_refs": planned.get("evidence_refs", []) if planned else [],
                    "input_paths": planned.get("input_paths", [a["path"] for a in self.artifact_handoffs.values()]) if planned else
                        [a["path"] for a in step.get("input_artifacts", [])] if step else [],
                    "required_previous_assessment": pending,
                    "execution_sequence": current.execution_sequence if current else None},
                "continuation": ({"source_run_id": self.continuation["source_run_id"],
                                  "stage": self.continuation["stage"]} if self.continuation else None),
                "retained_facts": [{"execution_sequence": seq, "measurements": self.measurement_summary(seq)}
                    for seq, _ in self.relevant_measurements()[:2] if planned],
                "last_decision": {k: latest[k][:400] if isinstance(latest[k], str) else latest[k]
                                  for k in ("execution_sequence", "outcome", "next_step", "review_reason") if k in latest}
                                  if latest else None,
                "invalid_candidates": [{"execution_sequence": seq, "failed_constraints": [c["name"] for c in constraint_failures(r)]}
                    for seq, r in list(self.measurement_reports.items())[-8:] if constraint_failures(r)],
                "rejected_methods": [{"reason": r["reason"][:800], "script_path": r["script_path"],
                    "script_version": r["script_version"]} for r in sorted(self.workflow.review_history,
                        key=lambda row: (row.get("stage") == self.workflow.current, row.get("plan_revision", 0)), reverse=True)[:2]],
                "decision_checkpoint": self.decision_checkpoint(),
                "retrieval_progress": self.retrieval_progress.snapshot(),
                "instruction": "Use the host decision, artifact frames and executed contradictions. Do not reconstruct a future algorithm from reasoning tails."}

    def decision_checkpoint(self):
        """Relevant counterexamples survive settling many newer exchanges.

        These are references to real measurements and declared reviews. They
        never confer validation or claim a proposed next action was executed.
        """
        from .measurements import constraint_failures
        failed = {}
        for sequence, report in self.measurement_reports.items():
            names = tuple(sorted(c["name"] for c in constraint_failures(report)))
            if not names:
                continue
            key = (report.get("measurement_revision"), names)
            # Retain the first counterexample and latest occurrence for each
            # invariant instead of losing old contradictions to last-N slicing.
            record = {"execution_sequence": sequence, "measurement_revision": report.get("measurement_revision"),
                "failed_constraints": list(names), "kind": report.get("kind"),
                "native_measurement_reference": self.measurement_reference(sequence)}
            if key not in failed:
                failed[key] = {"first": record, "latest": record}
            else:
                failed[key]["latest"] = record
        rejected = {}
        for row in self.workflow.review_history:
            reason = row["reason"]
            key = (row.get("stage"), reason)
            rejected[key] = {"reason": reason[:800], "stage": row.get("stage"),
                "plan_revision": row.get("plan_revision"), "script_path": row["script_path"],
                "script_version": row["script_version"]}
        rank = {seq: i for i, (seq, _) in enumerate(self.relevant_measurements())}
        counterexamples = sorted(failed.values(), key=lambda r: rank[r["latest"]["execution_sequence"]])
        reviews = sorted(rejected.values(), key=lambda r: (r["stage"] == self.workflow.current, r["plan_revision"]), reverse=True)
        return {"counterexamples": counterexamples[:16], "rejected_methods": reviews[:16],
            "omitted_counterexample_groups": max(0, len(failed) - 16),
            "omitted_review_groups": max(0, len(rejected) - 16),
            "scope": "Historical contradictions with their original measurement/plan revisions; do not transfer a verdict to a changed artifact.",
            "source": "native measurement records and Planner reviews, not reconstructed reasoning"}

    def output_budget(self):
        return {"used_tokens": self.output_tokens, "output_tokens": self.output_tokens,
                "reasoning_tokens": self.reasoning_tokens}

    def _output_recovery_key(self, role):
        if role == "planner" and self.workflow.requires_plan_result:
            return (role, self.workflow.plan_revision, self.workflow.planner_purpose())
        if not self.actions.enabled(self, role):
            return (role,)
        if self.actions.preparation_tool:
            return (role, "sandbox_preparation")
        # Refining a target, reading results or redelegating cannot create a
        # new allowance. A finished native experiment, new Skill output or
        # completed checkpoint can.
        latest = self.latest_experiment()
        assessed = latest is not None and (latest.execution_sequence, self.workflow.plan_revision) in self.experiment_records
        return (role, self.workflow.current, self.workflow.plan_revision, self.execution_sequence, assessed,
                len(self.artifact_handoffs), tuple(sorted(self.confirmed.items())))

    def output_recovery_used(self, role):
        return self._output_recovery_key(role) in self._output_recovery_keys

    def claim_output_recovery(self, role):
        key = self._output_recovery_key(role)
        if key in self._output_recovery_keys:
            return False
        self._output_recovery_keys.add(key)
        self.output_recoveries[role] = self.output_recoveries.get(role, 0) + 1
        return True

    def time_budget(self):
        script_timeout = {"default_script_timeout_seconds": self.limits.script_execution_seconds,
            "script_timeout_guidance": "Default only when timeout_seconds is omitted. An explicit finite command timeout overrides this default within the tool's declared bounds; the default is not a hard cap. A configured total Run deadline still applies.",
            "request_timeout_guidance": "model_action_seconds=null disables the additional Builder wall-clock ceiling; native OAW first-content/idle watchdogs and request retries still apply. An explicit ceiling is per provider attempt, separate from the total Run deadline, and retries restart it. A wall-clock timeout does not prove a network fault."}
        if self.limits.max_run_seconds is None:
            return {**script_timeout, "total_seconds": None, "remaining_seconds": None,
                    "closeout_reserve_seconds": 0, "construction_seconds": None,
                    "phase": "closeout" if self.closing_reason else "experiment",
                    "effective_brakes": {"request_limit": self.limits.max_model_requests, "model_action_seconds": self.limits.model_action_seconds,
                        "no_progress_requests": self.limits.model_requests_without_progress,
                        "repeated_error_limit": self.limits.repeated_error_limit, "stream_watchdog": "native OAW policy"},
                    "closeout_instruction":
                        "No total wall-clock deadline is configured. Continue measured experiments; "
                        "each script still needs a finite stopping rule. Validate and deliver when ready."}
        remaining = round(self.remaining_seconds, 3)
        reserve = min(self.limits.closeout_reserve_seconds, self.limits.max_run_seconds * .2)
        return {**script_timeout, "total_seconds": self.limits.max_run_seconds, "remaining_seconds": remaining,
                "closeout_reserve_seconds": reserve, "construction_seconds": max(0, round(remaining - reserve, 3)),
                "phase": "closeout" if remaining <= reserve else "experiment",
                "closeout_instruction": "Reserve time for independent validation and requested delivery. "
                    "If the candidate remains unfinished, report the measured limitation and saved artifacts; "
                    "do not start another redesign or claim partial output is complete."}

    def configure_tools(self, definitions):
        # Projected operations keep a stable semantic capability ID even when
        # an adapter uses a different visible tool name.
        self.tool_semantics = {tool.name: str(tool.capability_id).removeprefix("operation:")
            if str(tool.capability_id).startswith("operation:") else tool.name for tool in definitions}
        self.tool_fields = {tool.name: set((tool.input_schema or {}).get("properties", {})) |
                           {p.name for p in tool.parameters} for tool in definitions}
        self.workflow.configure_tools(self.tool_semantics.values())
        self.notice("atom_sculptor", "Authorized modelling tools checked", workflow_event="modelling_capabilities",
                    tools=self.tool_semantics)

    def protected_context(self, request, window):
        """Pin current host facts and the latest complete explicit retrieval."""
        reads = {id(c) for c in window.retrieval_context(request)}
        host_texts = self._host_static_texts | self._host_evidence_texts
        return lambda content: id(content) in reads or any(
            getattr(part, "text", None) in host_texts for part in (content.parts or []))

    def clear_host_frames(self, request, bindings):
        """Replace only this Run's unsigned derived frames, never user history."""
        from open_agent_world.plugin_api.model_runtime import signed_history
        signed = signed_history(request)
        if signed:
            return True
        host_texts = self._host_evidence_texts | self._host_static_texts
        retained = []
        for content in request.contents:
            original_parts = getattr(content, "parts", None) or []
            parts = [part for part in original_parts
                     if not (getattr(content, "role", None) == "user"
                         and getattr(part, "text", None) in host_texts
                         and not getattr(part, "function_call", None)
                         and not getattr(part, "function_response", None))]
            if len(parts) == len(original_parts):
                retained.append(content)
            elif parts:
                retained.append(content.model_copy(update={"parts": parts}) if hasattr(content, "model_copy") else
                                bindings.types.Content(role=getattr(content, "role", None), parts=parts))
        request.contents[:] = retained
        return False

    def before_model(self, role: str, request: Any, bindings: Any, output_limit: int | None) -> None:
        self._context_role = role
        self._reference_cache = None
        self._source_reference_cache = {}
        logs = getattr(self.trace, "invocations", None)
        window = getattr(self.trace, "context_windows", {}).get(role)
        if window is not None and (role == "structure_builder" or self.direct_builder and role == "atom_sculptor"):
            self.retrieval_progress.observe(self, request, window)
        if logs is not None and window is not None:
            # Scope was set by the runtime before this callback. Reissue actual
            # evidence on fresh delegations and read the native store in batches.
            native_rows = logs.records("tools")
            references = [(f"tool-call:{r.get('run_attempt', 0)}:{r['role']}:{r.get('archive_call_id', r['call_id'])}", r["role"])
                          for r in self.execution_receipts.values()]
            # Reuse native argument archives for exact saved-source reads. Only
            # advertise full source only when its bytes match the saved source;
            # a patch invocation's edits are not the current full program.
            source_candidates = {}
            for key, script in list(self.scripts.items())[-4:]:
                for row in reversed(list(native_rows.values())):
                    args = row.get("effective_arguments", row.get("arguments"))
                    if (not isinstance(args, dict) or not row.get("arguments_complete")
                            or row.get("state") != "returned" or not row.get("response_complete")):
                        continue
                    path = args.get("script_path", args.get("path"))
                    if args.get("sandbox") != key[0] or path != key[1]:
                        continue
                    field = "source" if isinstance(args.get("source"), str) else "content"
                    source = args.get(field)
                    if isinstance(source, str) and source == self.script_sources.get(key):
                        source_candidates[key] = (row, field)
                        references.append((row["id"], row["role"]))
                        break
            issued = window.issue_references(references)
            for key, (row, field) in source_candidates.items():
                if row["id"] in issued:
                    self._source_reference_cache[key] = {**issued[row["id"]], "section": "arguments",
                        "pointer": "/" + field, "version": self.scripts[key].version,
                        "reader": "read_tool_result", "max_read_chars": 8000}
            self._reference_cache = {}
            for sequence, receipt in self.execution_receipts.items():
                identity = f"tool-call:{receipt.get('run_attempt', 0)}:{receipt['role']}:{receipt.get('archive_call_id', receipt['call_id'])}"
                row = native_rows.get(identity)
                pointers = self._measurement_pointers(row, receipt) if row else {}
                if identity in issued and pointers:
                    self._reference_cache[sequence] = {**issued[identity], **pointers,
                        "execution_sequence": sequence, "reader": "read_tool_result", "source": "native tool invocation"}
        if role == "planner" and self.workflow.repeated_plan_rejections >= PLAN_REJECTION_LIMIT:
            fields = ", ".join(item["field"] for item in self.workflow.plan_issues)
            self.stop(f"Planner repeated the same unresolved plan issue {PLAN_REJECTION_LIMIT} times; invalid fields: {fields}")
        terminal = self.__dict__.get("_terminal_protocol_issue")
        closing = (role == "atom_sculptor" and terminal and terminal["progress"] == self.protocol_progress())
        if self.block_reason is not None and not closing:
            self.stop(self.block_reason)
        if (self.limits.max_run_seconds is not None
                and time.monotonic() - self.started >= self.limits.max_run_seconds):
            self.stop("run time budget reached")
        if self.limits.max_model_requests is not None and self.model_requests >= self.limits.max_model_requests:
            raise HarnessBudgetReached("model request budget reached")
        if self.limits.max_model_requests is not None and self.model_requests >= self.limits.max_model_requests - 2:
            self.closing_reason = "model request budget nearly reached"
        self.model_requests += 1
        config = getattr(request, "config", None)
        if config is not None:
            role_limit = (self.limits.coordinator_output_tokens if role == "atom_sculptor" and not self.direct_builder
                          else self.limits.specialist_output_tokens)
            from open_agent_world.plugin_api.model_runtime import apply_adk_output_limit
            apply_adk_output_limit(request, output_limit, role_limit)
        from .tool_catalog import capture_catalog
        dispatch = capture_catalog(self, role, request)
        self.workflow.prepare_request(role, request, self)
        self.actions.prepare(self, role, request, bindings)
        if dispatch is not None:
            # ADK dispatches from the original request, not the outbound copy.
            # Keep the native registry aligned with the stable declarations;
            # phase and live authorization checks still run before invocation.
            request.tools_dict.clear()
            request.tools_dict.update(dispatch)
        # This is host evidence, never a replacement for an historical call.
        # The original user input travels independently of a coordinator's paraphrase.
        if bindings is not None and isinstance(getattr(request, "contents", None), list):
            # Stable frame: identical bytes whenever its facts are unchanged, so
            # it is sent once per change instead of once per request and stays
            # prefix-cache friendly. Everything below changes turn by turn.
            static = {
                "execution_role": role,
                "original_user_request": self.original_request,
                "continuation_evidence": self.continuation,
                "turn_start_structure_selection": self.selection_snapshot,
                "authorized_tools": self.tool_semantics,
                "sandbox_python_environments": self.sandbox_environments,
            }
            if role == "structure_builder":
                from .actions import BUILDER_NATIVE_TOOLS
                static["authorized_tools"] = {name: operation for name, operation in self.tool_semantics.items()
                                              if operation in BUILDER_NATIVE_TOOLS}
            if (role == "atom_sculptor" and self.workflow.required and self.workflow.plan is None
                    and self.continuation is None):
                from .operation_request import operation_parameter_fields
                static["typed_operation_parameters"] = operation_parameter_fields()
            if role == "structure_builder" and self.workflow.routed_operation is not None:
                from .runtime import STRUCTURED_REQUEST_INSTRUCTION
                static["routed_operation"] = self.workflow.routed_operation
                static["typed_operation_instructions"] = STRUCTURED_REQUEST_INSTRUCTION
            if not self.direct_builder:
                requirements = self.workflow.requirements()
                visible_plan = [self.workflow.plan[self.workflow.index]] if role == "structure_builder" and self.workflow.plan and self.workflow.index < len(self.workflow.plan) else self.workflow.plan
                checks = {stage["id"]: stage["checks"] for stage in self.workflow.plan or []}
                if role == "structure_builder":
                    # The committed requirement IDs already own the full check
                    # text. Plans and stage indexes reference those IDs instead
                    # of sending the same acceptance text three times.
                    checks = {stage["id"]: [r["id"] for r in requirements if r["stage"] == stage["id"]]
                              for stage in self.workflow.plan or []}
                    stage_views = []
                    for stage in visible_plan or []:
                        view = {k: deepcopy(v) for k, v in stage.items() if k not in {"checks", "experiment"}}
                        view["check_ids"] = checks[stage["id"]]
                        objective = stage.get("experiment", {}).get("objective")
                        if objective is not None:
                            view["optimization_objective"] = deepcopy(objective)
                        stage_views.append(view)
                    visible_plan = stage_views
                static["modelling_plan_context"] = {
                    "plan": visible_plan,
                    "acceptance_checks": checks,
                    "current_stage": self.workflow.current, "delivery": self.workflow.delivery,
                    "assumptions": self.workflow.assumptions,
                    "plan_revision": self.workflow.plan_revision, "plan_limits": PLAN_LIMITS,
                    "review_history": self.workflow.review_history,
                    "missing_tools": self.workflow.missing_tools,
                    "requirements": requirements,
                }
                outside = self.workflow.quoted_requirements.keys() - {r["id"] for r in requirements}
                if outside:
                    static["modelling_plan_context"]["original_clauses_outside_plan"] = [
                        self.workflow.quoted_requirements[key] for key in sorted(outside)]
                if self.workflow.current == "complete" and (acceptance := self.workflow.scientific_acceptance()):
                    static["modelling_plan_context"]["scientific_acceptance"] = acceptance
                if role == "structure_builder":
                    static["modelling_plan_context"]["current_action_source"] = "working_decision.current_subtask in HOST RUN EVIDENCE; the stage goal is not the next action's required output."
                    static["modelling_plan_context"]["check_text_source"] = "requirements: each id maps to the committed check. Exact source clauses are retained through review. plan.check_ids and acceptance_checks reference these IDs; method_checks are optional diagnostics, not acceptance IDs."
            if role == "structure_builder":
                from .measurements import measurement_contract
                # Report-only graphs may have no authorized Skill reader. Keep
                # the schema inline there instead of advertising an unreadable reference.
                feedback = self.correction_feedback or {}
                reference_unavailable = ((feedback.get("read_dependency") or {}).get("file_path") ==
                    "references/measurement-contract.json" and feedback.get("role") == role)
                static["measurement_contract"] = measurement_contract(include_schema=reference_unavailable or not any(
                    name in {"read_skill", "read_skills"} for name in self.tool_semantics.values()))
                if self.steps.helper_module:
                    static["modelling_io"] = self.steps.helper_contract()
                if "modelling_plan_context" in static:
                    static["modelling_plan_context"]["review_history"] = [
                        {k: row[k][:800] if isinstance(row[k], str) else row[k]
                         for k in ("plan_revision", "reason", "stage", "execution_sequence", "script_path", "script_version") if k in row}
                        for row in self.workflow.review_history]
            static["authorized_tools_scope"] = "Role-scoped native authorization map, not the currently callable list; composite tools are separate. Use this request's actual tool declarations. Document delivery tools open after the build checkpoint completes."
            static_text = ("HOST STABLE CONTEXT (not a tool invocation). Committed request, resources "
                           "and plan; one current copy in working history, retained unchanged until "
                           "its facts change. Each API request still includes this frame. "
                           "Delegation advice and derived assumptions must not add user "
                           "constraints.\n" + json.dumps(static, ensure_ascii=False, sort_keys=True))
            view = self.workflow.snapshot(execution_focus=role == "structure_builder")
            view["dependency_registry"] = self.workflow.dependency_registry(self)
            if role == "structure_builder" and not self.direct_builder:
                # The stable frame already carries every stage's checks and the
                # committed assumptions; keep only phase state in this view.
                for key in ("plan", "acceptance_checks", "assumptions", "plan_limits", "missing_tools"):
                    view.pop(key, None)
            snapshot = {
                "execution_role": role,
                "run_budget": {"request_limit": self.limits.max_model_requests, "requests_used": self.model_requests,
                               "closing_reason": self.closing_reason},
                "scripts": [vars(item) for item in list(self.scripts.values())[-4:]],
                "current_saved_source": self._current_source_head(role),
                "document_import_revisions": self.imports,
                "document_confirmations": self.confirmed,
                "delivery_issue": self.delivery_issue,
                "unknown_imports": self.delivery_uncertainty,
                "file_validation_and_exports": list(self.outputs.values())[-4:],
                "file_receipt_issues": list(self.receipt_issues.values())[-4:],
                "output_limit_recoveries": self.output_recoveries,
                "output_budget": {"selected_model_limit": output_limit,
                    "coordinator_limit": self.limits.coordinator_output_tokens,
                    "specialist_limit": self.limits.specialist_output_tokens,
                    "recovered_action_limit": self.limits.recovered_action_output_tokens,
                    "effective_request_limit": getattr(config, "max_output_tokens", None)},
                "modelling_workflow": view,
                "execution_steps": self.steps.snapshot(),
                "current_experiment": self.current_experiment(compact=True), "correction_feedback": self.correction_feedback,
                "execution_action": {**self.actions.snapshot(),
                    "initial_plan_required": self.workflow.required and self.workflow.plan is None,
                    "required_previous_assessment": self.working_decision()["current_subtask"]["required_previous_assessment"]},
                "time_budget": self.time_budget(),
                "experiment_observations": [{k: row[k][:400] if isinstance(row[k], str) else row[k]
                    for k in ("execution_sequence", "outcome", "next_step", "plan_revision") if k in row}
                    for row in list(self.experiment_observations.values())[-3:]],
                "artifact_handoffs": list(self.artifact_handoffs.values())[-8:],
                "working_decision": self.working_decision(),
                "requirement_coverage": self.workflow.requirement_coverage(self),
            }
            if role == "atom_sculptor":
                deliveries = self.confirmed_deliveries()
                if deliveries:
                    snapshot["confirmed_deliveries"] = deliveries
                if self.workflow.current == "complete":
                    snapshot["saved_workspace_files"] = self.saved_file_receipts()
            snapshot["output_budget"].update(self.output_budget())
            if snapshot["correction_feedback"]:
                snapshot["correction_feedback"] = {k: v for k,v in snapshot["correction_feedback"].items()
                                                   if k != "current_experiment"}
            # Use native request accounting for the protected working set. A
            # full saved source must not crowd out an explicit retrieval or
            # leave no room for the existing compaction checkpoint.
            if window is not None and window.budget.known and snapshot.get("current_saved_source"):
                from backend.agents.request_window import input_capacity, request_usage
                def working_request():
                    frames = [bindings.types.Content(role="user", parts=[bindings.types.Part.from_text(text=value)])
                              for value in (static_text, json.dumps(snapshot, ensure_ascii=False))]
                    return request.model_copy(update={"contents": [*request.contents[:1], *window.retrieval_context(request), *frames]})
                projected = working_request()
                capacity = input_capacity(projected, window.budget)
                current = snapshot["current_saved_source"]
                identity = (role, current["sandbox"], current["path"], current["version"], capacity)
                if (identity in self._excerpt_source_versions or capacity is not None and
                        request_usage(projected)["estimated_input_tokens"] > min(capacity, window.budget.input)):
                    self._excerpt_source_versions.add(identity)
                    snapshot["current_saved_source"] = self._current_source_head(role, limit=800)
            text = ("HOST RUN EVIDENCE (not a tool invocation). Current receipts and state; "
                    "the stable frame retains the request and plan. Tool declarations specify "
                    "what is callable now. Advisory signals do not replace model decisions.\n" + json.dumps(snapshot, ensure_ascii=False))
            # Recovery invokes this callback on the same request. Replace only
            # snapshots actually emitted by this Run, never user text or receipts.
            signed = self.clear_host_frames(request, bindings)
            self._host_static_texts.add(static_text)
            if not any(getattr(part, "text", None) == static_text
                       for content in request.contents
                       for part in (getattr(content, "parts", None) or ())):
                # The stable frame sits directly after the opening turn (the
                # delegation or user request) and before settled history.
                position = len(request.contents) if signed else 1 if request.contents else 0
                request.contents.insert(position, bindings.types.Content(
                    role="user", parts=[bindings.types.Part.from_text(text=static_text)]))
            self._host_evidence_texts.add(text)
            request.contents.append(bindings.types.Content(
                role="user", parts=[bindings.types.Part.from_text(text=text)]))

    def _current_source_head(self, role: str, limit: int | None = None) -> dict[str, Any] | None:
        """Expose the newest saved script's head so native exact edits are possible
        without a model turn spent re-reading the file. Native exact text matching stays authoritative."""
        if (role != "structure_builder" and not (self.direct_builder and role == "atom_sculptor")) or not self.scripts:
            return None
        key = self.current_script_key or next(reversed(self.scripts))
        source = self.script_sources.get(key)
        if not source:
            return None
        item = self.scripts[key]
        import re
        lines = source.splitlines(keepends=True)
        matches = re.findall(r'File "[^"\n]*' + re.escape(key[1]) + r'", line (\d+)', self.execution_observations.get(key, ""))
        error_line = int(matches[-1]) if matches else None
        start = max(0, error_line - 5) if error_line else 0
        excerpt = "".join(lines[start:start + 9])[:2400] if error_line else source[:limit]
        issues = self.measurement_issues.get(item.execution_sequence, [])
        producer_line = None
        if issues and not error_line:
            import ast
            # Select existing source only; never execute it or invent a repair.
            # A rejected leaf may be produced dynamically, so follow the data
            # field's assigned variable back to its builder when possible.
            parts = str(issues[0].get("pointer", "")).split("/")[2:]
            fields = [p.replace("~1", "/").replace("~0", "~") for p in parts]
            legacy_fields = str(issues[0].get("field", "")).split(".")
            field = fields[0] if fields else legacy_fields[1] if len(legacy_fields) > 1 else ""
            try:
                nodes = list(ast.walk(ast.parse(source)))
                names = [fields[-1], field] if fields else [field]
                for name in names:
                    found = next(((node, value) for node in nodes if isinstance(node, ast.Dict)
                        for key_node, value in zip(node.keys, node.values)
                        if isinstance(key_node, ast.Constant) and key_node.value == name), None)
                    if found:
                        node, value = found
                        producer_line = value.lineno
                        if isinstance(value, ast.Name):
                            assignment = next((n for n in nodes if isinstance(n, ast.Assign)
                                and any(isinstance(t, ast.Name) and t.id == value.id for t in n.targets)), None)
                            if assignment:
                                producer_line = assignment.lineno
                        break
            except (SyntaxError, ValueError, RecursionError):
                pass  # The ordinary source head remains a truthful fallback.
            if producer_line:
                start = max(0, producer_line - 4)
                excerpt = "".join(lines[start:start + 24])[:2400]
        result = {"sandbox": key[0], "path": key[1], "version": item.version,
                "source_chars": len(source), "source_head": source[:limit],
                "reader": {"tool": "read_modelling_source", "paging": "offset/limit in characters; or start_line/end_line, source query, Python symbol. Returns raw text with line positions and version."},
                "error_line": error_line, "excerpt_start_line": start + 1}
        reference = self._source_reference_cache.get(key)
        if reference and reference["version"] == item.version:
            result["source_reference"] = deepcopy(reference)
        if producer_line:
            result.update(excerpt_reason="measurement_contract", producer_line=producer_line)
        if excerpt != result["source_head"]:
            result["source_excerpt"] = excerpt
        else:
            result["excerpt_source"] = "source_head"
        return result

    @staticmethod
    def _stdout_objective(stdout):
        from .measurements import parse_measurements
        report, _ = parse_measurements(stdout)
        return report.get("objective") if report else None

    def after_model(self, response: Any) -> None:
        if getattr(response, "partial", False):
            return
        usage = getattr(response, "usage_metadata", None)
        count = getattr(usage, "candidates_token_count", None)
        if type(count) is int and count > 0:
            self.output_tokens += count
        reasoning = getattr(usage, "thoughts_token_count", None)
        if type(reasoning) is int and reasoning >= 0:
            self.reasoning_tokens = (self.reasoning_tokens or 0) + reasoning

    def tool_callbacks(self, role: str) -> dict[str, Any]:
        normalized_calls = {}

        async def before_tool(tool: Any, args: Any, tool_context: Any):
            if not isinstance(args, Mapping):
                return None
            name = self.semantic_tool(getattr(tool, "name", ""))
            rejected = self.actions.rejected_call(role, getattr(tool, "name", ""),
                getattr(tool_context, "function_call_id", None))
            if rejected is not None:
                self.record_rejection(role, getattr(tool, "name", name), args, rejected)
                return rejected
            if self.__dict__.get("_host_handoff_calls", {}).get(getattr(tool_context, "function_call_id", None)) == (role, args.get("result")):
                return None  # Only this host-generated native finish bypasses protocol validation.
            if name == "finish_task" and role == "planner" and set(args) - {"result"}:
                self.workflow.plan_issues = [{"field": "finish_task.result." + key,
                    "message": "Place plan fields inside result, not beside it."} for key in sorted(set(args) - {"result"})]
                self.workflow.record_plan_rejection()
                return {"ok": False, "error": {"code": "plan_arguments", "kind": "argument_validation",
                    "message": "finish_task accepts only result. Place assumptions inside result.assumptions, alongside status/delivery/stages.",
                    "fields": sorted(set(args) - {"result"}), "retry_tool": "finish_task"}}
            from .execution_steps import workflow_argument_error, normalize_repair_arguments
            moves, conflict = normalize_repair_arguments(name, args, evidence=self)
            if conflict:
                self.record_rejection(role, name, args, conflict)
                return conflict
            if moves:
                normalized_calls[getattr(tool_context, "function_call_id", None)] = {"moved_fields": moves}
            rejected_arguments = workflow_argument_error(name, args, evidence=self)
            if rejected_arguments:
                if "requirement_updates" in moves:
                    error = rejected_arguments["error"]
                    error["remove_fields"] = ["requirement_updates"]
                    error["retry_arguments"] = deepcopy(args)
                    error["message"] += " Omit requirement_updates on retry; it was ignored and no classification was recorded. Supply the listed missing fields; do not switch to refine to repair this call."
                self.record_rejection(role, name, args, rejected_arguments)
                return rejected_arguments
            if name == "read_tool_result":
                invocation = args.get("invocation_id")
                if isinstance(invocation, str) and invocation:
                    matches = [seq for seq, row in self.execution_receipts.items()
                               if row.get("command_id") == invocation]
                    if len(matches) == 1:
                        reference = self.measurement_reference(matches[0], role=role)
                        if reference.get("invocation_id"):
                            pointer = reference["pointer"]
                            requested = args.get("pointer", "")
                            prefix = "/oaw_measurements/values"
                            if reference.get("values_pointer") and isinstance(requested, str) and (
                                    requested == prefix or requested.startswith(prefix + "/")):
                                pointer = reference["values_pointer"] + requested[len(prefix):]
                            elif requested == "/stderr":
                                pointer = reference["pointer"].removesuffix("/stdout") + "/stderr"
                            elif args.get("section") == "arguments" or requested not in ("", "/stdout"):
                                pointer = requested
                            retry = {**args, "invocation_id": reference["invocation_id"], "pointer": pointer}
                            return {"ok": False, "error": {"code": "tool_result_reference",
                                "kind": "argument_validation", "command_dispatched": False,
                                "message": "This is a Sandbox command ID. Retry with the issued archive invocation ID and pointer.",
                                "retry_arguments": retry}}
                return None  # Scoped native reader validates Run/role/reference.
            if name == "read_modelling_source":
                return None
            from .execution_steps import STEP_TOOL_MODES, normalize_step_arguments
            actual_name = getattr(tool, "name", "")
            normalized = normalize_step_arguments(actual_name, args)
            verified = self._verified_execution_inputs.get(getattr(tool_context, "function_call_id", None))
            blocked = self.workflow.before_tool(role, name, args, self,
                input_paths=[a["path"] for a in verified["input_artifacts"]] if verified is not None else None)
            if blocked is not None:
                if name == "finish_task" and role in {"structure_builder", "planner"} and isinstance(args.get("result"), (str, Mapping)):
                    code = blocked.get("error", {}).get("code")
                    if any(row.get("role") == role and row.get("tool") == name and row.get("code") == code
                           and row.get("feedback_offered") and row.get("arguments") == args
                           and row.get("plan_revision") == self.workflow.plan_revision and row.get("stage") == self.workflow.current
                           and row.get("execution_sequence") == self.execution_sequence for row in self._rejected_actions.values()):
                        args["result"] = self.protocol_handoff_result(role, getattr(tool_context, "function_call_id", None),
                            {"role":role,"tool":name,"code":code,"message":blocked["error"]["message"]})
                        self.notice(role, "Returned invalid specialist handoff through native finish_task", workflow_event="specialist_handoff_fallback", error_code=code)
                        return None
                if normalized:
                    blocked["normalized_arguments"] = {"ignored_fields": normalized}
                self.steps.retain_target_rejection(self, getattr(tool, "name", name), args, blocked)
                self.record_rejection(role, name, args, blocked)
                return blocked
            if actual_name in STEP_TOOL_MODES:
                from .execution_steps import argument_error, fill_step_fields
                fill_step_fields(self, args)
                if actual_name == "run_modelling_step" and self.workflow.required and self.workflow.plan is None:
                    from .execution_steps import initial_step_schema
                    rejected = argument_error(actual_name, args, initial_step_schema())
                else:
                    rejected = argument_error(actual_name, args)
                if rejected:
                    if normalized:
                        rejected["normalized_arguments"] = {"ignored_fields": normalized}
                    self.steps.retain_target_rejection(self, actual_name, args, rejected)
                    self.record_rejection(role, actual_name, args, rejected)
                    return rejected
                if normalized:
                    normalized_calls.setdefault(getattr(tool_context, "function_call_id", None), {})["ignored_fields"] = normalized
                self.steps.argument_issue = None
                self.steps.argument_failures = 0
            if name == "finish_task" and isinstance(args.get("result"), Mapping):
                # ADK's real finish tool expects a string. Serialize only after
                # workflow validation, for successful and blocked reports too.
                args["result"] = json.dumps(args["result"], ensure_ascii=False, separators=(",", ":"))
            sandbox = str(args.get("sandbox", ""))
            call_id = str(getattr(tool_context, "function_call_id", ""))
            target = str(args.get("target", ""))
            if name in {"import_atom_structure_file", "replace_atom_structure"} and target in self.delivery_uncertainty:
                return {"ok": False, "error": {"code": "delivery_import_unknown", "message":
                    "An earlier structure write has no confirmed outcome. Inspect native receipts and the live document before another write.",
                    "pending": self.delivery_uncertainty[target]}}
            if name == "import_atom_structure_file":
                exported = self.outputs.get((sandbox, posixpath.normpath(str(args.get("file_name", "")))))
                issue = self.receipt_issues.get((sandbox, posixpath.normpath(str(args.get("file_name", "")))), {})
                generated = any(key[0] == sandbox for key in self.scripts) or exported is not None or bool(issue)
                build = next((row for row in self.workflow.checkpoints if row["stage"] == "build"), {})
                selected = build.get("selected_candidate")
                if selected and (
                        sandbox != selected["sandbox"] or not exported
                        or exported.get("source_version_id") != selected["version_id"]):
                    return self.workflow.error("delivery_candidate", "Convert the independently validated version selected at build before importing.")
                if generated and (not exported or exported["phase"] != "exported"):
                    return {"ok": False, "error": {"code": "independent_validation_required", "message":
                        "Generated output has no independent validation/conversion receipt for this file. "
                        "Run the authorized structure_inspect Skill with run_skill_script, then convert that "
                        "same validated file before importing. Copied scripts and arbitrary stdout are not trusted receipts.",
                        "receipt_issue": issue or {"reason": "missing_conversion_receipt"}}}
            if name == "write_sandbox_text_file":
                key = (sandbox, posixpath.normpath(str(args.get("path", ""))))
                if not key[1].endswith(".py"):
                    return None
                if isinstance(args.get("content"), str) and not args["content"].strip():
                    return {"ok": False, "error": {"code": "empty_script", "message": "Save a runnable probe, not an empty Python file."}}
                item = self.scripts.get(key)
                # Reuse the native overwrite flag for a Run-owned saved script.
                if item and isinstance(args.get("content"), str):
                    if "overwrite" not in args:
                        args["overwrite"] = True
                running = any(key == k for group in [*self.pending.values(), *self.executions.values()] for k, _ in group)
                if running:
                    return {"ok": False, "error": {
                        "code": "execution_required", "message":
                        f"{key[1]} already contains real source. " +
                        ("Its command is still running; collect its result before editing."
                         if running else "Execute the saved script and inspect exit_code/stdout/stderr before rewriting."),
                    }}
            if name == "execute_command":
                argv = args.get("argv", [])
                source = inline_python(argv)
                measuring = self.actions.enabled(self, role) and self.workflow.current in {"probe", "build"}
                if measuring and self.workflow.current == "probe" and not self.scripts and source is None:
                    return self.workflow.error("input_measurement_required", "Before a saved probe exists, use "
                        "direct python3 -c for one small input measurement, or save the probe file. "
                        "Shell wrappers and unrelated scripts are not input-measurement receipts.")
                if measuring and source is not None:
                    if self.scripts:
                        return self.workflow.error("saved_probe_required", "Execute the saved experiment file; "
                            "an inline command cannot replace its execution receipt.")
                    if not source.strip():
                        return self.workflow.error("inline_probe_size", "Supply nonempty Python or save an experiment script.")
                    if (self.actions.inline_attempts >= self.limits.inline_probe_limit
                            or len(source) > self.limits.inline_probe_chars):
                        self.notice(role, "Consider a saved experiment script for reusable input checks; inline results do not complete a saved-script checkpoint.",
                            workflow_event="inline_probe_advisory", advisory=True)
                    self.actions.inline_attempts += 1
                    source_key = (sandbox, source)
                    self.inline_source_versions.setdefault(source_key, len(self.inline_source_versions) + 1)
                    self.inline_executions[call_id] = {"sandbox": sandbox,
                        "source_version": self.inline_source_versions[source_key], "stage": self.workflow.current}
                if isinstance(argv, (list, tuple)):
                    # Match an actual direct Python file invocation, not wc/cat,
                    # a shell string, python -c/-m, or an unrelated probe.
                    from open_agent_world.plugin_api.sandbox import python_entrypoint
                    entry = python_entrypoint(argv)
                    if entry and entry[0] == "script":
                        index = entry[2] - 1
                        path = posixpath.normpath(entry[1])
                        item = self.scripts.get((sandbox, path))
                        if item:
                            if (self.actions.enabled(self, role)
                                    and "timeout_seconds" in self.tool_fields.get(getattr(tool, "name", ""), set())
                                    and "timeout_seconds" not in args):
                                remaining = self.remaining_seconds
                                args["timeout_seconds"] = (self.limits.script_execution_seconds if remaining is None
                                                           else min(self.limits.script_execution_seconds, remaining))
                                self.notice(role, f"Saved script uses command deadline {args['timeout_seconds']:.1f}s",
                                    workflow_event="modelling_command_deadline", path=path, sandbox=sandbox,
                                    command_deadline_seconds=args["timeout_seconds"])
                            previous = self.last_execution_inputs.get((sandbox, path))
                            verified = self._verified_execution_inputs.pop(call_id, None)
                            inputs = {"version": item.version, "argv": verified["argv"] if verified else list(argv[index + 1:]),
                                      "environment_revision": self.environment_revisions.get(sandbox, 0),
                                      "input_artifacts": verified["input_artifacts"] if verified else []}
                            if previous and previous["exit_code"] != 0 and not (verified and verified.get("repeat_purpose")) and all(previous.get(k, [] if k == "input_artifacts" else None) == v for k, v in inputs.items()):
                                return self.workflow.error("step_unchanged_failure", "The last failed source, arguments and environment are unchanged; patch or request review.")
                            self.execution_inputs[call_id] = inputs
                            self.executions[call_id] = [((sandbox, path), item.version)]
            if name in {"import_atom_structure_file", "replace_atom_structure"}:
                # Mark before dispatch, after all host rejections. Cancellation
                # or a lost response can follow a committed document mutation.
                self.delivery_uncertainty[str(args.get("target", ""))] = {
                    "call_id": call_id, "sandbox": sandbox, "file": args.get("file_name"),
                    "expected_revision": args.get("expected_revision")}
            return None

        async def after_tool(tool: Any, args: Any, tool_context: Any, tool_response: Any):
            if not isinstance(args, Mapping):
                return None
            normalized = normalized_calls.pop(getattr(tool_context, "function_call_id", None), None)
            if normalized and isinstance(tool_response, dict):
                tool_response["normalized_arguments"] = normalized
                if "requirement_updates" in normalized.get("moved_fields", {}):
                    error = tool_response.get("error")
                    if isinstance(error, dict):
                        error["remove_fields"] = ["requirement_updates"]
                        error.setdefault("retry_arguments", deepcopy(args))
                        if "Omit requirement_updates" not in error.get("message", ""):
                            error["message"] = error.get("message", "") + " Omit requirement_updates on retry; it was ignored and no requirement or check changed."
            name = self.semantic_tool(getattr(tool, "name", ""))
            if name == "finish_task":
                previous_revision = self.workflow.plan_revision
                previous_review = self.workflow.review_request
                previous_subtasks = len(self.workflow.subtask_history)
                local_handoff = self.__dict__.get("_host_handoff_calls", {}).pop(getattr(tool_context, "function_call_id", None), None) == (role, args.get("result"))
                self.workflow.observe_finish(role, args, tool_response, evidence=self, local_handoff=local_handoff)
                if (role in {"planner", "structure_builder", "materials_project"}
                        and (tool_response == "Task completed." or isinstance(tool_response, Mapping)
                             and tool_response.get("result") == "Task completed.")):
                    # ADK task mode snapshots the original FC before before_tool
                    # normalization. Retain the actually accepted output for the
                    # parent's native task-tool response adapter.
                    value = args.get("result")
                    if isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except (TypeError, ValueError):
                            pass
                    parent_call = self.__dict__.get("_delegation_ids", {}).get(role)
                    if parent_call:
                        self.__dict__.setdefault("_accepted_delegations", {})[parent_call] = (role, deepcopy(value))
                if previous_subtasks != len(self.workflow.subtask_history):
                    self.correction_feedback = None
                    self.notice(role, "Measured local checkpoint returned; continue the workflow", workflow_event="modelling_subtask",
                                **self.workflow.subtask_history[-1])
                if previous_revision != self.workflow.plan_revision:
                    self.correction_feedback = None
                    self.notice(role, "Planner plan accepted · current stage=" + self.workflow.current,
                                workflow_event="modelling_plan", stage="planned", plan_revision=self.workflow.plan_revision)
                if previous_review is None and self.workflow.review_request is not None:
                    self.notice(role, "Measured plan review requested · returning to coordinator and Planner",
                                workflow_event="modelling_plan_review", stage=self.workflow.current,
                                plan_revision=self.workflow.plan_revision)
            result = _payload(tool_response)
            if (role == "planner" and name in {"write_tasks", "update_task_progress", "control_task_execution"}
                    and result and not result.get("error") and result.get("ok") is not False):
                self.workflow.task_board_used = True
            sandbox = str(args.get("sandbox", ""))
            call_id = str(getattr(tool_context, "function_call_id", ""))
            if name == "wait_sandbox_operation" and args.get("operation_id"):
                returned_id = result.get("operation_id")
                if ((returned_id is not None or result.get("status") == "running")
                        and returned_id != args["operation_id"]):
                    # The native collector also rejects this response. Do not
                    # apply a different operation's writes or consume this one.
                    return None
            if name in {"inspect_sandbox", "start_sandbox"} and isinstance(result.get("state"), str):
                self.actions.sandbox_states[sandbox] = result["state"]
                self.actions.sandbox_contexts[sandbox] = {**self.actions.sandbox_contexts.get(sandbox, {}),
                    **{key: result[key] for key in ("state", "runtime_id", "platform", "shell", "workspace",
                       "task_workspace", "file_paths", "resources_path", "network_enabled", "shared_input_count") if key in result}}

            if name in {"inspect_sandbox", "start_sandbox", "install_python_packages"} and isinstance(result.get("python_environment"), dict):
                self.sandbox_environments[sandbox] = dict(result["python_environment"])
            # Different commands in one Sandbox are different dependencies.
            # Compare stable exit/error evidence, never command IDs or timing.
            operation_args = {key: args.get(key) for key in ("argv", "skill", "script", "script_path", "operation_id", "path", "file_name",
                              "expected_revision")
                              if key in args}
            if sandbox:
                operation_args["environment_revision"] = self.environment_revisions.get(sandbox, 0)
            proposed = args.get("source", args.get("content"))
            if isinstance(proposed, str):
                operation_args["proposed_source_chars"] = len(proposed)
            dependency = (name, sandbox or str(args.get("target") or ""),
                          json.dumps(operation_args, sort_keys=True, default=str))
            error = tool_response.get("error") if isinstance(tool_response, Mapping) else None
            if isinstance(error, Mapping):
                if error.get("command_dispatched") is False:
                    self.executions.pop(call_id, None)
                    operation = str(tool_response.get("operation_id") or args.get("operation_id") or "")
                    self.pending.pop(operation, None)
                if error.get("type") == "SandboxPreparationError" and sandbox:
                    previous = self.sandbox_environments.get(sandbox, {})
                    dependencies = {**previous.get("dependencies", {}), "ready": False,
                                    "state": "failed", "error": error.get("message")}
                    self.sandbox_environments[sandbox] = {**previous, "ready": False, "preparing": False,
                                                         "dependencies": dependencies}
                # Typed tools can reject inside their implementation, after the
                # pre-dispatch callback. Give those definite host rejections
                # the same corrective-feedback policy as pre-dispatch rejects.
                self.steps.retain_target_rejection(self, getattr(tool, "name", name), args, tool_response)
                self.record_rejection(role, getattr(tool, "name", name), args, tool_response)
            if not error and isinstance(result.get("exit_code"), int) and result["exit_code"] != 0:
                error = {"exit_code": result["exit_code"], "stderr": result.get("stderr", "")}
                if not error["stderr"]:
                    error["stdout"] = result.get("stdout", "")
            step = tool_response.get("step", {}) if isinstance(tool_response, Mapping) else {}
            if not isinstance(step, Mapping):
                step = {}
            recoverable_script = bool((isinstance(error, Mapping) and error.get("code") in {
                "unchanged_delivery_check", "unchanged_delivery_mode"} and tool_response.get("no_new_evidence")) or (name == "run_modelling_step" and step.get("command_id")) or
                (name == "run_delivery_step" and (tool_response.get("no_new_evidence")
                 or isinstance(tool_response.get("execution"), Mapping) and tool_response["execution"].get("command_id"))) or self.executions.get(call_id) or
                (name == "wait_sandbox_operation" and self.pending.get(str(args.get("operation_id", "")))))
            parameter_error = isinstance(error, Mapping) and error.get("kind") == "argument_validation"
            host_rejection = isinstance(error, Mapping) and error.get("kind") in {
                "workflow_state", "step_contract", "execution_unknown", "plan_review", "workflow_blocked"}
            read_dependency = {key: deepcopy(args[key]) for key in (
                "sandbox", "target", "toolbox", "skill_id", "file_path", "path", "script_path",
                "file_name", "invocation_id", "resource_id", "node_id", "file")
                if key in args and args[key] is not None} if name in READ_DEPENDENCIES else None
            if error:
                # Only host-created rejection kinds bypass dependency counting.
                # Real native failures retain their existing bounded policy.
                kind = error.get("kind", "native_dependency") if isinstance(error, Mapping) else "native_dependency"
                self.correction_feedback = {"role": role, "tool": getattr(tool, "name", name), "kind": kind,
                    "plan_revision": self.workflow.plan_revision,
                    "code": error.get("code") if isinstance(error, Mapping) else None,
                    "message": str(error.get("message", error) if isinstance(error, Mapping) else error)[:1600],
                    "command_dispatched": error.get("command_dispatched") if isinstance(error, Mapping) else None,
                    "current_experiment": self.current_experiment(), "call_id": call_id}
                if isinstance(error, Mapping):
                    for field in ("required_fields", "missing_fields", "retry_arguments", "remove_fields"):
                        if field in error:
                            self.correction_feedback[field] = deepcopy(error[field])
                if isinstance(error, Mapping) and error.get("recovery"):
                    self.correction_feedback["recovery"] = deepcopy(error["recovery"])
                if read_dependency is not None:
                    self.correction_feedback["read_dependency"] = read_dependency
                if host_rejection:
                    self.correction_feedback.update({k: deepcopy(error[k]) for k in
                        ("field", "expected_script_path", "actual_script_path", "issues", "actual_file", "structure_path", "sandbox", "correction", "flag_sources", "recorded_outcome", "execution_sequence") if k in error})
                if host_rejection and isinstance(error, dict):
                    action = ("Collect native execution receipts without replaying unknown commands." if kind == "execution_unknown"
                              else "Return finish_task result with status=needs_plan_review and reason describing the measured contradiction; retain this execution." if kind == "plan_review"
                              else "Return finish_task status=blocked with saved artifacts and unmet checks." if kind == "workflow_blocked"
                              else "Align the listed receipt/fields with host state, then take the next bounded action. "
                                "Recorded assessments are reused by modelling tools; omit previous_assessment after observe. "
                                "Do not change the scientific plan to repair a protocol rejection.")
                    recovery = error.setdefault("recovery", {})
                    recovery["current_experiment"] = self.current_experiment()
                    recovery.setdefault("next_action", str(error.get("message")) if error.get("code") == "delivery_arguments" else action)
            elif tool_response and isinstance(tool_response, Mapping) and tool_response.get("ok") is not False:
                feedback = self.correction_feedback
                prior_read = feedback.get("read_dependency") if feedback else None
                resolved_read = bool(prior_read and feedback.get("role") == role
                    and feedback.get("plan_revision") == self.workflow.plan_revision
                    and self.semantic_tool(feedback["tool"]) == name
                    and feedback.get("kind") not in {"execution_unknown", "plan_review", "workflow_blocked"}
                    and read_dependency is not None
                    and all(read_dependency.get(key) == value for key, value in prior_read.items()))
                # A corrected read may add a previously missing selector. Page
                # sizes and representation flags do not identify the resource.
                # Unrelated reads still cannot erase unresolved modelling facts.
                if name not in READ_DEPENDENCIES or resolved_read:
                    self.correction_feedback = None
            if parameter_error and name == "run_modelling_step":
                identity = (getattr(tool, "name", name), args.get("sandbox"),
                            posixpath.normpath(args["script_path"]) if isinstance(args.get("script_path"), str)
                            else repr(args.get("script_path")),
                            self.workflow.plan_revision, tuple(sorted(error.get("fields", []))))
                previous = self.steps.argument_issue or {}
                self.steps.argument_failures = (self.steps.argument_failures + 1
                    if previous.get("failure_identity") == identity else 1)
                self.steps.argument_issue = {**dict(error), "failure_identity": identity}
                self.notice(role, "Modelling argument rejected; no native work dispatched",
                    workflow_event="modelling_argument_error", **self.steps.argument_issue,
                    attempts=self.steps.argument_failures)
                # record_rejection owns the single feedback-confirmed recovery
                # window and native specialist handoff for all protocol errors.
            elif name == "run_modelling_step" and result.get("step"):
                self.steps.argument_failures = 0
                self.steps.argument_issue = None
            if error and not parameter_error and not host_rejection and name not in READ_DEPENDENCIES:
                # A usage error on an informational reader (wrong path, bad
                # offset) is guidance for the next call, not a failing
                # dependency; it must never trip the repeated-error fuse.
                fingerprint = json.dumps(error, sort_keys=True, default=str)
                previous = self.failures.get(dependency)
                count = previous[1]+1 if previous and previous[0] == fingerprint else 1
                self.failures[dependency] = (fingerprint, count)
                if count >= self.limits.repeated_error_limit and not recoverable_script:
                    self.block_reason = f"{name} repeatedly returned the same dependency error ({count} attempts)"
                    self.notice(role, f"Blocked · {name} returned the same error {count} times", stage="blocked")
            elif result and not error:
                self.failures.pop(dependency, None)
            if name in {"start_sandbox", "install_python_packages"} and result and not error:
                self.environment_revisions[sandbox] = self.environment_revisions.get(sandbox, 0) + 1
            written = result.get("written")
            if name == "write_sandbox_text_file" and isinstance(written, int) and written > 0:
                path = posixpath.normpath(str(args.get("path", "")))
                self._invalidate_file(sandbox, path, "file_written")
                self.artifact_handoffs.pop((sandbox, path), None)
                if path.endswith(".py"):
                    key = (sandbox, path)
                    previous = self.scripts.get(key)
                    old_source = self.script_sources.get(key)
                    cached = args.get("content")
                    if not isinstance(cached, str):
                        cached = None
                        if old_source is not None and args.get("edits"):
                            from open_agent_world.plugin_api.sandbox import apply_text_edits
                            from open_agent_world.plugin_api.sandbox import SandboxValidationError
                            try:
                                cached = apply_text_edits(old_source.encode(), args["edits"]).decode()
                            except (ValueError, SandboxValidationError):
                                pass
                    changed = cached is None or cached != old_source
                    item = ScriptEvidence(sandbox, path,
                        version=previous.version + int(changed) if previous else 1,
                        unexecuted_writes=previous.unexecuted_writes + 1 if previous else 1)
                    self.scripts[key] = item
                    self.current_script_key = key
                    if cached is not None:
                        self.script_sources[key] = cached
                    else:
                        self.script_sources.pop(key, None)
                    self.notice(role, f"Script saved · {path}; execution not yet verified",
                                stage="written", path=path, sandbox=sandbox, version=item.version, call_id=call_id)
            # Apply writes before interpreting this same command's receipts.
            # A waited Skill may both save a file and vouch for that new file.
            if name in {"execute_command", "run_skill_script", "wait_sandbox_operation"}:
                for saved in result.get("saved_outputs", ()):
                    saved_path = saved.get("path")
                    if isinstance(saved_path, str):
                        path = posixpath.normpath(saved_path)
                        if not self._reuse_file_validation(sandbox, path, saved):
                            self._invalidate_file(sandbox, path, "native_command_output")
                        self.artifact_handoffs.pop((sandbox, path), None)
            skill_args = args if name == "run_skill_script" else None
            if name == "wait_sandbox_operation":
                skill_args = self.skill_operations.get(str(args.get("operation_id", "")))
            if skill_args is not None:
                op = str(result.get("operation_id") or args.get("operation_id") or "")
                if result.get("status") == "running" and op:
                    self.skill_operations[op] = dict(skill_args)
                elif "exit_code" in result:
                    self.skill_operations.pop(op, None)
                    self._observe_skill(role, skill_args, result)
            measurement = self.inline_executions.pop(call_id, None)
            if name == "wait_sandbox_operation":
                measurement = self.inline_pending.pop(str(args.get("operation_id", "")), None)
            if measurement is not None:
                operation = str(result.get("operation_id") or result.get("command_id") or args.get("operation_id") or "")
                if result.get("status") == "running" and operation:
                    self.inline_pending[operation] = measurement
                else:
                    exit_code = result.get("exit_code")
                    stdout = str(result.get("stdout", "") or "")
                    stderr = str(result.get("stderr", "") or tool_response.get("error", "") or "") if isinstance(tool_response, Mapping) else ""
                    observation = {key: measurement[key] for key in ("sandbox", "source_version")}
                    observation.update({"command_id": result.get("command_id") or operation or None,
                        "stage": measurement.get("stage"),
                        "exit_code": exit_code if type(exit_code) is int else None,
                        "stdout": stdout[:1000], "stderr": stderr[:1000]})
                    for key, text in (("stdout", stdout), ("stderr", stderr)):
                        observation[key + "_chars"] = len(text)
                        observation[key + "_truncated"] = len(text) > 1000
                    observation["evidence_kind"] = "exploratory_command_output_not_scientifically_validated"
                    observation["result_reference"] = _command_result_reference(sandbox, observation["command_id"])
                    self.actions.inline_measurements.append(observation)
                    if type(exit_code) is int and exit_code == 0:
                        self.actions.successful_measurements.add((measurement["sandbox"], measurement["source_version"]))
                    self.notice(role, "Inline measurement returned; subsequent experiments use a saved script",
                        workflow_event="inline_measurement", **observation)
            group = self.executions.pop(call_id, [])
            operation = str(result.get("operation_id") or result.get("command_id") or "")
            if name == "wait_sandbox_operation":
                operation = str(args.get("operation_id") or operation)
                group = self.pending.get(operation, [])
            if group and result.get("status") == "running":
                self.pending[operation] = group
                if call_id in self.execution_inputs:
                    self.execution_inputs[operation] = self.execution_inputs.pop(call_id)
            if group and isinstance(result.get("exit_code"), int):
                self.pending.pop(operation, None)
                for key, version in group:
                    item = self.scripts[key]
                    if item.version != version:
                        continue  # An older command never validates a newer version.
                    item.phase = "executed"
                    item.exit_code = result["exit_code"]
                    item.command_id = operation or None
                    self.execution_sequence += 1
                    item.execution_sequence = self.execution_sequence
                    self.execution_receipts[item.execution_sequence] = {"call_id": call_id, "role": role,
                        "archive_call_id": getattr(tool_context, "native_invocation_call_id", call_id),
                        "run_attempt": getattr(self.trace, "run_attempt", 0), "command_id": item.command_id,
                        "sandbox": item.sandbox, "script_path": item.path, "source_version": version,
                        "plan_revision": self.workflow.plan_revision, "stage": self.workflow.current,
                        "stderr": str(result.get("stderr", "")), "stdout": str(result.get("stdout", "")),
                        "saved_outputs": deepcopy(result.get("saved_outputs", [])),
                        "timed_out": bool(result.get("timed_out")), "cancelled": bool(result.get("cancelled"))}
                    self.execution_observations[key] = str(result.get("stdout", ""))[:1500]
                    if result.get("stderr"):
                        self.execution_observations[key] += "\nSTDERR:\n" + str(result["stderr"])[:1500]
                    inputs = self.execution_inputs.pop(call_id, None)
                    if inputs is None:
                        inputs = self.execution_inputs.pop(operation, {})
                    self.execution_inputs[operation] = dict(inputs)
                    self.last_execution_inputs[key] = {**inputs, "exit_code": item.exit_code}
                    from .measurements import parse_measurements, constraint_failures
                    measured, issues = parse_measurements(result.get("stdout", "")) if item.exit_code == 0 else (None, [])
                    if measured:
                        known_checks = {r["id"] for r in self.workflow.requirements()}
                        unknown_checks = sorted({i for c in measured.get("constraints", []) for i in c.get("check_ids", [])} - known_checks)
                        if unknown_checks:
                            issues.append({"code": "measurement_contract", "field": "oaw_measurements.constraints.check_ids",
                                "message": "Unknown HOST requirement IDs: " + ", ".join(unknown_checks),
                                "next_action": "Use stable IDs from HOST requirements; never invent an ID."})
                            measured = None
                    previous_candidate = max((seq for seq, report in self.measurement_reports.items()
                        if seq > self.workflow.anchor and report.get("kind") == "candidate"
                        and self.execution_receipts.get(seq, {}).get("sandbox") == sandbox), default=None)
                    pending_action = self.workflow.pending_experiment or {}
                    supporting = (not self.steps.active and previous_candidate is not None and measured is None
                        and item.path != self.execution_receipts[previous_candidate]["script_path"]
                        and pending_action.get("artifact") != item.path)
                    self.execution_receipts[item.execution_sequence]["purpose"] = "supporting_check" if supporting else "experiment"
                    if measured:
                        self.measurement_reports[item.execution_sequence] = deepcopy(measured)
                        retained = {row["path"]: row for row in result.get("saved_outputs", ())
                                    if row.get("version_id") and row.get("content_digest")}
                        for artifact in measured.get("artifacts", []):
                            version_receipt = retained.get(artifact["path"])
                            if version_receipt is None:
                                prior = self.artifact_handoffs.get((item.sandbox, artifact["path"]), {})
                                version_receipt = {k: prior[k] for k in ("version_id", "content_digest") if k in prior}
                            if not self._reuse_file_validation(item.sandbox, artifact["path"], version_receipt):
                                self._invalidate_file(item.sandbox, artifact["path"], "new_candidate_binding")
                            self.artifact_handoffs[(item.sandbox, artifact["path"])] = {**deepcopy(artifact),
                                "sandbox": item.sandbox, "command_id": item.command_id,
                                "producer_script_version": item.version, "execution_sequence": item.execution_sequence,
                                **{k: version_receipt[k] for k in ("version_id", "content_digest") if k in version_receipt},
                                "plan_revision": self.workflow.plan_revision,
                                "source": "native stdout report; file bytes are checked before consumption; independent validation still required",
                                "candidate_eligible": measured.get("kind") == "candidate" and not constraint_failures(measured)}
                    if issues:
                        self.measurement_issues[item.execution_sequence] = issues
                        self.notice(role, "Measurement output was not parsed; repair its contract", workflow_event="measurement_contract", issues=issues)
                    metric = measured.get("objective") if measured else None
                    declared = (self.workflow.plan[self.workflow.index]["experiment"].get("objective")
                        if self.workflow.active and self.workflow.current == "build" else None)
                    if declared and item.exit_code == 0 and (not metric or any(
                            metric.get(k, "") != declared.get(k, "") for k in ("name", "direction", "unit"))):
                        issue = {"code": "objective_unavailable", "message": "No comparable planned objective was received; this is diagnostic evidence, not candidate improvement.",
                                 "expected_objective": declared,
                                 "next_action": "Use the executed facts for one small repair; print the actual planned metric with stable definition, or mark kind=diagnostic. Never invent a value."}
                        self.measurement_issues.setdefault(item.execution_sequence, []).append(issue)
                    if metric is not None:
                        self.measured_objectives[item.execution_sequence] = metric
                    if not supporting:
                        self.workflow.observe_execution(self, item)
                    item.unexecuted_writes = 0
                    self.notice(role, f"Script executed · {item.path} · exit_code={item.exit_code}; validation still required",
                                stage="executed", script_version=version, command_id=operation,
                                path=item.path, exit_code=item.exit_code, call_id=call_id)
            target = str(args.get("target", ""))
            if name in {"import_atom_structure_file", "replace_atom_structure"}:
                pending = self.delivery_uncertainty.get(target)
                # Only native, definite pre-write rejections release the latch.
                # Generic execution/timeout/cancellation errors are ambiguous.
                rejected = (tool_response.get("error") if isinstance(tool_response, Mapping) else None)
                code = rejected.get("code") if isinstance(rejected, Mapping) else None
                if pending and pending.get("call_id") == call_id and (
                        type(result.get("revision")) is int or code in {
                            "revision_conflict", "permission_denied", "not_found", "unsafe_path", "invalid_resource"}):
                    self.delivery_uncertainty.pop(target, None)
            if name in {"import_atom_structure_file", "replace_atom_structure"} and type(result.get("revision")) is int:
                self.imports[target] = result["revision"]
                self.import_details[target] = dict(result)
                self.notice(role, f"Structure imported · revision {result['revision']}; read-back still required",
                            stage="imported", target=target, revision=result["revision"])
            if name == "inspect_atom_structure" and target in self.imports:
                detail = self.import_details[target]
                same_revision = result.get("revision") == self.imports[target]
                expected_count = detail.get("summary", {}).get("atom_count")
                actual_count = result.get("summary", {}).get("atom_count")
                if not same_revision:
                    self.confirmed.pop(target, None)
                if same_revision and (expected_count is None or actual_count == expected_count):
                    if self.confirmed.get(target) != self.imports[target]:
                        self.confirmed[target] = self.imports[target]
                        self.notice(role, f"Structure read-back confirmed · revision {result['revision']}",
                                    stage="confirmed", target=target, revision=result["revision"])
            return None  # Preserve the actual tool response.

        async def on_tool_error(tool, args, tool_context, error):
            # ADK resolves a tool name before before_tool_callback. An unknown
            # name reaches this hook directly; return its actual policy denial.
            rejected = self.actions.rejected_call(role, getattr(tool, "name", ""),
                getattr(tool_context, "function_call_id", None))
            if rejected is not None:
                self.record_rejection(role, getattr(tool, "name", ""), args, rejected)
            return rejected

        return {"before_tool_callback": before_tool, "after_tool_callback": after_tool,
                "on_tool_error_callback": on_tool_error}

    def input_receipt(self, sandbox, path):
        """Resolve an input from native receipts; ordinary files are not scientific artifacts."""
        if (sandbox, path) in self.artifact_handoffs:
            return self.artifact_handoffs[(sandbox, path)]
        logs = getattr(self.trace, "invocations", None)
        for row in reversed(list(logs.records("tools").values()) if logs else []):
            args, result = row.get("effective_arguments", row.get("arguments", {})), row.get("response")
            result = _payload(result) if isinstance(result, Mapping) else None
            if (row.get("state") == "returned" and isinstance(args, Mapping) and args.get("sandbox") == sandbox
                    and args.get("path") == path and isinstance(result, Mapping) and type(result.get("written")) is int and result["written"] > 0):
                return {"path": path, "sandbox": sandbox, "write_invocation_id": row["id"], "source": "native file write", "candidate_eligible": False}
            if (row.get("state") == "returned" and self.semantic_tool(row.get("name", "")) == "read_sandbox_file"
                    and isinstance(args, Mapping) and args.get("sandbox") == sandbox and args.get("path") == path
                    and isinstance(result, Mapping) and not result.get("error")
                    and any(isinstance(result.get(field), str) for field in ("text", "content", "data_base64"))):
                return {"path": path, "sandbox": sandbox, "read_invocation_id": row["id"],
                        "source": "native observed file; guard still required", "candidate_eligible": False}
        script = self.scripts.get((sandbox, path))
        if script and (sandbox, path) in self.script_sources:
            return {"path": path, "sandbox": sandbox, "source_version": script.version,
                    "source": "native-confirmed saved script", "candidate_eligible": False}
        for receipt in reversed(list(self.execution_receipts.values())):
            if receipt["sandbox"] == sandbox:
                for saved in receipt.get("saved_outputs", []):
                    if saved.get("path") == path and saved.get("version_id"):
                        return {**deepcopy(saved), "sandbox": sandbox, "command_id": receipt.get("command_id"),
                                "source": "native saved output", "candidate_eligible": False}
        return None

    def _reuse_file_validation(self, sandbox, path, binding):
        key = (sandbox, posixpath.normpath(path))
        output = self.outputs.get(key)
        digest = binding.get("content_digest")
        if (not output or output.get("phase") != "validated" or not digest
                or output.get("content_digest") != digest or not binding.get("version_id")
                or (output.get("validation") or {}).get("environment_revision") != self.environment_revisions.get(sandbox, 0)):
            return False
        origin = output.get("derived_from") or {k: deepcopy(output[k]) for k in ("version_id", "command_id", "validation") if k in output}
        self.outputs[key] = {**output, "version_id": binding["version_id"], "derived_from": origin,
                             "reuse_scope": "Identical file bytes only; current measurements and checkpoint checks remain independent."}
        return True

    def _invalidate_file(self, sandbox: str, path: str, reason: str) -> None:
        """Invalidate changed bytes and their exports, not unrelated scripts.

        The native write invalidates validation of this path and its exports.
        A new Python source file is not evidence either output file changed.
        """
        path = posixpath.normpath(path)
        affected = [key for key, value in self.outputs.items() if key[0] == sandbox
                    and (key[1] == path or value.get("validated_source") == path)]
        for key in affected:
            self.outputs.pop(key)
            self.receipt_issues[key] = {"path": key[1], "source": path, "reason": reason}

    def require_read_back(self) -> None:
        if self.block_reason is not None:
            self.stop(self.block_reason)
        if self.workflow.blocked:
            self.stop("modelling goal unfinished: " + str(self.workflow.blocked))
        if self.executions or self.pending or self.inline_pending or self.skill_operations or self.delivery_uncertainty:
            self.stop("execution or document outcome remains unconfirmed")
        if any(self.confirmed.get(target) != revision for target, revision in self.imports.items()):
            self.stop("document import has no matching read-back confirmation")
        if (self.workflow.active or self.workflow.required and self.workflow.plan is not None) and self.workflow.current != "complete" and not self.workflow.blocked:
            self.stop(f"modelling stage {self.workflow.current} has no completed checkpoint or explicit blocked report")

    def _observe_skill(self, role: str, args: Mapping[str, Any], result: Mapping[str, Any]) -> None:
        script = args.get("script_path") or args.get("script")
        argv = args.get("argv")
        if type(result.get("exit_code")) is not int or result["exit_code"] != 0 or not isinstance(argv, list) or not argv:
            return
        try:
            report = json.loads(result.get("stdout", ""))
        except (ValueError, TypeError):
            return
        if not isinstance(report, dict):
            return
        sandbox = str(args.get("sandbox", ""))
        # Native Skill outputs can be inputs without a custom modelling script.
        # Do not infer physical metadata or treat command success as acceptance.
        command_id = result.get("command_id")
        if sandbox and isinstance(command_id, str) and command_id:
            from .measurements import relative_path
            paths = []
            for key, value in report.items():
                if key == "output_files" and isinstance(value, list):
                    paths.extend(value)
                elif key == "output_file" or key.startswith("output_") and key.endswith("_file"):
                    paths.append(value)
            for path in dict.fromkeys(p for p in paths if relative_path(p)):
                self._invalidate_file(sandbox, path, "native_skill_output")
                self.artifact_handoffs[(sandbox, path)] = {
                    "sandbox": sandbox, "path": path, "command_id": command_id,
                    "skill": args.get("skill"), "script": script, "source": "native_skill_output",
                    "candidate_eligible": False, "scientific_validation": "not_validated",
                    "result_reference": _command_result_reference(sandbox, command_id)}
        if script == "scripts/interface_builder.py":
            for candidate in report.get("interface_candidates", []):
                path = candidate.get("file_name") if isinstance(candidate, dict) else None
                if isinstance(path, str):
                    key = (sandbox, posixpath.normpath(path))
                    self._invalidate_file(sandbox, key[1], "candidate_generated")
                    self.outputs[key] = {"sandbox": sandbox, "path": key[1], "phase": "candidate",
                                         "registration_status": "unverified"}
        if script != "scripts/structure_inspect.py":
            return
        if argv[0] in {"validate_structure", "validate_nanotube"}:
            path = report.get("file")
            if isinstance(path, str) and report.get("passed") is True:
                key = (sandbox, posixpath.normpath(path))
                handoff = self.artifact_handoffs.get(key) or {}
                build = next((row for row in self.workflow.checkpoints if row["stage"] == "build"), {})
                selected = build.get("selected_candidate") or {}
                if (selected.get("sandbox"), selected.get("path")) == key:
                    handoff = selected
                expected = handoff.get("content_digest")
                if expected and report.get("content_digest") != expected:
                    self._invalidate_file(sandbox, path, "candidate_version_mismatch")
                    return
                from .delivery import validation_identity
                self.outputs[key] = {"sandbox": sandbox, "path": key[1], "phase": "validated",
                    "measurements": report, "execution_sequence": self.execution_sequence,
                    "validation": validation_identity(args, self.environment_revisions.get(sandbox, 0)),
                    **({"version_id": handoff["version_id"], "content_digest": expected} if expected else {}),
                    "command_id": result.get("command_id")}
                self.receipt_issues.pop(key, None)
                self.notice(role, f"Independent file validation passed · {path}", stage="validated",
                            path=path, command_id=result.get("command_id"))
            elif isinstance(path, str) and report.get("passed") is False:
                self._invalidate_file(sandbox, path, "validation_failed")
        if argv[0] == "to_atomsculptor_document":
            source, path = report.get("input_structure_file"), report.get("output_document_file")
            if not isinstance(path, str):
                return
            prior = self.outputs.get((sandbox, posixpath.normpath(source))) if isinstance(source, str) else None
            key = (sandbox, posixpath.normpath(path))
            if (prior and prior.get("phase") == "validated"
                    and (not prior.get("version_id") or report.get("content_digest") == prior.get("content_digest"))):
                self.outputs[key] = {"sandbox": sandbox, "path": key[1], "phase": "exported",
                    "validated_source": posixpath.normpath(source),
                    **({"source_version_id": prior["version_id"]} if prior.get("version_id") else {})}
                self.receipt_issues.pop(key, None)
                self.notice(role, f"Validated structure converted · {path}; document import still required",
                            stage="exported", path=path)
            else:
                self.outputs.pop(key, None)
                self.receipt_issues[key] = {"path": path, "source": source, "reason": "missing_source_validation"}
                self.notice(role, f"Conversion receipt missing source validation · {path}",
                            stage="validation_required", **self.receipt_issues[key])

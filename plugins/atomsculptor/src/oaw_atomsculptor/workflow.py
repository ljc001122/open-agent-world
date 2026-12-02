"""Run-local planning and execution checkpoints, without domain acceptance claims."""
from __future__ import annotations

import json
import re
import hashlib
from copy import deepcopy
from collections.abc import Mapping
from open_agent_world.plugin_api import AgentRuntimeError

from .operation_request import parse_operation_request


STAGES = ("probe", "build", "deliver")
EXPERIMENT_SCOPES = {"probe": "input_measurement", "build": "candidate_work"}
PLAN_LIMITS = {"result_chars": 12000, "goal_chars": 400, "checks_per_stage": 12,
               "check_chars": 400, "experiment_field_chars": 300}
PLAN_REJECTION_LIMIT = 3
OBSERVATION_LIMITS = {"hypothesis": 400, "measurement": 1200, "next_step": 400}
OBJECTIVE_SCHEMA = {"type": "object", "properties": {
    "name": {"type": "string", "minLength": 1, "maxLength": 200},
    "direction": {"type": "string", "enum": ["minimize", "maximize"]},
    "unit": {"type": "string", "maxLength": 200}},
    "required": ["name", "direction"], "additionalProperties": False,
    "description": "Optional BUILD optimization target only. Ordinary input measurements have no minimize/maximize direction."}

# Advertise an object at the model boundary, then encode once for ADK's
# string-valued finish_task. The host still validates stage order and bounds.
PLAN_RESULT_SCHEMA = {"type": "object", "properties": {
    "status": {"type": "string", "enum": ["planned", "blocked"]},
    "delivery": {"type": "string", "enum": ["document", "files", "report"]},
    "assumptions": {"type": "array", "maxItems": 8, "items": {"type": "string", "maxLength": 400}},
    "limitations": {"type": "array", "items": {"type": "string"}},
    "stages": {"type": "array", "minItems": 2, "maxItems": 3,
        "description": "Use build, deliver by default. Prepend probe only for a specific missing input that prevents construction; known primitive inputs can be generated and measured in build.", "items": {
        "type": "object", "properties": {
            "id": {"type": "string", "enum": list(STAGES)},
            "goal": {"type": "string", "maxLength": 400},
            "checks": {"type": "array", "minItems": 1, "maxItems": 12,
                       "items": {"type": "string", "maxLength": 400}},
            "experiment": {"type": "object", "properties": {
                "scope": {"type": "string", "enum": list(EXPERIMENT_SCOPES.values()),
                    "description": "Optional: derived from stage (probe=input_measurement, build=candidate_work)."},
                "objective": OBJECTIVE_SCHEMA,
                "expected_output": {"type": "string", "minLength": 1, "maxLength": 300},
                # Constrained tool decoders may not support uniqueItems.
                # validate_plan enforces uniqueness for plans and continuations.
                "input_paths": {"type": "array", "maxItems": 8,
                    "items": {"type": "string", "minLength": 1, "maxLength": 512},
                    "description": "Distinct known HOST artifact paths for this one experiment; uniqueness is checked by the host. Omit for legacy plans."},
                "depends_on": {"type": "array", "items": {"type": "string"},
                    "description": "Completed HOST subtask IDs needed by this experiment. Omit when there are no subtask prerequisites."},
                "evidence_refs": {"type": "array", "items": {"type": "string"},
                    "description": "Assessed HOST execution evidence IDs, e.g. execution:2. Reference measured prerequisites instead of rederiving them."},
                **{key: {"type": "string", "maxLength": 300} for key in
                   ("artifact", "question", "method", "stop_condition")}},
                "required": ["artifact", "question", "method", "stop_condition"]}},
        "required": ["id", "goal", "checks"]}}}, "required": ["status"]}
PLAN_RESULT_SCHEMA["properties"]["stages"]["items"]["properties"]["experiment"]["properties"]["artifact"]["description"] = (
    "ONE literal workspace-relative Python script path, such as measurements/next step.py. "
    "Use letters, numbers, spaces, dots, underscores or hyphens in the filename. "
    "Put reuse instructions in method and retained data paths in input_paths; do not combine filenames or annotations here.")
_stage_properties = PLAN_RESULT_SCHEMA["properties"]["stages"]["items"]["properties"]
_stage_properties["checks"]["description"] = (
    "Use short verbatim clauses for explicit scientific requirements in build/probe checks so the host can track them across revisions. Keep optional method diagnostics in method_checks; do not add guessed thresholds as user requirements.")
_stage_properties["expected_pbc"] = {"type": "string", "pattern": "^[TF*]{3}$",
    "description": "Build only, when the original request specifies periodic boundary conditions. T/F/* per cell vector (unspecified=*)."}
_stage_properties["method_checks"] = {**deepcopy(_stage_properties["checks"]), "minItems": 0,
    "description": "Optional Planner-selected method/checker diagnostics, distinct from user acceptance. These do not create requirement IDs."}
_stage_properties["experiment"]["description"] = (
    "The next useful executable result, not the whole stage goal. A simple construction may finish in one action; otherwise name a measurable saved intermediate.")

# Prose lengths are writing guidance. The existing whole-result boundary still
# protects payload size; a two-character prose overrun is not a failed experiment.
def _prose_guidance(schema):
    if not isinstance(schema, dict):
        return
    if "maxLength" in schema and schema.get("type") == "string":
        size = schema.pop("maxLength")
        schema["description"] = (schema.get("description", "") + f" Aim for {size} characters; preserve the necessary facts.").strip()
    for key, value in schema.items():
        if key in {"objective", "input_paths"}:
            continue  # Identifiers and filesystem bounds are not prose guidance.
        if isinstance(value, dict):
            _prose_guidance(value)
        elif isinstance(value, list):
            for item in value:
                _prose_guidance(item)

_prose_guidance(PLAN_RESULT_SCHEMA)


# Reuse the Planner's action contract for local continuations. A next action
# cannot replace the stage's objective or acceptance checks.
EXPERIMENT_SCHEMA = deepcopy(PLAN_RESULT_SCHEMA["properties"]["stages"]["items"]["properties"]["experiment"])
for _field in ("objective",):
    EXPERIMENT_SCHEMA["properties"].pop(_field)
EXPERIMENT_SCHEMA["required"] = ["artifact", "question", "method", "expected_output", "stop_condition"]
EXPERIMENT_SCHEMA["additionalProperties"] = False
SUBTASK_RESULT_FIELDS = frozenset({"status", "next_experiment", "command_id", "plan_revision", "subtask_id"})


def script_target(value):
    """A literal executable target, separate from dependency/prose fields."""
    import posixpath
    import unicodedata
    from .measurements import relative_path
    if not relative_path(value) or posixpath.normpath(value) != value or not value.endswith(".py"):
        return False
    stem = posixpath.basename(value)[:-3]
    return bool(stem.strip() and all(c.isalnum() or unicodedata.category(c).startswith("M")
                                    or c in " _.-" for c in stem)
                and not any(unicodedata.category(c).startswith("C") for c in value))


def finite_number(value):
    import math
    if type(value) not in {int, float}:
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def report(value):
    if isinstance(value, str):
        if len(value) > PLAN_LIMITS["result_chars"]:
            return None
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, Mapping) else None


def validate_plan(value):
    """Return the accepted plan or bounded, field-specific repair diagnostics.

    Counts bound context size, not domain acceptance. Never drop checks to fit.
    """
    issues = []

    def issue(field, message, **details):
        if len(issues) < 8:
            issues.append({"field": field, "message": message, **details})

    def text(value, field, maximum):
        if not isinstance(value, str) or not value.strip():
            issue(field, "Must be a nonempty string.")
            return False
        if field.endswith("objective.name") and len(value) > maximum:
            issue(field, "Objective identifier exceeds its measurement-contract bound.", max_chars=maximum)
            return False
        return True

    if isinstance(value, str):
        if len(value) > PLAN_LIMITS["result_chars"]:
            issue("result", "Plan JSON exceeds the total character limit; shorten prose, preserve user checks.",
                  actual_chars=len(value), max_chars=PLAN_LIMITS["result_chars"])
            return None, issues
        try:
            value = json.loads(value)
        except ValueError as exc:
            issue("result", "Invalid JSON: send one JSON-encoded object as the result string.",
                  position=getattr(exc, "pos", None))
            return None, issues
    if not isinstance(value, Mapping):
        issue("result", "Expected a plan object encoded once as JSON; do not double-encode it.")
        return None, issues
    try:
        encoded_size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        issue("result", "Plan must contain JSON-compatible values.")
        return None, issues
    if encoded_size > PLAN_LIMITS["result_chars"]:
        issue("result", "Plan exceeds the total character limit; shorten prose, preserve user checks.",
              actual_chars=encoded_size, max_chars=PLAN_LIMITS["result_chars"])
        return None, issues
    if value.get("status") != "planned":
        issue("result.status", "Use 'planned' for a plan, or report an actual blocker with status='blocked'.")
    delivery = value.get("delivery")
    if delivery not in ("document", "files", "report"):
        issue("result.delivery", "Choose 'document', 'files' or 'report' from the original request.")
    stages = value.get("stages")
    stage_ids = tuple(item.get("id") if isinstance(item, Mapping) else None for item in stages) if isinstance(stages, list) else ()
    if stage_ids not in (STAGES, STAGES[1:]):
        if isinstance(stages, list):
            for index, row in enumerate(stages):
                if not isinstance(row, Mapping) or row.get("id") not in STAGES:
                    issue(f"result.stages[{index}].id", "Supply the stage id field as probe, build or deliver; keep the submitted source unchanged.",
                          actual=row.get("id") if isinstance(row, Mapping) else row, allowed=list(STAGES))
        issue("result.stages", "Supply ordered build, deliver; prepend probe only for a missing input. Each stage occurs once; merge repeated stage work into that stage or next_experiment, preserving all checks. Correct only these plan fields and retain the submitted source.",
              actual_stage_ids=list(stage_ids), missing_stage_ids=[key for key in ("build", "deliver") if key not in stage_ids],
              duplicate_stage_ids=[key for index, key in enumerate(stage_ids) if stage_ids.count(key) > 1 and key not in stage_ids[:index]],
              expected_orders=[list(STAGES[1:]), list(STAGES)])
        # Collect independent structural errors even when stage order is wrong.
        if isinstance(stages, list):
            from jsonschema import Draft202012Validator
            schema = PLAN_RESULT_SCHEMA["properties"]["stages"]["items"]
            for index, row in enumerate(stages):
                for failure in Draft202012Validator(schema).iter_errors(row):
                    if list(failure.path) == ["id"]:
                        continue
                    path = "".join(f"[{part}]" if isinstance(part, int) else "." + part for part in failure.path)
                    issue(f"result.stages[{index}]" + path, failure.message)
        return None, issues
    checked = []
    for index, (expected, item) in enumerate(zip(stage_ids, stages)):
        field = f"result.stages[{index}]"
        if not isinstance(item, Mapping):
            issue(field, "Must be a stage object.")
            continue
        if item.get("id") != expected:
            issue(field + ".id", f"Use '{expected}' at this position.")
        text(item.get("goal"), field + ".goal", PLAN_LIMITS["goal_chars"])
        checks = item.get("checks")
        if not isinstance(checks, list) or not 1 <= len(checks) <= PLAN_LIMITS["checks_per_stage"]:
            issue(field + ".checks", f"Use 1–{PLAN_LIMITS['checks_per_stage']} concise checks; preserve user constraints.",
                  actual_items=len(checks) if isinstance(checks, list) else None,
                  max_items=PLAN_LIMITS["checks_per_stage"])
        else:
            for position, check in enumerate(checks):
                text(check, f"{field}.checks[{position}]", PLAN_LIMITS["check_chars"])
        stage = {"id": expected, "goal": item.get("goal"), "checks": checks}
        if "expected_pbc" in item and item["expected_pbc"] is not None and not (isinstance(item["expected_pbc"], str) and not item["expected_pbc"].strip()):
            mask = item["expected_pbc"]
            if expected != "build" or not isinstance(mask, str) or len(mask) != 3 or any(c not in "TF*" for c in mask):
                issue(field + ".expected_pbc", "Use three cell-axis flags T/F/* on build only, or omit.")
            else:
                stage["expected_pbc"] = mask
        if "method_checks" in item:
            diagnostics = item["method_checks"]
            if not isinstance(diagnostics, list) or len(diagnostics) > PLAN_LIMITS["checks_per_stage"]:
                issue(field + ".method_checks", "Use an array of optional method diagnostics within the stage check count bound.")
            else:
                for position, check in enumerate(diagnostics):
                    text(check, f"{field}.method_checks[{position}]", PLAN_LIMITS["check_chars"])
                stage["method_checks"] = list(diagnostics)
        if expected != "deliver":
            action = item.get("experiment")
            if not isinstance(action, Mapping):
                issue(field + ".experiment", "Supply artifact, question, method and stop_condition in an object.")
            else:
                for key in ("artifact", "question", "method", "stop_condition"):
                    valid = text(action.get(key), field + ".experiment." + key, PLAN_LIMITS["experiment_field_chars"])
                    if key == "artifact" and valid:
                        if not script_target(action[key]):
                            issue(field + ".experiment.artifact", "Name ONE literal workspace-relative .py script. "
                                  "Put reused files in input_paths/method; do not combine filenames or annotations.")
                if "scope" in action and action["scope"] != EXPERIMENT_SCOPES[expected]:
                    issue(field + ".experiment.scope", f"Use '{EXPERIMENT_SCOPES[expected]}'. " +
                          ("Measure one primitive input; move fitting, matching and candidate search into build."
                           if expected == "probe" else "Use the measured inputs for candidate construction or analysis."))
                stage["experiment"] = {key: action.get(key) for key in
                                       ("artifact", "question", "method", "stop_condition")}
                stage["experiment"]["scope"] = action.get("scope", EXPERIMENT_SCOPES[expected])
                if "expected_output" in action:
                    if text(action["expected_output"], field + ".experiment.expected_output", 300):
                        stage["experiment"]["expected_output"] = action["expected_output"]
                if "input_paths" in action:
                    from .measurements import relative_path
                    paths = action["input_paths"]
                    if (not isinstance(paths, list) or len(paths) > 8 or any(not relative_path(p) for p in paths)
                            or len(set(paths)) != len(paths)):
                        issue(field + ".experiment.input_paths", "Use at most eight distinct relative artifact paths.")
                    else:
                        stage["experiment"]["input_paths"] = list(paths)
                for key in ("depends_on", "evidence_refs"):
                    if key in action:
                        refs = action[key]
                        if (not isinstance(refs, list) or any(not isinstance(r, str) or not r.strip() for r in refs)
                                or len(set(refs)) != len(refs)):
                            issue(field + ".experiment." + key, "Use distinct nonempty HOST evidence/subtask IDs.")
                        else:
                            stage["experiment"][key] = list(refs)
                objective = action.get("objective")
                # Old persisted plans may contain diagnostic_limit; routing is
                # evidence-based, so discard that retired setting on loading.
                if objective is not None:
                    field_path = field + ".experiment.objective"
                    if expected != "build":
                        issue(field_path, "Only build optimization declares an objective. Input measurements do not need a direction.")
                    elif (not isinstance(objective, Mapping) or set(objective) - {"name", "direction", "unit"}
                          or objective.get("direction") not in ("minimize", "maximize")
                          or not isinstance(objective.get("unit", ""), str) or len(objective.get("unit", "")) > 200):
                        issue(field_path, "Use {name,direction,unit?} for a meaningful optimization target; omit for ordinary measurements.")
                    elif text(objective.get("name"), field_path + ".name", 200):
                        stage["experiment"]["objective"] = dict(objective)
        checked.append(stage)
    assumptions = value.get("assumptions", [])
    if not isinstance(assumptions, list) or len(assumptions) > 8:
        issue("result.assumptions", "Use at most eight exploratory assumptions, separate from user requirements.")
    else:
        for index, assumption in enumerate(assumptions):
            text(assumption, f"result.assumptions[{index}]", 400)
    parsed = {"stages": checked, "delivery": delivery}
    if assumptions:
        parsed["assumptions"] = assumptions
    return (None, issues) if issues else (parsed, [])


def plan(value):
    return validate_plan(value)[0]


REQUIREMENT_UPDATES_SCHEMA = {"type": "array", "minItems": 1, "items": {
    "type": "object", "properties": {"statement": {"type": "string", "minLength": 1},
        "classification": {"type": "string", "enum": ["unmet", "limitation", "derived_check_error", "pending_document_readback"]},
        "reason": {"type": "string", "minLength": 1}},
    "required": ["statement", "classification", "reason"], "additionalProperties": False}}


class ModellingWorkflow:
    def __init__(self, request: str, *, direct=False):
        # Typed panel operations already have bounded implementation paths.
        # Unknown free-form modelling is not classified by language keywords.
        typed_request = parse_operation_request(request) if not direct else None
        self.required = not direct and typed_request is None
        self.task_board_requested = bool(typed_request and typed_request.track_on_task_board)
        self.direct = direct
        self.routed_operation = None
        self.plan = None
        self.original_request = request
        self.quoted_requirements = {}
        self.expected_pbc = None
        self.plan_source = None
        self.task_board_used = False
        self.builder_closed = False
        self._initial_closeout_feedback_sent = False
        self._planner_purposes = set()
        self.delivery = "document"
        self.active = False
        self.index = 0
        self.anchor = 0
        self.checkpoints = []
        self.checkpoint_history = []
        self._last_delivery_noop = None
        self.blocked = None
        self.routing_recoveries = 0
        self.planner_dispatches = 0
        self.tool_names = None
        self.missing_tools = []
        self.plan_rejections = 0
        self.repeated_plan_rejections = 0
        self._plan_rejection_fingerprint = None
        self.plan_issues = []
        self.assumptions = []
        self.plan_revision = 0
        self.review_request = None
        self.review_history = []
        self._pending_review = None
        self._progress = {}
        self._failed_experiments = 0
        self.host_signal = None
        self._diagnostic_experiments = 0
        self._invalid_candidates = 0
        self._protocol_repairs = 0
        self._covered_checks = set()
        self._observed_checks = set()
        self.pending_experiment = None
        self.subtask_history = []
        self._subtask_counter = 0
        self._pending_subtask = None
        self.recovery = None
        self._last_scientific_state = None
        self._problem_states = {}

    def prerequisite_state(self, evidence, ref, sandbox=None, row=None):
        """Classify an execution reference against the prerequisite rules.

        Returns None when the reference is usable as prior evidence, else a
        concrete reason. An execution whose review the current plan revision
        already consumed is exactly the evidence that revision was based on;
        keeping it disqualified would deadlock the revised experiment against
        the immutability of the recorded subtask.
        """
        if row is None:
            row = next((r for r in evidence.experiment_history
                        if ref == f"execution:{r['execution_sequence']}"), None)
        if not row:
            return "no assessed execution with that id exists in this Run"
        if sandbox is not None and row.get("sandbox") != sandbox:
            return f"it ran in Sandbox {row.get('sandbox')!r}, not {sandbox!r}"
        if row.get("exit_code") != 0:
            return "its execution did not finish with exit 0"
        if row["execution_sequence"] not in evidence.measurement_reports:
            return "it recorded no measurement report"
        outcome = row.get("outcome")
        if outcome not in {"continue", "ready"}:
            consumed = (outcome == "needs_plan_review"
                        and isinstance(row.get("plan_revision"), int)
                        and row["plan_revision"] < self.plan_revision)
            if not consumed:
                return (f"its assessment outcome is {outcome!r}; only continue/ready executions, or a "
                        "review already consumed by the current plan revision, can be prerequisites")
        return None

    def schedule_experiment(self, experiment, *, origin, evidence=None, committed_sequence=None):
        if self.current not in EXPERIMENT_SCOPES:
            self.pending_experiment = None
            return
        prepared = deepcopy(experiment)
        stripped = []
        if evidence is not None:
            # A recorded subtask is immutable once scheduled; committing one
            # whose evidence_refs the validator can never accept is the
            # measured deadlock. Provenance-only references are dropped here
            # and remain available in review_history and the native archive.
            kept = []
            for ref in prepared.get("evidence_refs", []):
                # Mirror the validator's atomic-observe override: the execution
                # committed by this very assessment is its own valid evidence.
                if (committed_sequence is not None and ref == f"execution:{committed_sequence}"
                        or self.prerequisite_state(evidence, ref) is None):
                    kept.append(ref)
                else:
                    stripped.append(ref)
            if stripped:
                prepared["evidence_refs"] = kept
        self._subtask_counter += 1
        self.pending_experiment = {**prepared, "plan_revision": self.plan_revision,
            "stage": self.current, "origin": origin,
            "subtask_id": f"{self.plan_revision}:{self.current}:{self._subtask_counter}"}
        if stripped:
            self.pending_experiment["stripped_evidence_refs"] = stripped
        self.pending_experiment.setdefault("expected_output", prepared.get("question", ""))

    def commit_plan(self, parsed, *, source, evidence):
        reviewed = self.review_request is not None
        self.plan = parsed["stages"]
        for row in self.requirements():
            if row["stage"] in EXPERIMENT_SCOPES and row["check"] in self.original_request:
                self.quoted_requirements[row["id"]] = row["check"]
        build = next(stage for stage in self.plan if stage["id"] == "build")
        if self.expected_pbc is None and build.get("expected_pbc") != "***":
            self.expected_pbc = build.get("expected_pbc")
        self.plan_source = source
        self.delivery = parsed["delivery"]
        self.assumptions = parsed.get("assumptions", [])
        self.plan_revision += 1
        self._progress.clear()
        self._covered_checks.clear()
        self._observed_checks.clear()
        self._failed_experiments = 0
        self._diagnostic_experiments = 0
        self._invalid_candidates = 0
        self.host_signal = None
        self.review_request = None
        self.plan_rejections = 0
        self.repeated_plan_rejections = 0
        self._plan_rejection_fingerprint = None
        if self.current in EXPERIMENT_SCOPES:
            self.schedule_experiment(self.plan[self.index]["experiment"],
                origin="planner_review" if reviewed else "stage", evidence=evidence)

    def initial_builder_plan(self, value, script_path, evidence):
        if not self.required or self.plan is not None or self.blocked:
            return self.error("initial_plan_unavailable", "Use the committed workflow or its reported blocker. Omit initial_plan.")
        parsed, issues = validate_plan({"status": "planned", **value} if isinstance(value, Mapping) else value)
        if parsed is None:
            return {**self.error("plan_required", "Correct the listed initial_plan fields before running the script."),
                    "issues": issues}
        experiment = parsed["stages"][0]["experiment"]
        if experiment["artifact"] != script_path:
            return self.error("plan_target", "Match initial_plan's first experiment artifact to this script_path.")
        try:
            self.preflight(parsed["delivery"])
        except AgentRuntimeError as exc:
            return self.error("workflow_blocked", str(exc))
        self.commit_plan(parsed, source="builder", evidence=evidence)
        self.active = True
        evidence.notice("structure_builder", "Builder plan accepted with its first action",
                        workflow_event="modelling_plan", stage="planned", plan_revision=self.plan_revision)
        return None

    def action_has_saved_source(self, evidence):
        pending = self.pending_experiment
        if pending is None:
            return False
        target = pending["artifact"]
        return (any(item.path == target for item in evidence.scripts.values())
                or any(item.get("path", item.get("script_path")) == target
                       for item in (evidence.continuation or {}).get("scripts", [])))

    def input_repair_pending(self, evidence, sandbox=""):
        """A saved consumer may need a separate producer before it can execute."""
        pending = self.pending_experiment or {}
        paths = pending.get("input_paths", [])
        if not paths:
            return False
        boxes = {sandbox} if sandbox else {box for box, path in evidence.scripts
                                          if path == pending.get("artifact")}
        # Without a selected Sandbox, do not classify a usable receipt in one
        # workspace as missing merely because a second Sandbox is connected.
        return all(any(evidence.input_receipt(box, path) is None for path in paths) for box in boxes) if boxes else any(
            not any(evidence.input_receipt(box, path) is not None for box in {key[0] for key in evidence.scripts} | {key[0] for key in evidence.artifact_handoffs}) for path in paths)

    def can_refine(self, evidence, sandbox=""):
        return self.pending_experiment is not None and (
            not self.action_has_saved_source(evidence) or self.input_repair_pending(evidence, sandbox))

    @property
    def requires_plan_result(self):
        return self.required and (self.plan is None or self.review_request is not None)

    def planner_purpose(self):
        if self.task_board_used and (self.current == "complete" or self.builder_closed):
            return ("task_board_closeout",)
        if self.blocked:
            return None
        if self.review_request is not None:
            return ("review", self.review_request["execution_sequence"])
        if self.plan is None and (self.required or self.task_board_requested):
            return ("initial",)
        return None

    def record_plan_rejection(self):
        # Count recurrence of one unresolved protocol issue, not all repairs.
        # Different payload lengths/JSON positions are not a resolved issue.
        fingerprint = json.dumps([{k: issue[k] for k in ("field", "message")}
                                  for issue in self.plan_issues], ensure_ascii=False, sort_keys=True)
        self.repeated_plan_rejections = self.repeated_plan_rejections + 1 if fingerprint == self._plan_rejection_fingerprint else 1
        self._plan_rejection_fingerprint = fingerprint
        self.plan_rejections += 1

    def merge_plan_revision(self, value):
        """Merge an anchored current/future delta; frozen stages come from host state."""
        if not isinstance(value, Mapping):
            return value, None
        revision = value.get("plan_revision")
        if revision is not None and (type(revision) is not int or revision != self.plan_revision):
            return None, [{"field": "result.plan_revision", "message": "Use the current HOST plan_revision; stale revisions cannot be committed."}]
        stages = value.get("stages")
        # Legacy complete plans remain supported, with strict frozen-prefix validation.
        if (isinstance(stages, list) and len(stages) == len(self.stage_ids) and
                all(isinstance(s, Mapping) and {"id", "goal", "checks"} <= s.keys() for s in stages)):
            return value, None
        if revision is None:
            return None, [{"field": "result.plan_revision", "message": "An incremental revision requires current HOST plan_revision."}]
        if (not isinstance(stages, list) or not stages or any(not isinstance(s, Mapping) for s in stages)
                or any(s.get("id") not in self.stage_ids[self.index:] for s in stages)
                or len({s.get("id") for s in stages}) != len(stages)):
            return None, [{"field": "result.stages", "message": "Revise distinct current/future stage IDs only; completed stages are supplied by the host."}]
        if set(value) - {"status", "delivery", "assumptions", "stages", "plan_revision"}:
            return None, [{"field": "result", "message": "Use the declared incremental revision fields only."}]
        merged = {"status": value.get("status"), "delivery": value.get("delivery", self.delivery),
                  "assumptions": deepcopy(value.get("assumptions", self.assumptions)), "stages": deepcopy(self.plan)}
        for change in stages:
            if (set(change) - {"id", "goal", "checks", "method_checks", "experiment", "expected_pbc"} or
                    isinstance(change.get("experiment"), Mapping) and set(change["experiment"]) -
                    set(PLAN_RESULT_SCHEMA["properties"]["stages"]["items"]["properties"]["experiment"]["properties"])):
                return None, [{"field": "result.stages", "message": "Use declared stage/experiment fields; omitted fields retain host values."}]
            stage = merged["stages"][self.stage_ids.index(change["id"])]
            fields = dict(change)
            if fields.get("expected_pbc") in (None, ""):
                fields.pop("expected_pbc", None)
            if isinstance(fields.get("experiment"), Mapping):
                fields["experiment"] = {**stage.get("experiment", {}), **fields["experiment"]}
            stage.update(deepcopy(fields))
        return merged, None

    def dependency_registry(self, evidence):
        done = {r["subtask_id"]: {"id": r["subtask_id"], "execution_sequence": r["execution_sequence"], "stage": r["stage"]}
                for r in [*self.subtask_history, *self.checkpoints] if r.get("subtask_id")}
        # Advertise exactly the references the validator accepts; a divergence
        # here once deadlocked a run between an advertised enum and the rule.
        refs = [f"execution:{r['execution_sequence']}" for r in evidence.experiment_history
                if self.prerequisite_state(evidence, f"execution:{r['execution_sequence']}",
                                           row=r) is None]
        return {"completed_subtasks": list(done.values()), "execution_refs": refs}

    def action_schema(self, schema, evidence, *, multi_stage=False):
        schema = deepcopy(schema)
        if not multi_stage and self.current in EXPERIMENT_SCOPES:
            schema["properties"]["scope"]["enum"] = [EXPERIMENT_SCOPES[self.current]]
        if evidence is not None:
            registry = self.dependency_registry(evidence)
            for key, values in (("depends_on", [r["id"] for r in registry["completed_subtasks"]]),
                                ("evidence_refs", registry["execution_refs"])):
                if values:
                    field = schema["properties"][key]
                    field["items"]["enum"] = values
                else:
                    schema["properties"].pop(key, None)
        return schema

    def validate_next_experiment(self, value, evidence, sandbox, *, assessing=None):
        if self.current not in EXPERIMENT_SCOPES or not isinstance(value, Mapping):
            return None, self.error("subtask_contract", "Supply one next_experiment for the current probe/build stage.")
        if set(value) - set(EXPERIMENT_SCHEMA["properties"]) or any(k not in value for k in EXPERIMENT_SCHEMA["required"]):
            return None, self.error("subtask_contract", "Use the next_experiment fields in the advertised action contract; retain the stage checks.")
        proposed = {"status": "planned", "delivery": self.delivery, "stages": deepcopy(self.plan)}
        proposed["stages"][self.index]["experiment"] = dict(value)
        parsed, issues = validate_plan(proposed)
        if issues:
            error = self.error("subtask_contract", "Correct next_experiment at " + issues[0]["field"] + ": "
                + issues[0]["message"] + " Preserve the measurement and remaining experiment fields; no next action was registered.")
            error["error"]["issues"] = issues
            return None, error
        action = parsed["stages"][self.index]["experiment"]
        rejected = self.validate_dependencies(action, evidence, sandbox, assessing=assessing)
        if rejected:
            return None, rejected
        return action, None

    def validate_dependencies(self, action, evidence, sandbox, *, assessing=None, input_paths=None):
        """Reuse OAW's task graph and host-assessed execution facts."""
        from types import SimpleNamespace
        from open_agent_world.task_graph import validate_task_graph
        tasks = [SimpleNamespace(id=r["subtask_id"], title=r["subtask_id"], status="done",
                                 depends_on=r.get("depends_on", []))
                 for r in {r["subtask_id"]: r for r in [*self.subtask_history, *self.checkpoints] if r.get("subtask_id")}.values()]
        tasks.append(SimpleNamespace(id="next_experiment", title="next experiment", status="doing",
                                     depends_on=action.get("depends_on", [])))
        try:
            validate_task_graph(tasks)
        except ValueError as exc:
            return self.error("subtask_dependencies", str(exc))
        refs = set(action.get("evidence_refs", []))
        paths = action.get("input_paths", []) if input_paths is None else input_paths
        missing = [path for path in paths
                   if evidence.input_receipt(sandbox, path) is None]
        if missing:
            rejected = self.error("subtask_inputs",
                "These planned input_paths have no HOST artifact receipts: " + ", ".join(missing))
            rejected["error"].update(evidence.artifact_input_feedback(sandbox, missing))
            return rejected
        refs.update(f"execution:{receipt['execution_sequence']}"
                    for path in paths
                    if (receipt := evidence.input_receipt(sandbox, path)) and type(receipt.get("execution_sequence")) is int)
        for ref in refs:
            row = None
            # An observe+next action is one atomic proposal. Its current native
            # receipt can be a prerequisite before the assessment is committed;
            # this never publishes a provisional row or grants task acceptance.
            if assessing and ref == f"execution:{assessing['execution_sequence']}":
                row = assessing
            state = self.prerequisite_state(evidence, ref, sandbox, row=row)
            if state is not None:
                return self.error("subtask_evidence",
                    f"Prerequisite {ref} cannot support a new experiment: {state}. "
                    "Cite an execution with outcome continue/ready and a measurement report, or one whose "
                    "review the current plan revision already consumed; provenance-only references belong "
                    "in the plan text, not evidence_refs.")
        return None

    def execution_subtask(self, evidence, item):
        step = next((r for r in reversed(evidence.steps.records) if r.get("command_id") == item.command_id
                     and r.get("sandbox") == item.sandbox and r.get("source_version") == item.version
                     and r.get("plan_revision") == self.plan_revision and r.get("stage") == self.current), {})
        observed = evidence.experiment_observations.get(item.execution_sequence, {})
        if observed.get("plan_revision") != self.plan_revision:
            observed = {}
        pending = self.pending_experiment or {}
        if pending.get("plan_revision") != self.plan_revision or pending.get("stage") != self.current:
            pending = {}
        return (step.get("subtask_id") or observed.get("subtask_id") or pending.get("subtask_id")
                or f"{self.plan_revision}:{self.current}:execution-{item.execution_sequence}")

    def prepare_subtask_finish(self, value, evidence):
        self._pending_subtask = None
        ready = self.ready_execution(evidence)
        if ready is not None:
            response = self.error("subtask_evidence", "The current assessment is ready; subtask_complete requires continue. "
                "Complete the current checkpoint with advance_modelling_stage and its actual candidate path. "
                "Do not change the recorded assessment to bypass this state.")
            response["error"].update(field="observation.outcome", actual_outcome="ready", expected_outcome="continue")
            return response
        if set(value) - SUBTASK_RESULT_FIELDS:
            return self.error("subtask_fields", "Return status=subtask_complete and next_experiment; the host fills the result facts.")
        item = evidence.latest_experiment()
        observation = evidence.experiment_observations.get(item.execution_sequence, {}) if item else {}
        measured = evidence.measurement_reports.get(item.execution_sequence) if item else None
        has_data = bool(measured and any(measured.get(k) for k in ("values", "measurements", "objective", "constraints", "coverage", "artifacts")))
        if (self.current not in EXPERIMENT_SCOPES or not item or item.exit_code != 0
                or item.execution_sequence <= self.anchor
                or observation.get("plan_revision") != self.plan_revision or observation.get("outcome") != "continue"
                or self.protocol_issues(evidence) or not has_data):
            return self.error("subtask_evidence", "A local return needs a successful, assessed execution with valid measurements in this stage; local completion never proves stage acceptance.")
        if (evidence.pending or evidence.executions or evidence.inline_pending or evidence.skill_operations
                or evidence.delivery_uncertainty or evidence.steps.active):
            return self.error("subtask_pending", "Collect or resolve outstanding native operations before returning a local result.")
        if self.subtask_history and item.execution_sequence <= self.subtask_history[-1]["execution_sequence"]:
            return self.error("subtask_duplicate", "This local receipt was already returned; execute the next subtask instead of folding it again.")
        subtask_id = self.execution_subtask(evidence, item)
        actual = {"command_id": item.command_id,
                  "plan_revision": self.plan_revision, "subtask_id": subtask_id}
        if ("plan_revision" in value and type(value["plan_revision"]) is not int
                or any(k in value and value[k] != v for k, v in actual.items())):
            return self.error("subtask_receipt", "Omit receipt fields to use host facts; an explicitly stale receipt is rejected.")
        action, rejected = self.validate_next_experiment(value.get("next_experiment"), evidence, item.sandbox)
        if rejected:
            return rejected
        self._pending_subtask = {"status": "subtask_complete", "task_complete": False, "stage_completed": False,
            **actual, "stage": self.current, "sandbox": item.sandbox, "script_path": item.path,
            "execution_sequence": item.execution_sequence, "measurements": evidence.measurement_summary(item.execution_sequence),
            "next_experiment": action, "depends_on": (self.pending_experiment or {}).get("depends_on", []),
            "evidence_refs": (self.pending_experiment or {}).get("evidence_refs", [])}
        return None

    def uses_measurement_contract(self, evidence):
        # An invalid typed record must not permit silently dropping back to
        # legacy unstructured evidence on the next execution.
        return bool(any(set(r) & {"kind", "schema_version", "constraints", "coverage", "artifacts"}
                        for r in evidence.measurement_reports.values())
                    or any(i["code"] == "measurement_contract" for issues in evidence.measurement_issues.values() for i in issues))

    def requirements(self):
        """Stable identities survive reordering and unchanged checks across revisions."""
        return [{"id": stage["id"] + ":" + hashlib.sha256(check.encode()).hexdigest()[:12],
                 "stage": stage["id"], "check": check, "source": "planner_acceptance_interpretation"}
                for stage in self.plan or [] for check in stage["checks"]]

    @staticmethod
    def pbc_evidence(mask, actual):
        if not isinstance(actual, list) or len(actual) != 3 or any(type(flag) is not bool for flag in actual):
            return {"expected": mask, "actual": None, "status": "unknown"}
        matches = all(c == "*" or (c == "T") == flag for c, flag in zip(mask, actual))
        return {"expected": mask, "actual": actual, "status": "passed" if matches else "failed"}

    def scientific_acceptance(self, *, delivery_confirmed=False, refresh=False):
        """Summarize source-backed claims separately from successful file delivery."""
        if not refresh and self.checkpoints and self.checkpoints[-1].get("stage") == "deliver":
            final = self.checkpoints[-1].get("scientific_acceptance")
            if final:
                return deepcopy(final)
        build = next((c for c in self.checkpoints if c["stage"] == "build"), {})
        original_unmet = build.get("unmet_original_requirements", [])
        annotations = build.get("requirement_annotations", {})
        unmet = [statement for statement in original_unmet
            if annotations.get(statement, {}).get("classification", "unmet") == "unmet"
            or annotations.get(statement, {}).get("classification") == "pending_document_readback" and not delivery_confirmed]

        rows = {}
        for checkpoint in self.checkpoints:
            for row in checkpoint.get("candidate_requirement_evidence", checkpoint.get("requirement_evidence", [])):
                rows[row["id"]] = row["status"]
        plan_checks = [{"id": row["id"], "check": row["check"],
                        "status": rows.get(row["id"], "unknown"),
                        "original_clause": self.quoted_requirements.get(row["id"]),
                        "mapping": "verbatim" if row["id"] in self.quoted_requirements else "unmapped"}
                       for row in self.requirements() if row["stage"] in EXPERIMENT_SCOPES]
        mapping = {"plan_checks": plan_checks, "requirement_mapping":
                   "partial" if any(row["mapping"] == "unmapped" for row in plan_checks) else
                   "mapped" if plan_checks else "unregistered"}
        if not self.quoted_requirements and not self.expected_pbc and not unmet and not annotations and not build.get("method_limitations") and not build.get("deferred_requirements"):
            return {"status": "unregistered", "requirements": [], **mapping,
                    "scope": "registered_requirements_only",
                    "summary": ("计划检查已列出，尚未映射原题条款 / Plan checks available; original clauses unmapped"
                                if plan_checks else "原题验收条款尚未登记 / Original requirements not registered")}
        requirements = [{"id": key, "quote": quote, "status": rows.get(key, "unknown")}
                        for key, quote in self.quoted_requirements.items()]
        result = {"requirements": requirements, "scope": "registered_requirements_only", **mapping}
        if annotations:
            result["requirement_annotations"] = deepcopy(annotations)
            result["annotation_scope"] = "Explicit model classification; original declarations retained, scientific check verdicts unchanged."
        for field in ("method_limitations", "deferred_requirements"):
            if build.get(field):
                result[field] = deepcopy(build[field])
        if unmet:
            result["unmet_original_requirements"] = list(unmet)
        partial = bool(unmet) or any(row["status"] != "reported_pass" for row in requirements)
        if self.expected_pbc:
            result["pbc"] = self.pbc_evidence(self.expected_pbc, build.get("measured_pbc"))
            partial |= result["pbc"]["status"] != "passed"
        result["status"] = "partial" if partial else "covered"
        if not partial:
            result["summary"] = "已登记条款均有通过回执 / Registered requirements have passing receipts"
        if partial:
            missing = [row["quote"] for row in requirements if row["status"] != "reported_pass"]
            missing.extend(clause for clause in unmet if clause not in missing)
            if self.expected_pbc and result["pbc"]["status"] != "passed":
                actual = result["pbc"]["actual"]
                flags = "".join("T" if flag else "F" for flag in actual) if actual is not None else "?"
                missing.append(f"PBC {self.expected_pbc} → {flags}")
            result["summary"] = "部分完成 / Partial completion · " + " · ".join(missing)
        if not partial and not self.quoted_requirements and not self.expected_pbc:
            result["status"] = "unregistered"
            result["summary"] = "Original requirement acceptance remains unregistered; classification is not scientific evidence."
        return result

    def requirement_coverage(self, evidence, *, execution=None, sequence=None):
        if sequence is None:
            item = execution if execution is not None else evidence.latest_experiment()
            sequence = item.execution_sequence if item else None
        measured = evidence.measurement_reports.get(sequence, {})
        rows = []
        completed = {row["id"]: row for checkpoint in self.checkpoints
                     for row in checkpoint.get("requirement_evidence", [])}
        for requirement in self.requirements():
            if requirement["id"] in completed:
                rows.append(deepcopy(completed[requirement["id"]]))
                continue
            checks = [c for c in measured.get("constraints", []) if requirement["id"] in c.get("check_ids", [])]
            failed = any(not c["passed"] or any(not t["passed"] for t in c.get("controls", [])) or
                         any(measured.get("coverage", {}).get(r, 0) == 0 for r in c.get("regions", [])) for c in checks)
            from .measurements import coverage_issue
            issues = [{key: value for key, value in coverage_issue(region, measured.get("coverage", {}).get(region)).items()
                       if key in {"code", "field", "reason"}}
                      for region in dict.fromkeys(r for c in checks for r in c.get("regions", []))
                      if measured.get("coverage", {}).get(region, 0) == 0]
            rows.append({"id": requirement["id"], "stage": requirement["stage"],
                "status": "reported_fail" if failed else "reported_pass" if checks else "unknown",
                "execution_sequence": sequence if checks else None,
                "checks": [c["name"] for c in checks],
                **({"evidence_issues": issues} if issues else {})})
        return rows

    def protocol_issues(self, evidence):
        item = evidence.latest_experiment()
        return [issue for issue in evidence.measurement_issues.get(item.execution_sequence, [])
                if issue["code"] == "measurement_contract"] if item else []

    def is_protocol_repair(self, evidence, sandbox, path):
        """Find a Run-owned producer with a still-invalid latest measurement envelope."""
        rows = [(seq,r) for seq,r in evidence.execution_receipts.items()
                if r.get("sandbox") == sandbox and r.get("script_path") == path
                and r.get("plan_revision") == self.plan_revision and r.get("stage") == self.current]
        if not rows or (sandbox, path) not in evidence.scripts:
            return False
        sequence, _ = max(rows)
        return any(i.get("code") == "measurement_contract" for i in evidence.measurement_issues.get(sequence, []))

    def probe_ready(self, evidence):
        """Report passing input evidence without making a model stage decision.

        Reuse the existing current-execution coverage and checkpoint gates. This
        does not merge results from different candidates or infer a pass from exit 0.
        """
        if (not self.active or self.current != "probe" or self.blocked
                or self.review_request is not None or self._pending_review is not None
                or evidence.pending or evidence.executions or evidence.inline_pending
                or evidence.skill_operations or evidence.delivery_uncertainty):
            return False
        item = evidence.latest_experiment()
        if not item or item.phase != "executed" or item.exit_code != 0 or item.execution_sequence <= self.anchor:
            return False
        receipt = evidence.execution_receipts.get(item.execution_sequence, {})
        observation = evidence.experiment_observations.get(item.execution_sequence, {})
        if (receipt.get("plan_revision") != self.plan_revision
                or observation.get("outcome") in {"needs_plan_review", "blocked"}):
            return False
        measured = evidence.measurement_reports.get(item.execution_sequence, {})
        from .measurements import constraint_failures
        if (not self.uses_measurement_contract(evidence) or not measured or measured.get("assumption_invalid")
                or constraint_failures(measured) or evidence.measurement_issues.get(item.execution_sequence)):
            return False
        checks = [row for row in self.requirement_coverage(evidence, execution=item) if row["stage"] == "probe"]
        return bool(checks) and all(row["status"] == "reported_pass" for row in checks)

    def observe_execution(self, evidence, item):
        """Observe failures and stagnation, including an unassessed last result."""
        if not self.active or self.current not in {"probe", "build"}:
            return
        from .measurements import constraint_failures
        import re
        measured = evidence.measurement_reports.get(item.execution_sequence, {})
        metric = evidence.measured_objectives.get(item.execution_sequence)
        declared = self.plan[self.index]["experiment"].get("objective") if self.current == "build" else None
        failed_checks = constraint_failures(measured)
        protocol = self.protocol_issues(evidence)
        self._protocol_repairs = self._protocol_repairs + 1 if protocol else 0
        self._failed_experiments = self._failed_experiments + 1 if item.exit_code != 0 else 0
        matching = bool(metric and declared and all(metric.get(k, "") == declared.get(k, "")
                                                    for k in ("name", "direction", "unit")))
        ledger = [r for r in self.requirement_coverage(evidence) if r["stage"] == self.current]
        covered = {r["id"] for r in ledger if r["status"] == "reported_pass"}
        observed = {r["id"] for r in ledger if r["status"] != "unknown"}
        new_facts = (covered - self._covered_checks) | (observed - self._observed_checks)
        self._covered_checks.update(covered)
        self._observed_checks.update(observed)
        required = {r["id"] for r in self.requirements() if r["stage"] == self.current}
        candidate = bool(item.exit_code == 0 and not failed_checks and measured.get("kind") == "candidate"
                         and covered >= required and (not declared or matching))
        self._invalid_candidates = self._invalid_candidates + 1 if failed_checks and measured.get("kind") == "candidate" else 0
        diagnostic = bool(item.exit_code == 0 and not candidate and
                          (measured.get("kind") == "diagnostic" or declared or self.uses_measurement_contract(evidence)))
        if not protocol:
            self._diagnostic_experiments = self._diagnostic_experiments + 1 if diagnostic and not new_facts else 0
        receipt = evidence.execution_receipts.get(item.execution_sequence, {})
        stderr = receipt.get("stderr") or evidence.execution_observations.get((item.sandbox, item.path), "")
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        # Native command IDs, source versions and traceback line numbers cannot
        # disguise the same unresolved cause as scientific progress.
        cause = re.sub(r"line \d+", "line <n>", lines[-1] if lines else f"exit_code={item.exit_code}")
        inputs = {k: v for k, v in evidence.last_execution_inputs.get((item.sandbox, item.path), {}).items()
                  if k not in {"exit_code", "version", "source_version", "script_version", "command_id"}}
        category = ("execution_repair" if item.exit_code != 0 else "protocol_repair" if protocol else
                    "method_contradiction" if measured.get("assumption_invalid") else
                    "constraint_repair" if failed_checks else "diagnostic" if diagnostic else "measured_candidate")
        # Compare scientific identities and results, not prose or display
        # revision labels. Renaming a method/check cannot reset a counterexample.
        def scientific_check(check):
            return {"identity": sorted(check.get("check_ids") or [check["name"]]),
                    "regions": sorted(check.get("regions", [])), "passed": check["passed"],
                    "controls": sorted((c["name"], c["passed"]) for c in check.get("controls", []))}
        checks = sorted((scientific_check(c) for c in measured.get("constraints", [])),
                        key=lambda c: json.dumps(c, sort_keys=True))
        def numeric_facts(value):
            if isinstance(value, dict):
                if "detail_source" in value and "record_pointer" in value:
                    return {"saved_diagnostic_size": value.get("size")}
                return {k: fact for k, v in value.items() if (fact := numeric_facts(v)) is not None}
            if isinstance(value, list):
                return [fact for v in value if (fact := numeric_facts(v)) is not None]
            return value if type(value) in {bool, int, float} else None
        state = {"category": category, "cause": cause if item.exit_code != 0 else None,
                 "inputs": inputs, "environment_revision": evidence.environment_revisions.get(item.sandbox, 0),
                 "objective": metric, "constraints": checks,
                 "coverage": measured.get("coverage", {}),
                 "reported_numeric_facts": numeric_facts({k: measured.get(k, {}) for k in ("values", "measurements")})}
        fingerprint = json.dumps(state, sort_keys=True, default=str)
        previous = self._last_scientific_state
        problem = (self.current, category, cause if item.exit_code != 0 else
                   tuple(sorted(tuple(sorted(c.get("check_ids") or [c["name"]])) for c in failed_checks)))
        prior_problem = self._problem_states.get(problem, set())
        unchanged = bool(fingerprint in prior_problem and not new_facts)
        self.recovery = {"category": category, "fingerprint": fingerprint, "unchanged_evidence": unchanged,
            "execution_sequence": item.execution_sequence, "source_changed": bool(previous and
                (previous["source_key"] != (item.sandbox, item.path) or previous["source_version"] != item.version)),
            "next_action": "Repair only the listed measurement fields; keep the scientific method." if protocol else
                           "Inspect the actual failure and patch one cause, then execute." if item.exit_code != 0 else
                           "Choose one next experiment using the measured facts."}
        # Protocol correction is not scientific failure and does not erase the
        # last scientific state. Network retries never enter this observer.
        if not protocol:
            self._last_scientific_state = {"fingerprint": fingerprint, "source_version": item.version,
                "source_key": (item.sandbox, item.path)}
            self._problem_states.setdefault(problem, set()).add(fingerprint)
        reason = None
        if item.exit_code == 0 and measured.get("assumption_invalid"):
            reason = "Executed method contradiction: " + measured["contradiction"]
        elif unchanged and category in {"constraint_repair", "diagnostic"}:
            reason = "The same unresolved " + category + " recurred without changed inputs, environment or reported numeric/check evidence."
        if item.exit_code == 0 and matching and not failed_checks and measured.get("kind") not in {"diagnostic", "baseline"}:
            key = (self.current, metric["name"], metric["direction"], metric.get("unit", ""),
                   measured.get("measurement_revision", "legacy"))
            best, stagnant = self._progress.get(key, (None, 0))
            improving = best is None or (metric["value"] < best if metric["direction"] == "minimize" else metric["value"] > best)
            self._progress[key] = (metric["value"] if improving else best, 0 if improving else stagnant + 1)
            if not improving and unchanged:
                reason = "The same measured objective and evidence recurred without improvement."
        # Heuristics are observations, never a Builder decision or an execution gate.
        self.host_signal = None
        if reason:
            self.host_signal = {"reason": reason, "advisory": True,
                "execution_sequence": item.execution_sequence, "plan_revision": self.plan_revision}
            evidence.notice("structure_builder", reason, workflow_event="execution_review_signal", **self.host_signal)

    def local_repair(self, evidence):
        """Identify the current executed code/contract fault for the repair tools."""
        item = evidence.latest_experiment()
        if (not item or self.current not in EXPERIMENT_SCOPES or self.review_request
                or self.blocked or evidence.steps.current_input_blocker(evidence)
                or item.execution_sequence <= self.anchor
                or evidence.execution_receipts.get(item.execution_sequence, {}).get("plan_revision") != self.plan_revision):
            return None
        observation = evidence.experiment_observations.get(item.execution_sequence, {})
        if observation.get("outcome") in {"blocked", "needs_plan_review"}:
            return None
        if self.protocol_issues(evidence):
            return {"sandbox": item.sandbox, "script_path": item.path,
                    "execution_sequence": item.execution_sequence,
                    "next_action": f"Repair measurement protocol in {item.sandbox}/{item.path}: read the listed measurement fields, then patch or explicitly rewrite this producer. Ordinary execution failures may use a separate diagnostic script; unknown native work must be collected first."}
        return None

    def configure_tools(self, names):
        self.tool_names = frozenset(names)

    def preflight(self, delivery=None):
        if self.tool_names is None:  # Pure receipt/unit-test callers have no graph snapshot.
            return
        required = {"write_sandbox_text_file", "execute_command"}
        delivery = delivery or self.delivery
        if delivery != "report":
            required.add("run_skill_script")
            if not {"read_skill", "read_skills"} & self.tool_names:
                required.add("read_skill")
        if delivery == "document":
            required.update({"import_atom_structure_file", "inspect_atom_structure"})
        self.missing_tools = sorted(required - self.tool_names)
        if self.missing_tools:
            self.blocked = "Missing authorized tools: " + ", ".join(self.missing_tools)
            raise AgentRuntimeError("AtomSculptor capability preflight blocked: " + self.blocked +
                ". Connect the Agent to a writable/executable Sandbox, the structure_inspect Skill "
                "(Read + Run, paired with that Sandbox), and the requested Atom Structure "
                "(Inspect + Modify), as applicable. No modelling command was dispatched.")

    @property
    def stage_ids(self):
        return tuple(stage["id"] for stage in self.plan) if self.plan is not None else STAGES

    @property
    def current(self):
        return "unplanned" if self.plan is None else self.stage_ids[self.index] if self.index < len(self.stage_ids) else "complete"

    def snapshot(self, *, execution_focus=False):
        view = {"required": self.required, "active": self.active,
                "plan_source": self.plan_source,
                **({"quoted_requirements": dict(self.quoted_requirements)} if self.quoted_requirements else {}),
                **({"expected_pbc": self.expected_pbc} if self.expected_pbc else {}),
                "plan": self.plan, "current_stage": self.current,
                "delivery": self.delivery, "checkpoints": self.checkpoints, "blocked": self.blocked,
                "checkpoint_history": self.checkpoint_history,
                "routing_recoveries": self.routing_recoveries, "planner_dispatches": self.planner_dispatches,
                "builder_delegation": "blocked" if self.blocked else
                    "awaiting_plan_review" if self.review_request is not None else
                    "available",
                "missing_tools": self.missing_tools, "plan_limits": PLAN_LIMITS,
                "plan_rejections": self.plan_rejections, "plan_issues": self.plan_issues,
                "repeated_plan_rejections": self.repeated_plan_rejections,
                "assumptions": self.assumptions, "plan_revision": self.plan_revision,
                "review_request": self.review_request, "review_history": self.review_history,
                "local_checkpoints": [{k: row[k] for k in ("subtask_id", "stage", "execution_sequence", "script_path")}
                                      for row in self.subtask_history[-3:]]}
        if execution_focus:
            # Preserve all acceptance checks, but avoid repeatedly assigning the
            # whole future algorithm to each Builder model request. Full plan
            # remains in native logs and the Planner/coordinator context.
            view["plan"] = [self.plan[self.index]] if self.plan and self.index < len(self.plan) else []
            view["remaining_stages"] = list(self.stage_ids[self.index:]) if self.plan else []
            view["acceptance_checks"] = {item["id"]: item["checks"] for item in self.plan or []}
            # Full history belongs to native records / the stable frame.
            view.pop("review_history", None)
            view["checkpoint_history"] = [{"reason": row["reason"], "previous_stage": row["previous_stage"]}
                                          for row in self.checkpoint_history]
            view["checkpoints"] = [{k: v for k,v in row.items() if k not in {"observations", "requirement_evidence"}}
                                   for row in self.checkpoints]
        view["host_execution_signal"] = self.host_signal
        view["recovery"] = deepcopy(self.recovery)
        view["diagnostic_progress"] = {"steps_without_valid_candidate": self._diagnostic_experiments,
            "consecutive_invalid_candidates": self._invalid_candidates,
            "consecutive_protocol_repairs": self._protocol_repairs,
            "covered_build_check_ids": sorted(self._covered_checks),
            "observed_build_check_ids": sorted(self._observed_checks),
            "review_policy": "repeated_cause_without_evidence_change"}
        return view

    def prepare_request(self, role, request, evidence=None):
        from .tool_catalog import canonical_tools
        config = getattr(request, "config", None)
        if config is None:
            return
        config.tools = canonical_tools(role, getattr(config, "tools", None) or [])
        if role == "structure_builder" and self.routed_operation is not None:
            from .execution_steps import STEP_TOOL_MODES
            self.hide_tools(request, set(STEP_TOOL_MODES) | {"advance_modelling_stage", "run_delivery_step",
                "resume_modelling_step", "read_modelling_source", "validate_modelling_artifact", "reopen_modelling_build"})
        if role == "atom_sculptor":
            hidden = set()
            purpose = self.planner_purpose()
            if purpose is None or purpose in self._planner_purposes:
                hidden.add("planner")
            if self.review_request is not None or self.blocked:
                hidden.add("structure_builder")
            self.hide_tools(request, hidden)

    @staticmethod
    def hide_tools(request, names):
        for tool in getattr(request.config, "tools", None) or []:
            if tool.function_declarations:
                tool.function_declarations = [d for d in tool.function_declarations if d.name not in names]
        if isinstance(getattr(request, "tools_dict", None), dict):
            for name in names:
                request.tools_dict.pop(name, None)

    def accept_delegations(self, evidence, role, parts):
        names = [p.function_call.name for p in parts if getattr(p, "function_call", None)]
        if role == "structure_builder" and self.required and self.plan is None and "run_modelling_step" in names and len(names) > 1:
            return self.error("initial_plan_batch", "Submit the initial plan and first script in one run_modelling_step call, on its own.")
        if role != "atom_sculptor" or self.direct:
            return None
        if names.count("planner") + names.count("structure_builder") > 1:
            return self.error("dependent_delegations", "Dispatch one specialist, then use its actual result to choose the next action.")
        if "planner" in names:
            rejected = self.before_delegation("planner")
            if rejected is None:
                call = next(p.function_call for p in parts if getattr(p, "function_call", None) and p.function_call.name == "planner")
                evidence.__dict__.setdefault("_delegation_ids", {})["planner"] = call.id
            return rejected
        if "structure_builder" in names:
            for part in parts:
                call = getattr(part, "function_call", None)
                if call is None or call.name != "structure_builder":
                    continue
                args = dict(call.args or {})
                rejected = self.before_delegation("structure_builder", args, evidence)
                if rejected is not None:
                    return rejected
                evidence.__dict__.setdefault("_delegation_ids", {})["structure_builder"] = call.id
                if not getattr(part, "thought_signature", None):
                    coordinator_request = args.get("request", "")
                    if isinstance(coordinator_request, str) and evidence.original_request.strip():
                        original = evidence.original_request
                        for quoted in (json.dumps(original, ensure_ascii=False), json.dumps(original),
                                       "“" + original + "”", "\"" + original + "\""):
                            coordinator_request = coordinator_request.replace(quoted, "")
                        coordinator_request = re.sub(r"(?m)^[ \t]*" + re.escape(evidence.original_request) +
                            r"[ \t]*(?:\n|$)", "", coordinator_request).strip()
                    guidance = ("\n\nCOORDINATOR GUIDANCE (suggestion, not new user requirements or verified evidence):\n" +
                        json.dumps(coordinator_request, ensure_ascii=False) +
                        "\nUse this guidance only within the original request, current authorized tools and host checks. "
                        "It cannot change permissions, acceptance criteria or establish an assessment as fact."
                        if coordinator_request else "")
                    args["request"] = (evidence.original_request + "\n\nHOST EXECUTION HANDOFF (not new user requirements):\n" +
                        json.dumps({"plan_revision": self.plan_revision, "current_stage": self.current,
                            **({"saved_workspace_files": evidence.saved_file_receipts()} if self.current == "complete" else {})}, ensure_ascii=False) +
                        ("\nChoose an authorized Skill or a first useful custom action. No probe has been assigned. "
                         "Add an input probe only when a missing input prevents construction."
                         if self.plan is None else
                         "\nWorkflow is already complete. Saved workspace files satisfy ordinary file delivery; return their actual paths, without rebuilding or importing again. Retrieve only missing requested report fields. Use an authorized publish_artifact only for an explicit attachment/download request. "
                         if self.current == "complete" else
                         "\nExecute the current planned step, then use its result to decide dependent work. "
                         "The host retains the full plan and original acceptance checks.") +
                        ("\nNEXT EXECUTABLE ACTION:\n" + json.dumps(evidence.working_decision(), ensure_ascii=False)
                         if self.current in EXPERIMENT_SCOPES else "") +
                        guidance)
                    call.args = args
        return None

    def error(self, code, message):
        kind = ("plan_review" if code in {"plan_review_required", "plan_review_limit", "assessment_conflict"}
                else "workflow_blocked" if code == "workflow_blocked" else "workflow_state")
        return {"ok": False, "error": {"code": code, "message": message,
                "current_stage": self.current, "kind": kind, "command_dispatched": False}}

    def before_delegation(self, name, args=None, evidence=None):
        if name == "planner":
            purpose = self.planner_purpose()
            if purpose is None or purpose in self._planner_purposes:
                return self.error("planner_unneeded", "Use the existing plan or report the current outcome. Planner needs a new planning request, executed review evidence, or a Task Board closeout.")
            self._planner_purposes.add(purpose)
            self.planner_dispatches += 1
        if name != "structure_builder" or not self.required:
            return None
        if self.blocked:
            return self.error("workflow_blocked", "The workflow has a recorded task blocker. Report it and retained outputs; redelegating the same task cannot change that state.")
        if self.review_request is not None:
            return self.error("plan_review_required", "Return the measured review_request to Planner before resuming Builder.")
        if self.plan is not None:
            if self.current != "complete":
                self.preflight()
            self.active = True
        elif isinstance(args, dict) and evidence is not None and not evidence.continuation:
            proposal = args.get("request", "")
            try:
                operation = parse_operation_request(proposal) if isinstance(proposal, str) else None
            except ValueError:
                # Only the user's typed input is mandatory. An invalid model
                # routing suggestion can use the original free-form request.
                operation = None
                evidence.notice("structure_builder", "Using the free-form Builder route for an invalid typed routing suggestion",
                                workflow_event="modelling_route_fallback")
            if operation is not None and not operation.track_on_task_board:
                self.routed_operation = operation.model_dump(mode="json")
                self.required = False
                evidence.notice("structure_builder", "Using the existing typed operation route",
                                workflow_event="modelling_route", operation=operation.operation)
        if self.current != "complete":
            self.builder_closed = False
        return None

    def before_tool(self, role, name, args, evidence=None, *, input_paths=None):
        if (role == "structure_builder" and evidence is not None and self.pending_experiment
                and name == "execute_command"):
            rejected = self.validate_dependencies(self.pending_experiment, evidence, str(args.get("sandbox", "")), input_paths=input_paths)
            if rejected:
                return rejected
        if role == "planner" and self.requires_plan_result and name == "finish_task":
            result = report(args.get("result"))
            if result and result.get("status") == "blocked":
                if isinstance(args.get("result"), Mapping):
                    args["result"] = json.dumps(args["result"], ensure_ascii=False, separators=(",", ":"))
                return None
            parsed, self.plan_issues = validate_plan(args.get("result"))
            candidate = args.get("result")
            if self.review_request is not None:
                candidate, merge_issues = self.merge_plan_revision(report(candidate))
                parsed, self.plan_issues = (None, merge_issues) if merge_issues else validate_plan(candidate)
            if parsed is not None and self.review_request is not None:
                if (parsed["delivery"] != self.delivery or parsed["stages"][:self.index] != self.plan[:self.index]
                        or tuple(s["id"] for s in parsed["stages"]) != self.stage_ids):
                    parsed = None
                    self.plan_issues = [{"field": "result.stages", "message":
                        "Preserve completed stages and requested delivery; revise only the current and remaining stages."}]
                elif evidence is not None:
                    paths = parsed["stages"][self.index].get("experiment", {}).get("input_paths", [])
                    unknown = [p for p in paths if not any(path == p for _, path in evidence.artifact_handoffs)]
                    if unknown:
                        parsed = None
                        self.plan_issues = [{"field": f"result.stages[{self.index}].experiment.input_paths",
                            "message": "Use HOST artifact receipt paths; no producer receipt for: " + ", ".join(unknown)}]
            if parsed is None:
                self.record_plan_rejection()
                response = self.error("plan_required", "Plan rejected at " + self.plan_issues[0]["field"] + ": " +
                    self.plan_issues[0]["message"] + " Fix only the listed fields and retain valid stages/checks. "
                    "Prefer an object in finish_task.result; a legacy string must encode the object once. Unicode is supported. "
                    "Do not change delivery or remove user constraints to guess a different format.")
                response["error"].update(issues=self.plan_issues, limits=PLAN_LIMITS)
                return response
            # ADK declares result as string. Tolerate a valid object without
            # committing until the real SDK finish succeeds; serialize once.
            if isinstance(candidate, Mapping):
                args["result"] = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
        if role == "structure_builder" and self.routed_operation is not None:
            from .execution_steps import STEP_TOOL_MODES
            if name in set(STEP_TOOL_MODES) | {"advance_modelling_stage", "run_delivery_step",
                    "resume_modelling_step", "validate_modelling_artifact", "reopen_modelling_build"}:
                return self.error("typed_operation", "Use the existing typed operation's native tools.")
        if role == "structure_builder" and self.required and self.plan is None:
            from .actions import READ_DEPENDENCIES
            if name == "run_modelling_step" and not isinstance(args.get("initial_plan"), Mapping):
                return self.error("initial_plan_required", "Include the initial_plan object with the first run_modelling_step.")
            if name in READ_DEPENDENCIES | {"start_sandbox", "wait_sandbox_operation", "install_python_packages", "run_modelling_step", "run_skill_script"}:
                return None
            value = report(args.get("result")) if name == "finish_task" else None
            if value and value.get("status") in {"blocked", "failed"}:
                # Offer one factual correction, never an endless requirement to
                # invent a plan when the model identifies a real missing input.
                states = evidence.actions.sandbox_states if evidence else {}
                ready = len(states) == 1 and next(iter(states.values())) in {"ready", "running"}
                known_blocker = (self.blocked or evidence.block_reason or evidence.has_pending_native_work()
                    or evidence.steps.current_input_blocker(evidence)
                    or any(s.get("warmup_error") or (s.get("dependencies") or {}).get("state") in {"failed", "not_ready"}
                           for s in evidence.sandbox_environments.values())) if evidence else True
                can_execute = {"write_sandbox_text_file", "execute_command"} <= (self.tool_names or set())
                if ready and can_execute and not known_blocker and not self._initial_closeout_feedback_sent:
                    self._initial_closeout_feedback_sent = True
                    result = self.error("initial_plan_required", "Sandbox preparation is complete and the current task still has authorized execution tools. Continue the same task with run_modelling_step(initial_plan=..., source=...) or an applicable run_skill_script. If a particular input or other concrete prerequisite is unavailable, report that actual blocker; preparation alone is not the task result.")
                    result["error"].update(sandbox_states=dict(states), available_actions=["run_modelling_step", "run_skill_script"]
                        if "run_skill_script" in (self.tool_names or ()) else ["run_modelling_step"])
                    return result
                return None
            return self.error("initial_plan_required", "Run an authorized Skill directly, or submit the custom plan with the first run_modelling_step. Report a concrete blocker when neither is possible.")
        if not self.active or role not in {"structure_builder", "atom_sculptor"}:
            return None
        if role == "structure_builder" and (self.review_request is not None or self._pending_review is not None):
            from .actions import READ_DEPENDENCIES
            if name not in READ_DEPENDENCIES | {"finish_task"}:
                return self.error("plan_review_required", "Complete the model-requested Planner review before new execution.")
        if evidence is not None:
            repair = self.local_repair(evidence) if evidence.steps.available else None
            if repair and name == "write_sandbox_text_file" and not evidence.steps.active and str(args.get("path", "")).endswith(".py"):
                if args.get("path") != repair["script_path"] or args.get("sandbox") != repair["sandbox"] or not args.get("edits"):
                    rejected = self.error("local_repair_required", repair["next_action"])
                    rejected["error"]["repair"] = repair
                    return rejected
            pending = self.pending_experiment
            if (pending and pending["plan_revision"] == self.plan_revision and pending["stage"] == self.current
                    and role == "structure_builder" and pending.get("origin", "planner_review") != "stage"):
                path = args.get("script_path") if name == "run_modelling_step" else args.get("path") if name == "write_sandbox_text_file" else None
                argv = args.get("argv")
                if name == "execute_command" and isinstance(argv, list) and len(argv) >= 2:
                    from open_agent_world.plugin_api.sandbox import python_entrypoint
                    entry = python_entrypoint(argv)
                    if entry and entry[0] == "script":
                        path = entry[1]
                if isinstance(path, str) and path.endswith(".py") and path != pending["artifact"] and not self.is_protocol_repair(evidence, str(args.get("sandbox", "")), path):
                    rejected = self.error("planned_experiment_required", "script_path does not match the current subtask's artifact. "
                        "Correct the target field; no code was saved or executed. Do not rewrite the calculations.")
                    rejected["error"].update(field="script_path", expected_script_path=pending["artifact"],
                        actual_script_path=path, subtask_id=pending["subtask_id"])
                    return rejected
            latest = evidence.latest_experiment()
            from .delivery import is_independent_validation
            independent_validation = name == "run_skill_script" and is_independent_validation(args, evidence)
            observation = evidence.experiment_observations.get(latest.execution_sequence) if latest else None
            if observation and observation["outcome"] == "needs_plan_review" and observation["plan_revision"] == self.plan_revision and name not in {"finish_task"} and not (
                    name == "advance_modelling_stage" and args.get("stage") == "refine" and args.get("outcome")):
                return self.error("plan_review_required", "Return the measured contradiction through finish_task "
                    "status=needs_plan_review and reason describing the measured contradiction before new construction; preserve the executed source and measurements. "
                    "To correct your recorded decision, call advance_modelling_stage(stage='refine', outcome, assumption_invalid, reason) without next_experiment.")
            if observation and observation["outcome"] == "blocked" and observation["plan_revision"] == self.plan_revision and name != "finish_task":
                return self.error("workflow_blocked", "Report the measured blocker through finish_task; do not resume construction implicitly.")
            if self.current in EXPERIMENT_SCOPES and latest and (observation is None or observation["plan_revision"] != self.plan_revision) and name in {"run_modelling_step", "write_sandbox_text_file", "execute_command", "run_skill_script",
                                                          "import_atom_structure_file", "replace_atom_structure"}:
                if independent_validation or name == "run_modelling_step" and isinstance(args.get("previous_assessment"), Mapping):
                    return None  # Composite validates and commits before native operations.
                assessment = ("Include previous_assessment in the next modelling-step action, or use "
                              if evidence.steps.available else "Assess the finished script with ")
                return self.error("experiment_observation_required", assessment +
                    "advance_modelling_stage(stage='observe', outcome=...) "
                    "for an assessment without another code action. Omitted receipt fields are filled from "
                    "the latest finished execution; explicit fields must match it. "
                    "Record actual evidence; exit_code=0 is not acceptance.")
        if name == "finish_task":
            value = report(args.get("result"))
            if value and value.get("status") == "subtask_complete":
                if role != "structure_builder":
                    return self.error("subtask_role", "Only the executing Builder can return a local checkpoint.")
                rejected = self.prepare_subtask_finish(value, evidence)
                if rejected:
                    return rejected
                args["result"] = json.dumps(self._pending_subtask, ensure_ascii=False, separators=(",", ":"))
                return None
            if value and value.get("status") == "needs_plan_review":
                self._pending_review = None
                blocker = evidence.steps.current_input_blocker(evidence) if evidence else None
                if blocker:
                    response = self.error("input_dependency_blocked", "The native input guard failed before modelling execution. "
                        "Return finish_task status=blocked with this guard diagnosis; an old science execution is not new review evidence.")
                    response["error"]["diagnosis"] = blocker["diagnosis"]
                    return response
                latest = evidence.latest_experiment() if evidence else None
                if self.review_request is not None:
                    return self.error("plan_review_required", "Complete the pending Planner review before requesting another.")
                value = dict(value)
                reason = value.get("reason")
                reason_source = {"kind": "explicit finish_task argument"}
                observation = evidence.experiment_observations.get(latest.execution_sequence, {}) if latest else {}
                matching = bool(latest and observation.get("outcome") == "needs_plan_review"
                    and observation.get("plan_revision") == self.plan_revision
                    and observation.get("sandbox") == latest.sandbox and observation.get("script_path") == latest.path
                    and observation.get("script_version") == latest.version and observation.get("command_id") == latest.command_id)
                if (reason is None or isinstance(reason, str) and not reason.strip()) and matching:
                    parts = [f"{key}: {observation[key]}" for key in ("hypothesis", "measurement", "next_step")
                             if isinstance(observation.get(key), str) and observation[key].strip()]
                    if parts:
                        reason = "; ".join(parts)
                        reason_source = {"kind": "recorded Builder assessment",
                            "execution_sequence": latest.execution_sequence, "plan_revision": self.plan_revision}
                        value.update(reason=reason)
                if not isinstance(reason, str) or not reason.strip():
                    response = self.error("review_reason_required", "finish_task.result.reason must describe the measured contradiction or invalid assumption; aim for 800 characters.")
                    response["error"].update(field="finish_task.result.reason",
                        actual_chars=len(reason) if isinstance(reason, str) else None)
                    return response
                import posixpath
                value = dict(value)
                sandbox = value.get("sandbox") or (latest.sandbox if latest else None)
                script_path = value.get("script_path") or (latest.path if latest else None)
                value.update(sandbox=sandbox, script_path=script_path)
                if not isinstance(sandbox, str) or not isinstance(script_path, str):
                    return self.error("review_execution_required", "Supply the observed sandbox and script_path strings.")
                item = evidence.scripts.get((sandbox, posixpath.normpath(script_path))) if evidence else None
                if (not item or item.phase != "executed" or type(item.exit_code) is not int
                        or item.execution_sequence <= self.anchor or self.current not in {"probe", "build"}):
                    return self.error("review_execution_required", "Request review with sandbox and script_path of an observed finished execution.")
                if item is not latest:
                    return self.error("review_execution_required", "The explicit review receipt differs from the latest assessed execution; no review was committed.")
                if any(r.get("execution_sequence") == item.execution_sequence and r.get("stage") == self.current
                       for r in self.review_history):
                    return self.error("review_evidence_unchanged", "This execution was already reviewed. Execute the revised experiment or report its concrete blocker; a new delegation is not new evidence.")
                value["reason_source"] = reason_source
                self._pending_review = {"reason": reason, "reason_source": reason_source, "stage": self.current,
                    "sandbox": item.sandbox, "script_path": item.path, "script_version": item.version,
                    "exit_code": item.exit_code, "execution_sequence": item.execution_sequence,
                    "observations": evidence.execution_observations.get((item.sandbox, item.path), "")}
                from copy import deepcopy
                self._pending_review.update(measurements=deepcopy(evidence.measurement_reports.get(item.execution_sequence)),
                    measurement_issues=deepcopy(evidence.measurement_issues.get(item.execution_sequence, [])),
                    working_decision=evidence.working_decision(),
                    assumptions_to_reconsider=deepcopy(self.assumptions),
                    review_question="Builder requested review with this reason and native execution. "
                        "Distinguish an implementation/protocol repair from a scientific contradiction; "
                        "decide the appropriate next experiment or plan revision. Preserve valid intermediates "
                        "and user requirements; untested assumptions remain hypotheses.")
                args["result"] = json.dumps(value, ensure_ascii=False)
                return None
            if value and value.get("status") in {"blocked", "failed"}:
                return None
        if self.blocked:
            return self.error("workflow_blocked", "This modelling workflow is blocked; report the actual blocker.")
        if name == "finish_task" and self.current != "complete":
            return self.error("stage_incomplete", "Complete the current stage with advance_modelling_stage "
                "and actual receipts, or finish with JSON status=blocked/failed and the actual limitation.")
        argv = args.get("argv") or []
        command = argv[0] if isinstance(argv, list) and argv else None
        if (name == "run_skill_script" and command in {"validate_structure", "validate_nanotube"} and self.current == "probe"
                and (evidence is None or not is_independent_validation(args, evidence))):
            return self.error("stage_incomplete", "Execute a saved probe script and advance probe before candidate validation.")
        if ((name == "run_skill_script" and command == "to_atomsculptor_document")
                or name in {"import_atom_structure_file", "replace_atom_structure"}):
            if self.current != "deliver":
                return self.error("stage_incomplete", "Finish probe and build checkpoints before conversion/import.")
        return None

    def observe_finish(self, role, args, response, evidence=None, *, local_handoff=False):
        # Only a real SDK finish_task success commits the report, not thoughts
        # or a coordinator's paraphrase/deferred task marker.
        if response != "Task completed." and not (isinstance(response, Mapping) and response.get("result") == "Task completed."):
            if role in {"structure_builder", "atom_sculptor"}:
                self._pending_review = None
                self._pending_subtask = None
            return
        # Host-filled receipts can exceed the model's plan/result text bound.
        # Commit only the exact prevalidated SDK argument, without reparsing it
        # through a limit intended for untrusted model-authored plans.
        pending = self._pending_subtask if role == "structure_builder" else None
        local_result_matches = bool(pending and args.get("result") == json.dumps(pending, ensure_ascii=False, separators=(",", ":")))
        value = pending if local_result_matches else report(args.get("result"))
        if local_handoff:
            if role == "structure_builder":
                self.builder_closed = True
            return  # Native task is finished; scientific plan/measurements are still usable.
        if role == "structure_builder" and (not self.required or self.current == "complete" or value and value.get("status") in {"blocked", "failed"}):
            self.builder_closed = True
        if role == "planner" and self.requires_plan_result:
            if value and value.get("status") == "blocked":
                self.blocked = value.get("limitations") or "Planner reported blocked"
                return
            parsed = plan(value)
            if parsed:
                self.commit_plan(parsed, source="planner", evidence=evidence)
        elif (self.active and role == "structure_builder" and value
              and value.get("status") == "subtask_complete" and local_result_matches):
            checkpoint = self._pending_subtask
            self._pending_subtask = None
            self.subtask_history.append(checkpoint)
            self.schedule_experiment(checkpoint["next_experiment"], origin="subtask", evidence=evidence)
        elif (self.active and role in {"structure_builder", "atom_sculptor"} and value
              and value.get("status") == "needs_plan_review" and self._pending_review is not None):
            self.review_request = self._pending_review
            self.review_history.append({"plan_revision": self.plan_revision, **self.review_request})
            self._pending_review = None
        elif self.active and role in {"structure_builder", "atom_sculptor"} and value and value.get("status") in {"blocked", "failed"}:
            self.blocked = value.get("limitations") or value.get("status")

    def assess_previous(self, evidence, assessment, *, reuse_recorded=False):
        from .execution_steps import ASSESSMENT_SCHEMA, argument_error
        def field_error(message, *fields):
            rejected = self.error("assessment_fields", message)
            rejected["error"].update(fields=list(fields), invalid_fields=list(fields),
                field_paths=["previous_assessment." + key for key in fields])
            return rejected

        if not isinstance(assessment, Mapping):
            rejected = self.error("assessment_fields", "Supply previous_assessment as an object.")
            rejected["error"].update(invalid_fields=["previous_assessment"], field_paths=["previous_assessment"])
            return rejected
        assessment = dict(assessment)
        # Empty legacy receipt copies have always meant host-fill, not a stale ID.
        for key in ("command_id", "sandbox", "script_path"):
            if key in assessment and (assessment[key] is None or isinstance(assessment[key], str) and not assessment[key].strip()):
                assessment.pop(key)
        # Revision copies are checked as receipt identity below, preserving the
        # existing stale-receipt diagnostic even for a mistyped revision.
        invalid = argument_error("previous_assessment", {k: v for k, v in assessment.items() if k != "plan_revision"}, ASSESSMENT_SCHEMA)
        if invalid:
            fields = invalid["error"]
            rejected = self.error("assessment_fields", "Correct the listed previous_assessment fields; no execution ran.")
            rejected["error"].update({key: fields[key] for key in
                ("fields", "missing_fields", "unexpected_fields", "invalid_fields", "required_fields", "expected_fields")})
            rejected["error"]["field_paths"] = ["previous_assessment." + key for key in fields["fields"]]
            return rejected
        if not isinstance(assessment.get("structure_path", ""), str):
            return field_error("structure_path must be a string.", "structure_path")
        latest = evidence.latest_experiment()
        if latest is None:
            return self.error("execution_required", "No finished experiment is awaiting assessment; run a saved script first.")
        # The host already knows which execution is latest. A missing receipt
        # field is filled from that record instead of forcing the model to echo
        # identifiers it can only copy; a contradictory value still rejects the
        # whole step so stale results are never assessed as current.
        assessment = dict(assessment)
        for field, actual in (("command_id", latest.command_id), ("sandbox", latest.sandbox),
                              ("script_path", latest.path)):
            supplied = assessment.get(field)
            if supplied is None or (isinstance(supplied, str) and not supplied.strip()):
                assessment[field] = actual
            elif supplied != actual:
                return self.error("assessment_receipt",
                                  "Assess the latest confirmed execution: command_id="
                                  f"{latest.command_id}, sandbox={latest.sandbox}, script_path={latest.path}. "
                                  "Omit these receipt fields and the host fills them; stale results cannot be assessed.")
        if type(assessment.get("complete_stage", False)) is not bool:
            return field_error("complete_stage must be boolean.", "complete_stage")
        if (assessment["outcome"] not in {"continue", "ready", "needs_plan_review", "blocked"}
                or type(assessment.get("assumption_invalid", False)) is not bool):
            fields = [key for key in ("outcome", "assumption_invalid")
                      if key == "outcome" and assessment[key] not in {"continue", "ready", "needs_plan_review", "blocked"}
                      or key == "assumption_invalid" and type(assessment.get(key, False)) is not bool]
            return field_error("Use the declared outcome and boolean assumption_invalid.", *fields)
        objective = assessment.get("objective")
        if objective is not None:
            invalid = argument_error("objective", objective, ASSESSMENT_SCHEMA["properties"]["objective"])
            if invalid:
                rejected = field_error("Correct the listed objective fields.",
                    *("objective." + key for key in invalid["error"]["fields"]))
                for key in ("missing_fields", "unexpected_fields", "invalid_fields"):
                    rejected["error"][key] = ["objective." + field for field in invalid["error"][key]]
                return rejected
            if not finite_number(objective.get("value")):
                return field_error("Use a finite measured numeric objective value.", "objective.value")
            if not isinstance(objective.get("unit", ""), str):
                return field_error("objective.unit must be a string.", "objective.unit")
        if ("plan_revision" in assessment and (type(assessment["plan_revision"]) is not int
                or assessment["plan_revision"] != self.plan_revision)):
            return self.error("assessment_receipt", "The assessed plan revision is stale. "
                              "Use the current_experiment receipt; omit copied receipt fields to use host facts.")
        previous = evidence.experiment_observations.get(latest.execution_sequence)
        if reuse_recorded and previous and previous["plan_revision"] == self.plan_revision:
            if (previous["script_version"] != latest.version or previous["command_id"] != latest.command_id
                    or previous["sandbox"] != latest.sandbox or previous["script_path"] != latest.path):
                return self.error("assessment_receipt", "Stored assessment does not match the current execution receipt.")
            if ((assessment.get("assumption_invalid") is True or assessment["outcome"] in {"needs_plan_review", "blocked"})
                    and previous["outcome"] not in {"needs_plan_review", "blocked"}):
                return self.error("assessment_conflict", "Keep the original assessment. Report the new contradiction "
                                  "through finish_task status=needs_plan_review/blocked with this execution; do not run new code.")
            if ("next_experiment" in assessment and assessment["next_experiment"] != previous.get("next_experiment")):
                return self.error("assessment_restatement", "This assessment is already recorded. Omit previous_assessment and retry only the rejected execution fields; the host retains the confirmed next_experiment.")
            # Consume the immutable host record, never replace its measurements,
            # objective, outcome or progress with redundant model wording.
            from copy import deepcopy
            result = {"ok": True, "observation": deepcopy(previous), "assessment_reused": True,
                      "next_stage": self.current, "next_action": previous["next_step"]}
        else:
            result = self.advance(evidence, "observe", **{k: v for k, v in assessment.items()
                if k not in {"command_id", "complete_stage", "structure_path", "script_version", "plan_revision"}})
        if result.get("ok") and assessment.get("complete_stage") and result.get("checkpoint_status") != "completed":
            return self.advance(evidence, self.current, assessment["sandbox"], assessment["script_path"],
                                structure_path=assessment.get("structure_path", ""), reason=result["observation"]["measurement"])
        return result

    def execution_artifact_paths(self, evidence, item):
        """Current native artifact bindings, shared by schema and checkpoint advice."""
        measured = evidence.measurement_reports.get(item.execution_sequence, {}) if item else {}
        return list(dict.fromkeys(a["path"] for a in measured.get("artifacts", [])
            if (bound := evidence.artifact_handoffs.get((item.sandbox, a["path"])))
            and bound.get("execution_sequence") == item.execution_sequence))

    def checkpoint_candidate_paths(self, evidence, item, *, stage=None, anchor=None):
        """Possible selections for this assessment, using the current path bindings."""
        paths = self.execution_artifact_paths(evidence, item)
        anchor = self.anchor if anchor is None else anchor
        if (stage or self.current) == "build" and self.delivery != "report":
            for (sandbox, path), artifact in evidence.artifact_handoffs.items():
                sequence = artifact.get("execution_sequence")
                if (sandbox == item.sandbox and type(sequence) is int and anchor < sequence < item.execution_sequence
                        and artifact.get("plan_revision") == self.plan_revision
                        and artifact.get("candidate_eligible") and artifact.get("content_digest") and artifact.get("version_id")
                        and not evidence.measurement_issues.get(sequence)
                        and not evidence.measurement_reports.get(sequence, {}).get("assumption_invalid")
                        and not evidence.experiment_observations.get(sequence, {}).get("assumption_invalid")
                        and all(check["status"] == "reported_pass" for check in self.requirement_coverage(
                            evidence, sequence=sequence) if check["stage"] == "build")):
                    paths.append(path)
        return paths

    def delivery_selection(self, evidence, sandbox, structure_path):
        """Project the same evidence gate that will actually accept a reselection."""
        build = next((c for c in self.checkpoints if c.get("stage") == "build"), {})
        checked = self.experiment_checkpoint(evidence, "build", sandbox, build.get("script_path", ""), structure_path, reselect=True)
        issue = checked.get("error", {})
        if checked.get("ok"):
            return {"eligible": True, "next_action": "Use advance_modelling_stage(stage='refine', sandbox, structure_path, reason); include the confirmed target after import."}
        if issue.get("code") == "validation_required":
            return {"eligible": True, "validation_required": True,
                    "next_action": "Independently validate this eligible candidate with validate_modelling_artifact, then refine its selection; include the confirmed target after import."}
        return {"eligible": False, "reason": issue.get("code"),
                "message": issue.get("message"), "artifact_paths": issue.get("artifact_paths", []),
                "next_action": "Deliver the candidate already selected at build or choose an eligible path from the reported artifact_paths. File validation alone does not establish the missing scientific candidate binding. If new evidence or construction is needed, reopen_modelling_build(reason=...)."}

    def checkpoint_arguments(self, evidence, structure_path=""):
        """Offer the existing completion gate without changing an assessment."""
        if self.current != "build" or self.delivery == "report" or not self.active:
            return None
        item = evidence.latest_experiment()
        if item is None or evidence.executions or evidence.pending or evidence.inline_pending or evidence.skill_operations:
            return None
        paths = [path for (box, path), output in evidence.outputs.items()
                 if box == item.sandbox and output.get("phase") == "validated"
                 and (not structure_path or path == structure_path)
                 and self.experiment_checkpoint(evidence, self.current, item.sandbox, item.path, path).get("ok")]
        if len(paths) != 1:
            return None
        return {"stage": self.current, "sandbox": item.sandbox, "script_path": item.path, "structure_path": paths[0]}

    def ready_execution(self, evidence):
        """The current stage's immutable ready assessment, never a prior checkpoint."""
        item = evidence.latest_experiment()
        observation = evidence.experiment_observations.get(item.execution_sequence, {}) if item else {}
        if (self.active and self.current in EXPERIMENT_SCOPES and item and item.execution_sequence > self.anchor
                and observation.get("plan_revision") == self.plan_revision
                and observation.get("stage") == self.current and observation.get("outcome") == "ready"):
            return item
        return None

    @staticmethod
    def flag_recovery(sources):
        actions = []
        if "model_observation" in sources:
            actions.append("If the recorded observation is mistaken, correct it with advance_modelling_stage(stage='refine', outcome, assumption_invalid, reason).")
        if "native_measurement" in sources:
            actions.append("The script measurement still has assumption_invalid=true. Execute a saved script to emit corrected measurements from retained data or new evidence as appropriate; refine cannot alter script measurements. Preserve real contradictions and failed checks.")
        return " ".join(actions)

    def experiment_checkpoint(self, evidence, stage, sandbox, script_path, structure_path="", *, reselect=False):
        """Read the existing checkpoint gates without committing state or dispatching tools.

        Advance and next-action guidance share these checks, so a prompt cannot
        recommend a local continuation when the recorded decision is ready.
        """
        import posixpath
        if self.blocked or stage not in EXPERIMENT_SCOPES or stage != self.current and not (reselect and stage == "build" and self.current in {"deliver", "complete"}):
            return self.error("stage_order", "Advance only the current stage; blocked workflows cannot resume implicitly.")
        if self.review_request is not None or self._pending_review is not None:
            return self.error("plan_review_required", "Complete the current Planner review before advancing.")
        proof = {"stage": stage}
        item = evidence.scripts.get((sandbox, posixpath.normpath(script_path)))
        if (not item or item.phase != "executed" or type(item.exit_code) is not int or item.exit_code != 0
                or item.execution_sequence <= (next((c["execution_sequence"] for c in self.checkpoints if c["stage"] == "probe"), 0) if reselect else self.anchor)):
            return self.error("execution_required", "Save and successfully execute this stage's Python script. "
                "An older stage's execution, failed command or unexecuted edit cannot advance it.")
        observation = evidence.experiment_observations.get(item.execution_sequence)
        if observation is None or observation["plan_revision"] != self.plan_revision:
            return self.error("experiment_observation_required", "Record this execution with stage='observe' "
                "before advancing. Keep numeric measurement in code and the assessment concise.")
        if evidence.experiment_observations[item.execution_sequence]["outcome"] in {"needs_plan_review", "blocked"}:
            return self.error("plan_review_required", "Resolve the reported contradiction/blocker before advancing.")
        measured = evidence.measurement_reports.get(item.execution_sequence, {})
        from .measurements import constraint_failures
        if measured.get("assumption_invalid") or observation.get("assumption_invalid"):
            sources = [name for name, row in (("native_measurement", measured), ("model_observation", observation)) if row.get("assumption_invalid")]
            action = self.flag_recovery(sources)
            rejected = self.error("candidate_contradiction", action)
            rejected["error"].update(execution_sequence=item.execution_sequence,
                flag_sources=sources, recorded_outcome=observation.get("outcome"), recovery={"next_action": action})
            return rejected
        if failures := constraint_failures(measured):
            response = self.error("candidate_constraints", "This execution reports failed checks or untested populations. "
                "Inspect the listed evidence; repair the record, repair the candidate, or request plan review as appropriate.")
            response["error"]["evidence_issues"] = failures
            response["error"]["recovery"] = {"next_action":
                "If a different experiment can distinguish the remaining scientific uncertainty, "
                "state that question and execute it. Otherwise finish_task with status=blocked, "
                "saved artifact paths and the measured unmet clauses. This preserves partial work "
                "without claiming this checkpoint passed. Request plan review when a new planning "
                "decision is needed; repeating the same negative evidence does not require another review."}
            return response
        if evidence.measurement_issues.get(item.execution_sequence):
            return self.error("measurement_contract", "Repair the malformed measurement record before claiming this stage checkpoint.")
        # Versioned/typed evidence opts into requirement coverage. Retained
        # legacy unstructured Runs keep their independent native gates.
        typed = self.uses_measurement_contract(evidence)
        if stage == "probe" and typed:
            missing = [r["id"] for r in self.requirement_coverage(evidence, execution=item)
                       if r["stage"] == stage and r["status"] != "reported_pass"]
            if missing:
                response = self.error("requirement_evidence", "The assessed PROBE execution has not covered every probe check. "
                    "Use its actual populations and HOST check_ids; a later build result cannot replace this evidence.")
                response["error"]["missing_check_ids"] = missing
                return response
        if stage == "build" and typed:
            missing = [r["id"] for r in self.requirement_coverage(evidence, execution=item)
                       if r["stage"] == "build" and r["status"] != "reported_pass"]
            candidate_paths = self.checkpoint_candidate_paths(evidence, item, stage=stage, anchor=next((c["execution_sequence"] for c in self.checkpoints if c["stage"] == "probe"), 0) if reselect else None) if self.delivery != "report" else []
            selected = evidence.artifact_handoffs.get((sandbox, structure_path), {})
            prior_selected = (structure_path in candidate_paths
                              and selected.get("execution_sequence") != item.execution_sequence)
            # Comparison evidence can be diagnostic when execution found no new winner.
            if not prior_selected and (measured.get("kind") != "candidate" or missing):
                issues = []
                if measured.get("kind") != "candidate":
                    issues.append({"field": "measurements.kind", "actual": measured.get("kind"),
                        "expected": "candidate", "message": "Diagnostic/baseline records do not complete build. "
                        "Report candidate evidence only when the executed result is a candidate."})
                if missing:
                    issues.append({"field": "constraints.check_ids", "missing_check_ids": missing,
                        "message": "Measure these unmet requirements on this candidate and use their HOST check_ids."})
                response = self.error("requirement_evidence", " ".join(issue["message"] for issue in issues))
                response["error"].update(issues=issues, missing_check_ids=missing,
                                         actual_kind=measured.get("kind"), expected_kind="candidate")
                return response
            if self.delivery != "report":
                paths = candidate_paths
                if not paths:
                    response = self.error("requirement_artifact", "The current measurements have no artifact binding. "
                        "Record the actual saved candidate in measurements.artifacts, then pass its path as structure_path.")
                    response["error"].update(field="measurements.artifacts", artifact_paths=[])
                    return response
                if not structure_path:
                    response = self.error("structure_path_required", "Supply structure_path from the current artifact_paths. "
                        "The artifact bindings already exist; do not regenerate them just to fill this argument.")
                    response["error"].update(field="structure_path", artifact_paths=paths,
                        candidate_validation={path: "validated" if evidence.outputs.get((sandbox, path), {}).get("phase") == "validated" else "validate_modelling_artifact required" for path in paths})
                    return response
                chosen = observation.get("structure_path")
                if not reselect and observation["outcome"] == "ready" and chosen in paths and structure_path != chosen:
                    response = self.error("requirement_artifact", "This assessment already selected a candidate. "
                        "Validate and complete the checkpoint using the recorded path.")
                    response["error"].update(field="structure_path", actual=structure_path, artifact_paths=[chosen])
                    return response
                if structure_path not in paths:
                    response = self.error("requirement_artifact", "structure_path does not match an eligible candidate version. "
                        "Select the intended bound path, or report the actual candidate binding if it is missing.")
                    response["error"].update(field="structure_path", actual=structure_path, artifact_paths=paths)
                    return response
        proof.update(sandbox=sandbox, script_path=item.path, script_version=item.version,
                     command_id=item.command_id, execution_sequence=item.execution_sequence,
                     requirement_evidence=[r for r in self.requirement_coverage(evidence, execution=item) if r["stage"] == stage],
                     observations=evidence.execution_observations.get((sandbox, item.path), ""))
        if stage == "build" and self.delivery != "report":
            if not structure_path:
                paths = self.execution_artifact_paths(evidence, item)
                response = self.error("structure_path_required" if paths else "requirement_artifact",
                    "Select structure_path from the saved artifact_paths, then validate that candidate." if paths else
                    "This execution has no saved candidate artifact. Continue construction and record its actual saved structure before completing build; there is no candidate to validate yet.")
                response["error"].update(field="structure_path", artifact_paths=paths)
                return response
            output = evidence.outputs.get((sandbox, posixpath.normpath(structure_path)))
            candidate = evidence.artifact_handoffs.get((sandbox, structure_path), {})
            version = candidate.get("version_id")
            validation_matches = output and (output.get("version_id") == version if version else
                output.get("execution_sequence", -1) >= item.execution_sequence)
            if not validation_matches or output.get("phase") != "validated":
                rejected = self.error("validation_required", "Independently validate this saved candidate with validate_modelling_artifact, then retry the candidate selection in deliver or complete the build checkpoint. No reconstruction is required for a missing validation receipt.")
                rejected["error"].update(sandbox=sandbox, structure_path=structure_path,
                    retry_tool="validate_modelling_artifact", recovery={"next_action":
                    "Call validate_modelling_artifact(sandbox, skill=<authorized structure_inspect reference>, structure_path, checks=<task acceptance parameters>), then retry the original checkpoint/selection.",
                    "arguments": {"sandbox": sandbox, "structure_path": structure_path}})
                return rejected
            proof.update(structure_path=output["path"])
            actual = output.get("measurements", {}).get("pbc")
            mask = next(item for item in self.plan if item["id"] == stage).get("expected_pbc", self.expected_pbc)
            if mask and (mask != "***" or self.expected_pbc not in {None, "***"}):
                boundary = self.pbc_evidence(mask, actual)
                if mask != "***" and boundary["status"] != "passed":
                    rejected = self.error("candidate_pbc", "The saved candidate does not establish the planned cell-axis boundaries. "
                        "Correct the candidate or report the original requirement unmet. If an alternative is in scope, "
                        "review the build plan with its actual boundary conditions before delivery; the original expectation is retained.")
                    rejected["error"].update(boundary)
                    return rejected
                proof["measured_pbc"] = boundary["actual"]
            if version:
                proof["selected_candidate"] = {key: candidate[key] for key in (
                    "path", "sandbox", "version_id", "content_digest", "command_id", "execution_sequence")}
                proof["candidate_requirement_evidence"] = [row for row in self.requirement_coverage(
                    evidence, sequence=candidate["execution_sequence"]) if row["stage"] == "build"]
        if stage == "build":
            selected_sequence = proof.get("selected_candidate", {}).get("execution_sequence", item.execution_sequence)
            metadata = evidence.measurement_reports.get(selected_sequence, {}).get("metadata", {})
            unmet = metadata.get("unmet_original_requirements")
            if isinstance(unmet, list):
                clauses = [text for text in unmet if isinstance(text, str) and text.strip()]
                if clauses:
                    proof["unmet_original_requirements"] = clauses
            for field in ("method_limitations", "deferred_requirements"):
                value = metadata.get(field)
                if isinstance(value, list):
                    proof[field] = deepcopy(value)
        return {"ok": True, "checkpoint": proof}

    def reopen_build(self, evidence, reason):
        """Reopen this active task without erasing its checkpoints or native versions."""
        if (not self.active or self.current not in {"deliver", "complete"} or self.builder_closed
                or self.blocked or evidence.block_reason or self.review_request or self._pending_review
                or evidence.closing_reason or evidence.has_pending_native_work()
                or (evidence.continuation or {}).get("script_restored") is False
                or any(evidence.confirmed.get(t) != r for t, r in evidence.imports.items())
                or any((evidence.continuation or {}).get(k) for k in (
                    "pending_operations", "pending_skill_operations", "unknown_executions", "unknown_imports"))):
            return self.error("reopen_unavailable", "Reopen build only within the active unfinished task after resolving pending/unknown work and imported revision confirmations. No history changed.")
        if not isinstance(reason, str) or not reason.strip():
            return self.error("reopen_reason", "State the observed problem to repair; the original requirements remain unchanged.")
        build_index = self.stage_ids.index("build")
        previous = {"reason": reason, "previous_stage": self.current,
                    "checkpoints": deepcopy(self.checkpoints[build_index:]),
                    "imports": dict(evidence.imports), "confirmations": dict(evidence.confirmed),
                    "delivery_receipts": deepcopy(evidence.delivery_receipts)}
        self.checkpoint_history.append(previous)
        self.checkpoints = self.checkpoints[:build_index]
        self.index = build_index
        self.anchor = evidence.execution_sequence
        self.host_signal = self.recovery = None
        self._last_scientific_state = None
        self.pending_experiment = None
        self.schedule_experiment(self.plan[build_index]["experiment"], origin="stage", evidence=evidence)
        # Native documents stay intact. Only this run's active build-dependent
        # confirmations are retired; the next import must read the live revision.
        evidence.imports.clear()
        evidence.confirmed.clear()
        evidence.delivery_receipts.clear()
        evidence.delivery_issue = None
        evidence.correction_feedback = None
        evidence.notice("structure_builder", "Build reopened for an explicit repair; prior versions retained",
                        workflow_event="build_reopened", **previous)
        return {"ok": True, "changed": True, "next_stage": "build", "history_index": len(self.checkpoint_history)-1,
                "next_action": "Repair the saved modelling source or create a repair script, execute it, assess the new result and validate the selected candidate. Original requirements and historical failures are retained. A changed delivery needs a fresh import/read-back."}

    def advance(self, evidence, stage, sandbox="", script_path="", structure_path="", target="", reason="",
                hypothesis="", measurement="", outcome="", next_step="", objective=None, assumption_invalid=None, next_experiment=None, delivery="", requirement_updates=None):
        import posixpath
        from .execution_steps import normalize_advance_arguments
        values = dict(stage=stage, structure_path=structure_path, target=target, delivery=delivery, outcome=outcome)
        if assumption_invalid is not None:
            values["assumption_invalid"] = assumption_invalid
        normalize_advance_arguments(values, evidence)
        structure_path, target, delivery = (values.get(k, "") for k in ("structure_path", "target", "delivery"))
        if assumption_invalid is None:
            assumption_invalid = False
        if not self.active:
            return self.error("workflow_not_active", "This operation has no staged custom-modelling workflow.")
        if requirement_updates == []:
            requirement_updates = None
        if requirement_updates is not None:
            from jsonschema import Draft202012Validator
            problems = []
            if self.current not in {"deliver", "complete"}:
                problems.append("requirement_updates is available only in deliver/complete, not " + self.current + "; to correct the recorded decision use refine with outcome, assumption_invalid and reason instead")
            if stage != "refine" or not reason.strip():
                problems.append("use stage=refine and a nonempty reason")
            if delivery or next_experiment is not None or structure_path or outcome:
                problems.append("do not mix requirement classification with delivery, next_experiment, structure_path or outcome")
            if evidence.has_pending_native_work() or evidence.block_reason or self.blocked or self.review_request:
                problems.append("resolve pending work or the recorded blocker/review first")
            failures = list(Draft202012Validator(REQUIREMENT_UPDATES_SCHEMA).iter_errors(requirement_updates))
            if failures:
                problems.append("invalid requirement_updates: " + failures[0].message)
            if problems:
                return self.error("requirement_correction", "; ".join(problems) + ". No declaration or scientific check changed.")
            build = next((row for row in self.checkpoints if row["stage"] == "build"), {})
            declarations = build.get("unmet_original_requirements", [])
            if any(row["statement"] not in declarations for row in requirement_updates):
                return self.error("requirement_correction", "Copy statement exactly from the saved unmet declarations; original requirements and checks cannot be edited here.")
            previous = deepcopy(build.get("requirement_annotations", {}))
            annotations = {**previous, **{row["statement"]: deepcopy(row) for row in requirement_updates}}
            confirmed = self.current == "complete" and any(row.get("target") in evidence.imports and row.get("revision") == evidence.confirmed.get(row.get("target")) == evidence.imports.get(row.get("target")) for row in self.checkpoints if row["stage"] == "deliver")
            for row in annotations.values():
                if row["classification"] == "pending_document_readback" and confirmed:
                    row["resolved_by"] = {"source": "native confirmed document", "revisions": dict(evidence.confirmed)}
            if annotations == previous:
                return self.error("unchanged_requirement_classification", "This exact classification is already recorded; no new evidence or state change. Use the current acceptance summary and finish_task, or correct a different actual issue.")
            build["requirement_annotations"] = annotations
            build.setdefault("requirement_annotation_history", []).append({"previous": previous, "reason": reason,
                "plan_revision": self.plan_revision, "execution_sequence": evidence.execution_sequence})
            acceptance = self.scientific_acceptance(delivery_confirmed=confirmed, refresh=True)
            final = next((row for row in reversed(self.checkpoints) if row["stage"] == "deliver"), None)
            if final is not None:
                old = final.get("scientific_acceptance", {})
                for key in ("checker_revision_history",):
                    if key in old: acceptance[key] = deepcopy(old[key])
                if final.get("readback_check", {}).get("status") not in {None, "reported_pass"}:
                    acceptance["status"] = "partial"
                    acceptance["summary"] = "Requested read-back checker has not passed."
                final["scientific_acceptance"] = acceptance
                for receipt in evidence.delivery_receipts.values():
                    if receipt.get("revision") == final.get("revision") and receipt.get("target") == final.get("target"):
                        receipt["scientific_acceptance"] = deepcopy(acceptance)
            evidence.notice("structure_builder", "Requirement classification corrected; native and scientific verdicts unchanged",
                workflow_event="requirement_classification_corrected", updates=requirement_updates, reason=reason)
            return {"ok": True, "changed": True, "next_stage": self.current, "scientific_acceptance": acceptance}
        if stage in EXPERIMENT_SCOPES and stage == self.current and (not sandbox or not script_path):
            latest = evidence.latest_experiment()
            receipt = evidence.execution_receipts.get(latest.execution_sequence, {}) if latest else {}
            if latest and receipt.get("stage") == stage and receipt.get("plan_revision") == self.plan_revision:
                if sandbox and sandbox != latest.sandbox or script_path and posixpath.normpath(script_path) != latest.path:
                    return self.error("execution_reference", "Explicit execution fields conflict with the latest current-stage receipt.")
                sandbox, script_path = sandbox or latest.sandbox, script_path or latest.path
        if stage == "refine" and (structure_path or outcome):
            if outcome and next_experiment is not None:
                rejected = self.error("correction_fields", "This call corrects the recorded assessment only. Remove next_experiment, delivery, structure_path and target; keep outcome, assumption_invalid and reason. Choose dependent work after this correction succeeds.")
                rejected["error"].update(fields=["next_experiment"], remove_fields=["next_experiment"], retry_tool="advance_modelling_stage")
                return rejected
            problems = []
            if not isinstance(reason, str) or not reason.strip(): problems.append("Supply nonempty reason")
            if delivery: problems.append("Remove delivery from this assessment/selection correction")
            if next_experiment is not None: problems.append("Remove next_experiment from this correction")
            if self.blocked or evidence.block_reason: problems.append("Resolve the recorded blocker")
            if self.review_request or self._pending_review: problems.append("Complete pending plan review")
            if evidence.closing_reason: problems.append("The run is closing")
            if evidence.has_pending_native_work(): problems.append("Collect pending/unknown native work")
            if problems:
                return self.error("correction_unavailable", "; ".join(problems) + ". No receipts changed.")
            if structure_path:
                if self.current not in {"deliver", "complete"} or self.builder_closed:
                    return self.error("selection_phase", "Correct a validated delivery selection within the active specialist task. Construction changes use reopen_modelling_build.")
                build = next(c for c in self.checkpoints if c["stage"] == "build")
                sandbox = sandbox or build["sandbox"]
                if evidence.imports and (target not in evidence.imports or evidence.confirmed.get(target) != evidence.imports[target]):
                    return self.error("selection_target", "After import, explicitly name the confirmed target to replace; preserve unresolved imports.")
                checked = self.experiment_checkpoint(evidence, "build", sandbox, build["script_path"], structure_path, reselect=True)
                if not checked.get("ok"):
                    return checked
                old = deepcopy(build)
                delivery_history = {"reason":reason,"previous_stage":self.current,
                    "checkpoints":[deepcopy(c) for c in self.checkpoints if c.get("stage") == "deliver"],
                    "imports":dict(evidence.imports),"confirmations":dict(evidence.confirmed),"delivery_receipts":deepcopy(evidence.delivery_receipts)}
                self.checkpoint_history.append(delivery_history)
                self.checkpoints = [c for c in self.checkpoints if c.get("stage") != "deliver"]
                self.index = self.stage_ids.index("deliver")
                self.checkpoints[self.checkpoints.index(build)] = {**build, **checked["checkpoint"],
                    "selection_history": [*build.get("selection_history", []), {k: v for k,v in old.items() if k != "selection_history"}],
                    "selection_reason": reason}
                had_import = target in evidence.imports
                prior_import = deepcopy(evidence.delivery_receipts.get(target) or {
                    "target": target, "revision": evidence.imports.get(target), "file": None,
                    "source": "Native confirmed import; original file receipt unavailable"}) if had_import else None
                if had_import:
                    evidence.imports.pop(target); evidence.confirmed.pop(target, None)
                    evidence.delivery_receipts.pop(target, None)
                evidence.delivery_issue = None
                evidence.notice("structure_builder", "Candidate selection corrected explicitly", workflow_event="candidate_reselected",
                    previous_checkpoint=old, structure_path=structure_path, reason=reason, previous_import=prior_import)
                return {"ok": True, "selection_corrected": True, "structure_path": structure_path,
                        "next_stage": self.current, "new_import_required": had_import}
            latest = evidence.latest_experiment()
            row = evidence.experiment_observations.get(latest.execution_sequence) if latest else None
            if (self.current not in EXPERIMENT_SCOPES or not row or row["stage"] != self.current
                    or row["plan_revision"] != self.plan_revision or outcome not in {"continue", "ready", "needs_plan_review", "blocked"}
                    or type(assumption_invalid) is not bool):
                return self.error("assessment_correction", "Correct only the current recorded assessment with outcome, assumption_invalid and reason.")
            previous = deepcopy(row)
            row = {**row, "outcome": outcome, "assumption_invalid": assumption_invalid,
                   "correction_history": [*row.get("correction_history", []), {k:v for k,v in previous.items() if k != "correction_history"}],
                   "correction_reason": reason}
            if "candidate_eligible" in row:
                from .measurements import constraint_failures
                measured = evidence.measurement_reports.get(latest.execution_sequence, {})
                row["candidate_eligible"] = (self.current == "build" and not assumption_invalid
                    and not measured.get("assumption_invalid") and not constraint_failures(measured)
                    and measured.get("kind") not in {"diagnostic", "baseline"})
            evidence.experiment_records[(latest.execution_sequence, self.plan_revision)] = row
            evidence.notice("structure_builder", "Assessment decision corrected; measurements unchanged", workflow_event="assessment_corrected", previous=previous, observation=row)
            measured = evidence.measurement_reports.get(latest.execution_sequence, {})
            remaining = [name for name, value in (("native_measurement", measured), ("model_observation", row)) if value.get("assumption_invalid")]
            return {"ok": True, "assessment_corrected": True, "observation": deepcopy(row), "next_stage": self.current,
                    "remaining_blockers": remaining, "next_action": self.flag_recovery(remaining) if remaining else "Continue from the corrected observation using retained evidence."}
        if delivery:
            if stage != "refine" or self.current != "deliver" or delivery not in {"document", "files", "report"}:
                return self.error("delivery_refinement", "Use stage=refine in deliver with delivery=document/files/report and reason. Construction checks stay unchanged.")
            history = evidence.continuation or {}
            if (not isinstance(reason, str) or not reason.strip() or next_experiment is not None
                    or self.blocked or evidence.block_reason or self.review_request is not None
                    or self._pending_review is not None or evidence.closing_reason
                    or any((evidence.executions, evidence.pending, evidence.inline_executions, evidence.inline_pending,
                            evidence.skill_operations, evidence.delivery_uncertainty, evidence.steps.pending_input_check()))
                    or any(history.get(key) for key in ("pending_operations", "pending_skill_operations", "unknown_executions", "unknown_imports"))):
                return self.error("delivery_refinement", "Supply a reason, omit next_experiment and resolve pending/unknown effects before changing delivery.")
            if evidence.imports and delivery != "document":
                return self.error("delivery_refinement", "A document import is recorded; preserve its read-back obligation rather than downgrade delivery.")
            previous = self.delivery
            if previous == delivery:
                identity = (delivery, self.plan_revision, self.anchor, len(self.checkpoint_history))
                if self._last_delivery_noop == identity:
                    result = self.error("unchanged_delivery_mode", "This refinement repeats the current delivery mode and changes nothing. Use reopen_modelling_build(reason=...) for an observed structure defect, or refine structure_path for a different validated candidate.")
                    result.update(changed=False, no_new_evidence=True)
                    result["error"]["recovery"] = {"next_action": "For construction repair call reopen_modelling_build(reason=...). For reselection validate the intended artifact if needed, then refine with sandbox, structure_path, reason and the confirmed target after import."}
                    return result
                self._last_delivery_noop = identity
                return {"ok": True, "changed": False, "no_new_evidence": True,
                        "delivery": delivery, "previous_delivery": previous, "next_stage": self.current,
                        "next_action": "Delivery mode is unchanged. To repair a real structure defect use reopen_modelling_build(reason=...). To select another saved candidate use stage=refine with structure_path, sandbox and reason; independently validate it first if needed."}
            prior_blocked, prior_missing = self.blocked, self.missing_tools
            try:
                self.preflight(delivery)
            except AgentRuntimeError as exc:
                missing = list(self.missing_tools)
                self.blocked, self.missing_tools = prior_blocked, prior_missing
                refused = self.error("workflow_blocked", str(exc))
                refused["error"].update(missing_tools=missing, current_delivery=self.delivery)
                return refused
            self._last_delivery_noop = None
            self.delivery = delivery
            evidence.notice("structure_builder", "Delivery contract corrected; construction receipts retained",
                workflow_event="delivery_contract", previous_delivery=previous, delivery=delivery, reason=reason,
                plan_revision=self.plan_revision)
            return {"ok": True, "changed": True, "delivery": delivery, "previous_delivery": previous,
                    "next_stage": self.current, "stage_completed": False,
                    "next_action": evidence.actions.next_action(evidence)[0]}
        if stage == "refine":
            history = evidence.continuation or {}
            if (self.current not in EXPERIMENT_SCOPES or self.blocked or evidence.block_reason
                    or self.review_request is not None or self._pending_review is not None or evidence.closing_reason
                    or any((evidence.executions, evidence.pending, evidence.inline_executions, evidence.inline_pending,
                            evidence.skill_operations, evidence.delivery_uncertainty, evidence.steps.pending_input_check()))
                    or any(history.get(key) for key in ("pending_operations", "pending_skill_operations", "unknown_executions", "unknown_imports"))):
                return self.error("refinement_unavailable", "Resolve the current blocker, review or native pending/unknown effects before refining an action.")
            if not self.can_refine(evidence, sandbox):
                return self.error("refinement_requires_unstarted_action", "Retain existing saved work. Execute/assess it and use next_experiment for the next action; refine requires an unstarted action or a consumer blocked on missing input receipts.")
            if not isinstance(reason, str) or not reason.strip():
                return self.error("refinement_reason_required", "Supply reason and next_experiment to narrow the unstarted action, keeping the stage goal and acceptance unchanged.")
            if not sandbox and isinstance(next_experiment, Mapping):
                inputs, refs = next_experiment.get("input_paths"), next_experiment.get("evidence_refs")
                if (isinstance(inputs, list) and inputs) or (isinstance(refs, list) and refs):
                    boxes = {row["sandbox"] for row in evidence.experiment_history
                             if isinstance(refs, list) and f"execution:{row['execution_sequence']}" in refs}
                    boxes.update(box for box, path in evidence.artifact_handoffs
                                 if isinstance(inputs, list) and path in inputs)
                    if len(boxes) != 1:
                        return self.error("subtask_sandbox", "Supply the Sandbox containing the referenced inputs or executions.")
                    sandbox = next(iter(boxes))
            action, rejected = self.validate_next_experiment(next_experiment, evidence, sandbox)
            if rejected:
                return rejected
            previous = {key: value for key, value in (self.pending_experiment or {}).items()
                        if key in EXPERIMENT_SCHEMA["properties"]}
            changed = action != previous
            if changed:
                self.schedule_experiment(action, origin="refinement", evidence=evidence)
                self.pending_experiment["refinement_reason"] = reason
                self.pending_experiment["previous_action"] = previous
                evidence.notice("structure_builder", "Unstarted action refined; no command executed",
                    workflow_event="modelling_action_refined", stage=self.current, plan_revision=self.plan_revision,
                    reason=reason, subtask_id=self.pending_experiment["subtask_id"])
            return {"ok": True, "action_refined": changed, "task_complete": False, "stage_completed": False,
                    "current_subtask": deepcopy(self.pending_experiment), "next_stage": self.current,
                    "next_action": "Execute the current action and inspect its result; the final stage goal and checks are unchanged."}
        if stage == "observe":
            if not sandbox.strip() or not script_path.strip():
                # Same host-authoritative fill as assess_previous: the latest
                # finished execution is the only assessable one anyway.
                latest = evidence.latest_experiment()
                if latest is None:
                    return self.error("execution_required",
                                      "No finished experiment is awaiting assessment; run a saved script first.")
                sandbox = sandbox.strip() or latest.sandbox
                script_path = script_path.strip() or latest.path
            item = evidence.scripts.get((sandbox, posixpath.normpath(script_path)))
            latest = evidence.latest_experiment()
            if not item or item is not latest:
                return self.error("execution_required", "Assess the latest finished version in the current stage, "
                                  "not an unexecuted edit or an older command.")
            issues = []
            for field, value in (("hypothesis", hypothesis), ("measurement", measurement), ("next_step", next_step)):
                maximum = 12000
                if not isinstance(value, str):
                    issues.append({"field": field, "message": "Use a string or omit the field.", "max_chars": maximum})
                elif len(value) > maximum:
                    issues.append({"field": field, "message": "Shorten this field only.",
                                   "actual_chars": len(value), "max_chars": maximum})
            if outcome not in {"continue", "ready", "needs_plan_review", "blocked"}:
                issues.append({"field": "outcome", "message": "Choose continue, ready, needs_plan_review or blocked."})
            if type(assumption_invalid) is not bool:
                issues.append({"field": "assumption_invalid", "message": "Use a boolean."})
            if objective is not None:
                if (not isinstance(objective, Mapping) or set(objective) - {"name", "value", "direction", "unit"}
                    or not isinstance(objective.get("name"), str) or not objective["name"].strip()
                    or len(objective["name"]) > 200 or objective.get("direction") not in ("minimize", "maximize")
                    or not finite_number(objective.get("value"))
                    or not isinstance(objective.get("unit", ""), str) or len(objective.get("unit", "")) > 200):
                    issues.append({"field": "objective", "message": "Use name, finite value, minimize/maximize and optional unit."})
            if issues:
                response = self.error("observation_required", "Fix only the listed assessment fields; retain actual measurements. "
                    "This is an execution assessment, not another derivation or independent validation.")
                response["error"]["issues"] = issues
                return response
            ignored_next_experiment = next_experiment is not None and outcome != "continue"
            if ignored_next_experiment:
                next_experiment = None
            if next_experiment is not None:
                _, rejected = self.validate_next_experiment(next_experiment, evidence, sandbox,
                    assessing={"execution_sequence": item.execution_sequence, "sandbox": item.sandbox,
                               "exit_code": item.exit_code, "outcome": outcome})
                if rejected:
                    return rejected
            previous = evidence.experiment_observations.get(item.execution_sequence)
            if previous and previous["plan_revision"] == self.plan_revision:
                return self.error("observation_already_recorded", "Keep the recorded assessment; execute a new version "
                                  "for new evidence or return the measured contradiction to Planner.")
            if outcome == "ready" and structure_path and self.current == "build" and self.delivery != "report":
                paths = self.checkpoint_candidate_paths(evidence, item)
                if paths and structure_path not in paths:
                    response = self.error("requirement_artifact", "No assessment was committed. If a bound file "
                        "is the intended winner, select its path. If a previous candidate won, retain it and "
                        "measure/report that exact file with the comparison evidence; no search rerun is needed.")
                    response["error"].update(field="structure_path", actual=structure_path, artifact_paths=paths)
                    return response
            reported_objective = objective
            measured = evidence.measured_objectives.get(item.execution_sequence)
            # A model's placeholder/guess is not a measured value. Native
            # stdout carries the named objective; no task-specific oracle.
            objective = measured
            pending = self.pending_experiment or {}
            if pending.get("artifact") != item.path:
                pending = {}
            hypothesis = hypothesis or pending.get("question", "")
            if not measurement:
                measurement = f"Native command completed with exit code {item.exit_code}. See execution:{item.execution_sequence}."
            next_step = next_step or (next_experiment or {}).get("question", "")
            row = {"sandbox": sandbox, "script_path": item.path, "script_version": item.version,
                   "execution_sequence": item.execution_sequence, "exit_code": item.exit_code,
                   "command_id": item.command_id, "hypothesis": hypothesis, "measurement": measurement,
                   "outcome": outcome, "next_step": next_step, "source": "Builder assessment of host-observed execution"}
            row["plan_revision"] = self.plan_revision
            row["subtask_id"] = self.execution_subtask(evidence, item)
            row["stage"] = self.current
            row["assumption_invalid"] = assumption_invalid
            measurement_report = evidence.measurement_reports.get(item.execution_sequence)
            if measurement_report:
                from .measurements import constraint_failures
                row["candidate_eligible"] = (self.current == "build" and not assumption_invalid
                    and not measurement_report.get("assumption_invalid") and not constraint_failures(measurement_report)
                    and measurement_report.get("kind") not in {"diagnostic", "baseline"})
                if measurement_report.get("measurement_revision"):
                    row["measurement_revision"] = measurement_report["measurement_revision"]
            if evidence.measurement_issues.get(item.execution_sequence):
                row["measurement_issues"] = evidence.measurement_issues[item.execution_sequence]
            if objective is not None:
                row["objective"] = dict(objective)
            if reported_objective is not None:
                row["reported_objective"] = dict(reported_objective)
                row["objective_status"] = "native_stdout" if measured == reported_objective else "unavailable_or_mismatch"
            if structure_path:
                row["structure_path"] = structure_path
            if self.host_signal and self.host_signal["execution_sequence"] == item.execution_sequence:
                row["host_advisory"] = deepcopy(self.host_signal)
            if next_experiment is not None and outcome == "continue":
                row["next_experiment"] = deepcopy(next_experiment)
                self.schedule_experiment(next_experiment, origin="assessment", evidence=evidence,
                                         committed_sequence=item.execution_sequence)
            elif self.pending_experiment and self.pending_experiment.get("origin") == "stage":
                self.pending_experiment = None
            evidence.experiment_records[(item.execution_sequence, self.plan_revision)] = row
            evidence.notice("structure_builder", "Experiment assessed · " + outcome,
                workflow_event="modelling_observation", **row)
            result = {"ok": True, "observation": row, "next_stage": self.current,
                    "next_action": "Return needs_plan_review through finish_task" if outcome == "needs_plan_review" else next_step}
            if ignored_next_experiment:
                result["ignored_fields"] = ["next_experiment"]
                result["normalization_note"] = "next_experiment was not scheduled because outcome is " + outcome
            if outcome == "ready" and self.current in {"probe", "build"}:
                if not structure_path and self.current == "build":
                    paths = self.checkpoint_candidate_paths(evidence, item)
                    if len(paths) == 1:
                        structure_path = paths[0]
                assessed_stage = self.current
                checkpoint = self.advance(evidence, self.current, sandbox, script_path,
                                          structure_path=structure_path, reason=measurement)
                result["checkpoint_status"] = "completed" if checkpoint.get("ok") else "awaiting_evidence"
                result["checkpoint_result"] = checkpoint
                result["next_stage"] = self.current
                if assessed_stage == "probe" and checkpoint.get("ok"):
                    result["probe_completed"] = True
                if not checkpoint.get("ok"):
                    result["next_action"] = evidence.actions.next_action(evidence)[0]
            return result
        if self.review_request is not None or self._pending_review is not None:
            return self.error("plan_review_required", "Complete Planner review before advancing; execution receipts remain available.")
        if stage == "blocked" and reason.strip():
            self.blocked = reason[:800]
            return {"ok": True, "status": "blocked", "reason": self.blocked}
        # A ready assessment may already have advanced this exact receipt.
        # Repeated confirmation is idempotent, never a different execution.
        prior = next((p for p in self.checkpoints if p["stage"] == stage), None)
        if prior and stage in {"probe", "build"} and not self.blocked:
            item = evidence.scripts.get((sandbox, posixpath.normpath(script_path)))
            if item and all(prior.get(k) == v for k, v in {
                    "script_version": item.version, "command_id": item.command_id,
                    "execution_sequence": item.execution_sequence}.items()) and (
                        not structure_path or prior.get("structure_path") == structure_path):
                return {"ok": True, "checkpoint": deepcopy(prior), "next_stage": self.current, "checkpoint_reused": True}
        if self.blocked or stage != self.current:
            return self.error("stage_order", "Advance only the current stage; blocked workflows cannot resume implicitly.")
        proof = {"stage": stage}
        if stage in {"probe", "build"}:
            checked = self.experiment_checkpoint(evidence, stage, sandbox, script_path, structure_path)
            if not checked.get("ok"):
                return checked
            proof.update(checked["checkpoint"])
            item = evidence.scripts[(sandbox, posixpath.normpath(script_path))]
        elif stage == "deliver":
            if self.delivery == "document" or evidence.imports or evidence.delivery_uncertainty:
                if not target:
                    targets = list(evidence.imports)
                    if len(targets) == 1:
                        target = targets[0]  # Native identity only; never guess among targets.
                    else:
                        response = self.error("delivery_target_required", "Supply target from the native document import/confirmation records; no unique target can be inferred.")
                        response["error"].update(field="target", imported_targets=targets)
                        return response
                if target in evidence.delivery_uncertainty:
                    return self.error("delivery_import_unknown", "Inspect the unresolved native import receipt and target before closing delivery; an earlier confirmation cannot settle an unknown later write.")
                if target not in evidence.imports or evidence.confirmed.get(target) != evidence.imports[target]:
                    response = self.error("read_back_required", "Inspect this target after import and confirm its native revision before advancing deliver.")
                    response["error"].update(target=target, imported_revision=evidence.imports.get(target),
                                             confirmed_revision=evidence.confirmed.get(target))
                    return response
                check = evidence.delivery_receipts.get(target, {}).get("readback_check")
                if check and check.get("revision") == evidence.imports[target] and check.get("status") != "reported_pass":
                    return self.error("delivery_check_required", "The requested read-back checker has not passed. Correct its implementation only if it is wrong and retry run_delivery_step; for a real structure defect use reopen_modelling_build(reason=...), execute the repair and validate/deliver again. Preserve the original failed evidence and requirements.")
                proof.update(target=target, revision=evidence.imports[target])
            else:
                proof.update(delivery=self.delivery, build_checkpoint=self.checkpoints[-1])
        else:
            return self.error("stage_order", "The workflow is already complete.")
        if stage in EXPERIMENT_SCOPES:
            proof["subtask_id"] = self.execution_subtask(evidence, item)
        self.anchor = evidence.execution_sequence
        self.host_signal = None
        if stage == "deliver" and proof.get("revision"):
            build = next((row for row in self.checkpoints if row["stage"] == "build"), {})
            for annotation in build.get("requirement_annotations", {}).values():
                if annotation["classification"] == "pending_document_readback":
                    annotation["resolved_by"] = {"source": "native confirmed document", "target": proof["target"], "revision": proof["revision"]}
        if stage == "deliver" and (acceptance := self.scientific_acceptance(delivery_confirmed=bool(proof.get("revision")))):
            check = evidence.delivery_receipts.get(target, {}).get("readback_check")
            if check and check["revision"] == proof.get("revision"):
                proof["readback_check"] = check
                history = evidence.delivery_receipts.get(target, {}).get("readback_check_history", [])
                versions = list(dict.fromkeys((row.get("script"), row.get("script_version")) for row in [*history, check]))
                if len(versions) > 1:
                    final_keys = set(check.get("checks") or {})
                    previous_keys = {key for row in history for key in (row.get("checks") or {})}
                    acceptance["checker_revision_history"] = {
                        "versions": [{"script": script, "version": version} for script, version in versions],
                        "prior_failed_attempts": sum(row.get("status") == "reported_fail" for row in history),
                        "removed_or_renamed_checks": sorted(previous_keys - final_keys),
                        "added_checks": sorted(final_keys - previous_keys),
                        "scope": "Source versions and check names/verdicts only. Semantic equivalence of revised checks has not been independently established; inspect native source references in readback_check_history."}
                    acceptance["summary"] += (" · 回读检查器修订后" + ("通过" if check["status"] == "reported_pass" else "仍未通过")
                                               + "；修订记录与旧失败已保留，语义等价性未独立确认")
                if check["status"] != "reported_pass":
                    already_partial = acceptance["status"] == "partial"
                    acceptance["status"] = "partial"
                    message = "所要求的回读后复算未通过或未取得结果"
                    acceptance["summary"] = (acceptance["summary"] + " · " + message
                        if already_partial
                        else "部分完成 / Partial completion · " + message)
            proof["scientific_acceptance"] = acceptance
        self.checkpoints.append(proof)
        self.index += 1
        if self.current in EXPERIMENT_SCOPES:
            self.schedule_experiment(self.plan[self.index]["experiment"], origin="stage", evidence=evidence)
        else:
            self.pending_experiment = None
        evidence.notice("structure_builder", f"Modelling stage completed · {stage} → {self.current}",
                        workflow_event="modelling_stage", stage=stage, next_stage=self.current,
                        **({"scientific_acceptance": proof["scientific_acceptance"]} if "scientific_acceptance" in proof else {}))
        return {"ok": True, "checkpoint": proof, "next_stage": self.current}

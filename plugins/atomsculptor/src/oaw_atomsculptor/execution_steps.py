"""One measured script step, composed from existing authorized OAW operations.

The model supplies the code. The host saves, executes and collects it without
asking the model to reconsider the same code between those dependent actions.
No host process executes that code; native Sandbox capabilities own execution.
"""
from __future__ import annotations

import asyncio
import json
import posixpath
from collections.abc import Mapping
from copy import deepcopy
from types import SimpleNamespace
import re

from open_agent_world.plugin_api.tool_execution import execute_tool, tool_payload as _payload
from open_agent_world.plugin_api.sandbox import TEXT_EDITS_SCHEMA


from .workflow import EXPERIMENT_SCHEMA, script_target


STEP_FIELDS = {"question": 300, "expected_output": 300, "stop_condition": 300}
STEP_FIELD_MAX_CHARS = 12000


def step_field_defaults(evidence, script_path=None, sandbox=None):
    """Reuse the current action's full fields before and after its execution."""
    pending = evidence.workflow.pending_experiment
    if pending is not None:
        if (pending.get("plan_revision") != evidence.workflow.plan_revision
                or pending.get("stage") != evidence.workflow.current
                or script_path is not None and pending.get("artifact") != script_path):
            return {}
        source = pending
    else:
        latest = evidence.latest_experiment()
        source = next((step for step in reversed(evidence.steps.records)
            if latest is not None and step.get("sandbox") == latest.sandbox
            and step.get("script_path") == latest.path and step.get("source_version") == latest.version
            and step.get("subtask_id") == evidence.workflow.execution_subtask(evidence, latest)
            and step.get("plan_revision") == evidence.workflow.plan_revision
            and step.get("stage") == evidence.workflow.current and step.get("state") == "finished"), None)
    if (source is None or script_path is not None and source.get("script_path", source.get("artifact")) != script_path
            or sandbox is not None and source.get("sandbox") is not None and source["sandbox"] != sandbox):
        return {}
    return {key: source[key] for key in STEP_FIELDS
            if isinstance(source.get(key), str) and source[key].strip()}


def fill_step_fields(evidence, arguments):
    for key, value in step_field_defaults(evidence, arguments.get("script_path"), arguments.get("sandbox")).items():
        if key not in arguments or arguments[key] is None:
            arguments[key] = value


ASSESSMENT_SCHEMA = {"type": "object", "properties": {
    **{key: {"type": "string", "minLength": 1, "description":
            "Optional: the host fills this receipt field from the latest finished execution."}
       for key in ("command_id", "sandbox", "script_path")},
    "plan_revision": {"type": "integer", "description": "Optional assessed plan revision; stale revisions are rejected."},
    **{key: {"type": "string", "maxLength": 12000,
             "description": "Optional context beyond the native receipt and submitted action."}
       for key in ("hypothesis", "measurement", "next_step")},
    "outcome": {"type": "string", "enum": ["continue", "ready", "needs_plan_review", "blocked"],
        "description": "Required model decision, even for a failed execution. The host fills receipt IDs, never this decision. Put it inside previous_assessment."},
    "objective": {"type": "object", "properties": {
        "name": {"type": "string", "minLength": 1, "maxLength": 200}, "value": {"type": "number"},
        "direction": {"type": "string", "enum": ["minimize", "maximize"]}, "unit": {"type": "string", "maxLength": 200}},
        "required": ["name", "value", "direction"], "additionalProperties": False},
    "assumption_invalid": {"type": "boolean"},
    "next_experiment": EXPERIMENT_SCHEMA,
    "complete_stage": {"type": "boolean"}, "structure_path": {"type": "string"}},
    "required": ["outcome"],
    "additionalProperties": False}
STEP_SCHEMA = {"type": "object", "properties": {
    **{key: {"type": "string", "maxLength": STEP_FIELD_MAX_CHARS,
             "description": "Optional action description. Omit when the saved code and current plan already express it."}
       for key, limit in STEP_FIELDS.items()},
    "sandbox": {"type": "string", "minLength": 1},
    "script_path": {"type": "string", "minLength": 1,
        "description": "One relative .py target; match the current HOST artifact when scheduled."},
    "action_mode": {"type": "string", "enum": ["new", "patch", "rewrite", "rerun", "search"],
        "description": "new requires source; patch requires edits; rewrite requires source; rerun/search use a saved path and no code. A repair is never a rerun."},
    "source": {"type": "string", "description": "Runnable code for a NEW script, or omit for an exact edit/reuse of a saved script."},
    "edits": deepcopy(TEXT_EDITS_SCHEMA),
    "rewrite": {"type": "boolean", "description": "Replace an already executed script with full source instead of native edits; each script is hinted once."},
    "rewrite_reason": {"type": "string", "description": "Optional explanation of this explicit source replacement."},
    "previous_assessment": ASSESSMENT_SCHEMA,
    "execution_scope": {"type": "string", "enum": ["sample", "search"],
        "description": "Record the actual scope: a sample or a finite search. A prior sample is recommended."},
    "repeat_purpose": {"type": "string", "minLength": 1,
        "description": "Any nonempty purpose requests a REAL intentional repeat, bypassing result reuse (e.g. stochastic/reproducibility testing)."},
    "argv": {"type": "array", "maxItems": 32, "items": {"type": "string"},
        "description": "Arguments AFTER the script path, e.g. --sample or --search. Never a command."},
    "input_artifacts": {"type": "array", "maxItems": 8, "items": {"type": "object", "properties": {
        "path": {"type": "string"}}, "required": ["path"], "additionalProperties": False},
        "description": "Native-receipted file paths consumed by this script. Omit/null inherits planned input_paths; an explicit list, including [], overrides them for this action. Observe ordinary saved reports with read_sandbox_file if a receipt is missing. Inspected before dispatch; load their manifest."},
    "input_manifest_path": {"type": "string", "description": "Optional explicit .json manifest path. The host creates an internal path when omitted. Load inputs with the equipped load_inputs helper; retain units/frame/labels."},
    "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 3600,
        "description": "Explicit finite command timeout; overrides HOST default_script_timeout_seconds. A configured total Run deadline still applies."}},
    "required": ["sandbox", "script_path", "action_mode"],
    "additionalProperties": False}

# Flat, provider-portable contracts: selecting a tool selects its action.
# Do not rely on description-only conditional requirements or extract code
# from thoughts. All tools still use the same native receipt-based executor.
STEP_TOOL_MODES = {"run_modelling_step": "new", "patch_modelling_step": "patch",
                   "rewrite_modelling_step": "rewrite", "rerun_modelling_step": "rerun"}

TARGET_RECOVERY_SCHEMA = {"type": "object", "properties": {
    "subtask_id": {"type": "string", "description": "Copy the current target recovery subtask_id."},
    "script_path": {"type": "string", "description": "The single literal .py target. Use expected_script_path to correct the submitted action, or explicitly correct an unexecuted LOCAL subtask target."},
    "reason": {"type": "string", "minLength": 1, "description": "Optional note on the execution-field correction."},
    "corrections": {"type": "object", "properties": {
        key: {"anyOf": [deepcopy(STEP_SCHEMA["properties"][key]), {"type": "null"}]} for key in
        ("sandbox", "argv", "input_artifacts", "input_manifest_path", "timeout_seconds", "previous_assessment")},
        "additionalProperties": False, "description":
        "Optional corrected execution fields. Omit unchanged fields; null clears an optional field. Replacements pass all native checks."}},
    "required": ["subtask_id", "script_path"], "additionalProperties": False}


def step_tool_schema(name):
    from copy import deepcopy
    mode = STEP_TOOL_MODES[name]
    schema = deepcopy(STEP_SCHEMA)
    code_fields = {"new": {"source", "action_mode"}, "patch": {"edits"},
                   "rewrite": {"source"}, "rerun": {"execution_scope"}}[mode]
    schema["properties"] = {key: value for key, value in schema["properties"].items()
        if key not in {"source", "edits", "rewrite", "action_mode"} or key in code_fields}
    schema["required"] = [key for key in schema["required"] if key != "action_mode"]
    schema["required"] += sorted(code_fields - {"action_mode", "execution_scope"})
    if "source" in schema["properties"]:
        schema["properties"]["source"].update(minLength=1, description="Actual runnable Python source in THIS tool argument. Code in reasoning is not submitted or executed.")
    if "action_mode" in schema["properties"]:
        schema["properties"]["action_mode"] = {"type": "string", "enum": ["new"], "description": "This tool creates new scripts only."}
    if mode != "rerun":
        schema["properties"].pop("repeat_purpose")
    else:
        schema["required"] += ["execution_scope", "argv"]
    if mode != "rewrite":
        schema["properties"].pop("rewrite_reason")
    return schema


def initial_step_schema():
    from .workflow import PLAN_RESULT_SCHEMA

    schema = step_tool_schema("run_modelling_step")
    plan_schema = deepcopy(PLAN_RESULT_SCHEMA)
    plan_schema["properties"]["status"]["enum"] = ["planned"]
    plan_schema["required"] = ["delivery", "stages"]
    plan_schema["properties"]["status"]["description"] = "Optional here; this tool commits a planned initial action."
    schema["properties"]["initial_plan"] = plan_schema
    schema["properties"].pop("previous_assessment", None)
    schema["required"] = [key for key in schema["required"] if key not in STEP_FIELDS] + ["initial_plan"]
    return schema


def normalize_step_arguments(name, args):
    """Remove only unused fields whose removal cannot change the action."""
    if name == "rewrite_modelling_step" and type(args.get("edits")) is list and not args["edits"]:
        args.pop("edits")
        return ["edits"]
    if name == "patch_modelling_step" and isinstance(args.get("rewrite_reason"), str):
        args.pop("rewrite_reason")
        return ["rewrite_reason"]
    return []


def normalize_advance_arguments(args, evidence=None):
    removed = {}
    for key in ("sandbox", "script_path", "structure_path", "target", "delivery", "outcome", "reason"):
        if isinstance(args.get(key), str) and not args[key].strip():
            args.pop(key)
            removed[key] = "unused empty value"
    if args.get("stage") == "refine":
        current = evidence.workflow.current if evidence is not None else None
        assessment = bool(args.get("outcome")) or ("assumption_invalid" in args and current in {"probe", "build"})
        if assessment and current in {"probe", "build"}:
            for key in ("structure_path", "target"):
                if key in args:
                    args.pop(key)
                    removed[key] = "unused in assessment correction; no candidate selection changed"
        if args.get("structure_path") and evidence is not None and args.get("delivery") == evidence.workflow.delivery:
            args.pop("delivery")
            removed["delivery"] = "delivery mode already selected; no mode change"
    return removed


def normalize_repair_arguments(name, args, *, evidence=None):
    """Normalize explicit values to their canonical slots; never infer a decision."""
    if name not in STEP_TOOL_MODES and name not in {"resume_modelling_step", "advance_modelling_stage"}:
        return {}, None
    pending = deepcopy(args)
    if name == "advance_modelling_stage":
        normalized = normalize_advance_arguments(args, evidence)
        pending = deepcopy(args)
        if ("requirement_updates" in pending and (pending["requirement_updates"] == [] or
                evidence is not None and evidence.workflow.current in {"unplanned", "probe", "build"}
                and pending.get("stage") in {"observe", "probe", "build"})):
            args.pop("requirement_updates")
            return {"requirement_updates": "ignored classification outside delivery; no requirement or check changed"}, None
        return normalized, None
    moves, conflicts = {}, []
    if name in STEP_TOOL_MODES and isinstance(pending.get("method"), str):
        pending.pop("method")
        moves["method"] = "ignored descriptive metadata"

    def place(container, key, value, source, target):
        if key in container and container[key] is not None and container[key] != value:
            if key in STEP_FIELDS and source.startswith("previous_assessment.next_experiment."):
                container[key] = value
                moves[source] = target + " (canonical experiment description; duplicate normalized)"
            else:
                conflicts.append((source, target))
        else:
            container[key] = value
            moves[source] = target

    if name == "resume_modelling_step":
        fields = TARGET_RECOVERY_SCHEMA["properties"]["corrections"]["properties"]
        misplaced = set(fields) & pending.keys()
        if misplaced:
            corrections = pending.setdefault("corrections", {})
            if not isinstance(corrections, dict):
                conflicts.append((next(iter(sorted(misplaced))), "corrections"))
            else:
                for key in sorted(misplaced):
                    place(corrections, key, pending.pop(key), key, "corrections." + key)
    container, prefix = (pending.get("corrections"), "corrections.") if name == "resume_modelling_step" else (pending, "")
    if isinstance(container, dict):
        reserved = (TARGET_RECOVERY_SCHEMA["properties"]["corrections"]["properties"]
                    if prefix else STEP_SCHEMA["properties"])
        misplaced = sorted((ASSESSMENT_SCHEMA["properties"].keys() - reserved.keys()) & container.keys())
        if misplaced:
            assessment = container.setdefault("previous_assessment", {})
            if not isinstance(assessment, dict):
                conflicts.append((prefix + misplaced[0], prefix + "previous_assessment"))
            else:
                for key in misplaced:
                    place(assessment, key, container.pop(key), prefix + key, prefix + "previous_assessment." + key)
        assessment = container.get("previous_assessment")
        action = assessment.get("next_experiment") if isinstance(assessment, Mapping) else None
        path = container.get("script_path")
        if (not prefix and isinstance(action, Mapping) and assessment.get("outcome") == "continue"
                and isinstance(path, str) and isinstance(action.get("artifact"), str)
                and posixpath.normpath(path) == posixpath.normpath(action["artifact"])):
            for key in STEP_FIELDS:
                if isinstance(action.get(key), str) and action[key].strip():
                    place(container, key, action[key], "previous_assessment.next_experiment." + key, key)
    if conflicts:
        return {}, {"ok": False, "error": {"code": "argument_conflict", "kind": "argument_validation",
            "command_dispatched": False, "retry_tool": name,
            "fields": sorted({field for pair in conflicts for field in pair}),
            "missing_fields": [], "invalid_fields": sorted({field for pair in conflicts for field in pair}),
            "unexpected_fields": [], "required_fields": [],
            "conflicting_fields": [list(pair) for pair in conflicts],
            "message": "No native operation ran. Resolve conflicting values at " +
                ", ".join(a + " and " + b for a, b in conflicts) + "; the host will not choose between them."}}
    args.clear()
    args.update(pending)
    return moves, None


def argument_error(name, args, schema=None, *, invalid_fields=()):
    """Give actionable diagnostics before SDK defaults/validation hide a missing payload."""
    schema = schema or step_tool_schema(name)
    missing = [key for key in schema["required"] if key not in args or args[key] is None
              or (isinstance(args[key], str) and not args[key].strip())]
    unexpected = sorted(set(args) - set(schema["properties"]))
    invalid = []
    for key, spec in schema["properties"].items():
        value = args.get(key)
        if key not in args:
            continue
        if value is None and key not in schema["required"]:
            continue
        expected_type = {"string": str, "array": list, "object": Mapping, "integer": int, "boolean": bool}.get(spec.get("type"))
        if expected_type and (not isinstance(value, expected_type) or spec["type"] == "integer" and type(value) is not int):
            invalid.append(key)
            continue
        if isinstance(value, (str, list)):
            lower, upper = ("minLength", "maxLength") if isinstance(value, str) else ("minItems", "maxItems")
            if len(value) < spec.get(lower, 0) or upper in spec and len(value) > spec[upper]:
                invalid.append(key)
        if type(value) is int and (value < spec.get("minimum", value) or value > spec.get("maximum", value)):
            invalid.append(key)
        if (spec.get("enum") and value not in spec["enum"] or
                key == "edits" and (not isinstance(value, list) or not value or any(
                    not isinstance(edit, Mapping) or set(edit) != {"old", "new"}
                    or not all(isinstance(edit[k], str) for k in ("old", "new")) or not edit["old"] for edit in value))):
            invalid.append(key)
    invalid.extend(invalid_fields)
    fields = missing + unexpected + invalid
    if fields:
        assessment_locations = {key: "previous_assessment." + key for key in unexpected
                                if name in STEP_TOOL_MODES and key in ASSESSMENT_SCHEMA["properties"]}
        remove = [key for key in unexpected if key not in assessment_locations]
        instructions = []
        if missing:
            instructions.append("Supply " + ", ".join(missing) + ".")
        if invalid:
            instructions.append("Correct " + ", ".join(sorted(set(invalid))) + ".")
        if remove:
            instructions.append("Remove " + ", ".join(remove) + ".")
        if assessment_locations:
            instructions.append("Move " + ", ".join(assessment_locations) + " into previous_assessment.")
        return {"ok": False, "error": {"code": "step_arguments", "kind": "argument_validation",
            "command_dispatched": False,
            "fields": sorted(set(fields)), "required_fields": schema["required"], "retry_tool": name,
            "missing_fields": missing, "unexpected_fields": unexpected, "invalid_fields": sorted(set(invalid)),
            "assessment_field_locations": assessment_locations, "remove_fields": remove,
            "expected_fields": {key: {k: v for k, v in schema["properties"][key].items()
                if k in {"type", "enum", "required", "description"}}
                for key in sorted(set(missing + invalid)) if key in schema["properties"]},
            "message": "No script was saved or executed. " + " ".join(instructions) +
                       " Keep the intended code and scientific plan unchanged."}}
    return None


def workflow_argument_error(name, args, *, evidence=None):
    """Use structured host feedback before the SDK can return a bare argument string."""
    if name == "advance_modelling_stage":
        normalize_advance_arguments(args, evidence)
    if name == "resume_modelling_step":
        schema = TARGET_RECOVERY_SCHEMA
    else:
        fields = {
            "advance_modelling_stage": ({"stage"}, {k: "string" for k in
                ("stage", "sandbox", "script_path", "structure_path", "target", "reason", "hypothesis", "measurement", "outcome", "next_step", "delivery")} |
                {"objective": "object", "assumption_invalid": "boolean", "next_experiment": "object", "requirement_updates": "array"}),
            "reopen_modelling_build": ({"reason"}, {"reason": "string"}),
            "validate_modelling_artifact": ({"sandbox", "skill", "structure_path"},
                {"sandbox": "string", "skill": "string", "structure_path": "string", "checks": "object"}),
            "read_modelling_source": ({"sandbox", "script_path"},
                {"sandbox": "string", "script_path": "string", "offset": "integer", "limit": "integer",
                 "start_line": "integer", "end_line": "integer", "query": "string", "symbol": "string"})}
        if name not in fields:
            return None
        required, properties = fields[name]
        if name == "advance_modelling_stage" and args.get("stage") == "refine":
            assessment = bool(args.get("outcome")) or ("assumption_invalid" in args and evidence is not None and evidence.workflow.current in {"probe", "build"})
            required = required | {"reason"}
            if assessment:
                required |= {"outcome", "assumption_invalid"}
            else:
                required.add("requirement_updates" if args.get("requirement_updates") else "structure_path" if args.get("structure_path") else "delivery" if args.get("delivery") else "next_experiment")
        if name == "advance_modelling_stage" and args.get("stage") == "observe":
            required = required | {"outcome"}
        schema = {"required": sorted(required), "properties": {k: {"type": v} for k, v in properties.items()}}
        if name == "advance_modelling_stage" and args.get("stage") == "refine" and assessment:
            for key in ("next_experiment", "delivery"):
                schema["properties"].pop(key, None)
    embedded_fields = sorted(key for key in ("sandbox", "skill", "script_path", "structure_path", "target")
        if key in schema["properties"] and isinstance(args.get(key), str)
        and re.search(r"</parameter>\s*<[^<>\n]{0,24}parameter\s+name\s*=", args[key]))
    result = argument_error(name, args, schema, invalid_fields=embedded_fields)
    if result is None:
        return None

    error = result["error"]
    error["code"] = "workflow_arguments"
    if name == "advance_modelling_stage":
        error["retry_arguments"] = {k: deepcopy(v) for k, v in args.items() if k not in error.get("remove_fields", [])}
    if embedded_fields:
        error["embedded_argument_fields"] = embedded_fields
        error["message"] += " Replace " + ", ".join(embedded_fields) + " with plain reference strings. " + (
            "Supply each required field as its own JSON property (" + ", ".join(schema["required"]) +
            "). Do not put parameter markup into a field value.")
    error["message"] = ("No native operation ran. Retry " + name + ". " +
                        error.get("message", "").removeprefix("No script was saved or executed. "))
    if name == "validate_modelling_artifact":
        error["message"] += " Use the structure_inspect Skill reference from the equipped Skills."
        if evidence is not None and (ready := evidence.workflow.ready_execution(evidence)) is not None:
            observation = evidence.experiment_observations[ready.execution_sequence]
            path = observation.get("structure_path")
            if not path:
                paths = evidence.workflow.execution_artifact_paths(evidence, ready)
                path = paths[0] if len(paths) == 1 else None
            if path and (ready.sandbox, path) in evidence.artifact_handoffs:
                error["bound_candidate"] = {"sandbox": ready.sandbox, "structure_path": path}
    return result


def definite_save_rejection(response):
    """Native validation/authorization refused the write; transport failures stay unknown."""
    error = response.get("error") if isinstance(response, Mapping) else None
    return isinstance(error, Mapping) and error.get("type") in {"ResourceValidationError", "PermissionDeniedError"}


class ExecutionSteps:
    def __init__(self):
        self.available = False
        self.active = False
        self.records = []
        self.samples = set()
        self.argument_issue = None
        self.argument_failures = 0
        self.completed_results = {}
        self._target_rejection = None
        self.input_rejections = {}
        self.input_blocker = None
        self._input_check = None
        self.helper_module = None
        self.guard_path = None

    def enable_helpers(self):
        # Unique to this Run evidence instance, including a reused Sandbox.
        import uuid
        if self.helper_module is None:
            self.helper_module = "_oaw_modelling_" + uuid.uuid4().hex

    async def prepare_helper(self, script_path, save):
        """Stage the same documented API beside any authorized Python consumer."""
        if not self.helper_module:
            return None
        from pathlib import Path
        helper_path = posixpath.join(posixpath.dirname(script_path), self.helper_module + ".py")
        source = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8")
                           for name in ("modelling_io.py", "structure_versions.py"))
        return await save(helper_path, source)

    def helper_contract(self):
        if not self.helper_module:
            return None
        from inspect import signature
        from . import modelling_io
        helpers = ("load_inputs", "constraint", "artifact", "emit_measurements", "emit_checks", "write_extxyz", "write_structure",
                   "transform_points", "relax_structure")
        return {"module": self.helper_module,
                "availability": "Staged beside the script by a native Sandbox write before the first modelling step or delivery checker in each Sandbox/script directory.",
                "signatures": {name: name + str(signature(getattr(modelling_io, name))) for name in helpers},
                "input_methods": {name: "inputs." + name + str(signature(getattr(modelling_io.HostInputs, name))).replace("self, ", "")
                                  for name in ("receipt", "json", "array", "atoms", "label_indices")},
                "example": "from " + self.helper_module + " import load_inputs, constraint, artifact, emit_measurements, write_extxyz\ninputs = load_inputs()  # path-indexed HOST manifest, or empty when absent\n# After computing your ASE atoms:\nwrite_receipt = write_extxyz(path='candidate.extxyz', atoms=atoms)\nemit_measurements(values={'atom_count': write_receipt['atom_count']})  # diagnostic\n# For candidates use HOST measurement_contract.candidate_example with actual measured values.\n# Full optional fields: read Skill structure_inspect, references/measurement-contract.json.",
                "returns": {"load_inputs": "HostInputs, not an iterable or dict. Use inputs.entries for the path-to-receipt mapping; receipt(path) includes saved units/frame/components/layout.",
                            "constraint": "One check record; controls belong here.", "artifact": "One artifact receipt.",
                            "emit_checks": "Prints {checks: boolean mapping, values: observations} for readback_script, converting NumPy scalars/arrays. Does not infer verdicts or suppress nonfinite data. Use emit_checks(checks=..., values=...) rather than the modelling oaw_measurements envelope.",
                            "emit_measurements": "Prints JSON with the oaw_measurements key; does not execute a calculation or change failed checks.",
                            "write_structure": "ASE writer for other formats; each saved file is retained in the native command history.",
                            "write_extxyz": "{path, atom_count, layout, round_trip: true, independent_validation: false}; pass receipt['layout'] to artifact(..., layout=...). Uses canonical Atoms symbols/numbers; custom labels must be nonempty whitespace-free IDs (long text belongs in NPZ/JSON). Raises before writing for ExtXYZ aliases such as species/pos or unsupported text, and after writing if round-trip changes geometry or arrays.",
                            "transform_points": "Coordinates in target_frame with the same declared frame.reference.",
                            "relax_structure": "(atoms_copy, report); caller supplies calculator and finite convergence settings."},
                "usage": "Reuse these standard I/O/reporting helpers and write only the current calculation. Use write_extxyz instead of hand-written file headers; independent Skill validation remains required. The _oaw_modelling_* module itself is host staging machinery: import its API; never read, reprint or validate its source.",
                "frames": "transform_points(points, source_frame, target_frame) requires identical frame.reference. Artifact.components are counts, not atom memberships: save actual per-atom component/region labels in NPZ/extxyz and consume them. Never guess indices or align unrelated coordinate frames.",
                "report_reuse": "Pass report_path to emit_measurements to retain a full JSON record. On envelope failure, patch the saved producer with a reporting branch before the numerical work. In that branch load json.loads(Path(saved_report_file).read_text())['oaw_measurements'], correct just the reported fields, emit_measurements(**record, report_path=saved_report_file), and exit. Select the branch with patch_modelling_step argv. Preserve measurements, failed checks, scope and file identity. Collect new facts only if needed. For a later JSON consumer, use an existing native saved-output or successful file-read receipt; a small text window suffices. Scientific artifact metadata is not required for ordinary JSON, and the native input guard still checks bytes.",
                "relaxation": "Optional relax_structure(atoms, calculator=..., movable_indices=..., fmax=..., steps=..., optimizer='FIRE' or 'LBFGS', maxstep=None) reuses ASE on a copy, preserves constraints and fixes the complement. Caller supplies suitable physics/parameters and convergence criteria. Returns (atoms, report); convergence is not acceptance or proof of stability. Skip when relaxation is unnecessary.",
                "validation": "validate_modelling_artifact starts a native Sandbox operation and records validation; call it alone in a response. It uses existing independent structure-inspect checks. Region checks JSON contains regions; each region uses indices OR selector={array: saved_label_array, values: [label]} with name, degree_min and degree_max. Include the entire disjoint partition; failed checks remain failures."}

    def current_input_blocker(self, evidence):
        blocker = self.input_blocker
        if blocker and (blocker["plan_revision"] != evidence.workflow.plan_revision
                or blocker["stage"] != evidence.workflow.current
                or blocker["environment_revision"] != evidence.environment_revisions.get(blocker["sandbox"], 0)
                or any({k: v for k, v in evidence.artifact_handoffs.get((blocker["sandbox"], a["path"]), {}).items()
                        if k in a} != a for a in blocker["input_identity"])):
            self.input_blocker = blocker = None
        return blocker

    def pending_input_check(self):
        check = self._input_check
        if check is None:
            return None
        record = check["record"]
        return {key: record[key] for key in ("subtask_id", "sandbox", "script_path", "stage", "plan_revision")} | {
            "operation_id": check["operation_id"], "state": record["state"],
            "submitted_changes_saved": False, "command_dispatched": False}

    def target_recovery(self, evidence):
        retained = self._target_rejection
        pending = evidence.workflow.pending_experiment
        contract = retained["contract"] if retained else None
        if retained and (not evidence.workflow.active or evidence.workflow.blocked
                or evidence.workflow.review_request is not None
                or pending != retained["pending_snapshot"] or contract["plan_revision"] != evidence.workflow.plan_revision
                or contract["stage"] != evidence.workflow.current
                or retained["execution_sequence"] != evidence.execution_sequence
                or any(r.get("subtask_id") == contract["subtask_id"] and r.get("state") not in
                       {"input_rejected", "input_manifest_changed", "input_save_failed", "save_rejected"} for r in self.records)):
            self._target_rejection = retained = None
        if retained is None:
            return None
        retry_tool = next(n for n,m in STEP_TOOL_MODES.items() if m == ("rerun" if retained["arguments"].get("action_mode") == "search" else retained["arguments"].get("action_mode")))
        return {"retry_tool": "resume_modelling_step", "original_tool": retry_tool, "subtask_id": contract["subtask_id"],
                "expected_script_path": contract["artifact"], "actual_script_path": retained["arguments"].get("script_path"),
                "can_correct_local_target": contract.get("origin") in {"assessment", "subtask", "local"},
                "rejected_fields": list(dict.fromkeys([*retained.get("fields", []), *retained.get("removed_fields", [])])),
                **({"removed_fields": retained["removed_fields"]} if retained.get("removed_fields") else {}),
                "correctable_fields": ["script_path", *TARGET_RECOVERY_SCHEMA["properties"]["corrections"]["properties"]],
                "retained_in_host": True, "sandbox_write_committed": False, "command_dispatched": False, "tool": "resume_modelling_step",
                **({"input_paths_source": "explicit input_artifacts" if retained["arguments"].get("input_artifacts") is not None else "inherited planned input_paths",
                    "missing_input_paths": retained["input_issue"]["missing_input_paths"],
                    "input_recovery": retained["input_issue"]["input_recovery"]}
                   if retained.get("input_issue") else {})}

    def retain_target_rejection(self, evidence, name, args, rejected):
        """Retain one unexecuted action in Run memory, never a Sandbox receipt."""
        problem = rejected.get("error", {})
        save_rejected = (problem.get("code") in {"step_input_save", "step_save_failed"} and
                         definite_save_rejection(problem.get("receipt", problem.get("save"))))
        if ((problem.get("code") not in {"planned_experiment_required", "planned_inputs_required", "step_arguments",
                "step_path", "step_inputs", "step_input_receipt", "step_input_manifest", "step_input_changed",
                "step_timeout", "step_input_manifest_changed", "experiment_observation_required", "assessment_fields", "assessment_receipt",
                "step_assessment_target", "assessment_restatement"} and not save_rejected)
                or name not in STEP_TOOL_MODES):
            return
        properties = step_tool_schema(name)["properties"]
        # Resuming a retained action must never implicitly discard competing code.
        if any(key in args and key not in properties for key in ("source", "edits")):
            return
        values = {k: deepcopy(v) for k, v in args.items() if k in properties}
        invalid = argument_error(name, values)
        if invalid and set(invalid["error"]["fields"]) - {"script_path", *TARGET_RECOVERY_SCHEMA["properties"]["corrections"]["properties"]}:
            return
        if self.target_recovery(evidence) is None:
            values["source"] = values.get("source", "")
            values["action_mode"] = STEP_TOOL_MODES[name]
            if name == "rerun_modelling_step" and values.get("execution_scope") == "search":
                values["action_mode"] = "search"
            from uuid import uuid4
            proposal_id = uuid4().hex
            pending = deepcopy(evidence.workflow.pending_experiment)
            if pending is None and not script_target(values.get("script_path")):
                return
            contract = pending or {"artifact": values["script_path"], "origin": "local",
                "plan_revision": evidence.workflow.plan_revision, "stage": evidence.workflow.current,
                "subtask_id": f"{evidence.workflow.plan_revision}:{evidence.workflow.current}:proposal:{proposal_id}"}
            self._target_rejection = {"contract": contract, "pending_snapshot": pending,
                                      "execution_sequence": evidence.execution_sequence,
                                      "arguments": values,
                                      "fields": [], "removed_fields": []}
        retained = self._target_rejection
        field_for_code = {
            "planned_experiment_required": "script_path", "step_path": "script_path",
            "planned_inputs_required": "input_artifacts", "step_inputs": "input_artifacts",
            "step_input_receipt": "input_artifacts", "step_input_changed": "input_artifacts",
            "step_input_manifest": "input_manifest_path", "step_input_manifest_changed": "input_manifest_path",
            "step_timeout": "timeout_seconds", "experiment_observation_required": "previous_assessment",
            "assessment_receipt": "previous_assessment", "assessment_restatement": "previous_assessment",
            "step_assessment_target": "previous_assessment"}
        if retained:
            retained["removed_fields"] = list(problem.get("remove_fields", []))
            retained["fields"] = list(dict.fromkeys(
                field.split(".")[0] for field in problem.get("fields", [])
                if isinstance(field, str) and field.split(".")[0] in properties))
            if not retained["fields"] and problem.get("code") in field_for_code:
                retained["fields"] = [field_for_code[problem["code"]]]
            retained["input_issue"] = ({key: deepcopy(problem[key]) for key in ("missing_input_paths", "input_recovery")}
                if problem.get("code") == "step_input_receipt" else None)
        recovery = self.target_recovery(evidence)
        if recovery:
            if removed := retained.get("removed_fields"):
                recovery["removed_fields"] = removed
                recovery["rejected_fields"] = list(dict.fromkeys([*recovery["rejected_fields"], *removed]))
                recovery["next_action"] = ("Call resume_modelling_step with subtask_id and script_path. "
                    "Unused fields were removed from the host-retained action; no source/edits need resending. "
                    "Supply only other listed corrections. No sandbox write or command ran.")
                rejected["error"]["recovery"] = recovery
                return True
            rejected["error"]["recovery"] = {**recovery, "next_action":
                "Call resume_modelling_step with these IDs, script_path and only the required corrections. "
                "The host retains the rejected code. Omit previous_assessment when it is already recorded; "
                "include corrections.previous_assessment with outcome when HOST required_previous_assessment is true. "
                "Source/edits are retained in host memory; no sandbox write has committed. Do not resend code. " + recovery.get("input_recovery", "")}
        return recovery is not None

    async def resume(self, evidence, definitions, invoke, stopped, *, call_id, subtask_id,
                     script_path, reason=None, corrections=None):
        def error(code, message):
            return {"ok": False, "error": {"code": code, "message": message,
                                           "kind": "step_contract", "command_dispatched": False}}
        if stopped.is_set():
            from open_agent_world.plugin_api import AgentRuntimeError
            raise AgentRuntimeError("AtomSculptor Run was stopped")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            return error("target_recovery_fields", "Omit reason or provide a nonempty note.")
        if pending := self.pending_input_check():
            if (not pending["operation_id"] or subtask_id != pending["subtask_id"]
                    or script_path != pending["script_path"] or corrections):
                return error("input_check_resume", "Use the retained input check's subtask_id and script_path "
                             "with no corrections. Modelling has not been dispatched.")
            return await self.run(evidence, definitions, invoke, stopped, call_id=call_id,
                                  _resume_input=True, **self._input_check["arguments"])
        recovery = self.target_recovery(evidence)
        if not recovery or subtask_id != recovery["subtask_id"]:
            return error("target_recovery_stale", "Use the current retained action and subtask IDs; no command was dispatched.")
        if self.active or evidence.pending or evidence.executions or evidence.inline_pending or evidence.skill_operations:
            return error("step_in_progress", "Collect native execution receipts before correcting a target; never replay unknown work.")
        if not script_target(script_path):
            return error("target_recovery_fields", "Supply one literal relative .py target.")
        if corrections is not None and (not isinstance(corrections, Mapping) or set(corrections) -
                set(TARGET_RECOVERY_SCHEMA["properties"]["corrections"]["properties"])):
            return error("target_recovery_fields", "Correct only declared execution/previous_assessment fields; code and checks are immutable.")
        if script_path != recovery["expected_script_path"] and not recovery["can_correct_local_target"]:
            return error("target_recovery_plan", "Keep the Planner's target. Correct the submitted script_path or request Planner review.")
        # Only an unexecuted local action may change its filename. Its identity,
        # scientific contract, native facts and stage acceptance stay intact.
        retained = self._target_rejection
        values = deepcopy(retained["arguments"])
        values.update(deepcopy(corrections or {}))
        if evidence.current_experiment().get("assessment_status") == "recorded" and not (corrections or {}).get("previous_assessment"):
            values.pop("previous_assessment", None)
        mode = values.get("action_mode")
        if values.get("sandbox") != retained["arguments"].get("sandbox"):
            if values.get("sandbox") not in evidence.actions.sandbox_states:
                return error("target_recovery_sandbox", "Choose an explicitly authorized sandbox from HOST sandbox_states.")
            if mode != "new" or recovery["sandbox_write_committed"] or evidence.has_pending_native_work():
                return error("target_recovery_sandbox", "Only an uncommitted new-file action can change sandbox; saved-source repairs keep their original sandbox.")
        if script_path != retained["arguments"].get("script_path") and mode in {"patch", "rerun", "search"} and (values.get("sandbox"), script_path) not in evidence.script_sources:
            result = error("target_recovery_source", "The retained action uses saved source/edits; the new path has no saved base. Resume at the retained path, or submit a separate new-file action with its actual source. The plan and retained proposal are unchanged.")
            result["error"].update(retry_tool="resume_modelling_step", retry_arguments={"subtask_id":recovery["subtask_id"], "script_path":retained["arguments"]["script_path"], "corrections":deepcopy(corrections or {})})
            return result
        previous_pending = deepcopy(evidence.workflow.pending_experiment)
        previous_retained = deepcopy(retained)
        if evidence.workflow.pending_experiment is not None:
            evidence.workflow.pending_experiment["artifact"] = script_path
        values["script_path"] = script_path
        # A pre-dispatch refusal is still this proposal, not a new action.
        # run() consumes it when dispatch starts, including an uncertain result.
        retained["arguments"] = deepcopy(values)
        retained["contract"]["artifact"] = script_path
        retained["pending_snapshot"] = deepcopy(evidence.workflow.pending_experiment)
        result = await self.run(evidence, definitions, invoke, stopped, call_id=call_id, **values)
        if (result.get("error", {}).get("command_dispatched") is False
                and not result.get("submitted_changes_saved") and not evidence.has_pending_native_work()):
            evidence.workflow.pending_experiment = previous_pending
            self._target_rejection = previous_retained
            result["error"]["recovery"] = self.target_recovery(evidence)
        elif result.get("error", {}).get("command_dispatched") is False:
            name = next(n for n, m in STEP_TOOL_MODES.items() if m == ("rerun" if values["action_mode"] == "search" else values["action_mode"]))
            if not self.retain_target_rejection(evidence, name, values, result):
                # A different, non-correctable state owns the next action now.
                # Never keep advertising a superseded input correction.
                self._target_rejection = None
        result["target_correction"] = {**recovery, "script_path": script_path, "reason": reason,
                                       "code_reused": True}
        return result

    def snapshot(self):
        return {"available": self.available, "active": self.active,
                "recent_steps": [{k: r[k] for k in ("script_path", "source_version", "state", "action_mode", "stage", "subtask_id") if k in r}
                                 for r in self.records[-3:]],
                "argument_issue": self.argument_issue,
                "support_files": [{"sandbox": sandbox, "path": path}
                    for (sandbox, path), owned in {(r["sandbox"], path): owned for r in self.records
                        for path, owned in r.get("host_input_files", {}).items()
                        if self.helper_module and posixpath.basename(path) == self.helper_module + ".py"}.items()],
                "input_blocker": deepcopy(self.input_blocker),
                "pending_input_check": self.pending_input_check(),
                "target_recovery": ({"subtask_id": self._target_rejection["contract"]["subtask_id"],
                    "expected_script_path": self._target_rejection["contract"]["artifact"],
                    "actual_script_path": self._target_rejection["arguments"].get("script_path"),
                    "submitted_changes_saved": False, "command_dispatched": False} if self._target_rejection else None),
                "contract": "One question -> saved code -> actual execution -> assessment. "
                    "Choose the next question only after that evidence; future stage goals are not this step."}

    async def run(self, evidence, definitions, invoke, stopped, *, call_id, sandbox,
                  script_path, source, question=None, expected_output=None, stop_condition=None, timeout_seconds=None,
                  previous_assessment=None, edits=None, execution_scope="sample", argv=None,
                  rewrite=False, action_mode="", input_artifacts=None, input_manifest_path=None, repeat_purpose=None,
                  rewrite_reason=None, _resume_input=False):
        def error(code, message, **details):
            return {"ok": False, "error": {"code": code, "message": message,
                "kind": "step_contract", "command_dispatched": False, **details}}

        if self.active or evidence.pending or evidence.executions or evidence.inline_pending or evidence.skill_operations:
            return error("step_in_progress", "Collect the active execution step before starting another.")
        pending_input = self._input_check
        if pending_input and not _resume_input:
            return error("step_in_progress", "Resolve the retained native input check before starting another step.",
                         input_check=self.pending_input_check())
        if _resume_input and (not pending_input
                or pending_input["record"]["stage"] != evidence.workflow.current
                or pending_input["record"]["plan_revision"] != evidence.workflow.plan_revision
                or pending_input["pending_experiment"] != evidence.workflow.pending_experiment
                or pending_input["execution_sequence"] != evidence.execution_sequence):
            return error("input_check_stale", "The plan or execution changed while collecting the input check. "
                         "The retained step was not dispatched.")
        if not evidence.workflow.active or evidence.workflow.current not in {"probe", "build"}:
            return error("step_phase", "Use this tool only for the current probe/build experiment.")
        fields = {"script_path": script_path, "question": question,
                  "expected_output": expected_output, "stop_condition": stop_condition}
        fill_step_fields(evidence, fields)
        question, expected_output, stop_condition = (fields.get(key) for key in STEP_FIELDS)
        for name, value in {key: fields[key] for key in STEP_FIELDS}.items():
            if value is not None and (not isinstance(value, str) or len(value) > STEP_FIELD_MAX_CHARS):
                return error("step_field", "Optional action descriptions must be strings within the declared size limit.",
                             field=name, max_chars=STEP_FIELD_MAX_CHARS)
        if not script_target(script_path):
            return error("step_path", "Use ONE literal relative .py target; put reuse instructions in code/input_artifacts.")
        if timeout_seconds is not None and (type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 3600):
            return error("step_timeout", "Use a finite timeout_seconds between 1 and 3600.")
        if execution_scope not in {"sample", "search"} or (argv is not None and
                (not isinstance(argv, list) or len(argv) > 32 or any(not isinstance(v, str) for v in argv))):
            return error("step_arguments", "Choose sample/search and a list of script arguments.")
        if repeat_purpose is not None and (not isinstance(repeat_purpose, str) or not repeat_purpose.strip()):
            return error("step_arguments", "Use a nonempty repeat_purpose to request an intentional repeated measurement.")
        key = (sandbox, posixpath.normpath(script_path))
        latest = evidence.latest_experiment()
        from .measurements import relative_path, INPUT_GUARD
        if input_artifacts is not None and (not isinstance(input_artifacts, list) or len(input_artifacts) > 8
                or any(not isinstance(a, Mapping) or set(a) != {"path"}
                       or not relative_path(a["path"]) for a in input_artifacts)
                or len({a["path"] for a in input_artifacts}) != len(input_artifacts)):
            return error("step_inputs", "Use up to eight distinct HOST artifact paths.")
        planned_inputs = evidence.workflow.pending_experiment or {}
        proposed = previous_assessment.get("next_experiment") if isinstance(previous_assessment, Mapping) else None
        if isinstance(proposed, Mapping) and proposed.get("artifact") == script_path:
            planned_inputs = proposed
        explicit_inputs = input_artifacts is not None
        if input_artifacts is None and planned_inputs.get("input_paths"):
            input_artifacts = [{"path": path} for path in planned_inputs["input_paths"]]
        if input_artifacts is not None and (not isinstance(input_artifacts, list) or len(input_artifacts) > 8
                or any(not isinstance(a, Mapping) or set(a) != {"path"} or not relative_path(a["path"]) for a in input_artifacts)):
            return error("step_inputs", "Use up to eight distinct HOST artifact paths.")
        if any(a["path"] == script_path for a in input_artifacts or []) and (sandbox, script_path) not in evidence.scripts:
            return error("step_inputs", "A new script is its output target, not an existing input. Remove script_path from input_artifacts; use [] if it consumes no files.",
                fields=["input_artifacts"], input_paths_source="explicit" if explicit_inputs else "inherited",
                self_input_path=script_path)
        inputs = []
        for artifact in input_artifacts or []:
            handoff = evidence.input_receipt(sandbox, artifact["path"])
            if handoff is None:
                return error("step_input_receipt", "This input has no native file receipt in the chosen Sandbox. Observe the saved file with read_sandbox_file before resuming, or correct input_artifacts.",
                             fields=["input_artifacts"], input_paths_source="explicit input_artifacts" if explicit_inputs else "inherited planned input_paths",
                             path=artifact["path"],
                             **evidence.artifact_input_feedback(sandbox, [artifact["path"]]))
            inputs.append({k: deepcopy(v) for k, v in handoff.items() if k != "inspection"})
        if inputs and input_manifest_path is None:
            from uuid import uuid4
            previous_input = next((r for r in reversed(self.records) if r.get("sandbox") == sandbox
                and r.get("script_path") == key[1] and r.get("input_artifacts") == inputs), None)
            input_manifest_path = ((previous_input or {}).get("input_manifest_path")
                                   or posixpath.join(posixpath.dirname(key[1]), ".oaw-inputs-" + uuid4().hex + ".json"))
        if inputs and (not relative_path(input_manifest_path) or not input_manifest_path.endswith(".json")
                       or input_manifest_path in {a["path"] for a in inputs} or input_manifest_path == key[1]):
            return error("step_input_manifest", "Use a relative .json manifest distinct from the inputs and script, and load it in this script.")
        if not inputs and input_manifest_path is not None:
            return error("step_input_manifest", "input_manifest_path requires input_artifacts.")
        if any(a == "--oaw-input-manifest" or a.startswith("--oaw-input-manifest=") for a in argv or []):
            return error("step_arguments", "--oaw-input-manifest is host-owned; use input_manifest_path and parse this flag in your script.")
        input_identity = [{k: deepcopy(a[k]) for k in ("path", "units", "frame", "components", "layout", "command_id", "execution_sequence", "version_id", "write_invocation_id", "read_invocation_id", "source_version") if k in a}
                          for a in inputs]
        existing = evidence.scripts.get(key)
        # Old direct callers can still create or supply an actual patch. A
        # missing code change must never silently mean rerun after a failure.
        mode = action_mode or ("patch" if edits is not None else "rewrite" if rewrite else
            "new" if not existing else "search" if execution_scope == "search" else "patch")
        normalized_from = None
        if mode == "rewrite" and not existing and isinstance(source, str) and source.strip() and edits is None:
            normalized_from, mode = "rewrite", "new"
        if mode not in {"new", "patch", "rewrite", "rerun", "search"}:
            return error("step_mode", "Choose new, patch, rewrite, rerun or search.")
        if mode == "search":
            execution_scope = "search"
        if repeat_purpose is not None and mode not in {"rerun", "search"}:
            return error("step_arguments", "repeat_purpose is for explicit saved-code execution only, not repairs.")
        if source and edits:
            return error("step_source", "Supply source OR exact edits, not both.")
        if edits is not None and (not isinstance(edits, list) or not edits or any(
                not isinstance(v, Mapping) or set(v) != {"old", "new"} or
                not all(isinstance(v[k], str) for k in ("old", "new")) for v in edits)):
            return error("step_edits", "Supply native exact old/new edits.")
        if not isinstance(source, str) or (not source.strip() and not existing):
            return error("empty_script", "Supply runnable source, or edits/reuse with the saved script path.")
        version = existing.version if existing else 1
        if mode == "new" and (existing or not source.strip() or edits is not None):
            return error("step_mode", "new needs source for a new artifact; use patch or explicit rewrite for existing source.")
        if mode == "patch" and (not existing or source.strip() or not edits):
            return error("step_patch_required", "A repair requires action_mode=patch, edits=[{old,new}]. "
                "No patch was supplied; no command ran.", source_context=evidence._current_source_head("structure_builder"))
        if mode == "rewrite" and (not existing or not source.strip() or edits is not None
                                  ):
            return error("step_revision", "This path has no saved script; use run_modelling_step with this source to create it." if not existing else "Explicit rewrite needs full source for the saved path and no edits.", retry_tool="run_modelling_step" if not existing else "rewrite_modelling_step")
        if mode in {"rerun", "search"} and (not existing or source.strip() or edits is not None):
            return error("step_mode", "rerun/search reuse saved bytes; omit source/edits.")
        if mode == "patch" and any(not v["old"] or v["old"] == v["new"] for v in edits):
            return error("step_no_change", "Patch old/new must describe a real change; no command ran.")
        patch_normalization = []
        if mode == "patch" and key in evidence.script_sources:
            from open_agent_world.plugin_api.sandbox import apply_text_edits
            from open_agent_world.plugin_api.sandbox import SandboxValidationError
            try:
                preview = apply_text_edits(evidence.script_sources[key].encode(), edits)
            except (ValueError, SandboxValidationError) as exc:
                if len(edits) > 20:
                    return error("step_edits", str(exc))
                from .patch_preview import preview_python_patch
                normalized_edits, patch_normalization, issue = preview_python_patch(evidence.script_sources[key], edits)
                if issue is not None:
                    return error("step_edits", str(exc), source_version=existing.version, **issue)
                edits = normalized_edits
                try:
                    preview = apply_text_edits(evidence.script_sources[key].encode(), edits)
                except (ValueError, SandboxValidationError) as rejected:
                    return error("step_edits", str(rejected))
            if preview.decode() == evidence.script_sources.get(key):
                return error("step_no_change", "The edits cancel out; no source change or command occurred.")
        if mode == "rewrite" and source == evidence.script_sources.get(key):
            return error("step_no_change", "Rewrite supplied identical bytes; choose a real patch or an explicit rerun.")
        if mode in {"rerun", "search"} and not repeat_purpose and existing.exit_code not in {None, 0}:
            last = evidence.last_execution_inputs.get(key, {})
            if (list(argv or []) == last.get("argv", []) and
                    last.get("environment_revision", 0) == evidence.environment_revisions.get(sandbox, 0)
                    and input_identity == last.get("input_artifacts", [])):
                return error("step_unchanged_failure", "The failed source, arguments and observed environment are unchanged. "
                    "Patch the failure, change explicit experiment inputs, or request Planner review; no command ran.")
        operations = {evidence.semantic_tool(d.name): d for d in definitions}
        if not {"write_sandbox_text_file", "execute_command"} <= operations.keys():
            return error("step_capabilities", "Connect the native Sandbox write and execute capabilities.")
        reused_source = evidence.script_sources.get(key) if not source.strip() and not edits else None
        if not source.strip() and not edits and not reused_source:
            return error("step_source_unavailable", "Supply source or exact edits; this Run has no confirmed source to reuse.")
        prior = evidence.current_experiment()
        assessment_reused = prior["assessment_status"] == "recorded"
        if previous_assessment is not None:
            next_action = previous_assessment.get("next_experiment") if isinstance(previous_assessment, Mapping) else None
            if (isinstance(next_action, Mapping) and next_action.get("artifact") is not None
                    and next_action["artifact"] != script_path):
                # Assessing can schedule the next subtask. Check its target
                # before committing that decision or overwriting saved code.
                return error("step_assessment_target", "In a combined assessment+execution, next_experiment describes "
                    "THIS submitted action. Match its artifact to script_path; choose any later experiment only after "
                    "this result. Correct previous_assessment, retaining the unexecuted code.",
                    fields=["previous_assessment"], expected_script_path=script_path,
                    submitted_changes_saved=False)
            if isinstance(previous_assessment, Mapping) and "next_step" not in previous_assessment:
                previous_assessment = {**previous_assessment, "next_step": question or ""}
            if explicit_inputs and isinstance(next_action, Mapping) and prior["assessment_status"] != "recorded":
                # Commit the inputs of this combined action, not an overridden
                # list that would immediately refuse the same execution again.
                previous_assessment = deepcopy(previous_assessment)
                previous_assessment["next_experiment"]["input_paths"] = [a["path"] for a in input_artifacts]
            assessed = evidence.workflow.assess_previous(evidence, previous_assessment, reuse_recorded=True)
            if not assessed.get("ok"):
                return assessed
            if assessed.get("probe_completed") and assessed.get("checkpoint_status") == "completed":
                build = evidence.workflow.pending_experiment or {}
                if mode != "new" or script_path != build.get("artifact"):
                    return {"ok": True, "checkpoint_result": assessed["checkpoint_result"],
                        "next_stage": evidence.workflow.current, "command_dispatched": False,
                        "submitted_changes_saved": False,
                        "next_action": "The input checkpoint is complete. No proposed extra probe was saved or executed. "
                            "Use the committed build experiment to construct the first candidate from retained inputs."}
        if evidence.workflow.current not in {"probe", "build"}:
            return error("step_phase", "Checkpoint advanced; use the requested delivery tools instead of another experiment.")
        repair_producer = evidence.workflow.is_protocol_repair(evidence, sandbox, script_path)
        dependency_error = evidence.workflow.validate_dependencies({} if repair_producer else evidence.workflow.pending_experiment or {}, evidence, sandbox,
            input_paths=[a["path"] for a in inputs])
        if dependency_error:
            return dependency_error
        # The same receipt gates apply to the composite and ordinary tool path.
        denied = evidence.workflow.before_tool("structure_builder", "run_modelling_step", {}, evidence)
        if denied:
            return denied
        denied = evidence.workflow.before_tool("structure_builder", "run_modelling_step", {"sandbox": sandbox, "script_path": script_path}, evidence)
        if denied:
            retained_args = dict(sandbox=sandbox, script_path=script_path, source=source, question=question,
                expected_output=expected_output, stop_condition=stop_condition, timeout_seconds=timeout_seconds,
                previous_assessment=previous_assessment, edits=edits,
                execution_scope=execution_scope, argv=argv, rewrite=rewrite, action_mode=mode,
                input_artifacts=input_artifacts, input_manifest_path=input_manifest_path, repeat_purpose=repeat_purpose,
                rewrite_reason=rewrite_reason)
            name = next(n for n, m in STEP_TOOL_MODES.items() if m == ("rerun" if mode == "search" else mode))
            self.retain_target_rejection(evidence, name, retained_args, denied)
            return denied
        planned = evidence.workflow.pending_experiment
        if planned and planned.get("artifact") != script_path:
            planned = None  # A producer repair leaves the scheduled consumer pending.
        identity = json.dumps([sandbox, key[1], version, list(argv or []), input_identity,
            evidence.environment_revisions.get(sandbox, 0)], sort_keys=True, ensure_ascii=False)
        if pending_input and (identity != pending_input["identity"]
                              or inputs != pending_input["record"]["input_artifacts"]):
            return error("input_check_stale", "The retained step's source version, inputs or environment changed. "
                         "Its earlier input check cannot authorize modelling.")
        guard_identity = json.dumps([sandbox, input_identity,
            evidence.environment_revisions.get(sandbox, 0)], sort_keys=True, ensure_ascii=False)
        self.input_blocker = None
        if inputs and guard_identity in self.input_rejections:
            self.input_blocker = deepcopy(self.input_rejections[guard_identity])
            self.input_blocker.update(plan_revision=evidence.workflow.plan_revision, stage=evidence.workflow.current,
                subtask_id=(evidence.workflow.pending_experiment or {}).get("subtask_id"), script_path=key[1])
            return error("step_input_changed", "This exact input/layout/guard/environment already failed its native check. "
                "Use the retained diagnosis; report blocked rather than resubmit code or request scientific review.",
                reused_input_check=True, input_check_dispatched=False, **deepcopy(self.input_blocker))
        cached = self.completed_results.get(identity)
        if mode in {"rerun", "search"} and not repeat_purpose and cached:
            if cached.get("reuse_feedback_sent"):
                return error("unchanged_execution", "This exact execution was already returned from cache. Reuse its existing receipt without asking for a new experiment; for an intentional fresh measurement supply repeat_purpose. No new evidence was produced.", retry_tool="rerun_modelling_step", retry_arguments={"sandbox":sandbox,"script_path":script_path,"argv":list(argv or []),"execution_scope":execution_scope}, required_fields=["repeat_purpose"], cached_execution={k:v for k,v in cached.items() if k != "reuse_feedback_sent"})
            cached["reuse_feedback_sent"] = True
            return {"ok": cached["exit_code"] == 0, "status": "reused", "task_complete": False, "reused_execution": True, "new_execution": False,
                    "no_new_evidence": True, **{k:deepcopy(v) for k,v in cached.items() if k != "reuse_feedback_sent"},
                    "next_action": "The same saved source, semantic argv, input artifacts and environment were already executed. "
                        "Use this receipt; change explicit inputs/code for new evidence, or supply repeat_purpose for an intentional repeat."}
        hooks = evidence.tool_callbacks("structure_builder")
        self.active = True
        self.argument_issue = None
        self.argument_failures = 0
        self._target_rejection = None
        record = pending_input["record"] if pending_input else {
                  "question": question, "expected_output": expected_output, "stop_condition": stop_condition,
                  "sandbox": sandbox, "script_path": posixpath.normpath(script_path),
                  "source_version": version, "execution_scope": execution_scope, "action_mode": mode,
                  **({"normalized_from": normalized_from} if normalized_from else {}),
                  **({"patch_normalization": patch_normalization} if patch_normalization else {}),
                  "plan_revision": evidence.workflow.plan_revision, "stage": evidence.workflow.current,
                  "previous_execution_sequence": prior.get("execution_sequence"), "assessment_reused": assessment_reused,
                  "input_artifacts": inputs, "input_manifest_path": input_manifest_path,
                  "subtask_id": planned.get("subtask_id") if planned else next((r["subtask_id"] for r in reversed(self.records)
                      if mode != "new" and r.get("sandbox") == sandbox and r.get("script_path") == key[1]
                      and r.get("stage") == evidence.workflow.current and r.get("plan_revision") == evidence.workflow.plan_revision
                      and r.get("subtask_id")), f"{evidence.workflow.plan_revision}:{evidence.workflow.current}:{call_id}"),
                  "semantic_argv": list(argv or []), "repeat_purpose": repeat_purpose,
                  "rewrite_reason": rewrite_reason,
                  "state": "started"}
        if not pending_input:
            self.records.append(record)

        async def operation(name, args):
            if stopped.is_set():
                raise asyncio.CancelledError()
            definition = operations[name]
            tool = SimpleNamespace(name=definition.name)
            context = SimpleNamespace(function_call_id=f"{call_id}:{name}", native_invocation_call_id=call_id)
            if name == "execute_command":
                evidence._verified_execution_inputs[context.function_call_id] = {"input_artifacts": deepcopy(input_identity),
                    "argv": list(argv or []), "repeat_purpose": repeat_purpose}
            try:
                rejected = await hooks["before_tool_callback"](tool, args, context)
            finally:
                evidence._verified_execution_inputs.pop(context.function_call_id, None)
            if rejected is not None:
                return rejected
            response = (await execute_tool(lambda: invoke(definition.capability_id, args))).response
            # Real receipt and live authorization come from OAW. These callbacks
            # observe that result; they never invent function exchanges/events.
            await hooks["after_tool_callback"](tool, args, context, response)
            return response

        try:
            if inputs or self.helper_module:
                # Invoke existing authorized operations without recording the
                # host read-only guard as a model-produced experiment.
                async def invoke_input(capability, args):
                    if stopped.is_set():
                        raise asyncio.CancelledError()
                    return (await execute_tool(lambda: invoke(capability, args))).response

                async def native(name, args):
                    return await invoke_input(operations[name].capability_id, args)
                from uuid import uuid4
                if self.guard_path is None:
                    self.guard_path = ".oaw-input-check-" + uuid4().hex + ".py"
                guard_path = self.guard_path
                # Reuse the same native ownership/file boundary for the guard
                # and the final, inspected manifest. Inspection precedes the
                # manifest so the consumer receives the current byte metadata.
                confirmed = {path: owned for previous in self.records[:-1] if previous["sandbox"] == sandbox
                             for path, owned in previous.get("host_input_files", {}).items()}
                async def save_input(path, content):
                    args = {"sandbox": sandbox, "path": path, "content": content,
                            "overwrite": path in confirmed}
                    saved_input = await native("write_sandbox_text_file", args)
                    payload = _payload(saved_input)
                    if payload.get("written") != len(content.encode()):
                        record["state"] = "input_save_failed"
                        detail = payload.get("error") or {}
                        detail = detail.get("message", detail) if isinstance(detail, Mapping) else detail
                        return error("step_input_save", "Input guard/manifest save was not confirmed; no modelling command ran. " + str(detail), receipt=saved_input)
                    record.setdefault("host_input_files", {})[path] = True
                    return None
                if self.helper_module and not pending_input:
                    async def save_helper(path, content):
                        if path in confirmed:
                            record.setdefault("host_input_files", {})[path] = confirmed[path]
                            return None
                        return await save_input(path, content)
                    rejected = await self.prepare_helper(key[1], save_helper)
                    if rejected:
                        return rejected
            if inputs:
                if pending_input:
                    guarded = pending_input["receipt"]
                else:
                    rejected = await save_input(guard_path, INPUT_GUARD)
                    if rejected:
                        return rejected
                    guarded = await native("execute_command", {"sandbox": sandbox,
                        "argv": ["python3", guard_path, json.dumps(inputs, ensure_ascii=False, sort_keys=True)]})
                checked = _payload(guarded)
                operation_id = checked.get("operation_id") if checked.get("status") == "running" else None
                operation_id = operation_id if isinstance(operation_id, str) and operation_id else None
                if operation_id:
                    record["state"] = "input_check_pending"
                    if not pending_input:
                        # Keep the proposal in this Run before awaiting. Resume rechecks
                        # the step contract and waits on this receipt without reapplying its assessment.
                        self._input_check = {"record": record, "operation_id": operation_id, "receipt": guarded,
                            "identity": identity, "pending_experiment": deepcopy(evidence.workflow.pending_experiment),
                            "execution_sequence": evidence.execution_sequence, "arguments": {
                                "sandbox": sandbox, "script_path": script_path, "source": source,
                                "question": question, "expected_output": expected_output, "stop_condition": stop_condition,
                                "timeout_seconds": timeout_seconds, "edits": deepcopy(edits),
                                "execution_scope": execution_scope, "argv": deepcopy(argv), "action_mode": mode,
                                "input_artifacts": deepcopy(input_artifacts), "input_manifest_path": input_manifest_path,
                                "repeat_purpose": repeat_purpose, "rewrite_reason": rewrite_reason}}
                    from .actions import collect_sandbox_operation
                    guarded = await collect_sandbox_operation(evidence, operations.get("wait_sandbox_operation"),
                        invoke_input, guarded, stopped, sandbox=sandbox, workflow_event="modelling_input_check_wait")
                    checked = _payload(guarded)
                # The successful payload helper intentionally hides errors. Read
                # terminal failure metadata separately without treating it as verification.
                receipt = checked or (guarded if isinstance(guarded, Mapping) else {})
                receipt_ids = {receipt[key] for key in ("command_id", "operation_id") if isinstance(receipt.get(key), str)}
                matching = operation_id is None or receipt_ids == {operation_id}
                problem = receipt.get("error")
                not_started = (receipt.get("status") != "running" and isinstance(problem, Mapping)
                               and problem.get("command_dispatched") is False)
                if matching and (not_started or receipt.get("cancelled") or receipt.get("timed_out")
                                 or receipt.get("status") in {"failed", "cancelled", "interrupted"}):
                    self._input_check = None
                    record["state"] = "input_check_failed"
                    return error("step_input_check_failed", "The native input check did not complete successfully. "
                                 "No modelling source was saved or dispatched.", kind="native_dependency",
                                 input_check=guarded, submitted_changes_saved=False)
                if operation_id and (not matching or checked.get("status") == "running"
                                     or type(checked.get("exit_code")) is not int):
                    return error("step_input_pending", "The input check's terminal receipt is unavailable. "
                                 "Use resume_modelling_step to collect the same operation and continue the retained step.",
                                 kind="native_dependency", input_check=guarded, recovery=self.pending_input_check(),
                                 submitted_changes_saved=False)
                if type(checked.get("exit_code")) is not int:
                    record["state"] = "input_check_unknown"
                    self._input_check = {"record": record, "operation_id": None}
                    return error("step_input_unknown", "No native input check receipt or operation ID was confirmed. "
                                 "Inspect the Sandbox. No modelling source was saved or dispatched.",
                                 kind="native_dependency", input_check=guarded, submitted_changes_saved=False)
                self._input_check = None
                try:
                    guard_report = json.loads(checked.get("stdout", ""))
                    matched = guard_report.get("oaw_inputs_verified") == inputs
                except (ValueError, AttributeError, TypeError):
                    matched = False
                if checked["exit_code"] != 0 or not matched:
                    record["state"] = "input_rejected"
                    try:
                        diagnosis = json.loads(checked.get("stdout", "")).get("oaw_input_error")
                    except (ValueError, AttributeError):
                        diagnosis = None
                    if isinstance(diagnosis, dict):
                        self.input_blocker = {"input_check": deepcopy(guarded), "diagnosis": diagnosis,
                            "plan_revision": evidence.workflow.plan_revision, "stage": evidence.workflow.current,
                            "subtask_id": record["subtask_id"], "script_path": record["script_path"],
                            "sandbox": sandbox, "input_identity": deepcopy(input_identity),
                            "environment_revision": evidence.environment_revisions.get(sandbox, 0),
                            "modelling_command_dispatched": False}
                        # A layout failure is deterministic for these verified
                        # bytes. A missing file could be externally
                        # repaired, so never cache it as an unchanged layout.
                        if str(diagnosis.get("field", "")).startswith("layout."):
                            self.input_rejections[guard_identity] = deepcopy(self.input_blocker)
                    return error("step_input_changed", "Input bytes or declared data layout failed the native check; inspect them before modelling.",
                                 input_check_dispatched=True, input_check=guarded, diagnosis=diagnosis,
                                 next_action="Use the exact guard diagnosis. If the producer receipt cannot be repaired safely, finish_task status=blocked; this is not new scientific evidence.")
                metadata = guard_report.get("oaw_input_metadata")
                if metadata is not None:
                    expected = {a["path"] for a in inputs}
                    if (not isinstance(metadata, list) or len(metadata) != len(inputs)
                            or any(not isinstance(m, Mapping) or not isinstance(m.get("path"), str) for m in metadata)
                            or {m["path"] for m in metadata} != expected):
                        record["state"] = "input_metadata_rejected"
                        return error("step_input_metadata", "Native metadata did not cover the verified input paths; no modelling command ran.")
                    record["input_metadata"] = deepcopy(metadata)
                    for artifact in inputs:
                        description = next(m for m in metadata if m["path"] == artifact["path"])
                        artifact["inspection"] = deepcopy(description)
                        if (sandbox, artifact["path"]) in evidence.artifact_handoffs:
                            evidence.artifact_handoffs[(sandbox, artifact["path"])]["inspection"] = deepcopy(description)
                rejected = await save_input(input_manifest_path, json.dumps(inputs, ensure_ascii=False, sort_keys=True))
                if rejected:
                    return rejected
                record["input_check"] = {"command_id": checked.get("command_id"), "exit_code": 0,
                                         "source": "native Sandbox file inspection"}
            if mode in {"rerun", "search"}:
                saved = {"reused_saved_file": True, "path": record["script_path"]}
            else:
                save_args = {"sandbox": sandbox, "path": record["script_path"], "overwrite": existing is not None}
                if edits:
                    save_args["edits"] = edits
                else:
                    save_args["content"] = source
                saved = await operation("write_sandbox_text_file", save_args)
                receipt = _payload(saved)
                if (not isinstance(receipt, Mapping) or type(receipt.get("written")) is not int
                        or receipt["written"] <= 0):
                    record["state"] = "save_rejected" if definite_save_rejection(saved) else "save_failed"
                    return error("step_save_failed", "Script save was not confirmed; no command dispatched.",
                                 kind="native_dependency", save=saved)
            record["state"] = "saved"
            current = evidence.scripts.get(key)
            record["source_version"] = current.version if current else version
            record["bytes_changed"] = existing is None or record["source_version"] != existing.version
            if mode in {"patch", "rewrite"} and not record["bytes_changed"]:
                record["state"] = "unchanged"
                return error("step_no_change", "The submitted edit did not change the saved source.", save=saved)
            args = {"sandbox": sandbox, "argv": ["python3", record["script_path"], *(argv or [])]}
            if inputs:
                args["argv"].extend(["--oaw-input-manifest", input_manifest_path])
            record["native_argv"] = list(args["argv"])
            execute = operations["execute_command"]
            if timeout_seconds is not None:
                if "timeout_seconds" not in evidence.tool_fields.get(execute.name, set()):
                    record["state"] = "execution_not_started"
                    return error("step_timeout_unavailable", "Native execute tool does not expose timeout_seconds; saved source retained.")
                args["timeout_seconds"] = timeout_seconds
            result = await operation("execute_command", args)
            rejection = result.get("error") if isinstance(result, Mapping) else None
            if isinstance(rejection, Mapping) and rejection.get("command_dispatched") is False:
                # A definite host refusal is not an unknown native execution.
                # Source was saved, but no command exists to wait for/replay.
                record["state"] = "execution_not_started"
                evidence.notice("structure_builder", "Saved step execution was rejected before dispatch",
                                workflow_event="modelling_step", **record)
                return {"ok": False, "step": dict(record), "save": saved, "execution": result,
                        "error": dict(rejection), "submitted_changes_saved": True,
                        "next_action": "Resolve the reported execution-field rejection using the saved source. "
                                       "No command was dispatched; do not wait for an unknown execution."}
            # invoke uses the normal native operation collection path. An absent
            # waiter or a denial preserves running/unknown, never implies exit 0.
            execution = _payload(result)
            record["state"] = ("finished" if isinstance(execution, Mapping) and type(execution.get("exit_code")) is int
                               else "running" if isinstance(execution, Mapping) and execution.get("status") == "running"
                               else "execution_unknown")
            record["exit_code"] = execution.get("exit_code") if isinstance(execution, Mapping) else None
            record["command_id"] = execution.get("command_id") if isinstance(execution, Mapping) else None
            if record["state"] == "finished" and record["exit_code"] == 0 and execution_scope == "sample":
                self.samples.add((sandbox, record["script_path"], record["source_version"]))
            if record["state"] == "finished":
                completed_identity = json.dumps([sandbox, key[1], record["source_version"], list(argv or []),
                    input_identity, evidence.environment_revisions.get(sandbox, 0)], sort_keys=True, ensure_ascii=False)
                self.completed_results[completed_identity] = {"exit_code": record["exit_code"],
                    "command_id": record["command_id"], "script_path": key[1], "source_version": record["source_version"],
                    "semantic_argv": list(argv or []), "execution_scope": execution_scope,
                    "execution_sequence": evidence.execution_sequence,
                    "measurements": deepcopy(evidence.measurement_reports.get(evidence.execution_sequence))}
                pending = evidence.workflow.pending_experiment
                if pending and pending["plan_revision"] == evidence.workflow.plan_revision and (pending.get("origin") == "stage" or pending["artifact"] == key[1]):
                    evidence.workflow.pending_experiment = None
            evidence.notice("structure_builder", "Measured execution step returned; assess before the next question",
                            workflow_event="modelling_step", **record)
            planned_input_feedback = None
            if record["state"] == "finished" and record["exit_code"] == 0:
                produced = sorted(path for (box, path), row in evidence.artifact_handoffs.items()
                                  if box == sandbox and row.get("command_id") == record["command_id"])
                wanted = sorted({path for stage in evidence.workflow.plan or []
                                 for path in ((stage.get("experiment") or {}).get("input_paths") or [])})
                unreached = [path for path in wanted
                             if (sandbox, path) not in evidence.artifact_handoffs and path not in produced]
                if unreached:
                    planned_input_feedback = evidence.artifact_input_feedback(sandbox, unreached, record["script_path"])
            if record["state"] == "execution_unknown":
                evidence.executions[f"{call_id}:unconfirmed_step"] = [
                    ((sandbox, record["script_path"]), record["source_version"])]
            from .measurements import constraint_failures
            measured = evidence.measurement_reports.get(evidence.execution_sequence) if record["state"] == "finished" else None
            issues = evidence.measurement_issues.get(evidence.execution_sequence, []) if record["state"] == "finished" else []
            answer = {"ok": record["state"] in {"finished", "running"} and record["exit_code"] in {None, 0},
                      "assessment_reused": assessment_reused,
                      "exit_code": record["exit_code"], "step": dict(record), "save": saved, "execution": result,
                      "measurements": deepcopy(measured),
                      "measurement_issues": deepcopy(issues),
                      "constraint_failures": constraint_failures(measured or {}),
                      "next_action": evidence.actions.next_action(evidence)[0]}
            if planned_input_feedback:
                answer["planned_input_feedback"] = planned_input_feedback
            if record["state"] == "execution_unknown":
                # A returned tool error is not a command termination receipt.
                # Keep uncertainty explicit rather than silently resubmitting.
                answer["error"] = {"code": "step_execution_unconfirmed", "message":
                    "No finished/running command receipt was confirmed. Inspect native Sandbox state; do not resubmit blindly.",
                    "kind": "execution_unknown", "command_dispatched": None}
            return answer
        except BaseException:
            record["state"] = "interrupted"
            raise
        finally:
            self.active = False


def source_reader_function(evidence):
    def error(code, message, **details):
        return {"ok": False, "error": {"code": code, "message": message, **details}}

    def source_symbols(source):
        import ast

        tree = ast.parse(source)
        symbols = []

        def visit(node, prefix=""):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + node.name
                symbols.append((name, node))
                prefix = name + "."
            for child in ast.iter_child_nodes(node):
                visit(child, prefix)

        visit(tree)
        return symbols

    async def read_modelling_source(sandbox: str, script_path: str,
                                    offset: int = 0, limit: int = 4000,
                                    start_line: int | None = None, end_line: int | None = None,
                                    query: str | None = None, symbol: str | None = None) -> dict:
        """Read current native-confirmed code without executing it.

        Choose character offset, 1-based start_line/end_line, a source query,
        or an exact Python symbol (e.g. Class.method). Queries prefer a literal
        match, then allow horizontal whitespace differences. limit bounds text
        to 1..8000 characters. Returned text is raw source suitable for edits;
        positions and version are metadata. Continue a page with next_offset
        and omit the selector. Prefer locating the needed region to rereading
        the whole file. This reads saved bytes, not the first submitted source.
        """
        key = (sandbox, script_path)
        item, source = evidence.scripts.get(key), evidence.script_sources.get(key)
        if not item or source is None:
            available = sorted(path for (box, path), snap in evidence.script_sources.items()
                               if snap and box == sandbox)
            hint = ("This Run has no native-confirmed sources in that Sandbox yet."
                    if not available else
                    "Native-confirmed sources in this Sandbox: " + ", ".join(available) + ".")
            if script_path.startswith("_oaw_modelling_"):
                hint += (" The _oaw_modelling_* module is host staging machinery: import its documented API "
                         "(load_inputs/emit_measurements/write_extxyz); its source is not a modelling artifact.")
            return error("source_snapshot", "Use the path of an available native-confirmed source in this Run. " + hint,
                         available_paths=available)
        # Match the existing OAW archived tool-result reader's paging limit.
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 8000:
            return error("source_range", "Use nonnegative offset and limit 1..8000 characters.")
        if offset > len(source):
            return error("source_range", "Offset is beyond this snapshot; use total_chars or a line/query/symbol selector.",
                         total_chars=len(source))
        selectors = sum(x is not None for x in (start_line, query, symbol))
        if selectors and offset != 0 or end_line is not None and start_line is None:
            return error("source_selector", "Use offset paging alone, or combine line range, symbol and query. Continue with next_offset only.")
        from bisect import bisect_right
        starts = [0] + [i + 1 for i, ch in enumerate(source) if ch == "\n" and i + 1 < len(source)]
        selected_end, details = len(source), {}
        def locate_symbol(value):
            if not isinstance(value, str) or not value or len(value) > 256:
                return None, error("source_symbol", "Use an exact Python function or class name, optionally qualified as Class.method.")
            try:
                symbols = source_symbols(source)
            except (SyntaxError, ValueError, RecursionError) as exc:
                return None, error("source_symbol", "This snapshot cannot be parsed; locate the error with start_line or a literal query.",
                                   line=getattr(exc, "lineno", None), version=item.version)
            matches = [(name, node) for name, node in symbols if name == value or node.name == value]
            if len(matches) != 1:
                return None, error("source_symbol", "Choose one exact, unambiguous symbol from this snapshot, or omit symbol and search using query alone.",
                                   matches=[name for name, _ in matches[:20]], available_symbols=[name for name, _ in symbols[:20]],
                                   version=item.version)
            return matches[0], None

        if symbol is not None and (query is not None or start_line is not None):
            match, issue = locate_symbol(symbol)
            if issue:
                return issue
            name, node = match
            first = min([node.lineno] + [d.lineno for d in node.decorator_list])
            start_line = max(first, start_line) if type(start_line) is int else first
            end_line = min(node.end_lineno, end_line) if type(end_line) is int else node.end_lineno
            details["symbol"] = name
            symbol = None
        if start_line is not None:
            if (type(start_line) is not int or not 1 <= start_line <= len(starts)
                    or end_line is not None and (type(end_line) is not int or end_line < start_line)):
                return error("source_range", "Use 1-based inclusive lines within this snapshot.", total_lines=len(starts))
            offset = starts[start_line - 1]
            if end_line is not None and end_line < len(starts):
                selected_end = starts[end_line]
        if query is not None:
            query_start = offset
            if not isinstance(query, str) or not query.strip() or len(query) > 256:
                return error("source_query", "Use a nonempty literal query of at most 256 characters.")
            positions, cursor = [], query_start
            # Bounded locations, not an unbounded result or a second index.
            while len(positions) < 21:
                found = source.find(query, cursor, selected_end)
                if found < 0:
                    break
                positions.append(found)
                cursor = found + len(query)
            match_kind = "literal"
            if not positions and "\n" not in query and "\r" not in query:
                from itertools import islice

                tokens = re.findall(r"\w+|[^\w\s]", query)
                pattern = r"(?<!\w)" if tokens[0][0].isalnum() or tokens[0][0] == "_" else ""
                for index, token in enumerate(tokens):
                    if index:
                        between_words = bool(re.fullmatch(r"\w+", tokens[index - 1]) and re.fullmatch(r"\w+", token))
                        pattern += r"[ \t]+" if between_words else r"[ \t]*"
                    pattern += re.escape(token)
                if re.fullmatch(r"\w+", tokens[-1]):
                    pattern += r"(?!\w)"
                positions = [m.start() for m in islice(re.compile(pattern).finditer(source, query_start, selected_end), 21)]
                match_kind = "whitespace"
            if not positions:
                from itertools import islice

                hint = {"version": item.version}
                try:
                    hint["available_symbols"] = [{"symbol": name, "line": node.lineno}
                                                 for name, node in source_symbols(source)[:20]]
                except (SyntaxError, ValueError, RecursionError) as exc:
                    hint["syntax_error_line"] = getattr(exc, "lineno", None)
                identifier = re.search(r"[^\W\d]\w*", query)
                if identifier:
                    token = identifier.group()
                    hint["identifier_matches"] = [{"query": token, "line": bisect_right(starts, m.start())}
                        for m in islice(re.finditer(r"(?<!\w)" + re.escape(token) + r"(?!\w)", source), 6)]
                return error("source_query", "Query not found. Use a suggested line or symbol to read the exact saved text.", **hint)
            details.update({"matches": [{"offset": p, "line": bisect_right(starts, p)} for p in positions[:20]],
                       "more_matches": len(positions) > 20, "match_kind": match_kind})
            offset = max(query_start, starts[max(0, bisect_right(starts, positions[0]) - 3)])
        elif symbol is not None:
            match, issue = locate_symbol(symbol)
            if issue:
                return issue
            name, node = match
            first_line = min([node.lineno] + [d.lineno for d in node.decorator_list])
            offset = starts[first_line - 1]
            selected_end = starts[node.end_lineno] if node.end_lineno < len(starts) else len(source)
            details["symbol"] = name
        end = min(selected_end, offset + limit)
        return {"ok": True, "sandbox": sandbox, "path": script_path, "version": item.version,
                "source": "last native-confirmed saved snapshot, not a live disk read", "text": source[offset:end],
                "offset": offset, "total_chars": len(source), "next_offset": end if end < selected_end else None,
                "start_line": bisect_right(starts, offset), "end_line": bisect_right(starts, max(offset, end - 1)),
                "total_lines": len(starts), **details}
    return read_modelling_source


def typed_step_functions(evidence, definitions, invoke, stopped):
    async def dispatch(name, context, values, initial_plan=None):
        _, conflict = normalize_repair_arguments(name, values)
        if conflict:
            return conflict
        if initial_plan is not None:
            blocked = evidence.workflow.initial_builder_plan(initial_plan, values["script_path"], evidence)
            if blocked:
                return blocked
        elif evidence.workflow.required and evidence.workflow.plan is None:
            return evidence.workflow.error("initial_plan_required", "Include initial_plan with the first saved script.")
        fill_step_fields(evidence, values)
        rejected = argument_error(name, values)
        if rejected:
            evidence.steps.retain_target_rejection(evidence, name, values, rejected)
            return rejected
        original = deepcopy(values)
        mode = STEP_TOOL_MODES[name]
        values.pop("action_mode", None)
        if mode == "rerun" and values.get("execution_scope") == "search":
            mode = "search"
        result = await evidence.steps.run(evidence, definitions, invoke, stopped,
            call_id=context.function_call_id, source=values.pop("source", ""), action_mode=mode, **values)
        evidence.steps.retain_target_rejection(evidence, name, original, result)
        return result

    async def run_modelling_step(sandbox: str, script_path: str, source: str, tool_context,
                                question: str | None = None, expected_output: str | None = None, stop_condition: str | None = None,
                                timeout_seconds: int | None = None, previous_assessment: dict | None = None,
                                argv: list[str] | None = None, execution_scope: str = "sample", action_mode: str = "new",
                                input_artifacts: list[dict] | None = None, input_manifest_path: str | None = None,
                                initial_plan: dict | None = None) -> dict:
        """Create and execute one new Python script. If advertised, initial_plan commits the first custom workflow with this script."""
        return await dispatch("run_modelling_step", tool_context, dict(sandbox=sandbox, script_path=script_path,
            source=source, question=question, expected_output=expected_output, stop_condition=stop_condition,
            timeout_seconds=timeout_seconds, previous_assessment=previous_assessment, argv=argv,
            execution_scope=execution_scope, action_mode=action_mode,
            input_artifacts=input_artifacts, input_manifest_path=input_manifest_path), initial_plan)

    async def patch_modelling_step(sandbox: str, script_path: str, edits: list[dict[str, str]],
                                  tool_context, question: str | None = None, expected_output: str | None = None,
                                  stop_condition: str | None = None,
                                  timeout_seconds: int | None = None, previous_assessment: dict | None = None,
                                  argv: list[str] | None = None, execution_scope: str = "sample",
                                  input_artifacts: list[dict] | None = None, input_manifest_path: str | None = None) -> dict:
        """Apply REQUIRED old/new edits to the saved file, then execute ONE small repaired experiment."""
        return await dispatch("patch_modelling_step", tool_context, dict(sandbox=sandbox, script_path=script_path,
            edits=edits, question=question, expected_output=expected_output,
            stop_condition=stop_condition, timeout_seconds=timeout_seconds, previous_assessment=previous_assessment,
            argv=argv, execution_scope=execution_scope,
            input_artifacts=input_artifacts, input_manifest_path=input_manifest_path))

    async def rewrite_modelling_step(sandbox: str, script_path: str, source: str,
                                    tool_context, question: str | None = None, expected_output: str | None = None,
                                    stop_condition: str | None = None,
                                    timeout_seconds: int | None = None, previous_assessment: dict | None = None,
                                    argv: list[str] | None = None, execution_scope: str = "sample",
                                    input_artifacts: list[dict] | None = None, input_manifest_path: str | None = None,
                                    rewrite_reason: str | None = None) -> dict:
        """Replace saved source and execute; prefer patch for repairs. A new path with full source is created without overwrite and the normalization is recorded."""
        return await dispatch("rewrite_modelling_step", tool_context, dict(sandbox=sandbox, script_path=script_path,
            source=source, question=question, expected_output=expected_output,
            stop_condition=stop_condition, timeout_seconds=timeout_seconds, previous_assessment=previous_assessment,
            argv=argv, execution_scope=execution_scope,
            input_artifacts=input_artifacts, input_manifest_path=input_manifest_path, rewrite_reason=rewrite_reason))

    async def rerun_modelling_step(sandbox: str, script_path: str, tool_context,
                                  question: str | None = None, expected_output: str | None = None, stop_condition: str | None = None,
                                  timeout_seconds: int | None = None, previous_assessment: dict | None = None,
                                  argv: list[str] | None = None, execution_scope: str = "sample",
                                  input_artifacts: list[dict] | None = None, input_manifest_path: str | None = None,
                                  repeat_purpose: str | None = None) -> dict:
        """Execute saved bytes with explicit inputs; record the actual finite search/sample scope. Never use for repairs."""
        return await dispatch("rerun_modelling_step", tool_context, dict(sandbox=sandbox, script_path=script_path,
            question=question, expected_output=expected_output,
            stop_condition=stop_condition, timeout_seconds=timeout_seconds, previous_assessment=previous_assessment,
            argv=argv, execution_scope=execution_scope,
            input_artifacts=input_artifacts, input_manifest_path=input_manifest_path, repeat_purpose=repeat_purpose))

    async def resume_modelling_step(subtask_id: str, script_path: str, tool_context,
                                   reason: str | None = None, corrections: dict | None = None) -> dict:
        """Continue a retained input check or correct execution fields without resending code.

        Use subtask_id, script_path and only needed corrections; reason is optional. The
        retained action supplies sandbox. For an input check, use the unchanged
        IDs and omit corrections. Put an assessment correction inside
        corrections.previous_assessment, not at the top level.
        """
        return await evidence.steps.resume(evidence, definitions, invoke, stopped,
            call_id=tool_context.function_call_id, subtask_id=subtask_id,
            script_path=script_path, reason=reason, corrections=corrections)

    return (run_modelling_step, patch_modelling_step, rewrite_modelling_step, rerun_modelling_step, resume_modelling_step)

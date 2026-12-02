"""One dependent delivery pipeline composed from authorized OAW operations.

The model supplies the artifacts and acceptance parameters; the host sequences
validate -> convert -> import -> read-back, checking each native receipt before
the next step, without a model request between dependent operations. No host
process executes code and no new store is introduced: native Sandbox and graph
capabilities remain the only executors and the only evidence. A failure stops
the pipeline at its exact step; later steps are never dispatched, and nothing
is replayed automatically.
"""
from __future__ import annotations

import asyncio
import ast
import math
import posixpath
from collections.abc import Mapping
from functools import lru_cache
from importlib.resources import files
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from open_agent_world.plugin_api.tool_execution import (
    execute_tool, tool_payload as _payload, collect_operation_result, OperationReceiptMismatch,
)


def _report_json(result: Mapping[str, Any]) -> dict[str, Any]:
    try:
        import json
        report = json.loads(result.get("stdout", "") or "")
    except (ValueError, TypeError):
        return {}
    return report if isinstance(report, dict) else {}


class DeliveryArguments(ValueError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__("Correct the listed delivery parameter fields; no operation ran.")


@lru_cache(maxsize=2)
def _cli_parameters(command):
    """Read signatures of trusted bundled functions without loading ASE or code.

    The existing Skill CLI derives its options from these same signatures.
    No model source, external Skill content or function body is executed here.
    """
    scripts = files(__package__).joinpath("skills/structure-inspect/scripts")
    source = scripts.joinpath("structure_inspect.py").read_text(encoding="utf-8")
    # Share the validator's Literal aliases without importing scientific code.
    aliases = {node.targets[0].id: node.value for node in ast.parse(
        scripts.joinpath("structure_validation.py").read_text(encoding="utf-8")).body
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Subscript) and ast.unparse(node.value.value) == "Literal"}
    function = next(node for node in ast.parse(source).body
                    if isinstance(node, ast.FunctionDef) and node.name == command)
    count = len(function.args.args) - len(function.args.defaults)
    parameters = {}
    for i, arg in enumerate(function.args.args):
        annotation = ast.unparse(arg.annotation)
        literal = aliases.get(annotation, arg.annotation)
        choices = (ast.literal_eval(literal.slice) if isinstance(literal, ast.Subscript)
                   and ast.unparse(literal.value) == "Literal" else None)
        if choices is not None and not isinstance(choices, tuple):
            choices = (choices,)
        parameters[arg.arg] = {"type": type(choices[0]).__name__ if choices else annotation.split(" | ")[0],
            "nullable": "None" in annotation, "required": i < count,
            **({"enum": list(choices)} if choices else {}),
            **({"default": ast.literal_eval(function.args.defaults[i - count])} if i >= count else {})}
    return parameters


def validation_schema():
    kinds = {"int": "integer", "float": "number", "str": "string", "bool": "boolean"}
    descriptions = {
        "expected_pbc": "Expected periodicity along cell vectors a,b,c. Use three flags T, F or * (unspecified), e.g. TTT or TT*. Omit if unrestricted.",
        "expected_symbol": "Require EVERY atom to be this element; omit for alloys, adsorbates and other mixed compositions.",
        "min_vacuum": "Minimum margin to BOTH cell faces on each nonperiodic axis, in angstrom; not total vacuum thickness. State the measurement convention when the user requests total vacuum.",
    }
    return {"type": "object", "additionalProperties": False,
            "properties": {key: {"type": kinds[meta["type"]], **({"pattern": "^[TF*]{3}$"} if key == "expected_pbc" else {}), **({"enum": list(meta["enum"])} if "enum" in meta else {}),
                                 **({"description": descriptions[key]} if key in descriptions else {})}
                           for key, meta in _cli_parameters("validate_structure").items()
                           if key not in {"folder", "file_name"}},
            "description": "Optional acceptance parameters. Omit or repeat identical parameters to reuse the current build validation receipt. Changed parameters require validation. Use snake_case names; folder and file_name are supplied by the host from structure_path."}


def _skill_argv(command, values):
    parameters = _cli_parameters(command)
    issues = []
    argv = [command]
    for key in values:
        if key not in parameters:
            issues.append({"field": key, "message": "Unknown parameter. Use a declared snake_case name, without -- prefixes."})
    for key, meta in parameters.items():
        value = values.get(key)
        if value is None and (meta["nullable"] or not meta["required"]):
            continue
        kind = meta["type"]
        if kind == "bool" and isinstance(value, str) and value.lower() in {"true", "false"}:
            value = value.lower() == "true"  # Compatibility with prior JSON-to-CLI callers.
        try:
            finite = type(value) in {int, float} and math.isfinite(value)
        except OverflowError:
            finite = False
        valid = (type(value) is bool if kind == "bool" else type(value) is int if kind == "int" else
                 finite if kind == "float" else
                 isinstance(value, str) and bool(value.strip()))
        if not valid:
            issues.append({"field": key, "message": f"Supply a finite {kind} value of the declared type."})
            continue
        if "enum" in meta and value not in meta["enum"]:
            issues.append({"field": key, "message": "Choose one of the declared values.", "allowed_values": list(meta["enum"])})
            continue
        argv.extend(("--" + key.replace("_", "-"), str(value).lower() if kind == "bool" else str(value)))
    if issues:
        raise DeliveryArguments(issues)
    return argv


def _validate_argv(structure_path: str, validate: Mapping[str, Any] | None) -> list[str]:
    if validate is not None and not isinstance(validate, Mapping):
        raise DeliveryArguments([{"field": "validate", "message": "Use an object of acceptance parameters or omit it."}])
    values = dict(validate or {})
    issues = []
    if "folder" in values and (not isinstance(values["folder"], str) or values["folder"] not in {"", "."}):
        issues.append({"field": "folder", "message": "Use structure_path for the complete workspace-relative path; folder is supplied as ."})
    if "file_name" in values and (not isinstance(values["file_name"], str)
            or posixpath.normpath(values["file_name"]) != structure_path):
        issues.append({"field": "file_name", "message": "The input file must match structure_path."})
    mask = values.get("expected_pbc")
    if mask is not None and (not isinstance(mask, str) or len(mask) != 3 or any(c not in "TF*" for c in mask)):
        issues.append({"field": "expected_pbc", "message": "Use exactly three cell-axis flags, each T, F or *.",
                       "expected_pattern": "^[TF*]{3}$"})
    if issues:
        raise DeliveryArguments(issues)
    return _skill_argv("validate_structure", {**values, "folder": ".", "file_name": structure_path})


def validation_identity(args, environment_revision):
    """Normalize the existing validator invocation, without executing Skill code."""
    argv = args.get("argv")
    if args.get("script") != "scripts/structure_inspect.py" or not isinstance(argv, list) or not argv or argv[0] != "validate_structure":
        return None
    parameters = _cli_parameters("validate_structure")
    if len(argv) % 2 != 1 or any(not isinstance(a, str) for a in argv):
        return None
    pairs = list(zip(argv[1::2], argv[2::2]))
    if len({key for key, _ in pairs}) != len(pairs):
        return None
    values = {key: meta.get("default") for key, meta in parameters.items()}
    for key, value in pairs:
        key = key.removeprefix("--").replace("-", "_")
        if key not in parameters:
            return None
        kind = parameters[key]["type"]
        try:
            if kind == "bool":
                if value.lower() not in {"true", "false"}:
                    return None
                value = value.lower() == "true"
            elif kind == "int":
                value = int(value)
            elif kind == "float":
                value = float(value)
                if not math.isfinite(value):
                    return None
        except (ValueError, OverflowError):
            return None
        values[key] = value
    values.pop("folder", None)
    values.pop("file_name", None)
    # This extra file has mutable contents outside this candidate's receipt.
    # Keep running validation until its own dependency identity is available.
    if values.get("region_checks_file") is not None:
        return None
    return {"skill": args.get("skill"), "script": args["script"], "parameters": values,
            "environment_revision": environment_revision}


def reusable_validation(evidence, prior, sandbox, skill, argv, validate):
    if not prior or prior.get("phase") != "validated":
        return False
    artifact = evidence.artifact_handoffs.get((sandbox, prior["path"]))
    if artifact and prior.get("execution_sequence", -1) < artifact.get("execution_sequence", 0):
        return False
    known = prior.get("validation")
    if known is None:
        return validate is None and "validation" not in prior  # Legacy receipts lack invocation metadata.
    requested = validation_identity({"skill": skill, "script": "scripts/structure_inspect.py", "argv": argv},
                                    evidence.environment_revisions.get(sandbox, 0))
    if requested is None or known.get("skill") != skill or known.get("environment_revision") != requested["environment_revision"]:
        return False
    return validate is None or known == requested


def is_independent_validation(args, evidence):
    """Recognize only the read-only inspector for an exact host-owned artifact."""
    argv = args.get("argv")
    if (args.get("script") != "scripts/structure_inspect.py" or not isinstance(argv, list)
            or not isinstance(args.get("sandbox"), str) or not argv or argv[0] != "validate_structure"
            or len(argv) % 2 != 1 or any(not isinstance(v, str) for v in argv)):
        return False
    pairs = list(zip(argv[1::2], argv[2::2]))
    if len({k for k, _ in pairs}) != len(pairs):
        return False
    values = dict(pairs)
    path = values.get("--file-name")
    receipt = evidence.artifact_handoffs.get((args.get("sandbox"), path))
    return bool(receipt and values.get("--folder") == ".")


def validation_step_function(evidence, definitions, invoke, stopped):
    async def validate_modelling_artifact(sandbox: str, skill: str, structure_path: str,
                                         checks: dict | None = None) -> dict:
        """Independently validate a saved HOST artifact. Call alone: starts Sandbox work and records a validation receipt. Preserves the artifact; never imports or advances a stage."""
        if stopped.is_set():
            raise asyncio.CancelledError()
        def error(code, message, **details):
            return {"ok": False, "error": {"code": code, "message": message,
                "kind": "step_contract", "command_dispatched": False, **details}}
        if (not evidence.workflow.active or evidence.workflow.current not in {"probe", "build", "deliver", "complete"} or evidence.workflow.builder_closed
                or evidence.workflow.review_request is not None or evidence.workflow.blocked):
            return error("validation_phase", "Independent validation is available in probe/build/deliver/complete before specialist closeout, after resolving plan review or workflow blockers.")
        receipt = evidence.artifact_handoffs.get((sandbox, structure_path))
        if not receipt:
            return error("validation_artifact", "Use a produced path from HOST artifact_handoffs.")
        if checks is not None and (not isinstance(checks, Mapping) or
                                  set(checks) & {"folder", "file_name"}):
            return error("validation_arguments", "checks holds acceptance parameters only; the host supplies the file path.")
        try:
            argv = _validate_argv(structure_path, checks)
        except DeliveryArguments as exc:
            return error("validation_arguments", str(exc), issues=exc.issues)
        operations = {evidence.semantic_tool(d.name): d for d in definitions}
        if "run_skill_script" not in operations:
            return error("validation_capability", "The native Skill executor must be authorized.")
        if evidence.steps.active or evidence.executions or evidence.pending or evidence.inline_pending or evidence.skill_operations:
            return error("validation_pending", "Collect pending native operations before another validation.")
        hooks = evidence.tool_callbacks("structure_builder")
        import uuid
        call_id = "validation:" + uuid.uuid4().hex
        async def operation(name, args):
            if stopped.is_set():
                raise asyncio.CancelledError()
            definition = operations.get(name)
            if definition is None:
                return error("validation_wait", "Collect the pending Skill using its authorized native waiter.")
            context = SimpleNamespace(function_call_id=call_id + ":" + name)
            tool = SimpleNamespace(name=definition.name)
            denied = await hooks["before_tool_callback"](tool, args, context)
            if denied is not None:
                return denied
            response = (await execute_tool(lambda: invoke(definition.capability_id, args))).response
            await hooks["after_tool_callback"](tool, args, context, response)
            return response
        result = await operation("run_skill_script", {"sandbox": sandbox, "skill": skill,
            "script": "scripts/structure_inspect.py", "argv": argv})
        try:
            result = await collect_operation_result(result, lambda op, seconds: operation(
                "wait_sandbox_operation", {"sandbox": sandbox, "operation_id": op, "wait_seconds": seconds}), stopped,
                on_progress=lambda payload: evidence.sandbox_wait_progress(payload, sandbox=sandbox,
                    workflow_event="validation_command_wait"))
        except OperationReceiptMismatch as exc:
            return error("validation_wait", str(exc))
        payload = _payload(result)
        report = _report_json(payload)
        if payload.get("exit_code") == 2:
            return {"ok": False, "error": {"code": "validation_cli_error", "kind": "step_contract",
                "command_dispatched": True, "message": "The Skill CLI rejected arguments before validation. Check the equipped/linked Skill and its declared parameters. Keep the structure unchanged."},
                "validation": result}
        if report.get("error") and "violations" not in report:
            return {"ok": False, "error": {"code": "validation_unavailable", "kind": "native_dependency",
                "command_dispatched": True, "message": "The validator did not produce a scientific verdict. Inspect its parameter, input or dependency error and correct that cause or report the blocker. Do not redesign the scientific method from this error alone."},
                "validation": result, "report": report}
        bound = report.get("file") == structure_path
        if bound and receipt.get("content_digest") and report.get("content_digest") != receipt["content_digest"]:
            return {"ok": False, "error": {"code": "candidate_version_mismatch", "kind": "step_contract",
                "command_dispatched": True, "message": "The current file differs from the selected saved version. "
                "Use the retained candidate version or explicitly assess the changed file."}, "validation": result}
        passed = bool(bound and payload.get("exit_code") == 0 and report.get("passed") is True)
        selection = (evidence.workflow.delivery_selection(evidence, sandbox, structure_path)
                     if passed and evidence.workflow.current == "deliver" else None)
        next_action = (selection["next_action"] if selection is not None else
            evidence.actions.next_action(evidence, structure_path=structure_path)[0] if passed else
            "Inspect the independent violations. In deliver, choose an eligible candidate or reopen_modelling_build(reason=...) for code repairs; in build, repair the saved source. Original requirements remain unchanged.")
        return {"ok": passed, "validation": result, "report": report, "artifact_bound": bound,
                "next_action": next_action, **({"selection": selection} if selection is not None else {}),
                **({"checkpoint_action": {"tool": "advance_modelling_stage", "arguments": completion}}
                   if passed and evidence.workflow.current in {"probe", "build"}
                   and (completion := evidence.workflow.checkpoint_arguments(evidence, structure_path)) else {})}
    return validate_modelling_artifact


async def run_delivery_step(evidence: Any, definitions: Any, invoke: Any, stopped: Any, *, call_id: str,
                            sandbox: str, skill: str, structure_path: str, target: str,
                            output_name: str = "", validate: Mapping[str, Any] | None = None, readback_script: str = "", repeat_purpose: str | None = None) -> dict:
    def error(code: str, message: str, **details: Any):
        preflight = code in {"delivery_arguments", "delivery_candidate", "delivery_phase", "delivery_kind",
                             "delivery_capabilities", "plan_review_required", "delivery_import_mismatch", "delivery_already_confirmed"}
        return {"ok": False, "error": {"code": code, "message": message,
            **({"kind": "workflow_state", "command_dispatched": False} if preflight else {}), **details}}

    if stopped.is_set():
        raise asyncio.CancelledError()
    from .workflow import script_target
    prior_check = evidence.delivery_receipts.get(target, {}).get("readback_check") or {}
    if (not readback_script and prior_check.get("revision") == evidence.imports.get(target)
            and evidence.confirmed.get(target) == prior_check.get("revision")):
        readback_script = prior_check.get("script", "")
    if readback_script and not script_target(readback_script):
        return error("delivery_arguments", "readback_script must name a saved relative Python script.")
    if isinstance(repeat_purpose, str) and not repeat_purpose.strip():
        repeat_purpose = None
    if repeat_purpose is not None and not isinstance(repeat_purpose, str):
        return error("delivery_arguments", "repeat_purpose must explain an intentional repeated measurement.")
    structure_path = posixpath.normpath(structure_path)
    if target in evidence.delivery_uncertainty:
        return error("delivery_import_unknown", "A previous import has no confirmed outcome; inspect native receipts and the live document before another import.",
                     pending=evidence.delivery_uncertainty[target])
    if target in evidence.imports and evidence.confirmed.get(target) != evidence.imports[target]:
        return error("delivery_read_back_required", "An import already succeeded; inspect its revision instead of replaying the delivery pipeline.", revision=evidence.imports[target])
    workflow = evidence.workflow
    issue = evidence.delivery_issue or {}
    if issue.get("terminal"):
        return {"ok": False, "error": dict(issue)}
    if evidence.skill_operations:
        return error("delivery_pending", "Collect the running Skill operation before retrying delivery.",
                     operation_ids=list(evidence.skill_operations))
    if not workflow.active or workflow.current != "deliver":
        return error("delivery_phase", "Use this pipeline in the deliver stage; probe/build experiments use run_modelling_step.")
    if workflow.delivery != "document":
        return error("delivery_kind", f"Committed delivery is '{workflow.delivery}'. Finish that mode with advance_modelling_stage(stage='deliver'). "
                     "If the original request needs document import, first correct it with "
                     "advance_modelling_stage(stage='refine', delivery='document', reason=...). The saved candidate and build checks are retained.")
    if workflow.review_request is not None:
        return error("plan_review_required", "Complete the Planner review before delivery.")
    build = next((c for c in reversed(workflow.checkpoints) if c.get("stage") == "build"), {})
    selected = build.get("selected_candidate")
    expected = selected or {"sandbox": build.get("sandbox"), "path": build.get("structure_path")}
    if (expected.get("sandbox"), expected.get("path")) != (sandbox, structure_path):
        selection = workflow.delivery_selection(evidence, sandbox, structure_path)
        return error("delivery_candidate", f"Requested {structure_path!r} in {sandbox!r}, but build selected {expected.get('path')!r} in {expected.get('sandbox')!r}. " + selection["next_action"],
                     recovery={"next_action": selection["next_action"]}, alternative_selection=selection,
                     sandbox=expected.get("sandbox"), structure_path=expected.get("path"), actual_sandbox=sandbox, actual_file=structure_path,
                     retry_tool="run_delivery_step", correction={"sandbox": expected.get("sandbox"), "structure_path": expected.get("path"), "target": target})
    try:
        validation_argv = _validate_argv(structure_path, validate)
        # The CLI also supports inline JSON. This pipeline needs a file in the
        # current writable workspace, even when its source sits in a shared directory.
        document_name = output_name or f"atomsculptor-document-{uuid4().hex}.json"
        convert_argv = _skill_argv("to_atomsculptor_document", {"folder": ".", "file_name": structure_path,
                                                               "output_name": document_name})
    except DeliveryArguments as exc:
        evidence.delivery_issue = {"code": "delivery_arguments", "issues": exc.issues,
                                   "retry_tool": "run_delivery_step", "terminal": False}
        return error("delivery_arguments", str(exc), kind="step_contract", command_dispatched=False, issues=exc.issues,
                     allowed_parameters=list(_cli_parameters("validate_structure")))
    resume = (issue.get("code") == "delivery_resume_import"
              and issue.get("request") == (sandbox, structure_path, target, skill, output_name))
    evidence.delivery_issue = None
    operations = {evidence.semantic_tool(d.name): d for d in definitions}
    hooks = evidence.tool_callbacks("structure_builder")
    steps: list[dict[str, Any]] = []

    async def operation(name: str, args: Mapping[str, Any]) -> dict[str, Any]:
        if stopped.is_set():
            raise asyncio.CancelledError()
        definition = operations.get(name)
        if definition is None:
            return error("delivery_wait_unavailable", "The operation is still pending and no native waiter is authorized; inspect it before resuming.")
        tool = SimpleNamespace(name=definition.name)
        context = SimpleNamespace(function_call_id=f"{call_id}:{name}:{len(steps)}")
        rejected = await hooks["before_tool_callback"](tool, dict(args), context)
        if rejected is not None:
            return rejected
        result = (await execute_tool(lambda: invoke(definition.capability_id, dict(args)))).response
        await hooks["after_tool_callback"](tool, dict(args), context, result)
        return result

    if readback_script:
        # Check the supplied consumer before any document mutation. A missing
        # host source record is not proof that the native file is absent.
        if (sandbox, readback_script) not in evidence.script_sources:
            if "read_sandbox_file" not in operations:
                return error("delivery_arguments", "Confirm the saved readback_script with an authorized file read before delivery; no import ran.")
            checked = await operation("read_sandbox_file", {"sandbox": sandbox, "path": readback_script, "limit": 1})
            payload = _payload(checked)
            if payload.get("error") or not any(k in payload for k in ("text", "content", "data_base64")):
                return error("delivery_arguments", f"Save readback_script {readback_script!r} before retrying delivery; no import ran.", receipt=checked)
        async def save_helper(path, content):
            # Only overwrite a module already confirmed as host-owned. The
            # native write remains responsible for workspace permissions.
            owned = any(path in record.get("host_input_files", {}) for record in evidence.steps.records
                        if record.get("sandbox") == sandbox)
            owned = owned or (sandbox, path) in evidence.__dict__.get("_delivery_helper_files", set())
            if "write_sandbox_text_file" not in operations:
                return error("delivery_arguments", "The checker helper requires authorized file writing before delivery; no import ran.")
            if owned:
                return None
            saved = await operation("write_sandbox_text_file", {"sandbox": sandbox, "path": path,
                                    "content": content, "overwrite": owned})
            if _payload(saved).get("written") != len(content.encode()):
                return error("delivery_arguments", "Checker helper preparation was not confirmed; no import ran.", receipt=saved)
            evidence.__dict__.setdefault("_delivery_helper_files", set()).add((sandbox, path))
        rejected = await evidence.steps.prepare_helper(readback_script, save_helper)
        if rejected:
            return rejected

    readback_execution = None

    async def verify_readback(import_revision):
        nonlocal readback_execution
        check = None
        def retain_check():
                prior = evidence.delivery_receipts.get(target, {})
                previous = prior.get("readback_check")
                history = list(prior.get("readback_check_history", []))
                if previous:
                    history.append({key: previous.get(key) for key in ("revision", "script", "script_version", "source_reference", "command_id", "status", "checks")})
                    old, current = previous.get("checks") or {}, check.get("checks") or {}
                    check["check_changes"] = {"added": sorted(current.keys() - old.keys()), "removed": sorted(old.keys() - current.keys()),
                        "verdict_changed": sorted(key for key in old.keys() & current.keys() if old[key] != current[key]),
                        "scope": "Names and verdicts only; source changes may also change semantics."}
                evidence.delivery_receipts[target] = {**(prior if prior.get("revision") == import_revision else {}),
                    "target": target, "revision": import_revision, "readback_check": check, "readback_check_history": history}
        if readback_script:
            script = evidence.scripts.get((sandbox, readback_script))
            identity = {"sandbox": sandbox, "revision": import_revision,
                        "script": readback_script, "script_version": script.version if script else None,
                        "environment_revision": evidence.environment_revisions.get(sandbox, 0),
                        "saved_inputs": sorted((path, row.get("version_id"), row.get("execution_sequence"))
                            for (box, path), row in evidence.artifact_handoffs.items()
                            if box == sandbox and not posixpath.basename(path).startswith("atomsculptor-"))}
            prior = evidence.delivery_receipts.get(target, {}).get("readback_check", {})
            if (not repeat_purpose and script is not None and prior.get("execution_identity") == identity
                    and prior.get("status") == "reported_fail"):
                # Reusing a failure does not authorize us to assume the live
                # document or graph grants are unchanged since its last receipt.
                observed = await operation("inspect_atom_structure", {"target": target})
                current = _payload(observed)
                if current.get("revision") != import_revision:
                    readback_execution = observed
                    return {**prior, "status": "unavailable", "phase": "revision",
                            "observed_revision": current.get("revision"),
                            "diagnostic": "The live document revision could not be reconfirmed; the cached checker result is historical only."}
                return {**prior, "reused": True}

            check = {"revision": import_revision, "script": readback_script, "script_version": script.version if script else None,
                     "source_reference": evidence._source_reference_cache.get((sandbox, readback_script)), "status": "unavailable",
                     "execution_identity": identity, **({"repeat_purpose": repeat_purpose} if repeat_purpose else {})}
            if {"stage_atom_structure_file", "execute_command"} <= operations.keys():
                staged = _payload(await operation("stage_atom_structure_file", {
                    "target": target, "sandbox": sandbox, "expected_revision": import_revision}))
                path = staged.get("file_name")
                if path and staged.get("revision") == import_revision:
                    checker_argv = ["python3", readback_script, path]
                    if "run_skill_script" in operations:
                        canonical = path.removesuffix(".json") + ".extxyz"
                        converted = await operation("run_skill_script", {"sandbox": sandbox, "skill": skill,
                            "script": "scripts/structure_inspect.py", "argv": _skill_argv(
                                "from_atomsculptor_document", {"document": path, "output_name": canonical})})
                        converted = await collect_operation_result(converted, lambda op, seconds: operation(
                            "wait_sandbox_operation", {"sandbox": sandbox, "operation_id": op,
                                                       "wait_seconds": seconds}), stopped)
                        converted = _payload(converted) or converted
                        conversion_report = _report_json(converted)
                        if converted.get("exit_code") != 0 or converted.get("error") or (
                                isinstance(conversion_report, dict) and conversion_report.get("error")):
                            readback_execution = converted
                            check.update(file=path, phase="conversion", diagnostic="Canonical read-back conversion failed; checker was not executed. Report this dependency failure; changing the checker or candidate cannot repair the converter.",
                                         stdout_tail=str(converted.get("stdout") or "")[-4000:],
                                         stderr_tail=str(converted.get("stderr") or "")[-4000:])
                            steps.append({"step": "readback_conversion", "status": "failed"})
                            retain_check()
                            return check
                        check["conversion_fields"] = {key: converted.get(key) for key in ("atom_arrays", "calculator_restored", "constraints_restored")}
                        check["structure_file"] = canonical
                        checker_argv.append(canonical)
                    result = await operation("execute_command", {"sandbox": sandbox,
                        "argv": checker_argv})
                    result = await collect_operation_result(result, lambda op, seconds: operation(
                        "wait_sandbox_operation", {"sandbox": sandbox, "operation_id": op, "wait_seconds": seconds}), stopped)
                    result = _payload(result) or result
                    readback_execution = result
                    findings = _report_json(result)
                    check.update(phase="checker", file=path, command_id=result.get("command_id"), exit_code=result.get("exit_code"),
                                 stdout_tail=str(result.get("stdout") or "")[-4000:],
                                 stderr_tail=str(result.get("stderr") or "")[-4000:])
                    check["diagnostic"] = "Checker must print one JSON object with a nonempty checks mapping of booleans; optional observations belong in values."
                    if isinstance(findings, dict) and isinstance(findings.get("checks"), dict):
                        check["invalid_check_fields"] = [key for key, value in findings["checks"].items()
                                                         if not isinstance(value, bool)]
                    if isinstance(findings, dict) and isinstance(findings.get("checks"), dict):
                        checks = findings["checks"]
                        if checks and all(isinstance(v, bool) for v in checks.values()):
                            check.pop("diagnostic", None)
                            check.update(checks=checks, status="reported_pass" if result.get("exit_code") == 0
                                         and all(checks.values()) else "reported_fail", values=findings.get("values", {}))
            retain_check()
            steps.append({"step": "readback_check", "status": check["status"]})
        return check

    def failure_diagnostics(check):
        # Put parsed failures before runner metadata; complete evidence remains archived.
        values = check.get("values", {})
        return {"failed_checks": [k for k,v in check.get("checks", {}).items() if v is False],
                "passed_check_count": sum(v is True for v in check.get("checks", {}).values()),
                "exit_code": check.get("exit_code"), "revision": check.get("revision"),
                "command_id": check.get("command_id"), "stderr_tail": check.get("stderr_tail", "")[-1200:],
                "values": values,
                "read_pointers": {"values": "/readback_check/values", "stdout": "/execution/stdout" if readback_execution else "/readback_check/stdout_tail", "stderr": "/execution/stderr" if readback_execution else "/readback_check/stderr_tail"}}

    def pending_check(check):
        if check and check["status"] != "reported_pass":
            if check.get("phase") == "revision":
                native_error = (readback_execution or {}).get("error")
                return {"ok": False, "target": target, "revision": check["revision"],
                        "readback_check": check, "read_back": readback_execution,
                        "error": native_error if isinstance(native_error, Mapping) else {
                            "code": "delivery_read_back_required", "kind": "workflow_state", "command_dispatched": False,
                            "message": "The live document no longer matches the retained imported revision. Inspect/reconcile that change or report blocked; the historical failed checker was not rerun.",
                            "expected_revision": check["revision"], "observed_revision": check.get("observed_revision")}}
            conversion_failed = check.get("phase") == "conversion"
            native_error = (readback_execution or {}).get("error")
            if not conversion_failed and isinstance(native_error, Mapping):
                return {"ok": False, "error": dict(native_error), "target": target,
                        "revision": check["revision"], "readback_check": check,
                        "execution": readback_execution,
                        "scientific_acceptance": {"status": "partial", "summary": "Read-back checker did not complete."}}
            return {"ok": False, "error": {
                    "code": "unchanged_delivery_check" if check.get("reused") else "delivery_readback_conversion_failed" if conversion_failed else "delivery_check_required",
                    **({"kind": "workflow_blocked"} if conversion_failed else {}),
                    "command_dispatched": readback_execution is not None,
                    "message": ("Import/read-back confirmed, but the native document converter failed before the checker ran. "
                                "Report the dependency blocker with this receipt; preserve the revision and candidate. "
                                "Do not repair the checker or remodel to work around the converter."
                                if conversion_failed else
                                "The same document revision/checker/environment already failed; no new command ran. Repair the checker only if it is wrong, or use reopen_modelling_build(reason=...) for a real structure defect. Explicit repeated measurements may supply repeat_purpose."
                                if check.get("reused") else
                                "Import/read-back confirmed. A checker defect can be repaired and retried; a real structure defect can be repaired through reopen_modelling_build(reason=...). The original requirements remain unchanged."),
                    "recovery": {"next_action": "Repair the saved checker if its implementation is wrong; otherwise reopen_modelling_build(reason=<observed structure defect>), then execute the structural repair and revalidate/reimport."}},
                    "diagnostics": failure_diagnostics(check),
                    "target": target, "revision": check["revision"], "readback_check": check,
                    "execution": readback_execution,
                    **({"no_new_evidence": True, "new_execution": False} if check.get("reused") else {}),
                    "scientific_acceptance": {"status": "partial", "summary": "Requested read-back check has not passed."}}
        return None

    def complete_delivery(revision, check, *, reused=False):
        advance = workflow.advance(evidence, "deliver", target=target)
        if not advance.get("ok"):
            return advance
        prior = evidence.delivery_receipts.get(target, {})
        prior = prior if prior.get("revision") == revision else {}
        acceptance = advance["checkpoint"].get("scientific_acceptance")
        receipt = {"ok": True, **{key: prior.get(key) for key in (
            "document_file", "import", "validation")},
            "target": target, "revision": revision, "file": structure_path,
            "read_back": prior.get("read_back") or {"revision": revision, "summary": None,
                "source": "retained_host_confirmation"},
            "confirmation": prior.get("confirmation") or {"revision_match": True,
                "atom_count_match": None, "scope": "Retained native revision confirmation; other facts unavailable."},
            "steps": steps, "next_stage": workflow.current,
            "next_action": "Report the saved artifacts, confirmed revision and measured limitations with finish_task.",
            **({"scientific_acceptance": acceptance} if acceptance else {}),
            **({"readback_check": check, "readback_check_history": prior.get("readback_check_history", [])} if check else {}),
            **({"receipt_reused": True} if reused else {})}
        evidence.delivery_receipts[target] = {**prior, **{key: receipt[key] for key in (
            "target", "revision", "file", "document_file", "import", "read_back", "confirmation", "validation")},
            **({"scientific_acceptance": acceptance} if acceptance else {}),
            **({"readback_check": check} if check else {})}
        evidence.notice("structure_builder", "Delivery pipeline completed with native receipts",
                        workflow_event="delivery_pipeline", target=target, revision=revision)
        return receipt

    if target in evidence.imports and evidence.confirmed.get(target) == evidence.imports[target]:
        # A manual delivery already succeeded. Advancing its native checkpoint
        # is the remaining action; never import again to repair a stage field.
        build = next((c for c in reversed(workflow.checkpoints) if c.get("stage") == "build"), {})
        actual = evidence.delivery_receipts.get(target, {}).get("file")
        if actual and actual != structure_path:
            return error("delivery_import_mismatch", "The retained import contains another file. Inspect the current target and explicitly correct it through the authorized import/revision flow; do not certify it by retrying a checker.",
                         expected_file=structure_path, imported_file=actual, target=target, revision=evidence.imports[target])
        if (expected.get("sandbox"), expected.get("path")) != (sandbox, structure_path):
            return error("delivery_already_confirmed", "A Structure import and read-back already succeeded. Close its checkpoint with advance_modelling_stage(stage='deliver', target); do not replay a different candidate.", target=target, revision=evidence.imports[target])
        check = await verify_readback(evidence.imports[target])
        if issue := pending_check(check):
            return issue
        return complete_delivery(evidence.imports[target], check, reused=True)
    required = {"run_skill_script", "import_atom_structure_file", "inspect_atom_structure"}
    if not required <= operations.keys():
        return error("delivery_capabilities", "Connect the Skill run, Structure import and inspection capabilities.")
    for name in ("run_delivery_step", "run_skill_script", "import_atom_structure_file", "inspect_atom_structure"):
        denied = workflow.before_tool("structure_builder", name, {"target": target, "sandbox": sandbox}, evidence)
        if denied is not None:
            return denied
    async def run_skill(argv: list[str]) -> dict[str, Any]:
        if evidence.skill_operations:
            return error("delivery_pending", "Collect the previous Skill operation before starting another; nothing was replayed.",
                         operation_ids=list(evidence.skill_operations))
        result = await operation("run_skill_script", {"sandbox": sandbox, "skill": skill,
                                                      "script": "scripts/structure_inspect.py", "argv": argv})
        try:
            result = await collect_operation_result(result, lambda op, seconds: operation(
                "wait_sandbox_operation", {"sandbox": sandbox, "operation_id": op, "wait_seconds": seconds}),
                stopped, on_progress=lambda payload: evidence.sandbox_wait_progress(payload,
                    sandbox=sandbox, workflow_event="delivery_command_wait"))
        except OperationReceiptMismatch as exc:
            return error("delivery_pending", str(exc), operation_id=_payload(exc.pending).get("operation_id"))
        if evidence.skill_operations:
            return error("delivery_pending", "Collect the pending native operation result; delivery did not replay it.",
                         operation_ids=list(evidence.skill_operations))
        payload = _payload(result)
        return dict(payload) if payload else result if isinstance(result, Mapping) else {}

    # 1. Independent validation of the exact candidate file with explicit
    #    acceptance parameters; the model's own script assertions do not count.
    # Build already required independent validation. Reuse that receipt unless
    # explicit new parameters are requested; conversion uses the same input path.
    prior = evidence.outputs.get((sandbox, posixpath.normpath(structure_path)))
    if reusable_validation(evidence, prior, sandbox, skill, validation_argv, validate):
        report = prior["measurements"]
        validated = {"exit_code": 0, "receipt_reused": True}
    else:
        validated = await run_skill(validation_argv)
        if isinstance(validated.get("error"), Mapping) and validated["error"].get("code") == "delivery_pending":
            return validated
        if validated.get("exit_code") != 0:
            if validated.get("exit_code") == 2:
                evidence.delivery_issue = {"code": "delivery_cli_error", "step": "validate", "terminal": True,
                                           "message": "The Skill CLI rejected the host's validation arguments. Preserve the native receipt and report the interface error."}
                return error("delivery_cli_error", "The Skill CLI rejected the host's arguments before any structure validation. Report this interface blocker; do not change the structure or replay delivery.", validation=validated)
            return error("delivery_validation_failed", "Independent validation failed or did not finish; "
                         "no conversion or import was dispatched.", validation=validated)
        report = _report_json(validated)
    if (report.get("passed") is not True or report.get("file") != structure_path):
        return error("delivery_validation_failed", "Validation produced no passing receipt for this file.",
                     validation=validated)
    if selected and report.get("content_digest") != selected["content_digest"]:
        return error("candidate_version_mismatch", "Validation did not read the candidate version selected at build.")
    steps.append({"step": "validate", "file": report.get("file"),
                  "receipt_reused": validated.get("receipt_reused", False)})

    # 2. Convert the validated file through the native Skill executor.
    document_file = issue.get("document_file") if resume else None
    exported = evidence.outputs.get((sandbox, document_file)) if document_file else None
    conversion_reused = bool(validated.get("receipt_reused") and exported is not None
                             and exported is issue.get("export_receipt"))
    converted = None
    if not conversion_reused:
        converted = await run_skill(convert_argv)
        if isinstance(converted.get("error"), Mapping) and converted["error"].get("code") == "delivery_pending":
            return converted
        if converted.get("exit_code") != 0:
            if converted.get("exit_code") == 2:
                evidence.delivery_issue = {"code": "delivery_cli_error", "step": "convert", "terminal": True,
                                           "message": "The Skill CLI rejected the host's conversion arguments. Preserve the native receipt and report the interface error."}
                return error("delivery_cli_error", "The Skill CLI rejected conversion arguments before import. Report this interface blocker; do not replay delivery.", conversion=converted)
            return error("delivery_conversion_failed", "Conversion failed; no import was dispatched.", conversion=converted)
        document = _report_json(converted)
        document_file = document.get("output_document_file")
        if (not isinstance(document_file, str) or not document_file
                or document.get("input_structure_file") != structure_path):
            return error("delivery_conversion_failed", "Conversion returned no file receipt for the validated input. "
                         "Inspect the converter result before retrying delivery; the existing validation receipt remains available.",
                         conversion=converted)
        if selected and document.get("content_digest") != selected["content_digest"]:
            return error("candidate_version_mismatch", "Conversion read a different version of the selected file. No import was dispatched.")
        exported = evidence.outputs.get((sandbox, posixpath.normpath(document_file)))
    document_file = posixpath.normpath(document_file)
    steps.append({"step": "convert", "document_file": document_file, "receipt_reused": conversion_reused})

    def remember_conversion():
        if exported and exported.get("phase") == "exported":
            evidence.delivery_issue = {"code": "delivery_resume_import", "document_file": document_file,
                "request": (sandbox, structure_path, target, skill, output_name), "export_receipt": exported}

    # 3. A fresh revision for the optimistic-concurrency import check.
    inspected = await operation("inspect_atom_structure", {"target": target})
    revision = _payload(inspected).get("revision")
    if type(revision) is not int:
        remember_conversion()
        return error("delivery_read_failed", "The target revision could not be read. Retry from inspection; no import was dispatched.",
                     document_file=document_file, inspection=inspected)
    imported = await operation("import_atom_structure_file", {"sandbox": sandbox, "file_name": document_file,
        "target": target, "expected_revision": revision})
    import_revision = _payload(imported).get("revision")
    if type(import_revision) is not int:
        if target in evidence.delivery_uncertainty:
            return error("delivery_import_unknown", "The import outcome is unknown; inspect native receipts and the live document before another import.",
                         pending=evidence.delivery_uncertainty[target], import_result=imported)
        native_error = imported.get("error") if isinstance(imported, Mapping) else None
        code = native_error.get("code") if isinstance(native_error, Mapping) else None
        if code == "revision_conflict":
            remember_conversion()
            return error("delivery_import_failed", "The target revision changed before import. Retry delivery to read the new revision; reuse the existing conversion if its receipt is still current.",
                         document_file=document_file, import_result=imported)
        if code in {"delivery_candidate", "independent_validation_required"}:
            issue = {"code": "delivery_receipt_conflict", "step": "import", "terminal": True,
                     "kind": "workflow_blocked", "command_dispatched": False,
                     "message": "Conversion returned a file but the host could not verify its export receipt. Report this host receipt conflict; preserve the candidate and do not replay conversion or import.",
                     "document_file": document_file, "source_file": structure_path,
                     "conversion_command_id": (converted or {}).get("command_id"),
                     "receipt_issue": evidence.receipt_issues.get((sandbox, document_file)),
                     "import_result": imported}
            evidence.delivery_issue = issue
            return {"ok": False, "error": dict(issue)}
        return error("delivery_import_failed", "Import was rejected. Resolve the reported native error before retrying; the document was not confirmed.",
                     document_file=document_file, import_result=imported)
    steps.append({"step": "import", "revision": import_revision})

    # 4. Read the live document back; only matching evidence confirms delivery.
    read_back = await operation("inspect_atom_structure", {"target": target})
    confirmed = _payload(read_back).get("revision") == import_revision and target in evidence.confirmed
    if not confirmed:
        return error("delivery_read_back_required", "Import revision has no matching read-back yet; "
                     "inspect the target again before claiming delivery.", read_back=read_back)
    steps.append({"step": "read_back", "revision": import_revision})
    imported_summary = _payload(imported).get("summary") or {}
    read_back_summary = _payload(read_back).get("summary") or {}
    expected_count, actual_count = imported_summary.get("atom_count"), read_back_summary.get("atom_count")
    overview = _payload(read_back).get("value") or {}
    handoff = evidence.artifact_handoffs.get((sandbox, structure_path), {})
    # Retain the confirmed native facts before the optional checker can fail.
    # A later retry only refreshes that check, never reconstructs lost receipts.
    evidence.delivery_receipts[target] = {
        "sandbox": sandbox, "execution_sequence": handoff.get("execution_sequence"),
        **({"selected_candidate": dict(selected)} if selected else {}),
        "target": target, "revision": import_revision, "file": structure_path,
        "document_file": document_file,
        "import": {"revision": import_revision, "summary": _payload(imported).get("summary")},
        "read_back": {"revision": _payload(read_back).get("revision"),
                      "summary": _payload(read_back).get("summary"),
                      "structure": {key: overview[key] for key in ("atom_count", "formula", "coordinate_bounds", "cell", "pbc") if key in overview},
                      "source": "native_inspect_atom_structure"},
        "confirmation": {"revision_match": True,
            "atom_count_match": (actual_count == expected_count if expected_count is not None and actual_count is not None else None),
            "scope": "Native revision and available atom_count. See readback_check for separate script findings." if readback_script else "Native import/read-back revision and available atom_count. File validation is separate; species and per-atom geometry/scientific checks were not re-run on the read-back document."},
        "validation": {"passed": True, "file": structure_path, "version_id": (selected or {}).get("version_id"),
                       "scope": report.get("validation_scope"),
                       "receipt_reused": validated.get("receipt_reused", False)}}
    check = await verify_readback(import_revision)
    if issue := pending_check(check):
        return issue
    return complete_delivery(import_revision, check)


def delivery_step_function(evidence: Any, definitions: Any, invoke: Any, stopped: Any):
    async def run_delivery_step_tool(sandbox: str, skill: str, structure_path: str, target: str, tool_context,
                                     output_name: str = "", validate: dict | None = None, readback_script: str = "", repeat_purpose: str | None = None) -> dict:
        """Validate, convert, import and read back one finished candidate in a single action.

        Each step checks the previous native receipt; a failure stops at its exact
        step and nothing later is dispatched. validate carries the Skill's explicit
        acceptance parameters (for example expected_count or min_vacuum).
        When the request explicitly needs measurements after read-back, supply readback_script:
        a saved checker taking the staged revision's StructureDocument JSON path in argv[1].
        argv[2], when supplied, is the same revision converted by the existing Skill to extxyz:
        use ase.io.read(sys.argv[2]) instead of writing a JSON/cell parser. Reuse ASE periodic
        neighbor routines; add only the requested scientific checks beyond native validation.
        Example output: {"checks": {"requested_condition": true}, "values": {"measured": 1.2}}.
        Print ONE JSON object with a nonempty checks mapping whose values are all booleans,
        and optional values for observations. Put unavailable optional measurements in values,
        not checks. Check initial conditions on initial files; compare the staged final geometry
        with its selected final candidate. A failed checker can be corrected and retried on the
        same revision without repeating conversion/import. On retry, an omitted readback_script
        reuses the checker already registered for that confirmed revision. Unchanged failed
        checks reuse their receipt; supply repeat_purpose only for an intentional repeated
        measurement. For a real structure defect use reopen_modelling_build(reason=...).
        output_name is a workspace-relative JSON filename ending in .json,
        for example candidate.json, not a display title; omit it to generate a unique filename in the current workspace.
        """
        return await run_delivery_step(evidence, definitions, invoke, stopped,
            call_id=tool_context.function_call_id, sandbox=sandbox, skill=skill,
            structure_path=posixpath.normpath(structure_path), target=target,
            output_name=output_name, validate=validate, readback_script=readback_script, repeat_purpose=repeat_purpose)
    from .structure import readback_document_contract
    import json
    run_delivery_step_tool.__doc__ += "\nStaged argv[1] JSON contract: " + json.dumps(readback_document_contract(), ensure_ascii=False)
    run_delivery_step_tool.__doc__ += "\nFor checker JSON output use HOST modelling_io.emit_checks(checks=..., values=...) to serialize NumPy booleans/scalars/arrays; revision is provided by native receipts, not argv[1]."
    run_delivery_step_tool.__name__ = "run_delivery_step"
    return run_delivery_step_tool


def reopen_build_function(evidence, stopped):
    async def reopen_modelling_build(reason: str) -> dict:
        """Return the active task from delivery/completion to build to repair an observed structure defect. Keeps prior checkpoints, files and imported revisions as history; does not execute code or relax requirements."""
        if stopped.is_set():
            raise asyncio.CancelledError()
        return evidence.workflow.reopen_build(evidence, reason)
    return reopen_modelling_build

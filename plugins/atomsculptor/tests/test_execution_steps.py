"""General execution-cycle contracts; no generated code runs on the host."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest
from google.genai import types
from google.adk.models.llm_request import LlmRequest
from backend.agents.models import ScopedToolDefinition
from oaw_atomsculptor.actions import collect_script_operation
from oaw_atomsculptor.execution_steps import STEP_SCHEMA
from test_workflow import evidence, activate, tool
from test_execution_actions import request, prepare
import hashlib


async def setup(*, save_error=False, exit_code=0, running=False, cancel_after_save=False, stdout="actual measurement", preparation_error=False, with_plan=True):
    e = evidence()
    definitions = [ScopedToolDefinition("operation:" + name, "alias_" + name, "Native operation", input_schema={
        "properties": {"timeout_seconds": {"type": "number"}}} if name == "execute_command" else None)
        for name in ("write_sandbox_text_file", "execute_command", "wait_sandbox_operation")]
    e.configure_tools(definitions)
    if with_plan:
        await activate(e, delivery="report")
    e.steps.available = True
    stopped = asyncio.Event()
    calls = []
    files = {}

    async def native(capability, args):
        name = capability.removeprefix("operation:")
        calls.append((name, dict(args)))
        if name == "write_sandbox_text_file":
            if save_error:
                return {"ok": False, "error": "revision conflict"}
            if cancel_after_save:
                stopped.set()
            from backend.sandbox.text_edits import apply_text_edits
            from backend.errors import ResourceValidationError
            old = files.get(args["path"])
            if old is not None and not args.get("overwrite"):
                raise ResourceValidationError("Sandbox path already exists; explicit overwrite required")
            text = (apply_text_edits(old.encode(), args["edits"]).decode()
                    if args.get("edits") else args["content"])
            files[args["path"]] = text
            return {"written": len(text.encode())}
        if name == "execute_command" and running:
            return {"status": "running", "operation_id": "native-op"}
        if preparation_error:
            return {"ok": False, "operation_id": "native-op", "command_id": "native-op", "command_started": False,
                "error": {"type": "SandboxPreparationError", "code": "environment_preparation_failed",
                          "message": "dependency download timeout", "command_dispatched": False}}
        return {"exit_code": exit_code, "command_id": "native-op", "stdout": stdout() if callable(stdout) else stdout, "stderr": "failure" if exit_code else ""}

    async def invoke(capability, args):
        result = await native(capability, args)
        return await collect_script_operation(e, definitions, native, capability.removeprefix("operation:"), args, result, stopped)

    async def run(**overrides):
        return await e.steps.run(e, definitions, invoke, stopped, call_id="step-call", **{
            "sandbox": "box", "script_path": "step.py", "source": "print('measurement')",
            "question": "What is the next unknown input?", "expected_output": "Print the measured value",
            "stop_condition": "Stop after this measurement", **overrides})

    from oaw_atomsculptor.execution_steps import typed_step_functions
    run.typed = typed_step_functions(e, definitions, invoke, stopped)[0]
    return e, calls, run


@pytest.mark.asyncio
async def test_queued_preparation_failure_retains_source_without_unknown_execution_or_scientific_review():
    e, calls, run = await setup(running=True, preparation_error=True)
    result = await run()
    assert result["step"]["state"] == "execution_not_started"
    assert result["error"]["command_dispatched"] is False and result["submitted_changes_saved"]
    assert e.script_sources[("box", "step.py")] == "print('measurement')"
    assert not e.pending and not e.executions and e.latest_experiment() is None
    assert e.sandbox_environments["box"]["dependencies"]["state"] == "failed"
    action, allowed = e.actions.next_action(e)
    assert "Infrastructure preparation failed" in action and "run_modelling_step" not in allowed
    assert not e.workflow.review_request


def prior(e, **extra):
    item = e.latest_experiment()
    return {"command_id": item.command_id, "sandbox": item.sandbox, "script_path": item.path,
            "hypothesis": "One measured input", "measurement": "actual measurement", "outcome": "continue",
            "next_step": "Measure the next fact", **extra}


@pytest.mark.asyncio
async def test_combined_assessment_and_patch_uses_one_action_and_real_native_receipts():
    e, calls, run = await setup(exit_code=1)
    await run()
    digest = e.latest_experiment().version
    repaired = await run(source="", edits=[{"old": "measurement", "new": "fixed"}], 
                         previous_assessment=prior(e))
    assert repaired["step"]["state"] == "finished" and repaired["exit_code"] == 1
    assert len(calls) == 4 and "expected_sha256" not in calls[2][1]
    assert e.script_sources[("box", "step.py")] == "print('fixed')"
    assert e.experiment_history[0]["exit_code"] == 1
    assert not e.workflow.checkpoints and not e.outputs


@pytest.mark.asyncio
async def test_stale_receipts_are_rejected_but_model_continue_is_preserved():
    e, calls, run = await setup()
    await run()
    result = await run(script_path="later.py", previous_assessment=prior(e, command_id="stale"))
    assert result["error"]["code"] == "assessment_receipt" and len(calls) == 2
    assessment = e.workflow.assess_previous(e, prior(e, assumption_invalid=True))
    assert assessment["observation"]["outcome"] == "continue"
    blocked = e.workflow.advance(e, "probe", "box", "step.py")
    assert blocked["error"]["code"] == "candidate_contradiction"
    result = await run(script_path="later.py")
    assert result["ok"] and len(calls) == 4
    assert e.experiment_history[0]["assumption_invalid"] is True
    assert not e.workflow.checkpoints


@pytest.mark.asyncio
async def test_combined_assessment_cannot_schedule_a_different_future_script_before_saving():
    from copy import deepcopy
    from test_subtask_lifecycle import ACTION
    e, calls, run = await setup()
    await run()
    item = e.latest_experiment()
    original = e.script_sources[("box", "step.py")]
    pending = deepcopy(e.workflow.pending_experiment)
    result = await run(source="", edits=[{"old": "measurement", "new": "fixed"}], 
                       previous_assessment=prior(e, next_experiment=ACTION))
    assert result["error"]["code"] == "step_assessment_target" and len(calls) == 2
    assert not result["error"]["command_dispatched"] and not result["error"]["submitted_changes_saved"]
    assert e.latest_experiment() is item and e.script_sources[("box", "step.py")] == original
    assert e.workflow.pending_experiment == pending and not e.experiment_observations
    corrected = await run(source="", edits=[{"old": "measurement", "new": "fixed"}], 
                          previous_assessment=prior(e, next_experiment={**ACTION, "artifact": "step.py"}))
    assert corrected["ok"] and len(calls) == 4 and not e.executions


@pytest.mark.asyncio
async def test_mismatched_assessment_recovery_reuses_original_patch_without_retransmitting_code():
    from test_typed_execution import native_sdk_fixture, COMMON
    from test_subtask_lifecycle import ACTION
    from test_target_recovery import correction
    e, files, calls, invoke = await native_sdk_fixture()
    await invoke("run_modelling_step", dict(COMMON, source="print(1)"))
    digest = e.latest_experiment().version
    refused = await invoke("patch_modelling_step", dict(COMMON, 
        edits=[{"old": "1", "new": "2"}], previous_assessment=prior(e, next_experiment=ACTION)))
    recovery = refused["error"]["recovery"]
    assert len(calls) == 2 and files["probe.py"] == "print(1)" and not e.experiment_observations
    result = await invoke("resume_modelling_step", {**correction(recovery, "probe.py"), "corrections": {
        "previous_assessment": prior(e, next_experiment={**ACTION, "artifact": "probe.py"})}})
    assert result["ok"] and result["target_correction"]["code_reused"]
    assert files["probe.py"] == "print(2)" and len(calls) == 4 and not e.executions


@pytest.mark.asyncio
async def test_finite_search_can_start_directly_and_saved_source_is_reused():
    e, calls, run = await setup()
    first = await run(execution_scope="search", argv=["--search"])
    assert first["ok"] and first["step"]["execution_scope"] == "search"
    assert len(calls) == 2 and calls[-1][1]["argv"] == ["python3", "step.py", "--search"]
    version = e.latest_experiment().version
    result = await run(source="", execution_scope="search", argv=["--larger-search"], previous_assessment=prior(e))
    assert result["ok"] and calls[-1][0] == "execute_command" and len(calls) == 3
    assert e.latest_experiment().version == version
    assert (await run(source="print('different')", execution_scope="search", argv=["--search"]))["error"]["code"] == "step_mode"
    assert len(calls) == 3


@pytest.mark.asyncio
async def test_prose_over_style_target_does_not_force_source_retransmission():
    e, calls, run = await setup()
    assert (await run(expected_output="x" * 434))["ok"]
    assert len(calls) == 2 and e.steps.records[-1]["expected_output"] == "x" * 434


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_code,running", [(0, False), (1, False), (0, True)])
async def test_step_saves_executes_collects_native_receipts_once(exit_code, running):
    e, calls, run = await setup(exit_code=exit_code, running=running)
    result = await run()
    assert [name for name, _ in calls] == ["write_sandbox_text_file", "execute_command"] + (["wait_sandbox_operation"] if running else [])
    assert result["execution"]["stdout"] == "actual measurement"
    assert result["ok"] is (exit_code == 0)
    assert calls[1][1]["argv"] == ["python3", "step.py"]
    assert calls[1][1]["timeout_seconds"] == 120
    script = e.scripts[("box", "step.py")]
    assert script.phase == "executed" and script.exit_code == exit_code
    assert result["step"]['source_version'] == script.version
    assert not e.pending and not e.executions and not e.steps.active
    assert not e.outputs and not e.workflow.checkpoints  # Execution is not acceptance.
    second = await run(script_path="later.py")
    assert second["error"]["code"] == "experiment_observation_required"
    if exit_code == 0:
        guidance = second["error"]["message"]
        assert "previous_assessment" in guidance and "advance_modelling_stage" in guidance
        assert "Omitted receipt fields" in guidance
    assert len(calls) == 2 + int(running)


@pytest.mark.asyncio
async def test_failed_save_never_dispatches_execute_and_manual_stop_keeps_saved_evidence():
    e, calls, run = await setup(save_error=True)
    assert (await run())["error"]["code"] == "step_save_failed"
    assert [name for name, _ in calls] == ["write_sandbox_text_file"]
    assert not e.steps.active and not e.scripts
    e, calls, run = await setup(cancel_after_save=True)
    with pytest.raises(asyncio.CancelledError):
        await run()
    assert [name for name, _ in calls] == ["write_sandbox_text_file"]
    assert e.scripts[("box", "step.py")].phase == "written"
    assert e.steps.records[-1]["state"] == "interrupted" and not e.steps.active


@pytest.mark.asyncio
async def test_assessment_selects_next_step_and_overwrite_uses_native_edits():
    e, calls, run = await setup()
    await run()
    digest = e.scripts[("box", "step.py")].version
    assert e.workflow.advance(e, "observe", "box", "step.py", hypothesis="Measure the input",
        measurement="actual measurement", outcome="continue", next_step="Measure one related input")["ok"]
    result = await run(source="print('related measurement')", question="What is the related input?", timeout_seconds=37, action_mode="rewrite")
    assert result["step"]["state"] == "finished"
    assert "expected_sha256" not in calls[2][1] and calls[2][1]["overwrite"] is True
    assert calls[3][1]["timeout_seconds"] == 37
    assert e.execution_sequence == 2 and e.scripts[("box", "step.py")].version == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [{"question": 123}, {"question": "x" * 12001}, {"expected_output": []},
    {"stop_condition": {}}, {"script_path": "../outside.py"}, {"source": ""}, {"timeout_seconds": 0}])
async def test_step_contract_rejects_invalid_work_before_native_operations(override):
    e, calls, run = await setup()
    assert (await run(**override))["ok"] is False
    assert not calls and not e.steps.records


@pytest.mark.asyncio
async def test_assessment_only_requires_outcome_and_retains_native_evidence():
    e, calls, run = await setup()
    await run()
    req = request({"advance_modelling_stage", "run_modelling_step", "finish_task"})
    prepare(e, req)
    declaration = next(d for t in req.config.tools for d in t.function_declarations if d.name == "advance_modelling_stage")
    schema = declaration.parameters_json_schema
    assert "observe" in schema["properties"]["stage"]["enum"]
    assert "Required for observe" in schema["properties"]["outcome"]["description"]
    assert e.working_decision()["current_subtask"]["required_previous_assessment"] is True
    step = next(d for t in req.config.tools for d in t.function_declarations if d.name == "run_modelling_step")
    assert "Required when HOST" in step.parameters_json_schema["properties"]["previous_assessment"]["description"]
    result = e.workflow.advance(e, "observe", outcome="continue")
    assert result["ok"]
    assert result["observation"]["command_id"] == "native-op"
    assert e.execution_receipts[result["observation"]["execution_sequence"]]["stdout"] == "actual measurement"


@pytest.mark.asyncio
async def test_builder_validates_initial_plan_and_runs_the_first_script_in_one_call():
    from copy import deepcopy
    from test_workflow import PLAN, tool

    e, calls, run = await setup(with_plan=False)
    initial = {**deepcopy(PLAN), "delivery": "report"}
    ctx = NS(function_call_id="step-call")
    args = {"sandbox": "box", "script_path": "step.py", "source": "print('measured')", "initial_plan": initial}
    assert (await run.typed(tool_context=ctx, **args))["error"]["code"] == "plan_target"
    assert e.workflow.plan is None and not calls
    initial["stages"][0]["experiment"]["artifact"] = "step.py"
    assert await tool(e, "run_modelling_step", dict(args), {"accepted": True}) == {"accepted": True}
    result = await run.typed(tool_context=ctx, **args)
    assert result["ok"] and e.workflow.plan_source == "builder"
    assert e.workflow.plan_revision == 1 and result["execution"]["exit_code"] == 0
    assert [name for name, _ in calls] == ["write_sandbox_text_file", "execute_command"]
    assert (await run.typed(tool_context=ctx, **args))["error"]["code"] == "initial_plan_unavailable"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_combined_checkpoint_never_bypasses_independent_build_validation():
    e, calls, run = await setup()
    # Restore document delivery after setup's report-only capability fixture.
    e.workflow.delivery = "document"
    await run()
    await run(script_path="build.py", previous_assessment=prior(e, outcome="ready", complete_stage=True))
    assert e.workflow.current == "build" and len(calls) == 4
    result = await run(script_path="unvalidated.py", previous_assessment=prior(e,
        outcome="ready", complete_stage=True, structure_path="candidate.extxyz"))
    assert result["error"]["code"] == "validation_required"
    assert e.workflow.current == "build" and len(calls) == 4 and not e.outputs


@pytest.mark.asyncio
async def test_failed_saved_source_still_needs_explicit_repair_or_rerun():
    e, calls, run = await setup(exit_code=1)
    await run()
    result = await run(source="", execution_scope="search", previous_assessment=prior(e))
    assert result["error"]["code"] == "step_unchanged_failure"
    assert len(calls) == 2
    repaired = await run(source="print('replacement')", action_mode="rewrite", previous_assessment=prior(e))
    assert repaired["step"]["action_mode"] == "rewrite" and len(calls) == 4
    assert e.script_sources[("box", "step.py")] == "print('replacement')"


@pytest.mark.asyncio
async def test_focused_context_preserves_request_and_acceptance_without_future_algorithm():
    e, calls, run = await setup()
    complete_plan = json.loads(json.dumps(e.workflow.plan))
    req = LlmRequest(contents=[], config=types.GenerateContentConfig(max_output_tokens=81920))
    e.before_model("structure_builder", req, NS(types=types), 81920)
    host = json.loads(req.contents[-1].parts[0].text.split("\n", 1)[1])
    view = host["modelling_workflow"]
    stable = [p.text for c in req.contents for p in c.parts if p.text and p.text.startswith("HOST STABLE CONTEXT")]
    stable_plan = json.loads(stable[0].split("\n", 1)[1])["modelling_plan_context"]
    assert json.loads(stable[0].split("\n", 1)[1])["original_user_request"] == e.original_request
    assert "original_user_request" not in host
    assert "plan" not in view
    assert "acceptance_checks" not in view
    requirements = {r["id"]: r for r in stable_plan["requirements"]}
    current = stable_plan["plan"][0]
    assert {k: v for k, v in current.items() if k != "check_ids"} == {k: v for k, v in complete_plan[0].items() if k not in {"checks", "experiment"}}
    actual_action = host["working_decision"]["current_subtask"]
    assert {k: actual_action[k] for k in complete_plan[0]["experiment"]} == complete_plan[0]["experiment"]
    assert [requirements[identity]["check"] for identity in current["check_ids"]] == complete_plan[0]["checks"]
    assert {stage: [requirements[identity]["check"] for identity in ids]
            for stage, ids in stable_plan["acceptance_checks"].items()} == {stage["id"]: stage["checks"] for stage in complete_plan}
    assert stable_plan["plan_revision"] == e.workflow.plan_revision
    assert e.workflow.snapshot()["plan"] == complete_plan
    assert req.config.max_output_tokens == 81920
    assert STEP_SCHEMA["required"] == ["sandbox", "script_path", "action_mode"]


@pytest.mark.asyncio
async def test_dependent_batch_keeps_call_ids_and_returns_individual_rejections():
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from oaw_atomsculptor.model_recovery import bounded_output_model
    e, calls, run = await setup()
    e.actions.sandbox_states["box"] = "ready"
    req = request({"run_modelling_step", "write_sandbox_text_file", "execute_command", "advance_modelling_stage", "finish_task"})
    prepare(e, req)
    turns = []
    class Fixture(BaseLlm):
        model: str = "openai/step-fixture"
        async def generate_content_async(self, request, stream=False):
            turns.append(request)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(function_call=
                types.FunctionCall(name=name, id=name, args={})) for name in ["write_sandbox_text_file", "execute_command"]]))
    accepted = [response async for response in bounded_output_model(Fixture(), e.trace, "structure_builder",
        e, NS(types=types), 81920).generate_content_async(req)]
    assert len(turns) == len(accepted) == 1
    hooks = e.tool_callbacks("structure_builder")
    for part in accepted[0].content.parts:
        call = part.function_call
        rejected = await hooks["before_tool_callback"](NS(name=call.name), call.args, NS(function_call_id=call.id))
        assert rejected["error"]["code"] == "non_readonly_tool_batch"
        assert rejected["error"]["call_id"] == call.id and rejected["error"]["command_dispatched"] is False
    assert not calls and not e.scripts and e.actions.recoveries == 0
    assert not e.actions.dependent_batch(e, [types.Part(function_call=types.FunctionCall(name="inspect_sandbox", args={})),
                                           types.Part(function_call=types.FunctionCall(name="inspect_atom_structure", args={}))])


@pytest.mark.asyncio
async def test_output_recovery_focuses_the_finished_execution_without_replaying_it():
    from google.adk.models.base_llm import BaseLlm
    from google.adk.models.llm_response import LlmResponse
    from oaw_atomsculptor.model_recovery import bounded_output_model
    from test_execution_actions import declarations, response

    diagnostic = {"kind": "diagnostic", "values": {"gap_A": 2.1},
                  "metadata": {"checks": {"measured_gap": False, "reference": True},
                                                   "files_saved": {"unconfirmed.extxyz": 8}}}
    e, native_calls, run = await setup(stdout=json.dumps({"oaw_measurements": diagnostic}))
    e.actions.sandbox_states["box"] = "ready"
    await run()
    req = request({"run_modelling_step", "patch_modelling_step", "rewrite_modelling_step", "rerun_modelling_step",
                   "read_modelling_source", "read_tool_result", "advance_modelling_stage", "finish_task",
                   "inspect_sandbox", "list_sandbox_files"})
    signed = types.Content(role="model", parts=[types.Part(thought_signature=b"signed",
        function_call=types.FunctionCall(name="run_modelling_step", id="step-call", args={}))])
    receipt = types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
        name="run_modelling_step", id="step-call", response={"command_id": "native-op"}))])
    req.contents.extend([signed, receipt])
    prepare(e, req)
    await e.trace.callbacks("structure_builder")["before_model_callback"](None, req)
    attempts = []

    class Fixture(BaseLlm):
        model: str = "openai/step-fixture"

        async def generate_content_async(self, request, stream=False):
            from copy import deepcopy
            attempts.append(deepcopy(request))  # capture the request at the actual dispatch boundary
            if len(attempts) == 1:
                yield response(truncated=True)
                return
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(function_call=
                types.FunctionCall(name="advance_modelling_stage", id="assess", args={"stage": "observe",
                    "hypothesis": "Check the gap", "measurement": "The script's gap diagnostic failed",
                    "outcome": "continue", "next_step": "Repair the measured gap"}))]))

    model = bounded_output_model(Fixture(), e.trace, "structure_builder", e, NS(types=types), 16384)
    accepted, = [reply async for reply in model.generate_content_async(req)]
    first, recovered = attempts
    assert {"run_modelling_step", "rewrite_modelling_step", "rerun_modelling_step"} <= declarations(first)
    assert declarations(recovered) <= declarations(first)
    assert not {"run_modelling_step", "rewrite_modelling_step", "rerun_modelling_step"} & declarations(recovered)
    assert {"advance_modelling_stage", "finish_task", "patch_modelling_step", "read_modelling_source", "read_tool_result"} <= declarations(recovered)
    assert recovered.contents[:2] == [signed, receipt]
    assert first.config.max_output_tokens == recovered.config.max_output_tokens == 16384
    frame = recovered.contents[-1].parts[0].text
    assert frame.startswith("HOST FINISHED EXECUTION RECOVERY\n")
    facts = json.loads(frame.splitlines()[1])
    assert facts["command_id"] == "native-op" and facts["script_path"] == "step.py" and facts["script_version"] == 1
    assert facts["exit_code"] == 0 and facts["measurement_kind"] == "diagnostic"
    assert facts["failed_script_checks"] == ["measured_gap"] and facts["failed_constraints"] == []
    assert facts["confirmed_artifact_paths"] == []
    assert facts["measured_values"] == {"gap_A": 2.1}
    from oaw_atomsculptor.model_recovery import _project_action

    # An ADK read-result turn creates a fresh request without the local retry flag.
    read_turn = request(declarations(first))
    prepare(e, read_turn)
    following = _project_action(read_turn, e, "structure_builder", NS(types=types), recovering_output=False)
    assert {"advance_modelling_stage", "finish_task", "patch_modelling_step", "read_modelling_source", "read_tool_result"} == declarations(following)  # local guidance still narrows the permitted next actions
    assert following.contents[-1].parts[0].text == frame
    call = accepted.content.parts[0].function_call
    assert e.workflow.advance(e, **call.args)["ok"]
    assessed_turn = request(declarations(first))
    prepare(e, assessed_turn)
    assert _project_action(assessed_turn, e, "structure_builder", NS(types=types), recovering_output=False) is assessed_turn
    assert len(native_calls) == 2 and e.execution_sequence == 1
    assert not e.outputs and not e.imports


@pytest.mark.asyncio
async def test_builder_handoff_replaces_expanded_advice_with_authoritative_current_stage():
    e, calls, run = await setup()
    part = types.Part(function_call=types.FunctionCall(name="structure_builder", args={
        "request": "Invented extra output, solve all later algorithms before executing"}))
    assert e.workflow.accept_delegations(e, "atom_sculptor", [part]) is None
    forwarded = part.function_call.args["request"]
    assert forwarded.startswith(e.original_request)
    assert "COORDINATOR GUIDANCE" in forwarded and '"current_stage"' in forwarded
    host = json.loads(forwarded.split("HOST EXECUTION HANDOFF (not new user requirements):\n", 1)[1].splitlines()[0])
    assert host == {"plan_revision": e.workflow.plan_revision, "current_stage": "probe"}


@pytest.mark.asyncio
async def test_signed_delegation_and_native_permissions_remain_authoritative():
    from backend.errors import PermissionDeniedError
    e, calls, run = await setup()
    part = types.Part(thought_signature=b"signed", function_call=types.FunctionCall(
        name="structure_builder", args={"request": "Signed delegation"}))
    e.workflow.accept_delegations(e, "atom_sculptor", [part])
    assert part.thought_signature == b"signed" and part.function_call.args["request"] == "Signed delegation"
    definitions = [ScopedToolDefinition("operation:" + name, name, "Native")
                   for name in ("write_sandbox_text_file", "execute_command")]
    e.configure_tools(definitions)
    denied_calls = []
    async def denied(capability, args):
        denied_calls.append(capability)
        raise PermissionDeniedError("live graph permission revoked")
    result = await e.steps.run(e, definitions, denied, asyncio.Event(), call_id="denied", sandbox="box",
        script_path="step.py", source="print(1)", question="Measure one input",
        expected_output="Print that input", stop_condition="Stop after the measurement")
    assert result["error"]["save"]["error"]["code"] == "permission_denied"
    assert denied_calls == ["operation:write_sandbox_text_file"]
    assert not e.steps.active and not e.scripts


@pytest.mark.asyncio
async def test_unsettled_native_work_prevents_another_step_and_unknown_dispatch_is_not_replayed():
    e, calls, run = await setup()
    e.pending["existing-op"] = [(('box', 'other.py'), 'a' * 64)]
    assert (await run())["error"]["code"] == "step_in_progress"
    assert not calls
    e.pending.clear()
    e.executions["unknown-dispatch"] = [(('box', 'other.py'), 'a' * 64)]
    action, allowed = e.actions.next_action(e)
    assert "no confirmed result" in action and "execute_command" not in allowed
    assert (await run())["error"]["code"] == "step_in_progress"
    assert not calls


@pytest.mark.asyncio
async def test_unconfirmed_execution_is_preserved_without_inventing_exit_or_replay():
    e, calls, run = await setup()
    definitions = [ScopedToolDefinition("operation:" + name, name, "Native")
                   for name in ("write_sandbox_text_file", "execute_command", "inspect_sandbox")]
    e.configure_tools(definitions)
    calls = []
    async def native(capability, args):
        calls.append(capability)
        if capability.endswith("write_sandbox_text_file"):
            return {"written": len(args["content"])}
        return {"error": "command outcome unavailable"}
    args = dict(call_id="step", sandbox="box", script_path="step.py", source="print(1)",
                question="Measure one input", expected_output="Print one value", stop_condition="Stop after the measurement")
    result = await e.steps.run(e, definitions, native, asyncio.Event(), **args)
    assert result["error"]["code"] == "step_execution_unconfirmed"
    assert result["exit_code"] is None and result["step"]["state"] == "execution_unknown"
    assert e.executions and e.scripts[("box", "step.py")].phase == "written"
    assert (await e.steps.run(e, definitions, native, asyncio.Event(), **args))["error"]["code"] == "step_in_progress"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_definite_execution_refusal_preserves_saved_source_without_an_unknown_command(monkeypatch):
    e, calls, run = await setup()
    original = e.workflow.before_tool
    def reject_execute(role, name, args, evidence, **kwargs):
        if name == "execute_command":
            return {"ok": False, "error": {"code": "fixture_execution_refused",
                "message": "Permission changed after saving", "command_dispatched": False}}
        return original(role, name, args, evidence, **kwargs)
    monkeypatch.setattr(e.workflow, "before_tool", reject_execute)
    result = await run()
    assert result["error"]["code"] == "fixture_execution_refused" and not result["error"]["command_dispatched"]
    assert result["step"]["state"] == "execution_not_started" and result["submitted_changes_saved"]
    assert e.script_sources[("box", "step.py")] == "print('measurement')" and len(calls) == 1
    assert not e.executions and e.execution_sequence == 0 and not e.workflow.checkpoints


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,failure", [("write_sandbox_text_file", "domain"),
    ("execute_command", "timeout"), ("execute_command", "unexpected"), ("execute_command", "child_cancel")])
async def test_composite_native_failures_return_feedback_without_replaying(operation, failure):
    from backend.errors import ResourceValidationError
    e, _, _ = await setup()
    definitions = [ScopedToolDefinition("operation:" + name, name, "native fixture")
                   for name in ("write_sandbox_text_file", "execute_command")]
    e.configure_tools(definitions)
    calls = []
    async def invoke(capability, args):
        name = capability.removeprefix("operation:")
        calls.append(name)
        if name == operation:
            if failure == "domain":
                raise ResourceValidationError("Destination already exists")
            if failure == "timeout":
                raise TimeoutError("receipt lost")
            if failure == "unexpected":
                raise RuntimeError("receipt lost")
            raise asyncio.CancelledError()
        return {"written": len(args["content"])}
    args = dict(call_id="native-fault", sandbox="box", script_path="new.py", source="print('fact')",
                question="One fact", expected_output="Fact", stop_condition="One case")
    result = await e.steps.run(e, definitions, invoke, asyncio.Event(), **args)
    assert not result["ok"] and not e.steps.active
    if operation == "write_sandbox_text_file":
        assert result["error"]["code"] == "step_save_failed" and calls == [operation]
        assert result["error"]["save"]["error"]["code"] == "invalid_resource"
        assert not e.executions
    else:
        assert result["error"]["code"] == "step_execution_unconfirmed"
        assert e.executions
        before = list(calls)
        again = await e.steps.run(e, definitions, invoke, asyncio.Event(), **args)
        assert again["error"]["code"] == "step_in_progress" and calls == before
    assert not e.outputs and not e.workflow.checkpoints


@pytest.mark.asyncio
async def test_composite_owner_cancellation_joins_native_operation():
    e, _, _ = await setup()
    definitions = [ScopedToolDefinition("operation:" + name, name, "native fixture")
                   for name in ("write_sandbox_text_file", "execute_command")]
    e.configure_tools(definitions)
    entered = asyncio.Event()
    joined = asyncio.Event()
    async def invoke(capability, args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            joined.set()
    task = asyncio.create_task(e.steps.run(e, definitions, invoke, asyncio.Event(), call_id="cancelled",
        sandbox="box", script_path="new.py", source="print('fact')", question="Fact",
        expected_output="Fact", stop_condition="One case"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert joined.is_set() and not e.steps.active
    assert e.steps.records[-1]["state"] == "interrupted"


def test_validation_feedback_identifies_arguments_embedded_in_reference_and_keeps_bound_candidate():
    from types import SimpleNamespace
    from oaw_atomsculptor.execution_steps import workflow_argument_error

    ready = SimpleNamespace(sandbox="lab", execution_sequence=4)
    evidence = SimpleNamespace(
        workflow=SimpleNamespace(ready_execution=lambda _: ready),
        experiment_observations={4: {"structure_path": "saved.extxyz"}},
        artifact_handoffs={("lab", "saved.extxyz"): {"execution_sequence": 4}},
    )
    malformed = {'sandbox': 'lab</parameter>\n<｜DSML｜  parameter name="skill" string="true">structure_inspect'}
    error = workflow_argument_error("validate_modelling_artifact", malformed, evidence=evidence)["error"]
    assert error["command_dispatched"] is False
    assert error["missing_fields"] == ["skill", "structure_path"]
    assert error["invalid_fields"] == ["sandbox"]
    assert "its own JSON property" in error["message"]
    assert error["bound_candidate"] == {"sandbox": "lab", "structure_path": "saved.extxyz"}
    retry = {"sandbox": "lab", "skill": "structure_inspect", "structure_path": "saved.extxyz"}
    assert workflow_argument_error("validate_modelling_artifact", retry, evidence=evidence) is None


@pytest.mark.asyncio
async def test_explicit_assessment_fields_are_moved_before_native_dispatch():
    from oaw_atomsculptor.execution_steps import normalize_repair_arguments
    e, calls, run = await setup(exit_code=1)
    await run()
    args = {'sandbox': 'box', 'script_path': 'step.py', 'edits': [{'old': 'measurement', 'new': 'fixed'}],
            'outcome': 'continue', 'previous_assessment': {'measurement': 'Native execution failed'}}
    hook = e.tool_callbacks('structure_builder')
    context = NS(function_call_id='patch-canonical')
    assert await hook['before_tool_callback'](NS(name='patch_modelling_step'), args, context) is None
    assert args['previous_assessment']['outcome'] == 'continue' and 'outcome' not in args
    repaired = await run(source='', edits=args['edits'], previous_assessment=args['previous_assessment'])
    assert repaired['step']['state'] == 'finished' and len(calls) == 4
    await hook['after_tool_callback'](NS(name='patch_modelling_step'), args, context, repaired)
    assert repaired['normalized_arguments']['moved_fields'] == {'outcome': 'previous_assessment.outcome'}
    assert e.experiment_history[0]['outcome'] == 'continue'
    resume = {'subtask_id': 'kept', 'script_path': 'step.py', 'timeout_seconds': 300,
              'previous_assessment': {'outcome': 'continue'}}
    moves, error = normalize_repair_arguments('resume_modelling_step', resume)
    assert error is None and resume['corrections'] == {'timeout_seconds': 300, 'previous_assessment': {'outcome': 'continue'}}
    assert moves['timeout_seconds'] == 'corrections.timeout_seconds'


def test_resume_canonicalizes_an_explicit_nested_assessment_outcome():
    from oaw_atomsculptor.execution_steps import normalize_repair_arguments

    args = {'corrections': {'outcome': 'continue', 'previous_assessment': {'measurement': 'The command failed'}}}
    moves, error = normalize_repair_arguments('resume_modelling_step', args)
    assert error is None
    assert args['corrections'] == {'previous_assessment': {'measurement': 'The command failed', 'outcome': 'continue'}}
    assert moves == {'corrections.outcome': 'corrections.previous_assessment.outcome'}


@pytest.mark.asyncio
async def test_failed_execution_recovery_supplies_exact_saved_source_before_another_read():
    from oaw_atomsculptor.model_recovery import _project_action
    from test_execution_actions import declarations

    e, calls, run = await setup(exit_code=1)
    e.actions.sandbox_states['box'] = 'ready'
    diagnostic = 'expected samples were not found'
    await run(source="if missing:\n    raise SystemExit('" + diagnostic + "')\n")
    e.execution_receipts[e.latest_experiment().execution_sequence]['stderr'] = diagnostic
    req = request({'advance_modelling_stage', 'patch_modelling_step', 'read_modelling_source', 'read_tool_result', 'finish_task'})
    prepare(e, req)
    assert e.claim_output_recovery('structure_builder')
    result = _project_action(req, e, 'structure_builder', NS(types=types), recovering_output=True)
    frame = result.contents[-1].parts[0].text
    location = json.loads(frame.splitlines()[1])['failure_source']
    assert location['line'] == 2 and "raise SystemExit" in location['text']
    assert declarations(result) == {'advance_modelling_stage', 'patch_modelling_step', 'finish_task'}
    assert len(calls) == 2
    e.execution_receipts[e.latest_experiment().execution_sequence]['stderr'] = 'Opaque output; exact location unknown'
    unfocused = _project_action(req, e, 'structure_builder', NS(types=types), recovering_output=True)
    assert 'read_modelling_source' in declarations(unfocused)


@pytest.mark.parametrize('name,args', [
    ('resume_modelling_step', {'corrections': {'outcome': 'continue', 'previous_assessment': {'outcome': 'ready'}}}),
    ('patch_modelling_step', {'outcome': 'continue', 'previous_assessment': {'outcome': 'ready'}}),
    ('resume_modelling_step', {'timeout_seconds': 300, 'corrections': {'timeout_seconds': 600}})])
def test_field_normalization_rejects_conflicts_without_choosing_or_mutating(name, args):
    from copy import deepcopy
    from oaw_atomsculptor.execution_steps import normalize_repair_arguments
    original = deepcopy(args)
    moves, rejected = normalize_repair_arguments(name, args)
    assert not moves and args == original and rejected['error']['code'] == 'argument_conflict'
    assert not rejected['error']['command_dispatched']


@pytest.mark.asyncio
async def test_initial_action_infers_only_unambiguous_plan_status_and_stage_scope():
    from copy import deepcopy
    from test_workflow import PLAN
    e, calls, run = await setup(with_plan=False)
    initial = deepcopy(PLAN)
    initial.pop('status')
    initial['delivery'] = 'report'
    initial['stages'][0]['experiment'].pop('scope')
    initial['stages'][0]['experiment']['artifact'] = 'step.py'
    from types import SimpleNamespace
    result = await run.typed(sandbox='box', script_path='step.py', source="print('primitive measured')",
                             initial_plan=initial, tool_context=SimpleNamespace(function_call_id='initial'))
    assert result['ok'] and len(calls) == 2
    assert e.workflow.plan[0]['experiment']['scope'] == 'input_measurement'
    assert 'status' not in initial and 'scope' not in initial['stages'][0]['experiment']


@pytest.mark.asyncio
async def test_unplanned_builder_output_recovery_survives_reads_until_a_plan_is_committed():
    from oaw_atomsculptor.model_recovery import _project_action
    from test_execution_actions import declarations

    e, native_calls, _ = await setup(with_plan=False)
    role = "structure_builder"
    names = {"run_modelling_step", "run_skill_script", "read_skills", "finish_task", "advance_modelling_stage"}
    req = request(names)
    prepare(e, req)
    bindings = NS(types=types)
    assert _project_action(req, e, role, bindings, recovering_output=False) is req
    assert e.claim_output_recovery(role)
    await tool(e, "read_skills", {"ids": ["structure_inspect"]}, {"title": "Structure inspection"})
    after_read = request(names)
    prepare(e, after_read)
    projected = _project_action(after_read, e, role, bindings, recovering_output=False)
    assert projected.contents[-1].parts[0].text.startswith("HOST INITIAL ACTION RECOVERY")
    decl = next(d for t in projected.config.tools for d in t.function_declarations if d.name == "run_modelling_step")
    assert e.workflow.plan is None
    assert "HOST initial_plan_required" in decl.parameters_json_schema["properties"]["initial_plan"]["description"]
    assert "advance_modelling_stage" not in declarations(projected)
    assert not e.claim_output_recovery(role) and not native_calls
    e.actions.sandbox_states["box"] = "ready"
    await activate(e, delivery="report")
    after_plan = request(names)
    prepare(e, after_plan)
    assert _project_action(after_plan, e, role, bindings, recovering_output=False) is after_plan


@pytest.mark.asyncio
async def test_unsigned_execution_retry_focuses_real_unstructured_diagnostics_and_prior_file():
    from oaw_atomsculptor.model_recovery import _project_action

    diagnostic = "Expected 32 lattice sites; observed 631 after deduplication."
    e, native_calls, run = await setup(stdout=diagnostic)
    e.actions.sandbox_states["box"] = "ready"
    await run()
    e.artifact_handoffs[("box", "candidate.extxyz")] = {"path": "candidate.extxyz", "sandbox": "box",
        "command_id": "prior-command", "execution_sequence": 0, "candidate_eligible": False}
    e.artifact_handoffs[("other-box", "other.extxyz")] = {"path": "other.extxyz", "sandbox": "other-box"}
    e.measurement_reports[0] = {"constraints": [{"name": "no_overlap", "passed": False}]}
    req = request({"advance_modelling_stage", "read_tool_result", "finish_task"})
    history = types.Content(role="user", parts=[types.Part.from_text(text="Previous discussion " * 650)])
    req.contents.append(history)
    prepare(e, req)
    assert e.claim_output_recovery("structure_builder")
    bindings = NS(types=types)
    focused = _project_action(req, e, "structure_builder", bindings, recovering_output=True)
    assert len(focused.contents) == 2 and focused.contents[0].parts[0].text.endswith(e.original_request)
    facts = json.loads(focused.contents[-1].parts[0].text.splitlines()[1])
    assert facts["stdout_preview"] == diagnostic
    assert facts["measurement_kind"] is None
    assert facts["command_result_reference"]["arguments"]["operation_id"] == "native-op"
    assert facts["confirmed_artifact_paths"] == []
    saved, = facts["retained_artifacts"]
    assert saved["path"] == "candidate.extxyz" and saved["command_id"] == "prior-command"
    assert saved["producer_failed_checks"] == ["no_overlap"] and saved["candidate_eligible"] is False
    assert facts["stage_checks"] == e.workflow.plan[e.workflow.index]["checks"]
    followup = _project_action(req, e, "structure_builder", bindings, recovering_output=False)
    assert followup.contents[0].parts[0].text.endswith(e.original_request)
    assert history not in followup.contents
    assert len(native_calls) == 2


@pytest.mark.asyncio
async def test_recovered_read_pages_survive_without_reintroducing_construction_history():
    from oaw_atomsculptor.model_recovery import _project_action
    e, _, run = await setup()
    e.actions.sandbox_states["box"] = "ready"
    await run()
    assert e.claim_output_recovery("structure_builder")
    req = request({"advance_modelling_stage", "read_tool_result", "finish_task"})
    prepare(e, req)
    for name, call_id in [("run_modelling_step", "old"), ("read_tool_result", "one"), ("read_tool_result", "two")]:
        req.contents.extend([
            types.Content(role="model", parts=[types.Part(text="previous derivation", thought=True),
                types.Part(function_call=types.FunctionCall(name=name, id=call_id, args={}))]),
            types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
                name=name, id=call_id, response={"value": call_id}))])])
    req.contents.extend([
        types.Content(role="model", parts=[types.Part(function_call=types.FunctionCall(
            name="patch_modelling_step", id="rejected", args={}))]),
        types.Content(role="user", parts=[types.Part(function_response=types.FunctionResponse(
            name="patch_modelling_step", id="rejected", response={"error": {"command_dispatched": False}}))])])
    focused = _project_action(req, e, "structure_builder", NS(types=types), recovering_output=False)
    assert [p.function_response.id for c in focused.contents for p in c.parts if p.function_response] == ["one", "two"]
    assert "previous derivation" not in str(focused.contents)
    assert e.original_request in focused.contents[0].parts[0].text


@pytest.mark.asyncio
async def test_exhausted_planner_keeps_review_facts_and_only_advertises_submission():
    from oaw_atomsculptor.model_recovery import _project_action
    e, _, _ = await setup(with_plan=False)
    assert e.claim_output_recovery("planner")
    req = request({"read_skills", "finish_task"})
    req.contents = [types.Content(role="user", parts=[types.Part(text="Original plan constraints")])]
    focused = _project_action(req, e, "planner", NS(types=types), recovering_output=False)
    assert [d.name for t in focused.config.tools for d in t.function_declarations] == ["finish_task"]
    assert req.contents[0] == focused.contents[0]
    assert len(req.config.tools[0].function_declarations) == 2


@pytest.mark.asyncio
async def test_nested_explicit_next_action_supplies_step_fields_before_hooks_and_sdk_defaults():
    from oaw_atomsculptor.execution_steps import normalize_repair_arguments
    action = dict(artifact='next.py', question='What changed?', method='Measure saved input',
                  expected_output='Print observed count', stop_condition='After this measurement')
    e, calls, run = await setup()
    await run()
    assessment = prior(e, next_experiment=action)
    req = request({'run_modelling_step', 'finish_task'})
    prepare(e, req)
    declaration = next(d for t in req.config.tools for d in t.function_declarations if d.name == 'run_modelling_step')
    schema = declaration.parameters_json_schema
    assert not set(('question', 'expected_output', 'stop_condition')) & set(schema['required'])
    assert 'Optional' in schema['properties']['question']['description']
    args = dict(sandbox='box', script_path='next.py', source="print('next')", previous_assessment=assessment)
    hooks = e.tool_callbacks('structure_builder')
    assert await hooks['before_tool_callback'](NS(name='run_modelling_step'), args,
        NS(function_call_id='nested-action')) is None
    assert {k: args[k] for k in ('question', 'expected_output', 'stop_condition')} == {
        k: action[k] for k in ('question', 'expected_output', 'stop_condition')}
    assert args['previous_assessment']['next_experiment'] == action
    # The real SDK function receives omitted optional fields as None.
    result = await run.typed(sandbox='box', script_path='next.py', source="print('next')",
                             previous_assessment=assessment, tool_context=NS(function_call_id='nested-action'))
    assert result['ok'] and len(calls) == 4, result
    assert e.workflow.pending_experiment is None  # consumed by the finished next action
    assert e.experiment_history[0]['next_experiment'] == action
    assert e.latest_experiment().path == 'next.py'
    assert e.experiment_history[0]['outcome'] == 'continue'
    conflicting = dict(args, question='A different question')
    moves, rejected = normalize_repair_arguments('run_modelling_step', conflicting)
    assert rejected is None and moves
    assert conflicting['question'] == action['question']  # one canonical experiment description
    different = dict(sandbox='box', script_path='other.py', previous_assessment=assessment)
    moves, rejected = normalize_repair_arguments('run_modelling_step', different)
    assert not moves and rejected is None and 'question' not in different


@pytest.mark.asyncio
async def test_new_script_executes_without_descriptive_fields():
    e, calls, run = await setup()
    result = await run.typed(sandbox='box', script_path='step.py', source="print('actual measurement')",
                             tool_context=NS(function_call_id='optional-description'))
    assert result['ok'] and len(calls) == 2
    assert result['step']['state'] == 'finished'
    assert not e.workflow.checkpoints and not e.imports

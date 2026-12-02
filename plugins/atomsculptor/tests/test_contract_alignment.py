"""Final provider declarations and scoped evidence handoffs, without model calls."""
import json
import pytest
from google.genai import types
from backend.agents.context import ContextBudget
from backend.agents.request_window import RequestWindow
from backend.tests.test_invocation_logs import native as native
from oaw_atomsculptor.tool_catalog import prepare_provider_request
from oaw_atomsculptor.execution_steps import source_reader_function
from test_execution_steps import setup, prior
from test_execution_actions import prepare, request, declarations


@pytest.mark.asyncio
async def test_final_provider_retains_live_tool_projection():
    e, calls, run = await setup()
    names = {"run_modelling_step", "patch_modelling_step", "rewrite_modelling_step", "rerun_modelling_step",
             "read_modelling_source", "write_sandbox_text_file", "execute_command", "finish_task", "advance_modelling_stage"}
    for phase in (0, 1, 2, 3):
        e.workflow.index = phase
        req = request(names)
        prepare(e, req)
        advertised = declarations(req)
        outbound = prepare_provider_request(e, "structure_builder", req.model_copy(deep=True))
        assert declarations(outbound) == advertised
        assert declarations(outbound) <= e.actions.allowed
        # A narrower request recovery must not regain a forbidden tool either.
        for t in req.config.tools:
            t.function_declarations = [d for d in t.function_declarations if d.name == "finish_task"]
        assert declarations(prepare_provider_request(e, "structure_builder", req)) == {"finish_task"}


@pytest.mark.asyncio
async def test_combined_source_selector_has_same_recovery_as_single_symbol():
    e, calls, run = await setup()
    await run(source="def actual():\n    return 42\nclass A:\n    def shared(self): pass\nclass B:\n    def shared(self): pass\n")
    read = source_reader_function(e)
    for symbol in ("imagined", "shared"):
        single = await read("box", "step.py", symbol=symbol)
        combined = await read("box", "step.py", symbol=symbol, query="42")
        assert combined == single
        assert "actual" in combined["error"]["available_symbols"]
        assert "omit symbol" in combined["error"]["message"]
    assert (await read("box", "step.py", query="42"))["ok"]
    e.script_sources[("box", "step.py")] = "def broken("
    assert (await read("box", "step.py", symbol="broken", query="42"))["error"]["version"]


@pytest.mark.asyncio
async def test_file_handoff_issues_only_observed_result_with_native_pointer(native):
    e, _, _ = await setup()
    logs = native[-1].invocations
    e.trace.invocations = logs
    window = RequestWindow(ContextBudget(100000, 512), e.trace, "atom_sculptor")
    e.trace.context_windows["atom_sculptor"] = window
    e._context_role = "atom_sculptor"
    identity = logs.start_tool("structure_builder", "read-summary", 0, "read_sandbox_file",
                               {"sandbox": "box", "path": "summary.json", "offset": 8, "limit": 3})
    logs.finish_tool(identity, {"text": "abc", "offset": 8, "next_offset": 11})
    secret = logs.start_tool("structure_builder", "unshared", 0, "private", {})
    logs.finish_tool(secret, {"text": "private"})
    saved, = e.saved_file_receipts()
    ref = saved["result_reference"]
    assert "read_invocation_id" not in saved
    assert ref["pointer"] == "/text" and ref["invocation_id"] == identity
    assert saved["observed_file_window"]["next_offset"] == 11
    value = await window.read_tool_result(identity, pointer=ref["pointer"])
    assert value["text"] == "abc" and "error" not in value
    assert (await window.read_tool_result(secret))["error"]["code"] == "permission_denied"
    window.set_scope("another-delegation")
    assert (await window.read_tool_result(identity))["error"]["code"] == "permission_denied"
    e.trace.context_windows.clear()
    assert "result_reference" not in e.saved_file_receipts()[0]


@pytest.mark.asyncio
async def test_delegation_deduplicates_original_but_keeps_correction():
    e, _, _ = await setup()
    original = e.original_request
    correction = "Use stage=observe and outcome=ready for the existing result."
    part = types.Part(function_call=types.FunctionCall(name="structure_builder", args={"request": original + "\n" + correction}))
    assert e.workflow.accept_delegations(e, "atom_sculptor", [part]) is None
    text = part.function_call.args["request"]
    guidance = json.loads(text.split("COORDINATOR GUIDANCE (suggestion, not new user requirements or verified evidence):\n")[1].splitlines()[0])
    assert guidance == correction and text.startswith(original)
    embedded = types.Part(function_call=types.FunctionCall(name="structure_builder", args={"request": "Keep quoted detail: " + original + " suffix"}))
    assert e.workflow.accept_delegations(e, "atom_sculptor", [embedded]) is None
    assert "Keep quoted detail: " + original + " suffix" in json.loads(embedded.function_call.args["request"].split(
        "COORDINATOR GUIDANCE (suggestion, not new user requirements or verified evidence):\n")[1].splitlines()[0])
    plain = types.Part(function_call=types.FunctionCall(name="structure_builder", args={"request": original}))
    assert e.workflow.accept_delegations(e, "atom_sculptor", [plain]) is None
    assert "COORDINATOR GUIDANCE" not in plain.function_call.args["request"]
    signed = types.Part(function_call=types.FunctionCall(name="structure_builder", args={"request": original}), thought_signature=b"signed")
    e.workflow.accept_delegations(e, "atom_sculptor", [signed])
    assert signed.function_call.args["request"] == original


@pytest.mark.asyncio
async def test_missing_candidate_does_not_recommend_empty_validation():
    e, _, run = await setup()
    await run()
    await run(script_path="build.py", previous_assessment=prior(e, outcome="ready", complete_stage=True))
    e.workflow.delivery = "document"
    assert e.workflow.advance(e, "observe", outcome="ready")["ok"]
    rejected = e.workflow.experiment_checkpoint(e, "build", "box", "build.py", "")
    assert rejected["error"]["code"] == "requirement_artifact"
    assert rejected["error"]["artifact_paths"] == []
    assert "no candidate to validate" in rejected["error"]["message"]

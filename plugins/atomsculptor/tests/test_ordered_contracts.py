"""Declaration ordering through the real ADK adapter and retained-action repair."""
from copy import deepcopy
import pytest
from google.genai import types
from google.adk.models.lite_llm import _function_declaration_to_tool_param
from oaw_atomsculptor.tool_catalog import canonical_tools, phase_tools
from oaw_atomsculptor.execution_steps import STEP_TOOL_MODES
from test_execution_actions import prepare, request
from test_typed_execution import native_sdk_fixture, COMMON
from types import SimpleNamespace as NS
from oaw_atomsculptor.execution_steps import STEP_FIELDS

@pytest.mark.asyncio
async def test_adapter_keeps_selector_order_and_initial_plan_state():
    e,files,calls,invoke=await native_sdk_fixture()
    catalog=canonical_tools('structure_builder',[types.Tool(function_declarations=[
        types.FunctionDeclaration(name=n) for n in ['advance_modelling_stage',*STEP_TOOL_MODES]])])
    for index in range(len(e.workflow.plan)+1):
        e.workflow.index=index
        for tool in phase_tools(e,'structure_builder',catalog):
            for decl in tool.function_declarations:
                schema=_function_declaration_to_tool_param(decl)['function']['parameters']
                keys=list(schema['properties'])
                if decl.name=='advance_modelling_stage':
                    assert keys[:8]==['stage','outcome','sandbox','script_path','structure_path','target','reason','next_experiment']
                    assert ('requirement_updates' in keys)==(e.workflow.current in {'deliver','complete'})
                    if 'requirement_updates' in keys:assert keys[-1]=='requirement_updates'
                else:
                    assert keys[:2]==['sandbox','script_path']
                    required=set(schema['required'])
                    assert max(keys.index(k) for k in required)<min((keys.index(k) for k in keys if k not in required and k not in {'sandbox','script_path'}),default=len(keys))
                    assert 'initial_plan' not in keys
    e.workflow.plan=None;e.workflow.index=0
    decl=next(d for t in phase_tools(e,'structure_builder',catalog) for d in t.function_declarations if d.name=='run_modelling_step')
    schema=_function_declaration_to_tool_param(decl)['function']['parameters']
    assert 'initial_plan' in schema['required'] and 'previous_assessment' not in schema['properties']

@pytest.mark.asyncio
async def test_committed_plan_extra_field_recovers_retained_code_without_assessment():
    e,files,calls,invoke=await native_sdk_fixture()
    bad=await invoke('run_modelling_step',dict(COMMON,source='print(1)',initial_plan=deepcopy(e.workflow.snapshot())))
    err=bad['error'];rec=err['recovery']
    assert err['remove_fields']==['initial_plan'] and rec['rejected_fields']==['initial_plan']
    assert rec['removed_fields']==['initial_plan'] and 'no source/edits need resending' in rec['next_action']
    prepare(e,request({'run_modelling_step','resume_modelling_step','finish_task','advance_modelling_stage'}))
    assert 'already cleaned retained action' in e.actions.last_action
    assert not files and not calls
    result=await invoke('resume_modelling_step',{'subtask_id':rec['subtask_id'],'script_path':rec['actual_script_path']})
    assert result['ok'] and files['probe.py']=='print(1)' and len(calls)==2

@pytest.mark.asyncio
async def test_run_argument_errors_use_one_full_window_then_native_handoff():
    e,files,calls,invoke=await native_sdk_fixture()
    for i in range(e.limits.repeated_error_limit):
        result=await invoke('run_modelling_step',dict(COMMON,initial_plan={'dummy':i}))
        assert not e.block_reason and not calls and not files
        if i<e.limits.repeated_error_limit-1:assert not e.__dict__.get('_protocol_handoff')
        for row in e._rejected_actions.values():row['feedback_offered']=True
    assert e._protocol_handoff['tool']=='run_modelling_step'

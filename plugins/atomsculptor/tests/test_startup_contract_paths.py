"""Native preparation facts, honest recovery guidance and conservative formatting."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace as NS
import numpy as np
import pytest
from google.genai import types
from google.adk.tools.function_tool import FunctionTool
from backend.agents.models import ScopedToolDefinition
from oaw_atomsculptor.delivery import run_delivery_step, validation_step_function, delivery_step_function
from oaw_atomsculptor.model_recovery import _project_action
from oaw_atomsculptor.modelling_io import emit_checks
from oaw_atomsculptor.patch_preview import preview_python_patch
from oaw_atomsculptor.structure import StructureDocument, readback_document_contract
from oaw_atomsculptor.workflow import validate_plan
from test_execution_actions import request, declarations, prepare as prepare
from test_execution_steps import setup, prior
from test_workflow import evidence, tool, PLAN
from test_optimization_paths import delivery_setup
from oaw_atomsculptor.workflow import PLAN_RESULT_SCHEMA


@pytest.mark.asyncio
@pytest.mark.parametrize('state',['ready','stopped'])
async def test_initial_native_inspection_preserves_the_original_task_and_real_target(state):
    e=evidence();calls=[]
    defs=[ScopedToolDefinition('operation:inspect_sandbox','native_inspect','Inspect',input_schema={
        'properties':{'sandbox':{'enum':['box']},'history_limit':{'type':'integer'}}})]
    e.configure_tools(defs)
    async def invoke(cap,a):
        calls.append((cap,a));return {'state':state,'python_environment':{'ready':True},'task_workspace':{'directory':'N1'}}
    await e.inspect_initial_sandbox(defs,invoke,asyncio.Event())
    assert calls==[('operation:inspect_sandbox',{'sandbox':'box','history_limit':0})]
    assert e.actions.sandbox_states=={'box':state} and e.sandbox_environments['box']['ready']
    assert e.actions.snapshot()['sandbox_contexts']['box']['task_workspace']=={'directory':'N1'}
    req=request({'inspect_sandbox','start_sandbox','run_modelling_step','finish_task'})
    for d in req.config.tools[0].function_declarations:
        if d.name in {'inspect_sandbox','start_sandbox'}:d.parameters_json_schema={'properties':{'sandbox':{'enum':['box']}}}
    req.config.system_instruction='Perform the original modelling task'
    req.contents=[types.Content(role='user',parts=[types.Part(text=e.original_request)])]
    projected=_project_action(req,e,'structure_builder',NS(types=types),recovering_output=False)
    assert projected.config.system_instruction==req.config.system_instruction
    assert projected.contents[0]==req.contents[0]
    if state=='ready':assert 'run_modelling_step' in declarations(projected)
    else:
        assert declarations(projected)=={'start_sandbox','finish_task'}
        assert 'continue the same original task' in projected.contents[-1].parts[0].text


@pytest.mark.asyncio
async def test_initial_inspection_does_not_select_an_ambiguous_or_revoked_sandbox():
    e=evidence();calls=[]
    defs=[ScopedToolDefinition('operation:inspect_sandbox:'+box,'inspect_'+box,'Inspect',input_schema={
        'properties':{'sandbox':{'enum':[box]}}}) for box in ['one','two']]
    # Real semantics are configured just as the native registry would provide them.
    e.tool_semantics={d.name:'inspect_sandbox' for d in defs}
    async def invoke(cap,a):calls.append(a);return {'error':{'code':'permission_denied','message':'revoked'}}
    await e.inspect_initial_sandbox(defs,invoke,asyncio.Event())
    assert not calls and not e.actions.sandbox_states
    await e.inspect_initial_sandbox(defs[:1],invoke,asyncio.Event())
    assert len(calls)==1 and not e.actions.sandbox_states


@pytest.mark.asyncio
async def test_ready_initial_false_closeout_gets_one_correction_real_blockers_still_close():
    e=evidence();defs=[ScopedToolDefinition('operation:'+n,n,'Native') for n in ['execute_command','write_sandbox_text_file']]
    e.configure_tools(defs);e.actions.sandbox_states['box']='ready'
    args={'result':{'status':'blocked','reason':'No execution tools'}}
    rejected=await tool(e,'finish_task',deepcopy(args),'Task completed.')
    assert rejected['error']['code']=='initial_plan_required' and not e.workflow.builder_closed
    assert rejected['error']['available_actions']==['run_modelling_step']
    assert await tool(e,'finish_task',{'result':{'status':'blocked','reason':'The required input file was not supplied'}},'Task completed.')=='Task completed.'
    assert e.workflow.builder_closed
    assert e.workflow.before_delegation('structure_builder') is None
    assert not e.workflow.builder_closed
    e.workflow._initial_closeout_feedback_sent=False
    e.sandbox_environments['box']={'dependencies':{'state':'failed','error':'unavailable'}}
    assert e.workflow.before_tool('structure_builder','finish_task',deepcopy(args),e) is None


def test_optional_initial_pbc_and_plan_diagnostics_preserve_existing_commitments():
    p=deepcopy(PLAN);p['stages'][1]['expected_pbc']=None
    parsed,issues=validate_plan(p);assert parsed and not issues
    e=evidence();e.workflow.plan=deepcopy(PLAN['stages']);e.workflow.plan[1]['expected_pbc']='TTF';e.workflow.index=1;e.workflow.plan_revision=1
    merged,issues=e.workflow.merge_plan_revision({'status':'planned','plan_revision':1,'stages':[{'id':'build','expected_pbc':None}]})
    assert not issues and merged['stages'][1]['expected_pbc']=='TTF'
    p=deepcopy(PLAN);del p['stages'][0]['id']
    assert any(x['field']=='result.stages[0].id' for x in validate_plan(p)[1])


@pytest.mark.asyncio
async def test_empty_repeat_purpose_is_omitted_without_an_extra_delivery_round():
    e,defs,invoke,stopped,calls=await delivery_setup()
    result=await run_delivery_step(e,defs,invoke,stopped,call_id='delivery',sandbox='box',skill='skill',structure_path='cnt.extxyz',target='structure',repeat_purpose='  ')
    assert result['ok'] and [n for n,a in calls].count('import_atom_structure_file')==1


@pytest.mark.asyncio
async def test_independently_valid_but_ineligible_file_is_not_promised_reselection():
    e,defs,native,stopped,calls=await delivery_setup()
    from test_candidate_first_workflow import candidate_report
    from oaw_atomsculptor.measurements import parse_measurements
    from test_measurement_handoffs import record
    measured,issues=parse_measurements(record(**candidate_report(e)))
    assert not issues
    seq=e.workflow.checkpoints[-1]["execution_sequence"]
    e.measurement_reports[seq]=measured
    e.artifact_handoffs[('box','cnt.extxyz')]={**measured['artifacts'][0],'sandbox':'box','execution_sequence':seq,'candidate_eligible':True}
    # The production and scientific selection identities are distinct.
    e.artifact_handoffs[('box','unbound.extxyz')]={'path':'unbound.extxyz','sandbox':'box','execution_sequence':0,'candidate_eligible':False}
    async def invoke(cap,a):
        if cap=='operation:run_skill_script':return {'command_id':'validate','exit_code':0,'stdout':json.dumps({'passed':True,'file':'unbound.extxyz'})}
        return await native(cap,a)
    fn=validation_step_function(e,defs,invoke,stopped)
    result=await fn(sandbox='box',skill='skill',structure_path='unbound.extxyz')
    assert result['ok'] and not result['selection']['eligible']
    assert 'File validation alone' in result['next_action']
    assert 'Retry advance_modelling_stage' not in result['next_action']
    rejected=e.workflow.advance(e,'refine',sandbox='box',structure_path='unbound.extxyz',reason='select')
    assert rejected['error']['code']==result['selection']['reason']=='requirement_evidence'


def test_checker_serialization_and_document_contract_do_not_invent_scientific_facts(capsys):
    emit_checks(checks={'condition':np.bool_(False)},values={'x':np.array([1,2]),'n':np.int64(2)})
    data=json.loads(capsys.readouterr().out)
    assert data=={'checks':{'condition':False},'values':{'x':[1,2],'n':2}}
    with pytest.raises(ValueError):emit_checks(checks={'condition':1})
    with pytest.raises(ValueError):emit_checks(checks={'condition':True},values={'bad':np.nan})
    contract=readback_document_contract()
    assert contract['document_fields']==list(StructureDocument.model_fields) and 'revision' not in contract['document_fields']
    assert {'symbol','x','y','z'} <= set(contract['atoms']['fields'])
    fn=delivery_step_function(None,[],None,None)
    assert 'format_version' in FunctionTool(fn)._get_declaration().description
    assert 'Not a document field' in fn.__doc__


@pytest.mark.asyncio
async def test_uniform_indent_patch_is_normalized_then_written_exactly_by_native_tool():
    e,calls,run=await setup()
    src='def summary():\n    data = {\n        "cutoff": 3.1,\n    }\n    return data\n'
    assert (await run(source=src))['ok']
    result=await run(action_mode='patch',source='',previous_assessment=prior(e),edits=[{
        'old':'            "cutoff": 3.1,','new':'            "cutoff": 3.1,\n            "method": "pairs",'}])
    assert result['ok'],result
    assert result['step']['patch_normalization'][0]['indent_delta']==-4
    assert calls[2][1]['edits'][0]['old']=='        "cutoff": 3.1,'
    assert '        "method": "pairs",' in e.script_sources[('box','step.py')]


@pytest.mark.parametrize('source,old,new',[
    ('def f():\n    x = 1\n    return x\n\ndef g():\n    x = 1\n    return x\n','        x = 1','        x = 2'),
    ('s = """start\n    payload\nend"""\n','        payload','        changed'),
    ('try:\n    x=1\nexcept Exception:\n        x=2\n','try:\n    x=1\nexcept Exception:\n    x=2','try:\n    x=3\nexcept Exception:\n    x=4'),
    ('fn(ok_bonds, reason="bad",\n   regions=["one"])\n','   reason="bad",\n   regions=["one"])','   reason="new",\n   regions=["one"])'),
])
def test_ambiguous_string_suite_and_midline_differences_only_return_local_diagnostics(source,old,new):
    edits,notes,issue=preview_python_patch(source,[{'old':old,'new':new}])
    assert issue and edits is None and not notes
    assert issue['edit_index']==1

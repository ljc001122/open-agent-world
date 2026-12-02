"""Actual outbound recovery routes, native termination, and declaration lifecycle."""
from copy import deepcopy
from types import SimpleNamespace as NS
import pytest
from google.genai import types
from oaw_atomsculptor.model_recovery import _project_action
from oaw_atomsculptor.delivery import run_delivery_step
from test_typed_execution import native_sdk_fixture
from test_execution_steps import setup, prior
from test_execution_actions import prepare, request, declarations
from test_workflow import tool
from test_subtask_lifecycle import ACTION
from test_optimization_paths import delivery_setup
import json


@pytest.mark.asyncio
async def test_missing_receipt_routes_survive_actual_wire_projection_with_task_history():
    e,files,calls,invoke=await native_sdk_fixture()
    e.workflow.pending_experiment=None
    refused=await invoke('run_modelling_step',dict(sandbox='box',script_path='diagnostic.py',source='print(1)',input_artifacts=[{'path':'data.json'}]))
    names={'resume_modelling_step','finish_task','read_sandbox_file','advance_modelling_stage'}
    from backend.agents.models import ScopedToolDefinition
    e.configure_tools([ScopedToolDefinition('operation:'+n,n,'Authorized native tool') for n in names])
    req=request(names);req.config.system_instruction='Original modelling task and permissions'
    req.contents=[types.Content(role='user',parts=[types.Part(text='Retain this task and prior observations')])]
    prepare(e,req)
    wire=_project_action(req,e,'structure_builder',NS(types=types),recovering_output=False)
    assert {'read_sandbox_file','resume_modelling_step','advance_modelling_stage'} <= declarations(wire)
    assert 'Original modelling task' in wire.config.system_instruction
    assert 'Retain this task' in wire.model_dump_json()
    retry={'subtask_id':refused['error']['recovery']['subtask_id'],'script_path':'diagnostic.py','corrections':{'input_artifacts':[]}}
    assert (await invoke('resume_modelling_step',retry))['ok']
    assert files['diagnostic.py']=='print(1)' and len(calls)==2


@pytest.mark.asyncio
async def test_confirmed_code_failure_allows_a_different_diagnostic_and_keeps_failed_receipt():
    e,calls,run=await setup(exit_code=1)
    await run();failed=e.latest_experiment();sequence=failed.execution_sequence
    diagnostic=await run(script_path='diagnostic.py',source="print('API probe')",previous_assessment=prior(e))
    assert diagnostic['step']['script_path']=='diagnostic.py' and len(calls)==4
    assert e.execution_receipts[sequence]['script_path']=='step.py'
    assert failed.exit_code==1 and not e.workflow.checkpoints


@pytest.mark.asyncio
async def test_feedback_is_only_confirmed_for_latest_rejection_in_actual_reachable_request():
    e,_,_=await setup()
    def refusal(code):return {'error':{'code':code,'kind':'step_contract','command_dispatched':False}}
    e.record_rejection('structure_builder','run_modelling_step',{},refusal('old_error'))
    e.record_rejection('structure_builder','resume_modelling_step',{},refusal('input_error'))
    req=request({'finish_task'});req.contents=[types.Content(role='user',parts=[types.Part(text='input_error')])]
    e.mark_rejection_feedback('structure_builder',req)
    assert not any(r['feedback_offered'] for r in e._rejected_actions.values())
    req=request({'read_sandbox_file'});req.contents=[types.Content(role='user',parts=[types.Part(text='input_error')])]
    e.mark_rejection_feedback('structure_builder',req)
    rows=list(e._rejected_actions.values())
    assert not rows[0]['feedback_offered'] and rows[1]['feedback_offered']


@pytest.mark.asyncio
async def test_new_script_cannot_inherit_itself_as_input_and_reports_the_real_field():
    e,files,calls,invoke=await native_sdk_fixture()
    e.workflow.schedule_experiment({**ACTION,'input_paths':['next.py']},origin='assessment')
    result=await invoke('run_modelling_step',dict(sandbox='box',script_path='next.py',source='print(1)'))
    assert result['error']['code']=='step_inputs' and result['error']['fields']==['input_artifacts']
    assert result['error']['self_input_path']=='next.py' and not files and not calls


@pytest.mark.asyncio
async def test_confirmed_timeout_with_empty_output_reports_unknown_measurements_not_facts():
    e,calls,run=await setup(exit_code=-9)
    await run();latest=e.latest_experiment()
    e.execution_receipts[latest.execution_sequence].update(timed_out=True,stdout='',stderr='')
    text,allowed=e.actions.next_action(e)
    assert 'No stdout/stderr was captured' in text and 'unknown' in text
    assert 'Use returned facts' not in text and 'read_sandbox_file' in allowed


@pytest.mark.asyncio
@pytest.mark.parametrize('classification', ['pending_document_readback','derived_check_error','limitation'])
async def test_explicit_declaration_correction_preserves_history_and_native_confirmation(classification):
    e,defs,invoke,stopped,calls=await delivery_setup()
    build=next(r for r in e.workflow.checkpoints if r['stage']=='build')
    statement='A saved model statement, not a new requirement'
    build['unmet_original_requirements']=[statement]
    before=deepcopy(build)
    result=await run_delivery_step(e,defs,invoke,stopped,call_id='deliver',sandbox='box',skill='skill',structure_path='cnt.extxyz',target='structure')
    assert result['scientific_acceptance']['status']=='partial'
    args=dict(stage='refine',reason='Classify against actual source and native delivery',requirement_updates=[{'statement':statement,'classification':classification,'reason':'Explicit correction of my earlier report'}])
    corrected=e.workflow.advance(e,**args)
    assert corrected['ok'] and statement not in corrected['scientific_acceptance'].get('unmet_original_requirements',[])
    assert build['unmet_original_requirements']==before['unmet_original_requirements']
    assert build['requirement_annotation_history'] and e.confirmed['structure']==result['revision']
    assert e.workflow.advance(e,**args)['error']['code']=='unchanged_requirement_classification'
    if classification=='pending_document_readback':
        assert build['requirement_annotations'][statement]['resolved_by']['source']=='native confirmed document'
    req=request({'advance_modelling_stage','finish_task'});prepare(e,req)
    assert 'advance_modelling_stage' in declarations(req)
    schema=next(d.parameters_json_schema for t in req.config.tools for d in t.function_declarations if d.name=='advance_modelling_stage')
    from jsonschema import validate
    validate(args,schema)


@pytest.mark.asyncio
async def test_pending_delivery_declaration_stays_unmet_until_native_readback_and_cannot_edit_requirements():
    e,defs,invoke,stopped,_=await delivery_setup()
    build=next(r for r in e.workflow.checkpoints if r['stage']=='build');build['unmet_original_requirements']=['Delivery pending']
    result=e.workflow.advance(e,'refine',reason='Classify pending stage',requirement_updates=[{'statement':'Delivery pending','classification':'pending_document_readback','reason':'Await native delivery'}])
    assert result['ok'] and result['scientific_acceptance']['status']=='partial'
    invalid=e.workflow.advance(e,'refine',reason='Invent a different clause',requirement_updates=[{'statement':'new requirement','classification':'limitation','reason':'No'}])
    assert invalid['error']['code']=='requirement_correction'
    assert build['unmet_original_requirements']==['Delivery pending']
    delivered=await run_delivery_step(e,defs,invoke,stopped,call_id='deliver',sandbox='box',skill='skill',structure_path='cnt.extxyz',target='structure')
    assert delivered['ok'] and 'Delivery pending' not in delivered['scientific_acceptance'].get('unmet_original_requirements',[])
    assert build['requirement_annotations']['Delivery pending']['resolved_by']['revision']==delivered['revision']


@pytest.mark.asyncio
async def test_supporting_checker_keeps_construction_as_latest_experiment_and_records_command():
    from test_measurement_handoffs import record, artifact
    e,_,run=await setup(stdout=record(kind='candidate',measurement_revision='candidate-1',coverage={'sample':30},constraints=[{'name':'sample constructed','passed':True,'regions':['sample']}],artifacts=[artifact()]))
    await run();producer=e.latest_experiment();original=producer.execution_sequence
    assert e.workflow.assess_previous(e,prior(e))['ok']
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'check.py','content':'print(1)'},{'written':8})
    res=await tool(e,'execute_command',{'sandbox':'box','argv':['python3','check.py']},{'exit_code':0,'command_id':'check','stdout':'{"checks":{"saved_file":true}}'})
    assert res['exit_code']==0 and e.latest_experiment() is producer
    assert e.execution_sequence==original+1 and e.execution_receipts[e.execution_sequence]['purpose']=='supporting_check'
    assert e.execution_receipts[e.execution_sequence]['command_id']=='check'
    assert e.closeout_checkpoint('interrupted after supporting check')['repair_source']['script_path']=='step.py'


@pytest.mark.asyncio
async def test_declaration_reclassification_cannot_clear_failed_scientific_evidence():
    e,_,_,_,_=await delivery_setup()
    build=next(r for r in e.workflow.checkpoints if r['stage']=='build')
    build['unmet_original_requirements']=['A mistaken limitation classification']
    e.workflow.quoted_requirements={'hard-check':'Actual original requirement'}
    build['candidate_requirement_evidence']=[{'id':'hard-check','status':'reported_fail'}]
    result=e.workflow.advance(e,'refine',reason='Correct this report field only',requirement_updates=[{
        'statement':'A mistaken limitation classification','classification':'limitation','reason':'Method note'}])
    assert result['ok'] and result['scientific_acceptance']['status']=='partial'
    assert result['scientific_acceptance']['requirements'][0]['status']=='reported_fail'

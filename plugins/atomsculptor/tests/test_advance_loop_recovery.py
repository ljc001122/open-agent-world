"""Replay malformed advance shapes and recovery that never makes native progress."""
import json
from copy import deepcopy
from types import SimpleNamespace as NS
import pytest
from jsonschema import Draft202012Validator
from oaw_atomsculptor.tool_catalog import prepare_provider_request
from oaw_atomsculptor.execution_steps import normalize_repair_arguments, workflow_argument_error
from test_execution_actions import request, prepare
from test_typed_execution import native_sdk_fixture, COMMON
from test_workflow import tool

UPDATES=[{"statement":"none","classification":"limitation","reason":"placeholder"}]

@pytest.mark.asyncio
async def test_provider_phase_fields_pending_assessment_and_delivery_source_read():
    e,files,calls,invoke=await native_sdk_fixture()
    await invoke('run_modelling_step',dict(COMMON,source='print(1)'))
    names={'run_modelling_step','patch_modelling_step','advance_modelling_stage','read_modelling_source','finish_task'}
    prepare(e,q:=request(names));prepare_provider_request(e,'structure_builder',q)
    schema={d.name:d.parameters_json_schema for t in q.config.tools for d in t.function_declarations}
    assert 'requirement_updates' not in schema['advance_modelling_stage']['properties']
    assert 'previous_assessment' in schema['patch_modelling_step']['required']
    assert not {'question','expected_output','stop_condition'} & schema['patch_modelling_step']['properties'].keys()
    # Reuse the captured catalog across a real phase change. Plugin source reader
    # is not a native graph tool, but its ordinary read authorization still applies.
    e.workflow.index=2
    prepare(e,q:=request(names));prepare_provider_request(e,'structure_builder',q)
    schema={d.name:d.parameters_json_schema for t in q.config.tools for d in t.function_declarations}
    assert 'read_modelling_source' in schema and 'read_modelling_source' in e.actions.allowed
    assert 'requirement_updates' in schema['advance_modelling_stage']['properties']
    Draft202012Validator(schema['advance_modelling_stage']).validate({'stage':'refine','requirement_updates':[],'outcome':'continue','reason':'Correct the assessment'})
    assert 'requirement_updates' in e._role_tool_catalogs['structure_builder'][0].function_declarations[0].parameters_json_schema['properties']

@pytest.mark.asyncio
async def test_observe_placeholder_gets_one_complete_correction_without_assuming_ready():
    e,files,calls,invoke=await native_sdk_fixture()
    await invoke('run_modelling_step',dict(COMMON,source='print(1)'))
    args={'stage':'observe','sandbox':'box','requirement_updates':deepcopy(UPDATES)}
    denied=await tool(e,'advance_modelling_stage',args,{})
    error=denied['error']
    assert error['missing_fields']==['outcome'] and error['remove_fields']==['requirement_updates']
    assert 'requirement_updates' not in error['retry_arguments'] and 'outcome' not in error['retry_arguments']
    assert not e.experiment_observations and len(calls)==2
    corrected={**error['retry_arguments'],'outcome':'ready'}
    assert workflow_argument_error('advance_modelling_stage',corrected,evidence=e) is None
    assert e.workflow.advance(e,**corrected)['ok']
    assert len(calls)==2

@pytest.mark.asyncio
async def test_build_placeholder_is_ignored_but_delivery_classification_is_preserved():
    e,_,_,_=await native_sdk_fixture()
    e.workflow.index=1
    args={'stage':'build','requirement_updates':deepcopy(UPDATES)}
    moves,error=normalize_repair_arguments('advance_modelling_stage',args,evidence=e)
    assert not error and 'requirement_updates' in moves and args=={'stage':'build'}
    # Normalizing does not select a candidate or waive any native checkpoint.
    assert not e.workflow.advance(e,**args)['ok']
    e.workflow.index=2
    args={'stage':'refine','reason':'Actual classification','requirement_updates':deepcopy(UPDATES)}
    before=deepcopy(args)
    assert normalize_repair_arguments('advance_modelling_stage',args,evidence=e)==({},None) and args==before

@pytest.mark.asyncio
async def test_changed_dummy_values_alternating_errors_cross_delegation_and_progress():
    e,_,_,_=await native_sdk_fixture()
    def reject(i):
        code='workflow_arguments' if i%2 else 'requirement_correction'
        e.record_rejection('structure_builder','advance_modelling_stage',
            {'stage':'observe','requirement_updates':[dict(UPDATES[0],reason=str(i))]},
            {'error':{'code':code,'kind':'workflow_state','command_dispatched':False,'message':'Supply outcome'}})
        for row in e._rejected_actions.values():row['feedback_offered']=True
    for i in range(3):reject(i)
    assert e._protocol_handoff and e.block_reason is None
    issue=e._protocol_handoff
    handoff=json.loads(e.protocol_handoff_result('structure_builder','host',issue))
    assert 'Delegate a correction' in handoff['host_handoff']['next_action']
    e._protocol_handoff=None
    # Changed delegation text and changed error text do not create new evidence.
    for i in range(3,6):reject(i)
    assert e.block_reason and 'coordinator recovery' in e.block_reason
    # Native progress gets a fresh failure window, not a permanent blacklist.
    e.block_reason=None;e.execution_sequence+=1
    reject(6)
    assert not e.block_reason and not e._protocol_handoff


@pytest.mark.asyncio
async def test_validated_build_with_extra_classifier_completes_without_refine():
    from test_workflow import evidence, activate, execute, validate
    e=evidence();await activate(e)
    await execute(e,'probe.py',result={'exit_code':0,'stdout':'arc=2.13'})
    assert e.workflow.advance(e,'probe','box','probe.py')['ok']
    await execute(e,'build.py',result={'exit_code':0,'command_id':'b1','stdout':'built'})
    await validate(e,skill='skill-node')
    args={'stage':'build','sandbox':'box','script_path':'build.py',
          'structure_path':'cnt.extxyz','requirement_updates':deepcopy(UPDATES)}
    calls=e.execution_sequence
    callbacks=e.tool_callbacks('structure_builder');context=NS(function_call_id='checkpoint')
    assert await callbacks['before_tool_callback'](NS(name='advance_modelling_stage'),args,context) is None
    result=e.workflow.advance(e,**args)
    await callbacks['after_tool_callback'](NS(name='advance_modelling_stage'),args,context,result)
    assert result['ok'] and e.workflow.current=='deliver' and e.execution_sequence==calls
    assert 'requirement_updates' in result['normalized_arguments']['moved_fields']
    assert not any(c.get('requirement_annotations') for c in e.workflow.checkpoints)

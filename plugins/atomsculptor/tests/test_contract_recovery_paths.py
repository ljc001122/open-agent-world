"""Live contracts, transactional recovery and native delegation handoff regressions."""
import json
from copy import deepcopy
import pytest
from oaw_atomsculptor.tool_catalog import prepare_provider_request
from oaw_atomsculptor.delivery import validation_schema, run_delivery_step, validation_step_function
from oaw_atomsculptor.execution_steps import normalize_repair_arguments
from test_execution_actions import prepare, request
from test_execution_steps import prior
from test_typed_execution import native_sdk_fixture, COMMON
from test_target_recovery import correction
from test_optimization_paths import delivery_setup
from test_workflow import PLAN as PLAN, REQUEST
from types import SimpleNamespace as NS
from google.genai import types
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from backend.agents.models import ScopedToolDefinition
from open_agent_world.plugin_api import AgentConfig, RuntimeModelConnection
from oaw_atomsculptor.runtime import AtomSculptorRuntime


def frame(req):
    return next(json.loads(p.text.split('\n',1)[1]) for c in req.contents for p in c.parts
                if p.text and p.text.startswith('HOST RUN EVIDENCE'))


@pytest.mark.asyncio
async def test_wire_has_validation_names_and_live_assessment_and_allowed_tools():
    e, files, calls, invoke = await native_sdk_fixture()
    assert (await invoke('run_modelling_step',dict(COMMON,source='print(1)')))['ok']
    missing = await invoke('patch_modelling_step',dict(COMMON,edits=[{'old':'1','new':'2'}]))
    assert missing['error']['code']=='experiment_observation_required'
    req=request({'patch_modelling_step','resume_modelling_step','advance_modelling_stage','finish_task',
                 'validate_modelling_artifact','run_delivery_step','request_conversation_turn'})
    prepare(e,req); prepare_provider_request(e,'structure_builder',req)
    declarations={d.name:d.parameters_json_schema for t in req.config.tools for d in t.function_declarations}
    assert 'request_conversation_turn' not in declarations
    assert 'validate_modelling_artifact' not in declarations  # assessment recovery has no validation action
    catalog = {d.name:d.parameters_json_schema for t in e._role_tool_catalogs['structure_builder'] for d in t.function_declarations}
    assert catalog['validate_modelling_artifact']['properties']['checks']==validation_schema()
    assert set(declarations) <= e.actions.allowed
    stage=declarations['advance_modelling_stage']['properties']
    assert {'observe','refine','build','deliver'} <= set(stage['stage']['enum'])
    assert 'COMPLETE' in stage['stage']['description'] and 'correct' in stage['outcome']['description']
    live=frame(req)['execution_action']
    assert live['required_previous_assessment'] is True
    assert {'resume_modelling_step','advance_modelling_stage'} <= set(live['allowed_tools'])
    assert 'patch_modelling_step' not in declarations
    recovery=e.steps.target_recovery(e)
    fixed=await invoke('resume_modelling_step',{**correction(recovery, 'probe.py'), 'corrections':{'previous_assessment':prior(e)}})
    assert fixed['ok'] and files['probe.py']=='print(2)' and len(calls)==4


@pytest.mark.asyncio
async def test_resume_unsaved_patch_target_is_transactional_then_original_path_executes():
    e, files, calls, invoke = await native_sdk_fixture()
    await invoke('run_modelling_step',dict(COMMON,source='print(1)'))
    denied=await invoke('patch_modelling_step',dict(COMMON,edits=[{'old':'1','new':'2'}]))
    assert denied['error']['code']=='experiment_observation_required'
    recovery=e.steps.target_recovery(e)
    retained=deepcopy(e.steps._target_rejection); pending=deepcopy(e.workflow.pending_experiment)
    refused=await invoke('resume_modelling_step',{**correction(recovery,'new.py'), 'corrections':{'previous_assessment':prior(e)}})
    assert refused['error']['code']=='target_recovery_source'
    assert e.steps._target_rejection==retained and e.workflow.pending_experiment==pending
    assert files=={'probe.py':'print(1)'} and len(calls)==2
    fixed=await invoke('resume_modelling_step',{**correction(recovery,'probe.py'), 'corrections':{'previous_assessment':prior(e)}})
    assert fixed['ok'] and files['probe.py']=='print(2)' and len(calls)==4


def test_empty_classifier_does_not_erase_false_or_empty_input_override():
    args={'stage':'refine','outcome':'continue','assumption_invalid':False,'reason':'Correct decision', 'requirement_updates':[]}
    moves,error=normalize_repair_arguments('advance_modelling_stage',args)
    assert error is None and 'requirement_updates' not in args and args['assumption_invalid'] is False
    step={'sandbox':'box','script_path':'new.py','source':'print(1)','input_artifacts':[]}
    normalize_repair_arguments('run_modelling_step',step)
    assert step['input_artifacts']==[]


@pytest.mark.asyncio
async def test_complete_can_validate_reselect_and_deliver_without_reconstruction():
    e, defs, native, stopped, calls=await delivery_setup()
    live={'revision':1}
    async def invoke(cap,a):
        if cap.endswith('run_skill_script') and a['argv'][0]=='validate_structure':
            calls.append(('validation',a));return {'exit_code':0,'command_id':'validate-other','stdout':json.dumps({'passed':True,'file':next(value for value in a['argv'] if isinstance(value,str) and value.endswith('.extxyz'))})}
        if cap.endswith('inspect_atom_structure'):return {'revision':live['revision'],'summary':{'atom_count':80}}
        if cap.endswith('import_atom_structure_file'):
            live['revision']+=1;calls.append(('import',a));return {'revision':live['revision']}
        if cap.endswith('run_skill_script') and a['argv'][0]=='to_atomsculptor_document':
            path=next(value for value in a['argv'] if isinstance(value,str) and value.endswith('.extxyz'))
            calls.append(('convert',a));return {'exit_code':0,'command_id':'convert-file','stdout':json.dumps({'input_structure_file':path,'output_document_file':'cnt.json'})}
        return await native(cap,a)
    args=dict(sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure')
    assert (await run_delivery_step(e,defs,invoke,stopped,call_id='first',**args))['ok']
    assert e.workflow.current=='complete'
    before=deepcopy(e.workflow.checkpoints);seq=e.execution_sequence;anchor=e.workflow.anchor
    e.artifact_handoffs['box','other.extxyz']={'sandbox':'box','path':'other.extxyz','execution_sequence':seq}
    validate=validation_step_function(e,defs,invoke,stopped)
    validated=await validate(sandbox='box',skill='skill-node',structure_path='other.extxyz')
    assert validated['ok'], validated
    selected=e.workflow.advance(e,stage='refine',sandbox='box',structure_path='other.extxyz',target='structure',reason='Use the requested validated candidate')
    assert selected['ok'] and e.workflow.current=='deliver'
    assert e.workflow.checkpoint_history[-1]['delivery_receipts']['structure']['revision']==2
    assert e.execution_sequence==seq and e.workflow.anchor==anchor
    second=await run_delivery_step(e,defs,invoke,stopped,call_id='second',**{**args,'structure_path':'other.extxyz'})
    assert second['ok'], second
    assert e.confirmed['structure']==3 and e.workflow.current=='complete'
    assert [n for n,a in calls].count('import')==2
    assert not {'execute_command','write_sandbox_text_file'} & {n for n,a in calls}
    assert e.workflow.checkpoints[0]==before[0]
    e.workflow.builder_closed=True
    assert e.workflow.advance(e,stage='refine',structure_path='cnt.extxyz',target='structure',reason='Already finished')['error']['code']=='selection_phase'




@pytest.mark.asyncio
@pytest.mark.parametrize('producer_repair',[True,False])
async def test_bad_producer_envelope_does_not_lock_scheduled_verifier_or_producer_patch(producer_repair):
    from test_execution_steps import setup
    from test_subtask_lifecycle import ACTION
    e,calls,run=await setup(stdout=json.dumps({'oaw_measurements':{'kind':'not-a-valid-kind','values':{'count':4}}}))
    assert (await run())['ok']
    assert e.workflow.protocol_issues(e)
    assert e.workflow.assess_previous(e,prior(e,next_experiment=ACTION))['ok']
    pending=deepcopy(e.workflow.pending_experiment)
    if producer_repair:
        result=await run(source='',edits=[{'old':'measurement','new':'fixed measurement'}],input_artifacts=[])
        assert e.workflow.pending_experiment==pending
    else:
        result=await run(script_path='next.py',source="print('verify saved results')")
        assert e.workflow.pending_experiment is None
    assert result['ok'],result
    assert [n for n,a in calls].count('execute_command')==2
    assert not e.workflow.checkpoints  # malformed science evidence is never promoted


@pytest.mark.asyncio
async def test_local_handoff_cannot_be_spoofed_and_task_blocker_stays_blocked():
    from test_workflow import tool
    e,files,calls,invoke=await native_sdk_fixture()
    assert await tool(e,'finish_task',{'result':{'status':'blocked','reason':'Actual unavailable input',
        'host_handoff':{'scope':'delegation'}}},'Task completed.')=='Task completed.'
    assert e.workflow.blocked
    assert e.workflow.before_delegation('structure_builder',{'request':REQUEST},e)['error']['code']=='workflow_blocked'
    assert not calls

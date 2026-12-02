"""Repair input selection without replay loops or unnecessary publication."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest

from backend.agents.models import ScopedToolDefinition
from test_typed_execution import native_sdk_fixture
from test_subtask_lifecycle import ACTION
from test_execution_steps import setup, prior
from test_execution_actions import prepare, request, declarations
from test_workflow import tool as tool


@pytest.mark.asyncio
async def test_missing_receipt_keeps_proposal_and_reports_actual_field_until_empty_override():
    e, files, calls, invoke = await native_sdk_fixture()
    e.workflow.schedule_experiment({**ACTION, 'input_paths': ['report.json']}, origin='assessment')
    scheduled = e.workflow.pending_experiment
    plan = deepcopy(scheduled)
    args = dict(sandbox='box', script_path='next.py', source="print('independent calculation')")
    refused = await invoke('run_modelling_step', args)
    recovery = refused['error']['recovery']
    assert recovery['rejected_fields'] == ['input_artifacts']
    assert recovery['input_paths_source'] == 'inherited planned input_paths'
    assert recovery['missing_input_paths'] == ['report.json']
    assert 'read_sandbox_file' in recovery['next_action'] and 'null inherits' in recovery['next_action']
    retry = dict(subtask_id=recovery['subtask_id'], script_path='next.py')
    again = await invoke('resume_modelling_step', {**retry, 'reason': 'Unchanged resubmission'})
    assert again['error']['recovery']['subtask_id'] == recovery['subtask_id']
    assert not files and not calls
    done = await invoke('resume_modelling_step', {**retry, 'corrections': {'input_artifacts': []}})
    assert done['ok'] and files['next.py'] == args['source'] and len(calls) == 2
    assert scheduled == plan  # Original pending contract was not rewritten; it is consumed on execution.
    assert e.current_experiment()['execution_inputs']['input_artifacts'] == []


@pytest.mark.asyncio
async def test_repeated_resume_ignores_generated_identity_and_explanatory_reason():
    e,files,calls,invoke=await native_sdk_fixture()
    e.workflow.pending_experiment = None  # Local proposal, as after the producer is assessed.
    rejected=await invoke('run_modelling_step',dict(sandbox='box',script_path='next.py',
        source='print(1)',input_artifacts=[{'path':'report.json'}]))
    identity=rejected['error']['recovery']['subtask_id']
    for attempt in range(e.limits.repeated_error_limit):
        reason=f'Explanation {attempt}'
        result=await invoke('resume_modelling_step',dict(subtask_id=identity,script_path='next.py',reason=reason))
        assert result['error']['recovery']['subtask_id']==identity
        for row in e._rejected_actions.values(): row['feedback_offered']=True
    assert not e.block_reason and e._protocol_handoff['code']=='step_input_receipt' and not calls and not files


@pytest.mark.asyncio
async def test_progress_observing_one_missing_input_is_not_an_unchanged_refusal():
    e,files,calls,invoke=await native_sdk_fixture()
    e.workflow.pending_experiment=None
    r=await invoke('run_modelling_step',dict(sandbox='box',script_path='next.py',source='print(1)',
        input_artifacts=[{'path':'one.json'},{'path':'two.json'}]))
    retry=dict(subtask_id=r['error']['recovery']['subtask_id'],script_path='next.py')
    first=await invoke('resume_modelling_step',retry)
    assert first['error']['missing_input_paths']==['one.json']
    for row in e._rejected_actions.values(): row['feedback_offered']=True
    e.trace.invocations=NS(records=lambda section: {'read-1':{'id':'read-1','state':'returned',
        'name':'read_sandbox_file','arguments':{'sandbox':'box','path':'one.json'},'response':{'text':'{}'}}})
    second=await invoke('resume_modelling_step',retry)
    assert second['error']['missing_input_paths']==['two.json']
    assert second['error']['recovery']['subtask_id']==retry['subtask_id']
    assert e.block_reason is None and not calls and not files


@pytest.mark.asyncio
@pytest.mark.parametrize('explicit', [False, True])
async def test_observe_ordinary_json_then_resume_runs_native_guard_before_consumer(explicit):
    e, files, calls, invoke = await native_sdk_fixture()
    e.workflow.schedule_experiment({**ACTION, 'input_paths': ['overridden.json' if explicit else 'report.json']}, origin='assessment')
    args = dict(sandbox='box', script_path='next.py', source="print('consumer')")
    if explicit: args['input_artifacts'] = [{'path': 'report.json'}]
    rejected = await invoke('run_modelling_step', args)
    recovery = rejected['error']['recovery']
    assert recovery['input_paths_source'] == ('explicit input_artifacts' if explicit else 'inherited planned input_paths')
    # OAW's archived native read is file evidence, not candidate acceptance.
    rows = {'read-1': {'id':'read-1', 'state':'returned', 'name':'read_sandbox_file',
        'arguments':{'sandbox':'box','path':'report.json'}, 'response':{'text':'{"value":1}'}}}
    e.trace.invocations = NS(records=lambda section: rows)
    assert e.input_receipt('other', 'report.json') is None
    defs = [ScopedToolDefinition('operation:'+n,n,'Authorized native operation') for n in ('write_sandbox_text_file','execute_command')]
    native_calls=[]
    async def native(capability, a):
        name=capability.removeprefix('operation:');native_calls.append((name,deepcopy(a)))
        if name=='write_sandbox_text_file':
            files[a['path']]=a['content'];return {'written':len(a['content'])}
        if a['argv'][1].startswith('.oaw-input-check-'):
            return {'exit_code':0,'command_id':'guard','stdout':json.dumps({'oaw_inputs_verified':json.loads(a['argv'][2])})}
        return {'exit_code':0,'command_id':'consumer','stdout':'value=1'}
    result=await e.steps.resume(e,defs,native,asyncio.Event(),call_id='resume',
        subtask_id=recovery['subtask_id'],script_path='next.py')
    assert result['ok'] and result['step']['input_check']['command_id']=='guard'
    commands=[a['argv'] for n,a in native_calls if n=='execute_command']
    assert commands[0][1].startswith('.oaw-input-check-') and commands[1][1]=='next.py'
    assert not e.artifact_handoffs and not e.outputs
    assert e.steps.target_recovery(e) is None


@pytest.mark.asyncio
async def test_absent_input_recovery_can_select_producer_without_dispatching_consumer():
    e,files,calls,invoke=await native_sdk_fixture()
    e.workflow.schedule_experiment({**ACTION,'input_paths':['report.json']},origin='assessment')
    refused=await invoke('run_modelling_step',dict(sandbox='box',script_path='next.py',source='print(1)'))
    assert refused['error']['code']=='step_input_receipt'
    text,allowed=e.actions.next_action(e)
    assert 'advance_modelling_stage' in allowed and 'refine' in text
    refined=e.workflow.advance(e,stage='refine',sandbox='box',reason='Produce the absent report before consuming it',
        next_experiment={**ACTION,'artifact':'producer.py','input_paths':[]})
    assert refined['ok'] and e.workflow.pending_experiment['artifact']=='producer.py'
    assert not files and not calls and e.steps.target_recovery(e) is None


@pytest.mark.asyncio
async def test_combined_assessment_explicit_inputs_override_before_pending_action_commit():
    e,calls,run=await setup()
    assert (await run())['ok']
    assessment=prior(e,next_experiment={**ACTION,'input_paths':['unneeded.json']})
    result=await run(script_path='next.py',source="print('no inputs')",previous_assessment=assessment,input_artifacts=[])
    assert result['ok'] and len(calls)==4
    assert e.current_experiment()['execution_inputs']['input_artifacts']==[]
    assert e.experiment_observations[1]['next_experiment']['input_paths']==[]


@pytest.mark.asyncio
async def test_explicit_input_override_does_not_erase_scientific_dependencies():
    e,files,calls,invoke=await native_sdk_fixture()
    e.workflow.schedule_experiment({**ACTION,'input_paths':['unneeded.json'],'depends_on':['missing-task']}, origin='assessment')
    result=await invoke('run_modelling_step',dict(sandbox='box',script_path='next.py',source='print(1)',input_artifacts=[]))
    assert result['error']['code']=='subtask_dependencies' and not calls and not files


@pytest.mark.asyncio
@pytest.mark.parametrize('authorized', [False, True])
async def test_complete_stage_publication_uses_existing_authorized_tool_without_build_tools(authorized):
    from test_execution_actions import setup as action_setup, TOOLS
    names=TOOLS | {'finish_task','read_sandbox_file','run_modelling_step','execute_command'} | ({'publish_artifact'} if authorized else set())
    e=action_setup(names=names)
    from test_workflow import activate
    await activate(e)
    e.workflow.index=len(e.workflow.plan)
    e.workflow.builder_closed=True
    prepare(e,req:=request(names))
    assert ('publish_artifact' in declarations(req)) == authorized
    assert not {'execute_command','run_modelling_step','reopen_modelling_build'} & declarations(req)
    text,_=e.actions.next_action(e)
    assert 'workspace paths' in text and 'explicitly requests an attachment' in text


@pytest.mark.asyncio
async def test_complete_handoff_projects_saved_files_not_publication_claims():
    e,_,run=await setup();await run()
    seq=e.latest_experiment().execution_sequence
    e.execution_receipts[seq]['saved_outputs']=[{'path':'other.extxyz','version_id':'saved-version'}]
    e.workflow.index=len(e.workflow.plan)
    rows=e.saved_file_receipts()
    assert {'sandbox':'box','path':'other.extxyz','version_id':'saved-version','command_id':'native-op','source':'native saved output'} in rows
    assert any(r['path']=='step.py' for r in rows)
    from google.genai import types
    p=types.Part(function_call=types.FunctionCall(name='structure_builder',args={'request':'publish existing files'}))
    assert e.workflow.accept_delegations(e,'atom_sculptor',[p]) is None
    handoff=p.function_call.args['request']
    assert 'other.extxyz' in handoff and 'saved_workspace_files' in handoff
    assert 'ordinary file delivery' in handoff and 'explicit attachment/download' in handoff
    assert not e.delivery_receipts

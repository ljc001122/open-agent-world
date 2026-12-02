"""Receipt-based corrections from the November 28 batch; no model APIs."""
import json
from copy import deepcopy
import pytest
from test_execution_steps import setup, prior
from test_workflow import tool
from test_optimization_paths import delivery_setup
from test_execution_actions import request, prepare, declarations
from oaw_atomsculptor.delivery import run_delivery_step
from backend.agents.models import ScopedToolDefinition
from types import SimpleNamespace as NS


@pytest.mark.asyncio
async def test_missing_checkpoint_path_uses_execution_and_reports_real_flag():
    e, calls, run = await setup()
    await run()
    assert e.workflow.assess_previous(e, prior(e, assumption_invalid=True))['ok']
    result = e.workflow.advance(e, 'probe')
    assert result['error']['code'] == 'candidate_contradiction'
    assert result['error']['flag_sources'] == ['model_observation']
    corrected = e.workflow.advance(e, 'refine', outcome='ready', assumption_invalid=False, reason='The flag was a mistaken observation; actual measurement is unchanged')
    assert corrected['ok']
    assert e.experiment_history[-1]['correction_history'][0]['assumption_invalid']
    assert e.workflow.advance(e, 'probe')['ok'] and len(calls) == 2


@pytest.mark.asyncio
async def test_assessment_correction_cannot_erase_measured_failure():
    e, calls, run = await setup(stdout=json.dumps({'oaw_measurements': {'constraints': [{'name':'real_failure','passed':False}]}}))
    await run()
    assert e.workflow.assess_previous(e, prior(e))['ok']
    assert e.workflow.advance(e, 'refine', outcome='ready', reason='Correct wording only')['ok']
    assert e.workflow.advance(e, 'probe')['error']['code'] == 'candidate_constraints'
    assert len(calls) == 2 and not e.imports


@pytest.mark.asyncio
async def test_cached_repeat_is_not_new_execution_and_intentional_repeat_runs():
    e, calls, run = await setup()
    await run()
    assert e.workflow.assess_previous(e, prior(e))['ok']
    first = await run(action_mode='rerun', source='')
    assert first['status'] == 'reused' and not first['new_execution']
    assert (await run(action_mode='rerun', source=''))['error']['code'] == 'unchanged_execution'
    assert len(calls) == 2
    repeated = await run(action_mode='rerun', source='', repeat_purpose='Independent repeated measurement')
    assert repeated['ok'] and len(calls) == 3 and e.execution_sequence == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('imported', [False, True, 'manual'])
async def test_validated_reselection_preserves_history_and_requires_explicit_target(imported):
    e, definitions, invoke, stopped, calls = await delivery_setup()
    old = deepcopy(e.workflow.checkpoints[-1])
    args = dict(stage='refine', sandbox='box', structure_path='other.extxyz', reason='Correct the requested displayed conformer')
    assert e.workflow.advance(e, **args)['error']['code'] == 'validation_required'
    assert e.workflow.checkpoints[-1] == old
    e.outputs[('box','other.extxyz')] = {**deepcopy(e.outputs[('box','cnt.extxyz')]), 'path':'other.extxyz'}
    if imported:
        e.imports['structure'] = e.confirmed['structure'] = 2
        if imported != 'manual':
            e.delivery_receipts['structure'] = {'file':'cnt.extxyz','target':'structure','revision':2}
        assert e.workflow.advance(e, **args)['error']['code'] == 'selection_target'
        args['target'] = 'structure'
    result = e.workflow.advance(e, **args)
    assert result['ok'] and e.workflow.checkpoints[-1]['structure_path'] == 'other.extxyz'
    assert e.workflow.checkpoints[-1]['selection_history'][0]['structure_path'] == 'cnt.extxyz'
    assert not calls and not e.imports and not e.confirmed
    # The next import must get a fresh live revision, not reuse the old confirmation.
    assert result['new_import_required'] == bool(imported)


@pytest.mark.asyncio
async def test_complete_delegation_is_report_only():
    from google.genai import types
    e, definitions, invoke, stopped, calls = await delivery_setup()
    assert (await run_delivery_step(e, definitions, invoke, stopped, call_id='deliver', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure'))['ok']
    part = types.Part(function_call=types.FunctionCall(name='structure_builder', args={'request':'repeat task'}))
    assert e.workflow.accept_delegations(e, 'atom_sculptor', [part]) is None
    assert 'Workflow is already complete' in part.function_call.args['request']
    assert 'Execute the current planned step' not in part.function_call.args['request']
    e.configure_tools(definitions + [ScopedToolDefinition('operation:read_sandbox_file','read_sandbox_file','Authorized report reader')])
    prepare(e, req := request({'execute_command','run_delivery_step','finish_task','read_sandbox_file'}))
    assert declarations(req) == {'finish_task','read_sandbox_file'}


@pytest.mark.asyncio
async def test_checker_retry_keeps_native_source_versions_and_failed_verdict():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    definitions.append(ScopedToolDefinition('operation:stage_atom_structure_file','stage_atom_structure_file','Stage'))
    attempts = 0
    async def native(capability,args):
        nonlocal attempts
        if capability == 'operation:stage_atom_structure_file':
            return {'file_name':'observed.json','revision':args['expected_revision']}
        if capability == 'operation:execute_command':
            attempts += 1
            return {'exit_code':0,'command_id':f'check-{attempts}','stdout':json.dumps({'checks':{'geometry':attempts > 1}})}
        return await invoke(capability,args)
    args = dict(call_id='delivery',sandbox='box',skill='skill',structure_path='cnt.extxyz',target='structure',readback_script='verify.py')
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'verify.py','content':'print(1)'},{'written':8})
    first = await run_delivery_step(e,definitions,native,stopped,**args)
    assert first['readback_check']['script_version'] == 1
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'verify.py','content':'print(2)'},{'written':8})
    second = await run_delivery_step(e,definitions,native,stopped,**args)
    assert second['ok'] and second['readback_check']['script_version'] == 2
    assert second['readback_check_history'][0]['checks']['geometry'] is False
    assert second['readback_check']['check_changes']['verdict_changed'] == ['geometry']
    assert len([n for n,a in calls if n == 'import_atom_structure_file']) == 1


@pytest.mark.asyncio
async def test_ordinary_input_resolves_native_output_without_scientific_metadata():
    from test_workflow import evidence, activate, execute
    e = evidence(); await activate(e)
    await execute(e, 'probe.py', result={'exit_code':0,'command_id':'native-producer',
        'saved_outputs':[{'path':'statistics.json','version_id':'native-output-version'}]})
    for path in ('probe.py','statistics.json'):
        receipt = e.input_receipt('box', path)
        assert receipt and receipt['candidate_eligible'] is False
        assert 'frame' not in receipt and 'components' not in receipt
        assert e.workflow.validate_dependencies({'input_paths':[path]}, e, 'box') is None
    assert e.input_receipt('other-box','statistics.json') is None
    assert e.input_receipt('box','unknown.json') is None
    assert ('box','statistics.json') not in e.artifact_handoffs

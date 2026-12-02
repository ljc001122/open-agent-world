"""Evidence-driven recovery without replaying code or unchanged file validation."""
from copy import deepcopy
import pytest
from types import SimpleNamespace as NS
from backend.agents.context import ContextBudget
from backend.agents.request_window import RequestWindow
from backend.tests.test_invocation_logs import native as native
from test_execution_steps import setup
from test_measurement_handoffs import record, assess
from test_target_recovery import rejected_action, correction
from test_workflow import tool

@pytest.mark.asyncio
async def test_native_flag_cannot_be_cleared_by_observation_refine():
    e,_,run=await setup(stdout=record(assumption_invalid=True,contradiction='Measured contradiction'))
    await run();assert assess(e)['ok']
    issue=e.workflow.advance(e,'probe','box','step.py')['error']
    assert issue['flag_sources']==['native_measurement']
    assert "stage='refine'" not in issue['message'] and 'Execute a saved script' in issue['message']
    result=e.workflow.advance(e,'refine',outcome='ready',assumption_invalid=False,reason='Correct observation only')
    assert result['ok'] and result['remaining_blockers']==['native_measurement']
    assert not result['observation']['candidate_eligible'] if 'candidate_eligible' in result['observation'] else True
    assert e.workflow.advance(e,'probe','box','step.py')['error']['code']=='candidate_contradiction'

@pytest.mark.asyncio
async def test_retained_action_has_one_recovery_tool_and_executes_exact_source():
    e,files,calls,invoke,args,recovery=await rejected_action()
    assert recovery['retry_tool']==recovery['tool']=='resume_modelling_step'
    assert recovery['original_tool']=='run_modelling_step'
    assert recovery['retained_in_host'] and not recovery['sandbox_write_committed']
    assert 'submitted_changes_saved' not in recovery
    result=await invoke('resume_modelling_step',correction(recovery))
    assert result['ok'] and files['next.py']==args['source']

@pytest.mark.asyncio
async def test_current_experiment_has_scoped_stdout_stderr_windows(native):
    e,_,run=await setup();await run()
    seq=e.latest_experiment().execution_sequence;receipt=e.execution_receipts[seq]
    logs=native[-1].invocations;e.trace.invocations=logs
    identity=logs.start_tool(receipt['role'],receipt.get('archive_call_id',receipt['call_id']),receipt.get('run_attempt',0),'run_modelling_step',{})
    logs.finish_tool(identity,{'execution':{'command_id':receipt['command_id'],'stdout':'measured=42','stderr':'diagnostic','exit_code':0}})
    window=RequestWindow(ContextBudget(100000,512),e.trace,'structure_builder')
    e.trace.context_windows['structure_builder']=window;e._context_role='structure_builder';e._reference_cache=None
    reference=e.current_experiment()['result_reference']
    assert reference['stdout_pointer']=='/execution/stdout' and reference['stdout_chars']==11
    assert reference['stderr_pointer']=='/execution/stderr' and reference['stderr_chars']==10
    assert (await window.read_tool_result(reference['invocation_id'],pointer=reference['stdout_pointer']))['text']=='measured=42'
    e._context_role='planner';assert 'invocation_id' not in e.current_experiment()['result_reference']

@pytest.mark.asyncio
@pytest.mark.parametrize('digest,environment,preserved',[('same',0,True),('changed',0,False),('same',1,False),(None,0,False)])
async def test_native_output_reuses_only_same_bytes_in_same_validation_environment(digest,environment,preserved):
    e,_,_=await setup();key=('box','candidate.extxyz')
    old={'sandbox':'box','path':key[1],'phase':'validated','content_digest':'same','version_id':'v1','command_id':'validation-command','validation':{'environment_revision':0,'parameters':{'expected_count':24}}}
    e.outputs[key]=deepcopy(old);e.environment_revisions['box']=environment
    await e.tool_callbacks('structure_builder')['after_tool_callback'](NS(name='alias_execute_command'),{'sandbox':'box','argv':['python3','support.py']},NS(function_call_id='observed-write'),{'exit_code':0,'command_id':'rewrite','saved_outputs':[{'path':key[1],'content_digest':digest,'version_id':'v2'}]})
    if preserved:
        assert e.outputs[key]['version_id']=='v2'
        assert e.outputs[key]['validation']==old['validation']
        assert e.outputs[key]['derived_from']['version_id']=='v1'
        assert e.outputs[key]['command_id']=='validation-command'
    else:assert key not in e.outputs

@pytest.mark.asyncio
async def test_measurement_rebinding_keeps_validation_and_completes_checkpoint_without_revalidation():
    from test_measurement_handoffs import build_context, METRIC
    from test_candidate_first_workflow import candidate_report
    e,_=await build_context();e.workflow.delivery='document'
    source='print("remeasure saved data")'
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'build.py','content':source},{'written':len(source)})
    key=('box','cnt.extxyz');e.outputs[key]={'sandbox':'box','path':'cnt.extxyz','phase':'validated','version_id':'old','content_digest':'same','command_id':'validated','validation':{'environment_revision':0}}
    await tool(e,'execute_command',{'sandbox':'box','argv':['python3','build.py']},{'exit_code':0,'command_id':'remeasure','stdout':record(**candidate_report(e),objective=METRIC),'saved_outputs':[{'path':'cnt.extxyz','content_digest':'same','version_id':'new'}]})
    assert e.artifact_handoffs[key]['version_id']=='new'
    assert e.outputs[key]['version_id']=='new' and e.outputs[key]['derived_from']['version_id']=='old'
    assert e.workflow.advance(e,'observe',outcome='ready')['ok']
    assert not e.measurement_issues,e.measurement_issues
    advanced=e.workflow.advance(e,'build','box','build.py',structure_path='cnt.extxyz')
    assert advanced['ok'],advanced
    assert e.workflow.current=='deliver'

from copy import deepcopy
from types import SimpleNamespace as NS
import asyncio,json
import pytest
from google.genai import types
from oaw_atomsculptor.execution_steps import normalize_repair_arguments, workflow_argument_error
from oaw_atomsculptor.tool_catalog import canonical_tools,prepare_provider_request
from backend.tests.test_invocation_logs import native as native
from test_execution_steps import setup,prior
from test_workflow import tool,PLAN
from test_measurement_handoffs import build_context,METRIC,record
from test_candidate_first_workflow import candidate_report
from test_state_corrections import delivery_setup

@pytest.mark.asyncio
async def test_refine_feedback_wire_contract_and_execution_share_intent():
    e,_,run=await setup();await run()
    assert e.workflow.assess_previous(e,prior(e,assumption_invalid=True))['ok']
    args={'stage':'refine','assumption_invalid':False,'structure_path':'','target':'','reason':'Correct my observation'}
    normalize_repair_arguments('advance_modelling_stage',args,evidence=e)
    rejected=workflow_argument_error('advance_modelling_stage',args,evidence=e)
    assert rejected['error']['missing_fields']==['outcome']
    e.correction_feedback={**rejected['error'],'role':'structure_builder','plan_revision':e.workflow.plan_revision,'tool':'advance_modelling_stage'}
    catalog=canonical_tools('structure_builder',[types.Tool(function_declarations=[types.FunctionDeclaration(name='advance_modelling_stage')])])
    req=NS(config=NS(tools=deepcopy(catalog),system_instruction='',tool_config=None),contents=[])
    e._role_tool_catalogs={'structure_builder':catalog}
    prepare_provider_request(e,'structure_builder',req)
    schema=req.config.tools[0].function_declarations[0].parameters_json_schema
    assert {'outcome','assumption_invalid','reason'}<=set(schema['required'])
    assert 'next_experiment' not in schema['required'] and 'structure_path' not in schema['required']
    args.update(outcome='ready',structure_path='irrelevant.extxyz',target='irrelevant')
    assert workflow_argument_error('advance_modelling_stage',args,evidence=e) is None
    assert 'structure_path' not in args and 'target' not in args
    assert e.workflow.advance(e,**args)['assessment_corrected']

@pytest.mark.asyncio
async def test_selection_accepts_unchanged_mode_but_reports_conflicting_mode():
    e,_,_,_,_=await delivery_setup()
    e.outputs[('box','other.extxyz')]={**deepcopy(e.outputs[('box','cnt.extxyz')]),'path':'other.extxyz'}
    args=dict(stage='refine',sandbox='box',structure_path='other.extxyz',reason='Select another saved candidate')
    bad=e.workflow.advance(e,**args,delivery='files')
    assert bad['error']['code']=='correction_unavailable' and 'Remove delivery' in bad['error']['message']
    assert 'pending' not in bad['error']['message']
    assert e.workflow.advance(e,**args,delivery='document')['selection_corrected']

@pytest.mark.asyncio
async def test_readonly_remeasurement_preserves_native_identity_and_validation():
    e,_=await build_context();e.workflow.delivery='document'
    source='print("measure saved files")'
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'build.py','content':source},{'written':len(source)})
    key=('box','cnt.extxyz')
    e.artifact_handoffs[key]={'sandbox':'box','path':key[1],'version_id':'v1','content_digest':'same'}
    e.outputs[key]={'sandbox':'box','path':key[1],'phase':'validated','version_id':'v1','content_digest':'same','validation':{'environment_revision':0}}
    await tool(e,'execute_command',{'sandbox':'box','argv':['python3','build.py']},{'exit_code':0,'command_id':'read-only','stdout':record(**candidate_report(e),objective=METRIC),'saved_outputs':[]})
    assert e.artifact_handoffs[key]['version_id']=='v1' and e.outputs[key]['phase']=='validated'
    assert e.workflow.advance(e,'observe',outcome='ready')['ok']
    assert e.workflow.advance(e,'build','box','build.py',structure_path='cnt.extxyz')['ok']

@pytest.mark.asyncio
@pytest.mark.parametrize('destination,allowed',[('box',True),('unapproved',False)])
async def test_retained_new_action_can_correct_authorized_sandbox_only(destination,allowed):
    from test_target_recovery import rejected_action,correction
    e,files,calls,invoke,args,recovery=await rejected_action()
    e.actions.sandbox_states={'box':'ready'}
    e.steps._target_rejection['arguments']['sandbox']='wrong'
    result=await invoke('resume_modelling_step',{**correction(recovery),'corrections':{'sandbox':destination}})
    if allowed:assert result['ok'] and files['next.py']==args['source']
    else:assert result['error']['code']=='target_recovery_sandbox' and not calls

def test_plan_rejection_identifies_duplicate_stage_even_when_none_missing():
    from oaw_atomsculptor.workflow import validate_plan
    plan=deepcopy(PLAN);build=next(s for s in plan['stages'] if s['id']=='build');deliver=next(s for s in plan['stages'] if s['id']=='deliver')
    plan['stages']=[build,deepcopy(build),deliver]
    _,issues=validate_plan(plan);issue=next(i for i in issues if i['field']=='result.stages')
    assert issue['missing_stage_ids']==[] and issue['duplicate_stage_ids']==['build']

@pytest.mark.asyncio
async def test_failure_projection_preserves_failed_values_and_native_full_result(native):
    from backend.agents.context import ContextBudget
    from backend.agents.request_window import RequestWindow
    from backend.agents.model_observation import ModelTrace
    from backend.tests.test_request_window import request
    trace=ModelTrace(asyncio.Queue(),checkpoint_store=native[-1]);logs=trace.invocations
    raw={'ok':False,'error':{'code':'check_failed','message':'Repair the failed check'},'diagnostics':{'failed_checks':['vacuum'],'values':{'vacuum':14.85},'exit_code':0},'execution':{'argv':['huge-path']*100,'stdout':'x'*20000},'readback_check':{'values':{'vacuum':14.85},'stdout_tail':'x'*4000}}
    identity=logs.start_tool('builder','check',0,'deliver',{});logs.finish_tool(identity,raw)
    req=request(contents=[types.Content(role='user',parts=[types.Part(function_response=types.FunctionResponse(id='check',name='deliver',response=raw))])])
    window=RequestWindow(ContextBudget(100000,512),trace,'builder');await window.prepare(req)
    result=req.contents[0].parts[0].function_response.response
    assert len(json.dumps(result,ensure_ascii=False))<6000
    assert result['preview']['diagnostics']['values']['vacuum']==14.85
    assert result['preview']['execution']['read_pointer']=='/execution'
    assert (await window.read_tool_result(identity,'/execution/stdout',limit=100))['total_chars']==20000

@pytest.mark.asyncio
async def test_first_output_recovery_retains_authorized_sandbox_and_first_action():
    from test_execution_actions import request,prepare
    from oaw_atomsculptor.model_recovery import _project_action
    e,_,_=await setup();e.actions.sandbox_states={'box':'ready'}
    req=request({'advance_modelling_stage','run_modelling_step','finish_task','inspect_sandbox'})
    prepare(e,req)
    recovered=_project_action(req,e,'structure_builder',NS(types=types),recovering_output=True)
    text='\n'.join(p.text or '' for c in recovered.contents for p in c.parts or [])
    assert '"sandbox_states": {"box": "ready"}' in text
    assert 'No earlier execution or saved input is implied' in recovered.config.system_instruction

@pytest.mark.asyncio
async def test_assessment_correction_reports_all_missing_and_conflicting_fields():
    e,_,_=await setup()
    args={'stage':'refine','assumption_invalid':False,'next_experiment':{'artifact':'new.py'},'delivery':'document'}
    bad=workflow_argument_error('advance_modelling_stage',args,evidence=e)['error']
    assert set(bad['missing_fields'])=={'outcome','reason'}
    assert set(bad['remove_fields'])=={'next_experiment','delivery'}
    assert 'Supply' in bad['message'] and 'Remove' in bad['message']

@pytest.mark.asyncio
async def test_failed_delivery_exposes_actual_failed_measurements_before_runner_metadata():
    from oaw_atomsculptor.delivery import run_delivery_step
    from backend.agents.models import ScopedToolDefinition
    e,defs,invoke,stopped,calls=await delivery_setup()
    e.script_sources[('box','verify.py')]='# saved checker'
    defs.append(ScopedToolDefinition('operation:stage_atom_structure_file','stage_atom_structure_file','Stage'))
    async def native(capability,args):
        if capability=='operation:stage_atom_structure_file':
            return {'file_name':'observed.json','revision':args['expected_revision']}
        if capability=='operation:execute_command':
            return {'command_id':'check','exit_code':0,'stdout':json.dumps({'checks':{'vacuum':False,'count':True},'values':{'vacuum':14.85}}),'stderr':''}
        return await invoke(capability,args)
    result=await run_delivery_step(e,defs,native,stopped,call_id='delivery',sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure',readback_script='verify.py')
    assert result['error']['code']=='delivery_check_required'
    assert result['diagnostics']['failed_checks']==['vacuum']
    assert result['diagnostics']['values']=={'vacuum':14.85}
    assert result['diagnostics']['passed_check_count']==1
    assert list(result).index('diagnostics')<list(result).index('execution')

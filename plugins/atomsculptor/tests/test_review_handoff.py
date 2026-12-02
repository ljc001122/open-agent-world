"""Review correction and native ADK handoffs, with local deterministic providers."""
import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace as NS

import pytest
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from jsonschema import Draft202012Validator

from backend.agents.models import ScopedToolDefinition
from open_agent_world.plugin_api import AgentConfig, RuntimeModelConnection
from oaw_atomsculptor.runtime import AtomSculptorRuntime
from oaw_atomsculptor.tool_catalog import prepare_provider_request
from oaw_atomsculptor.workflow import validate_plan
from test_execution_steps import setup, prior
from test_execution_actions import request, prepare, declarations
from test_optimization_paths import delivery_setup
from test_subtask_lifecycle import MEASURED
from test_workflow import PLAN, REQUEST, evidence, tool


@pytest.mark.asyncio
async def test_review_decision_correction_reaches_advance_and_preserves_measurements():
    e, calls, run = await setup(stdout=MEASURED)
    await run()
    assert e.workflow.assess_previous(e, prior(e, outcome='needs_plan_review'))['ok']
    hooks=e.tool_callbacks('structure_builder')
    args=dict(stage='refine', outcome='continue', assumption_invalid=False, reason='My decision flag was wrong')
    assert await hooks['before_tool_callback'](NS(name='advance_modelling_stage'), args, NS(function_call_id='correct')) is None
    assert e.workflow.advance(e, **args)['ok']
    assert e.experiment_history[-1]['correction_history'][-1]['outcome']=='needs_plan_review'
    assert e.measurement_reports and len(calls)==2 and not e.workflow.review_request
    assert e.workflow.assess_previous(e, prior(e, outcome='needs_plan_review'))['error']['code']=='observation_already_recorded'
    # A correction cannot be combined with a new experiment to bypass a review guard.
    denied=e.workflow.advance(e, **{**args, 'next_experiment':PLAN['stages'][0]['experiment']})
    assert denied['error']['code']=='correction_fields'


@pytest.mark.asyncio
async def test_review_reason_is_filled_only_from_matching_recorded_assessment():
    e, _, run=await setup(stdout=MEASURED); await run()
    args={'result':{'status':'needs_plan_review'}}
    assert (await tool(e,'finish_task',deepcopy(args),'Task completed.'))['error']['code']=='review_reason_required'
    assert e.workflow.assess_previous(e, prior(e,outcome='needs_plan_review',measurement='count=4 contradicts the assumed count'))['ok']
    assert await tool(e,'finish_task',args,'Task completed.')=='Task completed.'
    review=e.workflow.review_request
    assert 'count=4' in review['reason'] and review['reason_source']['kind']=='recorded Builder assessment'
    assert review['measurements']['values']['count']==4 and not e.workflow.checkpoints
    denied=await tool(e,'advance_modelling_stage',dict(stage='refine',outcome='continue',assumption_invalid=False,reason='Too late'),{})
    assert denied['error']['code']=='plan_review_required'


@pytest.mark.asyncio
async def test_old_argument_error_shape_does_not_crash_the_next_model_frame():
    e, _, run=await setup(); await run()
    e.steps.argument_issue={'code':'argument_conflict','conflicting_fields':[['a','b']]}
    message, allowed=e.actions.next_action(e)
    assert 'run_modelling_step' in allowed
    prepare(e,request({'run_modelling_step','finish_task'}))
    assert not e.block_reason


def test_stage_order_diagnostic_also_reports_independent_missing_fields():
    value=deepcopy(PLAN)
    value['stages'][0]['id']='deliver'
    value['stages'][1].pop('goal')
    value['stages'][1]['checks']=7
    _, issues=validate_plan(value)
    assert any('goal' in str(i) for i in issues)
    assert any('checks' in str(i) for i in issues)
    assert any('id' in str(i) for i in issues)


@pytest.mark.asyncio
@pytest.mark.parametrize('observed_revision,unknown',[(2,False),(3,False),(2,True)])
async def test_delivery_continuation_reconciles_live_revision_then_allows_source_repair(observed_revision,unknown):
    from oaw_atomsculptor.delivery import run_delivery_step
    old, defs, invoke, stopped, calls=await delivery_setup()
    assert (await run_delivery_step(old,defs,invoke,stopped,call_id='deliver',sandbox='box',skill='skill',structure_path='cnt.extxyz',target='structure'))['ok']
    checkpoint=old.closeout_checkpoint('user requests correction')
    assert checkpoint['delivery_receipts']['structure']['revision']==2
    if unknown:checkpoint['unknown_imports']={'structure':{'call_id':'lost-import'}}
    e=evidence(); assert e.restore_continuation(checkpoint,'prior-run')
    assert e.continuation['delivery_receipts'] and not e.confirmed and not e.outputs
    definitions=defs+[ScopedToolDefinition('operation:read_sandbox_file','read_sandbox_file','Reader')]
    seen=[]
    async def native(cap,args):
        name=cap.removeprefix('operation:');seen.append(name)
        if name=='inspect_atom_structure':return {'revision':observed_revision}
        assert name=='read_sandbox_file'
        return dict(state='text',path=args['path'],offset=0,text='print(1)',total_chars=8,truncated=False,next_offset=None)
    e.configure_tools(definitions);e.steps.available=True
    await e.reconcile_continuation(definitions,native,asyncio.Event())
    assert not e.measurement_reports and not e.outputs  # historical receipts cannot validate live file bytes
    if observed_revision==2 and not unknown:
        assert e.confirmed=={'structure':2} and e.delivery_receipts['structure']['continuation_source_run_id']=='prior-run'
        assert e.script_sources[('box','build.py')]=='print(1)'
        result=e.workflow.reopen_build(e,'Observed defect needs a construction repair')
        assert result['ok'] and e.workflow.current=='build'
        assert e.workflow.checkpoint_history[-1]['delivery_receipts'] and not e.confirmed
    else:
        assert not e.confirmed and not e.delivery_receipts
        assert e.workflow.reopen_build(e,'Observed defect')['error']['code']=='reopen_unavailable'
    assert seen.count('inspect_atom_structure')==int(not unknown)


@pytest.mark.asyncio
@pytest.mark.parametrize('mode',['review','invalid_finish','internal_error'])
async def test_real_adk_transfers_review_or_invalid_finish_without_ending_whole_run(mode):
    root_turns=builder_turns=planner_turns=0
    native_calls=[]; catalogs={}; instructions={}
    source="print('one')"
    class Fixture(BaseLlm):
        model:str='openai/handoff-fixture'
        async def generate_content_async(self,request,stream=False):
            nonlocal root_turns,builder_turns,planner_turns
            hosts=[json.loads(p.text.split('\n',1)[1]) for c in request.contents for p in c.parts
                   if p.text and p.text.startswith('HOST RUN EVIDENCE')]
            host=hosts[-1];role=host['execution_role']
            wire=json.dumps([t.model_dump(mode='json',exclude_none=True) for t in request.config.tools],sort_keys=True)
            catalogs.setdefault(role,[]).append(wire)
            instructions[role]=str(request.config.system_instruction)
            for t in request.config.tools:
                for d in t.function_declarations or []:
                    if d.parameters_json_schema:Draft202012Validator.check_schema(d.parameters_json_schema)
            if role=='atom_sculptor':
                root_turns+=1
                if root_turns==3 and mode!='internal_error':
                    replies=[p.function_response.response for c in request.contents for p in c.parts
                             if p.function_response and p.function_response.name=='structure_builder']
                    assert replies
                    result=replies[-1]['result']
                    if isinstance(result,str):result=json.loads(result)
                    assert result['status']==('needs_plan_review' if mode=='review' else 'blocked')
                    assert result.get('reason')  # parent receives the accepted normalization, not stale SDK args
                if root_turns==1:name,args='planner',{'request':REQUEST}
                elif root_turns==2:name,args='structure_builder',{'request':REQUEST}
                elif root_turns==3 and mode=='review':name,args='planner',{'request':'Review the actual contradiction and preserve requirements'}
                elif root_turns==4 and mode=='review':name,args='structure_builder',{'request':'Execute revised experiment'}
                else:
                    yield LlmResponse(content=types.Content(role='model',parts=[types.Part(text='Retained intermediate; further construction remains unmet.')]))
                    return
            elif role=='planner':
                planner_turns+=1
                value=deepcopy(PLAN)
                if planner_turns==2:
                    value={'status':'planned','plan_revision':host['modelling_workflow']['plan_revision'],
                           'stages':[{'id':'probe','experiment':{'method':'Use the actual measured count'}}]}
                declaration=next(d for t in request.config.tools for d in t.function_declarations if d.name=='finish_task')
                Draft202012Validator(declaration.parameters_json_schema).validate({'result':value})
                name,args='finish_task',{'result':value}
            else:
                builder_turns+=1
                assert builder_turns<10,host
                if mode=='internal_error':raise KeyError('fixture-secret-abc')
                if builder_turns==1:
                    name,args='run_modelling_step',dict(sandbox='box',script_path='probe.py',source=source,
                        question='Measure input',expected_output='count',stop_condition='One execution')
                elif mode=='invalid_finish':
                    name,args='finish_task',{'result':{'status':'needs_plan_review'}}
                elif builder_turns==2:
                    name,args='advance_modelling_stage',dict(stage='observe',hypothesis='Assumed count is wrong',measurement='count=4',
                        outcome='needs_plan_review',next_step='Review the measured count')
                elif builder_turns==3:
                    name,args='advance_modelling_stage',dict(stage='refine',outcome='continue',reason='Correct my mistaken flag')
                elif builder_turns==4:
                    name,args='advance_modelling_stage',dict(stage='refine',outcome='needs_plan_review',reason='A real plan assumption needs review')
                elif builder_turns==5:name,args='finish_task',{'result':{'status':'needs_plan_review'}}
                elif builder_turns==6:
                    name,args='patch_modelling_step',dict(sandbox='box',script_path='probe.py',edits=[{'old':"one",'new':"two"}],
                        question='Measure revised input',expected_output='count',stop_condition='One execution',
                        previous_assessment=dict(hypothesis='Use actual input count',measurement='count=4',outcome='continue',next_step='Execute revised measurement'))
                else:name,args='finish_task',{'result':{'status':'blocked','reason':'Fixture stops before global acceptance'}}
            names={d.name for t in request.config.tools for d in t.function_declarations or []}
            assert name in names,(role,name,names)
            yield LlmResponse(content=types.Content(role='model',parts=[types.Part(function_call=types.FunctionCall(
                id=f'{role}-{root_turns}-{builder_turns}-{planner_turns}',name=name,args=args))]),finish_reason='STOP')
    definitions=[ScopedToolDefinition('operation:'+n,n,'Native fixture') for n in
                ('write_sandbox_text_file','execute_command','read_skill','run_skill_script','import_atom_structure_file','inspect_atom_structure')]
    class Provider:
        async def get_context(self,agent_id):return 'Fixture context'
        async def list_tools(self,agent_id):return definitions
        async def invoke_tool(self,agent_id,cap,args):
            native_calls.append((cap,deepcopy(args)))
            if cap.endswith('write_sandbox_text_file'):return {'written':len(args.get('content', '').encode()) or 8}
            return {'exit_code':0,'command_id':f'command-{len(native_calls)}','stdout':MEASURED}
    resolver=NS(resolve_runtime=lambda _:RuntimeModelConnection('openai','fixture','https://model.invalid','fixture-secret-abc'),
                context_limits=lambda _:(128000,81920))
    runtime=AtomSculptorRuntime(Provider(),model_connection_resolver=resolver)
    runtime._model=lambda *_:Fixture()
    config=AgentConfig('fixture','Fixture');await runtime.create_agent(config)
    events=[ev async for ev in runtime.execute(config,NS(run_id='handoff-run',context_id='fixture'),NS(prompt=REQUEST,task_prompt=REQUEST))]
    assert events[-1].run_status=='failed'  # none of these paths completed a scientific delivery
    assert events[-1].payload['text']
    if mode=='internal_error':
        assert 'fixture-secret-abc' not in str(events[-1].payload)
        assert 'KeyError' in str(events[-1].payload)
    else:
        assert root_turns==(5 if mode=='review' else 3)
        assert planner_turns==(2 if mode=='review' else 1)
        assert builder_turns==(7 if mode=='review' else 3)
        assert catalogs['structure_builder']  # catalog follows live authorization and recovery state
        normalized=[]
        from oaw_atomsculptor.execution_steps import STEP_TOOL_MODES, STEP_FIELDS
        for wire in catalogs['structure_builder']:
            value=json.loads(wire)
            for group in value:
                for declaration in group.get('function_declarations',[]):
                    schema=declaration.get('parameters_json_schema',{})
                    if declaration['name'] in STEP_TOOL_MODES:
                        schema['required']=sorted(set(schema.get('required',[])) - {'previous_assessment'})
                        for field in STEP_FIELDS:schema.get('properties',{}).pop(field,None)
            normalized.append(json.dumps(value,sort_keys=True))
        for wire in normalized:
            for group in json.loads(wire):
                for declaration in group.get('function_declarations', []):
                    Draft202012Validator.check_schema(declaration.get('parameters_json_schema', {}))
        assert len({*catalogs['planner']})==1
        assert sum(cap.endswith('execute_command') for cap,args in native_calls)==(2 if mode=='review' else 1)
    from google.adk.agents.llm.task._finish_task_tool import FinishTaskTool
    assert FinishTaskTool._build_instruction(None) not in instructions['structure_builder']
    assert 'Return its actual outcome to the coordinator' in instructions['structure_builder']


@pytest.mark.asyncio
async def test_declared_catalog_does_not_authorize_a_phase_forbidden_action():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    req = request({'run_modelling_step','run_delivery_step','advance_modelling_stage','finish_task'})
    prepare(e,req)
    outbound = prepare_provider_request(e,'structure_builder',req)
    assert 'run_modelling_step' not in declarations(outbound)
    parts = [types.Part(function_call=types.FunctionCall(id='forbidden',name='run_modelling_step',args={}))]
    e.actions.prepare_response(e,parts,outbound,'structure_builder')
    result = await e.tool_callbacks('structure_builder')['before_tool_callback'](
        NS(name='run_modelling_step'),{},NS(function_call_id='forbidden'))
    assert result['error']['code']=='disallowed_tool'
    assert 'run_modelling_step' not in result['error']['allowed_tools']
    assert not calls


def test_only_exact_completed_delegation_gets_its_accepted_output():
    from oaw_atomsculptor.runtime import _accepted_task_response
    native = {'result':{'status':'needs_plan_review'}}
    accepted = {'parent-call':('structure_builder',{'status':'blocked','reason':'Actual rejected handoff'})}
    assert _accepted_task_response('other-call','structure_builder',native,accepted) is native
    assert _accepted_task_response('parent-call','planner',native,accepted) is native
    fixed = _accepted_task_response('parent-call','structure_builder',native,accepted)
    assert fixed['result']['status']=='blocked' and fixed['native_task_output']==native['result']
    assert native=={'result':{'status':'needs_plan_review'}}  # stored original evidence remains intact


@pytest.mark.asyncio
async def test_phase_catalog_completes_native_adk_delivery_with_host_guards():
    root_turns=0
    actions=[]; seen=[]; catalogs=[]; executed=[]
    class Fixture(BaseLlm):
        model:str='openai/complete-fixture'
        async def generate_content_async(self,request,stream=False):
            nonlocal root_turns
            host=next(json.loads(p.text.split('\n',1)[1]) for c in reversed(request.contents) for p in c.parts
                      if p.text and p.text.startswith('HOST RUN EVIDENCE'))
            role=host['execution_role']
            if role=='atom_sculptor':
                root_turns+=1
                if root_turns==1:name,args='planner',{'request':REQUEST}
                elif root_turns==2:name,args='structure_builder',{'request':REQUEST}
                else:
                    assert host['modelling_workflow']['current_stage']=='complete'
                    yield LlmResponse(content=types.Content(role='model',parts=[types.Part(text='Document delivered and read back.')]))
                    return
            elif role=='planner':name,args='finish_task',{'result':PLAN}
            else:
                catalogs.append(json.dumps([t.model_dump(mode='json',exclude_none=True) for t in request.config.tools],sort_keys=True))
                responses=[p.function_response for c in request.contents for p in c.parts if p.function_response]
                assert not responses or not responses[-1].response.get('error'), responses[-1].response if responses else None
                stage=host['modelling_workflow']['current_stage']
                if 'probe' not in seen:
                    seen.append('probe');name,args='run_modelling_step',dict(sandbox='box',script_path='probe.py',source="print('input')")
                elif 'probe_assessed' not in seen:
                    seen.append('probe_assessed');name,args='advance_modelling_stage',dict(stage='observe',outcome='ready',
                        hypothesis='Measured input',measurement='count=4',next_step='Build candidate')
                elif stage=='probe':name,args='advance_modelling_stage',{'stage':'probe'}
                elif 'build' not in seen:
                    seen.append('build');name,args='run_modelling_step',dict(sandbox='box',script_path='build.py',source="print('candidate')")
                elif 'build_assessed' not in seen:
                    seen.append('build_assessed');name,args='advance_modelling_stage',dict(stage='observe',outcome='ready',
                        hypothesis='Candidate constructed',measurement='Registered seam check passed',next_step='Validate candidate')
                elif 'validated' not in seen:
                    seen.append('validated');name,args='validate_modelling_artifact',dict(sandbox='box',skill='skill',structure_path='cnt.extxyz')
                elif stage=='build':name,args='advance_modelling_stage',dict(stage='build',structure_path='cnt.extxyz')
                elif stage=='deliver':name,args='run_delivery_step',dict(sandbox='box',skill='skill',structure_path='cnt.extxyz',target='structure')
                else:name,args='finish_task',{'result':{'status':'complete'}}
                actions.append(name)
                assert len(actions)<12,(host,actions)
            yield LlmResponse(content=types.Content(role='model',parts=[types.Part(function_call=types.FunctionCall(
                id=f'{role}-{root_turns}-{len(actions)}',name=name,args=args))]),finish_reason='STOP')
    definitions=[ScopedToolDefinition('operation:'+n,n,'Native fixture') for n in
        ('write_sandbox_text_file','execute_command','read_skill','run_skill_script','import_atom_structure_file','inspect_atom_structure')]
    class Provider:
        async def get_context(self,agent_id):return 'Fixture context'
        async def list_tools(self,agent_id):return definitions
        async def invoke_tool(self,agent_id,cap,args):
            name=cap.removeprefix('operation:');executed.append(name)
            if name=='write_sandbox_text_file':return {'written':len(args['content'].encode())}
            if name=='execute_command':
                from test_candidate_first_workflow import candidate_report, input_report
                e=evidence();e.workflow.commit_plan(deepcopy(PLAN),source='fixture',evidence=e)
                build='build.py' in args['argv']
                report=candidate_report(e) if build else input_report(e)
                return {'exit_code':0,'command_id':'build-command' if build else 'probe-command',
                        'stdout':json.dumps({'oaw_measurements':report})}
            if name=='run_skill_script':
                result=({'passed':True,'file':'cnt.extxyz'} if args['argv'][0]=='validate_structure'
                        else {'input_structure_file':'cnt.extxyz','output_document_file':'cnt.json'})
                return {'exit_code':0,'stdout':json.dumps(result)}
            return {'revision':2}
    resolver=NS(resolve_runtime=lambda _:RuntimeModelConnection('openai','fixture','https://model.invalid',None),context_limits=lambda _:(128000,81920))
    runtime=AtomSculptorRuntime(Provider(),model_connection_resolver=resolver);runtime._model=lambda *_:Fixture()
    config=AgentConfig('fixture','Fixture');await runtime.create_agent(config)
    events=[ev async for ev in runtime.execute(config,NS(run_id='complete-run',context_id='fixture'),NS(prompt=REQUEST,task_prompt=REQUEST))]
    assert events[-1].run_status=='succeeded',(events[-1].payload,[(ev.payload.get('name'),ev.payload.get('response')) for ev in events if ev.payload.get('response')])
    assert catalogs  # Validate every observed phase rather than freeze the number of projections.
    from oaw_atomsculptor.execution_steps import STEP_TOOL_MODES
    for wire in set(catalogs):
        ds={d['name']:d for t in json.loads(wire) for d in t.get('function_declarations',[])}
        advance=ds['advance_modelling_stage']['parameters_json_schema']
        assert ('requirement_updates' in advance['properties']) == ('validate_modelling_artifact' in ds and 'run_modelling_step' not in ds)
        for name in STEP_TOOL_MODES & ds.keys():
            Draft202012Validator.check_schema(ds[name]['parameters_json_schema'])
    assert executed.count('execute_command')==2 and executed.count('import_atom_structure_file')==1

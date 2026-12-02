"""Delivery repair through actual tool projection and native receipt callbacks."""
import json
from copy import deepcopy
from types import SimpleNamespace as NS
import pytest
from google.adk.tools.function_tool import FunctionTool
from oaw_atomsculptor.delivery import run_delivery_step, validation_step_function, reopen_build_function
from oaw_atomsculptor.execution_steps import typed_step_functions
from oaw_atomsculptor.runtime import _role_definitions
from backend.agents.models import ScopedToolDefinition
from test_optimization_paths import delivery_setup
from test_execution_actions import request, prepare, declarations
from test_execution_steps import setup
from test_workflow import tool
import asyncio
from google.genai import types


def projected(e, functions=()):
    req = request({'advance_modelling_stage', 'finish_task', 'request_conversation_turn', 'stop_sandbox'})
    req.config.tools[0].function_declarations.extend(FunctionTool(f)._get_declaration() for f in functions)
    prepare(e, req)
    return req


@pytest.mark.asyncio
async def test_reselection_can_actually_validate_in_deliver_then_select():
    e, defs, native, stopped, calls = await delivery_setup()
    e.configure_tools([*defs, ScopedToolDefinition('operation:request_conversation_turn','request_conversation_turn','Conversation')])
    args = dict(stage='refine', sandbox='box', structure_path='other.extxyz', reason='Select the requested candidate')
    missing = e.workflow.advance(e, **args)
    assert missing['error']['code'] == 'validation_required'
    assert missing['error']['structure_path'] == 'other.extxyz'
    # Produced input receipt, not a fabricated successful validation.
    e.artifact_handoffs[('box','other.extxyz')] = {'path':'other.extxyz', 'sandbox':'box', 'execution_sequence':e.execution_sequence}
    async def invoke(capability, a):
        if capability == 'operation:run_skill_script':
            calls.append(('validation',a))
            return {'exit_code':0,'command_id':'real-validator', 'stdout':json.dumps({'passed':True,'file':'other.extxyz'})}
        return await native(capability,a)
    validate = validation_step_function(e, defs, invoke, stopped)
    req = projected(e, [validate])
    assert 'validate_modelling_artifact' in declarations(req)
    assert not {'request_conversation_turn','stop_sandbox'} & declarations(req)
    frame=next(json.loads(part.text.split('\n',1)[1]) for content in req.contents for part in content.parts
               if part.text and part.text.startswith('HOST STABLE CONTEXT'))
    assert 'request_conversation_turn' not in frame['authorized_tools']
    result = await validate(sandbox='box', skill='skill-node', structure_path='other.extxyz')
    assert result['ok'], result
    assert 'checkpoint_action' not in result
    selected = e.workflow.advance(e, **args)
    assert selected['ok'], selected
    assert e.workflow.checkpoints[-1]['structure_path'] == 'other.extxyz'
    assert calls[0][0] == 'validation'


@pytest.mark.asyncio
async def test_completed_active_task_reopens_executes_validates_and_imports_new_revision():
    e, defs, native, stopped, calls = await delivery_setup()
    live = {'revision':1}
    async def invoke(capability,a):
        if capability == 'operation:inspect_atom_structure':
            return {'revision':live['revision'],'summary':{'atom_count':80}}
        if capability == 'operation:import_atom_structure_file':
            live['revision'] += 1
            calls.append(('import',a))
            return {'revision':live['revision']}
        if capability == 'operation:write_sandbox_text_file':
            calls.append(('write',a)); return {'written':len(a['content'].encode())}
        if capability == 'operation:execute_command':
            from test_candidate_first_workflow import candidate_report
            from test_measurement_handoffs import record
            calls.append(('execute',a)); return {'exit_code':0,'command_id':'repair-execution','stdout':record(**candidate_report(e))}
        return await native(capability,a)
    delivery = dict(sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure')
    assert (await run_delivery_step(e,defs,invoke,stopped,call_id='first',**delivery))['ok']
    old = deepcopy(e.workflow.checkpoints)
    old_revision = e.confirmed['structure']
    reopen = reopen_build_function(e, stopped)
    assert 'reopen_modelling_build' in declarations(projected(e,[reopen]))
    assert (await reopen(reason='Read-back exposed a real geometry defect'))['ok']
    assert e.workflow.checkpoint_history[-1]['checkpoints'] == old[1:]
    assert e.workflow.checkpoint_history[-1]['confirmations']['structure'] == old_revision
    assert e.workflow.checkpoints == old[:1] and not e.imports and live['revision'] == old_revision
    assert e.workflow.advance(e,'build','box','build.py',structure_path='cnt.extxyz')['error']['code'] == 'execution_required'
    e.sandbox_environments['box'] = {'ready':True}
    functions = typed_step_functions(e,defs,invoke,stopped)
    req = projected(e,functions)
    assert 'run_modelling_step' in declarations(req)
    run = functions[0]
    result = await run(sandbox='box',script_path='repair.py',source="print('repaired')",tool_context=NS(function_call_id='repair'))
    assert result['ok'], result
    decision = e.workflow.advance(e,'observe',outcome='ready',hypothesis='Geometry repaired',measurement='repaired',next_step='Validate candidate')
    assert decision['ok'], decision
    validate = validation_step_function(e,defs,invoke,stopped)
    assert 'validate_modelling_artifact' in declarations(projected(e,[validate]))
    validated = await validate(sandbox='box',skill='skill-node',structure_path='cnt.extxyz')
    assert validated['ok'], validated
    if e.workflow.current == 'build':
        assert e.workflow.advance(e,'build','box','repair.py',structure_path='cnt.extxyz')['ok']
    final = await run_delivery_step(e,defs,invoke,stopped,call_id='repaired-delivery',**delivery)
    assert final['ok'],final
    assert final['revision'] > old_revision and e.confirmed['structure'] == live['revision']
    assert [n for n,a in calls].count('execute') == 1
    assert await tool(e,'finish_task',{'result':{'status':'completed'}},'Task completed.') == 'Task completed.'
    assert (await reopen(reason='Already returned task'))['error']['code']=='reopen_unavailable'


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker',['pending','unconfirmed','closed','unknown'])
async def test_reopen_preserves_history_when_work_is_unresolved_or_task_closed(blocker):
    e, defs, native, stopped, calls = await delivery_setup()
    if blocker == 'pending':e.pending['operation'] = []
    elif blocker == 'unconfirmed':e.imports['structure'] = 3
    elif blocker == 'closed':e.workflow.builder_closed = True
    else:e.delivery_uncertainty['structure'] = {'unknown':True}
    checkpoints = deepcopy(e.workflow.checkpoints)
    result = await reopen_build_function(e,stopped)(reason='Repair')
    assert result['error']['code'] == 'reopen_unavailable'
    assert e.workflow.checkpoints == checkpoints and not e.workflow.checkpoint_history and not calls


@pytest.mark.asyncio
async def test_failed_checker_cache_does_not_execute_or_kill_repair_and_explicit_repeat_executes():
    e, defs, native, stopped, calls = await delivery_setup()
    defs.append(ScopedToolDefinition('operation:stage_atom_structure_file','stage_atom_structure_file','Stage'))
    executions=[]
    external={}
    async def invoke(capability,a):
        if capability == 'operation:inspect_atom_structure' and external:
            return {'revision':external['revision']}
        if capability == 'operation:stage_atom_structure_file':
            return {'file_name':'atomsculptor-observed.json','revision':a['expected_revision']}
        if capability == 'operation:execute_command':
            executions.append(a);return {'command_id':f'checker-{len(executions)}','exit_code':0,'stdout':json.dumps({'checks':{'vacuum':False}})}
        return await native(capability,a)
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'check.py','content':'print(1)'},{'written':8})
    kwargs=dict(sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure',readback_script='check.py')
    first=await run_delivery_step(e,defs,invoke,stopped,call_id='first',**kwargs)
    assert first['readback_check']['status'] == 'reported_fail'
    for i in range(3):
        cached=await run_delivery_step(e,defs,invoke,stopped,call_id=f'retry-{i}',**kwargs)
        assert cached['error']['code'] == 'unchanged_delivery_check' and not cached['error']['command_dispatched']
        await e.tool_callbacks('structure_builder')['after_tool_callback'](NS(name='run_delivery_step'),kwargs,NS(function_call_id=f'retry-{i}'),cached)
        assert not e.block_reason
    assert len(executions)==1
    assert 'reopen_modelling_build' in e.actions.next_action(e)[1]
    await run_delivery_step(e,defs,invoke,stopped,call_id='repeat',repeat_purpose='Confirm an observed result',**kwargs)
    assert len(executions)==2
    e.environment_revisions['box']=2
    await run_delivery_step(e,defs,invoke,stopped,call_id='new-environment',**kwargs)
    assert len(executions)==3
    external['revision']=9
    changed=await run_delivery_step(e,defs,invoke,stopped,call_id='external-change',**kwargs)
    assert changed['error']['code']=='delivery_read_back_required'
    assert len(executions)==3 and 'structure' not in e.confirmed


@pytest.mark.asyncio
async def test_same_mode_refinement_is_noop_then_actionable_rejection_not_terminal():
    e, defs, native, stopped, calls=await delivery_setup()
    args=dict(stage='refine',delivery='document',reason='Repair geometry')
    first=e.workflow.advance(e,**args)
    assert first['ok'] and first['changed'] is False
    for i in range(3):
        result=e.workflow.advance(e,**args)
        assert result['error']['code']=='unchanged_delivery_mode'
        await e.tool_callbacks('structure_builder')['after_tool_callback'](NS(name='advance_modelling_stage'),args,NS(function_call_id=f'mode-{i}'),result)
        assert not e.block_reason
    assert e.workflow.current=='deliver' and not calls


@pytest.mark.asyncio
async def test_new_path_rewrite_normalizes_but_native_existing_file_never_overwrites():
    e,calls,run=await setup()
    result=await run(action_mode='rewrite')
    assert result['ok'] and result['step']['action_mode']=='new' and result['step']['normalized_from']=='rewrite'
    assert not calls[0][1].get('overwrite')
    # Remove only run-local knowledge; native disk fixture still contains the file.
    e.scripts.clear();e.script_sources.clear()
    result=await run(action_mode='rewrite')
    assert not result['ok']
    assert [n for n,a in calls].count('execute_command')==1
    assert not calls[-1][1].get('overwrite')


def test_builder_role_omits_conversation_handoff_but_keeps_native_execution():
    defs=[ScopedToolDefinition('operation:'+name,name,'Native') for name in
          ['request_conversation_turn','send_conversation_message','execute_command','run_skill_script','inspect_atom_structure']]
    assert {d.name for d in _role_definitions(defs,'structure_builder')} == {'execute_command','run_skill_script','inspect_atom_structure'}


@pytest.mark.asyncio
async def test_revised_checker_is_disclosed_in_acceptance_without_claiming_semantic_equivalence():
    e, defs, native, stopped, calls=await delivery_setup()
    defs.append(ScopedToolDefinition('operation:stage_atom_structure_file','stage_atom_structure_file','Stage'))
    attempt=0
    async def invoke(capability,a):
        nonlocal attempt
        if capability=='operation:stage_atom_structure_file':return {'file_name':'atomsculptor-observed.json','revision':a['expected_revision']}
        if capability=='operation:execute_command':
            attempt+=1
            return {'exit_code':0,'command_id':f'checker-{attempt}','stdout':json.dumps({'checks':{'old_extra_condition':False} if attempt==1 else {'requested_condition':True}})}
        return await native(capability,a)
    args=dict(sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure',readback_script='verify.py')
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'verify.py','content':'print(1)'},{'written':8})
    first=await run_delivery_step(e,defs,invoke,stopped,call_id='first',**args)
    assert not first['ok']
    await tool(e,'write_sandbox_text_file',{'sandbox':'box','path':'verify.py','content':'print(2)'},{'written':8})
    last=await run_delivery_step(e,defs,invoke,stopped,call_id='corrected',**args)
    assert last['ok'],last
    history=last['scientific_acceptance']['checker_revision_history']
    assert history['removed_or_renamed_checks']==['old_extra_condition']
    assert history['added_checks']==['requested_condition']
    assert history['prior_failed_attempts']==1 and len(history['versions'])==2
    assert '语义等价性未独立确认' in last['scientific_acceptance']['summary']
    assert last['readback_check_history'][0]['checks']['old_extra_condition'] is False
    assert [n for n,a in calls].count('import_atom_structure_file')==1

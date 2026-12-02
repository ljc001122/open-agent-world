"""Regression coverage for final correction schemas and checker preparation."""
import json
import subprocess
import sys
import pytest
from backend.agents.models import ScopedToolDefinition
from oaw_atomsculptor.delivery import run_delivery_step
from oaw_atomsculptor.tool_catalog import prepare_provider_request
from oaw_atomsculptor.execution_steps import workflow_argument_error
from test_execution_actions import request, prepare
from test_execution_steps import setup
from test_optimization_paths import delivery_setup
import asyncio
from pathlib import Path

@pytest.mark.asyncio
async def test_final_correction_schema_reuses_real_missing_field_contract():
    e,_,_ = await setup()
    req=request({'advance_modelling_stage','finish_task'})
    prepare(e,req)
    args={'stage':'refine','outcome':'continue','assumption_invalid':False}
    error=workflow_argument_error('advance_modelling_stage',args,evidence=e)['error']
    hooks=e.tool_callbacks('structure_builder')
    from types import SimpleNamespace as NS
    await hooks['after_tool_callback'](NS(name='advance_modelling_stage'),args,NS(function_call_id='missing'),{'ok':False,'error':error})
    final=prepare_provider_request(e,'structure_builder',req)
    schema=next(d.parameters_json_schema for t in final.config.tools for d in t.function_declarations if d.name=='advance_modelling_stage')
    assert {'stage','outcome','reason'} <= set(schema['required'])
    assert schema['properties']['stage']['enum']==['refine']
    assert list(schema['properties'])[:4]==['stage','outcome','assumption_invalid','reason']
    corrected={**args,'reason':'Keep measured results; continue the local repair.'}
    assert workflow_argument_error('advance_modelling_stage',corrected,evidence=e) is None
    e.correction_feedback=None
    fresh=prepare_provider_request(e,'structure_builder',request({'advance_modelling_stage'}))
    assert next(d.parameters_json_schema for t in fresh.config.tools for d in t.function_declarations)['required']==['stage']

@pytest.mark.asyncio
@pytest.mark.parametrize('saved',[False,True])
async def test_native_checker_file_read_precedes_any_import(saved):
    e,defs,native,stopped,calls=await delivery_setup()
    defs.append(ScopedToolDefinition('operation:read_sandbox_file','read_sandbox_file','Read'))
    e.configure_tools(defs)
    seen=[]
    async def invoke(cap,args):
        seen.append(cap)
        if cap=='operation:read_sandbox_file':
            return {'text':'#'} if saved else {'error':{'code':'not_found'}}
        return await native(cap,args)
    result=await run_delivery_step(e,defs,invoke,stopped,call_id='check',sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure',readback_script='checks/check.py')
    assert seen[0]=='operation:read_sandbox_file'
    if not saved:
        assert result['error']['code']=='delivery_arguments'
        assert not calls and not e.imports
    else:
        assert 'operation:import_atom_structure_file' in seen

@pytest.mark.asyncio
async def test_checker_helper_is_importable_beside_checker_before_import(tmp_path):
    e,defs,native,stopped,calls=await delivery_setup()
    e.steps.enable_helpers()
    source=f'from {e.steps.helper_module} import emit_checks\nemit_checks(checks={{"geometry": True}})\n'
    e.script_sources[('box','checks/verify.py')]=source
    folder=tmp_path/'checks';folder.mkdir();(folder/'verify.py').write_text(source)
    defs.append(ScopedToolDefinition('operation:stage_atom_structure_file','stage_atom_structure_file','Stage'))
    e.configure_tools(defs)
    order=[]
    async def invoke(cap,args):
        order.append(cap)
        if cap=='operation:write_sandbox_text_file':
            (tmp_path/args['path']).write_text(args['content'])
            return {'written':len(args['content'].encode())}
        if cap=='operation:import_atom_structure_file':
            assert list(folder.glob('_oaw_modelling_*.py'))
        if cap=='operation:stage_atom_structure_file':
            return {'file_name':'readback.json','revision':args['expected_revision']}
        if cap=='operation:execute_command':
            result=subprocess.run([sys.executable,*args['argv'][1:]],cwd=tmp_path,text=True,capture_output=True,timeout=15)
            return {'exit_code':result.returncode,'command_id':'real-check','stdout':result.stdout,'stderr':result.stderr}
        return await native(cap,args)
    result=await run_delivery_step(e,defs,invoke,stopped,call_id='check',sandbox='box',skill='skill-node',structure_path='cnt.extxyz',target='structure',readback_script='checks/verify.py')
    assert result['ok'],result
    assert result['readback_check']['checks']=={'geometry':True}
    assert order.index('operation:write_sandbox_text_file')<order.index('operation:import_atom_structure_file')

@pytest.mark.asyncio
async def test_exhausted_protocol_repair_returns_specialist_then_closes_coordinator():
    from types import SimpleNamespace as NS
    from google.genai import types
    from oaw_atomsculptor.harness import HarnessStopped
    e,_,_=await setup()
    args={'stage':'refine','outcome':'continue'}
    error=workflow_argument_error('advance_modelling_stage',args,evidence=e)
    def reject():
        e.record_rejection('structure_builder','advance_modelling_stage',args,error)
        for row in e._rejected_actions.values():row['feedback_offered']=True
    for _ in range(e.limits.repeated_error_limit):reject()
    first=e.protocol_handoff_response('structure_builder',NS(types=types))
    assert first.content.parts[0].function_call.name=='finish_task'
    for _ in range(e.limits.repeated_error_limit):reject()
    second=e.protocol_handoff_response('structure_builder',NS(types=types))
    result=json.loads(second.content.parts[0].function_call.args['result'])
    assert result['status']=='blocked' and result['host_handoff']['terminal']
    final=prepare_provider_request(e,'atom_sculptor',request({'structure_builder','planner'}))
    assert not final.config.tools and final.config.tool_config is None
    assert 'HOST FINAL CLOSEOUT' in final.contents[-1].parts[0].text
    with pytest.raises(HarnessStopped):e.require_read_back()

@pytest.mark.asyncio
async def test_quoted_request_dedup_preserves_new_coordinator_guidance():
    from google.genai import types
    e,_,_=await setup()
    guidance='Original: '+json.dumps(e.original_request,ensure_ascii=False)+'\nKeep this new correction.'
    part=types.Part(function_call=types.FunctionCall(name='structure_builder',args={'request':guidance}))
    assert e.workflow.accept_delegations(e,'atom_sculptor',[part]) is None
    text=part.function_call.args['request']
    tail=json.loads(text.split('COORDINATOR GUIDANCE (suggestion, not new user requirements or verified evidence):\n')[1].splitlines()[0])
    assert e.original_request not in tail and 'Keep this new correction.' in tail

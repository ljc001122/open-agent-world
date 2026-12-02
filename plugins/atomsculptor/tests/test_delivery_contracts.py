"""Delivery routing and CLI contracts without model/network or generated execution."""
import ast
import asyncio
import importlib.util
from types import SimpleNamespace

import pytest
from google.genai import types

from backend.agents.models import ScopedToolDefinition
from open_agent_world.plugin_api import AgentRuntimeError
from oaw_atomsculptor.delivery import DeliveryArguments, _validate_argv, _skill_argv, run_delivery_step
from oaw_atomsculptor.harness import HarnessLimits
from test_execution_actions import setup, request, prepare, declarations
from test_optimization_paths import delivery_setup
from test_workflow import activate, execute, tool

from skill_materialization import skill_scripts
from pathlib import Path
SCRIPTS = skill_scripts("structure_inspect")


def signature_parser(command):
    # Use the production CLI and exact bundled function signature. Do not load
    # scientific imports or execute that function's body in backend tests.
    spec = importlib.util.spec_from_file_location('contract_cli', SCRIPTS / 'oaw_runtime.py')
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    node = next(n for n in ast.parse((SCRIPTS / 'structure_inspect.py').read_text()).body
                if isinstance(n, ast.FunctionDef) and n.name == command)
    node.body = [ast.Pass()]
    tree = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    validation_spec = importlib.util.spec_from_file_location('contract_validation', SCRIPTS / 'structure_validation.py')
    validation = importlib.util.module_from_spec(validation_spec); validation_spec.loader.exec_module(validation)
    namespace = {'DistanceMode': validation.DistanceMode}
    exec(compile(tree, '<trusted signature only>', 'exec'), namespace)
    return module.build_cli_parser(prog='contract', description_lines=[], tool_functions={command: namespace[command]})


@pytest.mark.parametrize('boolean', [True, False, 'true', 'false'])
def test_actual_signature_parser_accepts_folder_and_explicit_boolean_values(boolean):
    argv = _validate_argv('folder/candidate.extxyz', {'expected_count': 80, 'nonperiodic': boolean,
                                                   'require_connected': False, 'folder': '.'})
    parsed = signature_parser('validate_structure').parse_args(argv)
    assert parsed.folder == '.' and parsed.file_name == 'folder/candidate.extxyz'
    assert parsed.nonperiodic == str(boolean).lower()
    assert parsed.require_connected == 'false'
    converted = _skill_argv('to_atomsculptor_document', {'folder': '.', 'file_name': 'folder/candidate.extxyz',
                                                      'output_name': 'candidate.json'})
    assert signature_parser('to_atomsculptor_document').parse_args(converted).output_name == 'candidate.json'


@pytest.mark.parametrize('values,field', [({'--folder': '.'}, '--folder'), ({'expected_count': True}, 'expected_count'),
    ({'expected_count': '80'}, 'expected_count'), ({'min_vacuum': float('nan')}, 'min_vacuum'),
    ({'min_vacuum': 10 ** 500}, 'min_vacuum'), ({'nonperiodic': 'maybe'}, 'nonperiodic'),
    ({'folder': []}, 'folder'), ({'folder': 'other'}, 'folder'), ({'file_name': 'other.xyz'}, 'file_name'),
    ({'unknown': 2}, 'unknown'), ({'distance_mode': 'minimum_image'}, 'distance_mode')])
def test_delivery_rejects_invalid_or_conflicting_arguments_before_any_dispatch(values, field):
    with pytest.raises(DeliveryArguments) as e:
        _validate_argv('candidate.extxyz', values)
    assert field in {issue['field'] for issue in e.value.issues}


def test_validation_enum_is_shared_by_host_schema_native_cli_and_validator():
    from typing import get_args
    from oaw_atomsculptor.delivery import validation_schema
    from test_geometry_validation import validation
    choices = get_args(validation.DistanceMode)
    assert tuple(validation_schema()['properties']['distance_mode']['enum']) == choices
    parser = signature_parser('validate_structure')
    for value in choices:
        argv = _validate_argv('candidate.extxyz', {'distance_mode': value})
        assert parser.parse_args(argv).distance_mode == value
    with pytest.raises(SystemExit) as caught:
        parser.parse_args(['validate_structure', '--folder', '.', '--file-name', 'candidate.extxyz',
                           '--distance-mode', 'minimum_image'])
    assert caught.value.code == 2


@pytest.mark.asyncio
async def test_invalid_validation_enum_never_dispatches_and_native_input_failure_is_not_scientific_failure():
    from oaw_atomsculptor.delivery import validation_step_function
    from test_candidate_first_workflow import start_direct, candidate_report
    from test_measurement_handoffs import execute as measured_execute, record
    e = await start_direct('document')
    await measured_execute(e, 'build.py', record(**candidate_report(e)))
    definitions = [ScopedToolDefinition('operation:run_skill_script', 'run_skill_script', 'Native Skill')]
    e.configure_tools(definitions)
    calls = []
    async def invoke(capability, args):
        import json
        calls.append(args)
        return {'command_id': 'validator', 'exit_code': 1, 'stdout': json.dumps({
            'file': 'cnt.extxyz', 'passed': False, 'validation_status': 'unsupported',
            'error': 'Periodic distances require a finite nonsingular cell'})}
    validate = validation_step_function(e, definitions, invoke, asyncio.Event())
    result = await validate(sandbox='box', skill='inspector', structure_path='cnt.extxyz',
                            checks={'distance_mode': 'minimum_image'})
    assert result['error']['code'] == 'validation_arguments' and not calls
    assert result['error']['issues'][0]['allowed_values'] == ['auto', 'finite', 'periodic']
    result = await validate(sandbox='box', skill='inspector', structure_path='cnt.extxyz', checks={'distance_mode': 'periodic'})
    assert result['error']['code'] == 'validation_unavailable' and result['error']['command_dispatched']
    assert result['error']['kind'] == 'native_dependency'
    assert len(calls) == 1 and not e.outputs and 'checkpoint_action' not in result
    await e.tool_callbacks('structure_builder')['after_tool_callback'](SimpleNamespace(name='validate_modelling_artifact'),
        {'sandbox': 'box', 'structure_path': 'cnt.extxyz'}, SimpleNamespace(function_call_id='validation-result'), result)
    assert e.correction_feedback['kind'] == 'native_dependency'
    prepare(e, request({'advance_modelling_stage', 'finish_task'}))
    assert 'rejected before command dispatch' not in e.actions.last_action


@pytest.mark.asyncio
@pytest.mark.parametrize("converted_original", [True, False])
@pytest.mark.parametrize("conversion_waited", [True, False])
async def test_delivery_rechecks_selected_candidate_after_validation(converted_original, conversion_waited):
    import json
    e, definitions, _, stopped, _ = await delivery_setup()
    e.workflow.checkpoints[-1]["selected_candidate"] = {
        "sandbox": "box", "path": "cnt.extxyz", "version_id": "original-version", "content_digest": "original-bytes"}
    calls = []
    conversion = {"exit_code": 0, "status": "completed", "command_id": "conversion",
        "operation_id": "conversion", "stdout": json.dumps({"input_structure_file": "cnt.extxyz",
            "output_document_file": "new-cnt.json",
            "content_digest": "original-bytes" if converted_original else "replacement-bytes"}),
        "saved_outputs": [{"path": "new-cnt.json", "version_id": "converted-document"}]}

    async def invoke(capability, args):
        name = capability.removeprefix("operation:")
        calls.append(name)
        if name == "run_skill_script" and args["argv"][0] == "validate_structure":
            return {"exit_code": 0, "stdout": json.dumps({
                "file": "cnt.extxyz", "passed": True, "content_digest": "original-bytes"})}
        if name == "run_skill_script":
            return {"status": "running", "operation_id": "conversion"} if conversion_waited else conversion
        if name == "wait_sandbox_operation":
            assert args["operation_id"] == "conversion"
            return conversion
        if name == "inspect_atom_structure":
            return {"revision": 2 if "import_atom_structure_file" in calls else 1}
        assert name == "import_atom_structure_file"
        assert args["file_name"] == "new-cnt.json"
        return {"revision": 2}

    result = await run_delivery_step(e, definitions, invoke, stopped, call_id="delivery",
        sandbox="box", skill="skill", structure_path="cnt.extxyz", target="structure", validate={"expected_count": 80})
    if converted_original:
        assert result["ok"] and e.workflow.current == "complete"
        assert e.confirmed["structure"] == 2 and calls.count("import_atom_structure_file") == 1
    else:
        assert result["error"]["code"] == "candidate_version_mismatch"
        assert calls == ["run_skill_script", "run_skill_script"] + (["wait_sandbox_operation"] if conversion_waited else [])
        assert e.workflow.current == "deliver" and not e.imports


@pytest.mark.asyncio
async def test_invalid_arguments_can_be_corrected_without_running_an_operation_or_replanning():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    rejected = await run_delivery_step(e, definitions, invoke, stopped, **args, validate={'--nonperiodic': True})
    assert rejected['error']['code'] == 'delivery_arguments' and not calls
    prepare(e, request({'run_delivery_step', 'finish_task', 'advance_modelling_stage'}))
    assert 'Correct only' in e.actions.last_action
    result = await run_delivery_step(e, definitions, invoke, stopped, **args, validate={'nonperiodic': True})
    assert result['ok'] and e.delivery_issue is None
    assert e.workflow.current == 'complete'
    assert sum(name == 'import_atom_structure_file' for name, _ in calls) == 1


@pytest.mark.asyncio
async def test_actual_cli_rejection_is_interface_blocker_and_does_not_retry_or_import():
    e, definitions, _, stopped, calls = await delivery_setup()
    async def invoke(capability, args):
        calls.append((capability, args))
        return {'exit_code': 2, 'command_id': 'parse-failed', 'stderr': 'required CLI parameter missing'}
    result = await run_delivery_step(e, definitions, invoke, stopped, call_id='delivery', sandbox='box',
                                    skill='skill', structure_path='cnt.extxyz', target='structure', validate={})
    assert result['error']['code'] == 'delivery_cli_error' and len(calls) == 1
    req = request({'run_delivery_step', 'finish_task', 'advance_modelling_stage'})
    prepare(e, req)
    assert declarations(req) == {'finish_task'}
    assert not e.imports and e.workflow.host_signal is None


@pytest.mark.asyncio
async def test_native_confirmed_target_can_fill_omission_but_multiple_targets_are_not_guessed():
    e, _, _, _, _ = await delivery_setup()
    e.imports['structure'] = e.confirmed['structure'] = 2
    result = e.workflow.advance(e, 'deliver')
    assert result['ok'] and result['checkpoint']['target'] == 'structure'
    e, _, _, _, _ = await delivery_setup()
    e.imports.update(one=2, two=3); e.confirmed.update(one=2, two=3)
    rejected = e.workflow.advance(e, 'deliver')
    assert rejected['error']['code'] == 'delivery_target_required' and rejected['error']['field'] == 'target'
    assert e.workflow.current == 'deliver'
    assert e.workflow.advance(e, 'deliver', target='two')['checkpoint']['revision'] == 3


@pytest.mark.asyncio
async def test_unknown_import_and_unconfirmed_revision_cannot_close_delivery():
    e, _, _, _, _ = await delivery_setup()
    e.imports['structure'] = 2
    rejected = e.workflow.advance(e, 'deliver')
    assert rejected['error']['code'] == 'read_back_required' and rejected['error']['target'] == 'structure'
    assert rejected['error']['imported_revision'] == 2
    e.confirmed['structure'] = 2; e.delivery_uncertainty['structure'] = {'file': 'unknown.json'}
    assert e.workflow.advance(e, 'deliver')['error']['code'] == 'delivery_import_unknown'


@pytest.mark.asyncio
async def test_confirmed_manual_delivery_closes_without_revalidation_conversion_or_import():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    e.imports['structure'] = e.confirmed['structure'] = 2
    req = request({'run_delivery_step', 'advance_modelling_stage', 'finish_task'})
    prepare(e, req)
    assert declarations(req) == {'advance_modelling_stage', 'finish_task'}
    stage = next(d for t in req.config.tools for d in t.function_declarations if d.name == 'advance_modelling_stage')
    assert 'target' in stage.parameters_json_schema['properties']
    assert 'exact authorized Structure target' in stage.parameters_json_schema['properties']['target']['description']
    assert {'deliver','refine'} <= set(stage.parameters_json_schema['properties']['stage']['enum'])
    result = await run_delivery_step(e, definitions, invoke, stopped, call_id='delivery', sandbox='box',
                                    skill='skill', structure_path='cnt.extxyz', target='structure', validate={})
    assert result['ok'] and result['receipt_reused'] and not calls
    assert result['read_back']['revision'] == 2 and result['read_back']['summary'] is None
    assert e.workflow.current == 'complete'
    prepare(e, req := request({'run_delivery_step', 'advance_modelling_stage', 'finish_task'}))
    assert declarations(req) == {'finish_task','advance_modelling_stage'}


@pytest.mark.asyncio
@pytest.mark.parametrize('has_summary', [False, True])
async def test_delivery_exposes_native_read_back_scope_without_extra_inspection(has_summary):
    e, definitions, invoke, stopped, calls = await delivery_setup()
    from oaw_atomsculptor import _structure_overview
    from oaw_atomsculptor.structure import Atom, StructureDocument
    document = StructureDocument(atoms=[Atom(id=i, symbol='C', x=i, y=0, z=0) for i in range(80)]).model_dump(mode='json')
    async def native(capability, args):
        result = await invoke(capability, args)
        if capability == 'operation:inspect_atom_structure':
            result = _structure_overview(document, revision=result['revision'], detail='summary', offset=0, limit=10)
        if capability in {'operation:inspect_atom_structure', 'operation:import_atom_structure_file'}:
            result = dict(result)
            if has_summary:
                result['summary'] = {'atom_count': 80, 'selected_atom_count': 0}
            else:
                result.pop('summary', None)
        return result
    result = await run_delivery_step(e, definitions, native, stopped, call_id='delivery', sandbox='box',
                                    skill='skill-node', structure_path='cnt.extxyz', target='structure')
    assert result['ok'] and result['read_back']['revision'] == result['import']['revision'] == 2
    assert result['read_back']['source'] == 'native_inspect_atom_structure'
    assert result['read_back']['summary'] == ({'atom_count': 80, 'selected_atom_count': 0} if has_summary else None)
    assert result['read_back']['structure']['formula'] == 'C80'
    assert result['read_back']['structure']['atom_count'] == 80
    assert 'atoms' not in result['read_back']['structure']
    assert result['confirmation']['atom_count_match'] is (True if has_summary else None)
    assert 'not re-run' in result['confirmation']['scope']
    delivery, = e.confirmed_deliveries()
    assert delivery['read_back'] == result['read_back']
    assert delivery['confirmation'] == result['confirmation']
    e.imports['structure'] = 3
    assert e.confirmed_deliveries() == []
    assert sum(n == 'inspect_atom_structure' for n, _ in calls) == 2
    assert sum(n == 'import_atom_structure_file' for n, _ in calls) == 1


@pytest.mark.asyncio
async def test_delivery_does_not_claim_confirmation_for_a_mismatched_read_back_count():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    async def native(capability, args):
        result = await invoke(capability, args)
        if capability == 'operation:import_atom_structure_file':
            return {**result, 'summary': {'atom_count': 80}}
        if capability == 'operation:inspect_atom_structure' and e.imports:
            return {**result, 'summary': {'atom_count': 79}}
        return result
    result = await run_delivery_step(e, definitions, native, stopped, call_id='delivery', sandbox='box',
                                    skill='skill-node', structure_path='cnt.extxyz', target='structure')
    assert result['error']['code'] == 'delivery_read_back_required'
    assert e.workflow.current == 'deliver' and not e.confirmed
    assert sum(n == 'import_atom_structure_file' for n, _ in calls) == 1


@pytest.mark.asyncio
async def test_stagnation_closes_verified_delivery_once_then_allows_final_report():
    e, _, _, _, _ = await delivery_setup()
    e.limits = HarnessLimits(model_requests_without_progress=2)
    e.imports['structure'] = e.confirmed['structure'] = 2
    for _ in range(4):
        prepare(e, request({'advance_modelling_stage', 'finish_task'}))
    assert e.workflow.current == 'complete'
    assert len([x for x in e.workflow.checkpoints if x['stage'] == 'deliver']) == 1
    assert e.actions.allowed == {'finish_task', 'inspect_atom_structure', 'reopen_modelling_build','advance_modelling_stage','validate_modelling_artifact','read_modelling_source'}
    prepare(e, request({'advance_modelling_stage', 'finish_task'}))
    with pytest.raises(AgentRuntimeError, match='checkpoints complete, but final reporting stalled'):
        prepare(e, request({'advance_modelling_stage', 'finish_task'}))
    assert e.workflow.current == 'complete'


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['ambiguous', 'other_unconfirmed', 'unconfirmed', 'unknown'])
async def test_stagnation_never_fills_ambiguous_unconfirmed_or_unknown_delivery(state):
    e, _, _, _, _ = await delivery_setup()
    e.limits = HarnessLimits(model_requests_without_progress=2)
    e.imports['structure'] = 2
    if state != 'unconfirmed':
        e.confirmed['structure'] = 2
    if state == 'ambiguous':
        e.imports['other'] = e.confirmed['other'] = 3
    if state == 'other_unconfirmed':
        e.imports['other'] = 3
    if state == 'unknown':
        e.delivery_uncertainty['structure'] = {'file': 'unknown.json'}
    for _ in range(2):
        prepare(e, request({'advance_modelling_stage', 'finish_task'}))
    with pytest.raises(AgentRuntimeError, match='no new execution/assessment/checkpoint'):
        prepare(e, request({'advance_modelling_stage', 'finish_task'}))
    assert e.workflow.current == 'deliver'
    assert not any(c['stage'] == 'deliver' for c in e.workflow.checkpoints)


@pytest.mark.asyncio
async def test_deliver_schema_keeps_target_even_with_a_later_unassessed_script():
    e, _, _, _, _ = await delivery_setup()
    await execute(e, 'later.py', result={'exit_code': 0, 'stdout': 'later diagnostic'})
    e.experiment_records.pop((e.latest_experiment().execution_sequence, e.workflow.plan_revision))
    e.imports['structure'] = e.confirmed['structure'] = 2
    req = request({'advance_modelling_stage', 'finish_task'})
    prepare(e, req)
    schema = next(d for t in req.config.tools for d in t.function_declarations
                  if d.name == 'advance_modelling_stage').parameters_json_schema
    from jsonschema import Draft202012Validator
    assert Draft202012Validator(schema).is_valid({'stage': 'deliver'})  # target depends on delivery mode; host checks actual obligations
    assert Draft202012Validator(schema).is_valid({'stage': 'deliver', 'target': 'structure'})


@pytest.mark.asyncio
async def test_unconfirmed_deliver_does_not_require_assessing_a_later_script():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    await execute(e, 'later.py', result={'exit_code': 0, 'stdout': 'later diagnostic'})
    e.experiment_records.pop((e.latest_experiment().execution_sequence, e.workflow.plan_revision))
    req = request({'advance_modelling_stage', 'finish_task'})
    prepare(e, req)
    schema = next(d for t in req.config.tools for d in t.function_declarations
                  if d.name == 'advance_modelling_stage').parameters_json_schema
    assert {'deliver','refine'} <= set(schema['properties']['stage']['enum'])
    assert 'outcome' not in schema['required']
    from jsonschema import Draft202012Validator
    assert Draft202012Validator(schema).is_valid({'stage': 'deliver'})  # target depends on delivery mode; host checks actual obligations
    assert Draft202012Validator(schema).is_valid({'stage': 'deliver', 'target': 'structure'})
    assert e.workflow.advance(e, 'deliver', target='structure')['error']['code'] == 'read_back_required'
    result = await run_delivery_step(e, definitions, invoke, stopped, call_id='delivery', sandbox='box',
                                    skill='skill-node', structure_path='cnt.extxyz', target='structure')
    assert result['ok'] and e.workflow.current == 'complete'
    assert len([c for c in calls if c[0] == 'import_atom_structure_file']) == 1


@pytest.mark.asyncio
async def test_parallel_reads_do_not_require_any_computation_or_reset_progress():
    e = setup(names={'read_skills', 'preview_file'})
    parts = [types.Part(function_call=types.FunctionCall(name=n, args={}))
             for n in ('read_skills', 'preview_file')]
    assert not e.actions.dependent_batch(e, parts)
    parts.append(types.Part(function_call=types.FunctionCall(name='execute_command', args={})))
    assert e.actions.dependent_batch(e, parts)


@pytest.mark.asyncio
async def test_assessment_only_and_read_dependencies_remain_available_without_new_placeholder_script():
    names = {'write_sandbox_text_file', 'execute_command', 'advance_modelling_stage', 'finish_task',
             'read_skills', 'preview_file', 'run_skill_script', 'inspect_sandbox'}
    e = setup(names=names); await activate(e, delivery='report')
    e.steps.available = True
    await tool(e, 'inspect_sandbox', {'sandbox': 'box'}, {'state': 'ready'})
    await tool(e, 'write_sandbox_text_file', {'sandbox': 'box', 'path': 'probe.py', 'content': 'print(32)'}, {'written': 9})
    await tool(e, 'execute_command', {'sandbox': 'box', 'argv': ['python3', 'probe.py']},
               {'exit_code': 0, 'command_id': 'actual-probe', 'stdout': 'count=32'})
    req = request(names | {'run_modelling_step'}); prepare(e, req)
    assert {'read_skills', 'preview_file', 'advance_modelling_stage'} <= declarations(req)
    assert 'assessment-only' in e.actions.last_action
    before = e.execution_sequence
    assert await tool(e, 'read_skills', {}, {'instructions': 'Fixture guidance'}) == {'instructions': 'Fixture guidance'}
    assert e.execution_sequence == before and len(e.scripts) == 1
    observed = e.workflow.advance(e, 'observe', hypothesis='Count input', measurement='count=32',
                                  outcome='ready', next_step='Advance the probe checkpoint')
    assert observed['ok'] and e.execution_sequence == before


@pytest.mark.asyncio
async def test_real_adk_delivery_declaration_carries_typed_acceptance_parameters():
    from google.adk.tools.function_tool import FunctionTool
    from oaw_atomsculptor.delivery import delivery_step_function
    e, definitions, invoke, stopped, _ = await delivery_setup()
    declaration = FunctionTool(delivery_step_function(e, definitions, invoke, stopped))._get_declaration()
    req = request({'advance_modelling_stage', 'finish_task'})
    req.config.tools[0].function_declarations.append(declaration)
    prepare(e, req)
    declaration = next(d for t in req.config.tools for d in t.function_declarations if d.name=='run_delivery_step')
    schema = declaration.parameters_json_schema
    assert declaration.parameters is None
    assert schema['properties']['validate']['additionalProperties'] is False
    assert schema['properties']['validate']['properties']['nonperiodic']['type'] == 'boolean'
    assert schema['properties']['validate']['properties']['distance_mode']['enum'] == ['auto', 'finite', 'periodic']
    assert '--folder' not in schema['properties']['validate']['properties']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['tool_timeout', 'tool_execution_error', 'tool_cancelled', 'exception', 'cancel', 'unexpected', 'missing_response'])
async def test_uncertain_import_cannot_be_replayed(failure):
    import asyncio
    e, definitions, invoke, stopped, calls = await delivery_setup()
    async def interrupted(capability, args):
        if capability.endswith(':import_atom_structure_file'):
            # Model the mutation being committed before its response is lost.
            await invoke(capability, args)
            if failure == 'exception':
                raise TimeoutError('response lost')
            if failure == 'cancel':
                raise asyncio.CancelledError()
            if failure == 'unexpected':
                raise RuntimeError('response lost after import')
            if failure == 'missing_response':
                return {}
            return {'ok': False, 'error': {'code': failure}}
        return await invoke(capability, args)
    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    result = await run_delivery_step(e, definitions, interrupted, stopped, **args)
    assert result['error']['code'] == 'delivery_import_unknown'
    assert 'structure' in e.delivery_uncertainty
    again = await run_delivery_step(e, definitions, invoke, stopped, **args)
    assert again['error']['code'] == 'delivery_import_unknown'
    assert sum(name == 'import_atom_structure_file' for name, _ in calls) == 1
    assert not e.confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize('raised, replaced', [(False, False), (True, False), (False, True)])
async def test_revision_conflict_remains_repairable_without_unknown_import_lock(raised, replaced):
    e, definitions, invoke, stopped, calls = await delivery_setup()
    async def conflict(capability, args):
        if capability.endswith(':import_atom_structure_file'):
            if raised:
                from backend.errors import RevisionConflictError
                raise RevisionConflictError('Live target revision changed')
            return {'ok': False, 'error': {'code': 'revision_conflict'}}
        return await invoke(capability, args)
    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    result = await run_delivery_step(e, definitions, conflict, stopped, **args)
    assert result['error']['code'] == 'delivery_import_failed'
    assert not e.delivery_uncertainty
    assert e.delivery_issue['code'] == 'delivery_resume_import'
    assert not any(name == 'import_atom_structure_file' for name, _ in calls)
    if replaced:
        await tool(e, 'write_sandbox_text_file', {'sandbox': 'box', 'path': 'cnt.json', 'content': '{}'},
                   {'written': 2})
    before_retry = len(calls)
    resumed = await run_delivery_step(e, definitions, invoke, stopped, **args)
    assert resumed['ok'] and resumed['steps'][1]['receipt_reused'] == (not replaced)
    assert [name for name, _ in calls[before_retry:]] == (
        (['run_skill_script'] if replaced else [])
        + ['inspect_atom_structure', 'import_atom_structure_file', 'inspect_atom_structure'])


@pytest.mark.asyncio
async def test_delivery_does_not_retry_when_host_loses_its_conversion_receipt():
    e, definitions, invoke, stopped, calls = await delivery_setup()

    async def lose_export(capability, args):
        if capability.endswith(':inspect_atom_structure'):
            e.outputs.pop(('box', 'cnt.json'), None)
        return await invoke(capability, args)

    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    first = await run_delivery_step(e, definitions, lose_export, stopped, **args)
    issue = first['error']
    assert issue['code'] == 'delivery_receipt_conflict'
    assert issue['step'] == 'import' and issue['document_file'] == 'cnt.json'
    assert issue['conversion_command_id'] == 'c1' and issue['command_dispatched'] is False
    count = len(calls)
    repeated = await run_delivery_step(e, definitions, invoke, stopped, **args)
    assert repeated['error']['code'] == issue['code'] and len(calls) == count
    assert not any(name == 'import_atom_structure_file' for name, _ in calls)


@pytest.mark.asyncio
async def test_unrelated_wait_receipt_cannot_consume_or_invalidate_current_conversion():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    seen = []

    async def wrong_operation(capability, args):
        if capability.endswith(':run_skill_script') and args['argv'][0] == 'to_atomsculptor_document':
            seen.append('started')
            return {'status': 'running', 'operation_id': 'own-op'}
        if capability.endswith(':wait_sandbox_operation'):
            return {'status': 'completed', 'operation_id': 'other-op', 'exit_code': 0,
                    'saved_outputs': [{'path': 'cnt.extxyz', 'version_id': 'unrelated'}]}
        return await invoke(capability, args)

    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    first = await run_delivery_step(e, definitions, wrong_operation, stopped, **args)
    assert first['error']['code'] == 'delivery_pending' and first['error']['operation_id'] == 'own-op'
    assert 'own-op' in e.skill_operations
    assert e.outputs[('box', 'cnt.extxyz')]['phase'] == 'validated'
    second = await run_delivery_step(e, definitions, wrong_operation, stopped, **args)
    assert second['error']['code'] == 'delivery_pending' and seen == ['started']
    assert not any(name == 'import_atom_structure_file' for name, _ in calls)


@pytest.mark.asyncio
async def test_unknown_import_routes_to_inspection_and_blocked_report():
    e, _, _, _, _ = await delivery_setup()
    e.delivery_uncertainty['structure'] = {'file': 'cnt.json', 'expected_revision': 1}
    req = request({'run_delivery_step', 'import_atom_structure_file', 'inspect_atom_structure',
                   'inspect_sandbox', 'read_tool_result', 'advance_modelling_stage', 'finish_task'})
    prepare(e, req)
    assert declarations(req) == {'inspect_atom_structure', 'read_tool_result', 'finish_task'}
    assert 'unknown' in e.actions.last_action and 'do not replay' in e.actions.last_action
    # A changed live revision alone is not proof that the pending import committed.
    await tool(e, 'inspect_atom_structure', {'target': 'structure'}, {'revision': 2, 'summary': {'atom_count': 80}})
    assert 'structure' in e.delivery_uncertainty and not e.confirmed
    result = await tool(e, 'finish_task', {'result': {'status': 'blocked', 'reason': 'Import outcome unknown'}}, 'Task completed.')
    assert result == 'Task completed.'


@pytest.mark.asyncio
async def test_successful_import_with_failed_read_back_routes_only_to_inspection():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    async def lose_read_back(capability, args):
        if capability.endswith(':inspect_atom_structure') and any(n == 'import_atom_structure_file' for n, _ in calls):
            return {'ok': False, 'error': {'code': 'tool_timeout'}}
        return await invoke(capability, args)
    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    result = await run_delivery_step(e, definitions, lose_read_back, stopped, **args)
    assert result['error']['code'] == 'delivery_read_back_required' and not e.delivery_uncertainty
    req = request({'run_delivery_step', 'import_atom_structure_file', 'inspect_atom_structure',
                   'advance_modelling_stage', 'finish_task'})
    prepare(e, req)
    assert declarations(req) == {'inspect_atom_structure', 'finish_task'}
    assert await tool(e, 'inspect_atom_structure', {'target': 'structure'},
                      {'revision': 2})
    prepare(e, req := request({'run_delivery_step', 'inspect_atom_structure', 'advance_modelling_stage', 'finish_task'}))
    assert declarations(req) == {'advance_modelling_stage', 'finish_task'}
    assert (await run_delivery_step(e, definitions, invoke, stopped, **args))['receipt_reused']
    assert sum(name == 'import_atom_structure_file' for name, _ in calls) == 1


@pytest.mark.asyncio
async def test_unknown_native_replacement_blocks_both_structure_write_paths():
    e, _, _, _, _ = await delivery_setup()
    result = await tool(e, 'replace_atom_structure', {'target': 'structure', 'expected_revision': 1},
                        {'ok': False, 'error': {'code': 'tool_timeout'}}, call_id='replacement')
    assert result['error']['code'] == 'tool_timeout'
    assert e.delivery_uncertainty['structure']['call_id'] == 'replacement'
    for name in ('replace_atom_structure', 'import_atom_structure_file'):
        rejected = await tool(e, name, {'target': 'structure', 'expected_revision': 2}, {'revision': 3}, call_id='retry')
        assert rejected['error']['code'] == 'delivery_import_unknown'
    assert not e.imports and not e.confirmed


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['same', 'omitted', 'parameters', 'skill', 'environment', 'candidate'])
async def test_delivery_reuses_only_the_same_validation_identity(change):
    e, definitions, invoke, stopped, calls = await delivery_setup()
    checks = {'expected_count': 80, 'nonperiodic': True, 'min_vacuum': 8.0}
    argv = _validate_argv('cnt.extxyz', checks)
    e._observe_skill('structure_builder', {'sandbox': 'box', 'skill': 'skill',
        'script': 'scripts/structure_inspect.py', 'argv': argv},
        {'exit_code': 0, 'command_id': 'prior-validation', 'stdout': '{"passed": true, "file": "cnt.extxyz"}'})
    args = dict(call_id='delivery', sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    requested = dict(checks)
    if change == 'same':
        requested.update(nonperiodic='true', min_vacuum=8)  # CLI-equivalent spelling.
    if change == 'omitted':
        requested = None
    if change == 'parameters':
        requested['min_vacuum'] = 9
    if change == 'skill':
        args['skill'] = 'another-skill'
    if change == 'environment':
        e.environment_revisions['box'] = 1
    if change == 'candidate':
        e._invalidate_file('box', 'cnt.extxyz', 'written')
    result = await run_delivery_step(e, definitions, invoke, stopped, **args, validate=requested)
    assert result['ok'], result
    validations = [a for name, a in calls if name == 'run_skill_script' and a['argv'][0] == 'validate_structure']
    assert len(validations) == (0 if change in {'same', 'omitted'} else 1)
    assert result['steps'][0]['receipt_reused'] == (change in {'same', 'omitted'})
    assert sum(name == 'import_atom_structure_file' for name, _ in calls) == 1


def test_validation_identity_normalizes_defaults_and_does_not_cache_mutable_rules_file():
    from oaw_atomsculptor.delivery import validation_identity
    def identity(checks):
        return validation_identity({'script': 'scripts/structure_inspect.py', 'skill': 'skill',
                                    'argv': _validate_argv('candidate.extxyz', checks)}, 0)
    assert identity({}) == identity({'min_distance': 0.1, 'nonperiodic': False, 'distance_mode': 'auto'})
    assert identity({'region_checks_file': 'rules.json'}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['files', 'report'])
async def test_delivery_contract_can_be_corrected_without_rebuilding_or_importing(mode):
    from copy import deepcopy
    from jsonschema import Draft202012Validator
    e, definitions, invoke, stopped, calls = await delivery_setup()
    e.workflow.delivery = mode
    e.workflow.configure_tools(e.workflow.tool_names | {'read_skills'})
    before = deepcopy(e.workflow.checkpoints), deepcopy(e.workflow.plan), e.workflow.plan_revision
    prepare(e, req := request({'advance_modelling_stage', 'run_delivery_step', 'finish_task'}))
    assert 'Document import is not required' in e.actions.last_action
    schema = next(d.parameters_json_schema for t in req.config.tools for d in t.function_declarations
                  if d.name == 'advance_modelling_stage')
    correction = {'stage': 'refine', 'delivery': 'document', 'reason': 'The original request requires a Structure write-back'}
    Draft202012Validator(schema).validate(correction)
    assert e.workflow.advance(e,stage='refine',delivery='document')['error']['code']=='delivery_refinement'
    result = e.workflow.advance(e, **correction)
    assert result['ok'] and not result['stage_completed'] and e.workflow.current == 'deliver'
    assert e.workflow.delivery == 'document' and not calls and not e.imports
    assert (e.workflow.checkpoints, e.workflow.plan, e.workflow.plan_revision) == before
    delivered = await run_delivery_step(e, definitions, invoke, stopped, call_id='delivered',
        sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    assert delivered['ok'] and e.workflow.current == 'complete'


@pytest.mark.asyncio
async def test_file_delivery_remains_file_only_and_cannot_hide_unknown_imports():
    e, _, _, _, calls = await delivery_setup()
    e.workflow.delivery = 'files'
    e.delivery_uncertainty['structure'] = {'file': 'unknown.json'}
    assert not e.workflow.advance(e, 'refine', delivery='document', reason='Need requested import')['ok']
    e.delivery_uncertainty.clear()
    assert e.workflow.advance(e, 'deliver')['ok'] and not calls and not e.imports


@pytest.mark.asyncio
async def test_delivery_mode_cannot_be_downgraded_after_document_import():
    e, _, _, _, calls = await delivery_setup()
    e.imports['structure'] = 2
    assert not e.workflow.advance(e, 'refine', delivery='files', reason='Skip read-back')['ok']
    assert e.workflow.delivery == 'document' and not e.confirmed and not calls


@pytest.mark.asyncio
async def test_delivery_correction_checks_authorization_without_poisoning_file_closeout():
    e, _, _, _, calls = await delivery_setup()
    e.workflow.delivery = 'files'
    e.workflow.configure_tools({'write_sandbox_text_file','execute_command','run_skill_script','read_skills'})
    denied = e.workflow.advance(e, 'refine', delivery='document', reason='Need Structure write-back')
    assert not denied['ok'] and 'import_atom_structure_file' in denied['error']['missing_tools']
    assert e.workflow.delivery == 'files' and not e.workflow.blocked and not calls
    assert e.workflow.advance(e, 'deliver')['ok']


@pytest.mark.asyncio
async def test_file_mode_cannot_skip_readback_after_a_native_document_import():
    e, _, _, _, _ = await delivery_setup()
    e.workflow.delivery = 'files'
    e.imports['structure'] = 2
    assert e.workflow.advance(e, 'deliver')['error']['code'] == 'read_back_required'
    e.confirmed['structure'] = 2
    assert e.workflow.advance(e, 'deliver')['checkpoint']['revision'] == 2


@pytest.mark.asyncio
async def test_omitting_delivery_output_name_requests_file_mode_and_imports_that_file():
    import json
    from pathlib import PurePosixPath

    e, definitions, fallback, stopped, calls = await delivery_setup()
    output_name = None

    async def native(capability, args):
        nonlocal output_name
        if capability == 'operation:run_skill_script' and args['argv'][0] == 'to_atomsculptor_document':
            parsed = signature_parser('to_atomsculptor_document').parse_args(args['argv'])
            output_name = parsed.output_name
            assert output_name and not PurePosixPath(output_name).is_absolute()
            assert PurePosixPath(output_name).suffix == '.json'
            return {'exit_code': 0, 'command_id': 'conversion', 'stdout': json.dumps({
                'input_structure_file': parsed.file_name, 'output_document_file': output_name})}
        return await fallback(capability, args)

    result = await run_delivery_step(e, definitions, native, stopped, call_id='default-output', sandbox='box',
                                     skill='skill', structure_path='cnt.extxyz', target='structure')
    assert result['ok'] and result['document_file'] == output_name
    imported, = [args for name, args in calls if name == 'import_atom_structure_file']
    assert imported['file_name'] == output_name

@pytest.mark.asyncio
@pytest.mark.parametrize("matches,passed", [(True, True), (True, False), (False, False)])
async def test_explicit_readback_check_uses_staged_revision(matches, passed):
    import json
    e, definitions, invoke, stopped, calls = await delivery_setup()
    e.script_sources[("box", "verify.py")] = "# native-confirmed saved checker"
    definitions.append(ScopedToolDefinition("operation:stage_atom_structure_file", "stage_atom_structure_file", "Stage"))
    executed = []
    async def native(capability, args):
        if capability == "operation:stage_atom_structure_file":
            return {"file_name": "observed.json", "revision": args["expected_revision"] if matches else 99}
        if capability == "operation:execute_command":
            executed.append(args["argv"])
            return {"command_id": "check", "exit_code": 0, "stdout": json.dumps({"checks": {"force": passed}})}
        return await invoke(capability, args)
    result = await run_delivery_step(e, definitions, native, stopped, call_id="delivery", sandbox="box",
        skill="skill-node", structure_path="cnt.extxyz", target="structure", readback_script="verify.py")
    assert executed == ([["python3", "verify.py", "observed.json", "observed.extxyz"]] if matches else [])
    assert result["readback_check"]["revision"] == 2
    assert result["readback_check"]["status"] == ("reported_pass" if passed else "reported_fail" if matches else "unavailable")
    if not passed:
        assert result["scientific_acceptance"]["status"] == "partial"
    assert e.confirmed_deliveries()[0]["readback_check"] == result["readback_check"]
    assert e.workflow.current == ("complete" if matches and passed else "deliver")
    assert bool(result["ok"]) == bool(matches and passed)


@pytest.mark.asyncio
async def test_readback_format_error_can_be_fixed_without_reimport():
    import json
    e, definitions, invoke, stopped, calls = await delivery_setup()
    e.script_sources[("box", "verify.py")] = "# native-confirmed saved checker"
    definitions.append(ScopedToolDefinition("operation:stage_atom_structure_file", "stage_atom_structure_file", "Stage"))
    attempts = 0
    async def native(capability, args):
        nonlocal attempts
        if capability == "operation:stage_atom_structure_file":
            return {"file_name": "observed.json", "revision": args["expected_revision"]}
        if capability == "operation:execute_command":
            attempts += 1
            return {"command_id": "checker", "exit_code": 0, "stderr": "diagnostic detail",
                    "stdout": json.dumps({"checks": {"optional": None} if attempts == 1 else {"geometry": True}})}
        return await invoke(capability, args)
    args = dict(call_id="delivery", sandbox="box", skill="skill-node", structure_path="cnt.extxyz",
                target="structure", readback_script="verify.py")
    first = await run_delivery_step(e, definitions, native, stopped, **args)
    assert first["error"]["code"] == "delivery_check_required"
    assert first["readback_check"]["invalid_check_fields"] == ["optional"]
    assert first["readback_check"]["stderr_tail"] == "diagnostic detail"
    assert e.workflow.current == "deliver"
    from copy import deepcopy
    retained = deepcopy(e.delivery_receipts["structure"])
    assert retained["file"] == "cnt.extxyz" and retained["validation"]["passed"]
    second = await run_delivery_step(e, definitions, native, stopped, **args)
    assert second["ok"] and second["receipt_reused"]
    for key in ("file", "document_file", "import", "validation", "confirmation", "read_back"):
        assert second[key] == retained[key]
        assert e.delivery_receipts["structure"][key] == second[key]
    assert second["scientific_acceptance"] == e.workflow.scientific_acceptance()
    assert e.delivery_receipts["structure"]["scientific_acceptance"] == second["scientific_acceptance"]
    assert len([c for c in calls if c[0] == "import_atom_structure_file"]) == 1
    assert attempts == 2 and e.workflow.current == "complete"


@pytest.mark.asyncio
async def test_readback_conversion_failure_keeps_import_and_does_not_run_checker():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    e.script_sources[("box", "verify.py")] = "# native-confirmed saved checker"
    definitions.append(ScopedToolDefinition("operation:stage_atom_structure_file", "stage_atom_structure_file", "Stage"))
    async def native(capability, args):
        if capability == "operation:stage_atom_structure_file":
            return {"file_name": "revision.json", "revision": args["expected_revision"]}
        if capability == "operation:run_skill_script" and args["argv"][0] == "from_atomsculptor_document":
            assert args["argv"] == ["from_atomsculptor_document", "--document", "revision.json", "--output-name", "revision.extxyz"]
            return {"exit_code": 1, "stderr": "conversion failed"}
        assert capability != "operation:execute_command"
        return await invoke(capability, args)
    result = await run_delivery_step(e, definitions, native, stopped, call_id="delivery", sandbox="box",
        skill="skill-node", structure_path="cnt.extxyz", target="structure", readback_script="verify.py")
    assert result["error"]["code"] == "delivery_readback_conversion_failed"
    assert result["error"]["kind"] == "workflow_blocked"
    assert result["readback_check"]["phase"] == "conversion"
    assert result["execution"]["stderr"] == "conversion failed"
    assert e.workflow.current == "deliver"
    assert e.delivery_receipts["structure"]["readback_check"]["status"] == "unavailable"
    hooks = e.tool_callbacks("structure_builder")
    await hooks["after_tool_callback"](SimpleNamespace(name="run_delivery_step"),
        {"sandbox":"box", "target":"structure"}, SimpleNamespace(function_call_id="delivery"), result)
    guidance, allowed = e.actions.next_action(e)
    assert "finish_task" in allowed and "run_delivery_step" not in allowed
    assert "before the read-back checker" in guidance and e.block_reason is None
    assert len([c for c in calls if c[0] == "import_atom_structure_file"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["format", "false", "syntax"])
async def test_real_serialized_document_checker_recovery_through_harness(tmp_path, failure):
    import subprocess
    import sys
    from oaw_atomsculptor.structure import StructureDocument
    e, definitions, invoke, stopped, calls = await delivery_setup()
    definitions.append(ScopedToolDefinition("operation:stage_atom_structure_file", "stage_atom_structure_file", "Stage"))
    e.configure_tools(definitions)
    hooks = e.tool_callbacks("structure_builder")
    document = StructureDocument.model_validate({"atoms": [
        {"id": i, "symbol": "C", "x": float(i), "y": 2., "z": 3.} for i in range(80)],
        "cell": [[100.,0.,0.],[0.,20.,0.],[0.,0.,20.]], "pbc": [False]*3})
    count = 0
    async def native(capability, args):
        nonlocal count
        if capability == "operation:stage_atom_structure_file":
            (tmp_path / "native.json").write_text(document.model_dump_json())
            return {"file_name": "native.json", "revision": args["expected_revision"]}
        if capability == "operation:write_sandbox_text_file":
            path = tmp_path / args["path"]
            path.write_text(args["content"])
            return {"written": path.stat().st_size, "path": args["path"]}
        conversion = capability == "operation:run_skill_script" and args["argv"][0] == "from_atomsculptor_document"
        if conversion or capability == "operation:execute_command":
            argv = ([sys.executable, str(SCRIPTS / "structure_inspect.py"), *args["argv"]] if conversion
                    else [sys.executable, *args["argv"][1:]])
            result = subprocess.run(argv, cwd=tmp_path, text=True, capture_output=True, timeout=30)
            count += 1
            return {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
                    "command_id": f"local-{count}"}
        return await invoke(capability, args)
    async def dispatch(name, args, call_id):
        tool, context = SimpleNamespace(name=name), SimpleNamespace(function_call_id=call_id)
        rejected = await hooks["before_tool_callback"](tool, args, context)
        assert rejected is None, rejected
        if name == "run_delivery_step":
            result = await run_delivery_step(e, definitions, native, stopped, call_id=call_id, **args)
        else:
            result = await native("operation:" + name, args)
        await hooks["after_tool_callback"](tool, args, context, result)
        assert e.block_reason is None, (e.block_reason, result.get("execution"))
        return result
    source = {"format": 'print("not a report")',
              "false": 'print(\'{"checks":{"geometry":false}}\')',
              "syntax": 'not valid python !'}[failure]
    await dispatch("write_sandbox_text_file", {"sandbox":"box", "path":"verify.py", "content":source}, "write-bad")
    args = dict(sandbox="box", skill="skill-node", structure_path="cnt.extxyz", target="structure", readback_script="verify.py")
    for attempt in range(3):
        if attempt:
            # Model repairs can still fail; changed source is a new execution,
            # even when the outer tool arguments and error class are identical.
            await dispatch("write_sandbox_text_file", {"sandbox":"box", "path":"verify.py",
                "content":source + f"\n# repair attempt {attempt}\n"}, f"repair-{attempt}")
        result = await dispatch("run_delivery_step", dict(args), f"attempt-{attempt}")
        assert result["error"]["code"] == "delivery_check_required", result.get("execution")
        assert result["readback_check"]["phase"] == "checker"
        assert e.workflow.current == "deliver"
    fixed = '''import json, sys
from ase.io import read
atoms = read(sys.argv[2])
print(json.dumps({"checks": {"geometry": len(atoms) == 80 and atoms[1].x == 1.0 and not atoms.pbc.any()}}))
'''
    await dispatch("write_sandbox_text_file", {"sandbox":"box", "path":"verify.py", "content":fixed}, "write-fixed")
    # An omitted optional field must reuse the registered checker, never bypass it.
    args.pop("readback_script")
    final = await dispatch("run_delivery_step", args, "fixed")
    assert final["ok"] and final["receipt_reused"] and final["revision"] == 2
    assert final["readback_check"]["status"] == "reported_pass"
    assert e.workflow.current == "complete"
    assert len([c for c in calls if c[0] == "import_atom_structure_file"]) == 1


@pytest.mark.asyncio
async def test_deliver_selftest_failure_exposes_validation_and_repair_without_build_steps():
    from oaw_atomsculptor.execution_steps import STEP_TOOL_MODES
    e, _, _, _, _ = await delivery_setup()
    await tool(e, "write_sandbox_text_file", {"sandbox":"box", "path":"checker.py", "content":"bad syntax !"}, {"written":12})
    await tool(e, "execute_command", {"sandbox":"box", "argv":["python3", "checker.py", "--selftest"]},
               {"exit_code":1, "command_id":"checker-failed", "stderr":"SyntaxError"})
    names = {"finish_task", "advance_modelling_stage", "run_delivery_step", "write_sandbox_text_file",
             "execute_command", "read_tool_result", "resume_modelling_step", "validate_modelling_artifact", "reopen_modelling_build", *STEP_TOOL_MODES}
    req = request(names)
    prepare(e, req)
    available = declarations(req)
    assert not (available & (set(STEP_TOOL_MODES) | {"resume_modelling_step"}))
    assert {"validate_modelling_artifact", "reopen_modelling_build"} <= available
    assert {"write_sandbox_text_file", "execute_command", "run_delivery_step"} <= available
    assert "previous_assessment" not in e.actions.last_action
    advance = next(d for t in req.config.tools for d in t.function_declarations if d.name == "advance_modelling_stage")
    assert {"deliver","refine"} <= set(advance.parameters_json_schema["properties"]["stage"]["enum"])
    assert "outcome" not in advance.parameters_json_schema["required"]
    assert e.workflow.current == "deliver" and e.block_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["files", "report"])
async def test_non_document_delivery_does_not_advertise_document_or_build_composites(mode):
    from oaw_atomsculptor.execution_steps import STEP_TOOL_MODES
    e, _, _, _, _ = await delivery_setup()
    e.workflow.delivery = mode
    names = {"finish_task", "advance_modelling_stage", "run_delivery_step", *STEP_TOOL_MODES}
    req = request(names)
    prepare(e, req)
    assert declarations(req) == {"finish_task", "advance_modelling_stage"}


@pytest.mark.asyncio
@pytest.mark.parametrize('mask', ['FFF FFF', 'FFF\nFFF', 'TTF, ', 'periodic in x and y'])
async def test_invalid_pbc_mask_is_a_predispatch_parameter_error(mask):
    from oaw_atomsculptor.delivery import validation_schema
    e, definitions, invoke, stopped, calls = await delivery_setup()
    result = await run_delivery_step(e, definitions, invoke, stopped, call_id='bad-mask',
        sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure',
        validate={'expected_pbc': mask})
    assert result['error']['code'] == 'delivery_arguments' and not calls
    assert result['error']['kind'] == 'step_contract'
    await e.tool_callbacks('structure_builder')['after_tool_callback'](SimpleNamespace(name='run_delivery_step'),
        {'sandbox': 'box', 'target': 'structure'}, SimpleNamespace(function_call_id='bad-mask'), result)
    assert not e.failures and not e.block_reason
    assert any(i['field'] == 'expected_pbc' for i in result['error']['issues'])
    assert validation_schema()['properties']['expected_pbc']['pattern'] == '^[TF*]{3}$'
    for valid in ('FFF', 'TTF', 'T**'):
        assert signature_parser('validate_structure').parse_args(_validate_argv('cnt.extxyz',
            {'expected_pbc': valid})).expected_pbc == valid


@pytest.mark.asyncio
async def test_completed_workflow_keeps_authorized_report_reads_without_new_execution():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    result = await run_delivery_step(e, definitions, invoke, stopped, call_id='delivery',
        sandbox='box', skill='skill', structure_path='cnt.extxyz', target='structure')
    assert result['ok'] and e.workflow.current == 'complete'
    names = {'read_sandbox_file', 'read_tool_result', 'finish_task', 'execute_command',
             'write_sandbox_text_file', 'import_atom_structure_file', 'run_modelling_step'}
    e.configure_tools(definitions + [ScopedToolDefinition('operation:read_sandbox_file', 'read_sandbox_file', 'Authorized read')])
    req = request(names); prepare(e, req)
    assert declarations(req) == {'read_sandbox_file', 'read_tool_result', 'finish_task'}
    saved = {'content': '{"trials": [{"energy": -12.5, "fmax": 0.01}]}'}
    assert await tool(e, 'read_sandbox_file', {'sandbox': 'box', 'path': 'report.json'}, saved) == saved
    assert e.confirmed['structure'] == 2 and e.workflow.current == 'complete'
    # A read correction must not invalidate the already confirmed delivery.
    rejection = {'ok': False, 'error': {'code': 'tool_result_reference', 'kind': 'argument_validation',
                                      'command_dispatched': False}}
    previous_rejections = dict(e._rejected_actions)
    for _ in range(3):
        e.record_rejection('structure_builder', 'read_tool_result', {'invocation_id': 'command-id'}, rejection)
        prepare(e, request(names))
    assert not e.block_reason and e._rejected_actions == previous_rejections
    # Projection never invents a read capability absent from the request.
    limited = request({'finish_task', 'execute_command'}); prepare(e, limited)
    assert declarations(limited) == {'finish_task'}


@pytest.mark.asyncio
async def test_independent_validation_bad_pbc_keeps_candidate_without_dependency_failure():
    from oaw_atomsculptor.delivery import validation_step_function
    from test_candidate_first_workflow import start_direct, candidate_report
    from test_measurement_handoffs import execute as measured_execute, record
    e = await start_direct('document')
    await measured_execute(e, 'build.py', record(**candidate_report(e)))
    definitions = [ScopedToolDefinition('operation:run_skill_script', 'run_skill_script', 'Native Skill')]
    e.configure_tools(definitions)
    calls = []
    async def invoke(capability, args):
        calls.append((capability, args))
        raise AssertionError('Malformed acceptance parameters must not reach the native executor')
    validate = validation_step_function(e, definitions, invoke, asyncio.Event())
    result = await validate(sandbox='box', skill='inspector', structure_path='cnt.extxyz',
                            checks={'expected_pbc': 'FFF FFF'})
    assert result['error']['code'] == 'validation_arguments'
    assert result['error']['kind'] == 'step_contract' and not result['error']['command_dispatched']
    await e.tool_callbacks('structure_builder')['after_tool_callback'](SimpleNamespace(name='validate_modelling_artifact'),
        {'sandbox': 'box', 'structure_path': 'cnt.extxyz'}, SimpleNamespace(function_call_id='invalid-pbc'), result)
    assert not calls and not e.failures and not e.block_reason
    assert ('box', 'cnt.extxyz') in e.artifact_handoffs and not e.outputs


@pytest.mark.asyncio
async def test_unversioned_checkpoint_rejects_wrong_delivery_before_native_dispatch():
    e, definitions, invoke, stopped, calls = await delivery_setup()
    assert 'selected_candidate' not in e.workflow.checkpoints[-1]
    result = await run_delivery_step(e, definitions, invoke, stopped, call_id='wrong-file',
        sandbox='box', skill='skill-node', structure_path='other.extxyz', target='structure')
    assert result['error']['code'] == 'delivery_candidate'
    assert result['error']['structure_path'] == 'cnt.extxyz' and not calls and not e.imports
    assert result['error']['kind'] == 'workflow_state' and not result['error']['command_dispatched']
    await e.tool_callbacks('structure_builder')['after_tool_callback'](SimpleNamespace(name='run_delivery_step'),
        {'sandbox': 'box'}, SimpleNamespace(function_call_id='wrong-file'), result)
    assert not e.failures

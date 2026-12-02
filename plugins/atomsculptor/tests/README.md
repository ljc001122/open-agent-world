# AtomSculptor tests

Run from the repository root in the development Python environment:

```sh
PYTHONPATH=plugins/atomsculptor/src:plugins/atomsculptor/tests \
  python -m pytest plugins/atomsculptor/tests -q
```

For a change, select the relevant files first. Run the full plugin suite when
reviewing suite coverage or changing shared fixtures. The tests use fixture
models and temporary/in-memory services; they do not require model credentials.
The scientific CLI tests execute small local examples and need the declared
scientific Python dependencies.

## Coverage entry points

| Area | Entry points |
| --- | --- |
| Structure documents, selection, capabilities and plugin registration | `test_contracts.py` |
| Geometry, scientific helpers and materialized Skills | `test_geometry_validation.py`, `test_scientific_instruments.py`, `test_structure_inspect_cli.py`, `test_modelling_io.py` |
| Plans, observations, checkpoints and candidate selection | `test_workflow.py`, `test_candidate_first_workflow.py`, `test_experiment_observations.py`, `test_measurement_handoffs.py` |
| Execution, exact edits, input files and retained actions | `test_execution_steps.py`, `test_typed_execution.py`, `test_target_recovery.py`, `test_input_delivery_recovery.py` |
| Independent validation, import and read-back | `test_delivery_contracts.py`, `test_delivery_repair_paths.py`, `test_delivery_preparation.py` |
| Model recovery, handoff and actual ADK integration | `test_model_output_recovery.py`, `test_advance_loop_recovery.py`, `test_review_handoff.py`, `test_workflow_adk.py` |
| Native context, result archives and continuation | `test_context_management_revision.py`, `test_retrieval_context.py`, `test_continuation_checkpoint.py` |
| Report Agent | `test_log_review_agent.py` |

The other regression files cover distinct boundaries around these areas. Keep
unit checks and actual SDK/CLI boundary checks when they catch different failures.
Do not multiply the full workflow across unrelated switches: use representative
scenarios, then focused tests for interactions, native persistence and retries.

## Shared fixtures

- `test_workflow.py`: the canonical small plan, staged evidence and tool callbacks.
- `test_execution_steps.py`: native save/execute fixture with explicit outcomes.
- `test_typed_execution.py`: tools invoked through the real ADK adapter.
- `test_optimization_paths.py`: delivery fixture reused by delivery regressions.
- `skill_materialization.py`: the installed Skill file layout used by CLI tests.
- Imported pytest fixtures use explicit reexports (`native as native`, etc.);
  these imports are required for fixture discovery, even when a static checker
  sees no direct call.

Create custom-workflow evidence with an accepted plan. For raw receipt guards,
use explicit direct-builder evidence. A saved source is not executed evidence;
a successful process is not scientific acceptance. Test actual host transition
checks rather than assume every optional field or stage is removed from the
provider schema. Rejected actions that retain code resume with their retained
identity, and repeated protocol errors hand off through the current native
recovery path.

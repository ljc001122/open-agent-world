"""Shared static tool contracts, with bounded phase catalogs and live dispatch guards."""
from copy import deepcopy
from .execution_steps import STEP_TOOL_MODES, STEP_FIELDS, step_tool_schema, initial_step_schema, ASSESSMENT_SCHEMA, TARGET_RECOVERY_SCHEMA
from .workflow import EXPERIMENT_SCHEMA, PLAN_RESULT_SCHEMA, REQUIREMENT_UPDATES_SCHEMA, STAGES


def canonical_tools(role, tools):
    tools = deepcopy(tools)
    for tool in tools:
        for d in tool.function_declarations or []:
            if role == "structure_builder" and d.name in STEP_TOOL_MODES:
                schema = step_tool_schema(d.name)
                if d.name == "run_modelling_step":
                    schema["properties"]["initial_plan"] = deepcopy(PLAN_RESULT_SCHEMA)
                    schema["properties"]["initial_plan"]["description"] = "Required only when HOST initial_plan_required is true. Otherwise omit."
                if "previous_assessment" in schema["properties"]:
                    schema["properties"]["previous_assessment"]["description"] = (
                        "Required when HOST required_previous_assessment is true. Assess the previous execution once, with outcome; omit already recorded assessments. Receipt IDs are host-filled. "
                        "To schedule THIS action, describe it once in next_experiment; omit duplicate top-level question/expected_output/stop_condition.")
                d.parameters = None
                d.parameters_json_schema = schema
            elif role == "structure_builder" and d.name == "resume_modelling_step":
                d.parameters = None
                d.parameters_json_schema = deepcopy(TARGET_RECOVERY_SCHEMA)
            elif role == "structure_builder" and d.name == "advance_modelling_stage":
                props = {k: {"type": "string"} for k in ("sandbox", "script_path", "structure_path", "target", "reason", "delivery")}
                props.update({k: deepcopy(v) for k,v in ASSESSMENT_SCHEMA["properties"].items()
                              if k in {"hypothesis", "measurement", "outcome", "next_step", "objective", "assumption_invalid", "next_experiment"}})
                props["stage"] = {"type": "string", "enum": ["observe", "refine", *STAGES, "blocked"],
                    "description": "observe records a finished execution assessment; probe/build/deliver COMPLETE that current checkpoint, not a destination. refine corrects a decision, schedules a local prerequisite, or corrects delivery. blocked reports an actual task blocker."}
                props["outcome"]["description"] = "Required for observe. continue means more work, ready requests checkpoint checks, needs_plan_review requests review, blocked records a concrete blocker. With refine and reason, correct the recorded outcome without changing measurements."
                props["reason"]["description"] = "Required for refine/blocked; state the actual correction or blocker."
                props["delivery"].update(enum=["document", "files", "report"], description="Only for refine in deliver: change delivery mode. Omit for assessment corrections.")
                props["requirement_updates"] = deepcopy(REQUIREMENT_UPDATES_SCHEMA)
                props["requirement_updates"]["minItems"] = 0
                props["requirement_updates"]["description"] = "Only in deliver/complete: classify an exact saved unmet declaration. This does not correct outcome/assumption_invalid or erase failed checks. For decision correction use outcome and reason instead. Omit when unused; [] means no classification."
                props["structure_path"]["description"] = "For build choose its validated candidate. For refine in deliver/complete select another validated file; this reopens delivery only."
                props["target"]["description"] = "For document delivery, or reselection after import: exact authorized Structure target, not a file path."
                props["next_experiment"] = deepcopy(EXPERIMENT_SCHEMA)
                props["next_experiment"]["description"] = "With observe outcome=continue, schedule the next action; with refine and reason schedule a prerequisite. Omit when correcting an existing assessment outcome."
                order = ("stage", "outcome", "sandbox", "script_path", "structure_path", "target", "reason", "next_experiment")
                props = {key: props[key] for key in (*order, *(k for k in props if k not in order and k != "requirement_updates"), "requirement_updates")}
                d.parameters = None
                d.parameters_json_schema = {"type":"object", "properties":props, "required":["stage"], "additionalProperties":False}
            elif role == "structure_builder" and d.name in {"validate_modelling_artifact", "run_delivery_step"}:
                from .delivery import validation_schema
                schema = (deepcopy(d.parameters_json_schema) if d.parameters_json_schema is not None else
                          d.parameters.model_dump(mode="json", exclude_none=True) if d.parameters is not None else
                          {"type":"object", "properties":{k:{"type":"string"} for k in ("sandbox","skill","structure_path","output_name")}, "required":["sandbox","skill","structure_path"]})
                field = "checks" if d.name == "validate_modelling_artifact" else "validate"
                schema["properties"][field] = validation_schema()
                if field == "validate":
                    schema["properties"]["output_name"]["description"] = "Optional relative .json filename, not a display title; omit for the native default."
                d.parameters = None
                d.parameters_json_schema = schema
            elif d.name == "finish_task" and role in {"planner", "structure_builder"}:
                if role == "planner":
                    result = deepcopy(PLAN_RESULT_SCHEMA)
                    result["properties"]["plan_revision"] = {"type":"integer", "description":"Current HOST revision, required for an incremental review delta."}
                    result["properties"]["stages"]["minItems"] = 1
                    result["properties"]["stages"]["items"]["required"] = ["id"]
                    result["properties"]["stages"]["items"]["properties"]["experiment"]["required"] = []
                    result["description"] = "Initial plan needs complete build/deliver stages; a pending review may use only changed current/future stages and current plan_revision. HOST validates merged plans."
                else:
                    result = {"type":"object", "properties":{
                        "status":{"type":"string", "enum":["complete","subtask_complete","needs_plan_review","blocked","failed"]},
                        "reason":{"type":"string", "description":"Measured review/blocker reason. HOST fills omitted review reason only from a matching recorded assessment."},
                        "next_experiment":deepcopy(EXPERIMENT_SCHEMA),
                        "limitations":{"type":"array", "items":{"type":"string"}},
                        "files":{"anyOf":[{"type":"array", "items":{}},{"type":"object"}]}},
                        "required":["status"], "description":"complete requires completed checkpoints. subtask_complete needs next_experiment and a measured continue result. A specialist blocker is returned to the coordinator with actual evidence.", "additionalProperties":True}
                d.parameters = None
                d.parameters_json_schema = {"type":"object", "properties":{"result":result}, "required":["result"], "additionalProperties":False}
        if tool.function_declarations:
            tool.function_declarations.sort(key=lambda d: d.name)
    tools.sort(key=lambda t: tuple(d.name for d in t.function_declarations or []))
    return tools


def capture_catalog(evidence, role, request):
    if role not in {"structure_builder", "planner", "atom_sculptor"} or not evidence.workflow.required:
        return
    if request.config is None or getattr(request.config, "tools", None) is None:
        return
    catalogs = evidence.__dict__.setdefault("_role_tool_catalogs", {})
    if role not in catalogs:
        catalogs[role] = canonical_tools(role, request.config.tools or [])
    dispatch = getattr(request, "tools_dict", None)
    return dict(dispatch) if isinstance(dispatch, dict) else None


def phase_tools(evidence, role, tools):
    if role != "structure_builder" or not evidence.workflow.required or evidence.workflow.routed_operation:
        return deepcopy(tools)
    from .actions import BUILD_PHASE_TOOLS, DELIVERY_NATIVE_TOOLS
    names = (BUILD_PHASE_TOOLS if evidence.workflow.current in {"unplanned", "probe", "build"} else
             DELIVERY_NATIVE_TOOLS | {"finish_task", "advance_modelling_stage", "validate_modelling_artifact", "run_delivery_step", "reopen_modelling_build"})
    result = deepcopy(tools)
    # Project at the provider boundary: the captured catalog must not restore
    # phase-invalid fields removed earlier by action preparation.
    pending_assessment = evidence.working_decision()["current_subtask"]["required_previous_assessment"]
    for t in result:
        if t.function_declarations:
            t.function_declarations = [d for d in t.function_declarations if evidence.semantic_tool(d.name) in names]
            for d in t.function_declarations:
                schema = d.parameters_json_schema
                if not schema:
                    continue
                if d.name == "advance_modelling_stage" and evidence.workflow.current not in {"deliver", "complete"}:
                    schema["properties"].pop("requirement_updates", None)
                if d.name == "run_modelling_step":
                    if evidence.workflow.plan is None:
                        schema = initial_step_schema()
                        d.parameters_json_schema = schema
                    else:
                        schema["properties"].pop("initial_plan", None)
                if d.name in STEP_TOOL_MODES and pending_assessment and "previous_assessment" in schema["properties"]:
                    schema["required"] = sorted((set(schema.get("required", [])) - set(STEP_FIELDS)) | {"previous_assessment"})
                    for field in STEP_FIELDS:
                        schema["properties"].pop(field, None)
                if d.name != "advance_modelling_stage":
                    # Selectors/required arguments lead, optional descriptions follow.
                    props = schema.get("properties", {})
                    leading = [k for k in ("sandbox", "script_path", "subtask_id", "structure_path", "target", "skill") if k in props]
                    leading += [k for k in schema.get("required", []) if k in props and k not in leading]
                    schema["properties"] = {k: props[k] for k in (*leading, *(k for k in props if k not in leading))}
    return [t for t in result if t.function_declarations]


def prepare_provider_request(evidence, role, request):
    catalog = evidence.__dict__.get("_role_tool_catalogs", {}).get(role)
    if catalog is not None and request.config is not None:
        # Coordinator routing remains governed by its native availability projection.
        if role != "atom_sculptor":
            projected = {d.name for tool in request.config.tools or []
                         for d in tool.function_declarations or []}
            request.config.tools = phase_tools(evidence, role, catalog)
            if role == "structure_builder":
                # Canonical field definitions must not resurrect tools removed
                # by the live action projection or an output-recovery request.
                for tool in request.config.tools:
                    tool.function_declarations = [d for d in tool.function_declarations or [] if d.name in projected]
                request.config.tools = [tool for tool in request.config.tools if tool.function_declarations]
    feedback = evidence.correction_feedback
    if (role == "structure_builder" and request.config is not None and feedback
            and feedback.get("role") == role
            and feedback.get("plan_revision") == evidence.workflow.plan_revision
            and feedback.get("code") == "workflow_arguments"):
        # Reuse the dispatch validator's conditional contract at the final
        # provider boundary; a corrected action must be expressible here.
        for tool in request.config.tools or []:
            for declaration in tool.function_declarations or []:
                if declaration.name != feedback.get("tool"):
                    continue
                schema = declaration.parameters_json_schema
                if schema:
                    props = schema["properties"]
                    required = list(dict.fromkeys([*schema.get("required", []),
                        *(k for k in feedback.get("required_fields", []) if k in props)]))
                    schema["required"] = required
                    leading = [k for k in ("stage", "outcome", "assumption_invalid", "reason") if k in props]
                    leading += [k for k in required if k not in leading]
                    schema["properties"] = {k: props[k] for k in (*leading, *(k for k in props if k not in leading))}
                    retry = feedback.get("retry_arguments") or {}
                    if retry.get("stage") in props.get("stage", {}).get("enum", []):
                        props["stage"]["enum"] = [retry["stage"]]
    terminal = evidence.__dict__.get("_terminal_protocol_issue")
    if (role == "atom_sculptor" and request.config is not None and terminal
            and terminal["progress"] == evidence.protocol_progress()):
        request.config.tools = []
        request.config.tool_config = None
        from google.genai import types
        request.contents.append(types.Content(role="user", parts=[types.Part(text=
            "HOST FINAL CLOSEOUT: Specialist protocol repair exhausted its bounded recovery. "
            "Report the task as unfinished, explain the blocker and list the retained file paths. "
            "Do not claim the failed scientific checks passed. No further delegation or execution is available. "
            + terminal["message"])]))
    if role not in {"structure_builder", "planner", "materials_project"} or request.config is None:
        return request
    # Use the installed SDK's actual instruction, not a copied version string.
    # No global patch or change to the installed ADK is made.
    from google.adk.agents.llm.task._finish_task_tool import FinishTaskTool
    default = FinishTaskTool._build_instruction(None)
    replacement = ("This is a delegated specialist task. Return its actual outcome to the coordinator with finish_task. "
                   "A measured review request or concrete blocker is a valid handoff before global completion. "
                   "Route clarification needs to the coordinator in that result; do not address the conversation user. "
                   "Include the reason and native references when available. Call finish_task alone.")
    instruction = request.config.system_instruction
    if isinstance(instruction, str):
        request.config.system_instruction = instruction.replace(default, replacement)
    elif hasattr(instruction, "parts"):
        for part in instruction.parts or []:
            if part.text:
                part.text = part.text.replace(default, replacement)
    return request

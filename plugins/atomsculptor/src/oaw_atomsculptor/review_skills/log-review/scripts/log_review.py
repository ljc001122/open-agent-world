"""Read native exports; render saved data, never execute archived programs."""
from collections import Counter, defaultdict
from datetime import datetime
from graphlib import TopologicalSorter
from html import escape
from hashlib import file_digest, sha256
import csv
import json
from math import isfinite
import os
from pathlib import Path, PurePosixPath
import re
import shutil
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZipFile, ZIP_DEFLATED

from oaw_runtime import build_cli_parser, run_cli, resolve_output_path, display_path
from operation_details import operations, operation_html, annotation_html, operations_markdown, explanation_complete, modification_evidence, check_evidence
from oaw_run_evidence import command_ids, resolve_commands
from review_plan import (ReviewValidationError, DATA_SUFFIXES, STRUCTURE_SUFFIXES, aliases, compile_notes,
    is_structure_file, source_session)
from report_presentation import flowchart, story_html, compact_story, decision_text, operation_text

NATIVE_FILES = ("run.json", "tool calls.json", "model requests.json", "model thinking.json",
    "sandbox logs.json", "tool receipts.json", "events.json", "manifest.json", "prompt.txt",
    "conversation messages.json", "conversation logs.txt", "agent logs.txt", "sandbox logs.txt",
    "execution path.md", "execution checkpoint.json", "model checkpoints.json", "experiment.json",
    "command evidence.json", "record catalog.json", "timeline.jsonl", "run activity.json", "run outputs.json")


def read_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def inside(root, relative):
    if not isinstance(relative, str) or not relative or Path(relative).is_absolute():
        raise ValueError("Expected an archive-relative path")
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise ValueError("Reference escapes the selected archive")
    return path


def load_archive(folder):
    root = Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("Select an exported task directory")
    task = read_json(inside(root, "task.json"))
    if task is not None:
        directories = [inside(root, a["directory"]) for a in task["attempts"]]
    elif (root / "run.json").is_file():
        directories = [root]
    else:
        raise ValueError("Expected task.json with explicit attempts or a single exported run.json")
    attempts = []
    for directory in directories:
        # Every native input obeys the same folder boundary, including links.
        for name in NATIVE_FILES:
            inside(root, str((directory / name).relative_to(root)))
        run = read_json(directory / "run.json")
        if not isinstance(run, dict) or not run.get("run_id"):
            raise ValueError("Attempt is missing its native Run identity")
        tools = read_json(directory / "tool calls.json", [])
        raw_commands = read_json(directory / "sandbox logs.json", [])
        outputs = [item for item in read_json(directory / "run outputs.json", [])
                   if item.get("run_id") == run["run_id"]]
        commands, gaps = resolve_commands(raw_commands, tools, outputs)
        for item in outputs:
            if item.get("provenance") != "historical":
                continue
            path = PurePosixPath(item["path"])
            version = item["version_id"]
            if path.parts != ("versions", version, path.name) or ".." in path.parts or "\\" in item["path"]:
                raise ValueError("Expected a retained file inside its native version directory")
            inside(directory, item["path"])
        known = {command["id"] for command in commands}
        for item in outputs:
            identity = item["command_id"]
            if identity not in known:
                commands.append({"id": identity, "started_at": item.get("started_at"),
                    "evidence_source": "run outputs.json"})
                known.add(identity)
        attempts.append({"directory": directory, "run": run,
            "record_availability": {name: (directory / name).is_file() for name in
                ("tool calls.json", "model requests.json", "sandbox logs.json")},
            "tools": tools, "command_gaps": gaps, "outputs": outputs,
            "activity": read_json(directory / 'run activity.json', []),
            "thinking_file": directory / "model thinking.json",
            "models": read_json(directory / "model requests.json", []),
            "commands": commands})
    if len({a["run"]["run_id"] for a in attempts}) != len(attempts):
        raise ValueError("Duplicate Run in task attempts")
    return root, attempts


def elapsed(row):
    end = row.get("returned_at") or row.get("interrupted_at") or row.get("finished_at")
    try:
        return (datetime.fromisoformat(end) - datetime.fromisoformat(row["started_at"])).total_seconds()
    except (ValueError, TypeError, KeyError):
        return None


def statistics(attempts):
    models = [m for a in attempts for m in a["models"]]
    commands = [c for a in attempts for c in a["commands"]]
    return {"attempts": len(attempts), "run_seconds": sum(elapsed(a["run"]) or 0 for a in attempts),
        "model_attempts_including_compaction": len(models), "tool_calls": sum(len(a["tools"]) for a in attempts),
        "run_duration_unknown_attempts": sum(elapsed(a["run"]) is None for a in attempts),
        "commands": len(commands), "command_seconds": sum(c.get("duration_seconds") or 0 for c in commands),
        "command_duration_unknown": sum(c.get("duration_seconds") is None for c in commands),
        "interrupted_requests": sum(m.get("state") == "interrupted" for m in models),
        "known_input_tokens": sum(m.get("input_tokens") or 0 for m in models),
        "input_usage_unknown_attempts": sum(m.get("input_tokens") is None for m in models),
        "command_evidence_gaps": [{"run_id": a["run"]["run_id"], **gap} for a in attempts for gap in a.get("command_gaps", [])],
        "record_gaps": [{"run_id": a["run"]["run_id"], "missing": name} for a in attempts
            for name, present in a["record_availability"].items() if not present]}


def destination(name, root):
    # The shared resolver creates parent directories. Check non-mutation of
    # source archives before calling it, including for nested output paths.
    candidate = (Path.cwd() / name).resolve()
    if candidate.is_relative_to(root) or root.is_relative_to(candidate):
        raise ValueError("Write outputs outside the source archive")
    return resolve_output_path(name)


def inspect_archive(folder: str, output_file: str = "", manifest_file: str = "") -> dict:
    """Index key structure operations and exact model-call links; no manifest editing needed."""
    root, attempts = load_archive(folder)
    inspection_dir = ".review-inspection/" + sha256(str(root).encode()).hexdigest()[:16]
    output = destination(output_file or inspection_dir + "/review-input.json", root)
    draft_path = destination(manifest_file or inspection_dir + "/review-manifest.json", root)
    if output == draft_path or output.exists() or draft_path.exists():
        raise ValueError("Use fresh, distinct inspection and manifest output files")
    records = [{"run": {k: a["run"].get(k) for k in ("run_id", "status", "started_at", "finished_at", "error", "task_id")},
        "records_folder": str(a["directory"].relative_to(root)) or ".",
        "tools": [{"id": t["id"], "name": t["name"],
        "state": t.get("state"), "command_ids": sorted(command_ids(t.get("response"))),
        "error": (t.get("response") or {}).get("error") if isinstance(t.get("response"), dict) else None}
        for t in a["tools"]], "commands": [{k: c.get(k) for k in
        ("id", "exit_code", "started_at", "finished_at", "duration_seconds")} for c in a["commands"]]}
        for a in attempts]
    candidates = sorted({str(p.relative_to(root)) for p in root.rglob("*")
        if p.name not in NATIVE_FILES and p.is_file() and p.resolve().is_relative_to(root) and is_structure_file(p)})
    operation_rows = operations(attempts)
    compact = [{k: row[k] for k in ("short_id", "run_id", "tool_id", "action", "target_label", "result_status",
        "requested", "observed", "stated_purpose")} for row in operation_rows]
    collection = read_json(inside(root, "collection.json"))
    value = {"archive": display_path(root), "statistics": statistics(attempts), "attempts": records,
        "candidate_structure_paths": candidates, "operations": compact,
        "collection_summary": ({"files": len(collection.get("files", [])), "warnings": collection.get("warnings", [])} if collection else None),
        "note": "Use modification_index to summarize key structure operations, then build_review with optional steps. Routine reads remain in operations; collection snapshots do not prove earlier versions."}
    # One native planner serves inspection and rendering. Routine reads stay in
    # the evidence index instead of becoming a second graph/manifest to rewrite.
    draft = compile_notes(root, attempts, operation_rows,
        {'format': 'oaw.review-notes.v1', 'steps': {}})
    modification_index = modification_evidence(attempts, draft['nodes'])
    value['modification_index'] = modification_index
    write_json(output, value)
    write_json(draft_path, draft)
    return {"inspection_file": display_path(output), "manifest_file": display_path(draft_path), "statistics": value["statistics"],
        "runs": [a["run"]["run_id"] for a in attempts], "candidate_structure_paths": candidates,
        "collection_summary": ({"files": len(collection.get("files", [])), "warnings": len(collection.get("warnings", [])), "note": "Read collection.json for complete provenance and warnings."} if collection is not None else None),
        "operation_index": [{k: row[k] for k in ("short_id", "run_id", "tool_id", "action", "target_label", "result_status")}
                            for row in compact[:20]], "operation_count": len(compact),
        "modification_index": modification_index[:20], "modification_count": len(modification_index),
        "modification_index_complete": len(modification_index) <= 20,
        "index_preview_complete": len(compact) <= 20,
        "next": "Summarize the linked decision and the actual operation (purpose and finding). Read additional evidence only when needed, then call build_review once."}


def validate_manifest(root, attempts, manifest):
    if not isinstance(manifest, dict) or not isinstance(manifest.get("nodes"), list):
        raise ValueError("Manifest requires a nodes array")
    by_run = {a["run"]["run_id"]: a for a in attempts}
    retained_paths = {(a["run"]["run_id"], item["version_id"], a["directory"] / item["path"])
        for a in attempts for item in a["outputs"] if item.get("provenance") == "historical"}
    nodes, graph = [], {}
    for index, raw in enumerate(manifest["nodes"]):
        pointer = f"/nodes/{index}"
        node = dict(raw)
        identity = node.get("id", "")
        if not isinstance(identity, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", identity) or identity in graph:
            raise ValueError("Node IDs must be unique portable identifiers")
        if not isinstance(node.get("title"), str) or not node["title"].strip():
            raise ValueError("Each node needs a title")
        attempt = by_run.get(node.get("run_id"))
        if attempt is None:
            raise ValueError("Node Run is not in the selected archive")
        tool = next((t for t in attempt["tools"] if node.get("tool_id") and t.get("id") == node["tool_id"]), None)
        command = next((c for c in attempt["commands"] if node.get("command_id") and c.get("id") == node["command_id"]), None)
        if node.get("tool_id") and tool is None:
            raise ReviewValidationError("Node tool ID does not belong to its Run", pointer + "/tool_id", node=identity, tool_id=node.get("tool_id"))
        if not tool and not command:
            raise ValueError("Node needs an existing native tool or command")
        if node.get("command_id"):
            if tool and node["command_id"] not in command_ids(tool.get("response")):
                raise ReviewValidationError("Node command is not recorded by the selected tool", pointer + "/command_id",
                    node=identity, command_id=node["command_id"], tool_id=node.get("tool_id"),
                    recorded_command_ids=sorted(command_ids(tool.get("response"))))
            if command is None and not tool:
                raise ReviewValidationError("Unknown native command ID", pointer + "/command_id", node=identity, command_id=node["command_id"])
        response = tool.get("response") if tool else {}
        response = response if isinstance(response, dict) else {}
        node["native_status"] = (f"exit {command['exit_code']}" if command and command.get("exit_code") is not None
            else tool.get("state", "unknown") if tool else "unknown")
        if response.get("error"):
            node["native_status"] += " / rejected"
        if response.get("constraint_failures"):
            node["native_status"] += " / self-check failed"
        parents = node.get("parents", [])
        if not isinstance(parents, list) or not all(isinstance(p, str) for p in parents):
            raise ValueError("parents must be node IDs")
        graph[identity] = parents
        structures = node.get("structures", [])
        if not isinstance(structures, list):
            raise ValueError("structures must be an array")
        for number, item in enumerate(structures):
            if item.get("provenance") not in {"historical", "collection_snapshot", "missing"}:
                raise ValueError("Structure provenance must be explicit")
            if item.get("relation", "output") not in {"input", "output", "unchanged"}:
                raise ValueError("Structure relation must be input, output or unchanged")
            if item["provenance"] == "missing":
                if item.get("path"):
                    raise ValueError("Missing versions cannot substitute a present file")
            else:
                path = inside(root, item.get("path"))
                if (path.suffix.lower() not in STRUCTURE_SUFFIXES | DATA_SUFFIXES and not is_structure_file(path)
                        and (node["run_id"], item.get("version_id"), root / item["path"]) not in retained_paths):
                    raise ReviewValidationError("Structure previews require a supported data format; archived programs are not inputs",
                        f"{pointer}/structures/{number}/path", node=identity, file=item["path"])
        # The inspection and build paths must agree on file classification.
        # A statistics JSON is still useful evidence, but has no atom preview.
        attachments = node.get("attachments", [])
        if not isinstance(attachments, list):
            raise ValueError("attachments must be an array")
        node["structures"] = []
        node["attachments"] = list(attachments)
        for item in structures:
            source = inside(root, item["path"]) if item.get("path") else None
            if ((source and not is_structure_file(source))
                    or (not source and PurePosixPath(item.get("workspace_path", "")).suffix.lower() in DATA_SUFFIXES)):
                node["attachments"].append({**item, "file_kind": "data_attachment"})
            else:
                node["structures"].append(item)
        for item in node["attachments"]:
            if not isinstance(item, dict) or item.get("provenance") not in {"historical", "collection_snapshot", "missing"}:
                raise ValueError("Attachment provenance must be explicit")
            if item["provenance"] == "missing":
                if item.get("path"):
                    raise ValueError("Missing versions cannot substitute a present file")
            else:
                inside(root, item.get("path"))
        nodes.append(node)
    if any(parent not in graph for parents in graph.values() for parent in parents):
        raise ValueError("Unknown parent node")
    order = tuple(TopologicalSorter(graph).static_order())  # Reject cycles before writing outputs.
    return sorted(nodes, key=lambda n: order.index(n["id"]))


def saved_geometries(root, nodes):
    """Read archived coordinates for comparison. Never execute an archived script."""
    geometries = {}
    for node in nodes:
        for item in node['structures']:
            path = item.get('path')
            if not path or path in geometries:
                continue
            source = inside(root, path)
            geometries[path] = None
            if not source.is_file():
                continue
            try:
                if source.suffix.lower() == '.json':
                    atoms = load_atom_document(source)
                else:
                    from structure_image import _load_atoms
                    atoms = _load_atoms(str(source.parent), source.name)
                if not isinstance(atoms, dict):
                    geometries[path] = atoms
            except (OSError, ValueError, TypeError, KeyError, ImportError):
                continue  # Full preview diagnostics are recorded by the renderer.
    return geometries


def load_atom_document(path):
    from ase import Atoms
    doc = read_json(path)
    return Atoms([a["symbol"] for a in doc["atoms"]],
        positions=[[a["x"], a["y"], a["z"]] for a in doc["atoms"]], cell=doc.get("cell"), pbc=doc.get("pbc", False))


def same_geometry(first, second):
    if first is None or second is None:
        return False
    import numpy as np
    return (np.array_equal(first.numbers, second.numbers) and np.array_equal(first.pbc, second.pbc)
        and np.allclose(first.cell, second.cell, rtol=0, atol=1e-7)
        and np.allclose(first.positions, second.positions, rtol=0, atol=1e-7))


def finite_geometry(atoms):
    return all(map(isfinite, atoms.positions.flat)) and all(map(isfinite, atoms.cell.array.flat))


def structure_difference(before, after, geometries):
    if len(before) != 1 or len(after) != 1:
        return {}
    first, second = (geometries.get(group[0].get('path')) for group in (before, after))
    if first is None or second is None or not finite_geometry(first) or not finite_geometry(second):
        return {}
    import numpy as np
    delta = {}
    if first.get_chemical_formula() != second.get_chemical_formula():
        delta['composition'] = [first.get_chemical_formula(), second.get_chemical_formula()]
    if not np.allclose(first.cell, second.cell, rtol=0, atol=1e-7):
        delta['cell_vectors_A'] = [atoms.cell.array.round(6).tolist() for atoms in (first, second)]
    if not np.array_equal(first.pbc, second.pbc):
        delta['pbc'] = [atoms.pbc.tolist() for atoms in (first, second)]
    if np.array_equal(first.numbers, second.numbers):
        movement = second.positions - first.positions
        moved = np.where(np.linalg.norm(movement, axis=1) > 1e-7)[0]
        if len(moved):
            delta['changed_row_count'] = len(moved)
            delta['correspondence'] = 'Saved row comparison only; stable atom identity is not recorded. Do not interpret this as physical atom motion.'
            if np.allclose(movement, movement[0], rtol=0, atol=1e-7):
                delta['common_coordinate_shift_A'] = movement[0].round(6).tolist()
            elif len(moved) <= 4:
                delta['row_differences_by_saved_index'] = [
                    {'index': int(i), 'element': str(second.symbols[i]), 'translation_A': movement[i].round(6).tolist()}
                    for i in moved]
    return delta


def structure_story(nodes, operation_rows, geometries=None, *, available_only=False):
    """Saved structures alternate with short, evidence-backed action summaries."""
    by_tool = {(row['run_id'], row['tool_id']): row for row in operation_rows}
    entries, seen = [], set()
    previous_frame = set()
    previous_atoms = []
    geometries = geometries or {}
    used_ids = {node['id'] for node in nodes}
    historical_runs = {node['run_id'] for node in nodes for item in node['structures']
                       if item.get('provenance') == 'historical' and geometries.get(item.get('path')) is not None}
    for node in nodes:
        row = by_tool.get((node['run_id'], node.get('tool_id')), {})
        note = row.get('annotation') or node.get('annotation', {})
        identity = {key: node[key] for key in ('run_id', 'tool_id', 'command_id', 'step') if node.get(key)}
        inputs, outputs, unchanged = [], [], []
        for item in node['structures']:
            relation = item.get('relation', 'output')
            # A process with no declared geometry is an action, not a new frame.
            if item['provenance'] == 'missing' and 'relation' not in item:
                continue
            if available_only and (geometries.get(item.get('path')) is None or
                    item['provenance'] == 'collection_snapshot' and node['run_id'] in historical_runs):
                continue  # Current snapshots stay in records, never interleaved into retained history.
            key = (item.get('content_digest') or item.get('path'), item['provenance'])
            if relation == 'output':
                current = geometries.get(item.get('path'))
                if (item.get('content_digest') and key in previous_frame
                        or any(same_geometry(current, old) for old in previous_atoms)):
                    unchanged.append(item)
                else:
                    outputs.append(item)
            elif relation == 'unchanged' and any(entry['kind'] == 'structure' for entry in entries):
                unchanged.append(item)
            elif item.get('path') is None or key not in seen:
                inputs.append(item)
        def frame(items):
            nonlocal previous_frame, previous_atoms
            if not items:
                return
            number = sum(entry['kind'] == 'structure' for entry in entries) + 1
            frame_id = f'structure-{number}'
            while frame_id in used_ids:
                frame_id = 'frame-' + frame_id
            used_ids.add(frame_id)
            entries.append({'id': frame_id, 'kind': 'structure', 'title': f'结构 S{number}',
                'structures': items, **identity})
            previous_frame = {(item.get('content_digest') or item['path'], item['provenance']) for item in items if item.get('path')}
            seen.update(previous_frame)
            previous_atoms = [geometries.get(item.get('path')) for item in items]
        frame(inputs)
        entries.append({'id': node['id'], 'kind': 'action', 'title': node['title'], **identity,
            'reasoning_summary': note.get('purpose', ''),
            'summary_basis': note.get('basis', 'unknown'),
            'operation_summary': note.get('finding') or '',
            'summary_evidence': note.get('evidence', []),
            'structures': unchanged,
            'result': node.get('outcome', ''), 'native_status': node['native_status']})
        frame(outputs)
    return entries


def final_scientific_acceptance(attempts):
    if attempts:
        latest = attempts[-1]
        for event in reversed(latest.get("activity", [])):
            detail = event.get("detail") or {}
            if (event.get("run_id") == latest["run"]["run_id"] and detail.get("workflow_event") == "modelling_stage"
                    and detail.get("stage") == "deliver" and detail.get("next_stage") == "complete"):
                value = detail.get("scientific_acceptance")
                return value if isinstance(value, dict) and value.get("status") in {"partial", "covered"} else None
    return None


def review_transitions(attempts, nodes, rows, geometries):
    """Pair the visible geometry steps with nearby native observations and source evidence."""
    story = compact_story(structure_story(nodes, rows, geometries, available_only=True))
    native_tools = {(a['run']['run_id'], t['id']): t for a in attempts for t in a['tools']}
    checks = []
    for node in nodes:
        tool = native_tools.get((node['run_id'], node.get('tool_id')), {})
        evidence = check_evidence(tool)
        if evidence.get('observations') or node.get('kind') in {'validation', 'delivery'} and evidence:
            checks.append({'step': node['step'], 'kind': node.get('kind'), **evidence})
    check_index = {c['step']: c for c in checks}
    ordinal = {node['step']: i for i, node in enumerate(nodes) if node.get('step')}

    def observations_between(start, stop, run_id):
        return [check_index[n['step']] for n in nodes[start:stop]
            if n.get('run_id') == run_id and n.get('step') in check_index]

    steps = [entry['step'] for entry in story if entry['kind'] == 'action' and entry.get('step')]
    selected = {step for step in steps}
    # Reuse the same model/operation links used by the raw evidence index.
    evidence = {e['step']: e for e in modification_evidence(attempts,
        [node for node in nodes if node.get('step') in selected])}
    previous, previous_index, transitions = [], -1, []
    for i, entry in enumerate(story):
        if entry['kind'] == 'structure':
            previous = entry['structures']
            continue
        step = entry.get('step')
        if step not in evidence:
            continue
        index = ordinal[step]
        following = story[i + 1]['structures']
        record = evidence[step]
        compact = {k: record[k] for k in ('step', 'model_steps', 'source_step', 'execution', 'edit_count', 'script_edits', 'script', 'action_context') if k in record}
        compact['decisions'] = record['decisions'][:1]  # Retain both head and tail; the final action often follows protocol repair.
        for key, structures in (('before', previous), ('after', following)):
            compact[key] = [({k: item[k] for k in ('workspace_path', 'path', 'provenance', 'version_id') if k in item}
                | ({'formula': atoms.get_chemical_formula()} if (atoms := geometries.get(item.get('path'))) is not None else {}))
                for item in structures[:4]]
        compact['structure_difference'] = structure_difference(previous, following, geometries)
        compact['preceding_checks'] = observations_between(max(0, previous_index), index, entry['run_id'])[-3:]
        if step in check_index:
            compact['execution_checks'] = check_index[step]
        transitions.append(compact)
        previous_index = index
    if transitions:
        last = transitions[-1]
        run_id = nodes[ordinal[last['step']]]['run_id']
        last['subsequent_checks'] = observations_between(previous_index + 1, len(nodes), run_id)[-3:]
    return transitions


def validate_transition_notes(attempts, transitions, rows, nodes):
    identities = aliases(attempts)
    transition_steps = {row["step"] for row in transitions}
    annotations = {row['short_id']: row['annotation'] for row in rows}
    annotations.update({n['step']: n['annotation'] for n in nodes if not n.get('tool_id') and n.get('annotation')})
    issues = []
    for transition in transitions:
        step = transition['step']
        note = annotations.get(step, {})
        cited = note.get('evidence', [])
        path = '/steps/' + step
        finding = note.get('finding', '').strip()
        if not finding or identities[step] not in cited:
            issues.append({'path': path + '/finding', 'message': 'Describe the actual operation and result, and cite ' + step})
        decisions = {item['step'] for item in transition['decisions']}
        checks = {item['step'] for item in transition['preceding_checks'] if item.get('observations') or item.get('measurement_issues')}
        context = transition.get('action_context', {})
        stated = {step} if context.get('reason') or context.get('rewrite_reason') else set()
        inferred = {step} if context else set()
        if note.get('basis') in {'stated', 'inferred'}:
            required = decisions | stated if note['basis'] == 'stated' else decisions | checks | inferred
            if not note.get('purpose', '').strip() or not any(identities[ref] in cited for ref in required):
                issues.append({'path': path + '/purpose', 'message': 'Summarize the reason using linked decision/check evidence',
                    'available_evidence': sorted(required), 'read_requests': [
                        {'step': ref, 'view': 'transition' if ref in transition_steps else 'native'}
                        for ref in sorted(required)]})
    if issues:
        error = ReviewValidationError('Complete the listed story transitions with supported explanations', issues[0]['path'])
        error.issues = issues
        raise error


def export_story(output, entries, acceptance=None):
    """Flat rows and original file links for figures/tables in a later article."""
    write_json(output / 'trajectory.json', {'schema_version': 1, 'entries': entries,
        **({"scientific_acceptance": acceptance} if acceptance else {}),
        'note': 'Recorded order, not inferred causality. Collection snapshots are not preserved historical versions.'})
    fields = ['order', 'kind', 'step', 'operation', 'reasoning_summary', 'summary_basis', 'result',
        'file', 'preview', 'provenance', 'version_id', 'atom_count', 'elements', 'cell', 'pbc', 'run_id', 'tool_id', 'command_id']
    if acceptance:
        fields += ["task_acceptance", "task_qualification"]
    with (output / 'trajectory.csv').open('w', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for ordinal, entry in enumerate(entries, 1):
            for item in entry.get('structures') or [{}]:
                saved = item.get('structure_summary', {})
                writer.writerow({**({"task_acceptance": acceptance["status"], "task_qualification": acceptance.get("summary", "")}
                                    if acceptance else {}), 'order': ordinal, 'kind': entry['kind'], 'operation': entry.get('operation_summary') or entry['title'],
                    **{key: entry.get(key, '') for key in ('step', 'reasoning_summary', 'summary_basis', 'result', 'run_id', 'tool_id', 'command_id')},
                    'file': item.get('copied_file', ''), 'preview': item.get('preview', ''), 'provenance': item.get('provenance', ''),
                    'version_id': item.get('version_id', ''),
                    'atom_count': saved.get('atom_count', ''), **{key: json.dumps(saved[key], ensure_ascii=False) if key in saved else '' for key in ('elements', 'cell', 'pbc')}})

def link(path, label):
    return f'<a href="{quote(path)}">{escape(str(label))}</a>'


def review_progress(attempts, rows):
    return {'operations': len(rows), 'unexplained_operations': sum(not explanation_complete(row) for row in rows),
        'remaining_steps': [row['short_id'] for row in rows if not explanation_complete(row)],
        'evidence_ids': list(aliases(attempts))}


def prepare_review(folder: str, output_folder: str = "review-initial", notes_file: str = "review-notes.json") -> dict:
    """Build the factual graph/files/previews first; create small editable notes."""
    root, attempts = load_archive(folder)
    notes_path = destination(notes_file, root)
    if notes_path.exists():
        raise ReviewValidationError('Notes already exist; continue with update_review_notes/build_review', '/notes_file', notes_file=notes_file)
    notes = {'format': 'oaw.review-notes.v1', 'title': '结构修改与交付报告', 'summary': '', 'steps': {}}
    # Native identities/structure associations are computed, not editable JSON
    # that the model must copy back before it can create any output.
    write_json(notes_path, notes)
    receipt = build_review(folder, str(notes_path), output_folder)
    rows = operations(attempts)
    receipt.update(notes_file=display_path(notes_path), operation_index=[{
        key: row[key] for key in ('short_id', 'action', 'target_label', 'result_status', 'observed')
        } for row in rows[:20]], index_preview_complete=len(rows) <= 20,
        evidence_ids=list(aliases(attempts)),
        next='The report exists. Deliver it, or optionally add short summaries for key structure actions and rebuild once. Routine reads do not need individual annotations; missing versions remain findings.')
    return receipt


def update_review_notes(folder: str, notes_file: str, updates: dict) -> dict:
    """Merge reviewer notes by short step ID; keep native IDs and other notes intact."""
    root, attempts = load_archive(folder)
    path = destination(notes_file, root)
    notes = read_json(path)
    if not isinstance(notes, dict) or notes.get('format') != 'oaw.review-notes.v1':
        raise ReviewValidationError('Select the notes_file returned by prepare_review', '/notes_file')
    if not isinstance(updates, dict) or set(updates) - {'title', 'summary', 'steps'}:
        raise ReviewValidationError('updates supports title, summary and steps', '/updates')
    merged = {**notes, **{k: updates[k] for k in ('title', 'summary') if k in updates}, 'steps': dict(notes.get('steps', {}))}
    if not isinstance(updates.get('steps', {}), dict):
        raise ReviewValidationError('steps must map short IDs to explanations', '/updates/steps')
    for step, change in updates.get('steps', {}).items():
        if not isinstance(change, dict):
            raise ReviewValidationError('Each step update must be an object', '/updates/steps/' + step)
        previous = merged['steps'].get(step, {})
        merged['steps'][step] = {**previous, **change}
        if isinstance(change.get('node'), dict):
            merged['steps'][step]['node'] = {**previous.get('node', {}), **change['node']}
    rows = operations(attempts)
    plan = compile_notes(root, attempts, rows, merged)
    validate_manifest(root, attempts, plan)
    annotated = operations(attempts, plan['operations'])
    pending_commands = [node['step'] for node in plan['nodes'] if not node.get('tool_id')
        and not explanation_complete({'annotation': node.get('annotation', {})})]
    # Validate before replacing an accepted note. A refused annotation cannot
    # corrupt previous work or partially alter the source archive.
    temporary = path.with_name(path.name + '.pending')
    try:
        write_json(temporary, merged)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return {'notes_file': display_path(path), 'updated_steps': list(updates.get('steps', {})),
        **review_progress(attempts, annotated), 'remaining_command_steps': pending_commands,
        'next': 'Build once to render changed notes in a fresh folder. Routine-read annotations are optional; previously built reports are unchanged.'}


def read_review_step(folder: str, step: str, pointer: str = "", offset: int = 0, limit: int = 6000,
                     view: str = "native") -> dict:
    """Read a native record or the evidence for one visible structure transition."""
    root, attempts = load_archive(folder)
    reference = aliases(attempts).get(step)
    if reference is None:
        raise ReviewValidationError('Use a short ID from the inspection result', '/step', step=step)
    if offset < 0 or not 1 <= limit <= 24000:
        raise ReviewValidationError('offset >= 0 and 1 <= limit <= 24000', '/limit')
    if view == 'transition':
        rows = operations(attempts)
        draft = compile_notes(root, attempts, rows, {'format': 'oaw.review-notes.v1'})
        nodes = validate_manifest(root, attempts, draft)
        records = review_transitions(attempts, nodes, rows, saved_geometries(root, nodes))
        value = next((item for item in records if item['step'] == step), None)
        if value is None:
            raise ReviewValidationError('This record has no visible structure transition; read its native payload instead',
                '/step', step=step, retry_arguments={'folder': folder, 'step': step, 'view': 'native',
                    'offset': offset, 'limit': limit})
    elif view == 'native':
        attempt = next(a for a in attempts if a['run']['run_id'] == reference['run_id'])
        value = next(r for r in attempt[{'tool': 'tools', 'model': 'models', 'command': 'commands'}[reference['kind']]] if r['id'] == reference['id'])
    else:
        raise ReviewValidationError('Use native or transition', '/view')
    if pointer:
        if not pointer.startswith('/'):
            raise ReviewValidationError('Use a JSON pointer beginning with /', '/pointer')
        try:
            for component in pointer[1:].split('/'):
                key = component.replace('~1', '/').replace('~0', '~')
                value = value[int(key)] if isinstance(value, list) else value[key]
        except (KeyError, IndexError, TypeError, ValueError):
            keys = list(value)[:16] if isinstance(value, dict) else []
            raise ReviewValidationError('Pointer not found in this record. Read the native record without a pointer.',
                '/pointer', step=step, pointer=pointer, available_keys=keys,
                retry_arguments={'folder': folder, 'step': step, 'view': view, 'offset': 0, 'limit': limit})
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    end = min(offset + limit, len(text))
    return {'step': step, 'reference': reference, 'pointer': pointer, 'text': text[offset:end],
        'offset': offset, 'total_chars': len(text), 'next_offset': end if end < len(text) else None}


def build_review(folder: str, manifest_file: str = "", output_folder: str = "review-output",
                 steps: dict | None = None, summary: str = "", require_story: bool = False) -> dict:
    """Build structure → short decision/action → structure, with article data files."""
    root, attempts = load_archive(folder)
    if manifest_file and (steps is not None or summary):
        raise ReviewValidationError('Use either an existing manifest_file or inline steps/summary', '/manifest_file')
    simple = not manifest_file
    manifest = read_json(Path(manifest_file)) if manifest_file else {
        'format': 'oaw.review-notes.v1', 'steps': steps if steps is not None else {}, 'summary': summary}
    if isinstance(manifest, dict) and manifest.get('format') == 'oaw.review-notes.v1':
        manifest = compile_notes(root, attempts, operations(attempts), manifest)
    nodes = validate_manifest(root, attempts, manifest)
    operation_rows = operations(attempts, manifest.get("operations"))
    operation_by_tool = {(row["run_id"], row["tool_id"]): row for row in operation_rows}
    geometries = saved_geometries(root, nodes)
    transitions = review_transitions(attempts, nodes, operation_rows, geometries) if require_story else []
    if require_story:
        validate_transition_notes(attempts, transitions, operation_rows, nodes)
    output = destination(output_folder, root)
    if output.exists():
        raise ValueError("Use a fresh output directory separate from the source archive")
    output.mkdir()
    warnings, rows, source_links = list(statistics(attempts)["record_gaps"]), [], []
    warnings.extend(statistics(attempts)['command_evidence_gaps'])
    unexplained = [row["short_id"] for row in operation_rows if not explanation_complete(row)]
    if unexplained and not simple:
        warnings.append({"kind": "operations_unexplained", "count": len(unexplained), "operations": unexplained,
                         "note": "Native action facts are available; reviewer purpose/findings/follow-up explanations are still absent."})
    unexplained_commands = [node.get('step', node['id']) for node in nodes if manifest.get('sequence_edges')
        and not node.get('tool_id') and not explanation_complete({'annotation': node.get('annotation', {})})]
    if unexplained_commands and not simple:
        warnings.append({'kind': 'commands_unexplained', 'steps': unexplained_commands})
    for name in ("task.json", "collection.json"):
        source = inside(root, name)
        if source.is_file():
            (output / "raw").mkdir(exist_ok=True)
            shutil.copy2(source, output / "raw" / name)
            source_links.append(link("raw/" + name, name))
    collection = read_json(inside(root, "collection.json"), {})
    warnings.extend({"source": "collection.json", **warning} for warning in collection.get("warnings", []))
    snapshot_root = inside(root, "sandbox files")
    if snapshot_root.is_dir():
        for path in snapshot_root.rglob("*"):
            if path.is_file():
                source = inside(root, str(path.relative_to(root)))
                copied = output / path.relative_to(root)
                copied.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, copied)
    for ordinal, attempt in enumerate(attempts, 1):
        target = output / "raw" / f"attempt-{ordinal:02d}"
        target.mkdir(parents=True)
        for name in NATIVE_FILES:
            source = attempt["directory"] / name
            if source.is_file():
                shutil.copy2(source, target / name)
        for item in attempt["outputs"]:
            if item.get("provenance") == "historical":
                source = inside(attempt["directory"], item["path"])
                if source.is_file():
                    copied = target / item["path"]
                    copied.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, copied)
        source_links.append(link(str(target.relative_to(output)) + "/run.json", attempt["run"]["run_id"]))
    rendered_files, render_queue = {}, {}
    rotation = "15x,25y"
    for ordinal, node in enumerate(nodes, 1):
        for number, item in enumerate(node["attachments"], 1):
            if item["provenance"] == "missing":
                warnings.append({"node": node["id"], "kind": "missing_data_attachment", "note": item.get("note", "")})
                continue
            source = inside(root, item["path"])
            if not source.is_file():
                item["available"] = False
                warnings.append({"node": node["id"], "kind": "file_unavailable", "path": item["path"]})
                continue
            copied = output / "attachments" / f"A{ordinal:03d}-{number:02d}-{source.name}"
            copied.parent.mkdir(exist_ok=True)
            shutil.copy2(source, copied)
            item.update(available=True, copied_file=str(copied.relative_to(output)), file_kind="data_attachment")
        for number, item in enumerate(node["structures"], 1):
            if item["provenance"] == "missing":
                if "relation" in item or not simple:
                    kind = ("unversioned_structure_reference" if item.get("relation") in {"input", "unchanged"}
                        else "missing_version")
                    warnings.append({"node": node["id"], "kind": kind, "note": item.get("note", "")})
                continue
            source = inside(root, item["path"])
            if not source.is_file():
                item["available"] = False
                warnings.append({"node": node["id"], "kind": "file_unavailable", "path": item["path"]})
                continue
            if source in rendered_files:
                original = rendered_files[source]
                item.update({k: original[k] for k in ('available', 'copied_file', 'preview_kind',
                    'structure_summary', 'render_input', 'render_conversion', 'content_digest') if k in original})
                if source in render_queue:
                    render_queue[source][2].append(item)
                continue
            rendered_files[source] = item
            extension = source.suffix.lower() or ".vasp"
            name = f"S{ordinal:03d}-{number:02d}{extension}"
            copied = output / "structures" / name
            copied.parent.mkdir(exist_ok=True)
            shutil.copy2(source, copied)
            with copied.open('rb') as stream:
                digest = file_digest(stream, 'sha256').hexdigest()
            item.update(available=True, copied_file=str(copied.relative_to(output)),
                content_digest=digest, preview_kind="saved_file_render_not_ui_capture")
            preview = output / "previews" / f"S{ordinal:03d}-{number:02d}.png"
            try:
                # The package includes the original maintained structure-image
                # script, not a fork of its reader/renderer.
                os.environ.setdefault("MPLBACKEND", "Agg")
                from structure_image import _load_atoms, structure_bounds
                render_input = copied
                if extension == ".json":
                    # Native Atom Structure JSON is data, not an ASE database.
                    # Keep the original file; a labelled format-only rendering
                    # intermediate preserves its supplied coordinates/cell.
                    from ase.io import write
                    atoms = geometries.get(item['path'])
                    if atoms is None:
                        atoms = load_atom_document(copied)
                    render_input = output / "render-inputs" / f"S{ordinal:03d}-{number:02d}.extxyz"
                    render_input.parent.mkdir(exist_ok=True)
                    write(render_input, atoms, format="extxyz")
                    item["render_input"] = str(render_input.relative_to(output))
                    item["render_conversion"] = "Native JSON coordinates/cell only; format conversion for preview, not a historical original."
                saved_atoms = geometries.get(item['path'])
                if saved_atoms is None:
                    saved_atoms = _load_atoms(str(render_input.parent), render_input.name)
                if isinstance(saved_atoms, dict):
                    raise ValueError(saved_atoms["error"])
                if not finite_geometry(saved_atoms):
                    raise ValueError("Saved structure has non-finite coordinates or cell vectors")
                item["structure_summary"] = {"atom_count": len(saved_atoms),
                    "elements": dict(Counter(saved_atoms.get_chemical_symbols())),
                    "cell": saved_atoms.cell.array.tolist(), "cell_lengths": saved_atoms.cell.lengths().tolist(),
                    "pbc": saved_atoms.pbc.tolist(), "source": "saved_file_metadata_no_calculation"}
                bounds = structure_bounds(saved_atoms, rotation)
                if not all(map(isfinite, bounds)):
                    raise ValueError("Saved structure has non-finite preview bounds")
                render_queue[source] = (saved_atoms, preview, [item], bounds, node["id"])
            except Exception as exc:
                warnings.append({"node": node["id"], "kind": "preview_unavailable", "message": str(exc)})
    if render_queue:
        from structure_image import render_atoms
        bounds = list(zip(*(entry[3] for entry in render_queue.values())))
        viewport = [min(bounds[0]), min(bounds[1]), max(bounds[2]), max(bounds[3])]
        for atoms, preview, items, _, node_id in render_queue.values():
            try:
                preview.parent.mkdir(exist_ok=True)
                render_atoms(atoms, preview, rotation, 300, bbox=viewport)
                for item in items:
                    item["preview"] = str(preview.relative_to(output))
            except Exception as exc:
                warnings.append({"node": node_id, "kind": "preview_unavailable", "message": str(exc)})
    for node in nodes:
        fragments = []
        for item in [*node["structures"], *node["attachments"]]:
            body = f'<p>{escape(item["provenance"])} · {escape(item.get("relation", "output"))} · {escape(str(item.get("note", "")))}</p>'
            if item.get("copied_file"):
                body += link(item["copied_file"], item["path"])
            if item.get("structure_summary"):
                saved = item["structure_summary"]
                body += '<p>' + escape(f'{saved["atom_count"]} atoms · {saved["elements"]} · cell lengths Å: {[round(v, 5) for v in saved["cell_lengths"]]} · PBC: {saved["pbc"]}') + '</p>'
            if item.get("preview"):
                body += f'<figure><img src="{quote(item["preview"])}" alt="Saved structure file preview"><figcaption>文件预览 · 来自上述保存文件；非历史界面截图</figcaption></figure>'
            elif item.get("file_kind") == "data_attachment" and item.get("available"):
                body += '<strong>数据附件 · 无结构预览</strong>'
            elif item.get("provenance") == "missing":
                body += '<strong>历史版本缺失；未用最终结构替代</strong>'
            else:
                body += '<strong>文件或预览不可用，详见报告告警</strong>'
            fragments.append('<div class="structure">' + body + '</div>')
        if not fragments:
            fragments = ['<p>该节点未单独绑定结构文件；结果可能列于分支节点，具体以执行证据和结构来源说明为准。</p>']
        evidence = {k: node[k] for k in ("run_id", "tool_id", "command_id") if node.get(k)}
        operation = operation_by_tool.get((node["run_id"], node.get("tool_id")))
        explanation = annotation_html(operation) if operation else ""
        if not operation and node.get('annotation'):
            explanation = annotation_html({'annotation': node['annotation']})
        if operation:
            explanation += '<p><a href="#op-' + operation["short_id"].replace(":", "-") + '">查看本次操作的对象、范围和实际反馈</a></p>'
        rows.append(f'<section id="details-{node["id"]}"><h2>{escape(node["title"])}</h2><p class="status">{escape(node["native_status"])}</p><p>{escape(str(node.get("outcome", "")))}</p>'
            + explanation + ''.join(fragments) + '<details><summary>原始证据身份</summary><pre>' + escape(json.dumps(evidence, ensure_ascii=False, indent=2)) + '</pre></details></section>')
    story = structure_story(nodes, operation_rows, geometries, available_only=require_story)
    if require_story:
        warnings.extend({"kind": "transition_reason_unknown", "step": entry["step"]}
                        for entry in story if entry["kind"] == "action" and entry["summary_basis"] == "unknown")
        write_json(output / 'transition-evidence.json', transitions)
    acceptance = final_scientific_acceptance(attempts)
    export_story(output, story, acceptance)
    svg, mermaid = flowchart(story, image_root=output)
    (output / "flowchart.svg").write_text(svg, encoding="utf-8")
    (output / "flowchart.mmd").write_text(mermaid, encoding="utf-8")
    # Complete tools and all logical request groups remain available on demand.
    timeline = []
    for ordinal, attempt in enumerate(attempts, 1):
        prefix = f"raw/attempt-{ordinal:02d}"
        tools = "".join(operation_html(row, prefix) for row in operation_rows if row["run_id"] == attempt["run"]["run_id"])
        groups = defaultdict(list)
        for model in attempt["models"]:
            groups[(model.get("run_attempt"), model.get("scope"), model.get("role"), model.get("model_request"))].append(model)
        requests = []
        for key, models in groups.items():
            interrupted = sum(m.get("state") == "interrupted" for m in models)
            items = ''.join('<li>' + escape(f"attempt {m.get('model_attempt')} · {m.get('state')} · {elapsed(m)}s · input={m.get('input_tokens', 'unknown')} · {m['id']}") + '</li>' for m in models)
            requests.append(f'<details><summary>{escape(str(key[2]))} request {escape(str(key[3]))} · {len(models)} attempts / {interrupted} interrupted</summary><ol>{items}</ol></details>')
        progress = [row for row in attempt.get('activity', []) if row.get('metadata', {}).get('type') == 'agent_progress'
            and row.get('metadata', {}).get('kind') != 'model_reasoning']
        host_progress = ('<details><summary>宿主进度与恢复 · ' + str(len(progress)) + '条</summary><ol>' + ''.join(
            '<li>' + escape(str(row.get('timestamp')) + ' · ' + str(row['metadata'].get('text', '')))
            + '</li>' for row in progress) + '</ol>' + link(prefix + '/run activity.json', '完整持久活动记录') + '</details>') if progress else ''
        timeline.append(f'<details><summary>尝试 {ordinal} · {escape(attempt["run"]["run_id"])} · {len(attempt["tools"])} 工具调用</summary>' + tools
            + ''.join(requests) + host_progress + link(prefix + '/tool calls.json', '完整工具参数/回执') + ' · ' + link(prefix + '/model requests.json', '完整模型输入/响应') + '</details>')
    stats = statistics(attempts)
    structure_items = [item for node in nodes for item in node["structures"]]
    preview_count = sum(bool(item.get("preview")) for item in structure_items)
    preview_status = "not_applicable"
    if structure_items:
        preview_status = ("complete" if preview_count == len(structure_items)
                          else "partial" if preview_count else "unavailable")
    report = {"schema_version": 2, "title": str(manifest.get("title", "Modelling review")),
        "source_session": manifest.get("source_session") or source_session(root),
        "summary": str(manifest.get("summary", "")), "statistics": stats, "nodes": nodes, "operations": operation_rows, "warnings": warnings,
        "provenance_note": "Retained writes use the native Run and command version record. Legacy file attributions and reviewer annotations are recorded separately.",
        "preview_note": "Previews render saved files now; no archived program or scientific calculation was executed.",
        "preview_status": preview_status,
        "story": story, "annotations_optional": simple and not require_story,
        "explanation_status": ("complete" if transitions else "records_only") if require_story else "optional" if simple else "complete" if not unexplained and not unexplained_commands else "incomplete",
        "sequence_note": "Dashed arrows indicate recorded order only, not data derivation."}
    if acceptance:
        report["scientific_acceptance"] = acceptance
    qualification = str((acceptance or {}).get("summary") or "")
    if report['explanation_status'] == 'records_only':
        declared = [item for node in nodes for item in node['structures'] if item.get('workspace_path') or item.get('path')]
        report['records_only_reason'] = ('historical_structure_unavailable' if declared else 'no_saved_structure')
        report['records_only_note'] = ("No retained historical structure can be shown; available collection snapshots stay labelled in records."
            if declared else "No structure save is recorded; there is no evidenced historical preview to recover.")
    write_json(output / "review.json", report)
    (output / "操作说明.md").write_text(operations_markdown(operation_rows), encoding="utf-8")
    shutil.copy2(Path(__file__).with_name('report.css'), output / 'report.css')
    html = '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    html += '<title>' + escape(report['title']) + '</title><link rel="stylesheet" href="report.css"></head><body><div class="page">'
    document_head = html
    html += '<header><h1>' + escape(report['title']) + '</h1></header><main id="sequence">'
    if qualification:
        html += '<p>' + escape(qualification) + '</p>'
    html += story_html(story) if compact_story(story) else '<p>未保留可展示的结构，详见完整记录。</p>'
    html += '</main><footer>' + link('records.html', '完整记录与文件来源') + link('review.zip', '报告 ZIP') + link('trajectory.csv', '数据 CSV') + link('flowchart.svg', '流程图 SVG') + '</footer></div></body></html>'
    (output / "index.html").write_text(html, encoding="utf-8")
    records = document_head + '<header><h1>完整记录与文件来源</h1><p>' + link('index.html', '返回结构演变') + '</p></header>'
    records += '<p>' + escape(report['summary']) + '</p><aside class="appendix">'
    records += '<details><summary>文件来源与步骤细节</summary>' + ''.join(rows) + '</details>'
    records += '<details><summary>缺失与告警 · ' + str(len(warnings)) + '</summary><pre>' + escape(json.dumps(warnings, ensure_ascii=False, indent=2)) + '</pre></details>'
    records += '<details id="timeline"><summary>完整执行记录 · ' + str(len(operation_rows)) + ' 次工具调用</summary>' + ''.join(timeline) + '</details>'
    records += '<details id="sources"><summary>原始记录</summary>' + '<br>'.join(source_links) + '<p>raw/按尝试保存原生导出。</p>' + link('trajectory.json', '完整结构序列 JSON') + '</details></aside></div></body></html>'
    (output / 'records.html').write_text(records, encoding='utf-8')
    markdown = [f'# {report["title"]}', '',
        '[结构演变报告](index.html) · [修改流程图](flowchart.svg) · [可编辑序列](结构演变.md)', '',
        '[完整记录与文件来源](records.html) · [文章数据 CSV](trajectory.csv) · [结构序列 JSON](trajectory.json)', '',
        '图片为保存文件预览；缺失历史版本不补造。']
    (output / "README.md").write_text('\n'.join(markdown) + '\n', encoding="utf-8")
    story_markdown = [f'# {report["title"]}', '']
    if qualification:
        story_markdown.extend([qualification, ""])
    for index, entry in enumerate(compact_story(story)):
        if index:
            story_markdown += ['↓', '']
        if entry['kind'] == 'action':
            story_markdown += ['思考：' + decision_text(entry), '',
                '操作：' + operation_text(entry), '']
        else:
            for item in entry['structures']:
                if item.get('preview'):
                    story_markdown += ['![结构文件预览](' + quote(item['preview']) + ')', '']
                story_markdown += [('[' + Path(item['path']).name + '](' + quote(item['copied_file']) + ')' if item.get('copied_file') else '结构版本缺失') + ' · ' + item['provenance'], '']
    story_markdown += ['[完整记录与文件来源](records.html)', '']
    (output / '结构演变.md').write_text('\n'.join(story_markdown), encoding='utf-8')
    archive = output / "review.zip"
    files = [p for p in output.rglob('*') if p.is_file()]
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        for path in files:
            bundle.write(path, str(path.relative_to(output)))
    return {"report": display_path(output / "index.html"), "flowchart": display_path(output / "flowchart.svg"),
        "story": display_path(output / '结构演变.md'), "data_csv": display_path(output / 'trajectory.csv'), "data_json": display_path(output / 'trajectory.json'),
        "bundle": display_path(archive), "runs": [attempt["run"]["run_id"] for attempt in attempts],
        "source_session": report["source_session"], "operations": len(operation_rows), "unexplained_operations": len(unexplained), "nodes": len(nodes), "previews": preview_count, "preview_status": preview_status,
        "warnings": warnings, "statistics": stats, 'explanation_status': report['explanation_status'],
        **({key: report[key] for key in ('records_only_reason', 'records_only_note')} if 'records_only_reason' in report else {}),
        'remaining_steps': [] if simple else [row['short_id'] for row in operation_rows if not explanation_complete(row)],
        'remaining_command_steps': [] if simple else unexplained_commands,
        'next': 'Deliver the report, structure files/images and trajectory data. Missing historical structures or optional summaries do not require rebuilding or annotating every tool call.'}


def batch_error(error):
    return {"message": str(error), "issues": getattr(error, "issues", [])}


def transition_index(record):
    """Keep ordinary inspection within a short native tool response."""
    entry = {key: record[key] for key in ('step', 'source_step') if key in record}
    entry['decision_steps'] = [item['step'] for item in record['decisions']]
    entry['before'] = [item.get('formula') or item.get('provenance') for item in record['before']]
    entry['after'] = [item.get('formula') or item.get('provenance') for item in record['after']]
    if record['structure_difference']:
        entry['geometry_facts'] = {
            k: v for k, v in record['structure_difference'].items() if k != 'cell_vectors_A'}
        if record['structure_difference'].get('cell_vectors_A'):
            entry['geometry_facts']['cell_changed'] = True
    for key in ('preceding_checks', 'subsequent_checks'):
        if record.get(key):
            entry[key] = [item['step'] for item in record[key]]
    entry['read_requests'] = {'transition': {'step': record['step'], 'view': 'transition'},
        'decisions': [{'step': item['step'], 'view': 'native'} for item in record['decisions']]}
    if record.get('preceding_checks'):
        entry['read_requests']['checks'] = [{'step': item['step'], 'view': 'native'} for item in record['preceding_checks']]
    if context := record.get('action_context'):
        entry['action_context'] = {key: value[:240] for key in ('question', 'rewrite_reason', 'expected_output')
                                   if isinstance(value := context.get(key), str)}
        if isinstance(assessment := context.get('previous_assessment'), dict):
            entry['action_context']['previous_assessment'] = {
                key: value[:180] for key in ('hypothesis', 'measurement') if isinstance(value := assessment.get(key), str)}
    if record['decisions']:
        decision = record['decisions'][0]
        excerpt = decision.get('decision_excerpt', '')
        entry['decision'] = {'step': decision['step'], 'excerpt': excerpt if len(excerpt) <= 380
                            else excerpt[:180] + ' […] ' + excerpt[-180:]}
    if calls := record.get('script', {}).get('calls'):
        entry['observed_source_calls'] = calls[:8]
    groups = ('preceding_checks', 'execution_checks', 'subsequent_checks')
    observations = []
    for key in groups:
        checks = record.get(key) or []
        for check in (checks if isinstance(checks, list) else [checks]):
            if measured := [text[:160] for text in check.get('observations', [])[:2] if isinstance(text, str)]:
                observations.append({'step': check['step'], 'observations': measured})
    if observations:
        entry['measured_evidence'] = observations[-3:]
    return entry


TRANSITION_PAGE_CHARS = 5600


def archive_sources(archives, archive_index):
    if archive_index:
        if archives is not None:
            raise ValueError("Supply archives or archive_index")
        archives = read_json(inside(Path.cwd().resolve(), archive_index))
    if not isinstance(archives, dict) or not archives:
        raise ValueError("Supply exported folders by task label or the archive_index returned by inspect_batch")
    return archives


def inspect_batch(archives: dict | None = None, start: int = 0, limit: int = 1,
                  view: str = "index", step_offset: int = 0, evidence_file: str = "", archive_index: str = "") -> dict:
    """Read a page of exported tasks and retain their paths for later pages and builds."""
    if start < 0 or not 1 <= limit <= 5:
        raise ValueError("start must be non-negative and limit must be between 1 and 5")
    if view not in {"index", "evidence"} or step_offset < 0:
        raise ValueError("Use view=index or view=evidence and a non-negative step_offset.")
    archives = archive_sources(archives, archive_index)
    if not archive_index and all(isinstance(folder, str) for folder in archives.values()):
        roots = {label: Path(folder).resolve() for label, folder in archives.items()}
        index_name = f".review-inspection/batch-{uuid4().hex}.json"
        candidate = (Path.cwd() / index_name).resolve()
        if not any(candidate.is_relative_to(root) or root.is_relative_to(candidate) for root in roots.values()):
            index_path = resolve_output_path(index_name)
            write_json(index_path, {label: str(root) for label, root in roots.items()})
            archive_index = display_path(index_path)
    index_receipt = {"archive_index": archive_index} if archive_index else {}
    page = list(archives.items())[start:start + limit]
    results = {}
    # Reserve room for task metadata in the normal CLI result window.
    remaining = TRANSITION_PAGE_CHARS
    for task_offset, (label, folder) in enumerate(page, start):
        try:
            if not isinstance(folder, str):
                raise ValueError("Each archive value must be an exported folder path")
            cache = evidence_file if task_offset == start else ""
            root = Path(folder).resolve(strict=True)
            inspection = Path(".review-inspection") / sha256(str(root).encode()).hexdigest()[:16]
            if cache:
                cached_path = inside(Path.cwd().resolve(), cache)
                if cached_path.parent != (Path.cwd() / inspection).resolve() or cached_path.is_relative_to(root):
                    raise ValueError("Use the evidence_file returned for this task")
                snapshot = read_json(cached_path)
                if not isinstance(snapshot, dict) or snapshot.get("archive") != str(root) or not isinstance(snapshot.get("transitions"), list):
                    raise ValueError("Use the transition evidence file returned for this archive")
            else:
                signature = sha256(json.dumps([(str(f.relative_to(root)), f.stat().st_size, f.stat().st_mtime_ns)
                    for f in sorted(root.rglob('*')) if f.is_file()], ensure_ascii=False).encode()).hexdigest()[:24]
                saved_cache = inside(Path.cwd().resolve(), str(inspection / ("snapshot-" + signature + ".json")))
                if saved_cache.is_file() and not saved_cache.is_relative_to(root):
                    cache = display_path(saved_cache)
                    snapshot = read_json(saved_cache)
                else:
                    snapshot = None
            if not cache:
                root, attempts = load_archive(folder)
                rows = operations(attempts)
                draft = compile_notes(root, attempts, rows, {'format': 'oaw.review-notes.v1'})
                nodes = validate_manifest(root, attempts, draft)
                snapshot = {"scientific_acceptance": final_scientific_acceptance(attempts),
                            "archive": str(root), "title": draft["title"], "source_session": draft["source_session"],
                            "transitions": review_transitions(attempts, nodes, rows, saved_geometries(root, nodes)),
                            "deliveries": [{"step": row["short_id"], "structure_path": (tool.get("arguments") or {}).get("structure_path"),
                                "target": (tool.get("arguments") or {}).get("target"),
                                "revision": (tool.get("response") or {}).get("revision"),
                                "readback_check": (tool.get("response") or {}).get("readback_check")}
                                for attempt in attempts for tool in attempt["tools"]
                                if tool.get("name") == "run_delivery_step" and isinstance(tool.get("response"), dict)
                                for row in rows if row.get("tool_id") == tool.get("id")]}
                if not saved_cache.is_relative_to(root):
                    saved_cache.parent.mkdir(parents=True, exist_ok=True)
                    write_json(saved_cache, snapshot)
                    cache = display_path(saved_cache)
            transitions = snapshot["transitions"]
            item = {"title": snapshot["title"], "source_session": snapshot["source_session"], "steps": []}
            if step_offset == 0 and snapshot.get("scientific_acceptance"):
                verdict = snapshot["scientific_acceptance"]
                item["scientific_acceptance"] = verdict
                if len(json.dumps(verdict, ensure_ascii=False)) > 1200:
                    item["scientific_acceptance"] = {key: verdict[key] for key in ("status", "summary", "scope") if key in verdict}
                    item["scientific_acceptance_reference"] = {"file": cache, "pointer": "/scientific_acceptance"}
            results[label] = item
            if offset_deliveries := snapshot.get("deliveries"):
                if step_offset == 0:
                    item["deliveries"] = [{key: value for key, value in delivery.items() if key != "readback_check"}
                        | {"check_status": (delivery.get("readback_check") or {}).get("status")}
                        for delivery in offset_deliveries]
            remaining -= len(json.dumps(item, ensure_ascii=False))
            offset = step_offset if task_offset == start else 0
            for index, record in enumerate(transitions[offset:], offset):
                if view == "index":
                    record = transition_index(record)
                size = len(json.dumps(record, indent=2))
                if view == "evidence" and size > TRANSITION_PAGE_CHARS:
                    # One large record remains reachable through the existing
                    # targeted reader, with its native evidence IDs intact.
                    record = {**transition_index(record), "details": "read_review_step"}
                    size = len(json.dumps(record, indent=2))
                if size > remaining and not any(row.get("steps") for row in results.values()):
                    record = {key: record[key] for key in ("step", "source_step", "before", "after", "read_requests") if key in record}
                    record["details"] = "read_review_step"
                    size = len(json.dumps(record, ensure_ascii=False))
                if size > remaining and any(row.get("steps") for row in results.values()):
                    if not item["steps"]:
                        results.pop(label)
                    cursor = {**index_receipt, "task_labels": list(archives), "items": results, "next_offset": task_offset, "next_step_offset": index}
                    if not cache:
                        # A selected archive can itself be the workspace root.
                        # In that case keep reads working without writing inside it.
                        if not (Path.cwd() / inspection).resolve().is_relative_to(root):
                            output = destination(str(inspection / ("transitions-" + uuid4().hex + ".json")), root)
                            write_json(output, snapshot)
                            cache = display_path(output)
                    if cache:
                        cursor["evidence_file"] = cache
                    cursor["next_page"] = {key: cursor[key] for key in ("archive_index", "evidence_file") if key in cursor}
                    cursor["next_page"].update(start=task_offset, step_offset=index, view=view, limit=limit)
                    return cursor
                item["steps"].append(record)
                remaining -= size
        except (TypeError, ValueError, OSError) as error:
            results[label] = {"error": batch_error(error)}
    next_offset = start + limit if start + limit < len(archives) else None
    return {**index_receipt, "items": results, "task_labels": list(archives),
            "next_offset": next_offset,
            "next_page": {**index_receipt, "start": next_offset, "step_offset": 0, "view": view, "limit": limit}
                         if next_offset is not None else None}


def build_batch(archives: dict | None = None, batch_folder: str = "review-batch", notes_file: str = "",
                archive_index: str = "", resume_from: str = "") -> dict:
    """Build reports, optionally reusing completed ZIPs from a prior batch of the same archives."""
    cwd = Path.cwd().resolve()
    if notes_file:
        if archives is not None:
            raise ValueError("Supply archives or notes_file")
        archives = read_json(inside(cwd, notes_file))
        if not isinstance(archives, dict):
            raise ValueError("Use a JSON object in notes_file")
    if archive_index:
        sources = archive_sources(None, archive_index)
        notes = archives if archives is not None else {}
        if set(notes) - sources.keys():
            raise ValueError("Use task labels from the archive index")
        for item in notes.values():
            if not isinstance(item, dict) or set(item) - {"steps", "summary"}:
                raise ValueError("Indexed notes accept steps and summary by task label; paths come from the archive index")
        archives = {label: {**notes.get(label, {}), "folder": folder} for label, folder in sources.items()}
    if not isinstance(archives, dict) or not archives:
        raise ValueError("Supply at least one exported archive in the archives object")
    sources = {label: str(Path(item['folder']).resolve()) for label, item in archives.items()
               if isinstance(item, dict) and isinstance(item.get('folder'), str)}
    if not sources:
        raise ValueError("Supply exported archive paths in archives")
    roots = [Path(folder) for folder in sources.values()]
    candidate = (cwd / batch_folder).resolve()
    if any(candidate.is_relative_to(root) or root.is_relative_to(candidate) for root in roots):
        raise ValueError("Write outputs outside every source archive")
    previous = {}
    prior = None
    if resume_from:
        prior = inside(cwd, resume_from)
        if candidate.is_relative_to(prior) or prior.is_relative_to(candidate):
            raise ValueError("Write the resumed batch to a fresh directory beside the previous batch")
        previous_sources = read_json(inside(prior, '.batch-archives.json'))
        if not isinstance(previous_sources, dict) or list(previous_sources.items()) != list(sources.items()):
            raise ValueError("Resume a batch of the same exported archives and task labels")
        previous = read_json(inside(prior, 'reports.json'))
        if not isinstance(previous, dict):
            raise ValueError("Use the batch directory returned by build_batch")
    output = resolve_output_path(batch_folder)
    output.mkdir()
    results = {}
    for number, (label, item) in enumerate(archives.items(), 1):
        try:
            if (not isinstance(item, dict) or label not in sources
                    or set(item) - {'folder', 'steps', 'summary'}):
                raise ValueError("Each entry needs folder and accepts steps and summary")
            saved = previous.get(label, {})
            if isinstance(saved, dict) and saved.get('bundle'):
                saved_zip = inside(prior, saved['bundle'])
                if (not saved_zip.is_file() or saved_zip.name != 'review.zip'
                        or saved_zip.parent.parent != prior):
                    raise ValueError("The completed report ZIP in the previous batch is missing or invalid")
                reused_zip = output / saved_zip.parent.name / 'review.zip'
                reused_zip.parent.mkdir()
                shutil.copy2(saved_zip, reused_zip)
                results[label] = {**saved, 'folder': reused_zip.parent.name,
                                  'bundle': f'{reused_zip.parent.name}/review.zip', 'reused': True}
                continue
            root = Path(sources[label])
            title = source_session(root).get("title") or label
            safe_title = re.sub(r'[^\w.-]+', '-', title).strip('.-_')[:64] or 'report'
            name = f'{number:02d}-{safe_title}'
            receipt = build_review(item['folder'], output_folder=display_path(output / name),
                steps=item.get('steps'), summary=item.get('summary', ''), require_story=True)
            results[label] = {"title": title, "source_session": receipt["source_session"],
                "runs": receipt["runs"], "explanation_status": receipt["explanation_status"], "folder": name,
                "bundle": name + "/review.zip", 'previews': receipt['previews'], 'preview_status': receipt['preview_status'],
                'warning_count': len(receipt['warnings']),
                **({'records_only_reason': receipt['records_only_reason']} if 'records_only_reason' in receipt else {})}
        except (TypeError, ValueError, OSError) as error:
            results[label] = {"error": batch_error(error)}
    write_json(output / ".batch-archives.json", sources)
    write_json(output / "reports.json", results)
    bundle_path = None
    if any("bundle" in item for item in results.values()):
        bundle_path = output / "reports.zip"
        with ZipFile(bundle_path, "w") as bundle:
            bundle.write(output / "reports.json", "reports.json")
            for item in results.values():
                if item.get("bundle"):
                    bundle.write(output / item["bundle"], item["folder"] + ".zip")
    receipt = {"reports": results, "bundle": display_path(bundle_path) if bundle_path else None,
               "batch_folder": display_path(output)}
    failed = [label for label, result in results.items() if "error" in result]
    if failed:
        receipt["failed_labels"] = failed
        receipt["retry_arguments"] = {"resume_from": receipt["batch_folder"]}
        if archive_index:
            receipt["retry_arguments"]["archive_index"] = archive_index
        receipt["next"] = "Add corrected notes for the failed labels and a fresh batch_folder. The existing ZIP contains any completed reports."
    else:
        receipt["next"] = "Publish the batch ZIP once and attach its ready version_id and manifest path."
    return receipt


if __name__ == "__main__":
    def cli_function(function):
        from functools import wraps
        @wraps(function)
        def checked(**arguments):
            try:
                return function(**arguments)
            except (ValueError, OSError) as error:
                return {'error': {'code': 'review_input', 'message': str(error),
                    'issues': getattr(error, 'issues', [{'path': '/', 'message': str(error)}]),
                    'next': 'Correct only the identified notes/reference. Do not recreate the index or rerun archived code.'}}
        return checked
    tools = {name: cli_function(function) for name, function in {
        "inspect_archive": inspect_archive, "prepare_review": prepare_review,
        "update_review_notes": update_review_notes, "read_review_step": read_review_step,
        "build_review": build_review, "inspect_batch": inspect_batch, "build_batch": build_batch}.items()}
    parser = build_cli_parser(prog="log_review.py", description_lines=["Review native OAW exports; render only saved structures."], tool_functions=tools)
    raise SystemExit(run_cli(argv=None, parser=parser, tool_functions=tools))

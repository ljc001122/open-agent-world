"""Deterministic report facts and small reviewer annotations over native IDs."""
from copy import deepcopy
import json
from pathlib import PurePosixPath

from oaw_run_evidence import command_ids, execution_results


class ReviewValidationError(ValueError):
    def __init__(self, message, path='/', **details):
        self.issues = [{'path': path, 'message': message, **details}]
        super().__init__(f'{path}: {message}' + ('; ' + json.dumps(details, ensure_ascii=False) if details else ''))


def aliases(attempts):
    result = {}
    for n, attempt in enumerate(attempts, 1):
        for kind, rows, letter in [('tool', attempt['tools'], 'T'), ('model', attempt['models'], 'M'), ('command', attempt['commands'], 'C')]:
            for i, row in enumerate(rows, 1):
                result[f'A{n}:{letter}{i:03d}'] = {'run_id': attempt['run']['run_id'], 'kind': kind, 'id': row['id']}
    return result


def snapshot_workspace(attempt, commands, tool=None):
    """Resolve one source workspace from native command receipts or saved bindings."""
    bindings = attempt['run'].get('lifecycle', {}).get('sandbox_workspaces', {})
    args = (tool.get('effective_arguments') or tool.get('arguments') or {}) if tool else {}
    target = args.get('sandbox') if isinstance(args, dict) else None
    workspaces = set()
    for command in commands:
        sandbox = command.get('sandbox_id')
        if isinstance(sandbox, str) and sandbox:
            directory = command.get('working_directory')
            if directory is None:
                directory = bindings.get(sandbox, {}).get('directory')
            if not isinstance(directory, str):
                return None
            workspaces.add((sandbox, directory))
    if workspaces:
        if len(workspaces) != 1 or any(not command.get('sandbox_id') for command in commands):
            return None
        return next(iter(workspaces))
    if not bindings:
        return None, ''  # Older flat archives may carry files directly.
    if isinstance(target, str) and target in bindings:
        sandbox = target
    elif len(bindings) == 1:
        sandbox = next(iter(bindings))
    else:
        return None
    directory = bindings[sandbox].get('directory', '')
    return (sandbox, directory) if isinstance(directory, str) else None


def snapshot_path(root, workspace, path):
    """Only the selected workspace can supply a snapshot of this path."""
    if (workspace is None or not isinstance(path, str) or not path or PurePosixPath(path).is_absolute()
            or '..' in PurePosixPath(path).parts or '\\' in path):
        return None
    sandbox, directory = workspace
    if (sandbox and (PurePosixPath(sandbox).parts != (sandbox,) or sandbox == '..' or '\\' in sandbox)
            or PurePosixPath(directory).is_absolute() or '..' in PurePosixPath(directory).parts or '\\' in directory):
        return None
    base = root / 'sandbox files' / sandbox / 'workspace' / directory if sandbox else root
    file = base / path
    if file.is_file() and base.is_relative_to(root) and file.resolve().is_relative_to(base):
        return file.relative_to(root).as_posix()
    return None


STRUCTURE_SUFFIXES = {'.extxyz', '.xyz', '.cif', '.vasp', '.poscar', '.pdb', '.traj', '.json'}
DATA_SUFFIXES = {'.npz', '.npy', '.csv', '.tsv'}


def is_structure_file(path):
    if path.suffix.lower() not in STRUCTURE_SUFFIXES:
        return path.name.upper() in {'POSCAR', 'CONTCAR'}
    if path.suffix.lower() != '.json' or not path.is_file():
        return True
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return False
    return isinstance(value, dict) and isinstance(value.get('atoms'), list)


def add_file_reference(root, node, item):
    path = item.get('path')
    candidate = root / path if path else PurePosixPath(item['workspace_path'])
    if (is_structure_file(candidate) if path else
            candidate.suffix.lower() in STRUCTURE_SUFFIXES or candidate.name.upper() in {'POSCAR', 'CONTCAR'}):
        node['structures'].append(item)
    else:
        node['attachments'].append({**item, 'file_kind': 'data_attachment'})


def source_session(root):
    path = root / 'task.json'
    if path.is_file() and path.resolve().is_relative_to(root):
        value = json.loads(path.read_text(encoding='utf-8')).get('source_session')
        if isinstance(value, dict):
            return value
    return {}


def declared_files(tool):
    args = tool.get('effective_arguments') or tool.get('arguments') or {}
    response = tool.get('response') or {}
    response = response.get('result', response) if isinstance(response, dict) else {}
    files = []
    measurement = response.get('measurements') or {}
    if isinstance(measurement, dict):
        files.extend((a.get('path'), 'output') for a in measurement.get('artifacts', []) if isinstance(a, dict))
    for item in args.get('input_artifacts', []) if isinstance(args.get('input_artifacts'), list) else []:
        if isinstance(item, dict):
            files.append((item.get('path'), 'input'))
    if isinstance(args.get('structure_path'), str):
        files.append((args['structure_path'], 'unchanged' if tool['name'] in {'validate_modelling_artifact', 'run_delivery_step', 'inspect_atom_structure'} else 'input'))
    if tool['name'] == 'run_delivery_step':
        for key in ('document_file', 'file'):
            if isinstance(response.get(key), str):
                files.append((response[key], 'unchanged'))
    return list(dict.fromkeys((path, relation) for path, relation in files if isinstance(path, str) and path))


def retained_files(root, attempt, commands):
    items = []
    for saved in attempt.get("outputs", []):
        if saved["command_id"] not in commands:
            continue
        item = {"version_id": saved.get("version_id"), "workspace_path": saved["workspace_path"],
                "command_id": saved["command_id"], "provenance": "missing", "relation": "output",
                "note": "Native structure write; the retained version could not be collected."}
        if saved.get("provenance") == "historical":
            source = attempt["directory"] / saved["path"]
            if source.is_file() and source.resolve().is_relative_to(attempt["directory"]):
                item.update(path=source.relative_to(root).as_posix(), provenance="historical",
                    note="Exact file saved by this Sandbox command.")
        items.append(item)
    return items


def native_plan(root, attempts, operation_rows):
    """A graph of executions/structure actions; every other call stays in the ledger."""
    by_tool = {(a['run']['run_id'], t['id']): (a, t) for a in attempts for t in a['tools']}
    by_command = {(a['run']['run_id'], c['id']): c for a in attempts for c in a['commands']}
    selected, seen_commands = [], set()
    special = {'validate_modelling_artifact', 'run_delivery_step', 'replace_atom_structure',
        'import_atom_structure_file', 'build_supercell'}
    for row in operation_rows:
        attempt, tool = by_tool[row['run_id'], row['tool_id']]
        executions = list(execution_results(tool.get('response')))
        fresh = [value['command_id'] for _, value in executions if (row['run_id'], value['command_id']) not in seen_commands]
        if tool['name'] not in special and not fresh:
            continue
        # Rejected declarations remain visible in the complete ledger, without
        # claiming a geometry change or a dispatched process.
        response = tool.get('response') or {}
        response = response if isinstance(response, dict) else {}
        if response.get('error') and not fresh:
            continue
        seen_commands.update((row['run_id'], value) for value in fresh)
        commands = [by_command.get((row['run_id'], result['command_id']), result) for _, result in executions]
        selected.append((row, attempt, tool, fresh, snapshot_workspace(attempt, commands, tool)))

    def file_identity(attempt, workspace, path):
        if workspace is None:
            return 'unknown', attempt['run']['run_id'], path
        sandbox, directory = workspace
        return 'workspace', sandbox, (PurePosixPath(directory) / path).as_posix()

    last_writer = {}
    declarations = {}
    seen = set()
    for index, (_, attempt, tool, fresh, workspace) in enumerate(selected):
        retained = retained_files(root, attempt, fresh)
        actual_writes = {item["workspace_path"] for item in retained}
        actual_writes.update(item.get("path") for item in (tool.get("response") or {}).get("execution", {}).get("saved_outputs", []))
        files = []
        for path, relation in declared_files(tool):
            identity = file_identity(attempt, workspace, path)
            # A repeated artifact declaration is a reference unless a native
            # write receipt confirms another version. First legacy declarations
            # remain outputs with explicitly unversioned snapshot provenance.
            if relation == "output" and identity in seen and path not in actual_writes:
                relation = "unchanged"
            files.append((path, relation))
            if relation == "output":
                seen.add(identity)
        declarations[index] = files
        for path, relation in files + [(item["workspace_path"], "output") for item in retained]:
            if relation == 'output':
                last_writer[file_identity(attempt, workspace, path)] = index
    nodes = []
    for index, (row, attempt, tool, fresh, workspace) in enumerate(selected):
        node = {'id': row['short_id'].replace(':', '-'), 'title': row['action'],
            'run_id': row['run_id'], 'tool_id': row['tool_id'], 'parents': [],
            'outcome': '; '.join(row['observed']), 'structures': [], 'attachments': [],
            'started_at': row.get('started_at'),
            'step': row['short_id'], 'kind': 'validation' if tool['name'] == 'validate_modelling_artifact'
                else 'delivery' if tool['name'] == 'run_delivery_step' else 'execution'}
        response = tool.get('response') or {}
        response = response if isinstance(response, dict) else {}
        saved_step = response.get('step') or {}
        if isinstance(saved_step, dict):
            node.update({key: saved_step[key] for key in ('source_version', 'script_path', 'execution_scope') if key in saved_step})
            if saved_step.get('source_version') is not None:
                node['title'] += ' · v' + str(saved_step['source_version'])
        if len(fresh) == 1 and fresh[0] in command_ids(tool.get('response')):
            node['command_id'] = fresh[0]
        historical = retained_files(root, attempt, fresh)
        if tool['name'] == 'run_delivery_step':
            for item in historical:
                item['relation'] = 'unchanged'  # Conversion preserves the supplied geometry.
        for item in historical:
            add_file_reference(root, node, item)
        for path, relation in declarations[index]:
            if any(item["workspace_path"] == path for item in historical):
                continue
            snapshot = snapshot_path(root, workspace, path)
            newer = last_writer.get(file_identity(attempt, workspace, path), index) > index
            if snapshot and not newer:
                item = {'path': snapshot, 'provenance': 'collection_snapshot', 'relation': relation, 'workspace_path': path,
                    'note': 'Exact path referenced by this native operation. Collected later; the original bytes at this step are not independently preserved.'}
            else:
                item = {'provenance': 'missing', 'relation': relation, 'workspace_path': path,
                    'note': f'{path}: ' + ('a later operation references this path; its exact earlier bytes are unconfirmed, so do not substitute the current snapshot.' if newer
                        else 'no unique saved file at this native task path.')}
            add_file_reference(root, node, item)
        if not node['structures'] and not node['attachments']:
            node['structures'].append({'provenance': 'missing',
                'note': 'No step-specific structure file was retained or declared. This node is an execution record, not proof of a geometry edit.'})
        nodes.append(node)
    # Keep actual commands that lack an accepted tool association; never merge
    # distinct executions merely because their resulting files are identical.
    for n, attempt in enumerate(attempts, 1):
        for i, command in enumerate(attempt['commands'], 1):
            if (attempt['run']['run_id'], command['id']) in seen_commands:
                continue
            references = retained_files(root, attempt, [command['id']])
            workspace = snapshot_workspace(attempt, [command])
            argv = command.get('argv', [])
            if isinstance(argv, list):
                # These are the existing Skill CLI's literal file selectors,
                # not filenames guessed from arbitrary program source/stdout.
                options = {argv[j]: argv[j+1] for j in range(len(argv)-1)
                    if argv[j] in {'--folder', '--file-name', '--output-name', '--structure-path'}}
                for flag in ('--file-name', '--structure-path', '--output-name'):
                    if flag not in options:
                        continue
                    path = str(PurePosixPath(options.get('--folder', '.')) / options[flag]) if flag == '--file-name' else options[flag]
                    if any(item.get("workspace_path") == path for item in references):
                        continue
                    snapshot = snapshot_path(root, workspace, path)
                    relation = 'unchanged' if flag != '--output-name' else 'output'
                    if snapshot:
                        references.append({'path': snapshot, 'provenance': 'collection_snapshot', 'relation': relation,
                            'workspace_path': path, 'note': 'Referenced by literal native command argv; current collected bytes, not an independently preserved execution-time version.'})
                    else:
                        references.append({'provenance': 'missing', 'relation': relation,
                            'workspace_path': path, 'note': f'{path}: no saved file in the recorded Sandbox workspace.'})
            node = {'id': f'A{n}-C{i:03d}', 'step': f'A{n}:C{i:03d}', 'title': '原生命令记录',
                'run_id': attempt['run']['run_id'], 'command_id': command['id'], 'parents': [],
                'structures': [], 'attachments': [], 'kind': 'execution',
                'started_at': command.get('started_at'),
                'outcome': 'No recorded tool association; exit=' + str(command.get('exit_code', 'unknown'))}
            for item in references:
                add_file_reference(root, node, item)
            nodes.append(node)
    # Explicit HOST input receipts identify a producer command. Keep that
    # process relation separate from exact-byte version identity: neither a
    # matching filename nor chronology proves which file bytes were consumed.
    command_nodes = {}
    for node in nodes:
        tool = by_tool.get((node['run_id'], node.get('tool_id')))
        ids = {result['command_id'] for _, result in execution_results(tool[1].get('response'))} if tool else set()
        if node.get('command_id'):
            ids.add(node['command_id'])
        for identity in ids:
            command_nodes.setdefault(identity, []).append(node)
    for node in nodes:
        source_tool = by_tool.get((node['run_id'], node.get('tool_id')))
        if not source_tool:
            continue
        response = source_tool[1].get('response') or {}
        step = response.get('step', {}) if isinstance(response, dict) else {}
        if not isinstance(step, dict):
            continue
        for receipt in step.get('input_artifacts', []):
            if not isinstance(receipt, dict) or not receipt.get('command_id') or not receipt.get('path'):
                continue
            producers = [parent for parent in command_nodes.get(receipt['command_id'], []) if parent is not node
                         and any(item.get('workspace_path') == receipt['path'] for item in
                                 parent['structures'] + parent['attachments'])]
            if len(producers) != 1:
                continue
            parent = producers[0]
            if parent['id'] not in node['parents']:
                node['parents'].append(parent['id'])
            node.setdefault('input_receipts', []).append({
                'path': receipt['path'], 'sandbox': receipt.get('sandbox'),
                'producer_command_id': receipt['command_id'], 'producer_node': parent['id'],
                'basis': 'HOST input artifact receipt; exact consumed version is not recorded'})
    # Preserve start order where available. The sequence arrow itself makes
    # no claim of data dependence; only input_receipts supply parent links.
    nodes.sort(key=lambda node: node.get('started_at') or '')
    goals = []
    for attempt in attempts:
        prompt = attempt['directory'] / 'prompt.txt'
        if prompt.is_file():
            text = prompt.read_text(encoding='utf-8')
            goals.append(text[:1200] + ('…（原文另存）' if len(text) > 1200 else ''))
    session = source_session(root)
    title = session.get('title')
    return {'title': f'{title} · 结构修改与交付报告' if title else '结构修改与交付报告',
        'source_session': session, 'summary': '原始任务（原文节选）：\n' + '\n\n'.join(goals) if goals else '原始任务文本未保留；以原生执行证据为准。', 'nodes': nodes,
        'operations': [], 'sequence_edges': True}


NOTE_FIELDS = {'purpose', 'finding', 'follow_up', 'basis', 'evidence', 'node'}
NODE_FIELDS = {'title', 'outcome', 'parents', 'structures', 'attachments'}


def compile_notes(root, attempts, operation_rows, notes):
    if notes.get('format') != 'oaw.review-notes.v1':
        raise ReviewValidationError('Expected oaw.review-notes.v1', '/format')
    native = native_plan(root, attempts, operation_rows)
    identities = aliases(attempts)
    nodes = {node['step']: node for node in native['nodes']}
    updates = notes.get('steps', {})
    if not isinstance(updates, dict):
        raise ReviewValidationError('steps must be an object keyed by stable short ID', '/steps')
    for step, note in updates.items():
        pointer = '/steps/' + str(step)
        if step not in identities or identities[step]['kind'] not in {'tool', 'command'} or not isinstance(note, dict):
            raise ReviewValidationError('Unknown operation step', pointer, available_steps=[r['short_id'] for r in operation_rows])
        if set(note) - NOTE_FIELDS:
            raise ReviewValidationError('Only reviewer explanations and node annotations are editable', pointer,
                unexpected=sorted(set(note) - NOTE_FIELDS))
        evidence = note.get('evidence', [step])
        if not isinstance(evidence, list) or any(not isinstance(ref, str) or ref not in identities for ref in evidence):
            raise ReviewValidationError('Use evidence short IDs from the index', pointer + '/evidence', available_evidence=list(identities))
        explanation = {**{k: note[k] for k in ('purpose', 'finding', 'follow_up', 'basis') if k in note},
            'evidence': [identities[ref] for ref in evidence]}
        if any(not isinstance(explanation.get(key, ''), str) for key in ('purpose', 'finding', 'follow_up')):
            raise ReviewValidationError('Explanation fields must be text', pointer)
        if explanation.get('basis', 'unknown') not in {'stated', 'inferred', 'unknown'}:
            raise ReviewValidationError('basis must be stated, inferred or unknown', pointer + '/basis')
        if explanation.get('basis') == 'stated' and not explanation['evidence']:
            raise ReviewValidationError('A stated explanation needs its native evidence reference', pointer + '/evidence')
        if identities[step]['kind'] == 'tool':
            native['operations'].append({**explanation, 'run_id': identities[step]['run_id'], 'tool_id': identities[step]['id']})
        elif step in nodes and not nodes[step].get('tool_id'):
            nodes[step]['annotation'] = explanation
        else:
            raise ReviewValidationError('This command is already represented by its tool step; annotate that step', pointer)
        if 'node' in note:
            change = note['node']
            if step not in nodes or not isinstance(change, dict) or set(change) - NODE_FIELDS:
                raise ReviewValidationError('Only existing modification nodes can be annotated', pointer + '/node', modification_steps=list(nodes))
            change = deepcopy(change)
            if 'parents' in change:
                if not isinstance(change['parents'], list) or any(parent not in nodes for parent in change['parents']):
                    raise ReviewValidationError('parents must reference modification step short IDs', pointer + '/node/parents')
                change['parents'] = [nodes[parent]['id'] for parent in change['parents']]
            if "structures" in change and isinstance(change["structures"], list):
                retained = [item for item in nodes[step]["structures"] if "version_id" in item]
                paths = {item.get("path") for item in retained if item.get("path")}
                change["structures"] = retained + [item for item in change["structures"]
                    if not isinstance(item, dict) or item.get("path") not in paths]
            nodes[step].update(change)
    for key in ('title', 'summary'):
        if not isinstance(notes.get(key, ''), str):
            raise ReviewValidationError('Expected text', '/' + key)
        if notes.get(key):
            native[key] = notes[key]
    return native

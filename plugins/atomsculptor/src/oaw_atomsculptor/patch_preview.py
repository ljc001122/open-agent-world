"""Conservative Python patch previews; the native write still requires exact text."""
from __future__ import annotations

import ast
import io
import tokenize

from open_agent_world.plugin_api.sandbox import apply_text_edits, SandboxValidationError


def _matches(source, old):
    lines = source.splitlines(keepends=True)
    needle = old.splitlines()
    if not needle or len(needle) > len(lines):
        return lines, []
    starts = [i for i in range(len(lines)-len(needle)+1)
              if [s.rstrip('\r\n').lstrip(' ') for s in lines[i:i+len(needle)]]
              == [s.lstrip(' ') for s in needle]]
    return lines, starts


def preview_python_patch(source, edits):
    """Return exact edits, normalization notes, or a bounded mismatch diagnostic."""
    current, prepared, notes = source, [], []
    for index, edit in enumerate(edits, 1):
        try:
            candidate = apply_text_edits(current.encode(), [edit]).decode()
            prepared.append(dict(edit)); current = candidate
            continue
        except (ValueError, SandboxValidationError) as exc:
            message = str(exc)
        old, new = edit['old'], edit['new']
        lines, starts = _matches(current, old)
        hint = {'edit_index': index, 'native_message': message, 'matching_lines': [i+1 for i in starts[:5]]}
        if current.count(old) == 0 and len(starts) == 1:
            start = starts[0]; needle = old.splitlines(); actual = lines[start:start+len(needle)]
            raw_old = ''.join(actual)
            if not old.endswith(('\n', '\r')):
                raw_old = raw_old.rstrip('\r\n')
            hint['actual_old'] = raw_old[:4000]
            hint['actual_old_truncated'] = len(raw_old) > 4000
            deltas = {len(a.rstrip('\r\n'))-len(a.rstrip('\r\n').lstrip(' '))
                      -len(b)+len(b.lstrip(' ')) for a,b in zip(actual, needle) if b.strip()}
            # Never reinterpret tabs, a nonuniform suite indentation, or the
            # contents of a multiline string as mere formatting.
            safe = len(deltas) == 1 and all('\t' not in l[:len(l)-len(l.lstrip())] for l in actual+needle+new.splitlines())
            try:
                tokens = tokenize.generate_tokens(io.StringIO(current).readline)
                safe &= not any(t.type == tokenize.STRING and t.start[0] < t.end[0]
                                and t.start[0] <= start+len(needle) and t.end[0] >= start+1 for t in tokens)
            except (tokenize.TokenError, IndentationError, SyntaxError):
                safe = False
            if safe:
                try:
                    safe = not any(t.type == tokenize.STRING and '\n' in t.string
                        for t in tokenize.generate_tokens(io.StringIO('(\n'+new+'\n)').readline))
                except (tokenize.TokenError, IndentationError, SyntaxError):
                    safe = False
            if safe:
                delta = next(iter(deltas))
                replacement = []
                for line in new.splitlines(keepends=True):
                    if not line.strip():
                        replacement.append(line); continue
                    margin = len(line)-len(line.lstrip(' '))
                    if margin+delta < 0:
                        safe = False; break
                    replacement.append(' '*(margin+delta)+line.lstrip(' '))
                fixed = {'old':raw_old, 'new':''.join(replacement)}
                if safe:
                    try:
                        candidate = apply_text_edits(current.encode(), [fixed]).decode()
                        ast.parse(candidate)
                    except (SyntaxError, ValueError, SandboxValidationError):
                        safe = False
                if safe:
                    prepared.append(fixed); current=candidate
                    notes.append({'edit_index':index, 'kind':'uniform_indent', 'line':start+1, 'indent_delta':delta})
                    continue
            hint['next_action'] = 'Use the exact current text shown in actual_old, retaining its surrounding block and required arguments. Nonuniform indentation is not normalized automatically.'
        else:
            # A mid-line argument fragment is not a complete-line indentation
            # match. Show the real containing line rather than dropping tokens.
            first = old.splitlines()[0].strip() if old.splitlines() else ''
            locations = [i for i,l in enumerate(lines) if first and first in l]
            if len(locations) == 1:
                i=locations[0]
                hint.update(source_line=i+1, source_excerpt=''.join(lines[max(0,i-1):i+min(len(old.splitlines())+1,8)])[:4000])
            hint['next_action'] = 'Read the current local excerpt and correct only this old/new edit. Keep earlier edits in the same atomic batch; do not rewrite the whole script merely to repair a locator.'
        return None, notes, hint
    return prepared, notes, None

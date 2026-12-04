"""Bounded dependency context and response validation for task-level R2 repair."""
from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .llm import build_repair_prompt, extract_blocks
from .validator import normalize_path


@dataclass
class RepairContext:
    text: str
    files: list[str]
    omitted: list[dict]
    allowed: list[str]


def dependency_context(index, file: str, accepted, errors, budget_tokens: int) -> RepairContext:
    """Read whole direct dependencies only; never expose files outside the worktree.

    As in C1, four characters approximate one token. This is a repair-specific
    budget independent of the initial-migration Context strategy.
    """
    root = Path(index.root).resolve()
    current = str(Path(file).with_suffix('.ts'))
    references = '\n'.join(e.short() for e in errors).casefold()
    dependencies = sorted(set(index.get(file).imports), key=lambda p: (
        not (p.casefold() in references or Path(p).stem.casefold() in references), p))
    parts, files, omitted = [], [], []
    allowed = [current]
    remaining = max(0, budget_tokens) * 4
    for dependency in dependencies:
        migrated = str(Path(dependency).with_suffix('.ts'))
        name = migrated if (root / migrated).is_file() else dependency
        path = root / name
        if not path.resolve().is_relative_to(root) or not path.is_file():
            omitted.append({'file': name, 'reason': 'missing or outside working copy'})
            continue
        editable = name == migrated and name in accepted
        role = 'accepted; editable' if editable else 'read-only; not an accepted migration'
        part = f'--- {name} ({role}) ---\n{path.read_text(encoding="utf-8")}\n\n'
        if len(part) > remaining:
            omitted.append({'file': name, 'reason': 'whole file exceeds remaining context budget'})
            continue
        remaining -= len(part)
        parts.append(part)
        files.append(name)
        if editable:
            allowed.append(name)
    return RepairContext(''.join(parts), files, omitted, allowed)


def root_cause_prompt(file, current, errors, context: RepairContext, constraints, memory,
                      history=()) -> str:
    return (
        '## R2 root-cause repair\n'
        'Group related validation errors and identify a shared type/export cause before patching. '
        'Inspect the current file and supplied direct dependencies. Do not assume the file '
        'named by a diagnostic is responsible. Repair exactly ONE allowed file, preferring '
        'the shared cause when supported by the code. Preserve behavior, public exports, '
        'and externally referenced types. Never modify tests, configuration, read-only files, '
        'or invent replacement implementations. No extra diagnosis call is available. '
        'Intermediate replacements remain provisional, even when errors change or increase. '
        'Use fresh validation feedback to finish the repair, not the original errors. '
        'The task is committed only when its validation errors are resolved and no new '
        'repository diagnostics remain relative to the pre-task checkpoint.\n\n'
        'Allowed replacement files: ' + json.dumps(context.allowed) + '\n'
        'Omitted dependencies: ' + json.dumps(context.omitted) + '\n'
        'Current task constraints: ' + json.dumps(constraints) + '\n'
        'Prior migration decisions:\n' + memory + '\n\n'
        '## Previous repair attempts and validation feedback\n' + json.dumps(history) + '\n\n'
        '## Direct dependency source\n' + context.text + '\n'
        + build_repair_prompt(file, current, errors) + '\n\n'
        'For this R2 response, the TypeScript block is the COMPLETE replacement of your '
        'selected allowed file (which may be a dependency). In the JSON block include '
        'the full decisions for THAT file and this additional repair metadata:\n'
        '{"repair": {"file": "selected/path.ts", "rationale": "shared cause and evidence"}, '
        '"decisions": [{"symbol": "name", "type": "chosen type", "rationale": "reason"}]}'
    )


def repair_choice(raw: str, allowed) -> tuple[str, str, list[dict]]:
    """Fail closed: a model-supplied path must match an explicit supplied target."""
    _, block = extract_blocks(raw)
    payload = json.loads(block)
    repair = payload.get('repair') if isinstance(payload, dict) else None
    if not isinstance(repair, dict) or repair.get('file') not in allowed:
        raise ValueError('R2 response must select an allowed replacement file')
    rationale = repair.get('rationale')
    if not isinstance(rationale, str) or not rationale.strip():
        raise ValueError('R2 response must explain the root cause')
    decisions = payload.get('decisions')
    if not isinstance(decisions, list) or any(
        not isinstance(d, dict) or not isinstance(d.get('symbol'), str)
        or not isinstance(d.get('type'), str) for d in decisions
    ):
        raise ValueError('R2 response must contain the selected file decisions')
    return repair['file'], rationale, decisions


def diagnostic_counts(errors, root) -> Counter:
    # Positions can shift when annotations are added. Preserve multiplicity.
    return Counter((normalize_path(e.file, root), e.code, e.message) for e in errors)

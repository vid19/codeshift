"""Measurements collected during migration experiments."""
import hashlib
import json
import re
import subprocess
from collections import Counter
from pathlib import Path


def command_output(command, cwd):
    try:
        result = subprocess.run(command, cwd=cwd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def environment(source, args, config):
    source = Path(source).resolve()
    runner = Path(__file__).resolve().parents[1]
    versions = {}
    for package in ("typescript", "tsx", "@types/node", "mocha", "jest-cli"):
        manifest = source / "node_modules" / package / "package.json"
        versions[package] = json.loads(manifest.read_text())["version"] if manifest.is_file() else None
    lock = source / "package-lock.json"
    return {
        "target_commit": command_output(["git", "rev-parse", "HEAD"], source),
        "target_changes": command_output(["git", "status", "--short"], source),
        "runner_commit": command_output(["git", "rev-parse", "HEAD"], runner),
        "runner_changes": command_output(["git", "status", "--short"], runner),
        "package_lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest() if lock.exists() else None,
        "node": command_output(["node", "--version"], source),
        "npm": command_output(["npm", "--version"], source),
        "installed_packages": versions, "flags": vars(args), "target_config": config,
    }


def test_comparison(before, after):
    if not after or not before.identified or not after.identified:
        return {"available": False, "lost_test_report": bool(before.identified)}
    # Mocha permits duplicate full titles. Preserve multiplicity in comparisons.
    lost = Counter(before.passed) - Counter(after.passed)
    regressions = lost & Counter(after.failed)
    return {
        "available": True, "before_passed": before.passed, "before_failed": before.failed,
        "after_passed": after.passed, "after_failed": after.failed, "after_pending": after.pending,
        "regressions": sorted(regressions.elements()),
        "previously_passing_now_pending_or_missing": sorted((lost - regressions).elements()),
    }


def completion(work_dir, outcomes, compiler_files):
    if compiler_files is None:
        return {"available": False}
    verified = []
    unverified = []
    for outcome in outcomes:
        if outcome.status != "accepted":
            continue
        name = Path(outcome.rel_path).with_suffix(".ts")
        if str(name) in compiler_files and (Path(work_dir) / name).is_file():
            verified.append(str(name))
        else:
            unverified.append(str(name))
    return {"available": True, "verified": verified, "unverified": unverified}


def type_quality(work_dir, outcomes):
    from tree_sitter import Language, Parser
    import tree_sitter_typescript

    parser = Parser(Language(tree_sitter_typescript.language_typescript()))
    keys = ("explicit_any", "ts_ignore", "ts_nocheck", "ts_expect_error",
            "assertions", "double_assertions", "non_null_assertions")
    totals = dict.fromkeys(keys, 0)
    per_file = {}
    for outcome in outcomes:
        if outcome.status != "accepted":
            continue
        name = Path(outcome.rel_path).with_suffix(".ts")
        path = Path(work_dir) / name
        if not path.exists():
            continue
        counts = dict.fromkeys(keys, 0)
        root = parser.parse(path.read_bytes()).root_node
        todo = [root]
        while todo:
            node = todo.pop()
            if node.type == "predefined_type" and node.text == b"any":
                counts["explicit_any"] += 1
            elif node.type == "comment":
                for directive in re.findall(rb"(?m)^\s*(?://+|/\*+|\*)\s*@ts-(ignore|nocheck|expect-error)\b", node.text):
                    counts["ts_" + directive.decode().replace("-", "_")] += 1
            elif node.type in ("type_assertion", "as_expression"):
                if node.children[-1].text != b"const":
                    counts["assertions"] += 1
                if any(child.type in ("type_assertion", "as_expression") for child in node.named_children):
                    counts["double_assertions"] += 1
            elif node.type == "non_null_expression":
                counts["non_null_assertions"] += 1
            todo.extend(node.named_children)
        for key in keys:
            totals[key] += counts[key]
        per_file[str(name)] = dict(counts, parse_errors=root.has_error)
    return {"counts": totals, "files": per_file}

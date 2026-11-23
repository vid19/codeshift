"""Repository Analyzer.

Scans a JavaScript repo and produces:
  * the set of migratable source files
  * the import graph between them (relative imports only)
  * a migration order (dependencies before dependents)

This is the deterministic, non-LLM front end of the pipeline. Phase 2 will
replace the regex scanning with the TypeScript compiler API, but the output
shape (files, graph, order) should stay the same so nothing downstream breaks.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

# require('./x'), require("../x"), import ... from './x', import('./x')
_REL_IMPORT = re.compile(
    r"""(?:require(?:\.resolve)?\s*\(\s*|from\s+|import\s*(?:\(\s*)?)['"](\.[^'"]+)['"]"""
)

# Rough symbol extraction. Good enough for Phase 1 logging and for the
# M2 structured-memory keys in Phase 2.
_EXPORTS = re.compile(
    r"""^\s*(?:module\.exports\s*=\s*(\w+)"""
    r"""|exports\.(\w+)\s*="""
    r"""|export\s+(?:default\s+)?(?:async\s+)?(?:function|class|const|let|var)\s+(\w+))""",
    re.M,
)
_DECLS = re.compile(
    r"""^\s*(?:(?:async\s+)?function\s+(\w+)|class\s+(\w+)|const\s+(\w+)\s*=\s*(?:async\s*)?\()""",
    re.M,
)

SOURCE_EXTS = (".js", ".mjs", ".cjs")


@dataclass
class SourceFile:
    """One migratable file."""
    rel_path: str                       # e.g. "lib/parse.js", relative to repo root
    imports: list[str] = field(default_factory=list)   # rel_paths of local deps
    importers: list[str] = field(default_factory=list)  # rel_paths that import this
    exports: list[str] = field(default_factory=list)
    declarations: list[str] = field(default_factory=list)
    loc: int = 0
    required_types: list[str] = field(default_factory=list)


class RepoIndex:
    """The repository index handed to the Orchestrator."""

    def __init__(self, root: str, files: dict[str, SourceFile], order: list[str]):
        self.root = root
        self.files = files
        self.order = order

    def __len__(self) -> int:
        return len(self.files)

    def get(self, rel_path: str) -> SourceFile:
        return self.files[rel_path]

    def abs_path(self, rel_path: str) -> str:
        return os.path.join(self.root, rel_path)


def _resolve(importer_rel: str, spec: str, known: set[str], root: str) -> str | None:
    """Resolve a relative import specifier to a known source file.

    Handles the usual Node resolution: exact match, implicit extension,
    and directory/index.
    """
    base = os.path.normpath(os.path.join(os.path.dirname(importer_rel), spec))
    # A package entry can point at a build directory linked to the current source.
    base = os.path.relpath(os.path.realpath(os.path.join(root, base)), os.path.realpath(root))
    candidates = [base]
    candidates += [base + ext for ext in SOURCE_EXTS]
    candidates += [os.path.join(base, "index" + ext) for ext in SOURCE_EXTS]
    for c in candidates:
        c = c.replace(os.sep, "/")
        if c in known:
            return c
    return None


def _collect(root: str, source_dirs: list[str], extra_files: list[str],
             exclude: list[str]) -> list[str]:
    found: list[str] = []
    for d in source_dirs:
        for dirpath, dirnames, filenames in os.walk(os.path.join(root, d)):
            dirnames[:] = [x for x in dirnames if x not in ("node_modules", ".git")]
            for fn in filenames:
                if fn.endswith(SOURCE_EXTS):
                    rel = os.path.relpath(os.path.join(dirpath, fn), root)
                    found.append(rel.replace(os.sep, "/"))
    for f in extra_files:
        if os.path.exists(os.path.join(root, f)):
            found.append(f)
    return [f for f in sorted(set(found))
            if not any(re.search(p, f) for p in exclude)]


def _topological_order(files: dict[str, SourceFile]) -> list[str]:
    """Dependencies first. Cycles are broken deterministically.

    A file that imports nothing local is migrated first, so that by the time
    we reach a consumer, what it imports is already TypeScript. Cycles (a real
    edge case in Section 4.2) are broken by taking the lowest-indegree node,
    which keeps the order stable across runs.
    """
    pending = {f: set(sf.imports) for f, sf in files.items()}
    order: list[str] = []
    while pending:
        ready = sorted(f for f, deps in pending.items() if not (deps - set(order)))
        if not ready:
            # cycle: pick the file with fewest unresolved deps, then by name
            ready = [min(pending, key=lambda f: (len(pending[f] - set(order)), f))]
        for f in ready:
            order.append(f)
            pending.pop(f)
    return order


def analyze(root: str, source_dirs: list[str], extra_files: list[str] | None = None,
            exclude: list[str] | None = None) -> RepoIndex:
    """Build the repository index."""
    extra_files = extra_files or []
    exclude = exclude or []

    rel_paths = _collect(root, source_dirs, extra_files, exclude)
    known = set(rel_paths)
    files: dict[str, SourceFile] = {}

    type_consumers = {}
    for rel in rel_paths:
        with open(os.path.join(root, rel), encoding="utf-8", errors="ignore") as fh:
            text = fh.read()
        sf = SourceFile(rel_path=rel, loc=text.count("\n") + 1)
        for spec in _REL_IMPORT.findall(text):
            target = _resolve(rel, spec, known, root)
            if target and target != rel:
                sf.imports.append(target)
        for comment in re.findall(r"/\*\*.*?\*/", text, re.S):
            for spec, symbol in re.findall(r"""import\(\s*['"](\.[^'"]+)['"]\s*\)\.([A-Za-z_$][\w$]*)""", comment):
                dep = _resolve(rel, spec, known, root)
                if dep:
                    type_consumers.setdefault(dep, set()).add(symbol)
        sf.imports = sorted(set(sf.imports))
        sf.exports = sorted({g for m in _EXPORTS.findall(text) for g in m if g})
        sf.declarations = sorted({g for m in _DECLS.findall(text) for g in m if g})
        files[rel] = sf

    for rel, sf in files.items():
        sf.required_types = sorted(type_consumers.get(rel, ()))
        for dep in sf.imports:
            files[dep].importers.append(rel)
    for sf in files.values():
        sf.importers = sorted(set(sf.importers))

    return RepoIndex(root, files, _topological_order(files))

"""Memory Manager and Context Manager: the two swappable slots.

These are the only components that change between experimental configurations.
Everything else in the pipeline is held fixed, which is what lets a difference
in results be attributed to the strategy rather than to the surrounding system.

Both expose a tiny interface so the Orchestrator never knows which strategy it
is running:

    Memory.recall(file, index) -> str      text injected into the prompt
    Memory.record(file, decisions)          store what the agent decided
    Memory.checkpoint() / restore(snap)     rolled back together with the code

    Context.select(file, index, budget) -> str

PHASE 1 uses M0 + C0 (both return nothing). M2 and C1 are included so the slot
design is demonstrably working; C2 is implemented; M1 and M3 are stubs for Phase 2.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass


# --------------------------------------------------------------------------
# Memory
# --------------------------------------------------------------------------

class Memory:
    """Base class. A memory strategy stores decisions and plays them back."""

    name = "M?"

    def recall(self, rel_path: str, index) -> str:
        return ""

    def record(self, rel_path: str, decisions: list[dict]) -> None:
        pass

    def checkpoint(self) -> bytes:
        return b"{}"

    def restore(self, snapshot: bytes) -> None:
        pass

    def stats(self) -> dict:
        return {}


class M0_NoMemory(Memory):
    """No persistent memory. The agent sees each file with no history."""
    name = "M0"


class M2_TypeRegistry(Memory):
    """Structured memory: a registry keyed by symbol.

    Stores, for every symbol the agent has typed, the type it chose and why.
    When migrating a file, replays the entries for symbols that file imports
    or exports, so later files agree with earlier decisions.

    PHASE 2 OWNER: this is the main M-variant. Tune what gets replayed here.
    """
    name = "M2"

    def __init__(self) -> None:
        self.registry: dict[str, dict] = {}   # symbol -> {type, file, rationale}

    def recall(self, rel_path: str, index) -> str:
        sf = index.get(rel_path)
        wanted: set[str] = set()
        for dep in sf.imports:
            wanted |= set(index.get(dep).exports) | set(index.get(dep).declarations)
        wanted |= set(sf.exports)

        hits = [(s, e) for s, e in sorted(self.registry.items()) if s in wanted]
        if not hits:
            return ""
        lines = ["Type decisions already made elsewhere in this repository.",
                 "Reuse these exactly; do not invent a second shape for the same symbol.", ""]
        for sym, entry in hits:
            lines.append(f"- `{sym}` (from {entry['file']}): {entry['type']}")
            if entry.get("rationale"):
                lines.append(f"    reason: {entry['rationale']}")
        return "\n".join(lines)

    def record(self, rel_path: str, decisions: list[dict]) -> None:
        for d in decisions:
            sym = d.get("symbol")
            if not sym:
                continue
            self.registry[sym] = {
                "type": d.get("type", ""),
                "rationale": d.get("rationale", ""),
                "file": rel_path,
            }

    def checkpoint(self) -> bytes:
        return json.dumps(self.registry).encode()

    def restore(self, snapshot: bytes) -> None:
        self.registry = json.loads(snapshot.decode() or "{}")

    def stats(self) -> dict:
        return {"symbols": len(self.registry)}


class M1_Summary(Memory):
    """PHASE 2 STUB. Rolling natural-language summary, truncated to a budget.

    Keep a running prose summary of what has been migrated and decided, and
    re-summarise when it exceeds `budget_tokens`. Contrast with M2: same
    information, unstructured.
    """
    name = "M1"

    def __init__(self, budget_tokens: int = 1200) -> None:
        self.budget_tokens = budget_tokens
        raise NotImplementedError("M1 is Phase 2 work")


class M3_Retrieval(Memory):
    """PHASE 2 STUB. M2 plus a store of (error_code, symbol) -> fix pairs,
    retrieved when the same error recurs."""
    name = "M3"

    def __init__(self) -> None:
        raise NotImplementedError("M3 is Phase 2 work")


# --------------------------------------------------------------------------
# Context
# --------------------------------------------------------------------------

class Context:
    """Base class. A context strategy chooses what other code the agent sees."""

    name = "C?"

    def select(self, rel_path: str, index, budget_tokens: int) -> str:
        return ""

    def last_selection(self) -> dict:
        """What was selected, for the context-utilisation trajectory metric."""
        return getattr(self, "_last", {"files": [], "chars": 0})


class C0_FileOnly(Context):
    """No cross-file context. The agent sees only the file it is migrating."""
    name = "C0"

    def select(self, rel_path: str, index, budget_tokens: int) -> str:
        self._last = {"files": [], "chars": 0}
        return ""


class C1_DirectDependencies(Context):
    """Whole text of 1-hop neighbours: files this one imports, and files that
    import it, packed until the budget runs out.

    PHASE 2 OWNER: imports are packed before importers on the assumption that
    what a file consumes matters more than what consumes it. That assumption is
    worth testing.
    """
    name = "C1"

    def select(self, rel_path: str, index, budget_tokens: int) -> str:
        sf = index.get(rel_path)
        budget_chars = budget_tokens * 4          # ~4 chars per token
        used, parts, included = 0, [], []
        skipped: list[dict] = []                  # neighbours left out, and why

        # Imports first, then importers. A file in an import cycle appears in
        # both lists; keep only its first (import) occurrence so it is not
        # packed twice.
        neighbours: list[str] = []
        for n in list(sf.imports) + list(sf.importers):
            if n != rel_path and n not in neighbours:
                neighbours.append(n)

        for neighbour in neighbours:
            path = index.abs_path(neighbour)
            # a neighbour may already be migrated, so try .ts first
            ts = os.path.splitext(path)[0] + ".ts"
            path = ts if os.path.exists(ts) else path
            if not os.path.exists(path):
                skipped.append({"file": neighbour, "reason": "missing"})
                continue
            with open(path, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            rel_shown = os.path.relpath(path, index.root).replace(os.sep, "/")
            role = "imported by this file" if neighbour in sf.imports else "imports this file"
            block = f"--- {rel_shown} ({role}) ---\n{text}"
            # Whole files only (that is what C1 means): a neighbour that does
            # not fit is dropped, not truncated. The header counts too.
            if used + len(block) > budget_chars:
                skipped.append({"file": rel_shown, "reason": "budget",
                                "chars": len(block)})
                continue
            parts.append(block)
            included.append(rel_shown)
            used += len(block)

        self._last = {"files": included, "chars": used,
                      "budget_chars": budget_chars, "skipped": skipped}
        if not parts:
            return ""
        return ("Related files, for reference only. Do not modify them.\n\n"
                + "\n\n".join(parts))


class C2_SymbolSlice(Context):
    """Only what this file touches across file boundaries, packed by priority:

      1. declarations of the symbols it imports from local modules, with
         function bodies elided (signatures + JSDoc + types);
      2. type declarations those snippets reference, from the same modules;
      3. lines in other local modules that use this file's exports.

    A module whose usage can't be narrowed to specific symbols falls back to
    its whole export surface, still with bodies elided. Items that don't fit
    the budget are dropped whole and recorded in `last_selection()["skipped"]`.

    Hypothesis: beats C1 on tokens-per-success, because it carries the same
    cross-file type information in a fraction of the characters.
    """
    name = "C2"

    def select(self, rel_path: str, index, budget_tokens: int) -> str:
        from . import slicing   # tree-sitter import kept off the C0/C1 path

        budget_chars = budget_tokens * 4          # same estimate as C1
        items: list[tuple[int, str, str, str]] = []   # (priority, file, label, text)
        symbols: dict[str, list[str]] = {}
        fallbacks: list[str] = []

        text = _read(index.abs_path(rel_path)) or ""
        binds = slicing.bindings(rel_path, text, index)
        for dep in index.get(rel_path).imports:
            if dep not in binds:
                binds[dep] = slicing.Binding(dep)     # e.g. side-effect import
        for dep, bind in binds.items():
            dep_path, shown = _current_path(index, dep)
            dep_text = _read(dep_path)
            if dep_text is None:
                continue
            surf = slicing.surface(dep_text)
            wanted = set(bind.names)
            if bind.whole:
                members, direct = slicing.used_members(text, bind.whole)
                wanted |= members
                if direct:
                    wanted.add(slicing.DEFAULT)
            snippets, missing = [], []
            for sym in sorted(wanted, key=lambda x: (x != slicing.DEFAULT, x)):
                snip = slicing.snippet_for(surf, sym)
                if snip is None and sym != slicing.DEFAULT and surf.default_name:
                    # `module.exports = fn` with `fn.helper = ...`: show the default
                    snip = slicing.snippet_for(surf, slicing.DEFAULT)
                (snippets if snip else missing).append(snip or sym)
            snippets = list(dict.fromkeys(snippets))
            if not snippets or missing:
                whole = slicing.whole_surface(surf)
                if whole:
                    snippets = [whole]
                    fallbacks.append(shown)
            if not snippets:
                continue
            symbols[shown] = sorted(wanted) if wanted else ["*"]
            shape = slicing.shape_line(surf, shown.endswith(".ts"))
            body = "\n".join(([shape] if shape else []) + snippets)
            items.append((1, shown, "symbols used by this file", body))
            types = [t for t in slicing.referenced_types(snippets, surf)
                     if surf.types[t] not in "\n".join(snippets)]
            if types:
                items.append((2, shown, "types referenced above",
                              "\n".join(surf.types[t] for t in types)))

        # What other files need this module to export (values and types), from
        # every importer, including JSDoc-only `import("./this").T` users.
        own_path, own_shown = _current_path(index, rel_path)
        need_values: dict[str, list[str]] = {}
        need_types: dict[str, list[str]] = {}
        direct_users: list[str] = []
        for importer in index.get(rel_path).importers:
            if importer == rel_path:
                continue
            imp_path, shown = _current_path(index, importer)
            imp_text = _read(imp_path)
            if imp_text is None:
                continue
            exp = slicing.expected_exports(importer, imp_text, rel_path, index)
            for v in exp.values:
                need_values.setdefault(v, []).append(shown)
            for t in exp.types:
                need_types.setdefault(t, []).append(shown)
            if exp.direct:
                direct_users.append(shown)
            bind = slicing.bindings(importer, imp_text, index).get(rel_path)
            if bind is None:
                continue
            names = set(bind.local_names) | set(bind.whole)
            sites = slicing.call_sites(imp_text, names)
            if sites:
                items.append((3, shown, "uses of this file's exports",
                              "\n".join(f"L{n}: {line}" for n, line in sites)))
        contract = _contract(need_values, need_types, direct_users)
        if contract:
            items.append((0, own_shown, "exports other files expect from this file",
                           contract))

        used, chosen, files, skipped = 0, [], [], []
        for prio, shown, label, body in sorted(items, key=lambda i: i[0]):
            block = f"--- {shown}: {label} ---\n{body}"
            if used + len(block) > budget_chars:
                skipped.append({"file": shown, "reason": "budget", "kind": label,
                                "chars": len(block)})
                continue
            chosen.append(block)
            used += len(block)
            if shown not in files:
                files.append(shown)

        self._last = {"files": files, "chars": used, "budget_chars": budget_chars,
                      "skipped": skipped, "symbols": symbols, "fallbacks": fallbacks,
                      "expected": {"values": sorted(need_values),
                                   "types": sorted(need_types),
                                   "direct": sorted(direct_users)}}
        if not chosen:
            return ""
        return ("Cross-file symbols for reference only (function bodies elided as "
                "`{ … }`). Do not modify these files.\n\n" + "\n\n".join(chosen))


def _contract(values: dict[str, list[str]], types: dict[str, list[str]],
              direct: list[str]) -> str:
    def users(files: list[str]) -> str:
        files = sorted(set(files))
        more = f", +{len(files) - 3} more" if len(files) > 3 else ""
        return ", ".join(files[:3]) + more

    def group(d: dict[str, list[str]]) -> list[str]:
        by_users: dict[str, list[str]] = {}
        for name, files in d.items():
            by_users.setdefault(users(files), []).append(name)
        return [f"{', '.join(sorted(n))}  (used by {u})" for u, n in sorted(by_users.items())]

    lines = []
    if direct:
        lines.append(f"the module value itself (called or passed around): {users(direct)}")
    lines += [f"value: {l}" for l in group(values)]
    lines += [f"type: {l}" for l in group(types)]
    return "\n".join(lines)


def _current_path(index, rel: str) -> tuple[str, str]:
    """A module's current file (the .ts if already migrated) and its display path."""
    path = index.abs_path(rel)
    ts = os.path.splitext(path)[0] + ".ts"
    path = ts if os.path.exists(ts) else path
    return path, os.path.relpath(path, index.root).replace(os.sep, "/")


def _read(path: str) -> str | None:
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8", errors="ignore") as fh:
        return fh.read()


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------

MEMORY_STRATEGIES = {
    "M0": M0_NoMemory,
    "M1": M1_Summary,
    "M2": M2_TypeRegistry,
    "M3": M3_Retrieval,
}

CONTEXT_STRATEGIES = {
    "C0": C0_FileOnly,
    "C1": C1_DirectDependencies,
    "C2": C2_SymbolSlice,
}


def build_memory(name: str) -> Memory:
    return MEMORY_STRATEGIES[name]()


def build_context(name: str) -> Context:
    return CONTEXT_STRATEGIES[name]()

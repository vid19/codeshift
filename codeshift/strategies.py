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
design is demonstrably working; M1, M3 and C2 are stubs for Phase 2.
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
    """PHASE 2 STUB. Only the declarations of symbols this file actually uses,
    plus call sites of its exports, packed by priority.

    Should beat C1 on tokens-per-success if the hypothesis holds.
    """
    name = "C2"

    def __init__(self) -> None:
        raise NotImplementedError("C2 is Phase 2 work")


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

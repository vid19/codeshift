"""Offline tests for the Context slot (C0, C1)."""
from __future__ import annotations

import os

from codeshift.analyzer import analyze
from codeshift.strategies import C0_FileOnly, C1_DirectDependencies, build_context


def _repo(tmp_path, files: dict[str, str]):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return analyze(str(tmp_path), ["lib"], extra_files=["index.js"])


BASIC = {
    "lib/util.js": "function add(a, b) { return a + b }\nmodule.exports = add\n",
    "lib/core.js": "const add = require('./util')\nexports.run = () => add(1, 2)\n",
    "index.js": "const core = require('./lib/core')\nmodule.exports = core\n",
}


def test_c0_returns_nothing(tmp_path):
    index = _repo(tmp_path, BASIC)
    ctx = C0_FileOnly()
    assert ctx.select("lib/core.js", index, 16000) == ""
    assert ctx.last_selection() == {"files": [], "chars": 0}


def test_c1_imports_before_importers(tmp_path):
    index = _repo(tmp_path, BASIC)
    ctx = C1_DirectDependencies()
    text = ctx.select("lib/core.js", index, 16000)
    assert ctx.last_selection()["files"] == ["lib/util.js", "index.js"]
    assert text.index("lib/util.js (imported by this file)") < \
        text.index("index.js (imports this file)")
    assert "lib/core.js" not in ctx.last_selection()["files"]


def test_c1_prefers_migrated_ts(tmp_path):
    index = _repo(tmp_path, BASIC)
    # simulate util.js having been migrated already
    os.remove(tmp_path / "lib/util.js")
    (tmp_path / "lib/util.ts").write_text(
        "export default function add(a: number, b: number): number { return a + b }\n")
    ctx = C1_DirectDependencies()
    text = ctx.select("lib/core.js", index, 16000)
    assert "lib/util.ts" in ctx.last_selection()["files"]
    assert "a: number" in text


def test_c1_cycle_not_packed_twice(tmp_path):
    index = _repo(tmp_path, {
        "lib/a.js": "const b = require('./b')\nexports.a = 1\n",
        "lib/b.js": "const a = require('./a')\nexports.b = 2\n",
    })
    ctx = C1_DirectDependencies()
    text = ctx.select("lib/a.js", index, 16000)
    assert ctx.last_selection()["files"] == ["lib/b.js"]
    assert text.count("--- lib/b.js") == 1


def test_c1_budget_drops_whole_files_and_records_them(tmp_path):
    files = dict(BASIC)
    files["lib/util.js"] = "// pad\n" * 500 + files["lib/util.js"]
    index = _repo(tmp_path, files)
    ctx = C1_DirectDependencies()
    ctx.select("lib/core.js", index, budget_tokens=50)   # 200 chars
    sel = ctx.last_selection()
    assert sel["files"] == ["index.js"]                  # small one still fits
    assert sel["chars"] <= sel["budget_chars"] == 200
    assert [s["file"] for s in sel["skipped"]] == ["lib/util.js"]
    assert sel["skipped"][0]["reason"] == "budget"


def test_c1_empty_when_no_neighbours(tmp_path):
    index = _repo(tmp_path, {"lib/alone.js": "exports.x = 1\n"})
    ctx = build_context("C1")
    assert ctx.select("lib/alone.js", index, 16000) == ""
    assert ctx.last_selection()["files"] == []

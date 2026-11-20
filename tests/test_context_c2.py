"""Offline tests for C2 (symbol slice) and the slicing helpers."""
from __future__ import annotations

from codeshift.analyzer import analyze
from codeshift import slicing
from codeshift.strategies import build_context


def _repo(tmp_path, files: dict[str, str]):
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return analyze(str(tmp_path), ["lib"], extra_files=["index.js"])


UTILS = """\
/** True for integers. */
exports.isInteger = num => {
  return Number.isInteger(num);
};
exports.flatten = (...args) => {
  const out = [];
  return out;
};
exports.unused = () => {
  return 42;
};
"""

CORE = """\
const utils = require('./utils');
const { MAX } = require('./constants');
const run = (n) => {
  if (utils.isInteger(n) && n < MAX) return utils.flatten(n);
  return [];
};
module.exports = run;
"""

CONSTANTS = "module.exports = {\n  MAX: 100,\n  MIN: 0,\n  BIG_TABLE: [1, 2, 3]\n};\n"

INDEX = "const run = require('./lib/core');\nmodule.exports = (x) => run(x);\n"

BASIC = {"lib/utils.js": UTILS, "lib/core.js": CORE,
         "lib/constants.js": CONSTANTS, "index.js": INDEX}


# --------------------------------------------------------------- slicing

def test_elide_replaces_function_bodies_keeps_short_arrows():
    root, data = slicing.parse(
        "function f(a: number): string { return String(a) }\n"
        "const g = x => x.type === 'open';\n")
    f, g = root.named_children
    assert slicing.elide(f, data) == "function f(a: number): string { … }"
    assert "x.type === 'open'" in slicing.elide(g, data)


def test_surface_commonjs_and_ts_forms():
    s = slicing.surface(UTILS)
    assert set(s.exports) == {"isInteger", "flatten", "unused"}
    assert "{ … }" in s.exports["isInteger"] and "Number.isInteger" not in s.exports["isInteger"]
    assert s.exports["isInteger"].startswith("/** True for integers. */")

    s = slicing.surface(CORE)
    assert s.default_name == "run"
    assert "const run = (n) => { … };" in slicing.snippet_for(s, slicing.DEFAULT)

    s = slicing.surface(CONSTANTS)
    assert slicing.snippet_for(s, "MAX") == "MAX: 100"

    ts = ("export interface Opts { depth: number }\n"
          "const compile = (ast: Node, o: Opts = { depth: 1 }): string => { return '' };\n"
          "export = compile;\n")
    s = slicing.surface(ts)
    assert s.default_name == "compile" and "Opts" in s.types
    assert "(ast: Node, o: Opts = { depth: 1 }): string => { … }" in \
        slicing.snippet_for(s, slicing.DEFAULT)


def test_bindings_cover_require_destructure_import_forms(tmp_path):
    index = _repo(tmp_path, {**BASIC, "lib/esm.js": (
        "import x = require('./utils');\n"
        "import { MAX as M } from './constants';\n"
        "import * as ns from './core';\n"
        "const f = require('./utils').flatten;\n")})
    text = (tmp_path / "lib/esm.js").read_text()
    b = slicing.bindings("lib/esm.js", text, index)
    assert b["lib/utils.js"].whole == ["x"] and "flatten" in b["lib/utils.js"].names
    assert b["lib/constants.js"].names == {"MAX"}
    assert b["lib/constants.js"].local_names == {"M"}
    assert b["lib/core.js"].whole == ["ns"]


def test_used_members_and_direct_use():
    members, direct = slicing.used_members(CORE, ["utils"])
    assert members == {"isInteger", "flatten"} and not direct
    members, direct = slicing.used_members(INDEX, ["run"])
    assert members == set() and direct


# -------------------------------------------------------------------- C2

def test_c2_only_used_symbols_with_bodies_elided(tmp_path):
    index = _repo(tmp_path, BASIC)
    ctx = build_context("C2")
    text = ctx.select("lib/core.js", index, 16000)
    sel = ctx.last_selection()
    assert sel["symbols"]["lib/utils.js"] == ["flatten", "isInteger"]
    assert sel["symbols"]["lib/constants.js"] == ["MAX"]
    assert "exports.isInteger = num => { … }" in text
    assert "unused" not in text and "Number.isInteger" not in text
    assert "MAX: 100" in text and "[1, 2, 3]" not in text
    # the container shape is shown even though only one member is sliced
    assert "// exports: module.exports = { MAX, MIN, BIG_TABLE }" in text
    assert sel["fallbacks"] == []


def test_c2_includes_call_sites_of_exports(tmp_path):
    index = _repo(tmp_path, BASIC)
    ctx = build_context("C2")
    text = ctx.select("lib/core.js", index, 16000)
    assert "--- index.js: uses of this file's exports ---" in text
    assert "L2: module.exports = (x) => run(x);" in text
    assert "require(" not in text.split("uses of this file's exports")[1]


def test_c2_prefers_migrated_ts_and_pulls_referenced_types(tmp_path):
    index = _repo(tmp_path, BASIC)
    (tmp_path / "lib/utils.js").unlink()
    (tmp_path / "lib/utils.ts").write_text(
        "export interface Node { type: string; nodes?: Node[] }\n"
        "interface Unrelated { x: 1 }\n"
        "exports.isInteger = (num: unknown): boolean => { return true };\n"
        "exports.flatten = (...args: Node[]): Node[] => { return args };\n")
    ctx = build_context("C2")
    text = ctx.select("lib/core.js", index, 16000)
    assert "lib/utils.ts" in ctx.last_selection()["files"]
    assert "(...args: Node[]): Node[] => { … }" in text
    assert "--- lib/utils.ts: types referenced above ---" in text
    assert "interface Node { type: string; nodes?: Node[] }" in text
    assert "Unrelated" not in text


def test_c2_falls_back_to_export_surface_when_symbol_unknown(tmp_path):
    index = _repo(tmp_path, {**BASIC, "lib/core.js": (
        "const utils = require('./utils');\n"
        "module.exports = () => utils.doesNotExist();\n")})
    ctx = build_context("C2")
    text = ctx.select("lib/core.js", index, 16000)
    assert ctx.last_selection()["fallbacks"] == ["lib/utils.js"]
    assert "isInteger" in text and "flatten" in text and "unused" in text


def test_c2_budget_priority_drops_call_sites_first(tmp_path):
    index = _repo(tmp_path, BASIC)
    ctx = build_context("C2")
    full = ctx.select("lib/core.js", index, 16000)
    keep = ("symbols used", "exports other files expect")
    sym_chars = sum(len(b) for b in full.split("\n\n")[1:] if any(k in b for k in keep))
    ctx.select("lib/core.js", index, budget_tokens=(sym_chars + 4) // 4)
    sel = ctx.last_selection()
    assert sel["chars"] <= sel["budget_chars"]
    assert [s["kind"] for s in sel["skipped"]] == ["uses of this file's exports"]
    assert "--- lib/core.js: exports other files expect from this file ---" in \
        ctx.select("lib/core.js", index, budget_tokens=(sym_chars + 4) // 4)


def test_c2_much_smaller_than_c1(tmp_path):
    body = "".join(f"  const v{i} = num * {i};\n" for i in range(40))
    big = {**BASIC, "lib/utils.js": UTILS.replace(
        "  return Number.isInteger(num);\n", body + "  return Number.isInteger(num);\n")}
    index = _repo(tmp_path, big)
    c1, c2 = build_context("C1"), build_context("C2")
    assert len(c2.select("lib/core.js", index, 16000)) < \
        len(c1.select("lib/core.js", index, 16000)) / 2


STREAM = {
    "lib/stream.js": ("/** @typedef {(a: number) => void} OnChunk */\n"
                      "module.exports = (src, onChunk) => { onChunk(1); return { line: 1 }; };\n"),
    "lib/concat.js": ('/** @typedef {import("./stream").OnChunk} OnChunk */\n'
                      "const stream = require('./stream');\n"
                      "module.exports = (s) => {\n"
                      "  const { line } = stream(\n"
                      "    s,\n"
                      "    (a) => a + 1\n"
                      "  );\n"
                      "  return line;\n"
                      "};\n"),
    "lib/raw.js": '/** @typedef {import("./stream").OnChunk} OnChunk */\nmodule.exports = 1;\n',
    "lib/agg.js": "const s = require('./stream');\nexports.f = () => s.helper();\n",
    # agg.js already migrated: C2 reads the .ts
    "lib/agg.ts": ("import s = require('./stream');\n"
                   "export type T = s.Options;\n"
                   "export const f = () => s.helper();\n"),
    "index.js": "module.exports = require('./lib/concat');\n",
}


def test_c2_contract_lists_values_and_types_other_files_need(tmp_path):
    index = _repo(tmp_path, STREAM)
    ctx = build_context("C2")
    text = ctx.select("lib/stream.js", index, 16000)
    exp = ctx.last_selection()["expected"]
    # JSDoc-only importers (no require) still count
    assert exp["types"] == ["OnChunk", "Options"]
    assert exp["values"] == ["helper"]
    assert exp["direct"] == ["lib/concat.js"]
    block = text.split("exports other files expect from this file ---\n")[1].split("\n\n")[0]
    assert "type: OnChunk  (used by lib/concat.js, lib/raw.js)" in block
    assert "type: Options  (used by lib/agg.ts)" in block
    assert "value: helper  (used by lib/agg.ts)" in block


def test_call_sites_keep_multiline_calls_whole():
    text = STREAM["lib/concat.js"]
    sites = slicing.call_sites(text, {"stream"})
    assert sites == [(4, "const { line } = stream(\n  s,\n  (a) => a + 1\n);")]


def test_shape_note_for_ts_file_still_assigning_module_exports():
    surf = slicing.surface("class R {}\nmodule.exports = { transform(a: string): R { return new R(); }, R };\n")
    line = slicing.shape_line(surf, is_ts=True)
    assert line.startswith("// exports: module.exports = { transform, R }")
    assert "sees no typed exports" in line
    assert slicing.shape_line(slicing.surface("exports.a = 1;\n"), is_ts=False) == ""


def test_c2_empty_for_isolated_file(tmp_path):
    index = _repo(tmp_path, {"lib/alone.js": "exports.x = 1\n"})
    ctx = build_context("C2")
    assert ctx.select("lib/alone.js", index, 16000) == ""
    assert ctx.last_selection()["files"] == []

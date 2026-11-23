import os
import tempfile
import unittest
from pathlib import Path

from codeshift.analyzer import RepoIndex, SourceFile, analyze
from codeshift.orchestrator import FileOutcome, RunResult
from codeshift.reporting import test_comparison as compare_tests, type_quality
from codeshift.strategies import build_memory
from codeshift.validator import TestResult


class ExperimentTests(unittest.TestCase):
    def test_same_named_symbols_remain_scoped_and_memory_rolls_back(self):
        memory = build_memory("M2")
        index = RepoIndex(".", {"main.js": SourceFile("main.js", imports=["first.js"])}, [])
        decision = {"symbol": "parse", "type": "number"}
        memory.record("first.ts", [decision], constraints=["keep exports"], resolved_errors=[{"code": "TS2322"}])
        snapshot = memory.checkpoint()
        memory.record("second.ts", [{"symbol": "parse", "type": "string"}])
        prompt = memory.recall("main.js", index)
        self.assertIn("number", prompt)
        self.assertNotIn("string", prompt)
        [record] = memory.recalled_records()
        self.assertEqual(record["resolved_errors"], [{"code": "TS2322"}])
        self.assertEqual(record["constraints"], ["keep exports"])
        memory.restore(snapshot)
        index.files["main.js"].imports = ["second.js"]
        self.assertEqual(memory.recall("main.js", index), "")

    def test_analyzer_resolves_dependency_through_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src").mkdir()
            (root / "src" / "thing.js").write_text("exports.parse = Number;")
            (root / "index.js").write_text("module.exports = require('./dist/thing');")
            os.symlink("src", root / "dist")
            index = analyze(tmp, ["src"], ["index.js"])
            self.assertEqual(index.order, ["src/thing.js", "index.js"])
            self.assertEqual(index.get("index.js").imports, ["src/thing.js"])

    def test_verdict_requires_verified_output_and_preserved_tests(self):
        result = RunResult({}, [FileOutcome("a.js", "accepted")], final_compile_ok=True, tests_ok=True)
        result.compiled_migrations = {"available": True, "unverified": ["a.ts"]}
        self.assertFalse(result.migration_success)
        result.compiled_migrations["unverified"] = []
        result.pre_tests_ok = False
        self.assertFalse(result.migration_success)
        result.pre_tests_ok = True
        result.test_comparison = {"previously_passing_now_pending_or_missing": ["one"]}
        self.assertFalse(result.migration_success)
        result.test_comparison = {"lost_test_report": True}
        self.assertFalse(result.migration_success)
        result.test_comparison = {"available": True, "regressions": []}
        self.assertTrue(result.migration_success)

    def test_report_separates_failed_and_missing_tests(self):
        before = TestResult(True, passed=["a", "b", "b"], identified=True)
        after = TestResult(False, passed=["b"], failed=["a"], identified=True)
        comparison = compare_tests(before, after)
        self.assertEqual(comparison["regressions"], ["a"])
        self.assertEqual(comparison["previously_passing_now_pending_or_missing"], ["b"])
        self.assertFalse(compare_tests(before, TestResult(False))["available"])

    def test_quality_ignores_strings_and_counts_type_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "a.ts").write_text('const s = "any @ts-ignore";\n// @ts-ignore\nconst x: any = y as unknown as number;\n')
            counts = type_quality(tmp, [FileOutcome("a.js", "accepted")])["counts"]
        self.assertEqual(counts["explicit_any"], 1)
        self.assertEqual(counts["ts_ignore"], 1)
        self.assertEqual(counts["assertions"], 2)
        self.assertEqual(counts["double_assertions"], 1)

"""--module-convention: runtime CommonJS exports are rejected in imported .ts files."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codeshift.analyzer import RepoIndex, SourceFile
from codeshift.llm import AgentResponse, Usage
from codeshift.orchestrator import Orchestrator
from codeshift.slicing import runtime_exports
from codeshift.strategies import build_context, build_memory
from codeshift.trace import Trace
from codeshift.validator import CompileResult, TestResult, Validator

CJS = "module.exports = { parse: 1 };"
CONVENTIONAL = "const api = { parse: 1 };\nexport = api;"


class RuntimeExportsTests(unittest.TestCase):
    def test_finds_every_runtime_export_write(self):
        text = ("module.exports = { a };\nexports.b = 1;\nexports['c'] = 2;\n"
                "if (x) { module.exports.d = f; }\nObject.defineProperty(exports, 'e', {});\n"
                "exports.n += 1;")
        self.assertEqual([line for line, _ in runtime_exports(text)], [1, 2, 3, 4, 5, 6])

    def test_ignores_export_assignment_comments_strings_and_other_objects(self):
        text = ("function f() {}\nnamespace f { export type T = 1; }\nexport = f;\n"
                "// module.exports = 1\nconst s = 'exports.x = 1';\nconst o = { exports: 1 }; o.exports = 2;")
        self.assertEqual(runtime_exports(text), [])


class ConventionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.trace = Trace(str(self.root/'trace.jsonl'))
        self.addCleanup(self.trace.close)
        self.index = RepoIndex(str(self.root), {'a.js': SourceFile('a.js')}, ['a.js'])
        self.validator = Mock(spec=Validator)
        self.validator.compiled_files.return_value = {"a.ts"}
        self.validator.test.return_value = TestResult(True, raw='tests passed')
        self.validator.compile.return_value = CompileResult(True)
        self.llm = Mock(model='test-model', provider='fake')

    def migrate(self, convention, importers, replies):
        self.index.files['a.js'].importers = importers
        (self.root/'a.js').write_text(CJS)
        self.llm.complete.side_effect = [AgentResponse(code, usage=Usage(10, 5, 1)) for code in replies]
        orch = Orchestrator(str(self.root), self.index, self.validator, build_memory('M0'),
                            build_context('C0'), self.llm, self.trace, module_convention=convention)
        orch._rollback = Mock(side_effect=lambda out, snapshot: out)
        with patch('codeshift.orchestrator._git'):
            return orch._migrate_one('a.js', 1)

    def prompts(self):
        return [call.args[0] for call in self.llm.complete.call_args_list]

    def test_runtime_exports_in_imported_module_drive_a_repair(self):
        outcome = self.migrate(True, ['b.js'], [CJS, CONVENTIONAL])
        self.assertEqual(outcome.status, 'accepted')
        self.assertFalse(outcome.first_pass_clean)
        self.assertEqual(outcome.error_codes, ['CONVENTION'])
        initial, repair = self.prompts()
        self.assertIn('Module convention', initial)
        self.assertIn('CONVENTION', repair)

    def test_convention_skips_modules_without_importers(self):
        outcome = self.migrate(True, [], [CJS])
        self.assertTrue(outcome.first_pass_clean)
        self.assertNotIn('Module convention', self.prompts()[0])

    def test_off_by_default_leaves_prompt_and_checks_unchanged(self):
        outcome = self.migrate(False, ['b.js'], [CJS])
        self.assertTrue(outcome.first_pass_clean)
        self.assertNotIn('Module convention', self.prompts()[0])


if __name__ == '__main__':
    unittest.main()

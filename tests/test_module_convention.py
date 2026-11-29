"""--module-convention: runtime CommonJS exports are rejected in imported .ts files."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codeshift.analyzer import RepoIndex, SourceFile
from codeshift.llm import AgentResponse, Usage
from codeshift.orchestrator import FileOutcome, Orchestrator
from codeshift.slicing import es_exports, runtime_exports
from codeshift.strategies import build_context, build_memory
from codeshift.trace import Trace
from codeshift.validator import CompileResult, TestResult, TypeError_, Validator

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

    def test_bracket_and_parenthesised_module_exports_are_found(self):
        text = ('module["exports"] = { a: 1 };\nmodule["exports"].b = 2;\n'
                "module['exports']['c'] = 3;\n(module.exports).d = 4;\n"
                'Object.assign(module["exports"], {});')
        self.assertEqual([line for line, _ in runtime_exports(text)], [1, 2, 3, 4, 5])

    def test_lookalike_objects_are_ignored(self):
        text = ('const m = { exports: 1 }; m.exports = 2; m["exports"] = 3;\n'
                "foo.module.exports = 1;\nexports = 5;")
        self.assertEqual(runtime_exports(text), [])

    def test_es_exports_other_than_export_assignment_are_found(self):
        text = ('export default api;\nexport const optimize = 1;\nexport function f() {}\n'
                'export { a, b };\nexport * from "./x";\nexport type T = number;\n'
                'export interface I {}\nexport import y = require("./y");')
        self.assertEqual([line for line, _ in es_exports(text)], [1, 2, 3, 4, 5, 6, 7, 8])

    def test_export_assignment_and_namespace_exports_are_allowed(self):
        text = ("const api = { optimize: 1 };\n"
                "namespace api { export type T = number; export const k = 2; }\nexport = api;")
        self.assertEqual(es_exports(text), [])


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

    def assert_es_export_repaired(self, reply):
        outcome = self.migrate(True, ['b.js'], [reply, CONVENTIONAL])
        self.assertEqual(outcome.status, 'accepted')
        self.assertEqual(outcome.error_codes, ['CONVENTION'])
        self.assertIn('ES export', self.prompts()[1])

    def test_export_default_drives_a_repair(self):
        self.assert_es_export_repaired("export default { parse: 1 };")

    def test_export_const_drives_a_repair(self):
        self.assert_es_export_repaired("export const parse = 1;")

    def test_convention_skips_modules_without_importers(self):
        outcome = self.migrate(True, [], [CJS])
        self.assertTrue(outcome.first_pass_clean)
        self.assertNotIn('Module convention', self.prompts()[0])

    def test_off_by_default_leaves_prompt_and_checks_unchanged(self):
        outcome = self.migrate(False, ['b.js'], [CJS])
        self.assertTrue(outcome.first_pass_clean)
        self.assertNotIn('Module convention', self.prompts()[0])

    def final_run(self, convention, reply):
        """One accepted file with a compile error left for the final repair."""
        self.index.files['a.js'].importers = ['b.js']
        (self.root/'a.ts').write_text(CONVENTIONAL)
        self.llm.complete.return_value = AgentResponse(reply, usage=Usage(10, 5, 1))
        type_error = TypeError_('a.ts', 1, 1, 'TS2322', 'Type mismatch')
        # The final compile fails; every repair trial compiles clean.
        results = iter([CompileResult(False, [type_error], returncode=2)])
        self.validator.compile.side_effect = lambda *a, **k: next(results, CompileResult(True))
        orch = Orchestrator(str(self.root), self.index, self.validator, build_memory('M0'),
                            build_context('C0'), self.llm, self.trace, module_convention=convention)
        orch._migrate_one = Mock(return_value=FileOutcome('a.js', 'accepted'))
        return orch.run()

    def test_final_repair_patch_that_restores_module_exports_is_rolled_back(self):
        result = self.final_run(True, 'module["exports"] = { parse: 2 };')
        self.assertEqual(result.final_repaired_files, [])
        self.assertEqual((self.root/'a.ts').read_text(), CONVENTIONAL)
        self.assertIn('Module convention', self.prompts()[0])

    def test_final_repair_keeps_a_conventional_patch(self):
        fixed = "const api = { parse: 2 };\nexport = api;"
        result = self.final_run(True, fixed)
        self.assertEqual(result.final_repaired_files, ['a.ts'])
        self.assertEqual((self.root/'a.ts').read_text().strip(), fixed)

    def test_final_repair_is_unchanged_when_convention_is_off(self):
        result = self.final_run(False, 'module.exports = { parse: 2 };')
        self.assertEqual(result.final_repaired_files, ['a.ts'])
        self.assertNotIn('Module convention', self.prompts()[0])


if __name__ == '__main__':
    unittest.main()

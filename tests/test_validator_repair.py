import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codeshift.analyzer import RepoIndex, SourceFile
from codeshift.llm import AgentResponse, LLMClient, Usage, build_repair_prompt, build_repair_prompt_with_context
from codeshift.orchestrator import FileOutcome, Orchestrator
from codeshift.strategies import build_context, build_memory
from codeshift.trace import Trace
from codeshift.validator import CompileResult, TestResult, TypeError_, Validator


def error(file='a.ts', code='TS2322', message='Type mismatch', line=1):
    return TypeError_(file, line, 1, code, message)


def compilation(*errors):
    return CompileResult(not errors, list(errors), returncode=2 if errors else 0)


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        with patch.object(Validator, '_resolve_tsc', return_value=['tsc']):
            self.validator = Validator(self.tmp.name, ['lib'], [], 'test command')

    def test_relative_working_copy_resolves_absolute_compiler_path(self):
        root = Path(self.tmp.name)/'project with spaces'
        compiler = root/'node_modules/.bin/tsc'
        compiler.parent.mkdir(parents=True)
        compiler.write_text('#!/bin/sh\nexit 0\n')
        compiler.chmod(0o755)
        validator = Validator(os.path.relpath(root), ['lib'], [], 'unused')
        self.assertEqual(validator.tsc, [str(compiler)])
        self.assertTrue(validator.compile().ok)

    def test_nonzero_unrecognized_output_is_execution_failure(self):
        with patch('codeshift.validator.subprocess.run', return_value=subprocess.CompletedProcess(
            [], 127, 'compiler stdout', 'not found')):
            result = self.validator.compile()
        self.assertFalse(result.ok)
        self.assertIn('127', result.execution_failure)
        self.assertEqual(result.stdout, 'compiler stdout')
        self.assertEqual(result.stderr, 'not found')
        self.assertEqual(result.raw, 'compiler stdoutnot found')
        self.assertFalse(result.errors)

    def test_compiler_timeout_preserves_partial_output(self):
        with patch('codeshift.validator.subprocess.run', side_effect=subprocess.TimeoutExpired(
            'tsc', 900, output=b'partial out', stderr=b'partial err')):
            result = self.validator.compile()
        self.assertFalse(result.ok)
        self.assertIn('timed out', result.execution_failure)
        self.assertEqual(result.raw, 'partial outpartial err')

    def test_diagnostic_failures_are_not_execution_failures(self):
        for code in (0, 2):
            with self.subTest(code=code), patch('codeshift.validator.subprocess.run',
                return_value=subprocess.CompletedProcess([], code, 'lib/a.ts(1,2): error TS2322: mismatch', '')):
                result = self.validator.compile()
            self.assertFalse(result.ok)
            self.assertIsNone(result.execution_failure)
            self.assertEqual(result.errors[0].code, 'TS2322')
        with patch('codeshift.validator.subprocess.run', return_value=subprocess.CompletedProcess(
            [], 2, 'error TS5023: Unknown compiler option', '')):
            result = self.validator.compile()
        self.assertFalse(result.ok)
        self.assertEqual(len(result.config_errors), 1)
        self.assertIsNone(result.execution_failure)

    def test_normalized_exact_matching(self):
        result = CompileResult(False, [error('lib/utils.ts'), error('other/lib/utils.ts'),
                                      error('lib/utils.js'), error('./lib/../lib/utils.ts'),
                                      error('lib\\utils.ts')])
        self.assertEqual(len(result.for_file('./lib/utils.ts')), 3)
        absolute = str(Path(self.tmp.name)/'lib/utils.ts')
        result = CompileResult(False, [error(absolute)], root=self.tmp.name)
        self.assertEqual(len(result.for_file('lib/utils.ts')), 1)

    def test_compiler_paths_from_real_and_linked_roots_match(self):
        link = Path(self.tmp.name)/'alias'
        actual = Path(self.tmp.name)/'actual'
        actual.mkdir()
        link.symlink_to(actual, target_is_directory=True)
        result = CompileResult(False, [error(str(actual/'module.ts'))], root=str(link))
        self.assertEqual(len(result.for_file('module.ts')), 1)

    def test_compilation_normalizes_absolute_diagnostics(self):
        path = str(Path(self.tmp.name)/'lib/a.ts')
        with patch('codeshift.validator.subprocess.run', return_value=subprocess.CompletedProcess(
            [], 2, f'{path}(1,1): error TS2322: mismatch', '')):
            result = self.validator.compile()
        self.assertEqual(result.errors[0].file, 'lib/a.ts')
        self.assertEqual(len(result.for_file('lib/a.ts')), 1)

    def test_test_output_truncation_loader_and_no_invented_results(self):
        with patch('codeshift.validator.subprocess.run', return_value=subprocess.CompletedProcess(
            [], 1, 'x' * 21000, 'test failure')) as command:
            result = self.validator.test()
        self.assertFalse(result.ok)
        self.assertTrue(result.output_truncated)
        self.assertLessEqual(len(result.raw), 20000)
        self.assertIn('truncated', result.raw)
        self.assertTrue(result.raw.endswith('test failure'))
        self.assertEqual((result.passed, result.failed), ([], []))
        self.assertIn('--import tsx', command.call_args.kwargs['env']['NODE_OPTIONS'])

    def test_generated_config_preserved_and_recreated(self):
        path = Path(self.tmp.name)/'tsconfig.codeshift.json'
        cfg = json.loads(path.read_text())['compilerOptions']
        for key, expected in dict(strict=True, allowJs=True, checkJs=False, noEmit=True, skipLibCheck=True).items():
            self.assertEqual(cfg[key], expected)
        path.unlink()
        with patch('codeshift.validator.subprocess.run', return_value=subprocess.CompletedProcess([], 0, '', '')):
            self.assertTrue(self.validator.compile().ok)
        self.assertTrue(path.exists())


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.trace = Trace(str(self.root/'trace.jsonl'))
        self.addCleanup(self.trace.close)
        self.index = RepoIndex(str(self.root), {'a.js': SourceFile('a.js')}, ['a.js'])
        self.validator = Mock(spec=Validator)
        self.validator.compiled_files.return_value = {"a.ts"}
        self.validator.test.return_value = TestResult(True, raw='tests passed')
        self.llm = Mock(model='test-model', provider='fake')
        self.llm.complete.return_value = AgentResponse('module.exports = 2;', usage=Usage(10, 5, 1))
        self.orch = Orchestrator(str(self.root), self.index, self.validator,
                                 build_memory('M0'), build_context('C0'), self.llm, self.trace)

    def final_run(self, results, status='accepted'):
        (self.root/'a.ts').write_text('module.exports = 1;')
        self.orch._migrate_one = Mock(return_value=FileOutcome('a.js', status))
        self.validator.compile.side_effect = results
        return self.orch.run()

    def events(self):
        return [json.loads(line) for line in (self.root/'trace.jsonl').read_text().splitlines()]

    def task_run(self, results):
        (self.root/'a.ts').unlink(missing_ok=True)
        (self.root/'a.js').write_text('module.exports = 1;')
        self.validator.compile.side_effect = results
        self.orch._rollback = Mock(side_effect=lambda out, snapshot: out)
        with patch('codeshift.orchestrator._git'):
            return self.orch._migrate_one('a.js', 1)

    def test_task_compiler_failures_abort_at_initial_and_repair_validation(self):
        failures = [CompileResult(False, execution_failure='compiler crashed'),
                    CompileResult(False, config_errors=['error TS5023: bad config'])]
        for failure in failures:
            for initial in (True, False):
                with self.subTest(failure=failure, initial=initial):
                    results = [failure] if initial else [compilation(error()), failure]
                    self.llm.reset_mock()
                    with self.assertRaisesRegex(RuntimeError, 'infrastructure/configuration'):
                        self.task_run(results)
                    self.assertEqual(self.llm.complete.call_count, 1 if initial else 2)
                    self.orch._rollback.assert_called_once()

    def test_runtime_failure_drives_repair_and_revalidation(self):
        self.validator.module_shape.side_effect = [
            {"keys": {"parse": "function"}}, {"keys": {}}, {"keys": {"parse": "function"}}]
        self.validator.test.side_effect = [TestResult(False, messages=["parse is not a function"]), TestResult(True)]
        outcome = self.task_run([compilation(), compilation()])
        self.assertEqual(outcome.status, 'accepted')
        self.assertFalse(outcome.first_pass_clean)
        prompt = self.llm.complete.call_args.args[0]
        self.assertIn("parse is not a function", prompt)
        self.assertIn("EXPORTS", prompt)
        self.assertEqual(self.validator.test.call_count, 2)

    def test_exhausted_runtime_repair_rejects_compiler_clean_file(self):
        self.validator.test.return_value = TestResult(False, raw="invalid public API")
        outcome = self.task_run([compilation()] * 3)
        self.assertEqual(outcome.status, "rejected")
        self.assertEqual(outcome.repair_iterations, 2)
        self.orch._rollback.assert_called_once()

    def test_task_ignores_diagnostics_attributed_to_other_files(self):
        outcome = self.task_run([compilation(error('other/a.ts'))])
        self.assertEqual(outcome.status, 'accepted')
        self.assertTrue(outcome.first_pass_clean)
        self.assertEqual(outcome.repair_iterations, 0)
        self.assertEqual(self.llm.complete.call_count, 1)

    def test_task_repairs_reuse_selected_context_only_when_enabled(self):
        neighbor = 'module.exports = "dependency";'
        (self.root/'dep.js').write_text(neighbor)
        self.index.files['a.js'].imports = ['dep.js']
        self.index.files['dep.js'] = SourceFile('dep.js')
        diagnostic = error()
        base_prompt = build_repair_prompt('a.ts', self.llm.complete.return_value.code, [diagnostic])

        for strategy, enabled in [('C0', False), ('C0', True), ('C1', False), ('C1', True)]:
            with self.subTest(strategy=strategy, enabled=enabled):
                self.orch.context = build_context(strategy)
                self.orch.repair_context = enabled
                self.llm.reset_mock()
                with patch.object(self.orch.context, 'select', wraps=self.orch.context.select) as select:
                    outcome = self.task_run([compilation(diagnostic)] * 2 + [compilation()])
                self.assertEqual(outcome.status, 'accepted')
                select.assert_called_once()
                initial, *repairs = [call.args[0] for call in self.llm.complete.call_args_list]
                self.assertEqual(neighbor in initial, strategy == 'C1')
                self.assertEqual(len(repairs), 2)
                for repair in repairs:
                    if strategy == 'C1' and enabled:
                        self.assertTrue(repair.endswith(base_prompt))
                        self.assertIn(neighbor, repair)
                    else:
                        self.assertEqual(repair, base_prompt)

    def test_fake_repair_echoes_only_target_with_fenced_neighbor(self):
        current = "const value = 1;"
        context = "/* Docs\n```js\nexample\n```\n*/"
        prompt = build_repair_prompt_with_context('a.ts', current, [error()], context)
        self.assertEqual(LLMClient(provider='fake').complete(prompt).code, current)

    def test_task_default_limit_two_and_first_pass_metric(self):
        outcome = self.task_run([compilation(error())] * 3)
        self.assertEqual(outcome.repair_iterations, 2)
        self.assertFalse(outcome.first_pass_clean)
        self.assertEqual(outcome.status, 'rejected')
        self.assertEqual(self.llm.complete.call_count, 3)
        outcome = self.task_run([compilation()])
        self.assertTrue(outcome.first_pass_clean)
        self.assertEqual(outcome.repair_iterations, 0)

    def test_final_pass_skips_repair_and_saves_test_output(self):
        result = self.final_run([compilation()])
        self.llm.complete.assert_not_called()
        self.assertTrue(result.migration_success)
        self.assertEqual(result.final_repair_iterations, 0)
        self.assertEqual(Path(result.final_test_output).read_text(), 'tests passed')
        self.assertTrue(any(e['event'] == 'final_tests' for e in self.events()))

    def test_final_repair_retained_and_metrics_traces_and_test_order(self):
        sequence = []
        self.llm.complete.side_effect = lambda prompt: (sequence.append('repair') or
            AgentResponse('module.exports = 2;', usage=Usage(10, 5, 1)))
        self.validator.test.side_effect = lambda: (sequence.append('tests') or TestResult(True, raw='ok'))
        result = self.final_run([compilation(error()), compilation()])
        self.assertEqual(sequence, ['repair', 'tests', 'tests'])
        self.assertEqual((self.root/'a.ts').read_text(), 'module.exports = 2;\n')
        summary = result.summary()
        self.assertTrue(summary['migration_success'])
        self.assertEqual(summary['final_repair_iterations'], 1)
        self.assertEqual(summary['final_repaired_files'], ['a.ts'])
        self.assertEqual(summary['repair_iterations'], 0)
        self.assertEqual(summary['task_usage']['calls'], 0)
        self.assertEqual(summary['final_repair_usage']['calls'], 1)
        self.assertEqual(summary['llm_calls'], 1)
        self.assertEqual(summary['input_tokens'], 10)
        end = next(e for e in self.events() if e['event'] == 'final_repair_end')
        self.assertEqual(end['outcome'], 'accepted')
        self.assertEqual(end['before']['diagnostics'][0]['code'], 'TS2322')
        self.assertEqual(end['after']['diagnostics'], [])
        prompt = self.llm.complete.call_args.args[0]
        self.assertIn('a.ts', prompt)
        self.assertNotIn('Related code', prompt)

    def test_unimproved_repairs_restored_after_two_attempts(self):
        result = self.final_run([compilation(error())] * 3)
        self.assertEqual(result.final_repair_iterations, 2)
        self.assertEqual(result.final_repaired_files, [])
        self.assertEqual((self.root/'a.ts').read_text(), 'module.exports = 1;')
        self.assertFalse(result.final_compile_ok)
        self.assertEqual(result.final_errors, 1)
        self.assertEqual(self.llm.complete.call_count, 2)
        self.assertTrue(all(e['outcome'] == 'rolled_back' for e in self.events()
                            if e['event'] == 'final_repair_end'))

    def test_new_error_rejects_patch_even_with_lower_error_count(self):
        result = self.final_run([compilation(error(), error(code='TS1000')),
                                 compilation(error(code='TS9999')), compilation(error(code='TS9999'))])
        self.assertFalse(result.final_repaired_files)
        self.assertEqual(result.final_errors, 2)
        self.assertEqual((self.root/'a.ts').read_text(), 'module.exports = 1;')

    def test_improvement_with_line_shift_is_kept_and_uses_fresh_errors(self):
        result = self.final_run([compilation(error(), error(code='TS1000')),
                                 compilation(error(code='TS1000', line=5)), compilation()])
        self.assertEqual(result.final_repair_iterations, 2)
        self.assertEqual(result.final_repaired_files, ['a.ts'])
        self.assertIn('a.ts(5,1)', self.llm.complete.call_args_list[1].args[0])
        self.assertNotIn('TS2322', self.llm.complete.call_args_list[1].args[0])

    def test_r0_skips_task_and_final_repairs(self):
        self.orch.repair = 'R0'
        self.orch.max_repairs = 0
        outcome = self.task_run([compilation(error())])
        self.assertEqual(outcome.repair_iterations, 0)
        self.assertEqual(self.llm.complete.call_count, 1)
        self.llm.reset_mock()
        result = self.final_run([compilation(error())])
        self.llm.complete.assert_not_called()
        self.assertEqual(result.final_repair_iterations, 0)

    def test_two_attempts_per_file_and_empty_response_budget(self):
        (self.root/'a.ts').write_text('unchanged a')
        self.index.files['b.js'] = SourceFile('b.js')
        self.index.order.append('b.js')
        (self.root/'b.ts').write_text('unchanged b')
        self.orch = Orchestrator(str(self.root), self.index, self.validator,
                                 build_memory('M0'), build_context('C0'), self.llm, self.trace)
        self.orch._migrate_one = Mock(side_effect=lambda f, i: FileOutcome(f, 'accepted'))
        self.llm.complete.return_value = AgentResponse('', usage=Usage(1, 1, 1))
        self.validator.compile.return_value = compilation(error(), error('b.ts'))
        result = self.orch.run()
        self.assertEqual(result.final_repair_iterations, 4)
        self.assertEqual(result.final_repair_usage.calls, 4)
        self.assertEqual(self.validator.compile.call_count, 1)
        starts = [e['file'] for e in self.events() if e['event'] == 'final_repair_start']
        self.assertEqual(starts.count('a.ts'), 2)
        self.assertEqual(starts.count('b.ts'), 2)

    def test_unmigrated_and_unsupported_files_not_targeted(self):
        (self.root/'unmigrated.ts').write_text('unchanged')
        result = self.final_run([compilation(error('unmigrated.ts'), error('other/a.ts'), error('a.js'))])
        self.llm.complete.assert_not_called()
        self.assertEqual(result.final_errors, 3)
        self.assertEqual((self.root/'unmigrated.ts').read_text(), 'unchanged')

    def test_final_config_and_execution_failures_do_not_trigger_repair(self):
        for failure in [CompileResult(False, config_errors=['bad config']),
                        CompileResult(False, execution_failure='timeout')]:
            with self.subTest(failure=failure):
                self.llm.reset_mock()
                result = self.final_run([failure])
                self.llm.complete.assert_not_called()
                self.assertEqual(result.final_config_errors, len(failure.config_errors))
                self.assertEqual(result.final_execution_failure, failure.execution_failure)
                self.assertFalse(result.migration_success)

    def test_infrastructure_failure_in_final_repair_restores_and_stops(self):
        result = self.final_run([compilation(error()), CompileResult(False, execution_failure='timeout')])
        self.assertEqual(self.llm.complete.call_count, 1)
        self.assertEqual((self.root/'a.ts').read_text(), 'module.exports = 1;')
        self.assertEqual(result.final_execution_failure, 'timeout')
        self.assertFalse(result.final_compile_ok)
        self.validator.test.assert_called_once()

    def test_behavioral_failure_is_recorded_without_llm_repair(self):
        self.validator.test.return_value = TestResult(False, raw='stdout\nstderr failure')
        result = self.final_run([compilation()])
        self.assertFalse(result.tests_ok)
        self.assertFalse(result.migration_success)
        self.assertEqual(Path(result.final_test_output).read_text(), 'stdout\nstderr failure')
        self.llm.complete.assert_not_called()

    def test_cli_reports_failure_and_serializes_structured_usage(self):
        import run
        from codeshift.orchestrator import RunResult
        cfg = self.root/'config.json'
        cfg.write_text(json.dumps(dict(repo='test', path=str(self.root), source_dirs=[],
                                       extra_files=['a.js'], test_command='unused')))
        (self.root/'a.js').write_text('module.exports = 1;')
        result = RunResult(config={}, outcomes=[FileOutcome('a.js', 'accepted')],
                           final_compile_ok=True, tests_ok=False)
        with patch('sys.argv', ['run.py', '--config', str(cfg), '--provider', 'fake',
                               '--repair-context', 'on',
                               '--runs-dir', str(self.root/'runs')]), \
             patch('run.prepare_working_copy'), patch('run.analyze', return_value=self.index), \
             patch('run.Validator', return_value=self.validator), patch('run.Orchestrator') as orch:
            orch.return_value.run.return_value = result
            self.assertEqual(run.main(), 1)
            self.assertEqual(orch.call_args.kwargs['max_repairs'], 2)
            self.assertTrue(orch.call_args.kwargs['repair_context'])
        saved_path = next((self.root/'runs').rglob('result.json'))
        self.assertTrue(saved_path.parent.name.endswith('__repair-context-on'))
        saved = json.loads(saved_path.read_text())
        self.assertFalse(saved['summary']['migration_success'])
        self.assertIsInstance(saved['files'][0]['usage'], dict)

    def test_rejected_migration_means_unsuccessful_even_with_passing_checks(self):
        result = self.final_run([compilation()], status='rejected')
        self.assertTrue(result.tests_ok)
        self.assertTrue(result.final_compile_ok)
        self.assertFalse(result.migration_success)


if __name__ == '__main__':
    unittest.main()

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from codeshift.analyzer import RepoIndex, SourceFile
from codeshift.llm import AgentResponse, Usage, _parse
from codeshift.orchestrator import Orchestrator, FileOutcome, prepare_working_copy, _git
from codeshift.repair import dependency_context, repair_choice
from codeshift.strategies import build_context, build_memory
from codeshift.trace import Trace
from codeshift.validator import CompileResult, TestResult, TypeError_


DEP = "class NFA { out!: { accepting: boolean }; }\nexport = NFA;\n"
FIXED_DEP = ("class NFA { out!: { accepting: boolean; "
             "addTransition(symbol: string): void }; }\nexport = NFA;\n")
JS = "const NFA = require('./dep');\nmodule.exports = nfa => nfa.out.addTransition('epsilon');\n"
TS = ("import NFA = require('./dep');\nconst connect = (nfa: NFA) => "
      "nfa.out.addTransition('epsilon');\nexport = connect;\n")
DECISION = {'symbol': 'NFA', 'type': 'class with mutable State contract', 'rationale': 'Used by builders'}


def diagnostic(file='main.ts', code='TS2339', message="Property 'addTransition' does not exist on type 'State'."):
    return TypeError_(file, 1, 1, code, message)


def compile_result(*errors):
    return CompileResult(not errors, list(errors), returncode=2 if errors else 0)


def response(target='dep.ts', code=FIXED_DEP, rationale='The accepted State contract omits the builder method.'):
    raw = ('```typescript\n' + code + '\n```\n```json\n'
           + json.dumps({'repair': {'file': target, 'rationale': rationale}, 'decisions': [DECISION]})
           + '\n```')
    return _parse(raw, Usage(100, 50, 1))


class RootCauseTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        source = self.root/'source'
        source.mkdir()
        (source/'dep.js').write_text('module.exports = class NFA {};\n')
        (source/'main.js').write_text(JS)
        self.work = Path(prepare_working_copy(str(source), str(self.root/'work')))
        # Model a dependency already accepted earlier in the same migration run.
        (self.work/'dep.js').unlink()
        (self.work/'dep.ts').write_text(DEP)
        _git(['add', '-A'], str(self.work))
        _git(['-c', 'user.email=codeshift@local', '-c', 'user.name=codeshift',
              'commit', '-qm', 'accepted dependency'], str(self.work))
        self.index = RepoIndex(str(self.work), {
            'dep.js': SourceFile('dep.js', importers=['main.js']),
            'main.js': SourceFile('main.js', imports=['dep.js']),
        }, ['dep.js', 'main.js'])
        self.memory = build_memory('M2')
        self.memory.record('dep.ts', [{'symbol': 'NFA', 'type': 'old State contract'}], constraints=['keep API'])
        self.memory_before = self.memory.checkpoint()
        self.trace = Trace(str(self.root/'trace.jsonl'))
        self.addCleanup(self.trace.close)
        self.validator = Mock()
        self.validator.module_shape.return_value = {'type': 'function'}
        self.validator.test.return_value = TestResult(True)
        self.validator.compiled_files.return_value = {'main.ts', 'dep.ts'}
        self.llm = Mock(provider='anthropic', model='test', max_tokens=1000, temperature=None)
        self.orch = Orchestrator(str(self.work), self.index, self.validator, self.memory,
                                 build_context('C0'), self.llm, self.trace, repair='R2')
        self.orch.export_shapes['dep.ts'] = {'type': 'function'}
        self.orch.accepted_constraints['dep.ts'] = ['keep API']

    def run_task(self, compiles, repairs, baseline=None):
        self.validator.compile.side_effect = (
            [baseline or compile_result(), *compiles] if self.orch.repair == 'R2' else compiles)
        self.llm.complete.side_effect = [AgentResponse(TS, usage=Usage(20, 10, 1)), *repairs]
        return self.orch._migrate_one('main.js', 2)

    def events(self, name):
        return [e for e in map(json.loads, (self.root/'trace.jsonl').read_text().splitlines())
                if e['event'] == name]

    def test_shared_nfa_contract_patch_commits_with_task_and_updates_memory(self):
        out = self.run_task([compile_result(diagnostic()), compile_result()], [response()])
        self.assertEqual(out.status, 'accepted')
        self.assertEqual(out.repair_iterations, 1)
        self.assertEqual(out.usage.calls, 2)
        self.assertEqual(out.usage.input_tokens, 120)
        self.assertEqual((self.work/'dep.ts').read_text(), FIXED_DEP)
        self.assertEqual(self.memory.registry['dep.ts']['decisions'], [DECISION])
        self.assertEqual(self.memory.registry['dep.ts']['constraints'], ['keep API'])
        self.assertIn('main.ts', self.memory.registry)
        changed = subprocess.check_output(['git', 'diff-tree', '--no-commit-id', '--name-only', '-r', 'HEAD'],
                                          cwd=self.work, text=True)
        self.assertIn('dep.ts', changed)
        self.assertIn('main.ts', changed)
        context = self.events('r2_context')[0]
        self.assertEqual(context['allowed_files'], ['main.ts', 'dep.ts'])
        self.assertEqual(context['files'], ['dep.ts'])
        self.assertEqual(self.events('r2_repair_end')[0]['outcome'], 'provisional')
        self.assertEqual(self.events('r2_task_end')[0]['outcome'], 'accepted')
        self.assertEqual(self.events('model_request')[-1]['stage'], 'root_cause_repair')

    def test_dependency_convention_violation_is_repaired_before_acceptance(self):
        self.orch.module_convention = True
        invalid = FIXED_DEP.replace('export = NFA;', 'module.exports = NFA;')
        out = self.run_task(
            [compile_result(diagnostic()), compile_result(), compile_result()],
            [response(code=invalid), response()])
        self.assertEqual(out.status, 'accepted')
        self.assertEqual(out.repair_iterations, 2)
        self.assertEqual((self.work/'dep.ts').read_text(), FIXED_DEP)
        first = self.events('r2_repair_end')[0]
        self.assertFalse(first['task_ready'])
        self.assertIn('CONVENTION', [e['code'] for e in first['validation_errors']])
        self.assertIn('Module convention', self.events('model_request')[1]['prompt'])

    def test_unresolved_dependency_convention_rolls_back_task(self):
        self.orch.module_convention = True
        self.orch.max_repairs = 1
        invalid = FIXED_DEP.replace('export = NFA;', 'export default NFA;')
        out = self.run_task([compile_result(diagnostic()), compile_result()],
                            [response(code=invalid)])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertTrue((self.work/'main.js').is_file())
        self.assertEqual(self.memory.checkpoint(), self.memory_before)

    def test_partial_dependency_patch_is_restored_if_task_exhausts_budget(self):
        local = diagnostic(code='TS2322', message='Local mismatch')
        out = self.run_task([compile_result(diagnostic(), local), compile_result(local), compile_result(local)],
                            [response(), response('main.ts', TS)])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual(out.repair_iterations, 2)
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertEqual((self.work/'main.js').read_text(), JS)
        self.assertFalse((self.work/'main.ts').exists())
        self.assertEqual(self.memory.checkpoint(), self.memory_before)
        self.assertFalse(self.events('r2_memory_updated'))

    def test_fresh_source_and_pending_decisions_supplied_on_second_attempt(self):
        local = diagnostic(code='TS2322', message='Local mismatch')
        out = self.run_task([compile_result(diagnostic(), local), compile_result(local), compile_result()],
                            [response(), response('main.ts', TS)])
        self.assertEqual(out.status, 'accepted')
        self.assertEqual(out.repair_iterations, 2)
        prompt = self.llm.complete.call_args_list[-1].args[0]
        self.assertIn(FIXED_DEP, prompt)
        self.assertIn('Provisional dependency decisions', prompt)
        self.assertIn('Local mismatch', prompt)

    def test_new_error_elsewhere_blocks_task_even_when_total_decreases(self):
        old = compile_result(diagnostic(), diagnostic(code='TS2345', message='Related error'))
        new = compile_result(diagnostic('unrelated.ts', message='New unrelated error'))
        out = self.run_task([old, new, new], [response(), response()])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertTrue(all(e['outcome'] == 'provisional' for e in self.events('r2_repair_end')))
        self.assertEqual(self.events('r2_task_end')[0]['outcome'], 'rolled_back')
        # The next attempt must see the error in the unrelated file too.
        self.assertIn('New unrelated error', self.llm.complete.call_args_list[-1].args[0])

    def test_behavior_failure_blocks_task_acceptance(self):
        self.validator.test.side_effect = [TestResult(True), TestResult(False, raw='Runtime regression'),
                                           TestResult(False, raw='Runtime regression')]
        out = self.run_task([compile_result(diagnostic()), compile_result(), compile_result()],
                            [response(), response()])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)

    def test_provisional_behavior_failure_can_be_repaired_next(self):
        self.validator.test.side_effect = [TestResult(True), TestResult(False, raw='Runtime regression'),
                                           TestResult(True)]
        out = self.run_task([compile_result(diagnostic()), compile_result(), compile_result()],
                            [response(), response('main.ts', TS)])
        self.assertEqual(out.status, 'accepted')
        self.assertIn('Runtime regression', self.llm.complete.call_args_list[-1].args[0])
        self.assertEqual((self.work/'dep.ts').read_text(), FIXED_DEP)

    def test_dependency_export_change_blocks_task_acceptance(self):
        self.validator.module_shape.side_effect = lambda file: (
            {'type': 'object'} if file == 'dep.ts' else {'type': 'function'})
        out = self.run_task([compile_result(diagnostic()), compile_result(), compile_result()],
                            [response(), response()])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertTrue(any(e['code'] == 'EXPORTS' for e in self.events('r2_repair_end')[0]['validation_errors']))

    def test_provisional_export_change_can_be_fixed_within_budget(self):
        expected = {'type': 'function'}
        self.validator.module_shape.side_effect = [expected, expected, expected, {'type': 'object'},
                                                  expected, expected]
        out = self.run_task([compile_result(diagnostic()), compile_result(), compile_result()],
                            [response(), response(code=FIXED_DEP + '// fixed export shape\n')])
        self.assertEqual(out.status, 'accepted')
        self.assertIn('runtime exports', self.llm.complete.call_args_list[-1].args[0])
        self.assertEqual([e['task_ready'] for e in self.events('r2_repair_end')], [False, True])

    def test_invalid_and_outside_targets_consume_budget_without_writes(self):
        outside = self.root/'outside.ts'
        outside.write_text('do not modify')
        out = self.run_task([compile_result(diagnostic())],
                            [response('../outside.ts'), AgentResponse(TS, raw='malformed')])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual(out.repair_iterations, 2)
        self.assertEqual(self.llm.complete.call_count, 3)
        self.assertEqual(self.validator.compile.call_count, 2)  # baseline plus initial migration
        self.assertEqual(outside.read_text(), 'do not modify')
        self.assertEqual(len(self.events('r2_repair_end')), 2)

    def test_incomplete_response_rejected_and_no_progress_patch_only_provisional(self):
        empty = response()
        empty.stop_reason = 'max_tokens'
        out = self.run_task([compile_result(diagnostic()), compile_result(diagnostic())], [empty, response()])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual([e['outcome'] for e in self.events('r2_repair_end')],
                         ['invalid_response', 'provisional'])
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)

    def test_newly_exposed_errors_are_repaired_from_updated_code(self):
        initial = [diagnostic(code='TS2339', message=f'Missing transform {i}') for i in range(3)]
        exposed = [diagnostic(code='TS18046', message=f'Extra property {i} is unknown') for i in range(2)]
        snapshots = []

        def model(prompt):
            snapshots.append((self.work/'dep.ts').read_text())
            if len(snapshots) == 1:
                return AgentResponse(TS, usage=Usage(20, 10, 1))
            if len(snapshots) == 2:
                return response()
            self.assertEqual(self.memory.checkpoint(), self.memory_before)
            self.assertIn('Previous repair attempts and validation feedback', prompt)
            self.assertIn('The accepted State contract omits the builder method.', prompt)
            self.assertIn('Extra property 0 is unknown', prompt)
            self.assertIn(FIXED_DEP, prompt)
            return response('main.ts', TS)

        self.validator.compile.side_effect = [compile_result(), compile_result(*initial),
                                               compile_result(*exposed), compile_result()]
        self.llm.complete.side_effect = model
        out = self.orch._migrate_one('main.js', 2)
        self.assertEqual(out.status, 'accepted')
        self.assertEqual(out.repair_iterations, 2)
        self.assertEqual(out.usage.calls, 3)
        self.assertEqual(snapshots, [DEP, DEP, FIXED_DEP])
        self.assertEqual((self.work/'dep.ts').read_text(), FIXED_DEP)
        self.assertEqual(self.events('r2_task_end')[0]['outcome'], 'accepted')

    def test_intermediate_error_count_may_increase_then_recover(self):
        more = [diagnostic('dep.ts', code='TS18046', message=f'Newly exposed {i}') for i in range(3)]
        out = self.run_task([compile_result(diagnostic()), compile_result(*more), compile_result()],
                            [response(), response()])
        self.assertEqual(out.status, 'accepted')
        prompt = self.llm.complete.call_args_list[-1].args[0]
        self.assertIn('Newly exposed 2', prompt)
        self.assertIn(FIXED_DEP, prompt)

    def test_all_provisional_dependencies_rechecked_on_later_attempt(self):
        local = diagnostic(code='TS2322', message='Local mismatch')
        self.validator.module_shape.side_effect = lambda name: (
            {'type': 'object'} if name == 'dep.ts' else {'type': 'function'})
        out = self.run_task([compile_result(diagnostic(), local), compile_result(local), compile_result()],
                            [response(), response('main.ts', TS)])
        self.assertEqual(out.status, 'rejected')
        final_gate = self.events('r2_validation')[-1]
        self.assertEqual(final_gate['changed_dependencies'], ['dep.ts'])
        self.assertEqual(final_gate['validation_errors'][0]['code'], 'EXPORTS')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)

    def test_existing_unrelated_baseline_error_does_not_block_task(self):
        existing = compile_result(diagnostic('unrelated.ts', message='Existing problem'))
        out = self.run_task([existing], [], baseline=existing)
        self.assertEqual(out.status, 'accepted')
        self.assertEqual(out.repair_iterations, 0)
        self.assertEqual(self.events('r2_validation')[0]['new_repository_errors'], 0)

    def test_edited_dependency_must_be_clean_even_for_preexisting_diagnostic(self):
        existing = diagnostic('dep.ts', code='TS2322', message='Preexisting dependency error')
        out = self.run_task([compile_result(diagnostic(), existing), compile_result(existing),
                             compile_result(existing)], [response(), response('main.ts', TS)],
                            baseline=compile_result(existing))
        self.assertEqual(out.status, 'rejected')
        final_gate = self.events('r2_validation')[-1]
        self.assertEqual(final_gate['new_repository_errors'], 0)
        self.assertEqual(final_gate['validation_errors'][0]['file'], 'dep.ts')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)

    def test_new_unrelated_error_blocks_acceptance_without_repairs(self):
        self.orch.max_repairs = 0
        out = self.run_task([compile_result(diagnostic('unrelated.ts', message='New problem'))], [])
        self.assertEqual(out.status, 'rejected')
        self.assertEqual(self.events('r2_validation')[0]['new_repository_errors'], 1)
        self.assertFalse((self.work/'main.ts').exists())

    def test_baseline_infrastructure_failure_aborts_before_model_call(self):
        with self.assertRaisesRegex(RuntimeError, 'infrastructure/configuration'):
            self.run_task([], [], baseline=CompileResult(False, execution_failure='Compiler unavailable'))
        self.llm.complete.assert_not_called()
        self.assertEqual((self.work/'main.js').read_text(), JS)

    def test_execution_failure_restores_dependency_task_and_memory_then_aborts(self):
        with self.assertRaisesRegex(RuntimeError, 'infrastructure/configuration'):
            self.run_task([compile_result(diagnostic()), CompileResult(False, execution_failure='timeout')],
                          [response()])
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertEqual((self.work/'main.js').read_text(), JS)
        self.assertEqual(self.memory.checkpoint(), self.memory_before)

    def test_model_failure_after_provisional_patch_restores_everything(self):
        local = diagnostic(code='TS2322', message='Local mismatch')
        with self.assertRaisesRegex(RuntimeError, 'Model unavailable'):
            self.run_task([compile_result(diagnostic(), local), compile_result(local)],
                          [response(), RuntimeError('Model unavailable')])
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertEqual((self.work/'main.js').read_text(), JS)
        self.assertFalse((self.work/'main.ts').exists())
        self.assertEqual(self.memory.checkpoint(), self.memory_before)

    def test_r1_still_repairs_current_file_without_r2_metadata(self):
        self.orch.repair = 'R1'
        out = self.run_task([compile_result(diagnostic()), compile_result()], [AgentResponse(TS)])
        self.assertEqual(out.status, 'accepted')
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertFalse(self.events('r2_context'))
        self.assertEqual(self.events('model_request')[-1]['stage'], 'task_repair')

    def test_failed_checkpoint_restores_staged_patch_and_memory(self):
        real_git = _git

        def fail_commit(args, cwd):
            if 'commit' in args:
                raise RuntimeError('Simulated checkpoint failure')
            return real_git(args, cwd)

        with patch('codeshift.orchestrator._git', side_effect=fail_commit):
            with self.assertRaisesRegex(RuntimeError, 'checkpoint failure'):
                self.run_task([compile_result(diagnostic()), compile_result()], [response()])
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertEqual((self.work/'main.js').read_text(), JS)
        self.assertFalse((self.work/'main.ts').exists())
        self.assertEqual(self.memory.checkpoint(), self.memory_before)
        self.assertEqual(subprocess.check_output(['git', 'status', '--porcelain'], cwd=self.work), b'')

    def test_unaccepted_dependency_is_readonly_and_r0_has_no_repair_calls(self):
        self.orch.export_shapes.clear()
        out = self.run_task([compile_result(diagnostic())], [response(), response()])
        self.assertEqual(out.status, 'rejected')
        self.assertTrue(all(e['outcome'] == 'invalid_response' for e in self.events('r2_repair_end')))
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.orch.repair = 'R0'
        self.orch.max_repairs = 0
        out = self.run_task([compile_result(diagnostic())], [])
        self.assertEqual(out.repair_iterations, 0)
        self.assertEqual(self.llm.complete.call_count, 4)  # prior three calls plus migration only

    def test_current_file_remains_editable_with_zero_dependency_budget(self):
        self.orch.context_budget = 0
        out = self.run_task([compile_result(diagnostic()), compile_result()], [response('main.ts', TS)])
        self.assertEqual(out.status, 'accepted')
        self.assertEqual(self.events('r2_context')[0]['allowed_files'], ['main.ts'])
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)

    def test_r2_uses_same_final_fallback_as_r1(self):
        (self.work/'main.ts').write_text(TS)
        self.orch._migrate_one = Mock(side_effect=lambda file, i: FileOutcome(file, 'accepted'))
        self.validator.compile.side_effect = [compile_result(diagnostic()), compile_result()]
        self.llm.complete.return_value = AgentResponse(TS, usage=Usage(10, 5, 1))
        result = self.orch.run()
        self.assertEqual(result.final_repair_iterations, 1)
        self.assertTrue(result.final_compile_ok)
        self.assertEqual(self.events('model_request')[-1]['stage'], 'final_repair')

    def test_r2_final_repair_preserves_dependency_module_convention(self):
        self.orch.module_convention = True
        (self.work/'main.ts').write_text(TS)
        self.orch._migrate_one = Mock(side_effect=lambda file, i: FileOutcome(file, 'accepted'))
        self.validator.compile.side_effect = [compile_result(diagnostic('dep.ts')),
                                              compile_result(), compile_result()]
        self.llm.complete.return_value = AgentResponse(
            FIXED_DEP.replace('export = NFA;', 'module.exports = NFA;'), usage=Usage(10, 5, 1))
        result = self.orch.run()
        self.assertEqual(result.final_repair_iterations, 2)
        self.assertEqual(result.final_repaired_files, [])
        self.assertEqual((self.work/'dep.ts').read_text(), DEP)
        self.assertIn('Module convention', self.events('model_request')[0]['prompt'])
        self.assertTrue(result.config['module_convention'])

    def test_cli_enables_r2_and_keeps_default_r1_with_offline_provider(self):
        import run
        source = self.root/'source'
        config = self.root/'config.json'
        config.write_text(json.dumps({'repo': 'fixture', 'path': str(source), 'source_dirs': [],
                                      'extra_files': ['dep.js', 'main.js'], 'test_command': 'unused'}))
        self.validator.compile.return_value = compile_result()
        for repair in ['R2', None]:
            argv = ['run.py', '--config', str(config), '--provider', 'fake',
                    '--planner', 'off', '--runs-dir', str(self.root/'runs'), '--seed-label', 'cli-check']
            if repair:
                argv += ['--repair', repair]
            with patch('sys.argv', argv), patch('run.Validator', return_value=self.validator), \
                 patch('run.environment', return_value={}):
                self.assertEqual(run.main(), 0)
            result = self.root/'runs'/f'fixture__M0-C0-{repair or "R1"}__cli-check'/'result.json'
            summary = json.loads(result.read_text())['summary']
            self.assertEqual(summary['config']['repair'], repair or 'R1')
            if repair == 'R2':
                self.assertEqual(summary['config']['r2_acceptance_policy'], 'task_boundary')
            else:
                self.assertNotIn('r2_acceptance_policy', summary['config'])
            self.assertTrue(summary['migration_success'])


class RepairContextTests(unittest.TestCase):
    def test_context_budget_readonly_status_and_no_transitive_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ['dep.ts', 'readonly.js', 'indirect.ts']:
                (root/name).write_text('export const value = 1;\n')
            index = RepoIndex(tmp, {'main.js': SourceFile('main.js', imports=['readonly.js', 'dep.js']),
                                    'dep.js': SourceFile('dep.js', imports=['indirect.js'])}, [])
            context = dependency_context(index, 'main.js', {'dep.ts'}, [], 1000)
            self.assertEqual(set(context.files), {'dep.ts', 'readonly.js'})
            self.assertEqual(set(context.allowed), {'main.ts', 'dep.ts'})
            self.assertNotIn('indirect.ts', context.text)
            empty = dependency_context(index, 'main.js', {'dep.ts'}, [], 0)
            self.assertEqual(empty.allowed, ['main.ts'])
            self.assertEqual(empty.text, '')
            self.assertEqual(len(empty.omitted), 2)

    def test_symlink_outside_worktree_is_not_supplied_or_editable(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'work'
            root.mkdir()
            outside = Path(tmp)/'outside.ts'
            outside.write_text('secret outside source')
            (root/'dep.ts').symlink_to(outside)
            index = RepoIndex(str(root), {'main.js': SourceFile('main.js', imports=['dep.js'])}, [])
            context = dependency_context(index, 'main.js', {'dep.ts'}, [], 1000)
            self.assertEqual(context.files, [])
            self.assertEqual(context.allowed, ['main.ts'])

    def test_response_requires_explicit_allowed_target_and_diagnosis(self):
        with self.assertRaises(ValueError):
            repair_choice(response('../outside.ts').raw, ['main.ts'])
        with self.assertRaises(ValueError):
            repair_choice(response('main.ts', rationale='').raw, ['main.ts'])
        self.assertEqual(repair_choice(response().raw, ['dep.ts'])[0], 'dep.ts')


if __name__ == '__main__':
    unittest.main()

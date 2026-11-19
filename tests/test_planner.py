import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from codeshift.analyzer import RepoIndex, SourceFile
from codeshift.llm import AgentResponse, LLMClient, Usage
from codeshift.planner import MigrationTask, MigrationPlan, plan_migration, validate_plan
import run
from codeshift.validator import CompileResult, TestResult

def make_index(root='.'):
    return RepoIndex(root, {'a.js': SourceFile('a.js'),
                            'b.js': SourceFile('b.js', imports=['a.js'], exports=['b'])},
                     ['a.js', 'b.js'])


def task(file):
    return {'file': file, 'constraints': ['Preserve CommonJS'], 'rationale': 'Shared type first'}


class PlannerTests(unittest.TestCase):
    def test_off_preserves_order_without_client(self):
        with patch('codeshift.planner.LLMClient') as client:
            result = plan_migration(make_index())
        client.assert_not_called()
        self.assertEqual([t.file for t in result.plan.tasks], ['a.js', 'b.js'])
        self.assertIsInstance(result.plan, MigrationPlan)
        self.assertEqual([t.rationale for t in result.plan.tasks], ['Analyzer-derived order'] * 2)
        self.assertEqual(result.usage.calls, 0)
        self.assertTrue(all(t.constraints == [] for t in result.plan.tasks))

    def test_on_uses_analysis_and_preserves_generated_order(self):
        client = Mock()
        client.complete.return_value = AgentResponse('', usage=Usage(100, 50, 1),
                                                     raw=json.dumps({'tasks': [task('b.js'), task('a.js')]}))
        result = plan_migration(make_index(), 'on', client=client)
        self.assertEqual([t.file for t in result.plan.tasks], ['b.js', 'a.js'])
        self.assertIsInstance(result.plan, MigrationPlan)
        serialized = result.to_dict()['plan']
        self.assertEqual(validate_plan(serialized, make_index()), result.plan)
        self.assertEqual(result.usage.input_tokens, 100)
        prompt = json.loads(client.complete.call_args.args[0])
        self.assertEqual(prompt['deterministic_order'], ['a.js', 'b.js'])
        self.assertEqual(prompt['files'][1]['exports'], ['b'])
        self.assertEqual(prompt['files'][1]['imports'], ['a.js'])

    def test_rejects_invalid_plans_and_keeps_usage(self):
        responses = ['bad json', '[]', json.dumps({'tasks': [task('a.js')]}),
                     json.dumps({'tasks': [task('a.js'), task('a.js')]}),
                     json.dumps({'tasks': [task('a.js'), task('unknown.js')]}),
                     json.dumps({'tasks': [dict(task('a.js'), constraints='bad'), task('b.js')]})]
        for raw in responses:
            client = Mock()
            client.complete.return_value = AgentResponse('', usage=Usage(10, 20, 1), raw=raw)
            with self.subTest(raw=raw), self.assertRaises(ValueError) as error:
                plan_migration(make_index(), 'on', client=client)
            self.assertEqual(error.exception.planner_result.usage.calls, 1)

    def test_shared_client_custom_prompt_and_default_are_independent(self):
        client = LLMClient('fake')
        client.provider = 'anthropic'
        client._client = MagicMock()
        client._client.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = SimpleNamespace(
            content=[SimpleNamespace(type='text', text='{"tasks": []}')],
            usage=SimpleNamespace(input_tokens=3, output_tokens=4))
        response = client.complete('metadata', system_prompt='planner system')
        self.assertEqual(response.raw, '{"tasks": []}')
        self.assertEqual(client._client.messages.stream.call_args.kwargs['system'], 'planner system')
        client.complete('migrate')
        self.assertIn('You migrate JavaScript', client._client.messages.stream.call_args.kwargs['system'])

    def test_output_limit_preserves_usage_and_rejects_partial_response(self):
        client = LLMClient("fake")
        client.provider = "anthropic"
        client._client = MagicMock()
        raw = "```typescript\nexport const x = 1;\n```\n```json\n{"
        client._client.messages.stream.return_value.__enter__.return_value.get_final_message.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text=raw)],
            usage=SimpleNamespace(input_tokens=100, output_tokens=16_000),
            stop_reason="max_tokens", model="claude-haiku-5-5")
        result = client.complete("repair")
        self.assertEqual(result.stop_reason, "max_tokens")
        self.assertEqual(result.raw, raw)
        self.assertEqual(result.code, "")
        self.assertEqual(result.usage.output_tokens, 16_000)

    def test_planner_only_no_working_copy_validator_or_migration_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/'a.js').write_text('module.exports = 1;')
            cfg = root/'config.json'
            cfg.write_text(json.dumps(dict(repo='test', path=tmp, source_dirs=[], extra_files=['a.js'])))
            for mode in ('off', 'on'):
                with patch('sys.argv', ['run.py', '--config', str(cfg), '--planner', mode,
                                         '--planner-only', '--runs-dir', str(root/'runs')]), \
                     patch('run.prepare_working_copy') as copy, patch('run.Validator') as validator, \
                     patch('run.LLMClient') as migration, patch('codeshift.planner.LLMClient') as planner:
                    planner.return_value.complete.return_value = AgentResponse('', usage=Usage(4, 5, 1),
                        raw=json.dumps({'tasks': [task('a.js')]}))
                    self.assertEqual(run.main(), 0)
                    copy.assert_not_called()
                    validator.assert_not_called()
                    migration.assert_not_called()
                    self.assertEqual(planner.call_count, int(mode == 'on'))
            self.assertEqual((root/'a.js').read_text(), 'module.exports = 1;')
            plans = list((root/'runs').rglob('plan.json'))
            self.assertEqual(len(plans), 2)
            self.assertEqual({json.loads(p.read_text())['mode'] for p in plans}, {'on', 'off'})

    def test_default_off_fake_pipeline_accepts_files_and_keeps_original(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root/'source'
            source.mkdir()
            (source/'a.js').write_text('module.exports = 1;')
            cfg = root/'config.json'
            cfg.write_text(json.dumps(dict(repo='smoke', path=str(source), source_dirs=[],
                                          extra_files=['a.js'], test_command='unused')))
            with patch('sys.argv', ['run.py', '--config', str(cfg), '--provider', 'fake',
                                    '--no-strict', '--runs-dir', str(root/'runs')]), \
                 patch('run.Validator') as validator, patch('codeshift.planner.LLMClient') as planner:
                validator.return_value.compiled_files.return_value = {"a.ts"}
                validator.return_value.test.return_value = TestResult(ok=True)
                validator.return_value.compile.return_value = CompileResult(ok=True)
                self.assertEqual(run.main(), 0)
                planner.assert_not_called()
            artifact = json.loads(next((root/'runs').rglob('result.json')).read_text())
            self.assertEqual(artifact['summary']['files_accepted'], 1)
            self.assertFalse(artifact['summary']['config']['repair_context'])
            self.assertEqual(artifact['summary']['planner']['usage']['calls'], 0)
            self.assertTrue((source/'a.js').exists())
            self.assertTrue(next((root/'runs').rglob('a.ts')).exists())

    def test_orchestrator_order_and_prompt_constraints(self):
        from codeshift.orchestrator import Orchestrator, FileOutcome
        from codeshift.strategies import build_memory, build_context
        with tempfile.TemporaryDirectory() as tmp:
            idx = make_index(tmp)
            for file in idx.files:
                (Path(tmp)/file).write_text('module.exports = 1;')
            validator = Mock()
            validator.compiled_files.return_value = {"a.ts", "b.ts"}
            validator.compile.return_value = CompileResult(ok=True)
            validator.test.return_value = TestResult(ok=True)
            llm = Mock(model='fake', provider='fake')
            llm.complete.return_value = AgentResponse('')
            tasks = [MigrationTask(**task('b.js')), MigrationTask(**task('a.js'))]
            orch = Orchestrator(tmp, idx, validator, build_memory('M0'), build_context('C0'),
                                llm, Mock(path=str(Path(tmp)/"trace.jsonl")), plan=MigrationPlan(tasks))
            orch._rollback = Mock(side_effect=lambda out, snap: out)
            result = orch.run()
            self.assertEqual([o.rel_path for o in result.outcomes], ['b.js', 'a.js'])
            self.assertIn('Preserve CommonJS', llm.complete.call_args_list[0].args[0])
            self.assertEqual(idx.order, ['a.js', 'b.js'])
            orch = Orchestrator(tmp, idx, validator, build_memory('M0'), build_context('C0'), llm, Mock(path=str(Path(tmp)/'trace.jsonl')))
            orch._migrate_one = Mock(side_effect=lambda f, i: FileOutcome(f, 'accepted'))
            result = orch.run()
            self.assertEqual([o.rel_path for o in result.outcomes], idx.order)
            self.assertEqual(orch.task_constraints, {'a.js': [], 'b.js': []})


if __name__ == '__main__':
    unittest.main()

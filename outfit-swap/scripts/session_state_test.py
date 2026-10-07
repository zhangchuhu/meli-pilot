"""Real durable request transitions, migration, and transaction concurrency."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent))
import task_state
from generation_capabilities import GenerationCapabilities
D = 'a' * 64
E = 'b' * 64


class SessionStateTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(hasattr(task_state, 'create_external_request'), 'durable request transitions missing')
        self.state = task_state.new_state(record_id='record', run_id='run', source_tokens=['s1'], target_tokens=['target'], started_at='now')
        self.binding = {'target_token': 'target', 'source_tokens': ['s1'], 'input_digest': D,
                        'plan_digest': E, 'target_sha256': D}
        self.caps = GenerationCapabilities('codex.imagegen', True, 3, 'target_composition', None,
                                           'local_file', False, 'session-tool-v1', 'tool description', None)

    def create(self, request_id='r1', kind='select_references', binding=None, payload=None, capabilities=None):
        return task_state.create_external_request(self.state, target_token='target', request_id=request_id,
            kind=kind, binding=binding or self.binding, payload=payload or {'data': 'evidence'},
            updated_at='now', capabilities=capabilities)

    def dispatch(self, request_id='r1'):
        return task_state.dispatch_external_request(self.state, target_token='target', request_id=request_id, updated_at='later')

    def submit(self, result=None, request_id='r1', binding=None):
        return task_state.submit_external_result(self.state, target_token='target', request_id=request_id,
            binding=binding or self.binding, result=result or {'validated': True}, updated_at='done')

    def generate(self, request_id='r1', caps=None):
        return self.create(request_id, 'generate_candidate', payload={
            'classification': 'front', 'reference_tokens': ['s1'], 'prompt': 'Replace clothing.'},
            capabilities=caps or self.caps)

    def test_request_and_dispatch_replay_do_not_charge_analysis_or_generation_twice(self):
        self.create()
        self.assertEqual(self.create()['request_id'], 'r1')
        self.assertTrue(self.dispatch()['should_invoke'])
        self.assertFalse(self.dispatch()['should_invoke'])
        self.submit()
        self.assertEqual(self.state['targets']['target']['attempts'], 0)
        self.generate('generation')
        self.assertEqual(self.state['targets']['target']['attempts'], 0)
        self.assertTrue(self.dispatch('generation')['should_invoke'])
        self.assertFalse(self.dispatch('generation')['should_invoke'])
        target = self.state['targets']['target']
        self.assertEqual(target['attempts'], 1)
        self.assertEqual(len(target['attempt_history']), 1)
        self.assertIsNone(target['attempt_history'][0]['model'])
        self.assertEqual(target['attempt_history'][0]['backend_id'], 'codex.imagegen')
        self.assertEqual(target['session']['metrics']['generation_requests'], 1)
        self.assertEqual(target['session']['metrics']['ark_calls'], 0)
        self.assertEqual(target['session']['metrics']['model_calls'], 'unavailable')

    def test_result_replay_is_idempotent_but_conflicts_and_stale_submits_are_rejected(self):
        self.create()
        self.dispatch()
        self.submit()
        original = copy.deepcopy(self.state)
        self.submit()
        self.assertEqual(self.state, original)
        with self.assertRaises(task_state.TaskStateError):
            self.submit({'validated': False})
        with self.assertRaises(task_state.TaskStateError):
            self.submit(binding={**self.binding, 'input_digest': E})
        with self.assertRaises(task_state.TaskStateError):
            self.submit(request_id='unknown')
        self.state['source_tokens'] = ['other']
        with self.assertRaises(task_state.TaskStateError):
            self.submit()

    def test_request_ids_are_immutable_and_only_one_external_action_is_active(self):
        self.create()
        original = copy.deepcopy(self.state)
        for kwargs in ({'payload': {'changed': True}}, {'request_id': 'other'},
                       {'binding': {**self.binding, 'source_tokens': ['other']}}):
            with self.subTest(kwargs=kwargs), self.assertRaises(task_state.TaskStateError):
                self.create(**kwargs)
            self.assertEqual(self.state, original)

    def test_submit_requires_dispatch_except_explicit_result_import_after_unknown(self):
        self.create()
        with self.assertRaises(task_state.TaskStateError):
            self.submit()
        self.generate_conflict_if_active()

    def generate_conflict_if_active(self):
        with self.assertRaises(task_state.TaskStateError):
            self.generate('g')

    def test_unknown_generation_survives_reload_and_reconcile_without_retry(self):
        self.generate()
        self.dispatch()
        task_state.mark_external_unknown(self.state, target_token='target', request_id='r1', updated_at='unknown')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            task_state.save_state(path, self.state)
            self.state = task_state.load_state(path)
        task_state.reconcile(self.state, source_tokens=['s1'], target_tokens=['target'], outputs=[],
                             run_id='resumed', started_at='now', updated_at='now')
        self.assertEqual(self.state['targets']['target']['status'], 'running')
        self.assertEqual(self.state['targets']['target']['attempts'], 1)
        self.assertFalse(self.dispatch()['should_invoke'])
        with self.assertRaises(task_state.TaskStateError):
            self.generate('second')
        with self.assertRaises(task_state.TaskStateError):
            task_state.prepare_retry(self.state, updated_at='now')
        self.submit({'outcome': 'success', 'artifact': {'path': '/tmp/candidate.png', 'sha256': D}})
        self.assertEqual(self.state['targets']['target']['session']['metrics']['generation_successes'], 1)

    def test_confirmed_failures_charge_only_three_generation_calls(self):
        for number in range(1, 4):
            request_id = f'g{number}'
            self.generate(request_id)
            self.dispatch(request_id)
            self.submit({'outcome': 'failed', 'error': 'generation failed'}, request_id)
        self.assertEqual(self.state['targets']['target']['status'], 'failed')
        self.assertEqual(self.state['targets']['target']['attempts'], 3)
        with self.assertRaises(task_state.TaskStateError):
            self.generate('g4')
        self.assertEqual(len(self.state['targets']['target']['session']['requests']), 3)

    def test_backend_and_capabilities_are_fixed_for_generation_cycle(self):
        self.generate()
        self.dispatch()
        self.submit({'outcome': 'failed', 'error': 'failed'})
        caps = GenerationCapabilities(**{**self.caps.to_dict(), 'backend_id': 'openclaw.edit'})
        with self.assertRaisesRegex(task_state.TaskStateError, 'capabilit|backend'):
            self.generate('changed', caps)
        self.assertEqual(self.state['targets']['target']['attempts'], 1)

    def test_structural_corrections_are_bounded_and_persisted(self):
        self.create()
        self.dispatch()
        for number in range(3):
            task_state.record_external_error(self.state, target_token='target', request_id='r1', error='bad schema', updated_at='now')
        request = self.state['targets']['target']['session']['requests'][0]
        self.assertEqual(request['corrections'], 2)
        self.assertEqual(request['status'], 'waiting')
        self.assertEqual(len(request['correction_errors']), 3)
        with self.assertRaises(task_state.TaskStateError):
            task_state.record_external_error(self.state, target_token='target', request_id='r1', error='fourth', updated_at='now')
        self.submit()
        with self.assertRaises(task_state.TaskStateError):
            task_state.record_external_error(self.state, target_token='target', request_id='r1', error='overwrite', updated_at='now')
        self.assertEqual(self.state['targets']['target']['attempts'], 0)

    def test_review_and_inventory_rounds_cannot_reset_on_restart(self):
        for number in range(1, 4):
            kind = 'review_candidate' if number < 3 else 'adjudicate_qc'
            binding = {**self.binding, 'candidate_sha256': D, 'review_round': number}
            self.create(f'qc{number}', kind, binding=binding)
            self.dispatch(f'qc{number}')
            self.submit(request_id=f'qc{number}', binding=binding)
        with self.assertRaises(task_state.TaskStateError):
            self.create('qc4', 'review_candidate', binding={**self.binding, 'candidate_sha256': D, 'review_round': 4})
        for number in range(1, 4):
            kind = 'read_inventory' if number < 3 else 'adjudicate_inventory'
            self.create(f'inv{number}', kind, payload={'reading_round': number})
            self.dispatch(f'inv{number}')
            self.submit(request_id=f'inv{number}')
        with self.assertRaises(task_state.TaskStateError):
            self.create('inv4', 'read_inventory', payload={'reading_round': 1})
        self.assertEqual(len(self.state['targets']['target']['session']['inventory_readings']), 3)

    def test_v4_migration_preserves_plans_reports_and_unknown_provenance(self):
        legacy = copy.deepcopy(self.state)
        legacy['schema_version'] = 4
        legacy.pop('state_revision')
        target = legacy['targets']['target']
        target.pop('session')
        target['target_plan'] = {'schema_version': 2, 'historical': 'unchanged'}
        target['qc_reports'] = [{'attempt': 1, 'artifact_sha256': D},
                                {'attempt': 2, 'artifact_sha256': E, 'source': 'ark'}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            path.write_text(json.dumps(legacy))
            migrated = task_state.load_state(path)
        self.assertEqual(migrated['schema_version'], 5)
        current = migrated['targets']['target']
        self.assertEqual(current['target_plan'], target['target_plan'])
        self.assertEqual(current['qc_reports'], target['qc_reports'])
        self.assertEqual(current['session']['qc_sources'], ['legacy_unknown', 'ark'])

    def test_corrupt_persisted_journal_digest_is_rejected(self):
        self.create()
        self.state['targets']['target']['session']['requests'][0]['payload']['data'] = 'corrupt'
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(task_state.TaskStateError):
                task_state.save_state(Path(directory) / 'state.json', self.state)

    def test_retry_preserves_journal_history_but_starts_new_capability_cycle(self):
        self.generate()
        self.dispatch()
        self.submit({'outcome': 'failed', 'error': 'failed'})
        task_state.prepare_retry(self.state, updated_at='retry')
        self.assertEqual(len(self.state['targets']['target']['session']['requests']), 1)
        self.assertEqual(self.state['targets']['target']['session']['cycle'], 2)
        caps = GenerationCapabilities(**{**self.caps.to_dict(), 'backend_id': 'openclaw.edit'})
        self.generate('new-cycle', caps)
        self.dispatch('new-cycle')
        self.assertEqual(self.state['targets']['target']['attempts'], 1)

    def test_persisted_attempt_capability_and_metric_corruption_are_rejected(self):
        self.generate()
        self.dispatch()
        original = copy.deepcopy(self.state)
        self.state['targets']['target']['attempt_history'][0]['capabilities']['backend_id'] = 'fake'
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(task_state.TaskStateError):
                task_state.save_state(Path(directory) / 'state.json', self.state)
            self.state = original
            self.state['targets']['target']['session']['metrics']['generation_requests'] = 0
            with self.assertRaises(task_state.TaskStateError):
                task_state.save_state(Path(directory) / 'state.json', self.state)

    def test_unknown_import_records_provenance_and_duplicate_unknown_is_idempotent(self):
        self.generate()
        self.dispatch()
        task_state.mark_external_unknown(self.state, target_token='target', request_id='r1', updated_at='unknown')
        original = copy.deepcopy(self.state)
        task_state.mark_external_unknown(self.state, target_token='target', request_id='r1', updated_at='later')
        self.assertEqual(self.state, original)
        request = self.submit({'outcome': 'success', 'artifact': {'path': '/tmp/candidate.png', 'sha256': D}})
        self.assertIn('result_import', request, 'unknown result imports require durable provenance')
        self.assertEqual(request['result_import'], {'imported_at': 'done', 'from_unknown': True})

    def test_json_type_changes_are_conflicting_replays(self):
        self.create(payload={'value': True})
        with self.assertRaises(task_state.TaskStateError):
            self.create(payload={'value': 1})
        self.dispatch()
        self.submit({'value': True})
        with self.assertRaises(task_state.TaskStateError):
            self.submit({'value': 1})

    def test_reconcile_cannot_discard_unresolved_generation_after_input_changes(self):
        initial = copy.deepcopy(self.state)
        for unknown in (False, True):
            for sources, targets in ((['changed'], ['target']), (['s1'], ['replacement'])):
                with self.subTest(unknown=unknown, sources=sources, targets=targets):
                    self.state = copy.deepcopy(initial)
                    self.generate()
                    self.dispatch()
                    if unknown:
                        task_state.mark_external_unknown(self.state, target_token='target', request_id='r1', updated_at='unknown')
                    original = copy.deepcopy(self.state)
                    with self.assertRaisesRegex(task_state.TaskStateError, 'unresolved generation'):
                        task_state.reconcile(self.state, source_tokens=sources, target_tokens=targets,
                            outputs=[], run_id='changed', started_at='now', updated_at='now')
                    self.assertEqual(self.state, original)
                    with self.assertRaises(task_state.TaskStateError):
                        self.generate('unapproved-second-call')
                    self.assertFalse(self.dispatch()['should_invoke'])
                    self.assertEqual(self.state['targets']['target']['attempts'], 1)

    def test_reconcile_error_preserves_unresolved_generation_for_source_and_target_errors(self):
        initial = copy.deepcopy(self.state)
        cases = ((['changed'], ['target'], 'corrupt-source'),
                 ([], ['target'], 'missing-source'),
                 (['s1'], [], 'missing-target'),
                 (['s1'], ['target'], 'corrupt-target'))
        for unknown in (False, True):
            for sources, targets, code in cases:
                with self.subTest(unknown=unknown, code=code):
                    self.state = copy.deepcopy(initial)
                    self.generate()
                    self.dispatch()
                    if unknown:
                        task_state.mark_external_unknown(self.state, target_token='target', request_id='r1', updated_at='unknown')
                    original = copy.deepcopy(self.state)
                    with self.assertRaisesRegex(task_state.TaskStateError, 'unresolved generation'):
                        task_state.reconcile_error(self.state, source_tokens=sources, target_tokens=targets,
                            outputs=[], run_id='error-run', started_at='now', code=code,
                            error='invalid attachment', updated_at='now')
                    self.assertEqual(self.state, original)
                    self.assertFalse(self.dispatch()['should_invoke'])
                    self.assertEqual(self.state['targets']['target']['session']['cycle'], 1)

    def test_original_unknown_request_can_resolve_before_input_reconciliation(self):
        self.generate()
        self.dispatch()
        task_state.mark_external_unknown(self.state, target_token='target', request_id='r1', updated_at='unknown')
        with self.assertRaises(task_state.TaskStateError):
            task_state.reconcile(self.state, source_tokens=['changed'], target_tokens=['target'],
                outputs=[], run_id='changed', started_at='now', updated_at='now')
        self.submit({'outcome': 'failed', 'error': 'confirmed prior generation failure'})
        task_state.reconcile(self.state, source_tokens=['changed'], target_tokens=['target'],
            outputs=[], run_id='changed', started_at='now', updated_at='now')
        target = self.state['targets']['target']
        self.assertEqual(target['session']['cycle'], 2)
        self.assertEqual(target['session']['requests'][0]['status'], 'resolved')
        self.assertEqual(target['session']['requests'][0]['result']['outcome'], 'failed')
        self.assertEqual(target['session']['metrics']['generation_requests'], 1)

    def test_transaction_persists_revision_rolls_back_and_times_out_busy_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'state.json'
            task_state.save_state(path, self.state)
            with task_state.state_transaction(path) as state:
                state['targets']['target']['error'] = 'checkpoint'
            self.assertEqual(task_state.load_state(path)['state_revision'], 1)
            try:
                with task_state.state_transaction(path) as state:
                    state['targets']['target']['error'] = 'must rollback'
                    raise RuntimeError('rollback')
            except RuntimeError:
                pass
            self.assertEqual(task_state.load_state(path)['targets']['target']['error'], 'checkpoint')
            with task_state.state_transaction(path):
                code = "import task_state; from pathlib import Path; import sys\ntry:\n with task_state.state_transaction(Path(sys.argv[1]), timeout_seconds=.05): pass\nexcept task_state.TaskStateError:\n sys.exit(3)"
                result = subprocess.run([sys.executable, '-c', code, str(path)], cwd=Path(__file__).parent,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, 3, result.stderr)
            with task_state.state_transaction(path):
                pass
            self.assertEqual(task_state.load_state(path)['state_revision'], 1)

"""Offline durable host protocol tests; all pixels/state are real local artifacts."""
import copy
import hashlib
import importlib
import json
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from scripts import task_state
from scripts.lark_runner import RecordPage
from scripts.production_runtime_test import _write_png, _table_schema
from scripts.session_protocol_test import qc
try:
    from scripts import session_runner as runner
except ImportError:
    runner = None

URL = 'https://example.invalid/base/app_exact?table=tbl_exact&view=vew_exact'
CAPS = {'host': 'codex', 'visual_model': {'provider': 'openai', 'model': 'codex', 'provenance': 'host runtime'},
        'generation': {'backend_id': 'codex.imagegen', 'supports_edit': True,
        'max_input_images': None, 'size_mode': 'target_composition', 'timeout_seconds': None,
        'result_delivery': 'local_file', 'supports_query': False, 'version': 'session schema 2026-10-07',
        'provenance': 'installed image_gen tool description', 'model': None}}

class BaseTransport:
    def __init__(self, run_dir, image):
        self.run_dir = run_dir
        self.image = image
        self.outputs = []
        self.detail = ''
        self.status = ['未开始']
        self.downloads = []
        self.fail_detail = False
        self.records = [{'record_id': 'rec_1', 'fields': {'原图': [{'file_token': 'source_1', 'name': 'source.png'}],
                '爆款图': [{'file_token': 'target_1', 'name': 'target.png'}], '输出图': [], '任务状态': ['未开始'], '处理明细': ''}}]
    def resolve_base(self, url):
        return {'data': {'base_token':'app_exact', 'table_id':'tbl_exact', 'view_id':'vew_exact'}}
    def list_fields(self, **kw):
        return {'items': [{'name': f.name, 'field_id': f.field_id, 'type': {'attachment':'attachment', 'text':'text', 'single_select':'single_select'}[f.kind],
                           **({'options': list(f.options)} if f.options else {})} for f in _table_schema().fields], 'has_more': False}
    def list_records_page(self, **kw):
        p = self.run_dir / kw['output']
        records=copy.deepcopy(self.records)
        for r in records:
            if r['record_id']=='rec_1':r['fields'].update({'输出图':self.outputs,'任务状态':self.status,'处理明细':self.detail})
        p.write_text(''.join(json.dumps(r)+'\n' for r in records))
        return RecordPage(p, len(self.records), False)
    def register_record(self, *args): pass
    def download_attachment(self, **kw):
        self.downloads.append(kw['token'])
        shutil.copyfile(self.image, kw['output'])
    def upload_attachment(self, **kw):
        entry = {'file_token': f'uploaded_{len(self.outputs)+1}', 'name': Path(kw['file']).name}
        self.outputs.append(entry)
        return entry
    def get_record(self, **kw):
        return {'record': {'record_id':'rec_1', 'fields':{'输出图': self.outputs, '处理明细':self.detail, '任务状态':self.status}}}
    def update_record_canonical(self, **kw):
        data = json.loads(kw['canonical_payload'])['update_records']['rec_1']
        if self.fail_detail:
            raise OSError('fake detail outage')
        self.detail = data.get('处理明细', self.detail)
        self.status = data.get('任务状态', self.status)
        return {'ok': True}

class SessionRunnerTest(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(runner, 'durable session runner is not implemented')
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.image = self.root/'image.png'
        _write_png(self.image)
        self.base = None
        def factory(directory):
            if self.base is None: self.base = BaseTransport(directory, self.image)
            self.base.run_dir = directory
            return self.base
        self.engine = runner.SessionRunner(runs_root=self.root/'runs', state_root=self.root/'state', base_factory=factory)
        self.capfile = self.root/'caps.json'
        self.capfile.write_text(json.dumps(CAPS))
    def start(self, **kw):
        return self.engine.start(URL, host='codex', planner='codex-session', generator='codex-session', reviewer='codex-session', capabilities_file=self.capfile, **kw)
    def submit(self, run_id, action, kind, data):
        p=self.root/'result.json'; p.write_text(json.dumps(data))
        return self.engine.submit(kind, run_id, action['request_id'], p)
    def selection(self, a, infographic=False):
        return {'schema_version':1, 'request_id':a['request_id'], 'input_digest':a['input_digest'],
            'classification':'infographic' if infographic else 'front',
            'source_evidence':[{'source_id':'source_001', 'angle':'front', 'roles':['model', 'instance:dress'] if infographic else ['model'], 'information_score':95}],
            'selected_reference_ids':['source_001'], 'garment_facts':{'required':['garment_type:dress'], 'forbidden':[]}, 'garment_instances':['dress']}
    def generation(self):
        start=self.start(); run_id=start['run_id']; a=self.engine.next(run_id)
        self.assertEqual(a['action'], 'select_references')
        self.submit(run_id,a,'plan',self.selection(a))
        g=self.engine.next(run_id)
        self.assertEqual(g['action'], 'generate')
        return run_id,g

    def test_explicit_target_retry_preserves_history_and_replay(self):
        rid,a=self.failed_third_comparison()
        index=self.engine._index(rid); entry=index['queue'][0]
        before=task_state.load_state(entry['state_file'])
        old=before['targets']['target_1']
        self.engine.retry_target(rid,'rec_1','target_001',old['session']['cycle'])
        after=task_state.load_state(entry['state_file'])
        new=after['targets']['target_1']
        self.assertEqual(new['attempts'],0)
        self.assertEqual(new['attempt_history'],old['attempt_history'])
        self.assertEqual(new['session']['metrics'],old['session']['metrics'])
        self.assertEqual(new['qc_reports'],old['qc_reports'])
        self.assertIsNone(new['target_plan'])
        self.assertEqual(new['session']['requests'][-1]['status'],'stale')
        self.engine.retry_target(rid,'rec_1','target_001',old['session']['cycle'])
        self.assertEqual(task_state.load_state(entry['state_file']),after)
        action=self.engine.next(rid)
        self.assertEqual(action['action'],'select_references')
        self.submit(rid,action,'plan',self.selection(action))
        g=self.engine.next(rid)
        self.assertEqual(g['attempt'],1)
        d=self.engine.dispatch(rid,g['request_id'])
        self.assertTrue(d['should_invoke'])
        self.assertIn('Image 1 is the ONLY edit target',d['invocation']['prompt'])
        final=task_state.load_state(entry['state_file'])['targets']['target_1']
        self.assertEqual(final['attempt_history'][-1]['artifact_ordinal'],4)

    def test_target_retry_cannot_reset_unknown_generation(self):
        rid,g=self.generation()
        self.engine.dispatch(rid,g['request_id'])
        entry=self.engine._index(rid)['queue'][0]
        before=task_state.load_state(entry['state_file'])
        with self.assertRaisesRegex(ValueError,'generation is unresolved'):
            self.engine.retry_target(rid,'rec_1','target_001',1)
        self.assertEqual(task_state.load_state(entry['state_file']),before)

    def test_target_retry_retains_imported_third_candidate(self):
        rid,g=self.generation()
        for _ in (1,2):
            a=self.import_candidate(rid,g)
            self.submit(rid,a,'qc',self.review(a,score=70))
            g=self.engine.next(rid)
        a=self.import_candidate(rid,g)
        self.assertEqual(a['action'],'compare_candidates')
        entry=self.engine._index(rid)['queue'][0]
        before=task_state.load_state(entry['state_file'])
        self.engine.retry_target(rid,'rec_1','target_001',1)
        after=task_state.load_state(entry['state_file'])
        self.assertIsNone(after['current_target'])
        self.assertEqual(after['targets']['target_1']['attempt_history'][-1]['outcome'],'interrupted')
        for candidate in a['candidates']:
            self.assertEqual(runner.sha(candidate['path']),candidate['sha256'])
        old=before['targets']['target_1']['session']['requests']
        new=after['targets']['target_1']['session']['requests']
        for left,right in zip(old,new):
            if left['kind']=='generate_candidate':self.assertEqual(left,right)
    def import_candidate(self, run_id,g):
        self.engine.dispatch(run_id,g['request_id'])
        self.engine.submit_image(run_id,g['request_id'],self.image)
        return self.engine.next(run_id)
    def review(self,a,score=95,confidence=.95):
        r=qc(a['candidate_alias'], score);r['confidence']=confidence
        return {'schema_version':1,'request_id':a['request_id'], 'candidate_sha256':a['candidate_sha256'],
            'plan_digest':a['plan_digest'], 'input_digest':a['input_digest'], 'review_round':a['review_round'], 'report':r}
    def confirmed_failure(self, rid, action):
        self.engine.dispatch(rid, action['request_id'])
        error=self.root/'confirmed-error.json'
        error.write_text(json.dumps({'outcome':'failed','error':'confirmed renderer failure'}))
        self.engine.report_error(rid,action['request_id'],error)

    def failed_third_comparison(self):
        rid,g=self.generation()
        for _ in (1,2):
            a=self.import_candidate(rid,g)
            self.submit(rid,a,'qc',self.review(a,score=70))
            g=self.engine.next(rid)
        self.confirmed_failure(rid,g)
        return rid,self.engine.next(rid)

    def test_source_reorder_preserves_selection_request_ids(self):
        # Rebinding source_001 to the refreshed queue would choose source_2.
        for infographic in (False, True):
            for before_submission in (True, False):
                with self.subTest(infographic=infographic,before_submission=before_submission):
                    case=SessionRunnerTest();case.setUp()
                    self.addCleanup(case.doCleanups)
                    case.base=case.engine.base_factory(case.root)
                    case.base.records[0]['fields']['原图'].append({'file_token':'source_2','name':'second.png'})
                    rid=case.start()['run_id'];a=case.engine.next(rid)
                    data=case.selection(a,infographic)
                    data['source_evidence'].append({'source_id':'source_002','angle':'back','roles':['model'],'information_score':80})
                    if not before_submission:
                        self.assertTrue(case.submit(rid,a,'plan',data)['accepted'])
                    case.base.records[0]['fields']['原图'].reverse()
                    action=case.engine.resume(rid)
                    if before_submission:
                        self.assertEqual(action['request_id'],a['request_id'])
                        self.assertEqual(action['source_images'][0]['attachment_id'],'source_1')
                        self.assertTrue(case.submit(rid,a,'plan',data)['accepted'])
                        action=case.engine.next(rid)
                    if infographic:
                        for round_ in (1,2):
                            self.assertEqual(action['action'],'read_inventory')
                            self.assertTrue(case.submit(rid,action,'inventory',{
                                'schema_version':1,'request_id':action['request_id'],
                                'target_digest':action['target_digest'],'reading_round':round_,
                                'inventory':{'visible_text':['DRESS'],'panels':['main'],'garment_instances':['dress']}})['accepted'])
                            action=case.engine.next(rid)
                    self.assertEqual(action['action'],'generate')
                    self.assertEqual(action['reference_tokens'],['source_1'])
                    self.assertEqual(action['ordered_image_paths'][1],a['source_images'][0]['path'])
                    self.assertTrue(case.engine.dispatch(rid,action['request_id'])['should_invoke'])

    def test_resolved_selection_still_checks_original_source_bytes(self):
        # A refreshed queue digest must not bless changed bytes after submission.
        rid=self.start()['run_id'];a=self.engine.next(rid)
        self.assertTrue(self.submit(rid,a,'plan',self.selection(a))['accepted'])
        _write_png(Path(a['source_images'][0]['path']),width=70)
        action=self.engine.resume(rid)
        self.assertEqual(action['action'],'select_references')
        self.assertNotEqual(action['request_id'],a['request_id'])
        self.assertEqual(self.engine.status(rid)['metrics'].get('generation_requests',0),0)

    def test_resolved_selection_still_checks_original_manifest_digest(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        self.assertTrue(self.submit(rid,a,'plan',self.selection(a))['accepted'])
        entry=self.engine._index(rid)['queue'][0]
        manifest=Path(entry['task_dir'])/'requests'/a['request_id']/'input.json'
        value=json.loads(manifest.read_text());value['sources'][0]['local_id']='source_009'
        manifest.write_text(json.dumps(value))
        action=self.engine.next(rid)
        self.assertEqual(action['action'],'select_references')
        self.assertNotEqual(action['request_id'],a['request_id'])

    def test_explicit_retry_refreshes_changed_capabilities_preserving_history(self):
        # Reusing the prior capability-bearing plan prevents dispatch in cycle 2.
        for host in ('codex','openclaw'):
            with self.subTest(host=host):
                case=SessionRunnerTest();case.setUp();self.addCleanup(case.doCleanups)
                rid,g=case.generation()
                entry=case.engine._index(rid)['queue'][0]
                for _ in range(3):
                    case.confirmed_failure(rid,g);g=case.engine.next(rid)
                self.assertEqual(g['action'],'completed')
                before=task_state.load_state(entry['state_file'])['targets']['target_1']
                old_plans={p:p.read_bytes() for p in (Path(entry['task_dir'])/'requests').glob('*/plan.json')}
                self.assertTrue(old_plans)
                caps=copy.deepcopy(CAPS);caps['host']=host
                caps['generation'].update(backend_id='codex.imagegen' if host=='codex' else 'openclaw.image_generate',version='verified replacement version')
                case.capfile.write_text(json.dumps(caps))
                retry=case.engine.start(URL,host=host,planner='codex-session',generator=host+'-session',reviewer='codex-session',capabilities_file=case.capfile,retry_failed=True)['run_id']
                action=case.engine.next(retry)
                if action['action']=='select_references':
                    self.assertTrue(case.submit(retry,action,'plan',case.selection(action))['accepted'])
                    action=case.engine.next(retry)
                self.assertEqual(action['action'],'generate')
                self.assertEqual(action['backend_capabilities'],caps['generation'])
                self.assertTrue(case.engine.dispatch(retry,action['request_id'])['should_invoke'])
                after=task_state.load_state(entry['state_file'])['targets']['target_1']
                self.assertEqual(after['session']['cycle'],before['session']['cycle']+1)
                self.assertEqual(after['attempts'],1)
                self.assertEqual(after['attempt_history'][:3],before['attempt_history'])
                self.assertEqual(after['session']['requests'][:len(before['session']['requests'])],before['session']['requests'])
                for path,content in old_plans.items():self.assertEqual(path.read_bytes(),content)

    def test_large_persisted_run_resumes_terminalizes_and_releases_claim(self):
        # The per-response envelope bound must not strand an unbounded run queue.
        self.base=self.engine.base_factory(self.root)
        self.base.records=[{'record_id':f'rec_{i}', 'fields':{'原图':[], '爆款图':[], '输出图':[], '任务状态':['未开始'],'处理明细':''}} for i in range(1,1001)]
        def get_record(**kw):
            return {'record':copy.deepcopy(next(r for r in self.base.records if r['record_id']==kw['record_id']))}
        def update_record(**kw):
            updates=json.loads(kw['canonical_payload'])['update_records']
            for record in self.base.records:
                if record['record_id'] in updates:record['fields'].update(updates[record['record_id']])
            if 'rec_1' in updates:
                self.base.status=updates['rec_1']['任务状态'];self.base.detail=updates['rec_1']['处理明细']
            return {'ok':True}
        # Only the external transport is substituted; queue/state/finalizer are real.
        self.base.get_record=get_record;self.base.update_record_canonical=update_record
        started=self.start();rid=started['run_id']
        self.assertEqual(started['selected'],1000)
        self.assertGreater(self.engine._index_path(rid).stat().st_size,256*1024)
        try:
            status=self.engine.status(rid)
        except ValueError as error:
            self.fail(f'persisted run index must remain readable: {error}')
        self.assertEqual(status['stopped'],1000)
        result=self.engine.resume(rid)
        self.assertEqual((result['action'],result['failed'],result['stopped']),('completed',1000,0))
        self.assertEqual(self.engine.next(rid)['failed'],1000)
        self.assertTrue(all(r['fields']['任务状态']==['失败'] for r in self.base.records))
        self.assertFalse(task_state.table_claim_path(self.root/'state','app_exact','tbl_exact').exists())
        self.assertEqual(self.engine.status(rid)['failed'],1000)
        self.assertEqual(self.start(record_limit=1,retry_failed=True)['selected'],1)

    def test_source_set_change_invalidates_selection(self):
        for submitted in (False,True):
            with self.subTest(submitted=submitted):
                case=SessionRunnerTest();case.setUp();self.addCleanup(case.doCleanups)
                rid=case.start()['run_id'];a=case.engine.next(rid)
                if submitted:self.assertTrue(case.submit(rid,a,'plan',case.selection(a))['accepted'])
                case.base.records[0]['fields']['原图']=[{'file_token':'replacement_source','name':'new.png'}]
                action=case.engine.resume(rid)
                self.assertEqual(action['action'],'select_references')
                self.assertNotEqual(action['request_id'],a['request_id'])
                self.assertEqual(action['source_images'][0]['attachment_id'],'replacement_source')
                with self.assertRaisesRegex(ValueError,'stale|cannot be replaced'):
                    case.submit(rid,a,'plan',case.selection(a))
                self.assertEqual(case.engine.status(rid)['metrics'].get('generation_requests',0),0)

    def test_explicit_retry_unchanged_capabilities_reuses_plan(self):
        rid,g=self.generation();entry=self.engine._index(rid)['queue'][0]
        for _ in range(3):
            self.confirmed_failure(rid,g);g=self.engine.next(rid)
        before=task_state.load_state(entry['state_file'])['targets']['target_1']
        retry=self.start(retry_failed=True)['run_id']
        action=self.engine.next(retry)
        self.assertEqual(action['action'],'generate')
        self.assertEqual(action['backend_capabilities'],CAPS['generation'])
        self.assertTrue(self.engine.dispatch(retry,action['request_id'])['should_invoke'])
        after=task_state.load_state(entry['state_file'])['targets']['target_1']
        self.assertEqual(after['target_plan'],before['target_plan'])
        self.assertEqual(after['session']['cycle'],before['session']['cycle']+1)
        self.assertEqual(after['attempts'],1)

    def test_retry_cannot_switch_capabilities_of_active_cycle(self):
        for status in ('prepared','dispatched','unknown'):
            with self.subTest(status=status):
                case=SessionRunnerTest();case.setUp();self.addCleanup(case.doCleanups)
                rid,g=case.generation()
                if status!='prepared':case.engine.dispatch(rid,g['request_id'])
                if status=='unknown':
                    error=case.root/'unknown.json';error.write_text(json.dumps({'outcome':'unknown','error':'connection lost'}))
                    case.engine.report_error(rid,g['request_id'],error)
                entry=case.engine._index(rid)['queue'][0]
                before=task_state.load_state(entry['state_file'])
                caps=copy.deepcopy(CAPS);caps['host']='openclaw';caps['generation']['backend_id']='openclaw.image_generate'
                case.capfile.write_text(json.dumps(caps))
                with self.assertRaisesRegex(ValueError,'active|owned'):
                    case.engine.start(URL,host='openclaw',planner='codex-session',generator='openclaw-session',reviewer='codex-session',capabilities_file=case.capfile,retry_failed=True)
                self.assertEqual(task_state.load_state(entry['state_file']),before)
                resumed=case.engine.resume(rid)
                self.assertEqual(resumed['request_id'],g['request_id'])
                self.assertEqual(resumed['backend_capabilities'],CAPS['generation'])

    def test_external_submission_keeps_byte_bound(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        result=self.root/'oversize.json'
        result.write_text(json.dumps(self.selection(a))+' '*(256*1024))
        rejection=self.engine.submit('plan',rid,a['request_id'],result)
        self.assertFalse(rejection['accepted'])
        self.assertIn('byte bound',rejection['error'])
        self.assertEqual(self.engine.next(rid)['request_id'],a['request_id'])
        self.assertEqual(self.engine.status(rid)['metrics'].get('generation_requests',0),0)

    def test_retry_run_resume_preserves_paid_cycle_and_analysis(self):
        self.base=self.engine.base_factory(self.root)
        self.base.status=['失败']
        rid=self.start(retry_failed=True)['run_id']
        plan=self.engine.next(rid)
        self.submit(rid,plan,'plan',self.selection(plan))
        g=self.engine.next(rid)
        self.confirmed_failure(rid,g)
        entry=self.engine._index(rid)['queue'][0]
        before=task_state.load_state(entry['state_file'])['targets']['target_1']
        resumed=self.engine.resume(rid)
        after=task_state.load_state(entry['state_file'])['targets']['target_1']
        self.assertEqual(after['attempts'],1,'resume must not reset spent budget')
        self.assertEqual(after['session']['cycle'],before['session']['cycle'])
        self.assertEqual(after['target_plan'],before['target_plan'])
        self.assertEqual(resumed['attempt'],2)
        for ordinal in (2,3):
            self.confirmed_failure(rid,resumed)
            resumed=self.engine.resume(rid)
            if ordinal==2:self.assertEqual(resumed['attempt'],3)
        self.assertEqual(resumed['action'],'completed')
        self.assertEqual(resumed['metrics']['generation_requests'],3)

    def test_failed_third_comparison_replays_across_resume_and_corrections(self):
        rid,a=self.failed_third_comparison()
        self.assertEqual(a['action'],'compare_candidates')
        try:
            replay=self.engine.next(rid)
        except ValueError as error:
            self.fail(f'pending comparison must replay, not consume null result: {error}')
        self.assertEqual(replay['request_id'],a['request_id'])
        self.assertEqual(self.engine.resume(rid)['request_id'],a['request_id'])
        bad=self.root/'bad-comparison.json';bad.write_text('{}')
        self.assertFalse(self.engine.submit('comparison',rid,a['request_id'],bad)['accepted'])
        replay=self.engine.next(rid)
        self.assertEqual(replay['request_id'],a['request_id'])
        self.assertTrue(replay['validation_errors'])
        error=self.root/'unavailable.json';error.write_text(json.dumps({'outcome':'unavailable','error':'reviewer unavailable'}))
        self.engine.report_error(rid,a['request_id'],error)
        replay=self.engine.resume(rid)
        self.assertEqual(replay['action'],'stopped')
        self.assertEqual(replay['request_id'],a['request_id'])
        self.assertEqual(replay['reason'],'comparison_unsettled')
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],3)

    def test_all_confirmed_generation_failures_terminalize_and_release_claim(self):
        rid,g=self.generation()
        for ordinal in (1,2,3):
            self.confirmed_failure(rid,g)
            g=self.engine.next(rid)
            if ordinal<3:self.assertEqual(g['attempt'],ordinal+1)
        self.assertEqual(g['action'],'completed')
        self.assertEqual((g['failed'],g['stopped']),(1,0))
        self.assertEqual(self.base.status,['失败'])
        self.assertTrue(self.base.detail)
        self.assertFalse(task_state.table_claim_path(self.root/'state','app_exact','tbl_exact').exists())
        retry=self.start(retry_failed=True)
        self.assertEqual(retry['selected'],1)

    def test_terminal_record_error_keeps_unresolved_request_ownership(self):
        rid=self.start()['run_id']
        select=self.engine.next(rid)
        path=self.engine._index(rid)['queue'][0]['state_file']
        pending=task_state.load_state(path)
        task_state.record_error(pending,code='external-call',error='terminal input error',updated_at=runner.now())
        with self.assertRaisesRegex(task_state.TaskStateError,'owned by another'):
            task_state.assert_session_owner(pending,'another-run')
        self.submit(rid,select,'plan',self.selection(select))
        generate=self.engine.next(rid)
        self.engine.dispatch(rid,generate['request_id'])
        error=self.root/'unknown-error.json';error.write_text(json.dumps({'outcome':'unknown','error':'tool disconnected'}))
        self.engine.report_error(rid,generate['request_id'],error)
        pending=task_state.load_state(path)
        task_state.record_error(pending,code='external-call',error='terminal input error',updated_at=runner.now())
        self.assertIsNone(pending['current_target'])
        self.assertIsNotNone(pending['targets']['target_1']['session']['external_request'])
        with self.assertRaisesRegex(task_state.TaskStateError,'owned by another'):
            task_state.assert_session_owner(pending,'another-run')

    def test_terminal_multi_target_failure_allows_retry_and_processes_unstarted_target(self):
        self.base=self.engine.base_factory(self.root)
        self.base.records[0]['fields']['爆款图'].append({'file_token':'target_2','name':'second.png'})
        rid,g=self.generation()
        for _ in (1,2,3):
            self.confirmed_failure(rid,g)
            g=self.engine.next(rid)
        self.assertEqual((g['action'],g['failed'],g['stopped']),('completed',1,0))
        state=task_state.load_state(self.engine._index(rid)['queue'][0]['state_file'])
        self.assertEqual(state['targets']['target_2']['status'],'pending')
        self.assertEqual(state['targets']['target_2']['attempts'],0)
        self.assertIsNotNone(state['record_error'])
        self.assertEqual(self.base.status,['失败'])
        self.assertFalse(task_state.table_claim_path(self.root/'state','app_exact','tbl_exact').exists())
        try:
            retry=self.start(retry_failed=True)['run_id']
        except task_state.TaskStateError as error:
            self.fail(f'terminal canonical record must permit explicit retry: {error}')
        action=self.engine.next(retry)
        for token in ('target_1','target_2'):
            if action['action']=='select_references':
                self.submit(retry,action,'plan',self.selection(action))
                action=self.engine.next(retry)
            self.assertEqual(action['action'],'generate')
            self.assertEqual(action['attempt'],1)
            self.assertEqual(Path(action['ordered_image_paths'][0]).name,
                next(Path(image['path']).name for image in self.engine._index(retry)['queue'][0]['images']['target']
                     if image['attachment_id']==token))
            qc_action=self.import_candidate(retry,action)
            self.submit(retry,qc_action,'qc',self.review(qc_action))
            action=self.engine.next(retry)
        self.assertEqual((action['action'],action['succeeded']),('completed',1))
        state=task_state.load_state(self.engine._index(retry)['queue'][0]['state_file'])
        self.assertEqual([state['targets'][token]['status'] for token in ('target_1','target_2')],['success','success'])
        self.assertEqual(state['targets']['target_2']['attempts'],1)
        self.assertEqual(len(self.base.outputs),2)
        self.assertEqual(self.base.status,['成功'])

    def test_exhausted_failure_advances_to_next_queued_record(self):
        self.base=self.engine.base_factory(self.root)
        second=copy.deepcopy(self.base.records[0]);second['record_id']='rec_2'
        self.base.records.append(second)
        rid,g=self.generation()
        for _ in (1,2,3):
            self.confirmed_failure(rid,g)
            g=self.engine.next(rid)
        self.assertEqual((g['action'],g['record_id']),('select_references','rec_2'))
        index=self.engine._index(rid)
        self.assertEqual(index['queue'][0]['terminal'],'failed')
        self.assertIsNone(index['queue'][1]['terminal'])
        status=self.engine.status(rid)
        self.assertEqual((status['failed'],status['stopped']),(1,1))
        self.assertEqual(self.base.status,['失败'])
        self.assertTrue(task_state.table_claim_path(self.root/'state','app_exact','tbl_exact').exists())
        self.assertEqual(self.engine.next(rid)['request_id'],g['request_id'])

    def test_missing_source_terminalizes_record_instead_of_waiting(self):
        self.base=self.engine.base_factory(self.root)
        self.base.records[0]['fields']['原图']=[]
        rid=self.start()['run_id']
        result=self.engine.next(rid)
        self.assertEqual(result['action'],'completed')
        self.assertEqual((result['failed'],result['stopped']),(1,0))
        self.assertEqual(self.base.status,['失败'])
        self.assertEqual(result['metrics'].get('generation_requests',0),0)
        self.assertFalse(task_state.table_claim_path(self.root/'state','app_exact','tbl_exact').exists())

    def test_changed_prior_artifact_is_excluded_from_comparison(self):
        rid,g=self.generation()
        for ordinal in (1,2):
            a=self.import_candidate(rid,g)
            self.submit(rid,a,'qc',self.review(a,score=70))
            if ordinal==1:earlier=Path(a['candidate'])
            g=self.engine.next(rid)
        _write_png(earlier,width=70)
        comparison=self.import_candidate(rid,g)
        self.assertEqual(set(comparison['candidate_digests']),{'candidate_2','candidate_3'})
        data={'schema_version':1,'request_id':comparison['request_id'],'input_digest':comparison['input_digest'],
            'plan_digest':comparison['plan_digest'],'candidate_digests':comparison['candidate_digests'],
            'comparison':{'schema_version':1,'candidates':[qc('candidate_2',80),qc('candidate_3',75)],
            'ranking':['candidate_2','candidate_3'],'selected_alias':'candidate_2'}}
        self.submit(rid,comparison,'comparison',data)
        self.assertEqual(self.engine.next(rid)['action'],'completed')
        state=task_state.load_state(self.engine._index(rid)['queue'][0]['state_file'])
        accepted=state['targets']['target_1']['selection_reason']
        self.assertNotEqual(accepted['artifact_name'],earlier.name)

    def test_changed_candidate_after_comparison_submission_cannot_finalize(self):
        rid,g=self.generation()
        for _ in (1,2):
            a=self.import_candidate(rid,g)
            self.submit(rid,a,'qc',self.review(a,score=70))
            g=self.engine.next(rid)
        a=self.import_candidate(rid,g)
        data={'schema_version':1,'request_id':a['request_id'],'input_digest':a['input_digest'],
            'plan_digest':a['plan_digest'],'candidate_digests':a['candidate_digests'],
            'comparison':{'schema_version':1,'candidates':[qc('candidate_1',80),qc('candidate_2',75),qc('candidate_3',70)],
            'ranking':['candidate_1','candidate_2','candidate_3'],'selected_alias':'candidate_1'}}
        self.submit(rid,a,'comparison',data)
        earlier=Path(next(c['path'] for c in a['candidates'] if c['alias']=='candidate_1'))
        original=earlier.read_bytes();_write_png(earlier,width=70)
        try:
            result=self.engine.next(rid)
        except ValueError as error:
            self.fail(f'changed original comparison input should stop safely: {error}')
        self.assertEqual(result['action'],'stopped')
        self.assertEqual(result['reason'],'candidate_digest_changed')
        self.assertEqual(self.base.outputs,[])
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],3)
        earlier.write_bytes(original)
        self.assertEqual(self.engine.resume(rid)['action'],'completed')

    def test_failed_third_selection_preserves_confirmed_failure_history(self):
        rid,a=self.failed_third_comparison()
        entry=self.engine._index(rid)['queue'][0]
        before=task_state.load_state(entry['state_file'])['targets']['target_1']['attempt_history'][-1]
        data={'schema_version':1,'request_id':a['request_id'],'input_digest':a['input_digest'],
            'plan_digest':a['plan_digest'],'candidate_digests':a['candidate_digests'],
            'comparison':{'schema_version':1,'candidates':[qc('candidate_1',80),qc('candidate_2',75)],
            'ranking':['candidate_1','candidate_2'],'selected_alias':'candidate_1'}}
        self.submit(rid,a,'comparison',data)
        self.assertEqual(self.engine.next(rid)['action'],'completed')
        after=task_state.load_state(entry['state_file'])['targets']['target_1']['attempt_history'][-1]
        self.assertEqual(after,before,'best-of-budget acceptance must not rewrite failed attempt evidence')

    def test_repeated_next_dispatch_and_unknown_never_regenerate(self):
        rid,g=self.generation()
        self.assertEqual(self.engine.next(rid)['request_id'],g['request_id'])
        self.assertTrue(self.engine.dispatch(rid,g['request_id'])['should_invoke'])
        self.assertFalse(self.engine.dispatch(rid,g['request_id'])['should_invoke'])
        a=self.engine.next(rid);self.assertEqual(a['action'],'awaiting_result')
        e=self.root/'error.json';e.write_text(json.dumps({'outcome':'unknown','error':'tool disconnected'}))
        self.engine.report_error(rid,g['request_id'],e)
        self.assertEqual(self.engine.resume(rid)['request_id'],g['request_id'])
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
        self.assertEqual(self.engine.status(rid)['metrics']['generation_unknown'],1)
    def test_service_retry_repeats_without_spending_quality_budget(self):
        rid,g=self.generation(); request_id=g['request_id']
        self.engine.dispatch(rid,request_id)
        for i in range(5):
            e=self.root/'service-error.json'
            e.write_text(json.dumps({'outcome':'unknown','error':'connection failed'}))
            self.engine.report_error(rid,request_id,e)
            action=self.engine.next(rid)
            self.assertEqual(action['action'],'retry_generation_service')
            claim=self.engine.retry_service(rid,request_id,action['expected_unknown_at'])
            self.assertTrue(claim['should_invoke'])
            self.assertFalse(self.engine.retry_service(rid,request_id,action['expected_unknown_at'])['should_invoke'])
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
        self.assertEqual(self.engine.status(rid)['metrics']['service_retry_claims'],5)
        entry=self.engine._index(rid)['queue'][0]
        self.assertEqual(task_state.load_state(entry['state_file'])['targets']['target_1']['attempts'],1)
        self.engine.submit_image(rid,request_id,self.image)
        self.assertEqual(self.engine.next(rid)['action'],'review_candidate')
        self.assertFalse(self.engine.retry_service(rid,request_id,action['expected_unknown_at'])['should_invoke'])

    def test_service_retry_claim_is_atomic_and_cli_exposed(self):
        from concurrent.futures import ThreadPoolExecutor
        rid,g=self.generation(); request_id=g['request_id']
        self.engine.dispatch(rid,request_id)
        e=self.root/'service-error.json';e.write_text(json.dumps({'outcome':'retryable','error':'503'}))
        self.engine.report_error(rid,request_id,e)
        a=self.engine.next(rid)
        args=runner.parser().parse_args(['retry-service','--run-id',rid,'--request-id',request_id,'--expected-unknown-at',a['expected_unknown_at']])
        self.assertEqual(args.command,'retry-service')
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims=list(pool.map(lambda _:self.engine.retry_service(rid,request_id,a['expected_unknown_at']),range(2)))
        self.assertEqual(sum(c['should_invoke'] for c in claims),1)
        self.engine.report_error(rid,request_id,e)
        self.assertFalse(self.engine.retry_service(rid,request_id,a['expected_unknown_at'])['should_invoke'])

    def test_service_retry_does_not_retry_missing_tool(self):
        rid,g=self.generation(); self.engine.dispatch(rid,g['request_id'])
        e=self.root/'unavailable.json';e.write_text(json.dumps({'outcome':'unavailable','error':'native tool missing'}))
        self.engine.report_error(rid,g['request_id'],e)
        a=self.engine.next(rid)
        self.assertEqual(a['action'],'stopped')
        with self.assertRaisesRegex(ValueError,'restore'):
            self.engine.retry_service(rid,g['request_id'],a['expected_unknown_at'])

    def test_complete_import_qc_finalization_without_ark(self):
        with mock.patch('scripts.production_runtime._make_ark_client', side_effect=AssertionError('Ark forbidden')):
            rid,g=self.generation();a=self.import_candidate(rid,g)
            self.assertEqual(a['action'],'review_candidate')
            self.engine.submit_image(rid,g['request_id'],self.image)
            self.submit(rid,a,'qc',self.review(a))
            result=self.engine.next(rid)
            self.assertEqual(result['action'],'completed')
            self.assertEqual(result['succeeded'],1)
            self.assertEqual(len(self.base.outputs),1)
            self.assertEqual(self.base.status,['成功'])
            self.assertEqual(self.engine.next(rid)['action'],'completed')
            self.assertEqual(result['metrics']['ark_calls'],0)
    def test_immutable_import_conflict_and_bad_images(self):
        rid,g=self.generation();self.import_candidate(rid,g)
        other=self.root/'other.png';_write_png(other,width=70)
        with self.assertRaisesRegex(ValueError,'conflict|replaced'):
            self.engine.submit_image(rid,g['request_id'],other)
        bad=self.root/'bad.png';bad.write_text('not an image')
        with self.assertRaises(ValueError):self.engine.submit_image(rid,g['request_id'],bad)
    def test_low_confidence_one_reread_then_wait_keeps_one_generation(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        self.submit(rid,a,'qc',self.review(a,confidence=.5))
        b=self.engine.next(rid);self.assertEqual(b['review_round'],2)
        self.submit(rid,b,'qc',self.review(b,confidence=.6))
        c=self.engine.next(rid);self.assertEqual(c['action'],'stopped');self.assertEqual(c['reason'],'qc_unsettled')
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
        self.assertEqual(self.engine.resume(rid)['reason'],'qc_unsettled')
    def test_infographic_two_reads_and_divergence_adjudication(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        self.submit(rid,a,'plan',self.selection(a,True))
        for round_ in (1,2):
            b=self.engine.next(rid);self.assertEqual(b['action'],'read_inventory');self.assertEqual(b['reading_round'],round_)
            self.assertNotIn('readings',b)
            d={'schema_version':1,'request_id':b['request_id'],'target_digest':b['target_digest'],'reading_round':round_,
                'inventory':{'visible_text':['DRESS' if round_==1 else 'Dress'], 'panels':['main'], 'garment_instances':['dress']}}
            self.submit(rid,b,'inventory',d)
        c=self.engine.next(rid);self.assertEqual(c['action'],'adjudicate_inventory')
        d.update(request_id=c['request_id'],reading_round=3,confirmed=True)
        self.submit(rid,c,'inventory',d)
        self.assertEqual(self.engine.next(rid)['action'],'generate')
        self.assertEqual(self.engine.status(rid)['metrics']['inventory_requests'],3)
    def test_invalid_qc_exhausts_corrections_without_new_generation(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        d=self.review(a);d['candidate_sha256']='a'*64
        for _ in range(3):
            result=self.submit(rid,a,'qc',d);self.assertFalse(result['accepted'])
        b=self.engine.next(rid);self.assertEqual(b['action'],'stopped')
        self.assertEqual(self.engine.status(rid)['metrics']['structural_corrections'],2)
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
    def test_status_is_read_only(self):
        rid,g=self.generation()
        before={p:p.read_bytes() for p in (self.root/'state').rglob('*.json')}
        self.engine.status(rid)
        self.assertEqual(before,{p:p.read_bytes() for p in (self.root/'state').rglob('*.json')})
    def test_second_run_cannot_take_over_canonical_record(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        with self.assertRaisesRegex(ValueError,'owned|active|another'):
            self.start()
        self.assertEqual(self.engine.next(rid)['action'],'awaiting_result')
    def test_finalizer_upload_checkpoint_survives_detail_failure(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        self.submit(rid,a,'qc',self.review(a));self.base.fail_detail=True
        self.assertEqual(self.engine.next(rid)['action'],'stopped')
        self.assertEqual(len(self.base.outputs),1)
        self.base.fail_detail=False
        self.assertEqual(self.engine.resume(rid)['action'],'completed')
        self.assertEqual(len(self.base.outputs),1)
    def test_whole_view_validation_precedes_download_record_limit(self):
        self.base=BaseTransport(self.root,self.image)
        self.base.records.append({'record_id':'bad','fields':{'任务状态':['未开始'],'原图':[{'file_token':False}],'爆款图':[],'输出图':[]}})
        with self.assertRaises((ValueError, runner.materialization.PreflightError)):self.start(record_limit=1)
        self.assertEqual(self.base.downloads,[])
    def test_openclaw_requires_verified_codex_visual_model(self):
        caps=copy.deepcopy(CAPS);caps['host']='openclaw';caps['visual_model']['provider']='other'
        self.capfile.write_text(json.dumps(caps))
        with self.assertRaisesRegex(ValueError,'capability_missing'):
            self.engine.start(URL,host='openclaw',planner='codex-session',generator='openclaw-session',reviewer='codex-session',capabilities_file=self.capfile)

    def test_third_comparison_preserves_aliases_and_never_fourth_attempt(self):
        rid,g=self.generation()
        for ordinal in (1,2):
            a=self.import_candidate(rid,g)
            self.submit(rid,a,'qc',self.review(a,score=70))
            g=self.engine.next(rid);self.assertEqual(g['action'],'generate');self.assertEqual(g['attempt'],ordinal+1)
        comparison=self.import_candidate(rid,g)
        self.assertEqual(comparison['action'],'compare_candidates')
        reports=[qc(f'candidate_{i}',60+i) for i in (1,2,3)]
        data={'schema_version':1,'request_id':comparison['request_id'],'input_digest':comparison['input_digest'],'plan_digest':comparison['plan_digest'],
              'candidate_digests':comparison['candidate_digests'],'comparison':{'schema_version':1,'candidates':reports,'ranking':['candidate_3','candidate_2','candidate_1'],'selected_alias':'candidate_3'}}
        wrong=copy.deepcopy(data);wrong['comparison']['ranking'].reverse()
        self.assertFalse(self.submit(rid,comparison,'comparison',wrong)['accepted'])
        self.assertTrue(self.submit(rid,comparison,'comparison',data)['accepted'])
        result=self.engine.next(rid);self.assertEqual(result['action'],'completed');self.assertEqual(result['metrics']['generation_requests'],3)
        state=task_state.load_state(self.engine._index(rid)['queue'][0]['state_file'])
        self.assertEqual(state['targets']['target_1']['selection_reason']['strategy'],'best_of_budget')
    def test_bad_third_generation_compares_prior_valid_candidates(self):
        rid,g=self.generation()
        for _ in (1,2):
            a=self.import_candidate(rid,g);self.submit(rid,a,'qc',self.review(a,score=70));g=self.engine.next(rid)
        self.engine.dispatch(rid,g['request_id'])
        e=self.root/'error.json';e.write_text(json.dumps({'outcome':'failed','error':'confirmed renderer rejection'}))
        self.engine.report_error(rid,g['request_id'],e)
        a=self.engine.next(rid);self.assertEqual(a['action'],'compare_candidates');self.assertEqual(set(a['candidate_digests']),{'candidate_1','candidate_2'})
        data={'schema_version':1,'request_id':a['request_id'],'input_digest':a['input_digest'],'plan_digest':a['plan_digest'],'candidate_digests':a['candidate_digests'],
            'comparison':{'schema_version':1,'candidates':[qc('candidate_1',80),qc('candidate_2',75)],'ranking':['candidate_1','candidate_2'],'selected_alias':'candidate_1'}}
        self.submit(rid,a,'comparison',data)
        self.assertEqual(self.engine.next(rid)['action'],'completed')
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],3)
    def test_source_change_unknown_resume_preserves_original_import(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        self.base.records[0]['fields']['原图']=[{'file_token':'new_source','name':'new.png'}]
        self.assertEqual(self.engine.resume(rid)['request_id'],g['request_id'])
        self.engine.submit_image(rid,g['request_id'],self.image)
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
        a=self.engine.resume(rid);self.assertEqual(a['action'],'select_references')
    def test_resume_reordered_targets_keeps_dispatched_target_identity(self):
        self.base=BaseTransport(self.root,self.image)
        self.base.records[0]['fields']['爆款图'].append({'file_token':'target_2','name':'other.png'})
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        self.base.records[0]['fields']['爆款图'].reverse()
        a=self.engine.resume(rid);self.assertEqual(a['request_id'],g['request_id'])
        self.engine.submit_image(rid,g['request_id'],self.image)
        review=self.engine.next(rid);self.assertEqual(review['candidate_alias'],'candidate_1')
        self.submit(rid,review,'qc',self.review(review))
        next_target=self.engine.next(rid);self.assertEqual(next_target['action'],'select_references')
        self.assertEqual(next_target['target_image']['attachment_id'],'target_2')
    def test_qc_unavailable_remains_same_candidate(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        e=self.root/'error.json';e.write_text(json.dumps({'outcome':'unavailable','error':'model unavailable'}))
        self.engine.report_error(rid,a['request_id'],e)
        self.assertEqual(self.engine.next(rid)['action'],'stopped')
        self.submit(rid,a,'qc',self.review(a))
        self.assertEqual(self.engine.next(rid)['action'],'completed')
    def test_invalid_infographic_draft_does_not_bypass_structure(self):
        rid=self.start()['run_id'];a=self.engine.next(rid);d=self.selection(a,True);d['selected_reference_ids']=['source_bad']
        result=self.submit(rid,a,'plan',d)
        self.assertFalse(result['accepted'])
        self.assertEqual(self.engine.next(rid)['action'],'select_references')

    def cli_fixture(self, status=('未开始',)):
        import subprocess,sys
        remote=self.root/'remote.json';remote.write_text(json.dumps({'outputs':[],'detail':'','status':list(status)}))
        fake=self.root/'lark-cli'
        fake.write_text('''#!/usr/bin/env python3
import json,os,pathlib,shutil,sys
args=sys.argv[1:];command=args[1]
p=pathlib.Path(os.environ['TEST_REMOTE']);state=json.loads(p.read_text())
if command=='+url-resolve':print(json.dumps({'data':{'base_token':'app_exact','table_id':'tbl_exact','view_id':'vew_exact'}}))
elif command=='+field-list':print(json.dumps({'data':{'items':[{'name':'原图','id':'fld_source','type':'attachment'},{'name':'爆款图','id':'fld_target','type':'attachment'},{'name':'输出图','id':'fld_output','type':'attachment'},{'name':'任务状态','id':'fld_status','type':'single_select','options':['未开始','成功','失败']},{'name':'处理明细','id':'fld_detail','type':'text'}],'has_more':False}}))
elif command=='+record-list':
 record={'record_id':'rec_1','fields':{'原图':[{'file_token':'source_1','name':'s.png'}],'爆款图':[{'file_token':'target_1','name':'t.png'}],'输出图':state['outputs'],'处理明细':state['detail'],'任务状态':state['status']}}
 pathlib.Path(args[args.index('--output')+1]).write_text(json.dumps(record)+'\\n');print(json.dumps({'records_count':1,'has_more':False}))
elif command=='+record-download-attachment':shutil.copyfile(os.environ['TEST_IMAGE'],args[args.index('--output')+1])
elif command=='+record-upload-attachment':
 entry={'file_token':'uploaded_1','name':pathlib.Path(args[args.index('--file')+1]).name};state['outputs'].append(entry);p.write_text(json.dumps(state));print(json.dumps(entry))
elif command=='+record-batch-update':
 data=json.loads(pathlib.Path(args[args.index('--json')+1][1:]).read_text())['update_records']['rec_1'];state['detail']=data.get('处理明细',state['detail']);state['status']=data.get('任务状态',state['status']);p.write_text(json.dumps(state));print(json.dumps({'ok':True}))
elif command=='+record-get':print(json.dumps({'record':{'record_id':'rec_1','fields':{'输出图':state['outputs'],'处理明细':state['detail'],'任务状态':state['status']}}}))
else:raise SystemExit(8)
''')
        fake.chmod(0o755)
        env={k:v for k,v in os.environ.items() if not k.startswith('ARK_') and k!='OUTFIT_SWAP_DOUBAO_SCRIPT'}
        env.update(OUTFIT_SWAP_LARK_CLI=str(fake),OUTFIT_SWAP_STATE_ROOT=str(self.root/'cli-state'),OUTFIT_SWAP_RUNS_ROOT=str(self.root/'cli-runs'),TEST_REMOTE=str(remote),TEST_IMAGE=str(self.image))
        def cli(*args):
            result=subprocess.run([sys.executable,'scripts/session_runner.py',*args],cwd=Path(__file__).resolve().parents[1],env=env,text=True,capture_output=True)
            self.assertEqual(result.returncode,0,result.stderr)
            return json.loads(result.stdout)
        return cli,remote

    def test_retry_resume_across_cli_processes_preserves_budget(self):
        cli,remote=self.cli_fixture(status=['失败'])
        rid=cli('start',URL,'--host','codex','--planner','codex-session','--generator','codex-session',
            '--reviewer','codex-session','--capabilities-file',str(self.capfile),'--retry-failed')['run_id']
        a=cli('next','--run-id',rid)
        resultfile=self.root/'cli-result.json';resultfile.write_text(json.dumps(self.selection(a)))
        cli('submit-plan','--run-id',rid,'--request-id',a['request_id'],'--result-file',str(resultfile))
        for ordinal in (1,2,3):
            g=cli('resume','--run-id',rid)
            self.assertEqual(g['attempt'],ordinal)
            self.assertTrue(cli('dispatch','--run-id',rid,'--request-id',g['request_id'])['should_invoke'])
            resultfile.write_text(json.dumps({'outcome':'failed','error':'confirmed tool failure'}))
            cli('report-error','--run-id',rid,'--request-id',g['request_id'],'--error-file',str(resultfile))
        completed=cli('resume','--run-id',rid)
        self.assertEqual((completed['action'],completed['failed'],completed['stopped']),('completed',1,0))
        self.assertEqual(completed['metrics']['generation_requests'],3)
        self.assertEqual(json.loads(remote.read_text())['status'],['失败'])

    def test_real_cli_restarts_complete_without_ark_or_doubao(self):
        cli,remote=self.cli_fixture()
        rid=cli('start',URL,'--host','codex','--planner','codex-session','--generator','codex-session','--reviewer','codex-session','--capabilities-file',str(self.capfile),'--record-limit','1')['run_id']
        a=cli('next','--run-id',rid)
        self.assertEqual(a['request_id'],cli('next','--run-id',rid)['request_id'])
        resultfile=self.root/'cli-result.json';resultfile.write_text(json.dumps(self.selection(a)))
        cli('submit-plan','--run-id',rid,'--request-id',a['request_id'],'--result-file',str(resultfile))
        g=cli('resume','--run-id',rid);self.assertEqual(g['action'],'generate')
        self.assertTrue(cli('dispatch','--run-id',rid,'--request-id',g['request_id'])['should_invoke'])
        self.assertFalse(cli('dispatch','--run-id',rid,'--request-id',g['request_id'])['should_invoke'])
        self.assertEqual(cli('resume','--run-id',rid)['action'],'awaiting_result')
        cli('submit-image','--run-id',rid,'--request-id',g['request_id'],'--image',str(self.image))
        a=cli('next','--run-id',rid);resultfile.write_text(json.dumps(self.review(a)))
        cli('submit-qc','--run-id',rid,'--request-id',a['request_id'],'--result-file',str(resultfile))
        self.assertEqual(cli('next','--run-id',rid)['succeeded'],1)
        self.assertEqual(cli('resume','--run-id',rid)['action'],'completed')
        self.assertEqual(len(json.loads(remote.read_text())['outputs']),1)

    def test_malformed_json_uses_same_persisted_correction_budget(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        path=self.root/'malformed.json';path.write_text('{bad JSON')
        result=self.engine.submit('qc',rid,a['request_id'],path)
        self.assertFalse(result['accepted'])
        self.assertEqual(self.engine.next(rid)['request_id'],a['request_id'])
        self.assertEqual(self.engine.status(rid)['metrics']['structural_corrections'],1)
    def test_identical_accepted_results_are_idempotent_and_conflicts_rejected(self):
        rid,g=self.generation();a=self.import_candidate(rid,g);d=self.review(a)
        self.assertTrue(self.submit(rid,a,'qc',d)['accepted'])
        self.assertTrue(self.submit(rid,a,'qc',d)['accepted'])
        d['report']['scores']['garment_construction']=80
        with self.assertRaises(ValueError):self.submit(rid,a,'qc',d)
        self.assertEqual(self.engine.next(rid)['action'],'completed')
    def test_host_capabilities_cannot_change_after_prepared_generation(self):
        rid,g=self.generation()
        index=self.engine._index(rid);index['capabilities']['generation']['backend_id']='openclaw.image_generate'
        runner.write_json(self.engine._index_path(rid),index)
        with self.assertRaisesRegex(ValueError,'backend|capabilit'):
            self.engine.dispatch(rid,g['request_id'])
    def test_legacy_materializer_cannot_claim_active_session(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        directory=self.root/'runs'/'legacy';directory.mkdir()
        legacy=runner.materialization.ProductionTableAdapter(run_id='legacy',run_dir=directory,runs_root=self.root/'runs',state_root=self.root/'state',base_service=self.base,ark_client=None)
        with self.assertRaisesRegex(ValueError,'owned|active'):
            legacy._materialize(runner.TableScope('app_exact','tbl_exact','vew_exact'),_table_schema(),self.base.records[0],retry_failed=False,base=self.base)

    def test_record_worker_explicit_pending_does_not_become_bad_artifact(self):
        from scripts import run_record
        from types import SimpleNamespace
        self.assertTrue(hasattr(run_record,'PendingAction'),'explicit pending result missing')
        rid,g=self.generation();entry=self.engine._index(rid)['queue'][0]
        context=run_record.RecordContext(Path(entry['task_dir']),'rec_1',(0,))
        pending=run_record.PendingAction({'action':'awaiting_result','request_id':'host-call'})
        generator=SimpleNamespace(model='legacy-model',generate=lambda request:pending)
        events=SimpleNamespace(append=lambda *args,**kwargs:None)
        services=run_record.RecordServices(generator,object(),object(),events,threading.Event(),runner.now)
        state=task_state.load_state(entry['state_file']);plan=runner.prompt_builder.deserialize_plan(state['targets']['target_1']['target_plan'])
        # Remove the prepared session request for this focused legacy adapter test.
        with task_state.state_transaction(entry['state_file']) as state:
            state['targets']['target_1']['session']=task_state._session_template()
        result=run_record._start_generation(context,Path(entry['state_file']),0,plan,services)
        self.assertIs(result,pending)
        state=task_state.load_state(entry['state_file'])
        self.assertEqual(state['targets']['target_1']['status'],'running')
        self.assertEqual(state['targets']['target_1']['attempts'],1)
    def test_generation_preparation_precedes_attempt_and_planner_is_independent(self):
        from scripts import run_record
        from types import SimpleNamespace
        self.assertTrue(hasattr(run_record,'PendingAction'),'explicit pending result missing')
        rid,g=self.generation();entry=self.engine._index(rid)['queue'][0]
        context=run_record.RecordContext(Path(entry['task_dir']),'rec_1',(0,))
        pending=run_record.PendingAction({'action':'generate','request_id':g['request_id']})
        generator=SimpleNamespace(model='legacy-model',prepare=lambda **kwargs:pending,generate=lambda request:self.fail('must wait before invoke'))
        events=SimpleNamespace(append=lambda *args,**kwargs:None)
        services=run_record.RecordServices(generator,object(),object(),events,threading.Event(),runner.now,planner=SimpleNamespace(plan_target=lambda *args:pending))
        state=task_state.load_state(entry['state_file']);plan=runner.prompt_builder.deserialize_plan(state['targets']['target_1']['target_plan'])
        result=run_record._start_generation(context,Path(entry['state_file']),0,plan,services)
        self.assertIs(result,pending)
        self.assertEqual(task_state.load_state(entry['state_file'])['targets']['target_1']['attempts'],0)
        with task_state.state_transaction(entry['state_file']) as state:state['targets']['target_1']['target_plan']=None
        self.assertIs(run_record._resolve_target_plan(context,Path(entry['state_file']),0,services),pending)
    def test_planner_side_effects_are_not_overwritten_by_stale_state(self):
        from scripts import run_record
        from types import SimpleNamespace
        self.assertTrue(hasattr(run_record.RecordServices,'planner'),'independent planner missing')
        rid,g=self.generation();entry=self.engine._index(rid)['queue'][0]
        context=run_record.RecordContext(Path(entry['task_dir']),'rec_1',(0,))
        plan=runner.prompt_builder.deserialize_plan(task_state.load_state(entry['state_file'])['targets']['target_1']['target_plan'])
        with task_state.state_transaction(entry['state_file']) as state:
            state['targets']['target_1']['target_plan']=None
        def planner(*args):
            with task_state.state_transaction(entry['state_file']) as state:
                state['targets']['target_1']['session']['planning_source']='planner-checkpoint'
            return plan
        services=run_record.RecordServices(object(),object(),object(),SimpleNamespace(append=lambda *args,**kwargs:None),threading.Event(),runner.now,planner=SimpleNamespace(plan_target=planner))
        run_record._resolve_target_plan(context,Path(entry['state_file']),0,services)
        self.assertEqual(task_state.load_state(entry['state_file'])['targets']['target_1']['session']['planning_source'],'planner-checkpoint')

    def test_two_preflighted_runs_claim_only_one_writer_on_first_next(self):
        first=self.start()['run_id']
        with self.assertRaisesRegex(ValueError,'owned|another|active|claim'):self.start()
        a=self.engine.next(first)
        self.assertEqual(self.engine.next(first)['request_id'],a['request_id'])
    def test_review_submission_rechecks_actual_candidate_bytes(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        _write_png(Path(a['candidate']),width=75)
        result=self.submit(rid,a,'qc',self.review(a))
        self.assertFalse(result['accepted'])
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
    def test_provenance_checks_actual_runtime_with_unknown_visual_model_id(self):
        caps=copy.deepcopy(CAPS);caps['visual_model']={'provider':'openai','model':None,'runtime':'codex','provenance':'host runtime metadata, model unavailable'}
        self.capfile.write_text(json.dumps(caps))
        self.assertEqual(self.start()['selected'],1)

    def test_low_confidence_reread_can_reach_reliable_acceptance(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        self.submit(rid,a,'qc',self.review(a,confidence=.4))
        b=self.engine.next(rid);self.submit(rid,b,'qc',self.review(b,confidence=.95))
        self.assertEqual(self.engine.next(rid)['action'],'completed')
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
    def test_concurrent_dispatch_claims_one_attempt(self):
        from concurrent.futures import ThreadPoolExecutor
        rid,g=self.generation()
        with ThreadPoolExecutor(2) as executor:
            claims=list(executor.map(lambda _:self.engine.dispatch(rid,g['request_id']),range(2)))
        self.assertEqual(sum(c['should_invoke'] for c in claims),1)
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)

    def test_capacity_replan_preserves_budget_history_and_old_plan(self):
        self.base=self.engine.base_factory(self.root)
        self.base.records[0]['fields']['原图'].append({'file_token':'source_2','name':'extra.png'})
        original_download=self.base.download_attachment
        def download(**kw):
            original_download(**kw)
            if kw['token']=='source_2':_write_png(Path(kw['output']),width=70)
        self.base.download_attachment=download
        rid=self.start()['run_id'];a=self.engine.next(rid)
        selection=self.selection(a)
        selection['source_evidence'].append({'source_id':'source_002','angle':'back','roles':['model'],'information_score':90})
        selection['selected_reference_ids'].append('source_002')
        self.submit(rid,a,'plan',selection);g=self.engine.next(rid);self.confirmed_failure(rid,g)
        entry=self.engine._index(rid)['queue'][0]
        before=task_state.load_state(entry['state_file'])['targets']['target_1']
        evidence=self.root/'capacity.json';evidence.write_text(json.dumps({'evidence':'Tool rejects more than five images'}))
        result=self.engine.tighten_capacity(rid,5,evidence)
        self.assertTrue(result['updated'])
        self.assertFalse(self.engine.tighten_capacity(rid,5,evidence)['updated'])
        index=self.engine._index(rid)
        self.assertEqual(index['capacity_updates'][0]['plans'][0]['plan'],before['target_plan'])
        after=task_state.load_state(entry['state_file'])['targets']['target_1']
        self.assertEqual(after['attempt_history'],before['attempt_history'])
        expected_session=copy.deepcopy(before['session']);expected_session['capabilities']['max_input_images']=5
        self.assertEqual(after['session'],expected_session)
        self.assertEqual(after['attempts'],1)
        a=self.engine.next(rid);self.assertEqual(a['action'],'select_references')
        selection=self.selection(a)
        selection['source_evidence'].append({'source_id':'source_002','angle':'back','roles':['model'],'information_score':90})
        self.submit(rid,a,'plan',selection)
        g2=self.engine.next(rid);self.assertEqual(g2['attempt'],2)
        self.assertEqual(g2['backend_capabilities']['max_input_images'],5)
        self.assertTrue(self.engine.dispatch(rid,g2['request_id'])['should_invoke'])
        self.assertEqual(task_state.load_state(entry['state_file'])['targets']['target_1']['attempts'],2)

    def test_capacity_change_rejects_prepared_and_unknown_calls(self):
        rid,g=self.generation()
        evidence=self.root/'capacity.json';evidence.write_text(json.dumps({'evidence':'Observed cap 5'}))
        for dispatched in (False,True):
            if dispatched:self.engine.dispatch(rid,g['request_id'])
            before=self.engine._index_path(rid).read_bytes()
            with self.assertRaisesRegex(ValueError,'settle'):
                self.engine.tighten_capacity(rid,5,evidence)
            self.assertEqual(self.engine._index_path(rid).read_bytes(),before)

    def test_capacity_update_recovers_interrupted_plan_pointer_write(self):
        rid,g=self.generation();self.confirmed_failure(rid,g)
        evidence=self.root/'capacity.json';evidence.write_text(json.dumps({'evidence':'Observed cap 5'}))
        original=self.engine._apply_capacity_update
        with mock.patch.object(self.engine,'_apply_capacity_update',side_effect=[None,OSError('interrupted')]):
            with self.assertRaises(OSError):self.engine.tighten_capacity(rid,5,evidence)
        a=self.engine.next(rid)
        self.assertEqual(a['action'],'select_references')
        self.assertEqual(a['backend_capabilities']['max_input_images'],5)
        self.assertTrue(self.engine._index(rid)['capacity_updates'][0]['applied'])

    def test_resume_tolerates_field_order_but_rejects_changed_identity(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        original=self.base.list_fields
        def reordered(**kw):
            response=original(**kw);response['items'].reverse();return response
        self.base.list_fields=reordered
        self.assertEqual(self.engine.resume(rid)['request_id'],a['request_id'])
        def changed(**kw):
            response=reordered(**kw);response['items'][0]['field_id']='changed';return response
        self.base.list_fields=changed
        with self.assertRaisesRegex(ValueError,'field scope changed'):self.engine.resume(rid)

    def test_active_session_owns_table_even_when_second_run_selects_other_record(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        self.base.records[0]['record_id']='rec_2'
        with self.assertRaisesRegex(ValueError,'owned|another|active|table'):
            self.start()

    def legacy_checkpoint(self, record_id):
        path=task_state.canonical_state_path(self.root/'state','app_exact','tbl_exact',record_id)
        state=task_state.new_state(record_id=record_id,run_id='historical-legacy',
            source_tokens=['source_1'],target_tokens=['target_1'],started_at=runner.now())
        task_state.begin_attempt(state,target_token='target_1',classification='front',
            reference_tokens=['source_1'],prompt='historical paid request',model='legacy',updated_at=runner.now())
        task_state.save_state(path,state)
        return path

    def test_unselected_receiptless_legacy_checkpoint_preserved_through_completion(self):
        path=self.legacy_checkpoint('rec_old');before=path.read_bytes()
        rid,g=self.generation()
        a=self.import_candidate(rid,g)
        self.submit(rid,a,'qc',self.review(a))
        self.assertEqual(self.engine.next(rid)['action'],'completed')
        self.assertEqual(path.read_bytes(),before)
        self.assertEqual(len(self.base.outputs),1)

    def test_selected_legacy_checkpoint_blocks_entire_queue_before_download(self):
        path=self.legacy_checkpoint('rec_2');before=path.read_bytes()
        self.base=self.engine.base_factory(self.root)
        second=copy.deepcopy(self.base.records[0]);second['record_id']='rec_2'
        self.base.records.append(second)
        with self.assertRaisesRegex(ValueError,'legacy record'):
            self.start()
        self.assertEqual(self.base.downloads,[])
        self.assertEqual(path.read_bytes(),before)
        self.assertFalse(task_state.canonical_state_path(self.root/'state','app_exact','tbl_exact','rec_1').exists())
        self.assertFalse(task_state.table_claim_path(self.root/'state','app_exact','tbl_exact').exists())

    def test_receipted_legacy_checkpoint_remains_table_wide_blocker(self):
        task_state.claim_table_run(self.root/'state','app_exact','tbl_exact','historical-legacy','legacy',runs_root=self.root/'runs')
        path=self.legacy_checkpoint('rec_old');before=path.read_bytes()
        with self.assertRaisesRegex(ValueError,'claim|owned|paid'):
            self.start()
        self.assertEqual(path.read_bytes(),before)

    def test_crashed_preflight_does_not_claim_unrelated_legacy_budget(self):
        path=self.legacy_checkpoint('rec_old');before=path.read_bytes()
        task_state.claim_table_run(self.root/'state','app_exact','tbl_exact','crashed-preflight',
            'session',runs_root=self.root/'runs',legacy_record_ids=set())
        with mock.patch.object(task_state,'_claim_process_alive',return_value=False):
            rid=self.start()['run_id']
        self.assertEqual(self.engine.next(rid)['action'],'select_references')
        self.assertEqual(path.read_bytes(),before)

    def test_direct_legacy_generation_cannot_bypass_prepared_session_dispatch(self):
        rid,g=self.generation();entry=self.engine._index(rid)['queue'][0]
        with task_state.state_transaction(entry['state_file']) as state:
            with self.assertRaisesRegex(ValueError,'dispatch|session'):
                task_state.begin_attempt(state,target_token='target_1',classification='front',reference_tokens=['source_1'],prompt='legacy direct call',model='legacy-model',updated_at=runner.now())
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],0)

    def test_unknown_generation_retains_host_task_for_supported_query(self):
        caps=copy.deepcopy(CAPS);caps['generation']['supports_query']=True;self.capfile.write_text(json.dumps(caps))
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        p=self.root/'job.json';p.write_text(json.dumps({'outcome':'unknown','error':'host job is still pending','host_task_id':'job-123'}))
        self.engine.report_error(rid,g['request_id'],p)
        a=self.engine.next(rid)
        self.assertEqual(a['host_task_id'],'job-123')
        self.assertEqual(a['recovery'],'query_original_host_task')
        self.assertEqual(a['action'],'awaiting_result')
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)

    def test_comparison_pending_escapes_legacy_broad_exception_handling(self):
        from scripts import run_record
        from types import SimpleNamespace
        directory=self.root/'legacy-comparison';generated=directory/'generated_images';generated.mkdir(parents=True)
        context=run_record.RecordContext(directory,'rec_1',(0,));path=directory/'manifest.json'
        state=task_state.new_state(record_id='rec_1',run_id='legacy',source_tokens=['source_1'],target_tokens=['target_1'],started_at=runner.now())
        plan=runner.prompt_builder.TargetPlan('front',(runner.prompt_builder.SelectedReference('source_1','model'),),runner.prompt_builder.GarmentFacts((),()),None)
        task_state.record_target_plan(state,0,json.loads(runner.prompt_builder.serialize_plan(plan)))
        for ordinal in (1,2,3):
            task_state.begin_attempt(state,target_token='target_1',classification='front',reference_tokens=['source_1'],prompt='prompt',model='legacy-model',updated_at=runner.now())
            h=state['targets']['target_1']['attempt_history'][-1];candidate=generated/h['artifact_name'];_write_png(candidate,width=64+ordinal)
            report=runner.vision_qc.parse_report(json.dumps(qc(h['artifact_name'],score=70)),infographic=False)
            task_state.record_qc_report(state,0,run_record._report_payload(h,runner.sha(candidate),report))
            if ordinal<3:task_state.record_failure(state,target_token='target_1',error='QC rejected',updated_at=runner.now())
        task_state.save_state(path,state)
        pending=run_record.PendingAction({'action':'compare_candidates','request_id':'compare-host'})
        stop=threading.Event();services=run_record.RecordServices(object(),SimpleNamespace(compare=lambda req:pending),object(),SimpleNamespace(append=lambda *args,**kwargs:None),stop,runner.now)
        result=run_record._select_after_third_attempt(context,path,0,plan,services)
        self.assertIs(result,pending)
        self.assertFalse(stop.is_set())
        self.assertEqual(task_state.load_state(path)['targets']['target_1']['status'],'running')

    def legacy_runtime(self, worker):
        from scripts.run_table import TableRuntime,TableScheduler,TableConfig
        rid='legacy-'+runner.uuid.uuid4().hex;directory=self.root/'runs'/rid;directory.mkdir(parents=True)
        if self.base is None:self.base=BaseTransport(directory,self.image)
        self.base.run_dir=directory
        adapter=runner.materialization.ProductionTableAdapter(run_id=rid,run_dir=directory,runs_root=self.root/'runs',state_root=self.root/'state',base_service=self.base,ark_client=None)
        adapter.bind_shared_ark=lambda *args:None
        # The worker is real orchestration's planning boundary; external visual
        # transport is deliberately absent. Service factory retains finalizer.
        runtime=TableRuntime(adapter,self.base,object(),object(),worker=worker)
        return TableScheduler(runtime),TableConfig(URL,record_concurrency=1),adapter
    def test_session_first_start_blocks_legacy_planning_before_any_action(self):
        from scripts.run_record import RecordResult
        rid=self.start()['run_id']
        scheduler,config,adapter=self.legacy_runtime(lambda ctx,svc:self.fail('legacy planner must not start'))
        with self.assertRaises(runner.materialization.PreflightError):scheduler.run(config)
        self.assertEqual(self.engine.next(rid)['action'],'select_references')
    def test_legacy_first_planning_claim_blocks_other_view_record_then_releases(self):
        from scripts.run_record import RecordResult
        from concurrent.futures import ThreadPoolExecutor
        entered=threading.Event();finish=threading.Event()
        def worker(ctx,svc):
            entered.set();finish.wait(5);return RecordResult(ctx.record_id,'failed',0)
        scheduler,config,adapter=self.legacy_runtime(worker)
        with ThreadPoolExecutor(1) as executor:
            future=executor.submit(scheduler.run,config)
            self.assertTrue(entered.wait(3))
            self.base.records[0]['record_id']='rec_2'
            from urllib.parse import parse_qs,urlsplit
            self.base.resolve_base=lambda url:{'data':{'base_token':'app_exact','table_id':'tbl_exact','view_id':parse_qs(urlsplit(url).query)['view'][0]}}
            try:
                with self.assertRaisesRegex(ValueError,'claim|owned|active|table'):
                    self.engine.start(URL.replace('vew_exact','vew_other'),host='codex',planner='codex-session',generator='codex-session',reviewer='codex-session',capabilities_file=self.capfile)
            finally:finish.set()
            self.assertEqual(future.result(timeout=5).failed,1)
        self.assertEqual(self.start()['selected'],1)
    def test_legacy_preflight_failure_releases_unused_table_claim(self):
        scheduler,config,adapter=self.legacy_runtime(lambda *args:self.fail('no worker'))
        original=copy.deepcopy(self.base.records)
        self.base.records[0]['fields']['原图']=[{'file_token':False}]
        with self.assertRaises(runner.materialization.PreflightError):scheduler.run(config)
        self.base.records=original
        self.assertEqual(self.start()['selected'],1)
    def test_session_preflight_failure_releases_unused_claim(self):
        self.base=BaseTransport(self.root,self.image)
        original=copy.deepcopy(self.base.records)
        self.base.records[0]['fields']['原图']=[{'file_token':False}]
        with self.assertRaises(runner.materialization.PreflightError):self.start()
        self.base.records=original
        self.assertEqual(self.start()['selected'],1)
    def test_dead_legacy_startup_receipt_recovers_without_paid_checkpoint(self):
        import subprocess,sys
        code='from scripts import task_state; task_state.claim_table_run('+repr(str(self.root/'state'))+',"app_exact","tbl_exact","dead-start","legacy",runs_root='+repr(str(self.root/'runs'))+')'
        result=subprocess.run([sys.executable,'-c',code],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(self.start()['selected'],1)
    def test_dead_legacy_paid_checkpoint_requires_original_artifact_or_known_failure(self):
        import subprocess,sys
        code='''from pathlib import Path
from scripts import task_state
root=Path(%r)
task_state.claim_table_run(root/'state','app_exact','tbl_exact','dead-paid','legacy',runs_root=root/'runs')
p=task_state.canonical_state_path(root/'state','app_exact','tbl_exact','rec_1');p.parent.mkdir(parents=True,exist_ok=True)
s=task_state.new_state(record_id='rec_1',run_id='dead-paid',source_tokens=['source_1'],target_tokens=['target_1'],started_at='now')
task_state.begin_attempt(s,target_token='target_1',classification='front',reference_tokens=['source_1'],prompt='paid prompt',model='legacy-model',updated_at='now')
task_state.save_state(p,s)
'''%str(self.root)
        result=subprocess.run([sys.executable,'-c',code],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        with self.assertRaisesRegex(ValueError,'original|unknown|paid|recover'):self.start()
        p=task_state.canonical_state_path(self.root/'state','app_exact','tbl_exact','rec_1')
        state=task_state.load_state(p);self.assertEqual(state['targets']['target_1']['attempts'],1)
        task_state.record_failure(state,target_token='target_1',error='explicitly confirmed original generation failure',updated_at=runner.now());task_state.save_state(p,state)
        self.assertEqual(self.start()['selected'],1)
    def test_session_receipt_never_expires_unknown_generation_on_cli_process_exit(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        claim=task_state.table_claim_path(self.root/'state','app_exact','tbl_exact')
        data=json.loads(claim.read_text());data['pid']=99999999;runner.write_json(claim,data)
        with self.assertRaisesRegex(ValueError,'claim|owned|active|table'):self.start()
        self.assertEqual(self.engine.resume(rid)['request_id'],g['request_id'])
        self.assertEqual(self.engine.status(rid)['metrics']['generation_requests'],1)
    def test_short_claim_lock_not_held_through_legacy_planning(self):
        import fcntl
        from scripts.run_record import RecordResult
        from concurrent.futures import ThreadPoolExecutor
        entered=threading.Event();finish=threading.Event()
        def worker(ctx,svc):entered.set();finish.wait(5);return RecordResult(ctx.record_id,'failed',0)
        scheduler,config,adapter=self.legacy_runtime(worker)
        with ThreadPoolExecutor(1) as executor:
            future=executor.submit(scheduler.run,config);self.assertTrue(entered.wait(3))
            try:
                claim=task_state.table_claim_path(self.root/'state','app_exact','tbl_exact')
                with claim.with_name('.table-claim.lock').open('a+b') as lock:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);fcntl.flock(lock,fcntl.LOCK_UN)
            finally:finish.set()
            future.result(timeout=5)

    def test_finished_legacy_process_requires_checkpoint_recovery_without_pin_to_live_pid(self):
        from scripts.run_record import RecordResult
        def worker(ctx,svc):
            p=Path(ctx.task_dir)/'manifest.json';s=task_state.load_state(p)
            task_state.begin_attempt(s,target_token='target_1',classification='front',reference_tokens=['source_1'],prompt='paid',model='legacy',updated_at=runner.now());task_state.save_state(p,s)
            return RecordResult(ctx.record_id,'stopped',0)
        scheduler,config,adapter=self.legacy_runtime(worker)
        self.assertEqual(scheduler.run(config).stopped,1)
        claim=task_state.table_claim_path(self.root/'state','app_exact','tbl_exact')
        self.assertEqual(json.loads(claim.read_text())['phase'],'checkpointed')
        with self.assertRaisesRegex(ValueError,'original|paid|recover'):self.start()
        p=task_state.canonical_state_path(self.root/'state','app_exact','tbl_exact','rec_1');s=task_state.load_state(p)
        task_state.record_failure(s,target_token='target_1',error='original failure confirmed',updated_at=runner.now());task_state.save_state(p,s)
        self.assertEqual(self.start()['selected'],1)
    def test_dead_legacy_recovery_requires_decodable_original_artifact_and_preserves_attempt(self):
        import subprocess,sys
        code='''from pathlib import Path
from scripts import task_state
r=Path(%r)
task_state.claim_table_run(r/'state','app_exact','tbl_exact','dead-raster','legacy',runs_root=r/'runs')
p=task_state.canonical_state_path(r/'state','app_exact','tbl_exact','rec_1');p.parent.mkdir(parents=True,exist_ok=True)
s=task_state.new_state(record_id='rec_1',run_id='dead-raster',source_tokens=['source_1'],target_tokens=['target_1'],started_at='now')
task_state.begin_attempt(s,target_token='target_1',classification='front',reference_tokens=['source_1'],prompt='paid',model='legacy',updated_at='now');task_state.save_state(p,s)
'''%str(self.root)
        result=subprocess.run([sys.executable,'-c',code],cwd=Path(__file__).resolve().parents[1],capture_output=True,text=True);self.assertEqual(result.returncode,0,result.stderr)
        p=task_state.canonical_state_path(self.root/'state','app_exact','tbl_exact','rec_1');s=task_state.load_state(p);h=s['targets']['target_1']['attempt_history'][-1]
        artifact=self.root/'runs'/'dead-raster'/'rec_1'/'generated_images'/h['artifact_name'];artifact.parent.mkdir(parents=True);artifact.write_bytes(b'not a raster')
        with self.assertRaisesRegex(ValueError,'paid|original|recover'):task_state.claim_table_run(self.root/'state','app_exact','tbl_exact','recover','legacy',runs_root=self.root/'runs')
        _write_png(artifact)
        task_state.claim_table_run(self.root/'state','app_exact','tbl_exact','recover','legacy',runs_root=self.root/'runs')
        self.assertEqual(task_state.load_state(p)['targets']['target_1']['attempts'],1)
        self.assertEqual(task_state.load_state(p)['targets']['target_1']['status'],'running')

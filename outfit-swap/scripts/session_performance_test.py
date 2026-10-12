"""Performance protocol regressions: real state, fake transport, no model calls."""
import copy
import json
import unittest
from unittest import mock
from scripts import session_runner_test as fixtures
from scripts import session_runner as runner

class PerformanceTest(unittest.TestCase):
    # Reuse fixtures without running the compatibility suite twice.
    setUp=fixtures.SessionRunnerTest.setUp
    start=fixtures.SessionRunnerTest.start
    submit=fixtures.SessionRunnerTest.submit
    selection=fixtures.SessionRunnerTest.selection
    generation=fixtures.SessionRunnerTest.generation
    import_candidate=fixtures.SessionRunnerTest.import_candidate
    review=fixtures.SessionRunnerTest.review
    def compact_plan(self, action):
        value=self.selection(action)
        for key in ('request_id','input_digest'):value.pop(key)
        value['schema_version']=2
        return value

    def test_advance_compact_and_dispatch_payload(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        p=self.root/'compact.json';p.write_text(json.dumps(self.compact_plan(a)))
        result=self.engine.submit('plan',rid,a['request_id'],p,advance=True)
        self.assertTrue(result['accepted']);g=result['next_action']
        self.assertEqual(g['action'],'generate')
        claim=self.engine.dispatch(rid,g['request_id'])
        self.assertEqual(claim['invocation']['referenced_image_paths'],g['ordered_image_paths'])
        self.assertTrue(claim['invocation']['prompt'])
        self.assertNotIn('invocation',self.engine.dispatch(rid,g['request_id']))
        a=self.engine.submit_image(rid,g['request_id'],self.image,advance=True)['next_action']
        report=self.review(a)['report']
        for key in ('schema_version','candidate','exact_text','added_text','missing_text','instances_exact','panel_count_exact','panel_layout_exact'):report.pop(key)
        report['scores'].pop('text_layout')
        p.write_text(json.dumps({'schema_version':2,'report':report}))
        result=self.engine.submit('qc',rid,a['request_id'],p,advance=True)
        self.assertEqual(result['next_action']['action'],'completed')
        count=len(self.base.outputs)
        self.engine.submit('qc',rid,a['request_id'],p,advance=True)
        self.assertEqual(len(self.base.outputs),count)

    def test_invalid_compact_never_advances(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        p=self.root/'bad.json';p.write_text(json.dumps({'schema_version':2,'report':{}}))
        with mock.patch.object(self.engine,'next',side_effect=AssertionError('must not advance')):
            self.assertFalse(self.engine.submit('plan',rid,a['request_id'],p,advance=True)['accepted'])

    def test_second_target_uses_bound_profile(self):
        self.base=self.engine.base_factory(self.root)
        self.base.records[0]['fields']['爆款图'].append({'file_token':'target_2','name':'second.png'})
        rid,g=self.generation();a=self.import_candidate(rid,g)
        self.submit(rid,a,'qc',self.review(a));second=self.engine.next(rid)
        profile=second['source_profile']
        self.assertEqual(profile['garment_facts']['required'],['garment_type:dress'])
        data={'schema_version':2,'profile_id':profile['profile_id'],'classification':'side','selected_reference_ids':['source_001']}
        self.assertTrue(self.submit(rid,second,'plan',data)['accepted'])
        self.assertEqual(self.engine.next(rid)['action'],'generate')

    def test_timing_separates_host_and_unknown(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        stats=self.engine.status(rid)['metrics']['timing']
        self.assertIsNone(stats['generation_host_ms'])
        timing=self.root/'timing.json'
        request=self.engine._locate(self.engine._index(rid),g['request_id'])[2]
        started=request['dispatched_at']
        timing.write_text(json.dumps({'request_id':g['request_id'],'started_at':started,'finished_at':started}))
        self.engine.submit_image(rid,g['request_id'],self.image,timing_file=timing)
        stats=self.engine.status(rid)['metrics']['timing']
        self.assertEqual(stats['generation_host_ms'],0)
        self.assertEqual(stats['generation_host_observed'],1)
        self.assertGreaterEqual(stats['generation_request_ms'],0)
        self.assertTrue(stats['requests'])

    def test_compact_qc_never_defaults_missing_visual_gate(self):
        rid,g=self.generation();a=self.import_candidate(rid,g)
        from scripts.session_performance import expand_submission
        request=self.engine._locate(self.engine._index(rid),a['request_id'])[2]
        report=self.review(a)['report']
        for key in ('schema_version','candidate','exact_text','added_text','missing_text','instances_exact','panel_count_exact','panel_layout_exact'):report.pop(key)
        report['scores'].pop('text_layout')
        for field in list(report):
            bad=copy.deepcopy(report);bad.pop(field)
            with self.assertRaises(ValueError):expand_submission('qc',{'schema_version':2,'report':bad},request)
        with self.assertRaises(ValueError):expand_submission('qc',{'schema_version':2,'report':report},request,infographic=True)
        report['critical_defects']=['identity_changed']
        report['primary_defect']='identity_changed'
        self.assertTrue(self.submit(rid,a,'qc',{'schema_version':2,'report':report})['accepted'])
        self.assertEqual(self.engine.next(rid)['action'],'generate')
        self.assertEqual(self.base.outputs,[])

    def test_advance_failure_retains_submission(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        p=self.root/'compact.json';p.write_text(json.dumps(self.compact_plan(a)))
        with mock.patch.object(self.engine,'next',side_effect=OSError('interrupted')):
            result=self.engine.submit('plan',rid,a['request_id'],p,advance=True)
        self.assertTrue(result['accepted']);self.assertEqual(result['next_action']['reason'],'advance_pending')
        self.assertEqual(self.engine.next(rid)['action'],'generate')

    def test_profile_remaps_ids_and_invalidates_content_and_version(self):
        from scripts import session_performance as perf
        rid,g=self.generation()
        index=self.engine._index(rid);entry=index['queue'][0]
        state=runner.task_state.load_state(entry['state_file'])
        env=index['capabilities']['visual_model']
        first=perf.source_profile(state,entry,env)
        renamed=copy.deepcopy(entry);renamed['images']['source'][0]['local_id']='source_009'
        profile=perf.source_profile(state,renamed,env)
        self.assertEqual(profile['source_evidence'][0]['source_id'],'source_009')
        renamed['images']['source'][0]['sha256']='0'*64
        self.assertIsNone(perf.source_profile(state,renamed,env))
        self.assertIsNone(perf.source_profile(state,entry,{**env,'model':'other'}))
        with mock.patch.object(perf,'PROFILE_VERSION',2):self.assertIsNone(perf.source_profile(state,entry,env))
        self.assertIsNotNone(first)

    def test_wrong_profile_rejected_and_pending_bytes_checked(self):
        rid=self.start()['run_id'];a=self.engine.next(rid)
        data={'schema_version':2,'profile_id':'wrong','classification':'side','selected_reference_ids':['source_001']}
        self.assertFalse(self.submit(rid,a,'plan',data)['accepted'])
        # A changed image is rejected even though compact input omits hashes.
        with open(a['source_images'][0]['path'],'ab') as f:f.write(b'changed')
        self.assertFalse(self.submit(rid,a,'plan',self.compact_plan(a))['accepted'])

    def test_bad_host_timing_does_not_import_and_conflict_does_not_replace(self):
        rid,g=self.generation();self.engine.dispatch(rid,g['request_id'])
        p=self.root/'host.json';p.write_text(json.dumps({'request_id':'wrong','started_at':'2026-10-07T00:00:00+00:00','finished_at':'2026-10-07T00:00:01+00:00'}))
        with self.assertRaises(ValueError):self.engine.submit_image(rid,g['request_id'],self.image,timing_file=p)
        self.assertEqual(self.engine.next(rid)['action'],'awaiting_result')
        self.engine.submit_image(rid,g['request_id'],self.image)
        self.assertIsNone(self.engine.status(rid)['metrics']['timing']['generation_host_ms'])

    def test_telemetry_rejects_unbounded_request_id(self):
        from scripts.event_log import EventLog, EventLogError
        with self.assertRaises(EventLogError):EventLog(self.root/'log').append('session_span_started',phase='submit',request_id='Bearer secret value')

    def test_three_target_loop_uses_13_commands_and_one_full_source_analysis(self):
        self.base=self.engine.base_factory(self.root)
        self.base.records[0]['fields']['爆款图'].extend([
            {'file_token':'target_2','name':'two.png'}, {'file_token':'target_3','name':'three.png'}])
        rid=self.start()['run_id'];action=self.engine.next(rid);commands=1;full_analyses=0
        p=self.root/'result.json'
        for _ in range(3):
            profile=action['source_profile']
            if profile:
                data={'schema_version':2,'profile_id':profile['profile_id'],'classification':'front','selected_reference_ids':['source_001']}
            else:data=self.compact_plan(action);full_analyses+=1
            p.write_text(json.dumps(data))
            g=self.engine.submit('plan',rid,action['request_id'],p,advance=True)['next_action'];commands+=1
            self.assertTrue(self.engine.dispatch(rid,g['request_id'])['should_invoke']);commands+=1
            qc=self.engine.submit_image(rid,g['request_id'],self.image,advance=True)['next_action'];commands+=1
            p.write_text(json.dumps(self.review(qc)))
            action=self.engine.submit('qc',rid,qc['request_id'],p,advance=True)['next_action'];commands+=1
        self.assertEqual(action['action'],'completed');self.assertEqual(commands,13);self.assertEqual(full_analyses,1)
        timing=action['metrics']['timing']
        self.assertIsNotNone(timing['wall_ms']);self.assertEqual(len(timing['requests']),9)
        self.assertEqual(timing['generation_host_unobserved'],3)
        for phase in ('scope_read','download','submit','import','upload','detail_update','readback','terminal_write'):
            self.assertIn(phase,timing['operation_ms'])

    def test_compact_infographic_preserves_all_exactness_fields(self):
        from scripts.session_performance import expand_submission
        rid,g=self.generation();a=self.import_candidate(rid,g)
        request=self.engine._locate(self.engine._index(rid),a['request_id'])[2]
        full=self.review(a);report=copy.deepcopy(full['report'])
        report.update(exact_text=True,added_text=[],missing_text=[],instances_exact=True,panel_count_exact=True,panel_layout_exact=True)
        report['scores']['text_layout']=99
        report.pop('candidate');report.pop('schema_version')
        value=expand_submission('qc',{'schema_version':2,'report':report},request,infographic=True)
        validated=runner.session_protocol.validate_review(json.dumps(value),request_id=a['request_id'],candidate_sha256=a['candidate_sha256'],plan_digest=a['plan_digest'],input_digest=a['input_digest'],review_round=a['review_round'],candidate=a['candidate_alias'],infographic=True)
        self.assertTrue(runner.vision_qc.early_accept(validated,infographic=True))
        report['exact_text']=False
        value=expand_submission('qc',{'schema_version':2,'report':report},request,infographic=True)
        validated=runner.session_protocol.validate_review(json.dumps(value),request_id=a['request_id'],candidate_sha256=a['candidate_sha256'],plan_digest=a['plan_digest'],input_digest=a['input_digest'],review_round=a['review_round'],candidate=a['candidate_alias'],infographic=True)
        self.assertFalse(runner.vision_qc.early_accept(validated,infographic=True))

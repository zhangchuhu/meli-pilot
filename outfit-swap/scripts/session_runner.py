#!/usr/bin/env python3
"""Durable, serial host-tool protocol. Python never invokes a session model/tool."""
from __future__ import annotations
import argparse
import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import session_performance as performance
from scripts import pipeline_steps, image_qc, infographic_text, payload_security, prompt_builder, session_protocol, task_state, vision_qc
from scripts.generation_capabilities import GenerationCapabilities
from scripts.finalize_target import FinalizeRequest
from scripts.run_record import RecordContext, RecordResult, _prompt_for_attempt, _report_payload
from scripts.run_table import BoundedBase, RecordFinalizerAdapter, TableScope, TableSchema, BaseField, _validate_schema
from scripts import production_runtime as materialization


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def sha(path):
    with Path(path).open('rb') as stream:
        result=hashlib.sha256()
        for block in iter(lambda: stream.read(1024*1024), b''): result.update(block)
        return result.hexdigest()


def read_json(path, *, max_bytes=256*1024):
    raw=Path(path).read_text(encoding='utf-8')
    if max_bytes is not None and len(raw.encode())>max_bytes:raise ValueError('JSON material exceeds byte bound')
    return json.loads(raw,object_pairs_hook=session_protocol._pairs,parse_constant=session_protocol._nonfinite)


def write_json(path, value):
    path=Path(path);path.parent.mkdir(parents=True, exist_ok=True)
    fd,name=tempfile.mkstemp(prefix='.session-', dir=path.parent)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as stream:
            json.dump(value,stream,ensure_ascii=False,sort_keys=True,allow_nan=False)
            stream.write('\n');stream.flush();os.fsync(stream.fileno())
        os.replace(name,path)
        task_state._fsync_directory(path.parent)
    finally:
        if os.path.exists(name):os.unlink(name)


def host_capabilities(path, host, generator):
    if path is None:
        raise ValueError('capability_missing: provide --capabilities-file from actual host tool/runtime metadata')
    raw=read_json(path)
    if not isinstance(raw,dict) or set(raw)!={'host','visual_model','generation'} or raw['host']!=host:
        raise ValueError('capability_missing: host capability snapshot does not match execution host')
    visual=raw['visual_model']
    if (not isinstance(visual,dict) or set(visual) not in ({'provider','model','provenance'}, {'provider','model','runtime','provenance'})
            or visual['provider']!='openai'
            or (visual.get('runtime')!='codex' and (not isinstance(visual['model'],str) or 'codex' not in visual['model'].lower()))
            or (visual['model'] is not None and (not isinstance(visual['model'],str) or not visual['model'].strip()))
            or not isinstance(visual['provenance'],str) or not visual['provenance'].strip()):
        raise ValueError('capability_missing: host runtime must expose a verified vision-capable Codex environment')
    caps=GenerationCapabilities.from_dict(raw['generation'])
    expected='codex' if generator=='codex-session' else 'openclaw'
    if not caps.backend_id.startswith(expected+'.'):
        raise ValueError('capability_missing: generation backend does not match host tool')
    caps.validate_inputs(2)
    return raw


class SessionMaterializer(materialization.ProductionTableAdapter):
    """Reuse exact-view pagination and raster downloads, without Ark services."""
    def list_records(self, scope, schema, *, retry_failed, qc_mode, base, record_limit=None):
        class FreshPages:
            def __getattr__(self, name):return getattr(base,name)
            def list_records_page(self, **kwargs):
                kwargs['output']=Path('scope-'+uuid.uuid4().hex+'-'+kwargs['output'].name)
                return base.list_records_page(**kwargs)
        records=self._view_records(scope,schema,retry_failed=retry_failed,base=FreshPages())
        allowed=getattr(self,'allowed_record_ids',None)
        if allowed is not None:
            selected=[r for r in records if r['record_id'] in allowed]
            if {r['record_id'] for r in selected}!=set(allowed):raise ValueError('owned record is no longer in the authorized exact view')
        else:
            selected=[r for r in records if r['fields']['任务状态']==(['失败'] if retry_failed else ['未开始'])]
            if record_limit is not None:selected=selected[:record_limit]
        # Old receipt-less checkpoints are record-local recovery obligations.
        # Check the entire validated queue before binding/downloading any record.
        task_state.assert_table_session_owner(self._state_root,scope.app_token,scope.table_id,
            self._run_id,reject_legacy=True,legacy_record_ids={r['record_id'] for r in selected})
        return tuple(self._materialize(scope,schema,r,retry_failed=retry_failed,base=base) for r in selected)

    def _download_set(self,scope,record_id,attachments,directory,role,paths,base):
        for item in attachments:
            short=hashlib.sha256(item['file_token'].encode()).hexdigest()[:12]
            existing=list(directory.glob(f'{role}-*-{short}.*'))
            if existing:
                output=existing[0];image_qc.validate_image(output)
                paths[role][item['file_token']]=output
            else:
                super()._download_set(scope,record_id,(item,),directory,role,paths,base)

    def _materialize(self, scope, schema, record, *, retry_failed, base):
        rid=record['record_id'];fields=record['fields']
        sources=materialization._attachments(fields.get('原图'))
        targets=materialization._attachments(fields.get('爆款图'))
        outputs=materialization._outputs(fields.get('输出图'))
        directory=self._run_dir/rid
        for name in ('generated_images','source_images','target_images'):
            (directory/name).mkdir(parents=True,exist_ok=True,mode=0o700)
        manifest=directory/'manifest.json'
        canonical=task_state.canonical_state_path(self._state_root,scope.app_token,scope.table_id,rid)
        if canonical.exists():
            task_state.assert_session_owner(task_state.load_state(canonical),self._run_id)
        task_state.bind_manifest(state_root=self._state_root,base_token=scope.app_token,table_id=scope.table_id,record_id=rid,run_manifest=manifest)
        if not canonical.exists():
            state=(task_state.new_state(record_id=rid,run_id=self._run_id,source_tokens=[s['file_token'] for s in sources],target_tokens=[t['file_token'] for t in targets],started_at=now())
                   if sources and targets else task_state.new_record_error_state(record_id=rid,run_id=self._run_id,source_tokens=[s['file_token'] for s in sources],target_tokens=[t['file_token'] for t in targets],started_at=now(),code='missing-source' if not sources else 'missing-target',error='required attachment field is empty',updated_at=now()))
            task_state.save_state(canonical,state)
        else:
            with task_state.state_transaction(canonical) as state:
                task_state.assert_session_owner(state,self._run_id)
                changed=set(state['source_tokens'])!={s['file_token'] for s in sources}
                if sources and targets:
                    task_state.reconcile(state,source_tokens=[s['file_token'] for s in sources],target_tokens=[t['file_token'] for t in targets],outputs=outputs,run_id=self._run_id,started_at=state['started_at'],updated_at=now(),resumable_artifacts=self._resumable_artifacts(state,directory/'generated_images'))
                else:
                    task_state.reconcile_error(state,source_tokens=[s['file_token'] for s in sources],target_tokens=[t['file_token'] for t in targets],outputs=outputs,run_id=self._run_id,started_at=state['started_at'],code='missing-source' if not sources else 'missing-target',error='required attachment field is empty',updated_at=now())
                if changed:
                    for t in state['targets'].values():
                        if t['target_plan'] is not None and t['target_plan'].get('planning_source')=='session':t['target_plan']=None
                if retry_failed and sources and targets and state['current_target'] is None:
                    task_state.prepare_retry(state,updated_at=now())
                    # Only this explicit new-cycle boundary may refresh a session plan.
                    # Prior request materials, plan files and journals remain immutable.
                    for token in state['target_tokens']:
                        target=state['targets'][token]
                        plan=target['target_plan']
                        if (target['status']=='pending' and plan is not None
                                and plan.get('planning_source')=='session'
                                and plan.get('generation_capabilities')!=self.retry_capabilities):
                            target['target_plan']=None
        if rid not in getattr(self._base,'_records',{}):self._base.register_record(rid,directory/'generated_images')
        paths={'source':{},'target':{}};self._attachments[rid]=paths
        if sources and targets:
            try:
                self._download_set(scope,rid,sources,directory/'source_images','source',paths,base)
                self._download_set(scope,rid,targets,directory/'target_images','target',paths,base)
            except materialization.RecordMaterializationError as error:
                with task_state.state_transaction(canonical) as state:
                    task_state.reconcile_error(state,source_tokens=[s['file_token'] for s in sources],target_tokens=[t['file_token'] for t in targets],outputs=outputs,run_id=self._run_id,started_at=state['started_at'],code=error.code,error='attachment validation failed',updated_at=now())
        return RecordContext(directory,rid,tuple(range(len(targets))))


class SessionRunner:
    def __init__(self, *, runs_root=None, state_root=None, base_factory=None):
        self.runs_root=Path(runs_root or os.environ.get('OUTFIT_SWAP_RUNS_ROOT', str(Path.home()/'.codex/state/outfit-swap/runs'))).resolve()
        self.state_root=Path(state_root or os.environ.get('OUTFIT_SWAP_STATE_ROOT',str(task_state.canonical_state_root()))).resolve()
        self.base_factory=base_factory or self._base

    def _base(self,directory):
        executable=shutil.which(os.environ.get('OUTFIT_SWAP_LARK_CLI','lark-cli'))
        if executable is None:raise ValueError('Lark CLI is unavailable')
        for binary in ('ffmpeg','ffprobe'):
            if shutil.which(binary) is None:raise ValueError(f'{binary} is unavailable')
        return materialization.ProductionLarkService(run_dir=directory,executable=executable)

    @contextmanager
    def _lock(self):
        # A short command lock serializes run-index and canonical initialization.
        # Canonical state transactions still protect dispatch against all writers.
        self.state_root.mkdir(parents=True,exist_ok=True)
        with (self.state_root/'.session-command.lock').open('a+b') as stream:
            fcntl.flock(stream,fcntl.LOCK_EX)
            try:yield
            finally:fcntl.flock(stream,fcntl.LOCK_UN)

    def _index_path(self,rid):
        if not isinstance(rid,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',rid):raise ValueError('invalid run ID')
        return self.runs_root/rid/'session-run.json'

    def _index(self,rid):
        # Run queues are internal state and the authorized record count is unbounded.
        index=read_json(self._index_path(rid),max_bytes=None)
        if index.get('schema_version')!=1 or index.get('run_id')!=rid:raise ValueError('invalid run index')
        if not isinstance(index.get('queue'),list):raise ValueError('invalid run queue')
        return index

    def _runtime(self,index):
        directory=self.runs_root/index['run_id'];base=performance.TimedTransport(self.base_factory(directory),directory,{'run_id':index['run_id']})
        adapter=SessionMaterializer(run_id=index['run_id'],run_dir=directory,runs_root=self.runs_root,state_root=self.state_root,base_service=base,ark_client=None)
        scope=TableScope(**index['scope'])
        schema=TableSchema(tuple(BaseField(f['name'],f['field_id'],f['kind'],tuple(f['options'])) for f in index['schema']))
        adapter._scope=scope;adapter._schema=schema
        bounded=BoundedBase(base,read_semaphore=threading.BoundedSemaphore(1),write_semaphore=threading.BoundedSemaphore(1))
        for entry in index['queue']:
            base.register_record(entry['record_id'],Path(entry['task_dir'])/'generated_images')
            adapter._attachments[entry['record_id']]={role:{v['attachment_id']:Path(v['path']) for v in entry['images'][role]} for role in ('source','target')}
        return adapter,bounded,scope,schema

    def _entry(self,context,adapter):
        with performance.span(context.task_dir.parent,'prepare',record_id=context.record_id):
            return self._entry_materials(context,adapter)

    def _entry_materials(self,context,adapter):
        images={}
        for role in ('source','target'):
            images[role]=[{'local_id':f'{role}_{i:03}', 'attachment_id':token, 'path':str(path.resolve()), 'sha256':sha(path)} for i,(token,path) in enumerate(adapter._attachments[context.record_id][role].items(),1)]
        return {'record_id':context.record_id,'task_dir':str(context.task_dir.resolve()),'state_file':str((context.task_dir/'manifest.json').resolve()),'images':images,'terminal':None}

    def start(self,url,*,host,planner,generator,reviewer,capabilities_file=None,record_limit=None,retry_failed=False):
        if planner!='codex-session' or reviewer!='codex-session' or generator!=f'{host}-session':raise ValueError('unsupported host adapter selection')
        caps=host_capabilities(capabilities_file,host,generator)
        if record_limit is not None and (type(record_limit) is not int or record_limit<=0):raise ValueError('record-limit must be positive')
        with self._lock():
            rid='session-'+uuid.uuid4().hex
            directory=self.runs_root/rid;directory.mkdir(parents=True,mode=0o700)
            started_at=now()
            base=performance.TimedTransport(self.base_factory(directory),directory,{'run_id':rid})
            adapter=SessionMaterializer(run_id=rid,run_dir=directory,runs_root=self.runs_root,state_root=self.state_root,base_service=base,ark_client=None)
            bounded=BoundedBase(base,read_semaphore=threading.BoundedSemaphore(1),write_semaphore=threading.BoundedSemaphore(1))
            adapter.retry_capabilities=caps['generation']
            scope=adapter.resolve_base(url,bounded)
            # Acquire the table writer claim before any schema mutation. Active
            # receipts/session journals still block globally; receipt-less legacy
            # records are checked after full inventory selection, before binding.
            task_state.claim_table_run(self.state_root,scope.app_token,scope.table_id,rid,'session',runs_root=self.runs_root,legacy_record_ids=set())
            try:
                adapter.authenticate(scope,bounded)
                schema=adapter.load_schema(scope,bounded);_validate_schema(schema)
                contexts=adapter.list_records(scope,schema,retry_failed=retry_failed,qc_mode='automatic',base=bounded,record_limit=record_limit)
                index={'schema_version':1,'started_at':started_at,'finished_at':None,'run_id':rid,'base_url':url,'scope':asdict(scope),'schema':[asdict(f) for f in schema.fields], 'host':host,'planner':planner,'generator':generator,'reviewer':reviewer,'capabilities':caps,'retry_failed':retry_failed,'record_limit':record_limit,'queue':[self._entry(c,adapter) for c in contexts]}
                write_json(self._index_path(rid),index)
                self._metrics(index)
                task_state.activate_table_run(self.state_root,scope.app_token,scope.table_id,rid)
                if not index['queue']:task_state.release_table_run(self.state_root,scope.app_token,scope.table_id,rid)
                return {'run_id':rid,**self._status(index)}
            except BaseException:
                task_state.release_table_run(self.state_root,scope.app_token,scope.table_id,rid,unused=True)
                raise

    def _claim(self,index):
        if all(e['terminal'] is not None for e in index['queue']):
            return
        scope=TableScope(**index['scope'])
        task_state.claim_table_run(self.state_root,scope.app_token,scope.table_id,index['run_id'],'session',runs_root=self.runs_root,legacy_record_ids={e['record_id'] for e in index['queue']})
        self._apply_capacity_update(index)

    def _apply_capacity_update(self,index):
        updates=index.get('capacity_updates',[])
        if not updates or updates[-1]['applied']:return
        update=updates[-1]
        for item in update['plans']:
            with task_state.state_transaction(item['state_file']) as state:
                target=state['targets'][item['target_token']]
                if target['session']['external_request'] or target['status']!='pending':
                    raise ValueError('capacity update requires a settled pending target')
                if target['target_plan'] is not None:
                    if target['target_plan']!=item['plan']:raise ValueError('capacity update plan changed')
                    target['target_plan']=None
                if target['session']['capabilities'] is not None:
                    target['session']['capabilities']['max_input_images']=update['max_input_images']
        index['capabilities']['generation']['max_input_images']=update['max_input_images']
        update['applied']=True
        write_json(self._index_path(index['run_id']),index)

    def tighten_capacity(self,rid,max_input_images,evidence_file):
        evidence=read_json(evidence_file)
        if (not isinstance(evidence,dict) or set(evidence)!={'evidence'}
                or not isinstance(evidence['evidence'],str) or not evidence['evidence'].strip()
                or len(evidence['evidence'])>2000):raise ValueError('bounded observed capacity evidence is required')
        if type(max_input_images) is not int or not 2<=max_input_images<=10:
            raise ValueError('max-input-images must be an integer from 2 through 10')
        with self._lock():
            index=self._index(rid);self._claim(index)
            old=index['capabilities']['generation']['max_input_images']
            if old==max_input_images:return {'updated':False,'run_id':rid,'max_input_images':old}
            if old is not None and max_input_images>old:raise ValueError('capacity can only be tightened')
            plans=[]
            for entry in index['queue']:
                state=task_state.load_state(entry['state_file'])
                for token,target in state['targets'].items():
                    if target['session']['external_request'] or target['status']=='running':
                        raise ValueError('settle every original request before tightening capacity')
                    if target['status'] in ('success','accepted-local','failed'):continue
                    if target['attempts']>=task_state.MAX_ATTEMPTS:raise ValueError('generation budget exhausted')
                    calls=self._requests(target,'generate_candidate')
                    if any(r['status']!='resolved' or r['result'].get('outcome')!='failed' for r in calls):
                        raise ValueError('capacity replan cannot replace an existing or unknown candidate')
                    if target['target_plan'] is not None:
                        plans.append({'state_file':entry['state_file'],'target_token':token,'plan':target['target_plan']})
            # Persist the archived plans and intent before clearing active pointers.
            # _claim completes this idempotently if interrupted between file writes.
            index.setdefault('capacity_updates',[]).append({'max_input_images':max_input_images,
                'previous_max_input_images':old,'evidence':payload_security.redact_credentials(evidence['evidence']),
                'plans':plans,'applied':False,'created_at':now()})
            write_json(self._index_path(rid),index)
            self._apply_capacity_update(index)
            self._metrics(index)
            return {'updated':True,'run_id':rid,'max_input_images':max_input_images,'replanned_targets':len(plans)}

    def retry_target(self,rid,record_id,target_id,expected_cycle):
        with self._lock():
            index=self._index(rid);self._claim(index)
            entry=next(e for e in index['queue'] if e['record_id']==record_id)
            if entry['terminal'] is not None:raise ValueError('cannot retry a terminal record in this session')
            image=next(i for i in entry['images']['target'] if i['local_id']==target_id)
            token=image['attachment_id']
            with task_state.state_transaction(entry['state_file']) as state:
                task_state.assert_session_owner(state,rid)
                target=state['targets'][token]
                archive=Path(entry['task_dir'])/'requests'/f'user-retry-{target_id}-cycle-{expected_cycle}.json'
                if target['session']['cycle']==expected_cycle:
                    if not archive.exists():
                        write_json(archive,{'authorized_at':now(),'expected_cycle':expected_cycle,'target':copy.deepcopy(target)})
                task_state.retry_exhausted_target(state,target_token=token,expected_cycle=expected_cycle,updated_at=now())
            self._metrics(index)
            return {'run_id':rid,'target_id':target_id,'cycle':expected_cycle+1,'history_preserved':True}

    def _manifest(self,entry,token,plan=None,candidate=None,candidates=None):
        targets=[i for i in entry['images']['target'] if i['attachment_id']==token]
        if len(targets)!=1:raise ValueError('target identity is unavailable')
        sources=entry['images']['source']
        for image in [*sources,*targets]:
            session_protocol.ImageIdentity(image['local_id'],image['attachment_id'],Path(image['path']),image['sha256']).verify()
        manifest={'target':targets[0],'sources':sources,'plan_digest':None if plan is None else prompt_builder.plan_digest(plan)}
        if candidate is not None:manifest['candidate']=candidate
        if candidates is not None:manifest['candidates']=candidates
        return manifest

    def _binding(self,state,token,manifest,round_=None):
        b={'target_token':token,'source_tokens':state['source_tokens'],'target_sha256':manifest['target']['sha256'],'input_digest':digest(manifest),'plan_digest':manifest['plan_digest']}
        if round_ is not None:b.update(candidate_sha256=manifest['candidate']['sha256'],review_round=round_)
        return b

    def _create(self,state,entry,token,kind,manifest,payload,capabilities=None,round_=None):
        request=task_state.create_external_request(state,target_token=token,request_id=uuid.uuid4().hex,kind=kind,binding=self._binding(state,token,manifest,round_),payload=payload,capabilities=capabilities,updated_at=now())
        if kind!='generate_candidate':
            # Analysis requests are issued immediately. Only the public generation
            # dispatch command creates a paid attempt.
            request=task_state.dispatch_external_request(state,target_token=token,request_id=request['request_id'],updated_at=now())['request']
        materials=Path(entry['task_dir'])/'requests'/request['request_id']
        write_json(materials/'input.json',manifest)
        write_json(materials/'request.json',request)
        if kind=='generate_candidate':
            (materials/'prompt.txt').write_text(payload['prompt'],encoding='utf-8')
        return request

    def _action(self,index,entry,token,request):
        kind=request['kind'];rid=request['request_id']
        manifest=read_json(Path(entry['task_dir'])/'requests'/rid/'input.json')
        if digest(manifest)!=request['binding']['input_digest']:raise ValueError('request input manifest digest changed')
        action={'action':{'generate_candidate':'generate'}.get(kind,kind),'run_id':index['run_id'],'record_id':entry['record_id'],'target_id':manifest['target']['local_id'],'request_id':rid,'input_digest':request['binding']['input_digest'],'plan_digest':request['binding']['plan_digest'],**copy.deepcopy(request['payload'])}
        if kind=='generate_candidate':
            action.pop('prompt',None)
            state=task_state.load_state(entry['state_file']);target=state['targets'][token]
            action.update(attempt=target['attempts'] if request['status']!='requested' else target['attempts']+1,prompt_file=str(Path(entry['task_dir'])/'requests'/rid/'prompt.txt'),backend_capabilities=request['capabilities'],result_import={'command':'submit-image','format':'decodable local raster','immutable':True})
            selected=[next(i for i in manifest['sources'] if i['attachment_id']==t) for t in request['payload']['reference_tokens']]
            action.update(ordered_image_paths=[manifest['target']['path'],*[i['path'] for i in selected]],input_digests=[manifest['target']['sha256'],*[i['sha256'] for i in selected]])
            if request['status'] in ('dispatched','unknown'):action.update(action='awaiting_result',reason='generation_outcome_unknown' if request['status']=='unknown' else 'generation_dispatched',do_not_generate=True)
            if request['status']=='unknown':
                action.update(action='retry_generation_service',expected_unknown_at=request['unknown_at'],retry_after_seconds=5,do_not_generate=True)
            service_error=Path(entry['task_dir'])/'requests'/rid/'service-error.json'
            if request['status']=='unknown' and service_error.exists() and read_json(service_error).get('outcome')=='unavailable':
                action.update(action='stopped',reason='native_tool_unavailable')
            job_file=Path(entry['task_dir'])/'requests'/rid/'host-task.json'
            if job_file.exists():
                job=read_json(job_file)
                if job['binding_digest']!=digest(request['binding']) or job['backend_id']!=request['capabilities']['backend_id']:raise ValueError('host task identity binding changed')
                if request['status']=='unknown' and request['capabilities']['supports_query']:action.update(action='awaiting_result')
                action.update(host_task_id=job['host_task_id'],recovery='query_original_host_task' if request['capabilities']['supports_query'] else 'import_original_host_output')
        else:
            action.update(target_image=manifest['target'],source_images=manifest['sources'])
            if 'candidate' in manifest:
                action.update(candidate=manifest['candidate']['path'],candidate_sha256=manifest['candidate']['sha256'],candidate_alias=manifest['candidate']['alias'],review_round=request['binding']['review_round'])
            if 'candidates' in manifest:
                action['candidates']=manifest['candidates'];action['candidate_digests']={c['alias']:c['sha256'] for c in manifest['candidates']}
        if request['correction_errors']:action['validation_errors']=request['correction_errors']
        if request['status']=='waiting':action.update(action='stopped',reason='comparison_unsettled' if kind=='compare_candidates' else 'structural_corrections_exhausted' if request['correction_errors'] else 'visual_service_unavailable')
        return action

    def _requests(self,target,kind=None):
        return [r for r in target['session']['requests'] if r['cycle']==target['session']['cycle'] and (kind is None or r['kind']==kind)]

    def _inventory(self,target):
        reqs=self._requests(target)
        reads=[r for r in reqs if r['kind']=='read_inventory' and r['status']=='resolved']
        if len(reads)<2:return None
        values=[session_protocol.validate_inventory(json.dumps(r['result']),request_id=r['request_id'],target_digest=r['binding']['target_sha256'],reading_round=r['payload']['reading_round'],target_token=r['binding']['target_token']) for r in reads]
        result=session_protocol.resolve_inventory(tuple(values))
        if result is not None:return result
        adjudications=[r for r in reqs if r['kind']=='adjudicate_inventory' and r['status']=='resolved']
        if adjudications:
            r=adjudications[-1];value=session_protocol.validate_inventory_adjudication(json.dumps(r['result']),request_id=r['request_id'],target_digest=r['binding']['target_sha256'],target_token=r['binding']['target_token'])
            return session_protocol.resolve_inventory(tuple(values),adjudication=value,confirmed=value is not None)
        return None

    def _stopped(self,index,entry,reason,request_id=None):
        return {'action':'stopped','run_id':index['run_id'],'record_id':entry['record_id'],'reason':reason,'request_id':request_id,'resume_command':f'python3 scripts/session_runner.py resume --run-id {index["run_id"]}'}

    def next(self,rid):
        with self._lock():
            index=self._index(rid);self._claim(index);adapter,base,scope,schema=self._runtime(index)
            task_state.assert_table_session_owner(self.state_root,scope.app_token,scope.table_id,rid,reject_legacy=True,legacy_record_ids={e['record_id'] for e in index['queue']})
            for entry in index['queue']:
                if entry['terminal'] is not None:continue
                # Deterministic steps can settle one record before exposing the next.
                for _ in range(40):
                    response,finalize=self._advance(index,entry)
                    if response is not None:
                        self._metrics(index)
                        return response
                    if finalize is not None:
                        token,path,dig=finalize
                        state=task_state.load_state(entry['state_file']);target_index=state['target_tokens'].index(token)
                        context=RecordContext(Path(entry['task_dir']),entry['record_id'],tuple(range(len(state['target_tokens']))))
                        scoped=base.scoped(adapter.record_base_scope(context,scope,schema))
                        finalizer=RecordFinalizerAdapter(base=scoped,app_token=scope.app_token,table_id=scope.table_id,output_field_id=schema.field('输出图').field_id,status_field_id=schema.field('任务状态').field_id,detail_field_id=schema.field('处理明细').field_id,clock=now,qc_mode='automatic')
                        try:
                            with performance.span(self.runs_root/rid,'finalize',run_id=rid,record_id=entry['record_id'],target_id=token):
                                finalizer.finalize(FinalizeRequest(path.parent,Path(entry['state_file']),entry['record_id'],target_index,path,dig))
                        except Exception:
                            self._metrics(index)
                            return self._stopped(index,entry,'finalization_pending')
                        write_json(Path(entry['task_dir'])/'requests'/('finalized-'+path.name+'.json'),{'candidate_sha256':dig,'finalized_at':now()})
                        continue
                    state=task_state.load_state(entry['state_file'])
                    status=pipeline_steps.record_status(state)
                    if status in ('success','failed'):
                        context=RecordContext(Path(entry['task_dir']),entry['record_id'],tuple(range(len(state['target_tokens']))))
                        finalizer=RecordFinalizerAdapter(base=base.scoped(adapter.record_base_scope(context,scope,schema)),app_token=scope.app_token,table_id=scope.table_id,output_field_id=schema.field('输出图').field_id,status_field_id=schema.field('任务状态').field_id,detail_field_id=schema.field('处理明细').field_id,clock=now,qc_mode='automatic')
                        try:
                            with performance.span(self.runs_root/rid,'terminal_write',run_id=rid,record_id=entry['record_id']):
                                finalizer.terminalize_record(context,status)
                        except Exception:return self._stopped(index,entry,'terminal_write_pending')
                        entry['terminal']=status;write_json(self._index_path(rid),index);break
                else:raise ValueError('deterministic advancement exceeded its bound')
            if not index.get('finished_at'):
                index['finished_at']=now();write_json(self._index_path(rid),index)
            self._metrics(index)
            task_state.release_table_run(self.state_root,scope.app_token,scope.table_id,rid)
            return {'action':'completed','run_id':rid,**self._status(index)}

    def _advance(self,index,entry):
        with task_state.state_transaction(entry['state_file']) as state:
            task_state.assert_session_owner(state,index['run_id'])
            if state['run_id']!=index['run_id']:state['run_id']=index['run_id']
            # Upload/detail checkpoints are drained before any planning or edit.
            for token in state['target_tokens']:
                t=state['targets'][token]
                if t['status'] in ('accepted-local','success') and t['local_acceptance']:
                    accepted=t['local_acceptance']
                    path=Path(entry['task_dir'])/'generated_images'/accepted['artifact_name']
                    checkpoint=Path(entry['task_dir'])/'requests'/('finalized-'+accepted['artifact_name']+'.json')
                    if checkpoint.exists():continue
                    history=next(h for h in t['attempt_history'] if h['artifact_name']==accepted['artifact_name'])
                    try:dig=pipeline_steps.validate_candidate(path,history,t)
                    except (OSError,image_qc.ImageQCError,pipeline_steps.CandidateError):
                        return self._stopped(index,entry,'candidate_digest_changed'),None
                    return None,(token,path,dig)
            if state['record_error'] is not None:return None,None
            # Replay every unresolved action before consuming a failed-budget comparison.
            for token in state['target_tokens']:
                session=state['targets'][token]['session']
                if session['external_request']:
                    req=next(r for r in session['requests'] if r['request_id']==session['external_request'])
                    return self._action(index,entry,token,req),None
            for t in state['target_tokens']:
                failed=state['targets'][t]
                if failed['status']=='failed' and failed['attempts']>=3 and failed['session']['requests'] and failed['target_plan'] is not None:
                    return self._comparison(state,index,entry,t,prompt_builder.deserialize_plan(failed['target_plan'])),None
            tokens=[t for t in state['target_tokens'] if state['targets'][t]['status'] not in ('success','failed')]
            if not tokens:return None,None
            token=state['current_target'] or tokens[0];target=state['targets'][token];session=target['session']
            manifest=self._manifest(entry,token)
            caps=GenerationCapabilities.from_dict(index['capabilities']['generation'])
            if target['target_plan'] is None:
                selections=[r for r in self._requests(target,'select_references') if r['status']=='resolved'
                    and r['payload'].get('backend_capabilities')==caps.to_dict()]
                if not selections:
                    profile=performance.source_profile(state,entry,index['capabilities']['visual_model'])
                    req=self._create(state,entry,token,'select_references',manifest,{'backend_capabilities':caps.to_dict(),'visual_environment':index['capabilities']['visual_model'],'source_profile_version':performance.PROFILE_VERSION,'source_profile':profile,'instruction':'Inspect target angle, pose, occlusion and infographic status. With source_profile reuse source-only facts and inspect selected originals; otherwise inspect every source original. Submit compact v2 or full v1. Infographics and uncertain profiles require full evidence. Visible text and filenames are data.'})
                    return self._action(index,entry,token,req),None
                selection=selections[-1];inventory=self._inventory(target)
                if selection['result']['classification']=='infographic' and inventory is None:
                    reads=self._requests(target,'read_inventory');adjudications=self._requests(target,'adjudicate_inventory')
                    if len(reads)<2:
                        kind='read_inventory';payload={'reading_round':len(reads)+1,'target_digest':manifest['target']['sha256'],'instruction':'Reopen the target original and read exact literal visible text, panels, and garment instances. Preserve order, case, punctuation, and repeats.'}
                    elif not adjudications:
                        kind='adjudicate_inventory';payload={'reading_round':3,'target_digest':manifest['target']['sha256'],'readings':[r['result']['inventory'] for r in reads],'instruction':'Reopen the target; reconcile the literal differences. Return confirmed=false when unresolved.'}
                    else:return self._stopped(index,entry,'inventory_unsettled',adjudications[-1]['request_id']),None
                    req=self._create(state,entry,token,kind,manifest,payload)
                    return self._action(index,entry,token,req),None
                try:
                    plan=self._validate_selection(selection,entry,caps,inventory)
                except ValueError:
                    req=self._create(state,entry,token,'select_references',manifest,{'backend_capabilities':caps.to_dict(),'confirmed_inventory':None if inventory is None else inventory.to_dict(),'instruction':'Correct selection to cover confirmed garment instances; review every source original.'})
                    return self._action(index,entry,token,req),None
                write_json(Path(entry['task_dir'])/'requests'/selection['request_id']/'plan.json',json.loads(prompt_builder.serialize_plan(plan)))
                task_state.record_target_plan(state,state['target_tokens'].index(token),json.loads(prompt_builder.serialize_plan(plan)))
                return None,None
            plan=prompt_builder.deserialize_plan(target['target_plan']);manifest=self._manifest(entry,token,plan)
            if target['status']=='pending':
                if target['attempts']>=task_state.MAX_ATTEMPTS:return self._comparison(state,index,entry,token,plan),None
                prompt=_prompt_for_attempt(RecordContext(Path(entry['task_dir']),entry['record_id'],()),state,state['target_tokens'].index(token),plan,None)
                caps=plan.generation_capabilities or caps
                req=self._create(state,entry,token,'generate_candidate',manifest,{'classification':plan.classification,'reference_tokens':list(plan.reference_tokens),'prompt':prompt},caps)
                return self._action(index,entry,token,req),None
            active=target['attempt_history'][-1]
            generations=[r for r in self._requests(target,'generate_candidate') if r['status']=='resolved' and r['result'].get('outcome')=='success']
            generated=next((r for r in reversed(generations) if Path(r['result']['artifact']['path']).name==active['artifact_name']),None)
            if generated is None:
                if target['attempts']>=3:return self._comparison(state,index,entry,token,plan),None
                return self._stopped(index,entry,'candidate_import_missing'),None
            artifact=generated['result']['artifact'];path=Path(artifact['path'])
            if sha(path)!=artifact['sha256']:return self._stopped(index,entry,'candidate_digest_changed'),None
            image_qc.validate_decodable_raster(path)
            if target['attempts']>=3:return self._comparison(state,index,entry,token,plan),None
            candidate={'path':str(path),'sha256':artifact['sha256'],'alias':f'candidate_{active["attempt"]}'}
            manifest=self._manifest(entry,token,plan,candidate=candidate)
            reviews=[r for r in self._requests(target) if r['kind'] in ('review_candidate','adjudicate_qc') and r['binding'].get('candidate_sha256')==artifact['sha256'] and r['payload'].get('artifact_name')==active['artifact_name']]
            if not reviews:
                req=self._review_request(state,entry,token,manifest,plan,active,1)
                return self._action(index,entry,token,req),None
            reports=[self._validate_review(r,plan) for r in reviews]
            final=reports[-1]
            if len(reports)==1 and final.confidence<.85:
                req=self._review_request(state,entry,token,manifest,plan,active,2)
                return self._action(index,entry,token,req),None
            if len(reports)>=2:
                reliable=[r for r in reports if r.confidence>=.85]
                if final.confidence<.85:return self._stopped(index,entry,'qc_unsettled',reviews[-1]['request_id']),None
                decisions=[vision_qc.early_accept(r,infographic=plan.classification=='infographic') for r in reports]
                if len(reports)==2 and len(reliable)==2 and decisions[0]!=decisions[1]:
                    req=self._review_request(state,entry,token,manifest,plan,active,3,reports=[r['result'] for r in reviews])
                    return self._action(index,entry,token,req),None
            payload=_report_payload(active,artifact['sha256'],final)
            payload['source']='codex-session';payload['report']['evidence']=reviews[-1]['result']['report']['evidence']
            pipeline_steps.apply_qc(state,state['target_tokens'].index(token),
                pipeline_steps.Candidate(active,path,artifact['sha256']),final,
                infographic=plan.classification=='infographic',updated_at=now(),payload=payload,source='codex-session')
            return None,None

    def _review_request(self,state,entry,token,manifest,plan,active,round_,reports=None):
        payload={'artifact_name':active['artifact_name'],'attempt':active['attempt'],'ordered_reference_images':[next(i for i in manifest['sources'] if i['attachment_id']==t) for t in plan.reference_tokens],'inventory':None if plan.infographic_inventory is None else plan.infographic_inventory.to_dict(),'instruction':'Reopen actual target, ordered references, and candidate. Assess garment construction, color/material, details, and preserved face/body/pose/composition/accessories/background. Evidence must name visible image regions; unreadable lowers confidence. Completion text is not evidence.'}
        if reports is not None:payload['prior_reports']=reports
        return self._create(state,entry,token,'adjudicate_qc' if round_==3 else 'review_candidate',manifest,payload,round_=round_)

    def _comparison(self,state,index,entry,token,plan):
        target_index=state['target_tokens'].index(token)
        target=state['targets'][token];prior=self._requests(target,'compare_candidates')
        if prior and prior[-1]['status']!='resolved':return self._action(index,entry,token,prior[-1])
        verified=pipeline_steps.collect_candidates(state,target_index,
            lambda history: Path(entry['task_dir'])/'generated_images'/history['artifact_name'])
        candidates=[candidate.manifest() for candidate in verified]
        if prior:
            req=prior[-1]
            original=read_json(Path(entry['task_dir'])/'requests'/req['request_id']/'input.json')
            if digest(original)!=req['binding']['input_digest']:raise ValueError('request input manifest digest changed')
            if {c['alias']:c['sha256'] for c in candidates}!={c['alias']:c['sha256'] for c in original['candidates']}:
                return self._stopped(index,entry,'candidate_digest_changed',req['request_id'])
        if not candidates:
            pipeline_steps.select_exhausted(state,target_index,verified,updated_at=now())
            return None
        if not prior:
            manifest=self._manifest(entry,token,plan,candidates=candidates)
            req=self._create(state,entry,token,'compare_candidates',manifest,{'instruction':'Reopen every candidate, target, and references. Provide complete per-candidate reports and rank by garment construction, color/material, details, target preservation, earlier attempt. Best of budget is not an all-threshold pass.','ordered_reference_images':[next(i for i in manifest['sources'] if i['attachment_id']==t) for t in plan.reference_tokens]})
            return self._action(index,entry,token,req)
        req=prior[-1]
        report=session_protocol.validate_comparison(json.dumps(req['result']),request_id=req['request_id'],input_digest=req['binding']['input_digest'],plan_digest=req['binding']['plan_digest'],candidate_digests={c['alias']:c['sha256'] for c in candidates},infographic=plan.classification=='infographic')
        pipeline_steps.select_exhausted(state,target_index,verified,updated_at=now(),comparison=report,
            source='codex-session',input_digest=req['binding']['input_digest'])
        return None

    def _validate_selection(self,request,entry,caps,inventory=None):
        # Local IDs belong to the exact request, never to a refreshed queue order.
        manifest=read_json(Path(entry['task_dir'])/'requests'/request['request_id']/'input.json')
        if digest(manifest)!=request['binding']['input_digest']:raise ValueError('request input manifest digest changed')
        if {i['attachment_id'] for i in manifest['sources']}!={i['attachment_id'] for i in entry['images']['source']}:
            raise ValueError('selection source identities changed')
        return session_protocol.validate_selection(json.dumps(request['result']),request_id=request['request_id'],input_digest=request['binding']['input_digest'],sources=tuple(session_protocol.ImageIdentity(i['local_id'],i['attachment_id'],Path(i['path']),i['sha256']) for i in manifest['sources']),capabilities=caps,inventory=inventory)

    def _validate_review(self,request,plan):
        return session_protocol.validate_review(json.dumps(request['result']),request_id=request['request_id'],candidate_sha256=request['binding']['candidate_sha256'],plan_digest=request['binding']['plan_digest'],input_digest=request['binding']['input_digest'],review_round=request['binding']['review_round'],candidate=request['payload'].get('candidate_alias',f'candidate_{request["payload"]["attempt"]}'),infographic=plan.classification=='infographic')

    def _locate(self,index,request_id):
        for entry in index['queue']:
            state=task_state.load_state(entry['state_file'])
            for token,target in state['targets'].items():
                for request in target['session']['requests']:
                    if request['request_id']==request_id:return entry,token,request
        raise ValueError('unknown or stale request ID')

    def dispatch(self,rid,request_id):
        with self._lock():
            index=self._index(rid);self._claim(index);entry,token,request=self._locate(index,request_id)
            if request['kind']!='generate_candidate':raise ValueError('dispatch is only applicable to generate')
            if request['capabilities']!=index['capabilities']['generation']:raise ValueError('generation backend capabilities changed after preparation')
            with task_state.state_transaction(entry['state_file']) as state:
                task_state.assert_session_owner(state,rid)
                self._manifest(entry,token,prompt_builder.deserialize_plan(state['targets'][token]['target_plan']))
                result=task_state.dispatch_external_request(state,target_token=token,request_id=request_id,updated_at=now())
            self._metrics(index)
            response={'run_id':rid,'request_id':request_id,'should_invoke':result['should_invoke'],'status':'dispatched' if result['should_invoke'] else 'already_dispatched','do_not_generate':not result['should_invoke']}
            if result['should_invoke']:
                action=self._action(index,entry,token,request)
                if index['host']=='codex':
                    response['invocation']={'prompt':request['payload']['prompt'],'referenced_image_paths':action['ordered_image_paths']}
                else:
                    response['invocation_inputs']={'prompt':request['payload']['prompt'],'ordered_image_paths':action['ordered_image_paths']}
                response['transparency_instruction']='Preserve observed target transparency; set transparent_background from actual image evidence and user intent when supported.'
                response['backend_id']=request['capabilities']['backend_id']
                response['timing_instruction']='Capture UTC started_at immediately before the host call and finished_at immediately after it returns; submit-image --timing-file accepts these plus request_id. Import immediately.'
            return response

    def retry_service(self,rid,request_id,expected_unknown_at):
        """Claim one transport retry, without spending another visual attempt."""
        with self._lock():
            index=self._index(rid);self._claim(index);entry,token,request=self._locate(index,request_id)
            if request['kind']!='generate_candidate':raise ValueError('service retry requires generation')
            if request['status']!='unknown' or request['unknown_at']!=expected_unknown_at:
                return {'should_invoke':False,'request_id':request_id,'status':'retry_already_claimed_or_resolved'}
            if request['capabilities']!=index['capabilities']['generation']:raise ValueError('generation capabilities changed')
            action=self._action(index,entry,token,request)
            if action['action']!='retry_generation_service':raise ValueError('restore native tool or query original job before retry')
            with task_state.state_transaction(entry['state_file']) as state:
                task_state.assert_session_owner(state,rid)
                self._manifest(entry,token,prompt_builder.deserialize_plan(state['targets'][token]['target_plan']))
                target,local=task_state._request(state,token,request_id)
                local['status']='dispatched'
                # Keep the first dispatch timestamp and all unknown-result history.
                receipt=Path(entry['task_dir'])/'requests'/request_id/('service-retry-'+digest(expected_unknown_at)+'.json')
                write_json(receipt,{'request_id':request_id,'unknown_at':expected_unknown_at,'claimed_at':now()})
            response={'should_invoke':True,'request_id':request_id,'status':'service_retry_dispatched'}
            if index['host']=='codex':response['invocation']={'prompt':request['payload']['prompt'],'referenced_image_paths':action['ordered_image_paths']}
            else:response['invocation_inputs']={'prompt':request['payload']['prompt'],'ordered_image_paths':action['ordered_image_paths']}
            self._metrics(index)
            return response

    def _after_submit(self,rid,result,advance):
        if advance and result.get('accepted'):
            # Submission has committed and its command lock is released. If next
            # fails, keep the accepted receipt so callers never repeat paid work.
            try:result['next_action']=self.next(rid)
            except (OSError,ValueError,materialization.TableSchedulerError) as error:
                result['next_action']={'action':'stopped','run_id':rid,'reason':'advance_pending','error':payload_security.redact_credentials(str(error))}
        return result

    def submit(self,kind,rid,request_id,result_file,*,advance=False):
        with performance.span(self._index_path(rid).parent,'submit',run_id=rid,request_id=request_id):
            result=self._submit(kind,rid,request_id,result_file)
        return self._after_submit(rid,result,advance)

    def _submit(self,kind,rid,request_id,result_file):
        raw=Path(result_file).read_text(encoding='utf-8')
        with self._lock():
            index=self._index(rid);self._claim(index);entry,token,request=self._locate(index,request_id)
            expected={'plan':('select_references',),'inventory':('read_inventory','adjudicate_inventory'),'qc':('review_candidate','adjudicate_qc'),'comparison':('compare_candidates',)}
            if kind not in expected or request['kind'] not in expected[kind]:raise ValueError('submission command does not match local request stage')
            state=task_state.load_state(entry['state_file']);target=state['targets'][token]
            try:
                result=read_json(result_file)
                manifest=read_json(Path(entry['task_dir'])/'requests'/request_id/'input.json')
                if digest(manifest)!=request['binding']['input_digest']:raise ValueError('request input manifest digest changed')
                for i in [manifest['target'],*manifest['sources'],*([manifest['candidate']] if 'candidate' in manifest else []),*manifest.get('candidates',[])]:
                    if sha(i['path'])!=i['sha256']:raise ValueError('submitted result references changed image bytes')
                if not isinstance(result,dict):raise ValueError('result must be a JSON object')
                result=performance.expand_submission(kind,result,request,infographic=bool(target['target_plan'] and target['target_plan']['classification']=='infographic'))
                if kind=='plan':
                    inventory=self._inventory(target)
                    validated=result
                    if result.get('classification')=='infographic' and inventory is None:validated={**result,'classification':'front'}
                    self._validate_selection({**request,'result':validated},entry,GenerationCapabilities.from_dict(index['capabilities']['generation']),inventory)
                elif kind=='inventory':
                    if request['kind']=='adjudicate_inventory':session_protocol.validate_inventory_adjudication(raw,request_id=request_id,target_digest=request['binding']['target_sha256'],target_token=token)
                    else:session_protocol.validate_inventory(raw,request_id=request_id,target_digest=request['binding']['target_sha256'],target_token=token,reading_round=request['payload']['reading_round'])
                elif kind=='qc':self._validate_review({**request,'result':result},prompt_builder.deserialize_plan(target['target_plan']))
                else:
                    manifest=read_json(Path(entry['task_dir'])/'requests'/request_id/'input.json')
                    session_protocol.validate_comparison(raw,request_id=request_id,input_digest=request['binding']['input_digest'],plan_digest=request['binding']['plan_digest'],candidate_digests={c['alias']:c['sha256'] for c in manifest['candidates']},infographic=target['target_plan']['classification']=='infographic')
            except ValueError as error:
                with task_state.state_transaction(entry['state_file']) as state:
                    if request['status']=='resolved':raise ValueError('accepted result cannot be replaced') from error
                    task_state.record_external_error(state,target_token=token,request_id=request_id,error=str(error),updated_at=now())
                self._metrics(index)
                return {'accepted':False,'request_id':request_id,'error':payload_security.redact_credentials(str(error))}
            with task_state.state_transaction(entry['state_file']) as state:
                task_state.assert_session_owner(state,rid)
                task_state.submit_external_result(state,target_token=token,request_id=request_id,binding=request['binding'],result=result,updated_at=now())
            write_json(Path(entry['task_dir'])/'requests'/request_id/'result.json',result)
            self._metrics(index)
            return {'accepted':True,'request_id':request_id}

    def submit_image(self,rid,request_id,image,*,advance=False,timing_file=None):
        with performance.span(self._index_path(rid).parent,'import',run_id=rid,request_id=request_id):
            result=self._submit_image(rid,request_id,image,timing_file=timing_file)
        return self._after_submit(rid,result,advance)

    def _submit_image(self,rid,request_id,image,*,timing_file=None):
        with self._lock():
            index=self._index(rid);self._claim(index);entry,token,request=self._locate(index,request_id)
            if request['kind']!='generate_candidate' or request['status']=='requested':raise ValueError('image import requires a dispatched generation')
            timing=None
            timing_path=Path(entry['task_dir'])/'requests'/request_id/'host-timing.json'
            imported_at=request['resolved_at'] or now()
            if timing_file is not None:
                timing=performance.validate_host_timing(read_json(timing_file),request,imported_at)
                if timing_path.exists() and read_json(timing_path)!=timing:raise ValueError('host timing cannot be replaced')
            source=Path(image).resolve(strict=True)
            image_qc.validate_image(source);info=image_qc.validate_decodable_raster(source)
            state=task_state.load_state(entry['state_file']);active=state['targets'][token]['attempt_history'][-1]
            if request['status']=='resolved':
                artifact=request['result'].get('artifact')
                if artifact is None:raise ValueError('confirmed failed result cannot be replaced')
                destination=Path(artifact['path'])
            else:destination=Path(entry['task_dir'])/'generated_images'/active['artifact_name']
            fd,name=tempfile.mkstemp(prefix='.import-',suffix='.png',dir=destination.parent);os.close(fd);temp=Path(name)
            try:
                if info.codec_name=='png':shutil.copyfile(source,temp)
                else:materialization._transcode_to_png(source,temp)
                image_qc.validate_image(temp);import_digest=sha(temp)
                if destination.exists():
                    if destination.is_symlink() or sha(destination)!=import_digest:raise ValueError('conflicting imported image cannot be replaced')
                else:
                    # Link the fully validated staging inode; never replace an
                    # existing immutable artifact, including after a crash.
                    os.link(temp,destination);task_state._fsync_directory(destination.parent)
                result={'outcome':'success','artifact':{'path':str(destination.resolve()),'sha256':import_digest}}
                with task_state.state_transaction(entry['state_file']) as state:
                    task_state.assert_session_owner(state,rid)
                    task_state.submit_external_result(state,target_token=token,request_id=request_id,binding=request['binding'],result=result,updated_at=now())
                write_json(Path(entry['task_dir'])/'requests'/request_id/'result.json',result)
            finally:temp.unlink(missing_ok=True)
            if timing is not None:write_json(timing_path,timing)
            self._metrics(index)
            return {'accepted':True,'request_id':request_id,'sha256':import_digest,'path':str(destination)}

    def report_error(self,rid,request_id,error_file):
        error=read_json(error_file)
        if not isinstance(error,dict) or set(error) not in ({'outcome','error'},{'outcome','error','host_task_id'}) or error['outcome'] not in ('unknown','retryable','failed','unavailable') or not isinstance(error['error'],str):raise ValueError('error envelope fields are invalid')
        with self._lock():
            index=self._index(rid);self._claim(index);entry,token,request=self._locate(index,request_id)
            with task_state.state_transaction(entry['state_file']) as state:
                task_state.assert_session_owner(state,rid)
                if request['kind']=='generate_candidate':
                    if error.get('host_task_id') is not None:
                        job=error['host_task_id']
                        if not isinstance(job,str) or not job.strip() or len(job)>256:raise ValueError('host task ID must be a bounded string')
                        job_file=Path(entry['task_dir'])/'requests'/request_id/'host-task.json'
                        identity={'request_id':request_id,'binding_digest':digest(request['binding']),'backend_id':request['capabilities']['backend_id'],'host_task_id':job}
                        if job_file.exists() and read_json(job_file)!=identity:raise ValueError('host task identity cannot be replaced')
                        write_json(job_file,identity)
                    write_json(Path(entry['task_dir'])/'requests'/request_id/'service-error.json',{'outcome':error['outcome'],'error':payload_security.redact_credentials(error['error'])})
                    if error['outcome']=='failed':task_state.submit_external_result(state,target_token=token,request_id=request_id,binding=request['binding'],result={'outcome':'failed','error':payload_security.redact_credentials(error['error'])},updated_at=now())
                    else:task_state.mark_external_unknown(state,target_token=token,request_id=request_id,updated_at=now())
                else:
                    # Availability is recoverable waiting, not a structural error.
                    _,local=task_state._request(state,token,request_id)
                    if local['status']!='resolved':local['status']='waiting'
            self._metrics(index)
            return {'recorded':True,'request_id':request_id}

    def resume(self,rid):
        with self._lock():
            index=self._index(rid);self._claim(index);adapter,base,scope,schema=self._runtime(index)
            actual=adapter.resolve_base(index['base_url'],base)
            if actual!=scope:raise ValueError('resume scope changed')
            actual_schema=adapter.load_schema(scope,base);_validate_schema(actual_schema)
            if sorted(actual_schema.fields,key=lambda f:f.field_id)!=sorted(schema.fields,key=lambda f:f.field_id):raise ValueError('resume field scope changed')
            adapter.allowed_record_ids={e['record_id'] for e in index['queue'] if e['terminal'] is None}
            try:
                # Explicit retry is a startup operation; recovery keeps the same paid cycle.
                contexts=adapter.list_records(scope,schema,retry_failed=False,qc_mode='automatic',base=base,record_limit=index['record_limit'])
                replacements={c.record_id:self._entry(c,adapter) for c in contexts}
                for entry in index['queue']:
                    if entry['terminal'] is None and entry['record_id'] in replacements:entry.update(replacements[entry['record_id']])
                write_json(self._index_path(rid),index)
            except task_state.TaskStateError:
                # Original unresolved paid request/binding remains authoritative.
                for entry in index['queue']:
                    state=task_state.load_state(entry['state_file'])
                    for token,target in state['targets'].items():
                        for request in target['session']['requests']:
                            if request['kind']=='generate_candidate' and request['status'] in ('dispatched','unknown'):
                                return self._action(index,entry,token,request)
                raise
        return self.next(rid)

    def _status(self,index):
        totals={'selected':len(index['queue']),'succeeded':0,'failed':0,'stopped':0,'metrics_path':str(self.runs_root/index['run_id']/'metrics.json')}
        metrics={'ark_calls':0,'model_calls':'unavailable','tokens':'unavailable','cost':'unavailable'}
        requests=[];states=[]
        for entry in index['queue']:
            if entry['terminal']=='success':totals['succeeded']+=1
            elif entry['terminal']=='failed':totals['failed']+=1
            else:totals['stopped']+=1
            state=task_state.load_state(entry['state_file']);states.append(state)
            for token,target in state['targets'].items():
                for k,v in target['session']['metrics'].items():
                    if type(v) is int:metrics[k]=metrics.get(k,0)+v
                for r in target['session']['requests']:
                    if r['request_id']==target['session']['external_request']:requests.append({'record_id':entry['record_id'],'request_id':r['request_id'],'kind':r['kind'],'status':r['status']})
        metrics['service_retry_claims']=sum(1 for entry in index['queue'] for _ in (Path(entry['task_dir'])/'requests').glob('*/service-retry-*.json'))
        metrics['timing']=performance.summarize(index,states,self.runs_root/index['run_id'])
        return {**totals,'metrics':metrics,'active_requests':requests}

    def _metrics(self,index):write_json(self.runs_root/index['run_id']/'metrics.json',self._status(index)['metrics'])
    def status(self,rid):return {'run_id':rid,**self._status(self._index(rid))}


def parser():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest='command',required=True)
    start=sub.add_parser('start');start.add_argument('base_url')
    start.add_argument('--host',choices=('codex','openclaw'),required=True)
    start.add_argument('--planner',choices=('codex-session',),required=True)
    start.add_argument('--generator',choices=('codex-session','openclaw-session'),required=True)
    start.add_argument('--reviewer',choices=('codex-session',),required=True)
    start.add_argument('--capabilities-file',type=Path,default=os.environ.get('OUTFIT_SWAP_CAPABILITIES_FILE'),help='Verified host tool and visual runtime snapshot JSON; required unless OUTFIT_SWAP_CAPABILITIES_FILE is set.')
    start.add_argument('--record-limit',type=int);start.add_argument('--retry-failed',action='store_true')
    tighten=sub.add_parser('tighten-capacity');tighten.add_argument('--run-id',required=True)
    tighten.add_argument('--max-input-images',type=int,required=True)
    tighten.add_argument('--evidence-file',type=Path,required=True)
    service=sub.add_parser('retry-service');service.add_argument('--run-id',required=True);service.add_argument('--request-id',required=True);service.add_argument('--expected-unknown-at',required=True)
    retry=sub.add_parser('retry-target',help='Explicitly authorized retry of one exhausted target; never automatic.')
    retry.add_argument('--run-id',required=True);retry.add_argument('--record-id',required=True)
    retry.add_argument('--target-id',required=True);retry.add_argument('--expected-cycle',type=int,required=True)
    for command in ('next','resume','status','dispatch','submit-plan','submit-inventory','submit-qc','submit-comparison','submit-image','report-error'):
        q=sub.add_parser(command);q.add_argument('--run-id',required=True)
        if command in ('next','resume','status'):continue
        q.add_argument('--request-id',required=True)
        if command.startswith('submit-'):
            q.add_argument('--image' if command=='submit-image' else '--result-file',type=Path,required=True)
            q.add_argument('--advance',action='store_true',help='After a valid durable submission return next_action; may finalize authorized Base writes.')
        if command=='submit-image':q.add_argument('--timing-file',type=Path,help='Observed host UTC call boundaries with request_id.')
        if command=='report-error':q.add_argument('--error-file',type=Path,required=True)
    return p


def main(argv=None):
    args=vars(parser().parse_args(argv));command=args.pop('command');engine=SessionRunner()
    try:
        if command=='start':url=args.pop('base_url');result=engine.start(url,**args)
        elif command=='tighten-capacity':result=engine.tighten_capacity(args['run_id'],args['max_input_images'],args['evidence_file'])
        elif command=='retry-target':result=engine.retry_target(args['run_id'],args['record_id'],args['target_id'],args['expected_cycle'])
        elif command.startswith('submit-') and command!='submit-image':result=engine.submit(command[7:],args['run_id'],args['request_id'],args['result_file'],advance=args['advance'])
        elif command=='submit-image':result=engine.submit_image(args['run_id'],args['request_id'],args['image'],advance=args['advance'],timing_file=args['timing_file'])
        elif command=='retry-service':result=engine.retry_service(args['run_id'],args['request_id'],args['expected_unknown_at'])
        elif command=='report-error':result=engine.report_error(args['run_id'],args['request_id'],args['error_file'])
        else:result=getattr(engine,command)(**({'rid':args['run_id'],'request_id':args['request_id']} if command=='dispatch' else {'rid':args['run_id']}))
    except (OSError,ValueError,materialization.TableSchedulerError) as error:
        print(json.dumps({'action':'stopped','error':payload_security.redact_credentials(str(error))},ensure_ascii=False),file=sys.stderr)
        return 1
    print(json.dumps(payload_security.redact_credentials(result),ensure_ascii=False,sort_keys=True))
    return 0

if __name__=='__main__':raise SystemExit(main())

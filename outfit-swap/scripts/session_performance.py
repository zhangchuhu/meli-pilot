"""Compact host submissions, content-bound source profiles and session timing.

Canonical v1 envelopes remain the persistence/validation boundary. Compact input
only removes bookkeeping; it never supplies a default for a visual judgment.
"""
from __future__ import annotations
import copy
import hashlib
import json
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from scripts.event_log import EventLog

PROFILE_VERSION = 1
PROFILE_FIELDS = ('source_evidence', 'garment_facts', 'garment_instances')
EXACT_FIELDS = ('exact_text','added_text','missing_text','instances_exact','panel_count_exact','panel_layout_exact')


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


def source_key(images, visual_environment):
    return digest({'version':PROFILE_VERSION,'images':sorted((i['attachment_id'],i['sha256']) for i in images),'visual_environment':visual_environment})


def source_profile(state, entry, visual_environment):
    """Reuse an accepted source analysis only within this record/current cycle.

    Local IDs are remapped by attachment identity, never by source list position.
    Infographic drafts/corrections stay target-specific and are not cached.
    """
    images=entry['images']['source'];key=source_key(images,visual_environment)
    for target in state['targets'].values():
        for request in reversed(target['session']['requests']):
            if request['cycle']!=target['session']['cycle'] or request['kind']!='select_references' or request['status']!='resolved':continue
            result=request['result']
            if result['classification']=='infographic':continue
            payload=request['payload']
            # Old requests lacking the current profile version/environment are safe
            # to resume, but cannot seed a new-version cache.
            if payload.get('source_profile_version')!=PROFILE_VERSION or payload.get('visual_environment')!=visual_environment:continue
            path=Path(entry['task_dir'])/'requests'/request['request_id']/'input.json'
            manifest=json.loads(path.read_text())
            if digest(manifest)!=request['binding']['input_digest']:raise ValueError('profile manifest digest changed')
            if source_key(manifest['sources'],visual_environment)!=key:continue
            ids={i['local_id']:i['attachment_id'] for i in manifest['sources']}
            current={i['attachment_id']:i['local_id'] for i in images}
            profile={field:copy.deepcopy(result[field]) for field in PROFILE_FIELDS}
            for evidence in profile['source_evidence']:evidence['source_id']=current[ids[evidence['source_id']]]
            profile.update(version=PROFILE_VERSION,source_key=key)
            profile['profile_id']=digest(profile)
            return profile
    return None


def expand_submission(kind, value, request, *, infographic=False):
    if not isinstance(value,dict) or value.get('schema_version')!=2:return value
    if type(value['schema_version']) is not int:raise ValueError('invalid compact version')
    binding=request['binding']
    if kind=='plan':
        common={'schema_version','classification','selected_reference_ids'}
        if 'profile_id' in value:
            if set(value)!=common|{'profile_id'}:raise ValueError('compact cached selection fields are invalid')
            profile=request['payload'].get('source_profile')
            if not profile or value['profile_id']!=profile['profile_id']:raise ValueError('source profile identity changed')
            if value['classification']=='infographic':raise ValueError('infographic needs full source evidence and inventory')
            result={**{f:copy.deepcopy(profile[f]) for f in PROFILE_FIELDS},**value}
            result.pop('profile_id')
        else:
            if set(value)!=common|set(PROFILE_FIELDS):raise ValueError('compact selection fields are invalid')
            result=copy.deepcopy(value)
        result.update(schema_version=1,request_id=request['request_id'],input_digest=binding['input_digest'])
        return result
    if kind=='qc':
        if set(value)!={'schema_version','report'}:raise ValueError('compact QC fields are invalid')
        report=copy.deepcopy(value['report'])
        required={'scores','critical_defects','primary_defect','evidence','confidence','decision'}
        if not isinstance(report,dict) or set(report)!=required|(set(EXACT_FIELDS) if infographic else set()):raise ValueError('compact QC report fields are invalid')
        scores=report['scores']
        expected={'garment_construction','color_material','garment_details','target_preservation'}|({'text_layout'} if infographic else set())
        if not isinstance(scores,dict) or set(scores)!=expected:raise ValueError('compact QC scores are invalid')
        if not infographic:
            scores['text_layout']=None
            report.update({field:None for field in EXACT_FIELDS})
        report.update(schema_version=1,candidate=f'candidate_{request["payload"]["attempt"]}')
        return {'schema_version':1,'request_id':request['request_id'],**{f:binding[f] for f in ('candidate_sha256','plan_digest','input_digest','review_round')},'report':report}
    raise ValueError('compact format supported only for plan and QC')


def timestamp(value):
    if not isinstance(value,str):raise ValueError('timing requires ISO timestamps')
    parsed=datetime.fromisoformat(value)
    if parsed.tzinfo is None:raise ValueError('timing requires timezone-aware timestamps')
    return parsed.timestamp()*1000


def validate_host_timing(value, request, imported_at):
    if not isinstance(value,dict) or set(value)!={'request_id','started_at','finished_at'} or value['request_id']!=request['request_id']:raise ValueError('host timing identity/fields invalid')
    start=timestamp(value['started_at']);end=timestamp(value['finished_at'])
    if not timestamp(request['dispatched_at'])<=start<=end<=timestamp(imported_at):raise ValueError('host timing must be inside dispatch/import interval')
    return value


@contextmanager
def span(directory, phase, **identities):
    logger=EventLog(Path(directory)/'session-timing.ndjson')
    started=time.monotonic_ns()
    logger.append('session_span_started',phase=phase,**identities)
    status='success'
    try:yield
    except BaseException:
        status='failed';raise
    finally:
        logger.append('session_span_finished',phase=phase,status=status,duration_ms=(time.monotonic_ns()-started)//1_000_000,**identities)


class TimedTransport:
    """Measure only named transport operations; never record arguments or payloads."""
    PHASES={'resolve_base':'scope_read','list_fields':'scope_read','list_records_page':'scope_read','download_attachment':'download','upload_attachment':'upload','get_record':'readback','update_record_canonical':'detail_update'}
    def __init__(self, delegate, directory, context=None):
        self.delegate=delegate;self.directory=directory;self.context=context or {}
    def __getattr__(self,name):
        method=getattr(self.delegate,name)
        if name not in self.PHASES:return method
        def measured(*args,**kwargs):
            identity=dict(self.context)
            if isinstance(kwargs.get('record_id'),str):identity['record_id']=kwargs['record_id']
            with span(self.directory,self.PHASES[name],**identity):return method(*args,**kwargs)
        return measured


def summarize(index, states, directory):
    """Non-overlapping request windows plus separately labelled operation totals."""
    requests=[];windows=[];phase_totals={};host_total=0;host_count=0;unobserved=0
    for entry,state in zip(index['queue'],states):
        for token,target in state['targets'].items():
            for request in target['session']['requests']:
                start=timestamp(request['created_at']);end=timestamp(request['resolved_at']) if request['resolved_at'] else None
                phase={'select_references':'selection','generate_candidate':'generation_request','review_candidate':'qc','adjudicate_qc':'qc'}.get(request['kind'],request['kind'])
                row={'record_id':entry['record_id'],'target_id':token,'request_id':request['request_id'],'phase':phase,'started_at':request['created_at'],'finished_at':request['resolved_at'],'duration_ms':None if end is None else max(0,round(end-start)),'host_ms':None}
                if end is not None:
                    phase_totals[phase]=phase_totals.get(phase,0)+row['duration_ms'];windows.append((start,end))
                if request['kind']=='generate_candidate':
                    timing_file=Path(entry['task_dir'])/'requests'/request['request_id']/'host-timing.json'
                    if timing_file.exists() and end is not None:
                        timing=validate_host_timing(json.loads(timing_file.read_text()),request,request['resolved_at'])
                        row['host_ms']=round(timestamp(timing['finished_at'])-timestamp(timing['started_at']))
                        row['dispatch_wait_ms']=round(timestamp(request['dispatched_at'])-start)
                        row['pre_call_ms']=round(timestamp(timing['started_at'])-timestamp(request['dispatched_at']))
                        row['post_call_ms']=round(end-timestamp(timing['finished_at']))
                        host_total+=row['host_ms'];host_count+=1
                    else:unobserved+=1
                requests.append(row)
    events=[];path=Path(directory)/'session-timing.ndjson'
    if path.exists():events=[json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    operations={}
    for event in events:
        if event['event']=='session_span_finished':operations[event['phase']]=operations.get(event['phase'],0)+event['duration_ms']
    # Merge intervals so future parallel request windows cannot inflate wall time.
    merged=[]
    for start,end in sorted(windows):
        if merged and start<=merged[-1][1]:merged[-1][1]=max(end,merged[-1][1])
        else:merged.append([start,end])
    covered=sum(end-start for start,end in merged)
    gaps=[{'duration_ms':round(b[0]-a[1]),'started_at_ms':a[1],'finished_at_ms':b[0]} for a,b in zip(merged,merged[1:])]
    started=index.get('started_at');finished=index.get('finished_at')
    wall=None if not started or not finished else round(timestamp(finished)-timestamp(started))
    return {'wall_ms':wall,'started_at':started,'finished_at':finished,'request_elapsed_ms':round(covered),'phase_ms':phase_totals,'operation_ms':operations,'generation_request_ms':phase_totals.get('generation_request',0),'generation_host_ms':host_total if host_count else None,'generation_host_observed':host_count,'generation_host_unobserved':unobserved,'between_requests_ms':sum(g['duration_ms'] for g in gaps),'longest_between_requests':max(gaps,key=lambda g:g['duration_ms'],default=None),'requests':requests,'note':'Request phases include host orchestration. Operation totals overlap request/gap windows; do not add them. Missing host timing is unknown. Only settled request windows contribute to elapsed/gaps.'}

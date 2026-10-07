"""Model-independent candidate identities and durable business transitions.

Drivers own model/tool invocation and journal waits. These steps own the shared
QC gate, current paid-cycle selection and terminal failure checkpoints.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    from scripts import image_qc, task_state, vision_qc
except ImportError:  # direct script-directory execution
    import image_qc
    import task_state
    import vision_qc


class CandidateError(ValueError):
    """A raster no longer matches its durable attempt/result identity."""


@dataclass(frozen=True)
class Candidate:
    history: dict
    path: Path
    sha256: str

    @property
    def alias(self) -> str:
        return f'candidate_{self.history["attempt"]}'

    def manifest(self) -> dict[str, str]:
        return {'alias': self.alias, 'path': str(self.path), 'sha256': self.sha256}


def validate_candidate(path: Path, history: dict, target: dict) -> str:
    path = Path(path)
    if path.name != history['artifact_name']:
        raise CandidateError('candidate name does not match attempt history')
    image_qc.validate_decodable_raster(path)
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(block)
    digest = hasher.hexdigest()
    # Imported results and QC are original identities, never fresh authority.
    for request in target['session']['requests']:
        result = request.get('result')
        if request['kind'] != 'generate_candidate' or not isinstance(result, dict):
            continue
        artifact = result.get('artifact')
        if isinstance(artifact, dict) and Path(artifact['path']).name == path.name:
            if artifact['sha256'] != digest:
                raise CandidateError('candidate digest changed after import')
    for payload in target['qc_reports']:
        body = payload.get('report')
        name = payload.get('artifact_name') or (body.get('candidate') if isinstance(body, dict) else None)
        if name == path.name and payload.get('artifact_sha256', payload.get('artifact_digest')) != digest:
            raise CandidateError('candidate digest changed after QC')
    return digest


def collect_candidates(state: dict, target_index: int, path_for: Callable[[dict], Path]) -> tuple[Candidate, ...]:
    target = state['targets'][state['target_tokens'][target_index]]
    candidates = []
    for history in task_state.current_attempt_cycle(state, target_index):
        path = Path(path_for(history))
        try:
            digest = validate_candidate(path, history, target)
        except (OSError, image_qc.ImageQCError, CandidateError):
            continue
        candidates.append(Candidate(history, path, digest))
    return tuple(candidates)


def scores(report: vision_qc.QCReport) -> dict[str, int]:
    result = {key: getattr(report.scores, key) for key in (
        'garment_construction', 'color_material', 'garment_details', 'target_preservation')}
    if report.scores.text_layout is not None:
        result['text_layout'] = report.scores.text_layout
    return result


def report_payload(
        history: dict[str, Any], digest: str, report: vision_qc.QCReport,
) -> dict[str, Any]:
    return {
        "attempt": history["attempt"],
        "artifact_name": history["artifact_name"],
        "artifact_sha256": digest,
        "report": {
            "schema_version": 1,
            "candidate": report.candidate,
            "scores": report_scores(report),
            "critical_defects": [item.value for item in report.critical_defects],
            "primary_defect": (
                None if report.primary_defect is None else report.primary_defect.value
            ),
            "evidence": [],
            "confidence": report.confidence,
            "decision": report.decision,
            "exact_text": report.exact_text,
            "added_text": None if report.added_text is None else list(report.added_text),
            "missing_text": None if report.missing_text is None else list(report.missing_text),
            "instances_exact": report.instances_exact,
            "panel_count_exact": report.panel_count_exact,
            "panel_layout_exact": report.panel_layout_exact,
        },
    }


def report_scores(report: vision_qc.QCReport) -> dict[str, int | None]:
    return {
        "garment_construction": report.scores.garment_construction,
        "color_material": report.scores.color_material,
        "garment_details": report.scores.garment_details,
        "target_preservation": report.scores.target_preservation,
        "text_layout": report.scores.text_layout,
    }


def accept_candidate(
        state: dict, target_index: int, candidate: Candidate, reason: dict,
        *, updated_at: str, checkpoint_local: bool = True,
) -> None:
    token = state['target_tokens'][target_index]
    # Recheck immediately before durable acceptance, including original import.
    if validate_candidate(candidate.path, candidate.history, state['targets'][token]) != candidate.sha256:
        raise CandidateError('candidate digest changed before acceptance')
    task_state.record_selection_reason(state, target_index, reason)
    # Synchronous legacy finalizers own this checkpoint themselves; async
    # session drivers need it now so the next command can drain finalization.
    if checkpoint_local:
        task_state.record_local_acceptance(
            state, target_token=token, artifact_name=candidate.path.name,
            name=task_state.promoted_output_name(candidate.path.name, token), updated_at=updated_at,
        )


def apply_qc(
        state: dict, target_index: int, candidate: Candidate, report: vision_qc.QCReport,
        *, infographic: bool, updated_at: str, payload: dict | None = None,
        source: str | None = None, shadow: bool = False, checkpoint_local: bool = True,
) -> str:
    """Persist a report and apply the same early gate/retry transition in either driver."""
    if payload is not None:
        task_state.record_qc_report(state, target_index, payload)
    if not shadow and candidate.history['attempt'] >= task_state.MAX_ATTEMPTS:
        return 'compare'
    if shadow or vision_qc.early_accept(report, infographic=infographic):
        reason = {'artifact_name': candidate.path.name, 'artifact_sha256': candidate.sha256,
                  'attempt': candidate.history['attempt'],
                  'reason': 'shadow QC observation; deterministic candidate acceptance' if shadow else 'early full-QC acceptance'}
        if source is not None:
            reason.update(strategy='early_qc_pass', selected_alias=candidate.alias, review_source=source)
        accept_candidate(state, target_index, candidate, reason, updated_at=updated_at, checkpoint_local=checkpoint_local)
        return 'accepted'
    defect = vision_qc.correction_for(report)
    task_state.record_failure(
        state, target_token=state['target_tokens'][target_index],
        error='automatic QC rejected candidate' + ('' if defect is None else f': {defect.value}'),
        updated_at=updated_at,
    )
    return 'retry'


def terminal_failure(
        state: dict, *, updated_at: str, message: str, code: str = 'external-call',
) -> str:
    task_state.record_error(state, code=code, error=message, updated_at=updated_at)
    return 'failed'


def record_status(state: dict) -> str:
    if state['record_error'] is not None:
        return 'failed'
    statuses = [state['targets'][token]['status'] for token in state['target_tokens']]
    if all(status == 'success' for status in statuses):
        return 'success'
    if all(status in ('success', 'failed') for status in statuses):
        return 'failed'
    return 'pending'


def select_exhausted(
        state: dict, target_index: int, candidates: tuple[Candidate, ...],
        *, updated_at: str, comparison: vision_qc.ComparativeReport | None = None,
        reports=(), source: str | None = None, input_digest: str | None = None,
        checkpoint_local: bool = True,
) -> Candidate | None:
    """Select only verified current-cycle rasters, or checkpoint terminal failure."""
    target = state['targets'][state['target_tokens'][target_index]]
    if target['attempts'] < task_state.MAX_ATTEMPTS:
        raise CandidateError('final selection started before the paid budget was used')
    if not candidates:
        terminal_failure(state, updated_at=updated_at,
                         message='third attempt has no complete decodable current-cycle candidate')
        return None
    if comparison is not None:
        selected = next((candidate for candidate in candidates if candidate.alias == comparison.selected_alias), None)
        if selected is None:
            raise CandidateError('comparison selected a candidate outside the verified cycle')
        report = next(report for report in comparison.reports if report.candidate == selected.alias)
    else:
        report = vision_qc.select_best(list(reports), {c.path.name: c.history['attempt'] for c in candidates})
        selected = next(c for c in candidates if c.path.name == report.candidate)
    reason = {'artifact_name': selected.path.name, 'artifact_sha256': selected.sha256,
              'attempt': selected.history['attempt'],
              'reason': 'verified comparative garment-first selection' if comparison else 'third-attempt garment-first lexicographic selection',
              'scores': scores(report)}
    if comparison is not None:
        reason.update(aliases=[c.alias for c in candidates], model_order=list(comparison.ranking),
                      verified_local_order=list(comparison.ranking),
                      comparative_reports=[{'attempt': int(report.candidate.removeprefix('candidate_')),
                          'report': report_payload({'attempt': int(report.candidate.removeprefix('candidate_')),
                              'artifact_name': report.candidate},
                              next(c.sha256 for c in candidates if c.alias == report.candidate), report)['report']}
                          for report in comparison.reports])
    if source is not None:
        reason.update(strategy='best_of_budget', selected_alias=selected.alias, review_source=source,
                      model_ranking=list(comparison.ranking), local_ranking=list(comparison.ranking), input_digest=input_digest)
    accept_candidate(state, target_index, selected, reason, updated_at=updated_at, checkpoint_local=checkpoint_local)
    return selected

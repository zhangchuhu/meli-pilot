"""Strict session envelopes and pure model-independent evidence validation."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

try:
    from . import garment_facts, infographic_text, prompt_builder, reference_selector, vision_qc
    from .generation_capabilities import GenerationCapabilities
except ImportError:
    import garment_facts, infographic_text, prompt_builder, reference_selector, vision_qc
    from generation_capabilities import GenerationCapabilities


class ProtocolError(ValueError):
    pass


CLASSIFICATIONS = frozenset({'front', 'front three-quarter', 'side', 'back three-quarter', 'back', 'detail or flat lay', 'infographic'})
INSTANCE_CODES = {'dress': 'dress', 'top': 'upper garment', 'skirt': 'skirt', 'pants': 'pants', 'jacket': 'jacket', 'coat': 'coat', 'undergarment': 'undergarment', 'other': 'garment'}
ROLES = frozenset({'model', 'upper_construction', 'lower_construction', 'closure_detail', 'collar_detail', 'sleeve_detail', 'cuff_detail', 'hem_detail', 'skirt_hem', 'material_detail', 'garment_evidence', 'size_chart', 'unusable', 'waist_detail', 'trim_detail', 'full_outfit_flat_lay'})
SHA256 = re.compile(r'[0-9a-f]{64}\Z')


def _string(value, label, maximum=4096):
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ProtocolError(f'{label} must be a bounded non-empty string')
    return value


def digest(value, label='digest'):
    if not isinstance(value, str) or SHA256.fullmatch(value) is None:
        raise ProtocolError(f'{label} must be a lowercase SHA-256')
    return value


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ProtocolError('duplicate JSON key')
        result[key] = value
    return result


def _nonfinite(value):
    raise ProtocolError('non-finite JSON number')


def strict_object(raw, fields):
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > 262144:
        raise ProtocolError('envelope exceeds bounded JSON size')
    try:
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_nonfinite)
    except (ValueError, TypeError, RecursionError) as error:
        raise ProtocolError(f'invalid strict JSON: {error}') from error
    return _object(value, fields)


def _object(value, fields):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise ProtocolError('envelope fields do not match the strict schema')
    return value


def _strings(value, label, *, maximum=64, empty=False, unique=True):
    if not isinstance(value, list) or len(value) > maximum or (not value and not empty):
        raise ProtocolError(f'{label} must be a bounded array')
    result = tuple(_string(item, label) for item in value)
    if unique and len(set(result)) != len(result):
        raise ProtocolError(f'{label} contains duplicate entries')
    return result


def _bound(value, **expected):
    if type(value['schema_version']) is not int or value['schema_version'] != 1:
        raise ProtocolError('unsupported envelope schema version')
    for field, wanted in expected.items():
        if type(value[field]) is not type(wanted) or value[field] != wanted:
            raise ProtocolError(f'stale or conflicting {field}')
    _string(value['request_id'], 'request_id', 256)
    for field in ('input_digest', 'plan_digest', 'target_digest', 'candidate_sha256'):
        if field in value:
            digest(value[field], field)


@dataclass(frozen=True)
class ImageIdentity:
    local_id: str
    token: str
    path: Path
    sha256: str

    def __post_init__(self):
        if not isinstance(self.local_id, str) or re.fullmatch(r'(source|target)_\d{3,6}', self.local_id) is None:
            raise ProtocolError('image local ID is invalid')
        _string(self.token, 'attachment token', 256)
        if not isinstance(self.path, Path):
            raise ProtocolError('image path must be a Path')
        digest(self.sha256)

    def verify(self):
        try:
            actual = hashlib.sha256(self.path.read_bytes()).hexdigest()
        except OSError as error:
            raise ProtocolError('image file is unavailable') from error
        if actual != self.sha256:
            raise ProtocolError('image file digest changed')

    def to_dict(self):
        return {'local_id': self.local_id, 'token': self.token, 'path': str(self.path), 'sha256': self.sha256}


def validate_selection(raw: str, *, request_id: str, input_digest: str,
                       sources: tuple[ImageIdentity, ...], capabilities: GenerationCapabilities,
                       inventory: infographic_text.InfographicInventory | None = None) -> prompt_builder.TargetPlan:
    value = strict_object(raw, {'schema_version', 'request_id', 'input_digest', 'classification', 'source_evidence', 'selected_reference_ids', 'garment_facts', 'garment_instances'})
    _bound(value, request_id=request_id, input_digest=input_digest)
    classification = value['classification']
    if not isinstance(classification, str) or classification not in CLASSIFICATIONS:
        raise ProtocolError('unknown classification')
    if classification == 'infographic' and not isinstance(inventory, infographic_text.InfographicInventory):
        raise ProtocolError('inventory_required: infographic requires settled inventory')
    if (not isinstance(sources, tuple) or not sources or len(sources) > 256
            or not all(isinstance(source, ImageIdentity) for source in sources)):
        raise ProtocolError('source manifest is invalid')
    by_id = {source.local_id: source for source in sources}
    if len(by_id) != len(sources) or len({source.token for source in sources}) != len(sources):
        raise ProtocolError('source manifest contains duplicate identities')
    for source in sources:
        if not source.local_id.startswith('source_'):
            raise ProtocolError('source manifest includes a target identity')
        source.verify()
    evidence = value['source_evidence']
    if not isinstance(evidence, list) or len(evidence) != len(sources):
        raise ProtocolError('source evidence must cover all sources exactly once')
    instance_roles = {f'instance:{code}' for code in INSTANCE_CODES}
    if inventory is not None:
        instance_roles.update(f'instance:{literal}' for literal in inventory.garment_instances)
    items, ordered_roles = {}, {}
    for item in evidence:
        item = _object(item, {'source_id', 'angle', 'roles', 'information_score'})
        local_id = _string(item['source_id'], 'source_id', 256)
        if local_id not in by_id or local_id in items:
            raise ProtocolError('unknown or duplicate source evidence ID')
        roles = _strings(item['roles'], 'roles', maximum=32)
        if any(role not in ROLES and role not in instance_roles for role in roles):
            raise ProtocolError('unknown evidence role')
        score = item['information_score']
        if type(score) is not int or not 0 <= score <= 100 or not isinstance(item['angle'], str) or item['angle'] not in CLASSIFICATIONS:
            raise ProtocolError('evidence angle or score is invalid')
        source = by_id[local_id]
        items[local_id] = reference_selector.SourceEvidence(source.token, source.path, item['angle'], frozenset(roles), score)
        ordered_roles[local_id] = roles
    selected = _strings(value['selected_reference_ids'], 'selected references', maximum=256)
    capabilities.validate_inputs(len(selected) + 1)
    selected_sources = []
    hashes = set()
    for local_id in selected:
        if local_id not in items:
            raise ProtocolError('unknown selected reference ID')
        source, item = by_id[local_id], items[local_id]
        if source.sha256 in hashes:
            raise ProtocolError('selected references contain duplicate bytes')
        hashes.add(source.sha256)
        if item.roles & {'size_chart', 'unusable'} or item.information_score == 0:
            raise ProtocolError('selected reference has no usable garment evidence')
        selected_sources.append(item)
    facts = _object(value['garment_facts'], {'required', 'forbidden'})
    rendered = garment_facts.render_garment_facts(
        _strings(facts['required'], 'required facts', empty=True),
        _strings(facts['forbidden'], 'forbidden facts', empty=True))
    codes = _strings(value['garment_instances'], 'garment instances', maximum=12)
    if any(code not in INSTANCE_CODES for code in codes):
        raise ProtocolError('garment instances must use bounded codes')
    instances = tuple(INSTANCE_CODES[code] for code in codes)
    if classification == 'infographic':
        if not isinstance(inventory, infographic_text.InfographicInventory):
            raise ProtocolError('inventory_required: infographic requires settled inventory')
        covered = {role for source in selected_sources for role in source.roles}
        if any(f'instance:{literal}' not in covered for literal in inventory.garment_instances):
            raise ProtocolError('infographic instance coverage does not match settled inventory')
        instances = inventory.garment_instances
    elif inventory is not None:
        raise ProtocolError('ordinary target must not carry inventory')
    references = tuple(prompt_builder.SelectedReference(source.token, ordered_roles[local_id][0])
                       for source, local_id in zip(selected_sources, selected))
    return prompt_builder.TargetPlan(classification, references, rendered, inventory,
        garment_instances=instances, planning_source='session', generation_capabilities=capabilities)


def validate_inventory(raw: str, *, request_id: str, target_digest: str,
                       reading_round: int, target_token: str) -> infographic_text.InventoryReading:
    value = strict_object(raw, {'schema_version', 'request_id', 'target_digest', 'reading_round', 'inventory'})
    if type(reading_round) is not int or reading_round not in (1, 2, 3):
        raise ProtocolError('inventory reading round must be 1, 2, or adjudication 3')
    _bound(value, request_id=request_id, target_digest=target_digest, reading_round=reading_round)
    inventory = _object(value['inventory'], {'visible_text', 'panels', 'garment_instances'})
    return infographic_text.InventoryReading(target_token,
        _strings(inventory['visible_text'], 'visible text', maximum=128, empty=True, unique=False),
        _strings(inventory['panels'], 'panels', maximum=64, unique=False),
        _strings(inventory['garment_instances'], 'garment instances', maximum=12, unique=False))


def validate_inventory_adjudication(raw: str, *, request_id: str, target_digest: str,
                                    target_token: str) -> infographic_text.InventoryReading | None:
    """Require explicit confirmation of the sole adjudication; uncertainty waits."""
    value = strict_object(raw, {'schema_version', 'request_id', 'target_digest', 'reading_round', 'inventory', 'confirmed'})
    _bound(value, request_id=request_id, target_digest=target_digest, reading_round=3)
    if type(value['confirmed']) is not bool:
        raise ProtocolError('inventory adjudication confirmation must be boolean')
    confirmed = value.pop('confirmed')
    reading = validate_inventory(json.dumps(value), request_id=request_id, target_digest=target_digest,
                                 reading_round=3, target_token=target_token)
    return reading if confirmed else None


def resolve_inventory(readings: tuple[infographic_text.InventoryReading, ...], *,
                      adjudication: infographic_text.InventoryReading | None = None,
                      confirmed: bool = False) -> infographic_text.InfographicInventory | None:
    if (not isinstance(readings, tuple) or not 1 <= len(readings) <= 2
            or not all(isinstance(item, infographic_text.InventoryReading) for item in readings)):
        raise ProtocolError('inventory requires one or two typed readings')
    if len({reading.target_token for reading in readings}) != 1:
        raise ProtocolError('inventory target identities changed')
    if len(readings) < 2:
        return None
    disagreed = readings[0] != readings[1]
    if disagreed and (adjudication is None or confirmed is not True):
        return None
    selected = adjudication if disagreed else readings[0]
    if not isinstance(selected, infographic_text.InventoryReading) or selected.target_token != readings[0].target_token:
        raise ProtocolError('adjudication target changed')
    return infographic_text.InfographicInventory(selected.target_token, selected.visible_text,
        selected.panels, selected.garment_instances, 2, disagreed)


def _bounded_report(value):
    if not isinstance(value, dict):
        raise ProtocolError('QC report must be an object')
    _strings(value.get('evidence'), 'evidence', maximum=32)
    for field in ('added_text', 'missing_text'):
        if value.get(field) is not None:
            _strings(value[field], field, maximum=128, empty=True, unique=False)


def validate_review(raw: str, *, request_id: str, candidate_sha256: str, plan_digest: str,
                    input_digest: str, review_round: int, candidate: str,
                    infographic: bool) -> vision_qc.QCReport:
    value = strict_object(raw, {'schema_version', 'request_id', 'candidate_sha256', 'plan_digest', 'input_digest', 'review_round', 'report'})
    if type(review_round) is not int or review_round not in (1, 2, 3):
        raise ProtocolError('review round exceeds bounded review budget')
    _bound(value, request_id=request_id, candidate_sha256=candidate_sha256, plan_digest=plan_digest,
           input_digest=input_digest, review_round=review_round)
    _bounded_report(value['report'])
    report = vision_qc.parse_report(json.dumps(value['report']), infographic=infographic)
    if report.candidate != candidate:
        raise ProtocolError('QC candidate identity changed')
    return report


def validate_comparison(raw: str, *, request_id: str, input_digest: str, plan_digest: str,
                        candidate_digests: dict[str, str], infographic: bool) -> vision_qc.ComparativeReport:
    value = strict_object(raw, {'schema_version', 'request_id', 'input_digest', 'plan_digest', 'candidate_digests', 'comparison'})
    _bound(value, request_id=request_id, input_digest=input_digest, plan_digest=plan_digest)
    if (not candidate_digests or len(candidate_digests) > 3 or value['candidate_digests'] != candidate_digests):
        raise ProtocolError('comparison candidate digest mapping changed')
    for alias, sha256 in candidate_digests.items():
        if not isinstance(alias, str) or re.fullmatch(r'candidate_[1-3]', alias) is None:
            raise ProtocolError('comparison alias must encode the real attempt')
        digest(sha256)
    comparison = value['comparison']
    if not isinstance(comparison, dict) or not isinstance(comparison.get('candidates'), list) or len(comparison['candidates']) > 3:
        raise ProtocolError('comparison candidate array is invalid')
    for report in comparison['candidates']:
        _bounded_report(report)
    result = vision_qc.parse_comparative_report(json.dumps(comparison), aliases=tuple(candidate_digests), infographic=infographic)
    if any(report.confidence < .85 for report in result.reports):
        raise ProtocolError('comparison_unsettled: candidate confidence is too low')
    return result

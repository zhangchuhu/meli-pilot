"""Offline executable protocol examples. Synthetic pixels are not visual evidence."""
import hashlib
import json
import struct
import sys
import tempfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts import prompt_builder, session_protocol, session_runner, vision_qc
from scripts.generation_capabilities import CapabilityError, GenerationCapabilities


def synthetic_png(rgb):
    def chunk(kind, data):
        return (struct.pack('>I', len(data)) + kind + data
                + struct.pack('>I', zlib.crc32(kind + data) & 0xffffffff))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', 2, 2, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress((b'\0' + bytes(rgb) * 2) * 2))
            + chunk(b'IEND', b''))


def main():
    fixtures = Path(__file__).resolve().parent
    load = lambda name: json.loads((fixtures / name).read_text())
    raw = lambda name: (fixtures / name).read_text()
    context = load('context.json')
    identities = context['input_manifest']['images']
    manifest_digest = hashlib.sha256(json.dumps(
        context['input_manifest'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    if manifest_digest != context['input_digest']:
        raise ValueError('synthetic input manifest digest changed')
    snapshot = session_runner.host_capabilities(fixtures / 'capabilities-codex.json', 'codex', 'codex-session')
    caps = GenerationCapabilities.from_dict(snapshot['generation'])
    caps.validate_inputs(10)
    try:
        caps.validate_inputs(11)
    except CapabilityError:
        pass
    else:
        raise AssertionError('local total11 policy must reject')
    try:
        session_runner.host_capabilities(fixtures / 'capabilities-openclaw-unavailable.json', 'openclaw', 'openclaw-session')
    except ValueError as error:
        if 'capability_missing' not in str(error):
            raise
    else:
        raise AssertionError('unverified OpenClaw runtime must stop')
    with tempfile.TemporaryDirectory(prefix='outfit-examples-') as directory:
        root = Path(directory)
        for name, rgb in {'source_001': (255, 0, 0), 'source_002': (0, 0, 255),
                          'target_001': (0, 255, 0), 'candidate_1': (128, 128, 128),
                          'candidate_3': (64, 64, 64)}.items():
            path = root / (name + '.png')
            path.write_bytes(synthetic_png(rgb))
            if hashlib.sha256(path.read_bytes()).hexdigest() != identities[name]:
                raise ValueError('synthetic image identity changed')
        sources = tuple(session_protocol.ImageIdentity(name, 'attachment-source-' + str(i),
            root / (name + '.png'), identities[name])
            for i, name in enumerate(('source_001', 'source_002'), 1))
        plan = session_protocol.validate_selection(raw('selection.json'),
            request_id=context['selection_request'], input_digest=context['input_digest'],
            sources=sources, capabilities=caps)
        if prompt_builder.plan_digest(plan) != context['plan_digest']:
            raise ValueError('synthetic plan digest changed')
        readings = tuple(session_protocol.validate_inventory(raw(f'inventory-{round_}.json'),
            request_id=f'synthetic-inventory-{round_}', target_digest=identities['target_001'],
            reading_round=round_, target_token='attachment-target-1') for round_ in (1, 2))
        inventory = session_protocol.resolve_inventory(readings)
        if inventory is None:
            raise AssertionError('matching inventories must settle')
        adjudication = session_protocol.validate_inventory_adjudication(raw('inventory-adjudication.json'),
            request_id='synthetic-inventory-adjudication', target_digest=identities['target_001'],
            target_token='attachment-target-1')
        if adjudication is None:
            raise AssertionError('confirmed adjudication must validate')
        info_plan = session_protocol.validate_selection(raw('selection-infographic.json'),
            request_id=context['infographic_selection_request'], input_digest=context['input_digest'],
            sources=sources, capabilities=caps, inventory=inventory)
        if prompt_builder.plan_digest(info_plan) != context['infographic_plan_digest']:
            raise ValueError('synthetic infographic plan digest changed')
        if info_plan.garment_instances != ('main model dress', 'hem detail dress'):
            raise AssertionError('literal confirmed instances must survive')
        reports = []
        for info in (False, True):
            reports.append(session_protocol.validate_review(
                raw('qc-infographic.json' if info else 'qc-ordinary.json'),
                request_id=context['infographic_qc_request' if info else 'qc_request'],
                candidate_sha256=identities['candidate_1'], plan_digest=context['infographic_plan_digest' if info else 'plan_digest'],
                input_digest=context['input_digest'], review_round=1, candidate='candidate_1', infographic=info))
        comparison = session_protocol.validate_comparison(raw('comparison.json'),
            request_id=context['comparison_request'], input_digest=context['input_digest'],
            plan_digest=context['plan_digest'],
            candidate_digests={n: identities[n] for n in ('candidate_1', 'candidate_3')}, infographic=False)
    print(json.dumps({'selection_order': list(plan.reference_tokens), 'inventory_reads': 2,
        'inventory_adjudications': 1, 'ordinary_early_accept': vision_qc.early_accept(reports[0], infographic=False),
        'infographic_early_accept': vision_qc.early_accept(reports[1], infographic=True),
        'comparison_selected': comparison.selected_alias, 'unknown_capacity_total10': 'allowed',
        'unknown_capacity_total11': 'rejected', 'openclaw_unavailable': 'capability_missing', 'external_calls': 0}))


if __name__ == '__main__':
    main()

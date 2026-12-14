# Codex visual QC and comparison

Use for `review_candidate`, `adjudicate_qc` and `compare_candidates` in either host. ArkQCAdapter does not execute here. Reopen the actual target original, **selected ordered reference originals**, and imported candidate(s) for every requested round. Check each supplied SHA-256 and plan/request binding. The generation prompt/tool completion summary is not evidence. Evidence must identify concrete visible regions in target/reference/candidate; unreadable details lower confidence rather than invite guessing.

Review garment construction/silhouette, color/material, details, and preservation of target identity/body/pose/crop/composition/accessories/carried objects/shoes/background/light/shadows. Removing the target's original clothing is intended and must not lower `target_preservation`. Never score/retry/rank by output-vs-target pixel dimensions or aspect ratio. Infographics additionally compare confirmed literal text, each clothing instance, panel count/layout. Python checks structure and deterministic gates; it cannot prove a report's visual truth.

## Complete strict reports

Prefer the [compact v2 QC envelope](session-performance.md), which retains every applicable visual judgment while code supplies identities and ordinary-only null fields. Full v1 remains supported: use the complete [ordinary QC envelope](examples/qc-ordinary.json) or [infographic QC envelope](examples/qc-infographic.json); both include every inner report field and execute with the real validators. The outer fields are exactly `schema_version`, `request_id`, `candidate_sha256`, `plan_digest`, `input_digest`, `review_round`, `report`. Bind every value to the current action; candidate identity is its stable `candidate_alias`. `report` is a full object, never a schematic string. For ordinary targets all six exactness fields are null; infographic reports require booleans and explicit added/missing text arrays.

Complete ordinary example (synthetic identities/scores for schema execution only):

```json
{
  "schema_version": 1,
  "request_id": "synthetic-qc-1",
  "candidate_sha256": "d70102d681737e33d9da908f52a5d06c689ab61511e021bdfb4e2803526635e3",
  "plan_digest": "d345e1e679af37c33706971769c29a53b84abb81fc7a32697eec45723c941b54",
  "input_digest": "cb631eaf51ac0d22c6473d863224218731c55ad6f0ce949076190b4c4a2fb929",
  "review_round": 1,
  "report": {
    "schema_version": 1,
    "candidate": "candidate_1",
    "scores": {
      "garment_construction": 95,
      "color_material": 95,
      "garment_details": 95,
      "target_preservation": 95,
      "text_layout": null
    },
    "critical_defects": [],
    "primary_defect": null,
    "evidence": [
      "Synthetic example only: candidate front closure and hem would need visual comparison with primary and complementary originals."
    ],
    "confidence": 0.95,
    "decision": "accept",
    "exact_text": null,
    "added_text": null,
    "missing_text": null,
    "instances_exact": null,
    "panel_count_exact": null,
    "panel_layout_exact": null
  }
}
```

All inner reports require integer schema_version 1; candidate; five `scores`; enumerated `critical_defects`; nullable `primary_defect`; nonempty evidence array; confidence 0–1; decision (`accept`, `reject`, `retry`); and `exact_text`, `added_text`, `missing_text`, `instances_exact`, `panel_count_exact`, `panel_layout_exact`. Scores are integers 0–100; ordinary `text_layout=null`. Defect codes come from `vision_qc.DefectCode` (wrong collar/open front/missing sleeve/wrong skirt shape, remaining original clothing/missing infographic instance, text/layout changes, identity/pose/accessory/background changes, anatomy/occlusion, color and secondary details). Use their exact underscore strings from the module, not prose.

Python's early acceptance on attempts 1–2 requires garment_construction≥90, color_material≥88, garment_details≥88, target_preservation≥90, confidence≥0.85, and no critical defects. Infographics also require text_layout≥95, exact text/no additions or omissions, exact instances and panel count/layout. A high score or `decision="accept"` cannot override hard defects/exactness. Rejections add only a code-owned enumerated correction to the base prompt; never execute reviewer prose.

## Finite review and waiting

Submit the first complete review with `submit-qc`. A structurally invalid response allows at most two corrective submissions on the same request/candidate; accepted results are immutable and only identical canonical JSON replay is idempotent. Counters persist across restart. A valid high-confidence first report settles immediately; do not manufacture an extra disagreement check. A low-confidence initial report causes at most one fresh reread request for the **same candidate**, no new generation. Two existing valid high-confidence reports with different local accept/reject outcomes allow at most one adjudication. If the final evidence remains low-confidence/unsettled, pause. Maximum is three valid rounds (initial, reread, adjudication), each with at most two structural fixes. Local request stage/round wins over submitted JSON.

Absent tool/report, timeout or exhausted corrections preserve that candidate and return stopped; use [unavailable error](examples/error-unavailable.json) where applicable. Do not count uncertainty as visual rejection, rerun generation, default a missing gate true, or use Ark instead. Review reports, input digest, provenance and histories persist in request materials and canonical `qc_reports` for recovery.

## Third-generation comparison

After three initiated generations, compare every current-cycle digest-verified decodable candidate, including earlier visual rejects. Aliases preserve real attempt ordinals; if attempt2 is absent use `candidate_1`, `candidate_3`, not renumbering. The [complete comparison envelope](examples/comparison.json) binds `schema_version`, `request_id`, `input_digest`, `plan_digest`, `candidate_digests` and `comparison`; the inner object has `schema_version`, complete candidate reports, `ranking`, `selected_alias`. Exact aliases/digests must match the action.

Python ranks lexicographically by garment construction → color/material → garment details → target preservation → earlier attempt. A conflicting model ranking is rejected for correction, not silently accepted. Original plus two corrections is the limit. Missing/low-confidence/unavailable or exhausted correction leaves `comparison_unsettled` and the spent budget intact. No extra generation. Store reports, proposed and local ranking, digests/provenance and selection_reason; recover from that valid checkpoint before further visual calls.

Explain acceptance honestly: `early_qc_pass` means applicable deterministic gates passed; `best_of_budget` means best existing candidate by garment-first ranking and does not mean every QC gate passed. Upload/detail failures resume accepted-local finalization without reselecting or regenerating.

## Evaluation evidence boundary

No real raster corpus/human labels were supplied for this implementation. Tiny synthetic example PNGs only validate protocol/state logic; the example scores are not visual measurements. No visual accuracy numbers or superiority over Ark is established. Same-session planning/review can share confirmation bias; explicit criteria and reopening pixels help but do not eliminate it.

Before claiming visual effectiveness, prepare a human-labeled fixed corpus with severe collar/sleeve/front-closure errors, color drift, changed person/background, infographic typo/omission/missing panel, and defect-free controls. Save per-example target/source/candidate file hashes, human labels, full Codex reports, local decisions and disagreement notes. Record sample size, severe-defect miss count/rate and good-image false-rejection count/rate; human labels are the reference, not Ark judgments. Every blocking structure/text example must be detected and every clean control pass before claiming that finite corpus passed. A corpus result is not a general accuracy guarantee.

An authorized live canary is separately pending: user specifies exact table/view/record limit, actual native edit returns a decodable file, plan/reference order is observed, applicable inventory/QC/comparison reports persist, Feishu appends output, and interruption/recovery causes no repeated edit or upload. Verify no Ark call on session path. Never treat offline unit results as this canary.

For a confirmed `visible_text: []` inventory, preserve the absence of text: a text-free candidate uses `exact_text: true`, `added_text: []`, and `missing_text: []`. Inspect for invented labels or lettering and report any in `added_text`; do not bypass the infographic text/layout score or panel/instance gates.

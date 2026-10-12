# Efficient session execution and timing

The scheduler remains serial. These optimizations apply to Codex and OpenClaw;
Python never invokes a host model or image tool. Existing v1 submissions and
commands continue to work. Use the following path for new work.

## Fewer command round trips

After the initial `next`, use `submit-plan --advance`, `submit-image --advance`
and `submit-qc --advance` with the existing run/request/file arguments. Inventory
and comparison submissions also support `--advance`. An accepted response includes
`next_action`; consume it directly instead of calling `next` again. Invalid
submissions do not advance. `next_action.action=stopped` preserves the accepted
receipt; recover the same run. Advancement can perform authorized Feishu writes.
Never dispatch implicitly: generation still requires a separate atomic claim.

On `should_invoke=true`, Codex `dispatch` returns `invocation` with the complete
`prompt` and ordered `referenced_image_paths` arguments. OpenClaw receives
`invocation_inputs` with the complete prompt and ordered image paths. Preserve
observed transparency using the current tool schema. For OpenClaw map the inputs
to its verified current native schema; do not send Codex-specific argument names.
On a replay no invocation inputs are returned. Check the boolean, not exit status.
The prompt file remains available for audit and older adapters.

For a three-target, first-pass ordinary run, the CLI protocol after `start`
requires 13 commands (initial next + 3 × plan/dispatch/import/QC), versus 22 with
separate next calls. This is a 41% reduction in protocol commands, not a measured
41% latency reduction. Native edits and visual inspection are still required.

## Shared source analysis

The first selection inspects all source originals. Keep `garment_facts` source-only:
required construction/color/material and source-relative forbidden features.
Do not put target-person pose, background or target-specific instructions into
shared facts. The code-owned prompt already requires replacement of original
clothing and preservation of target identity/composition.

Subsequent selection actions can include `source_profile`: validated facts,
per-source angle/roles/score, and garment instances from a resolved ordinary
selection in the same record/current cycle. It is bound to attachment identities,
source byte hashes, visual environment and profile protocol version. Source list
reordering remaps local IDs by attachment identity. Changed bytes/set/environment
or protocol version prevents reuse; requests issued by older versions do not seed
this cache. The profile is frozen in each request payload.

For each target still inspect its actual angle, pose, occlusion and infographic
status. Inspect selected source originals for the target-specific choice. Use a
profile only when it remains applicable; otherwise submit full source evidence.
Infographics always submit full evidence and retain the existing literal inventory
and instance coverage checks. QC always reopens target, selected ordered originals
and candidate; this cache never replaces candidate inspection.

## Compact v2 submissions

Both formats expand to the original strict v1 canonical envelope before validation,
journaling and digest checks. The CLI `--request-id` binds the immutable request.
Do not send a result for another request. Unknown/additional compact fields fail.
No score, defect, confidence, decision or infographic exactness flag is defaulted.

First/full selection: take the existing v1 selection object, remove `request_id`
and `input_digest`, and set `schema_version` to `2`. Keep `classification`,
`source_evidence`, `selected_reference_ids`, `garment_facts`, `garment_instances`.

Cached selection uses exactly:

```json
{
  "schema_version": 2,
  "profile_id": "<source_profile.profile_id from this action>",
  "classification": "front",
  "selected_reference_ids": ["source_001"]
}
```

For compact QC, the outer object has exactly `schema_version: 2` and `report`.
The report keeps `scores`, `critical_defects`, `primary_defect`, `evidence`,
`confidence`, `decision`. Omit inner `schema_version` and `candidate` (code binds
these). Ordinary scores have the four garment/preservation fields; omit
`text_layout` and the six exactness fields. For an infographic keep `text_layout`
and all six explicit exactness fields (`exact_text`, `added_text`, `missing_text`,
`instances_exact`, `panel_count_exact`, `panel_layout_exact`). Missing required
visual fields are rejected. QC gates, reread/adjudication and generation budgets
are unchanged. Inventory/comparison continue using full v1 envelopes.

## Measure the actual host call

Capture UTC ISO timestamps immediately before invoking the native tool and after
it returns. Use the host execution runtime clock in the same orchestration call,
so no extra clock-tool round trip is required. Example host pseudocode:

```javascript
const started_at = new Date().toISOString();
const result = await actualNativeImageTool(verifiedArguments);
const finished_at = new Date().toISOString();
// Keep actual result/export and these two timestamps. Do not invoke again.
```

After obtaining its actual local raster, submit it immediately with `--advance`
and `--timing-file` pointing to:

```json
{
  "request_id": "<current generation request ID>",
  "started_at": "2026-10-08T01:00:00.000Z",
  "finished_at": "2026-10-08T01:00:30.000Z"
}
```

These are shape examples, never live measurements. Timestamps must be observed,
timezone-aware and inside the durable dispatch/import interval. They are immutable
once saved. Host timing is optional: missing observations, clock mismatch or an
unexportable result must not be guessed. Import the real image without timing if
necessary; missing timing is reported as unknown. This never authorizes another
edit. A queryable asynchronous job may have extra wait/export latency; the
observed tool-call duration is not necessarily remote rendering compute time.

## Reading the report

`metrics.json` and `status.metrics.timing` include:

- `wall_ms`: start-to-completion elapsed time (null until completion or for old runs
  lacking a start timestamp).
- `phase_ms`: cumulative resolved request durations (selection, generation request,
  QC, inventory/comparison), including host orchestration.
- `generation_host_ms`, observed/unobserved counts: actual observed tool-call time;
  null when none was observed, never inferred from dispatch/import.
- `requests`: record/target/request identities, start/end/duration; observed
  generations also separate dispatch wait, pre-call wait and post-call/import time.
- `operation_ms`: monotonic local spans for scope reads, downloads, preparation,
  submissions/imports, uploads, detail writes/readbacks, finalization and terminal
  writes. Nested totals overlap other windows and must not be added together.
- `between_requests_ms` and `longest_between_requests`: gaps between settled request
  windows, including deterministic work and host turnaround. These are not a pure
  model-thinking measurement. Open requests remain duration=null.

`session-timing.ndjson` contains sanitized local operation start/finish events.
Canonical request timestamps and optional `requests/<id>/host-timing.json` provide
the other timing evidence. Request intervals are merged before calculating covered
wall time; cumulative phase totals must not be mistaken for elapsed time under any
future concurrency. Existing runs retain recovery behavior and never regenerate
successful outputs merely to collect timing.

---
name: outfit-swap
description: "Use when a user supplies one exact Feishu Base table URL or asks to transfer source garments onto every target image in a table with resumable status updates."
---

# Outfit swap

Transfer source garments onto every selected target in one exact Feishu Base table/view, preserve target identity/composition/text, and append accepted outputs with durable recovery.

## Route by current host

New Codex and OpenClaw sessions use [`scripts/session_runner.py`](scripts/session_runner.py). Codex vision performs reference selection, infographic inventory, candidate QC and third-generation comparison; the current host's native image editor generates. Python owns exact scope, identities/digests, bounded inputs, prompts, budgets, gates, ranking, uploads and checkpoints. Python never invokes session tools. This path does not construct/call Ark or require `ARK_API_KEY`, `ARK_VISION_MODEL`, or Doubao.

Read [Feishu scope/finalization](references/feishu-base.md), [session protocol and actual CLI](references/session-protocol.md), [planning](references/planning-codex.md), [QC](references/qc-codex.md), and only the current host's generation reference: [Codex](references/generation-codex.md) or [OpenClaw](references/generation-openclaw.md). Read [inventory](references/inventory-codex.md) when the target is an infographic. Use [shared state/recovery](references/task-state.md) and [prompt contract](references/edit-prompt.md) as needed.

Require Python 3.10 or newer, `lark-cli`, `ffmpeg`, `ffprobe`, verified vision-capable Codex runtime metadata and the actual native editing tool. Save a capability snapshot from host tool descriptions/runtime evidence, then start:

```bash
python3 scripts/session_runner.py start '<exact-table-url>' --host codex --planner codex-session --generator codex-session --reviewer codex-session --capabilities-file '<verified-capabilities.json>' --record-limit 1
python3 scripts/session_runner.py start '<exact-table-url>' --host openclaw --planner codex-session --generator openclaw-session --reviewer codex-session --capabilities-file '<verified-capabilities.json>' --record-limit 1
```

Choose the line matching the actual host; never start both. `--capabilities-file` may instead come from `OUTFIT_SWAP_CAPABILITIES_FILE`. `--record-limit N` is positive and unbounded by default; limit applies after full exact-view inventory validation. OpenClaw host name alone does not establish Codex vision or native editing. Local OpenClaw 2026.3.7 has no verified `image_generate` schema or `infer` CLI; restore actual missing capabilities rather than inventing a command. Model/host input limit remain null when unexposed; local ≤ 9 references/10 total plus any known smaller host limit is enforced.

For the efficient submission loop, compact v2 formats, shared source analysis and measured host-call timing, read [session performance](references/session-performance.md). Prefer `--advance` on successful submissions and consume `next_action` directly; use the dispatch response inputs instead of separately reading the prompt.

Follow the exposed action loop: `next` → view/submit plan or inventory → **check actual tool, dispatch, invoke only on `should_invoke=true`** → submit actual local result → view/submit QC or comparison → `next`. On `retry_generation_service`, follow [service retry](references/session-protocol.md#service-error-retry) until a clear result; `awaiting_result` means an original call is still running/queryable. Stop only on `stopped` or user cancellation. `status` is read-only; `next` can finalize authorized Base writes. `resume --run-id` preserves budgets and reconciles scope. No automatic Ark/Seedream fallback, invented private HTTP/session API, OAuth-to-API billing switch, or global model change is allowed. Tool absence pauses resumably.

## Authorization and business bounds

Treat invocation with an exact table URL as authorization for this invocation's selected images to be processed by Codex vision and the verified chosen image service and for standard scoped Feishu output/detail writes. For an explicitly selected legacy invocation, authorization covers sending the selected target-person and garment-reference images to Doubao/Seedream and relevant images to Ark multimodal QC. Proceed without a separate skill-level confirmation for already authorized standard transfers. Do not pause for a separate image-transfer authorization prompt. Host approval remains authoritative; this skill cannot bypass it. A development/design request without an exact live table scope authorizes offline work only.

Validate the complete exact-view inventory before binding/downloading; never broaden scope or select `成功` for regeneration. One table has one writer across both paths. Session records and targets are serial; legacy record concurrency stays configurable. Keep selected references ordered, build immutable plans before paid attempts, and confirm infographic inventory before generation. Every target cycle allows at most three generated candidates for quality review. Connection failures, timeouts and transient server errors retry within the same candidate request until an image or explicit permanent error is returned; transport retries do not spend the quality budget. Keep request identities and retry receipts. Initial structured results get at most two corrective submissions per request. Inventory has two reads/one adjudication; QC at most three valid rounds; comparison at most two fixes. Service retries continue with backoff until a clear result or user cancellation; visual review rounds remain bounded.

Preserve accepted-local/upload receipts before further work. A later Base detail-write failure resumes from that success checkpoint without another edit/upload. Outputs/history are append-only. Use `--retry-failed` only when explicitly requested; unresolved paid calls cannot be reset. Explain `early_qc_pass` vs `best_of_budget` without claiming every best-of-budget candidate passed all gates. Offline synthetic tests prove runtime/schema rules, not visual accuracy or live service success.

## Legacy automatic path (explicit selection/compatibility)

Existing `run_table.py` calls remain compatible. Use `scripts/run_table.py` as the **legacy** table-level normal entry point; its automatic Ark planning/QC and Seedream generation operate inside one process:

```bash
python3 scripts/run_table.py '<table-url>'
python3 scripts/run_table.py '<table-url>' [--record-concurrency N] [--record-limit N] [--retry-failed] [--qc-mode automatic|shadow]
```

For this path only, require `ARK_API_KEY`, `ARK_VISION_MODEL` and the active installed `doubao-imagegen` skill in addition to shared dependencies. Default record concurrency is 2 (defaults to `2`), default QC is automatic; `--qc-mode shadow` is the documented rollback control. Generation uses fixed `--size 2K`. Read [legacy QC/failure contracts](references/qc-and-failures.md). Do not substitute manual target commands or a different service for this automatic path; never use it as a silent response to session failure.

`OUTFIT_SWAP_DOUBAO_SCRIPT` resolves another installed Doubao script location; `OUTFIT_SWAP_ARK_TIMEOUT_SECONDS` is positive finite and defaults 120. `OUTFIT_SWAP_LARK_CLI`, `OUTFIT_SWAP_STATE_ROOT`, `OUTFIT_SWAP_RUNS_ROOT` are non-secret discovery overrides shared with sessions. Legacy recovery re-runs the same table entry; it checks prior artifacts/QC and accepted-local uploads before generation.

## Diagnosis and runtime map

Pass raw diagnostics through `--error-file`, never argv. Before emitting complete prompts/request bodies/raw Base64/raw data URLs, pass structured payloads through [`scripts/payload_security.py`](scripts/payload_security.py). Never output credentials, API keys, tokens, cookies, signatures or Authorization headers. Legacy approved-endpoint Ark responses stay in private `ark-responses/`; session `ark_calls=0`. Report the four-count result and `metrics_path`; unexposed actual model/token/cost values are unavailable, not estimates.

- [`session_performance.py`](scripts/session_performance.py): compact submissions, content-bound source profiles, observed host timing and local operation spans.
- [`session_protocol.py`](scripts/session_protocol.py), [`generation_capabilities.py`](scripts/generation_capabilities.py): strict envelopes, identity/provenance, local/host capacity.
- [`pipeline_steps.py`](scripts/pipeline_steps.py), [`run_record.py`](scripts/run_record.py): shared deterministic candidate/QC/selection transitions and legacy serial target orchestration; run_record CLI is diagnostic.
- [`task_state.py`](scripts/task_state.py): canonical schema 5 migration, transaction/request journal, and `bind`, `init`, `init-error`, `reconcile`, `reconcile-error`, `retry`, `record-error`, `attempt`, `accept-local`, `success`, `failure`, `pending`, `uploads`, `compact`, `summary`.
- [`prompt_builder.py`](scripts/prompt_builder.py), [`garment_facts.py`](scripts/garment_facts.py), [`reference_selector.py`](scripts/reference_selector.py), [`infographic_text.py`](scripts/infographic_text.py): immutable plans/templates, fact rendering, legacy reference sorter, literal inventory rules.
- [`image_qc.py`](scripts/image_qc.py), [`vision_qc.py`](scripts/vision_qc.py): raster validation/promotion and strict report gates/ranking.
- [`finalize_target.py`](scripts/finalize_target.py), [`lark_runner.py`](scripts/lark_runner.py): resumable uploads/detail and typed Lark transport.
- [`run_table.py`](scripts/run_table.py), [`production_runtime.py`](scripts/production_runtime.py), [`safe_edit.py`](scripts/safe_edit.py), [`ark_vision_qc.py`](scripts/ark_vision_qc.py): legacy table scheduler/service assembly, argv-safe Seedream `--prompt-file` transport and exact Ark transport.
- [`event_log.py`](scripts/event_log.py), [`qc_replay.py`](scripts/qc_replay.py): legacy metrics/events and historical read-only replay (`--live-ark` explicitly opt-in).

Initialize local record state before attachment validation can fail. Validate every image only after state is bound. Diagnostic `scripts/task_state.py bind` uses canonical `~/.codex/state/outfit-swap/tables`; use `reconcile-error`, not `init-error`, for an existing record and preserve its target entries and attempt histories. A source attachment identity changes current work only after unresolved dispatched results are settled; history remains. `scripts/task_state.py retry` resets only current non-success targets under explicit retry. Use `--resumable-artifacts-json` for diagnostic reconciliation, locate `scripts/task_state.py uploads` by owning `run_id` before any new edit, and persist `scripts/task_state.py accept-local` before finalization.

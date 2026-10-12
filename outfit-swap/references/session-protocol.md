# Durable host session protocol

Read this for every new Codex/OpenClaw session. Python owns exact-view preflight, local identities and hashes, immutable plans/prompts, three-generation budgets, deterministic QC/ranking, uploads and recovery. The host performs each exposed visual or image action; Python never imports or invokes a session tool. Session dependencies are Python 3.10+, `lark-cli`, `ffmpeg`, and `ffprobe`. Ark credentials and Doubao are unnecessary on this path.

## Capability input and start

Capture current host tool description/version and actual visual runtime metadata in a local UTF-8 JSON file. Do not infer provenance from the assistant saying it is Codex. The outer object has exactly `host`, `visual_model`, `generation`. `visual_model` requires `provider`, `model`, `provenance` and optionally `runtime`; this release validates `provider="openai"` plus either `runtime="codex"` or an exposed model name containing `codex`. The runtime is the useful route when an actual model ID is unavailable: use `model=null`, not a guessed ID. Record unknown tool-version fields explicitly in provenance. This structural check cannot authenticate a fabricated snapshot; the host must supply honest evidence.

[Complete Codex capability example](examples/capabilities-codex.json) matches the currently described built-in tool; refresh its provenance for each real host. Generation keys are exactly `backend_id`, `supports_edit`, `max_input_images`, `size_mode`, `timeout_seconds`, `result_delivery`, `supports_query`, `version`, `provenance`, `model`. Unknown numeric input cap/timeout and unexposed actual model remain null. Backend must start `codex.` or `openclaw.` for the chosen generator. Unknown input cap alone does not stop: local policy permits at most nine references plus the target (10 total), and any verified smaller host cap also applies. Missing editing support or Codex visual provenance stops with `capability_missing` before run directories. The [unavailable OpenClaw snapshot](examples/capabilities-openclaw-unavailable.json) is an intentionally rejected discovery result, not proof of tool availability.

With a user-specified exact table scope and a verified snapshot, choose one start command:

```bash
python3 scripts/session_runner.py start '<exact-table-url>' --host codex --planner codex-session --generator codex-session --reviewer codex-session --capabilities-file '<verified-codex-capabilities.json>' --record-limit 1
python3 scripts/session_runner.py start '<exact-table-url>' --host openclaw --planner codex-session --generator openclaw-session --reviewer codex-session --capabilities-file '<verified-openclaw-capabilities.json>' --record-limit 1
```

`--capabilities-file` is required unless `OUTFIT_SWAP_CAPABILITIES_FILE` points to it. `--record-limit` is positive and otherwise unbounded; `--retry-failed` requires explicit failed-record retry authorization. There is no session record-concurrency or shadow-QC flag. `OUTFIT_SWAP_RUNS_ROOT`, `OUTFIT_SWAP_STATE_ROOT`, `OUTFIT_SWAP_LARK_CLI` retain their discovery roles. Complete all exact-view pagination/status/attachment-envelope checks before applying record-limit or downloading. Serial records and serial targets are enforced. The internal run index is not subject to the 256 KiB external JSON submission limit; large queues retain the same status, resume and completion behavior.

## Actual CLI

Run from the skill root. Use the returned `run_id` and each action's original `request_id`, never synthetic example IDs:

```bash
python3 scripts/session_runner.py next --run-id '<run-id>'
python3 scripts/session_runner.py submit-plan --run-id '<run-id>' --request-id '<request-id>' --result-file '<selection.json>'
python3 scripts/session_runner.py submit-inventory --run-id '<run-id>' --request-id '<request-id>' --result-file '<inventory.json>'
python3 scripts/session_runner.py dispatch --run-id '<run-id>' --request-id '<request-id>'
python3 scripts/session_runner.py submit-image --run-id '<run-id>' --request-id '<request-id>' --image '<actual-local-result-path>'
python3 scripts/session_runner.py submit-qc --run-id '<run-id>' --request-id '<request-id>' --result-file '<qc.json>'
python3 scripts/session_runner.py submit-comparison --run-id '<run-id>' --request-id '<request-id>' --result-file '<comparison.json>'
python3 scripts/session_runner.py report-error --run-id '<run-id>' --request-id '<request-id>' --error-file '<error.json>'
python3 scripts/session_runner.py status --run-id '<run-id>'
python3 scripts/session_runner.py resume --run-id '<run-id>'
```

Successful CLI actions print JSON to stdout. Command/preflight errors print sanitized stopped JSON to stderr and exit 1; a structural submission rejection returns accepted=false in stdout, with the correction checkpoint retained. `status` is read-only. `next` advances deterministic local steps and authorized Feishu finalization; it is not read-only. Submissions persist first; the subsequent `next` advances business steps. `resume` restores the same run, reconciles the exact Base view and original schema, and preserves requests/budgets. It is not a new start or a retry reset. `next` repetitions return the same pending request ID.

## Host action loop

Perform one external action at a time. A returned service error follows the retry loop below; a still-running call uses its original wait/query mechanism.

| `action` | Host work and submission |
| --- | --- |
| `select_references` | View the target and all source originals, write a complete envelope, `submit-plan`; follow [planning](planning-codex.md). |
| `read_inventory`, `adjudicate_inventory` | Reopen the target for that round, `submit-inventory`; follow [inventory](inventory-codex.md). |
| `generate` | Verify real tool availability and local inputs, then `dispatch`. Invoke exactly once only when the returned **`should_invoke` is true**; use the host-specific reference. |
| `review_candidate`, `adjudicate_qc` | Reopen target, ordered references, candidate, write full report and `submit-qc`; follow [QC](qc-codex.md). |
| `compare_candidates` | View every supplied candidate and all comparison inputs, `submit-comparison`; retain true attempt aliases. |
| `awaiting_result` | Wait/query the running original task or import its output. |
| `retry_generation_service` | Back off, claim `retry-service` with `expected_unknown_at`, invoke once only on `should_invoke=true`, and import or report the next result. |
| `completed` | Read `metrics_path` and report selected/succeeded/failed/stopped plus acceptance reasons. |
| `stopped` | Report exact reason, preserved request/candidate and `resume` command; await restoration/manual input. |

Selection IDs are resolved against the digest-verified manifest of that exact request, including a submitted infographic draft awaiting inventory. Reordering Base source attachments does not reassign those IDs; changed source sets invalidate the request, and changed source bytes require fresh selection.

A generate action supplies `attempt`, `prompt_file`, `ordered_image_paths` (target first, then ordered references), `input_digests`, `backend_capabilities`, and `result_import`. Read the unchanged code-owned prompt file. An agent loop's generation branch is:

```text
if actual native editing tool is unavailable: pause with the prepared checkpoint
claim = run CLI dispatch for this original request
if claim.should_invoke is not true: stop; do not invoke the tool
invoke the verified native tool once using prompt_file and ordered_image_paths
if actual result has an accessible local bitmap: submit-image for the same request
else if service call failed: report-error outcome=retryable; next; follow service retry
else if successful media needs export: obtain host export; do not regenerate successful media
```

This is host orchestration pseudocode, not a callable Python image API. Check the boolean even after an exit-zero dispatch. Replay returns `already_dispatched`/`should_invoke=false`. Dispatch spends one generation attempt atomically; analysis/inventory/QC never use dispatch or consume generation budget. Never dispatch to probe availability.

## Bounded reviews and recovery

After explicit user authorization, `retry-target --run-id <id> --record-id <id>
--target-id <local-id> --expected-cycle <N>` opens a new cycle for exactly one
exhausted, non-finalized target in an active session. Never invoke automatically.
It archives the old target/plan, retains candidate files, request journals, QC,
metrics and monotonic artifact ordinals, and supersedes pending visual comparison
without uploading its candidates. It refuses unresolved generation outcomes,
accepted outputs and another target's active request. The expected cycle makes
replays idempotent. Other targets are unchanged; new selection builds the new
prompt. This is a new three-attempt cycle, not deletion of earlier spent calls.

When the same native tool reveals a smaller input cap, use
`tighten-capacity --run-id <id> --max-input-images <N> --evidence-file <json>`.
The UTF-8 evidence file contains exactly `{"evidence":"observed tool limit"}`.
Only a tighter cap (2–10 total images) is allowed, without changing backend or
model. Settle all original requests first. Pending targets may be replanned only
when all their dispatched generations have confirmed failures; any existing or
unknown candidate blocks this operation. The command archives old plans, keeps
requests/attempt history and spent budget unchanged, and issues fresh selection
through `next`. A durable transition recovers interrupted writes automatically.
Successful targets remain untouched. This is not a new retry cycle or a budget
reset. Do not invoke an already-known over-cap request again.

Pre-receipt legacy checkpoints retain record-local recovery ownership. When no
table ownership receipt exists, a historical legacy record outside the fully
validated selected queue does not prevent a new session. Its state, artifacts,
history and spent budget remain untouched. Any selected legacy record with an
active target blocks the whole queue before binding or downloading. This is not
a backend migration or permission to retry that record. Active table receipts,
receipt-backed unknown paid outcomes, and unfinished session journals still
block other runs across the entire table. Never remove a receipt to use this
compatibility path.

For each structural response allow the original submission plus at most two corrective submissions on the same request. Read `validation_errors` and correct only the invalid envelope while preserving all identities. A third invalid submission persists waiting; do not create replacement requests or reset correction counts. A manually repaired valid response may still be submitted on the preserved request.

Infographics require two reads and at most one adjudication before generation. Candidate QC allows initial review, one low-confidence reread, at most one applicable disagreement adjudication (three valid rounds total); comparisons get at most two structural corrections and no extra generation. Missing tools/report timeouts pause. Do not repeatedly call a missing tool, spawn reviewers, silently choose another model, or fall back to Ark.

The semantic generation lifecycle is prepared → dispatched → result imported → QC pending → finalized. Canonical journal implementation stores request statuses `requested`, `dispatched`, `unknown`, `resolved`, `waiting`, `stale`; analysis submissions are resolved immutable results. These are storage terms, not additional CLI actions.

## Service error retry

Connection failure, timeout, HTTP 429 and transient 5xx responses use
`report-error` with `outcome="retryable"` (existing `unknown` reports are also
recoverable), then `next`. When action is `retry_generation_service`, run:

```bash
python3 scripts/session_runner.py retry-service --run-id '<run-id>' --request-id '<request-id>' --expected-unknown-at '<action.expected_unknown_at>'
```

Invoke the same native tool only if `should_invoke=true`, using the returned
`invocation`/`invocation_inputs`. Import an actual image immediately. After another
service error, report it and repeat with the NEW action timestamp. Back off 5, 10,
20, then at most 60 seconds between errors; honor a longer server retry-after using
interruptible waits. Continue until an image, explicit permanent error, missing
capability, or user cancellation. Do not impose the three-candidate quality budget
on transport retries. Python only claims retries; the host executes this loop.

Permanent authentication/permission/input errors and explicit refusals must stop
with their concrete reason (use unavailable for a required capability/configuration
fix); never relabel a refusal as a transient service error. An explicit terminal
generation failure uses failed. A still-running tool call is waited on rather than
reissued; queryable task IDs use the original query mechanism. Successful media
without local export requires export, not another generation.

Older unknown requests without query support are eligible through the same command.
Each retry keeps the original request, immutable prompt/inputs, first dispatch time
and quality attempt number, and stores a service-retry receipt. Timestamp matching
and the command lock prevent duplicate claims for the same reported error. Repeated
plain dispatch never reissues a call. Generation request metrics count logical
candidate requests; service-retry receipts record additional transport claims.
Unknown outcomes can have succeeded remotely, so transport retries can produce
extra remote work; only the first imported result is retained, and output uploads
remain idempotent. Do not delete ownership/checkpoints or invent confirmed failure.

Error files have exactly `outcome`, `error`, and optionally `host_task_id`. Accepted outcomes are `unknown`, `retryable`, `failed`, `unavailable`. [Unknown](examples/error-unknown.json), [confirmed failure](examples/error-failed.json), and [visual unavailable](examples/error-unavailable.json) are complete examples. Use generation error reporting only after dispatch; before dispatch, tool absence leaves the prepared request untouched. For analysis/QC, unavailable sets recoverable waiting, not record failure. Never classify an ambiguous host result as confirmed failure.

`submit-image` validates readable/decodable supported raster bytes and normalizes to PNG when needed. It copies to an immutable attempt path; it does not rename a suffix to pretend conversion. Same normalized digest replay is idempotent; a conflicting digest cannot replace it. Accepted-local work drains upload/detail before any new selection/edit. Upload success followed by detail failure resumes from its receipt and never repeats upload or generation.

One table has one writer across legacy/session hosts. Short OS locks protect command/state transactions, with durable ownership receipts for conflict/recovery detection. Do not launch another run or delete a receipt/lock inode. Cross-host continuation keeps the original generation backend/capability snapshot; query/import its original request, never substitute another service. A new paid cycle requires explicit retry once unresolved calls are settled. At an explicit new-cycle retry, a changed verified generation snapshot requires fresh reference selection and a new plan before dispatch; an unchanged snapshot reuses the existing plan. Historical outcomes/plans/digests remain intact; the working budget never resets on `resume`.

## Offline executable examples

From the skill root, run:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 references/examples/validate.py
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest scripts.session_examples_test
```

All JSON fixtures are complete, strict schema examples with synthetic identities and real synthetic byte hashes. The executable builds tiny colored PNGs in a temporary directory, validates source order, complete ordinary/infographic reports, inventory and comparison schemas, and capability boundaries with the real code. It performs zero network/tool calls. The example reports are fabricated **for schema execution only**, not scores of actual garments; never submit them to a live request. Actual requests must bind their own ID/digests/plan and use observed visual evidence.

## Efficient compatible extensions

See [session performance](session-performance.md) for `--advance`, compact v2 plan/QC submissions, record-local source profiles, dispatch invocation inputs and `submit-image --timing-file`. Full v1 envelopes remain the canonical journal format and all old commands remain valid. An accepted `--advance` response contains `next_action`; no extra `next` is needed. Failed advancement leaves the submission accepted and recoverable.

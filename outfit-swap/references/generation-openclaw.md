# OpenClaw native image editing

Use only for `host=openclaw`, `generator=openclaw-session`. OpenClaw is a host, not proof of a Codex visual model. Planning/inventory/QC require an actually configured vision-capable Codex runtime with host-sourced provenance; never change a user's global default model automatically.

## Availability evidence and current limitation

Local read-only checks on 2026-10-07: `openclaw --version` returns **2026.3.7 (42a1394)**; `openclaw --help` contains no `infer` command. These checks establish installed CLI version only; no local `image_generate` session schema, authenticated editing account, result export or task query was verified. Do not execute newer `openclaw infer image edit` examples against this installation. The [complete unavailable snapshot](examples/capabilities-openclaw-unavailable.json) records this limitation and intentionally fails session start with `capability_missing`. Restore the required native tool/runtime first; do not fabricate a supports-edit claim to pass preflight.

For an already started run, stop at the prepared request before dispatch if the real tool is absent. For a previously dispatched result, preserve `awaiting_result` and recover the original output/task. Neither absence authorizes Ark fallback, another provider, extra generation or API-key billing.

## Conditional mapping when the native tool is exposed

Current upstream [image tool documentation](https://docs.openclaw.ai/tools/image-generation) describes `image_generate` accepting `prompt`, `images` (ordered edit paths), and `action`; list/status exist in that documented version. This is upstream evidence, not the installed 2026.3.7 schema. Use only fields/actions that the **actual session** exposes. An upstream-shaped edit example is:

```json
{
  "action": "generate",
  "prompt": "Replace this sentence with the full unchanged action prompt_file contents.",
  "images": ["/absolute/task/target.png", "/absolute/task/primary.png"]
}
```

If the actual schema differs or cannot accept both target and references, stop. Before starting, capture its observed version/schema, editing support, total-input maximum (including target), size expression, timeout, result delivery, query support and actual model if exposed. Keep unknown numbers/model null, and enforce local max 10 plus verified backend bounds. Do not borrow Seedream's target-plus-nine allowance or assume a provider's advertised model is the actual model. Freeze this capability snapshot for a paid cycle. Read target/reference originals with the actual host visual tool, and map `ordered_image_paths` target-first without reranking.

[Upstream OpenAI image routing](https://docs.openclaw.ai/providers/openai/image-and-video) describes Codex OAuth editing; [authentication documentation](https://docs.openclaw.ai/providers/openai/authentication) distinguishes Codex OAuth from Sign in with ChatGPT and API keys. None proves this installation/account works. Retain the user's configured authorized route; missing access pauses and must not silently switch to API billing. Never read/export tokens or implement private HTTP calls.

After verified availability and input access, call `dispatch`; invoke native `image_generate` only when `should_invoke=true`. Take the complete prompt and ordered paths from dispatch `invocation_inputs` (or `prompt_file` for older drivers); map size/composition only to actual supported fields, never force an unverified model or fixed pixel size. Save a returned host task ID immediately using `report-error` with `outcome="unknown"` while waiting; query the original task only if current schema supports it. Import an actual returned local raster or use the host's supported artifact export, then `submit-image --advance` with observed `--timing-file` when available, as described in [session performance](session-performance.md). Do not assume an `--out` switch or convert a displayed attachment URL into a private downloader. Successful media without export means recoverable waiting. Returned connection/timeout/transient server failures follow [service retry](session-protocol.md#service-error-retry). Repeated ordinary dispatch never generates again; only a claimed retry-service authorizes the next transport call.

# Codex built-in image editing

Use only for `host=codex`, `generator=codex-session`. The current session tool is `image_gen.imagegen` (tool metadata may spell it `image_gen__imagegen`). It is separate from OpenClaw `image_generate`. Read its current description each host session; this snapshot is dated 2026-10-07. Supported inputs exposed here are `prompt`, `referenced_image_paths`, `num_last_images_to_include`, and `transparent_background`. Model ID, numeric image maximum, pixel-size control, query-task API and output-path parameter are not exposed. Record generation `model=null`, `max_input_images=null`, unknown timeout=null and provenance from this schema. Do not copy CLI/API model/size controls into the built-in call.

Before dispatch, confirm the tool is actually available and every ordered local input remains accessible. Open the target and selected reference originals with the real `view_image` tool (not a contact sheet alone). For local paths, use `referenced_image_paths` for **every** target/reference in `ordered_image_paths`, target first. Omit `num_last_images_to_include`; the two mechanisms are mutually exclusive. The recent-image mechanism is only for edits whose targets lack local paths; it is not needed for this CLI's locally materialized manifest. Local policy allows at most 10 total, including the target; apply a known smaller host maximum if one later appears.

Call `dispatch` and invoke the built-in tool only on `should_invoke=true`. Its `invocation` contains the complete code-owned prompt and ordered local paths; use it directly instead of a separate prompt-file read. Preserve observed transparency. The exact `prompt_file` remains available for older drivers. The actual argument shape for an opaque target example is:

```json
{
  "prompt": "Use the complete unchanged UTF-8 prompt read from this generate action's prompt_file.",
  "referenced_image_paths": ["/absolute/task/target.png", "/absolute/task/primary.png", "/absolute/task/complement.png"],
  "transparent_background": false
}
```

That prompt sentence is a shape example, not the live edit prompt. Replace it with the full code-owned file contents and paths from the action. Preserve target transparency: true for an existing transparent background or requested transparent output, false for an opaque target. Match target composition through the prompt; do not demand legacy fixed 2K or invent a `size`, `model`, `out`, `quality`, or `input_fidelity` field. The generated artifact's pixel dimensions/aspect difference is not a QC acceptance criterion.

The tool can take minutes; use its documented asynchronous wait/return mechanism without invoking it again. A result is not guaranteed to contain a local path. Inspect the actual returned artifact metadata: import an already returned accessible local file or use the host's legitimate export capability when provided. Never assume `--out`, invent a private download API, scrape account URLs, or substitute API-key billing. If successful media has no importable file, record `outcome="unavailable"` and request host export. If the call returns a connection/timeout/transient server error, report `retryable` and follow [service retry](session-protocol.md#service-error-retry) until a clear result. No task-query API is exposed here (`supports_query=false`).

Use `submit-image --image '<actual-local-result-path>' --advance` on the same request, with observed `--timing-file` when available; see [host timing](session-performance.md). Consume the returned `next_action` directly. Python validates and normalizes raster bytes and stores a digest-bound immutable attempt. Display the actual returned media when useful, then reopen the imported image for [Codex QC](qc-codex.md). Completion text is not visual evidence. Replay with `should_invoke=false` or `awaiting_result` must never invoke imagegen again.

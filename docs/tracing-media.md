# Voice and video tracing

The production graph binds a media observer to the selected storyboard and its
revision when it runs M01, M02 or M03. Inject a separate `MediaTraceApproval`
into `production_build` to opt in. Without it, the existing local logging and
measurements remain available.

| Stage | What it measures |
| --- | --- |
| `voice-tts-post` | One actual ElevenLabs synthesis request |
| `voice-reuse` | One verified audio scene read from storage, with no request or duration |
| `timeline` | Timeline generation |
| `remotion` | Rendering |
| `ffmpeg_sound` | Video and audio combination |
| `compression` | Extra compression when the final file is too large |
| `final_quality` | Final file quality check |
| `tile_check` | Repeated-screen check |
| `reuse` | Verification and reuse of an existing video, with no rendering |

Some verification spans run inside `reuse`. Their duration is included in the
duration of `reuse`.

The observer records a span with the stage, elapsed time and a fixed failure
category. When configured, the execution environment must be approved for the
receiver. The environment stays local, along with dialogue, audio, video,
paths, command arguments and error details. Candidate identifiers and
revisions are used locally for approval. The check must return a fresh `LANGFUSE` result for the exact storyboard
revision and destination. The exporter repeats the check before every
delivery attempt. Production and reuse continue under their existing rules
when approval is missing or telemetry fails.

An optional `media_trace_id` resolver can group observations by the external
UUID of the current run. Grouping also requires positive linkage approval.
When the resolver is supplied but has no usable ID, that run skips media
export. This keeps incomplete runs from appearing as unrelated standalone
records.

The [receiver test](../tests/adapters/test_media_tracing.py) uses a loopback
server. The [graph assembly test](../tests/test_media_tracing_pipeline.py)
checks that each production node sees the selected storyboard and revision.
Actual dashboard receipt requires a separately approved Langfuse project
and verification.

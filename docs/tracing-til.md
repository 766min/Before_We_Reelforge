# TIL model-call tracing

The existing AI transmission check runs before each model attempt. Langfuse recording requires its own fresh approval for the source revisions or the stored draft identified by that attempt.

| Model call | Step | Approval scope |
| --- | --- | --- |
| First draft or rewrite after P02 feedback | `refine-til` | Complete set of current source revisions |
| Evaluate one stored draft | `evaluate-til` | Document ID and version of the draft being evaluated |
| Compare a rewritten draft with its predecessor | `evaluate-til` | Document ID and version of the rewritten draft |
| Compare the originals with the first stored draft | `compare-original` | Document ID and version of the first stored draft |

The revision comparison's AI transmission check still covers both drafts and their sources. The original comparison reads the first stored draft for the current document, which can have a different version from the draft being considered for adoption.

| Operation | Model attempts | Expected Generations with a healthy receiver and full sampling |
| --- | ---: | ---: |
| AI and tracing both approved | 1 | 1 |
| AI approved, tracing denied or disabled | 1 | 0 |
| Existing AI transmission check denies the request | 0 | 0 |
| Resume from a valid saved answer | 0 | 0 |

If answer validation fails and the workflow calls the model again, the retry supplies a fresh scope. The adapter checks approval before the model attempt and before each outgoing request to Langfuse. The receiver gets only the metadata described in [AI call tracing](tracing.md#보내는-것). The allowed fields exclude original text, prompts, answers, and document identities.

Run `uv run --locked pytest -q tests/test_til_trace_integration.py` to check the server's P01 wiring. The test checks the exported OTLP request with a synthetic original, fake model, and fake receiver. It expects one model attempt under each tracing decision and a Generation only when tracing is approved.

The review and original comparison tests verify that the model receives the current target for each actual attempt and that saved answers add zero attempts. Real Langfuse verification requires an approved policy and receiver.

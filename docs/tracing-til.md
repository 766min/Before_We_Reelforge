# TIL refinement tracing

P01 passes the `refine-til` step and the complete set of current source revisions when it calls the model to write the first draft. The model's existing AI transmission check runs first. Langfuse recording requires its own fresh approval for the same source revisions.

| First-draft operation | Model attempts | Expected Generations with a healthy receiver and full sampling |
| --- | ---: | ---: |
| AI and tracing both approved | 1 | 1 |
| AI approved, tracing denied or disabled | 1 | 0 |
| Existing AI transmission check denies the request | 0 | 0 |
| Resume from a valid saved answer | 0 | 0 |

If answer validation fails and P01 later calls the model again, the retry supplies a fresh scope. Approval is checked for each attempt. The receiver gets only the metadata described in [AI call tracing](tracing.md#보내는-것). The original text, prompt, answer, and source references stay out of the trace.

Run `uv run --locked pytest -q tests/test_til_trace_integration.py` to check the server's P01 wiring. The test checks the exported OTLP request with a synthetic original, fake model, and fake receiver. It expects one model attempt under each tracing decision and a Generation only when tracing is approved.

Recording for P02 evaluation, rewrites, and original comparison follows separately. Real Langfuse verification requires an approved policy and receiver.

# Storyboard model tracing

The storyboard writer and evaluator pass the current target to the shared
[AI tracing adapter](tracing.md) after the model transmission check succeeds.
The adapter checks Langfuse approval for each attempt.

| Model call | Trace step | Approval target |
| --- | --- | --- |
| P04 persona or P05 master writes a storyboard, including a fresh write after “regenerate” | `generate-storyboard` | Adopted TIL document and version used in the prompt |
| P04 or P05 revises a storyboard using feedback | `revise-storyboard` | Existing storyboard candidate and version being revised |
| E01 evaluates or reevaluates a stored storyboard | `evaluate-storyboard` | Stored storyboard candidate and version being evaluated |

A retry that calls the model again supplies its own trace scope. Reusing a
stored storyboard or completed evaluation makes zero new model calls.
An AI transmission denial prevents the model call. A Langfuse denial allows
the independently approved model call to proceed. The candidate and document
references are local approval inputs. The shared adapter controls the fields
sent to Langfuse.

The [writer tests](../tests/storyboard/test_generate.py) and
[evaluator tests](../tests/test_storyboard_evaluator.py) use synthetic model
doubles to check step, target version, retries, reuse, and concurrent calls.
The [adapter tests](../tests/adapters/test_tracing.py) cover receiver behavior.
Verification against an approved Langfuse project remains pending.

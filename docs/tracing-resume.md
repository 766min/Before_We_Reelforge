# Trace continuity across run recovery

[Per-call tracing](tracing.md) and [run recovery](recovery.md) have separate
jobs. Checkpoints determine which completed work the graph can reuse.
The external trace ID lets an operator find approved observations from the
same production run.

## Isolated storage boundary

A new run can store a random UUIDv4 through an injected
[`TraceRunStore`](../src/reelforge/trace_run.py). The store uses the internal
run ID as its local lookup key. It atomically returns the stored ID if two
starts race. A resumed invocation only reads the mapping. If the store is
absent, a lookup misses, storage fails, or the value is invalid, the resolver
returns no external ID. The caller skips the linked recording and continues
the business invocation once under its existing recovery rules.

The production store is `TraceRunFileStore`. Keep its directory on the
private, persistent data volume used by the server. Every process that can
resume a run needs access to the same directory. Each entry is named using
a digest of the internal run ID and contains its random external UUID. The
filesystem must support hard links so a racing start can publish a complete
entry atomically without replacing an existing entry. The
[storage tests](../tests/test_trace_run.py) exercise the real store in a
temporary folder, including a separate Python process.

## Optional call linkage

A server that has an approved linkage policy can call
`with_trace_run_store(build, store)` when assembling its graph.
`runs.start` creates the mapping before the first graph invocation.
`runs.answer` and `runs.proceed` read the existing mapping when they
resume graph work. The execution context carries the UUID to the existing
[trace scopes](../src/ports/tracing.py) during the invocation. Graph
checkpoints exclude the UUID and the context is cleared after each invocation.
The parallel storyboard writer and evaluator pass only this binding into
their model workers.

An explicit or runtime-bound trace scope can carry the external UUID to
an individual model call. The configured receiver must have a fresh
transmission check and a separate positive linkage check for the current
scope. Both checks run before the attempt and again before each actual HTTP
send. The recorder compares the receiver settings again after the send-time
checks, which can take time. A rejected linked call continues its model work
without recording.
A graph assembled without a store can still use ordinary per-call tracing.
If a linked invocation cannot load a valid UUID, the model work proceeds
and skips recording for that invocation.

The [recorder](../src/adapters/tracing.py) opens a root observation from an
empty OpenTelemetry context. It uses the external UUID as the trace ID and
generates a new span ID for each attempt. With the Langfuse ratio setting or
either built-in OpenTelemetry ratio sampler, the sampling decision uses
random bits in the UUID so a resumed invocation receives the same decision.
Each observation measures just its current model call.

The [loopback tests](../tests/adapters/test_tracing.py) inject synthetic
linkage and use a minimal LangGraph graph. They check a PostgreSQL checkpoint
across processes and verify that completed model work is skipped on resume.
The [runtime tests](../tests/test_trace_runtime.py) verify the production
execution entry points with isolated checkpoints and synthetic model calls.
The wrapper is opt-in. Server activation requires an approved receiver
and linkage policy. The storage adapter does not expire entries. The
operator needs to account for the mapping directory in the existing
data-volume lifecycle. Verification with an approved Langfuse project
is pending.

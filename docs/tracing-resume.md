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

The [boundary tests](../tests/test_trace_run.py) use a temporary SQLite store
and a separate Python process. The SQLite implementation is test-only.

## Optional call linkage

An explicit [trace scope](../src/ports/tracing.py) can carry the external
UUID to an individual model call. The configured receiver must have a fresh
transmission check and a separate positive linkage check for the current
scope. Both checks run before the attempt and again before each actual HTTP
send. The recorder compares the receiver settings again after the send-time
checks, which can take time. A rejected linked call continues its model work
without recording.
Calls without an explicit UUID still use ordinary per-call tracing.

The [recorder](../src/adapters/tracing.py) opens a root observation from an
empty OpenTelemetry context. It uses the external UUID as the trace ID and
generates a new span ID for each attempt. With the Langfuse ratio setting or
either built-in OpenTelemetry ratio sampler, the sampling decision uses
random bits in the UUID so a resumed invocation receives the same decision.
Each observation measures just its current model call.

The [loopback tests](../tests/adapters/test_tracing.py) inject synthetic
linkage and use a minimal LangGraph graph. They check a PostgreSQL checkpoint
across processes and verify that completed model work is skipped on resume.
The production server does not supply a link policy or store. Wiring to the
production graph, storage and retention, grouping across versions, receiver
approval and verification with an approved Langfuse project remain pending.
The first TIL tracing PR (#375) and the follow-up for BEF-120 (#354) are
tracked separately.

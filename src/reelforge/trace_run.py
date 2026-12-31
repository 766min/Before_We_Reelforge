"""Resolve an external trace ID without coupling telemetry to run recovery."""

from typing import Protocol
from uuid import UUID, uuid4


class TraceRunStore(Protocol):
    def load(self, run_id: str) -> UUID | None:
        """Read the existing mapping without creating one."""
        ...

    def load_or_create(self, run_id: str, candidate: UUID) -> UUID:
        """Atomically persist the candidate once and return the stored winner."""
        ...


def trace_for_run(run_id: str, *, store: TraceRunStore | None, resume: bool) -> UUID | None:
    """Return only the external ID, or disable linked recording for this invocation."""
    if store is None:
        return None

    try:
        trace_id = store.load(run_id) if resume else store.load_or_create(run_id, uuid4())
    except Exception:
        # Optional telemetry storage must never interrupt or retry the business run.
        return None

    if isinstance(trace_id, UUID) and trace_id.version == 4:
        return trace_id
    return None

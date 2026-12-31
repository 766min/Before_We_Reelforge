"""Approved voice and video observations for the current storyboard revision."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

from reelforge.contracts.preflight import TransmissionCheck

from .tracing import record_media_span
from .video import MediaObserver


@dataclass(frozen=True, kw_only=True)
class MediaTraceScope:
    step: str
    target_id: str
    version: int
    external_trace_id: UUID | None = field(default=None, repr=False)


@dataclass(frozen=True, kw_only=True)
class MediaTraceApproval:
    project: str
    base_url: str
    public_key: str = field(repr=False)
    approved_environments: frozenset[str]
    check: Callable[[MediaTraceScope], tuple[TransmissionCheck, ...]] = field(repr=False)
    check_link: Callable[[MediaTraceScope], bool] | None = field(default=None, repr=False)

    def allows(self, scope: MediaTraceScope, environment: str | None) -> bool:
        if environment is not None and environment not in self.approved_environments:
            return False
        if scope.external_trace_id is not None and (
            scope.external_trace_id.version != 4
            or self.check_link is None
            or self.check_link(scope) is not True
        ):
            return False
        start = datetime.now(UTC)
        checks = self.check(scope)
        end = datetime.now(UTC)
        if len(checks) != 1:
            return False
        check = checks[0]
        return (
            check.source is None
            and check.target_id == scope.target_id
            and check.version == scope.version
            and check.service == "langfuse"
            and check.project == self.project
            and start <= datetime.fromisoformat(check.checked_at) <= end
            and check.allows_trace({"step", "duration", "error_type"})
        )


def media_observer(
    approval: MediaTraceApproval,
    *,
    target_id: str,
    version: int,
    trace_id: Callable[[], UUID | None] | None = None,
) -> MediaObserver:
    """Keep approval inputs local and recheck them before each HTTP send."""
    external_id = None
    if trace_id is not None:
        with suppress(Exception):
            external_id = trace_id()

    def observe(step: str, outcome: str, duration_ms: float | None) -> None:
        if trace_id is not None and not isinstance(external_id, UUID):
            return
        if not target_id.strip() or type(version) is not int or version < 1:
            return
        scope = MediaTraceScope(
            step=step, target_id=target_id, version=version, external_trace_id=external_id
        )
        record_media_span(
            step=step,
            outcome=outcome,
            duration_ms=duration_ms,
            base_url=approval.base_url,
            public_key=approval.public_key,
            allowed=lambda environment: approval.allows(scope, environment),
            external_trace_id=external_id,
        )

    return observe

"""Media observations through the same checked OTLP receiver as model calls."""

import os
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from langfuse import propagate_attributes
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from test_tracing import Server, _sent, _wire_ids  # type: ignore[import-not-found]
from test_tracing import langfuse as langfuse
from test_tracing import server as server

from adapters.media_tracing import MediaTraceApproval, MediaTraceScope, media_observer
from reelforge.contracts.preflight import TransmissionCheck


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("allowed", 3),
        ("revoked", 0),
        ("retry", 1),
        ("wrong-version", 0),
        ("wrong-receiver", 0),
        ("wrong-environment", 0),
        ("link-rejected", 0),
        ("linked-id-missing", 0),
        ("disabled", 0),
    ],
)
def test_media_wire(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, mode: str, expected: int
) -> None:
    trace_id = uuid4()
    allowed = True
    checked: list[tuple[str, str, int]] = []
    if mode == "retry":
        langfuse.drop_trace_response = True
    if mode == "disabled":
        monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    monkeypatch.setenv("APP_ENV", "pilot")

    def check(scope: MediaTraceScope) -> tuple[TransmissionCheck, ...]:
        checked.append((scope.step, scope.target_id, scope.version))
        return (
            TransmissionCheck(
                purpose="LANGFUSE",
                service="langfuse",
                project="pilot-project",
                target_id=scope.target_id,
                version=scope.version + (mode == "wrong-version"),
                allowed_fields=("step", "duration", "error_type"),
                checked_at=datetime.now(UTC).isoformat(),
                sharing_ok=allowed and not langfuse.lost_trace_responses,
                fields_ok=True,
                redaction_ok=True,
            ),
        )

    policy = MediaTraceApproval(
        project="pilot-project",
        base_url="http://127.0.0.1:1" if mode == "wrong-receiver" else langfuse.url,
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"],
        approved_environments=frozenset({"pilot"}) if mode != "wrong-environment" else frozenset(),
        check=check,
        check_link=lambda scope: mode != "link-rejected" and scope.external_trace_id == trace_id,
    )
    observe = media_observer(
        policy,
        target_id="internal-candidate",
        version=7,
        trace_id=lambda: trace_id if mode != "linked-id-missing" else None,
    )
    with propagate_attributes(user_id="private-user", metadata={"customer": "private-team"}):
        observe("voice-tts-post", "rate_limit", 230.5)
    if mode == "allowed":
        observe("voice-reuse", "ok", None)
        observe("remotion", "none", 25)
    observe("internal-command", "ok", 0)
    observe("remotion", "private-exception-text", 0)
    observe("remotion", "none", float("inf"))
    if mode == "revoked":
        allowed = False
    spans = langfuse.received()
    assert len(spans) == expected
    assert all(item[1:] == ("internal-candidate", 7) for item in checked)
    assert "internal-candidate" not in _sent(langfuse)
    assert "private-exception-text" not in _sent(langfuse)
    assert "private-user" not in _sent(langfuse)
    assert "private-team" not in _sent(langfuse)
    if expected:
        first = spans[0]
        assert first["name"] == "voice-tts-post"
        assert first["langfuse.observation.type"] == "span"
        assert first["langfuse.observation.status_message"] == "rate_limit"
        assert "langfuse.environment" not in first
        assert "langfuse.observation.usage_details" not in first
        assert {record[0] for record in _wire_ids(langfuse)} == {trace_id.bytes}
    if mode == "allowed":
        assert spans[1]["name"] == "voice-reuse"
        assert "langfuse.observation.status_message" not in spans[1]
        durations = {
            span.name: span.end_time_unix_nano - span.start_time_unix_nano
            for body in langfuse.raw
            for resource in ExportTraceServiceRequest.FromString(body).resource_spans
            for scope_spans in resource.scope_spans
            for span in scope_spans.spans
        }
        assert durations == {
            "voice-tts-post": 230_500_000,
            "voice-reuse": 0,
            "remotion": 25_000_000,
        }
    if mode == "retry":
        assert langfuse.lost_trace_responses == 1
        assert len(checked) >= 3

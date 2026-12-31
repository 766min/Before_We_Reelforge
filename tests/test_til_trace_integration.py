"""Verify P01 tracing through the server's graph assembly with synthetic inputs."""

import gzip
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langfuse._client.resource_manager import LangfuseResourceManager
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from test_graph_server import ready as ready  # type: ignore[import-not-found]
from test_graph_server import wired as wired
from test_til_pipeline import (  # type: ignore[import-not-found]
    BODY,
    MemoryFiles,
    MemoryLedger,
    _draft_payload,
    _make_source,
    _state,
)

from adapters import learning_topics, llm, uploads, users
from adapters.tracing import TraceApproval
from common.exceptions import RetryableError
from ports.tracing import TraceScope
from reelforge import graph_server
from reelforge.contracts.documents import SourceRef
from reelforge.contracts.preflight import TransmissionCheck
from reelforge.server_wiring import GraphAppConfig

RECEIVER = "http://127.0.0.1:1"


@pytest.fixture
def trace_receiver(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[bytes]]:
    """Capture the real OTLP export request at the HTTP transport."""
    received: list[bytes] = []

    def receive(
        session: requests.Session, request: requests.PreparedRequest, **kwargs: object
    ) -> requests.Response:
        assert request.url == f"{RECEIVER}/api/public/otel/v1/traces"
        assert isinstance(request.body, bytes)
        received.append(
            gzip.decompress(request.body)
            if request.headers.get("Content-Encoding") == "gzip"
            else request.body
        )
        response = requests.Response()
        response.status_code = 200
        return response

    for name in (
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
        "OTEL_TRACES_SAMPLER",
        "LANGFUSE_TRACING_ENVIRONMENT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(requests.Session, "send", receive)
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_BASE_URL", RECEIVER)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "synthetic-trace-secret")
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "1")
    monkeypatch.setenv("APP_ENV", "pilot")
    try:
        yield received
    finally:
        LangfuseResourceManager.reset()


@pytest.mark.parametrize(("trace_allowed", "retry"), [(True, False), (False, False), (True, True)])
def test_server_p01_exports_only_approved_refinement_metadata(
    ready: Path,
    wired: list[GraphAppConfig],
    trace_receiver: list[bytes],
    monkeypatch: pytest.MonkeyPatch,
    trace_allowed: bool,
    retry: bool,
) -> None:
    original_marker = "synthetic-original-marker"
    answer_marker = "synthetic-answer-marker"
    body = f"{BODY}{original_marker}\n"
    source = _make_source(namespace="synthetic-source", revision="r2", body=body)
    assert source.drive_file_id is not None
    files = MemoryFiles(raw_tils={source.drive_file_id: (body, source.sha256)})
    MemoryLedger(sources={("synthetic-source", "S01", "r2"): source}).install(monkeypatch)
    monkeypatch.setattr(uploads, "latest_for_source", lambda _: source)
    monkeypatch.setattr(graph_server, "DriveFiles", lambda: files)
    monkeypatch.setattr(learning_topics, "find", lambda _: SimpleNamespace(category="docker"))
    monkeypatch.setattr(users, "name_of", lambda _: "test-user")

    model_attempts: list[str] = []

    def replies() -> Iterator[AIMessage]:
        valid = json.dumps(_draft_payload(title=answer_marker))
        responses = ("invalid JSON", valid) if retry else (valid,)
        for content in responses:
            model_attempts.append("tera-model")
            yield AIMessage(
                content=content,
                response_metadata={"model_name": "tera-model"},
                usage_metadata={"input_tokens": 11, "output_tokens": 7, "total_tokens": 18},
            )

    monkeypatch.setattr(llm, "get_llm", lambda *args: GenericFakeChatModel(messages=replies()))
    public_key = f"test-{uuid4().hex}"
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", public_key)
    checked: list[TraceScope] = []
    current = SourceRef(
        source_namespace="synthetic-source", source_id="S01", revision="r2", location="전체"
    )

    def approve(scope: TraceScope) -> tuple[TransmissionCheck, ...]:
        checked.append(scope)
        return (
            TransmissionCheck(
                source=current,
                purpose="LANGFUSE",
                service="langfuse",
                project="synthetic-trace",
                checked_at=datetime.now(UTC).isoformat(),
                allowed_fields=(
                    "step",
                    "model",
                    "tokens",
                    "duration",
                    "error_type",
                    "tier",
                    "environment",
                ),
                sharing_ok=trace_allowed,
                fields_ok=True,
                redaction_ok=True,
            ),
        )

    graph_server.graph_app_from_env(
        trace_approval=TraceApproval(
            project="synthetic-trace",
            base_url=RECEIVER,
            public_key=public_key,
            approved_environments=frozenset({"pilot"}),
            check=approve,
        )
    )
    (server_config,) = wired
    graph = server_config.build(InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "synthetic-run"}}
    state = _state("synthetic-run", source_ref="synthetic-source/S01@r2")
    graph.update_state(config, {**state, "intake": "NEW"}, as_node="A01")
    if retry:
        with pytest.raises(RetryableError):
            graph.invoke(None, config, interrupt_after=["P01"])
    result = graph.invoke(None, config, interrupt_after=["P01"])
    assert result["draft_ref"]
    attempts = 2 if retry else 1
    assert model_attempts == ["tera-model"] * attempts

    for manager in list(LangfuseResourceManager._instances.values()):
        manager.flush()
    expected_scope = TraceScope(step="refine-til", sources=(current,))
    assert checked
    assert all(scope == expected_scope for scope in checked)
    spans = [
        span
        for body in trace_receiver
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans
        for scope_spans in resource.scope_spans
        for span in scope_spans.spans
    ]
    if not trace_allowed:
        assert spans == []
        return
    assert len(spans) == attempts
    assert len({span.span_id for span in spans}) == attempts
    for span in spans:
        assert span.name == "refine-til"
        attributes = {attribute.key: attribute.value.string_value for attribute in span.attributes}
        assert attributes["langfuse.observation.type"] == "generation"
        assert attributes["langfuse.observation.model.name"] == "tera-model"
        assert json.loads(attributes["langfuse.observation.usage_details"])["total"] == 18
    sent = b"".join(trace_receiver)
    for marker in (original_marker, answer_marker, "synthetic-source", "synthetic-run"):
        assert marker.encode() not in sent

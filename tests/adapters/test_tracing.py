"""AI 호출 기록. 내 컴퓨터의 가짜 서버가 OpenAI와 Langfuse를 대신한다."""

import gzip
import json
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Thread
from typing import Any, TypedDict
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastmcp import Client, FastMCP
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langfuse import propagate_attributes
from langfuse._client.resource_manager import LangfuseResourceManager
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider

from adapters.llm import LangChainGenerator
from adapters.mcp_call import call, run
from adapters.tracing import TraceApproval, _RunIdGenerator
from common.exceptions import FatalError
from ports.llm import TextGenerator
from ports.tracing import TraceScope, generate_with_trace
from reelforge import graph_server
from reelforge.contracts.documents import SourceRef
from reelforge.contracts.preflight import TRACE_FIELDS, TransmissionCheck
from reelforge.til_pipeline import build_til_nodes_from_env
from reelforge.trace_run import TraceRunFileStore, trace_for_run

PROVIDER_MESSAGE = "provider-echoed-request-detail"
ANSWER = "가짜 답"
SETTINGS = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")
OTLP_HEADERS = ("OTEL_EXPORTER_OTLP_HEADERS", "OTEL_EXPORTER_OTLP_TRACES_HEADERS")


@dataclass
class Server:
    url: str = ""
    answer_status: int = 200
    spans: list[dict[str, str]] = field(default_factory=list)
    raw: list[bytes] = field(default_factory=list)
    ambient_headers: list[str] = field(default_factory=list)
    model_calls: int = 0
    trace_status: int = 200
    drop_trace_response: bool = False
    lost_trace_responses: int = 0
    received_span_ids: list[bytes] = field(default_factory=list)

    def received(self) -> list[dict[str, str]]:
        """쌓아 둔 기록을 마저 보낸 뒤 돌려준다."""
        for manager in list(LangfuseResourceManager._instances.values()):
            manager.flush()
        return self.spans


def _value(value: Any) -> str:
    return str(getattr(value, value.WhichOneof("value")))


@contextmanager
def _serve() -> Iterator[Server]:
    state = Server()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            if self.path.endswith("/chat/completions"):
                state.model_calls += 1
                self._answer_model()
                return
            if ambient := self.headers.get("x-ambient-key"):
                state.ambient_headers.append(ambient)
            state.raw.append(body)
            request = ExportTraceServiceRequest.FromString(body)
            for resource in request.resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        attributes = {a.key: _value(a.value) for a in span.attributes}
                        state.spans.append({"name": span.name, **attributes})
                        state.received_span_ids.append(span.span_id)
            if state.drop_trace_response:
                state.drop_trace_response = False
                state.lost_trace_responses += 1
                self.close_connection = True
                return
            self._send(state.trace_status, b"", "application/x-protobuf")

        def _answer_model(self) -> None:
            if state.answer_status != 200:
                error = {"error": {"message": PROVIDER_MESSAGE, "type": "invalid_request_error"}}
                self._send(state.answer_status, json.dumps(error).encode(), "application/json")
                return
            answer = {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "created": 0,
                "model": "fake-luna-2026-12-01",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": ANSWER},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "total_tokens": 18,
                    "prompt_tokens_details": {"cached_tokens": 4},
                    "completion_tokens_details": {"reasoning_tokens": 2},
                },
            }
            self._send(200, json.dumps(answer).encode(), "application/json")

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=http.serve_forever, args=(0.01,), daemon=True).start()
    state.url = f"http://127.0.0.1:{http.server_address[1]}"
    try:
        yield state
    finally:
        http.shutdown()
        http.server_close()


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    with _serve() as state:
        monkeypatch.setenv("LLM_PROVIDER", "openai")
        monkeypatch.setenv("LLM_API_KEY", "fake-value-1234")
        monkeypatch.setenv("LLM_MODEL_LUNA", "fake-luna")
        monkeypatch.setenv("OPENAI_BASE_URL", f"{state.url}/v1")
        yield state
        LangfuseResourceManager.reset()


@pytest.fixture
def langfuse(server: Server, monkeypatch: pytest.MonkeyPatch) -> Server:
    # SDK는 public key마다 클라이언트를 하나만 만들어, 테스트마다 다른 값을 쓴다
    for name in (
        *OTLP_HEADERS,
        "LANGFUSE_TRACING_ENVIRONMENT",
        "LANGFUSE_SAMPLE_RATE",
        "OTEL_TRACES_SAMPLER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    # 배포 환경에서 가져온 값에 따라 정상 수신 시험의 결과가 바뀌지 않게 한다.
    monkeypatch.setenv("LANGFUSE_RELEASE", "a" * 40)
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "fake-secret-value")
    monkeypatch.setenv("LANGFUSE_BASE_URL", server.url)
    return server


def _sent(server: Server) -> str:
    """받은 내용 전체. 한글이 \\u로 바뀌어 있어도 찾을 수 있게 풀어 붙인다."""
    raw = b"".join(server.raw).decode("utf-8", "ignore")
    values = [value for span in server.received() for value in span.values()]
    return raw + "".join(v.encode().decode("unicode_escape", "ignore") for v in values)


@pytest.mark.parametrize(
    "mode",
    [
        "allowed",
        "startup",
        "startup-denied",
        "revoked",
        "off",
        "receiver-error",
        "no-policy",
        "wrong-source",
        "wrong-receiver",
        "unexpected-release",
        "response-lost",
        "scoped-new-step",
        "revoked-after-model",
        "stale-at-export",
        "revoked-on-retry",
        "unverified-at-export",
        "mixed-after-model",
        "ambient-auth",
    ],
)
def test_server_policy_reaches_the_model_and_fake_receiver(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    """실제 환경 조립으로 만든 모델에 B가 넘길 호출 범위를 적용한다."""
    from adapters.tracing import TraceApproval

    for name in (*graph_server.SETTINGS, *graph_server.ACCESS):
        monkeypatch.setenv(name, f"fake-{name.lower()}")
    for index, name in enumerate(n for n in graph_server.SETTINGS if n.startswith("TTS_VOICE_")):
        monkeypatch.setenv(name, f"V{index:019d}")
    monkeypatch.setenv("APPROVED_DESTINATIONS", "openai/ai-project,elevenlabs/voice-project")
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_PROJECT_ID", "ai-project")
    monkeypatch.setenv("TTS_WORKSPACE", "voice-project")
    monkeypatch.setenv("APP_ENV", "PILOT")
    monkeypatch.setenv("REELFORGE_DATA_DIR", str(tmp_path))
    monkeypatch.delenv(graph_server.PROMPT_LABEL, raising=False)
    monkeypatch.delenv(graph_server.CLEANUP_ENABLED, raising=False)
    monkeypatch.setattr("adapters.llm.OPENAI_URL", f"{langfuse.url}/v1")
    if mode == "off":
        monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "false")
    if mode == "receiver-error":
        langfuse.trace_status = 400
    if mode == "unexpected-release":
        monkeypatch.setenv("LANGFUSE_RELEASE", "private-release-marker")
    if mode in ("response-lost", "revoked-on-retry"):
        langfuse.drop_trace_response = True
    if mode == "mixed-after-model":
        monkeypatch.setenv("LANGFUSE_FLUSH_INTERVAL", "60")
    if mode == "ambient-auth":
        monkeypatch.setattr("requests.sessions.get_netrc_auth", lambda _: ("fake-other-key", "x"))

    checked: list[TraceScope] = []
    checked_at: list[str] = []
    models: list[TextGenerator] = []
    source = SourceRef(
        source_namespace="private-namespace",
        source_id="S01",
        revision="private-revision",
        location="전체" if mode.startswith("startup") else "private-location",
    )

    def take_model(**kwargs: Any) -> Any:
        til = build_til_nodes_from_env(**kwargs)
        models.append(til.refine.model.llm)
        return til

    monkeypatch.setattr(graph_server, "build_til_nodes_from_env", take_model)
    monkeypatch.setattr(graph_server, "create_graph_app", lambda _: FastAPI())

    def approve(scope: TraceScope) -> tuple[TransmissionCheck, ...]:
        checked.append(scope)
        checked_at.append(datetime.now(UTC).isoformat())
        sharing_ok = (
            mode != "revoked"
            and not (mode == "revoked-after-model" and langfuse.model_calls)
            and not (mode == "revoked-on-retry" and langfuse.lost_trace_responses)
            and not (
                mode == "mixed-after-model" and langfuse.model_calls and scope.step == "refine-til"
            )
        )
        return (
            TransmissionCheck(
                source=source.model_copy(update={"revision": "older"})
                if mode == "wrong-source"
                else (source if scope.sources else None),
                target_id=scope.target_id,
                version=scope.version,
                purpose="LANGFUSE",
                service="langfuse",
                project="trace-project",
                checked_at=checked_at[0] if mode == "stale-at-export" else checked_at[-1],
                allowed_fields=tuple(sorted(TRACE_FIELDS)),
                sharing_ok=sharing_ok,
                fields_ok=None if mode == "unverified-at-export" and langfuse.model_calls else True,
                redaction_ok=True,
            ),
        )

    policy = TraceApproval(
        project="trace-project",
        base_url="http://127.0.0.1:1" if mode == "wrong-receiver" else langfuse.url,
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"],
        approved_environments=frozenset({"pilot"}),
        check=approve,
    )
    if mode.startswith("startup"):
        from adapters import trace_policy
        from reelforge import server

        monkeypatch.setenv("REELFORGE_GRAPH_ENABLED", "true")

        path = tmp_path / "authority.toml"
        fields = json.dumps(sorted(TRACE_FIELDS))
        path.write_text(
            f"""
project = "trace-project"
base_url = "{langfuse.url}"
public_key = "{policy.public_key}"
environment = "pilot"
expires_at = 2099-01-01T00:00:00Z
[[grants]]
step = "refine-til"
fields = {fields}
[[grants.sources]]
source_namespace = "private-namespace"
source_id = "S01"
revision = "private-revision"
location = "전체"
""",
            encoding="utf-8",
        )
        monkeypatch.setenv("LANGFUSE_TRACE_POLICY", str(path))
        monkeypatch.setattr(
            trace_policy, "_source_ok", lambda ref: mode == "startup" and ref == source
        )
        server._app_to_run()
    else:
        graph_server.graph_app_from_env(trace_approval=None if mode == "no-policy" else policy)
    [model] = models
    scope = (
        TraceScope(step="evaluate-til", target_id="TIL-PRIVATE-001", version=2)
        if mode == "scoped-new-step"
        else TraceScope(step="refine-til", sources=(source,))
    )

    class Watcher(BaseCallbackHandler):
        calls = 0

        def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            self.calls += 1

    def write(state: _State) -> _State:
        return {"answer": generate_with_trace(model, "private-prompt-marker", scope)}

    graph = StateGraph(_State)
    graph.add_node("write", write)
    graph.add_edge(START, "write")
    watcher = Watcher()
    app = graph.compile()
    with propagate_attributes(user_id="private-parent-marker"):
        assert app.invoke({"answer": ""}, {"callbacks": [watcher]})["answer"] == ANSWER
        if mode == "mixed-after-model":
            scope = TraceScope(step="evaluate-til", target_id="TIL-PRIVATE-001", version=2)
            assert app.invoke({"answer": ""}, {"callbacks": [watcher]})["answer"] == ANSWER
    assert langfuse.model_calls == (2 if mode == "mixed-after-model" else 1)
    assert watcher.calls == langfuse.model_calls
    spans = langfuse.received()
    if mode == "mixed-after-model":
        assert [item.step for item in checked].count("refine-til") == 2
        assert checked.count(scope) == 2
    else:
        assert all(item == scope for item in checked)
    if mode in ("off", "no-policy", "wrong-receiver"):
        assert not checked
    elif mode in ("revoked", "wrong-source", "unexpected-release", "ambient-auth"):
        assert len(checked) == 1
    elif mode in (
        "allowed",
        "scoped-new-step",
        "revoked-after-model",
        "stale-at-export",
        "unverified-at-export",
    ):
        assert len(checked) == 2
    elif mode == "revoked-on-retry":
        assert len(checked) >= 3
    if mode in ("startup", "allowed", "receiver-error", "scoped-new-step", "mixed-after-model"):
        [span] = spans
        assert span["name"] == scope.step
        assert span["langfuse.observation.type"] == "generation"
        assert span["langfuse.environment"] == "pilot"
        sent = _sent(langfuse)
        assert all(
            marker not in sent
            for marker in (
                "private-prompt-marker",
                "private-parent-marker",
                "private-revision",
                "TIL-PRIVATE-001",
            )
        )
    elif mode == "response-lost":
        assert langfuse.lost_trace_responses == 1
        assert len(spans) >= 1
        assert len(set(langfuse.received_span_ids)) == 1
        assert len(checked) == 1 + len(spans)
        assert all(span["name"] == "refine-til" for span in spans)
        print(f"Loopback trace receipts: {len(spans)}; model calls: {langfuse.model_calls}")
    elif mode == "revoked-on-retry":
        assert langfuse.lost_trace_responses == 1
        assert len(spans) == 1
    else:
        assert spans == []


def _link_policy(server: Server, check_link: Callable[[TraceScope], bool] | None) -> TraceApproval:
    def check(scope: TraceScope) -> tuple[TransmissionCheck, ...]:
        return (
            TransmissionCheck(
                target_id=scope.target_id,
                version=scope.version,
                purpose="LANGFUSE",
                service="langfuse",
                project="trace-project",
                checked_at=datetime.now(UTC).isoformat(),
                allowed_fields=tuple(sorted(TRACE_FIELDS)),
                sharing_ok=True,
                fields_ok=True,
                redaction_ok=True,
            ),
        )

    return TraceApproval(
        project="trace-project",
        base_url=server.url,
        public_key=os.environ["LANGFUSE_PUBLIC_KEY"],
        approved_environments=frozenset(),
        check=check,
        check_link=check_link,
    )


def _wire_ids(server: Server) -> list[tuple[bytes, bytes]]:
    server.received()
    result = []
    for body in server.raw:
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                for span in scope.spans:
                    assert not span.parent_span_id
                    assert "langfuse.internal.as_root" not in {item.key for item in span.attributes}
                    result.append((span.trace_id, span.span_id))
    return result


@pytest.mark.parametrize(
    ("mode", "checks", "exported"),
    [
        ("allowed", [0, 1], True),
        ("no-opt-in", [], False),
        ("denied", [0], False),
        ("withdrawn", [0, 1], False),
        ("invalid-id", [], False),
        ("wrong-receiver", [], False),
        ("off", [], False),
    ],
)
def test_link_requires_fresh_target_and_receiver_opt_in(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, mode: str, checks: list[int], exported: bool
) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    if mode == "off":
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.5")
        monkeypatch.setenv("OTEL_TRACES_SAMPLER", "always_off")
    external = UUID(int=0) if mode == "invalid-id" else uuid4()
    scope = TraceScope(
        step="generate-storyboard",
        target_id="private-target",
        version=1,
        external_trace_id=external,
    )
    phases: list[int] = []

    def check_link(current: TraceScope) -> bool:
        assert current == scope
        phases.append(langfuse.model_calls)
        return mode != "denied" and not (mode == "withdrawn" and langfuse.model_calls)

    policy = _link_policy(langfuse, None if mode == "no-opt-in" else check_link)
    if mode == "wrong-receiver":
        policy = replace(policy, base_url="http://127.0.0.1:1")
    generator = LangChainGenerator(trace_approval=policy)
    assert generator.generate_traced("private-prompt", scope) == ANSWER
    traces = _wire_ids(langfuse)
    assert [trace_id for trace_id, _ in traces] == ([external.bytes] if exported else [])
    assert phases == checks
    assert langfuse.model_calls == 1
    assert "private-target" not in _sent(langfuse)
    assert "private-prompt" not in _sent(langfuse)


@pytest.mark.parametrize("linked", [False, True])
def test_changed_receiver_during_send_approval_drops_observation(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, linked: bool
) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    original = _link_policy(langfuse, lambda _: True)

    def check(scope: TraceScope) -> tuple[TransmissionCheck, ...]:
        if langfuse.model_calls:
            monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:1")
        return original.check(scope)

    scope = TraceScope(
        step="generate-storyboard",
        target_id="board",
        version=1,
        external_trace_id=uuid4() if linked else None,
    )
    model = LangChainGenerator(trace_approval=replace(original, check=check))
    assert model.generate_traced("synthetic", scope) == ANSWER
    assert _wire_ids(langfuse) == []
    assert langfuse.model_calls == 1


@pytest.mark.parametrize("otel_sampler", [None, "traceidratio", "parentbased_traceidratio"])
def test_linked_sampling_at_half_rate_uses_random_uuid_bits(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, otel_sampler: str | None
) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    if otel_sampler is None:
        monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.5")
    else:
        monkeypatch.setenv("OTEL_TRACES_SAMPLER", otel_sampler)
        monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.5")
    kept = UUID(int=uuid4().int & ~(3 << 64))
    dropped = UUID(int=uuid4().int | (3 << 64))
    scope = TraceScope(step="generate-storyboard", target_id="board", version=1)
    generator = LangChainGenerator(trace_approval=_link_policy(langfuse, lambda _: True))
    for trace_id in (kept, dropped, kept):
        assert generator.generate_traced("", replace(scope, external_trace_id=trace_id)) == ANSWER
    traces = _wire_ids(langfuse)
    assert [trace_id for trace_id, _ in traces] == [kept.bytes, kept.bytes]
    assert len({span_id for _, span_id in traces}) == 2
    assert langfuse.model_calls == 3


def test_concurrent_linked_calls_keep_their_id_on_a_shared_model(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    generator = LangChainGenerator(trace_approval=_link_policy(langfuse, lambda _: True))
    barrier = Barrier(2)
    generate_id = _RunIdGenerator.generate_trace_id

    def overlap(self: _RunIdGenerator) -> int:
        barrier.wait(timeout=5)
        return generate_id(self)

    monkeypatch.setattr(_RunIdGenerator, "generate_trace_id", overlap)
    scope = TraceScope(step="generate-storyboard", target_id="board", version=1)
    ids = (uuid4(), uuid4())
    with ThreadPoolExecutor(max_workers=2) as workers:
        answers = tuple(
            workers.map(
                lambda trace_id: generator.generate_traced(
                    "prompt", replace(scope, external_trace_id=trace_id)
                ),
                ids,
            )
        )
    monkeypatch.setattr(_RunIdGenerator, "generate_trace_id", generate_id)
    assert generator.generate_traced("ordinary", scope) == ANSWER

    assert answers == (ANSWER, ANSWER)
    assert langfuse.model_calls == 3
    traces = _wire_ids(langfuse)
    assert len(traces) == len({trace_id for trace_id, _ in traces}) == 3
    assert {trace_id.bytes for trace_id in ids} <= {trace_id for trace_id, _ in traces}
    assert len({span_id for _, span_id in traces}) == 3


def _linked_checkpoint_process(run_id: str, resume: str, store_path: str) -> None:
    external = trace_for_run(
        run_id, store=TraceRunFileStore(Path(store_path)), resume=resume == "resume"
    )
    assert external is not None
    server = Server(url=os.environ["LANGFUSE_BASE_URL"])
    generator = LangChainGenerator(trace_approval=_link_policy(server, lambda _: True))
    scope = TraceScope(
        step="generate-storyboard", target_id="private-board", version=1, external_trace_id=external
    )

    def before(state: _State) -> _State:
        return {"answer": generator.generate_traced("private-before", scope)}

    def pause(state: _State) -> _State:
        return {"answer": interrupt("synthetic checkpoint")}

    def after(state: _State) -> _State:
        updated = replace(scope, step="evaluate-storyboard")
        return {"answer": generator.generate_traced("private-after", updated)}

    graph = StateGraph(_State)
    graph.add_node("before", before)
    graph.add_node("pause", pause)
    graph.add_node("after", after)
    graph.add_edge(START, "before")
    graph.add_edge("before", "pause")
    graph.add_edge("pause", "after")
    graph.add_edge("after", END)
    with PostgresSaver.from_conn_string(os.environ["DATABASE_URL"]) as saver:
        app = graph.compile(checkpointer=saver)
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        if resume == "resume":
            assert app.get_state(config).next == ("pause",)
            assert app.invoke(Command(resume="go"), config)["answer"] == ANSWER
            assert not app.get_state(config).next
        else:
            app.invoke({"answer": ""}, config)
            assert app.get_state(config).next == ("pause",)
    server.received()  # Flush the real SDK in this worker before exiting.
    print(external.hex)


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_linked_checkpoint_resume_in_new_process_keeps_trace_without_repeating_model_work(
    langfuse: Server, tmp_path: Path
) -> None:
    with PostgresSaver.from_conn_string(os.environ["DATABASE_URL"]) as saver:
        saver.setup()
    worker_env = {
        key: os.environ[key]
        for key in (
            "DATABASE_URL",
            "LLM_PROVIDER",
            "LLM_API_KEY",
            "LLM_MODEL_LUNA",
            "OPENAI_BASE_URL",
            "LANGFUSE_BASE_URL",
            "LANGFUSE_PUBLIC_KEY",
            "LANGFUSE_SECRET_KEY",
            "LANGFUSE_TRACING_ENABLED",
        )
    }
    worker_env["NETRC"] = os.devnull
    worker_env["PYTHON_DOTENV_DISABLED"] = "1"
    first_run = f"private-run-{uuid4().hex}"
    second_run = f"private-run-{uuid4().hex}"

    def invoke(run_id: str, action: str) -> bytes:
        output = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import runpy, sys; ns = runpy.run_path(sys.argv[1]); "
                "ns['_linked_checkpoint_process'](*sys.argv[2:])",
                __file__,
                run_id,
                action,
                str(tmp_path / "trace-runs"),
            ],
            timeout=20,
            env=worker_env,
            text=True,
            encoding="utf-8",
        )
        return bytes.fromhex(output.strip())

    first = invoke(first_run, "start")
    assert langfuse.model_calls == 1
    resumed = invoke(first_run, "resume")
    assert langfuse.model_calls == 2
    separate = invoke(second_run, "start")
    assert langfuse.model_calls == 3

    assert first == resumed != separate
    spans = _wire_ids(langfuse)
    assert [span["name"] for span in langfuse.spans] == [
        "generate-storyboard",
        "evaluate-storyboard",
        "generate-storyboard",
    ]
    assert [trace_id for trace_id, _ in spans] == [first, first, separate]
    assert len({span_id for _, span_id in spans}) == 3
    assert all(
        marker not in _sent(langfuse)
        for marker in (first_run, second_run, "private-board", "private-before", "private-after")
    )


def test_records_model_tokens_and_tier(langfuse: Server) -> None:
    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    [span] = langfuse.received()
    assert span["name"] == "generate-storyboard"
    assert span["langfuse.observation.type"] == "generation"
    assert span["langfuse.observation.model.name"] == "fake-luna-2026-12-01"
    assert span["langfuse.observation.metadata.tier"].strip('"') == "LUNA"
    [body] = langfuse.raw
    [resource] = ExportTraceServiceRequest.FromString(body).resource_spans
    [scope] = resource.scope_spans
    [observation] = scope.spans
    assert 0 < observation.start_time_unix_nano < observation.end_time_unix_nano
    # 할인되는 토큰을 두 번 세면 비용이 틀린다
    assert json.loads(span["langfuse.observation.usage_details"]) == {
        "input": 7,
        "input_cache_read": 4,
        "output": 5,
        "output_reasoning": 2,
        "total": 18,
    }


def test_sends_only_the_listed_fields(langfuse: Server) -> None:
    prompt = "비공개질문 hong@example.com (02) 123-4567 070-1234-5678 sk-abcdefgh12345678"

    LangChainGenerator(trace="generate-storyboard").generate(prompt)

    [span] = langfuse.received()
    assert {key for key in span if key.startswith("langfuse.observation.")} == {
        "langfuse.observation.type",
        "langfuse.observation.model.name",
        "langfuse.observation.metadata.tier",
        "langfuse.observation.usage_details",
    }
    sent = _sent(langfuse)
    assert [word for word in (*prompt.split(), ANSWER) if word in sent] == []


def test_does_not_export_process_resource_attributes(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OTEL_RESOURCE_ATTRIBUTES", "user.email=fake-user@example.invalid")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "private-service-marker")
    monkeypatch.setenv("APP_ENV", "PILOT")
    ambient = TracerProvider(resource=Resource.create(), shutdown_on_exit=False)
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: ambient)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    [span] = langfuse.received()
    assert span["name"] == "generate-storyboard"
    assert span["langfuse.environment"] == "pilot"
    sent = _sent(langfuse)
    assert "fake-user@example.invalid" not in sent
    assert "private-service-marker" not in sent


def test_does_not_export_inherited_trace_attributes(langfuse: Server) -> None:
    generator = LangChainGenerator(trace="generate-storyboard")
    with propagate_attributes(
        user_id="ambient-user-marker", metadata={"state": "ambient-state-marker"}
    ):
        assert generator.generate("질문") == ANSWER

    assert [span["name"] for span in langfuse.received()] == ["generate-storyboard"]
    sent = _sent(langfuse)
    assert "ambient-user-marker" not in sent
    assert "ambient-state-marker" not in sent


@pytest.mark.parametrize("setting", OTLP_HEADERS)
def test_does_not_forward_ambient_export_headers(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setenv(setting, "x-ambient-key=fake-collector-credential")

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    received = langfuse.received()
    assert langfuse.ambient_headers == []
    assert received == []


@pytest.mark.parametrize(
    "sdk_environment",
    [None, "", "unapproved-environment-marker"],
    ids=["unset", "empty", "nonempty"],
)
def test_sdk_environment_cannot_replace_app_env(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, sdk_environment: str | None
) -> None:
    monkeypatch.delenv("APP_ENV", raising=False)
    if sdk_environment is not None:
        monkeypatch.setenv("LANGFUSE_TRACING_ENVIRONMENT", sdk_environment)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    spans = langfuse.received()
    assert all("langfuse.environment" not in span for span in spans)
    assert len(spans) == (1 if sdk_environment is None else 0)


@pytest.mark.parametrize(
    ("setting", "value"),
    [("LANGFUSE_SAMPLE_RATE", ""), ("OTEL_TRACES_SAMPLER", "always_off")],
)
def test_recording_respects_blank_sample_rate_and_otel_off_switch(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, setting: str, value: str
) -> None:
    monkeypatch.setenv(setting, value)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert langfuse.received() == []


@pytest.mark.parametrize("otel_sampler", [None, "always_off"], ids=["enabled", "disabled"])
def test_otel_off_switch_takes_priority_over_fractional_sampling(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, otel_sampler: str | None
) -> None:
    monkeypatch.setenv("LANGFUSE_SAMPLE_RATE", "0.5")
    # 이 번호는 비율 0.5의 표본에 항상 포함된다.
    monkeypatch.setattr(
        "opentelemetry.sdk.trace.id_generator.RandomIdGenerator.generate_trace_id", lambda _: 1
    )
    if otel_sampler is not None:
        monkeypatch.setenv("OTEL_TRACES_SAMPLER", otel_sampler)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert len(langfuse.received()) == (1 if otel_sampler is None else 0)


def test_failed_client_initialization_releases_each_provider(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: set[TracerProvider] = set()
    stopped: set[TracerProvider] = set()

    class Provider(TracerProvider):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            created.add(self)

        def shutdown(self) -> None:
            super().shutdown()
            stopped.add(self)

    monkeypatch.setattr("adapters.tracing.TracerProvider", Provider)
    monkeypatch.setenv("LANGFUSE_TIMEOUT", "5s")

    for _ in range(2):
        assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert stopped == created
    assert langfuse.received() == []


def test_only_runs_allowed_by_the_caller_are_recorded(langfuse: Server) -> None:
    """AI에 보내도 되는 실행이라고 해서 Langfuse 기록까지 허용된 것은 아니다."""
    assert LangChainGenerator().generate("질문") == ANSWER
    assert langfuse.received() == []

    LangChainGenerator(trace="refine-til").generate("질문")
    assert [span["name"] for span in langfuse.received()] == ["refine-til"]


@pytest.mark.parametrize(
    "step", ["비공개문구", "evaluate-til", "compare-original", "revise-storyboard"]
)
def test_unlisted_step_is_not_recorded(
    langfuse: Server, caplog: pytest.LogCaptureFixture, step: Any
) -> None:
    assert LangChainGenerator(trace=step).generate("질문") == ANSWER

    assert langfuse.received() == []
    assert "단계" in caplog.text
    assert step not in caplog.text


@pytest.mark.parametrize(
    ("returned", "recorded"),
    [
        ("fake-luna", "fake-luna"),
        ("fake-luna-20261201", "fake-luna-20261201"),
        ("fake-luna-비공개문구", "fake-luna"),
        ("비공개문구", "fake-luna"),
        (None, "fake-luna"),
    ],
)
def test_values_returned_by_the_provider_are_limited(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, returned: str | None, recorded: str
) -> None:
    usage: Any = {
        "input_tokens": 10,
        "output_tokens": 5,
        "total_tokens": 15,
        "input_token_details": {"cache_read": 4, "비공개문구": 3},
        "output_token_details": {"reasoning": 2, "secret_detail": 1},
    }
    answer = AIMessage(ANSWER, usage_metadata=usage, response_metadata={"model_name": returned})
    model = GenericFakeChatModel(messages=iter([answer]))
    monkeypatch.setattr("adapters.llm.get_llm", lambda tier, project: model)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    [span] = langfuse.received()
    assert span["langfuse.observation.model.name"] == recorded
    # 모르는 항목은 이름만 빼고 개수는 전체에 남긴다
    assert json.loads(span["langfuse.observation.usage_details"]) == {
        "input": 6,
        "input_cache_read": 4,
        "output": 3,
        "output_reasoning": 2,
        "total": 15,
    }
    assert [word for word in ("비공개문구", "secret_detail") if word in _sent(langfuse)] == []


@pytest.mark.parametrize("name", ["LANGFUSE_BASE_URL", "LANGFUSE_SECRET_KEY", "APP_ENV"])
def test_changed_destination_is_refused(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    """SDK는 같은 공개키로 만든 첫 연결을 계속 써서, 바꾼 설정 대신 예전 서버로 보낸다."""
    monkeypatch.setenv("APP_ENV", "dev")

    def generate() -> None:
        assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    with _serve() as other:
        generate()
        with monkeypatch.context() as patch:
            changed = other.url if name == "LANGFUSE_BASE_URL" else "changed-value"
            patch.setenv(name, changed)
            generate()
        assert len(langfuse.received()) == 1
        assert other.received() == []
        assert "다시 시작" in caplog.text
        assert changed not in caplog.text

        generate()  # 처음 설정으로 돌아오면 다시 기록한다
        assert len(langfuse.received()) == 2


def test_failure_records_only_the_error_type(langfuse: Server) -> None:
    langfuse.answer_status = 400

    with pytest.raises(FatalError) as error:
        LangChainGenerator(trace="generate-storyboard").generate("비공개질문")

    [span] = langfuse.received()
    assert span["langfuse.observation.level"] == "ERROR"
    assert span["langfuse.observation.model.name"] == "fake-luna"
    assert str(error.value) == f"AI 호출 실패: {span['langfuse.observation.status_message']}"
    assert PROVIDER_MESSAGE not in _sent(langfuse)
    assert "비공개질문" not in _sent(langfuse)


@pytest.mark.parametrize("value", ["", "false", "0", "yes"])
def test_keys_alone_send_nothing(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """프롬프트를 읽으려고 같은 키를 넣은 사람의 기록이 저절로 켜지면 안 된다."""
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", value)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert langfuse.received() == []


@pytest.mark.parametrize("missing", SETTINGS)
def test_incomplete_settings_send_nothing(
    langfuse: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    monkeypatch.delenv(missing)

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert langfuse.received() == []
    assert missing in caplog.text


def test_unencrypted_address_is_never_used(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("연결을 만들면 안 된다")

    monkeypatch.setattr("adapters.tracing.Langfuse", fail)
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://langfuse.example.com:3000")

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert "https" in caplog.text
    assert "langfuse.example.com" not in caplog.text


@pytest.mark.parametrize("name", ["LANGFUSE_SAMPLE_RATE", "LANGFUSE_TIMEOUT"])
def test_bad_tracing_setting_does_not_stop_the_model_call(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "5s")

    assert LangChainGenerator(trace="generate-storyboard").generate("질문") == ANSWER

    assert langfuse.received() == []


@pytest.mark.parametrize("status", [200, 400])
@pytest.mark.parametrize("broken", ["start", "update", "end"])
def test_broken_recording_does_not_change_the_result(
    langfuse: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    broken: str,
) -> None:
    calls = []

    class Observation:
        def update(self, **kwargs: Any) -> None:
            self._call("update")

        def end(self) -> None:
            self._call("end")

        def _call(self, name: str) -> None:
            calls.append(name)
            if name == broken:
                raise RuntimeError("비공개문구")

    def start(*args: Any, **kwargs: Any) -> Observation:
        if broken == "start":
            raise RuntimeError("비공개문구")
        return Observation()

    monkeypatch.setattr("adapters.tracing.Langfuse.start_observation", start)
    langfuse.answer_status = status

    generator = LangChainGenerator(trace="generate-storyboard")
    if status == 200:
        assert generator.generate("질문") == ANSWER
    else:
        with pytest.raises(FatalError, match="AI 호출 실패"):
            generator.generate("질문")

    assert calls == ([] if broken == "start" else ["update", "end"])
    assert "RuntimeError" in caplog.text
    assert "비공개문구" not in caplog.text


def test_other_libraries_spans_are_not_sent(langfuse: Server) -> None:
    """MCP 도구 호출 span에는 서버의 오류 문구가 가려지지 않은 채 담긴다."""
    mcp = FastMCP("fake")

    @mcp.tool
    def post() -> None:
        raise ValueError(PROVIDER_MESSAGE)

    generator = LangChainGenerator(trace="generate-storyboard")
    generator.generate("질문")  # 기록을 켠 뒤에 MCP를 부른다
    with pytest.raises(FatalError):
        run(lambda: Client(mcp), lambda client: call(client, "post", {}))

    assert [span["name"] for span in langfuse.received()] == ["generate-storyboard"]
    assert PROVIDER_MESSAGE not in _sent(langfuse)


class _State(TypedDict):
    answer: str


def _recorders(generator: LangChainGenerator | None = None) -> Any:
    """모델에 붙은 기록기를 꺼낸다. 그래프에 잘못 붙이는 상황을 만들 때 쓴다."""
    generator = generator or LangChainGenerator(trace="refine-til")
    assert generator._llm.callbacks
    return generator._llm.callbacks


@pytest.mark.parametrize("trace", ["generate-storyboard", None])
@pytest.mark.parametrize("same", [True, False])
def test_recorder_on_a_graph_does_not_add_records(langfuse: Server, trace: Any, same: bool) -> None:
    """한 호출을 두 번 세면 비용이 두 배로 보이고, 허용하지 않은 호출까지 기록된다."""
    generator = LangChainGenerator(trace=trace)
    recorders = _recorders(generator if same and trace else None)

    def write(state: _State) -> _State:
        return {"answer": generator.generate("질문")}

    graph = StateGraph(_State)
    graph.add_node("write", write)
    graph.add_edge(START, "write")

    result = graph.compile().invoke({"answer": ""}, {"callbacks": recorders})

    assert result == {"answer": ANSWER}
    assert [span["name"] for span in langfuse.received()] == ([trace] if trace else [])


def test_graph_state_errors_and_interrupts_are_not_sent(langfuse: Server) -> None:
    def write(state: _State) -> _State:
        return {"answer": LangChainGenerator(trace="generate-storyboard").generate("질문")}

    def ask(state: _State) -> _State:
        return {"answer": interrupt({"content": "비공개콘티"})}

    def broken(state: _State) -> _State:
        raise ValueError(PROVIDER_MESSAGE)

    for node in (ask, broken):
        graph = StateGraph(_State)
        graph.add_node("write", write)
        graph.add_node("next", node)
        graph.add_edge(START, "write")
        graph.add_edge("write", "next")
        graph.add_edge("next", END)
        app = graph.compile(checkpointer=InMemorySaver())
        with nullcontext() if node is ask else pytest.raises(ValueError):
            app.invoke(
                {"answer": ""},
                {
                    "configurable": {"thread_id": "t"},
                    "callbacks": _recorders(),
                },
            )

    assert [span["name"] for span in langfuse.received()] == ["generate-storyboard"] * 2
    assert [word for word in ("비공개콘티", PROVIDER_MESSAGE) if word in _sent(langfuse)] == []


def test_graph_callbacks_still_see_the_call(langfuse: Server) -> None:
    class Watcher(BaseCallbackHandler):
        calls = 0

        def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            self.calls += 1

    def write(state: _State) -> _State:
        return {"answer": LangChainGenerator(trace="generate-storyboard").generate("질문")}

    graph = StateGraph(_State)
    graph.add_node("write", write)
    graph.add_edge(START, "write")
    watcher = Watcher()

    graph.compile().invoke({"answer": ""}, {"callbacks": [watcher]})

    assert watcher.calls == 1
    assert len(langfuse.received()) == 1


def test_startup_policy_groups_model_voice_and_video_on_one_receiver(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from adapters import trace_policy
    from adapters.media_tracing import media_observer
    from ports.tracing import bind_run_trace, current_run_trace_id

    path = tmp_path / "approval.toml"
    monkeypatch.setenv("APP_ENV", "pilot")
    monkeypatch.setenv("LANGFUSE_TRACE_POLICY", str(path))
    monkeypatch.setattr(trace_policy, "_current", lambda *_: True)
    policy = f"""
project = "pilot"
base_url = "{langfuse.url}"
public_key = "{os.environ["LANGFUSE_PUBLIC_KEY"]}"
environment = "pilot"
expires_at = 2099-01-01T00:00:00Z
link_runs = true
"""
    for stage in ("evaluate-storyboard", "voice-tts-post", "remotion"):
        fields = (
            sorted(TRACE_FIELDS)
            if stage == "evaluate-storyboard"
            else ["step", "duration", "error_type"]
        )
        policy += f"""
[[grants]]
step = "{stage}"
target_id = "private-board"
version = 1
fields = {json.dumps(fields)}
sources = [{{source_namespace="upload", source_id="S01", revision="r1", location="전체"}}]
"""
    path.write_text(policy, encoding="utf-8")
    runtime = trace_policy.runtime_approval()
    assert runtime and runtime.link_runs
    model = LangChainGenerator(trace_approval=runtime.model)
    run_id = uuid4()
    with bind_run_trace(run_id, enabled=True):
        scope = TraceScope(step="evaluate-storyboard", target_id="private-board", version=1)
        assert generate_with_trace(model, "private-input", scope) == ANSWER
        record = media_observer(
            runtime.media, target_id="private-board", version=1, trace_id=current_run_trace_id
        )
        record("voice-tts-post", "ok", 8)
        record("remotion", "none", 25)
        record("compression", "none", 9)
    spans = _wire_ids(langfuse)
    assert langfuse.model_calls == 1
    assert sorted(row["name"] for row in langfuse.spans) == [
        "evaluate-storyboard",
        "remotion",
        "voice-tts-post",
    ]
    assert {trace_id for trace_id, _ in spans} == {run_id.bytes}
    assert len({span_id for _, span_id in spans}) == 3
    assert all(marker not in _sent(langfuse) for marker in ("private-board", "private-input"))

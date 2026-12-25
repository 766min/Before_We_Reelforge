"""AI 호출 기록. 내 컴퓨터의 가짜 서버가 OpenAI와 Langfuse를 대신한다."""

import gzip
import json
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any, TypedDict
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP
from langchain_core.callbacks import BaseCallbackHandler
from langfuse._client.resource_manager import LangfuseResourceManager
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from adapters.llm import LangChainGenerator
from adapters.mcp_call import call, run
from adapters.tracing import tracing_callbacks
from common.exceptions import FatalError

PROVIDER_MESSAGE = "provider-echoed-request-detail"
ANSWER = "가짜 답"
SETTINGS = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


@dataclass
class Server:
    url: str = ""
    answer_status: int = 200
    spans: list[dict[str, str]] = field(default_factory=list)
    raw: list[bytes] = field(default_factory=list)

    def received(self) -> list[dict[str, str]]:
        """쌓아 둔 기록을 마저 보낸 뒤 돌려준다."""
        for manager in list(LangfuseResourceManager._instances.values()):
            manager.flush()
        return self.spans


def _value(value: Any) -> str:
    return str(getattr(value, value.WhichOneof("value")))


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    state = Server()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.headers.get("Content-Encoding") == "gzip":
                body = gzip.decompress(body)
            if self.path.endswith("/chat/completions"):
                self._answer_model()
                return
            state.raw.append(body)
            request = ExportTraceServiceRequest.FromString(body)
            for resource in request.resource_spans:
                for scope in resource.scope_spans:
                    for span in scope.spans:
                        attributes = {a.key: _value(a.value) for a in span.attributes}
                        state.spans.append({"name": span.name, **attributes})
            self._send(200, b"", "application/x-protobuf")

        def _answer_model(self) -> None:
            if state.answer_status != 200:
                error = {"error": {"message": PROVIDER_MESSAGE, "type": "invalid_request_error"}}
                self._send(state.answer_status, json.dumps(error).encode(), "application/json")
                return
            answer = {
                "id": "chatcmpl-fake",
                "object": "chat.completion",
                "created": 0,
                "model": "fake-luna-2026",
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
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "fake-value-1234")
    monkeypatch.setenv("LLM_MODEL_LUNA", "fake-luna")
    monkeypatch.setenv("OPENAI_BASE_URL", f"{state.url}/v1")
    yield state
    LangfuseResourceManager.reset()
    http.shutdown()
    http.server_close()


@pytest.fixture
def langfuse(server: Server, monkeypatch: pytest.MonkeyPatch) -> Server:
    # SDK는 public key마다 클라이언트를 하나만 만들어, 테스트마다 다른 값을 쓴다
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "fake-secret-value")
    monkeypatch.setenv("LANGFUSE_BASE_URL", server.url)
    return server


def _sent(server: Server) -> str:
    """받은 내용 전체. 한글이 \\u로 바뀌어 있어도 찾을 수 있게 풀어 붙인다."""
    raw = b"".join(server.raw).decode("utf-8", "ignore")
    values = [value for span in server.received() for value in span.values()]
    return raw + "".join(v.encode().decode("unicode_escape", "ignore") for v in values)


def test_records_model_tokens_and_tier(langfuse: Server) -> None:
    assert LangChainGenerator().generate("질문") == ANSWER

    [span] = langfuse.received()
    assert span["name"] == "generate-text"
    assert span["langfuse.observation.type"] == "generation"
    assert span["langfuse.observation.model.name"] == "fake-luna-2026"
    assert span["langfuse.observation.metadata.tier"].strip('"') == "LUNA"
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

    LangChainGenerator().generate(prompt)

    [span] = langfuse.received()
    assert {key for key in span if key.startswith("langfuse.observation.")} == {
        "langfuse.observation.type",
        "langfuse.observation.model.name",
        "langfuse.observation.metadata.tier",
        "langfuse.observation.usage_details",
    }
    sent = _sent(langfuse)
    assert [word for word in (*prompt.split(), ANSWER) if word in sent] == []


def test_caller_can_name_the_step(langfuse: Server) -> None:
    LangChainGenerator(name="generate-storyboard").generate("질문")

    assert [span["name"] for span in langfuse.received()] == ["generate-storyboard"]


def test_failure_records_only_the_error_type(langfuse: Server) -> None:
    langfuse.answer_status = 400

    with pytest.raises(FatalError) as error:
        LangChainGenerator().generate("비공개질문")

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

    assert LangChainGenerator().generate("질문") == ANSWER

    assert langfuse.received() == []


@pytest.mark.parametrize("missing", SETTINGS)
def test_incomplete_settings_send_nothing(
    langfuse: Server,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    missing: str,
) -> None:
    monkeypatch.delenv(missing)

    assert LangChainGenerator().generate("질문") == ANSWER

    assert langfuse.received() == []
    assert missing in caplog.text


def test_unencrypted_address_is_never_used(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("연결을 만들면 안 된다")

    monkeypatch.setattr("adapters.tracing.Langfuse", fail)
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://langfuse.example.com:3000")

    assert LangChainGenerator().generate("질문") == ANSWER

    assert "https" in caplog.text
    assert "langfuse.example.com" not in caplog.text


@pytest.mark.parametrize("name", ["LANGFUSE_SAMPLE_RATE", "LANGFUSE_TIMEOUT"])
def test_bad_tracing_setting_does_not_stop_the_model_call(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "5s")

    assert LangChainGenerator().generate("질문") == ANSWER

    assert langfuse.received() == []


@pytest.mark.parametrize("status", [200, 400])
def test_broken_recording_does_not_change_the_result(
    langfuse: Server, monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    class Broken:
        def update(self, **kwargs: Any) -> None:
            raise RuntimeError("기록 실패")

    monkeypatch.setattr(
        "adapters.tracing.Langfuse.start_observation", lambda *args, **kwargs: Broken()
    )
    langfuse.answer_status = status

    if status == 200:
        assert LangChainGenerator().generate("질문") == ANSWER
    else:
        with pytest.raises(FatalError, match="AI 호출 실패"):
            LangChainGenerator().generate("질문")


def test_other_libraries_spans_are_not_sent(langfuse: Server) -> None:
    """MCP 도구 호출 span에는 서버의 오류 문구가 가려지지 않은 채 담긴다."""
    mcp = FastMCP("fake")

    @mcp.tool
    def post() -> None:
        raise ValueError(PROVIDER_MESSAGE)

    generator = LangChainGenerator()
    generator.generate("질문")  # 기록을 켠 뒤에 MCP를 부른다
    with pytest.raises(FatalError):
        run(lambda: Client(mcp), lambda client: call(client, "post", {}))

    assert [span["name"] for span in langfuse.received()] == ["generate-text"]
    assert PROVIDER_MESSAGE not in _sent(langfuse)


class _State(TypedDict):
    answer: str


def test_graph_state_errors_and_interrupts_are_not_sent(langfuse: Server) -> None:
    def write(state: _State) -> _State:
        return {"answer": LangChainGenerator().generate("질문")}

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
                {"configurable": {"thread_id": "t"}, "callbacks": tracing_callbacks()},
            )

    assert [span["name"] for span in langfuse.received()] == ["generate-text"] * 2
    assert [word for word in ("비공개콘티", PROVIDER_MESSAGE) if word in _sent(langfuse)] == []


def test_graph_callbacks_still_see_the_call(langfuse: Server) -> None:
    class Watcher(BaseCallbackHandler):
        calls = 0

        def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
            self.calls += 1

    def write(state: _State) -> _State:
        return {"answer": LangChainGenerator().generate("질문")}

    graph = StateGraph(_State)
    graph.add_node("write", write)
    graph.add_edge(START, "write")
    watcher = Watcher()

    graph.compile().invoke({"answer": ""}, {"callbacks": [watcher]})

    assert watcher.calls == 1
    assert len(langfuse.received()) == 1

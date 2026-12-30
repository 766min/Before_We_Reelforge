"""MCP 실패 진단. 가짜 MCP 서버만 쓰고 실제 서비스는 부르지 않는다."""

import json
import logging
from typing import Any, TypedDict

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from langgraph.graph import END, START, StateGraph

from adapters import buffer, mcp_call, slack
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.run_context import for_run

SECRET = "sk-canary-secret https://example.com/upload?token=abc 사용자본문"


def _records(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    """진단 줄만 읽는다. 어느 줄에도 canary가 없고 traceback이 붙지 않았는지 함께 본다."""
    found = [r for r in caplog.records if r.name == "adapters.mcp_log"]
    for record in found:
        line = logging.Formatter().format(record)
        assert "canary" not in line and "example.com" not in line and "본문" not in line
        assert record.exc_info is None
    return [json.loads(r.getMessage().removeprefix("MCP 호출 실패 ")) for r in found]


def _server(name: str, answer: ToolResult | Exception) -> FastMCP:
    server = FastMCP("fake")

    @server.tool(name=name)
    def tool(
        # 가짜 하나로 여러 도구를 흉내 내려고 쓰는 인자를 모두 받는다
        body: str = "",
        text: str = "",
        channelId: str = "",
        organizationId: str = "",
        channelIds: list[str] | None = None,
        first: int = 0,
    ) -> ToolResult:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return server


def _call(server: FastMCP, tool: str, **options: Any) -> None:
    mcp_call.run(
        lambda: Client(server),
        lambda client: mcp_call.call(client, tool, {"body": SECRET}, **options),
    )


def _error(code: str, **more: Any) -> ToolResult:
    body = {"error": {"code": code, "message": SECRET, **more}}
    return ToolResult(content=SECRET, structured_content=body, is_error=True)


@pytest.mark.parametrize(
    ("answer", "options", "raised", "expected"),
    [
        (
            ToolError(f"503 unavailable {SECRET}"),
            {},
            RetryableError,
            {"outcome": "temporary", "retryable": True, "code": None, "status": None},
        ),
        (
            _error("validation_error", status=400),
            {},
            FatalError,
            {"outcome": "permanent", "retryable": False, "code": "validation_error", "status": 400},
        ),
        (
            _error(SECRET, status=SECRET),
            {"unsure": True},
            ManualRequiredError,
            {"outcome": "unconfirmed", "retryable": False, "code": "other", "status": None},
        ),
        (
            ToolResult(content=json.dumps({"httpCode": 404, "text": SECRET}), is_error=True),
            {},
            FatalError,
            {"outcome": "permanent", "code": None, "status": 404},
        ),
        (
            ToolResult(content=SECRET),
            {},
            mcp_call.UnreadableAnswerError,
            {"outcome": "unconfirmed", "retryable": False, "error": "UnreadableAnswer"},
        ),
    ],
)
def test_failure_is_recorded_once_without_server_text(
    caplog: pytest.LogCaptureFixture,
    answer: ToolResult | Exception,
    options: dict[str, Any],
    raised: type[ReelforgeError],
    expected: dict[str, Any],
) -> None:
    with pytest.raises(raised):
        _call(_server("get_post", answer), "get_post", **options)

    [record] = _records(caplog)
    assert record.items() >= {"service": "buffer", "tool": "get_post", **expected}.items()
    assert record["run_id"] is None and record["elapsed_ms"] >= 0


def test_unlisted_tool_name_is_not_written(caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(FatalError):
        _call(_server("canary_tool", _error("validation_error")), "canary_tool")

    [record] = _records(caplog)
    assert (record["service"], record["tool"]) == ("unknown", "unknown")


def test_run_id_reaches_the_call_from_a_graph_node(caplog: pytest.LogCaptureFixture) -> None:
    class State(TypedDict):
        done: bool

    def node(state: State) -> State:
        with pytest.raises(FatalError):
            _call(_server("get_post", _error("validation_error")), "get_post")
        return {"done": True}

    builder = StateGraph(State)
    builder.add_node("call", node)
    builder.add_edge(START, "call")
    builder.add_edge("call", END)
    graph = builder.compile()

    with for_run("run-1"):
        graph.invoke({"done": False})
    graph.invoke({"done": False})

    assert [r["run_id"] for r in _records(caplog)] == ["run-1", None]


def test_connection_failure_names_only_known_services(caplog: pytest.LogCaptureFixture) -> None:
    def connect() -> Any:
        return Client("http://127.0.0.1:1/mcp")

    async def work(client: Any) -> None:
        return None

    with pytest.raises(RetryableError):
        mcp_call.run(connect, work)  # MCP가 아닌 연결일 수 있어 남기지 않는다
    assert _records(caplog) == []

    connect.__module__, connect.__qualname__ = "adapters.notion", "connect"
    with pytest.raises(RetryableError):
        mcp_call.run(connect, work)

    async def broken(client: Any) -> None:
        raise KeyError(SECRET)

    def reachable() -> Any:
        return Client(FastMCP("fake"))

    reachable.__module__, reachable.__qualname__ = "adapters.notion", "connect"
    with pytest.raises(ManualRequiredError):
        mcp_call.run(reachable, broken)

    down, surprise = _records(caplog)
    assert down.items() >= {"service": "notion", "tool": "connect", "retryable": True}.items()
    assert surprise.items() >= {"tool": "unknown", "outcome": "unconfirmed"}.items()


def test_slack_failure_is_recorded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = _server("send_slack_message", ToolError(f"ManualRequiredError: {SECRET}"))
    monkeypatch.setattr(slack, "Client", lambda *a, **k: Client(server))

    with for_run("run-2"), pytest.raises(ManualRequiredError):
        slack.SlackNotifier().send(SECRET)

    [record] = _records(caplog)
    assert (
        record.items() >= {"service": "slack", "outcome": "unconfirmed", "run_id": "run-2"}.items()
    )


@pytest.mark.parametrize(
    ("answer", "tool", "expected"),
    [
        (ToolError(SECRET), "get_channel", {"error": "ToolError", "status": None}),
        (
            ToolResult(content=json.dumps({"httpCode": 429, "text": SECRET}), is_error=True),
            "get_channel",
            {"error": "ToolError", "status": 429, "outcome": "permanent"},
        ),
        (
            _error("unauthorized", status=401),
            "get_channel",
            {"code": "unauthorized", "status": 401},
        ),
        (ToolResult(content=SECRET), "get_channel", {"error": "UnreadableAnswer"}),
    ],
)
def test_channel_check_keeps_why_it_failed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    answer: ToolResult | Exception,
    tool: str,
    expected: dict[str, Any],
) -> None:
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel-fake")
    monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "org-fake")
    server = _server(tool, answer)
    monkeypatch.setattr(buffer, "connect", lambda: Client(server))

    with for_run("run-3"), pytest.raises(FatalError):
        buffer.publishing_channel()

    [record] = _records(caplog)
    assert record.items() >= {"service": "buffer", "tool": tool, "run_id": "run-3"}.items()
    assert record.items() >= expected.items()


def test_slack_connection_failure_is_not_named_after_the_tool(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:1/mcp")
    with pytest.raises(RetryableError):
        slack.SlackNotifier().send("fake")

    [record] = _records(caplog)
    assert record.items() >= {"service": "slack", "tool": "connect", "retryable": True}.items()


class _Lost:
    async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET)


class _BrokenStream:
    def write(self, text: str) -> None:
        raise OSError("disk full")

    def flush(self) -> None:
        pass


class _Raising(logging.Handler):
    def handle(self, record: logging.LogRecord) -> bool:
        raise OSError(SECRET)


@pytest.mark.parametrize("handler", [logging.StreamHandler(_BrokenStream()), _Raising()])
def test_broken_logging_changes_nothing_and_prints_nothing_private(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    handler: logging.Handler,
) -> None:
    log = logging.getLogger("adapters.mcp_log")
    monkeypatch.setattr(log, "handlers", [handler])
    monkeypatch.setattr(log, "propagate", False)
    server = _server("get_post", _error("rate_limited", retry_after_seconds=7))

    with pytest.raises(RetryableError) as refused:
        _call(server, "get_post", refusals={"rate_limited": RetryableError})
    with pytest.raises(ManualRequiredError):
        mcp_call.run(
            lambda: Client(server),
            lambda _: mcp_call.call(_Lost(), "get_post", {}, unsure=True),  # type: ignore[arg-type]
        )

    assert refused.value.retry_after == 7
    assert "canary" not in capsys.readouterr().err


def test_unparsable_refusal_stays_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "channel-fake")
    monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "org-fake")
    server = _server("get_channel", ToolResult(content="[" * 100_000, is_error=True))
    monkeypatch.setattr(buffer, "connect", lambda: Client(server))

    with pytest.raises(FatalError):
        buffer.publishing_channel()

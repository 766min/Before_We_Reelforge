import asyncio
import json
import logging
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml  # type: ignore[import-untyped]
from fastmcp import Client

from adapters.slack import SlackNotifier
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.logger import setup_logging
from common.notifications import Alert, notify
from mcp_server.server import mcp
from ports.notifier import Notifier

Reply = Callable[[httpx.Request], httpx.Response]


def _fake_slack(monkeypatch: pytest.MonkeyPatch, reply: Reply) -> Notifier:
    """슬랙은 가짜로, MCP는 네트워크 없이 진짜 서버 코드로 바꾼다."""
    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/fake")
    client = partial(httpx.AsyncClient, transport=httpx.MockTransport(reply))
    monkeypatch.setattr("mcp_server.tools.slack.httpx.AsyncClient", client)
    monkeypatch.setattr("adapters.slack.Client", lambda url: Client(mcp))
    return SlackNotifier()


def test_sends_without_mentioning_everyone(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    _fake_slack(monkeypatch, reply).send("<!channel> 완료")
    assert sent == [{"text": "&lt;!channel&gt; 완료"}]


def test_sends_once_from_async_code(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    notifier = _fake_slack(monkeypatch, reply)

    async def node() -> None:
        notifier.send("완료")

    asyncio.run(node())
    assert len(sent) == 1


def test_hides_keys_the_server_does_not_know(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    notifier = _fake_slack(monkeypatch, reply)
    monkeypatch.setenv("SOME_KEY", "fake<value>1234")
    monkeypatch.setattr("mcp_server.tools.slack.mask", lambda text: text)
    notifier.send("fake<value>1234")
    assert sent == [{"text": "***"}]


def test_server_hides_secrets_when_called_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    async def call() -> None:
        async with Client(mcp) as client:
            await client.call_tool("send_slack_message", {"text": "fake@example.com 010-0000-0000"})

    _fake_slack(monkeypatch, reply)
    asyncio.run(call())
    assert sent == [{"text": "*** ***"}]


@pytest.mark.parametrize(
    ("status", "expected"),
    [(429, RetryableError), (500, ManualRequiredError), (403, FatalError)],
)
def test_slack_refuses(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: type[ReelforgeError]
) -> None:
    with pytest.raises(expected):
        _fake_slack(monkeypatch, lambda request: httpx.Response(status)).send("완료")


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({b"Retry-After": b"30"}, [30]),
        ({}, [2]),
        ({b"Retry-After": b""}, [2]),
        ({b"Retry-After": b"0"}, [2]),
        ({b"Retry-After": b"000030"}, [30]),
        ({b"Retry-After": b"000061"}, []),  # 60초를 넘어 다시 보내지 않는다
        ({b"Retry-After": b"30 fake"}, [2]),
        ({b"Retry-After": b"\xb2"}, [2]),  # isdigit()은 참인데 int()는 못 읽는 ²
        ({b"Retry-After": b"9" * 5000}, []),  # 너무 길어 다시 보내지 않는다
    ],
)
def test_notify_waits_as_long_as_slack_says(
    monkeypatch: pytest.MonkeyPatch, headers: dict[bytes, bytes], expected: list[float]
) -> None:
    replies = [httpx.Response(429, headers=headers), httpx.Response(200)]
    waits: list[float] = []
    monkeypatch.setattr("common.notifications.time.sleep", waits.append)
    notify(_fake_slack(monkeypatch, lambda request: replies.pop(0)), "run-1", Alert.PUBLISHED)
    assert waits == expected
    assert len(replies) == 1 - len(expected)


@pytest.mark.parametrize(("header", "expected"), [("30 fake-secret", 0), ("9" * 5000, 9999)])
def test_server_passes_only_a_short_number(
    monkeypatch: pytest.MonkeyPatch, header: str, expected: int
) -> None:
    async def call() -> str:
        async with Client(mcp) as client:
            arguments = {"text": "완료"}
            result = await client.call_tool("send_slack_message", arguments, raise_on_error=False)
            return str(result.content)

    headers = {"Retry-After": header}
    _fake_slack(monkeypatch, lambda request: httpx.Response(429, headers=headers))
    assert f"RetryableError: HTTP 429, Retry-After={expected}'" in asyncio.run(call())


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ConnectError("연결 안 됨"), RetryableError),
        (httpx.ConnectTimeout("연결 안 됨"), RetryableError),
        (httpx.ReadTimeout("보냈는데 답이 없음"), ManualRequiredError),
    ],
)
def test_slack_no_response(
    monkeypatch: pytest.MonkeyPatch, error: httpx.HTTPError, expected: type[ReelforgeError]
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(expected):
        _fake_slack(monkeypatch, reply).send("완료")


def test_mcp_response_lost_after_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    """Slack에는 갔는데 MCP의 답만 잃으면 다시 보내도 되는 오류로 알리지 않는다."""
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    class LosesResponse(Client[Any]):
        async def call_tool(self, *args: Any, **kwargs: Any) -> Any:
            await super().call_tool(*args, **kwargs)
            raise ConnectionError("답을 못 받음")

    notifier = _fake_slack(monkeypatch, reply)
    monkeypatch.setattr("adapters.slack.Client", lambda url: LosesResponse(mcp))
    with pytest.raises(ManualRequiredError):
        notifier.send("완료")
    assert len(sent) == 1


def test_mcp_server_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:1/mcp")
    with pytest.raises(RetryableError):
        SlackNotifier().send("완료")


def test_webhook_url_is_not_logged(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"{request.url} 응답 없음")

    monkeypatch.setattr(logging.root, "handlers", [])  # 끝나면 pytest의 설정으로 되돌아간다
    monkeypatch.setattr(logging.root, "level", logging.WARNING)
    monkeypatch.setenv("LOG_FILE", "")
    notifier = _fake_slack(monkeypatch, reply)
    setup_logging("DEBUG")
    with pytest.raises(ManualRequiredError) as caught:
        notifier.send("완료")
    output = "".join(capfd.readouterr())
    assert "send_slack_message" in output
    assert "services/fake" not in output + str(caught.value)


def test_mcp_container_gets_only_what_it_needs() -> None:
    compose = Path(__file__).parents[2] / "compose.yml"
    service = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]["mcp"]
    assert "env_file" not in service
    assert set(service["environment"]) == {
        "MCP_AUTH_TOKEN",
        "NOTION_MCP_TOKEN",
        "NOTION_DOCUMENTS_DATA_SOURCE_ID",
        "NOTION_PERSONAS_DATA_SOURCE_ID",
        "NOTION_STORYBOARDS_DATA_SOURCE_ID",
        "NOTION_PUBLICATIONS_DATA_SOURCE_ID",
        "SLACK_WEBHOOK_URL",
        "LOG_LEVEL",
        "MCP_HOST",
        "MCP_PORT",
    }

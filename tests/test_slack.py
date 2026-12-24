import asyncio
import json
from collections.abc import Callable
from functools import partial

import httpx
import pytest
from fastmcp import Client

from adapters.slack import SlackNotifier
from common.exceptions import FatalError, ReelforgeError, RetryableError
from mcp_server.server import mcp
from ports.notifier import Notifier

Reply = Callable[[httpx.Request], httpx.Response]


def _fake_slack(monkeypatch: pytest.MonkeyPatch, reply: Reply) -> Notifier:
    """슬랙은 가짜로, MCP는 네트워크 없이 진짜 서버 코드로 바꾼다."""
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


def test_server_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """notify를 거치지 않고 도구를 바로 불러도 가려져야 한다."""
    monkeypatch.setenv("SOME_KEY", "fake<value>1234")
    sent = []

    def reply(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200)

    _fake_slack(monkeypatch, reply).send("fake<value>1234 fake@example.com 010-0000-0000")
    assert sent == [{"text": "*** *** ***"}]


@pytest.mark.parametrize(
    ("status", "expected"),
    [(429, RetryableError), (500, RetryableError), (403, FatalError)],
)
def test_slack_refuses(
    monkeypatch: pytest.MonkeyPatch, status: int, expected: type[ReelforgeError]
) -> None:
    with pytest.raises(expected):
        _fake_slack(monkeypatch, lambda request: httpx.Response(status)).send("완료")


def test_slack_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("느림")

    with pytest.raises(RetryableError):
        _fake_slack(monkeypatch, reply).send("완료")


def test_mcp_server_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_SERVER_URL", "http://127.0.0.1:1/mcp")
    with pytest.raises(RetryableError):
        SlackNotifier().send("완료")

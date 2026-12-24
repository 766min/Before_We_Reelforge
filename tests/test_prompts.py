import json
import threading
import traceback
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from uuid import uuid4

import pytest
from langfuse import Langfuse

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.exceptions import FatalError, ReelforgeError, RetryableError
from ports.prompt import Prompt
from reelforge.prompts import get_prompt_source, main
from storyboard.pilot import PROMPT

NAME = "storyboard-pilot"
CONNECTION = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


@dataclass
class Server:
    """내 컴퓨터에서만 도는 가짜 Langfuse. 실제 서비스는 부르지 않는다."""

    url: str = ""
    get_status: int = 200
    post_status: int = 200
    type: str = "text"
    prompt: Any = "글"
    requests: list[tuple[str, str, Any]] = field(default_factory=list)

    @property
    def methods(self) -> list[str]:
        return [method for method, _, _ in self.requests]


@pytest.fixture
def server() -> Iterator[Server]:
    state = Server()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _reply(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body if status == 200 else {"message": "SECRETMSG"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _prompt(self, kind: str, prompt: Any, version: int) -> dict[str, Any]:
            common = {"name": NAME, "version": version, "config": {}, "labels": ["dev"], "tags": []}
            return {**common, "type": kind, "prompt": prompt}

        def do_GET(self) -> None:
            state.requests.append(("GET", self.path, None))
            self._reply(state.get_status, self._prompt(state.type, state.prompt, 3))

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(("POST", self.path, body))
            self._reply(state.post_status, self._prompt("text", body["prompt"], 4))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        # 끌 때 기다리는 시간을 줄인다. 기본값은 0.5초다
        threading.Thread(target=http.serve_forever, args=(0.01,), daemon=True).start()
        state.url = f"http://127.0.0.1:{http.server_port}"
        yield state
        http.shutdown()


def _prompts(url: str) -> LangfusePrompts:
    # SDK는 공개 키가 같으면 만들어 둔 연결을 다시 쓰므로 테스트마다 키를 바꾼다
    client = Langfuse(
        public_key=uuid4().hex, secret_key="fake", base_url=url, tracing_enabled=False
    )
    return LangfusePrompts(client, "dev")


def _use(monkeypatch: pytest.MonkeyPatch, url: str, label: str) -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "fake")
    monkeypatch.setenv("LANGFUSE_BASE_URL", url)
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", label)


def test_empty_label_uses_the_bundled_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    assert get_prompt_source().get(NAME) == Prompt(NAME, "local", PROMPT)


def test_unknown_bundled_prompt_is_fatal() -> None:
    with pytest.raises(FatalError, match="no-such"):
        BundledPrompts({}).get("no-such")


@pytest.mark.parametrize("key", CONNECTION)
def test_label_without_a_connection_setting_is_fatal(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    _use(monkeypatch, "http://127.0.0.1:9", "dev")
    monkeypatch.setenv(key, "")
    with pytest.raises(FatalError, match=key):
        get_prompt_source()


def test_label_selects_the_langfuse_version(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    _use(monkeypatch, server.url, "review")
    assert get_prompt_source().get(NAME) == Prompt(NAME, "3", "글")
    assert server.requests[0][1] == f"/api/public/v2/prompts/{NAME}?label=review"


def test_braces_are_kept(server: Server) -> None:
    server.prompt = '{"visual": {}} {{x}}\n'
    assert _prompts(server.url).get(NAME).text == server.prompt


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (401, FatalError),
        (404, FatalError),
        (408, RetryableError),
        (429, RetryableError),
        (500, RetryableError),
    ],
)
def test_http_error_is_sorted_and_hides_the_response(
    server: Server, caplog: pytest.LogCaptureFixture, status: int, kind: type[ReelforgeError]
) -> None:
    server.get_status = status
    with pytest.raises(kind, match=f"{NAME}.*dev") as caught:
        _prompts(server.url).get(NAME)
    assert server.methods == ["GET"]
    assert "SECRETMSG" not in "".join(traceback.format_exception(caught.value)) + caplog.text


def test_failure_after_a_success_is_not_hidden(server: Server) -> None:
    prompts = _prompts(server.url)
    prompts.get(NAME)
    server.get_status = 500
    with pytest.raises(RetryableError):
        prompts.get(NAME)


@pytest.mark.parametrize(
    ("kind", "body"), [("chat", [{"role": "system", "content": "a"}]), ("text", "  ")]
)
def test_unusable_prompt_is_fatal(server: Server, kind: str, body: Any) -> None:
    server.type, server.prompt = kind, body
    with pytest.raises(FatalError, match=NAME):
        _prompts(server.url).get(NAME)


def test_refused_connection_is_retryable() -> None:
    with pytest.raises(RetryableError):
        _prompts("http://127.0.0.1:9").get(NAME)


@pytest.mark.parametrize("url", ["cloud.langfuse.com", "http://"])
def test_malformed_address_is_fatal(url: str) -> None:
    with pytest.raises(FatalError, match="UnsupportedProtocol"):
        _prompts(url).get(NAME)


def test_publishing_the_same_text_creates_nothing(server: Server) -> None:
    assert _prompts(server.url).publish(NAME, "글") == (Prompt(NAME, "3", "글"), False)
    assert server.methods == ["GET"]


@pytest.mark.parametrize("status", [404, 200])
def test_publishes_a_new_or_changed_text(server: Server, status: int) -> None:
    server.get_status = status
    text = "새 글 {}"
    assert _prompts(server.url).publish(NAME, text) == (Prompt(NAME, "4", text), True)
    method, path, body = server.requests[-1]
    assert (method, path) == ("POST", "/api/public/v2/prompts")
    assert (body["name"], body["prompt"], body["labels"]) == (NAME, text, ["dev"])


@pytest.mark.parametrize("status", [401, 500])
def test_does_not_publish_when_the_lookup_fails(server: Server, status: int) -> None:
    server.get_status = status
    with pytest.raises(ReelforgeError):
        _prompts(server.url).publish(NAME, "새 글")
    assert server.methods == ["GET"]


def test_failed_publish_is_sent_once(server: Server, caplog: pytest.LogCaptureFixture) -> None:
    server.post_status = 500
    with pytest.raises(RetryableError) as caught:
        _prompts(server.url).publish(NAME, "새 글")
    assert server.methods == ["GET", "POST"]
    assert "SECRETMSG" not in "".join(traceback.format_exception(caught.value)) + caplog.text


def test_publish_command(
    monkeypatch: pytest.MonkeyPatch, server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, server.url, "dev")
    main()
    server.prompt = PROMPT
    main()
    assert capsys.readouterr().out.splitlines() == [
        f"{NAME} 버전 4 (새로 등록)",
        f"{NAME} 버전 3 (변경 없음)",
    ]


def test_publish_command_needs_a_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    with pytest.raises(SystemExit, match="REELFORGE_PROMPT_LABEL"):
        main()

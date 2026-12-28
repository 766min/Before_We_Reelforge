import json
import re
import threading
import traceback
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from langfuse.api import LangfuseAPI

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.prompt import Prompt, PromptRef
from reelforge import prompts
from reelforge.prompts import BUNDLED, get_prompt_source, main
from storyboard.generate import Draft, generate_storyboard, load_persona
from storyboard.pilot import PROMPT, TEMPLATE_VERSION, PilotInput

NAME = "storyboard-pilot"
CONNECTION = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


@dataclass
class Server:
    """내 컴퓨터에서만 도는 가짜 Langfuse. 실제 서비스는 부르지 않는다."""

    url: str = ""
    get_status: int = 200
    post_status: int = 200
    drop_post: bool = False  # 저장한 뒤 응답 없이 끊는다
    type: str = "text"
    versions: dict[int, Any] = field(default_factory=lambda: {3: "글"})
    label_version: int = 3
    labels: list[str] = field(default_factory=lambda: ["dev"])
    override: dict[str, Any] = field(default_factory=dict)  # 조회 응답에서 바꿀 값
    created: dict[str, Any] = field(default_factory=dict)  # 등록 응답에서 바꿀 값
    requests: list[tuple[str, str, Any]] = field(default_factory=list)

    @property
    def methods(self) -> list[str]:
        return [method for method, _, _ in self.requests]


@pytest.fixture
def server() -> Iterator[Server]:
    yield from _serve()


@pytest.fixture
def other_server() -> Iterator[Server]:
    yield from _serve()


def _serve() -> Iterator[Server]:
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

        def _prompt(self, version: int, labels: list[str]) -> dict[str, Any]:
            common = {"name": NAME, "version": version, "config": {}, "labels": labels, "tags": []}
            return {**common, "type": state.type, "prompt": state.versions[version]}

        def do_GET(self) -> None:
            state.requests.append(("GET", self.path, None))
            query = parse_qs(urlsplit(self.path).query)
            version = int(query.get("version", [str(state.label_version)])[0])
            if state.get_status != 200 or version not in state.versions:
                return self._reply(state.get_status if state.get_status != 200 else 404, {})
            labels = query.get("label", state.labels if version == state.label_version else [])
            self._reply(200, self._prompt(version, labels) | state.override)

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(("POST", self.path, body))
            if state.post_status in (200, 500):
                state.versions[4] = body["prompt"]
            if state.drop_post:
                self.close_connection = True
                return
            if state.post_status != 200:
                return self._reply(state.post_status, {})
            state.label_version, state.labels = 4, body["labels"]
            state.get_status = 200
            self._reply(200, self._prompt(4, body["labels"]) | state.created)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        # 끌 때 기다리는 시간을 줄인다. 기본값은 0.5초다
        threading.Thread(target=http.serve_forever, args=(0.01,), daemon=True).start()
        state.url = f"http://127.0.0.1:{http.server_port}"
        yield state
        http.shutdown()


def _prompts(url: str) -> LangfusePrompts:
    client = LangfuseAPI(
        username=uuid4().hex, password="fake", base_url=url, follow_redirects=False
    )
    return LangfusePrompts(client, "dev", source_id="fake")


def _use(monkeypatch: pytest.MonkeyPatch, url: str, label: str) -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", uuid4().hex)
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "fake")
    monkeypatch.setenv("LANGFUSE_BASE_URL", url)
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", label)


def test_empty_label_uses_the_bundled_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    prompt = get_prompt_source().get(NAME)
    assert (prompt.name, prompt.text) == (NAME, PROMPT)
    assert prompt.version.startswith("local-")


def test_bundled_version_follows_the_text() -> None:
    old = BundledPrompts({NAME: "글"}).get(NAME)
    assert BundledPrompts({NAME: "글"}).get(NAME, old.ref) == old
    with pytest.raises(FatalError, match=old.version):
        BundledPrompts({NAME: "고친 글"}).get(NAME, old.ref)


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
    prompt = get_prompt_source().get(NAME)
    assert (prompt.name, prompt.version, prompt.text) == (NAME, "3", "글")
    assert server.requests[0][1] == f"/api/public/v2/prompts/{NAME}?label=review"


def test_braces_are_kept(server: Server) -> None:
    server.versions[3] = '{"visual": {}} {{x}}\n'
    assert _prompts(server.url).get(NAME).text == server.versions[3]


def test_resumed_run_keeps_its_version(server: Server) -> None:
    prompts = _prompts(server.url)
    started = prompts.get(NAME)
    server.versions[4], server.label_version = "새 글", 4
    assert prompts.get(NAME, started.ref) == started
    assert prompts.get(NAME).version == "4"


@pytest.mark.parametrize("version", ["9", "local-0123456789ab", "0", ""])
def test_missing_pinned_version_is_not_replaced(server: Server, version: str) -> None:
    with pytest.raises(FatalError, match="버전"):
        _prompts(server.url).get(NAME, PromptRef(NAME, version, "fake", "0" * 64))
    assert not [path for _, path, _ in server.requests if "label=" in path]


@pytest.mark.parametrize("wrong", [{"name": "other"}, {"labels": ["prod"]}, {"version": 0}])
def test_answer_about_another_prompt_is_fatal(server: Server, wrong: dict[str, Any]) -> None:
    server.override = wrong
    with pytest.raises(FatalError, match="다른 프롬프트"):
        _prompts(server.url).get(NAME)


def test_answer_with_another_version_is_fatal(server: Server) -> None:
    server.override = {"version": 4}
    with pytest.raises(FatalError, match="다른 프롬프트"):
        _prompts(server.url).get(NAME, PromptRef(NAME, "3", "fake", "0" * 64))


def test_name_with_a_slash_is_encoded(server: Server) -> None:
    server.override = {"name": "eval/judge"}
    _prompts(server.url).get("eval/judge")
    assert server.requests[0][1].startswith("/api/public/v2/prompts/eval%2Fjudge?")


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
    server.type, server.versions[3] = kind, body
    with pytest.raises(FatalError, match=NAME):
        _prompts(server.url).get(NAME)


def test_refused_connection_is_retryable() -> None:
    with pytest.raises(RetryableError):
        _prompts("http://127.0.0.1:9").get(NAME)


@pytest.mark.parametrize("url", ["cloud.langfuse.com", "http://"])
def test_malformed_address_is_fatal(url: str) -> None:
    with pytest.raises(FatalError, match="UnsupportedProtocol"):
        _prompts(url).get(NAME)


def test_malformed_key_is_fatal(server: Server) -> None:
    key = f"{uuid4().hex}\n"
    client = LangfuseAPI(
        username=key,
        x_langfuse_public_key=key,
        password="fake",
        base_url=server.url,
        follow_redirects=False,
    )
    with pytest.raises(FatalError, match="LocalProtocolError"):
        LangfusePrompts(client, "dev", source_id="fake").get(NAME)


@pytest.mark.parametrize(
    "url",
    [
        "http://langfuse.example.com",
        "http://localhost.example.com",
        "http://127.0.0.1@example.com",
        "https://",
        "https://example.com:abc",
        "example.com",
    ],
)
def test_unsafe_address_is_rejected_before_any_call(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("연결을 만들면 안 된다")

    monkeypatch.setattr("reelforge.prompts.LangfuseAPI", fail)
    _use(monkeypatch, url, "dev")
    with pytest.raises(FatalError, match="LANGFUSE_BASE_URL"):
        get_prompt_source()


def test_publishing_the_same_text_creates_nothing(server: Server) -> None:
    assert _prompts(server.url).publish(NAME, "글") == (Prompt(NAME, "3", "글", "fake"), False)
    assert server.methods == ["GET"]


@pytest.mark.parametrize("status", [404, 200])
def test_publishes_a_new_or_changed_text(server: Server, status: int) -> None:
    server.get_status = status
    text = "새 글 {}"
    assert _prompts(server.url).publish(NAME, text) == (Prompt(NAME, "4", text, "fake"), True)
    assert server.methods == ["GET", "POST", "GET"]
    method, path, body = server.requests[1]
    assert (method, path) == ("POST", "/api/public/v2/prompts")
    assert (body["name"], body["prompt"], body["labels"]) == (NAME, text, ["dev"])


@pytest.mark.parametrize("status", [401, 500])
def test_does_not_publish_when_the_lookup_fails(server: Server, status: int) -> None:
    server.get_status = status
    with pytest.raises(ReelforgeError):
        _prompts(server.url).publish(NAME, "새 글")
    assert server.methods == ["GET"]


def test_publish_command_writes_the_production_label(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    _use(monkeypatch, server.url, "production")
    main()
    assert server.requests[1][2]["labels"] == ["production"]


@pytest.mark.parametrize("label", ["dev", "dev-a", "latest"])
def test_publish_command_leaves_trial_labels_alone(
    monkeypatch: pytest.MonkeyPatch, server: Server, label: str
) -> None:
    _use(monkeypatch, server.url, label)
    with pytest.raises(SystemExit, match="production"):
        main()
    assert not server.requests


@pytest.mark.parametrize(("status", "kind"), [(400, FatalError), (429, RetryableError)])
def test_rejected_publish_created_nothing(
    server: Server, status: int, kind: type[ReelforgeError]
) -> None:
    server.post_status = status
    with pytest.raises(kind):
        _prompts(server.url).publish(NAME, "새 글")
    assert server.methods == ["GET", "POST"]


@pytest.mark.parametrize(
    "wrong", [{"prompt": "다른 글"}, {"name": "other"}, {"labels": []}, {"version": 0}]
)
def test_publish_answer_must_match_the_request(server: Server, wrong: dict[str, Any]) -> None:
    server.created = wrong
    with pytest.raises(ManualRequiredError, match=NAME):
        _prompts(server.url).publish(NAME, "새 글")
    assert server.methods.count("POST") == 1


@pytest.mark.parametrize("wrong", [{"prompt": "다른 글"}, {"labels": []}, {"version": 5}])
def test_published_version_is_read_back(
    monkeypatch: pytest.MonkeyPatch, server: Server, wrong: dict[str, Any]
) -> None:
    prompts = _prompts(server.url)
    create = prompts._api.create

    def create_then_change(**kwargs: Any) -> Any:
        created = create(**kwargs)
        server.override = wrong
        return created

    monkeypatch.setattr(prompts._api, "create", create_then_change)
    with pytest.raises(ManualRequiredError, match="버전 4"):
        prompts.publish(NAME, "새 글")
    assert server.methods.count("POST") == 1


@pytest.mark.parametrize("dropped", [False, True])
def test_unknown_publish_result_needs_a_person(
    server: Server, caplog: pytest.LogCaptureFixture, dropped: bool
) -> None:
    # 서버는 버전 4를 저장했지만 라벨 조회에는 아직 버전 3이 나온다
    server.post_status, server.drop_post = 500, dropped
    with pytest.raises(ManualRequiredError, match="Langfuse 화면") as caught:
        _prompts(server.url).publish(NAME, "새 글")
    assert 4 in server.versions
    assert server.methods == ["GET", "POST"]
    assert "SECRETMSG" not in "".join(traceback.format_exception(caught.value)) + caplog.text


def test_publish_command(
    monkeypatch: pytest.MonkeyPatch, server: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    _use(monkeypatch, server.url, "production")
    main()
    main()
    assert capsys.readouterr().out.splitlines() == [
        f"{NAME} 버전 4 (새로 등록)",
        f"{NAME} 버전 4 (변경 없음)",
    ]


def test_publish_command_needs_a_label(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    with pytest.raises(SystemExit, match="REELFORGE_PROMPT_LABEL"):
        main()


def test_other_project_same_version(server: Server, other_server: Server) -> None:
    original = _prompts(server.url).get(NAME)
    other_server.versions[3] = "다른 프로젝트"
    with pytest.raises(FatalError):
        _prompts(other_server.url).get(NAME, original.ref)


def test_project_binding_and_json_roundtrip(
    monkeypatch: pytest.MonkeyPatch, server: Server, other_server: Server
) -> None:
    _use(monkeypatch, server.url, "dev")
    source = get_prompt_source()
    started = source.get(NAME)
    stored = json.dumps(asdict(started.ref))
    ref = PromptRef(**json.loads(stored))
    assert set(asdict(ref)) == {"name", "source_id", "version", "content_sha256"}
    assert len(ref.content_sha256) == 64
    assert source.get(NAME, ref) == started
    with pytest.raises(FatalError):
        source.get(NAME, replace(ref, content_sha256="0" * 64))
    _use(monkeypatch, other_server.url, "dev")
    with pytest.raises(FatalError):
        get_prompt_source().get(NAME, ref)
    assert not other_server.requests
    _use(monkeypatch, server.url, "dev")
    with pytest.raises(FatalError):
        get_prompt_source().get(NAME, ref)
    assert len(server.requests) == 3


def test_number_alone_cannot_resume(server: Server) -> None:
    with pytest.raises(FatalError):
        _prompts(server.url).get(NAME, "3")  # type: ignore[arg-type]
    assert not server.requests


def test_address_change_with_same_key(
    monkeypatch: pytest.MonkeyPatch, server: Server, other_server: Server
) -> None:
    _use(monkeypatch, server.url, "dev")
    a = get_prompt_source().get(NAME)
    monkeypatch.setenv("LANGFUSE_BASE_URL", other_server.url)
    b = get_prompt_source()
    with pytest.raises(FatalError):
        b.get(NAME, a.ref)
    assert not other_server.requests
    started = b.get(NAME)
    assert started.source_id != a.source_id
    assert b.get(NAME, started.ref) == started
    assert server.methods == ["GET"]
    assert other_server.methods == ["GET", "GET"]


def test_new_production_run_uses_the_approved_text(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    server.versions[3] = PROMPT
    _use(monkeypatch, server.url, "production")
    prompt = get_prompt_source().get(NAME)
    assert (prompt.version, prompt.text) == ("3", PROMPT)


@pytest.mark.parametrize("text", ["승인하지 않은 글", f"{PROMPT} "])
def test_new_production_run_rejects_an_unapproved_text(
    monkeypatch: pytest.MonkeyPatch, server: Server, text: str
) -> None:
    server.versions[3] = text
    _use(monkeypatch, server.url, "production")
    with pytest.raises(FatalError, match="승인") as caught:
        get_prompt_source().get(NAME)
    assert text not in str(caught.value)


def test_production_name_missing_from_the_repository_is_rejected(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    server.override = {"name": "other"}
    _use(monkeypatch, server.url, "production")
    with pytest.raises(FatalError, match="승인"):
        get_prompt_source().get("other")


def test_moved_production_label_stops_new_runs_but_not_a_resumed_one(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    server.versions[3] = PROMPT
    _use(monkeypatch, server.url, "production")
    source = get_prompt_source()
    started = source.get(NAME)
    server.versions[4], server.label_version = "승인하지 않은 글", 4
    with pytest.raises(FatalError, match="승인"):
        source.get(NAME)
    assert source.get(NAME, started.ref) == started


def test_rollback_needs_the_label_and_the_repository_file(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    server.versions = {3: "이전 글", 4: "새 글"}
    _use(monkeypatch, server.url, "production")
    monkeypatch.setitem(BUNDLED, NAME, "새 글")
    server.label_version = 4
    assert get_prompt_source().get(NAME).version == "4"
    server.label_version = 3
    with pytest.raises(FatalError, match="승인"):
        get_prompt_source().get(NAME)
    monkeypatch.setitem(BUNDLED, NAME, "이전 글")
    assert get_prompt_source().get(NAME).version == "3"


def test_run_started_before_an_approved_change_can_resume(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    server.versions[3] = PROMPT
    _use(monkeypatch, server.url, "production")
    source = get_prompt_source()
    started = source.get(NAME)
    monkeypatch.setitem(BUNDLED, NAME, "새로 승인한 글")
    server.versions[4], server.label_version = "새로 승인한 글", 4
    assert source.get(NAME).version == "4"
    assert source.get(NAME, started.ref) == started


def test_production_can_be_registered_over_an_unapproved_text(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    server.versions[3] = "승인하지 않은 글"
    _use(monkeypatch, server.url, "production")
    main()
    assert get_prompt_source().get(NAME).text == PROMPT


def test_empty_label_resumes_the_saved_bundled_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    first, template, production = prompts.start_pilot_prompt()
    assert first.source_id == "bundled"
    assert first.version == f"local-{first.ref.content_sha256[:12]}"
    saved = json.loads(json.dumps(asdict(first.ref)))

    resumed = prompts.resume_pilot_prompt(saved, template, started_in_production=production)

    assert resumed == first


def test_resume_before_first_board_uses_starting_prompt(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use(monkeypatch, server.url, "dev")
    first, template, production = prompts.start_pilot_prompt()
    assert production is False
    assert template == TEMPLATE_VERSION
    assert (first.name, first.version, first.text) == (NAME, "3", "글")
    saved = json.loads(json.dumps(asdict(first.ref)))
    server.versions[4] = "바뀐 글"
    server.label_version = 4
    resumed = prompts.resume_pilot_prompt(saved, template, started_in_production=production)
    assert resumed == first

    example = Path(__file__).parents[2] / "docs/storyboard/파일럿_콘티_입출력예시.md"
    data, output, *_ = re.findall(r"```json\n(.*?)\n```", example.read_text(encoding="utf-8"), re.S)

    class FakeAI:
        def generate(self, prompt: str) -> str:
            assert prompt.startswith(first.text + "\n\n")
            assert isinstance(output, str)
            return output

    draft = generate_storyboard(
        PilotInput.model_validate(json.loads(data) | {"persona": load_persona("doldori")[0]}),
        run_id="first-board",
        prompt=resumed,
        llm=FakeAI(),
        may_send=lambda _: True,
    )
    assert isinstance(draft, Draft)
    assert draft.prompt_ref == first.ref
    assert draft.storyboard["template_version"] == template

    server.versions[3] = "같은 번호의 다른 글"
    with pytest.raises(FatalError):
        prompts.resume_pilot_prompt(saved, template, started_in_production=production)


@pytest.mark.parametrize("template", [None, "", "pilot@old"])
def test_missing_or_changed_template_stops_before_lookup(
    template: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = asdict(Prompt(NAME, "3", "글", "fake").ref)
    monkeypatch.setattr(prompts, "_source_for_label", lambda _: pytest.fail("조회하면 안 됨"))
    with pytest.raises(FatalError):
        prompts.resume_pilot_prompt(ref, template, started_in_production=False)


@pytest.mark.parametrize("missing", [None, "name", "version", "source_id", "content_sha256"])
def test_resume_never_falls_back_to_label(
    missing: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = asdict(Prompt(NAME, "3", "글", "fake").ref)
    if missing:
        del ref[missing]
    monkeypatch.setattr(prompts, "_source_for_label", lambda _: pytest.fail("조회하면 안 됨"))
    with pytest.raises(FatalError):
        prompts.resume_pilot_prompt(
            ref if missing else None, TEMPLATE_VERSION, started_in_production=False
        )


@pytest.mark.parametrize(
    "invalid",
    [{"version": None}, {"name": "other"}, {"source_id": " "}, {"content_sha256": "short"}],
)
def test_invalid_pilot_ref_stops_before_lookup(
    invalid: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = asdict(Prompt(NAME, "3", "글", "fake").ref)
    monkeypatch.setattr(prompts, "_source_for_label", lambda _: pytest.fail("조회하면 안 됨"))
    with pytest.raises(FatalError):
        prompts.resume_pilot_prompt(ref | invalid, TEMPLATE_VERSION, started_in_production=False)


@pytest.mark.parametrize(
    ("label", "invalid_version"),
    [
        pytest.param("", "malformed-persisted-version", id="bundled-malformed"),
        pytest.param("", "local-" + "a" * 11, id="bundled-short-hash"),
        pytest.param("", "local-" + "a" * 13, id="bundled-long-hash"),
        pytest.param("dev", "malformed-persisted-version", id="remote-malformed"),
        pytest.param("dev", "0", id="remote-zero"),
        pytest.param("dev", "03", id="remote-leading-zero"),
        pytest.param("dev", "1" * 21, id="remote-too-long"),
        pytest.param("dev", "٣", id="remote-unicode-digit"),
        pytest.param("dev", "1٣", id="remote-mixed-digits"),
    ],
)
def test_invalid_saved_version_is_not_exposed(
    label: str, invalid_version: str, monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    _use(monkeypatch, server.url, label)
    first, template, production = prompts.start_pilot_prompt()
    requests_at_start = server.requests.copy()
    saved = asdict(first.ref) | {"version": invalid_version}

    with pytest.raises(FatalError) as caught:
        prompts.resume_pilot_prompt(saved, template, started_in_production=production)

    assert str(caught.value) == "저장된 콘티 프롬프트 버전 형식이 잘못됐습니다."
    assert server.requests == requests_at_start


@pytest.mark.parametrize("initial_version", [1, 3, 10**19])
def test_retrying_a_failed_resume_still_requests_the_pinned_version(
    initial_version: int, monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    _use(monkeypatch, server.url, "dev")
    server.versions[initial_version], server.label_version = "글", initial_version
    first, template, production = prompts.start_pilot_prompt()
    saved = json.loads(json.dumps(asdict(first.ref)))
    server.versions[4], server.label_version = "새 라벨의 글", 4
    server.get_status = 503

    with pytest.raises(RetryableError):
        prompts.resume_pilot_prompt(saved, template, started_in_production=production)

    server.get_status = 200
    resumed = prompts.resume_pilot_prompt(saved, template, started_in_production=production)
    assert resumed == first
    assert server.methods == ["GET"] * 3
    assert [parse_qs(urlsplit(path).query) for _, path, _ in server.requests] == [
        {"label": ["dev"]},
        {"version": [str(initial_version)]},
        {"version": [str(initial_version)]},
    ]


def test_trial_pilot_cannot_resume_in_production(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    _use(monkeypatch, server.url, "dev")
    first, template, production = prompts.start_pilot_prompt()
    assert production is False
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "production")
    with pytest.raises(FatalError):
        prompts.resume_pilot_prompt(asdict(first.ref), template, started_in_production=production)
    assert server.methods == ["GET"]


def test_approved_pilot_survives_production_label_move(
    monkeypatch: pytest.MonkeyPatch, server: Server
) -> None:
    _use(monkeypatch, server.url, "production")
    server.versions[3] = PROMPT
    first, template, production = prompts.start_pilot_prompt()
    assert production is True
    server.versions[4], server.label_version = "다른 글", 4
    saved = asdict(first.ref)
    with pytest.raises(FatalError):
        prompts.resume_pilot_prompt(saved, template, started_in_production=None)
    assert server.methods == ["GET"]
    resumed = prompts.resume_pilot_prompt(saved, template, started_in_production=production)
    assert resumed == first

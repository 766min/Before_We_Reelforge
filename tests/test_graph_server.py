"""환경 변수로 A01부터 F01까지 켠 서버를 확인한다. AI, Drive, Notion, 음성, Buffer는 가짜다."""

import json
import os
import re
import socket
import time
from collections.abc import Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_pipeline import link  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_pipeline import world as world
from test_production_pipeline import (  # type: ignore[import-not-found]
    ENV,
    Judge,
    Silent,
    Studio,
    _services,
    _soon,
)
from test_production_pipeline import studio as studio
from test_til_pipeline import INPUT_MARKER  # type: ignore[import-not-found]

from adapters import settings, users
from adapters.db import connect
from adapters.llm import LangChainGenerator
from common.exceptions import FatalError
from reelforge import graph_server, server
from reelforge.auth import COOKIE
from reelforge.server import ORIGIN
from reelforge.server_wiring import GraphAppConfig, create_graph_app
from reelforge.topic_discovery import TopicDiscoveryRunner

WEB = Path(__file__).parents[1] / "web" / "app"
REQUIRED = {
    **{name: f"value-of-{name.lower()}" for name in ENV},
    **{name: value for name, value in ENV.items() if name.startswith("TTS_VOICE")},
    "DATABASE_URL": "postgresql://user:db-secret@127.0.0.1:1/none",
    "DRIVE_TIL_RAW_FOLDER_ID": "drive-raw",
    "DRIVE_TIL_DRAFTS_FOLDER_ID": "drive-drafts",
    "DRIVE_STORYBOARDS_FOLDER_ID": "drive-boards",
    "LLM_PROVIDER": "openai",
    "LLM_API_KEY": "llm-secret",
    "LLM_MODEL_TERA": "tera-model",
    "LLM_MODEL_SOL": "sol-model",
    "LLM_PROJECT_ID": "proj-1",
    "TTS_WORKSPACE": "voice-workspace",
    "APPROVED_DESTINATIONS": "openai/proj-1, elevenlabs/voice-workspace",
    "REELFORGE_DATA_DIR": "data",
}
# 그래프를 켜야만 생기는 주소. 화면이 아직 부르지 않는 것도 있다
GRAPH_ROUTES = [
    ("GET", "/admin/til-adoptions"),
    ("GET", "/admin/til-adoptions/run-1/texts"),
    ("POST", "/admin/til-adoptions/run-1"),
    ("GET", "/admin/selections"),
    ("GET", "/admin/selections/run-1/storyboards"),
    ("POST", "/admin/selections/run-1"),
    ("GET", "/reviews"),
    ("GET", "/reviews/run-1/video"),
    ("POST", "/reviews/run-1"),
    ("GET", "/admin/confirmations"),
    ("POST", "/admin/confirmations/run-1"),
    ("GET", "/admin/recovery/run-1"),
    ("POST", "/admin/recovery/run-1/verify-publication"),
    ("GET", "/admin/publications/unresolved"),
    ("GET", "/admin/publications/schedule"),
    ("GET", "/admin/schedule"),
    ("PUT", "/admin/schedule"),
]


@pytest.fixture
def ready(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """설정을 모두 채운다. .env에 적은 실제 값은 쓰지 않는다. 시험용 DB가 있으면 그것만 둔다."""
    for name, value in REQUIRED.items():
        if name != "DATABASE_URL" or "CI" not in os.environ:
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("REELFORGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("REELFORGE_GRAPH_ENABLED", "true")
    for name in (
        "REELFORGE_PROMPT_LABEL",
        "REELFORGE_VIDEO_CLEANUP_ENABLED",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path / "data"


@pytest.fixture
def outside_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """DB나 외부로 나가려는 연결을 막고 센다."""
    calls: list[str] = []

    def refuse(name: str) -> Any:
        def call(*_: object, **__: object) -> None:
            calls.append(name)
            raise AssertionError(f"연결하면 안 된다: {name}")

        return call

    real_connect, real_pair = socket.socket.connect, socket.socketpair

    def pair(*args: Any, **options: Any) -> Any:
        # Windows의 asyncio는 자기 자신에게 connect해서 이벤트 루프를 만든다
        with monkeypatch.context() as patch:
            patch.setattr(socket.socket, "connect", real_connect)
            return real_pair(*args, **options)

    monkeypatch.setattr(socket, "socketpair", pair)
    monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
    monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))
    monkeypatch.setattr(psycopg.Connection, "connect", refuse("psycopg"))
    return calls


def _run_main(monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """서버를 실제로 열지 않고 main이 켜려는 앱을 돌려준다."""
    started: list[FastAPI] = []
    monkeypatch.setattr(server, "setup_logging", lambda: None)
    monkeypatch.setattr("uvicorn.run", lambda app, **_: started.append(app))
    server.main()
    (app,) = started
    return app


def _exists(app: FastAPI, method: str, path: str) -> bool:
    # 켜는 순간(lifespan)은 지나지 않아 스케줄러도 DB도 쓰지 않는다. 있는 주소는 로그인에서 막힌다
    client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    return client.request(method, path).status_code not in (404, 405)


@pytest.mark.parametrize("value", ["", "false"])
def test_graph_stays_off_by_default(
    monkeypatch: pytest.MonkeyPatch, outside_calls: list[str], value: str
) -> None:
    monkeypatch.setenv("REELFORGE_GRAPH_ENABLED", value)
    app = _run_main(monkeypatch)
    assert app is server.app
    assert [route for route in GRAPH_ROUTES if _exists(app, *route)] == []
    assert outside_calls == []


def test_unclear_switch_stops_instead_of_staying_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REELFORGE_GRAPH_ENABLED", "ture")
    with pytest.raises(FatalError, match="REELFORGE_GRAPH_ENABLED"):
        _run_main(monkeypatch)


def test_graph_app_has_every_route_without_calling_outside(
    ready: Path, monkeypatch: pytest.MonkeyPatch, outside_calls: list[str]
) -> None:
    app = _run_main(monkeypatch)
    assert [route for route in GRAPH_ROUTES if not _exists(app, *route)] == []
    assert outside_calls == []


def test_every_address_in_the_screens_is_registered(ready: Path) -> None:
    """화면 코드에 적힌 주소의 고정된 앞부분만 본다. 화면을 어떻게 짜든 깨지지 않는다."""
    texts = "".join(file.read_text(encoding="utf-8") for file in WEB.glob("*.tsx"))
    found = set(re.findall(r"""["`](/(?:admin|auth|reviews|uploads)\b[\w/-]*)""", texts))
    # 찾는 방법이 틀려 빈 목록을 확인하고 통과하지 않게 한다
    assert found >= {"/admin/til-adoptions", "/admin/selections", "/reviews", "/auth/google"}
    routes = graph_server.graph_app_from_env().openapi()["paths"]
    assert sorted(path for path in found if not any(r.startswith(path) for r in routes)) == []


def _stopped(outside_calls: list[str]) -> str:
    with pytest.raises(FatalError) as caught:
        graph_server.graph_app_from_env()
    assert outside_calls == []
    message = str(caught.value)
    # 값은 어느 것도 나오지 않는다. 설정 이름에 들어 있는 글자는 빼고 본다
    assert [v for v in REQUIRED.values() if v in message] == []
    return message


@pytest.mark.parametrize("value", ["", " "])
@pytest.mark.parametrize("missing", REQUIRED)
def test_missing_setting_stops_the_start(
    ready: Path,
    monkeypatch: pytest.MonkeyPatch,
    outside_calls: list[str],
    missing: str,
    value: str,
) -> None:
    monkeypatch.setenv(missing, value)
    assert missing in _stopped(outside_calls)


def test_all_missing_settings_are_listed_at_once(
    ready: Path, monkeypatch: pytest.MonkeyPatch, outside_calls: list[str]
) -> None:
    for name in REQUIRED:
        monkeypatch.setenv(name, "")
    message = _stopped(outside_calls)
    assert [name for name in REQUIRED if name not in message] == []


def test_prompt_label_needs_langfuse_settings(
    ready: Path, monkeypatch: pytest.MonkeyPatch, outside_calls: list[str]
) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "production")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "")
    assert "LANGFUSE_PUBLIC_KEY" in _stopped(outside_calls)


@pytest.mark.parametrize(
    ("destinations", "expected"),
    [
        ("openai/proj-1", "승인되지 않은"),  # 음성이 빠졌다
        ("elevenlabs/voice-workspace", "승인되지 않은"),  # AI가 빠졌다
        ("openai/other,elevenlabs/voice-workspace", "승인되지 않은"),
        ("openai,elevenlabs/voice-workspace", "APPROVED_DESTINATIONS"),
        ("openai/,elevenlabs/voice-workspace", "APPROVED_DESTINATIONS"),
    ],
)
def test_only_destinations_a_person_wrote_are_allowed(
    ready: Path,
    monkeypatch: pytest.MonkeyPatch,
    outside_calls: list[str],
    destinations: str,
    expected: str,
) -> None:
    monkeypatch.setenv("APPROVED_DESTINATIONS", destinations)
    message = _stopped(outside_calls)
    assert expected in message and destinations not in message


def test_writer_and_evaluator_must_be_different_models(
    ready: Path, monkeypatch: pytest.MonkeyPatch, outside_calls: list[str]
) -> None:
    monkeypatch.setenv("LLM_MODEL_SOL", REQUIRED["LLM_MODEL_TERA"])
    _stopped(outside_calls)


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> list[GraphAppConfig]:
    """앱을 조립할 때 넘긴 것을 모은다."""
    configs: list[GraphAppConfig] = []

    def keep(config: GraphAppConfig) -> FastAPI:
        configs.append(config)
        return create_graph_app(config)

    monkeypatch.setattr(graph_server, "create_graph_app", keep)
    return configs


def test_config_rev_follows_settings_but_not_secrets(
    ready: Path, monkeypatch: pytest.MonkeyPatch, wired: list[GraphAppConfig]
) -> None:
    def rev() -> str:
        graph_server.graph_app_from_env()
        runner = wired[-1].scheduled_run
        assert isinstance(runner, TopicDiscoveryRunner)
        return runner.config_rev

    first = rev()
    assert rev() == first
    secrets = ("LLM_API_KEY", "TTS_API_KEY", "BUFFER_API_KEY", "DATABASE_URL")
    for name in secrets:  # 키만 바꾸면 기다리던 실행을 그대로 잇는다
        monkeypatch.setenv(name, "rotated")
    assert rev() == first
    seen = {first}
    for name, value in (
        ("LLM_MODEL_TERA", "new-model"),
        ("TTS_VOICE_ID_A", "newVoice"),
        ("DRIVE_STORYBOARDS_FOLDER_ID", "new-folder"),
        ("APPROVED_DESTINATIONS", f"{REQUIRED['APPROVED_DESTINATIONS']},openai/more"),
    ):
        monkeypatch.setenv(name, value)
        seen.add(rev())
    for name in ("REELFORGE_PROMPT_LABEL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.setenv(name, "staging")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://langfuse.example.org")
    seen.add(rev())
    assert len(seen) == 6


def test_config_rev_follows_the_prompt_source(
    ready: Path, monkeypatch: pytest.MonkeyPatch, wired: list[GraphAppConfig]
) -> None:
    """라벨이 같아도 다른 저장소의 프롬프트로 기다리던 실행을 잇지 않는다."""

    def rev(url: str, public_key: str, secret_key: str) -> str:
        monkeypatch.setenv("LANGFUSE_BASE_URL", url)
        monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", public_key)
        monkeypatch.setenv("LANGFUSE_SECRET_KEY", secret_key)
        graph_server.graph_app_from_env()
        runner = wired[-1].scheduled_run
        assert isinstance(runner, TopicDiscoveryRunner)
        return runner.config_rev

    url = "https://langfuse.example.org"
    # 라벨이 없으면 Langfuse를 쓰지 않는다
    assert rev(url, "pk-1", "sk") == rev("https://other.example.org", "pk-2", "sk")
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "production")
    first = rev(url, "pk-1", "sk")
    assert rev(f"{url}/", "pk-1", "rotated") == first  # 같은 저장소의 비밀 키만 바꿨다
    assert len({first, rev("https://other.example.org", "pk-1", "sk"), rev(url, "pk-2", "sk")}) == 3


@pytest.mark.parametrize("bad_value", ["TRUE", "False", "yes", "ture", "1"])
def test_video_cleanup_switch_rejects_unclear_values(
    ready: Path,
    monkeypatch: pytest.MonkeyPatch,
    outside_calls: list[str],
    bad_value: str,
) -> None:
    monkeypatch.setenv("REELFORGE_VIDEO_CLEANUP_ENABLED", bad_value)
    assert "REELFORGE_VIDEO_CLEANUP_ENABLED" in _stopped(outside_calls)


def test_config_rev_tracks_video_cleanup_enabled(
    ready: Path, monkeypatch: pytest.MonkeyPatch, wired: list[GraphAppConfig]
) -> None:
    def rev(value: str) -> str:
        monkeypatch.setenv("REELFORGE_VIDEO_CLEANUP_ENABLED", value)
        graph_server.graph_app_from_env()
        runner = wired[-1].scheduled_run
        assert isinstance(runner, TopicDiscoveryRunner)
        return runner.config_rev

    previous_settings = {
        name: os.getenv(name) or "" for name in (*graph_server.SETTINGS, graph_server.PROMPT_LABEL)
    }
    previous_rev = sha256(json.dumps(previous_settings, sort_keys=True).encode()).hexdigest()[:16]
    unset_rev = rev("")
    assert unset_rev == previous_rev
    assert rev("false") == unset_rev
    enabled_rev = rev("true")
    assert enabled_rev != unset_rev

    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph
    from typing_extensions import TypedDict

    from reelforge import runs

    class Saved(TypedDict):
        run_id: str
        config_rev: str
        resumed: bool

    builder = StateGraph(Saved)
    builder.add_node("resume", lambda state: {"resumed": True})
    builder.add_edge(START, "resume")
    builder.add_edge("resume", END)
    saver = InMemorySaver()
    old = builder.compile(checkpointer=saver).with_config(
        {"metadata": {"config_rev": previous_rev}}
    )
    config: RunnableConfig = {"configurable": {"thread_id": "old-run"}}
    old.update_state(config, {"run_id": "old-run", "config_rev": previous_rev}, as_node=START)
    new = builder.compile(checkpointer=saver).with_config({"metadata": {"config_rev": unset_rev}})
    assert runs._saved(cast(runs.Graph, new), config, "old-run").next == ("resume",)
    enabled = builder.compile(checkpointer=saver).with_config(
        {"metadata": {"config_rev": enabled_rev}}
    )
    with pytest.raises(FatalError, match="설정 버전"):
        runs._saved(cast(runs.Graph, enabled), config, "old-run")
    assert new.invoke(None, config)["resumed"] is True


@pytest.fixture
def owner(studio: Studio, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """올린 원문을 대주제에 연결하고, 올린 사람이 관리자로 로그인하게 한다."""
    name = studio.run_id
    topic_id = studio.world.first["topic_id"]
    with connect() as conn:
        before_discovery = conn.execute(
            "select completed_change_id, updated_at"
            " from learning_topic_discoveries where topic_id = %s",
            (topic_id,),
        ).fetchone()
    link(studio.world)
    with connect() as conn:
        conn.execute("update users set name = %s where user_id = %s", (f"작성자{name}", name))
    admin = users.User(name, f"{name}@example.com", "ADMIN", None, "관리자")
    monkeypatch.setattr(users, "find", {"token": admin}.get)
    yield name
    with connect() as conn:
        conn.execute(
            "delete from learning_topic_runs where topic_id = %s and run_id = %s",
            (topic_id, name),
        )
        conn.execute("delete from learning_topic_discoveries where topic_id = %s", (topic_id,))
        if before_discovery is not None:
            conn.execute(
                "insert into learning_topic_discoveries"
                " (topic_id, completed_change_id, updated_at) values (%s, %s, %s)",
                (topic_id, *before_discovery),
            )


@pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
def test_schedule_and_every_answer_use_the_same_graph(
    ready: Path,
    studio: Studio,
    owner: str,
    wired: list[GraphAppConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """스케줄이 찾은 질문을 시작하고, 화면의 API만으로 H00, H01, H02에 답해 예약까지 간다."""
    outside, w = studio.outside, studio.world

    def generate(self: LangChainGenerator, prompt: str, scope: object = None) -> str:
        data = json.loads(prompt.split(INPUT_MARKER, 1)[1])
        if "storyboard" in data:  # 셋 다 90점이라 관리자가 골라야 한다
            tied = replace(outside, winner=data["storyboard"]["speaker_id"])
            return str(Judge(tied).generate(prompt))
        if "persona" in data:
            return str(outside.generate(prompt))
        return str((w.evaluator if "items" in data else w.author).generate(prompt))

    monkeypatch.setattr(LangChainGenerator, "generate", generate)
    monkeypatch.setattr(LangChainGenerator, "generate_traced", generate)

    def refuse_provider(*_: object, **__: object) -> str:
        raise AssertionError("그래프 서버 시험에서 실제 모델을 호출하면 안 됩니다.")

    monkeypatch.setattr(LangChainGenerator, "_generate", refuse_provider)
    monkeypatch.setattr(graph_server, "DriveFiles", lambda: w.files)
    monkeypatch.setattr(graph_server, "SlackNotifier", Silent)
    monkeypatch.setattr(graph_server, "services_from_env", lambda **_: _services(outside))
    # 켤 때 실제 시각의 자동 실행이 끼어들지 않게 한다
    monkeypatch.setattr(settings, "read", lambda key: "0 0 1 1 *")
    app = graph_server.graph_app_from_env()

    scheduled = wired[-1].scheduled_run
    assert isinstance(scheduled, TopicDiscoveryRunner)
    # 시험이 지울 수 있게 실행 ID만 정해 둔다
    outcomes = replace(scheduled, new_run_id=lambda *_: owner)().outcomes
    (started,) = [each for each in outcomes if each.topic_id == studio.world.first["topic_id"]]
    assert (started.status, started.run_status, started.run_id) == ("STARTED", "HELD", owner)

    with TestClient(app, base_url=ORIGIN, cookies={COOKIE: "token"}) as client:

        def waiting(path: str) -> dict[str, Any]:
            rows: list[dict[str, Any]] = client.get(path).json()
            return next(row for row in rows if row["run_id"] == owner)

        def settled(path: str) -> dict[str, Any]:
            """답을 보낸 뒤 뒤에서 도는 일이 끝날 때까지 기다린다."""
            for _ in range(300):
                found: dict[str, Any] = client.get(f"{path}/{owner}").json()
                if not found["working"]:
                    return found
                time.sleep(0.1)
            raise AssertionError("실행이 끝나지 않는다")

        adoptions = f"/admin/til-adoptions/{owner}"
        texts = client.get(f"{adoptions}/texts")
        assert texts.status_code == 200 and texts.json()["originals"]
        asked = waiting("/admin/til-adoptions")["request_id"]
        assert texts.json()["request_id"] == asked
        body = {"request_id": asked, "decision": "approve"}
        adopted = client.post(adoptions, json=body)
        assert adopted.status_code == 200
        result = adopted.json()
        if result.get("run_status") == "DRAFT":
            assert result.keys() == {"run_status", "adoption_saved", "working"}
            assert result["adoption_saved"] is True
            assert result["working"] is True
            # 채택이 먼저 저장된 경우에도 같은 실행에서 콘티 선택까지 끝나야 한다.
            assert settled("/admin/selections")["status"] == "PENDING_SELECT"
        else:
            assert result == {"run_status": "PENDING_SELECT"}

        asked = waiting("/admin/selections")["request"]["request_id"]
        boards = client.get(
            f"/admin/selections/{owner}/storyboards", params={"request_id": asked}
        ).json()
        assert len(boards) == 3 and all(each["board"] for each in boards)
        body = {"request_id": asked, "decision": "select", "selected_id": boards[0]["key"]}
        assert client.post(f"/admin/selections/{owner}", json=body).status_code == 200
        assert settled("/reviews")["status"] == "PENDING_APPROVAL"

        asked = waiting("/reviews")["request"]["request_id"]
        video = client.get(f"/reviews/{owner}/video", params={"request_id": asked})
        assert video.content == owner.encode()
        body = {"request_id": asked, "decision": "approve", "publish_at": _soon()}
        assert client.post(f"/reviews/{owner}", json=body).status_code == 200
        assert settled("/reviews")["status"] == "SCHEDULED"
        assert len(outside.booked) == 1
        for path in ("/admin/confirmations", "/admin/publications/unresolved"):
            assert client.get(path).json() == []


def test_server_published_notice(
    ready: Path, wired: list[GraphAppConfig], monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import nullcontext
    from unittest.mock import Mock

    from test_notices import REEL, gives, stopped  # type: ignore[import-not-found]

    from adapters import run_records, videos
    from reelforge import runs
    from reelforge.runs import NoticeBuild

    graph_server.graph_app_from_env()
    build = wired[-1].build
    assert isinstance(build, NoticeBuild)
    run = stopped(
        answers=1,
        V01=gives(
            publication="PUBLISHED",
            permalink=REEL,
            approval_digest="approved",
            buffer_post_id="post",
            channel_id="channel",
        ),
    )
    monkeypatch.setattr(runs, "open_run", lambda _: nullcontext(None))
    monkeypatch.setattr(run_records, "set_status", Mock())
    monkeypatch.setattr(run_records, "claim_notice", Mock(return_value=True))
    monkeypatch.setattr(runs, "_record_answers", Mock())
    monkeypatch.setattr(runs, "_record_review", Mock())
    notifier = Mock()
    local = NoticeBuild(lambda _: run.app, build.check)
    runs.proceed("run-1", local, notifier)
    notifier.send.assert_called_once()
    assert REEL not in notifier.send.call_args.args[0]

    reviewed = Mock()
    monkeypatch.setattr(graph_server, "_reviewed", reviewed)
    monkeypatch.setattr(
        videos,
        "publication",
        lambda _: videos.Publication("run-1", "approved", "PUBLISHED", "post", permalink=REEL),
    )
    sharing = Mock(side_effect=[True, False])
    monkeypatch.setattr(graph_server, "confirm_current_til_sharing", sharing)
    check = graph_server.PublicationSharing(
        lambda state: Mock(sha256=state["til_sha256"]), lambda post: post
    )
    local = NoticeBuild(lambda _: run.app, check)
    for allowed in (True, False):
        runs.proceed("run-1", local, notifier)
        assert (REEL in notifier.send.call_args.args[0]) == allowed
    assert sharing.call_count == 2
    monkeypatch.setattr(
        videos,
        "publication",
        lambda _: videos.Publication("run-1", "previous", "PUBLISHED", "post", permalink=REEL),
    )
    runs.proceed("run-1", local, notifier)
    assert REEL not in notifier.send.call_args.args[0]
    assert sharing.call_count == 2

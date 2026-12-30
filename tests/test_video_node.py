"""M02와 M03. 음성은 M01이 가짜 음성으로 만든 것이고, 그리는 일만 흉내 낸다."""

import json
import logging
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest
from pydantic import ValidationError
from test_graph import TIL_SHA256, Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_runs import QUIET, first, on_db, reviewable  # type: ignore[import-not-found]
from test_voice_node import (  # type: ignore[import-not-found]
    LINES,
    NAME,
    World,
    _not_producible,
    _reevaluated,
    board,
    sound,
    state,
)

from adapters import migrate, video, videos
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.video import Video, make_timeline
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.speech import Speech
from reelforge import runs, video_node
from reelforge.contracts.documents import DocumentRef
from reelforge.contracts.publication import PublicationRequest
from reelforge.contracts.video import RenderOutput, TimelineOutput, VoiceOutput
from reelforge.state import State
from reelforge.storyboard_node import AdoptedTil
from reelforge.video_node import RenderNode, TimelineNode

ORIGINAL_ADD = videos.add_video
KEY = f"{NAME}@1"
TIL = AdoptedTil(
    DocumentRef(document_id="TIL-DOC-001", version=1),
    TIL_SHA256,
    "컨테이너를 지우면 파일은 어떻게 되나?",
    "답",
    "화면",
    (),
)


class Studio:
    """M01부터 M03까지. rendered에는 make_video가 받은 값이 남는다."""

    def __init__(self, folder: Path) -> None:
        self.world = World(folder)
        self.til = TIL
        self.rendered: list[dict[str, Any]] = []
        self.while_rendering: Callable[[], None] = lambda: None
        node = self.world.node
        self.timeline = TimelineNode(
            can_produce=node.can_produce,
            reevaluated=node.reevaluated,
            store=node.store,
            find_body=node.find_body,
            load_til=lambda s: self.til,
        )
        self.render = RenderNode(
            can_produce=node.can_produce,
            reevaluated=node.reevaluated,
            check_channel=lambda: "channel-1",
            folder=folder,
        )

    def make_video(
        self, timeline: dict[str, Any], audio: list[Path], run_id: str, version: int, folder: Path
    ) -> Video:
        self.rendered.append(
            {"timeline": timeline, "audio": audio, "version": version, "folder": folder / run_id}
        )
        self.while_rendering()
        return Video(folder / run_id / f"video-v{version:03}.mp4", f"{version:064x}")

    def spoken(self, **changed: Any) -> State:
        """M01까지 마친 상태."""
        s = state(normalized_ref=TIL.ref.key, til_sha256=TIL_SHA256, **changed)
        return cast(State, {**s, **self.world.node(s)})

    def timed(self) -> State:
        """M02까지 마친 상태."""
        s = self.spoken()
        return cast(State, {**s, **self.timeline(s)})


@pytest.fixture
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Studio:
    def channel() -> str:
        return "channel-1"

    monkeypatch.setattr(video_node, "publishing_channel", channel)
    made = Studio(tmp_path / "videos")
    speak = made.world.speak

    def slow_speech(text: str, voice_id: str) -> Speech:
        """짧은 시험 대사를 늘려 실제 M03 제작 길이에 맞춘다."""
        speech: Speech = speak(text, voice_id)
        return replace(
            speech,
            wav=sound(len(made.world.spoken), speech.duration * 7),
            duration=speech.duration * 7,
            starts=[t * 7 for t in speech.starts],
            ends=[t * 7 for t in speech.ends],
        )

    monkeypatch.setattr(made.world, "speak", slow_speech)
    monkeypatch.setattr(videos, "add_video", lambda video: None)
    monkeypatch.setattr(video_node, "make_video", made.make_video)
    return made


def test_timeline_is_written_next_to_the_voice(
    studio: Studio, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(logging.INFO, logger="adapters.video")
    s = studio.spoken()
    update = studio.timeline(s)

    (name,) = update["visual_refs"]
    path = Path(name)
    timeline = json.loads(path.read_bytes())
    assert path.parent == Path(s["timings_ref"]).parent
    assert path.name == f"timeline-{sha256(path.read_bytes()).hexdigest()}.json"
    assert (timeline["speaker"], timeline["background"]) == ("ieum", "warehouse")
    assert [scene["captions"][0]["text"] for scene in timeline["scenes"]] == [
        " ".join(line.split()) for line in LINES
    ]
    assert update["caption"] == studio.world.body["caption"]
    (measurement,) = capsys.readouterr().err.splitlines()
    assert re.fullmatch(r"video_stage stage=timeline duration_ms=\d+ error_kind=none", measurement)
    assert studio.timeline(s) == update  # 멈췄다 다시 돌아도 같은 파일이다


def test_video_gets_the_timeline_and_voice_of_this_run(studio: Studio) -> None:
    s = studio.timed()
    update = studio.render(s)

    (given,) = studio.rendered
    assert given["timeline"] == json.loads(Path(s["visual_refs"][0]).read_bytes())
    assert given["audio"] == [Path(name) for name in s["audio_refs"]]
    assert given["folder"] == studio.world.node.folder / "run-1"
    assert update == {
        "video_id": "run-1-video",
        "video_version": 1,
        "preview_ref": str(given["folder"] / "video-v001.mp4"),
        "preview_sha256": f"{1:064x}",
        "qc": True,
        "channel_id": "channel-1",
        "publish_at": "",
    }


def test_node_observer_preserves_original_render_error(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[tuple[str, str, float | None]] = []
    original = RetryableError("synthetic private render detail")
    attempts = 0

    def observe(stage: str, outcome: str, duration: float | None) -> None:
        seen.append((stage, outcome, duration))
        raise RuntimeError("synthetic private observer detail")

    def fail_render(*args: object) -> None:
        nonlocal attempts
        attempts += 1
        raise original

    timeline = replace(studio.timeline, media_observer=observe)
    render = replace(studio.render, media_observer=observe)
    monkeypatch.setattr(video_node, "make_video", video.make_video)
    monkeypatch.setattr(video, "_render", fail_render)
    spoken = studio.spoken()
    timed = cast(State, {**spoken, **timeline(spoken)})
    with pytest.raises(RetryableError) as raised:
        render(timed)
    assert raised.value is original
    assert attempts == 1
    assert [(stage, outcome) for stage, outcome, _ in seen] == [
        ("timeline", "none"),
        ("remotion", "retryable"),
    ]
    assert all(duration is not None and duration >= 0 for _, _, duration in seen)
    assert "synthetic private" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "til",
    [
        replace(TIL, sha256="0" * 64),
        replace(TIL, ref=DocumentRef(document_id="TIL-DOC-001", version=2)),
    ],
)
def test_background_is_not_chosen_from_another_til(studio: Studio, til: AdoptedTil) -> None:
    studio.til = til
    with pytest.raises(ManualRequiredError, match="채택한 정제본이 아닙니다"):
        studio.timeline(studio.spoken())


def _no_row(world: World) -> None:
    world.row = None


def _not_clear(world: World) -> None:
    world.row = replace(world.row, release="BLOCK")


@pytest.mark.parametrize("change", [_no_row, _not_clear])
def test_storyboard_that_cannot_be_used_is_refused(
    studio: Studio, change: Callable[[World], None]
) -> None:
    s = studio.spoken()
    change(studio.world)
    with pytest.raises(ManualRequiredError, match="콘티 원문이 없습니다"):
        studio.timeline(s)


def test_missing_storyboard_body_is_refused(studio: Studio) -> None:
    s = studio.spoken()
    node = replace(studio.timeline, find_body=lambda row: None)
    with pytest.raises(ManualRequiredError, match="콘티 원문이 없습니다"):
        node(s)


def test_storyboard_changed_after_the_voice_is_refused(studio: Studio) -> None:
    s = studio.spoken()
    studio.world.body = board(("다른 대사", "둘째 장면", "셋째"))
    with pytest.raises(FatalError, match="이 콘티로 만든 것이 아닙니다"):
        studio.timeline(s)


@pytest.mark.parametrize(
    ("name", "error"), [("timings_ref", "음성 시간표가"), ("visual_refs", "영상 시간표가")]
)
def test_changed_file_is_not_rendered(studio: Studio, name: str, error: str) -> None:
    s = cast(dict[str, Any], studio.timed())
    path = Path(s[name][0] if name == "visual_refs" else s[name])
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(FatalError, match=f"{error} 만든 뒤에 바뀌었습니다"):
        studio.render(cast(State, s))
    assert studio.rendered == []


@pytest.mark.parametrize(
    "other", [{"candidate_id": "run-1-suseong"}, {"version": 2}, {"timings_sha256": "0" * 64}]
)
def test_timeline_of_another_storyboard_is_not_rendered(
    studio: Studio, other: dict[str, Any]
) -> None:
    """음성이 같고 파일도 멀쩡하지만 다른 콘티로 만든 시간표."""
    s = studio.timed()
    path = Path(s["visual_refs"][0])
    content = json.dumps(json.loads(path.read_bytes()) | other).encode()
    path = path.with_name(f"timeline-{sha256(content).hexdigest()}.json")
    path.write_bytes(content)
    with pytest.raises(FatalError, match="지금 고른 콘티로 만든 것이 아닙니다"):
        studio.render(cast(State, {**s, "visual_refs": [str(path)]}))
    assert studio.rendered == []


@pytest.mark.parametrize(("node", "name"), [("timeline", "timings_ref"), ("render", "visual_refs")])
def test_missing_file_of_the_step_before_stops(studio: Studio, node: str, name: str) -> None:
    s = cast(dict[str, Any], studio.timed())
    path = Path(s[name][0] if name == "visual_refs" else s[name])
    path.unlink()
    with pytest.raises(FatalError, match=f"파일이 없습니다: {path.name}"):
        getattr(studio, node)(s)
    assert studio.rendered == []


@pytest.mark.parametrize("stop", [_not_producible, _reevaluated])
@pytest.mark.parametrize("node", ["timeline", "render"])
def test_production_is_checked_again_when_resumed(
    studio: Studio, stop: Callable[[World], None], node: str
) -> None:
    s = studio.timed()
    stop(studio.world)
    with pytest.raises(ManualRequiredError, match="제작 조건"):
        getattr(studio, node)(s)
    assert studio.rendered == []


@pytest.mark.parametrize("stop", [_not_producible, _reevaluated])
def test_video_is_not_handed_over_if_production_stopped_while_rendering(
    studio: Studio, stop: Callable[[World], None]
) -> None:
    s = studio.timed()
    studio.while_rendering = lambda: stop(studio.world)
    with pytest.raises(ManualRequiredError, match="제작 조건"):
        studio.render(s)


def graph(studio: Studio) -> Run:
    row = state()["results"][KEY]

    def evaluate(s: State) -> Any:
        others = {k: {**row, "candidate_id": k[:-2], "score": 50} for k in s["expected"]}
        return {"results": {**others, KEY: row}}

    return Run(
        P04=lambda s: {
            "phase": "GENERAL",
            "expected": [KEY, "b@1", "c@1"],
            "candidates": {KEY: "file-1"},
        },
        E01=evaluate,
        **video_node.video_nodes(studio.world.node, load_til=lambda s: studio.til),
    )


@pytest.mark.parametrize("frames", [1349, 1350, 2700, 2701])
def test_production_duration_includes_pauses(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, frames: int
) -> None:
    def timed_board(*args: Any, **kwargs: Any) -> dict[str, Any]:
        timeline = make_timeline(*args, **kwargs)
        first, *rest = timeline["scenes"]
        first["frames"] = frames - sum(scene["frames"] for scene in rest)
        return timeline

    monkeypatch.setattr(video_node, "make_timeline", timed_board)
    run = graph(studio)
    if frames in (1350, 2700):
        assert run.start().waiting["stage"] == "H02"
        assert len(studio.rendered) == 1
    else:
        with pytest.raises(FatalError, match="45~90초"):
            run.start()
        assert studio.rendered == []
        assert "preview_ref" not in run.state
        assert "H02" not in run.calls


def test_graph_goes_from_storyboard_to_approval(studio: Studio) -> None:
    """실제 그래프의 M01, M02, M03 자리에 넣는다. 다시 만들면 음성은 옮겨 쓴다."""
    run = graph(studio).start()
    assert run.waiting["stage"] == "H02"
    assert (run.waiting["caption"], run.waiting["channel_id"]) == ("설명", "channel-1")

    # 재평가해도 영상만 다시 만들 때는 같은 콘티를 쓴다
    _reevaluated(studio.world)
    run.resume(run.answer(decision="redo_video", feedback="다시"))
    assert [given["version"] for given in studio.rendered] == [1, 2]
    assert "voice-v002" in str(studio.rendered[1]["audio"][0])
    assert "voice-v002" in run.state["visual_refs"][0]

    # 게시 시각은 승인하는 사람이 정해야 한다
    assert run.waiting["publish_at_passed"] is True
    run.approve()
    assert "게시 시각" in run.waiting["error"]
    later = (datetime.now(UTC) + timedelta(days=1)).replace(microsecond=0).isoformat()
    run.resume(run.answer(decision="approve", role="USER", publish_at=later))
    assert (run.state["publish_at"], run.state["video_version"]) == (later, 2)
    assert run.state["publication"] == "PUBLISHED"
    s = run.state
    request = PublicationRequest(
        run_id=s["run_id"],
        video_id=s["video_id"],
        video_version=s["video_version"],
        video_sha256=s["preview_sha256"],
        caption=s["caption"],
        channel_id=s["channel_id"],
        publish_at=s["publish_at"],
    )
    assert request.digest() == s["approval_digest"]


@pytest.mark.skipif("CI" not in os.environ, reason="격리 PostgreSQL 필요")
@pytest.mark.parametrize("failure", ["committed", "rollback", "changed", "conflict", "unreadable"])
def test_video_commit_boundary(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, made_runs: list[str], failure: str
) -> None:
    migrate.run()
    run_id = "run-1"
    made_runs.append(run_id)
    build = on_db(graph(studio))
    original_exit = psycopg.Transaction.__exit__
    pending: Any = None

    def lose_response(tx: Any, *args: Any) -> Any:
        nonlocal pending
        result = original_exit(tx, *args)
        if pending is tx.connection:
            pending = None
            if failure == "changed":
                path.write_bytes(b"changed")
            raise psycopg.OperationalError("commit response lost")
        return result

    @contextmanager
    def save() -> Iterator[Any]:
        nonlocal pending
        with connect() as conn:
            yield conn
            if failure == "rollback":
                raise psycopg.OperationalError("before commit")
            if failure in ("committed", "changed", "unreadable"):
                pending = conn

    path = studio.world.node.folder / run_id / "video-v001.mp4"
    content = b"mock mp4"
    digest = sha256(content).hexdigest()

    def render(*args: Any) -> Video:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return Video(path, digest)

    monkeypatch.setattr(video_node, "make_video", render)

    def record(video: videos.Video) -> None:
        with monkeypatch.context() as patch:
            patch.setattr(psycopg.Transaction, "__exit__", lose_response)
            patch.setattr(videos, "connect", save)
            ORIGINAL_ADD(video)

    def unavailable(run_id: str) -> list[videos.Video]:
        raise RetryableError("재조회 실패")

    read = videos.videos
    if failure == "unreadable":
        monkeypatch.setattr(videos, "videos", unavailable)

    with reviewable(run_id):
        with connect() as conn:
            conn.execute(
                "insert into storyboard_candidates (candidate_id, run_id, speaker_id)"
                " values (%s,%s,%s)",
                (NAME, run_id, "ieum"),
            )
            conn.execute(
                "insert into storyboard_versions (candidate_id, version, content_sha256, status,"
                " til_version) values (%s,1,%s,'RESERVED','til@1')",
                (NAME, "c" * 64),
            )
        try:
            expected = videos.Video(run_id, "run-1-video", 1, NAME, 1, digest)
            if failure == "conflict":
                ORIGINAL_ADD(replace(expected, sha256="a" * 64))
            monkeypatch.setattr(videos, "add_video", record)
            if failure == "committed":
                snapshot = runs.start(first(run_id), build, QUIET)
                assert runs.proceed(run_id, build, QUIET).interrupts
            else:
                error = {
                    "changed": ManualRequiredError,
                    "unreadable": ManualRequiredError,
                    "conflict": FatalError,
                    "rollback": RetryableError,
                }[failure]
                with pytest.raises(error):
                    runs.start(first(run_id), build, QUIET)
                with open_run(run_id) as saver:
                    stopped = build(saver).get_state({"configurable": {"thread_id": run_id}})
                assert stopped.next == ("M03",) and not stopped.interrupts
                monkeypatch.setattr(videos, "videos", read)
                monkeypatch.setattr(videos, "add_video", ORIGINAL_ADD)
                if failure != "rollback":
                    with pytest.raises((FatalError, ManualRequiredError)):
                        runs.proceed(run_id, build, QUIET)
                    assert videos.videos(run_id) == [
                        replace(expected, sha256="a" * 64) if failure == "conflict" else expected
                    ]
                    return
                assert videos.videos(run_id) == []
                snapshot = runs.proceed(run_id, build, QUIET)
            assert snapshot.interrupts[0].value["stage"] == "H02"
            assert snapshot.values["preview_sha256"] == digest
            assert videos.videos(run_id) == [expected]
        finally:
            with open_run(run_id) as saver:
                saver.delete_thread(run_id)
            with connect() as conn:
                conn.execute("delete from videos where run_id = %s", (run_id,))
                conn.execute("delete from storyboard_versions where candidate_id = %s", (NAME,))
                conn.execute("delete from storyboard_candidates where candidate_id = %s", (NAME,))


def test_repeated_save_uses_the_same_version(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved: list[videos.Video] = []

    def record(video: videos.Video) -> None:
        saved.append(video)
        if len(saved) == 1:
            raise RetryableError("저장 전 실패")

    monkeypatch.setattr(videos, "add_video", record)
    run = graph(studio)
    with pytest.raises(RetryableError):
        run.start()
    stopped = run.app.get_state(run.config)
    assert (stopped.next, stopped.interrupts) == (("M03",), ())
    assert "preview_ref" not in run.state
    run.app.invoke(None, run.config)
    assert run.waiting["stage"] == "H02"
    s = run.state
    row = s["results"][s["selected_id"]]
    expected = videos.Video(
        s["run_id"], s["video_id"], 1, row["candidate_id"], row["revision"], s["preview_sha256"]
    )
    assert saved == [expected, expected]
    run.resume(run.answer(decision="redo_video", feedback="다시"))
    assert saved[2].version == 2
    assert saved[2].video_id == expected.video_id
    assert saved[2].sha256 == run.state["preview_sha256"]


def test_failed_render_does_not_reach_the_approval(studio: Studio) -> None:
    """영상을 그리지 못하거나 규격이 틀리면 make_video가 오류를 낸다. 이어서 돌리면 M03부터 한다."""

    def fail() -> None:
        raise RetryableError("영상이 정한 규격과 다릅니다.")

    studio.while_rendering = fail
    run = graph(studio)
    with pytest.raises(RetryableError):
        run.start()
    stopped = run.app.get_state(run.config)
    assert (stopped.next, stopped.interrupts) == (("M03",), ())
    assert "preview_ref" not in run.state

    studio.while_rendering = lambda: None
    run.app.invoke(None, run.config)
    assert run.waiting["stage"] == "H02"
    assert (run.calls.count("M01"), run.calls.count("M02")) == (1, 1)


def test_unconfirmed_channel_stops_before_render(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable() -> str:
        raise RetryableError("채널 확인 실패")

    monkeypatch.setattr(video_node, "publishing_channel", unavailable)
    run = graph(studio)
    with pytest.raises(RetryableError, match="채널 확인"):
        run.start()
    assert run.app.get_state(run.config).next == ("M03",)
    assert not studio.rendered
    assert not run.app.get_state(run.config).interrupts
    assert "preview_ref" not in run.state


def test_required_voice_and_timeline_fields(studio: Studio) -> None:
    spoken = studio.spoken()
    voice = {k: v for k, v in spoken.items() if k in VoiceOutput.model_fields}
    timeline = studio.timeline(spoken)
    change: dict[str, Any]
    for change in ({"audio_refs": []}, {"timings_ref": " "}, {"timings_sha256": "bad"}):
        with pytest.raises(ValidationError):
            VoiceOutput.model_validate({**voice, **change})
    for change in ({"visual_refs": []}, {"visual_refs": ["a", "b"]}, {"caption": ""}):
        with pytest.raises(ValidationError):
            TimelineOutput.model_validate({**timeline, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"video_version": 0},
        {"video_version": True},
        {"preview_sha256": "A" * 64},
        {"preview_ref": ""},
        {"qc": False},
        {"qc": 1},
        {"channel_id": " "},
        {"publish_at": "2030-01-01T00:00:00Z"},
        {"drive_file_id": "premature"},
    ],
)
def test_invalid_preview_is_rejected(studio: Studio, change: dict[str, Any]) -> None:
    preview = studio.render(studio.timed())
    with pytest.raises(ValidationError):
        RenderOutput.model_validate({**preview, **change})


def test_resumed_render_checks_both_previous_outputs(studio: Studio) -> None:
    s = studio.timed()
    for field in ("timings_ref", "audio_refs", "visual_refs", "caption"):
        broken = {k: v for k, v in s.items() if k != field}
        with pytest.raises(FatalError, match="전달 항목"):
            studio.render(cast(State, broken))
    assert not studio.rendered


def test_empty_publish_time_must_be_explicit_on_redo(studio: Studio) -> None:
    preview = studio.render(studio.timed())
    del preview["publish_at"]
    with pytest.raises(ValidationError):
        RenderOutput.model_validate(preview)


def test_channel_changed_during_render_blocks_review(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    channels = iter(["first", "changed"])
    monkeypatch.setattr(video_node, "publishing_channel", lambda: next(channels))
    run = graph(studio)
    with pytest.raises(ManualRequiredError, match="게시 채널"):
        run.start()
    assert len(studio.rendered) == 1
    assert "preview_ref" not in run.state
    assert not run.app.get_state(run.config).interrupts
    assert "B01" not in run.calls


class _Director:
    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.calls = 0

    def generate(self, prompt: str) -> str:
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _directions(update: dict[str, Any]) -> list[str]:
    timeline = json.loads(Path(update["visual_refs"][0]).read_bytes())
    return [scene["direction"]["place"] for scene in timeline["scenes"]]


def _staged(studio: Studio) -> str:
    one = {
        "place": "library",
        "props": [],
        "cues": [],
        "shots": [{"caption": 0, "size": "wide", "on": "all", "move": "still"}],
    }
    return json.dumps({"scenes": [one] * len(LINES)})


def test_ai_direction_is_asked_once_and_reused_when_the_step_runs_again(studio: Studio) -> None:
    director = _Director(_staged(studio))
    node = replace(studio.timeline, director=director, may_direct=lambda s: True)
    s = studio.spoken()

    first = node(s)

    assert set(_directions(first)) == {"library"}
    assert node(s) == first
    assert director.calls == 1


def test_a_failed_ai_call_does_not_stop_production(studio: Studio) -> None:
    director = _Director(RetryableError("끊김"))
    node = replace(studio.timeline, director=director, may_direct=lambda s: True)
    s = studio.spoken()

    assert _directions(node(s)) == _directions(studio.timeline(s))
    assert not list(Path(s["timings_ref"]).parent.glob("direction-*"))


def test_nothing_is_sent_when_the_storyboard_may_not_be_shared(studio: Studio) -> None:
    director = _Director()
    node = replace(studio.timeline, director=director, may_direct=lambda s: False)

    node(studio.spoken())

    assert director.calls == 0

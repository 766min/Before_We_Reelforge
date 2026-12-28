"""A01부터 F01까지 실제 노드를 runs로 돌린다. AI, Drive, Notion, 음성, 렌더링, Buffer만 가짜다."""

import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import StateSnapshot
from test_pipeline import Silent, World  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_pipeline import world as world
from test_storyboard_node import OUTPUT  # type: ignore[import-not-found]
from test_til_pipeline import (  # type: ignore[import-not-found]
    APPROVED,
    AUTHOR_DEST,
    DRAFTS_FOLDER,
    EVAL_DEST,
    MemoryFiles,
    ScriptedLLM,
)
from test_voice_node import sound  # type: ignore[import-not-found]

from adapters import resources, run_records, storyboards, videos
from adapters.db import connect
from adapters.video import Video
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.prompt import Prompt
from ports.publisher import PostResult
from ports.speech import Speech
from reelforge import video_node
from reelforge.contracts.publication import VideoRef
from reelforge.evaluation.domain import EvaluationFindings, StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, evaluate
from reelforge.graph import Update, run_status
from reelforge.pipeline import Services, production_build, scheduled_runner, services_from_env
from reelforge.runs import Build, answer, proceed, start
from reelforge.server import ORIGIN, create_app
from reelforge.state import State
from reelforge.storyboard_selection import StoryboardSelection
from reelforge.til_pipeline import ModelBinding, TilNodes, build_til_nodes
from reelforge.til_runner import TopicBatch, lookup_recorded_run, resume_recorded_run
from storyboard.generate import PERSONAS
from storyboard.pilot import PilotInput

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
VOICE_DEST = ("elevenlabs", "voice-workspace")
WRITER_DEST = ("openai", "storyboard-writer")
DESTINATIONS = APPROVED | {VOICE_DEST, WRITER_DEST}
SETTINGS = {
    "config_rev": "1",
    "expected_rubric": "v2",
    "expected_policy": "p1",
    "storyboards_folder_id": "drive-boards",
}
REEL = "https://www.instagram.com/reel/AbC123/"


class Files(MemoryFiles):  # type: ignore[misc]
    """정제본도 read_til로 읽게 한다. fails에 넣은 종류는 저장하다가 한 번 끊긴다."""

    fails: list[str] = []

    def read_til(self, file_id: str, expected_sha256: str, sharing: Any) -> str:
        if file_id not in self.docs:
            return str(super().read_til(file_id, expected_sha256, sharing))
        content = self.docs[file_id]["content"]
        assert (sha256(content).hexdigest(), sharing) == (expected_sha256, "ALLOWED")
        return str(content.decode())

    def save_document(self, content: bytes, digest: str, **place: Any) -> None:
        if place["folder_id"] == "drive-boards" and place["kind"] in self.fails:
            self.fails.remove(place["kind"])
            raise RetryableError("저장하다가 끊김")
        super().save_document(content, digest, **place)

    def boards(self, kind: str) -> int:
        return sum(
            doc["folder_id"] == "drive-boards" and doc["kind"] == kind for doc in self.docs.values()
        )


class Notion:
    """행을 표마다 쌓는다. fails에 넣은 일은 한 번 실패한다."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.rows: dict[str, list[dict[str, Any]]] = {"Storyboards": [], "Publications": []}
        self.fails: list[str] = []
        self.lock = Lock()

    def source_id(self, database: str) -> str:
        return f"source-{database}"

    def find(self, database: str, key: Any, *, source_id: str | None = None) -> Any:
        if database == "Documents":
            return dict(key) | {"Type": "NORMALIZED", "url": _url(f"til {key['Version']}")}
        if database == "Personas":
            return dict(key) | {"url": _url(key["Persona ID"])}
        with self.lock:
            found = [row for row in self.rows[database] if key.items() <= row.items()]
            if found and database == "Storyboards" and "find" in self.fails:
                self.fails.remove("find")
                return None
        return dict(found[0]) if found else None

    def create(
        self, database: str, values: Any, *, source_id: str | None = None, before_write: Any = None
    ) -> Any:
        if before_write:
            before_write()
        with self.lock:
            if "create" in self.fails:
                self.fails.remove("create")
                raise RetryableError("만들지 않고 거절함")
            rows = self.rows[database]
            row = dict(values) | {"url": _url(f"{self.run_id} {database} {len(rows)}")}
            rows.append(row)
        return dict(row)

    def set_publish_info(self, key: Any, values: Any, *, page_id: str) -> None:
        (row,) = self.rows["Publications"]
        for name, value in values.items():
            row[name] = value.isoformat() if isinstance(value, datetime) else value

    def set_status(self, database: str, key: Any, column: str, value: str, *, page_id: str) -> None:
        (row,) = self.rows[database]
        row[column] = value


def _url(name: str) -> str:
    return f"https://www.notion.so/{sha256(name.encode()).hexdigest()[:32]}"


@dataclass
class Outside:
    """제작과 게시가 부르는 바깥. 부른 것을 모두 남긴다."""

    run_id: str
    notion: Notion
    files: Any = None
    asked: dict[str, dict[str, Any]] = field(default_factory=dict)
    written: int = 0
    spoken: list[str] = field(default_factory=list)
    uploads: list[bytes] = field(default_factory=list)
    booked: list[datetime] = field(default_factory=list)
    post: PostResult = PostResult("SCHEDULED", None)
    lose_booking: bool = False
    winner: str = "ieum"
    narration: str = "컨테이너를 지우면 어떻게 될까요?"
    after_evaluation: Callable[[], None] = lambda: None
    while_speaking: Callable[[], None] = lambda: None
    model = "voice-model"

    # P04의 AI
    def generate(self, prompt: str) -> str:
        data = json.loads(prompt.partition("## 입력\n\n")[2])
        self.asked[data["persona"]["speaker_id"]] = data
        self.written += 1
        board = json.loads(OUTPUT)
        for scene in board["scenes"]:
            scene |= {
                "evidence_refs": [fact["ref"] for fact in data["sources"]],
                "narration": self.narration,
            }
        return json.dumps(board)

    # E01. 아직 실제 노드가 없어 진짜 평가 코드와 DB에 정해 둔 점수를 넣는다
    def evaluate(self, s: State) -> Update:
        found = {}
        for key in s["expected"]:
            if key in s.get("results", {}):
                continue
            candidate_id, _, version = key.rpartition("@")
            speaker = candidate_id.removeprefix(f"{s['run_id']}-")
            body = self.bodies[s["candidates"][key]]
            target = StoryboardIdentity(
                s["run_id"],
                candidate_id,
                int(version),
                s["normalized_ref"],
                body["persona_version"],
                body["template_version"],
                "v2",
                "p1",
            )
            packet = IndependentInput(
                target,
                PilotInput.model_validate(self.asked[speaker]),
                body,
                author="writer",
                request_id=f"req-{key}",
            )
            storyboards.request_evaluation(packet)
            left = score = 90 if speaker == self.winner else 50
            areas = []
            for name, limit in (
                *(("facts", 35), ("flow", 25), ("visual", 20)),
                *(("persona", 10), ("common", 10)),
            ):
                areas.append((name, min(left, limit)))
                left -= areas[-1][1]
            saved = storyboards.save_evaluation(
                evaluate(
                    packet,
                    EvaluationFindings(
                        PersonaEvent(target, f"ev-{key}", "judge", packet.request), ()
                    ),
                    areas,
                    dict.fromkeys(
                        "Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES"
                    ),
                    expected=packet.request,
                    evidence_points=10,
                    fabricated_experience=False,
                    fact_reversal=False,
                )
            )
            # CLEAR로 바꾸는 코드가 아직 없다
            with connect() as conn:
                conn.execute(
                    "update storyboard_versions set release = 'CLEAR' where candidate_id = %s",
                    (candidate_id,),
                )
            found[key] = {
                "candidate_id": candidate_id,
                "revision": int(version),
                "score": score,
                "verdict": "SCORED",
                "evaluation_id": saved.evaluation_id,
            }
        self.after_evaluation()
        return {"results": found}

    @property
    def bodies(self) -> dict[str, Any]:
        return {
            file_id: json.loads(doc["content"])
            for file_id, doc in self.files.docs.items()
            if doc["kind"] == "application/json"
        }

    # 음성 서비스
    def speak(self, text: str, voice_id: str) -> Speech:
        self.spoken.append(text)
        self.while_speaking()
        step = 0.5
        return Speech(
            sound(1, len(text) * step),
            len(text) * step,
            list(text),
            [n * step for n in range(len(text))],
            [(n + 1) * step for n in range(len(text))],
        )

    # 승인한 영상의 저장소
    def save(self, path: Path, video: videos.Video, *, before_write: Callable[[], None]) -> str:
        before_write()
        self.uploads.append(path.read_bytes())
        return f"video-{video.run_id}"

    def read(self, video: VideoRef) -> bytes:
        return self.uploads[-1]

    # Buffer
    def schedule(
        self, video: Path, digest: str, caption: str, channel_id: str, at: datetime, **kw: Any
    ) -> str:
        kw["before_create"]()
        self.booked.append(at)
        if self.lose_booking:
            raise ManualRequiredError("응답을 잃음")
        return f"post-{self.run_id}"

    def result(self, post_id: str) -> PostResult:
        return self.post

    @property
    def calls(self) -> tuple[int, int, int, int, int]:
        rows = sum(map(len, self.notion.rows.values()))
        return self.written, len(self.spoken), len(self.uploads), rows, len(self.booked)


def _services(outside: Outside, **change: Any) -> Services:
    made = Services(
        records=outside.notion,  # type: ignore[arg-type]
        storage=outside,
        publisher=outside,  # type: ignore[arg-type]
        speech=outside,
        voices=dict.fromkeys(PERSONAS, "voiceA"),
        voice_destination=VOICE_DEST,
    )
    return replace(made, **change)


def _build(til: TilNodes, outside: Outside, folder: Path, **change: Any) -> Build:
    values: dict[str, Any] = {
        "services": _services(outside),
        "writer": ModelBinding(outside, "writer", *WRITER_DEST),
        "may_send": lambda text, **target: True,
        "load_prompt": lambda s: Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
        "evaluate": outside.evaluate,
        "storyboard_folder": folder / "storyboards",
        "video_folder": folder / "videos",
        **SETTINGS,
    }
    return production_build(til, **values | change)


def _til(
    files: Any, author: Any, evaluator: Any, folder: Path, allow_decider: Any = None
) -> TilNodes:
    return build_til_nodes(
        files=files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=folder / "runtime",
        category=lambda topic_id: "docker",
        contributor=lambda user_id: "작성자",
        author=ModelBinding(author, "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(evaluator, "sol", *EVAL_DEST),
        approved_destinations=DESTINATIONS,
        allow_decider=allow_decider,
    )


@dataclass
class Studio:
    world: World
    outside: Outside
    folder: Path
    allow_decider: Any = None

    def build(self) -> Build:
        """프로세스를 다시 켠 것처럼 부를 때마다 노드를 새로 만든다."""
        w = self.world
        til = _til(w.files, w.author, w.evaluator, self.folder, self.allow_decider)
        return _build(til, self.outside, self.folder)

    @property
    def run_id(self) -> str:
        return str(self.world.first["run_id"])

    def start(self) -> StateSnapshot:
        return start(self.world.first, self.build(), Silent())

    def reply(self, waiting: StateSnapshot, **values: object) -> StateSnapshot:
        reply = self.world.reply(waiting.interrupts[0].value, "approve")
        reply |= {"reviewer_id": self.run_id, **values}
        return answer(self.run_id, reply, self.build(), Silent())

    def proceed(self) -> StateSnapshot:
        return proceed(self.run_id, self.build(), Silent())

    def made(self) -> StateSnapshot:
        """TIL을 승인해 영상 검수(H02)에서 기다리는 실행."""
        waiting = self.reply(self.start())
        assert waiting.interrupts[0].value["stage"] == "H02"
        return waiting

    def forbid(self) -> None:
        with connect() as conn:
            conn.execute(
                "update uploaded_files set sharing = 'FORBIDDEN' where uploaded_by = %s",
                (self.run_id,),
            )

    def status(self) -> str:
        record = run_records.get_run(self.run_id)
        assert record
        return record.status


@pytest.fixture
def studio(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Studio]:
    run_id = world.first["run_id"]
    world.files = Files(raw_tils=world.files.raw_tils)
    monkeypatch.setattr(Files, "fails", [])
    # 문서 ID가 시험마다 같으면 DB의 유일 조건에 걸린다
    monkeypatch.setattr(Files, "new_file_id", lambda self: f"{run_id}-{os.urandom(4).hex()}")

    def make_video(
        timeline: dict[str, Any], audio: list[Path], run: str, version: int, folder: Path
    ) -> Video:
        path = folder / run / f"video-v{version:03}.mp4"
        path.write_bytes(run.encode())
        return Video(path, sha256(run.encode()).hexdigest())

    monkeypatch.setattr(video_node, "make_video", make_video)
    monkeypatch.setattr(video_node, "publishing_channel", lambda: "channel")
    made = Studio(world, Outside(run_id, Notion(run_id), files=world.files), tmp_path)
    yield made
    with connect() as conn:
        for table in ("publications", "review_records", "videos"):
            conn.execute(f"delete from {table} where run_id = %s", (run_id,))
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{run_id}-%",)
            )


def _soon() -> str:
    return (datetime.now(UTC) + timedelta(hours=1)).isoformat()


@needs_db
def test_one_run_goes_from_the_uploaded_til_to_the_publication_record(studio: Studio) -> None:
    outside = studio.outside
    waiting = studio.start()
    assert waiting.interrupts[0].value["stage"] == "H00"
    assert outside.calls == (0, 0, 0, 0, 0)

    waiting = studio.reply(waiting)
    assert waiting.interrupts[0].value["stage"] == "H02"
    assert waiting.values["selected_id"] == f"{studio.run_id}-ieum@1"
    # 승인하기 전에는 콘티 세 편만 저장하고 영상, 발행 카드, 예약은 만들지 않는다
    assert outside.written == len(outside.notion.rows["Storyboards"]) == 3
    assert (outside.uploads, outside.notion.rows["Publications"], outside.booked) == ([], [], [])
    spoken = len(outside.spoken)

    booked = studio.reply(waiting, publish_at=_soon())
    assert booked.interrupts[0].value["stage"] == "V01"
    assert studio.status() == "SCHEDULED"
    outside.post = PostResult("PUBLISHED", REEL, datetime.now(UTC))
    ended = studio.proceed()
    assert (run_status(ended), studio.status()) == ("PUBLISHED", "PUBLISHED")
    (card,) = outside.notion.rows["Publications"]
    assert (card["Publish Status"], card["Instagram URL"]) == ("PUBLISHED", REEL)
    assert outside.calls == (3, spoken, 1, 4, 1)
    assert studio.world.calls == (1, 1)
    # A01부터 F01까지 빠진 단계 없이 돌았다
    done = {node for node, status in studio.world.events() if status == "SUCCEEDED"}
    assert done >= {
        *("A01", "P01", "P02", "P04", "E01", "M01", "M02", "M03"),
        *("S01", "S02", "B01", "F01"),
    }


@needs_db
@pytest.mark.parametrize("lost", ["application/json", "text/markdown", "create", "find"])
def test_interrupted_storyboard_save_is_completed_before_evaluation(
    studio: Studio, lost: str
) -> None:
    outside, files = studio.outside, studio.world.files
    (files.fails if "/" in lost else outside.notion.fails).append(lost)
    first = studio.world.first
    batch = TopicBatch(first["topic_id"], tuple(first["source_refs"]))

    def run_schedule() -> Any:
        runner = scheduled_runner(
            studio.build(), discover=lambda: (batch,), notifier=Silent(), config_rev="1"
        )
        (outcome,) = replace(runner, new_run_id=lambda *_: studio.run_id)().outcomes
        return outcome

    assert run_schedule().run_status == "HELD"
    waiting = studio.proceed()
    with pytest.raises(RetryableError):
        studio.reply(waiting)
    # 저장이 다 끝나지 않았으면 평가로 넘어가지 않는다
    assert ("E01", "STARTED") not in studio.world.events()
    if lost != "application/json":
        rows = [storyboards.read(f"{studio.run_id}-{name}", 1) for name in outside.asked]
        assert [row and row.status for row in rows] == ["STORED"] * 3
    with connect() as conn:  # 끊긴 쪽이 맡은 시간이 지났다
        conn.execute(
            "update external_resources set claim_expires_at = now() - interval '1 second'"
            " where run_id = %s and claim_expires_at is not null",
            (studio.run_id,),
        )

    outcome = run_schedule()
    assert (outcome.status, outcome.run_status) == ("RESUMED", "PENDING_APPROVAL")
    assert outside.written == 3  # AI를 다시 부르지 않는다
    assert [files.boards(kind) for kind in ("application/json", "text/markdown")] == [3, 3]
    assert len(outside.notion.rows["Storyboards"]) == 3
    for name in outside.asked:
        for provider, kind in (
            ("drive", "storyboard_json"),
            ("drive", "storyboard_markdown"),
            ("notion", "storyboards"),
        ):
            key = resources.operation_key(provider, kind, f"{studio.run_id}-{name}", 1)  # type: ignore[arg-type]
            work = resources.read(key)
            assert work and work.status == "DONE"


@needs_db
def test_sources_forbidden_before_production_never_reach_the_voice_service(studio: Studio) -> None:
    studio.outside.after_evaluation = studio.forbid
    ended = studio.reply(studio.start())
    assert (ended.values["production"], run_status(ended)) == ("BLOCK", "HELD")
    assert studio.outside.spoken == []


@needs_db
def test_every_stage_asks_the_same_rule_who_may_decide_sharing(studio: Studio) -> None:
    allowed = [True]
    studio.outside.after_evaluation = allowed.clear
    studio.allow_decider = lambda source: bool(allowed)
    ended = studio.reply(studio.start())
    assert (ended.values["production"], studio.outside.spoken) == ("BLOCK", [])


@needs_db
def test_master_is_written_when_no_general_storyboard_passes(studio: Studio) -> None:
    studio.outside.winner = "master"
    waiting = studio.made()
    assert waiting.values["selected_id"] == f"{studio.run_id}-master@1"
    assert studio.outside.written == len(studio.outside.notion.rows["Storyboards"]) == 4


@needs_db
def test_sources_forbidden_while_speaking_stop_the_next_scene(studio: Studio) -> None:
    studio.outside.while_speaking = studio.forbid
    # 음성 전송 검사보다 먼저 보는 제작 조건이 막는다
    with pytest.raises(ManualRequiredError, match="제작 조건"):
        studio.reply(studio.start())
    assert len(studio.outside.spoken) == 1


@needs_db
def test_storyboard_blocked_during_the_last_production_check_is_not_spoken(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    check, calls = StoryboardSelection.can_produce, []

    def blocked_meanwhile(self: StoryboardSelection, s: State) -> bool:
        allowed = check(self, s)
        calls.append(allowed)
        if len(calls) == 3:  # CHECK, M01을 시작할 때, 첫 장면을 보내기 직전
            row = s["results"][s["selected_id"]]
            storyboards.block(row["candidate_id"], row["revision"])
        return allowed

    monkeypatch.setattr(StoryboardSelection, "can_produce", blocked_meanwhile)
    with pytest.raises(ManualRequiredError, match="음성 서비스에 보낼 수 없는"):
        studio.reply(studio.start())
    assert (calls, studio.outside.spoken) == ([True] * 3, [])


@needs_db
def test_private_text_in_a_storyboard_is_not_spoken(studio: Studio) -> None:
    studio.outside.narration = "문의는 someone@example.com 앞으로 보내세요."
    with pytest.raises(ManualRequiredError, match="음성 서비스에 보낼 수 없는"):
        studio.reply(studio.start())
    assert studio.outside.spoken == []


@needs_db
def test_sources_forbidden_while_waiting_for_approval_are_not_published(studio: Studio) -> None:
    waiting = studio.made()
    studio.forbid()
    with pytest.raises(FatalError, match="공유 조건"):
        studio.reply(waiting, publish_at=_soon())
    outside = studio.outside
    assert (outside.uploads, outside.notion.rows["Publications"], outside.booked) == ([], [], [])


@needs_db
def test_unknown_booking_is_neither_booked_again_nor_resumed_automatically(studio: Studio) -> None:
    waiting = studio.made()
    studio.outside.lose_booking = True
    with pytest.raises(RetryableError, match="연결하지 않은"):
        studio.reply(waiting, publish_at=_soon())
    # shortcut: X01이 없어 문서의 MANUAL_REQUIRED가 아니라 FAILED로 남는다, X01을 이으면 고친다
    assert studio.status() == "FAILED"
    found = lookup_recorded_run(studio.run_id, studio.build())
    assert found and not found.recoverable
    with pytest.raises(RetryableError, match="연결하지 않은"):
        studio.proceed()
    assert len(studio.outside.booked) == 1


@pytest.fixture
def parts(tmp_path: Path) -> tuple[TilNodes, Outside, Path]:
    def unused(prompt: str) -> str:
        pytest.fail("설정을 확인하기 전에 AI를 불렀습니다")

    til = _til(MemoryFiles(), ScriptedLLM(unused), ScriptedLLM(unused), tmp_path)
    return til, Outside("run-1", Notion("run-1")), tmp_path


def test_every_built_graph_carries_the_config_rev(parts: tuple[TilNodes, Outside, Path]) -> None:
    graph = _build(*parts, config_rev="rev-7")(InMemorySaver())
    assert (graph.config or {})["metadata"]["config_rev"] == "rev-7"


@needs_db
def test_other_settings_cannot_start_the_production_graph(studio: Studio) -> None:
    w = studio.world
    build = _build(
        _til(w.files, w.author, w.evaluator, studio.folder),
        studio.outside,
        studio.folder,
        config_rev="2",
    )
    with pytest.raises(FatalError, match="설정"):
        start(w.first, build, Silent())
    assert (w.calls, studio.outside.calls) == ((0, 0), (0, 0, 0, 0, 0))


@pytest.mark.parametrize("value", ["", " "])
@pytest.mark.parametrize("name", SETTINGS)
def test_missing_setting_stops_before_anything_is_called(
    parts: tuple[TilNodes, Outside, Path], name: str, value: str
) -> None:
    with pytest.raises(FatalError, match="값을 확인하세요"):
        _build(*parts, **{name: value})  # type: ignore[arg-type]
    assert parts[1].calls == (0, 0, 0, 0, 0)


@pytest.mark.parametrize(
    "voices", [{}, {"ieum": "voiceA"}, dict.fromkeys(PERSONAS, "voiceA") | {"master": ""}]
)
def test_every_speaker_needs_a_voice_before_anything_is_called(
    parts: tuple[TilNodes, Outside, Path], voices: dict[str, str]
) -> None:
    with pytest.raises(FatalError, match="음성을 정하지 않은"):
        _build(*parts, services=_services(parts[1], voices=voices))


@pytest.mark.parametrize("other", [("elevenlabs", "default"), ("other", VOICE_DEST[1])])
def test_unapproved_destinations_stop_before_anything_is_called(
    parts: tuple[TilNodes, Outside, Path], other: tuple[str, str]
) -> None:
    with pytest.raises(FatalError, match="승인되지 않은"):
        _build(*parts, services=_services(parts[1], voice_destination=other))
    with pytest.raises(FatalError, match="승인되지 않은"):
        _build(*parts, writer=ModelBinding(parts[1], "writer", *other))


ENV = {
    "TTS_API_KEY": "fake",
    "TTS_MODEL_ID": "fake",
    "TTS_VOICE_ID_A": "fakeA",
    "TTS_VOICE_ID_B": "fakeB",
    "TTS_VOICE_ID_C": "fakeC",
    "TTS_VOICE_ID_MS": "fakeM",
    "DRIVE_ROOT_FOLDER_ID": "fake",
    "DRIVE_TOKEN_PATH": "fake",
    "NOTION_DOCUMENTS_DATA_SOURCE_ID": "fake",
    "NOTION_PERSONAS_DATA_SOURCE_ID": "fake",
    "NOTION_STORYBOARDS_DATA_SOURCE_ID": "fake",
    "NOTION_PUBLICATIONS_DATA_SOURCE_ID": "fake",
    "BUFFER_API_KEY": "fake",
    "BUFFER_ORGANIZATION_ID": "fake",
    "BUFFER_CHANNEL_ID": "fake",
}


@pytest.mark.parametrize("missing", ENV)
def test_services_need_every_setting(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    made = services_from_env(voice_project="voice-workspace")
    assert made.voice_destination == VOICE_DEST
    assert made.voices.keys() == PERSONAS.keys()
    monkeypatch.setenv(missing, "")
    with pytest.raises(FatalError, match=missing):
        services_from_env(voice_project="voice-workspace")


def test_app_opens_the_schedule_and_adoption_with_the_same_graph(
    parts: tuple[TilNodes, Outside, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("adapters.settings.read", lambda key: None)
    build, quiet = _build(*parts), Silent()
    runner = scheduled_runner(build, discover=lambda: (), notifier=quiet, config_rev="1")
    # runs.proceed를 바로 넘기면 예약과 정리도 다시 돈다
    assert (runner.find_existing, runner.proceed_run) == (lookup_recorded_run, resume_recorded_run)
    app = create_app(files=parts[0].load.files, scheduled_run=runner, adoption=(build, quiet))
    with TestClient(app, base_url=ORIGIN) as client:
        assert client.get("/admin/schedule").status_code == 401
        body = {"request_id": "r", "decision": "approve"}
        assert client.post("/admin/til-adoptions/run-1", json=body).status_code == 401
    assert runner().outcomes == ()

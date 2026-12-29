"""A01부터 F01까지 실제 노드를 runs로 돌린다. AI, Drive, Notion, 음성, 렌더링, Buffer만 가짜다."""

import json
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any, Literal, cast

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import StateSnapshot
from test_pipeline import Silent, World, _comparing_evaluator, _revise_once  # type: ignore[import-not-found]  # tests는 패키지가 아니다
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

from adapters import resources, run_records, storyboards, til_evaluations, videos
from adapters.db import connect
from adapters.notion import _PAGE, _check_page, _page_id, _same_id
from adapters.persona_records import persona_guide_bytes
from adapters.video import Video
from common.exceptions import DoesNotFitError, FatalError, ManualRequiredError, RetryableError
from ports.prompt import Prompt
from ports.publisher import PostResult
from ports.speech import Speech
from reelforge import prompts, video_node
from reelforge.contracts.publication import VideoRef
from reelforge.graph import Update, run_status
from reelforge.pipeline import Services, production_build, scheduled_runner, services_from_env
from reelforge.runs import Build, answer, proceed, start
from reelforge.server import ORIGIN, create_app
from reelforge.state import State
from reelforge.storyboard_evaluator import StoryboardEvaluator
from reelforge.storyboard_release import wrap_evaluator
from reelforge.storyboard_selection import StoryboardSelection
from reelforge.til_pipeline import ModelBinding, TilNodes, build_til_nodes
from reelforge.til_reader import TilReader
from reelforge.til_runner import TopicBatch, lookup_recorded_run, resume_recorded_run
from storyboard.generate import PERSONAS

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
VOICE_DEST = ("elevenlabs", "voice-workspace")
WRITER_DEST = ("openai", "storyboard-writer")
JUDGE_DEST = ("openai", "storyboard-evaluator")
DESTINATIONS = APPROVED | {VOICE_DEST, WRITER_DEST, JUDGE_DEST}
SETTINGS = {
    "config_rev": "1",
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
        self.rows: dict[str, list[dict[str, Any]]] = {
            "Documents": [],
            "Personas": [
                {
                    "Persona ID": name,
                    "Version": version,
                    "Content Hash": persona_guide_bytes(name)[2],
                    "url": _url(f"persona {name} {version}"),
                }
                for name, version in PERSONAS.items()
            ],
            "Storyboards": [],
            "Publications": [],
        }
        self.fails: list[str] = []
        self.lock = Lock()

    def source_id(self, database: str) -> str:
        return f"source-{database}"

    def find(self, database: str, key: Any, *, source_id: str | None = None) -> Any:
        if source_id is not None and source_id != self.source_id(database):
            raise FatalError(f"{database}의 데이터 소스가 바뀌었습니다.")
        with self.lock:
            found = [
                row
                for row in self.rows[database]
                if not row.get("deleted") and key.items() <= row.items()
            ]
            if len(found) > 1:
                raise ManualRequiredError(f"Notion에 조건이 같은 행이 여러 개 있습니다: {database}")
        return dict(found[0]) if found else None

    def read(self, database: str, key: Any, page_id: str) -> dict[str, Any]:
        matched = _PAGE.fullmatch(page_id)
        if matched is None:
            raise ManualRequiredError("Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요.")
        wanted = _same_id(matched[2])
        with self.lock:
            found = next(
                (row for row in self.rows[database] if _page_id(row, database) == wanted),
                None,
            )
            if found is None or any(str(found.get(k)) != str(v) for k, v in key.items()):
                raise ManualRequiredError(
                    "Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요."
                )
            if found.get("deleted"):
                raise ManualRequiredError("Notion에서 찾는 행이 휴지통에 있습니다. 확인하세요.")
            if database == "Storyboards" and "read" in self.fails:
                self.fails.remove("read")
                raise RetryableError("읽다가 끊김")
            return dict(found)

    def create(
        self, database: str, values: Any, *, source_id: str | None = None, before_write: Any = None
    ) -> Any:
        if source_id is not None and source_id != self.source_id(database):
            raise FatalError(f"{database}의 데이터 소스가 바뀌었습니다.")
        if before_write:
            before_write()
        with self.lock:
            if database == "Storyboards" and "create" in self.fails:
                self.fails.remove("create")
                raise RetryableError("만들지 않고 거절함")
            rows = self.rows[database]
            row = dict(values) | {"url": _url(f"{self.run_id} {database} {len(rows)}")}
            rows.append(row)
        return dict(row)

    def _row_for_update(self, database: str, key: Any, page_id: str | None) -> dict[str, Any]:
        found = [row for row in self.rows[database] if key.items() <= row.items()]
        if len(found) != 1:
            raise ManualRequiredError(f"{database}에서 갱신할 행을 하나로 확인할 수 없습니다.")
        row = found[0]
        if row.get("deleted"):
            raise ManualRequiredError("Notion에서 찾는 행이 휴지통에 있습니다. 확인하세요.")
        _check_page(row, page_id)
        return row

    def set_publish_info(
        self,
        key: Any,
        values: Any,
        *,
        page_id: str | None = None,
        expected_scheduled_at: datetime | Literal["empty"] | None = None,
    ) -> None:
        with self.lock:
            row = self._row_for_update("Publications", key, page_id)
            if expected_scheduled_at is not None:
                shown = row.get("Scheduled At")
                now = datetime.fromisoformat(shown) if shown else "empty"
                if now != expected_scheduled_at:
                    raise ManualRequiredError("Notion의 예약 시각이 그사이 바뀌었습니다.")
            for name, value in values.items():
                row[name] = value.isoformat() if isinstance(value, datetime) else value

    def set_status(
        self, database: str, key: Any, column: str, value: str, *, page_id: str | None = None
    ) -> None:
        with self.lock:
            row = self._row_for_update(database, key, page_id)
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
    judged: list[dict[str, Any]] = field(default_factory=list)  # 평가 AI에 보낸 자료
    before_judging: Callable[[], None] = lambda: None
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
        rows = len(self.notion.rows["Storyboards"]) + len(self.notion.rows["Publications"])
        return self.written, len(self.spoken), len(self.uploads), rows, len(self.booked)


@dataclass
class Judge:
    """E01의 AI. winner만 90점, 나머지는 50점을 준다."""

    outside: Outside

    def generate(self, prompt: str) -> str:
        data = json.loads(prompt.partition("## 입력\n\n")[2])
        self.outside.judged.append(data)
        left = 90 if data["storyboard"]["speaker_id"] == self.outside.winner else 50
        areas = {}
        for name, limit in (
            *(("facts", 35), ("flow", 25), ("visual", 20)),
            *(("persona", 10), ("common", 10)),
        ):
            areas[name] = min(left, limit)
            left -= areas[name]
        gates = "Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split()
        return json.dumps(
            {
                "areas": areas,
                "gates": dict.fromkeys(gates, "YES"),
                "evidence_points": 10,
                "fabricated_experience": False,
                "fact_reversal": False,
                "evidence": [],
                "findings": [],
            }
        )


def _services(outside: Outside, **change: Any) -> Services:
    made = Services(
        records=outside.notion,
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
        "evaluator": ModelBinding(Judge(outside), "judge", *JUDGE_DEST),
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

    def forbid(self, sharing: str = "FORBIDDEN") -> None:
        with connect() as conn:
            conn.execute(
                "update uploaded_files set sharing = %s where uploaded_by = %s",
                (sharing, self.run_id),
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
    begin, score, turn = storyboards.begin_evaluation, StoryboardEvaluator.__call__, Lock()

    def begin_then_change(*args: Any) -> Any:
        with turn:  # 콘티 셋을 함께 평가해도 첫 요청 뒤의 변경을 모두 보게 한다
            begun = begin(*args)
            made.outside.before_judging()
        return begun

    def score_then_change(self: StoryboardEvaluator, s: State) -> Update:
        scored = score(self, s)
        made.outside.after_evaluation()
        return scored

    monkeypatch.setattr(storyboards, "begin_evaluation", begin_then_change)
    monkeypatch.setattr(StoryboardEvaluator, "__call__", score_then_change)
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
    assert outside.notion.rows["Documents"] == []

    waiting = studio.reply(waiting)
    assert waiting.interrupts[0].value["stage"] == "H02"
    assert waiting.values["selected_id"] == f"{studio.run_id}-ieum@1"
    # til_documents.register가 RAW와 ACTIVE NORMALIZED 행을 먼저 만든다
    docs = outside.notion.rows["Documents"]
    raw_docs = [row for row in docs if row["Type"] == "RAW"]
    norm_docs = [row for row in docs if row["Type"] == "NORMALIZED"]
    assert len(raw_docs) == len(norm_docs) == 1
    assert (norm_docs[0]["Version Status"], norm_docs[0]["Review Status"]) == ("ACTIVE", "READY")
    norm_page_id = _page_id(norm_docs[0], "Documents")
    # wrap_evaluator가 안전한 통과 콘티를 자동으로 CLEAR로 바꿨다
    winner = storyboards.read(f"{studio.run_id}-ieum", 1)
    assert winner is not None and winner.release == "CLEAR"
    # 승인하기 전에는 콘티 세 편만 저장하고 영상, 발행 카드, 예약은 만들지 않는다
    assert outside.written == len(outside.notion.rows["Storyboards"]) == 3
    assert all(row["Source TIL"] == [norm_page_id] for row in outside.notion.rows["Storyboards"])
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
@pytest.mark.parametrize("broken", ["missing", "mismatched"])
def test_unready_persona_stops_before_the_writer_is_called(studio: Studio, broken: str) -> None:
    rows = studio.outside.notion.rows
    if broken == "missing":
        rows["Personas"] = []
    else:
        rows["Personas"][0]["Content Hash"] = "0" * 64
    with pytest.raises(FatalError, match="페르소나 판본"):
        studio.reply(studio.start())
    assert studio.outside.written == 0 and rows["Storyboards"] == []
    with connect() as conn:
        found = conn.execute(
            "select count(*) from storyboard_candidates where candidate_id like %s",
            (f"{studio.run_id}-%",),
        ).fetchone()
    assert found == (0,)


@needs_db
@pytest.mark.parametrize("shown_before", [0, 1])
def test_board_that_did_not_fit_takes_the_next_ledger_version(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, shown_before: int
) -> None:
    render = vars(video_node)["make_video"]  # studio가 바꿔 둔 가짜
    fits = [True] * shown_before + [False]  # 이 뒤로는 모두 들어간다

    def too_long_once(*args: Any) -> Video:
        if fits and not fits.pop(0):
            raise DoesNotFitError("콘티의 글이 길어 화면에 다 들어가지 않습니다.")
        return cast(Video, render(*args))

    monkeypatch.setattr(video_node, "make_video", too_long_once)
    waiting = studio.reply(studio.start())
    if shown_before:
        waiting = studio.reply(waiting, decision="redo_video", feedback="다시")
    assert waiting.interrupts[0].value["stage"] == "SHORTEN"
    waiting = studio.reply(waiting, decision="edit_conti", feedback="줄여요")

    assert waiting.interrupts[0].value["stage"] == "H02"
    version = shown_before + 1
    assert (waiting.values["video_retry"], waiting.values["video_version"]) == (version, version)
    assert Path(waiting.values["preview_ref"]).name == f"video-v{version:03}.mp4"
    assert [v.version for v in videos.videos(studio.run_id)] == list(range(1, version + 1))
    # 저장한 뒤 체크포인트 전에 꺼져 M03이 다시 돌아도 원장에는 한 번만 남는다
    node = video_node.RenderNode(
        can_produce=lambda s: True,
        reevaluated=lambda s: {},
        check_channel=lambda: "channel",
        folder=studio.folder / "videos",
    )
    assert node(cast(State, waiting.values))["video_version"] == version
    assert len(videos.videos(studio.run_id)) == version

    studio.reply(waiting, publish_at=_soon())
    reviews = videos.reviews(studio.run_id)
    assert [r.video_version for r in reviews] == list(range(1, version + 1))
    assert reviews[-1].decision == "approve"


@needs_db
def test_opted_in_comparison_reaches_video_review_without_h00(studio: Studio) -> None:
    w = studio.world
    til = _til(w.files, w.author, ScriptedLLM(_comparing_evaluator()), studio.folder)
    build = _build(til, studio.outside, studio.folder, compare_originals=True)
    waiting = start(w.first, build, Silent())
    assert waiting.interrupts[0].value["stage"] == "H02"
    assert ("H00", "WAITING") not in w.events()
    ((cid, _, _, _, passed, _),) = w.comparisons()
    assert passed is True
    assert w.adoption_details() == [("SYSTEM", "APPROVED", cid, "original-v1", True)]


@needs_db
@pytest.mark.parametrize("after", ["read", "load"])
def test_first_version_blocked_during_final_til_read_stops_e01(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    w = studio.world
    _revise_once(w)
    til = _til(w.files, w.author, w.evaluator, studio.folder)
    build = _build(til, studio.outside, studio.folder, compare_originals=True)
    read = TilReader.__call__ if after == "read" else StoryboardEvaluator._adopted
    reads = 0
    # 다른 후보의 읽기가 먼저 실패하지 않도록 E01을 순서대로 실행한다.
    monkeypatch.setattr(
        "reelforge.storyboard_evaluator.ThreadPoolExecutor",
        lambda max_workers: ThreadPoolExecutor(1),
    )

    def block_after_read(self: Any, state: State) -> Any:
        nonlocal reads
        found = read(self, state)
        if ("E01", "STARTED") in w.events():
            reads += 1
        if reads == 2:
            with connect() as conn:
                first = til_evaluations.latest(conn, found.ref.model_copy(update={"version": 1}))
                assert first and first.release == "CLEAR"
                til_evaluations.save(
                    conn,
                    first.model_copy(
                        update={"evaluation_id": f"{studio.run_id}-block", "release": "BLOCK"}
                    ),
                )
        return found

    if after == "read":
        monkeypatch.setattr(TilReader, "__call__", block_after_read)
    else:
        monkeypatch.setattr(StoryboardEvaluator, "_adopted", block_after_read)
    with pytest.raises(
        ManualRequiredError, match="읽는 동안" if after == "read" else "전송을 차단"
    ):
        start(w.first, build, Silent())
    assert reads == 2 and not studio.outside.judged


@needs_db
def test_reevaluated_winner_is_kept_when_only_another_board_needs_revision(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    judge = Judge.generate
    evaluate = StoryboardEvaluator.__call__
    winner = f"{studio.run_id}-ieum@1"

    def revise_once(self: Judge, prompt: str) -> str:
        answer = json.loads(judge(self, prompt))
        board = json.loads(prompt.partition("## 입력\n\n")[2])["storyboard"]
        if board["speaker_id"] == "doldori" and board["version"] == 1:
            answer["areas"]["visual"] = 20
            answer["evidence"] = [{"ref": "board:s1.screen", "text": board["scenes"][0]["screen"]}]
            answer["findings"] = [
                {
                    "scene_id": "s1",
                    "field": "screen",
                    "error_type": "VISUAL_CAUSE",
                    "severity": "high",
                    "description": "The screen omits the cause.",
                    "suggestion": "Show the retained volume.",
                    "evidence_refs": ["board:s1.screen"],
                }
            ]
        return json.dumps(answer)

    def reevaluate_before_aggregation(self: StoryboardEvaluator, state: State) -> Update:
        update = evaluate(self, state)
        if winner in update["results"]:
            key = f"{winner}#second"
            candidates = state["candidates"]
            recheck = wrap_evaluator(
                self,
                find_body=self.find_body,
                check_til=lambda s, ref: self.load_til(s).ref.key == ref,
            )
            recheck({**state, "expected": [key], "candidates": {key: candidates[winner]}})
        return update

    monkeypatch.setattr(Judge, "generate", revise_once)
    monkeypatch.setattr(StoryboardEvaluator, "__call__", reevaluate_before_aggregation)
    waiting = studio.made()
    selected = waiting.values["selected_id"]
    assert selected.startswith(f"{winner}#")
    assert waiting.values["results"][selected]["scored_evaluation_counts"] == {1: 2}
    assert studio.outside.written == 4
    assert [item["storyboard"]["speaker_id"] for item in studio.outside.judged[3:]] == [
        "ieum",
        "doldori",
    ]


@needs_db
@pytest.mark.parametrize("lost", ["application/json", "text/markdown", "create", "read"])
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
    assert len(outside.notion.rows["Documents"]) == 2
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
    # 평가하는 사이에 철회되면 통과한 콘티의 공유 상태를 확정하지 못해 고르기 전에 멈춘다
    with pytest.raises(ManualRequiredError, match="공유 허용 상태"):
        studio.reply(studio.start())
    assert studio.outside.spoken == []


@needs_db
def test_every_stage_asks_the_same_rule_who_may_decide_sharing(studio: Studio) -> None:
    allowed = [True]
    studio.outside.after_evaluation = allowed.clear
    studio.allow_decider = lambda source: bool(allowed)
    with pytest.raises(ManualRequiredError, match="공유 허용 상태"):
        studio.reply(studio.start())
    assert studio.outside.spoken == []


@needs_db
def test_master_is_written_when_no_general_storyboard_passes(studio: Studio) -> None:
    studio.outside.winner = "master"
    waiting = studio.made()
    assert waiting.values["selected_id"] == f"{studio.run_id}-master@1"
    assert studio.outside.written == len(studio.outside.notion.rows["Storyboards"]) == 4
    assert len(studio.outside.notion.rows["Documents"]) == 2


@needs_db
def test_default_pinned_prompt_stays_the_same_across_p04_p05_and_restart(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []
    original_generate = studio.outside.generate

    def record_generate(prompt: str) -> str:
        seen.append(prompt.partition("\n\n## 입력\n\n")[0])
        return original_generate(prompt)

    monkeypatch.setattr(studio.outside, "generate", record_generate)
    studio.outside.winner = "master"
    waiting = studio.made()
    assert waiting.values["selected_id"] == f"{studio.run_id}-master@1"
    # P04(3편)와 P05(마스터 1편) 모두 같은 기본 번들 프롬프트를 썼다
    assert len(seen) == 4
    assert seen == [prompts.BUNDLED[prompts.PILOT]] * 4
    pin_path = studio.folder / "storyboards" / f"{studio.run_id}.prompt.json"
    assert pin_path.is_file()
    saved_pin = json.loads(pin_path.read_text(encoding="utf-8"))
    assert saved_pin["started_in_production"] is False

    # 재시작 후 새 인스턴스도 저장된 참조를 다시 읽어 새로 시작하지 않고 복원한다
    def fail_start() -> tuple[Prompt, str, bool]:
        raise AssertionError("고정한 프롬프트 파일이 있는데 새로 읽었습니다")

    pinned = prompts.PinnedPilotPrompt(studio.folder / "storyboards", start_prompt=fail_start)
    reloaded = pinned({"run_id": studio.run_id})  # type: ignore[typeddict-item]
    assert reloaded.ref.version == saved_pin["ref"]["version"]
    assert reloaded.ref.content_sha256 == saved_pin["ref"]["content_sha256"]


@needs_db
def test_default_storyboard_preflight_blocks_unsafe_til_before_ai(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reelforge.storyboard_node import AdoptedTil

    original = TilReader.__call__

    def leaky_til(self: TilReader, s: State) -> AdoptedTil:
        found = original(self, s)
        return replace(found, answer="이 내용은 공유 금지입니다.")

    monkeypatch.setattr(TilReader, "__call__", leaky_til)
    with pytest.raises(FatalError, match="외부 AI에 보낼 수 없습니다"):
        studio.reply(studio.start())
    assert studio.outside.written == 0


@needs_db
def test_sources_forbidden_before_p04_stop_before_registering_documents(
    studio: Studio, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reelforge import til_documents
    from reelforge.adoption_node import AdoptionNode

    original_save = AdoptionNode.save
    registered: list[str] = []

    def save_then_forbid(self: AdoptionNode, target: Any) -> None:
        original_save(self, target)
        studio.forbid()

    def spy_register(*args: Any, **kwargs: Any) -> str:
        registered.append("called")
        raise AssertionError("공유가 막힌 뒤 Documents를 등록하면 안 됩니다")

    monkeypatch.setattr(AdoptionNode, "save", save_then_forbid)
    monkeypatch.setattr(til_documents, "register", spy_register)
    waiting = studio.start()
    with pytest.raises(ManualRequiredError, match="채택한 뒤 결정이나 근거가 바뀐"):
        studio.reply(waiting)
    assert registered == []
    assert studio.outside.notion.rows["Documents"] == []
    assert studio.outside.written == 0


@needs_db
def test_explicit_may_send_and_load_prompt_overrides_still_work(studio: Studio) -> None:
    seen_send: list[tuple[str, str, int]] = []
    seen_prompt: list[str] = []

    def custom_may_send(text: str, *, purpose: Any, target_id: str, version: int) -> bool:
        seen_send.append((purpose, target_id, version))
        return True

    def custom_prompt(s: State) -> Prompt:
        seen_prompt.append(s["run_id"])
        return Prompt("storyboard-pilot", "local-override", "직접 넣은 프롬프트", "bundled")

    w = studio.world
    build = _build(
        _til(w.files, w.author, w.evaluator, studio.folder),
        studio.outside,
        studio.folder,
        may_send=custom_may_send,
        load_prompt=custom_prompt,
    )
    waiting = start(w.first, build, Silent())
    reply = w.reply(waiting.interrupts[0].value, "approve") | {"reviewer_id": studio.run_id}
    waiting = answer(studio.run_id, reply, build, Silent())
    assert waiting.interrupts[0].value["stage"] == "H02"
    assert seen_prompt == [studio.run_id]
    assert len(seen_send) == 3
    assert all(purpose == "GENERATE_STORYBOARD" for purpose, _, _ in seen_send)
    assert not (studio.folder / "storyboards" / f"{studio.run_id}.prompt.json").exists()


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
@pytest.mark.parametrize(
    "narration",
    [
        "문의는 someone@example.com 앞으로 보내세요.",
        "이 내용은 공유 금지입니다.",
    ],
)
def test_unsafe_generated_storyboard_is_blocked_before_evaluation(
    studio: Studio, narration: str
) -> None:
    studio.outside.narration = narration
    with pytest.raises(ManualRequiredError, match="콘티"):
        studio.reply(studio.start())
    boards = [storyboards.read(f"{studio.run_id}-{name}", 1) for name in studio.outside.asked]
    assert [board and board.release for board in boards].count("BLOCK") >= 1
    assert (studio.outside.judged, studio.outside.spoken) == ([], [])
    assert studio.status() == "MANUAL_REQUIRED"


@needs_db
@pytest.mark.parametrize("change", ["forbid", "block", "other_til", "unconfirmed", "til_hash"])
def test_nothing_is_sent_to_the_evaluator_after_sharing_is_withdrawn(
    studio: Studio, change: str
) -> None:
    outside = studio.outside

    def withdraw() -> None:
        if change == "forbid":
            studio.forbid()
        elif change == "block":
            for name in outside.asked:
                storyboards.block(f"{studio.run_id}-{name}", 1)
        elif change == "unconfirmed":
            with connect() as conn:
                conn.execute(
                    "update storyboard_versions set status = 'RESERVED', drive_file_id = null"
                    " where candidate_id like %s",
                    (f"{studio.run_id}-%",),
                )
        elif change == "til_hash":
            with connect() as conn:
                conn.execute(
                    "update external_resources set content_hash = %s"
                    " where run_id = %s and resource_type = 'til_normalized'",
                    ("f" * 64, studio.run_id),
                )
        else:
            with connect() as conn:
                conn.execute(
                    "update storyboard_versions set til_version = 'TIL-OTHER-001@1'"
                    " where candidate_id like %s",
                    (f"{studio.run_id}-%",),
                )

    outside.before_judging = withdraw
    with pytest.raises((ManualRequiredError, FatalError)):
        studio.reply(studio.start())
    assert (len(outside.asked), outside.judged, outside.spoken) == (3, [], [])


@needs_db
@pytest.mark.parametrize("stage", ["P04", "E01", "P05", "M01", "S01", "B01"])
def test_sharing_withdrawn_during_every_til_read_stops_the_next_call(
    studio: Studio, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """파일을 읽기 전에는 허용이고 읽는 사이에 철회된다. 같은 내용이 와도 보내지 않아야 한다."""
    outside = studio.outside
    outside.winner = "master" if stage == "P05" else "ieum"
    read, read_file = TilReader.__call__, Files.read_til
    before: list[Any] = []

    def calls() -> Any:
        return outside.calls, len(outside.judged), len(outside.notion.rows["Documents"])

    def allowed_first(self: TilReader, s: State) -> Any:
        studio.forbid("ALLOWED")
        return read(self, s)

    def withdrawn_meanwhile(self: Files, *args: Any) -> str:
        text = read_file(self, *args)
        if (stage, "STARTED") in studio.world.events():
            before[:] = before or [calls()]
            studio.forbid()
        return text

    monkeypatch.setattr(TilReader, "__call__", allowed_first)
    monkeypatch.setattr(Files, "read_til", withdrawn_meanwhile)
    with pytest.raises((ManualRequiredError, FatalError)):
        studio.reply(studio.made(), publish_at=_soon())
    assert before == [calls()]


@needs_db
def test_blocked_top_score_is_never_selected(studio: Studio) -> None:
    outside = studio.outside
    outside.after_evaluation = lambda: storyboards.block(f"{studio.run_id}-ieum", 1)
    waiting = studio.reply(studio.start())
    # 90점인 콘티를 빼면 통과작이 없어 마스터까지 가고, 마스터도 미달이라 관리자에게 묻는다
    assert waiting.interrupts[0].value["stage"] == "H01"
    assert not waiting.values.get("selected_id")
    assert outside.spoken == []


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
    after = studio.reply(waiting, publish_at=_soon())
    assert run_status(after) == "MANUAL_REQUIRED"
    assert after.values["cleanup_verified"] is False
    assert studio.status() == "MANUAL_REQUIRED"
    found = lookup_recorded_run(studio.run_id, studio.build())
    assert found and not found.recoverable
    assert run_status(studio.proceed()) == "MANUAL_REQUIRED"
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
    with pytest.raises(FatalError, match="승인되지 않은"):
        _build(*parts, evaluator=ModelBinding(Judge(parts[1]), "judge", *other))
    with pytest.raises(FatalError, match="달라야 합니다"):
        _build(*parts, evaluator=ModelBinding(Judge(parts[1]), "writer", *JUDGE_DEST))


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

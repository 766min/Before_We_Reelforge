"""콘티 JSON을 진짜 DB와 가짜 Drive로 저장하고 다시 찾는다. 시험용 DB는 CI에만 있다."""

import json
import os
import shutil
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import httpx
import pytest
from test_service_adapters import FakeDrive  # type: ignore[import-not-found]
from test_storyboard_node import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    OUTPUT,
    REF,
    SPEAKERS,
    TIL,
    World,
    state,
    three_speakers,  # noqa: F401  # 화자 세 명과 콘티 폴더를 준비하는 autouse fixture
)

from adapters import migrate, resources, run_records, storyboards
from adapters.db import connect
from adapters.drive import DriveFiles
from adapters.storyboard_bodies import StoryboardBodies
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.storyboards import StoredStoryboard
from reelforge.storyboard_node import FoundBody
from storyboard.pilot import Storyboard, to_saved

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class Killed(BaseException):
    """그 줄에서 프로그램이 죽은 것."""


class Case:
    """실행 하나의 콘티, 가짜 Drive, 작업 기록."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.run_id = "bef51-" + os.urandom(4).hex()
        self.name = f"{self.run_id}-ieum"
        self.drive = FakeDrive(monkeypatch)
        folder = self.drive.add("root", "04_storyboards", "application/vnd.google-apps.folder")
        self.bodies = StoryboardBodies(DriveFiles(), folder["id"])

    def board(self, version: int = 1, **change: Any) -> dict[str, Any]:
        output = Storyboard.model_validate(json.loads(OUTPUT) | change)
        ids: dict[str, Any] = {"candidate_id": self.name, "speaker_id": "ieum"}
        return to_saved(output, version=version, persona_version="ieum@1", **ids)

    def reserve(self, board: dict[str, Any]) -> StoredStoryboard:
        return storyboards.reserve(
            board,
            run_id=self.run_id,
            til=REF,
            facts=[fact.ref for fact in TIL.facts],
            technical_retry_count=0,
            after_evaluation=False,
        )

    def saved(self) -> tuple[StoredStoryboard, dict[str, Any], str]:
        """저장까지 마친 콘티. DB에 파일 ID는 아직 적지 않았다."""
        row = self.reserve(board := self.board())
        return row, board, self.bodies.save_body(board)

    def files(self) -> list[dict[str, Any]]:
        return [file for file in self.drive.files if file["mimeType"] == "application/json"]

    def work(self) -> list[tuple[Any, ...]]:
        """작업 기록의 모든 칸. 바뀌지 않았는지도 이것으로 본다."""
        with connect() as conn:
            return conn.execute(
                "select * from external_resources where operation_key like %s order by 1",
                (f"%:{self.run_id}%",),
            ).fetchall()

    def change_work(self, change: str) -> None:
        with connect() as conn:
            conn.execute(
                f"update external_resources set {change} where operation_key like %s",
                (f"%:{self.run_id}%",),
            )

    def expire(self) -> None:
        self.change_work("claim_expires_at = now() - interval '1 second'")

    def status(self) -> str | None:
        key = resources.operation_key("drive", "storyboard_json", self.name, 1)
        work = resources.read(key)
        return work.status if work else None


@pytest.fixture
def case(monkeypatch: pytest.MonkeyPatch, made_runs: list[str]) -> Iterator[Case]:
    migrate.run()
    made = Case(monkeypatch)
    made_runs.append(made.run_id)
    run_records.set_status(made.run_id, "DRAFT")
    yield made
    with connect() as conn:
        conn.execute(
            "delete from external_resources where operation_key like %s", (f"%:{made.run_id}%",)
        )
        for table in ("versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{made.run_id}%",)
            )


# ---- 저장 ----


def test_saved_storyboard_is_found_as_it_was(case: Case) -> None:
    row, board, file_id = case.saved()
    before = case.work()
    assert case.bodies.find_body(row) == FoundBody(file_id, board)
    storyboards.mark_stored(row.candidate_id, 1, file_id)
    stored = storyboards.read(row.candidate_id, 1)
    assert stored and case.bodies.find_body(stored) == FoundBody(file_id, board)
    assert case.work() == before  # 찾기만 하고 기록은 건드리지 않는다
    (file,) = case.files()
    assert (file["id"], file["title"]) == (file_id, f"{case.name}-v001.json")
    assert file["parentId"] == case.bodies.folder_id
    with connect() as conn:
        found = conn.execute(
            "select run_id, resource_type, status from external_resources where external_id = %s",
            (file_id,),
        ).fetchall()
    assert found == [(case.run_id, "storyboard_json", "DONE")]


def test_same_storyboard_is_saved_once(case: Case) -> None:
    _, board, file_id = case.saved()
    assert case.bodies.save_body(board) == file_id
    # 칸 순서만 다르면 content_sha256이 같은 같은 콘티다
    assert case.bodies.save_body(dict(reversed(board.items()))) == file_id
    assert len(case.files()) == 1 and case.drive.calls.count("upload") == 1


def test_only_one_of_many_saves(case: Case) -> None:
    case.reserve(board := case.board())

    def attempt(_: int) -> str | None:
        try:
            return case.bodies.save_body(board)
        except RetryableError:
            return None

    with ThreadPoolExecutor(8) as pool:
        ids = set(pool.map(attempt, range(8))) - {None}
    assert ids == {case.bodies.save_body(board)}
    assert len(case.files()) == 1 and case.drive.calls.count("upload") == 1


def test_only_the_registered_storyboard_is_saved(case: Case) -> None:
    board = case.board()
    with pytest.raises(FatalError, match="등록한 콘티"):
        case.bodies.save_body(board)
    case.reserve(board)
    for wrong in (case.board(title="비밀 제목"), case.board(2), board | {"title": "비밀 제목"}):
        with pytest.raises(FatalError) as error:
            case.bodies.save_body(wrong)
        assert "비밀" not in str(error.value)
    assert case.drive.calls == [] and case.work() == []


def test_new_version_keeps_the_old_one(case: Case) -> None:
    first, board, file_id = case.saved()
    second = case.reserve(revised := case.board(2, title="고친 제목"))
    assert case.bodies.find_body(second) is None  # 1판으로 대신하지 않는다
    new_id = case.bodies.save_body(revised)
    assert case.bodies.find_body(first) == FoundBody(file_id, board)
    assert case.bodies.find_body(second) == FoundBody(new_id, revised)
    assert new_id != file_id and len(case.files()) == 2


# ---- 멈춘 뒤 찾기 ----


@pytest.mark.parametrize(
    ("step", "status"),
    [
        ("claim", None),  # 기록하기 전
        ("reserve_id", "PENDING"),  # 맡은 직후
        ("mark_sent", "PENDING"),  # 보내기 직전
    ],
)
def test_nothing_was_sent(
    case: Case, monkeypatch: pytest.MonkeyPatch, step: str, status: str | None
) -> None:
    row = case.reserve(board := case.board())

    def dying(*args: Any, **values: Any) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(resources, step, dying)
        with pytest.raises(Killed):
            case.bodies.save_body(board)
    assert case.status() == status
    if status:
        with pytest.raises(RetryableError):  # 맡은 쪽이 살아 있으면 곧 보낼 수 있다
            case.bodies.find_body(row)
        case.expire()
    before = case.work()
    assert case.bodies.find_body(row) is None
    assert case.work() == before
    file_id = case.bodies.save_body(board)
    assert case.bodies.find_body(row) == FoundBody(file_id, board)


def test_refused_save_is_surely_not_saved(case: Case) -> None:
    row = case.reserve(board := case.board())
    case.drive.answers["create"] = [404]
    with pytest.raises(FatalError):
        case.bodies.save_body(board)
    assert case.status() == "PENDING"
    assert case.bodies.find_body(row) is None  # 거절되면 바로 내려놓아 기다리지 않는다


@pytest.mark.parametrize("arrived", [True, False])
def test_lost_answer_is_looked_up_by_the_recorded_id(case: Case, arrived: bool) -> None:
    row = case.reserve(board := case.board())
    lost = httpx.ReadTimeout("token-fake")
    case.drive.answers = {"saved": [lost], "metadata": [503]} if arrived else {"upload": [lost] * 2}
    with pytest.raises(RetryableError):
        case.bodies.save_body(board)
    assert (case.status(), len(case.files())) == ("SENT", int(arrived))
    with pytest.raises(RetryableError):  # 늦은 요청이 아직 도착할 수 있다
        case.bodies.find_body(row)
    case.expire()
    before = case.work()
    if arrived:
        assert case.bodies.find_body(row) == FoundBody(case.files()[0]["id"], board)
    else:
        with pytest.raises(ManualRequiredError, match="없습니다"):
            case.bodies.find_body(row)
    assert case.work() == before
    assert case.bodies.save_body(board) == case.files()[0]["id"]
    assert (case.status(), len(case.files())) == ("DONE", 1)


def test_saved_just_before_dying_is_found(case: Case, monkeypatch: pytest.MonkeyPatch) -> None:
    row = case.reserve(board := case.board())

    def dying(*args: Any, **values: Any) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(resources, "done", dying)
        with pytest.raises(Killed):
            case.bodies.save_body(board)
    case.expire()
    assert case.status() == "SENT"
    assert case.bodies.find_body(row) == FoundBody(case.files()[0]["id"], board)


def test_unknown_result_is_left_to_a_person(case: Case) -> None:
    row, _, _ = case.saved()
    case.change_work("status = 'UNKNOWN'")
    before = case.work()
    case.drive.calls.clear()
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        case.bodies.find_body(row)
    assert case.drive.calls == [] and case.work() == before


@pytest.mark.parametrize("work", ["DONE", "PENDING", None])
def test_other_file_in_the_db_stops(case: Case, work: str | None) -> None:
    """DB에 적은 파일 ID를 작업 기록이 뒷받침하지 않으면 어느 쪽도 믿지 않는다."""
    row = case.reserve(case.board())
    if work:
        case.bodies.save_body(case.board())
    if work == "PENDING":
        case.change_work(
            "status = 'PENDING', sent_at = null, claimed_by = 'a', claim_expires_at = now()"
        )
    case.drive.calls.clear()
    with pytest.raises(ManualRequiredError, match="파일이 다릅니다"):
        case.bodies.find_body(replace(row, status="STORED", drive_file_id="other"))
    assert case.drive.calls == []


# ---- 찾은 파일 확인 ----


def _changed(case: Case, name: str) -> dict[str, Any]:
    """Drive의 파일을 이렇게 바꾼다."""
    boards = {
        "다른 버전": case.board(2),
        "다른 내용": case.board(title="비밀 제목"),
        "다른 후보": case.board() | {"candidate_id": "비밀"},
        "내용만 바뀜": case.board() | {"title": "비밀 제목"},
    }
    if name in boards:
        return {"content": json.dumps(boards[name]).encode()}
    changes: dict[str, dict[str, Any]] = {
        "휴지통": {"trashed": True},
        "삭제": {"id": "gone"},
        "이동": {"parentId": "other"},
        "이름": {"title": "other.json"},
        "바이트만 바뀜": {"content": json.dumps(case.board(), indent=1).encode()},
        "빈 파일": {"content": b""},
        "깨진 JSON": {"content": '{"title": "비밀 제목"'.encode()},
        "깨진 글자": {"content": b"\xff\xfe\xfa"},
        "객체가 아님": {"content": '["비밀 제목"]'.encode()},
        "칸이 빠짐": {"content": '{"title": "비밀 제목"}'.encode()},
    }
    return changes[name]


@pytest.mark.parametrize("status", ["DONE", "SENT"])
@pytest.mark.parametrize(
    "name",
    ["다른 버전", "다른 내용", "다른 후보", "내용만 바뀜", "휴지통", "삭제", "이동", "이름"]
    + ["빈 파일", "깨진 JSON", "깨진 글자", "객체가 아님", "칸이 빠짐", "바이트만 바뀜"],
)
def test_changed_file_is_never_returned(case: Case, name: str, status: str) -> None:
    row, _, _ = case.saved()
    if status == "SENT":
        case.change_work("status = 'SENT', claimed_by = 'a', claim_expires_at = now()")
    case.files()[0].update(_changed(case, name))
    before = case.work()
    with pytest.raises(ManualRequiredError) as error:
        case.bodies.find_body(row)
    assert "비밀" not in str(error.value) and case.name in str(error.value)
    assert error.value.__context__ is None or error.value.__suppress_context__
    assert case.work() == before
    ids = _ids(case)
    with pytest.raises(ManualRequiredError) as stopped:
        case.bodies.settle_body(row)
    assert type(stopped.value) is ManualRequiredError
    assert case.status() == "UNKNOWN" and _ids(case) == ids  # 사람이 볼 ID와 해시는 남긴다


def _ids(case: Case) -> list[tuple[Any, ...]]:
    with connect() as conn:
        return conn.execute(
            "select external_id, content_hash, parent_id, sent_at from external_resources"
            " where operation_key like %s",
            (f"%:{case.run_id}%",),
        ).fetchall()


def test_changed_bytes_are_refused_when_saving_too(case: Case) -> None:
    _, board, _ = case.saved()
    case.files()[0].update(_changed(case, "바이트만 바뀜"))
    with pytest.raises(ManualRequiredError):
        case.bodies.save_body(board)
    assert case.status() == "UNKNOWN"


@pytest.mark.parametrize("status", ["DONE", "SENT"])
def test_settling_with_another_file_id_is_unknown(case: Case, status: str) -> None:
    row, _, _ = case.saved()
    if status == "SENT":
        case.change_work("status = 'SENT', claimed_by = 'a', claim_expires_at = now()")
    ids = _ids(case)
    with pytest.raises(ManualRequiredError, match="파일이 다릅니다"):
        case.bodies.settle_body(replace(row, status="STORED", drive_file_id="other"))
    assert case.status() == "UNKNOWN" and _ids(case) == ids


def test_settling_leaves_unsent_and_running_work_alone(case: Case) -> None:
    row = case.reserve(board := case.board())
    assert case.bodies.settle_body(row) is None and case.work() == []
    case.bodies.save_body(board)
    unsent = "status = 'PENDING', sent_at = null, claimed_by = 'a', claim_expires_at = now()"
    case.change_work(unsent)
    before = case.work()
    assert case.bodies.settle_body(row) is None and case.work() == before
    case.change_work(
        "status = 'SENT', sent_at = now(), claim_expires_at = now() + interval '1 minute'"
    )
    before = case.work()
    with pytest.raises(RetryableError):
        case.bodies.settle_body(row)
    assert case.work() == before


def test_work_changed_while_settling_is_tried_again(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """읽은 뒤 맡기 전에 늦은 거절이 적히면, 없는 파일을 보고 UNKNOWN으로 적지 않는다."""
    row, _, _ = case.saved()
    case.change_work("status = 'SENT', claimed_by = 'a', claim_expires_at = now()")
    claim = resources.claim

    def late(*args: Any, **values: Any) -> resources.Claim:
        case.change_work("status = 'PENDING', sent_at = null")
        return claim(*args, **values)

    with monkeypatch.context() as patch:
        patch.setattr(resources, "claim", late)
        with pytest.raises(RetryableError, match="방금"):
            case.bodies.settle_body(row)
    assert case.status() == "PENDING"
    assert case.bodies.settle_body(row) is None  # 바로 내려놓아 기다리지 않는다


@pytest.mark.parametrize(
    "change",
    [{"content_sha256": "0" * 64}, {"candidate_id": "other"}, {"version": 2}],
)
def test_file_of_another_storyboard_is_not_returned(case: Case, change: dict[str, Any]) -> None:
    """형식과 해시가 맞는 콘티여도 요청한 후보, 버전, 해시와 다르면 돌려주지 않는다."""
    row, _, _ = case.saved()
    wrong = replace(row, **change)
    key = resources.operation_key("drive", "storyboard_json", wrong.candidate_id, wrong.version)
    case.change_work(f"operation_key = '{key}'")
    case.files()[0]["title"] = f"{wrong.candidate_id}-v{wrong.version:03}.json"
    try:
        with pytest.raises(ManualRequiredError, match="다른 콘티"):
            case.bodies.find_body(wrong)
    finally:
        with connect() as conn:
            conn.execute("delete from external_resources where operation_key = %s", (key,))


@pytest.mark.parametrize(
    ("status", "answers", "expected"),
    [
        ("DONE", {"metadata": [503]}, RetryableError),
        ("DONE", {"download": [httpx.ReadTimeout("token-fake")]}, RetryableError),
        ("SENT", {"metadata": [429]}, RetryableError),
        ("DONE", {"metadata": [403]}, FatalError),  # 저장된 것은 알지만 볼 권한이 없다
        ("SENT", {"metadata": [403]}, ManualRequiredError),  # 저장됐는지도 모른다
        ("SENT", {"metadata": [404, 404]}, ManualRequiredError),
    ],
)
def test_failed_read_says_nothing_about_the_file(
    case: Case, status: str, answers: dict[str, list[Any]], expected: type[ReelforgeError]
) -> None:
    row, board, file_id = case.saved()
    if status == "SENT":
        case.change_work("status = 'SENT', claimed_by = 'a', claim_expires_at = now()")
    again = {name: list(found) for name, found in answers.items()}
    case.drive.answers = answers
    with pytest.raises(expected) as error:
        case.bodies.find_body(row)
    assert "token-fake" not in str(error.value) and "secret-text" not in str(error.value)
    assert case.bodies.find_body(row) == FoundBody(file_id, board)
    case.drive.answers = again
    with pytest.raises(expected):
        case.bodies.settle_body(row)
    assert case.status() == status  # 읽지 못한 것만으로 UNKNOWN이라고 적지 않는다
    assert case.bodies.settle_body(row) == FoundBody(file_id, board)  # 바로 다시 할 수 있다
    assert case.status() == "DONE"


def test_old_storyboard_is_found_after_the_folder_setting_changes(case: Case) -> None:
    row, board, file_id = case.saved()
    moved = StoryboardBodies(DriveFiles(), "new-folder")
    assert moved.find_body(row) == FoundBody(file_id, board)
    with pytest.raises(FatalError, match="위치"):  # 다른 폴더에 하나 더 만들지 않는다
        moved.save_body(board)
    assert len(case.files()) == 1


# ---- 실제 노드에서 ----


@pytest.mark.parametrize("lose_folder", [True, False])
def test_node_resumes_without_the_ai(
    case: Case, monkeypatch: pytest.MonkeyPatch, lose_folder: bool
) -> None:
    """Drive에 저장한 뒤 DB에 파일 ID를 적기 전에 멈춰도 콘티와 파일은 하나씩이다."""
    world = World()
    node = replace(world.node, save_body=case.bodies.save_body, find_body=case.bodies.settle_body)

    def stop(*args: Any) -> None:
        raise RetryableError("연결 실패")

    with monkeypatch.context() as patch:
        patch.setattr(storyboards, "mark_stored", stop)
        with pytest.raises(RetryableError):
            node(state(run_id=case.run_id))
    assert (len(world.inputs), len(case.files())) == (3, 3)
    if lose_folder:
        shutil.rmtree(world.folder)
    keys = [f"{case.run_id}-{speaker}@1" for speaker in SPEAKERS]
    for _ in range(2):
        done = node(state(run_id=case.run_id))
        assert done["expected"] == keys
        assert set(done["candidates"].values()) == {file["id"] for file in case.files()}
    assert (len(world.inputs), len(case.files())) == (3, 3)


@pytest.mark.parametrize("lose_folder", [True, False])
def test_node_finishes_both_records_after_dying_before_done(
    case: Case, monkeypatch: pytest.MonkeyPatch, lose_folder: bool
) -> None:
    """파일은 저장했는데 완료를 적기 전에 죽고 서버 파일까지 잃어도 두 기록이 모두 끝난다."""
    world = World()
    node = replace(world.node, save_body=case.bodies.save_body, find_body=case.bodies.settle_body)

    def dying(*args: Any, **values: Any) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(resources, "done", dying)
        with pytest.raises(Killed):
            node(state(run_id=case.run_id))
    assert (len(world.inputs), len(case.files())) == (3, 3)
    case.expire()
    if lose_folder:
        shutil.rmtree(world.folder)
    done = node(state(run_id=case.run_id))
    assert set(done["candidates"].values()) == {file["id"] for file in case.files()}
    assert (len(world.inputs), len(case.files())) == (3, 3)
    for speaker in SPEAKERS:
        name = f"{case.run_id}-{speaker}"
        row = storyboards.read(name, 1)
        work = resources.read(resources.operation_key("drive", "storyboard_json", name, 1))
        assert row and work and (row.status, work.status) == ("STORED", "DONE")
        assert row.drive_file_id == work.external_id

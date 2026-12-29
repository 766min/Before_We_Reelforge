"""실행을 돌리며 남긴 기록과 보낸 알림을 본다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from pydantic import TypeAdapter, ValidationError
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_runs import first, on_db, reply, reviewable  # type: ignore[import-not-found]

from adapters import migrate, run_records
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge import graph, runs

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

BODY = "TIL 본문 문장"


@pytest.fixture
def run_id(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "bef70_" + os.urandom(4).hex()
    made_runs.append(name)
    with reviewable(name):
        yield name
    with open_run(name) as saver:
        saver.delete_thread(name)


class Slack:
    """보낸 글을 모은다. error를 주면 보내지 못한다."""

    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[str] = []
        self.error = error

    def send(self, text: str) -> None:
        self.sent.append(text)
        if self.error:
            raise self.error

    @property
    def titles(self) -> list[str]:
        return [text.partition("*")[2].partition("*")[0] for text in self.sent]


def fails(error: BaseException, times: int = 99) -> Callable[[Any], Any]:
    left = iter(range(times))

    def node(s: Any) -> Any:
        if next(left, None) is not None:
            raise error
        return {}

    return node


def run_row(run_id: str) -> Any:
    with connect() as conn:
        return conn.execute(
            "select thread_id, status from workflow_runs where run_id = %s", (run_id,)
        ).fetchone()


def steps(run_id: str) -> list[tuple[str, str]]:
    return [(event.node, event.status) for event in run_records.read(run_id)]


def decided(run_id: str) -> list[run_records.Event]:
    return [event for event in run_records.read(run_id) if event.decision]


def test_whole_run_is_read_in_order(run_id: str) -> None:
    slack, build = Slack(), on_db(Run())
    waiting = runs.start(first(run_id), build, slack)
    assert run_row(run_id) == (run_id, "PENDING_APPROVAL")
    answer = reply(waiting, decision="approve", feedback=BODY)
    runs.answer(run_id, answer, build, slack)

    before = "A01 P01 P02 ADOPT P04 E01 E02 CHECK".split()
    done = [(n, s) for n in before for s in ("STARTED", "SUCCEEDED")]
    assert steps(run_id) == [
        *done,
        ("M01", "STARTED"),
        ("M01", "NOTIFIED"),
        ("M01", "SUCCEEDED"),
        *[(n, s) for n in ("M02", "M03") for s in ("STARTED", "SUCCEEDED")],
        ("H02", "STARTED"),
        ("H02", "WAITING"),
        ("H02", "NOTIFIED"),
        *[(n, s) for n in "H02 S01 S02 B01 V01 F01".split() for s in ("STARTED", "SUCCEEDED")],
        ("END", "NOTIFIED"),
    ]
    assert run_row(run_id) == (run_id, "PUBLISHED")
    (approved,) = decided(run_id)
    assert (approved.node, approved.decision, approved.actor) == ("H02", "approve", "u1")
    assert slack.titles == ["콘티가 정해졌어요", "영상을 확인해 주세요", "인스타그램에 올라갔어요"]
    assert all(run_id in text for text in slack.sent)
    assert BODY not in repr(run_records.read(run_id)) + repr(slack.sent)


def test_wrong_answer_is_not_announced_again(run_id: str) -> None:
    slack, build = Slack(), on_db(Run())
    waiting = runs.start(first(run_id), build, slack)
    runs.answer(run_id, reply(waiting, decision="없는 답"), build, slack)
    assert slack.titles.count("영상을 확인해 주세요") == 1
    assert not decided(run_id)


def test_same_failure_is_announced_once(run_id: str) -> None:
    slack = Slack()
    build = on_db(Run(M02=fails(RetryableError("연결 실패"), times=2)))
    with pytest.raises(RetryableError):
        runs.start(first(run_id), build, slack)
    assert run_row(run_id) == (run_id, "FAILED")
    with pytest.raises(RetryableError):
        runs.proceed(run_id, build, slack)
    runs.proceed(run_id, build, slack)
    assert steps(run_id).count(("M02", "FAILED")) == 2
    assert slack.titles.count("작업이 중간에 멈췄어요") == 1
    assert run_row(run_id) == (run_id, "PENDING_APPROVAL")


def test_reservation_checked_again_is_announced_once(run_id: str) -> None:
    slack, build = Slack(), on_db(Run(V01=lambda s: {"publication": "PENDING"}))
    waiting = runs.start(first(run_id), build, slack)
    runs.answer(run_id, reply(waiting, decision="approve"), build, slack)
    runs.proceed(run_id, build, slack)
    assert run_row(run_id) == (run_id, "SCHEDULED")
    assert slack.titles.count("게시가 예약됐어요") == 1


def test_failed_slack_does_not_stop_the_run(run_id: str, caplog: pytest.LogCaptureFixture) -> None:
    slack = Slack(ManualRequiredError("FAKE_PRIVATE_70"))
    done = runs.start(first(run_id), on_db(Run()), slack)
    assert done.next == ("H02",)
    # 갔는지 모르는 알림은 다시 열어도 자동으로 보내지 않는다
    runs.answer(run_id, reply(done, decision="없는 답"), on_db(Run()), slack)
    assert slack.titles == ["콘티가 정해졌어요", "영상을 확인해 주세요"]
    assert f"알림 전송 실패: 실행 ID {run_id}, CHECK_VIDEO" in caplog.text
    assert "FAKE_PRIVATE_70" not in caplog.text


def test_notice_is_sent_after_the_run_is_unlocked(run_id: str) -> None:
    """Slack이 늦어도 그사이 온 답을 받을 수 있다."""
    build = on_db(Run())
    seen: list[str] = []

    class Answering:
        def send(self, text: str) -> None:
            if "영상을 확인해" in text:
                with open_run(run_id) as saver:
                    seen.append(
                        build(saver).get_state({"configurable": {"thread_id": run_id}}).next[0]
                    )

    runs.start(first(run_id), build, Answering())
    assert seen == ["H02"]


def test_lost_result_record_does_not_repeat_the_reservation(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, slack = Run(), Slack()
    waiting = runs.start(first(run_id), on_db(run), slack)
    finished = run_records.finished

    def broken(run_id: str, node: str, status: Any, **values: Any) -> None:
        if node == "B01":
            raise RetryableError("DB 작업 실패")
        finished(run_id, node, status, **values)

    monkeypatch.setattr(run_records, "finished", broken)
    done = runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert done.values["publication"] == "PUBLISHED" and run.calls.count("B01") == 1


def test_lost_approval_record_is_filled_in_from_the_checkpoint(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """같은 단계의 두 답이 같은 시각이어도 따로 남는다."""
    run, slack = Run(), Slack()
    now = datetime.now(UTC).isoformat()
    monkeypatch.setattr(graph, "_now", lambda: now)
    waiting = runs.start(first(run_id), on_db(run), slack)
    waiting = runs.answer(
        run_id, reply(waiting, decision="redo_video", feedback=BODY), on_db(run), slack
    )

    def broken(*args: Any, **values: Any) -> None:
        raise RetryableError("DB 작업 실패")

    monkeypatch.setattr(run_records, "answered", broken)
    done = runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert [event.decision for event in decided(run_id)] == ["redo_video"]
    assert slack.titles[-1] == "인스타그램에 올라갔어요"
    monkeypatch.undo()
    for _ in range(2):  # 다시 열 때마다 채우지만 한 번만 남는다
        runs.proceed(run_id, on_db(run), slack)
    assert [
        (e.node, e.answer_no, e.target, e.decision, e.actor, e.answered_at) for e in decided(run_id)
    ] == [
        ("H02", number, said["target"], said["decision"], "u1", datetime.fromisoformat(now))
        for number, said in enumerate(done.values["answers"], 1)
    ]
    assert decided(run_id)[1].target == done.values["approval_digest"]
    assert run.calls.count("B01") == 1
    assert slack.titles.count("인스타그램에 올라갔어요") == 1


def broken_put(*args: Any, **values: Any) -> None:
    raise RuntimeError("체크포인트 저장 실패")


def test_unsaved_answer_is_not_recorded(run_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """폐기를 저장하지 못하고 멈춘 뒤 같은 번호와 시각으로 승인하면 승인만 남는다."""
    run, slack = Run(), Slack()
    now = datetime.now(UTC).isoformat()
    monkeypatch.setattr(graph, "_now", lambda: now)
    waiting = runs.start(first(run_id), on_db(run), slack)
    with monkeypatch.context() as patch:
        patch.setattr(PostgresSaver, "put", broken_put)
        # 뒤에서 저장하는 단계의 결과도 저장되기 전에 꺼졌다
        patch.setattr(PostgresSaver, "put_writes", lambda *args, **values: None)
        with pytest.raises(RuntimeError):
            discard = reply(waiting, decision="discard", feedback=BODY)
            runs.answer(run_id, discard, on_db(run), slack)
    assert not decided(run_id)
    runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    for _ in range(2):
        runs.proceed(run_id, on_db(run), slack)
    assert [(e.answer_no, e.decision) for e in decided(run_id)] == [(1, "approve")]
    assert run.calls.count("B01") == 1


def test_run_goes_on_when_only_the_checkpoint_was_not_saved(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """단계의 결과만 저장하고 꺼지면 답은 아직 남기지 않고, 이어 가면 그 답으로 진행한다."""
    run, slack = Run(), Slack()
    waiting = runs.start(first(run_id), on_db(run), slack)
    with monkeypatch.context() as patch:
        patch.setattr(PostgresSaver, "put", broken_put)
        with pytest.raises(RuntimeError):
            runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert not decided(run_id)
    assert run_row(run_id) == (run_id, "PENDING_APPROVAL")
    runs.proceed(run_id, on_db(run), slack)
    assert [(e.answer_no, e.decision) for e in decided(run_id)] == [(1, "approve")]
    assert run.calls.count("B01") == 1 and run_row(run_id) == (run_id, "PUBLISHED")


def test_reservation_is_not_repeated_when_its_checkpoint_was_not_saved(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """예약한 결과만 저장하고 꺼지면, 이어 갈 때 다시 예약하지 않고 그 예약을 확인한다."""
    checked: list[str] = []

    def check(s: Any) -> Any:
        checked.append(s["buffer_post_id"])
        return {"publication": "PUBLISHED", "permalink": "https://example.com/p"}

    run, slack = Run(V01=check), Slack()
    waiting = runs.start(first(run_id), on_db(run), slack)
    put = PostgresSaver.put

    def broken_after_reservation(*args: Any, **values: Any) -> Any:
        return (broken_put if "B01" in run.calls else put)(*args, **values)

    with monkeypatch.context() as patch:
        patch.setattr(PostgresSaver, "put", broken_after_reservation)
        with pytest.raises(RuntimeError):
            runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert run.calls.count("B01") == 1 and not checked
    for _ in range(2):
        runs.proceed(run_id, on_db(run), slack)
    assert run.calls.count("B01") == 1 and checked == ["post"]
    assert [(e.answer_no, e.decision) for e in decided(run_id)] == [(1, "approve")]
    assert run_row(run_id) == (run_id, "PUBLISHED")


def test_record_that_differs_from_the_saved_answer_is_kept_and_reported(
    run_id: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    run, slack = Run(), Slack()
    waiting = runs.start(first(run_id), on_db(run), slack)
    now = datetime.now(UTC).isoformat()
    run_records.answered(
        run_id, "H02", 1, target="x", decision="discard", actor="u1", answered_at=now
    )
    runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert [(e.answer_no, e.decision) for e in decided(run_id)] == [(1, "discard")]
    assert "이미 적힌 기록이 저장된 답과 다릅니다" in caplog.text
    assert run.calls.count("B01") == 1


def test_unchecked_choice_is_not_recorded(run_id: str) -> None:
    build = on_db(Run((90, 90, 50)))
    waiting = runs.start(first(run_id), build, Slack())
    runs.answer(run_id, reply(waiting, decision="discard", selected_id=BODY), build, Slack())
    assert [(e.decision, e.target) for e in decided(run_id)] == [("discard", "")]


def test_unrecorded_notice_does_not_stop_production(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claim_notice = run_records.claim_notice

    def broken(run_id: str, node: str, key: str) -> bool:
        if node == "M01":
            raise RetryableError("DB 작업 실패")
        return claim_notice(run_id, node, key)

    monkeypatch.setattr(run_records, "claim_notice", broken)
    slack = Slack()
    assert runs.start(first(run_id), on_db(Run()), slack).next == ("H02",)
    assert slack.titles == ["영상을 확인해 주세요"]


def test_step_does_not_run_without_a_start_record(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, slack = Run(), Slack()
    waiting = runs.start(first(run_id), on_db(run), slack)
    started = run_records.started

    def broken(run_id: str, node: str, status: str) -> None:
        if node == "B01":
            raise RetryableError("DB 작업 실패")
        started(run_id, node, status)

    monkeypatch.setattr(run_records, "started", broken)
    with pytest.raises(RetryableError):
        runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert "B01" not in run.calls
    monkeypatch.undo()
    runs.proceed(run_id, on_db(run), slack)
    assert run.calls.count("B01") == 1 and run_row(run_id) == (run_id, "PUBLISHED")


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (FatalError(BODY), "FatalError"),
        (ValueError(BODY), "ValueError"),
    ],
)
def test_error_record_has_only_the_kind(
    run_id: str,
    error: Exception,
    expected: str,
) -> None:
    slack = Slack()
    with pytest.raises(type(error)):
        runs.start(first(run_id), on_db(Run(M02=fails(error))), slack)
    (failed,) = [event for event in run_records.read(run_id) if event.status == "FAILED"]
    assert failed.error == expected
    assert str(error) not in slack.sent[-1]


def test_validation_error_keeps_the_body_out(run_id: str) -> None:
    """pydantic 오류의 글은 종류로 시작하지 않고 넣은 값이 그대로 들어 있다."""

    def broken(s: Any) -> Any:
        TypeAdapter(int).validate_python(BODY)

    slack = Slack()
    with pytest.raises(ValidationError):
        runs.start(first(run_id), on_db(Run(M02=broken)), slack)
    assert BODY not in repr(run_records.read(run_id)) + repr(slack.sent)
    assert slack.titles.count("작업이 중간에 멈췄어요") == 1


def test_unknown_result_is_recorded(run_id: str) -> None:
    slack = Slack()
    build = on_db(Run(S01=fails(ManualRequiredError(BODY))))
    waiting = runs.start(first(run_id), build, slack)
    runs.answer(run_id, reply(waiting, decision="approve"), build, slack)
    (event,) = [event for event in run_records.read(run_id) if event.status == "UNKNOWN"]
    assert (event.node, event.error) == ("S01", None)
    assert run_row(run_id) == (run_id, "MANUAL_REQUIRED")
    assert slack.titles[-1] == "제대로 됐는지 확인해 주세요"


def test_video_made_again_does_not_announce_the_storyboard_again(
    run_id: str,
) -> None:
    slack, build = Slack(), on_db(Run())
    waiting = runs.start(first(run_id), build, slack)
    runs.answer(run_id, reply(waiting, decision="redo_video", feedback=BODY), build, slack)
    assert slack.titles == [
        "콘티가 정해졌어요",
        "영상을 확인해 주세요",
        "영상을 확인해 주세요",
    ]


def test_get_run_and_exists(made_runs: list[str]) -> None:
    migrate.run()
    name = "bef37_get_" + os.urandom(4).hex()
    made_runs.append(name)
    assert run_records.get_run(name) is None
    assert run_records.exists(name) is False

    run_records.set_status(name, "DRAFT")
    assert run_records.exists(name) is True
    first_record = run_records.get_run(name)
    assert first_record is not None
    assert (first_record.run_id, first_record.thread_id, first_record.status) == (
        name,
        name,
        "DRAFT",
    )
    assert isinstance(first_record.created_at, datetime)
    assert isinstance(first_record.updated_at, datetime)

    run_records.set_status(name, "PENDING_APPROVAL")
    updated = run_records.get_run(name)
    assert updated is not None
    assert updated.status == "PENDING_APPROVAL"
    assert updated.updated_at >= first_record.updated_at


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_run_id_skips_db(monkeypatch: pytest.MonkeyPatch, blank: str) -> None:
    def fail() -> Any:
        raise AssertionError("DB should not be called for a blank run_id")

    monkeypatch.setattr(run_records, "connect", fail)
    assert run_records.get_run(blank) is None
    assert run_records.exists(blank) is False


def test_list_runs_orders_newest_first(made_runs: list[str]) -> None:
    migrate.run()
    prefix = "bef37_list_" + os.urandom(4).hex()
    older, newer, tie_1, tie_2 = (
        f"{prefix}_older",
        f"{prefix}_newer",
        f"{prefix}_tie_1",
        f"{prefix}_tie_2",
    )
    made_runs.extend((older, newer, tie_1, tie_2))
    rows = [
        (older, "DRAFT", "2099-01-01T00:00:00+00:00"),
        (newer, "PENDING_APPROVAL", "2099-01-02T00:00:00+00:00"),
        (tie_1, "FAILED", "2099-01-03T00:00:00+00:00"),
        (tie_2, "PUBLISHED", "2099-01-03T00:00:00+00:00"),
    ]
    with connect() as conn:
        for name, status, created_at in rows:
            conn.execute(
                "insert into workflow_runs (run_id, thread_id, status, created_at, updated_at)"
                " values (%s, %s, %s, %s, %s)",
                (name, name, status, created_at, created_at),
            )

    listed = run_records.list_runs(limit=4)
    assert [(r.run_id, r.status) for r in listed] == [
        (tie_2, "PUBLISHED"),
        (tie_1, "FAILED"),
        (newer, "PENDING_APPROVAL"),
        (older, "DRAFT"),
    ]
    assert [r.run_id for r in run_records.list_runs(limit=2)] == [tie_2, tie_1]


@pytest.mark.parametrize("limit", [0, -1, 201, True, False])
def test_list_runs_rejects_invalid_limit(monkeypatch: pytest.MonkeyPatch, limit: int) -> None:
    def fail() -> Any:
        raise AssertionError("DB should not be called for an invalid limit")

    monkeypatch.setattr(run_records, "connect", fail)
    with pytest.raises(FatalError, match="조회 개수"):
        run_records.list_runs(limit)

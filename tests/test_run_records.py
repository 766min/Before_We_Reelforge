"""실행을 돌리며 남긴 기록과 보낸 알림을 본다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Any

import pytest
from pydantic import TypeAdapter, ValidationError
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_runs import first, on_db, reply  # type: ignore[import-not-found]

from adapters import migrate, run_records
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge import runs

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

BODY = "TIL 본문 문장"


@pytest.fixture
def run_id(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "bef70_" + os.urandom(4).hex()
    made_runs.append(name)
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
    (decided,) = [event for event in run_records.read(run_id) if event.decision]
    assert (decided.node, decided.decision, decided.actor) == ("H02", "approve", "u1")
    assert slack.titles == ["콘티가 정해졌어요", "영상을 확인해 주세요", "인스타그램에 올라갔어요"]
    assert all(run_id in text for text in slack.sent)
    assert BODY not in repr(run_records.read(run_id)) + repr(slack.sent)


def test_wrong_answer_is_not_announced_again(run_id: str) -> None:
    slack, build = Slack(), on_db(Run())
    waiting = runs.start(first(run_id), build, slack)
    runs.answer(run_id, reply(waiting, decision="없는 답"), build, slack)
    assert slack.titles.count("영상을 확인해 주세요") == 1
    assert not [event for event in run_records.read(run_id) if event.decision]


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


def test_failed_slack_does_not_stop_the_run(run_id: str) -> None:
    slack = Slack(ManualRequiredError("답을 받지 못했습니다."))
    done = runs.start(first(run_id), on_db(Run()), slack)
    assert done.next == ("H02",)
    # 갔는지 모르는 알림은 다시 열어도 자동으로 보내지 않는다
    runs.answer(run_id, reply(done, decision="없는 답"), on_db(Run()), slack)
    assert slack.titles == ["콘티가 정해졌어요", "영상을 확인해 주세요"]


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
    run, slack = Run(), Slack()
    waiting = runs.start(first(run_id), on_db(run), slack)

    def broken(*args: Any, **values: Any) -> None:
        raise RetryableError("DB 작업 실패")

    monkeypatch.setattr(run_records, "finished", broken)
    done = runs.answer(run_id, reply(waiting, decision="approve"), on_db(run), slack)
    assert not [event for event in run_records.read(run_id) if event.decision]
    assert slack.titles[-1] == "인스타그램에 올라갔어요"
    monkeypatch.undo()
    for _ in range(2):  # 다시 열 때마다 채우지만 한 번만 남는다
        runs.proceed(run_id, on_db(run), slack)
    (found,) = [event for event in run_records.read(run_id) if event.decision]
    assert (found.node, found.decision, found.actor) == ("H02", "approve", "u1")
    assert found.answered_at == datetime.fromisoformat(done.values["reviewed_at"])
    assert run.calls.count("B01") == 1
    assert slack.titles.count("인스타그램에 올라갔어요") == 1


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

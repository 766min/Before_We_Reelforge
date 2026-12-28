"""영상 검수의 답이 검수한 영상과 함께 DB에 남는지 본다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, cast

import pytest
from test_graph import Run, checked  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_run_records import (  # type: ignore[import-not-found]
    BODY,
    Slack,
    fails,
    run_id,
    run_row,
)
from test_runs import first, on_db, reply  # type: ignore[import-not-found]

from adapters import videos
from adapters.db import connect
from common.exceptions import ManualRequiredError, RetryableError
from reelforge import runs
from reelforge.state import State

__all__ = ["run_id"]  # pytest가 찾는 fixture다

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class Reviewing:
    """영상 검수를 기다리는 실행."""

    def __init__(self, run_id: str, run: Any | None = None) -> None:
        self.id, self.run, self.slack = run_id, run or Run(), Slack()
        self.now = runs.start(first(run_id), on_db(self.run), self.slack)

    def answer(self, decision: str, **values: object) -> Any:
        said = reply(self.now, decision=decision, **values)
        self.now = runs.answer(self.id, said, on_db(self.run), self.slack)
        return self.now

    def proceed(self) -> Any:
        self.now = runs.proceed(self.id, on_db(self.run), self.slack)
        return self.now

    def recorded(self) -> bool:
        return runs.review_recorded(cast(State, self.now.values))


def saved(run_id: str) -> list[tuple[Any, ...]]:
    return [(r.review_round, r.video_version, r.decision, r.reason) for r in videos.reviews(run_id)]


def boards(run_id: str) -> list[tuple[int, str, int]]:
    return [(v.version, v.candidate_id, v.candidate_version) for v in videos.videos(run_id)]


def broken(*args: object) -> None:
    raise RetryableError("DB 작업 실패")


def test_each_answer_stays_with_its_own_video(run_id: str) -> None:
    review = Reviewing(run_id)
    review.answer("없는 답")
    assert saved(run_id) == []
    review.answer("redo_video", feedback=BODY)
    done = review.answer("approve", feedback=" ")
    assert saved(run_id) == [(1, 1, "redo_video", BODY), (2, 2, "approve", None)]
    assert [v.sha256 for v in videos.videos(run_id)] == [f"{n:064x}" for n in (1, 2)]
    approved = videos.reviews(run_id)[1]
    assert approved.request and approved.request.digest() == done.values["approval_digest"]
    assert approved.reviewer_id == "u1"
    assert approved.reviewed_at == datetime.fromisoformat(done.values["reviewed_at"])
    assert videos.can_book(approved.request)


def test_edited_storyboard_keeps_the_video_of_the_old_one(run_id: str) -> None:
    review = Reviewing(run_id)
    review.answer("edit_conti", feedback=BODY)
    review.answer("approve")
    assert saved(run_id) == [(1, 1, "edit_conti", BODY), (2, 2, "approve", None)]
    assert boards(run_id) == [(1, "a", 1), (2, "a", 2)]


def test_video_approved_twice_keeps_both_approvals(run_id: str) -> None:
    """승인한 뒤 게시 조건이 바뀌면 같은 영상을 다시 승인받는다."""
    changed = Run(S02=lambda s: {"notion_id": "notion", "caption": "바뀐 문구"})
    review = Reviewing(run_id, changed)
    review.answer("approve")
    review.answer("approve")
    assert saved(run_id) == [(1, 1, "approve", None), (2, 1, "approve", None)]
    first_, second = (r.request for r in videos.reviews(run_id))
    assert first_ and second and (first_.caption, second.caption) == ("문구", "바뀐 문구")
    assert videos.can_book(second) and not videos.can_book(first_)
    assert review.recorded() is True


def test_two_rejections_then_an_approval_count_the_videos(run_id: str) -> None:
    review = Reviewing(run_id)
    review.answer("redo_video", feedback=BODY)
    review.answer("edit_conti", feedback=BODY)
    review.answer("approve")
    assert [row[:3] for row in saved(run_id)] == [
        (1, 1, "redo_video"),
        (2, 2, "edit_conti"),
        (3, 3, "approve"),
    ]
    assert boards(run_id) == [(1, "a", 1), (2, "a", 1), (3, "a", 2)]
    assert review.recorded() is True


def test_discarded_video_is_recorded(run_id: str) -> None:
    review = Reviewing(run_id)
    review.answer("discard", feedback=BODY)
    assert saved(run_id) == [(1, 1, "discard", BODY)]
    assert run_row(run_id) == (run_id, "DISCARDED")


def test_unrecorded_discard_is_filled_in_when_opened_again(
    run_id: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    review = Reviewing(run_id)
    sent = len(review.slack.sent)
    with monkeypatch.context() as patch:
        patch.setattr(videos, "add_review", broken)
        review.answer("discard", feedback=BODY)
    assert saved(run_id) == [] and "영상 검수를 남기지 못함" in caplog.text
    assert BODY not in caplog.text
    # 기록하지 못해도 상태는 남는다
    assert run_row(run_id) == (run_id, "DISCARDED") and len(review.slack.sent) == sent
    assert review.recorded() is False
    review.run.calls.clear()
    for _ in range(2):
        review.proceed()
        assert review.recorded() is True
    assert saved(run_id) == [(1, 1, "discard", BODY)]
    assert review.run.calls == [] and review.now.values["decision"] == "discard"


def test_finished_run_is_announced_without_a_review_record(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """다음 단계가 없을 때 검수를 확인하지 못해도 알림은 나간다."""
    review = Reviewing(run_id)
    find = videos.reviews

    def lost(run_id: str) -> Any:
        return broken() if "F01" in review.run.calls else find(run_id)

    monkeypatch.setattr(videos, "reviews", lost)
    review.answer("approve")
    assert run_row(run_id) == (run_id, "PUBLISHED")
    assert review.slack.titles[-1] == "인스타그램에 올라갔어요"


@pytest.mark.parametrize(
    ("decision", "follows"), [("approve", "S01"), ("redo_video", "M01"), ("edit_conti", "P04")]
)
@pytest.mark.parametrize("lost", ["reviews", "add_video", "add_review"])
def test_next_step_waits_until_the_answer_is_recorded(
    run_id: str, monkeypatch: pytest.MonkeyPatch, decision: str, follows: str, lost: str
) -> None:
    """기록하지 못하면 멈추고, 이어 가면 저장된 답을 남긴 뒤 진행한다."""
    review = Reviewing(run_id)
    review.run.calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(videos, lost, broken)
        with pytest.raises(RetryableError):
            review.answer(decision, feedback=BODY)
        with pytest.raises(RetryableError):
            review.proceed()
    assert review.run.calls == [] and saved(run_id) == []
    review.proceed()
    assert review.run.calls[0] == follows
    assert saved(run_id) == [(1, 1, decision, BODY)]


def test_answer_saved_just_before_the_process_died_is_recorded(
    run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    review = Reviewing(run_id)

    def die(*args: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(runs, "_record_answers", die)
        patch.setattr(runs, "_stopped", lambda *args: None)
        with pytest.raises(KeyboardInterrupt):
            review.answer("redo_video", feedback=BODY)
    assert saved(run_id) == []
    review.proceed()
    assert saved(run_id) == [(1, 1, "redo_video", BODY)]
    assert review.now.values["video_version"] == 2


def test_old_answer_is_never_put_on_a_new_video(run_id: str) -> None:
    """새 영상을 만든 뒤에는 옛 답을 남기지 않고, 기록이 빠져 있으면 멈춘다."""
    left = [RetryableError("잠시 안 됨")]

    def images(s: Any) -> Any:
        if s.get("video_version") and left:
            raise left.pop()
        return {"visual_refs": ["visual"]}

    review = Reviewing(run_id, Run(M02=images))
    with pytest.raises(RetryableError):
        review.answer("redo_video", feedback=BODY)
    review.proceed()
    review.proceed()
    review.answer("없는 답")
    assert saved(run_id) == [(1, 1, "redo_video", BODY)] and len(boards(run_id)) == 1

    with connect() as conn:
        for table in ("review_records", "videos"):
            conn.execute(f"delete from {table} where run_id = %s", (run_id,))
    with pytest.raises(ManualRequiredError, match="지금 영상의 것이 아닙니다"):
        review.answer("approve")
    assert saved(run_id) == [] and boards(run_id) == [] and "S01" not in review.run.calls


def test_only_video_reviews_are_counted(run_id: str) -> None:
    checks = iter([checked("ASK", "확인 필요")])
    run = Run(
        check_adoption=lambda s: next(checks, checked("ADOPTED")),
        S01=fails(ManualRequiredError("결과 모름")),
    )
    review = Reviewing(run_id, run)
    assert review.now.interrupts[0].value["stage"] == "H00"
    review.answer("approve", feedback=BODY)
    assert saved(run_id) == []
    review.answer("redo_video", feedback=BODY)
    review.answer("approve")
    assert review.now.interrupts[0].value["stage"] == "CONFIRM"
    sha256 = review.now.values["preview_sha256"]
    review.answer("done", feedback=BODY, drive_file_id="found", sha256=sha256)
    assert [said["stage"] for said in review.now.values["answers"]] == [
        "H00",
        "H02",
        "H02",
        "CONFIRM",
    ]
    assert [row[:3] for row in saved(run_id)] == [(1, 1, "redo_video"), (2, 2, "approve")]


type Rows = list[videos.Review]


def other_terms(rows: Rows) -> Rows:
    assert rows[1].request
    request = rows[1].request.model_copy(update={"caption": "승인하지 않은 문구"})
    return [rows[0], replace(rows[1], request=request)]


def stopped_after_approval(run_id: str) -> Reviewing:
    """영상을 한 번 반려한 뒤 승인했고, 영상을 저장하다 일시 오류로 멈춘 실행."""
    left = [RetryableError("잠시 안 됨")]

    def store(s: Any) -> Any:
        if left:
            raise left.pop()
        return {"drive_file_id": "drive"}

    review = Reviewing(run_id, Run(S01=store))
    review.answer("redo_video", feedback=f" {BODY}\n")
    with pytest.raises(RetryableError):
        review.answer("approve")
    review.run.calls.clear()
    return review


def test_run_stops_when_the_approved_video_file_differs(run_id: str) -> None:
    review = stopped_after_approval(run_id)
    with connect() as conn:
        conn.execute(
            "update videos set sha256 = %s where run_id = %s and version = 2", ("f" * 64, run_id)
        )
    with pytest.raises(ManualRequiredError, match="저장된 답과 다릅니다"):
        review.proceed()
    assert review.run.calls == []


def test_run_stops_when_only_the_saved_approval_digest_differs(run_id: str) -> None:
    review = stopped_after_approval(run_id)
    with connect() as conn:
        conn.execute(
            "update review_records set approval_digest = %s where run_id = %s and review_round = 2",
            ("a" * 64, run_id),
        )
    with pytest.raises(ManualRequiredError, match="저장된 답과 다릅니다"):
        review.proceed()
    assert review.run.calls == []


def test_booked_approval_still_counts_as_recorded(run_id: str) -> None:
    """예약을 시도한 뒤에는 can_book이 거짓이어도 기록이 다른 것이 아니다."""
    review = stopped_after_approval(run_id)
    request = videos.reviews(run_id)[-1].request
    assert request
    videos.save_publication(request, "UNKNOWN")
    assert not videos.can_book(request)
    review.proceed()
    assert review.run.calls[0] == "S01" and review.recorded() is True


@pytest.mark.parametrize("booked_round", [1, 2])
def test_booking_must_point_to_the_last_approval(run_id: str, booked_round: int) -> None:
    """예약한 뒤에는 다시 검수하지 않으므로, 옛 승인을 가리키는 예약은 잘못 복원한 것이다."""
    saves: list[Any] = [{"drive_file_id": "drive"}, RetryableError("잠시 안 됨")]

    def store(s: Any) -> Any:
        result = saves.pop(0) if saves else {"drive_file_id": "drive"}
        if isinstance(result, Exception):
            raise result
        return result

    changed = Run(S01=store, S02=lambda s: {"notion_id": "notion", "caption": "바뀐 문구"})
    review = Reviewing(run_id, changed)
    review.answer("approve")
    with pytest.raises(RetryableError):
        review.answer("approve")
    review.run.calls.clear()
    with connect() as conn:
        conn.execute(
            "insert into publications (run_id, review_round, approval_digest, status)"
            " select run_id, review_round, approval_digest, 'UNKNOWN' from review_records"
            " where run_id = %s and review_round = %s",
            (run_id, booked_round),
        )
    if booked_round == 2:
        review.proceed()
        assert review.run.calls[0] == "S01"
        return
    with pytest.raises(ManualRequiredError, match="저장된 답과 다릅니다"):
        review.proceed()
    assert review.run.calls == []


def test_last_answer_missing_after_booking_is_not_filled_in(run_id: str) -> None:
    review = stopped_after_approval(run_id)
    request = videos.reviews(run_id)[-1].request
    assert request
    videos.save_publication(request, "UNKNOWN")
    state = cast(State, review.proceed().values)
    last = {**runs._video_answers(state)[-1], "answered_at": "2099-01-01T00:00:00+00:00"}
    with pytest.raises(ManualRequiredError, match="저장된 답과 다릅니다"):
        runs.review_recorded(cast(State, {**state, "answers": [*state["answers"], last]}))


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: [replace(rows[0], decision="edit_conti"), rows[1]],
        lambda rows: [replace(rows[0], reviewer_id="u2"), rows[1]],
        lambda rows: [
            replace(rows[0], reviewed_at=rows[0].reviewed_at + timedelta(microseconds=1)),
            rows[1],
        ],
        lambda rows: [replace(rows[0], reason="다른 이유"), rows[1]],
        lambda rows: [rows[0], replace(rows[1], reason="없던 의견")],
        other_terms,
        lambda rows: [rows[0], replace(rows[1], review_round=3)],
        lambda rows: [replace(rows[0], video_version=2), rows[1]],
        lambda rows: [replace(rows[0], video_id="다른 영상"), rows[1]],
        lambda rows: [*rows, rows[1]],
        lambda rows: [],
    ],
    ids=[
        "결정",
        "검수자",
        "시각",
        "이유",
        "없던 이유",
        "승인 해시",
        "회차 번호",
        "영상 버전",
        "영상 ID",
        "더 많음",
        "두 개 빠짐",
    ],
)
def test_run_stops_when_the_records_differ_from_its_answers(
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    change: Callable[[Rows], Rows],
) -> None:
    """이미 다음 단계로 간 실행을 이어 갈 때도 기록이 답과 다르면 그 단계를 돌리지 않는다."""
    review = stopped_after_approval(run_id)
    find = videos.reviews
    with monkeypatch.context() as patch:
        patch.setattr(videos, "reviews", lambda run_id: change(find(run_id)))
        with pytest.raises(ManualRequiredError) as stopped:
            review.proceed()
    assert review.run.calls == [] and len(find(run_id)) == 2
    assert BODY not in str(stopped.value) + caplog.text
    review.proceed()
    assert review.run.calls[0] == "S01"

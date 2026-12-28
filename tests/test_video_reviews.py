"""영상 검수의 답이 검수한 영상과 함께 DB에 남는지 본다. 시험용 DB는 CI에만 있다."""

import os
from datetime import datetime
from typing import Any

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
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge import runs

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
    for _ in range(2):
        review.proceed()
    assert saved(run_id) == [(1, 1, "discard", BODY)]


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
    with pytest.raises(FatalError, match="지금 영상의 것이 아닙니다"):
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

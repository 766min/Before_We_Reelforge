"""영상 판본, 검수, 게시 기록을 docs/schema.md의 기준대로 남기는지 본다. DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from adapters import migrate, run_records
from adapters.db import connect
from adapters.videos import (
    Decision,
    Publication,
    Review,
    Video,
    add_review,
    add_video,
    can_book,
    publication,
    reviews,
    save_publication,
    stored,
    videos,
)
from common.exceptions import FatalError
from reelforge.contracts.publication import PublicationRequest

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

DUE = "2099-01-01T00:00:00+00:00"
SENT = datetime(2099, 1, 1, 0, 7, 42, tzinfo=UTC)
REEL = "https://www.instagram.com/reel/fake/"


@pytest.fixture
def run() -> Iterator[str]:
    """시험마다 다른 실행. 검수자 ID와 콘티 ID로도 쓴다."""
    migrate.run()
    name = "run-" + os.urandom(4).hex()
    run_records.set_status(name, "DRAFT")
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (name, f"{name}@example.com", name),
        )
        conn.execute(
            "insert into storyboard_candidates (candidate_id, run_id, speaker_id)"
            " values (%s, %s, 'minji')",
            (name, name),
        )
        conn.execute(
            "insert into storyboard_versions (candidate_id, version, content_sha256, status,"
            " til_version) values (%s, 1, %s, 'RESERVED', 'til@1')",
            (name, "c" * 64),
        )
    yield name
    with connect() as conn:
        for table in ("publications", "review_records", "videos"):
            conn.execute(f"delete from {table} where run_id = %s", (name,))
        conn.execute("delete from storyboard_versions where candidate_id = %s", (name,))
        conn.execute("delete from storyboard_candidates where candidate_id = %s", (name,))
        conn.execute("delete from users where user_id = %s", (name,))
        conn.execute("delete from workflow_runs where run_id = %s", (name,))


def made(run: str, version: int = 1) -> Video:
    video = Video(run, f"{run}-video", version, run, 1, f"{version:064x}")
    add_video(video)
    return video


def asked(video: Video, **changed: Any) -> PublicationRequest:
    values: dict[str, Any] = {
        "run_id": video.run_id,
        "video_id": video.video_id,
        "video_version": video.version,
        "video_sha256": video.sha256,
        "caption": "문구",
        "channel_id": "channel",
        "publish_at": DUE,
    }
    return PublicationRequest(**(values | changed))


def answer(video: Video, number: int, decision: Decision = "approve", **changed: Any) -> Review:
    approves = decision == "approve"
    return Review(
        video.run_id,
        number,
        video.video_id,
        video.version,
        decision,
        reviewer_id=video.run_id,
        reviewed_at=datetime(2026, 12, 28, 1, number, tzinfo=UTC),
        reason=None if approves else "자막이 틀림",
        request=asked(video, **changed) if approves else None,
    )


def test_remaking_keeps_the_old_video_and_the_reason(run: str) -> None:
    first = made(run)
    rejected = answer(first, 1, "redo_video")
    add_review(rejected)
    second = made(run, 2)
    accepted = answer(second, 2)
    add_review(accepted)
    stored(second.video_id, 2, f"{run}-file")
    assert videos(run) == [first, replace(second, drive_file_id=f"{run}-file")]
    assert reviews(run) == [rejected, accepted]


def test_video_already_saved_is_not_replaced(run: str) -> None:
    video = made(run)
    with pytest.raises(FatalError, match="CheckViolation"):
        stored(video.video_id, 1, "")  # State에서는 빈 글이 아직 저장하지 않았다는 뜻이다
    stored(video.video_id, 1, f"{run}-file")
    stored(video.video_id, 1, f"{run}-file")
    add_video(video)  # 저장한 뒤 다시 불러도 파일 ID가 남는다
    with pytest.raises(FatalError, match="다른 영상"):
        add_video(replace(video, sha256="f" * 64))
    with pytest.raises(FatalError, match="다른 영상"):
        add_video(replace(video, drive_file_id=f"{run}-other"))
    add_video(replace(video, drive_file_id=f"{run}-file"))
    for version, file in ((1, f"{run}-other"), (2, f"{run}-file")):
        with pytest.raises(FatalError, match="다른 파일"):
            stored(video.video_id, version, file)
    assert videos(run) == [replace(video, drive_file_id=f"{run}-file")]


def test_video_of_another_run_storyboard_is_not_saved(run: str) -> None:
    other = f"{run}-other"
    run_records.set_status(other, "DRAFT")
    try:
        with pytest.raises(FatalError, match="ForeignKeyViolation"):
            add_video(Video(other, f"{other}-video", 1, run, 1, "a" * 64))
        assert videos(other) == []
    finally:
        with connect() as conn:
            conn.execute("delete from videos where run_id = %s", (other,))
            conn.execute("delete from workflow_runs where run_id = %s", (other,))


@pytest.mark.parametrize(("name", "version"), [("a-video", 1), ("a-video", 2), ("video", 3)])
def test_run_has_one_video_made_in_order(run: str, name: str, version: int) -> None:
    video = made(run)
    add_review(answer(video, 1))
    with pytest.raises(FatalError, match="버전"):
        add_video(replace(video, video_id=f"{run}-{name}", version=version, sha256="f" * 64))
    assert videos(run) == [video] and can_book(asked(video))


def test_same_answer_sent_together_is_one_round(run: str) -> None:
    video = made(run)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(add_review, [answer(video, 1)] * 4))
    assert reviews(run) == [answer(video, 1)]
    with pytest.raises(FatalError, match="다른 답"):
        add_review(answer(video, 1, "discard"))
    for number in (0, 3):
        with pytest.raises(FatalError, match="빠졌습니다"):
            add_review(answer(video, number))
    assert len(reviews(run)) == 1


@pytest.mark.parametrize(
    "changed", [{"video_sha256": "f" * 64}, {"publish_at": "2099-01-01T09:00:00+09:00"}]
)
def test_approval_that_cannot_be_checked_later_is_not_saved(
    run: str, changed: dict[str, Any]
) -> None:
    with pytest.raises(FatalError, match="UTC"):
        add_review(answer(made(run), 1, **changed))
    assert reviews(run) == []


def test_rejection_needs_a_reason(run: str) -> None:
    with pytest.raises(FatalError, match="CheckViolation"):
        add_review(replace(answer(made(run), 1, "discard"), reason=None))
    assert reviews(run) == []


@pytest.mark.parametrize(
    "changed",
    [
        {"video_sha256": "f" * 64},
        {"caption": "고친 문구"},
        {"channel_id": "other"},
        {"publish_at": "2099-01-02T00:00:00+00:00"},
    ],
)
def test_anything_changed_after_approval_needs_a_new_one(run: str, changed: dict[str, Any]) -> None:
    video = made(run)
    add_review(answer(video, 1))
    assert can_book(asked(video))
    assert not can_book(asked(video, **changed))
    with pytest.raises(FatalError, match="다시 승인"):
        save_publication(asked(video, **changed), "SCHEDULED", buffer_post_id=run)
    assert publication(run) is None


def test_approval_with_another_saved_digest_cannot_be_booked(run: str) -> None:
    video = made(run)
    add_review(answer(video, 1))
    with connect() as conn:  # 복원이나 손으로 채워 저장한 해시만 다른 경우
        conn.execute(
            "update review_records set approval_digest = %s where run_id = %s", ("a" * 64, run)
        )
    assert not can_book(asked(video))
    with pytest.raises(FatalError, match="다시 승인"):
        save_publication(asked(video), "UNKNOWN")
    assert publication(run) is None


def test_old_approval_is_not_used(run: str) -> None:
    video = made(run)
    assert not can_book(asked(video))
    add_review(answer(video, 1))
    later: dict[str, Any] = {"publish_at": "2099-01-02T00:00:00+00:00"}
    add_review(answer(video, 2, **later))  # 시각이 지나 같은 영상을 다시 승인했다
    assert not can_book(asked(video)) and can_book(asked(video, **later))
    made(run, 2)
    assert not can_book(asked(video, **later))
    add_review(answer(video, 3, "discard"))
    assert not can_book(asked(video, **later))


def test_unknown_time_stays_empty_until_it_is_known(run: str) -> None:
    video = made(run)
    add_review(answer(video, 1))
    request = asked(video)
    booked = Publication(run, request.digest(), "SCHEDULED", f"{run}-post")
    for _ in range(2):
        assert save_publication(request, "SCHEDULED", buffer_post_id=f"{run}-post") == booked
    published = save_publication(request, "PUBLISHED")
    assert published == publication(run) == replace(booked, status="PUBLISHED")
    full = replace(published, published_at=SENT, permalink=REEL)
    assert save_publication(request, "PUBLISHED", published_at=SENT, permalink=REEL) == full
    assert save_publication(request, "PUBLISHED") == full
    with pytest.raises(FatalError, match="permalink"):
        save_publication(request, "PUBLISHED", permalink=REEL + "other")
    for status in ("SCHEDULED", "UNKNOWN"):
        with pytest.raises(FatalError, match="되돌리지"):
            save_publication(request, status)
    assert publication(run) == full and not can_book(request)


def test_unknown_booking_blocks_another_one(run: str) -> None:
    video = made(run)
    add_review(answer(video, 1))
    save_publication(asked(video), "UNKNOWN")
    assert not can_book(asked(video))
    again: dict[str, Any] = {"publish_at": "2099-01-02T00:00:00+00:00"}
    add_review(answer(video, 2, **again))
    assert not can_book(asked(video, **again))
    with pytest.raises(FatalError, match="이미 예약"):
        save_publication(asked(video, **again), "SCHEDULED", buffer_post_id=f"{run}-post")
    found = save_publication(asked(video), "SCHEDULED", buffer_post_id=f"{run}-post")
    assert publication(run) == found


@pytest.mark.parametrize(
    ("status", "values"),
    [
        ("SCHEDULED", {}),
        ("SCHEDULED", {"buffer_post_id": ""}),
        ("SCHEDULED", {"buffer_post_id": "post", "published_at": SENT}),
        ("PUBLISHED", {"published_at": SENT, "permalink": REEL}),
        ("FAILED", {"permalink": REEL}),
    ],
)
def test_result_that_does_not_fit_its_status_is_not_saved(
    run: str, status: Any, values: dict[str, Any]
) -> None:
    video = made(run)
    add_review(answer(video, 1))
    with pytest.raises(FatalError, match="CheckViolation"):
        save_publication(asked(video), status, **values)
    assert publication(run) is None


def test_rejected_review_cannot_be_published_even_by_sql(run: str) -> None:
    add_review(answer(made(run), 1, "discard"))
    with pytest.raises(FatalError, match="ForeignKeyViolation"), connect() as conn:
        conn.execute(
            "insert into publications (run_id, review_round, approval_digest, status)"
            " values (%s, 1, %s, 'UNKNOWN')",
            (run, "a" * 64),
        )


def test_cancelled_publication_transitions_and_preserves_post_id(run: str) -> None:
    video = made(run)
    add_review(answer(video, 1))
    request = asked(video)
    booked = save_publication(request, "SCHEDULED", buffer_post_id=f"{run}-post")
    cancelled = save_publication(request, "CANCELLED")
    assert cancelled == publication(run) == replace(booked, status="CANCELLED")
    assert save_publication(request, "CANCELLED") == cancelled

    for forbidden in ("SCHEDULED", "FAILED", "UNKNOWN"):
        with pytest.raises(FatalError, match="취소된 예약"):
            save_publication(request, forbidden)
    assert publication(run) == cancelled

    published = save_publication(request, "PUBLISHED", published_at=SENT, permalink=REEL)
    assert (
        published
        == publication(run)
        == replace(cancelled, status="PUBLISHED", published_at=SENT, permalink=REEL)
    )
    with pytest.raises(FatalError, match="되돌리지"):
        save_publication(request, "CANCELLED")

"""영상 판본, 검수, 게시 결과를 DB에 남긴다. 규칙은 docs/schema.md의 "영상"부터 "게시 상태"까지다.

add_video → add_review → can_book → save_publication(UNKNOWN) → Buffer 예약 → save_publication
순서로 부른다.
같은 값으로 다시 불러도 행이 늘지 않고, 이미 적은 값과 다르면 FatalError를 낸다.
"""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from psycopg import Connection

from common.exceptions import FatalError
from reelforge.contracts.publication import PublicationRequest

from .db import connect
from .settings import LOCK_TIMEOUT

Decision = Literal["approve", "redo_video", "edit_conti", "discard"]
Status = Literal["SCHEDULED", "PUBLISHED", "CANCELLED", "FAILED", "UNKNOWN"]


@dataclass(frozen=True)
class Video:
    run_id: str
    video_id: str
    version: int
    candidate_id: str
    candidate_version: int
    sha256: str
    drive_file_id: str | None = None


@dataclass(frozen=True)
class Review:
    """H02에서 받아들인 답 하나."""

    run_id: str
    review_round: int  # 그 실행의 answers에서 H02 답만 센 순번. 1부터다
    video_id: str
    video_version: int
    decision: Decision
    reviewer_id: str
    reviewed_at: datetime
    reason: str | None = None  # 반려하면 꼭 있어야 한다. 빈 글은 받지 않는다
    request: PublicationRequest | None = None  # 승인한 게시 조건. 반려면 None


@dataclass(frozen=True)
class Publication:
    run_id: str
    approval_digest: str
    status: Status
    buffer_post_id: str | None = None
    published_at: datetime | None = None
    permalink: str | None = None
    scheduled_at: datetime | None = None
    asset_id: str | None = None


def add_video(video: Video) -> None:
    """만든 영상을 남긴다. 실행 하나에 영상 ID는 하나고, 다시 만들면 버전만 1 올려 부른다."""
    with connect() as conn:
        _lock(conn, video.run_id)
        made = _videos(conn, video.run_id)
        saved = made[video.version - 1 : video.version]
        if not saved:
            if video.version != len(made) + 1 or (made and made[0].video_id != video.video_id):
                raise FatalError(
                    f"이 실행의 다음 버전이 아닙니다: {video.video_id}@{video.version}"
                )
            conn.execute(
                "insert into videos (run_id, video_id, version, candidate_id, candidate_version,"
                " sha256, drive_file_id) values (%s, %s, %s, %s, %s, %s, %s)",
                _values(video),
            )
        elif video not in (saved[0], replace(saved[0], drive_file_id=None)):
            raise FatalError(f"같은 버전에 다른 영상이 있습니다: {video.video_id}@{video.version}")


def stored(video_id: str, version: int, drive_file_id: str) -> None:
    """Drive에 저장한 것을 확인한 뒤 적는다."""
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        changed = conn.execute(
            "update videos set drive_file_id = %s where (video_id, version) = (%s, %s)"
            " and coalesce(drive_file_id, %s) = %s",
            (drive_file_id, video_id, version, drive_file_id, drive_file_id),
        ).rowcount
    if not changed:
        raise FatalError(f"영상이 없거나 다른 파일로 저장했습니다: {video_id}@{version}")


def add_review(review: Review) -> None:
    """받아들인 답을 남긴다. 저장 결과를 확인한 답과 거절한 답은 넘기지 않는다."""
    if (review.decision == "approve") != (review.request is not None):
        raise FatalError("승인할 때만 게시 조건을 남깁니다.")
    with connect() as conn:
        _lock(conn, review.run_id)
        saved = _reviews(conn, review.run_id)
        if 1 <= review.review_round <= len(saved):
            if saved[review.review_round - 1] != review:
                raise FatalError(f"같은 검수 회차에 다른 답이 있습니다: {review.review_round}")
            return
        if review.review_round != len(saved) + 1:
            raise FatalError(f"앞의 검수 기록이 빠졌습니다: {len(saved) + 1}")
        request = review.request
        conn.execute(
            "insert into review_records (run_id, review_round, video_id, video_version, decision,"
            " reviewer_id, reviewed_at, reason, caption, channel_id, publish_at, approval_digest,"
            " publish_asap)"
            " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                *_values(review)[:-1],
                request and request.caption,
                request and request.channel_id,
                request and datetime.fromisoformat(request.publish_at),
                request and request.digest(),
                bool(request and request.publish_asap),
            ),
        )
        # 승인 해시는 시각의 표기까지 구분한다. DB에서 읽어 다시 계산할 수 없는 승인은 남기지 않는다
        if _reviews(conn, review.run_id)[-1] != review:
            raise FatalError(
                "승인한 대상이 검수한 영상과 다르거나 게시 시각이 UTC 표기가 아닙니다."
            )


def can_book(request: PublicationRequest) -> bool:
    """예약을 시도한 적이 없고, 지금 영상과 게시 조건이 마지막 승인 그대로인지.

    동시에 부른 둘 다 참일 수 있다. 부르는 쪽이 resources.claim으로 작업을 맡은 뒤에 확인한다.
    """
    with connect() as conn:
        if _publication(conn, request.run_id):
            return False
        return _approved_round(conn, request) is not None


def save_publication(
    request: PublicationRequest,
    status: Status,
    *,
    buffer_post_id: str | None = None,
    published_at: datetime | None = None,
    permalink: str | None = None,
    scheduled_at: datetime | None = None,
    asset_id: str | None = None,
) -> Publication:
    """예약하거나 조회한 결과를 적는다. 모르는 값은 None으로 넘기면 이미 적은 값을 지우지 않는다.

    published_at에는 Buffer가 준 실제 게시 시각만 넣는다. PUBLISHED는 다른 상태로 되돌리지 않는다.
    """
    new = Publication(
        request.run_id,
        request.digest(),
        status,
        buffer_post_id,
        published_at,
        permalink,
        scheduled_at,
        asset_id,
    )
    with connect() as conn:
        _lock(conn, request.run_id)
        old = _publication(conn, request.run_id)
        if old is None:
            review_round = _approved_round(conn, request)
            if review_round is None:
                raise FatalError(
                    "마지막으로 승인한 영상이나 게시 조건과 다릅니다. 다시 승인받으세요."
                )
            conn.execute(
                "insert into publications (run_id, approval_digest, status, buffer_post_id,"
                " published_at, permalink, scheduled_at, asset_id, review_round)"
                " values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (*_values(new), review_round),
            )
            return new
        if old.approval_digest != new.approval_digest:
            raise FatalError("이 실행은 다른 승인으로 이미 예약했습니다.")
        if old.status == "PUBLISHED" and status != "PUBLISHED":
            raise FatalError("이미 게시된 기록은 되돌리지 않습니다.")
        if old.status == "CANCELLED" and status not in ("CANCELLED", "PUBLISHED"):
            raise FatalError("취소된 예약은 다시 예약 상태로 되돌리지 않습니다.")
        for name in ("buffer_post_id", "published_at", "permalink", "scheduled_at", "asset_id"):
            before, after = getattr(old, name), getattr(new, name)
            if after is None:
                new = replace(new, **{name: before})
            elif before not in (None, after):
                raise FatalError(f"이미 적힌 게시 기록과 다릅니다: {name}")
        conn.execute(
            "update publications set"
            " (status, buffer_post_id, published_at, permalink, scheduled_at, asset_id)"
            " = (%s, %s, %s, %s, %s, %s) where run_id = %s",
            (*_values(new)[2:], new.run_id),
        )
        return new


def retire_publication(request: PublicationRequest, actor: str) -> None:
    """만들기 전에 거절된 예약의 게시 기록을 이력으로 옮긴다. 그래야 새 승인으로 다시 예약한다.

    보낸 적이 없는지는 부르는 쪽이 작업 기록으로 확인한다. 게시물 ID나 게시 근거가 있으면 거절한다.
    """
    with connect() as conn:
        _lock(conn, request.run_id)
        moved = conn.execute(
            "with old as (delete from publications where run_id = %s and approval_digest = %s"
            " and status = 'FAILED' and buffer_post_id is null and published_at is null"
            " and permalink is null"
            " returning run_id, review_round, approval_digest, scheduled_at, asset_id)"
            " insert into publication_retries"
            " (run_id, review_round, approval_digest, scheduled_at, asset_id, actor)"
            " select run_id, review_round, approval_digest, scheduled_at, asset_id, %s from old",
            (request.run_id, request.digest(), actor),
        )
        if not moved.rowcount:
            raise FatalError("다시 예약할 수 있는 거절 기록이 아닙니다.")


def save_rebook_card(run_id: str, review_round: int, shown: datetime | None) -> None:
    """이 회차로 다시 예약하기 직전에 카드에서 확인한 예약 시각을 남긴다."""
    with connect() as conn:
        conn.execute(
            "insert into publication_rebook_cards (run_id, review_round, scheduled_at)"
            " values (%s, %s, %s) on conflict (run_id, review_round)"
            " do update set scheduled_at = excluded.scheduled_at",
            (run_id, review_round, shown),
        )


def rebook_card(run_id: str, review_round: int) -> list[datetime | None]:
    """그 회차에 남긴 카드 시각. 남긴 적이 없으면 빈 목록이다."""
    with connect() as conn:
        rows = conn.execute(
            "select scheduled_at from publication_rebook_cards"
            " where run_id = %s and review_round = %s",
            (run_id, review_round),
        ).fetchall()
    return [row[0] for row in rows]


def forget_rebook_card(run_id: str, review_round: int) -> None:
    """카드에 새 시각을 적었다. 그 전 시각은 더는 근거가 아니다."""
    with connect() as conn:
        conn.execute(
            "delete from publication_rebook_cards where run_id = %s and review_round = %s",
            (run_id, review_round),
        )


def videos(run_id: str) -> list[Video]:
    """이 실행에서 만든 모든 판본. 오래된 순서다."""
    with connect() as conn:
        return _videos(conn, run_id)


def reviews(run_id: str) -> list[Review]:
    """이 실행의 모든 검수. 오래된 순서다."""
    with connect() as conn:
        return _reviews(conn, run_id)


def publication(run_id: str) -> Publication | None:
    """예약을 시도한 적이 없으면 None이다."""
    with connect() as conn:
        return _publication(conn, run_id)


def _values(record: Video | Review | Publication) -> tuple[Any, ...]:
    return tuple(getattr(record, name) for name in record.__dataclass_fields__)


def _lock(conn: Connection[tuple[Any, ...]], run_id: str) -> None:
    """같은 실행의 영상, 검수, 게시 기록은 한 번에 하나씩 쓴다."""
    conn.execute(LOCK_TIMEOUT)
    if not conn.execute(
        "select 1 from workflow_runs where run_id = %s for no key update", (run_id,)
    ).rowcount:
        raise FatalError(f"없는 실행입니다: {run_id}")


def _videos(conn: Connection[tuple[Any, ...]], run_id: str) -> list[Video]:
    rows = conn.execute(
        "select run_id, video_id, version, candidate_id, candidate_version, sha256, drive_file_id"
        " from videos where run_id = %s order by version",
        (run_id,),
    )
    return [Video(*row) for row in rows]


def _reviews(conn: Connection[tuple[Any, ...]], run_id: str) -> list[Review]:
    rows = conn.execute(
        "select r.run_id, review_round, r.video_id, video_version, decision, reviewer_id,"
        " reviewed_at, reason, sha256, caption, channel_id, publish_at, publish_asap"
        " from review_records r"
        " join videos v on (v.video_id, v.version) = (r.video_id, r.video_version)"
        " where r.run_id = %s order by review_round",
        (run_id,),
    ).fetchall()
    return [
        replace(Review(*row[:8]), request=_request(row) if row[4] == "approve" else None)
        for row in rows
    ]


def _request(row: tuple[Any, ...]) -> PublicationRequest:
    return PublicationRequest(
        run_id=row[0],
        video_id=row[2],
        video_version=row[3],
        video_sha256=row[8],
        caption=row[9],
        channel_id=row[10],
        publish_at=row[11].astimezone(UTC).isoformat(),
        publish_asap=row[12],
    )


def _approved_round(conn: Connection[tuple[Any, ...]], request: PublicationRequest) -> int | None:
    last = _reviews(conn, request.run_id)[-1:]
    made = _videos(conn, request.run_id)
    # 승인한 뒤 영상을 다시 만들었으면 옛 영상의 승인을 쓰지 않는다
    if not (last and last[0].request == request and made[-1].version == request.video_version):
        return None
    # 복원이나 채워 넣기로 저장한 해시만 다를 수 있다. 예약한 뒤 publications의 외래키에서 알면 늦다
    same = conn.execute(
        "select 1 from review_records where (run_id, review_round, approval_digest) = (%s, %s, %s)",
        (request.run_id, last[0].review_round, request.digest()),
    ).rowcount
    return last[0].review_round if same else None


def _publication(conn: Connection[tuple[Any, ...]], run_id: str) -> Publication | None:
    row = conn.execute(
        "select run_id, approval_digest, status, buffer_post_id, published_at, permalink,"
        " scheduled_at, asset_id"
        " from publications where run_id = %s",
        (run_id,),
    ).fetchone()
    return Publication(*row) if row else None

"""B01과 V01을 기존 영상 원장, 외부 작업 기록, 게시 포트에 연결한다."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from adapters import resources, videos
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.publisher import (
    Immediately,
    Publisher,
    ScheduleExpired,
    storable_permalink,
)

from .contracts.publication import Approval, PublicationRequest, VideoRef
from .graph import Update
from .state import State


def _approved_request(s: State) -> tuple[PublicationRequest, Approval]:
    try:
        request = PublicationRequest(
            run_id=s["run_id"],
            video_id=s["video_id"],
            video_version=s["video_version"],
            video_sha256=s["preview_sha256"],
            caption=s["caption"],
            channel_id=s["channel_id"],
            publish_at=s["publish_at"],
            publish_asap=s.get("publish_asap", False),
        )
        approval = Approval(
            approval_digest=s["approval_digest"],
            reviewer_id=s["reviewer_id"],
            reviewed_at=s["reviewed_at"],
        )
    except (KeyError, ValidationError):
        raise FatalError("영상 또는 게시 승인에 필요한 정보가 없습니다.") from None
    if s.get("decision") != "approve" or s.get("qc") is not True or not approval.covers(request):
        raise FatalError("현재 영상과 게시 조건을 다시 승인받으세요.")
    return request, approval


def _target(request: PublicationRequest) -> str:
    # 같은 승인이라면 체크포인트가 사라져도 같은 작업이다. 실행 전체에는 원장 행이 한 건뿐이다.
    return f"{request.run_id}:{request.digest()}"


def read_booking(s: State) -> resources.Record | None:
    """복구 도구가 현재 실행 및 승인과 일치하는 예약 작업을 읽을 때 사용한다."""
    request, _ = _approved_request(s)
    key = resources.operation_key("buffer", "publication", _target(request), request.video_version)
    record = resources.read(key)
    if record and record.content_hash != request.digest():
        raise ManualRequiredError("예약 작업의 승인 해시가 다릅니다.")
    return record


def _ledger(request: PublicationRequest) -> videos.Publication | None:
    entry = videos.publication(request.run_id)
    if entry and entry.approval_digest != request.digest():
        raise ManualRequiredError("이 실행에는 다른 승인으로 기록한 예약 작업이 있습니다.")
    return entry


def _approved_video(s: State, request: PublicationRequest, approval: Approval) -> VideoRef:
    made = videos.videos(request.run_id)
    reviews = videos.reviews(request.run_id)
    if not made or not reviews:
        raise FatalError("저장된 영상과 승인 이력을 확인할 수 없습니다.")
    video, review = made[-1], reviews[-1]
    if (
        review.decision != "approve"
        or review.request != request
        or review.reviewer_id != approval.reviewer_id
        or review.reviewed_at != datetime.fromisoformat(approval.reviewed_at)
    ):
        raise FatalError("현재 게시 조건과 마지막 승인 이력이 다릅니다.")
    if not video.drive_file_id or video.drive_file_id != s.get("drive_file_id"):
        raise FatalError("현재 Drive ID와 승인한 영상의 저장 기록이 다릅니다.")
    selected_id = s.get("selected_id")
    selected = s.get("results", {}).get(selected_id) if selected_id else None
    if not selected or (selected.get("candidate_id"), selected.get("revision")) != (
        video.candidate_id,
        video.candidate_version,
    ):
        raise FatalError("승인한 영상을 만든 콘티와 현재 선택한 콘티 판본이 다릅니다.")
    ref = VideoRef(
        run_id=video.run_id,
        video_id=video.video_id,
        version=video.version,
        candidate_id=video.candidate_id,
        candidate_version=video.candidate_version,
        drive_file_id=video.drive_file_id,
        sha256=video.sha256,
    )
    if not request.matches(ref) or not s.get("notion_id"):
        raise FatalError("승인한 영상 판본과 저장 결과를 확인하세요.")
    return ref


@dataclass(frozen=True)
class BookingNode:
    """B01. S01과 S02가 저장한 영상과 카드를 받아 예약을 최대 한 번 시도한다.

    read_video는 전달한 VideoRef의 Drive 파일을 새로 읽는다. can_share는 현재 원문,
    TIL 및 콘티의 전송 조건을 다시 확인한다. 두 함수는 읽기 전용이다.
    """

    publisher: Publisher
    read_video: Callable[[VideoRef], bytes]
    can_share: Callable[[State], bool]

    def __call__(self, s: State) -> Update:
        request, approval = _approved_request(s)
        existing = _ledger(request)
        if existing is None:
            video = _approved_video(s, request, approval)
        claim = resources.claim(
            "buffer",
            "publication",
            _target(request),
            request.video_version,
            content_hash=request.digest(),
            run_id=request.run_id,
        )
        if claim.status == "DONE":
            return self._resume(s, request, claim)
        if claim.status == "SENT":
            if request.publish_asap and existing and existing.asset_id:
                return self._adopt(request, claim, existing)
            resources.unknown(claim)
            raise ManualRequiredError("이전 Buffer 요청의 결과를 확인해야 합니다.")
        if existing is not None:
            resources.release(claim)
            if existing.status == "FAILED" and existing.buffer_post_id is None:
                return {"publication": "FAILED"}
            raise ManualRequiredError("기존 예약 의도를 확인해야 합니다.")

        def before_create() -> None:
            _approved_video(s, request, approval)
            if self.can_share(s) is not True:
                raise FatalError(
                    "업로드 중 공유 조건이 바뀌었습니다. 게시물을 예약하지 않았습니다."
                )
            # 바로 올리기는 되돌릴 수 없어, 느릴 수 있는 공유 확인 뒤에 승인을 마지막으로 본다
            _approved_video(s, request, approval)
            resources.extend(claim)

        try:
            if not videos.can_book(request):
                raise FatalError("저장된 승인으로 예약할 수 없습니다.")
            due = datetime.fromisoformat(request.publish_at)
            # 지난 시각은 게시 어댑터가 ScheduleExpired로 거절해 다른 거절과 같은 기록이 남는다
            if due.microsecond:
                raise FatalError("초 단위의 게시 시각을 다시 승인받으세요.")
            content = self.read_video(video)
            if not content or sha256(content).hexdigest() != request.video_sha256:
                raise FatalError("Drive 영상의 내용이 승인본과 다릅니다. 다시 승인받으세요.")
            with TemporaryDirectory(prefix="reelforge-booking-") as directory:
                path = Path(directory) / "approved.mp4"
                path.write_bytes(content)
                if self.can_share(s) is not True:
                    raise FatalError("원문, TIL 또는 콘티의 현재 공유 조건을 확인하세요.")
                # 소유권과 전송 기록을 함께 검사한 뒤에만 게시 원장을 바꾼다.
                sent = resources.mark_sent(claim)
                videos.save_publication(request, "UNKNOWN")
                resources.extend(claim)

                def record(asset_id: str) -> None:
                    now = datetime.now(UTC).replace(microsecond=0)
                    videos.save_publication(request, "UNKNOWN", scheduled_at=now, asset_id=asset_id)
                    resources.extend(claim)

                when = Immediately(record) if request.publish_asap else due
                return self._send(path, when, request, sent, before_create)
        finally:
            resources.release(claim)

    def _adopt(
        self, request: PublicationRequest, claim: resources.Claim, entry: videos.Publication
    ) -> Update:
        """바로 게시를 보낸 뒤 멈췄으면 다시 보내지 않고 그 영상 자산의 게시물을 찾아 잇는다."""
        assert entry.asset_id and entry.scheduled_at
        try:
            post_id = self.publisher.find(entry.asset_id, request.channel_id, entry.scheduled_at)
        except RetryableError:
            resources.release(claim)  # 보낸 상태 그대로라 다시 실행하면 조회만 한다
            raise
        except (FatalError, ManualRequiredError):
            post_id = None
        if post_id is None:
            # 안 보였다고 안 보낸 것은 아니어서 다시 보내지 않는다
            resources.unknown(claim)
            raise ManualRequiredError(
                f"게시됐는지 알 수 없습니다. Buffer에서 확인하세요. 영상 자산 ID: {entry.asset_id}"
            )
        resources.done(claim, post_id)
        videos.save_publication(request, "SCHEDULED", buffer_post_id=post_id)
        return _pending(request, post_id)

    def _send(
        self,
        path: Path,
        due: datetime | Immediately,
        request: PublicationRequest,
        sent: resources.Sent,
        before_create: Callable[[], None],
    ) -> Update:
        try:
            post_id = self.publisher.schedule(
                path,
                request.video_sha256,
                request.caption,
                request.channel_id,
                due,
                before_create=before_create,
            )
            if not isinstance(post_id, str) or not re.fullmatch(r"\S+", post_id):
                raise ManualRequiredError("Buffer 예약 ID를 확인할 수 없습니다.")
        except ScheduleExpired:
            # 그래프를 오류로 멈춰 화면과 알림에 이유가 남게 한다. 게시물은 만들지 않았다.
            resources.rejected(sent)
            videos.save_publication(request, "FAILED")
            raise
        except (FatalError, RetryableError):
            # Publisher 계약상 예약 생성 전의 실패다. 의도는 감사 기록으로 보존한다.
            resources.rejected(sent)
            videos.save_publication(request, "FAILED")
            return {
                "publication": "FAILED",
                "publication_error": "Buffer 예약 요청이 완료되지 않았습니다.",
            }
        except Exception:
            resources.unknown(sent.claim)
            raise ManualRequiredError("Buffer에 예약됐는지 사람이 확인해야 합니다.") from None
        resources.done(sent.claim, post_id)
        videos.save_publication(request, "SCHEDULED", buffer_post_id=post_id)
        return _pending(request, post_id)

    def _resume(self, s: State, request: PublicationRequest, claim: resources.Claim) -> Update:
        entry = _ledger(request)
        post_id = claim.external_id
        if (
            entry is None
            or not post_id
            or entry.buffer_post_id not in (None, post_id)
            or s.get("buffer_post_id") not in (None, "", post_id)
        ):
            raise ManualRequiredError("예약 작업과 게시 원장의 게시물 ID가 일치하지 않습니다.")
        if entry.buffer_post_id is None:
            # 외부 작업 결과를 쓴 뒤 게시 원장 또는 체크포인트를 쓰기 전에 멈췄다.
            videos.save_publication(request, "SCHEDULED", buffer_post_id=post_id)
            return _pending(request, post_id)
        return {**_pending(request, post_id), **_result_update(entry, request)}


def _pending(request: PublicationRequest, post_id: str) -> Update:
    update: Update = {"buffer_post_id": post_id, "publication": "PENDING"}
    if request.publish_asap:
        entry = _ledger(request)
        if entry is None or entry.scheduled_at is None:
            raise ManualRequiredError("바로 올리기의 게시 요청 시각을 확인하세요.")
        update["scheduled_at"] = entry.scheduled_at.isoformat()
    return update


@dataclass(frozen=True)
class PublicationResultNode:
    """V01. 확인된 예약 ID로 조회하고 Buffer가 돌려준 게시 결과를 기록한다."""

    publisher: Publisher

    def __call__(self, s: State) -> Update:
        request, _ = _approved_request(s)
        entry, resource = _confirmed_booking(s, request)
        if entry.status == "PUBLISHED":
            return {**_result_update(entry, request), "verification_ref": resource.operation_key}
        try:
            result = self.publisher.result(s["buffer_post_id"])
        except ManualRequiredError:
            if entry.status == "CANCELLED":
                return _result_update(entry, request)
            videos.save_publication(request, "UNKNOWN")
            raise
        except FatalError:
            # 취소하며 지운 게시물은 Buffer가 조회를 거절한다
            if entry.status != "CANCELLED":
                raise
            return _result_update(entry, request)
        if entry.status == "CANCELLED":
            if result.status != "PUBLISHED":
                return _result_update(entry, request)
            entry = videos.save_publication(
                request,
                "PUBLISHED",
                published_at=result.published_at,
                permalink=storable_permalink(result.url),
            )
            return {**_result_update(entry, request), "verification_ref": resource.operation_key}
        if result.status != "SCHEDULED" or entry.status != "SCHEDULED":
            entry = videos.save_publication(
                request,
                result.status,
                published_at=result.published_at if result.status == "PUBLISHED" else None,
                permalink=storable_permalink(result.url) if result.status == "PUBLISHED" else None,
            )
        if entry.status == "PUBLISHED":
            return {**_result_update(entry, request), "verification_ref": resource.operation_key}
        return _result_update(entry, request, result.due_at)


def _confirmed_booking(
    s: State, request: PublicationRequest
) -> tuple[videos.Publication, resources.Record]:
    entry = _ledger(request)
    resource = read_booking(s)
    if (
        entry is None
        or not entry.buffer_post_id
        or entry.buffer_post_id != s.get("buffer_post_id")
        or resource is None
        or resource.status != "DONE"
        or resource.external_id != entry.buffer_post_id
    ):
        raise ManualRequiredError("조회할 Buffer 게시물과 승인 기록의 연결을 확인할 수 없습니다.")
    return entry, resource


def read_confirmed_publication(s: State) -> tuple[PublicationRequest, videos.Publication]:
    """F01에서 동일한 승인과 게시물로 V01이 확인한 원장을 다시 읽는다."""
    verification_ref = s.get("verification_ref")
    if not verification_ref:
        raise ManualRequiredError("V01이 확인한 게시 기록의 참조가 없습니다.")
    try:
        request, _ = _approved_request(s)
    except FatalError:
        raise ManualRequiredError("V01이 확인한 게시 승인과 현재 값이 다릅니다.") from None
    entry, resource = _confirmed_booking(s, request)
    if entry.status != "PUBLISHED" or resource.operation_key != verification_ref:
        raise ManualRequiredError("V01이 확인한 게시 기록을 찾을 수 없습니다.")
    return request, entry


def _result_update(
    entry: videos.Publication, request: PublicationRequest, moved: datetime | None = None
) -> Update:
    if entry.status == "SCHEDULED":
        due = moved or entry.scheduled_at or datetime.fromisoformat(request.publish_at)
        now = datetime.now(UTC)
        check_at = due if due > now else now + timedelta(minutes=1)
        return {"publication": "PENDING", "next_check_at": check_at.isoformat()}
    if entry.status == "PUBLISHED":
        return {"publication": "PUBLISHED", "permalink": entry.permalink or ""}
    return {"publication": entry.status}

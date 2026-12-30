"""X01 and C01 for a graph that already holds the run lock."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import file_digest, sha256
from json import dumps
from pathlib import Path
from stat import S_ISREG

from adapters import resources, run_records, videos
from adapters.db import connect
from common.exceptions import ManualRequiredError, ReelforgeError
from ports.publisher import PostResult

from .cleanup import (
    StorageGuard,
    VideoTarget,
    _effect_keys,
    _target_key,
    unresolved_retention_effects,
)
from .contracts.publication import PublicationRequest
from .graph import Update
from .publication_nodes import _approved_request, _approved_video, _ledger, read_booking
from .state import State

type CleanupAuthority = Callable[[VideoTarget], bool]
type BookingEvidence = tuple[PublicationRequest, videos.Publication, resources.Record]

_CLEANUP_PREFIX = "C01:DELETE_SERVER:"


def _booking(s: State) -> BookingEvidence:
    request, approval = _approved_request(s)
    _approved_video(s, request, approval)
    entry = _ledger(request)
    booking = read_booking(s)
    if not entry or not booking or booking.in_progress:
        raise ManualRequiredError("현재 실행의 게시 원장과 유휴 예약 작업을 확인해야 합니다.")
    if any(
        post_id and post_id != booking.external_id
        for post_id in (s.get("buffer_post_id"), entry.buffer_post_id)
    ):
        raise ManualRequiredError("예약 작업과 게시 원장의 게시물 ID가 다릅니다.")
    return request, entry, booking


def _rejected_before_creation(entry: videos.Publication, booking: resources.Record) -> bool:
    # B01 records FAILED without an ID only after a definite pre-creation failure.
    # Its writer returns the first rejected send to PENDING. V01 retains the post ID.
    return (
        entry.status == "FAILED"
        and entry.buffer_post_id is None
        and entry.published_at is None
        and entry.permalink is None
        and booking.status == "PENDING"
        and booking.external_id is None
    )


def _server_target(s: State, request: PublicationRequest, root: Path) -> VideoTarget:
    if (
        not root.is_absolute()
        or Path(request.run_id).name != request.run_id
        or request.run_id == ".."
    ):
        raise ManualRequiredError("현재 실행의 전용 영상 경로를 확인할 수 없습니다.")
    path = root / request.run_id / f"video-v{request.video_version:03}.mp4"
    if s.get("preview_ref") != str(path):
        raise ManualRequiredError("저장된 영상 경로가 현재 실행과 판본의 전용 경로와 다릅니다.")
    return VideoTarget(
        request.run_id,
        request.video_id,
        request.video_version,
        request.video_sha256,
        "SERVER",
        str(path),
    )


@dataclass(frozen=True)
class RecoverPublicationNode:
    """Read the exact approval and booking. Only a definite rejected create can open C01."""

    result: Callable[[str], PostResult]
    root: Path
    can_cleanup: CleanupAuthority

    def __call__(self, s: State) -> Update:
        held: Update = {
            "publication": "UNKNOWN",
            "cleanup_verified": False,
            "publication_error": "미게시와 활성 예약 부재를 확인해야 합니다.",
        }
        try:
            request, entry, booking = _booking(s)
            if _rejected_before_creation(entry, booking):
                # 정리하지 못해도 예약이 거절된 것은 분명하다. 결과를 모르는 것과 구분한다
                reason = s.get("publication_error") or "Buffer 예약이 거절돼 게시물이 없습니다."
                held.update(publication="FAILED", publication_error=reason)
                if self.can_cleanup(_server_target(s, request, self.root)) is True:
                    return {
                        "publication": "FAILED",
                        "cleanup_verified": True,
                        "publication_error": "",
                    }
                return held
            post_id = booking.external_id
            if booking.status != "DONE" or not post_id:
                return held
            held["buffer_post_id"] = post_id
            if entry.status == "PUBLISHED":
                if entry.buffer_post_id == post_id:
                    held["publication_error"] = "게시가 확인되었습니다. 게시 기록을 확인하세요."
                return held
            if entry.status == "CANCELLED":
                held["publication"] = "CANCELLED"
                held["publication_error"] = "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."
                try:
                    if self.result(post_id).status == "PUBLISHED":
                        held["publication_error"] = "게시가 확인되었습니다. 게시 기록을 확인하세요."
                except (ReelforgeError, OSError):
                    pass
                return held
            status = self.result(post_id).status
            if status == "SCHEDULED":
                held["publication"] = "PENDING"
                held["publication_error"] = "활성 예약이 확인되었습니다. 예약 결과를 확인하세요."
            elif status == "CANCELLED":
                videos.save_publication(request, "CANCELLED", buffer_post_id=post_id)
                held["publication"] = "CANCELLED"
                held["publication_error"] = "예약이 취소됐습니다. Buffer와 인스타그램을 확인하세요."
            elif status == "PUBLISHED":
                held["publication_error"] = "게시가 확인되었습니다. 게시 기록을 확인하세요."
        except (ReelforgeError, OSError, TypeError, ValueError):
            if held["publication"] != "FAILED":  # 거절 뒤 정리 확인만 실패하면 사유를 남긴다
                held["publication_error"] = "현재 승인과 예약 결과의 근거를 확인해야 합니다."
        return held


@dataclass(frozen=True)
class CleanupRunVideoNode:
    """Compensate one private MP4 under the caller's run and storage protections.

    can_cleanup must verify current ownership and permission for the exact target.
    hold must protect the file and its evidence against competing changes, and
    remove must return only after the exact file's removal is confirmed.
    """

    root: Path
    can_cleanup: CleanupAuthority
    hold: StorageGuard
    remove: Callable[[VideoTarget], None]

    def __call__(self, s: State) -> Update:
        if s.get("publication") != "FAILED" or s.get("cleanup_verified") is not True:
            raise ManualRequiredError("X01에서 확인한 정리 요청이 필요합니다.")
        try:
            target, evidence = self._eligible(s)
            with self.hold(target) as exclusive:
                if exclusive is not True or self._eligible(s) != (target, evidence):
                    raise ManualRequiredError("보호된 정리 대상과 최신 근거를 다시 확인하세요.")
                self._apply(target, evidence[0].digest())
                return {}
        except ManualRequiredError:
            raise
        except (ReelforgeError, OSError, TypeError, ValueError):
            raise ManualRequiredError("정리 근거나 결과를 확인할 수 없습니다.") from None
        raise ManualRequiredError("보호 구간에서 정리 완료를 확인할 수 없습니다.")

    def _eligible(self, s: State) -> tuple[VideoTarget, BookingEvidence]:
        evidence = _booking(s)
        request, entry, booking = evidence
        if not _rejected_before_creation(entry, booking):
            raise ManualRequiredError("미게시와 활성 예약 부재를 다시 확인하세요.")
        target = _server_target(s, request, self.root)
        if self.can_cleanup(target) is not True:
            raise ManualRequiredError("현재 영상의 소유권과 정리 권한을 확인하세요.")
        return target, evidence

    def _apply(self, target: VideoTarget, approval: str) -> None:
        identity = sha256(dumps([approval, target.file_ref]).encode()).hexdigest()
        node = f"{_CLEANUP_PREFIX}{identity}"
        events = run_records.read(target.run_id)
        target_key = _target_key(target)
        if any(
            _effect_keys(event.node)[1] in (None, target_key)
            for event in unresolved_retention_effects(events)
        ):
            raise ManualRequiredError("같은 영상의 이전 보관 작업 결과를 먼저 확인하세요.")
        prior = [event for event in events if event.node.startswith(_CLEANUP_PREFIX)]
        if any(event.node != node for event in prior):
            raise ManualRequiredError("이 실행의 이전 정리 대상과 현재 확인한 대상이 다릅니다.")
        if [event.status for event in prior] == ["STARTED", "SUCCEEDED"]:
            _verify_absent(target)
            return
        if prior:
            raise ManualRequiredError("이 영상의 이전 정리 결과를 먼저 확인하세요.")

        _verify_file(target)
        # Use the effect journal without changing workflow_runs or allocating an answer number.
        with connect() as conn:
            conn.execute(
                "insert into execution_events (run_id, node, status) values (%s, %s, 'STARTED')",
                (target.run_id, node),
            )
        try:
            self.remove(target)
            _verify_absent(target)
        except Exception:
            run_records.finished(target.run_id, node, "UNKNOWN", error="CLEANUP_RESULT_UNVERIFIED")
            raise ManualRequiredError("파일 정리 결과를 확인해야 합니다.") from None
        run_records.finished(target.run_id, node, "SUCCEEDED")


def _verify_absent(target: VideoTarget) -> None:
    path = Path(target.file_ref)
    if path.parent.resolve(strict=True) != path.parent:
        raise ManualRequiredError("정리 대상의 상위 경로를 다시 확인해야 합니다.")
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise ManualRequiredError("정리 대상 경로에 파일이 남아 있거나 새로 생겼습니다.")


def _verify_file(target: VideoTarget) -> None:
    path = Path(target.file_ref)
    if path.resolve(strict=True) != path:
        raise ManualRequiredError("정리 대상이 전용 영상의 정규 경로와 다릅니다.")
    actual = path.stat()
    if not S_ISREG(actual.st_mode) or actual.st_nlink != 1:
        raise ManualRequiredError("정리 대상의 파일 종류와 링크를 확인해야 합니다.")
    with path.open("rb") as body:
        if file_digest(body, "sha256").hexdigest() != target.sha256:
            raise ManualRequiredError("정리 직전 영상의 해시가 달라졌습니다.")

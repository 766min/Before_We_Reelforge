"""운영 그래프와 확인 API가 공유하는 전용 서버 영상 저장소 보호 계층."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from json import dumps
from pathlib import Path
from stat import S_ISLNK, S_ISREG

from adapters import run_records, videos
from adapters.checkpoint import open_locked
from adapters.db import connect
from common.exceptions import ManualRequiredError, ReelforgeError
from common.private_folder import others_allowed

from .cleanup import (
    VideoTarget,
    _effect_keys,
    _target_key,
    delete_local_video,
    unresolved_retention_effects,
)
from .recovery_nodes import (
    _CLEANUP_PREFIX,
    _booking,
    _rejected_before_creation,
    _server_target,
    _verify_absent,
)
from .state import State


def _expected_run_dir(root: Path, run_id: str) -> Path | None:
    if not run_id or Path(run_id).name != run_id or run_id == "..":
        return None
    if not root.is_absolute() or not root.is_dir() or others_allowed(root):
        return None
    run_dir = root / run_id
    if not run_dir.is_dir() or run_dir.resolve(strict=True) != run_dir or others_allowed(run_dir):
        return None
    return run_dir


@dataclass(frozen=True)
class PrivateVideoStorage:
    """전용 서버 영상 폴더의 권한, 잠금, 원장 소유권, 정리 확인을 묶어 검사한다."""

    root: Path
    cleanup_enabled: bool = False

    def can_cleanup(self, target: VideoTarget) -> bool:
        """현재 설정, 전용 경로, 영상 원장 소유권을 모두 확인한다. 파일 존재는 요구하지 않는다."""
        if self.cleanup_enabled is not True or target.place != "SERVER":
            return False
        if type(target.version) is not int or target.version <= 0:
            return False
        try:
            root = self.root.resolve(strict=True)
            run_dir = _expected_run_dir(root, target.run_id)
            if run_dir is None:
                return False
            if target.file_ref != str(run_dir / f"video-v{target.version:03}.mp4"):
                return False
            made = videos.videos(target.run_id)
            if not made:
                return False
            latest = made[-1]
            return (latest.video_id, latest.version, latest.sha256) == (
                target.video_id,
                target.version,
                target.sha256,
            )
        except (OSError, ReelforgeError, ValueError):
            return False

    @contextmanager
    def hold_storage(self, target: VideoTarget) -> Iterator[bool]:
        """실행 잠금과 다른 이름의 PostgreSQL 권고 잠금 아래 폴더·파일 접근 권한을 확인한다."""
        with open_locked(
            f"video_storage:{_target_key(target)}",
            "같은 영상의 저장소 정리가 이미 진행 중입니다.",
        ):
            yield self._storage_private(target)

    def _storage_private(self, target: VideoTarget) -> bool:
        if target.place != "SERVER" or type(target.version) is not int or target.version <= 0:
            return False
        try:
            root = self.root.resolve(strict=True)
            run_dir = _expected_run_dir(root, target.run_id)
            if run_dir is None:
                return False
            if target.file_ref != str(run_dir / f"video-v{target.version:03}.mp4"):
                return False
            path = Path(target.file_ref)
            try:
                entry = path.lstat()
            except FileNotFoundError:
                return True
            if S_ISLNK(entry.st_mode) or not S_ISREG(entry.st_mode):
                return False
            return not others_allowed(path)
        except (OSError, ValueError):
            return False

    def remove_video(self, target: VideoTarget) -> None:
        """보호 구간 안에서 검증된 전용 MP4 파일을 삭제한다."""
        delete_local_video(self.root, target)

    def confirm_cleanup(self, state: State) -> None:
        """CONFIRM(C01, done) 요청 시 open_run 잠금 안에서 부재 확인과 원장 정합을 마친다."""
        try:
            evidence = _booking(state)
            request, entry, booking = evidence
            if not _rejected_before_creation(entry, booking):
                raise ManualRequiredError("미게시와 활성 예약 부재를 다시 확인하세요.")
            target = _server_target(state, request, self.root)
            if self.can_cleanup(target) is not True:
                raise ManualRequiredError("현재 영상의 소유권과 정리 권한을 확인하세요.")
            with self.hold_storage(target) as exclusive:
                if exclusive is not True:
                    raise ManualRequiredError("보호된 정리 대상의 저장소 권한을 확인하세요.")
                fresh = _booking(state)
                fresh_request, fresh_entry, fresh_booking = fresh
                fresh_target = _server_target(state, fresh_request, self.root)
                if (
                    not _rejected_before_creation(fresh_entry, fresh_booking)
                    or fresh != evidence
                    or fresh_target != target
                    or self.can_cleanup(fresh_target) is not True
                ):
                    raise ManualRequiredError("보호된 정리 대상과 최신 근거를 다시 확인하세요.")
                self._reconcile_absent(target, fresh_request.digest())
        except ManualRequiredError:
            raise
        except (ReelforgeError, OSError, TypeError, ValueError):
            raise ManualRequiredError("영상 정리 결과를 확인할 수 없습니다.") from None

    def _reconcile_absent(self, target: VideoTarget, approval: str) -> None:
        events = run_records.read(target.run_id)
        target_key = _target_key(target)
        if any(
            _effect_keys(event.node)[1] in (None, target_key)
            for event in unresolved_retention_effects(events)
        ):
            raise ManualRequiredError("같은 영상의 이전 보관 작업 결과를 먼저 확인하세요.")
        identity = sha256(dumps([approval, target.file_ref]).encode()).hexdigest()
        node = f"{_CLEANUP_PREFIX}{identity}"
        prior = [event for event in events if event.node.startswith(_CLEANUP_PREFIX)]
        if any(event.node != node for event in prior):
            raise ManualRequiredError("이 실행의 이전 정리 대상과 현재 확인한 대상이 다릅니다.")
        _verify_absent(target)
        if not prior:
            with connect() as conn:
                conn.execute(
                    "insert into execution_events (run_id, node, status)"
                    " values (%s, %s, 'STARTED')",
                    (target.run_id, node),
                )
            run_records.finished(target.run_id, node, "SUCCEEDED")
            return
        latest = prior[-1].status
        if latest in ("STARTED", "UNKNOWN"):
            run_records.finished(target.run_id, node, "SUCCEEDED")
            return
        if latest == "SUCCEEDED":
            return
        raise ManualRequiredError("이 영상의 이전 정리 결과를 먼저 확인하세요.")

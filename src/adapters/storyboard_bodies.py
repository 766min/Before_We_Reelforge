"""콘티 JSON 원본을 Drive에 한 번만 저장하고 다시 찾는다. 뜻은 StoryboardNode가 정한다."""

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.files import FileStore
from ports.storyboards import StoredStoryboard
from reelforge.storyboard_node import FoundBody
from storyboard.pilot import validate_saved

from . import resources
from .db import connect
from .save_once import save_document


class StoryboardMismatch(ManualRequiredError):
    """저장 기록과 파일이 다름을 확인한 경우에만 사용한다."""


@dataclass(frozen=True)
class StoryboardBodies:
    """StoryboardNode의 save_body와, find_body 자리에 넣을 settle_body.

    folder_id: 콘티 JSON을 모아 두는, 사람이 미리 만든 Drive 폴더.
    """

    files: FileStore
    folder_id: str

    def save_body(self, storyboard: dict[str, Any]) -> str:
        """DB에 등록한 콘티만 저장한다. 오류의 뜻은 save_once.save_document와 같다."""
        try:
            board = validate_saved(storyboard)
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise FatalError("콘티의 형식이나 해시가 맞지 않습니다.") from None
        with connect() as conn:
            run = conn.execute(
                "select c.run_id from storyboard_versions v"
                " join storyboard_candidates c using (candidate_id)"
                " where v.candidate_id = %s and v.version = %s and v.content_sha256 = %s",
                (board.candidate_id, board.version, board.content_sha256),
            ).fetchone()
        if not run:
            raise FatalError(f"등록한 콘티와 다릅니다: {board.candidate_id}@{board.version}")
        return save_document(
            self.files,
            # content_sha256처럼 칸 순서가 달라도 같은 콘티면 같은 바이트가 되게 한다
            json.dumps(storyboard, ensure_ascii=False, sort_keys=True).encode(),
            kind="application/json",
            folder_id=self.folder_id,
            name=_name(board.candidate_id, board.version),
            resource_type="storyboard_json",
            target_id=board.candidate_id,
            version=board.version,
            run_id=run[0],
        )

    def find_body(self, row: StoredStoryboard) -> FoundBody | None:
        """작업 기록에 적힌 파일만 읽는다. 기록을 맡거나 바꾸지 않는다."""
        return self._find(row, settle=False)

    def settle_body(self, row: StoredStoryboard) -> FoundBody | None:
        """find_body처럼 찾고, 확인한 결과를 작업 기록에 적는다. StoryboardNode에는 이것을 넣는다.

        맞는 파일이면 DONE, 없거나 다른 것을 확인했으면 UNKNOWN이다. 확인하지 못했으면 그대로 둔다.
        """
        return self._find(row, settle=True)

    def _find(self, row: StoredStoryboard, *, settle: bool) -> FoundBody | None:
        key = f"{row.candidate_id}@{row.version}"
        # 그래프 체크포인트는 예외 이름으로 수동 확인을 분류한다.
        mismatch = ManualRequiredError if settle else StoryboardMismatch
        work = resources.read(
            resources.operation_key("drive", "storyboard_json", row.candidate_id, row.version)
        )
        if work and work.status == "UNKNOWN":
            raise ManualRequiredError(f"콘티가 저장됐는지 사람이 확인해야 합니다: {key}")
        if work and work.in_progress:
            raise RetryableError(f"다른 쪽에서 저장하고 있는 콘티입니다: {key}")
        # PENDING은 보낸 적이 없거나 분명히 거절된 것이라, 적어 둔 ID의 파일이 없다
        if work is None or work.status == "PENDING":
            if row.drive_file_id:
                raise mismatch(f"DB와 작업 기록의 Drive 파일이 다릅니다: {key}")
            return None
        claim = None
        if settle:
            claim = resources.claim(
                "drive",
                "storyboard_json",
                row.candidate_id,
                row.version,
                content_hash=work.content_hash or "",
                parent_id=work.parent_id,
            )
            if claim.status != work.status:  # 읽고 맡는 사이에 다른 쪽이 바꿨다
                resources.release(claim)
                raise RetryableError(f"작업 기록이 방금 바뀌었습니다: {key}")
        try:
            found = self._read(row, work, mismatch)
        except ManualRequiredError:
            if claim:
                resources.unknown(claim)
            raise
        except ReelforgeError as error:  # 읽지 못했을 뿐이라 파일이 없거나 다르다고 적지 않는다
            if claim:
                resources.release(claim)
            if isinstance(error, FatalError) and work.status == "SENT":
                raise ManualRequiredError(
                    f"콘티가 저장됐는지 알 수 없습니다: {key} {error}"
                ) from None
            raise
        if claim:
            resources.done(claim, found.file_id)
        return found

    def _read(
        self, row: StoredStoryboard, work: resources.Record, mismatch: type[ManualRequiredError]
    ) -> FoundBody:
        """파일이 없거나 기록, 콘티와 다르면 ManualRequiredError. 다른 오류는 읽지 못한 것이다."""
        key = f"{row.candidate_id}@{row.version}"
        file_id = work.external_id or ""
        if row.drive_file_id not in (None, file_id):
            raise mismatch(f"DB와 작업 기록의 Drive 파일이 다릅니다: {key}")
        content = self.files.read_document(
            kind="application/json",
            folder_id=work.parent_id or "",  # 저장한 뒤 설정이 바뀌어도 그때의 폴더에서 찾는다
            name=_name(row.candidate_id, row.version),
            file_id=file_id,
        )
        if hashlib.sha256(content).hexdigest() != work.content_hash:
            raise mismatch(f"저장한 콘티의 파일이 바뀌었습니다: {key}")
        try:
            storyboard = json.loads(content)
            board = validate_saved(storyboard)
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise mismatch(f"저장한 콘티의 형식이나 내용이 다릅니다: {key}") from None
        if (board.candidate_id, board.version, board.content_sha256) != (
            row.candidate_id,
            row.version,
            row.content_sha256,
        ):
            raise mismatch(f"Drive에 다른 콘티가 있습니다: {key}")
        return FoundBody(file_id, storyboard)


def _name(candidate_id: str, version: int) -> str:
    return f"{candidate_id}-v{version:03}.json"

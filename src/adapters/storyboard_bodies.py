"""콘티 JSON 원본을 Drive에 한 번만 저장하고 다시 찾는다. 뜻은 StoryboardNode가 정한다."""

import json
from dataclasses import dataclass
from typing import Any

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.files import FileStore
from ports.storyboards import StoredStoryboard
from reelforge.storyboard_node import FoundBody
from storyboard.pilot import validate_saved

from . import resources
from .db import connect
from .save_once import save_document


@dataclass(frozen=True)
class StoryboardBodies:
    """StoryboardNode의 save_body와 find_body.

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
        key = f"{row.candidate_id}@{row.version}"
        work = resources.read(
            resources.operation_key("drive", "storyboard_json", row.candidate_id, row.version)
        )
        # PENDING은 보낸 적이 없거나 분명히 거절된 것이라, 적어 둔 ID의 파일이 없다
        file_id = work.external_id if work and work.status != "PENDING" else None
        if row.drive_file_id not in (None, file_id):
            raise ManualRequiredError(f"DB와 작업 기록의 Drive 파일이 다릅니다: {key}")
        if work and work.status == "UNKNOWN":
            raise ManualRequiredError(f"콘티가 저장됐는지 사람이 확인해야 합니다: {key}")
        if work and work.in_progress:
            raise RetryableError(f"다른 쪽에서 저장하고 있는 콘티입니다: {key}")
        if work is None or file_id is None:
            return None
        try:
            content = self.files.read_document(
                kind="application/json",
                folder_id=work.parent_id or "",  # 저장한 뒤 설정이 바뀌어도 그때의 폴더에서 찾는다
                name=_name(row.candidate_id, row.version),
                file_id=file_id,
            )
        except FatalError as error:
            if work.status == "DONE":
                raise
            raise ManualRequiredError(f"콘티가 저장됐는지 알 수 없습니다: {key} {error}") from None
        try:
            storyboard = json.loads(content)
            board = validate_saved(storyboard)
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise ManualRequiredError(f"저장한 콘티의 형식이나 내용이 다릅니다: {key}") from None
        if (board.candidate_id, board.version, board.content_sha256) != (
            row.candidate_id,
            row.version,
            row.content_sha256,
        ):
            raise ManualRequiredError(f"Drive에 다른 콘티가 있습니다: {key}")
        return FoundBody(file_id, storyboard)


def _name(candidate_id: str, version: int) -> str:
    return f"{candidate_id}-v{version:03}.json"

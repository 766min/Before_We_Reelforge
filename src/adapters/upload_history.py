"""모든 사람의 지난 업로드 결과를 최신순으로 읽는다. 팀장 화면에만 쓴다.

원문 번호, 해시, Drive 파일 ID, 올린 사람의 이메일은 읽지 않는다.
"""

from dataclasses import dataclass
from datetime import datetime

from .db import connect
from .uploads import Result


@dataclass(frozen=True)
class Upload:
    """한 번에 올린 파일 묶음."""

    upload_id: str
    uploader: str | None  # 이름을 정하지 않은 계정은 None
    uploaded_at: datetime
    files: list[Result]


def recent(limit: int, before: str | None = None) -> list[Upload]:
    """before가 있으면 그 업로드보다 오래된 것만 준다. 없는 ID면 비어 있다."""
    with connect() as conn:
        rows = conn.execute(
            "with every as (select upload_id, min(uploaded_by) as user_id, min(uploaded_at) as at"
            " from uploaded_files group by upload_id),"
            " page as (select * from every where %s::text is null"
            " or (at, upload_id) < (select at, upload_id from every where upload_id = %s)"
            " order by at desc, upload_id desc limit %s)"
            " select page.upload_id, name, at, file_number, file_name, status, failure_reason"
            " from page join users using (user_id)"
            " join uploaded_files on uploaded_files.upload_id = page.upload_id"
            " order by at desc, page.upload_id desc, file_number",
            (before, before, limit),
        ).fetchall()
    found: dict[str, Upload] = {}
    for upload_id, name, at, *result in rows:
        found.setdefault(upload_id, Upload(upload_id, name, at, [])).files.append(Result(*result))
    return list(found.values())

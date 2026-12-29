"""지난 업로드 결과를 최신순으로 읽는다. 올린 지 1년이 지난 기록은 숨기기만 하고 지우지 않는다.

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


def recent(limit: int, before: str | None, *, user_id: str | None) -> list[Upload]:
    """user_id가 올린 것만 준다. 모든 사람의 것을 읽을 때만 None을 넣는다.

    before가 있으면 그 업로드보다 오래된 것만 준다. 볼 수 없는 ID면 비어 있다.
    """
    with connect() as conn:
        rows = conn.execute(
            "with every as (select upload_id, min(uploaded_by) as user_id, min(uploaded_at) as at"
            " from uploaded_files where %s::text is null or uploaded_by = %s"
            " group by upload_id having min(uploaded_at) > now() - interval '1 year'),"
            " page as (select * from every where %s::text is null"
            " or (at, upload_id) < (select at, upload_id from every where upload_id = %s)"
            " order by at desc, upload_id desc limit %s)"
            " select page.upload_id, name, at, file_number, file_name, status, failure_reason"
            " from page join users using (user_id)"
            " join uploaded_files on uploaded_files.upload_id = page.upload_id"
            " order by at desc, page.upload_id desc, file_number",
            (user_id, user_id, before, before, limit),
        ).fetchall()
    found: dict[str, Upload] = {}
    for upload_id, name, at, *result in rows:
        found.setdefault(upload_id, Upload(upload_id, name, at, [])).files.append(Result(*result))
    return list(found.values())

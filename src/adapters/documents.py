"""정제 TIL의 문서 ID와 버전을 DB에서 발급한다. 본문은 저장하지 않는다."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import Connection
from psycopg.errors import UniqueViolation

from common.exceptions import FatalError, ManualRequiredError

from .db import connect
from .settings import LOCK_TIMEOUT

TOPIC_ID = r"[a-z0-9]+(-[a-z0-9]+)*"


@dataclass(frozen=True)
class Issued:
    """발급한 버전 하나. RESERVED면 아직 Drive에 저장되지 않은 것이다."""

    document_id: str
    version: int
    status: Literal["RESERVED", "STORED"]
    drive_file_id: str | None
    content_sha256: str  # 발급할 때 받은 내용 해시. Drive에 저장한 파일의 해시와 다르다


def _source_key(conn: Connection[tuple[Any, ...]], sources: tuple[tuple[str, int], ...]) -> str:
    """수정본은 같은 원문 계열의 첫 등록으로 환원한다. 입력 순서는 무시한다."""
    roots = []
    for upload_id, number in sources:
        root = conn.execute(
            "select origin.upload_id, origin.file_number from uploaded_files f"
            " join uploaded_files origin on origin.source_namespace = f.source_namespace"
            " and origin.source_id = f.source_id and origin.revision = 'r1'"
            " where f.upload_id = %s and f.file_number = %s",
            (upload_id, number),
        ).fetchone()
        roots.append(root or (upload_id, number))
    return hashlib.sha256(json.dumps(sorted(roots)).encode()).hexdigest()


def issue(
    topic_id: str,
    category_code: str,
    content_sha256: str,
    operation_key: str,
    sources: tuple[tuple[str, int], ...] = (),
    draft_operation: str | None = None,
) -> Issued:
    """문서 ID와 버전을 발급한다. 같은 요청이면 언제 다시 불러도 처음 받은 버전을 돌려준다.

    content_sha256은 문서 ID, 버전처럼 발급한 뒤 붙는 값을 넣기 전의 내용으로 계산한다.
    저장됐는지 몰라 ManualRequiredError가 났을 때도 같은 인자로 다시 불러도 된다.
    같은 주제와 원문 묶음이면 처음 발급한 문서 ID를 그대로 쓴다.
    """
    if (
        not re.fullmatch(TOPIC_ID, topic_id)
        or not re.fullmatch(r"[A-Z0-9]+", category_code)
        or not re.fullmatch(r"[0-9a-f]{64}", content_sha256)
        or not re.fullmatch(r"\S+", operation_key)
    ):
        raise FatalError("문서의 주제, 대주제 코드, 내용 해시, 작업 키를 확인하세요.")
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 아직 없는 주제는 행으로 잠글 수 없다. 발급을 한 번에 하나씩만 해서 번호가 겹치지 않게 한다
        conn.execute("lock table document_registry in share row exclusive mode")
        source_key = _source_key(conn, sources)
        # 이관 전 초안의 수정은 이미 발급한 초안 요청을 따라간다.
        if draft_operation is None:
            found = conn.execute(
                "select document_id, last_issued_version, retired_at from document_registry"
                " where topic_id = %s and source_key = %s",
                (topic_id, source_key),
            ).fetchone()
        else:
            found = conn.execute(
                "select document_id, last_issued_version, retired_at from document_registry"
                " join document_version_requests using (document_id)"
                " where topic_id = %s and (source_key = %s or source_key is null)"
                " and operation_key = %s",
                (topic_id, source_key, draft_operation),
            ).fetchone()
            if not found:
                raise ManualRequiredError("수정할 초안의 발급 기록을 확인하세요.")
        document_id, last, retired_at = found or (None, 0, None)

        earlier = conn.execute(
            "select document_id, version from document_version_requests where operation_key = %s",
            (operation_key,),
        ).fetchone()
        if earlier:
            issued = _version(conn, *earlier)
            legacy = conn.execute(
                "select retired_at from document_registry where document_id = %s"
                " and topic_id = %s and source_key is null",
                (issued.document_id, topic_id),
            ).fetchone()
            if legacy:
                document_id, retired_at = issued.document_id, legacy[0]
            if (issued.document_id, issued.content_sha256) != (document_id, content_sha256):
                raise FatalError(f"같은 작업 키를 다른 문서나 내용에 썼습니다: {operation_key}")
        if retired_at:
            raise ManualRequiredError(f"삭제한 문서의 주제가 다시 들어왔습니다: {document_id}")
        if earlier:
            return issued

        if not document_id:
            document_id = _new_id(conn, category_code)
            conn.execute(
                "insert into document_registry"
                " (document_id, topic_id, category_code, last_issued_version, source_key)"
                " values (%s, %s, %s, 0, %s)",
                (document_id, topic_id, category_code, source_key),
            )
        if not last or _version(conn, document_id, last).content_sha256 != content_sha256:
            last += 1
            conn.execute(
                "insert into document_versions (document_id, version, content_sha256, status)"
                " values (%s, %s, %s, 'RESERVED')",
                (document_id, last, content_sha256),
            )
            conn.execute(
                "update document_registry set last_issued_version = %s where document_id = %s",
                (last, document_id),
            )
        conn.execute(
            "insert into document_version_requests (operation_key, document_id, version)"
            " values (%s, %s, %s)",
            (operation_key, document_id, last),
        )
        return _version(conn, document_id, last)


def read(document_id: str, version: int) -> Issued | None:
    with connect() as conn:
        row = conn.execute(
            "select status, drive_file_id, content_sha256 from document_versions"
            " where document_id = %s and version = %s",
            (document_id, version),
        ).fetchone()
    return Issued(document_id, version, *row) if row else None


def first_stored(document_id: str) -> Issued | None:
    """실행이 달라도 저장을 마친 판 중 가장 낮은 버전을 돌려준다."""
    with connect() as conn:
        row = conn.execute(
            "select version, status, drive_file_id, content_sha256 from document_versions"
            " where document_id = %s and status = 'STORED' order by version asc limit 1",
            (document_id,),
        ).fetchone()
    return Issued(document_id, *row) if row else None


def previous_stored(document_id: str, version: int) -> Issued | None:
    """이 버전보다 앞선 판 중 저장을 마친 가장 높은 버전을 돌려준다."""
    with connect() as conn:
        row = conn.execute(
            "select version, status, drive_file_id, content_sha256 from document_versions"
            " where document_id = %s and version < %s and status = 'STORED'"
            " order by version desc limit 1",
            (document_id, version),
        ).fetchone()
    return Issued(document_id, *row) if row else None


def mark_stored(document_id: str, version: int, drive_file_id: str) -> None:
    """Drive에 저장한 것을 확인한 뒤 적는다. 같은 파일 ID로 다시 불러도 된다.

    버전마다 파일이 따로 있어야 하므로 다른 버전에 적은 파일 ID는 거절한다.
    """
    if not re.fullmatch(r"\S+", drive_file_id):
        raise FatalError("Drive 파일 ID를 확인하세요.")
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        try:
            changed = conn.execute(
                "update document_versions set status = 'STORED', drive_file_id = %s"
                " where document_id = %s and version = %s"
                " and (status = 'RESERVED' or drive_file_id = %s)",
                (drive_file_id, document_id, version, drive_file_id),
            )
        except UniqueViolation:
            raise FatalError(
                f"다른 버전에 이미 쓴 Drive 파일입니다: {document_id}@{version}"
            ) from None
        if not changed.rowcount:
            raise FatalError(
                f"발급하지 않았거나 다른 파일로 저장한 버전입니다: {document_id}@{version}"
            )


def _new_id(conn: Connection[tuple[Any, ...]], category_code: str) -> str:
    # 행은 지우지 않으므로 가장 큰 번호 다음은 삭제한 문서의 번호와도 겹치지 않는다
    row = conn.execute(
        "select coalesce(max(split_part(document_id, '-', 3)::integer), 0) + 1"
        " from document_registry where split_part(document_id, '-', 2) = %s",
        (category_code,),
    ).fetchone()
    assert row
    return f"TIL-{category_code}-{row[0]:03d}"


def _version(conn: Connection[tuple[Any, ...]], document_id: str, version: int) -> Issued:
    row = conn.execute(
        "select status, drive_file_id, content_sha256 from document_versions"
        " where document_id = %s and version = %s",
        (document_id, version),
    ).fetchone()
    assert row  # 외래키와 last_issued_version이 가리키는 행이라 항상 있다
    return Issued(document_id, version, *row)

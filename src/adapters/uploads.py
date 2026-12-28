"""업로드한 파일의 저장 결과, 공유 여부, 원문 번호를 DB에 남긴다. 본문은 저장하지 않는다.

add → Drive 저장 → saved, failed, unsaved 중 하나를 부른다.
규칙은 docs/schema.md의 "업로드한 파일"에 있다.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, fields, replace
from datetime import datetime
from hashlib import sha256
from typing import Any, Literal

from psycopg import Connection
from psycopg.errors import UniqueViolation

from common.exceptions import FatalError
from ports.files import Sharing

from . import learning_topics
from .db import connect
from .settings import LOCK_TIMEOUT

Status = Literal["PENDING", "SAVED", "FAILED"]
NAMESPACE = "upload"
# 실패 이유는 같은 파일을 올린 다른 사람에게도 보인다. 오류 문구가 섞이지 않게 이 둘만 쓴다
NOT_MARKDOWN = ".md 파일만 올릴 수 있습니다."
NOT_SAVED = "파일을 저장하지 못했습니다. 다시 올려 주세요."


class UploadConflict(FatalError):
    """이미 등록한 업로드나 원문과 맞지 않아 아무것도 등록하지 않았다. 저장 장애가 아니다."""


class SourceNotFound(FatalError):
    """연결하거나 고칠 원문을 찾지 못했다."""


@dataclass(frozen=True)
class NewFile:
    name: str
    content: bytes
    sharing: Sharing  # 올린 사람이 직접 확인한 값. 확인하지 않았으면 UNKNOWN
    revises: str | None = None  # 본인이 올린 원문을 고친 파일이면 그 source_id
    topic_id: str | None = None
    question: str | None = None
    category: str | None = None

    @property
    def sha256(self) -> str | None:
        """받지 않는 파일이면 None."""
        return sha256(self.content).hexdigest() if self.name.lower().endswith(".md") else None


@dataclass(frozen=True)
class Source:
    """원문 하나. 같은 원문을 여러 번 올려도 처음 올린 행 하나다."""

    source_namespace: str
    source_id: str
    revision: str
    upload_id: str
    file_number: int
    sha256: str
    status: Status
    drive_file_id: str | None
    sharing: Sharing  # 지금의 공유 결정
    sharing_decided_at: datetime | None
    uploaded_by: str
    sharing_decided_by: str | None = None
    topic_id: str | None = None
    deleted_at: datetime | None = None


SOURCE_COLUMNS = tuple(field.name for field in fields(Source))


@dataclass(frozen=True)
class Result:
    """올린 사람에게 보여 줄 파일 하나의 결과."""

    file_number: int
    file_name: str
    status: Status
    failure_reason: str | None


@dataclass(frozen=True)
class Original:
    """고친 파일을 올릴 때 고를 원문 하나. 이름과 판본은 가장 최근 판본의 값이다."""

    source_id: str
    file_name: str
    revision: str
    uploaded_at: datetime
    topic_id: str | None = None


def add(upload_id: str, user_id: str, files: list[NewFile]) -> list[Source | None]:
    """한 번에 올린 파일을 모두 등록하고 파일마다 원문을 돌려준다. .md가 아니면 None이다.

    같은 인자로 다시 불러도 행이 늘지 않는다. 돌려준 원문의 drive_file_id가 비어 있으면 Drive에
    저장한다. 이미 등록한 원문이면 처음 행을 돌려주므로, 처음 저장이 실패했어도 이어서 하면 된다.

    revises가 있으면 그 원문의 다음 revision으로 등록한다. 이미 있는 판본과 내용이 같으면 늘지
    않는다. 앞선 판본 중 하나라도 공유를 금지했으면 새 판본도 금지다. 한 번에 한 원문은 하나만
    고친다.
    """
    if not files or not re.fullmatch(r"\S+", upload_id):
        raise FatalError("업로드 ID와 파일을 확인하세요.")
    revised = [file.revises for file in files if file.revises is not None]
    if len(set(revised)) != len(revised):
        raise FatalError("한 번에 같은 원문을 고친 파일은 하나만 올릴 수 있습니다.")
    seen_revises: dict[str, str | None] = {}
    for file in files:
        if file.sha256 is None:
            continue
        if file.sha256 in seen_revises and seen_revises[file.sha256] != file.revises:
            raise FatalError("같은 내용의 파일을 서로 다른 원문으로 함께 올릴 수 없습니다.")
        seen_revises[file.sha256] = file.revises
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 아직 없는 원문은 행으로 잠글 수 없다. 한 번에 하나씩만 등록해 번호가 겹치지 않게 한다
        conn.execute("lock table uploaded_files in share row exclusive mode")
        earlier = conn.execute(
            "select uploaded_by, file_name, sha256, revises_source_id from uploaded_files"
            " where upload_id = %s order by file_number",
            (upload_id,),
        ).fetchall()
        expected = [(user_id, file.name, file.sha256, file.revises) for file in files]
        if earlier and earlier != expected:
            raise UploadConflict("같은 업로드 ID를 다른 사람이나 파일에 썼습니다.")
        decided = [_inherit(conn, user_id, file) for file in files]
        chosen = [_topic(conn, user_id, file) for file, _ in decided]
        if earlier:
            rows = conn.execute(
                "select topic_id from uploaded_files where upload_id = %s order by file_number",
                (upload_id,),
            ).fetchall()
            if [row[0] for row in rows] != chosen:
                raise UploadConflict("같은 업로드 ID의 질문을 바꿀 수 없습니다.")
            for (file, _), topic_id in zip(decided, chosen, strict=True):
                if file.sha256 is None:
                    continue
                first = _same(conn, file)
                if first is not None and first.topic_id != topic_id:
                    raise UploadConflict("이미 등록된 원문의 질문과 다릅니다.")
        changed_topics: list[str] = []
        if not earlier:
            for number, ((file, decided_by), topic_id) in enumerate(
                zip(decided, chosen, strict=True), start=1
            ):
                if changed := _insert(conn, upload_id, number, user_id, file, decided_by, topic_id):
                    changed_topics.append(changed)
        for file, decided_by in decided:
            changed_topics.extend(_share(conn, decided_by, file))
        # 같은 파일이 두 번 있으면 뒤의 결정이 앞의 원문도 바꾸므로 모두 반영한 뒤에 읽는다
        sources = [_same(conn, file) for file in files]
        _record_changes(conn, changed_topics)
        return sources


def saved(source: Source, drive_file_id: str) -> None:
    """Drive에 저장한 것을 확인한 뒤 적는다. 같은 파일 ID로 다시 불러도 된다."""
    if not re.fullmatch(r"\S+", drive_file_id):
        raise FatalError("Drive 파일 ID를 확인하세요.")
    if not _finish(source, "SAVED", drive_file_id, None):
        raise FatalError(f"다른 파일로 저장했거나 등록하지 않은 원문입니다: {source.source_id}")


def failed(source: Source) -> None:
    """저장하지 못했다고 적는다. 그사이 저장이 끝났으면 바꾸지 않는다. 오류 내용은 받지 않는다."""
    _finish(source, "FAILED", None, NOT_SAVED)


def find(source_namespace: str, source_id: str, revision: str) -> Source | None:
    """원문과 지금의 공유 결정. 없으면 None이고, 공유 여부를 모르는 것으로 다뤄야 한다."""
    with connect() as conn:
        return _source(
            conn,
            "source_namespace = %s and source_id = %s and revision = %s",
            source_namespace,
            source_id,
            revision,
        )


def originals(user_id: str) -> list[Original]:
    """본인이 처음 등록한 원문을 최근 것부터 돌려준다. revises에는 이 원문만 넣을 수 있다."""
    with connect() as conn:
        rows = conn.execute(
            "select * from (select distinct on (source_id)"
            " source_id, file_name, revision, uploaded_at, topic_id from uploaded_files"
            " where source_namespace = %s and uploaded_by = %s and deleted_at is null"
            " order by source_id, substr(revision, 2)::integer desc) latest"
            " order by uploaded_at desc, substr(source_id, 2)::integer desc",
            (NAMESPACE, user_id),
        ).fetchall()
    return [Original(*row) for row in rows]


def latest_for_topic(topic_id: str) -> list[Source]:
    """원문별 최신 판본을 돌려준다. 삭제·금지·실패·대기 행도 포함하므로 호출부가 걸러서 쓴다."""
    with connect() as conn:
        return _latest_for_topic(conn, topic_id)


def _latest_for_topic(conn: Connection[tuple[Any, ...]], topic_id: str) -> list[Source]:
    rows = conn.execute(
        f"select {', '.join(SOURCE_COLUMNS)} from ("
        f"select distinct on (source_id) {', '.join(SOURCE_COLUMNS)}"
        " from uploaded_files where source_namespace = %s and source_id is not null"
        " order by source_id, substr(revision, 2)::integer desc"
        ") latest where topic_id = %s order by source_id",
        (NAMESPACE, topic_id),
    ).fetchall()
    return [Source(*row) for row in rows]


def latest_for_source(source_id: str) -> Source | None:
    """원문 하나의 최신 판본을 돌려준다. 없으면 None."""
    with connect() as conn:
        return _source(
            conn,
            "source_namespace = %s and source_id = %s"
            " order by substr(revision, 2)::integer desc limit 1",
            NAMESPACE,
            source_id,
        )


def topic_changes(after: int = 0) -> list[tuple[int, str]]:
    """지정한 change_id 이후에 바뀐 학습 질문 ID 목록을 순서대로 돌려준다."""
    with connect() as conn:
        rows = conn.execute(
            "select change_id, topic_id from learning_topic_changes where change_id > %s"
            " order by change_id",
            (after,),
        ).fetchall()
    return [(int(change_id), str(topic_id)) for change_id, topic_id in rows]


def assign_topic(actor_id: str, source_id: str, topic_id: str, *, is_admin: bool = False) -> None:
    """소유자나 관리자가 원문의 모든 판본과 참조 행을 지정한 학습 질문으로 연결하거나 옮긴다."""
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        conn.execute("lock table uploaded_files in share row exclusive mode")
        learning_topics.get(conn, topic_id)
        rows = conn.execute(
            "select uploaded_by from uploaded_files where source_namespace = %s"
            " and source_id = %s and source_id is not null and deleted_at is null",
            (NAMESPACE, source_id),
        ).fetchall()
        if not rows or (not is_admin and any(row[0] != actor_id for row in rows)):
            raise SourceNotFound("연결할 원문을 찾을 수 없습니다.")
        target = _source_and_duplicates_where()
        params = (NAMESPACE, source_id, NAMESPACE, source_id)
        previous = {
            str(row[0])
            for row in conn.execute(
                f"select distinct topic_id from uploaded_files where ({target})"
                " and topic_id is not null",
                params,
            ).fetchall()
        }
        conn.execute(
            f"update uploaded_files set topic_id = %s where {target}",
            (topic_id, *params),
        )
        if previous != {topic_id}:
            _record_changes(conn, sorted(previous | {topic_id}))


def delete_source(actor_id: str, source_id: str, *, is_admin: bool = False) -> None:
    """소유자나 관리자가 원문의 모든 판본과 참조 행을 논리 삭제하고 영향받은 질문을 기록한다."""
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        conn.execute("lock table uploaded_files in share row exclusive mode")
        rows = conn.execute(
            "select uploaded_by from uploaded_files where source_namespace = %s"
            " and source_id = %s and source_id is not null",
            (NAMESPACE, source_id),
        ).fetchall()
        if not rows or (not is_admin and any(row[0] != actor_id for row in rows)):
            raise SourceNotFound("삭제할 원문을 찾을 수 없습니다.")
        target = _source_and_duplicates_where()
        params = (NAMESPACE, source_id, NAMESPACE, source_id)
        changed = conn.execute(
            f"update uploaded_files set deleted_at = now() where ({target}) and deleted_at is null"
            " returning topic_id",
            params,
        ).fetchall()
        topics = sorted({str(row[0]) for row in changed if row[0] is not None})
        _record_changes(conn, topics)


def _source_and_duplicates_where() -> str:
    return (
        "(source_namespace = %s and source_id = %s)"
        " or (original_upload_id, original_file_number) in ("
        "select upload_id, file_number from uploaded_files"
        " where source_namespace = %s and source_id = %s)"
    )


def results(upload_id: str, user_id: str) -> list[Result]:
    """본인이 올린 결과만 돌려준다. 남의 것이면 없는 업로드처럼 비어 있다."""
    with connect() as conn:
        rows = conn.execute(
            "select file_number, file_name, status, failure_reason from uploaded_files"
            " where upload_id = %s and uploaded_by = %s order by file_number",
            (upload_id, user_id),
        ).fetchall()
    return [Result(*row) for row in rows]


def outcomes(upload_id: str, user_id: str) -> list[tuple[Result, Source | None]]:
    """results와 같은 결과에 원문을 붙인다. 한 번에 읽어 둘의 상태가 어긋나지 않는다."""
    with connect() as conn:
        rows = conn.execute(
            "select f.file_number, f.file_name, f.status, f.failure_reason,"
            f" {', '.join(f's.{column}' for column in SOURCE_COLUMNS)}"
            " from uploaded_files f left join uploaded_files s on s.source_id is not null"
            " and s.upload_id = coalesce(f.original_upload_id, f.upload_id)"
            " and s.file_number = coalesce(f.original_file_number, f.file_number)"
            " where f.upload_id = %s and f.uploaded_by = %s order by f.file_number",
            (upload_id, user_id),
        ).fetchall()
    return [(Result(*row[:4]), Source(*row[4:]) if row[4] else None) for row in rows]


def unsaved(source: Source, operation_key: str) -> None:
    """저장 요청이 오류로 끝났다고 적는다. 저장되지 않은 것이 확실할 때만 실패다.

    예외만으로는 앞선 요청이나 다른 쪽이 저장했는지 알 수 없어 작업 기록(resources)을 본다.
    """
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 확인하고 적는 사이에 다른 쪽이 작업을 맡지 못하게 잠근다
        query = (
            "select status = 'PENDING'"
            " and coalesce(claim_expires_at <= clock_timestamp(), true)"
            " from external_resources where operation_key = %s"
        )
        row = conn.execute(f"{query} for update", (operation_key,)).fetchone()
        if row is None:
            # 아직 없는 작업은 행으로 잠글 수 없다. 등록하던 쪽이 끝나기를 기다렸다가 다시 읽는다.
            # 표를 잠그면 행도 바뀌지 않는다. 행까지 잠그면 그 행을 잠그고 쓰려는 쪽과 서로 기다린다
            conn.execute("lock table external_resources in share row exclusive mode")
            row = conn.execute(query, (operation_key,)).fetchone()
        if row is None or row[0]:
            _update(conn, source, "FAILED", None, NOT_SAVED)
        else:
            _update(conn, source, "PENDING", None, None)


def _inherit(conn: Connection[tuple[Any, ...]], user_id: str, file: NewFile) -> tuple[NewFile, str]:
    """고칠 원문이 본인 것인지 보고, 앞선 판본에 금지한 것이 있으면 이어받는다."""
    if file.revises is None:
        return file, user_id
    owned = conn.execute(
        "select 1 from uploaded_files"
        " where source_namespace = %s and source_id = %s and uploaded_by = %s"
        " and deleted_at is null limit 1",
        (NAMESPACE, file.revises, user_id),
    ).fetchone()
    if owned is None:
        raise SourceNotFound("고칠 원문을 찾을 수 없습니다. 본인이 올린 원문만 고칠 수 있습니다.")
    same = _same(conn, file)
    if same and same.source_id != file.revises:
        raise UploadConflict("이미 다른 원문으로 등록한 내용입니다.")
    if same is not None:
        return file, user_id
    banned = conn.execute(
        "select sharing_decided_by from uploaded_files"
        " where source_namespace = %s and source_id = %s and sharing = 'FORBIDDEN'"
        " order by substr(revision, 2)::integer asc limit 1",
        (NAMESPACE, file.revises),
    ).fetchone()
    if banned is not None and banned[0] is not None:
        return replace(file, sharing="FORBIDDEN"), str(banned[0])
    return file, user_id


def _topic(conn: Connection[tuple[Any, ...]], user_id: str, file: NewFile) -> str | None:
    if file.revises is not None:
        if file.topic_id is not None or file.question is not None or file.category is not None:
            raise learning_topics.InvalidTopic("수정판의 질문은 원문에서 이어받습니다.")
        row = conn.execute(
            "select topic_id from uploaded_files where source_namespace = %s and source_id = %s"
            " and uploaded_by = %s and deleted_at is null"
            " order by substr(revision, 2)::integer desc limit 1",
            (NAMESPACE, file.revises, user_id),
        ).fetchone()
        if row is None:
            raise SourceNotFound("고칠 원문을 찾을 수 없습니다.")
        if file.sha256 is None:
            return None
        return str(row[0]) if row[0] is not None else None
    if file.topic_id is not None:
        if file.question is not None or file.category is not None:
            raise learning_topics.InvalidTopic("기존 질문과 새 질문을 함께 지정할 수 없습니다.")
        topic = learning_topics.get(conn, file.topic_id)
        return None if file.sha256 is None else topic.topic_id
    if file.question is not None or file.category is not None:
        if file.question is None or file.category is None:
            raise learning_topics.InvalidTopic("새 질문과 대주제를 함께 입력하세요.")
        if file.sha256 is None:
            learning_topics.validate_new(file.question, file.category)
            return None
        return learning_topics.create(conn, file.question, file.category).topic_id
    return None  # 내부 호환 호출용. 업로드 API는 revises가 없으면 질문을 필수로 받는다


def _insert(
    conn: Connection[tuple[Any, ...]],
    upload_id: str,
    number: int,
    user_id: str,
    file: NewFile,
    decided_by: str,
    topic_id: str | None,
) -> str | None:
    status: Status = "PENDING"
    first = _same(conn, file)
    source: tuple[str | None, ...] = (None, None, None)
    if file.sha256 is None:
        status = "FAILED"
    elif first:
        if first.deleted_at is not None:
            raise UploadConflict("이미 삭제된 원문과 같은 내용입니다.")
        if first.topic_id != topic_id:
            raise UploadConflict("이미 등록된 원문의 질문과 다릅니다.")
        status = "SAVED" if first.status == "SAVED" else "PENDING"
    elif file.revises:
        source = (NAMESPACE, file.revises, _next_revision(conn, file.revises))
    else:
        source = (NAMESPACE, _new_id(conn), "r1")
    confirmed = file.sharing != "UNKNOWN"
    conn.execute(
        "insert into uploaded_files (upload_id, file_number, file_name, status, failure_reason,"
        " sharing, sharing_decided_by, sharing_decided_at,"
        " source_namespace, source_id, revision,"
        " original_upload_id, original_file_number, sha256, drive_file_id, uploaded_by,"
        " revises_source_id, topic_id)"
        " values (%s, %s, %s, %s, %s, %s, %s, case when %s then now() end,"
        " %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            upload_id,
            number,
            file.name,
            status,
            NOT_MARKDOWN if status == "FAILED" else None,
            file.sharing,
            decided_by if confirmed else None,
            confirmed,
            *source,
            first and first.upload_id,
            first and first.file_number,
            file.sha256,
            first and first.drive_file_id,
            user_id,
            file.revises,
            topic_id,
        ),
    )
    return topic_id if source[1] is not None else None


def _share(conn: Connection[tuple[Any, ...]], user_id: str, file: NewFile) -> list[str]:
    """직접 확인한 값만 처음 행에 반영한다. 금지는 다시 올려서 풀 수 없다.

    다른 사람이 허용한 것을 처음 올린 사람이 다시 허용하면 확인한 사람을 바꾼다. preflight가 처음
    올린 사람의 확인만 인정한다.
    """
    if file.sha256 is None:
        return []
    changed = conn.execute(
        "update uploaded_files set sharing = %s, sharing_decided_by = %s,"
        " sharing_decided_at = now()"
        " where source_namespace = %s and sha256 = %s"
        " and (deleted_at is null or %s = 'FORBIDDEN')"
        " and (sharing = any(%s)"
        " or (sharing = 'ALLOWED' and %s = 'ALLOWED'"
        " and uploaded_by = %s and sharing_decided_by <> uploaded_by))"
        " returning topic_id",
        (
            file.sharing,
            user_id,
            NAMESPACE,
            file.sha256,
            file.sharing,
            {"UNKNOWN": [], "ALLOWED": ["UNKNOWN"], "FORBIDDEN": ["UNKNOWN", "ALLOWED"]}[
                file.sharing
            ],
            file.sharing,
            user_id,
        ),
    ).fetchall()
    topics = [str(row[0]) for row in changed if row[0] is not None]
    if file.sharing == "FORBIDDEN":
        changed = conn.execute(
            "update uploaded_files later set sharing = 'FORBIDDEN', sharing_decided_by = %s,"
            " sharing_decided_at = now()"
            " from uploaded_files target"
            " where target.source_namespace = %s and target.sha256 = %s"
            " and later.source_namespace = target.source_namespace"
            " and later.source_id = target.source_id"
            " and substr(later.revision, 2)::integer > substr(target.revision, 2)::integer"
            " and later.sharing <> 'FORBIDDEN' returning later.topic_id",
            (user_id, NAMESPACE, file.sha256),
        ).fetchall()
        topics.extend(str(row[0]) for row in changed if row[0] is not None)
    return topics


def _finish(source: Source, status: Status, drive_file_id: str | None, reason: str | None) -> int:
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        try:
            return _update(conn, source, status, drive_file_id, reason)
        except UniqueViolation:
            raise FatalError(f"다른 원문에 이미 쓴 Drive 파일입니다: {source.source_id}") from None


def _update(
    conn: Connection[tuple[Any, ...]],
    source: Source,
    status: Status,
    drive_file_id: str | None,
    reason: str | None,
) -> int:
    """처음 행과 다시 올린 행을 함께 바꾼다. 이미 저장한 파일은 다른 결과로 바꾸지 않는다."""
    key = (source.upload_id, source.file_number)
    changed = conn.execute(
        "update uploaded_files set status = %s, drive_file_id = %s, failure_reason = %s"
        " where ((upload_id, file_number) = (%s, %s)"
        " or (original_upload_id, original_file_number) = (%s, %s))"
        " and (status <> 'SAVED' or drive_file_id = %s) returning topic_id",
        (status, drive_file_id, reason, *key, *key, drive_file_id),
    ).fetchall()
    _record_changes(conn, [str(row[0]) for row in changed if row[0] is not None])
    return len(changed)


def _record_changes(conn: Connection[tuple[Any, ...]], topic_ids: Iterable[str]) -> None:
    """변경 ID 발급과 커밋 순서를 직렬화한다. 항상 트랜잭션의 마지막 쓰기로 부른다."""
    unique = list(dict.fromkeys(topic_ids))
    if not unique:
        return
    # identity 순번은 커밋 순서를 보장하지 않아 표 잠금으로 낮은 ID가 먼저 커밋되게 한다
    conn.execute("lock table learning_topic_changes in share row exclusive mode")
    for topic_id in unique:
        conn.execute("insert into learning_topic_changes(topic_id) values (%s)", (topic_id,))


def _same(conn: Connection[tuple[Any, ...]], file: NewFile) -> Source | None:
    return _source(conn, "source_namespace = %s and sha256 = %s", NAMESPACE, file.sha256)


def _source(conn: Connection[tuple[Any, ...]], where: str, *values: str | None) -> Source | None:
    row = conn.execute(
        f"select {', '.join(SOURCE_COLUMNS)} from uploaded_files where {where}",
        values,
    ).fetchone()
    return Source(*row) if row else None


def _new_id(conn: Connection[tuple[Any, ...]]) -> str:
    # 행은 지우지 않으므로 가장 큰 번호 다음은 다른 원문의 번호와 겹치지 않는다
    row = conn.execute(
        "select coalesce(max(substr(source_id, 2)::integer), 0) + 1 from uploaded_files"
        " where source_namespace = %s",
        (NAMESPACE,),
    ).fetchone()
    assert row
    return f"S{row[0]:02d}"


def _next_revision(conn: Connection[tuple[Any, ...]], source_id: str) -> str:
    row = conn.execute(
        "select max(substr(revision, 2)::integer) + 1 from uploaded_files"
        " where source_namespace = %s and source_id = %s",
        (NAMESPACE, source_id),
    ).fetchone()
    if not row or row[0] is None:
        raise FatalError(f"고칠 원문을 찾을 수 없습니다: {source_id}")
    return f"r{row[0]}"

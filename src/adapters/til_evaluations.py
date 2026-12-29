"""TIL 평가 기록을 DB에 쌓는다. 저장한 기록은 고치거나 지우지 않는다.

with connect() as conn: 안에서 부른다. 저장됐는지 모르면 connect()가 ManualRequiredError를 낸다.
같은 기록으로 다시 불러도 한 건만 남는다.
"""

from typing import Any, Literal, Self

from psycopg import Connection
from pydantic import model_validator

from common.exceptions import FatalError, ManualRequiredError
from reelforge.contracts.base import Identifier, Sha256
from reelforge.contracts.documents import DocumentRef

from .resources import operation_key
from .settings import LOCK_TIMEOUT


class TilEvaluation(DocumentRef):
    """docs/schema.md의 "TIL 평가 기록". 저장한 시각(created_at)은 DB가 적는다."""

    evaluation_id: Identifier
    run_id: Identifier
    rubric_version: Identifier
    evaluator: Identifier
    sha256: Sha256  # 평가한 파일
    decision: Literal["READY", "REJECT", "HOLD"]
    release: Literal["CLEAR", "BLOCK"]
    # 아래 다섯은 이전 판과 비교했을 때만 넣는다. 비교했지만 확인하지 못한 값은 None이다
    compared_evaluation_id: Identifier | None = None
    requests_resolved: bool | None = None
    facts_and_limits_preserved: bool | None = None
    new_errors: bool | None = None
    adopted: bool | None = None  # 비교 결과의 ACCEPT는 True, REJECT는 False, HOLD는 None

    @model_validator(mode="after")
    def check_comparison(self) -> Self:
        """evaluation/revision.py의 RevisionReview.decide와 같은 규칙이다. DB도 같은 것을 본다."""
        seen = (self.requests_resolved, self.facts_and_limits_preserved, self.new_errors)
        if self.compared_evaluation_id is None:
            if (*seen, self.adopted) != (None,) * 4:
                raise ValueError("비교한 이전 판이 없으면 비교한 값도 없어야 합니다")
            return self
        adopted = None
        if self.decision != "HOLD" and None not in seen:
            adopted = self.decision == "READY" and seen == (True, True, False)
        if self.adopted is not adopted:
            raise ValueError("adopted가 판정과 비교한 값에 맞지 않습니다")
        return self


COLUMNS = tuple(TilEvaluation.model_fields)


def save(conn: Connection[tuple[Any, ...]], record: TilEvaluation) -> None:
    """같은 evaluation_id로 같은 내용이 있으면 그대로 두고, 내용이 다르면 거절한다.

    Drive에 저장을 마친 바로 그 파일의 평가만 받는다. 기록이 다르면 ManualRequiredError다.
    """
    values = record.model_dump()
    conn.execute(LOCK_TIMEOUT)
    # content_hash는 저장한 파일의 해시다. document_versions.content_sha256은 발급용이라 다르다
    stored = conn.execute(
        "select 1 from document_versions v"
        " join external_resources r on r.external_id = v.drive_file_id"
        " where v.document_id = %s and v.version = %s and v.status = 'STORED'"
        " and r.operation_key = %s and r.status = 'DONE' and r.content_hash = %s for share",
        (
            record.document_id,
            record.version,
            operation_key("drive", "til_normalized", record.document_id, record.version),
            record.sha256,
        ),
    ).fetchone()
    if stored is None:
        raise ManualRequiredError(f"Drive에 저장을 마친 파일의 평가가 아닙니다: {record.key}")
    if record.compared_evaluation_id is not None:
        before = read(conn, record.compared_evaluation_id)
        if (
            before is None
            or (before.run_id, before.document_id, before.rubric_version)
            != (record.run_id, record.document_id, record.rubric_version)
            or before.version >= record.version
        ):
            raise FatalError(
                f"비교한 평가가 같은 실행, 문서, 평가표의 이전 판이 아닙니다: {record.key}"
            )
    conn.execute(
        f"insert into til_evaluations ({', '.join(COLUMNS)})"
        f" values ({', '.join(['%s'] * len(COLUMNS))}) on conflict (evaluation_id) do nothing",
        [values[name] for name in COLUMNS],
    )
    if read(conn, record.evaluation_id) != record:
        raise FatalError(f"같은 평가 ID가 다른 내용으로 저장돼 있습니다: {record.key}")


def earlier_sharing_clear(conn: Connection[tuple[Any, ...]], til: DocumentRef) -> bool:
    """이전 저장 판본의 최신 평가 중 공유 금지나 평가 누락이 있으면 전송을 막는다."""
    if til.version == 1:
        return True
    blocked = conn.execute(
        "select 1 from document_versions v"
        " where v.document_id = %s and v.version < %s and v.status = 'STORED'"
        " and (select e.release from til_evaluations e"
        " where e.document_id = v.document_id and e.version = v.version"
        " order by e.created_at desc, e.evaluation_id desc limit 1) is distinct from 'CLEAR'"
        " limit 1",
        (til.document_id, til.version),
    ).fetchone()
    return blocked is None


def stored_between(
    conn: Connection[tuple[Any, ...]], before: DocumentRef, after: DocumentRef
) -> bool:
    """두 판 사이에 저장을 마친 판이 있는가. 있으면 before는 바로 앞 판이 아니다.

    저장 중인 판은 잠가서, 이 트랜잭션이 끝난 뒤에야 저장을 마칠 수 있다.
    """
    conn.execute(LOCK_TIMEOUT)
    rows = conn.execute(
        "select status from document_versions"
        " where document_id = %s and version > %s and version < %s for share",
        (after.document_id, before.version, after.version),
    ).fetchall()
    return ("STORED",) in rows


def read(conn: Connection[tuple[Any, ...]], evaluation_id: str) -> TilEvaluation | None:
    return _first(conn, "evaluation_id = %s", evaluation_id)


def latest(conn: Connection[tuple[Any, ...]], til: DocumentRef) -> TilEvaluation | None:
    """이 판의 가장 최근 평가. 다른 실행에서 한 평가일 수도 있다."""
    # shortcut: 저장한 시각이 같으면 evaluation_id가 큰 쪽이다. 실제 순서가 필요하면 순번을 둔다
    return _first(conn, "document_id = %s and version = %s", til.document_id, til.version)


def _first(
    conn: Connection[tuple[Any, ...]], where: str, *params: str | int
) -> TilEvaluation | None:
    row = conn.execute(
        f"select {', '.join(COLUMNS)} from til_evaluations where {where}"
        " order by created_at desc, evaluation_id desc limit 1",
        params,
    ).fetchone()
    return TilEvaluation(**dict(zip(COLUMNS, row, strict=True))) if row else None

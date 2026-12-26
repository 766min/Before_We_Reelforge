"""TIL 채택 결정을 DB에 쌓는다. 저장한 기록은 고치거나 지우지 않는다.

with connect() as conn: 안에서 부른다. 근거를 다시 읽는 조회와 저장을 한 트랜잭션으로 묶을 수 있다.
저장됐는지 모르면 connect()가 ManualRequiredError를 낸다. 같은 기록으로 다시 불러도 한 건만 남는다.
"""

import re
from datetime import UTC, datetime
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import TypeAdapter, ValidationError

from common.exceptions import FatalError
from reelforge.contracts.adoption import TilAdoption
from reelforge.contracts.base import Sha256
from reelforge.contracts.documents import DocumentRef

from .settings import LOCK_TIMEOUT

COLUMNS = tuple(TilAdoption.model_fields)


def system_id(
    *,
    run_id: str,
    document_id: str,
    version: int,
    evaluation_id: str,
    sha256: str,
    basis_sha256: str,
) -> str:
    """자동 채택의 adoption_id. 근거 해시까지 넣어 근거만 바뀐 재시도를 다른 기록으로 구분한다."""
    _check_basis(basis_sha256)
    return f"{run_id}:{document_id}:{version}:{evaluation_id}:{sha256}:{basis_sha256}"


def save(conn: Connection[tuple[Any, ...]], record: TilAdoption) -> TilAdoption:
    """기록을 저장하고 이 판본의 최신 결정을 돌려준다. 이미 있는 기록이면 새로 쓰지 않는다.

    방금 넘긴 기록이 아니라 그 뒤의 반려나 다른 실행, 다른 평가의 승인이 돌아올 수 있다.
    APPROVED만 보고 P04로 넘기지 않는다. 부르는 쪽이 평가, 파일, 비교 기록을 새로 읽어 matches()로
    확인하고, 근거 해시도 확인할 때와 같은지 대조한다.

    adoption_id에는 근거 해시가 있어야 한다. 자동 채택은 system_id()로 만들고, 관리자 결정은 H00의
    request_id를 그대로 쓴다.
    """
    record = _checked(record.model_dump(warnings=False))
    if record.adoption_id != _expected_id(record):
        raise FatalError(f"채택 ID가 기록의 내용과 맞지 않습니다: {record.key}")
    conn.execute(LOCK_TIMEOUT)
    # 반려가 있는지 보고 저장하는 사이에 다른 결정이 끼어들지 못하게 한다. 조회는 막지 않는다
    # shortcut: 저장은 표 전체에서 한 번에 하나씩 한다. 저장이 늘면 기다리는 시간을 재고 바꾼다
    conn.execute("lock table til_adoptions in share row exclusive mode")
    saved = _select(
        conn,
        "adoption_id = %s or (actor = 'SYSTEM' and actor = %s"
        " and (run_id, document_id, version, evaluation_id) = (%s, %s, %s, %s))",
        record.adoption_id,
        record.actor,
        record.run_id,
        record.document_id,
        record.version,
        record.evaluation_id,
    )
    if any(_content(old) != _content(record) for old in saved):
        raise FatalError(f"같은 채택 기록이 다른 내용으로 저장돼 있습니다: {record.key}")
    if not saved:
        if record.actor == "SYSTEM" and _rejected(history(conn, record)):
            raise FatalError(f"반려한 적이 있어 자동으로 채택할 수 없습니다: {record.key}")
        values = record.model_dump() | {
            "sources": Jsonb([source.model_dump() for source in record.sources]),
            "decided_at": datetime.fromisoformat(record.decided_at),
        }
        conn.execute(
            f"insert into til_adoptions ({', '.join(COLUMNS)})"
            f" values ({', '.join(['%s'] * len(COLUMNS))})",
            [values[name] for name in COLUMNS],
        )
    return latest(conn, record) or record


def history(conn: Connection[tuple[Any, ...]], til: DocumentRef) -> list[TilAdoption]:
    """이 판본의 모든 결정을 오래된 순서로 읽는다. 다른 실행에서 한 결정도 들어 있다."""
    return _select(conn, "document_id = %s and version = %s", til.document_id, til.version)


def latest(conn: Connection[tuple[Any, ...]], til: DocumentRef) -> TilAdoption | None:
    """이 판본의 최신 결정. 지금 평가와 파일에도 맞는지는 부르는 쪽이 matches()로 확인한다."""
    found = history(conn, til)
    if _rejected(found):
        # 자동 채택은 반려 뒤에 저장될 수 없다. 서버 시계가 달라 더 늦게 적혔어도 반려보다 앞선다
        found = [record for record in found if record.actor == "ADMIN"]
    return found[-1] if found else None


def _expected_id(record: TilAdoption) -> str:
    """기록의 값으로 다시 만든 ID. 실행 ID나 평가 ID에 ':'이 있을 수 있어 앞에서 나누지 않는다."""
    if record.actor == "SYSTEM":
        return system_id(
            run_id=record.run_id,
            document_id=record.document_id,
            version=record.version,
            evaluation_id=record.evaluation_id,
            sha256=record.sha256,
            basis_sha256=record.adoption_id.rpartition(":")[2],
        )
    # graph.py의 check_til이 만드는 request_id와 같은 모양이다
    rest, _, round_ = record.adoption_id.rpartition(":")
    basis = rest.rpartition(":")[2]
    _check_basis(basis)
    if not re.fullmatch(r"0|[1-9][0-9]*", round_):
        raise FatalError(f"관리자 결정의 ID는 H00의 request_id여야 합니다: {record.key}")
    target = (record.key, record.evaluation_id, record.sha256, basis)
    return ":".join((record.run_id, "H00", *target, round_))


def _check_basis(basis_sha256: str) -> None:
    try:
        TypeAdapter(Sha256).validate_python(basis_sha256)
    except ValidationError:
        raise FatalError("채택 ID에 넣은 근거 해시를 확인하세요.") from None


def _rejected(records: list[TilAdoption]) -> bool:
    return any(record.decision == "REJECTED" for record in records)


def _content(record: TilAdoption) -> dict[str, Any]:
    """같은 결정인지 가리는 값. 원문의 순서와 시각의 시간대 표기는 달라도 된다."""
    content = record.model_dump() | {
        "sources": set(record.sources),
        "decided_at": datetime.fromisoformat(record.decided_at),
    }
    if record.actor == "SYSTEM":
        # 다시 하면 시각은 달라진다. 근거가 바뀌었는지는 adoption_id에 든 근거 해시로 가린다
        del content["decided_at"]
    return content


def _select(conn: Connection[tuple[Any, ...]], where: str, *params: str | int) -> list[TilAdoption]:
    # 같은 시각이면 'REJECTED'가 'APPROVED'보다 뒤에 와서 반려가 최신이 된다
    rows = conn.execute(
        f"select {', '.join(COLUMNS)} from til_adoptions where {where}"
        " order by decided_at, decision, adoption_id",
        params,
    ).fetchall()
    records = []
    for row in rows:
        data = dict(zip(COLUMNS, row, strict=True))
        data["sources"] = tuple(data["sources"])
        data["decided_at"] = data["decided_at"].astimezone(UTC).isoformat()
        records.append(_checked(data))
    return records


def _checked(data: dict[str, Any]) -> TilAdoption:
    """model_copy나 model_construct로 만든 기록은 검사를 거치지 않았을 수 있어 다시 확인한다."""
    try:
        return TilAdoption.model_validate(data)
    except ValidationError:
        raise FatalError("TIL 채택 기록의 형식이 맞지 않습니다.") from None

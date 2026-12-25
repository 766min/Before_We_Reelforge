"""TIL 채택 결정을 DB에 쌓는다. 저장한 기록은 고치거나 지우지 않는다.

with connect() as conn: 안에서 부른다. 근거를 다시 읽는 조회와 저장을 한 트랜잭션으로 묶을 수 있다.
저장됐는지 모르면 connect()가 ManualRequiredError를 낸다. 같은 기록으로 다시 불러도 한 건만 남는다.
"""

from datetime import UTC, datetime
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from common.exceptions import FatalError
from reelforge.contracts.adoption import TilAdoption
from reelforge.contracts.documents import DocumentRef

from .db import connect
from .settings import LOCK_TIMEOUT

COLUMNS = tuple(TilAdoption.model_fields)


def setup() -> None:
    """표를 만든다. 배포할 때 한 번만 실행한다."""
    with connect() as conn:
        # shortcut: run_id에 외래키가 없다. workflow_runs를 만드는 이슈에서 추가한다
        conn.execute(
            "create table if not exists til_adoptions ("
            " adoption_id text primary key,"
            " run_id text not null,"
            " document_id text not null,"
            " version integer not null check (version >= 1),"
            " sha256 text not null,"
            " evaluation_id text not null,"
            " sources jsonb not null,"
            " decision text not null check (decision in ('APPROVED', 'REJECTED')),"
            " reason text,"
            " actor text not null check (actor in ('SYSTEM', 'ADMIN')),"
            " comparison_id text,"
            " rule_version text,"
            " comparison_passed boolean,"
            " decided_by text,"
            " decided_at timestamptz not null,"
            " check ((decision = 'REJECTED') = (reason is not null)),"
            " check ((actor = 'ADMIN') = (decided_by is not null)),"
            " check ((comparison_id is null) = (rule_version is null)),"
            " check (comparison_id is not null or comparison_passed is null),"
            " check (actor = 'ADMIN' or (decision = 'APPROVED' and comparison_passed is true)))"
        )
        conn.execute(
            "create unique index if not exists til_adoptions_system_key on til_adoptions"
            " (run_id, document_id, version, evaluation_id) where actor = 'SYSTEM'"
        )


def save(conn: Connection[tuple[Any, ...]], record: TilAdoption) -> TilAdoption:
    """기록을 저장하고 이 판본의 최신 결정을 돌려준다. 이미 있는 기록이면 새로 쓰지 않는다.

    방금 넘긴 기록이 아니라 그 뒤의 반려나 다른 실행, 다른 평가의 승인이 돌아올 수 있다.
    APPROVED만 보고 P04로 넘기지 않는다. 부르는 쪽이 평가, 파일, 비교 기록을 새로 읽어 matches()로
    확인하고, 근거 해시도 확인할 때와 같은지 대조한다.
    """
    record = _checked(record.model_dump(warnings=False))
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


def _rejected(records: list[TilAdoption]) -> bool:
    return any(record.decision == "REJECTED" for record in records)


def _content(record: TilAdoption) -> dict[str, Any]:
    """같은 결정인지 가리는 값. 원문의 순서와 시각의 시간대 표기는 달라도 된다."""
    content = record.model_dump() | {
        "sources": set(record.sources),
        "decided_at": datetime.fromisoformat(record.decided_at),
    }
    if record.actor == "SYSTEM":
        # 자동 채택은 system_key로 같은 시도를 찾으므로 다시 할 때 ID와 시각이 달라질 수 있다
        del content["adoption_id"], content["decided_at"]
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


if __name__ == "__main__":
    setup()
    print("TIL 채택 표 준비 완료")

"""Drive 파일, Notion 행, Buffer 예약을 만들기 전에 DB에 적어 두 번 만들지 않게 한다.

claim → (Drive만 reserve_id) → mark_sent → 외부 요청 → done, rejected, unknown 순서로 부른다.
함수마다 저장을 마치고 돌아온다. mark_sent가 오류 없이 끝났을 때만 외부 요청을 보낸다.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, get_args
from uuid import uuid4

from psycopg import Connection

from common.exceptions import FatalError, ManualRequiredError, RetryableError

from .db import connect
from .settings import LOCK_TIMEOUT

Provider = Literal["drive", "notion", "buffer"]
# Drive 문서의 resource_type. 작업 키에 들어가므로 한번 쓴 이름은 바꾸지 않는다
DocumentType = Literal["til_raw", "til_normalized", "storyboard_json", "storyboard_markdown"]
Status = Literal["PENDING", "SENT", "DONE", "UNKNOWN"]

CLAIM_MINUTES = 10


@dataclass(frozen=True)
class Resource:
    operation_key: str
    status: Status
    external_id: str | None
    url: str | None


@dataclass(frozen=True)
class Record(Resource):
    """맡지 않고 읽기만 한 작업 기록."""

    parent_id: str | None
    content_hash: str | None  # 보낸 바이트의 해시
    in_progress: bool  # 맡은 쪽이 아직 요청을 보낼 수 있는가


@dataclass(frozen=True)
class Claim(Resource):
    """맡은 작업. DONE이면 이미 끝난 것이라, 실제 파일이나 행의 내용이 맞는지 확인하고
    external_id를 그대로 쓴다. 없거나 다르면 unknown을 부르고, 조회가 실패했으면 그대로 둔다.

    SENT면 이전 요청의 결과를 모른다. Drive는 같은 파일 ID로 다시 보내고, 그 밖에는 조회해서
    있으면 done, 없으면 unknown을 부른다.
    """

    owner: str


@dataclass(frozen=True)
class Sent:
    """보냈다고 적은 요청 하나."""

    claim: Claim
    at: datetime
    first: bool  # 결과를 모르는 이전 요청이 없었는가


def operation_key(provider: Provider, resource_type: str, target_id: str, version: int) -> str:
    """같은 대상과 버전이면 다시 실행해도 같은 키가 나온다."""
    if (
        provider not in get_args(Provider)
        or not re.fullmatch(r"[a-z_]+", resource_type)
        or not re.fullmatch(r"\S+", target_id)
        or version < 1
    ):
        raise FatalError("외부 작업의 서비스, 종류, 대상 ID, 버전을 확인하세요.")
    return f"{provider}:{resource_type}:{target_id}:v{version}"


def read(key: str) -> Record | None:
    with connect() as conn:
        row = conn.execute(
            "select operation_key, status, external_id, url, parent_id, content_hash,"
            " coalesce(claim_expires_at > clock_timestamp(), false) from external_resources"
            " where operation_key = %s",
            (key,),
        ).fetchone()
    return Record(*row) if row else None


def claim(
    provider: Provider,
    resource_type: str,
    target_id: str,
    version: int,
    *,
    content_hash: str,
    run_id: str | None = None,
    parent_id: str | None = None,
) -> Claim:
    """작업을 등록하고 맡는다. 맡은 쪽이 멈춰 시간이 지났으면 이어받는다.

    run_id는 실행 전에 만드는 페르소나 페이지와 업로드 파일이면 비운다. 이미 등록된 작업이면
    처음 만든 실행의 것을 그대로 둔다.
    """
    key = operation_key(provider, resource_type, target_id, version)
    if not re.fullmatch(r"[0-9a-f]{64}", content_hash):
        raise FatalError("외부 작업의 내용 해시를 확인하세요.")
    owner = uuid4().hex
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        conn.execute(
            "insert into external_resources (resource_id, run_id, provider, resource_type,"
            " operation_key, status, claimed_by, claim_expires_at, parent_id, content_hash,"
            " version) values (%s, %s, %s, %s, %s, 'PENDING', %s,"
            " clock_timestamp() + make_interval(mins => %s), %s, %s, %s)"
            " on conflict (operation_key) do nothing",
            (
                uuid4().hex,
                run_id,
                provider,
                resource_type,
                key,
                owner,
                CLAIM_MINUTES,
                parent_id,
                content_hash,
                version,
            ),
        )
        row = _locked(conn, key)
        if (row["content_hash"], row["parent_id"]) != (content_hash, parent_id):
            raise FatalError(f"같은 작업에 다른 내용이나 위치가 등록돼 있습니다: {key}")
        if row["status"] == "UNKNOWN":
            raise ManualRequiredError(f"이전 요청의 결과를 사람이 확인해야 합니다: {key}")
        if row["status"] != "DONE" and row["claimed_by"] != owner:
            taken = conn.execute(
                "update external_resources set claimed_by = %s, updated_at = now(),"
                " claim_expires_at = clock_timestamp() + make_interval(mins => %s)"
                " where operation_key = %s and claim_expires_at <= clock_timestamp()",
                (owner, CLAIM_MINUTES, key),
            )
            if not taken.rowcount:
                raise RetryableError(f"다른 쪽에서 진행 중인 작업입니다: {key}")
    return Claim(key, row["status"], row["external_id"], row["url"], owner)


def reserve_id(claim: Claim, external_id: str) -> str:
    """미리 받은 Drive 파일 ID를 적고, 저장할 때 쓸 ID를 돌려준다. 이미 적은 ID가 먼저다."""
    _check_id(external_id)
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        row = conn.execute(
            "update external_resources set external_id = coalesce(external_id, %s),"
            " updated_at = now() where operation_key = %s and claimed_by = %s"
            " and claim_expires_at > clock_timestamp() and provider = 'drive'"
            " returning external_id",
            (external_id, claim.operation_key, claim.owner),
        ).fetchone()
        if not row:
            raise _lost(claim)
    return str(row[0])


def mark_sent(claim: Claim) -> Sent:
    """외부 요청을 보내기 직전에 적는다. 오류가 나면 요청을 보내지 않는다."""
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        row = _locked(conn, claim.operation_key)
        if row["claimed_by"] != claim.owner:
            raise _lost(claim)
        if row["provider"] == "drive":
            if not row["external_id"]:
                raise FatalError("Drive는 파일 ID를 먼저 적어야 합니다.")
        elif row["sent_at"]:
            # 같은 ID로 다시 보낼 수 없는 서비스라 또 보내면 두 개가 될 수 있다
            raise ManualRequiredError(f"이미 보낸 요청의 결과를 모릅니다: {claim.operation_key}")
        sent = conn.execute(
            "update external_resources set status = 'SENT', sent_at = clock_timestamp(),"
            " updated_at = now() where operation_key = %s"
            " and claim_expires_at > clock_timestamp() returning sent_at",
            (claim.operation_key,),
        ).fetchone()
        if not sent:
            raise _lost(claim)
    return Sent(claim, sent[0], first=row["sent_at"] is None)


def extend(claim: Claim) -> None:
    """mark_sent 뒤에 순서를 기다렸으면 쓰기 직전에 부른다. 아직 맡고 있을 때만 시간을 늘린다.

    오류가 나면 요청을 보내지 않는다.
    """
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        kept = conn.execute(
            "update external_resources set updated_at = now(),"
            " claim_expires_at = clock_timestamp() + make_interval(mins => %s)"
            " where operation_key = %s and claimed_by = %s"
            " and claim_expires_at > clock_timestamp()",
            (CLAIM_MINUTES, claim.operation_key, claim.owner),
        )
        if not kept.rowcount:
            raise _lost(claim)


def release(claim: Claim) -> None:
    """맡은 뒤 아무것도 보내지 않았을 때 내려놓는다. 상태와 ID는 그대로다."""
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        conn.execute(
            "update external_resources set claim_expires_at = clock_timestamp(),"
            " updated_at = now() where operation_key = %s and claimed_by = %s",
            (claim.operation_key, claim.owner),
        )


def rejected(sent: Sent) -> None:
    """서비스가 분명히 거절했을 때만 부른다. 작업을 내려놓으므로 다시 하려면 claim부터 한다.

    결과를 모르는 이전 요청이 있었으면 SENT로 남는다.
    """
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        changed = conn.execute(
            "update external_resources set claim_expires_at = clock_timestamp(),"
            " status = case when %s then 'PENDING' else status end,"
            " sent_at = case when %s then null else sent_at end, updated_at = now()"
            " where operation_key = %s and claimed_by = %s and sent_at = %s and status = 'SENT'",
            (sent.first, sent.first, sent.claim.operation_key, sent.claim.owner, sent.at),
        )
        if not changed.rowcount:
            raise _lost(sent.claim)


def done(claim: Claim, external_id: str, url: str | None = None) -> None:
    """보냈다고 적은 요청의 결과를 확인한 뒤 적는다. 같은 결과로 다시 불러도 된다."""
    _check_id(external_id)
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        row = _locked(conn, claim.operation_key)
        if row["status"] == "DONE" and row["external_id"] == external_id:
            return
        if row["claimed_by"] != claim.owner:
            raise _lost(claim)
        if row["status"] != "SENT":
            raise FatalError(f"보냈다는 기록이 없어 끝낼 수 없습니다: {claim.operation_key}")
        if row["provider"] == "drive" and row["external_id"] != external_id:
            raise FatalError(f"적어 둔 Drive 파일 ID와 다릅니다: {claim.operation_key}")
        conn.execute(
            "update external_resources set status = 'DONE', external_id = %s, url = %s,"
            " claimed_by = null, claim_expires_at = null, updated_at = now()"
            " where operation_key = %s",
            (external_id, url, claim.operation_key),
        )


def unknown(claim: Claim) -> None:
    """만들어졌는지 확인할 수 없거나, 끝난 작업의 실제 내용이 기록과 다를 때 적는다.

    상태만 바꾸고 ID와 해시는 남긴다. 사람이 확인할 때까지 아무도 다시 맡지 못한다. 끝난 작업은
    claim이 DONE으로 돌려준 것으로만 바꿀 수 있다.
    """
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        row = _locked(conn, claim.operation_key)
        if row["status"] == "UNKNOWN":
            return
        # 끝난 작업은 소유자가 없다. 완료 전에 맡은 쪽의 늦은 응답은 받지 않는다
        finished = row["status"] == claim.status == "DONE"
        if not finished and row["claimed_by"] != claim.owner:
            raise _lost(claim)
        conn.execute(
            "update external_resources set status = 'UNKNOWN', claimed_by = null,"
            " claim_expires_at = null, updated_at = now() where operation_key = %s",
            (claim.operation_key,),
        )


COLUMNS = (
    "provider",
    "status",
    "claimed_by",
    "sent_at",
    "external_id",
    "parent_id",
    "url",
    "content_hash",
)


def _locked(conn: Connection[tuple[Any, ...]], key: str) -> dict[str, Any]:
    row = conn.execute(
        # 고정된 열과 조건만 조합하고 값은 매개변수로 전달한다.
        f"select {', '.join(COLUMNS)} from external_resources where operation_key = %s for update",  # noqa: S608
        (key,),
    ).fetchone()
    if not row:
        raise FatalError(f"등록되지 않은 외부 작업입니다: {key}")
    return dict(zip(COLUMNS, row, strict=True))


def _check_id(external_id: str) -> None:
    if not re.fullmatch(r"\S+", external_id):
        raise FatalError("외부 서비스가 준 ID를 확인하세요.")


def _lost(claim: Claim) -> RetryableError:
    return RetryableError(f"맡은 시간이 지났습니다. claim부터 다시 하세요: {claim.operation_key}")

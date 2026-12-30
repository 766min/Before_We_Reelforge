"""Buffer 예약을 지우거나 시각을 바꾸고, 옮긴 시각은 노션 카드에도 적는다.

누가 바꿨는지 DB에 남긴다. 부르는 쪽이 실행을 잠근다.
"""

import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from fastmcp import Client

from common.exceptions import FatalError, ManualRequiredError
from ports.records import Key

from . import notion
from .buffer import _iso, _moment, connect
from .db import connect as connect_db
from .mcp_call import call, run


@dataclass(frozen=True)
class Post:
    status: str  # Buffer가 준 그대로다. 예약은 scheduled, 올리는 중은 sending
    due_at: datetime | None
    content: tuple[str, tuple[str, ...]]  # 문구와 붙은 영상의 ID


class BufferBookings:
    def read(self, post_id: str) -> Post | None:
        """지금 Buffer에 있는 게시물. 지워졌으면 None이고, 확인하지 못하면 예외다."""
        return run(connect, lambda client: _read(client, post_id))

    def delete(self, post_id: str) -> bool:
        """지운 뒤 다시 읽어 없어졌는지 알려 준다. 되돌릴 수 없다."""

        async def work(client: Client[Any]) -> bool:
            with suppress(ManualRequiredError):  # 응답을 못 받아도 다시 읽어 확인한다
                await call(client, "delete_post", {"postId": post_id}, unsure=True)
            return await _read(client, post_id) is None

        return run(connect, work)

    def move(self, post_id: str, due: datetime) -> Post | None:
        """시각만 바꾸고 다시 읽은 게시물을 준다. 같은 시각으로 여러 번 불러도 된다."""

        async def work(client: Client[Any]) -> Post | None:
            with suppress(ManualRequiredError):
                await call(
                    client,
                    "edit_post",
                    {"postId": post_id, "mode": "customScheduled", "dueAt": _iso(due)},
                    unsure=True,
                )
            return await _read(client, post_id)

        return run(connect, work)


async def _read(client: Client[Any], post_id: str) -> Post | None:
    try:
        post = await call(client, "get_post", {"postId": post_id})
    except FatalError:
        if await _missing(client, post_id):
            return None
        raise
    try:
        if post["id"] != post_id:
            raise ManualRequiredError("Buffer가 다른 게시물을 돌려줬습니다. 확인하세요.")
        content = (post["text"], tuple(asset["id"] for asset in post["assets"]))
        return Post(post["status"], _moment(post.get("dueAt")), content)
    except (KeyError, TypeError):
        raise FatalError("Buffer 게시물 형식이 예상과 다릅니다.") from None


async def _missing(client: Client[Any], post_id: str) -> bool:
    """call은 거절한 이유를 버리므로, 없는 게시물이라 거절했는지 다시 묻는다."""
    result = await client.call_tool("get_post", {"postId": post_id}, raise_on_error=False)
    try:
        answer = json.loads(getattr(result.content[0], "text", ""))
    except (IndexError, ValueError):
        return False
    return bool(result.is_error and isinstance(answer, dict) and answer.get("httpCode") == 404)


@dataclass(frozen=True)
class Card:
    """예약한 영상의 노션 카드."""

    key: Key
    page_id: str
    post_id: str


class BookingCards:
    def write(
        self,
        card: Card,
        known: list[datetime],
        sync: Literal["PROCESSING", "SYNCED", "FAILED", "UNKNOWN"],
        due: datetime | None = None,
        *,
        same_video: Callable[[dict[str, Any]], None],
    ) -> datetime:
        """동기화 상태를 적고, due가 있으면 예약 시각도 함께 바꾼다. 쓰기 전의 시각을 돌려준다.

        same_video는 쓰기 직전에 읽은 카드가 승인한 영상과 판본 그대로인지 보고, 아니면 예외를 낸다.

        set_publish_info는 예약한 뒤의 시각 변경을 막는다. 여기서는 이 예약의 카드이고, 적힌 시각이
        known(승인했거나 팀장이 옮긴 시각)일 때만 쓴다. 다르면 사람이 고친 것이라 덮지 않는다.
        """
        query = notion._query("Publications", card.key)
        wanted: dict[str, str | datetime] = {"Sync Status": sync}
        properties: dict[str, str | int] = {"Sync Status": sync}
        if due:
            wanted["Scheduled At"] = due
            properties["date:Scheduled At:start"] = due.astimezone(UTC).isoformat()
            properties["date:Scheduled At:is_datetime"] = 1

        async def work(client: Client[Any]) -> datetime:
            row = await notion._find(client, query, card.key)
            if row is None:
                raise ManualRequiredError("노션에 이 예약의 카드가 없습니다.")
            notion._check_page(row, card.page_id)
            if (
                row.get("Publish Status") != "SCHEDULED"
                or row.get("Buffer Post ID") != card.post_id
                or any(notion._shown(row, name) for name in ("Instagram URL", "Published At"))
            ):
                raise ManualRequiredError("노션 카드의 상태가 이 예약과 다릅니다.")
            same_video(row)
            shown = [at for at in known if notion._holds(row, "Scheduled At", at)]
            if not shown:
                raise ManualRequiredError("노션 카드의 예약 시각을 누가 따로 고쳤습니다.")
            with suppress(ManualRequiredError):  # 응답을 못 받아도 다시 읽어 확인한다
                await call(
                    client,
                    "notion-update-page",
                    {
                        "page_id": row["url"],
                        "command": "update_properties",
                        "properties": properties,
                    },
                    unsure=True,
                    refusals=notion._REFUSALS,
                )
            await notion._read_back(client, "Publications", query, card.key, row["url"], wanted)
            return shown[0]

        return notion._run(work)


def start(
    run_id: str, action: Literal["CANCEL", "MOVE"], actor: str, publish_at: datetime | None = None
) -> int:
    """Buffer에 보내기 직전에 적는다."""
    with connect_db() as conn:
        row = conn.execute(
            "insert into booking_changes (run_id, action, actor, publish_at)"
            " values (%s, %s, %s, %s) returning change_id",
            (run_id, action, actor, publish_at),
        ).fetchone()
    assert row
    return int(row[0])


def done(change_id: int) -> None:
    """Buffer에서 결과를 확인한 뒤 적는다."""
    with connect_db() as conn:
        conn.execute(
            "update booking_changes set done_at = %s where change_id = %s",
            (datetime.now(UTC), change_id),
        )


def cancelling(run_id: str) -> int | None:
    """취소하려고 Buffer에 보낸 적이 있으면 그 기록. 없는 게시물을 취소로 볼 근거다."""
    with connect_db() as conn:
        row = conn.execute(
            "select change_id from booking_changes where run_id = %s and action = 'CANCEL'"
            " order by change_id desc limit 1",
            (run_id,),
        ).fetchone()
    return row[0] if row else None


def moves(run_id: str) -> list[datetime]:
    """Buffer에서 확인한 옮긴 시각들."""
    with connect_db() as conn:
        rows = conn.execute(
            "select publish_at from booking_changes where run_id = %s and action = 'MOVE'"
            " and done_at is not null",
            (run_id,),
        ).fetchall()
    return [row[0] for row in rows]

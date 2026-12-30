"""Buffer MCP 연결."""

import asyncio
import json
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastmcp import Client
from fastmcp.client.auth import BearerAuth

from adapters.mcp_call import call, is_id, log_refusal, read_approved, run
from adapters.mcp_log import carried, failed
from common.config import require
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.publisher import (
    SEND_MARGIN,
    BeforeCreate,
    Immediately,
    PostResult,
    ScheduleExpired,
)

# 계정 전체 권한의 키를 함께 보내므로 설정으로 바꿀 수 없게 고정한다
URL = "https://mcp.buffer.com/mcp"
# 만든 게시물이 목록에 늦게 보일 수 있어 몇 번 조회한다
FIND_TRIES, FIND_WAIT_SECONDS = 3, 2.0


def connect() -> Client[Any]:
    return Client(URL, auth=BearerAuth(require("BUFFER_API_KEY")))


class BufferPublisher:
    """ports.publisher.Publisher를 Buffer MCP로 채운다."""

    def schedule(
        self,
        video: Path,
        sha256: str,
        caption: str,
        channel_id: str,
        publish_at: datetime | Immediately,
        *,
        before_create: BeforeCreate | None = None,
    ) -> str:
        fixed = None
        if isinstance(publish_at, datetime):
            if publish_at.tzinfo is None:
                raise FatalError("게시 시각은 시간대가 있는 미래 시각이어야 합니다.")
            fixed = publish_at.astimezone(UTC).replace(microsecond=0)
            _require_future(fixed)
        content = read_approved(video, sha256)
        if not 0 < len(content) <= 100 * 1024 * 1024:
            raise FatalError("Buffer에는 100MB 이하 영상만 올릴 수 있습니다.")

        async def work(client: Client[Any]) -> str:
            if fixed and (existing := await _find_post(client, channel_id, caption, fixed)):
                # 영상까지 같은지는 Buffer에서 알 수 없어 이 예약을 그대로 쓰지 않는다
                raise ManualRequiredError(f"같은 문구와 시각의 게시물이 이미 있습니다: {existing}")
            organization_id = require("BUFFER_ORGANIZATION_ID")
            await _before_write(client, channel_id, organization_id)
            asset_id = await _upload(client, video.name, content, organization_id)
            await _before_write(client, channel_id, organization_id)
            create_started = False
            if isinstance(publish_at, Immediately):
                publish_at.record(asset_id)
            # 기록이 오래 걸리는 사이의 철회도 막도록 마지막 확인은 요청 바로 앞에 둔다
            if before_create is not None:
                before_create()
            when: dict[str, str] = {"mode": "shareNow"}
            if fixed:
                _require_future(fixed)
                when = {"mode": "customScheduled", "dueAt": _iso(fixed)}
            try:
                since = datetime.now(UTC)
                create_started = True
                post = await call(
                    client,
                    "create_post",
                    {
                        "channelId": channel_id,
                        "schedulingType": "automatic",
                        **when,
                        "text": caption,
                        "assets": [{"video": {"id": asset_id}}],
                        "metadata": {"instagram": {"type": "reel", "shouldShareToFeed": True}},
                    },
                    unsure=True,
                )
                if is_id(post.get("id")):
                    return str(post["id"])
            except ManualRequiredError:
                if not create_started:
                    raise
            # 다시 보내지 않고 조회만 한다. 그사이 다른 실행이 같은 예약을 만들었을 수 있어,
            # 이번에 올린 영상(자산 ID)이 붙은 게시물만 내 예약으로 본다
            found = None
            for attempt in range(FIND_TRIES):
                if attempt:
                    await asyncio.sleep(FIND_WAIT_SECONDS)
                try:
                    if fixed:
                        found = await _find_post(client, channel_id, caption, fixed, asset_id)
                    else:
                        found = await _find_asset(client, channel_id, asset_id, since)
                except ReelforgeError:
                    continue
                if found:
                    return found
            raise ManualRequiredError(
                f"예약됐는지 알 수 없습니다. Buffer에서 확인하세요. 영상 자산 ID: {asset_id}"
            )

        return run(connect, work)

    def find(self, asset_id: str, channel_id: str, since: datetime) -> str | None:
        return run(connect, lambda client: _find_asset(client, channel_id, asset_id, since))

    def result(self, post_id: str) -> PostResult:
        post = run(connect, lambda client: call(client, "get_post", {"postId": post_id}))
        if post.get("id") != post_id:
            raise ManualRequiredError("Buffer가 다른 게시물을 돌려줬습니다. 확인하세요.")
        url = post.get("externalLink")
        match post.get("status"):
            case "scheduled" | "sending":
                return PostResult("SCHEDULED", None, due_at=_moment(post.get("dueAt")))
            case "sent":
                return PostResult(
                    "PUBLISHED", url if isinstance(url, str) else None, _moment(post.get("sentAt"))
                )
            case "error":
                return PostResult("FAILED", None)
        # #33: 취소/삭제된 게시물의 status 매핑은 실제 Buffer 응답을 검증한 뒤 추가한다
        return PostResult("UNKNOWN", None)


def _require_future(due: datetime) -> None:
    # 요청이 늦게 닿아 결과를 모르게 되지 않게 여유를 남긴다
    if due <= datetime.now(UTC) + SEND_MARGIN:
        raise ScheduleExpired(
            "영상 전송과 확인 중 게시 시각이 지났습니다. 새 시각으로 다시 승인해 주세요."
        )


def _moment(value: object) -> datetime | None:
    # 시각을 못 읽어도 게시된 것은 맞으므로 실패로 만들지 않는다
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else None
        return moment.astimezone(UTC) if moment and moment.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _find_post(
    client: Client[Any],
    channel_id: str,
    caption: str,
    due: datetime,
    asset_id: str | None = None,
) -> str | None:
    minute = timedelta(minutes=1)

    def same(post: dict[str, Any]) -> bool:
        return (
            post["text"].strip() == caption.strip()
            and datetime.fromisoformat(post["dueAt"]).replace(microsecond=0) == due
            and (asset_id is None or asset_id in [asset["id"] for asset in post["assets"]])
        )

    window = {"dueAt": {"start": _iso(due - minute), "end": _iso(due + minute)}}
    return await _only_post(client, channel_id, window, same)


async def _find_asset(
    client: Client[Any], channel_id: str, asset_id: str, since: datetime
) -> str | None:
    """바로 게시는 예약 시각이 없어 만든 시각과 영상 자산 ID로 찾는다."""
    # 우리 서버와 Buffer의 시계 차이를 감안한다
    at = since.astimezone(UTC)
    window = {"start": _iso(at - timedelta(minutes=5)), "end": _iso(at + timedelta(hours=1))}
    return await _only_post(
        client,
        channel_id,
        {"createdAt": window},
        lambda post: asset_id in [asset["id"] for asset in post["assets"]],
    )


async def _only_post(
    client: Client[Any],
    channel_id: str,
    window: dict[str, Any],
    match: Callable[[dict[str, Any]], bool],
) -> str | None:
    data = await call(
        client,
        "list_posts",
        {
            "organizationId": require("BUFFER_ORGANIZATION_ID"),
            "channelIds": [channel_id],
            **window,
            "first": 100,
        },
    )
    try:
        posts = [edge["node"] for edge in data["edges"]]
        complete = data["pageInfo"]["hasNextPage"] is False
        found = [post.get("id") for post in posts if match(post)]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise FatalError("Buffer 게시물 목록 형식이 예상과 다릅니다.") from None
    if not complete or len(found) > 1:
        raise ManualRequiredError("Buffer에 같은 예약이 하나뿐인지 확인할 수 없습니다.")
    if not found:
        return None
    if not is_id(found[0]):
        raise ManualRequiredError("Buffer에 같은 예약이 있지만 게시물 ID를 알 수 없습니다.")
    return str(found[0])


async def _upload(client: Client[Any], name: str, content: bytes, organization_id: str) -> str:
    """영상을 올리고 자산 ID를 돌려준다. 아직 게시물이 없어 실패하면 다시 해도 된다."""
    asset = await call(
        client,
        "upload_asset",
        {
            "organizationId": organization_id,
            "file": {"name": name, "size": len(content)},
        },
    )
    try:
        asset_id, url = asset["id"], str(asset["upload"]["url"])
        address = urlsplit(url)
    except (KeyError, TypeError, ValueError):
        raise FatalError("Buffer 업로드 응답 형식이 예상과 다릅니다.") from None
    if not is_id(asset_id):
        raise FatalError("Buffer 업로드 응답에 쓸 수 있는 영상 자산 ID가 없습니다.")
    if address.scheme != "https" or address.hostname != "uploads.buffer.com":
        raise FatalError("Buffer가 아닌 주소로는 영상을 올리지 않습니다.")
    try:
        async with httpx.AsyncClient(timeout=300) as http:
            response = await http.put(url, content=content)
            status = response.json().get("status") if response.is_success else None
    except (httpx.HTTPError, AttributeError, ValueError) as error:
        # 업로드 주소가 곧 권한이라 원래 문구를 남기지 않는다
        raise RetryableError(f"Buffer 영상 업로드 실패: {type(error).__name__}") from None
    if 400 <= response.status_code < 500 and response.status_code != 429:
        raise FatalError(f"Buffer가 영상을 거절했습니다: HTTP {response.status_code}")
    if status != "ready":
        # shortcut: 처리를 기다리지 않는다. 처리 중 응답이 자주 오면 list_assets로 기다린다
        raise RetryableError("Buffer가 영상을 아직 쓸 수 없습니다.")
    return str(asset_id)


async def _read(client: Client[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    started = time.monotonic()
    result = await client.call_tool(tool, arguments, raise_on_error=False)
    if result.is_error:
        refused = FatalError(
            f"Buffer가 {tool} 요청을 거절했습니다. .env의 BUFFER_ 값을 확인하세요."
        )
        log_refusal(tool, refused, started, result)
        raise refused
    # 첫 칸이 결과이고, 둘째 칸은 남은 호출 한도다
    content: Any = result.content[0] if result.content else None
    try:
        data = json.loads(content.text)
    except (AttributeError, ValueError):
        data = None
    if not isinstance(data, dict):
        unread = FatalError(f"Buffer {tool} 응답 형식이 예상과 달라 확인할 수 없습니다.")
        failed(tool, unread, started, error="UnreadableAnswer", unconfirmed=True)
        raise unread
    return data


def publishing_channel() -> str:
    """동기 그래프에서 호출한다. 호출 스레드에 이벤트 루프가 있어도 조회할 수 있다."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(carried(asyncio.run), checked_channel_id()).result()


async def check() -> str:
    await checked_channel_id()
    return "business"


async def checked_channel_id() -> str:
    """채널이 자동 게시할 수 있는 Instagram인지, 게시물을 조회할 수 있는지 본다. 읽기만 한다."""
    channel_id = require("BUFFER_CHANNEL_ID")
    if not channel_id or any(c.isspace() for c in channel_id):
        raise FatalError("BUFFER_CHANNEL_ID를 확인하세요.")
    organization_id = require("BUFFER_ORGANIZATION_ID")
    client = connect()
    started = time.monotonic()
    tool = ""  # 연결하는 중
    try:
        async with asyncio.timeout(30), client:
            tool = "get_channel"
            channel = await _read(client, tool, {"channelId": channel_id})
            tool = "list_posts"
            posts = await _read(
                client,
                tool,
                {"organizationId": organization_id, "channelIds": [channel_id], "first": 1},
            )
    except ReelforgeError as error:
        if not tool:  # 도구를 부른 뒤의 실패는 _read가 남겼다
            name = type(error).__name__
            failed("connect", error, started, service="buffer", error=name)
        raise
    except Exception as error:
        # 원래 문구에 키가 섞일 수 있어 종류만 남긴다
        lost = RetryableError(f"Buffer MCP 호출 실패: {type(error).__name__}")
        name = type(error).__name__
        failed(tool or "connect", lost, started, service="buffer", error=name)
        raise lost from None
    # 게시물이 없으면 빈 목록이 온다. 목록 자체가 없으면 조회한 것으로 보지 않는다
    if not isinstance(posts.get("edges"), list):
        raise FatalError("Buffer list_posts 응답에 게시물 목록이 없어 확인할 수 없습니다.")
    _verify_channel(channel, channel_id, organization_id)
    return channel_id


def _verify_channel(channel: dict[str, Any], channel_id: str, organization_id: str) -> None:
    if channel.get("id") != channel_id or channel.get("organizationId") != organization_id:
        raise FatalError(
            "BUFFER_CHANNEL_ID와 조직을 확인할 수 없습니다. 대상을 바꾸면 다시 승인하세요."
        )
    # 값이 없거나 모르는 값이면 게시할 수 있다고 보지 않는다
    if channel.get("service") != "instagram":
        raise FatalError("BUFFER_CHANNEL_ID가 Instagram 채널이 아닙니다.")
    if channel.get("isDisconnected") is not False or channel.get("isLocked") is not False:
        raise FatalError("Instagram 연결이 정상인지 확인되지 않습니다. Buffer에서 다시 연결하세요.")
    if channel.get("type") != "business":
        raise FatalError("비즈니스 계정으로 확인되지 않아 자동 게시할 수 없습니다.")


async def _before_write(client: Client[Any], approved: str, organization_id: str) -> None:
    channel = await call(client, "get_channel", {"channelId": approved})
    if (
        require("BUFFER_CHANNEL_ID") != approved
        or require("BUFFER_ORGANIZATION_ID") != organization_id
    ):
        raise FatalError("게시 대상이 달라졌습니다. 다시 승인하세요.")
    _verify_channel(channel, approved, organization_id)


def main() -> None:
    try:
        print(f"Buffer 연결 확인: Instagram {asyncio.run(check())} 채널, 게시물 조회 가능")
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()

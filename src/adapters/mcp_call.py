"""외부 MCP 도구를 부르고, 실패를 다시 해도 되는지에 따라 공통 예외로 바꾼다."""

import asyncio
import hashlib
import json
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractAsyncContextManager, suppress
from pathlib import Path
from typing import Any

from fastmcp import Client

from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError

from .mcp_log import carried, failed

_TRY_LATER = re.compile(r"\b(429|50[0234])\b|rate.?limit|unavailable|timed? ?out", re.IGNORECASE)


# 연결 실패를 남길 MCP 연결. run은 일반 API 연결에도 쓰여서 여기 없는 것은 남기지 않는다
_SERVICES = {
    ("adapters.buffer", "connect"): "buffer",
    ("adapters.drive", "connect"): "drive",
    ("adapters.notion", "connect"): "notion",
}


class UnreadableAnswerError(FatalError):
    """도구가 오류 없이 끝났는데 응답을 읽을 수 없다. 거절과 달리 이미 처리됐을 수 있다."""


def run[C, T](
    connect: Callable[[], AbstractAsyncContextManager[C]], work: Callable[[C], Awaitable[T]]
) -> T:
    """연결 한 번으로 work를 실행한다. 비동기 코드 안에서도 부를 수 있다."""
    service = _SERVICES.get(
        (getattr(connect, "__module__", ""), getattr(connect, "__qualname__", ""))
    )

    def report(tool: str, failure: ReelforgeError, started: float, error: Exception) -> None:
        if service:
            failed(tool, failure, started, service=service, error=type(error).__name__)

    async def session() -> T:
        done: list[T] = []
        failure: ReelforgeError | None = None
        started = time.monotonic()
        try:
            async with asyncio.timeout(30) as limit, connect() as client:
                limit.reschedule(None)  # 연결까지만 센다. 도구마다 제한 시간이 따로 있다
                try:
                    done.append(await work(client))
                except ReelforgeError as error:
                    failure = error
                except Exception as error:
                    # 요청을 보낸 뒤일 수 있어 다시 해도 된다고 하지 않는다
                    failure = ManualRequiredError(f"예상하지 못한 오류: {type(error).__name__}")
                    report("", failure, started, error)  # 어느 도구였는지는 모른다
        except ReelforgeError as error:
            if not done and failure is None:
                report("connect", error, started, error)
            raise
        except Exception as error:
            # 일을 마치고 연결을 닫다가 난 오류는 결과를 바꾸지 않는다
            if not done and failure is None:
                refused = RetryableError(f"연결 실패: {type(error).__name__}")
                report("connect", refused, started, error)
                raise refused from None
        if failure is not None:
            raise failure from None
        return done[0]

    # asyncio.run은 비동기 코드 안에서 못 불러서 다른 스레드에서 돌린다
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(carried(asyncio.run), session()).result()


async def call(
    client: Client[Any],
    tool: str,
    arguments: dict[str, Any],
    *,
    unsure: bool = False,
    timeout: float = 60,
    refusals: Mapping[str, type[ReelforgeError]] | None = None,
) -> dict[str, Any]:
    """도구를 한 번 부른다. unsure면 두 번 하면 안 되는 일이라 모든 실패를 사람에게 넘긴다.

    refusals는 처리하지 않고 거절했다는 뜻이 분명한 오류 코드다. unsure여도 그 예외를 내고,
    다시 해도 되는 오류면 기다리라고 한 시간도 넘긴다.
    서버가 준 문구에는 키나 본문이 섞일 수 있어 예외에 넣지 않는다.
    """
    started = time.monotonic()
    try:
        async with asyncio.timeout(timeout):
            result = await client.call_tool(tool, arguments, raise_on_error=False)
    except (Exception, asyncio.CancelledError) as error:
        kind = ManualRequiredError if unsure else RetryableError
        lost = kind(f"{tool} 응답을 받지 못했습니다: {type(error).__name__}")
        failed(tool, lost, started, error=type(error).__name__)
        raise lost from None
    text = getattr(result.content[0], "text", "") if result.content else ""
    if result.is_error:
        body = _error(result.structured_content, text)
        code = body.get("code", "")

        def report(failure: ReelforgeError) -> ReelforgeError:
            log_refusal(tool, failure, started, result)
            return failure

        if refused := (refusals or {}).get(code):
            failure = refused(f"{tool} 요청이 거절됐습니다: {code}")
            if isinstance(failure, RetryableError):
                failure.retry_after = _wait(body.get("retry_after_seconds"))
            raise report(failure)
        if unsure:
            raise report(ManualRequiredError(f"{tool} 요청이 실패했습니다. 처리됐는지 확인하세요."))
        answer = RetryableError if _TRY_LATER.search(text) else FatalError
        raise report(answer(f"{tool} 요청이 거절됐습니다."))
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        unread = (ManualRequiredError if unsure else UnreadableAnswerError)(
            f"{tool} 응답 형식이 예상과 다릅니다."
        )
        # 오류 없이 끝났으므로 처리됐을 수 있다
        failed(tool, unread, started, error="UnreadableAnswer", unconfirmed=True)
        raise unread
    return data


def _error(structured: object, text: str) -> dict[str, Any]:
    """오류 응답에서 요청 전체의 결과를 말하는 맨 바깥 code가 든 부분. 없으면 빈 값이다.

    Notion MCP는 이 부분을 error로 한 번 감싼다. 그 밖의 안쪽 값이나 문구에 든 코드는 뺀다.
    https://developers.notion.com/guides/mcp/rate-limits
    """
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    for body in (structured, parsed):
        if isinstance(body, dict) and "code" not in body:
            body = body.get("error")
        if isinstance(body, dict) and isinstance(body.get("code"), str):
            return body
    return {}


def log_refusal(tool: str, failure: ReelforgeError, started: float, result: Any) -> None:
    """서버가 거절한 응답에서 안전한 코드와 HTTP 상태만 골라 남긴다."""
    # 응답을 읽다가 난 오류가 부른 쪽의 원래 오류를 바꾸면 안 된다
    with suppress(Exception):
        text = getattr(result.content[0], "text", "") if result.content else ""
        body = _error(result.structured_content, text)
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        # Buffer는 code 없이 httpCode만 주기도 한다
        sources = ((body, "status"), (parsed, "httpCode"), (parsed, "status"))
        status = next((s[k] for s, k in sources if isinstance(s, dict) and k in s), None)
        failed(tool, failure, started, error="ToolError", code=body.get("code"), status=status)


def _wait(seconds: object) -> int:
    """기다리라고 한 시간(초). 읽을 수 없으면 알려 주지 않은 것과 같은 0이다."""
    if isinstance(seconds, bool) or not isinstance(seconds, int | float):
        return 0
    return math.ceil(seconds) if 0 < seconds < math.inf else 0


def is_id(value: object) -> bool:
    """외부 서비스가 준 ID로 쓸 수 있는지 본다. null을 str()로 바꾸면 'None'이 ID가 된다."""
    return isinstance(value, str) and bool(value.strip())


def read_approved(video: Path, sha256: str) -> bytes:
    """승인된 영상인지 해시로 확인하고 읽는다."""
    try:
        content = video.read_bytes()
    except OSError as error:
        raise FatalError(f"영상 파일을 읽지 못했습니다: {type(error).__name__}") from None
    if hashlib.sha256(content).hexdigest() != sha256:
        raise FatalError("영상 내용이 승인할 때와 다릅니다. 다시 승인받으세요.")
    return content

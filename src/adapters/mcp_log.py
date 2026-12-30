"""MCP 호출 실패를 정해 둔 값만 골라 남긴다. 항목과 읽는 법은 docs/mcp-diagnostics.md에 있다.

오류 문구, 인자, 응답, URL은 받지도 않는다. 밖에서 온 도구 이름과 코드는 목록에 있을 때만 적는다.
"""

import json
import logging
import re
import time
from collections.abc import Callable
from contextlib import suppress
from threading import Thread

from common.exceptions import ManualRequiredError, ReelforgeError, RetryableError
from common.run_context import current_run_id, for_run

_log = logging.getLogger(__name__)

_TOOLS = {
    "notion-fetch": "notion",
    "notion-query-data-sources": "notion",
    "notion-create-pages": "notion",
    "notion-update-page": "notion",
    "search_files": "drive",
    "download_file_content": "drive",
    "get_channel": "buffer",
    "list_posts": "buffer",
    "get_post": "buffer",
    "create_post": "buffer",
    "edit_post": "buffer",
    "delete_post": "buffer",
    "upload_asset": "buffer",
    "send_slack_message": "slack",
}
_CODES = frozenset(
    {
        "validation_error",
        "unauthorized",
        "restricted_resource",
        "object_not_found",
        "conflict_error",
        "rate_limited",
        "usage_limit_reached",
        "internal_server_error",
        "service_unavailable",
        "unavailable",
        "unknown_error",
    }
)


def carried[**P, T](work: Callable[P, T]) -> Callable[P, T]:
    """새 스레드는 실행 ID를 물려받지 않아 넘겨준다. 다른 문맥 값은 옮기지 않는다."""
    run_id = current_run_id()

    def inside(*args: P.args, **kwargs: P.kwargs) -> T:
        with for_run(run_id):
            return work(*args, **kwargs)

    return inside


def failed(
    tool: str,
    failure: ReelforgeError,
    started: float,
    *,
    error: str,
    service: str | None = None,
    code: object = None,
    status: object = None,
    unconfirmed: bool = False,
) -> None:
    """실패 한 건을 남긴다. started는 time.monotonic() 값이다.

    도구를 부르기 전이면 tool은 "connect"이고, 도구 이름으로 알 수 없는 service를 준다.
    기록하지 못해도 예외를 내지 않아, 부른 쪽의 원래 오류와 재시도 판단이 그대로 간다.
    """
    with suppress(Exception):
        run_id = current_run_id()
        if unconfirmed or isinstance(failure, ManualRequiredError):
            outcome = "unconfirmed"
        else:
            outcome = "temporary" if isinstance(failure, RetryableError) else "permanent"
        fields = {
            "service": service or _TOOLS.get(tool, "unknown"),
            "tool": tool if tool in _TOOLS or tool == "connect" else "unknown",
            "outcome": outcome,
            "error": error,
            "code": None if code is None else code if code in _CODES else "other",
            "status": status if type(status) is int and 400 <= status <= 599 else None,
            "run_id": run_id if run_id and re.fullmatch(r"[a-z0-9_-]{1,128}", run_id) else None,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "retryable": outcome == "temporary",
        }
        # 처리기가 고장 나면 logging이 처리 중인 예외까지 stderr에 쓴다. 새 스레드에는 그게 없다
        writer = Thread(target=_write, args=(json.dumps(fields),))
        writer.start()
        writer.join()


def _write(line: str) -> None:
    with suppress(Exception):
        _log.warning("MCP 호출 실패 %s", line)

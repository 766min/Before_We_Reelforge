"""MCP 호출 실패를 정해 둔 값만 골라 남긴다. 항목과 읽는 법은 docs/mcp-diagnostics.md에 있다.

오류 문구, 인자, 응답, URL은 받지도 않는다. 밖에서 온 도구 이름과 코드는 목록에 있을 때만 적는다.
"""

import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from common.exceptions import ManualRequiredError, ReelforgeError, RetryableError

_log = logging.getLogger(__name__)
_run_id: ContextVar[str | None] = ContextVar("run_id", default=None)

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


@contextmanager
def for_run(run_id: str) -> Iterator[None]:
    """이 안에서 난 실패에 실행 ID를 붙인다."""
    before = _run_id.set(run_id)
    try:
        yield
    finally:
        _run_id.reset(before)


def carried[**P, T](work: Callable[P, T]) -> Callable[P, T]:
    """새 스레드는 실행 ID를 물려받지 않아 넘겨준다. 다른 문맥 값은 옮기지 않는다."""
    run_id = _run_id.get()

    def inside(*args: P.args, **kwargs: P.kwargs) -> T:
        _run_id.set(run_id)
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
    """
    run_id = _run_id.get()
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
    _log.warning("MCP 호출 실패 %s", json.dumps(fields))

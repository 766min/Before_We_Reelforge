"""지금 처리하는 실행 ID. 실패 기록에 붙인다."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_run_id: ContextVar[str | None] = ContextVar("run_id", default=None)


def current_run_id() -> str | None:
    return _run_id.get()


@contextmanager
def for_run(run_id: str | None) -> Iterator[None]:
    """이 안에서 난 실패에 실행 ID를 붙인다."""
    before = _run_id.set(run_id)
    try:
        yield
    finally:
        _run_id.reset(before)

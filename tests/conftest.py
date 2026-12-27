"""모든 테스트에 적용하는 설정."""

from collections.abc import Iterator

import pytest

from adapters.db import connect


@pytest.fixture(autouse=True)
def _no_real_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    """.env에서 기록을 켰어도 테스트의 AI 호출 기록이 실제 서버로 가지 않게 한다."""
    monkeypatch.delenv("LANGFUSE_TRACING_ENABLED", raising=False)


@pytest.fixture
def made_runs() -> Iterator[list[str]]:
    """시험이 만든 실행 ID를 넣으면, 그 실행을 가리키는 기록을 지운 뒤에 실행 기록도 지운다."""
    run_ids: list[str] = []
    yield run_ids
    with connect() as conn:
        for table in ("execution_events", "workflow_runs"):
            conn.execute(f"delete from {table} where run_id = any(%s)", (run_ids,))

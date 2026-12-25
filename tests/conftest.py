"""모든 테스트에 적용하는 설정."""

import pytest


@pytest.fixture(autouse=True)
def _no_real_tracing(monkeypatch: pytest.MonkeyPatch) -> None:
    """.env에서 기록을 켰어도 테스트의 AI 호출 기록이 실제 서버로 가지 않게 한다."""
    monkeypatch.delenv("LANGFUSE_TRACING_ENABLED", raising=False)

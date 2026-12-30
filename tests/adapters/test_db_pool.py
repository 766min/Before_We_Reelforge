"""일반 연결의 재사용과 설정 경계를 실제 PostgreSQL에서 확인한다."""

import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from psycopg.conninfo import make_conninfo

from adapters.db import close_pool, connect
from common.exceptions import RetryableError

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="시험용 DB 필요")


def _pid() -> int:
    with connect() as conn:
        return conn.info.backend_pid


def test_limit_and_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_POOL_SIZE", "1")
    monkeypatch.setenv("DB_CONNECT_TIMEOUT", "1")
    with ThreadPoolExecutor(max_workers=1) as worker, connect() as first:
        with pytest.raises(RetryableError, match="기다리는"):
            worker.submit(_pid).result(timeout=5)
    assert _pid() == first.info.backend_pid
    close_pool()
    assert first.closed


def test_change_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    with connect() as first:
        url = make_conninfo(os.environ["DATABASE_URL"], application_name="bef113")
        monkeypatch.setenv("DATABASE_URL", url)
        with connect() as second:
            assert second.info.backend_pid != first.info.backend_pid
            assert second.info.parameter_status("application_name") == "bef113"
    assert first.closed
    assert _pid() == second.info.backend_pid


def test_disconnected_idle_session_is_replaced() -> None:
    with connect() as first:
        with connect() as other:
            pid = other.info.backend_pid
        first.execute("select pg_terminate_backend(%s, 5000)", (pid,))
        assert _pid() != pid

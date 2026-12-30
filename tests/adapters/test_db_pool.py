"""일반 연결의 재사용과 설정 경계를 실제 PostgreSQL에서 확인한다."""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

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


def test_reuse_resets_session_state() -> None:
    with connect() as first:
        original = first.info.parameter_status("application_name")
        first.execute("set application_name = 'bef113_temporary'")
        first.execute("create temporary table bef113_temp (n int)")
        assert first.info.parameter_status("application_name") == "bef113_temporary"
    with connect() as reused:
        assert reused.info.backend_pid == first.info.backend_pid
        assert reused.info.parameter_status("application_name") == original
        assert reused.execute("select to_regclass('pg_temp.bef113_temp')").fetchone() == (None,)


def test_default_limit_with_nested_work(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DB_POOL_SIZE", raising=False)
    monkeypatch.setenv("DB_CONNECT_TIMEOUT", "1")
    ready = Barrier(5, timeout=15)
    release = Event()

    def nested() -> set[int]:
        with connect() as outer, connect() as inner:
            ready.wait()
            assert release.wait(10)
            return {outer.info.backend_pid, inner.info.backend_pid}

    with ThreadPoolExecutor(max_workers=8) as workers:
        holding = [workers.submit(nested) for _ in range(4)]
        try:
            ready.wait()
            waiting = [workers.submit(_pid) for _ in range(4)]
            for request in waiting:
                with pytest.raises(RetryableError, match="기다리는"):
                    request.result(timeout=5)
        finally:
            release.set()
        sessions: set[int] = set().union(*(task.result(timeout=5) for task in holding))
        assert len(sessions) == 8
        recovered = [workers.submit(_pid) for _ in range(4)]
        assert all(task.result(timeout=5) in sessions for task in recovered)

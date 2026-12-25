"""앱 설정을 DB에 저장한다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from time import monotonic, sleep

import pytest

from adapters import settings
from adapters.db import connect
from common.exceptions import RetryableError

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
NO_GUARD = ("bef37_none", "x", "x")
SLOT = "2026-12-26T00:00:00+09:00"


@pytest.fixture
def prefix() -> Iterator[str]:
    settings.setup()
    name = "bef37_" + os.urandom(4).hex()
    yield name
    with connect() as conn:
        conn.execute("delete from app_settings where key like %s", (name + "%",))


def _while_locked(
    hold: str, params: tuple[str, ...], *work: Callable[[], bool]
) -> list[Future[bool]]:
    """hold를 저장하기 전에 work가 모두 DB 잠금을 기다리게 한 뒤 저장한다."""
    with ThreadPoolExecutor(len(work)) as pool:
        with connect() as conn:
            conn.execute(hold, params or None)
            futures = [pool.submit(job) for job in work]
            waiting = 0
            limit = monotonic() + 10
            while waiting < len(work) and monotonic() < limit:
                sleep(0.02)
                with connect() as other:
                    row = other.execute(
                        "select count(*) from pg_locks where not granted"
                        " and relation = 'app_settings'::regclass"
                    ).fetchone()
                waiting = row[0] if row else 0
        assert waiting == len(work)
    return futures


def test_saves_and_advances() -> None:
    settings.setup()
    settings.setup()  # 다시 배포해도 된다
    key = "bef37_" + os.urandom(4).hex()
    try:
        assert settings.read(key) is None
        settings.write(key, "0 0 * * *", "admin-1")
        settings.write(key, "0 6 * * *", "admin-2")
        assert settings.read(key) == "0 6 * * *"
        with connect() as conn:
            query = "select updated_by, updated_at is not null from app_settings where key = %s"
            assert conn.execute(query, (key,)).fetchall() == [("admin-2", True)]
        slots = ["2026-12-26T00:00:00+09:00", "2026-12-25T00:00:00+09:00"]
        settings.write(key, slots[1], "test")
        # 같은 시각과 지나간 시각은 다시 맡을 수 없다
        assert [
            settings.advance(key, slot, "test", given=NO_GUARD) for slot in (*slots, slots[0])
        ] == [
            True,
            False,
            False,
        ]
    finally:
        with connect() as conn:
            conn.execute("delete from app_settings where key = %s", (key,))


def test_first_advance_wins() -> None:
    settings.setup()
    key = "bef37_" + os.urandom(4).hex()
    try:
        assert [settings.advance(key, "a", "test", given=NO_GUARD) for _ in range(2)] == [
            True,
            False,
        ]
    finally:
        with connect() as conn:
            conn.execute("delete from app_settings where key = %s", (key,))


@pytest.mark.parametrize("before", [None, "2026-12-25T00:00:00+09:00"])
def test_only_one_concurrent_process_wins(prefix: str, before: str | None) -> None:
    if before:
        settings.write(prefix, before, "test")

    def claim() -> bool:
        return settings.advance(prefix, SLOT, "test", given=NO_GUARD)

    futures = _while_locked("lock table app_settings in share row exclusive mode", (), claim, claim)
    assert sorted(future.result() for future in futures) == [False, True]


@pytest.mark.parametrize("saved", [None, "0 0 * * *"])
def test_change_saved_first_stops_the_old_time(prefix: str, saved: str | None) -> None:
    cron = prefix + "_cron"
    if saved:
        settings.write(cron, saved, "test")

    def claim(expected: str) -> bool:
        return settings.advance(prefix, SLOT, "test", given=(cron, expected, "0 0 * * *"))

    (old,) = _while_locked(
        "insert into app_settings (key, value, updated_by) values (%s, '0 6 * * *', 'admin')"
        " on conflict (key) do update set value = excluded.value",
        (cron,),
        lambda: claim("0 0 * * *"),
    )
    assert old.result() is False
    assert settings.read(prefix) is None
    assert claim("0 6 * * *") is True


def test_default_is_used_only_without_a_saved_value(prefix: str) -> None:
    cron = prefix + "_cron"
    assert settings.advance(prefix, "a", "test", given=(cron, "x", "x")) is True
    settings.write(cron, "y", "test")
    assert settings.advance(prefix, "b", "test", given=(cron, "x", "x")) is False


def test_long_lock_is_given_up_and_can_be_retried(
    prefix: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "LOCK_TIMEOUT", "set local lock_timeout = '100ms'")
    cron = prefix + "_cron"

    def change() -> None:
        settings.write(cron, "0 6 * * *", "admin")

    def claim() -> bool:
        return settings.advance(prefix, SLOT, "test", given=NO_GUARD)

    with ThreadPoolExecutor(2) as pool, connect() as conn:
        conn.execute("lock table app_settings in share row exclusive mode")
        # 제한이 빠져도 테스트가 멈추지 않고 실패하게 한다
        errors = [pool.submit(job).exception(timeout=5) for job in (change, claim)]
    assert [type(error) for error in errors] == [RetryableError, RetryableError]
    assert "LockNotAvailable" in str(errors[0])
    assert settings.read(cron) is None
    assert settings.read(prefix) is None
    change()
    assert settings.read(cron) == "0 6 * * *"
    assert claim() is True

"""앱 설정을 DB에 저장한다. 시험용 DB는 CI에만 있다."""

import os

import pytest

from adapters import settings
from adapters.db import connect

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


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
        assert [settings.advance(key, slot, "test") for slot in (*slots, slots[0])] == [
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
        assert [settings.advance(key, "a", "test") for _ in range(2)] == [True, False]
    finally:
        with connect() as conn:
            conn.execute("delete from app_settings where key = %s", (key,))

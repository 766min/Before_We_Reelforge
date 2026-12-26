"""TIL 채택 결정을 DB에 쌓는다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import monotonic, sleep
from typing import Any

import psycopg
import pytest

from adapters import adoptions, migrate
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from reelforge.contracts.adoption import TilAdoption

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
SOURCES = tuple({"upload_id": f"upload-{n}", "file_number": n, "sha256": "b" * 64} for n in (1, 2))
SYSTEM: dict[str, Any] = {
    "run_id": "run-1",
    "document_id": "TIL-DOC-001",
    "version": 1,
    "sha256": "a" * 64,
    "evaluation_id": "ev-1",
    "sources": SOURCES,
    "actor": "SYSTEM",
    "comparison_id": "cmp-1",
    "rule_version": "v1",
    "comparison_passed": True,
    "decision": "APPROVED",
    "decided_at": "2026-12-26T09:00:00.123456+09:00",
}
APPROVE = SYSTEM | {
    "actor": "ADMIN",
    "comparison_passed": None,
    "decided_by": "admin-1",
    "decided_at": "2026-12-26T01:00:00Z",
}
REJECT = APPROVE | {
    "decision": "REJECTED",
    "reason": "조건이 빠졌습니다",
    "decided_at": "2026-12-26T02:00:00Z",
}


class Til:
    """시험마다 다른 문서 하나. 기록 ID도 다른 시험과 겹치지 않는다."""

    def __init__(self) -> None:
        self.name = os.urandom(4).hex().upper()

    def record(self, base: dict[str, Any], id_: str, **changes: Any) -> TilAdoption:
        own = {"document_id": f"TIL-{self.name}-001", "adoption_id": f"{self.name}-{id_}"}
        return TilAdoption.model_validate(base | own | changes)

    def ids(self) -> list[str]:
        with connect() as conn:
            found = adoptions.history(conn, self.record(SYSTEM, "any"))
        return [record.adoption_id.removeprefix(f"{self.name}-") for record in found]

    def latest(self) -> str | None:
        with connect() as conn:
            found = adoptions.latest(conn, self.record(SYSTEM, "any"))
        return found.adoption_id.removeprefix(f"{self.name}-") if found else None


@pytest.fixture
def til() -> Iterator[Til]:
    migrate.run()
    til = Til()
    yield til
    with connect() as conn:
        conn.execute("delete from til_adoptions where adoption_id like %s", (f"{til.name}-%",))


def save(record: TilAdoption) -> TilAdoption:
    with connect() as conn:
        return adoptions.save(conn, record)


@needs_db
@pytest.mark.parametrize("base", [SYSTEM, APPROVE, REJECT])
def test_decision_is_read_back(til: Til, base: dict[str, Any]) -> None:
    record = til.record(base, "one")
    save(record)
    with connect() as conn:
        (found,) = adoptions.history(conn, record)
    utc = {SYSTEM["decided_at"]: "2026-12-26T00:00:00.123456+00:00"}
    expected = utc.get(record.decided_at, record.decided_at.replace("Z", "+00:00"))
    assert found == record.model_copy(update={"decided_at": expected})


@needs_db
def test_system_retry_keeps_the_first_record(til: Til) -> None:
    save(til.record(SYSTEM, "first"))
    retry = til.record(
        SYSTEM, "retry", decided_at="2026-12-26T05:00:00Z", sources=tuple(reversed(SOURCES))
    )
    assert save(retry).adoption_id == f"{til.name}-first"
    assert til.ids() == ["first"]


@needs_db
def test_new_evaluation_is_adopted_separately(til: Til) -> None:
    save(til.record(SYSTEM, "first"))
    save(til.record(SYSTEM, "second", evaluation_id="ev-2", decided_at="2026-12-26T05:00:00Z"))
    assert til.ids() == ["first", "second"]


@needs_db
def test_admin_retry_is_one_record_and_new_requests_are_kept(til: Til) -> None:
    for _ in range(2):
        save(til.record(REJECT, "reject"))
        save(til.record(REJECT, "reject", decided_at="2026-12-26T11:00:00+09:00"))
    save(til.record(APPROVE, "again", decided_at="2026-12-26T03:00:00Z"))
    save(til.record(REJECT, "reject-again", decided_at="2026-12-26T04:00:00Z"))
    assert til.ids() == ["reject", "again", "reject-again"]


@needs_db
@pytest.mark.parametrize(
    ("base", "id_", "changes"),
    [
        (SYSTEM, id_, change)
        for id_ in ("one", "other")
        for change in (
            {"sha256": "c" * 64},
            {"sources": SOURCES[:1]},
            {"comparison_id": "cmp-2"},
            {"rule_version": "v2"},
        )
    ]
    + [(SYSTEM, "one", {"evaluation_id": "ev-2"}), (SYSTEM, "one", {"version": 2})]
    + [
        (REJECT, "one", change)
        for change in (
            {"reason": "다른 이유"},
            {"decided_by": "admin-2"},
            {"decided_at": "2026-12-26T02:00:01Z"},
            {"decision": "APPROVED", "reason": None},
        )
    ],
)
def test_same_key_with_other_content_changes_nothing(
    til: Til, base: dict[str, Any], id_: str, changes: dict[str, Any]
) -> None:
    first = til.record(base, "one")
    save(first)
    with connect() as conn:
        before = adoptions.history(conn, first)
    with pytest.raises(FatalError, match="다른 내용"):
        save(til.record(base, id_, **changes))
    with connect() as conn:
        assert adoptions.history(conn, first) == before
        assert adoptions.history(conn, first.model_copy(update={"version": 2})) == []


@needs_db
def test_old_system_retry_does_not_hide_a_later_rejection(til: Til) -> None:
    system = til.record(SYSTEM, "system")
    assert save(system).decision == "APPROVED"
    save(til.record(REJECT, "reject"))
    assert save(system).decision == "REJECTED"
    assert til.ids() == ["system", "reject"]
    assert til.latest() == "reject"


@needs_db
def test_late_admin_approval_does_not_hide_a_later_rejection(til: Til) -> None:
    save(til.record(REJECT, "reject"))
    assert save(til.record(APPROVE, "late")).decision == "REJECTED"
    assert til.ids() == ["late", "reject"]


@needs_db
def test_returned_approval_can_belong_to_another_run_and_evaluation(til: Til) -> None:
    system = til.record(SYSTEM, "system")
    save(system)
    save(til.record(APPROVE, "other", run_id="run-2", evaluation_id="ev-2"))
    found = save(system)
    assert (found.decision, found.run_id, found.evaluation_id) == ("APPROVED", "run-2", "ev-2")


@needs_db
@pytest.mark.parametrize("approved_after", [False, True])
def test_system_cannot_adopt_after_a_rejection(til: Til, approved_after: bool) -> None:
    save(til.record(REJECT, "reject", run_id="run-0", evaluation_id="ev-0"))
    if approved_after:
        save(til.record(APPROVE, "approve", decided_at="2026-12-26T03:00:00Z"))
    before = til.ids()
    with pytest.raises(FatalError, match="반려"):
        save(til.record(SYSTEM, "system", decided_at="2026-12-26T05:00:00Z"))
    assert til.ids() == before
    # 반려는 그 판본에만 적용한다. 새 판본은 평가부터 다시 한다
    save(til.record(SYSTEM, "next", version=2))


@needs_db
def test_latest_decision(til: Til) -> None:
    assert til.latest() is None
    save(til.record(SYSTEM, "system", decided_at="2026-12-26T09:00:00Z"))
    assert til.latest() == "system"
    # 관리자는 자동 채택을 보고 반려했다. 자동 채택한 서버의 시계가 빨라도 반려가 최신이다
    save(til.record(REJECT, "reject"))
    assert til.latest() == "reject"
    # 같은 시각이면 저장한 순서나 ID와 상관없이 반려가 최신이다
    save(til.record(APPROVE, "z-same-time", decided_at=REJECT["decided_at"]))
    assert til.latest() == "reject"
    save(til.record(APPROVE, "approve", decided_at="2026-12-26T03:00:00Z"))
    assert til.latest() == "approve"


@needs_db
@pytest.mark.parametrize("base", [SYSTEM, REJECT])
def test_concurrent_saves_leave_one_record(til: Til, base: dict[str, Any]) -> None:
    def attempt(n: int) -> str:
        return save(til.record(base, f"try-{n}" if base is SYSTEM else "one")).adoption_id

    with ThreadPoolExecutor(8) as pool:
        saved = set(pool.map(attempt, range(8)))
    assert len(saved) == len(til.ids()) == 1


@needs_db
def test_system_waits_for_a_rejection_being_saved(til: Til) -> None:
    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            adoptions.save(conn, til.record(REJECT, "reject"))
            system = pool.submit(save, til.record(SYSTEM, "system"))
            waiting = False
            limit = monotonic() + 4
            while not waiting and not system.done() and monotonic() < limit:
                sleep(0.02)
                with connect() as other:
                    waiting = bool(
                        other.execute(
                            "select 1 from pg_locks where not granted"
                            " and relation = 'til_adoptions'::regclass"
                        ).fetchone()
                    )
        assert isinstance(system.exception(timeout=10), FatalError)
    assert waiting
    assert til.ids() == ["reject"]


@needs_db
def test_long_lock_is_given_up_and_can_be_retried(
    til: Til, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adoptions, "LOCK_TIMEOUT", "set local lock_timeout = '100ms'")
    record = til.record(SYSTEM, "one")
    with ThreadPoolExecutor(1) as pool, connect() as conn:
        conn.execute("lock table til_adoptions in share row exclusive mode")
        error = pool.submit(save, record).exception(timeout=5)
    assert isinstance(error, RetryableError)
    assert til.ids() == []
    save(record)
    assert til.ids() == ["one"]


@needs_db
def test_failed_check_in_the_same_transaction_saves_nothing(til: Til) -> None:
    with pytest.raises(RetryableError), connect() as conn:
        adoptions.save(conn, til.record(SYSTEM, "one"))
        assert len(adoptions.history(conn, til.record(SYSTEM, "one"))) == 1
        raise RetryableError("저장하기 직전에 근거가 바뀌었습니다.")
    assert til.ids() == []


@needs_db
@pytest.mark.parametrize(
    ("id_", "changes"),
    [
        ("one", {"evaluation_id": "ev-2"}),
        ("two", {}),
        ("two", {"evaluation_id": "ev-2", "comparison_passed": None}),
        ("two", {"evaluation_id": "ev-2", "decided_by": "admin-1"}),
        ("two", {"evaluation_id": "ev-2", "rule_version": None}),
        ("two", {"evaluation_id": "ev-2", "reason": "이유"}),
        ("two", {"actor": "ADMIN", "decided_by": "a", "comparison_id": None, "rule_version": None}),
        ("two", {"version": 0}),
        ("two", {"actor": "OTHER"}),
        ("two", {"actor": "ADMIN", "decided_by": "a", "decision": "OTHER"}),
    ]
    + [
        ("two", {"evaluation_id": "ev-2"} | {name: None})
        for name in ("run_id", "document_id", "version", "sha256", "evaluation_id", "sources")
        + ("decision", "actor", "decided_at")
    ],
)
def test_database_refuses_bad_rows_written_without_save(
    til: Til, id_: str, changes: dict[str, Any]
) -> None:
    save(til.record(SYSTEM, "one"))
    row = til.record(SYSTEM, id_).model_dump() | {"sources": "[]"} | changes
    with pytest.raises(FatalError, match=r"(Unique|Check|NotNull)Violation"), connect() as conn:
        conn.execute(
            f"insert into til_adoptions ({', '.join(row)}) values ({', '.join(['%s'] * len(row))})",
            list(row.values()),
        )
    assert til.ids() == ["one"]


class FakeConnection:
    """commit할 때 연결이 끊긴다."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(self, query: str, params: Any = None) -> "FakeConnection":
        self.queries.append(query)
        return self

    def fetchall(self) -> list[Any]:
        return []

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield
        raise psycopg.OperationalError("secret")

    def __enter__(self) -> "FakeConnection":
        return self

    def __exit__(self, *_: object) -> None: ...


def test_unknown_commit_is_not_reported_as_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeConnection()
    monkeypatch.setenv("DATABASE_URL", "postgresql://fake")
    monkeypatch.setattr(psycopg, "connect", lambda *_, **__: fake)
    with pytest.raises(ManualRequiredError) as caught:
        save(Til().record(REJECT, "one"))
    assert any(query.startswith("insert") for query in fake.queries)
    assert "secret" not in str(caught.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"comparison_passed": False},
        {"decision": "REJECTED"},
        {"sha256": "secret"},
        {"sources": ()},
        {"decided_at": "secret"},
        {"version": "secret"},
    ],
)
def test_unchecked_record_is_refused_before_any_query(
    changes: dict[str, Any], recwarn: pytest.WarningsRecorder
) -> None:
    fake: Any = FakeConnection()
    record = Til().record(SYSTEM, "one").model_copy(update=changes)
    with pytest.raises(ReelforgeError) as caught:
        adoptions.save(fake, record)
    assert fake.queries == []
    assert "secret" not in f"{caught.value}{[str(w.message) for w in recwarn]}"
    assert caught.value.__suppress_context__

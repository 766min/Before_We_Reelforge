"""자동 실행 시각의 저장, 적용, 거부. DB는 사전으로 대신한다."""

from collections.abc import Callable
from datetime import UTC, datetime
from threading import Event
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adapters import settings
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge import schedule
from reelforge.auth import current_admin
from reelforge.schedule import KST, ScanSchedule, schedule_router

URL = "/admin/schedule"
SIX = {"scan_cron": "0 6 * * *"}


@pytest.fixture(autouse=True)
def db(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    rows: dict[str, str] = {}

    def write(key: str, value: str, updated_by: str) -> None:
        rows.update({key: value, "updated_by": updated_by})

    def advance(key: str, value: str, updated_by: str, *, given: tuple[str, str, str]) -> bool:
        other, expected, default = given
        new = rows.get(key, "") < value and rows.get(other, default) == expected
        if new:
            rows[key] = value
        return new

    monkeypatch.setattr(settings, "read", rows.get)
    monkeypatch.setattr(settings, "write", write)
    monkeypatch.setattr(settings, "advance", advance)
    monkeypatch.delenv("SCAN_CRON", raising=False)
    return rows


@pytest.fixture
def midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-26T00:00:00+09:00")


def _raise(error: BaseException) -> Callable[..., Any]:
    def broken(*args: object, **kwargs: object) -> None:
        raise error

    return broken


def _admin() -> str:
    return "admin-1"


def _client(admin: Callable[..., str] = _admin) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(schedule_router(lambda: None, admin))
    return TestClient(app)


def test_change_applies_now_and_survives_restart(db: dict[str, str]) -> None:
    with _client() as client:
        before = client.get(URL).json()
        assert (before["saved"], before["applied"]) == ("0 0 * * *", "0 0 * * *")
        assert before["next_run_at"].endswith("T00:00:00+09:00")
        after = client.put(URL, json=SIX).json()
        assert (after["saved"], after["applied"]) == ("0 6 * * *", "0 6 * * *")
        assert after["next_run_at"].endswith("T06:00:00+09:00")
        assert db["updated_by"] == "admin-1"
    with _client() as client:
        assert client.get(URL).json()["applied"] == "0 6 * * *"


def test_login_is_required_by_default(db: dict[str, str]) -> None:
    app = FastAPI()
    app.include_router(schedule_router(lambda: None))
    with TestClient(app) as client:
        headers = {"X-Role": "admin"}
        assert client.get(URL, headers=headers).status_code == 401
        assert client.put(URL, json=SIX, headers=headers).status_code == 401
    assert db == {}


@pytest.mark.parametrize("cron", ["5 0 * * *", "0 24 * * *", "아무 값", "", None])
def test_rejects_before_saving(db: dict[str, str], cron: str | None) -> None:
    with _client() as client:
        assert client.put(URL, json={"scan_cron": cron}).status_code == 422
        assert client.get(URL).json()["applied"] == "0 0 * * *"
    assert db == {}


@pytest.mark.parametrize(
    ("error", "status"), [(RetryableError("x"), 503), (ManualRequiredError("x"), 500)]
)
def test_save_failure_keeps_old_time(
    monkeypatch: pytest.MonkeyPatch, error: Exception, status: int
) -> None:
    monkeypatch.setattr(settings, "write", _raise(error))
    with _client() as client:
        assert client.put(URL, json=SIX).status_code == status
        state = client.get(URL).json()
    assert (state["saved"], state["applied"]) == ("0 0 * * *", "0 0 * * *")


def test_reschedule_failure_is_shown_and_recovered(monkeypatch: pytest.MonkeyPatch) -> None:
    scan = ScanSchedule(lambda: None)
    scan.start()
    try:
        with monkeypatch.context() as patch:
            patch.setattr(scan._scheduler, "add_job", _raise(RuntimeError()))
            with pytest.raises(RetryableError, match="아직 적용하지 못했습니다"):
                scan.change("0 6 * * *", "admin-1")
            state = scan.status()
            assert (state["saved"], state["applied"]) == ("0 6 * * *", "0 0 * * *")
        scan._scheduler.modify_job("scan-sync", next_run_time=datetime.now(KST))
        for _ in range(50):
            if scan.status()["applied"] == "0 6 * * *":
                break
            Event().wait(0.1)
        assert scan.status()["applied"] == "0 6 * * *"
    finally:
        scan.stop()


def test_two_processes_run_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-26T00:00:00+09:00")
    ran = Event()
    runs: list[int] = []

    def run() -> None:
        runs.append(1)
        ran.set()

    scans = [ScanSchedule(run), ScanSchedule(run)]
    for scan in scans:
        scan.start()
    scans[0]._scheduler.modify_job("scan", next_run_time=datetime.now(KST))
    assert ran.wait(5)
    scans[1]._fire("0 0 * * *")
    for scan in scans:
        scan.stop()
    assert runs == [1]


def test_crash_after_recording_is_not_run_again(monkeypatch: pytest.MonkeyPatch) -> None:
    slots = iter(["2026-12-26T00:00:00+09:00"] * 2 + ["2026-12-27T00:00:00+09:00"])
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: next(slots))
    crashed = ScanSchedule(_raise(SystemExit()))
    crashed.sync()
    with pytest.raises(SystemExit):
        crashed._fire("0 0 * * *")
    runs: list[int] = []
    restarted = ScanSchedule(lambda: runs.append(1))
    restarted.sync()
    restarted._fire("0 0 * * *")
    assert runs == []  # 어디까지 했는지 몰라 같은 시각은 다시 하지 않는다
    restarted._fire("0 0 * * *")
    assert runs == [1]  # 다음 시각에는 정상으로 실행한다


def test_last_run_cannot_be_changed_by_an_admin(db: dict[str, str]) -> None:
    with _client() as client:
        body = {**SIX, "scan_last_run": "2099-01-01T00:00:00+09:00"}
        assert client.put(URL, json=body).status_code == 422
        assert "scan_last_run" not in client.get(URL).json()
    assert db == {}


@pytest.mark.usefixtures("midnight")
def test_old_time_is_skipped_after_change_elsewhere(db: dict[str, str]) -> None:
    runs: list[int] = []
    scan = ScanSchedule(lambda: runs.append(1))
    scan.start()
    db["scan_cron"] = "0 6 * * *"  # 다른 프로세스가 바꿨다
    scan._fire("0 0 * * *")
    assert runs == [] and "scan_last_run" not in db
    scan.sync()
    assert scan.status()["applied"] == "0 6 * * *"
    scan.stop()


@pytest.mark.usefixtures("midnight")
@pytest.mark.parametrize(("failures", "expected"), [(1, [1]), (99, [])])
def test_short_db_failure_does_not_lose_the_run(
    monkeypatch: pytest.MonkeyPatch, failures: int, expected: list[int]
) -> None:
    advance = settings.advance
    errors = [RetryableError("x")] * failures

    def flaky(*args: Any, **kwargs: Any) -> bool:
        if errors:
            raise errors.pop()
        return advance(*args, **kwargs)

    monkeypatch.setattr(settings, "advance", flaky)
    monkeypatch.setattr(schedule, "RETRY_DELAYS", (0, 0))
    runs: list[int] = []
    ScanSchedule(lambda: runs.append(1))._fire("0 0 * * *")
    assert runs == expected


@pytest.mark.usefixtures("midnight")
def test_unclear_claim_and_failed_run_are_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def failing_run() -> None:
        calls.append("run")
        raise RetryableError("x")

    scan = ScanSchedule(failing_run)
    scan._fire("0 0 * * *")
    assert calls == ["run"]

    def unclear(*args: Any, **kwargs: Any) -> bool:
        calls.append("claim")
        raise ManualRequiredError("x")

    monkeypatch.setattr(settings, "advance", unclear)
    scan._fire("0 0 * * *")
    assert calls == ["run", "claim"]


def test_no_due_time_does_not_run() -> None:
    early = datetime(2026, 12, 25, 23, 59, 59, tzinfo=KST)
    assert schedule._slot("0 0 * * *", early) == ""


@pytest.mark.usefixtures("midnight")
def test_failed_run_hides_message(caplog: pytest.LogCaptureFixture) -> None:
    scan = ScanSchedule(_raise(ValueError("비밀값")))
    scan.start()
    scan._fire("0 0 * * *")
    scan.stop()
    assert "ValueError" in caplog.text
    assert "비밀값" not in caplog.text


def test_env_is_used_only_without_saved_value(
    monkeypatch: pytest.MonkeyPatch, db: dict[str, str]
) -> None:
    monkeypatch.setenv("SCAN_CRON", "30 9 * * sun")
    assert schedule._saved() == "30 9 * * sun"
    db["scan_cron"] = "0 6 * * *"
    assert schedule._saved() == "0 6 * * *"


@pytest.mark.parametrize("cron", ["", "* * *", "0 24 * * *", "0 0 * * 0 "])
def test_bad_cron_is_refused(cron: str) -> None:
    with pytest.raises(FatalError):
        schedule._trigger(cron)


def test_midnight_is_korean_time() -> None:
    now = datetime(2026, 12, 25, 14, 59, tzinfo=UTC)
    fire = schedule._trigger("0 0 * * *").get_next_fire_time(None, now)
    assert fire == datetime(2026, 12, 25, 15, 0, tzinfo=UTC)
    # 늦게 시작해도 예정 시각은 같다
    for late in (fire, fire.replace(minute=20, second=3)):
        assert schedule._slot("0 0 * * *", late) == "2026-12-26T00:00:00+09:00"


def test_manual_start_during_schedule(
    midnight: None, db: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager
    from threading import Lock, Thread

    from reelforge.til_runner import BatchSummary

    entered = Event()
    release = Event()
    calls: list[int] = []
    lock = Lock()

    @contextmanager
    def acquire(name: str, busy: str) -> Iterator[None]:
        if not lock.acquire(blocking=False):
            raise RetryableError(busy)
        try:
            yield
        finally:
            lock.release()

    monkeypatch.setattr(schedule, "open_locked", acquire)
    scans: list[ScanSchedule] = []
    monkeypatch.setattr(ScanSchedule, "start", lambda self: scans.append(self))
    monkeypatch.setattr(ScanSchedule, "stop", lambda self: None)

    def work() -> BatchSummary:
        calls.append(1)
        entered.set()
        assert release.wait(5)
        return BatchSummary(config_rev="test", outcomes=())

    app = FastAPI()
    app.include_router(schedule_router(work, _admin))
    with TestClient(app) as client:
        worker = Thread(target=scans[0]._fire, args=("0 0 * * *",))
        worker.start()
        try:
            assert entered.wait(5)
            assert client.post(URL + "/run", json={}).json() == {"status": "busy"}
            assert schedule.LAST_RUN_KEY in db
        finally:
            release.set()
            worker.join()
        assert calls == [1]
        assert client.post(URL + "/run", json={}).json() == {"status": "empty"}
        db.clear()
        entered.clear()
        release.clear()
        manual = Thread(target=lambda: client.post(URL + "/run", json={}))
        manual.start()
        try:
            assert entered.wait(5)

            def finish_manual(seconds: float) -> bool:
                assert schedule.LAST_RUN_KEY not in db
                release.set()
                manual.join()
                return False

            monkeypatch.setattr(scans[0]._stopping, "wait", finish_manual)
            scans[0]._fire("0 0 * * *")
            assert schedule.LAST_RUN_KEY in db
            assert len(calls) == 4
        finally:
            release.set()
            manual.join()


def test_manual_requires_login_and_json() -> None:
    with _client() as client:
        assert client.post(URL + "/run").status_code == 422
    with _client(current_admin) as client:
        assert client.post(URL + "/run", json={}).status_code == 401

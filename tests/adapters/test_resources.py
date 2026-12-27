"""외부 작업을 DB에 적어 중복 생성을 막는다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import psycopg
import pytest

from adapters import migrate, resources, run_records
from adapters.db import connect
from adapters.resources import Claim, Provider
from common.exceptions import FatalError, ManualRequiredError, RetryableError

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
HASH = "a" * 64


@pytest.fixture
def target(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "bef53_" + os.urandom(4).hex()
    for run_id in ("run-1", "run-2"):
        made_runs.append(run_id)
        run_records.set_status(run_id, "DRAFT")
    yield name
    with connect() as conn:
        conn.execute("delete from external_resources where operation_key like %s", (f"%{name}%",))


def take(target: str, provider: Provider = "notion", **changes: Any) -> Claim:
    return resources.claim(provider, "document", target, 1, **({"content_hash": HASH} | changes))


def expire(claim: Claim) -> None:
    with connect() as conn:
        conn.execute(
            "update external_resources set claim_expires_at = now() - interval '1 second'"
            " where operation_key = %s",
            (claim.operation_key,),
        )


def status(claim: Claim) -> str:
    found = resources.read(claim.operation_key)
    assert found
    return found.status


@pytest.mark.parametrize(
    "parts",
    [("other", "document", "a", 1), ("drive", "a:b", "a", 1), ("drive", "document", "a b", 1)]
    + [("drive", "document", "", 1), ("drive", "document", "a", 0)],
)
def test_bad_key_is_refused(parts: tuple[Any, str, str, int]) -> None:
    with pytest.raises(FatalError):
        resources.operation_key(*parts)


def test_key_is_the_same_every_time() -> None:
    key = resources.operation_key("drive", "storyboard_json", "run1-doldori", 2)
    assert key == "drive:storyboard_json:run1-doldori:v2"


@needs_db
def test_finished_work_is_reused(target: str) -> None:
    claim = take(target, run_id="run-1")
    assert (claim.status, claim.external_id) == ("PENDING", None)
    resources.mark_sent(claim)
    resources.done(claim, "page-1", "https://example.com/page-1")
    resources.done(claim, "page-1")  # 저장됐는지 몰라 다시 불러도 된다
    again = take(target, run_id="run-2")
    assert (again.status, again.external_id) == ("DONE", "page-1")
    assert again.url == "https://example.com/page-1"
    with pytest.raises(RetryableError):
        resources.mark_sent(again)
    with pytest.raises(RetryableError):
        resources.done(claim, "page-2")
    with connect() as conn:
        query = "select run_id, external_id from external_resources where operation_key = %s"
        assert conn.execute(query, (claim.operation_key,)).fetchall() == [("run-1", "page-1")]


@needs_db
@pytest.mark.parametrize("expired", [False, True])
def test_only_one_of_many_gets_the_work(target: str, expired: bool) -> None:
    if expired:
        expire(take(target))

    def attempt(_: int) -> Claim | None:
        try:
            return take(target)
        except RetryableError:
            return None

    with ThreadPoolExecutor(8) as pool:
        claims = [claim for claim in pool.map(attempt, range(8)) if claim]
    assert len(claims) == 1
    resources.mark_sent(claims[0])


@needs_db
@pytest.mark.parametrize("changes", [{"content_hash": "b" * 64}, {"parent_id": "folder-2"}])
def test_same_key_with_other_content_changes_nothing(target: str, changes: Any) -> None:
    claim = take(target)
    expire(claim)
    with pytest.raises(FatalError):
        take(target, **changes)
    assert take(target).status == "PENDING"


@needs_db
def test_previous_owner_cannot_send_or_overwrite(target: str) -> None:
    old = take(target, "drive")
    assert resources.reserve_id(old, "file-1") == "file-1"
    sent = resources.mark_sent(old)
    expire(old)
    new = take(target, "drive")
    assert (new.status, new.external_id) == ("SENT", "file-1")
    for late in (
        lambda: resources.reserve_id(old, "file-2"),
        lambda: resources.mark_sent(old),
        lambda: resources.rejected(sent),
        lambda: resources.done(old, "file-1"),
        lambda: resources.unknown(old),
    ):
        with pytest.raises(RetryableError):
            late()
    assert status(new) == "SENT"
    resources.done(new, "file-1")
    assert status(new) == "DONE"


@needs_db
def test_expired_owner_cannot_send(target: str) -> None:
    claim = take(target, "drive")
    resources.reserve_id(claim, "file-1")
    expire(claim)
    with pytest.raises(RetryableError):
        resources.reserve_id(claim, "file-1")
    with pytest.raises(RetryableError):
        resources.mark_sent(claim)
    assert status(claim) == "PENDING"


@needs_db
def test_result_can_be_saved_late_if_nobody_took_over(target: str) -> None:
    claim = take(target)
    resources.mark_sent(claim)
    expire(claim)
    resources.done(claim, "page-1")
    assert status(claim) == "DONE"


def saved(claim: Claim) -> tuple[Any, ...] | None:
    with connect() as conn:
        return conn.execute(
            "select status, external_id, url, sent_at, claimed_by, claim_expires_at,"
            " parent_id, content_hash, version, run_id"
            " from external_resources where operation_key = %s",
            (claim.operation_key,),
        ).fetchone()


@needs_db
@pytest.mark.parametrize("refused", [False, True])
@pytest.mark.parametrize("provider", ["drive", "notion", "buffer"])
def test_work_without_a_sent_record_cannot_be_finished(
    target: str, provider: Provider, refused: bool
) -> None:
    claim = take(target, provider)
    if provider == "drive":
        resources.reserve_id(claim, "made-1")
    if refused:
        resources.rejected(resources.mark_sent(claim))
    before = saved(claim)
    with pytest.raises(FatalError):
        resources.done(claim, "made-1", "https://example.com/made-1")
    assert before and before[0] == "PENDING"
    assert saved(claim) == before


@needs_db
@pytest.mark.parametrize("provider", ["drive", "notion", "buffer"])
def test_finished_work_that_no_longer_matches_becomes_unknown(
    target: str, provider: Provider
) -> None:
    first = take(target, provider, run_id="run-1", parent_id="folder-1")
    if provider == "drive":
        resources.reserve_id(first, "made-1")
    resources.mark_sent(first)
    expire(first)
    second = take(target, provider, parent_id="folder-1")
    resources.done(second, "made-1", "https://example.com/made-1")
    before = saved(first)
    assert before and before[0] == "DONE"
    assert (first.status, second.status) == ("PENDING", "SENT")
    for late in (first, second):  # 완료 전에 맡은 쪽의 늦은 응답은 완료 기록을 뒤집지 못한다
        with pytest.raises(RetryableError):
            resources.unknown(late)
    assert saved(first) == before
    again = take(target, provider, parent_id="folder-1")
    resources.unknown(again)
    resources.unknown(again)
    assert saved(first) == ("UNKNOWN", *before[1:])
    with pytest.raises(ManualRequiredError):
        take(target, provider, parent_id="folder-1")


@needs_db
def test_finished_claim_cannot_stop_work_in_progress(target: str) -> None:
    claim = take(target)
    with pytest.raises(RetryableError):
        resources.unknown(replace(claim, status="DONE", owner="nobody"))
    assert status(claim) == "PENDING"


@needs_db
def test_drive_only_retries_with_the_same_file(target: str) -> None:
    claim = take(target, "drive")
    with pytest.raises(FatalError):
        resources.mark_sent(claim)
    assert resources.reserve_id(claim, "file-1") == "file-1"
    assert resources.reserve_id(claim, "file-2") == "file-1"
    assert resources.mark_sent(claim).first
    assert not resources.mark_sent(claim).first
    with pytest.raises(FatalError):
        resources.done(claim, "file-2")
    resources.done(claim, "file-1")


@needs_db
@pytest.mark.parametrize("provider", ["notion", "buffer"])
def test_unanswered_request_is_never_sent_again(target: str, provider: Provider) -> None:
    resources.mark_sent(first := take(target, provider))
    with pytest.raises(ManualRequiredError):
        resources.mark_sent(first)
    expire(first)
    claim = take(target, provider)
    assert claim.status == "SENT"
    with pytest.raises(ManualRequiredError):
        resources.mark_sent(claim)
    resources.unknown(claim)
    resources.unknown(claim)
    with pytest.raises(ManualRequiredError):
        take(target, provider)
    with pytest.raises(RetryableError):
        resources.done(first, "page-1")
    assert status(claim) == "UNKNOWN"


@needs_db
def test_late_drive_request_leaves_one_file(target: str) -> None:
    files: list[str] = []

    def upload(file_id: str) -> None:
        if file_id not in files:  # Drive는 같은 ID를 409로 거절한다
            files.append(file_id)

    old = take(target, "drive")
    old_id = resources.reserve_id(old, "file-1")
    resources.mark_sent(old)
    expire(old)
    new = take(target, "drive")
    new_id = resources.reserve_id(new, "file-2")
    resources.mark_sent(new)
    upload(new_id)
    resources.done(new, new_id)
    upload(old_id)  # 이전 작업자의 요청이 뒤늦게 실행된다
    assert files == ["file-1"]


@needs_db
@pytest.mark.parametrize("arrives_before_lookup", [True, False])
def test_late_notion_request_leaves_one_row(target: str, arrives_before_lookup: bool) -> None:
    rows: list[str] = []
    old = take(target)
    resources.mark_sent(old)
    expire(old)
    new = take(target)
    with pytest.raises(ManualRequiredError):
        resources.mark_sent(new)
        rows.append("new")
    if arrives_before_lookup:
        rows.append("old")
    if rows:
        resources.done(new, rows[0])
    else:
        resources.unknown(new)
        rows.append("old")  # 조회한 뒤에 이전 요청이 실행된다
        with pytest.raises(ManualRequiredError):
            take(target)
    assert rows == ["old"]
    assert status(new) == ("DONE" if arrives_before_lookup else "UNKNOWN")


@needs_db
def test_clear_refusal_can_be_retried_at_once(target: str) -> None:
    resources.rejected(resources.mark_sent(take(target)))
    claim = take(target)
    assert claim.status == "PENDING"
    assert resources.mark_sent(claim).first


@needs_db
def test_refusal_does_not_hide_an_earlier_unanswered_request(target: str) -> None:
    claim = take(target, "drive")
    resources.reserve_id(claim, "file-1")
    unanswered = resources.mark_sent(claim)
    second = resources.mark_sent(claim)
    with pytest.raises(RetryableError):
        resources.rejected(unanswered)  # 마지막 요청의 거절이 아니다
    resources.rejected(second)
    again = take(target, "drive")
    assert (again.status, again.external_id) == ("SENT", "file-1")


@needs_db
def test_unregistered_work_is_refused(target: str) -> None:
    ghost = Claim(f"notion:document:{target}:v1", "PENDING", None, None, "nobody")
    with pytest.raises(FatalError):
        resources.mark_sent(ghost)
    assert resources.read(ghost.operation_key) is None


def test_uncertain_commit_stops_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    """보냈다는 기록이 저장됐는지 모르면 Sent를 받지 못해 외부 요청으로 넘어가지 않는다."""

    class Cursor:
        def __init__(self, row: tuple[Any, ...]) -> None:
            self.row = row

        def fetchone(self) -> tuple[Any, ...]:
            return self.row

    class Connection:
        def execute(self, query: str, params: Any = None) -> Cursor:
            row = dict.fromkeys(resources.COLUMNS) | {"provider": "notion", "claimed_by": "me"}
            return Cursor(tuple(row.values()) if query.startswith("select") else ("now",))

        @contextmanager
        def transaction(self) -> Iterator[None]:
            yield
            raise psycopg.OperationalError("secret")

        def __enter__(self) -> "Connection":
            return self

        def __exit__(self, *_: object) -> None: ...

    monkeypatch.setenv("DATABASE_URL", "postgresql://fake")
    monkeypatch.setattr(psycopg, "connect", lambda *_, **__: Connection())
    requests: list[str] = []
    with pytest.raises(ManualRequiredError) as caught:
        resources.mark_sent(Claim("notion:document:a:v1", "PENDING", None, None, "me"))
        requests.append("create")
    assert requests == []
    assert "secret" not in str(caught.value)

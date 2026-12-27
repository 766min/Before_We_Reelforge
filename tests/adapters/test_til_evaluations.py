"""TIL 평가 기록을 DB에 쌓는다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError

from adapters import migrate, run_records, til_evaluations
from adapters.db import connect
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError
from reelforge.contracts.documents import DocumentRef

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
COMPARED: dict[str, Any] = {
    "requests_resolved": True,
    "facts_and_limits_preserved": True,
    "new_errors": False,
    "adopted": True,
}


@pytest.fixture
def run_id(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    run_id = "eval-" + os.urandom(4).hex()
    made_runs.append(run_id)
    run_records.set_status(run_id, "DRAFT")
    yield run_id
    with connect() as conn:
        conn.execute("delete from til_evaluations where run_id = %s", (run_id,))


def record(run: str, name: str = "ev-1", **change: Any) -> TilEvaluation:
    values: dict[str, Any] = {
        "evaluation_id": f"{run}-{name}",
        "run_id": run,
        "rubric_version": "v2",
        "evaluator": "judge",
        "document_id": f"TIL-{run[5:].upper()}-001",
        "version": 1,
        "sha256": "a" * 64,
        "decision": "READY",
        "release": "CLEAR",
    }
    return TilEvaluation(**(values | change))


def save(found: TilEvaluation) -> None:
    with connect() as conn:
        til_evaluations.save(conn, found)


def rows(run_id: str) -> int:
    with connect() as conn:
        row = conn.execute(
            "select count(*) from til_evaluations where run_id = %s", (run_id,)
        ).fetchone()
    assert row
    return int(row[0])


@needs_db
def test_same_record_is_kept_once(run_id: str) -> None:
    first = record(run_id)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(save, [first] * 8))
    assert rows(run_id) == 1
    with connect() as conn:
        assert til_evaluations.read(conn, first.evaluation_id) == first
        assert til_evaluations.read(conn, "none") is None


@needs_db
@pytest.mark.parametrize(
    "change",
    [
        {"rubric_version": "v3"},
        {"evaluator": "other"},
        {"document_id": "TIL-DOC-999"},
        {"version": 2},
        {"sha256": "b" * 64},
        {"decision": "HOLD"},
        {"release": "BLOCK"},
    ],
)
def test_other_content_with_the_same_id_is_refused(run_id: str, change: dict[str, Any]) -> None:
    first = record(run_id)
    save(first)
    with pytest.raises(FatalError):
        save(record(run_id, **change))
    with connect() as conn:
        assert til_evaluations.read(conn, first.evaluation_id) == first


@needs_db
def test_latest_is_per_version(run_id: str) -> None:
    # 이름 순서가 아니라 저장한 순서다
    first, second = record(run_id, "b"), record(run_id, "a", decision="REJECT")
    compared = {"compared_evaluation_id": second.evaluation_id, **COMPARED}
    third = record(run_id, "c", version=2, **compared)
    for each in (first, second, third, first):
        save(each)
    with connect() as conn:
        assert til_evaluations.latest(conn, first) == second
        assert til_evaluations.latest(conn, third) == third
        other = DocumentRef(document_id=first.document_id, version=3)
        assert til_evaluations.latest(conn, other) is None


@needs_db
def test_same_time_still_has_one_latest(run_id: str) -> None:
    for name in ("b", "a"):
        save(record(run_id, name))
    with connect() as conn:
        conn.execute("update til_evaluations set created_at = now() where run_id = %s", (run_id,))
        found = til_evaluations.latest(conn, record(run_id))
    assert found and found.evaluation_id.endswith("-b")


@needs_db
def test_run_and_compared_evaluation_must_exist(run_id: str) -> None:
    with pytest.raises(FatalError):
        save(record(run_id, run_id="no-such-run"))
    with pytest.raises(FatalError):
        save(record(run_id, compared_evaluation_id="none", **COMPARED))
    assert rows(run_id) == 0


@pytest.mark.parametrize("missing", ["compared_evaluation_id", *COMPARED])
def test_comparison_is_all_or_nothing(missing: str) -> None:
    values: dict[str, Any] = {"compared_evaluation_id": "ev-0", **COMPARED}
    assert record("eval-1", **values)
    del values[missing]
    with pytest.raises(ValidationError):
        record("eval-1", **values)


@needs_db
@pytest.mark.parametrize(
    "change",
    [
        {"version": 0},
        {"sha256": "A" * 64},
        {"sha256": "a" * 63},
        {"decision": "SKIP"},
        {"release": "OK"},
        {"evaluator": None},
        {"rubric_version": None},
        {"adopted": True},
        COMPARED,
    ],
)
def test_db_refuses_it_without_the_code(run_id: str, change: dict[str, Any]) -> None:
    good = record(run_id).model_dump()
    row = good | change
    query = (
        f"insert into til_evaluations ({', '.join(row)}) values ({', '.join(['%s'] * len(row))})"
    )
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with pytest.raises(psycopg.errors.IntegrityError), conn.transaction():
            conn.execute(query, list(row.values()))
        conn.execute(query, list(good.values()))
        conn.rollback()

"""TIL 평가 기록을 DB에 쌓는다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from pydantic import ValidationError

from adapters import migrate, resources, run_records, til_evaluations
from adapters.db import connect
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError, ManualRequiredError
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
    runs = [run_id, f"{run_id}-other"]
    made_runs += runs
    for each in runs:
        run_records.set_status(each, "DRAFT")
    documents = [document(run_id), document(f"{run_id}-other")]
    with connect() as conn:
        for name in documents:
            conn.execute("insert into document_registry values (%s, %s, 'T', 3)", (name, name))
            for version in (1, 2, 3):
                file_id = f"{name}-{version}"
                conn.execute(
                    "insert into document_versions values (%s, %s, 'x', 'STORED', %s)",
                    (name, version, file_id),
                )
                conn.execute(
                    "insert into external_resources (resource_id, provider, resource_type,"
                    " operation_key, status, external_id, content_hash, version)"
                    " values (%s, 'drive', 'til_normalized', %s, 'DONE', %s, %s, %s)",
                    (file_id, work_key(name, version), file_id, "a" * 64, version),
                )
    yield run_id
    with connect() as conn:
        conn.execute("delete from til_evaluations where run_id = any(%s)", (runs,))
        conn.execute(
            "delete from external_resources where operation_key = any(%s)",
            ([work_key(name, version) for name in documents for version in (1, 2, 3)],),
        )
        for table in ("document_versions", "document_registry"):
            conn.execute(f"delete from {table} where document_id = any(%s)", (documents,))


def document(run: str) -> str:
    return f"TIL-{run.replace('-', '').upper()}-001"


def work_key(document_id: str, version: int) -> str:
    return resources.operation_key("drive", "til_normalized", document_id, version)


def record(run: str, name: str = "ev-1", **change: Any) -> TilEvaluation:
    values: dict[str, Any] = {
        "evaluation_id": f"{run}-{name}",
        "run_id": run,
        "rubric_version": "v2",
        "evaluator": "judge",
        "document_id": document(run),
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
    with pytest.raises((FatalError, ManualRequiredError)):
        save(record(run_id, **change))
    with connect() as conn:
        assert til_evaluations.read(conn, first.evaluation_id) == first


@needs_db
@pytest.mark.parametrize(
    "broken",
    [
        "update document_versions set status = 'RESERVED'"
        " where document_id = %(name)s and version = 1",
        "update external_resources set status = 'UNKNOWN' where operation_key = %(key)s",
        "update external_resources set external_id = 'other-file' where operation_key = %(key)s",
        "update external_resources set content_hash = repeat('b', 64)"
        " where operation_key = %(key)s",
        "delete from external_resources where operation_key = %(key)s",
    ],
)
def test_only_a_stored_file_can_be_evaluated(run_id: str, broken: str) -> None:
    name = document(run_id)
    with connect() as conn:
        conn.execute(broken, {"name": name, "key": work_key(name, 1)})
    with pytest.raises(ManualRequiredError, match="저장을 마친 파일"):
        save(record(run_id))
    assert rows(run_id) == 0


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
@pytest.mark.parametrize(
    "change", [{"run_id": "no-such-run"}, {"document_id": "TIL-NONE-001"}, {"version": 4}]
)
def test_run_and_document_version_must_exist(run_id: str, change: dict[str, Any]) -> None:
    with pytest.raises((FatalError, ManualRequiredError)):
        save(record(run_id, **change))
    row = record(run_id).model_dump() | change
    refused_by_db(row, psycopg.errors.ForeignKeyViolation)


@needs_db
@pytest.mark.parametrize(
    "change",
    [
        {"compared_evaluation_id": "none"},
        {"compared_evaluation_id": "itself"},
        {"run_id": "other"},
        {"document_id": "other"},
        {"rubric_version": "v3"},
        {"version": 2},
        {"version": 1},
    ],
)
def test_only_an_earlier_version_can_be_compared(run_id: str, change: dict[str, Any]) -> None:
    before = record(run_id, "before", version=2)
    save(before)
    other = f"{run_id}-other"
    names = {
        "none": "none",
        "itself": f"{run_id}-after",
        "run_id": other,
        "document_id": document(other),
    }
    change = {k: names.get(k if v == "other" else v, v) for k, v in change.items()}
    base = {"version": 3, "compared_evaluation_id": before.evaluation_id, **COMPARED}
    with pytest.raises(FatalError):
        save(record(run_id, "after", **(base | change)))
    assert rows(run_id) == 1 and rows(other) == 0
    after = record(run_id, "after", **base)
    save(after)
    save(after)  # 다시 저장해도 된다
    assert rows(run_id) == 2
    missing = after.model_dump() | {"evaluation_id": "x", "compared_evaluation_id": "none"}
    refused_by_db(missing, psycopg.errors.ForeignKeyViolation)


def compared(
    resolved: bool | None, preserved: bool | None, new_errors: bool | None
) -> dict[str, Any]:
    return {
        "requests_resolved": resolved,
        "facts_and_limits_preserved": preserved,
        "new_errors": new_errors,
    }


# 판정, 비교한 세 값, 그때만 맞는 adopted. 참은 ACCEPT, 거짓은 REJECT, null은 HOLD다
ADOPTIONS: list[tuple[str, dict[str, Any], bool | None]] = [
    ("READY", compared(True, True, False), True),
    ("READY", compared(False, True, False), False),
    ("READY", compared(True, False, False), False),
    ("READY", compared(True, True, True), False),
    ("REJECT", compared(True, True, False), False),
    ("HOLD", compared(True, True, False), None),
    ("HOLD", compared(False, False, True), None),
    ("READY", compared(None, True, False), None),
    ("READY", compared(True, None, False), None),
    ("READY", compared(True, True, None), None),
    ("READY", compared(None, False, True), None),
    ("REJECT", compared(None, None, None), None),
]
ALONE = [{name: value} for name in COMPARED for value in (True, False)]


@needs_db
@pytest.mark.parametrize(("decision", "values", "adopted"), ADOPTIONS)
def test_unknown_comparison_is_kept_as_unknown(
    run_id: str, decision: str, values: dict[str, Any], adopted: bool | None
) -> None:
    first = record(run_id, "before")
    save(first)
    base: dict[str, Any] = {
        "version": 2,
        "decision": decision,
        "compared_evaluation_id": first.evaluation_id,
    }
    second = record(run_id, **base, **values, adopted=adopted)
    save(second)
    with connect() as conn:
        assert til_evaluations.read(conn, second.evaluation_id) == second
    for wrong in {True, False, None} - {adopted}:
        with pytest.raises(ValidationError):
            record(run_id, **base, **values, adopted=wrong)
        refused_by_db(second.model_dump() | {"evaluation_id": "other", "adopted": wrong})


@needs_db
@pytest.mark.parametrize("change", ALONE)
def test_nothing_is_compared_without_the_previous_one(run_id: str, change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        record(run_id, **change)
    refused_by_db(record(run_id).model_dump() | change)


@needs_db
def test_earlier_sharing_requires_latest_clear_for_every_stored_version(run_id: str) -> None:
    third = record(run_id, version=3)
    with connect() as conn:
        til_evaluations.save(conn, record(run_id, "first"))
        assert not til_evaluations.earlier_sharing_clear(conn, third)
        til_evaluations.save(conn, record(run_id, "second", version=2))
        assert til_evaluations.earlier_sharing_clear(conn, third)
        til_evaluations.save(conn, record(run_id, "withdrawn", release="BLOCK"))
        assert not til_evaluations.earlier_sharing_clear(conn, third)


@needs_db
def test_version_being_stored_waits_until_the_comparison_is_kept(run_id: str) -> None:
    first, third = record(run_id), record(run_id, version=3)
    with connect() as conn:
        assert til_evaluations.stored_between(conn, first, third)
        assert not til_evaluations.stored_between(conn, first, record(run_id, version=2))
        conn.execute(
            "update document_versions set status = 'RESERVED'"
            " where document_id = %s and version = 2",
            (first.document_id,),
        )
    with connect() as conn, pytest.raises(psycopg.errors.LockNotAvailable):
        assert not til_evaluations.stored_between(conn, first, third)
        with psycopg.connect(os.environ["DATABASE_URL"]) as other:
            other.execute("set local lock_timeout = '100ms'")
            other.execute(
                "update document_versions set status = 'STORED'"
                " where document_id = %s and version = 2",
                (first.document_id,),
            )


def refused_by_db(
    row: dict[str, Any], error: type[psycopg.Error] = psycopg.errors.CheckViolation
) -> None:
    """코드의 검사를 거치지 않고 바로 넣어도 DB가 막는다."""
    query = (
        f"insert into til_evaluations ({', '.join(row)}) values ({', '.join(['%s'] * len(row))})"
    )
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        with pytest.raises(error):
            conn.execute(query, list(row.values()))
        conn.rollback()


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
    ],
)
def test_db_refuses_it_without_the_code(run_id: str, change: dict[str, Any]) -> None:
    save(record(run_id))
    row = record(run_id, "ev-2").model_dump() | change
    refused_by_db(row, psycopg.errors.IntegrityError)

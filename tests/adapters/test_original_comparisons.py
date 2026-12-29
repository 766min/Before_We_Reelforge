"""원문 비교 결과의 DB 저장·조회를 검증한다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any

import pytest
from psycopg.types.json import Jsonb

from adapters import migrate, original_comparisons, resources, run_records, uploads
from adapters.db import connect
from adapters.original_comparisons import Finding, StoredComparison
from adapters.uploads import NewFile
from common.exceptions import FatalError, ManualRequiredError
from reelforge.contracts.adoption import AdoptionSource, OriginalComparison
from reelforge.contracts.documents import SourceRef, StoredTil
from reelforge.original_comparison import RULE, Result, Verdict

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

BODY_1 = "첫째 원문 전용 문구 SECRET-RAW-ONE"
BODY_2 = "둘째 원문 전용 문구 SECRET-RAW-TWO"
TIL_BODY = "정제본 전용 문구 SECRET-TIL-BODY"
TIL_SHA = sha256(TIL_BODY.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Fixture:
    run_id: str
    other_run_id: str
    document_id: str
    first_v1: StoredTil
    first_v2: StoredTil
    sources: tuple[AdoptionSource, AdoptionSource]
    refs: tuple[SourceRef, SourceRef]


def _work_key(document_id: str, version: int) -> str:
    return resources.operation_key("drive", "til_normalized", document_id, version)


@pytest.fixture
def env(made_runs: list[str]) -> Iterator[Fixture]:
    migrate.run()
    token = os.urandom(4).hex()
    run_id = f"cmp-{token}"
    other_run_id = f"cmp-{token}-other"
    user_id = f"cmp-user-{token}"
    document_id = f"TIL-CMP{token.upper()}-001"
    made_runs.extend([run_id, other_run_id])
    for rid in (run_id, other_run_id):
        run_records.set_status(rid, "DRAFT")

    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", user_id),
        )
        conn.execute(
            "insert into document_registry values (%s, %s, 'CMP', 3)",
            (document_id, f"topic-{token}"),
        )
        for version, status, file_id in (
            (1, "STORED", f"{document_id}-v1"),
            (2, "STORED", f"{document_id}-v2"),
            (3, "RESERVED", None),
        ):
            conn.execute(
                "insert into document_versions values (%s, %s, %s, %s, %s)",
                (document_id, version, "0" * 64, status, file_id),
            )
            if file_id is not None:
                conn.execute(
                    "insert into external_resources (resource_id, provider, resource_type,"
                    " operation_key, status, external_id, content_hash, version)"
                    " values (%s, 'drive', 'til_normalized', %s, 'DONE', %s, %s, %s)",
                    (file_id, _work_key(document_id, version), file_id, TIL_SHA, version),
                )

    raw1 = NewFile("one.md", BODY_1.encode("utf-8"), "ALLOWED")
    raw2 = NewFile("two.md", BODY_2.encode("utf-8"), "ALLOWED")
    s1, s2 = uploads.add(f"up-{token}", user_id, [raw1, raw2])
    assert s1 is not None and s2 is not None
    uploads.saved(s1, f"raw-{token}-1")
    uploads.saved(s2, f"raw-{token}-2")

    sources = (
        AdoptionSource(upload_id=s1.upload_id, file_number=s1.file_number, sha256=s1.sha256),
        AdoptionSource(upload_id=s2.upload_id, file_number=s2.file_number, sha256=s2.sha256),
    )
    refs = (
        SourceRef(
            source_namespace=s1.source_namespace,
            source_id=s1.source_id,
            revision=s1.revision,
            location="전체",
        ),
        SourceRef(
            source_namespace=s2.source_namespace,
            source_id=s2.source_id,
            revision=s2.revision,
            location="전체",
        ),
    )
    try:
        yield Fixture(
            run_id=run_id,
            other_run_id=other_run_id,
            document_id=document_id,
            first_v1=StoredTil(
                document_id=document_id,
                version=1,
                drive_file_id=f"{document_id}-v1",
                sha256=TIL_SHA,
            ),
            first_v2=StoredTil(
                document_id=document_id,
                version=2,
                drive_file_id=f"{document_id}-v2",
                sha256=TIL_SHA,
            ),
            sources=sources,
            refs=refs,
        )
    finally:
        with connect() as conn:
            conn.execute(
                "delete from original_comparisons where run_id = any(%s)",
                ([run_id, other_run_id],),
            )
            conn.execute(
                "delete from external_resources where operation_key = any(%s)",
                ([_work_key(document_id, 1), _work_key(document_id, 2)],),
            )
            conn.execute(
                "delete from document_versions where document_id = %s",
                (document_id,),
            )
            conn.execute(
                "delete from document_registry where document_id = %s",
                (document_id,),
            )
            conn.execute("delete from uploaded_files where uploaded_by = %s", (user_id,))
            conn.execute("delete from users where user_id = %s", (user_id,))


def _result(
    env: Fixture,
    comparison_id: str,
    *,
    first: StoredTil | None = None,
    finding: Finding = "preserved",
    passed: bool | None = True,
    sources: tuple[AdoptionSource, ...] | None = None,
    refs: tuple[SourceRef, ...] | None = None,
    source_lines: tuple[int, ...] = (1, 1),
    first_line: int = 3,
    rule_version: str = RULE,
    verdict_id: str | None = None,
    verdict_rule: str | None = None,
) -> Result:
    til = first or env.first_v1
    chosen_sources = env.sources if sources is None else sources
    chosen_refs = env.refs if refs is None else refs
    comparison = OriginalComparison(
        comparison_id=comparison_id,
        rule_version=rule_version,
        comparison_passed=passed,
        document_id=til.document_id,
        version=til.version,
        sha256=til.sha256,
        sources=chosen_sources,
    )
    verdict = Verdict(
        comparison_id=comparison_id if verdict_id is None else verdict_id,
        rule_version=rule_version if verdict_rule is None else verdict_rule,
        finding=finding,
        source_lines=source_lines,
        first_line=first_line,
    )
    return Result(comparison=comparison, verdict=verdict, refs=chosen_refs)


def test_save_read_replay_and_no_body_persisted(env: Fixture) -> None:
    cid = f"c-{os.urandom(4).hex()}"
    result = _result(env, cid)

    with connect() as conn:
        saved = original_comparisons.save(conn, run_id=env.run_id, result=result, evaluator="sol")
        replayed = original_comparisons.save(
            conn, run_id=env.run_id, result=result, evaluator="sol"
        )
        loaded = original_comparisons.read(conn, cid)
        missing = original_comparisons.read(conn, f"{cid}-missing")

    assert isinstance(saved, StoredComparison)
    assert saved == replayed == loaded
    assert missing is None
    assert saved.comparison == result.comparison
    assert saved.run_id == env.run_id
    assert saved.finding == "preserved"
    assert saved.refs == env.refs
    assert saved.source_lines == (1, 1)
    assert saved.first_line == 3
    assert saved.evaluator == "sol"
    assert isinstance(saved.created_at, datetime) and saved.created_at.tzinfo is not None

    with connect() as conn:
        rows = conn.execute(
            "select * from original_comparisons where comparison_id = %s", (cid,)
        ).fetchall()
    assert len(rows) == 1
    rendered = repr(rows[0])
    for secret in (BODY_1, BODY_2, TIL_BODY, "SECRET-"):
        assert secret not in rendered


@pytest.mark.parametrize(
    ("finding", "passed"),
    [
        ("preserved", True),
        ("omission", False),
        ("error", False),
        ("unknown", None),
    ],
)
def test_all_valid_finding_and_passed_pairs(
    env: Fixture, finding: Finding, passed: bool | None
) -> None:
    cid = f"c-{finding}-{os.urandom(4).hex()}"
    with connect() as conn:
        saved = original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(env, cid, finding=finding, passed=passed),
            evaluator="sol",
        )
    assert saved.finding == finding
    assert saved.comparison.comparison_passed is passed


@pytest.mark.parametrize(
    "change",
    [
        {"run_id": "other"},
        {"evaluator": "luna"},
        {"finding": "omission", "passed": False},
        {"source_lines": (2, 1)},
        {"first_line": 4},
        {"sources": "reversed"},
        {"refs": "reversed"},
        {"rule_version": "original-v2"},
        {"first": "v2"},
    ],
)
def test_conflicting_comparison_id_raises_fatal(env: Fixture, change: dict[str, Any]) -> None:
    cid = f"c-conflict-{os.urandom(4).hex()}"
    with connect() as conn:
        original_comparisons.save(
            conn, run_id=env.run_id, result=_result(env, cid), evaluator="sol"
        )

    kwargs: dict[str, Any] = {}
    if change.get("sources") == "reversed":
        kwargs["sources"] = tuple(reversed(env.sources))
    if change.get("refs") == "reversed":
        kwargs["refs"] = tuple(reversed(env.refs))
    if change.get("first") == "v2":
        kwargs["first"] = env.first_v2
    for key in ("finding", "passed", "source_lines", "first_line", "rule_version"):
        if key in change:
            kwargs[key] = change[key]
    run_id = env.other_run_id if change.get("run_id") == "other" else env.run_id
    evaluator = str(change.get("evaluator", "sol"))

    with connect() as conn, pytest.raises(FatalError, match="다른 내용"):
        original_comparisons.save(
            conn, run_id=run_id, result=_result(env, cid, **kwargs), evaluator=evaluator
        )


@pytest.mark.parametrize(
    ("finding", "passed"),
    [
        ("preserved", False),
        ("preserved", None),
        ("omission", True),
        ("omission", None),
        ("error", True),
        ("error", None),
        ("unknown", True),
        ("unknown", False),
    ],
)
def test_mismatched_finding_and_passed_rejected_by_python_and_db(
    env: Fixture, finding: Finding, passed: bool | None
) -> None:
    cid = f"c-bad-{os.urandom(4).hex()}"
    with connect() as conn, pytest.raises(FatalError):
        original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(env, cid, finding=finding, passed=passed),
            evaluator="sol",
        )
    with pytest.raises(FatalError, match="CheckViolation"), connect() as conn:
        conn.execute(
            "insert into original_comparisons"
            " (comparison_id, run_id, rule_version, document_id, version, sha256,"
            " sources, source_refs, finding, comparison_passed, source_lines, first_line,"
            " evaluator) values (%s, %s, %s, %s, 1, %s, %s, %s, %s, %s, %s, 1, 'sol')",
            (
                cid,
                env.run_id,
                RULE,
                env.document_id,
                TIL_SHA,
                Jsonb([s.model_dump() for s in env.sources]),
                Jsonb([r.model_dump() for r in env.refs]),
                finding,
                passed,
                Jsonb([1, 1]),
            ),
        )


@pytest.mark.parametrize(
    ("sources_json", "refs_json", "lines_json"),
    [
        ([], [], []),
        ([{"a": 1}], [{"a": 1}, {"b": 2}], [1]),
        ({"a": 1}, [{"a": 1}], [1]),
        ([{"a": 1}], "not-array", [1]),
        ([{"a": 1}], [{"a": 1}], 1),
    ],
)
def test_db_rejects_empty_mismatched_or_non_array_jsonb(
    env: Fixture, sources_json: Any, refs_json: Any, lines_json: Any
) -> None:
    cid = f"c-json-{os.urandom(4).hex()}"
    with pytest.raises(FatalError, match="CheckViolation"), connect() as conn:
        conn.execute(
            "insert into original_comparisons"
            " (comparison_id, run_id, rule_version, document_id, version, sha256,"
            " sources, source_refs, finding, comparison_passed, source_lines, first_line,"
            " evaluator) values (%s, %s, %s, %s, 1, %s, %s, %s, 'preserved', true, %s, 1, 'sol')",
            (
                cid,
                env.run_id,
                RULE,
                env.document_id,
                TIL_SHA,
                Jsonb(sources_json),
                Jsonb(refs_json),
                Jsonb(lines_json),
            ),
        )


def test_save_validates_inputs_strictly(env: Fixture) -> None:
    cid = f"c-val-{os.urandom(4).hex()}"
    bad_cases: list[tuple[str, Result, str]] = [
        ("", _result(env, cid), "sol"),
        ("has space", _result(env, cid), "sol"),
        (env.run_id, _result(env, cid), " "),
        (env.run_id, _result(env, cid, verdict_id="other"), "sol"),
        (env.run_id, _result(env, cid, verdict_rule="other"), "sol"),
        (env.run_id, _result(env, cid, source_lines=(1,)), "sol"),
        (env.run_id, _result(env, cid, sources=(env.sources[0], env.sources[0])), "sol"),
        (env.run_id, _result(env, cid, refs=(env.refs[0], env.refs[0])), "sol"),
        (
            env.run_id,
            _result(env, cid, source_lines=(True, 1)),
            "sol",
        ),
        (env.run_id, _result(env, cid, source_lines=(0, 1)), "sol"),
        (env.run_id, _result(env, cid, first_line=True), "sol"),
        (env.run_id, _result(env, cid, first_line=0), "sol"),
    ]
    for run_id, result, evaluator in bad_cases:
        with connect() as conn, pytest.raises(FatalError):
            original_comparisons.save(conn, run_id=run_id, result=result, evaluator=evaluator)


def test_save_requires_stored_document_and_matching_uploads(env: Fixture) -> None:
    reserved = StoredTil(
        document_id=env.document_id, version=3, drive_file_id="missing", sha256=TIL_SHA
    )
    wrong_sha = StoredTil(
        document_id=env.document_id,
        version=1,
        drive_file_id=f"{env.document_id}-v1",
        sha256="b" * 64,
    )
    bad_source = AdoptionSource(
        upload_id=env.sources[0].upload_id,
        file_number=env.sources[0].file_number,
        sha256="c" * 64,
    )
    missing_source = AdoptionSource(upload_id="no-such-upload", file_number=1, sha256="d" * 64)

    for case in (
        _result(env, f"c-res-{os.urandom(4).hex()}", first=reserved),
        _result(env, f"c-sha-{os.urandom(4).hex()}", first=wrong_sha),
        _result(env, f"c-src-{os.urandom(4).hex()}", sources=(bad_source, env.sources[1])),
        _result(env, f"c-mis-{os.urandom(4).hex()}", sources=(missing_source, env.sources[1])),
    ):
        with connect() as conn, pytest.raises(ManualRequiredError):
            original_comparisons.save(conn, run_id=env.run_id, result=case, evaluator="sol")


def test_latest_matches_order_independently_and_checks_version_and_rule(env: Fixture) -> None:
    c1 = f"c-1-{os.urandom(4).hex()}"
    c2 = f"c-2-{os.urandom(4).hex()}"
    c_single = f"c-s-{os.urandom(4).hex()}"
    c_rule = f"c-r-{os.urandom(4).hex()}"
    c_v2 = f"c-v2-{os.urandom(4).hex()}"
    reversed_sources = (env.sources[1], env.sources[0])
    reversed_refs = (env.refs[1], env.refs[0])

    with connect() as conn:
        original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(env, c1, finding="omission", passed=False),
            evaluator="sol",
        )
        original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(
                env, c2, sources=reversed_sources, refs=reversed_refs, finding="preserved"
            ),
            evaluator="sol",
        )
        original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(
                env,
                c_single,
                sources=(env.sources[0],),
                refs=(env.refs[0],),
                source_lines=(1,),
            ),
            evaluator="sol",
        )
        original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(env, c_rule, rule_version="original-v2"),
            evaluator="sol",
        )
        original_comparisons.save(
            conn,
            run_id=env.run_id,
            result=_result(env, c_v2, first=env.first_v2, finding="error", passed=False),
            evaluator="sol",
        )

    with connect() as conn:
        got_v1 = original_comparisons.latest(conn, env.first_v1, env.sources)
        got_v1_rev = original_comparisons.latest(conn, env.first_v1, reversed_sources)
        got_v2 = original_comparisons.latest(conn, env.first_v2, env.sources)
        got_rule = original_comparisons.latest(
            conn, env.first_v1, env.sources, rule_version="original-v2"
        )
        got_none_single = original_comparisons.latest(conn, env.first_v1, (env.sources[1],))
        got_none_empty = original_comparisons.latest(conn, env.first_v1, ())
        got_none_dup = original_comparisons.latest(
            conn, env.first_v1, (env.sources[0], env.sources[0])
        )
        got_none_v3 = original_comparisons.latest(
            conn,
            StoredTil(
                document_id=env.document_id, version=3, drive_file_id="unused", sha256=TIL_SHA
            ),
            env.sources,
        )

    assert got_v1 is not None and got_v1.comparison_id == c2
    assert got_v1_rev == got_v1
    assert got_v2 is not None and got_v2.comparison_id == c_v2
    assert got_rule is not None and got_rule.comparison_id == c_rule
    assert got_none_single is None
    assert got_none_empty is None
    assert got_none_dup is None
    assert got_none_v3 is None


def test_corrupt_row_raises_fatal_in_read_and_latest(env: Fixture) -> None:
    good_id = f"c-good-{os.urandom(4).hex()}"
    bad_id = f"c-bad-{os.urandom(4).hex()}"
    with connect() as conn:
        original_comparisons.save(
            conn, run_id=env.run_id, result=_result(env, bad_id), evaluator="sol"
        )
        original_comparisons.save(
            conn, run_id=env.run_id, result=_result(env, good_id), evaluator="sol"
        )
        # DB의 jsonb 원소 내부가 손상된 경우(예: bool 줄 번호)도 조용히 건너뛰지 않는다
        conn.execute(
            "update original_comparisons set source_lines = %s where comparison_id = %s",
            (Jsonb([True, 1]), bad_id),
        )

    with connect() as conn, pytest.raises(FatalError):
        original_comparisons.read(conn, bad_id)
    with connect() as conn, pytest.raises(FatalError):
        original_comparisons.latest(conn, env.first_v1, env.sources)

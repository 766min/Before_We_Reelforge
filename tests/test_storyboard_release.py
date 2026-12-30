"""mark_clear, settle_release, wrap_evaluator 단위 및 PG16 통합 시험."""

import json
import os
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError
from ports.storyboards import StoredEvaluation, StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation import (
    EvaluationFindings,
    Evidence,
    Finding,
    FindingLocation,
    StoryboardIdentity,
)
from reelforge.evaluation.domain import ImprovementRequest
from reelforge.evaluation.persona import (
    IndependentInput,
    Observation,
    PersonaEvent,
    evaluate,
)
from reelforge.graph import Update
from reelforge.state import State
from reelforge.storyboard_node import FoundBody
from reelforge.storyboard_release import is_safe_storyboard, settle_release, wrap_evaluator
from reelforge.storyboard_selection import StoryboardSelection
from storyboard.pilot import PilotInput, Storyboard, to_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

TIL = DocumentRef(document_id="TIL-DOC-001", version=1)
TIL_2 = DocumentRef(document_id="TIL-DOC-001", version=2)
_DOC = Path(__file__).parents[1] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT = (
    text.replace("til-docker-volume@1", TIL.key)
    for text in re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)[:2]
)
SOURCE = PilotInput.model_validate_json(_INPUT)
FACTS = [source.ref for source in SOURCE.sources]
ALL_YES = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")


def _areas(total: int) -> dict[str, int]:
    left = total - 10
    facts_extra = min(25, max(0, left))
    left -= facts_extra
    flow = min(25, max(0, left))
    left -= flow
    visual = min(20, max(0, left))
    left -= visual
    persona = min(10, max(0, left))
    left -= persona
    common = min(10, max(0, left))
    return {
        "facts": 10 + facts_extra,
        "flow": flow,
        "visual": visual,
        "persona": persona,
        "common": common,
    }


def _board(
    run_id: str,
    version: int = 1,
    *,
    title: str = "도커 볼륨 정리",
    speaker: str = "doldori",
    extra_narration: str | None = None,
) -> dict[str, Any]:
    raw = json.loads(_OUTPUT) | {"title": title}
    if extra_narration is not None:
        raw["scenes"][0]["narration"] = extra_narration
    return to_saved(
        Storyboard.model_validate(raw),
        candidate_id=f"{run_id}-{speaker}",
        version=version,
        speaker_id=speaker,
        persona_version=f"{speaker}@1",
    )


def _stored_board(
    saved: dict[str, Any],
    *,
    status: str = "STORED",
    drive_file_id: str | None = "drv-1",
    til_version: str = TIL.key,
    release: str = "UNKNOWN",
) -> StoredStoryboard:
    return StoredStoryboard(
        candidate_id=saved["candidate_id"],
        version=saved["version"],
        content_sha256=saved["content_sha256"],
        status=cast(Any, status),
        drive_file_id=drive_file_id,
        til_version=til_version,
        release=cast(Any, release),
    )


def _stored_eval(
    saved: dict[str, Any],
    *,
    evaluation_id: str = "ev-1",
    run_id: str = "run-1",
    til_version: str = TIL.key,
    total: int = 85,
    decision: str = "PASS",
    gates: dict[str, str] | None = None,
    fabricated_experience: bool = False,
    fact_reversal: bool = False,
) -> StoredEvaluation:
    return StoredEvaluation(
        evaluation_id=evaluation_id,
        request_id=f"req-{evaluation_id}",
        run_id=run_id,
        candidate_id=saved["candidate_id"],
        version=saved["version"],
        til_version=til_version,
        persona_version=saved["persona_version"],
        template_version=saved["template_version"],
        rubric_version="v2",
        selection_policy_version="p1",
        evaluator="judge",
        total=total,
        decision=cast(Any, decision),
        areas=_areas(total),
        evidence_points=10,
        gates=dict(ALL_YES if gates is None else gates),
        fabricated_experience=fabricated_experience,
        fact_reversal=fact_reversal,
        findings=[],
        requests=[],
    )


def _state(run_id: str = "run-1") -> State:
    return cast(
        State,
        {
            "run_id": run_id,
            "dedup_key": run_id,
            "config_rev": "1",
            "topic_id": "volume",
            "source_refs": ["upload/S01@r1"],
            "normalized_ref": TIL.key,
        },
    )


@pytest.fixture
def run(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "rel-" + os.urandom(4).hex()
    made_runs.append(name)
    run_records.set_status(name, "DRAFT")
    yield name
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )


def _pg_store_and_eval(
    run_id: str,
    saved: dict[str, Any],
    *,
    req_id: str,
    eval_id: str,
    total: int = 85,
    gates: dict[str, str] | None = None,
    fabricated_experience: bool = False,
    fact_reversal: bool = False,
    til: DocumentRef = TIL,
    save_eval: bool = True,
) -> StoredStoryboard:
    stored = storyboards.reserve(
        saved,
        run_id=run_id,
        til=til,
        facts=[ref.replace(TIL.key, til.key) for ref in FACTS],
        technical_retry_count=0,
        after_evaluation=False,
    )
    storyboards.mark_stored(
        stored.candidate_id, stored.version, f"drv-{saved['candidate_id']}@{stored.version}"
    )
    target = StoryboardIdentity(
        run_id,
        saved["candidate_id"],
        saved["version"],
        til.key,
        saved["persona_version"],
        saved["template_version"],
        "v2",
        "p1",
    )
    source = SOURCE.model_copy(
        update={
            "persona": SOURCE.persona.model_copy(update={"speaker_id": saved["speaker_id"]}),
            "sources": [
                item.model_copy(update={"ref": item.ref.replace(TIL.key, til.key)})
                for item in SOURCE.sources
            ],
        }
    )
    packet = IndependentInput(target, source, saved, author="writer", request_id=req_id)
    storyboards.request_evaluation(packet)
    if save_eval:
        fact = packet.payload()["context"]["sources"][0]
        report = EvaluationFindings(
            PersonaEvent(target, eval_id, "judge", packet.request),
            (
                Evidence(target, fact["ref"], fact["text"]),
                Observation(target, "board:title", saved["title"]),
            ),
            (
                Finding(
                    "F1",
                    FindingLocation("title"),
                    "FACT_ERROR",
                    "high",
                    "제목 확인",
                    "근거 반영",
                    (fact["ref"], "board:title"),
                ),
            ),
            (ImprovementRequest("R1", "F1", "수정", True),),
        )
        result = evaluate(
            packet,
            report,
            expected=packet.request,
            areas=tuple(_areas(total).items()),
            gates=ALL_YES if gates is None else gates,
            evidence_points=10,
            fabricated_experience=fabricated_experience,
            fact_reversal=fact_reversal,
        )
        storyboards.save_evaluation(result)
    board = storyboards.read(stored.candidate_id, stored.version)
    assert board is not None
    return board


# ---- 순수 단위 시험: settle_release & wrap_evaluator ----


@pytest.mark.parametrize(("total", "decision"), [(85, "PASS"), (72, "REVISE"), (55, "EXCLUDE")])
def test_settle_release_promotes_valid_clear_candidates(total: int, decision: str) -> None:
    saved = _board("run-1")
    board = _stored_board(saved)
    ev = _stored_eval(saved, total=total, decision=decision)
    cleared: list[tuple[str, int, str, str, str]] = []
    blocked: list[tuple[str, int]] = []

    def mark_clear(
        candidate_id: str,
        version: int,
        *,
        evaluation_id: str,
        content_sha256: str,
        til_version: str,
    ) -> None:
        cleared.append((candidate_id, version, evaluation_id, content_sha256, til_version))

    outcome = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: FoundBody("drv-1", saved),
        check_til=lambda s, til: til == TIL.key,
        read_board=lambda *_: board,
        latest_evaluation=lambda *_: ev,
        mark_clear=mark_clear,
        block=lambda cid, ver: blocked.append((cid, ver)),
    )
    assert outcome == "CLEAR"
    assert cleared == [(saved["candidate_id"], 1, "ev-1", saved["content_sha256"], TIL.key)]
    assert blocked == []


def test_settle_release_keeps_existing_block_without_reading_body() -> None:
    saved = _board("run-1")
    board = _stored_board(saved, release="BLOCK")

    outcome = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: pytest.fail("BLOCK 상태에서는 본문을 읽지 않아야 합니다"),
        check_til=lambda *_: True,
        read_board=lambda *_: board,
        latest_evaluation=lambda *_: pytest.fail("평가를 읽지 않아야 합니다"),
        mark_clear=lambda *_, **__: pytest.fail("mark_clear를 부르면 안 됩니다"),
        block=lambda *_: pytest.fail("이미 BLOCK이면 다시 부를 필요 없습니다"),
    )
    assert outcome == "BLOCK"


@pytest.mark.parametrize(
    ("field_change", "expected_secret"),
    [
        ({"title": "담당자 alice.kim@company.co.kr 문의"}, "alice.kim"),
        ({"title": "연락처 010-1234-5678"}, "010-1234"),
        ({"title": "비밀키 " + "sk-" + "test12345678"}, "sk-"),
        ({"title": "링크 https://www.notion.so/team/page-123"}, "notion.so"),
        ({"title": "이 콘티는 공유 금지입니다"}, "공유 금지"),
        ({"title": "공유\n금지 표시"}, "공유\n금지"),
        ({"extra_narration": "이 대사는 [FAKE_ONLY] 입니다"}, "FAKE_ONLY"),
    ],
)
def test_settle_release_blocks_unsafe_storyboard_text(
    field_change: dict[str, Any], expected_secret: str
) -> None:
    saved = _board("run-1", **field_change)
    assert is_safe_storyboard(saved) is False
    board = _stored_board(saved)
    blocked: list[tuple[str, int]] = []

    outcome = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: FoundBody("drv-1", saved),
        check_til=lambda *_: True,
        read_board=lambda *_: board,
        latest_evaluation=lambda *_: _stored_eval(saved),
        mark_clear=lambda *_, **__: pytest.fail("위험한 콘티를 CLEAR로 바꾸면 안 됩니다"),
        block=lambda cid, ver: blocked.append((cid, ver)),
    )
    assert outcome == "BLOCK"
    assert blocked == [(saved["candidate_id"], 1)]
    assert expected_secret  # parameterized fixture sanity


@pytest.mark.parametrize(
    ("board_override", "found"),
    [
        (None, None),
        ({"status": "RESERVED", "drive_file_id": None}, FoundBody("drv-1", _board("run-1"))),
        ({"drive_file_id": None}, FoundBody("drv-1", _board("run-1"))),
        ({"drive_file_id": "   "}, FoundBody("drv-1", _board("run-1"))),
        ({}, None),
        ({}, FoundBody("other-file", _board("run-1"))),
        ({}, FoundBody("drv-1", _board("run-1") | {"title": "비밀 변경"})),
        ({}, FoundBody("drv-1", _board("run-1", title="다른 내용"))),
    ],
)
def test_settle_release_requires_manual_on_missing_or_tampered_board(
    board_override: dict[str, Any] | None, found: FoundBody | None
) -> None:
    saved = _board("run-1")
    board = None if board_override is None else replace(_stored_board(saved), **board_override)

    with pytest.raises(ManualRequiredError) as err:
        settle_release(
            _state(),
            saved["candidate_id"],
            1,
            "ev-1",
            find_body=lambda _: found,
            check_til=lambda *_: True,
            read_board=lambda *_: board,
            latest_evaluation=lambda *_: _stored_eval(saved),
            mark_clear=lambda *_, **__: None,
            block=lambda *_: None,
        )
    assert "비밀 변경" not in str(err.value)


def test_settle_release_returns_unknown_for_unverified_til_or_evaluation() -> None:
    saved = _board("run-1")
    board = _stored_board(saved)
    valid_ev = _stored_eval(saved)
    tampered_areas = replace(valid_ev, areas=_areas(84))

    cases: list[tuple[bool, StoredEvaluation | None]] = [
        (False, valid_ev),
        (True, None),
        (True, replace(valid_ev, evaluation_id="ev-other")),
        (True, replace(valid_ev, run_id="run-other")),
        (True, replace(valid_ev, til_version=TIL_2.key)),
        (True, replace(valid_ev, decision="HOLD", gates=ALL_YES | {"Q1": "UNKNOWN"})),
        (True, replace(valid_ev, decision="REVISE", gates=ALL_YES | {"Q1": "NO"})),
        (True, replace(valid_ev, decision="EXCLUDE", fabricated_experience=True)),
        (True, replace(valid_ev, decision="EXCLUDE", fact_reversal=True)),
        (True, tampered_areas),
    ]
    for til_ok, ev in cases:
        outcome = settle_release(
            _state(),
            saved["candidate_id"],
            1,
            "ev-1",
            find_body=lambda _: FoundBody("drv-1", saved),
            check_til=lambda *_, ok=til_ok: ok,
            read_board=lambda *_: board,
            latest_evaluation=lambda *_, found_ev=ev: found_ev,
            mark_clear=lambda *_, **__: pytest.fail("UNKNOWN일 때 mark_clear 호출 금지"),
            block=lambda *_: pytest.fail("UNKNOWN일 때 block 호출 금지"),
        )
        assert outcome == "UNKNOWN"


def test_settle_release_recheck_detects_concurrent_block_or_revocation() -> None:
    saved = _board("run-1")
    initial = _stored_board(saved)
    ev = _stored_eval(saved)

    # 1) 재확인 시 BLOCK으로 바뀐 경우
    reads = iter([initial, replace(initial, release="BLOCK")])
    outcome_block = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: FoundBody("drv-1", saved),
        check_til=lambda *_: True,
        read_board=lambda *_: next(reads),
        latest_evaluation=lambda *_: ev,
        mark_clear=lambda *_, **__: pytest.fail("동시 BLOCK 후 mark_clear 호출 금지"),
        block=lambda *_: None,
    )
    assert outcome_block == "BLOCK"

    # 2) 재확인 시 TIL 공유가 철회된 경우
    til_checks = iter([True, False])
    outcome_til = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: FoundBody("drv-1", saved),
        check_til=lambda *_: next(til_checks),
        read_board=lambda *_: initial,
        latest_evaluation=lambda *_: ev,
        mark_clear=lambda *_, **__: pytest.fail("TIL 철회 후 mark_clear 호출 금지"),
        block=lambda *_: None,
    )
    assert outcome_til == "UNKNOWN"

    # 3) 재확인 시 콘티 해시가 바뀐 경우
    reads_changed = iter([initial, replace(initial, content_sha256="b" * 64)])
    outcome_changed = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: FoundBody("drv-1", saved),
        check_til=lambda *_: True,
        read_board=lambda *_: next(reads_changed),
        latest_evaluation=lambda *_: ev,
        mark_clear=lambda *_, **__: pytest.fail("콘티 변경 후 mark_clear 호출 금지"),
        block=lambda *_: None,
    )
    assert outcome_changed == "UNKNOWN"


def test_settle_release_handles_concurrent_block_during_mark_clear() -> None:
    saved = _board("run-1")
    initial = _stored_board(saved)
    ev = _stored_eval(saved)

    def blocked_in_db(*_args: Any, **_kwargs: Any) -> None:
        raise FatalError("공유가 금지된 콘티는 CLEAR로 바꿀 수 없습니다")

    reads_block = iter([initial, initial, replace(initial, release="BLOCK")])
    outcome = settle_release(
        _state(),
        saved["candidate_id"],
        1,
        "ev-1",
        find_body=lambda _: FoundBody("drv-1", saved),
        check_til=lambda *_: True,
        read_board=lambda *_: next(reads_block),
        latest_evaluation=lambda *_: ev,
        mark_clear=blocked_in_db,
        block=lambda *_: None,
    )
    assert outcome == "BLOCK"

    reads_unknown = iter([initial, initial, initial])
    with pytest.raises(FatalError, match="공유가 금지된"):
        settle_release(
            _state(),
            saved["candidate_id"],
            1,
            "ev-1",
            find_body=lambda _: FoundBody("drv-1", saved),
            check_til=lambda *_: True,
            read_board=lambda *_: next(reads_unknown),
            latest_evaluation=lambda *_: ev,
            mark_clear=blocked_in_db,
            block=lambda *_: None,
        )


def test_wrap_evaluator_settles_only_scored_rows() -> None:
    s1 = _board("run-1", speaker="doldori")
    s2 = _board("run-1", speaker="ieum")
    s3 = _board("run-1", speaker="suseong", title="공유 금지 제목")
    boards = {
        (s1["candidate_id"], 1): _stored_board(s1, drive_file_id="f1"),
        (s2["candidate_id"], 1): _stored_board(s2, drive_file_id="f2"),
        (s3["candidate_id"], 1): _stored_board(s3, drive_file_id="f3"),
    }
    bodies = {"f1": s1, "f2": s2, "f3": s3}
    evals = {
        (s1["candidate_id"], 1): _stored_eval(s1, evaluation_id="ev-1"),
        (s2["candidate_id"], 1): _stored_eval(
            s2, evaluation_id="ev-2", decision="HOLD", gates=ALL_YES | {"Q1": "UNKNOWN"}
        ),
        (s3["candidate_id"], 1): _stored_eval(s3, evaluation_id="ev-3"),
    }
    cleared: list[str] = []
    blocked: list[str] = []

    def fake_e01(s: State) -> Update:
        return {
            "results": {
                "k1": {
                    "candidate_id": s1["candidate_id"],
                    "revision": 1,
                    "score": 85,
                    "verdict": "SCORED",
                    "evaluation_id": "ev-1",
                },
                "k2": {
                    "candidate_id": s2["candidate_id"],
                    "revision": 1,
                    "score": None,
                    "verdict": "HOLD",
                    "evaluation_id": "ev-2",
                },
                "k3": {
                    "candidate_id": s3["candidate_id"],
                    "revision": 1,
                    "score": 85,
                    "verdict": "SCORED",
                    "evaluation_id": "ev-3",
                },
            }
        }

    def record_clear(
        candidate_id: str,
        version: int,
        *,
        evaluation_id: str,
        content_sha256: str,
        til_version: str,
    ) -> None:
        cleared.append(candidate_id)

    wrapped = wrap_evaluator(
        fake_e01,
        find_body=lambda b: FoundBody(b.drive_file_id or "", bodies[b.drive_file_id or ""]),
        check_til=lambda *_: True,
        read_board=lambda cid, ver: boards.get((cid, ver)),
        latest_evaluation=lambda cid, ver: evals.get((cid, ver)),
        mark_clear=record_clear,
        block=lambda cid, *_: blocked.append(cid),
    )
    out = wrapped(_state())
    assert set(out["results"]) == {"k1", "k2", "k3"}
    assert cleared == [s1["candidate_id"]]
    assert blocked == [s3["candidate_id"]]


# ---- PG16 통합 시험: mark_clear & settle_release & wrap_evaluator ----


@needs_db
@pytest.mark.parametrize("total", [85, 72, 55])
def test_pg_mark_clear_allows_pass_and_overridable_scores_and_is_idempotent(
    run: str, total: int
) -> None:
    saved = _board(run)
    board = _pg_store_and_eval(run, saved, req_id=f"{run}-r1", eval_id=f"{run}-e1", total=total)
    assert board.release == "UNKNOWN"

    for _ in range(2):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256=saved["content_sha256"],
            til_version=TIL.key,
        )
    updated = storyboards.read(saved["candidate_id"], 1)
    assert updated and updated.release == "CLEAR"


@needs_db
def test_pg_mark_clear_never_lifts_block(run: str) -> None:
    saved = _board(run)
    _pg_store_and_eval(run, saved, req_id=f"{run}-r1", eval_id=f"{run}-e1", total=90)
    storyboards.block(saved["candidate_id"], 1)

    with pytest.raises(FatalError, match="공유가 금지된"):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256=saved["content_sha256"],
            til_version=TIL.key,
        )
    row = storyboards.read(saved["candidate_id"], 1)
    assert row and row.release == "BLOCK"


@needs_db
@pytest.mark.parametrize(
    "eval_kwargs",
    [
        {"gates": ALL_YES | {"Q1": "UNKNOWN"}},
        {"gates": ALL_YES | {"Q3": "NO"}},
        {"gates": ALL_YES | {"screen_match": "NO"}},
        {"fabricated_experience": True},
        {"fact_reversal": True},
    ],
)
def test_pg_mark_clear_rejects_hold_failed_gate_or_critical_flags(
    run: str, eval_kwargs: dict[str, Any]
) -> None:
    saved = _board(run)
    _pg_store_and_eval(run, saved, req_id=f"{run}-r1", eval_id=f"{run}-e1", **eval_kwargs)

    with pytest.raises(FatalError, match="CLEAR 전환 조건"):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256=saved["content_sha256"],
            til_version=TIL.key,
        )
    row = storyboards.read(saved["candidate_id"], 1)
    assert row and row.release == "UNKNOWN"


@needs_db
def test_pg_mark_clear_rejects_non_latest_and_mismatches(run: str) -> None:
    saved = _board(run)
    _pg_store_and_eval(run, saved, req_id=f"{run}-r1", eval_id=f"{run}-e1", total=90)

    # 해시 / TIL 불일치
    with pytest.raises(FatalError, match="저장된 콘티가 아닙니다"):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256="0" * 64,
            til_version=TIL.key,
        )
    with pytest.raises(FatalError, match="저장된 콘티가 아닙니다"):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256=saved["content_sha256"],
            til_version=TIL_2.key,
        )

    # 새 평가 요청(아직 미완료)이 들어가면 이전 평가로는 CLEAR 불가
    target = StoryboardIdentity(
        run,
        saved["candidate_id"],
        1,
        TIL.key,
        saved["persona_version"],
        saved["template_version"],
        "v2",
        "p1",
    )
    packet2 = IndependentInput(target, SOURCE, saved, author="writer", request_id=f"{run}-r2")
    storyboards.request_evaluation(packet2)
    with pytest.raises(FatalError, match="최신 평가가 없어"):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256=saved["content_sha256"],
            til_version=TIL.key,
        )


@needs_db
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("total", 40),
        ("run_id", "other-run"),
    ],
)
def test_pg_mark_clear_rejects_inconsistent_score_or_run_id(
    run: str, column: str, value: object
) -> None:
    saved = _board(run)
    _pg_store_and_eval(run, saved, req_id=f"{run}-r1", eval_id=f"{run}-e1", total=90)
    with connect() as conn:
        conn.execute(
            f"update storyboard_evaluations set {column} = %s where evaluation_id = %s",
            (value, f"{run}-e1"),
        )
    with pytest.raises(FatalError, match="CLEAR 전환 조건"):
        storyboards.mark_clear(
            saved["candidate_id"],
            1,
            evaluation_id=f"{run}-e1",
            content_sha256=saved["content_sha256"],
            til_version=TIL.key,
        )
    row = storyboards.read(saved["candidate_id"], 1)
    assert row and row.release == "UNKNOWN"


@needs_db
def test_pg_wrap_evaluator_and_selection_end_to_end(run: str) -> None:
    pass_board = _board(run, speaker="doldori")
    unsafe_board = _board(run, speaker="ieum", title="담당자 test@example.com")
    hold_board = _board(run, speaker="suseong")

    _pg_store_and_eval(run, pass_board, req_id=f"{run}-r1", eval_id=f"{run}-e1", total=88)
    _pg_store_and_eval(run, unsafe_board, req_id=f"{run}-r2", eval_id=f"{run}-e2", total=88)
    _pg_store_and_eval(
        run,
        hold_board,
        req_id=f"{run}-r3",
        eval_id=f"{run}-e3",
        total=88,
        gates=ALL_YES | {"Q1": "UNKNOWN"},
    )
    bodies = {
        f"drv-{pass_board['candidate_id']}@1": pass_board,
        f"drv-{unsafe_board['candidate_id']}@1": unsafe_board,
        f"drv-{hold_board['candidate_id']}@1": hold_board,
    }

    def fake_e01(s: State) -> Update:
        return {
            "results": {
                "d": {
                    "candidate_id": pass_board["candidate_id"],
                    "revision": 1,
                    "score": 88,
                    "verdict": "SCORED",
                    "evaluation_id": f"{run}-e1",
                },
                "i": {
                    "candidate_id": unsafe_board["candidate_id"],
                    "revision": 1,
                    "score": 88,
                    "verdict": "SCORED",
                    "evaluation_id": f"{run}-e2",
                },
                "s": {
                    "candidate_id": hold_board["candidate_id"],
                    "revision": 1,
                    "score": None,
                    "verdict": "HOLD",
                    "evaluation_id": f"{run}-e3",
                },
            }
        }

    wrapped = wrap_evaluator(
        fake_e01,
        find_body=lambda b: FoundBody(b.drive_file_id or "", bodies[b.drive_file_id or ""]),
        check_til=lambda s, til: til == TIL.key,
    )
    s = _state(run)
    update = wrapped(s)

    r_pass = storyboards.read(pass_board["candidate_id"], 1)
    r_unsafe = storyboards.read(unsafe_board["candidate_id"], 1)
    r_hold = storyboards.read(hold_board["candidate_id"], 1)
    assert r_pass and r_pass.release == "CLEAR"
    assert r_unsafe and r_unsafe.release == "BLOCK"
    assert r_hold and r_hold.release == "UNKNOWN"

    # StoryboardSelection.can_produce가 CLEAR된 통과 콘티를 허용한다
    sel = StoryboardSelection(
        check_til=lambda _, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )
    produce_state = cast(
        State,
        {
            **s,
            "til_adoption": "ADOPTED",
            "expected": ["d", "i", "s"],
            "results": update["results"],
            "selected_id": "d",
        },
    )
    assert sel.can_produce(produce_state) is True


@needs_db
def test_pg_wrap_evaluator_blocks_unsafe_high_score_and_produces_clear_pass(
    run: str,
) -> None:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.memory import InMemorySaver

    from reelforge.graph import NODES, Node, build_graph
    from reelforge.state import AdoptionCheck, Input

    unsafe_high = _board(run, speaker="doldori", title="담당자 test@example.com")
    clear_pass = _board(run, speaker="ieum", title="정상 통과 콘티")
    fact_rev_low = _board(run, speaker="suseong", title="사실 역전 콘티")

    _pg_store_and_eval(run, unsafe_high, req_id=f"{run}-r1", eval_id=f"{run}-e1", total=95)
    _pg_store_and_eval(run, clear_pass, req_id=f"{run}-r2", eval_id=f"{run}-e2", total=88)
    _pg_store_and_eval(
        run,
        fact_rev_low,
        req_id=f"{run}-r3",
        eval_id=f"{run}-e3",
        total=55,
        fact_reversal=True,
    )
    bodies = {
        f"drv-{unsafe_high['candidate_id']}@1": unsafe_high,
        f"drv-{clear_pass['candidate_id']}@1": clear_pass,
        f"drv-{fact_rev_low['candidate_id']}@1": fact_rev_low,
    }
    rows = {
        "d@1": {
            "candidate_id": unsafe_high["candidate_id"],
            "revision": 1,
            "score": 95,
            "verdict": "SCORED",
            "evaluation_id": f"{run}-e1",
        },
        "i@1": {
            "candidate_id": clear_pass["candidate_id"],
            "revision": 1,
            "score": 88,
            "verdict": "SCORED",
            "evaluation_id": f"{run}-e2",
        },
        "s@1": {
            "candidate_id": fact_rev_low["candidate_id"],
            "revision": 1,
            "score": 55,
            "verdict": "SCORED",
            "evaluation_id": f"{run}-e3",
        },
    }

    calls: list[tuple[str, str]] = []
    sel = StoryboardSelection(
        check_til=lambda _, til: til == TIL.key,
        expected_rubric="v2",
        expected_policy="p1",
    )

    def adopt_ok(_s: State) -> AdoptionCheck:
        return {
            "result": "ADOPTED",
            "evaluation_id": "til-ev-1",
            "sha256": "0" * 64,
            "basis_sha256": "1" * 64,
            "basis": None,
            "reason": "",
        }

    nodes: dict[str, Node] = {name: (lambda s: {}) for name in NODES}
    nodes["A01"] = lambda s: {"intake": "NEW"}
    nodes["P02"] = lambda s: {
        "normalized_ref": TIL.key,
        "til_status": "READY",
        "til_sha256": "0" * 64,
    }
    nodes["P04"] = lambda s: {"phase": "GENERAL", "expected": list(rows)}
    nodes["E01"] = wrap_evaluator(
        lambda s: {"results": rows},
        find_body=lambda b: FoundBody(b.drive_file_id or "", bodies[b.drive_file_id or ""]),
        check_til=lambda _, til: til == TIL.key,
    )

    def m01(s: State) -> dict[str, Any]:
        calls.append(("M01", s["selected_id"]))
        return {
            "video_id": "vid-1",
            "video_version": 1,
            "preview_ref": "p",
            "preview_sha256": "2" * 64,
        }

    nodes["M01"] = m01
    nodes["M03"] = lambda s: {
        "qc": True,
        "caption": "cap",
        "channel_id": "ch",
        "publish_at": "2099-01-01T00:00:00+00:00",
    }
    graph = build_graph(
        nodes,
        judge=sel.judge,
        can_override=sel.can_override,
        can_produce=sel.can_produce,
        reevaluated=sel.reevaluated,
        check_adoption=adopt_ok,
        save_adoption=lambda _target: None,
        checkpointer=InMemorySaver(),
    )
    first: Input = {
        "run_id": run,
        "dedup_key": run,
        "config_rev": "1",
        "topic_id": "volume",
        "source_refs": ["upload/S01@r1"],
    }
    config: RunnableConfig = {"configurable": {"thread_id": run}}
    graph.invoke(cast(State, first), config=config)
    snap = graph.get_state(config)

    assert snap.values["selected_id"] == "i@1"
    assert snap.values["production"] == "PRODUCE"
    assert calls == [("M01", "i@1")]
    r_high = storyboards.read(unsafe_high["candidate_id"], 1)
    r_pass = storyboards.read(clear_pass["candidate_id"], 1)
    r_low = storyboards.read(fact_rev_low["candidate_id"], 1)
    ev_high = storyboards.read_evaluation(f"{run}-e1")
    assert r_high and r_high.release == "BLOCK"
    assert r_pass and r_pass.release == "CLEAR"
    assert r_low and r_low.release == "UNKNOWN"
    assert ev_high and (ev_high.total, ev_high.decision) == (95, "PASS")


def test_selection_release_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from reelforge.selection_api import _release_reason
    from reelforge.state import Result

    saved = _board("run-1")
    stored = _stored_board(saved)
    found = FoundBody("drv-1", saved)
    row: Result = {
        "candidate_id": stored.candidate_id,
        "revision": stored.version,
        "score": 85,
        "verdict": "SCORED",
        "evaluation_id": "ev-1",
    }
    monkeypatch.setattr(storyboards, "latest_evaluation", lambda *_: _stored_eval(saved))
    assert _release_reason(_state(), row, stored, found) == "UNVERIFIED"
    assert _release_reason(_state(), row, stored, FoundBody("other", saved)) == "RECORD_MISMATCH"
    assert _release_reason(_state(), row, _stored_board(saved, release="BLOCK"), None) == "BLOCKED"
    assert (
        _release_reason(_state(), row, _stored_board(saved, status="RESERVED"), None)
        == "INVALID_RECORD"
    )
    row["evaluation_id"] = "old"
    assert _release_reason(_state(), row, stored, found) == "EVALUATION_CHANGED"

"""고정 응답으로 평가 경로를 두 번 돌려 비교 도구를 확인한다. AI와 DB를 쓰지 않는다."""

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from compare_evaluations import compare, main
from reelforge.evaluation.domain import EvaluationFindings, StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, evaluate
from storyboard import pilot
from storyboard.generate import load_persona

_GATES = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")


def _board(candidate_id: str) -> dict[str, Any]:
    scene = pilot.TitleCardScene(
        narration="원본이 바뀌면 다시 채운다",
        subtitle="다시 채우기",
        screen="제목",
        evidence_refs=["TIL-CACHE-001@1#1"],
        visual_type="title_card",
        visual=pilot.EmptyVisual(),
    )
    storyboard = pilot.Storyboard(
        status="OK", hook_type="question", title="캐시", caption="설명", scenes=[scene]
    )
    return pilot.to_saved(
        storyboard,
        candidate_id=candidate_id,
        version=1,
        speaker_id="ieum",
        persona_version=load_persona("ieum")[1],
    )


def _run(run_id: str, request_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """한 실행의 (내보낸 평가 기록, 저장 콘티 파일)."""
    board = _board(f"{run_id}-ieum")
    persona, persona_version = load_persona("ieum")
    target = StoryboardIdentity(
        run_id,
        board["candidate_id"],
        1,
        "TIL-CACHE-001@1",
        persona_version,
        board["template_version"],
        "v2",
        "p1",
    )
    source = pilot.PilotInput(
        topic="캐시",
        answer="원본이 바뀌면 다시 채운다",
        visual_requirement="선택",
        persona=persona,
        sources=[pilot.Source(ref="TIL-CACHE-001@1#1", text="원본이 바뀌면 캐시를 다시 채운다")],
    )
    packet = IndependentInput(target, source, board, author="writer", request_id=request_id)
    event = PersonaEvent(target, f"ev-{request_id}", "judge", packet.request)
    areas = {"facts": 35, "flow": 25, "visual": 20, "persona": 10, "common": 10}
    result = evaluate(
        packet,
        EvaluationFindings(event, (), ()),
        tuple(areas.items()),
        _GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    )
    record = {
        **asdict(target),
        "request_id": request_id,
        "evaluation_id": f"ev-{request_id}",
        "input_sha256": packet.request.input_sha256,
        "content_sha256": board["content_sha256"],
        "dispatch": {
            "key": f"{board['candidate_id']}@1",
            "model": "judge",
            "service": "fake",
            "project": "test",
            "instructions_sha256": "0" * 64,
        },
        "areas": areas,
        "evidence_points": 10,
        "gates": dict(_GATES),
        "fabricated_experience": False,
        "fact_reversal": False,
        "total": result.score.total,
        "decision": result.score.decision,
    }
    return record, {"til": {"ref": "TIL-CACHE-001@1"}, "storyboard": board}


def test_same_content_in_two_runs_differs_only_by_identifiers() -> None:
    a, board_a = _run("run-a", "r1")
    b, board_b = _run("run-b", "r2")

    table, notes = compare(a, b, board_a, board_b)

    assert set(table["내용"].values()) == {"같음"}
    assert set(table["평가 결과"].values()) == {"같음"}
    # 식별자가 input_sha256에 들어가므로 해시만으로는 내용이 다른지 알 수 없다
    assert table["요청"]["input_sha256"] == "다름"
    assert notes == ["점수, 조건, 판정이 같습니다."]


def test_same_total_can_end_in_a_different_decision() -> None:
    a, board = _run("run-a", "r1")
    b = {**a, "request_id": "r2", "gates": {**a["gates"], "Q1": "NO"}, "decision": "REVISE"}

    table, notes = compare(a, b, board, board)

    assert (table["평가 결과"]["total"], table["평가 결과"]["decision"]) == ("같음", "다름")
    assert notes[0].startswith("같은 입력과 기록된 설정에 다른 응답")


@pytest.mark.parametrize(
    ("dispatch", "name"), [({"instructions_sha256": "1" * 64}, "instructions_sha256"), (None, None)]
)
def test_changed_or_unrecorded_settings_are_not_called_variance(
    dispatch: dict[str, str] | None, name: str | None
) -> None:
    a, board = _run("run-a", "r1")
    b = {
        **a,
        "request_id": "r2",
        "dispatch": {**a["dispatch"], **dispatch} if dispatch else None,
        "gates": {**a["gates"], "Q1": "UNKNOWN"},
        "decision": "HOLD",
    }

    _, notes = compare(a, b, board, board)

    assert "평가 편차로 볼 수 없습니다" in notes[0]
    assert (name or "model") in notes[0]


def test_without_board_files_content_is_unconfirmed_and_stale_total_is_reported() -> None:
    a, _ = _run("run-a", "r1")
    b = {**a, "total": 99}

    table, notes = compare(a, b)

    assert set(table["내용"].values()) == {"미확인"}
    assert notes[0].startswith("B:")


def test_cli_refuses_another_board_without_printing_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record, _ = _run("run-a", "r1")
    _, other = _run("run-b", "r2")
    record_file, board_file = tmp_path / "record.json", tmp_path / "board.json"
    record_file.write_text(json.dumps(record), encoding="utf-8")
    board_file.write_text(json.dumps(other), encoding="utf-8")

    assert main([str(record_file), str(record_file), "--board-a", str(board_file)]) == 1
    assert capsys.readouterr().err == "비교할 수 없습니다: ValueError\n"


def test_cli_rejects_an_edited_body_that_keeps_the_old_hash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    record, saved = _run("run-a", "r1")
    saved["storyboard"]["title"] = "SECRET-TITLE"
    record_file, board_file = tmp_path / "record.json", tmp_path / "board.json"
    record_file.write_text(json.dumps(record), encoding="utf-8")
    board_file.write_text(json.dumps(saved), encoding="utf-8")

    assert main([str(record_file), str(record_file), "--board-a", str(board_file)]) == 1
    out, err = capsys.readouterr()
    assert (out, err) == ("", "비교할 수 없습니다: ValueError\n")


def test_board_of_another_version_is_refused() -> None:
    record, board = _run("run-a", "r1")

    with pytest.raises(ValueError):
        compare({**record, "version": 2}, record, board)


@pytest.mark.parametrize(
    "change",
    [{"total": 99}, {"input_sha256": "1" * 64}, {"til_version": "TIL-CACHE-001@2"}],
)
def test_same_request_with_different_records_is_not_reuse(change: dict[str, Any]) -> None:
    a, board = _run("run-a", "r1")

    _, notes = compare(a, {**a, **change}, board, board)

    assert notes[-1].startswith("같은 요청 ID인데 기록이 서로 다릅니다")
    assert next(iter(change)) in notes[-1]


def test_same_request_with_same_records_is_reuse_without_a_call_count() -> None:
    a, board = _run("run-a", "r1")

    _, notes = compare(a, a, board, board)

    assert notes == ["같은 요청의 저장 결과입니다. 모델 호출 횟수는 이 기록으로 알 수 없습니다."]


@pytest.mark.parametrize("name", ["areas", "gates", "total", "fact_reversal"])
@pytest.mark.parametrize("request_id", ["r1", "r2"])
def test_missing_result_is_reported_instead_of_crashing(name: str, request_id: str) -> None:
    a, board = _run("run-a", "r1")
    b = {key: value for key, value in a.items() if key != name}

    table, notes = compare(a, {**b, "request_id": request_id}, board, board)

    assert table["평가 결과"][name] == "미확인"
    assert notes[0] == f"B: 평가 결과에 빠진 칸이 있습니다: {name}"
    assert "저장 결과입니다" not in notes[-1]


@pytest.mark.parametrize(
    "change",
    [{"content_sha256": "1" * 64}, {"til_version": "TIL-CACHE-001@2"}, {"run_id": "run-b"}],
)
@pytest.mark.parametrize("decision", ["PASS", "REVISE"])
def test_same_input_hash_with_another_basis_is_a_record_conflict(
    change: dict[str, str], decision: str
) -> None:
    a, _ = _run("run-a", "r1")
    b = {**a, **change, "request_id": "r2", "decision": decision}

    _, notes = compare(a, b)

    assert notes[-1].startswith("입력 해시는 같은데 근거 칸이 다릅니다")
    assert next(iter(change)) in notes[-1]


def test_another_til_under_the_same_input_hash_is_a_record_conflict() -> None:
    a, board = _run("run-a", "r1")
    other = {**board, "til": {"ref": "TIL-CACHE-001@2"}}

    _, notes = compare(a, {**a, "request_id": "r2", "evaluation_id": "ev-r2"}, board, other)

    assert notes[-1].startswith("입력 해시는 같은데 근거 칸이 다릅니다")
    assert notes[-1].endswith("확인하세요: 채택 TIL")


def test_unconfirmed_basis_is_not_reported_as_a_conflict_or_variance() -> None:
    a, _ = _run("run-a", "r1")
    b = {key: value for key, value in a.items() if key != "content_sha256"}

    _, notes = compare(a, {**b, "request_id": "r2", "decision": "REVISE"})

    assert "평가 편차로 볼 수 없습니다" in notes[-1]
    assert notes[-1].endswith("content_sha256")
    assert "근거 칸이 다릅니다" not in notes[-1]

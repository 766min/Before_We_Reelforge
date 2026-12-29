"""콘티의 버전과 평가를 DB에 저장한다. 시험용 DB는 CI에만 있다."""

import json
import os
import re
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError
from ports.prompt import Prompt
from ports.storyboards import EvaluationDispatch, StoredStoryboard, StoryboardStore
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
    Result,
    evaluate,
)
from reelforge.graph import aggregate
from reelforge.state import State
from reelforge.storyboard_evaluator import StoryboardEvaluator
from reelforge.storyboard_node import MASTER, AdoptedTil, FoundBody, StoryboardNode
from reelforge.storyboard_selection import StoryboardSelection
from reelforge.til_pipeline import ModelBinding
from storyboard.pilot import PilotInput, Storyboard, to_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
STORE: StoryboardStore = storyboards  # 어댑터가 포트의 약속과 어긋나면 mypy가 알린다
TIL = DocumentRef(document_id="TIL-DOC-001", version=1)
TIL_2 = DocumentRef(document_id="TIL-DOC-001", version=2)
_DOC = Path(__file__).parents[2] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT = (
    text.replace("til-docker-volume@1", TIL.key)
    for text in re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)[:2]
)
SOURCE = PilotInput.model_validate_json(_INPUT)
FACTS = [source.ref for source in SOURCE.sources]
GATES = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")
AREAS = {"facts": 35, "flow": 25, "visual": 20, "persona": 10, "common": 10}


@pytest.fixture
def run(made_runs: list[str]) -> Iterator[str]:
    """시험마다 다른 실행 ID. 콘티, 파일, 평가 ID의 앞에도 붙인다."""
    migrate.run()
    name = "run-" + os.urandom(4).hex()
    made_runs.append(name)
    run_records.set_status(name, "DRAFT")
    yield name
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )


@pytest.fixture
def no_db(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse() -> None:
        pytest.fail("DB에 연결했다")

    monkeypatch.setattr(storyboards, "connect", refuse)


def board(run: str, version: int = 1, title: str = "제목", speaker: str = "doldori") -> Any:
    raw = json.loads(_OUTPUT) | {"title": title}
    return to_saved(
        Storyboard.model_validate(raw),
        candidate_id=f"{run}-{speaker}",
        version=version,
        speaker_id=speaker,
        persona_version=f"{speaker}@1",
    )


def reserve(saved: dict[str, Any], run: str, **change: Any) -> StoredStoryboard:
    options: dict[str, Any] = {
        "til": TIL,
        "facts": FACTS,
        "technical_retry_count": 0,
        "after_evaluation": False,
    }
    return STORE.reserve(saved, run_id=run, **(options | change))


def counts(candidate_id: str) -> tuple[Any, ...] | None:
    """(수정 횟수, 재시도 횟수)"""
    with connect() as conn:
        return conn.execute(
            "select revision_count, technical_retry_count from storyboard_candidates"
            " where candidate_id = %s",
            (candidate_id,),
        ).fetchone()


def store(saved: dict[str, Any], run: str) -> str:
    """Drive 저장까지 끝난 콘티로 만들고 콘티 ID를 돌려준다."""
    row = reserve(saved, run)
    STORE.mark_stored(row.candidate_id, row.version, f"{run}-{row.version}")
    return row.candidate_id


def packet_for(
    saved: dict[str, Any], run: str, request_id: str, *, til_version: str = TIL.key
) -> IndependentInput:
    source = SOURCE.model_copy(
        update={
            "sources": [
                item.model_copy(update={"ref": item.ref.replace(TIL.key, til_version)})
                for item in SOURCE.sources
            ]
        }
    )
    target = StoryboardIdentity(
        run,
        saved["candidate_id"],
        saved["version"],
        til_version,
        saved["persona_version"],
        saved["template_version"],
        "v2",
        "p1",
    )
    return IndependentInput(target, source, saved, author="writer", request_id=request_id)


def judge(packet: IndependentInput, evaluation_id: str, **change: Any) -> Result:
    """실제 평가 코드로 만든 결과. 근거로 TIL의 사실 하나와 콘티의 제목을 쓴다."""
    target, data = packet.target, packet.payload()
    fact = data["context"]["sources"][0]
    report = EvaluationFindings(
        PersonaEvent(target, evaluation_id, "judge", packet.request),
        (
            Evidence(target, fact["ref"], fact["text"]),
            Observation(target, "board:title", data["storyboard"]["title"]),
        ),
        (
            Finding(
                "F1",
                FindingLocation("title"),
                "FACT_ERROR",
                "high",
                "제목이 근거와 다르다",
                "근거대로 쓴다",
                (fact["ref"], "board:title"),
            ),
        ),
        (ImprovementRequest("R1", "F1", "제목을 고친다", True),),
    )
    scores: dict[str, Any] = {
        "areas": tuple(AREAS.items()),
        "gates": GATES,
        "evidence_points": 10,
        "fabricated_experience": False,
        "fact_reversal": False,
    }
    return evaluate(packet, report, expected=packet.request, **(scores | change))


# ---- DB에 연결하기 전 ----


@pytest.mark.parametrize(
    "change",
    [
        {"title": "비밀 제목"},  # 해시를 계산한 뒤에 바뀌었다
        {"version": 0},
        {"scenes": board("run")["scenes"][:-1]},
    ],
)
def test_broken_storyboard_is_refused_without_showing_it(change: dict[str, Any]) -> None:
    with pytest.raises(FatalError, match="형식이나 해시") as caught:
        reserve(board("run") | change, "run")
    assert "비밀" not in str(caught.value)


@pytest.mark.parametrize(
    "change",
    [
        {"til": TIL_2},
        {"til": DocumentRef(document_id="TIL-DOC-002", version=1)},
        {"facts": FACTS[1:]},  # 콘티가 쓴 1번이 실제 목록에 없다
        {"facts": [*FACTS, f"{TIL.key}#0"]},
        {"facts": [*FACTS, TIL.key]},
        {"technical_retry_count": -1},
        {"technical_retry_count": True},
    ],
)
def test_wrong_request_is_refused_before_the_database(change: dict[str, Any], no_db: None) -> None:
    with pytest.raises(FatalError, match="사실 목록|재시도 횟수"):
        reserve(board("run"), "run", **change)


@pytest.mark.parametrize("ref", [f"{TIL.key}#99", f"{TIL.key}#abc", TIL.key, f"{TIL_2.key}#1"])
def test_unknown_fact_is_refused_before_the_database(ref: str, no_db: None) -> None:
    """해시까지 올바르게 계산한 콘티라도 TIL에 없는 사실을 가리키면 등록하지 않는다."""
    raw = json.loads(_OUTPUT)
    raw["scenes"][0]["evidence_refs"] = [ref]
    saved = to_saved(
        Storyboard.model_validate(raw),
        candidate_id="run-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    with pytest.raises(FatalError, match="목록에 없는 근거"):
        reserve(saved, "run")


@pytest.mark.parametrize("run_id", ["", "run 1"])
def test_wrong_run_id_is_refused(run_id: str) -> None:
    with pytest.raises(FatalError, match="실행 ID"):
        reserve(board("run"), run_id)


# ---- 콘티 ----


@needs_db
def test_saved_storyboard_is_found_again(run: str) -> None:
    saved = board(run)
    key = (saved["candidate_id"], 1)
    assert STORE.read(*key) is None
    reserved = StoredStoryboard(*key, saved["content_sha256"], "RESERVED", None, TIL.key, "UNKNOWN")
    assert reserve(saved, run) == reserved
    assert STORE.read(*key) == reserved
    STORE.mark_stored(*key, f"{run}-file")
    stored = replace(reserved, status="STORED", drive_file_id=f"{run}-file")
    assert STORE.read(*key) == stored
    # 저장까지 끝난 뒤 다시 불러도 처음으로 되돌아가지 않는다
    assert reserve(saved, run) == stored


@needs_db
def test_new_version_keeps_the_old_one(run: str) -> None:
    first = reserve(board(run), run)
    second = reserve(board(run, 2, "고친 제목"), run)
    assert STORE.read(first.candidate_id, 1) == first
    assert STORE.read(first.candidate_id, 2) == second
    assert first.content_sha256 != second.content_sha256


@needs_db
def test_last_version_counts_what_is_not_stored_yet(run: str) -> None:
    candidate_id = f"{run}-doldori"
    assert STORE.last_version(candidate_id) == 0
    for version in (1, 2):
        reserve(board(run, version), run)
        assert STORE.last_version(candidate_id) == version
    assert STORE.last_version(f"{run}-ieum") == 0


@needs_db
def test_same_version_with_other_content_is_refused(run: str) -> None:
    first = reserve(board(run), run)
    with pytest.raises(FatalError, match="다른 콘티가 등록"):
        reserve(board(run, title="다른 제목"), run)
    assert STORE.read(first.candidate_id, 1) == first


@needs_db
def test_same_content_from_another_til_is_refused(run: str) -> None:
    """콘티 해시에는 TIL 버전이 없어 따로 비교한다. 근거를 적지 않은 콘티로 확인한다."""
    raw = json.loads(_OUTPUT)
    for scene in raw["scenes"]:
        scene["evidence_refs"] = []
    saved = to_saved(
        Storyboard.model_validate(raw),
        candidate_id=f"{run}-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    reserve(saved, run)
    with pytest.raises(FatalError, match="다른 콘티가 등록"):
        reserve(saved, run, til=TIL_2, facts=[TIL_2.fact(1)])


@needs_db
@pytest.mark.parametrize("version", [2, 3])
def test_version_is_not_skipped(run: str, version: int) -> None:
    if version == 3:
        reserve(board(run), run)
    with pytest.raises(FatalError, match=f"다음 버전은 {version - 1}이어야"):
        reserve(board(run, version), run)
    # 거절되면 후보 행도 남지 않는다
    assert (counts(f"{run}-doldori") is None) == (version == 2)


@needs_db
def test_candidate_belongs_to_one_run_and_speaker(run: str) -> None:
    reserve(board(run), run)
    with pytest.raises(FatalError, match="다른 실행이나 화자"):
        reserve(board(run), f"{run}-other")
    other = to_saved(
        Storyboard.model_validate_json(_OUTPUT),
        candidate_id=f"{run}-doldori",
        version=2,
        speaker_id="ieum",
        persona_version="ieum@1",
    )
    with pytest.raises(FatalError, match="다른 실행이나 화자"):
        reserve(other, run)


@needs_db
def test_counts_only_new_versions(run: str) -> None:
    candidate_id = f"{run}-doldori"
    reserve(board(run), run, technical_retry_count=2)
    reserve(board(run, 2), run, technical_retry_count=1, after_evaluation=True)
    assert counts(candidate_id) == (1, 3)
    # 같은 콘티를 다시 저장하거나 사람이 요청해 고치면 수정 횟수가 그대로다
    reserve(board(run, 2), run, technical_retry_count=1, after_evaluation=True)
    reserve(board(run, 3), run)
    assert counts(candidate_id) == (1, 3)


@needs_db
def test_master_revision_is_not_counted_here(run: str) -> None:
    reserve(board(run, speaker="master"), run)
    reserve(board(run, 2, speaker="master"), run, after_evaluation=True)
    assert counts(f"{run}-master") == (0, 0)


@needs_db
@pytest.mark.parametrize("version", [1, 2])
def test_same_storyboard_at_once_is_saved_once(
    run: str, version: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    if version == 2:
        reserve(board(run), run)
    last = storyboards._last

    def slow(*args: Any) -> int:  # 확인과 저장 사이를 벌려 항상 겹치게 한다
        found = last(*args)
        time.sleep(0.2)
        return found

    monkeypatch.setattr(storyboards, "_last", slow)
    saved = board(run, version)
    with ThreadPoolExecutor(8) as pool:
        rows = list(pool.map(lambda _: reserve(saved, run, technical_retry_count=1), range(8)))
    assert len(set(rows)) == 1
    assert counts(f"{run}-doldori") == (0, 1)


@needs_db
@pytest.mark.parametrize("version", [1, 2])
def test_different_storyboards_at_once_never_share_a_version(run: str, version: int) -> None:
    if version == 2:
        reserve(board(run), run)

    def save(number: int) -> bool:
        try:
            reserve(board(run, version, f"제목 {number}"), run)
        except FatalError:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(save, range(8))) == 1
    assert STORE.last_version(f"{run}-doldori") == version


@needs_db
def test_stored_file_is_not_replaced_or_shared(run: str) -> None:
    candidate_id = reserve(board(run), run).candidate_id
    reserve(board(run, 2), run)
    for _ in range(2):  # 응답을 받지 못해 다시 불러도 된다
        STORE.mark_stored(candidate_id, 1, f"{run}-file")
    for version, file_id, reason in (
        (1, f"{run}-new", "다른 파일로 저장한"),
        (2, f"{run}-file", "이미 쓴 Drive 파일"),
        (3, f"{run}-3", "등록하지 않았거나"),
        (2, "", "파일 ID를 확인"),
    ):
        with pytest.raises(FatalError, match=reason):
            STORE.mark_stored(candidate_id, version, file_id)
    first, second = (STORE.read(candidate_id, version) for version in (1, 2))
    assert first and first.drive_file_id == f"{run}-file"
    assert second and second.status == "RESERVED"


@needs_db
def test_block_is_kept_without_an_evaluation(run: str) -> None:
    first = reserve(board(run), run)
    second = reserve(board(run, 2), run)
    for _ in range(2):
        STORE.block(first.candidate_id, 1)
    STORE.mark_stored(first.candidate_id, 1, f"{run}-file")
    blocked = replace(first, status="STORED", drive_file_id=f"{run}-file", release="BLOCK")
    # 다시 등록해도 차단이 풀리지 않고 다른 버전은 그대로다
    assert reserve(board(run), run) == blocked
    assert STORE.read(first.candidate_id, 2) == second
    assert STORE.latest_evaluation(first.candidate_id, 1) is None
    with pytest.raises(FatalError, match="등록하지 않은"):
        STORE.block(first.candidate_id, 3)


# ---- 평가 ----


@needs_db
@pytest.mark.parametrize(
    ("change", "decision"),
    [
        ({}, "PASS"),
        ({"gates": GATES | {"Q1": "UNKNOWN"}}, "HOLD"),
        ({"areas": tuple((AREAS | {"flow": 0}).items())}, "REVISE"),
        ({"fact_reversal": True}, "EXCLUDE"),
        ({"fabricated_experience": True}, "EXCLUDE"),
    ],
)
def test_every_decision_keeps_score_and_reasons(
    run: str, change: dict[str, Any], decision: str
) -> None:
    saved = board(run)
    candidate_id = store(saved, run)
    packet = packet_for(saved, run, f"{run}-r")
    STORE.request_evaluation(packet)
    result = judge(packet, f"{run}-e", **change)
    stored = STORE.save_evaluation(result)
    assert STORE.latest_evaluation(candidate_id, 1) == stored
    assert (stored.evaluation_id, stored.request_id) == (f"{run}-e", f"{run}-r")
    assert (stored.decision, stored.total) == (decision, result.score.total)
    assert stored.areas == dict(result.areas)
    assert stored.gates == dict(result.gates)
    assert (stored.fabricated_experience, stored.fact_reversal) == (
        change.get("fabricated_experience", False),
        change.get("fact_reversal", False),
    )
    assert (stored.evaluator, stored.rubric_version, stored.evidence_points) == ("judge", "v2", 10)
    finding = stored.findings[0]
    assert finding["description"] == "제목이 근거와 다르다"
    assert finding["location"] == {"field": "title", "scene_id": None}
    assert finding["evidence_refs"] == [f"{TIL.key}#1"]
    assert finding["board_refs"] == ["board:title"]
    assert SOURCE.sources[0].text not in json.dumps(stored.findings, ensure_ascii=False)
    assert stored.requests[0]["instruction"] == "제목을 고친다"


@needs_db
def test_older_evaluation_is_still_found_by_id(run: str) -> None:
    """A를 보고 고른 뒤 B로 다시 평가해도 고를 때 본 점수와 판정을 확인한다."""
    saved = board(run)
    candidate_id = store(saved, run)
    old, new = (packet_for(saved, run, f"{run}-{name}") for name in ("ra", "rb"))
    STORE.request_evaluation(old)
    first = STORE.save_evaluation(judge(old, f"{run}-a"))
    STORE.request_evaluation(new)
    second = STORE.save_evaluation(judge(new, f"{run}-b", fact_reversal=True))
    assert (first.decision, second.decision) == ("PASS", "EXCLUDE")
    assert STORE.latest_evaluation(candidate_id, 1) == second
    assert STORE.read_evaluation(f"{run}-a") == first
    assert STORE.read_evaluation(f"{run}-b") == second
    assert STORE.read_evaluation(f"{run}-c") is None


@needs_db
@pytest.mark.parametrize(
    ("change", "decision"),
    [({"gates": GATES | {"Q1": "UNKNOWN"}}, "HOLD"), ({"fact_reversal": True}, "EXCLUDE")],
)
def test_late_pass_never_becomes_the_latest(
    run: str, change: dict[str, Any], decision: str
) -> None:
    saved = board(run)
    candidate_id = store(saved, run)
    old, new = (packet_for(saved, run, f"{run}-{name}") for name in ("ra", "rb"))
    for packet in (old, new, old):  # 예전 요청을 다시 등록해도 순서는 그대로다
        STORE.request_evaluation(packet)
    latest = STORE.save_evaluation(judge(new, f"{run}-b", **change))
    late = STORE.save_evaluation(judge(old, f"{run}-a"))
    assert (late.decision, latest.decision) == ("PASS", decision)
    assert STORE.latest_evaluation(candidate_id, 1) == latest
    assert STORE.read_evaluation(f"{run}-a") == late


@needs_db
def test_waiting_for_a_new_result_hides_the_old_one(run: str) -> None:
    saved = board(run)
    candidate_id = store(saved, run)
    assert STORE.latest_evaluation(candidate_id, 1) is None
    old, new = (packet_for(saved, run, f"{run}-{name}") for name in ("ra", "rb"))
    STORE.request_evaluation(old)
    STORE.request_evaluation(new)
    first = STORE.save_evaluation(judge(old, f"{run}-a"))
    assert STORE.latest_evaluation(candidate_id, 1) is None
    assert STORE.read_evaluation(f"{run}-a") == first


@needs_db
def test_e01_resumes_pending_and_completed_requests_for_the_same_dispatch(run: str) -> None:
    saved = board(run)
    candidate = store(saved, run)
    dispatch = EvaluationDispatch(f"{candidate}@1", "judge", "openai", "evaluation", "a" * 64)
    first, restarted = (
        packet_for(saved, run, f"{run}-{suffix}") for suffix in ("first", "restart")
    )

    assert storyboards.begin_evaluation(first, dispatch) == (first.request, None)
    assert storyboards.begin_evaluation(restarted, dispatch) == (first.request, None)
    assert STORE.latest_evaluation(candidate, 1) is None
    result = STORE.save_evaluation(judge(first, f"{run}-evaluation"))
    assert storyboards.begin_evaluation(restarted, dispatch) == (first.request, result)
    assert STORE.latest_evaluation(candidate, 1) == result


@needs_db
def test_e01_board_observation_reaches_p05_revision_and_the_next_evaluation(
    run: str, tmp_path: Path
) -> None:
    saved = board(run, speaker="master")
    candidate = store(saved, run)
    draft_id = f"{run}-1"
    bodies = {draft_id: saved}
    til = AdoptedTil(
        TIL, "a" * 64, SOURCE.topic, SOURCE.answer, SOURCE.visual_requirement, tuple(SOURCE.sources)
    )
    state = cast(
        State,
        {
            "run_id": run,
            "phase": "MASTER",
            "til_adoption": "ADOPTED",
            "normalized_ref": TIL.key,
            "til_sha256": til.sha256,
            "master_revision_count": 1,
            "expected": [f"{candidate}@1"],
            "candidates": {f"{candidate}@1": draft_id},
        },
    )

    class JudgeModel:
        def generate(self, prompt: str) -> str:
            body = json.loads(prompt.split("\n\n## 입력\n\n", 1)[1])["storyboard"]
            revised = body["version"] == 2
            return json.dumps(
                {
                    "areas": AREAS if revised else AREAS | {"flow": 10, "visual": 10},
                    "gates": GATES,
                    "evidence_points": 10,
                    "fabricated_experience": False,
                    "fact_reversal": False,
                    "evidence": [] if revised else [{"ref": "board:title", "text": body["title"]}],
                    "findings": []
                    if revised
                    else [
                        {
                            "scene_id": None,
                            "field": "title",
                            "error_type": "CLARITY",
                            "severity": "high",
                            "description": "제목의 대상을 구체적으로 적으세요.",
                            "suggestion": "볼륨을 제목에 넣으세요.",
                            "evidence_refs": ["board:title"],
                        }
                    ],
                }
            )

    class WriterModel:
        def generate(self, prompt: str) -> str:
            revision = json.loads(prompt.split("\n\n## 입력\n\n", 1)[1])["revision"]
            assert revision["feedback"] == [
                {
                    "location": "title",
                    "detail": "제목의 대상을 구체적으로 적으세요.\n볼륨을 제목에 넣으세요.",
                    "evidence_refs": [],
                }
            ]
            return json.dumps(json.loads(_OUTPUT) | {"title": "남아 있는 볼륨 확인하기"})

    def find_body(row: StoredStoryboard) -> FoundBody | None:
        file = row.drive_file_id
        return FoundBody(file, bodies[file]) if file is not None and file in bodies else None

    def save_body(body: dict[str, Any]) -> str:
        new_file = f"{run}-{body['version']}"
        bodies[new_file] = body
        return new_file

    evaluator = StoryboardEvaluator(
        model=ModelBinding(JudgeModel(), "judge", "openai", "review"),
        approved_destinations=frozenset({("openai", "review")}),
        load_til=lambda _: til,
        find_body=find_body,
        author_for=lambda *_: "writer",
        confirm_til_sharing=lambda *_: True,
    )
    selection = StoryboardSelection(expected_rubric="v2", expected_policy="p1")
    assessed = cast(State, state | evaluator(state))
    result = STORE.latest_evaluation(candidate, 1)
    assert result is not None and result.decision == "REVISE"
    assert result.findings[0]["board_refs"] == ["board:title"]
    assert result.findings[0]["evidence_refs"] == []
    e02 = aggregate(assessed, selection.judge, selection.can_override)
    assert e02["next_action"] == "REVISE_MASTER"
    writer = StoryboardNode(
        MASTER,
        lambda _: til,
        STORE,
        tmp_path / "storyboard",
        save_body,
        find_body,
        lambda _: Prompt("fake", "1", "Write a revision.", "fixture"),
        WriterModel(),
        lambda *_, **__: True,
    )
    before_revision = cast(State, assessed | e02)
    revised = cast(State, before_revision | writer(before_revision))
    next_rows = evaluator(revised)["results"]
    newer = STORE.latest_evaluation(candidate, 2)
    assert newer is not None and newer.decision == "PASS"
    assert next_rows[f"{candidate}@2"]["evaluation_id"] == newer.evaluation_id


@needs_db
@pytest.mark.parametrize("changed", ["key", "instructions_sha256", "model", "project"])
def test_e01_dispatch_changes_create_a_new_latest_request(run: str, changed: str) -> None:
    saved = board(run)
    candidate = store(saved, run)
    dispatch = EvaluationDispatch(f"{candidate}@1", "judge", "openai", "evaluation", "a" * 64)
    changes = {
        "key": f"{candidate}@1:H01",
        "instructions_sha256": "b" * 64,
        "model": "different-judge",
        "project": "other-project",
    }
    first = packet_for(saved, run, f"{run}-first")
    storyboards.begin_evaluation(first, dispatch)
    result = STORE.save_evaluation(judge(first, f"{run}-evaluation"))
    second = packet_for(saved, run, f"{run}-second")
    assert storyboards.begin_evaluation(
        second, replace(dispatch, **{changed: changes[changed]})
    ) == (second.request, None)
    assert STORE.latest_evaluation(candidate, 1) is None
    assert STORE.read_evaluation(result.evaluation_id) == result

    older = packet_for(saved, run, f"{run}-later")
    if changed == "key":
        with pytest.raises(ManualRequiredError, match="새로 맡긴"):
            storyboards.begin_evaluation(older, dispatch)
    else:
        assert storyboards.begin_evaluation(older, dispatch) == (older.request, None)


@needs_db
def test_one_request_has_one_result(run: str) -> None:
    saved = board(run)
    candidate_id = store(saved, run)
    packet, other = (packet_for(saved, run, f"{run}-{name}") for name in ("r1", "r2"))
    STORE.request_evaluation(packet)
    first = STORE.save_evaluation(judge(packet, f"{run}-e"))
    assert STORE.save_evaluation(judge(packet, f"{run}-e")) == first
    for result in (
        judge(packet, f"{run}-e", fact_reversal=True),
        judge(packet, f"{run}-new"),
    ):
        with pytest.raises(FatalError, match="다른 결과"):
            STORE.save_evaluation(result)
    assert STORE.latest_evaluation(candidate_id, 1) == first
    STORE.request_evaluation(other)
    with pytest.raises(FatalError, match="다른 결과"):
        STORE.save_evaluation(judge(other, f"{run}-e"))


@needs_db
def test_result_must_answer_a_registered_request(run: str) -> None:
    saved = board(run)
    candidate_id = store(saved, run)
    packet = packet_for(saved, run, f"{run}-r")
    with pytest.raises(FatalError, match="등록한 요청"):
        STORE.save_evaluation(judge(packet, f"{run}-e"))
    STORE.request_evaluation(packet)
    changed = replace(packet.target, rubric_version="v3")
    other = IndependentInput(changed, SOURCE, saved, author="writer", request_id=f"{run}-r")
    with pytest.raises(FatalError, match="등록한 요청"):
        STORE.save_evaluation(judge(other, f"{run}-e"))
    with pytest.raises(FatalError, match="같은 요청 ID"):
        STORE.request_evaluation(other)
    assert STORE.latest_evaluation(candidate_id, 1) is None


@needs_db
def test_result_must_match_the_saved_storyboard(run: str) -> None:
    """요청 ID와 입력 해시가 맞아도 결과에 적힌 값이 등록한 콘티와 다르면 저장하지 않는다."""
    saved = board(run)
    candidate_id = store(saved, run)
    store(board(run, 2), run)
    packet = packet_for(saved, run, f"{run}-r")
    STORE.request_evaluation(packet)
    right = judge(packet, f"{run}-e")

    def aimed_at(**change: Any) -> Result:
        event = replace(right.report.event, target=replace(packet.target, **change))
        return replace(right, report=EvaluationFindings(event, ()))

    asked = replace(packet.request, content_sha256="0" * 64)
    event = PersonaEvent(packet.target, f"{run}-e", "judge", asked)
    other = replace(right, report=replace(right.report, event=event))
    # 대상은 같고 평가에 넘긴 입력만 다르다
    rewritten = IndependentInput(
        packet.target, SOURCE, saved, author="other", request_id=f"{run}-r"
    )
    for wrong in (
        replace(right, content_sha256="0" * 64),
        other,
        replace(other, content_sha256="0" * 64),
        judge(rewritten, f"{run}-e"),
        aimed_at(run_id=f"{run}-other"),
        aimed_at(til_version=TIL_2.key),
        aimed_at(version=2),
        aimed_at(candidate_id=f"{run}-ieum"),
        aimed_at(persona_version="doldori@2"),
        aimed_at(template_version="v0"),
        aimed_at(rubric_version="v3"),
        aimed_at(selection_policy_version="p2"),
    ):
        with pytest.raises(FatalError, match="등록한 요청"):
            STORE.save_evaluation(wrong)
    assert STORE.read_evaluation(f"{run}-e") is None
    assert STORE.latest_evaluation(candidate_id, 1) is None
    STORE.save_evaluation(right)


@needs_db
def test_blocked_storyboard_is_not_sent_but_keeps_its_result(run: str) -> None:
    saved = board(run)
    candidate_id = store(saved, run)
    sent, unsent = (packet_for(saved, run, f"{run}-{name}") for name in ("r1", "r2"))
    STORE.request_evaluation(sent)
    STORE.block(candidate_id, 1)
    for packet in (sent, unsent):  # 다시 보내는 것도 막는다
        with pytest.raises(FatalError, match="공유가 금지된"):
            STORE.request_evaluation(packet)
    late = STORE.save_evaluation(judge(sent, f"{run}-e"))
    assert STORE.latest_evaluation(candidate_id, 1) == late


@needs_db
def test_only_the_stored_storyboard_is_evaluated(run: str) -> None:
    raw = json.loads(_OUTPUT)
    for scene in raw["scenes"]:
        scene["evidence_refs"] = []  # 콘티 해시는 같고 TIL만 다른 평가를 만들 수 있다

    def make(title: str = "제목", version: int = 1) -> dict[str, Any]:
        return to_saved(
            Storyboard.model_validate(raw | {"title": title}),
            candidate_id=f"{run}-doldori",
            version=version,
            speaker_id="doldori",
            persona_version="doldori@1",
        )

    def refused(packet: IndependentInput) -> None:
        with pytest.raises(FatalError, match="평가할 콘티가 다릅니다"):
            STORE.request_evaluation(packet)

    right = packet_for(make(), run, f"{run}-r")
    refused(right)  # 등록하지 않았다
    reserve(make(), run)
    refused(right)  # Drive에 저장하지 않았다
    STORE.mark_stored(f"{run}-doldori", 1, f"{run}-1")
    refused(packet_for(make("다른 제목"), run, f"{run}-r"))
    refused(packet_for(make(), f"{run}-other", f"{run}-r"))
    refused(packet_for(make(), run, f"{run}-r", til_version=TIL_2.key))
    refused(packet_for(make(version=2), run, f"{run}-r"))
    STORE.request_evaluation(right)


@needs_db
def test_failed_registration_leaves_nothing(run: str, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object) -> None:
        raise FatalError("중간에 멈춤")

    with monkeypatch.context() as patch:
        patch.setattr(storyboards, "_last", fail)
        with pytest.raises(FatalError, match="중간에 멈춤"):
            reserve(board(run), run)
    assert counts(f"{run}-doldori") is None
    assert reserve(board(run), run).version == 1

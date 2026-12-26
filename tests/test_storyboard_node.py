"""진짜 그래프, 평가 코드, DB로 돌린다. AI와 Drive만 가짜다. 시험용 DB는 CI에만 있다."""

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import pytest
from test_graph import TIL_SHA256, Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import migrate, storyboards
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.prompt import Prompt
from ports.storyboards import StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation import (
    EvaluationFindings,
    Evidence,
    Finding,
    FindingLocation,
    StoryboardIdentity,
)
from reelforge.evaluation.domain import ImprovementRequest
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, evaluate
from reelforge.graph import Update
from reelforge.state import State
from reelforge.storyboard_node import AdoptedTil, StoryboardNode, _location
from storyboard.generate import MAX_CALLS, PERSONAS
from storyboard.pilot import Persona, PilotInput

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
SPEAKERS = ("doldori", "ieum", "third")
REF = DocumentRef(document_id="TIL-DOC-001", version=1)
_DOC = Path(__file__).parents[1] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, OUTPUT = (
    text.replace("til-docker-volume@1", REF.key)
    for text in re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)[:2]
)
SOURCE = PilotInput.model_validate_json(_INPUT)
TIL = AdoptedTil(
    REF,
    TIL_SHA256,
    SOURCE.topic,
    SOURCE.answer,
    SOURCE.visual_requirement,
    tuple(SOURCE.sources),
)
CONFLICT = json.dumps(
    {
        "status": "SOURCE_CONFLICT",
        "conflicts": [{"detail": "비밀 설명", "evidence_refs": [REF.fact(2), REF.fact(1)]}],
    }
)


def _persona(speaker_id: str) -> tuple[Persona, str]:
    return Persona(speaker_id=speaker_id, guide=f"{speaker_id} 지침"), f"{speaker_id}@1"


@pytest.fixture(autouse=True)
def three_speakers(monkeypatch: pytest.MonkeyPatch) -> None:
    """세 번째 일반 화자의 지침을 아직 받지 못해 가짜로 채운다. 재시도할 때 기다리지도 않는다."""
    monkeypatch.setitem(PERSONAS, "third", 1)
    monkeypatch.setattr("storyboard.generate.load_persona", _persona)
    monkeypatch.setattr("reelforge.storyboard_node.load_persona", _persona)
    monkeypatch.setattr("storyboard.generate.time.sleep", lambda _: None)


@pytest.fixture
def run_id() -> Iterator[str]:
    migrate.run()
    name = "run-" + os.urandom(4).hex()
    yield name
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )


class World:
    """P04가 부르는 바깥. 진짜 AI처럼 부를 때마다 다른 콘티를 쓴다."""

    def __init__(self, store: Any = storyboards) -> None:
        self.inputs: list[dict[str, Any]] = []
        self.checks: list[tuple[str, str, int]] = []
        self.replies: dict[str, list[str | Exception]] = {}  # 화자마다 먼저 낼 답
        self.bodies: dict[str, dict[str, Any]] = {}
        self.save_errors: dict[str, Exception] = {}  # 콘티@버전마다 한 번 낼 오류
        self.til = TIL
        self.loads = 0
        self.meet: Callable[[], object] = lambda: None
        self.node = StoryboardNode(
            speakers=SPEAKERS,
            load_til=self.load_til,
            store=store,
            save_body=self.save_body,
            load_body=lambda row: self.bodies[row.drive_file_id or ""],
            prompt=Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
            llm=self,
            may_send=self.may_send,
        )

    def load_til(self, s: State) -> AdoptedTil:
        self.loads += 1
        return self.til

    def may_send(self, text: str, *, purpose: str, target_id: str, version: int) -> bool:
        assert text.startswith("지침")
        self.checks.append((purpose, target_id, version))
        return True

    def generate(self, prompt: str) -> str:
        data = json.loads(prompt.partition("## 입력\n\n")[2])
        self.inputs.append(data)
        self.meet()
        speaker = data["persona"]["speaker_id"]
        if replies := self.replies.get(speaker):
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return json.dumps(json.loads(OUTPUT) | {"title": f"{speaker} {len(self.asked(speaker))}"})

    def save_body(self, storyboard: dict[str, Any]) -> str:
        key = f"{storyboard['candidate_id']}@{storyboard['version']}"
        if error := self.save_errors.pop(key, None):
            raise error
        self.bodies[f"file-{key}"] = storyboard
        return f"file-{key}"

    def asked(self, speaker: str) -> list[dict[str, Any]]:
        """이 화자의 콘티를 쓰려고 AI에 넘긴 입력."""
        return [data for data in self.inputs if data["persona"]["speaker_id"] == speaker]


def _evaluate(world: World, scores: dict[str, tuple[int, ...]], s: State) -> Update:
    """E01 대신, P04가 남긴 콘티를 진짜 평가 코드와 DB에 넘긴다. 점수는 버전 1부터 차례로 쓴다."""
    found = {}
    for key in s["expected"]:
        if key in s.get("results", {}):
            continue
        body = world.bodies[s["candidates"][key]]
        name, version = body["candidate_id"], body["version"]
        assert key == f"{name}@{version}"
        target = StoryboardIdentity(
            s["run_id"],
            name,
            version,
            REF.key,
            body["persona_version"],
            body["template_version"],
            "v2",
            "p1",
        )
        source = SOURCE.model_copy(update={"persona": _persona(body["speaker_id"])[0]})
        packet = IndependentInput(target, source, body, author="writer", request_id=f"req-{key}")
        storyboards.request_evaluation(packet)
        report = EvaluationFindings(
            PersonaEvent(target, f"ev-{key}", "judge", packet.request),
            (Evidence(target, TIL.facts[0].ref, TIL.facts[0].text),),
            (
                Finding(
                    "F1",
                    FindingLocation("narration", "s2"),
                    "FLOW",
                    "high",
                    f"{key} 문제",
                    "쉽게 쓴다",
                    (TIL.facts[0].ref,),
                ),
            ),
            (ImprovementRequest("R1", "F1", "두 문장으로 나눈다", True),),
        )
        left = total = scores[body["speaker_id"]][version - 1]
        areas = {}
        for area, limit in {"facts": 35, "flow": 25, "visual": 20, "persona": 10}.items():
            areas[area] = min(left, limit)
            left -= areas[area]
        gates = dict.fromkeys(
            "Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES"
        )
        result = evaluate(
            packet,
            report,
            tuple({**areas, "common": left}.items()),
            gates,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )
        storyboards.save_evaluation(result)
        found[key] = {
            "candidate_id": name,
            "revision": version,
            "score": total,
            "verdict": "SCORED",
            "evaluation_id": f"ev-{key}",
        }
    return {"results": found}


def start(
    world: World, run_id: str, *scores: tuple[int, ...], error: type[Exception] | None = None
) -> Run:
    by_speaker = dict(zip(SPEAKERS, scores, strict=True))
    run = Run(P04=world.node, E01=lambda s: _evaluate(world, by_speaker, s))
    first = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": "topic",
        "source_refs": ["source"],
    }
    if error is None:
        run.app.invoke(first, run.config)
    else:
        with pytest.raises(error):
            run.app.invoke(first, run.config)
    return run


def again(run: Run) -> Run:
    """runs.proceed처럼 멈춘 단계부터 다시 돌린다."""
    run.app.invoke(None, run.config)
    return run


def counts(run_id: str, column: str = "revision_count") -> list[int]:
    """화자마다 평가에서 걸려 고친 횟수나 AI를 다시 부른 횟수."""
    with connect() as conn:
        rows = conn.execute(
            "select speaker_id, revision_count, technical_retry_count from storyboard_candidates"
            " where run_id = %s",
            (run_id,),
        ).fetchall()
    found = {speaker: {"revision_count": a, "technical_retry_count": b} for speaker, a, b in rows}
    return [found[speaker][column] for speaker in SPEAKERS]


def found_in(key: str) -> list[dict[str, Any]]:
    """_evaluate가 남긴 문제를 AI에 넘길 때의 모양."""
    detail = f"{key} 문제\n쉽게 쓴다\n두 문장으로 나눈다"
    return [{"location": "s2.narration", "detail": detail, "evidence_refs": [REF.fact(1)]}]


# ---- 그래프에서 돌 때 ----


@needs_db
def test_three_speakers_write_from_the_same_til(run_id: str) -> None:
    world = World()
    run = start(world, run_id, (95,), (84,), (59,))
    keys = [f"{run_id}-{speaker}@1" for speaker in SPEAKERS]
    assert (run.state["phase"], run.state["expected"]) == ("GENERAL", keys)
    assert run.state["candidates"] == {key: f"file-{key}" for key in keys}
    assert run.state["selected_id"] == keys[0]
    for speaker in SPEAKERS:
        (data,) = world.asked(speaker)
        assert data["persona"] == _persona(speaker)[0].model_dump()
        assert (data["topic"], data["answer"]) == (TIL.question, TIL.answer)
        assert data["visual_requirement"] == TIL.visual_requirement
        assert data["sources"] == [fact.model_dump() for fact in TIL.facts]
        assert data["revision"] is None
        row = storyboards.read(f"{run_id}-{speaker}", 1)
        assert row and (row.status, row.til_version) == ("STORED", REF.key)
    assert world.checks == [("GENERATE_STORYBOARD", "TIL-DOC-001", 1)] * 3
    assert counts(run_id) == [0, 0, 0]


@needs_db
def test_only_the_failed_storyboard_is_revised(run_id: str) -> None:
    world = World()
    run = start(world, run_id, (82,), (70, 85), (55,))
    name = f"{run_id}-ieum"
    assert run.state["expected"] == [f"{run_id}-doldori@1", f"{name}@2", f"{run_id}-third@1"]
    # 이전 콘티의 참조가 사라지면 고르거나 다시 볼 수 없다
    assert run.state["candidates"].keys() == {*run.state["expected"], f"{name}@1"}
    assert run.state["selected_id"] == f"{name}@2"
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 2, 1]
    assert world.asked("ieum")[1]["revision"] == {
        "candidate_id": name,
        "previous_version": 1,
        "previous_storyboard": world.bodies[f"file-{name}@1"],
        "feedback": found_in(f"{name}@1"),
    }
    assert world.checks[-1] == ("REVISE_STORYBOARD", name, 1)
    assert world.loads == 2  # 다시 올 때도 채택과 공유를 확인한다
    assert counts(run_id) == [0, 1, 0]


@needs_db
def test_regenerated_storyboards_are_written_anew(run_id: str) -> None:
    """다시 생성한 콘티가 평가에서 걸리면 그때는 고친다."""
    world = World()
    run = start(world, run_id, (90, 70, 95), (90, 50), (50, 50))
    run.resume(run.answer(decision="regenerate"))
    assert [data["revision"] for speaker in SPEAKERS for data in world.asked(speaker)[:2]] == [
        None
    ] * 6
    name = f"{run_id}-doldori"
    assert run.state["expected"] == [f"{name}@3", f"{run_id}-ieum@2", f"{run_id}-third@2"]
    revision = world.asked("doldori")[2]["revision"]
    assert (revision["previous_version"], revision["feedback"]) == (2, found_in(f"{name}@2"))
    assert counts(run_id) == [1, 0, 0]


@needs_db
def test_admin_edit_uses_the_comment_and_is_not_counted(run_id: str) -> None:
    """관리자가 고치게 한 콘티가 평가에서 걸리면 그때는 평가의 고칠 점을 쓴다."""
    world = World()
    run = start(world, run_id, (95, 70, 90), (50,), (50,))
    run.resume(run.answer(decision="edit_conti", feedback="도입을 짧게"))
    name = f"{run_id}-doldori"
    asked = world.asked("doldori")
    assert len(asked) == 3
    assert asked[1]["revision"]["feedback"] == [
        {"location": "전체", "detail": "도입을 짧게", "evidence_refs": []}
    ]
    assert asked[2]["revision"]["feedback"] == found_in(f"{name}@2")
    assert run.state["selected_id"] == f"{name}@3"
    assert counts(run_id) == [1, 0, 0]


@needs_db
def test_admin_can_edit_the_storyboard_chosen_from_a_tie(run_id: str) -> None:
    world = World()
    run = start(world, run_id, (80, 90), (80,), (59,))
    name = f"{run_id}-doldori"
    run.resume(run.answer(decision="select", selected_id=f"{name}@1"))
    run.resume(run.answer(decision="edit_conti", feedback="도입을 짧게"))
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [2, 1, 1]
    assert world.asked("doldori")[1]["revision"]["feedback"] == [
        {"location": "전체", "detail": "도입을 짧게", "evidence_refs": []}
    ]
    assert run.state["selected_id"] == f"{name}@2"
    assert counts(run_id) == [0, 0, 0]


# ---- 멈췄다가 이어서 실행할 때 ----


@needs_db
def test_saved_storyboards_are_not_written_again(run_id: str) -> None:
    world = World()
    failed = RetryableError("AI 호출 실패")
    world.replies = {"ieum": [failed] * MAX_CALLS, "third": [failed]}
    run = start(world, run_id, (95,), (84,), (59,), error=RetryableError)
    assert "expected" not in run.state
    assert again(run).state["selected_id"] == f"{run_id}-doldori@1"
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, MAX_CALLS + 1, 2]
    assert counts(run_id, "technical_retry_count") == [0, 0, 1]
    assert run.state["candidates"].keys() == {f"{run_id}-{speaker}@1" for speaker in SPEAKERS}


@needs_db
def test_storyboard_lost_before_saving_gets_the_next_version(run_id: str) -> None:
    """등록만 하고 저장하지 못한 버전에는 다른 내용을 쓸 수 없다. 고친 횟수도 다시 세지 않는다."""
    world = World()
    world.save_errors = {
        f"{run_id}-ieum@1": RetryableError("저장 실패"),
        f"{run_id}-ieum@3": RetryableError("저장 실패"),
    }
    run = start(world, run_id, (82,), (0, 70, 0, 85), (55,), error=RetryableError)
    with pytest.raises(RetryableError):  # 두 번째 버전으로 다시 써서 평가받고, 고치다가 또 멈춘다
        again(run)
    assert again(run).state["selected_id"] == f"{run_id}-ieum@4"
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 4, 1]
    # 마지막으로 저장한 콘티를 고친다
    assert world.asked("ieum")[3]["revision"] == world.asked("ieum")[2]["revision"]
    assert world.asked("ieum")[3]["revision"]["previous_version"] == 2
    assert counts(run_id) == [0, 1, 0]


@needs_db
def test_storyboards_are_written_at_the_same_time(run_id: str) -> None:
    world = World()
    world.meet = Barrier(3, timeout=5).wait  # 셋이 함께 부르지 않으면 실패한다
    start(world, run_id, (95,), (84,), (59,))


@needs_db
@pytest.mark.parametrize(
    ("failure", "expected"),
    [(FatalError("AI 사용 한도를 다 썼습니다."), FatalError), (CONFLICT, ManualRequiredError)],
)
def test_retryable_error_does_not_hide_a_worse_one(
    run_id: str, failure: str | Exception, expected: type[Exception]
) -> None:
    world = World()
    world.replies = {"doldori": [RetryableError("AI 호출 실패")] * MAX_CALLS, "ieum": [failure]}
    run = start(world, run_id, (95,), (84,), (59,), error=expected)
    row = storyboards.read(f"{run_id}-third", 1)
    assert row and row.status == "STORED"
    assert run.status == ("FAILED" if expected is FatalError else "MANUAL_REQUIRED")


# ---- DB 없이 노드만 ----


class Store:
    """저장된 콘티 한 편과 그 평가. 여기에 없는 것을 부르면 실패한다."""

    def __init__(self, **change: Any) -> None:
        row = StoredStoryboard("run-1-ieum", 1, "f" * 64, "STORED", "file", REF.key, "UNKNOWN")
        self.row = replace(row, **change)
        self.evaluation: Any = SimpleNamespace(
            candidate_id="run-1-ieum", version=1, findings=[{}], requests=[]
        )

    def last_version(self, candidate_id: str) -> int:
        return self.row.version if candidate_id == self.row.candidate_id else 0

    def read(self, candidate_id: str, version: int) -> StoredStoryboard | None:
        return self.row if (candidate_id, version) == (self.row.candidate_id, 1) else None

    def read_evaluation(self, evaluation_id: str) -> Any:
        return self.evaluation


def state(**change: Any) -> Any:
    return {
        "run_id": "run-1",
        "normalized_ref": REF.key,
        "til_sha256": TIL_SHA256,
        **change,
    }


def revise_state(candidate_id: str = "run-1-ieum", revision: int = 1) -> Any:
    row = {"candidate_id": candidate_id, "revision": revision, "evaluation_id": "ev"}
    return state(
        expected=["key"], to_revise=["key"], next_action="FINISH_ORDINARY", results={"key": row}
    )


@pytest.mark.parametrize(
    ("til", "reason"),
    [
        (replace(TIL, ref=DocumentRef(document_id="TIL-DOC-001", version=2)), "채택한 정제본이"),
        (replace(TIL, sha256="b" * 64), "채택한 정제본이"),
        (replace(TIL, facts=TIL.facts[1:]), "사실 번호"),
        (replace(TIL, facts=TIL.facts[::-1]), "사실 번호"),
        (replace(TIL, facts=(*TIL.facts, TIL.facts[0])), "사실 번호"),
        (replace(TIL, facts=()), "빠진 자료.*sources"),
        (replace(TIL, answer=" "), "빠진 자료.*answer"),
    ],
)
def test_wrong_til_is_not_sent(til: AdoptedTil, reason: str) -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    world.til = til
    with pytest.raises(ManualRequiredError, match=reason):
        world.node(state())
    assert not world.inputs


def test_conflict_keeps_only_the_references() -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    world.replies = {speaker: [CONFLICT] for speaker in SPEAKERS}
    with pytest.raises(ManualRequiredError) as error:
        world.node(state())
    assert f"['{REF.fact(1)}', '{REF.fact(2)}']" in str(error.value)
    assert "비밀" not in str(error.value)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": "RESERVED", "drive_file_id": None}, "저장을 마치지"),
        ({"release": "BLOCK"}, "공유가 금지"),
        ({"til_version": "TIL-DOC-001@2"}, "다른 정제본"),
        ({"content_sha256": "0" * 64}, "내용이 바뀌었"),
        ({"version": 0}, "등록하지 않은"),
    ],
)
def test_wrong_previous_storyboard_is_not_sent(change: dict[str, Any], reason: str) -> None:
    world = World(Store(**change))
    world.bodies["file"] = {"content_sha256": "f" * 64}
    with pytest.raises(ManualRequiredError, match=reason):
        world.node(revise_state())
    assert not world.inputs


@pytest.mark.parametrize(
    "evaluation",
    [
        None,
        SimpleNamespace(candidate_id="run-1-doldori", version=1, findings=[{}]),
        SimpleNamespace(candidate_id="run-1-ieum", version=2, findings=[{}]),
        SimpleNamespace(candidate_id="run-1-ieum", version=1, findings=[]),
    ],
)
def test_revision_needs_the_findings_of_that_storyboard(evaluation: Any) -> None:
    store = Store()
    store.evaluation = evaluation
    world = World(store)
    world.bodies["file"] = {"content_sha256": "f" * 64}
    with pytest.raises(ManualRequiredError, match="평가 기록이 없습니다"):
        world.node(revise_state())
    assert not world.inputs


def test_error_does_not_show_the_storyboard_or_the_comment() -> None:
    world = World(Store())
    world.bodies["file"] = {"content_sha256": "f" * 64, "title": "비밀 제목"}
    edit: dict[str, Any] = {"decision": "edit_conti", "closed_selections": [{"selected_id": "key"}]}
    for feedback in ("비밀 의견", " "):
        with pytest.raises(ManualRequiredError, match="입력을 만들 수 없습니다") as error:
            world.node(revise_state() | edit | {"feedback": feedback})
        assert "비밀" not in str(error.value)
        assert error.value.__suppress_context__
    assert not world.inputs


@pytest.mark.parametrize("candidate_id", ["run-2-ieum", "run-1-master"])
def test_only_ordinary_storyboards_of_this_run_are_written(candidate_id: str) -> None:
    world = World(Store())
    with pytest.raises(ManualRequiredError, match="이 실행의 일반 콘티"):
        world.node(revise_state(candidate_id))


@pytest.mark.parametrize(
    "speakers",
    [
        ("doldori", "ieum"),
        ("doldori", "ieum", "ieum"),
        ("doldori", "ieum", "master"),
        ("doldori", "ieum", "unknown"),
    ],
)
def test_needs_three_registered_speakers(speakers: Any) -> None:
    with pytest.raises(FatalError, match="세 명"):
        replace(World().node, speakers=speakers)


@pytest.mark.parametrize(
    ("field", "scene_id", "place"),
    [("$", None, "전체"), ("title", None, "title"), ("visual.right", "s4", "s4.visual.right")],
)
def test_location_of_a_finding(field: str, scene_id: str | None, place: str) -> None:
    assert _location({"field": field, "scene_id": scene_id}) == place

"""진짜 그래프, 평가 코드, DB로 돌린다. AI와 Drive만 가짜다. 시험용 DB는 CI에만 있다."""

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from test_graph import TIL_SHA256, Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다
from test_runs import QUIET, first, on_db  # type: ignore[import-not-found]

from adapters import migrate, run_records, storyboards
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from common.private_folder import make_private_folder, others_allowed
from ports.prompt import Prompt
from ports.storyboards import StoredStoryboard
from ports.tracing import TraceScope, bind_run_trace
from reelforge import runs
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
from reelforge.graph import Update, run_status
from reelforge.state import State
from reelforge.storyboard_node import MASTER, AdoptedTil, FoundBody, StoryboardNode, _location
from storyboard.generate import MAX_CALLS
from storyboard.pilot import TEMPLATE_VERSION, Persona, PilotInput, Storyboard, to_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL 전용")
posix = pytest.mark.skipif(sys.platform == "win32", reason="macOS와 Linux 권한 전용")
SPEAKERS = ("doldori", "ieum", "suseong")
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
def three_speakers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """화자 지침을 짧은 가짜로 바꾼다. 재시도할 때 기다리지도 않는다."""
    monkeypatch.setattr("storyboard.generate.load_persona", _persona)
    monkeypatch.setattr("reelforge.storyboard_node.load_persona", _persona)
    monkeypatch.setattr("storyboard.generate.time.sleep", lambda _: None)
    monkeypatch.setattr(World, "folder", tmp_path / "storyboards")


@pytest.fixture
def run_id(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "run-" + os.urandom(4).hex()
    made_runs.append(name)
    run_records.set_status(name, "DRAFT")
    yield name
    with open_run(name) as saver:
        saver.delete_thread(name)
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )


class World:
    """P04와 P05가 부르는 바깥. 진짜 AI처럼 부를 때마다 다른 콘티를 쓴다."""

    folder = Path()  # 시험마다 새 폴더로 바꾼다

    def __init__(self, store: Any = storyboards) -> None:
        self.inputs: list[dict[str, Any]] = []
        self.checks: list[tuple[str, str, int]] = []
        self.replies: dict[str, list[str | Exception]] = {}  # 화자마다 먼저 낼 답
        self.bodies: dict[str, dict[str, Any]] = {}
        self.til = TIL
        self.loads = 0
        self.prompt_loads = 0
        self.meet: Callable[[], object] = lambda: None
        self.node = StoryboardNode(
            speakers=SPEAKERS,
            load_til=self.load_til,
            store=store,
            folder=self.folder,
            save_body=self.save_body,
            find_body=self.find_body,
            load_prompt=self.load_prompt,
            llm=self,
            may_send=self.may_send,
        )

    def load_til(self, s: State) -> AdoptedTil:
        self.loads += 1
        return self.til

    def load_prompt(self, s: State) -> Prompt:
        self.prompt_loads += 1
        return Prompt("storyboard-pilot", "local-test", "지침", "bundled")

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
        assert self.bodies.setdefault(f"file-{key}", storyboard) == storyboard
        return f"file-{key}"

    def find_body(self, row: StoredStoryboard) -> FoundBody | None:
        file_id = f"file-{row.candidate_id}@{row.version}"
        return FoundBody(file_id, self.bodies[file_id]) if file_id in self.bodies else None

    def asked(self, speaker: str) -> list[dict[str, Any]]:
        """이 화자의 콘티를 쓰려고 AI에 넘긴 입력."""
        return [data for data in self.inputs if data["persona"]["speaker_id"] == speaker]


def _evaluate(world: World, scores: dict[str, tuple[int, ...]], s: State) -> Update:
    """E01 대신, 저장된 콘티를 진짜 평가 코드와 DB에 넘긴다. 점수는 버전 1부터 차례로 쓴다."""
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


def make_run(world: World, *scores: tuple[int, ...], master: tuple[int, ...] = ()) -> Run:
    by_speaker = dict(zip((*SPEAKERS, "master"), (*scores, master), strict=True))
    return Run(
        P04=world.node,
        P05=replace(world.node, speakers=MASTER),
        E01=lambda s: _evaluate(world, by_speaker, s),
    )


def start(
    world: World,
    run_id: str,
    *scores: tuple[int, ...],
    master: tuple[int, ...] = (),
    error: type[Exception] | None = None,
) -> Run:
    run = make_run(world, *scores, master=master)
    if error is None:
        run.app.invoke(first(run_id), run.config)
    else:
        with pytest.raises(error):
            run.app.invoke(first(run_id), run.config)
    return run


def again(run: Run) -> Run:
    """멈춘 단계부터 다시 돌린다. runs.proceed처럼 일시 오류로 멈췄을 때만 쓸 수 있다."""
    errors = [str(task.error) for task in run.app.get_state(run.config).tasks]
    assert errors and all(error.startswith("RetryableError(") for error in errors)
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
    assert run.state["expected"] == [f"{run_id}-doldori@1", f"{name}@2", f"{run_id}-suseong@1"]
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
    assert world.loads == 6  # 노드 진입 두 번, 최초 세 편과 수정 한 편 전송 직전
    assert counts(run_id) == [0, 1, 0]


@needs_db
def test_revoked_storyboard_is_not_sent_after_til_reload(run_id: str) -> None:
    world = World()
    revision_reads = 0
    revoked = False

    def load(s: State) -> AdoptedTil:
        nonlocal revision_reads, revoked
        til = world.load_til(s)
        if s.get("to_revise"):
            revision_reads += 1
            if revision_reads > 1:
                revoked = True
        return til

    def may_send(text: str, **kwargs: Any) -> bool:
        permitted = world.may_send(text, **kwargs)
        return permitted and not (kwargs["purpose"] == "REVISE_STORYBOARD" and revoked)

    world.node = replace(world.node, load_til=load, may_send=may_send)
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        start(world, run_id, (82,), (70, 85), (55,))
    assert revoked
    assert world.checks[-1] == ("REVISE_STORYBOARD", f"{run_id}-ieum", 1)
    assert len(world.inputs) == 3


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
    assert run.state["expected"] == [f"{name}@3", f"{run_id}-ieum@2", f"{run_id}-suseong@2"]
    revision = world.asked("doldori")[2]["revision"]
    assert (revision["previous_version"], revision["feedback"]) == (2, found_in(f"{name}@2"))
    assert counts(run_id) == [1, 0, 0]


@needs_db
def test_regeneration_uses_only_the_newest_comment(run_id: str) -> None:
    """의견은 새로 쓸 때만 넘긴다. 그 콘티가 평가에서 걸려 고칠 때는 넘기지 않는다."""
    world = World()
    run = start(world, run_id, (90, 90, 70, 95), (90, 90, 50), (50, 50, 50))
    run.resume(run.answer(decision="regenerate", feedback="도입이 지루함"))
    run.resume(run.answer(decision="regenerate", feedback=" 예시를 더 쉽게 "))
    for speaker in SPEAKERS:
        asked = world.asked(speaker)[:3]
        assert [data["comment"] for data in asked] == [None, "도입이 지루함", "예시를 더 쉽게"]
        assert [data["revision"] for data in asked] == [None] * 3
    revised = world.asked("doldori")[3]
    assert (revised["comment"], revised["revision"]["previous_version"]) == (None, 3)


@needs_db
@pytest.mark.parametrize("comment", ["", "  ", None])
def test_regeneration_does_not_need_a_comment(run_id: str, comment: str | None) -> None:
    world = World()
    run = start(world, run_id, (90, 95), (90, 50), (50, 50))
    run.resume(run.answer(decision="regenerate", feedback=comment))
    assert [data["comment"] for data in world.inputs] == [None] * 6
    assert run.state["selected_id"] == f"{run_id}-doldori@2"


@needs_db
def test_regeneration_comment_is_not_given_to_the_master(run_id: str) -> None:
    world = World()
    run = start(world, run_id, (90, 50), (90, 50), (50, 50), master=(85,))
    run.resume(run.answer(decision="regenerate", feedback="도입이 지루함"))
    assert run.state["feedback"] == "도입이 지루함"
    (asked,) = world.asked("master")
    assert (asked["comment"], asked["revision"]) == (None, None)


@needs_db
def test_blocked_comment_is_not_sent(run_id: str) -> None:
    """의견도 전송 검사를 거친다. 거절되면 AI를 부르지 않고, 오류에 의견을 남기지 않는다."""
    world = World()
    world.node = replace(world.node, may_send=lambda text, **_: "비공개 의견" not in text)
    run = start(world, run_id, (90,), (90,), (50,))
    with pytest.raises(FatalError, match="보낼 수 없습니다") as error:
        run.resume(run.answer(decision="regenerate", feedback="비공개 의견"))
    assert "비공개 의견" not in str(error.value)
    assert len(world.inputs) == 3  # 처음 쓴 세 편뿐이다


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


# ---- 세 편이 모두 떨어져 마스터가 쓸 때 ----


FAILED = ((59,), (58,), (57,))


@needs_db
def test_master_writes_from_the_til_only(run_id: str) -> None:
    """앞의 세 콘티와 평가 의견은 넘기지 않고, 세 콘티는 저장된 채로 둔다."""
    world = World()
    run = start(world, run_id, *FAILED, master=(85,))
    key = f"{run_id}-master@1"
    assert (run.state["phase"], run.state["expected"]) == ("MASTER", [key])
    assert run.state["selected_id"] == key
    ordinary = [f"{run_id}-{speaker}@1" for speaker in SPEAKERS]
    assert run.state["candidates"] == {k: f"file-{k}" for k in (*ordinary, key)}
    first = world.asked("ieum")[0]
    assert world.asked("master") == [first | {"persona": _persona("master")[0].model_dump()}]
    assert world.checks[-1] == ("GENERATE_STORYBOARD", "TIL-DOC-001", 1)
    assert world.loads == 6  # 노드 진입 두 번, 일반 세 편과 마스터 한 편 전송 직전
    row = storyboards.read(f"{run_id}-master", 1)
    assert row and (row.status, row.til_version) == ("STORED", REF.key)


@needs_db
@pytest.mark.parametrize(
    ("scores", "written", "waiting"),
    [
        ((70, 75, 80), 3, "H02"),
        ((79, 79, 79), 3, "H01"),  # 세 번 모두 떨어지면 관리자가 본다
        ((70, 59), 2, "H01"),
        ((59,), 1, "H01"),  # 60점 미만은 고치지 않는다
    ],
)
def test_master_revises_its_own_storyboard(
    run_id: str, scores: tuple[int, ...], written: int, waiting: str
) -> None:
    world, name = World(), f"{run_id}-master"
    run = start(world, run_id, *FAILED, master=scores)
    assert run.waiting["stage"] == waiting
    assert run.state["expected"] == [f"{name}@{written}"]
    asked = world.asked("master")
    assert [data["revision"] for data in asked] == [
        None,
        *(
            {
                "candidate_id": name,
                "previous_version": n,
                "previous_storyboard": world.bodies[f"file-{name}@{n}"],
                "feedback": found_in(f"{name}@{n}"),
            }
            for n in range(1, written)
        ),
    ]
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 1, 1]
    # 마스터가 쓴 횟수는 DB가 아니라 State가 센다
    assert run.state["master_revision_count"] == written
    with connect() as conn:
        query = "select revision_count from storyboard_candidates where candidate_id = %s"
        assert conn.execute(query, (name,)).fetchone() == (0,)


@needs_db
def test_old_admin_comment_is_not_given_to_the_master(run_id: str) -> None:
    """관리자가 고치게 한 일반 콘티가 떨어져 마스터로 넘어와도 그 의견은 State에 남아 있다."""
    world, name = World(), f"{run_id}-master"
    run = start(world, run_id, (90, 59), (50,), (50,), master=(70, 85))
    run.resume(run.answer(decision="edit_conti", feedback="도입을 짧게"))
    assert run.state["feedback"] == "도입을 짧게"
    first, second = world.asked("master")
    assert first["revision"] is None
    assert second["revision"]["feedback"] == found_in(f"{name}@1")
    assert run.state["selected_id"] == f"{name}@2"


@needs_db
def test_admin_can_edit_the_master_storyboard(run_id: str) -> None:
    world, name = World(), f"{run_id}-master"
    run = start(world, run_id, *FAILED, master=(85, 90))
    run.resume(run.answer(decision="edit_conti", feedback="도입을 짧게"))
    revision = world.asked("master")[1]["revision"]
    assert (revision["candidate_id"], revision["previous_version"]) == (name, 1)
    assert revision["feedback"] == [
        {"location": "전체", "detail": "도입을 짧게", "evidence_refs": []}
    ]
    assert run.state["selected_id"] == f"{name}@2"
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 1, 1]


@needs_db
@pytest.mark.parametrize(
    ("reply", "error", "status"),
    [
        (FatalError("AI 사용 한도를 다 썼습니다."), FatalError, "FAILED"),
        (CONFLICT, ManualRequiredError, "MANUAL_REQUIRED"),
        (None, ManualRequiredError, "MANUAL_REQUIRED"),  # 마스터의 지침이 비었다
    ],
)
def test_failed_master_is_not_continued(
    run_id: str,
    reply: str | Exception | None,
    error: type[Exception],
    status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """원인을 고친 뒤 다시 여는 기능은 아직 없어, 운영에서 이어서 실행하면 거절한다."""
    world, name = World(), f"{run_id}-master"
    if reply:
        world.replies["master"] = [reply]
    else:
        monkeypatch.setattr(
            "reelforge.storyboard_node.load_persona",
            lambda speaker: (
                (Persona(speaker_id=speaker, guide=" "), "1")
                if speaker == "master"
                else _persona(speaker)
            ),
        )
    build = on_db(make_run(world, *FAILED, master=(85,)))
    with pytest.raises(error):
        runs.start(first(run_id), build, QUIET)
    for _ in range(2):
        with pytest.raises(error, match="실행입니다"):
            runs.proceed(run_id, build, QUIET)
    with open_run(run_id) as saver:
        stopped = build(saver).get_state({"configurable": {"thread_id": run_id}})
    assert (stopped.next, run_status(stopped)) == (("P05",), status)
    assert len(world.asked("master")) == (1 if reply else 0)
    assert storyboards.last_version(name) == 0
    assert f"file-{name}@1" not in world.bodies


@needs_db
@pytest.mark.parametrize(
    ("version", "calls"),
    [
        (0, MAX_CALLS + 2),  # AI가 답하지 않아 남긴 것이 없으면 1판부터 다시 쓴다
        (1, 2),  # 1판이나 2판을 Drive에 저장하지 못했으면 AI를 다시 부르지 않는다
        (2, 2),
    ],
)
def test_master_stopped_by_a_temporary_error_is_continued(
    run_id: str, version: int, calls: int
) -> None:
    world, name, left = World(), f"{run_id}-master", [version]
    if not version:
        world.replies["master"] = [RetryableError("AI 호출 실패")] * MAX_CALLS

    def save_body(storyboard: dict[str, Any]) -> str:
        if storyboard["speaker_id"] == "master" and storyboard["version"] in left:
            left.clear()
            raise RetryableError("연결 실패")
        return world.save_body(storyboard)

    world.node = replace(world.node, save_body=save_body)
    with pytest.raises(RetryableError):
        runs.start(first(run_id), on_db(make_run(world, *FAILED, master=(70, 85))), QUIET)
    # 서버를 다시 켠 것처럼 그래프를 새로 만들어 DB에 남은 상태에서 이어 간다
    done = runs.proceed(run_id, on_db(make_run(world, *FAILED, master=(70, 85))), QUIET)
    assert (run_status(done), done.values["selected_id"]) == ("PENDING_APPROVAL", f"{name}@2")
    assert storyboards.last_version(name) == 2
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 1, 1]
    assert len(world.asked("master")) == calls


# ---- 멈췄다가 이어서 실행할 때 ----


@needs_db
def test_saved_storyboards_are_not_written_again(run_id: str) -> None:
    world = World()
    failed = RetryableError("AI 호출 실패")
    world.replies = {"ieum": [failed] * MAX_CALLS, "suseong": [failed]}
    run = start(world, run_id, (95,), (84,), (59,), error=RetryableError)
    assert "expected" not in run.state
    assert again(run).state["selected_id"] == f"{run_id}-doldori@1"
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, MAX_CALLS + 1, 2]
    assert counts(run_id, "technical_retry_count") == [0, 0, 1]
    assert run.state["candidates"].keys() == {f"{run_id}-{speaker}@1" for speaker in SPEAKERS}


@needs_db
@pytest.mark.parametrize(
    ("step", "done", "lose_folder"),
    [
        ("reserve", False, False),  # 등록 직전
        ("reserve", True, False),  # 등록 직후
        ("save_body", True, False),  # Drive에 저장한 직후
        ("save_body", True, True),
        ("mark_stored", False, False),  # DB에 파일 ID를 적기 직전
        ("mark_stored", False, True),
        ("mark_stored", True, False),  # 모두 적은 직후
        ("mark_stored", True, True),
    ],
)
def test_stopped_storyboard_continues_without_the_ai(
    run_id: str, step: str, done: bool, lose_folder: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """새로 쓰다가, 고치다가 한 번씩 멈춘다. 1판은 서버 폴더를 잃어도 Drive에 있으면 이어서 한다."""
    world, name = World(), f"{run_id}-ieum"
    left = {f"{name}@1", f"{name}@2"}

    def stop_once(real: Callable[..., Any]) -> Callable[..., Any]:
        def call(first: Any, *args: Any, **options: Any) -> Any:
            key = (
                f"{first}@{args[0]}"
                if step == "mark_stored"
                else f"{first['candidate_id']}@{first['version']}"
            )
            stop = key in left
            left.discard(key)
            if stop and not done:
                raise RetryableError("연결 실패")
            result = real(first, *args, **options)
            if stop:
                raise RetryableError("연결 실패")
            return result

        return call

    if step == "save_body":
        world.node = replace(world.node, save_body=stop_once(world.save_body))
    else:
        monkeypatch.setattr(storyboards, step, stop_once(getattr(storyboards, step)))
    run = start(world, run_id, (82,), (70, 85), (55,), error=RetryableError)
    if lose_folder:
        shutil.rmtree(world.folder)
    with pytest.raises(RetryableError):
        again(run)
    assert again(run).state["selected_id"] == f"{name}@2"
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 2, 1]
    assert world.prompt_loads == 2  # 새로 쓸 때와 고칠 때만. 써 둔 콘티를 저장할 때는 안 읽는다
    assert world.bodies.keys() == set(run.state["candidates"].values())
    row = storyboards.read(name, 2)
    assert row and (row.status, row.drive_file_id) == ("STORED", f"file-{name}@2")
    assert row.content_sha256 == world.bodies[f"file-{name}@2"]["content_sha256"]
    assert counts(run_id) == [0, 1, 0]


@needs_db
def test_no_ai_call_without_the_prompt(run_id: str) -> None:
    world = World()

    def refuse(s: State) -> Prompt:
        raise RetryableError("연결 실패")

    world.node = replace(world.node, load_prompt=refuse)
    start(world, run_id, (95,), (84,), (59,), error=RetryableError)
    assert (world.inputs, list(world.folder.iterdir())) == ([], [])
    assert storyboards.last_version(f"{run_id}-doldori") == 0


@needs_db
def test_retry_count_survives_a_stop(run_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    world, real = World(), storyboards.reserve
    world.replies["ieum"] = [RetryableError("AI 호출 실패")]

    def refuse(*args: Any, **options: Any) -> Any:
        raise RetryableError("연결 실패")

    monkeypatch.setattr(storyboards, "reserve", refuse)
    run = start(world, run_id, (95,), (84,), (59,), error=RetryableError)
    monkeypatch.setattr(storyboards, "reserve", real)
    again(run)
    assert counts(run_id, "technical_retry_count") == [0, 1, 0]
    assert [len(world.asked(speaker)) for speaker in SPEAKERS] == [1, 2, 1]


@needs_db
@pytest.mark.parametrize("registered", [True, False])
def test_new_template_is_not_mixed_into_a_stopped_run(
    run_id: str, registered: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """돌돌이만 예전 템플릿으로 쓰고 멈춘 사이에 템플릿이 바뀐다."""
    world, name = World(), f"{run_id}-doldori"
    failed = RetryableError("AI 호출 실패")
    world.replies = {"ieum": [failed] * MAX_CALLS, "suseong": [failed] * MAX_CALLS}

    def refuse(*args: Any, **options: Any) -> Any:
        raise RetryableError("연결 실패")

    with monkeypatch.context() as before:
        before.setattr("storyboard.pilot.TEMPLATE_VERSION", "pilot@0.9.8")
        if not registered:  # 서버 폴더에만 남는다
            before.setattr(storyboards, "reserve", refuse)
        run = start(world, run_id, (95,), (84,), (59,), error=RetryableError)
    files = {path.name: path.read_bytes() for path in world.folder.iterdir()}
    saved, row = dict(world.bodies), storyboards.read(name, 1)
    calls = len(world.inputs)
    with pytest.raises(ManualRequiredError, match=f"템플릿.*{name}"):
        again(run)
    assert len(world.inputs) == calls
    assert {path.name: path.read_bytes() for path in world.folder.iterdir()} == files
    assert (world.bodies, storyboards.read(name, 1)) == (saved, row)
    assert bool(row) == registered
    assert run.status == "MANUAL_REQUIRED"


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
    row = storyboards.read(f"{run_id}-suseong", 1)
    assert row and row.status == "STORED"
    assert run.status == ("FAILED" if expected is FatalError else "MANUAL_REQUIRED")


# ---- DB 없이 노드만 ----


FILE = "file-run-1-ieum@1"
BODY = to_saved(
    Storyboard.model_validate_json(OUTPUT),
    candidate_id="run-1-ieum",
    version=1,
    speaker_id="ieum",
    persona_version="ieum@1",
)


LOCAL: dict[str, Any] = {
    "til": REF.key,
    "basis": "NEW",
    "technical_retry_count": 0,
    "storyboard": BODY,
}


def keep(world: World, key: str, local: dict[str, Any]) -> Path:
    """앞서 돌다가 멈춰 서버 폴더에 남은 콘티 파일."""
    make_private_folder(world.folder)
    path = world.folder / f"{key}.json"
    path.touch(mode=0o600)
    path.write_text(json.dumps(local), encoding="utf-8")
    return path


EVALUATION: dict[str, Any] = {
    "evaluation_id": "ev",
    "run_id": "run-1",
    "til_version": REF.key,
    "decision": "REVISE",
    "findings": [{}],
    "requests": [],
}


class Store:
    """저장된 콘티 한 편과 그 평가. 여기에 없는 것을 부르면 실패한다."""

    def __init__(self, **change: Any) -> None:
        row = StoredStoryboard(
            "run-1-ieum", 1, BODY["content_sha256"], "STORED", FILE, REF.key, "UNKNOWN"
        )
        self.row = replace(row, **change)
        self.revised: StoredStoryboard | None = None  # 1판을 고친 2판
        self.evaluation: Any = SimpleNamespace(**EVALUATION)

    def last_version(self, candidate_id: str) -> int:
        row = self.revised or self.row
        return row.version if candidate_id == row.candidate_id else 0

    def read(self, candidate_id: str, version: int) -> StoredStoryboard | None:
        assert candidate_id == self.row.candidate_id
        return {1: self.row, 2: self.revised}[version]

    def latest_evaluation(self, candidate_id: str, version: int) -> Any:
        assert (candidate_id, version) == ("run-1-ieum", 1)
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
        (replace(TIL, facts=()), "자료가 빠졌.*sources"),
        (replace(TIL, answer=" "), "자료가 빠졌.*answer"),
    ],
)
def test_wrong_til_is_not_sent(til: AdoptedTil, reason: str) -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    world.til = til
    with pytest.raises(ManualRequiredError, match=reason):
        world.node(state())
    assert not world.inputs


def test_changed_hash_before_sending_stops_all_speakers() -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))

    def change(s: State) -> AdoptedTil:
        til = world.load_til(s)
        if world.loads > 1:
            return replace(til, sha256="b" * 64)
        return til

    world.node = replace(world.node, load_til=change)
    with pytest.raises(ManualRequiredError, match="전송 직전"):
        world.node(state())
    assert not world.inputs


def test_retry_checks_the_adopted_til_again() -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    world.node = replace(world.node, speakers=MASTER)
    world.replies["master"] = [RetryableError("일시 오류")]
    world.meet = lambda: setattr(world, "til", replace(TIL, answer="바뀐 답"))
    with pytest.raises(ManualRequiredError, match="전송 직전"):
        world.node(state())
    assert len(world.inputs) == 1
    assert len(world.checks) == 1


def test_one_empty_persona_stops_all_three(monkeypatch: pytest.MonkeyPatch) -> None:
    def load(speaker_id: str) -> tuple[Persona, str]:
        persona, version = _persona(speaker_id)
        guide = " " if speaker_id == "suseong" else persona.guide
        return persona.model_copy(update={"guide": guide}), version

    monkeypatch.setattr("reelforge.storyboard_node.load_persona", load)
    world = World(SimpleNamespace(last_version=lambda _: 0))
    with pytest.raises(ManualRequiredError, match="run-1-suseong.*persona"):
        world.node(state())
    assert not world.inputs


@pytest.mark.parametrize("linked", [False, True])
def test_storyboard_workers_use_the_active_run_approval_scope(linked: bool) -> None:
    seen: list[UUID | None] = []

    class TracedWorld(World):
        def generate_traced(self, prompt: str, scope: TraceScope) -> str:
            seen.append(scope.external_trace_id)
            return self.generate(prompt)

    world = TracedWorld(SimpleNamespace(last_version=lambda _: 0))
    world.replies = {speaker: [CONFLICT] for speaker in SPEAKERS}
    trace_id = uuid4() if linked else None
    with bind_run_trace(trace_id, enabled=True), pytest.raises(ManualRequiredError):
        world.node(state())

    assert len(world.inputs) == len(SPEAKERS)
    assert seen == ([trace_id] * len(SPEAKERS) if linked else [])


def test_conflict_keeps_only_the_references() -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    world.replies = {speaker: [CONFLICT] for speaker in SPEAKERS}
    with pytest.raises(ManualRequiredError) as error:
        world.node(state())
    assert f"['{REF.fact(1)}', '{REF.fact(2)}']" in str(error.value)
    assert "비밀" not in str(error.value)


@pytest.mark.parametrize("revising", [True, False])  # 고칠 때, 저장해 둔 콘티를 다시 쓸 때
@pytest.mark.parametrize(
    ("change", "body", "reason"),
    [
        ({"release": "BLOCK"}, BODY, "공유가 금지"),
        ({"release": "BLOCK", "status": "RESERVED", "drive_file_id": None}, None, "공유가 금지"),
        ({"til_version": "TIL-DOC-001@2"}, BODY, "다른 정제본"),
        ({"drive_file_id": "other"}, BODY, "바뀌었습니다"),
        ({"content_sha256": "0" * 64}, BODY, "바뀌었습니다"),
        ({}, BODY | {"title": "비밀 제목"}, "바뀌었습니다"),  # 해시 칸은 그대로 두고 내용만 바꿨다
        ({}, None, "원문이 없습니다"),
        ({"status": "RESERVED", "drive_file_id": None}, None, "원문이 없습니다"),
        ({"version": 3}, BODY, "버전이 맞지 않습니다"),
    ],
)
def test_unusable_storyboard_stops_everything(
    change: dict[str, Any], body: dict[str, Any] | None, reason: str, revising: bool
) -> None:
    world = World(Store(**change))
    if body:
        world.bodies[FILE] = body
    with pytest.raises(ManualRequiredError, match=reason) as error:
        world.node(revise_state() if revising else state())
    assert "비밀" not in str(error.value)
    assert not world.inputs


@pytest.mark.parametrize(
    ("template_version", "persona_version", "stops"),
    [
        (TEMPLATE_VERSION, "ieum@1", False),
        ("pilot@0.9.7", "ieum@1", True),
        (TEMPLATE_VERSION, "ieum@0", True),
    ],
)
def test_one_storyboard_from_other_guides_stops_all_revisions(
    template_version: str, persona_version: str, stops: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """섞여 있으면 지금 지침으로 쓴 콘티도 고치지 않는다."""
    versions = {
        "doldori": (TEMPLATE_VERSION, "doldori@1"),
        "ieum": (template_version, persona_version),
    }
    rows, bodies, results = {}, {}, {}
    for speaker, (template, persona) in versions.items():
        name = f"run-1-{speaker}"
        with monkeypatch.context() as before:
            before.setattr("storyboard.pilot.TEMPLATE_VERSION", template)
            body = to_saved(
                Storyboard.model_validate_json(OUTPUT),
                candidate_id=name,
                version=1,
                speaker_id=speaker,
                persona_version=persona,
            )
        file_id = f"file-{name}@1"
        bodies[file_id] = body
        rows[name] = StoredStoryboard(
            name, 1, body["content_sha256"], "STORED", file_id, REF.key, "UNKNOWN"
        )
        results[speaker] = {"candidate_id": name, "revision": 1, "evaluation_id": "ev"}

    finding = {
        "finding_id": "F1",
        "location": {"scene_id": None, "field": "title"},
        "description": "문제",
        "suggestion": "쉽게 쓴다",
        "evidence_refs": [],
    }
    evaluation = SimpleNamespace(**EVALUATION | {"findings": [finding], "requests": []})

    def stop(*args: Any, **options: Any) -> None:
        raise RetryableError("등록까지 왔다")

    world = World(
        SimpleNamespace(
            last_version=lambda name: 1,
            read=lambda name, version: rows[name],
            latest_evaluation=lambda name, version: evaluation,
            reserve=stop,
        )
    )
    world.bodies = bodies
    keys = list(results)
    s = state(expected=keys, to_revise=keys, next_action="FINISH_ORDINARY", results=results)
    with pytest.raises(
        ManualRequiredError if stops else RetryableError,
        match="지침으로 쓴 콘티.*run-1-ieum@1" if stops else "등록까지",
    ):
        world.node(s)
    assert len(world.inputs) == (0 if stops else 2)


def test_only_a_registered_storyboard_is_revised() -> None:
    world = World(Store(version=0))
    with pytest.raises(ManualRequiredError, match="버전이 맞지 않습니다"):
        world.node(revise_state())
    assert not world.inputs


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"storyboard": BODY | {"title": "비밀 제목"}}, "바뀌었습니다"),
        ({"storyboard": BODY, "til": "TIL-DOC-001@2"}, "바뀌었습니다"),
        ({"storyboard": "비밀 제목"}, "바뀌었습니다"),
        ({"other": "비밀 제목"}, "읽을 수 없습니다"),
        (None, "읽을 수 없습니다"),
    ],
)
def test_wrong_local_file_is_not_used(change: dict[str, Any] | None, reason: str) -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    keep(world, "run-1-ieum@1", {} if change is None else LOCAL | change)
    if change is None:
        (world.folder / "run-1-ieum@1.json").write_text("비밀 제목", encoding="utf-8")
    with pytest.raises(ManualRequiredError, match=reason) as error:
        world.node(state())
    assert "비밀" not in str(error.value)
    assert not world.inputs


def test_local_file_does_not_replace_a_missing_original() -> None:
    world = World(Store())
    keep(world, "run-1-ieum@1", LOCAL)
    with pytest.raises(ManualRequiredError, match="원문이 없습니다"):
        world.node(state())
    assert not world.inputs


REVISED = to_saved(
    Storyboard.model_validate_json(OUTPUT),
    candidate_id="run-1-ieum",
    version=2,
    speaker_id="ieum",
    persona_version="ieum@1",
)


@pytest.mark.parametrize("status", [None, "RESERVED", "STORED"])  # 2판을 어디까지 남기고 멈췄나
@pytest.mark.parametrize(
    ("change", "evaluation", "reason"),
    [
        ({"release": "BLOCK"}, {}, "공유가 금지"),
        ({}, None, "마지막 평가가 아닙니다"),  # 1판의 평가를 다시 맡겼다
        ({}, {"evaluation_id": "newer"}, "마지막 평가가 아닙니다"),
        ({}, {"evaluation_id": "newer", "decision": "HOLD"}, "마지막 평가가 아닙니다"),
        ({}, {"decision": "EXCLUDE"}, "마지막 평가가 아닙니다"),
    ],
)
def test_revision_stops_when_the_original_changed(
    change: dict[str, Any], evaluation: dict[str, Any] | None, reason: str, status: Any
) -> None:
    """1판을 고쳐 2판을 쓰고 멈춘 사이에 1판의 공유나 평가가 바뀌었다."""
    store = Store(**change)
    if evaluation != {}:
        store.evaluation = evaluation and SimpleNamespace(**(EVALUATION | evaluation))
    if status:
        store.revised = replace(
            store.row,
            version=2,
            content_sha256=REVISED["content_sha256"],
            status=status,
            drive_file_id="file-run-1-ieum@2" if status == "STORED" else None,
            release="UNKNOWN",
        )
    world = World(store)
    world.bodies = {FILE: BODY, "file-run-1-ieum@2": REVISED}
    keep(world, "run-1-ieum@2", LOCAL | {"basis": "EVALUATION ev", "storyboard": REVISED})
    with pytest.raises(ManualRequiredError, match=reason):
        world.node(revise_state())
    assert not world.inputs
    assert (world.folder / "run-1-ieum@2.json").exists()  # 사람이 볼 수 있게 남겨 둔다


@pytest.mark.parametrize("status", ["RESERVED", "STORED"])
@pytest.mark.parametrize("change", [{}, {"next_action": "HUMAN_SELECT"}])
def test_rewritten_storyboard_needs_the_local_file(change: dict[str, Any], status: Any) -> None:
    """2판이 Drive에 있어도 서버 파일이 없으면 지금 평가를 반영했는지 알 수 없다."""
    store = Store()
    store.revised = replace(
        store.row,
        version=2,
        content_sha256=REVISED["content_sha256"],
        status=status,
        drive_file_id="file-run-1-ieum@2" if status == "STORED" else None,
    )
    world = World(store)
    world.bodies = {FILE: BODY, "file-run-1-ieum@2": REVISED}
    with pytest.raises(ManualRequiredError, match="알 수 없습니다"):
        world.node(revise_state() | change)
    assert not world.inputs


EDIT = {
    "decision": "edit_conti",
    "closed_selections": [{"selected_id": "key"}],
    "feedback": "비밀 의견",
}
AGAIN = {"next_action": "HUMAN_SELECT", "feedback": "비밀 의견"}


@pytest.mark.parametrize(
    ("change", "used", "same"),
    [
        ({}, "EVALUATION ev", True),
        ({}, "EVALUATION older", False),  # 사람이 새 평가로 바꿔 놓고 이어서 실행했다
        (EDIT, f"ADMIN {sha256('비밀 의견'.encode()).hexdigest()}", True),
        (EDIT, f"ADMIN {sha256('예전 의견'.encode()).hexdigest()}", False),
        (EDIT, "EVALUATION ev", False),
        ({"next_action": "HUMAN_SELECT"}, "NEW", True),
        (AGAIN, f"REGENERATE {sha256('비밀 의견'.encode()).hexdigest()}", True),
        (AGAIN, f"REGENERATE {sha256('예전 의견'.encode()).hexdigest()}", False),
        (AGAIN, f"ADMIN {sha256('비밀 의견'.encode()).hexdigest()}", False),
        (AGAIN, "NEW", False),
        ({"next_action": "HUMAN_SELECT"}, "EVALUATION ev", False),
    ],
)
def test_local_file_is_used_only_for_the_same_reason(
    change: dict[str, Any], used: str, same: bool
) -> None:
    store: Any = Store()

    def stop(*args: Any, **options: Any) -> None:
        raise RetryableError("등록까지 왔다")

    store.reserve = stop
    world = World(store)
    keep(world, "run-1-ieum@2", LOCAL | {"basis": used, "storyboard": REVISED})
    with pytest.raises(RetryableError if same else ManualRequiredError) as error:
        world.node(revise_state() | change)
    assert ("등록까지" if same else "다른 평가나 의견") in str(error.value)
    assert "비밀" not in str(error.value)
    assert not world.inputs


def test_local_file_keeps_the_template_version_it_was_written_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """멈춘 사이에 템플릿이 바뀌어도 새 버전으로 쓴 콘티처럼 등록하지 않는다."""
    with monkeypatch.context() as before:
        before.setattr("storyboard.pilot.TEMPLATE_VERSION", "pilot@0.9.7")
        old = to_saved(
            Storyboard.model_validate_json(OUTPUT),
            candidate_id="run-1-ieum",
            version=2,
            speaker_id="ieum",
            persona_version="ieum@1",
        )
    store: Any = Store()
    registered: list[dict[str, Any]] = []

    def stop(storyboard: dict[str, Any], **options: Any) -> None:
        registered.append(storyboard)
        raise RetryableError("등록까지 왔다")

    store.reserve = stop
    world = World(store)
    keep(world, "run-1-ieum@2", LOCAL | {"basis": "EVALUATION ev", "storyboard": old})
    with pytest.raises(RetryableError, match="등록까지"):
        world.node(revise_state())
    assert [board["template_version"] for board in registered] == ["pilot@0.9.7"]
    assert not world.inputs


@posix
@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711])
def test_open_folder_is_refused(mode: int) -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    keep(world, "run-1-ieum@1", LOCAL)
    world.folder.chmod(mode)
    with pytest.raises(FatalError, match="본인만"):
        world.node(state())
    assert not world.inputs


@pytest.mark.parametrize(
    "share",
    [
        pytest.param(lambda file: file.chmod(0o644), marks=posix),
        pytest.param(lambda file: file.chmod(0o640), marks=posix),
        pytest.param(
            # S-1-1-0은 Everyone이다
            lambda file: subprocess.run(["icacls", str(file), "/grant", "*S-1-1-0:R"], check=True),
            marks=windows,
        ),
    ],
)
def test_open_local_file_is_not_used(share: Callable[[Path], object]) -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    share(keep(world, "run-1-ieum@1", LOCAL))
    with pytest.raises(ManualRequiredError, match="다른 사용자"):
        world.node(state())
    assert not world.inputs


def test_new_local_file_is_private_and_used_again() -> None:
    """등록하다가 멈춰 파일만 남는다. 폴더 권한을 물려받는 Windows에서도 본인만 열 수 있다."""

    def refuse(*args: Any, **options: Any) -> None:
        raise RetryableError("연결 실패")

    world = World(SimpleNamespace(last_version=lambda _: 0, reserve=refuse))
    for _ in range(2):  # 두 번째에는 AI를 부르지 않고 이 파일을 쓴다
        with pytest.raises(RetryableError):
            world.node(state())
    assert len(world.inputs) == 3
    files = sorted(world.folder.iterdir())
    assert [file.name for file in files] == [f"run-1-{name}@1.json" for name in SPEAKERS]
    assert not any(others_allowed(path) for path in [world.folder, *files])
    if sys.platform != "win32":
        assert world.folder.stat().st_mode & 0o777 == 0o700
        assert {file.stat().st_mode & 0o777 for file in files} == {0o600}


def test_local_file_of_another_storyboard_is_not_used() -> None:
    world = World(SimpleNamespace(last_version=lambda _: 0))
    keep(world, "run-1-doldori@1", LOCAL)
    with pytest.raises(ManualRequiredError, match="바뀌었습니다"):
        world.node(state())
    assert not world.inputs


def test_unknown_save_waits_for_a_person() -> None:
    def unknown(row: StoredStoryboard) -> None:
        raise ManualRequiredError("저장됐는지 확인하세요.")

    world = World(Store(status="RESERVED", drive_file_id=None))
    with pytest.raises(ManualRequiredError, match="저장됐는지"):
        replace(world.node, find_body=unknown)(state())
    assert not world.inputs


@pytest.mark.parametrize(
    "evaluation",
    [
        None,  # 다시 맡긴 평가의 결과를 기다리는 중이다
        {"evaluation_id": "newer"},
        {"run_id": "run-2"},
        {"til_version": "TIL-DOC-001@2"},
        {"decision": "HOLD"},
        {"decision": "EXCLUDE"},
        {"findings": []},
    ],
)
def test_revision_needs_the_findings_of_the_latest_evaluation(
    evaluation: dict[str, Any] | None,
) -> None:
    store = Store()
    store.evaluation = evaluation and SimpleNamespace(**(EVALUATION | evaluation))
    world = World(store)
    world.bodies[FILE] = BODY
    with pytest.raises(ManualRequiredError, match="마지막 평가가 아닙니다|고칠 점이 없습니다"):
        world.node(revise_state())
    assert not world.inputs


def test_wrong_finding_is_not_shown_in_the_error() -> None:
    store = Store()
    store.evaluation.findings = [
        {
            "finding_id": "F1",
            "location": {"scene_id": "s99", "field": "narration"},  # 콘티에 없는 장면
            "description": "비밀 설명",
            "suggestion": "고친다",
            "evidence_refs": [],
        }
    ]
    world = World(store)
    world.bodies[FILE] = BODY
    with pytest.raises(ManualRequiredError, match="입력을 만들 수 없습니다") as error:
        world.node(revise_state())
    assert "비밀" not in str(error.value)
    assert error.value.__suppress_context__
    assert not world.inputs


@pytest.mark.parametrize(
    ("speakers", "candidate_id"),
    [
        (SPEAKERS, "run-2-ieum"),
        (SPEAKERS, "run-1-master"),
        (MASTER, "run-2-master"),
        (MASTER, "run-1-ieum"),
    ],
)
def test_only_its_own_storyboards_of_this_run_are_written(speakers: Any, candidate_id: str) -> None:
    node = replace(World(Store()).node, speakers=speakers)
    with pytest.raises(ManualRequiredError, match="이 노드가 쓰는 콘티가"):
        node(revise_state(candidate_id))


@pytest.mark.parametrize(
    "speakers",
    [
        ("doldori", "ieum"),
        ("doldori", "ieum", "ieum"),
        ("doldori", "ieum", "master"),
        ("doldori", "ieum", "unknown"),
        ("doldori", "ieum", "suseong", "ieum"),
        ("ieum",),
        ("master", "master"),
        (),
    ],
)
def test_needs_three_registered_speakers_or_the_master(speakers: Any) -> None:
    with pytest.raises(FatalError, match="세 명"):
        replace(World().node, speakers=speakers)


@pytest.mark.parametrize(
    ("field", "scene_id", "place"),
    [("$", None, "전체"), ("title", None, "title"), ("visual.right", "s4", "s4.visual.right")],
)
def test_location_of_a_finding(field: str, scene_id: str | None, place: str) -> None:
    assert _location({"field": field, "scene_id": scene_id}) == place

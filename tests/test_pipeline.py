"""실제 A01·P01·P02·ADOPT를 runs로 돌린다. AI와 Drive만 가짜다. 시험용 DB는 CI에만 있다."""

import json
import os
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from test_til_pipeline import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    APPROVED,
    AUTHOR_DEST,
    DRAFTS_FOLDER,
    EVAL_DEST,
    MemoryFiles,
    ScriptedLLM,
    _default_author,
    _default_evaluator,
    _draft_payload,
    _judge_payload,
)

from adapters import adoptions, migrate, original_comparisons, til_evaluations, uploads
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.til_evaluations import TilEvaluation
from adapters.uploads import NewFile
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge import original_judge, pipeline, refine_node, review_node
from reelforge.adoption_evidence import AdoptionEvidenceReader
from reelforge.adoption_node import AdoptionNode
from reelforge.contracts.adoption import OriginalComparison
from reelforge.contracts.documents import DocumentRef
from reelforge.graph import run_status
from reelforge.intake_node import make_dedup_key
from reelforge.original_comparison import RULE
from reelforge.pipeline import til_build
from reelforge.refine_node import CATEGORIES
from reelforge.runs import Build, answer, proceed, start
from reelforge.state import AdoptionCheck, Input, State
from reelforge.til_pipeline import ModelBinding, build_til_nodes
from reelforge.til_reader import TilReader

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
INPUT_MARKER = "## 입력\n\n"


def _comparison_reply(prompt: str, finding: str) -> str:
    data = json.loads(prompt.split(INPUT_MARKER, 1)[1])

    def first_nonblank(lines: list[str]) -> int:
        for entry in lines:
            number, _, content = entry.partition(": ")
            if content.strip():
                return int(number)
        raise AssertionError("빈 본문")

    return json.dumps(
        {
            "comparison_id": data["comparison_id"],
            "rule_version": data["rule_version"],
            "finding": finding,
            "source_lines": [first_nonblank(item["lines"]) for item in data["originals"]],
            "first_line": first_nonblank(data["first"]),
        },
        ensure_ascii=False,
    )


def _comparing_evaluator(
    finding: str | None = "preserved",
    base: Callable[[str], str] = _default_evaluator,
) -> Callable[[str], str]:
    def handler(prompt: str) -> str:
        if prompt.startswith(original_judge.INSTRUCTIONS):
            if finding is None:
                raise TimeoutError("비교 응답 시간 초과")
            return _comparison_reply(prompt, finding)
        return base(prompt)

    return handler


def _comparison_calls(llm: ScriptedLLM) -> int:
    return sum(prompt.startswith(original_judge.INSTRUCTIONS) for prompt in llm.prompts)


class Silent:
    def send(self, text: str) -> None:
        pass


@dataclass
class World:
    """프로세스를 다시 켜도 남는 것. build를 부를 때마다 노드는 새로 만든다."""

    first: Input
    files: Any
    author: Any
    evaluator: Any
    folder: Path

    def build(self, config_rev: str = "1", *, compare_originals: bool = False) -> Build:
        return til_build(
            build_til_nodes(
                files=self.files,
                drafts_folder_id=DRAFTS_FOLDER,
                runtime_folder=self.folder,
                category=lambda topic_id: "docker",
                contributor=lambda user_id: "작성자",
                author=ModelBinding(self.author, "tera", *AUTHOR_DEST),
                evaluator=ModelBinding(self.evaluator, "sol", *EVAL_DEST),
                approved_destinations=APPROVED,
            ),
            config_rev=config_rev,
            compare_originals=compare_originals,
        )

    @property
    def calls(self) -> tuple[int, int]:
        return len(self.author.prompts), len(self.evaluator.prompts)

    def reply(self, waiting: dict[str, Any], decision: str) -> dict[str, object]:
        return {
            "request_id": waiting["request_id"],
            "decision": decision,
            "reviewer_id": "admin",
            "role": "ADMIN",
            "feedback": "확인함",
        }

    def events(self) -> list[tuple[Any, ...]]:
        with connect() as conn:
            return conn.execute(
                "select node, status from execution_events where run_id = %s order by event_log_id",
                (self.first["run_id"],),
            ).fetchall()

    def adoptions(self) -> list[tuple[Any, ...]]:
        with connect() as conn:
            return conn.execute(
                "select actor, decision, decided_by from til_adoptions where run_id = %s",
                (self.first["run_id"],),
            ).fetchall()

    def adoption_details(self) -> list[tuple[Any, ...]]:
        with connect() as conn:
            return conn.execute(
                "select actor, decision, comparison_id, rule_version, comparison_passed"
                " from til_adoptions where run_id = %s order by decided_at, adoption_id",
                (self.first["run_id"],),
            ).fetchall()

    def comparisons(self) -> list[tuple[Any, ...]]:
        with connect() as conn:
            return conn.execute(
                "select comparison_id, document_id, version, finding, comparison_passed, evaluator"
                " from original_comparisons where run_id = %s order by created_at, comparison_id",
                (self.first["run_id"],),
            ).fetchall()


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    migrate.run()
    code = "W" + os.urandom(4).hex().upper()
    name = code.lower()
    monkeypatch.setitem(CATEGORIES, "docker", code)
    body = f"# 볼륨 {name}\n\n컨테이너를 지우면 내부 파일도 사라진다.\nnamed volume은 남는다.\n"
    raw = NewFile("til.md", body.encode(), "ALLOWED")
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (name, f"{name}@example.com", name),
        )
    try:
        (source,) = uploads.add(f"{name}-up", name, [raw])
        assert source is not None and raw.sha256 is not None
        uploads.saved(source, f"{name}-raw")
        refs = [f"upload/{source.source_id}@{source.revision}"]
        yield World(
            first={
                "run_id": name,
                "dedup_key": make_dedup_key(name, refs, "1"),
                "config_rev": "1",
                "topic_id": name,
                "source_refs": refs,
            },
            files=MemoryFiles(raw_tils={f"{name}-raw": (body, raw.sha256)}),
            author=ScriptedLLM(_default_author),
            evaluator=ScriptedLLM(_default_evaluator),
            folder=tmp_path / "runtime",
        )
    finally:
        with open_run(name) as saver:
            saver.delete_thread(name)
        with connect() as conn:
            for table in (
                *(
                    "til_adoptions",
                    "original_comparisons",
                    "til_evaluations",
                    "external_resources",
                ),
                *("execution_events", "workflow_runs"),
            ):
                conn.execute(f"delete from {table} where run_id = %s", (name,))
            for table in ("document_version_requests", "document_versions", "document_registry"):
                conn.execute(f"delete from {table} where document_id like %s", (f"TIL-{code}%",))
            conn.execute("delete from uploaded_files where uploaded_by = %s", (name,))
            conn.execute("delete from learning_topic_changes where topic_id like %s", (f"{name}%",))
            conn.execute("delete from learning_topics where topic_id like %s", (f"{name}%",))
            conn.execute("delete from users where user_id = %s", (name,))


def test_waits_for_admin_then_stops_before_the_first_unconnected_stage(world: World) -> None:
    run_id = world.first["run_id"]
    waiting = start(world.first, world.build(), Silent())
    # 원문 비교 결과가 없으면 언제나 관리자에게 묻는다
    assert run_status(waiting) == "HELD"
    assert waiting.interrupts[0].value["stage"] == "H00"
    assert world.adoptions() == []
    assert world.calls == (1, 1)

    reply = world.reply(waiting.interrupts[0].value, "approve")
    with pytest.raises(RetryableError, match="연결하지 않은"):
        answer(run_id, reply, world.build(), Silent())
    # 연결한 뒤 이어 가면 되므로 다시 열어도 정제, 평가, 채택을 되풀이하지 않는다
    with pytest.raises(RetryableError, match="연결하지 않은"):
        proceed(run_id, world.build(), Silent())
    assert world.adoptions() == [("ADMIN", "APPROVED", "admin")]
    assert world.calls == (1, 1)
    assert len(world.files.docs) == 1


def test_rejected_til_ends_the_run(world: World) -> None:
    waiting = start(world.first, world.build(), Silent())
    reply = world.reply(waiting.interrupts[0].value, "reject")
    ended = answer(world.first["run_id"], reply, world.build(), Silent())
    assert run_status(ended) == "DISCARDED"
    assert world.adoptions() == [("ADMIN", "REJECTED", "admin")]


def test_approval_cannot_pass_a_source_forbidden_while_waiting(world: World) -> None:
    waiting = start(world.first, world.build(), Silent())
    with connect() as conn:
        conn.execute(
            "update uploaded_files set sharing = 'FORBIDDEN' where uploaded_by = %s",
            (world.first["run_id"],),
        )
    reply = world.reply(waiting.interrupts[0].value, "approve")
    ended = answer(world.first["run_id"], reply, world.build(), Silent())
    assert ended.values["til_adoption"] == "BLOCK"
    assert run_status(ended) == "HELD"
    assert world.adoptions() == []


def link(world: World) -> None:
    """원문을 실행의 학습 질문에 연결한다. 옮길 다른 질문도 만든다."""
    name = world.first["run_id"]
    with connect() as conn:
        for topic_id in (name, f"{name}-other"):
            conn.execute(
                "insert into learning_topics (topic_id, question, category)"
                " values (%s, %s, 'docker')",
                (topic_id, f"{topic_id} 질문"),
            )
    uploads.assign_topic(name, source_id(world), name)
    world.author = ScriptedLLM(
        lambda _: json.dumps(_draft_payload(question=f"{name} 질문"), ensure_ascii=False)
    )


def source_id(world: World) -> str:
    return world.first["source_refs"][0].removeprefix("upload/").partition("@")[0]


def revise(world: World) -> None:
    name = world.first["run_id"]
    file = NewFile("til.md", f"# {name} 수정판\n".encode(), "ALLOWED", revises=source_id(world))
    (source,) = uploads.add(f"{name}-r2", name, [file])
    assert source is not None and source.revision == "r2"
    uploads.saved(source, f"{name}-r2")


def move(world: World) -> None:
    name = world.first["run_id"]
    uploads.assign_topic(name, source_id(world), f"{name}-other")


@pytest.mark.parametrize("change", [revise, move])
def test_approval_cannot_pass_a_source_replaced_while_waiting(
    world: World, change: Callable[[World], None]
) -> None:
    link(world)
    waiting = start(world.first, world.build(), Silent())
    assert waiting.interrupts[0].value["stage"] == "H00"
    change(world)
    reply = world.reply(waiting.interrupts[0].value, "approve")
    with pytest.raises(ManualRequiredError, match="최신 판본"):
        answer(world.first["run_id"], reply, world.build(), Silent())
    # 다시 열어도 사람이 확인하기 전에는 이어 가지 않는다
    with pytest.raises(ManualRequiredError):
        proceed(world.first["run_id"], world.build(), Silent())
    assert "P04" not in {node for node, _ in world.events()}
    assert world.adoptions() == []


@pytest.mark.parametrize("change", [revise, move])
def test_rejection_is_kept_even_if_the_source_was_replaced(
    world: World, change: Callable[[World], None]
) -> None:
    link(world)
    waiting = start(world.first, world.build(), Silent())
    change(world)
    reply = world.reply(waiting.interrupts[0].value, "reject")
    ended = answer(world.first["run_id"], reply, world.build(), Silent())
    assert run_status(ended) == "DISCARDED"
    assert world.adoptions() == [("ADMIN", "REJECTED", "admin")]


@pytest.mark.parametrize("change", [revise, move])
def test_source_replaced_just_before_saving_the_adoption_is_not_adopted(
    world: World, monkeypatch: pytest.MonkeyPatch, change: Callable[[World], None]
) -> None:
    link(world)
    waiting = start(world.first, world.build(), Silent())
    check = AdoptionNode.check

    def check_then_change(self: AdoptionNode, s: State) -> AdoptionCheck:
        found = check(self, s)
        assert found["result"] == "ADOPTED"
        change(world)
        return found

    monkeypatch.setattr(AdoptionNode, "check", check_then_change)
    reply = world.reply(waiting.interrupts[0].value, "approve")
    with pytest.raises(ManualRequiredError, match="최신 판본"):
        answer(world.first["run_id"], reply, world.build(), Silent())
    assert "P04" not in {node for node, _ in world.events()}
    assert world.adoptions() == []


@pytest.mark.parametrize("change", [revise, move])
def test_adopted_til_is_not_read_after_its_source_is_replaced(
    world: World, change: Callable[[World], None]
) -> None:
    link(world)
    run_id = world.first["run_id"]
    waiting = start(world.first, world.build(), Silent())
    # 바뀐 것이 없으면 채택하고 P04까지 간다
    with pytest.raises(RetryableError, match="연결하지 않은"):
        answer(run_id, world.reply(waiting.interrupts[0].value, "approve"), world.build(), Silent())
    assert ("P04", "STARTED") in world.events()
    with open_run(run_id) as saver:
        saved = world.build()(saver).get_state({"configurable": {"thread_id": run_id}})
    state = cast(State, saved.values)

    # P04, P05와 시간표(M02)가 함께 쓰는 load_til이다
    evidence = AdoptionEvidenceReader(files=world.files)
    sent: list[str] = []

    class Files:
        def read_til(self, file_id: str, sha256: str, sharing: str) -> str:
            sent.append(file_id)
            return str(world.files.docs[file_id]["content"].decode())

    load_til = TilReader(evidence, Files())  # type: ignore[arg-type]
    assert load_til(state).ref.key == state["normalized_ref"]
    change(world)
    with pytest.raises(ManualRequiredError, match="최신 판본"):
        load_til(state)
    assert len(sent) == 1
    assert world.adoptions() == [("ADMIN", "APPROVED", "admin")]


def test_unlinked_source_keeps_its_old_behaviour(world: World) -> None:
    waiting = start(world.first, world.build(), Silent())
    revise(world)
    reply = world.reply(waiting.interrupts[0].value, "approve")
    with pytest.raises(RetryableError, match="연결하지 않은"):
        answer(world.first["run_id"], reply, world.build(), Silent())
    assert world.adoptions() == [("ADMIN", "APPROVED", "admin")]


def test_other_settings_cannot_start_a_run(world: World) -> None:
    with pytest.raises(FatalError, match="설정"):
        start(world.first, world.build("2"), Silent())
    assert world.calls == (0, 0)
    assert world.events() == []
    waiting = start(world.first, world.build("1"), Silent())
    assert waiting.interrupts[0].value["stage"] == "H00"


@pytest.mark.parametrize(("decision", "kept"), [("approve", "APPROVED"), ("reject", "REJECTED")])
def test_other_settings_do_not_consume_the_admin_answer(
    world: World, decision: str, kept: str
) -> None:
    run_id = world.first["run_id"]
    waiting = start(world.first, world.build(), Silent())
    reply = world.reply(waiting.interrupts[0].value, decision)
    before = world.events()
    with pytest.raises(FatalError, match="설정"):
        answer(run_id, reply, world.build("2"), Silent())
    assert world.adoptions() == []
    assert world.events() == before
    still = proceed(run_id, world.build(), Silent())
    assert still.interrupts == waiting.interrupts
    assert still.values.get("answers", []) == []

    # 맞는 설정이면 같은 답을 그대로 받는다
    with suppress(RetryableError):  # 승인하면 아직 잇지 않은 P04에서 멈춘다
        answer(run_id, reply, world.build(), Silent())
    assert world.adoptions() == [("ADMIN", kept, "admin")]


@pytest.mark.parametrize(("decision", "kept"), [("approve", "APPROVED"), ("reject", "REJECTED")])
def test_other_settings_cannot_finish_an_interrupted_adoption(
    world: World, monkeypatch: pytest.MonkeyPatch, decision: str, kept: str
) -> None:
    def broken(*_: object) -> None:
        raise RetryableError("저장하기 직전에 끊김")

    run_id = world.first["run_id"]
    waiting = start(world.first, world.build(), Silent())
    with monkeypatch.context() as patch:
        patch.setattr(adoptions, "save", broken)
        with pytest.raises(RetryableError, match="끊김"):
            answer(
                run_id,
                world.reply(waiting.interrupts[0].value, decision),
                world.build(),
                Silent(),
            )
    with pytest.raises(FatalError, match="설정"):
        proceed(run_id, world.build("2"), Silent())
    assert world.adoptions() == []

    with suppress(RetryableError):
        proceed(run_id, world.build(), Silent())
    assert world.adoptions() == [("ADMIN", kept, "admin")]


def test_preserved_comparison_auto_adopts_and_reaches_p04_without_h00(world: World) -> None:
    world.evaluator = ScriptedLLM(_comparing_evaluator("preserved"))
    build = til_build(
        build_til_nodes(
            files=world.files,
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=world.folder,
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "작성자",
            author=ModelBinding(world.author, "tera", *AUTHOR_DEST),
            evaluator=ModelBinding(world.evaluator, "sol", *EVAL_DEST),
            approved_destinations=APPROVED,
        ),
        config_rev="1",
    )
    with pytest.raises(RetryableError, match="연결하지 않은"):
        start(world.first, build, Silent())

    assert ("P04", "STARTED") in world.events()
    assert ("H00", "WAITING") not in world.events()
    assert _comparison_calls(world.evaluator) == 1
    ((cid, doc_id, version, finding, passed, evaluator),) = world.comparisons()
    assert (version, finding, passed, evaluator) == (1, "preserved", True, "sol")
    assert doc_id.startswith("TIL-")
    assert world.adoption_details() == [("SYSTEM", "APPROVED", cid, RULE, True)]


@pytest.mark.parametrize(
    ("finding", "expected_passed"),
    [
        ("omission", False),
        ("error", False),
        ("unknown", None),
        (None, None),
    ],
)
def test_non_preserved_or_timeout_comparison_waits_at_h00_and_persists_on_approval(
    world: World, finding: str | None, expected_passed: bool | None
) -> None:
    world.evaluator = ScriptedLLM(_comparing_evaluator(finding))
    waiting = start(world.first, world.build(compare_originals=True), Silent())

    assert run_status(waiting) == "HELD"
    assert waiting.interrupts[0].value["stage"] == "H00"
    assert _comparison_calls(world.evaluator) == 1
    comparisons = world.comparisons()
    if finding is None:
        assert comparisons == []
        expected_id, expected_rule = None, None
    else:
        assert len(comparisons) == 1
        expected_id, _, _, saved_finding, saved_passed, _ = comparisons[0]
        assert (saved_finding, saved_passed) == (finding, expected_passed)
        expected_rule = RULE

    reply = world.reply(waiting.interrupts[0].value, "approve")
    with pytest.raises(RetryableError, match="연결하지 않은"):
        answer(world.first["run_id"], reply, world.build(compare_originals=True), Silent())
    assert ("P04", "STARTED") in world.events()
    assert world.adoption_details() == [
        ("ADMIN", "APPROVED", expected_id, expected_rule, expected_passed)
    ]


def test_crash_after_saving_comparison_reuses_saved_row_on_proceed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.evaluator = ScriptedLLM(_comparing_evaluator("preserved"))
    real_save = pipeline._save_comparison
    crashed = False

    def save_then_crash(run_id: str, result: Any, evaluator: str) -> None:
        nonlocal crashed
        real_save(run_id, result, evaluator)
        if not crashed:
            crashed = True
            raise RetryableError("체크포인트 저장 직전 중단")

    monkeypatch.setattr(pipeline, "_save_comparison", save_then_crash)
    with pytest.raises(RetryableError, match="중단"):
        start(world.first, world.build(compare_originals=True), Silent())
    assert len(world.comparisons()) == 1
    assert _comparison_calls(world.evaluator) == 1

    # 재실행하면 저장된 비교 행을 먼저 읽어 비교 AI를 다시 부르지 않는다
    with pytest.raises(RetryableError, match="연결하지 않은"):
        proceed(world.first["run_id"], world.build(compare_originals=True), Silent())
    assert _comparison_calls(world.evaluator) == 1
    ((cid, _, _, _, _, _),) = world.comparisons()
    assert world.adoption_details() == [("SYSTEM", "APPROVED", cid, RULE, True)]


def _revise_once(world: World) -> None:
    first_fact, second_fact = _draft_payload()["facts"]

    def author(prompt: str) -> str:
        facts = [second_fact] if refine_node.REVISE in prompt else [first_fact, second_fact]
        return json.dumps(_draft_payload(facts=facts), ensure_ascii=False)

    def review_base(prompt: str) -> str:
        if prompt.startswith(review_node.COMPARE) or first_fact["text"] not in prompt:
            return str(_default_evaluator(prompt))
        return json.dumps(_judge_payload(prompt, f1={"support": "MISSING"}), ensure_ascii=False)

    world.author = ScriptedLLM(author)
    world.evaluator = ScriptedLLM(_comparing_evaluator("preserved", base=review_base))


def test_revised_v2_compares_v1_first_and_auto_adopts_v2(world: World) -> None:
    _revise_once(world)
    with pytest.raises(RetryableError, match="연결하지 않은"):
        start(world.first, world.build(compare_originals=True), Silent())

    assert _comparison_calls(world.evaluator) == 1
    ((cid, _, version, finding, passed, _),) = world.comparisons()
    assert (version, finding, passed) == (1, "preserved", True)
    assert world.adoption_details() == [("SYSTEM", "APPROVED", cid, RULE, True)]
    with open_run(world.first["run_id"]) as saver:
        saved = world.build(compare_originals=True)(saver).get_state(
            {"configurable": {"thread_id": world.first["run_id"]}}
        )
    assert saved.values["normalized_ref"].endswith("@2")


def test_newer_comparison_after_auto_adoption_asks_admin_h00(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.evaluator = ScriptedLLM(_comparing_evaluator("preserved"))
    real_save = AdoptionNode.save
    crashed = False

    def save_then_crash(self: AdoptionNode, target: Any) -> None:
        nonlocal crashed
        real_save(self, target)
        if not crashed:
            crashed = True
            raise RetryableError("자동 채택 직후 중단")

    with monkeypatch.context() as patch:
        patch.setattr(AdoptionNode, "save", save_then_crash)
        with pytest.raises(RetryableError, match="중단"):
            start(world.first, world.build(compare_originals=True), Silent())
    ((first_cid, _, _, _, _, _),) = world.comparisons()
    assert world.adoption_details() == [("SYSTEM", "APPROVED", first_cid, RULE, True)]

    with open_run(world.first["run_id"]) as saver:
        snap = world.build(compare_originals=True)(saver).get_state(
            {"configurable": {"thread_id": world.first["run_id"]}}
        )
    state = cast(State, snap.values)
    raw_doc, _, raw_ver = state["normalized_ref"].partition("@")
    ref = DocumentRef(document_id=raw_doc, version=int(raw_ver))
    evidence = AdoptionEvidenceReader(
        files=world.files,
        read_comparison=lambda first, sources: _latest_comparison(first, sources),
    )
    current, content = evidence._read_stored_til(ref)
    first, _ = evidence._read_first(ref, current, content)
    newer = original_judge.OriginalJudge(
        reader=evidence,
        destinations=APPROVED,
        model=refine_node.RefineModel(world.evaluator, *EVAL_DEST),
        author="tera",
        evaluator="sol",
    )(ref)
    assert newer is not None and newer.comparison.comparison_id != first_cid
    with connect() as conn:
        original_comparisons.save(conn, run_id=world.first["run_id"], result=newer, evaluator="sol")

    waiting = proceed(world.first["run_id"], world.build(compare_originals=True), Silent())
    assert run_status(waiting) == "HELD"
    assert waiting.interrupts[0].value["stage"] == "H00"
    assert waiting.values["til_basis"]["comparison_id"] == newer.comparison.comparison_id
    assert waiting.interrupts[0].value["basis_sha256"] == waiting.values["til_basis_sha256"]
    assert first.version == 1


@pytest.mark.parametrize("revoke", ["sharing", "first_block"])
def test_sharing_revoked_or_first_block_skips_comparison_ai_and_blocks(
    world: World, monkeypatch: pytest.MonkeyPatch, revoke: str
) -> None:
    run_id = world.first["run_id"]
    real_review = review_node.ReviewNode.__call__

    def review_then_mutate(self: review_node.ReviewNode, s: State) -> Any:
        update = real_review(self, s)
        with connect() as conn:
            if revoke == "sharing":
                conn.execute(
                    "update uploaded_files set sharing = 'FORBIDDEN' where uploaded_by = %s",
                    (run_id,),
                )
            else:
                row = conn.execute(
                    "select document_id, version, rubric_version, evaluator, sha256, decision"
                    " from til_evaluations where run_id = %s order by created_at desc limit 1",
                    (run_id,),
                ).fetchone()
                assert row is not None
                doc_id, version, rubric, evaluator, digest, decision = row
                til_evaluations.save(
                    conn,
                    TilEvaluation(
                        evaluation_id=f"block-{os.urandom(4).hex()}",
                        run_id=run_id,
                        rubric_version=rubric,
                        evaluator=evaluator,
                        document_id=doc_id,
                        version=version,
                        sha256=digest,
                        decision=decision,
                        release="BLOCK",
                    ),
                )
        return update

    monkeypatch.setattr(review_node.ReviewNode, "__call__", review_then_mutate)
    world.evaluator = ScriptedLLM(_comparing_evaluator("preserved"))
    ended = start(world.first, world.build(compare_originals=True), Silent())
    assert ended.values["til_adoption"] == "BLOCK"
    assert run_status(ended) == "HELD"
    assert _comparison_calls(world.evaluator) == 0
    assert world.comparisons() == []
    assert world.adoptions() == []


def _latest_comparison(first: Any, sources: Any) -> OriginalComparison | None:
    with connect() as conn:
        return original_comparisons.latest(conn, first, sources)

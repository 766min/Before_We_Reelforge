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
)

from adapters import adoptions, migrate, uploads
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.uploads import NewFile
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge.adoption_evidence import AdoptionEvidenceReader
from reelforge.adoption_node import AdoptionNode
from reelforge.graph import run_status
from reelforge.intake_node import make_dedup_key
from reelforge.pipeline import til_build
from reelforge.refine_node import CATEGORIES
from reelforge.runs import Build, answer, proceed, start
from reelforge.state import AdoptionCheck, Input, State
from reelforge.til_pipeline import ModelBinding, build_til_nodes
from reelforge.til_reader import TilReader

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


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

    def build(self, config_rev: str = "1") -> Build:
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
                *("til_adoptions", "til_evaluations", "external_resources"),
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

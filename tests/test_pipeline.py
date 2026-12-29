"""실제 A01·P01·P02·ADOPT를 runs로 돌린다. AI와 Drive만 가짜다. 시험용 DB는 CI에만 있다."""

import os
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
)

from adapters import adoptions, migrate, uploads
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.uploads import NewFile
from common.exceptions import FatalError, RetryableError
from reelforge.graph import run_status
from reelforge.intake_node import make_dedup_key
from reelforge.pipeline import til_build
from reelforge.refine_node import CATEGORIES
from reelforge.runs import Build, answer, proceed, start
from reelforge.state import Input
from reelforge.til_pipeline import ModelBinding, build_til_nodes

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

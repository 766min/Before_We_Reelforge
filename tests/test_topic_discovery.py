"""변경된 학습 질문 탐지와 최신 유효 원문 배치 구성·커서·스케줄 연동을 검증한다."""

import json
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]
from test_til_pipeline import (  # type: ignore[import-not-found]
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

from adapters import learning_topics, migrate, run_records, uploads
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.uploads import NewFile, Source
from common.exceptions import FatalError, RetryableError
from ports.files import Sharing
from ports.notifier import Notifier
from reelforge import schedule
from reelforge.adoption_evidence import AdoptionEvidenceReader, _ParsedMarkdown
from reelforge.graph import RunStatus, run_status
from reelforge.pipeline import til_build
from reelforge.refine_node import CATEGORIES
from reelforge.runs import Build, Graph
from reelforge.state import Input, State
from reelforge.til_pipeline import ModelBinding, build_til_nodes
from reelforge.til_runner import TilBatchRunner, TopicBatch, batch_dedup_key
from reelforge.topic_discovery import (
    TERMINAL_STATUSES,
    DiscoveredTopic,
    DiscoveryResult,
    EmptyTopic,
    TopicDiscoveryRunner,
    build_discovery_runner,
    build_discovery_schedule,
    discover_batches,
    discover_topics,
    is_batch_started,
    mark_topic_completed,
)

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class _Quiet:
    def send(self, text: str) -> None:
        pass


QUIET = _Quiet()


def _source(
    source_id: str,
    revision: str = "r1",
    *,
    topic_id: str = "topic-1",
    sharing: Sharing = "ALLOWED",
    status: uploads.Status = "SAVED",
    drive_file_id: str | None = "drive-1",
    deleted_at: datetime | None = None,
    uploaded_by: str = "user-1",
) -> Source:
    return Source(
        source_namespace="upload",
        source_id=source_id,
        revision=revision,
        upload_id=f"up-{source_id}-{revision}",
        file_number=1,
        sha256=sha256(f"{source_id}@{revision}".encode()).hexdigest(),
        status=status,
        drive_file_id=drive_file_id,
        sharing=sharing,
        sharing_decided_at=None if sharing == "UNKNOWN" else datetime(2026, 12, 28, tzinfo=UTC),
        uploaded_by=uploaded_by,
        sharing_decided_by=None if sharing == "UNKNOWN" else uploaded_by,
        topic_id=topic_id,
        deleted_at=deleted_at,
    )


def _in_memory_start(saver: InMemorySaver) -> Any:
    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        graph = build(saver)
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        graph.invoke(cast(State, first), config)
        return graph.get_state(config)

    return start


# ---- 단위 테스트 (DB 없음) ----


def test_discover_topics_excludes_invalid_latest_revisions_without_fallback() -> None:
    latest_by_topic: dict[str, list[Source]] = {
        "topic-1": [
            _source("S10", "r2", topic_id="topic-1", sharing="ALLOWED"),
            _source("S11", "r2", topic_id="topic-1", sharing="FORBIDDEN"),
            _source("S12", "r2", topic_id="topic-1", deleted_at=datetime(2026, 12, 28, tzinfo=UTC)),
            _source("S13", "r2", topic_id="topic-1", status="FAILED", drive_file_id=None),
            _source("S14", "r2", topic_id="topic-1", status="PENDING", drive_file_id=None),
            _source("S15", "r1", topic_id="topic-1", status="SAVED", drive_file_id=""),
            # A01이 멈추는 원문이 섞이면 질문 전체가 정제되지 않는다
            replace(_source("S16", topic_id="topic-1"), sharing_decided_by="user-9"),
            replace(_source("S17", topic_id="topic-1"), sharing_decided_at=None),
        ],
        "topic-2": [
            _source("S20", "r2", topic_id="topic-2", sharing="FORBIDDEN"),
            _source("S21", "r1", topic_id="topic-2", deleted_at=datetime(2026, 12, 28, tzinfo=UTC)),
        ],
    }

    result = discover_topics(
        read_changed=lambda: [("topic-1", 10), ("topic-2", 11)],
        read_latest=lambda tid: latest_by_topic[tid],
    )

    assert result.batches == (TopicBatch(topic_id="topic-1", source_refs=("upload/S10@r2",)),)
    assert [(item.batch.topic_id, item.change_id) for item in result.topics] == [("topic-1", 10)]
    assert len(result.empty_topics) == 1
    assert result.empty_topics[0].topic_id == "topic-2"
    assert result.empty_topics[0].change_id == 11
    assert [s.source_id for s in result.empty_topics[0].latest_sources] == ["S20", "S21"]
    assert (
        discover_batches(
            read_changed=lambda: [("topic-1", 10), ("topic-2", 11)],
            read_latest=lambda tid: latest_by_topic[tid],
        )
        == result.batches
    )


def test_discover_topics_propagates_db_errors() -> None:
    def fail_changed() -> Sequence[tuple[str, int]]:
        raise RetryableError("DB 연결 실패")

    def fail_latest(topic_id: str) -> Sequence[Source]:
        raise FatalError("조회 실패")

    with pytest.raises(RetryableError, match="DB 연결 실패"):
        discover_topics(read_changed=fail_changed, read_latest=lambda _: ())

    with pytest.raises(FatalError, match="조회 실패"):
        discover_topics(read_changed=lambda: [("topic-1", 1)], read_latest=fail_latest)


def test_runner_advances_cursor_only_on_terminal_statuses_and_empty_topics() -> None:
    completed: list[tuple[str, int, str | None]] = []
    started_keys: set[str] = set()

    def record_complete(topic_id: str, change_id: int, status: RunStatus | str | None) -> bool:
        if status is not None and status not in TERMINAL_STATUSES:
            return False
        completed.append((topic_id, change_id, status))
        return True

    batches = DiscoveryResult(
        topics=(
            DiscoveredTopic(TopicBatch("topic-pub", ("upload/S01@r1",)), 10, (_source("S01"),)),
            DiscoveredTopic(TopicBatch("topic-dis", ("upload/S02@r1",)), 11, (_source("S02"),)),
            DiscoveredTopic(TopicBatch("topic-comp", ("upload/S03@r1",)), 12, (_source("S03"),)),
            DiscoveredTopic(TopicBatch("topic-held", ("upload/S04@r1",)), 13, (_source("S04"),)),
            DiscoveredTopic(TopicBatch("topic-wait", ("upload/S05@r1",)), 14, (_source("S05"),)),
            DiscoveredTopic(TopicBatch("topic-fail", ("upload/S06@r1",)), 15, (_source("S06"),)),
        ),
        empty_topics=(EmptyTopic("topic-empty", 16, ()),),
    )

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        tid = first["topic_id"]
        if tid == "topic-fail":
            raise RetryableError("실행 실패")
        started_keys.add(first["dedup_key"])
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        if tid == "topic-pub":
            return StateSnapshot(
                {**first, "publication": "PUBLISHED"}, (), config, None, None, None, (), ()
            )
        if tid == "topic-dis":
            return StateSnapshot(dict(first), (), config, None, None, None, (), ())
        if tid == "topic-comp":
            return StateSnapshot(
                {
                    **first,
                    "approval_digest": "d",
                    "cleanup_verified": True,
                    "publication": "FAILED",
                },
                (),
                config,
                None,
                None,
                None,
                (),
                (),
            )
        if tid == "topic-held":
            return StateSnapshot(
                {**first, "til_status": "HOLD"}, (), config, None, None, None, (), ()
            )
        return StateSnapshot(dict(first), ("H02",), config, None, None, None, (), ())

    runner = TopicDiscoveryRunner(
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-1",
        discover=lambda: batches,
        is_already_started=lambda key: key in started_keys,
        start_run=start,
        complete_topic=record_complete,
        read_run_status=lambda key: None,
    )
    summary = runner()
    assert (summary.started_count, summary.skipped_count, summary.failed_count) == (5, 0, 1)
    assert completed == [
        ("topic-pub", 10, "PUBLISHED"),
        ("topic-dis", 11, "DISCARDED"),
        ("topic-comp", 12, "COMPENSATED"),
        ("topic-empty", 16, "DISCARDED"),
    ]

    # 재실행 시 이미 시작한 키는 SKIPPED 되며, 대기 중이었던 항목이 종료 상태면 커서를 올린다
    completed.clear()
    held_key = batch_dedup_key("topic-held", ("upload/S04@r1",), "cfg-1")
    runner2 = TopicDiscoveryRunner(
        build=runner.build,
        notifier=QUIET,
        config_rev="cfg-1",
        discover=lambda: DiscoveryResult(
            topics=(
                DiscoveredTopic(
                    TopicBatch("topic-held", ("upload/S04@r1",)), 13, (_source("S04"),)
                ),
                DiscoveredTopic(
                    TopicBatch("topic-wait", ("upload/S05@r1",)), 14, (_source("S05"),)
                ),
            ),
            empty_topics=(),
        ),
        is_already_started=lambda key: key in started_keys,
        start_run=start,
        complete_topic=record_complete,
        read_run_status=lambda key: "PUBLISHED" if key == held_key else "PENDING_APPROVAL",
    )
    summary2 = runner2()
    assert (summary2.started_count, summary2.skipped_count, summary2.failed_count) == (0, 2, 0)
    assert completed == [("topic-held", 13, "PUBLISHED")]


def test_mark_topic_completed_rejects_invalid_inputs() -> None:
    with pytest.raises(FatalError, match="주제 ID"):
        mark_topic_completed("Bad_Topic", 1)
    with pytest.raises(FatalError, match="변경 커서"):
        mark_topic_completed("topic-1", -1)
    assert mark_topic_completed("topic-1", 1, None) is False


def test_adoption_evidence_treats_deleted_source_as_unknown() -> None:
    deleted = _source("S01", "r1", deleted_at=datetime(2026, 12, 28, tzinfo=UTC))
    reader = AdoptionEvidenceReader(files=MemoryFiles(), find_source=lambda *_: deleted)
    parsed = _ParsedMarkdown(
        source_namespace="upload",
        sources=(("S01", "r1"),),
        question="질문",
        answer="답",
        conditions="조건",
        written_refs=("v1",),
    )
    (shared,) = reader._read_sources(parsed)
    assert shared.sharing == "UNKNOWN"


def test_wiring_helper_preserves_a01_p01_and_stops_before_b01_on_re_refinement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saver = InMemorySaver()
    b01_called = False
    schedule_rows: dict[str, str] = {}

    def write(key: str, value: str, updated_by: str) -> None:
        schedule_rows.update({key: value, "updated_by": updated_by})

    def advance(key: str, value: str, updated_by: str, *, given: tuple[str, str, str]) -> bool:
        other, expected, default = given
        new = schedule_rows.get(key, "") < value and schedule_rows.get(other, default) == expected
        if new:
            schedule_rows[key] = value
        return new

    monkeypatch.setattr(settings_mod(), "read", schedule_rows.get)
    monkeypatch.setattr(settings_mod(), "write", write)
    monkeypatch.setattr(settings_mod(), "advance", advance)
    monkeypatch.delenv("SCAN_CRON", raising=False)
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-28T00:00:00+09:00")

    def guard_b01(s: State) -> dict[str, object]:
        nonlocal b01_called
        b01_called = True
        return {}

    run = Run((80, 59, 58), B01=guard_b01)

    def build_graph_with_a01_p01(checkpointer: BaseCheckpointSaver[Any]) -> Graph:
        return cast(Graph, run.app.builder.compile(checkpointer=checkpointer))

    til = build_til_nodes(
        files=MemoryFiles(),
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda _: "docker",
        contributor=lambda _: "작성자",
        author=ModelBinding(ScriptedLLM(_default_author), "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(ScriptedLLM(_default_evaluator), "sol", *EVAL_DEST),
        approved_destinations=APPROVED,
    )
    # til_build는 A01과 P01/P02를 그대로 두고 P04부터 끊어 B01 전에 멈춘다
    til_only_runner = build_discovery_runner(
        notifier=QUIET,
        config_rev="cfg-1",
        til=til,
        discover=lambda: DiscoveryResult((), ()),
        is_already_started=lambda _: False,
    )
    assert til_only_runner() == til_only_runner()

    rounds = iter(
        [
            DiscoveryResult(
                topics=(
                    DiscoveredTopic(
                        TopicBatch("topic-a", ("upload/S10@r1",)), 1, (_source("S10", "r1"),)
                    ),
                ),
                empty_topics=(),
            ),
            DiscoveryResult(
                topics=(
                    DiscoveredTopic(
                        TopicBatch("topic-a", ("upload/S10@r2",)), 2, (_source("S10", "r2"),)
                    ),
                ),
                empty_topics=(),
            ),
        ]
    )
    scan = build_discovery_schedule(
        notifier=QUIET,
        config_rev="cfg-1",
        build=build_graph_with_a01_p01,
        discover=lambda: next(rounds),
        is_already_started=lambda _: False,
        start_run=_in_memory_start(saver),
        complete_topic=lambda *_: False,
        read_run_status=lambda _: None,
    )
    scan.sync()
    scan._fire("0 0 * * *")
    # 두 번째 회차에서 재정제가 돌아도 H02에서 멈추고 B01은 호출되지 않는다
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-28T06:00:00+09:00")
    scan._fire("0 0 * * *")

    assert "A01" in run.calls and "P01" in run.calls and "M03" in run.calls
    assert b01_called is False


def settings_mod() -> Any:
    from adapters import settings

    return settings


# ---- PG16 통합 테스트 ----


@dataclass
class PgWorld:
    me: str
    other: str
    code: str
    files: MemoryFiles
    created_topics: list[str]
    created_runs: list[str]

    def md(
        self,
        body: str,
        *,
        sharing: Sharing = "ALLOWED",
        name: str = "til.md",
        revises: str | None = None,
        topic_id: str | None = None,
        question: str | None = None,
        category: str | None = None,
    ) -> NewFile:
        return NewFile(
            name=name,
            content=f"# {self.me}\n\n{body}\n".encode(),
            sharing=sharing,
            revises=revises,
            topic_id=topic_id,
            question=question,
            category=category,
        )

    def upload_saved(self, seq: int, file: NewFile, *, by: str | None = None) -> Source:
        actor = by or self.me
        (src,) = uploads.add(f"{self.me}-{seq}", actor, [file])
        assert src is not None
        drive_id = f"{self.me}-drive-{seq}"
        self.files.raw_tils[drive_id] = (file.content.decode("utf-8"), src.sha256)
        uploads.saved(src, drive_id)
        found = uploads.find(src.source_namespace, src.source_id, src.revision)
        assert found is not None
        return found


@pytest.fixture
def pg_world(monkeypatch: pytest.MonkeyPatch) -> Iterator[PgWorld]:
    migrate.run()
    code = "TD" + os.urandom(3).hex().upper()
    me = code.lower()
    other = f"{me}-other"
    monkeypatch.setitem(CATEGORIES, "docker", code)
    with connect() as conn:
        for uid, name in ((me, f"작성자{code}"), (other, f"동료{code}")):
            conn.execute(
                "insert into users (user_id, email, google_sub, role, name)"
                " values (%s, %s, %s, 'USER', %s)",
                (uid, f"{uid}@example.com", uid, name),
            )
    world = PgWorld(
        me=me,
        other=other,
        code=code,
        files=MemoryFiles(),
        created_topics=[],
        created_runs=[],
    )
    try:
        yield world
    finally:
        for run_id in world.created_runs:
            with open_run(run_id) as saver:
                saver.delete_thread(run_id)
        with connect() as conn:
            if world.created_runs:
                for table in (
                    "til_adoptions",
                    "til_evaluations",
                    "external_resources",
                    "execution_events",
                    "workflow_runs",
                ):
                    conn.execute(
                        f"delete from {table} where run_id = any(%s)", (world.created_runs,)
                    )
            conn.execute(
                "delete from document_version_requests where document_id like %s",
                (f"TIL-{code}%",),
            )
            conn.execute(
                "delete from document_versions where document_id like %s", (f"TIL-{code}%",)
            )
            conn.execute(
                "delete from document_registry where document_id like %s", (f"TIL-{code}%",)
            )
            conn.execute("delete from uploaded_files where uploaded_by = any(%s)", ([me, other],))
            if world.created_topics:
                conn.execute(
                    "delete from learning_topic_discoveries where topic_id = any(%s)",
                    (world.created_topics,),
                )
                conn.execute(
                    "delete from learning_topic_changes where topic_id = any(%s)",
                    (world.created_topics,),
                )
                conn.execute(
                    "delete from learning_topics where topic_id = any(%s)",
                    (world.created_topics,),
                )
            conn.execute("delete from users where user_id = any(%s)", ([me, other],))


@needs_db
def test_five_round_regression_and_exact_refs_on_pg16(pg_world: PgWorld) -> None:
    """두 주제 첫 등록 → 무변경 → 한 주제 추가·수정 → 일부 삭제·공유 철회 → 마지막 원문 제외."""
    with connect() as conn:
        topic_a = learning_topics.create(conn, f"{pg_world.me} 질문 A", "docker").topic_id
        topic_b = learning_topics.create(conn, f"{pg_world.me} 질문 B", "docker").topic_id
    pg_world.created_topics.extend([topic_a, topic_b])

    # 1회차: A(S10, S11), B(S20) 등록
    s10 = pg_world.upload_saved(1, pg_world.md("A 원문 10 r1", topic_id=topic_a))
    s11 = pg_world.upload_saved(2, pg_world.md("A 원문 11 r1", topic_id=topic_a))
    s20 = pg_world.upload_saved(3, pg_world.md("B 원문 20 r1", topic_id=topic_b))

    def fake_terminal_start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        pg_world.created_runs.append(first["run_id"])
        run_records.set_status(first["run_id"], "PUBLISHED")
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        return StateSnapshot(
            {**first, "publication": "PUBLISHED"}, (), config, None, None, None, (), ()
        )

    runner = build_discovery_runner(
        notifier=QUIET,
        config_rev="cfg-5round",
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        start_run=fake_terminal_start,
    )

    counts: list[int] = []
    refs_per_round: list[dict[str, list[str]]] = []

    def run_round() -> None:
        found = discover_topics()
        refs_per_round.append(
            {item.batch.topic_id: list(item.batch.source_refs) for item in found.topics}
        )
        summary = runner()
        counts.append(summary.started_count)

    # Round 1: 2 new batches
    run_round()
    # Round 2: no change -> 0 new batches
    run_round()
    # Round 3: Topic A adds S12 and revises S10 to r2 -> 1 new batch
    s12 = pg_world.upload_saved(4, pg_world.md("A 원문 12 r1", topic_id=topic_a))
    pg_world.upload_saved(5, pg_world.md("A 원문 10 r2", revises=s10.source_id))
    run_round()
    # Round 4: Topic A deletes S11 and forbids S12 -> 1 new batch (only S10@r2)
    uploads.delete_source(pg_world.me, s11.source_id)
    uploads.add(
        f"{pg_world.me}-6",
        pg_world.me,
        [pg_world.md("A 원문 12 r1", sharing="FORBIDDEN", topic_id=topic_a)],
    )
    run_round()
    # Round 5: Exclude last source S10 -> 0 new batches (empty topic)
    uploads.delete_source(pg_world.me, s10.source_id)
    found_r5 = discover_topics()
    assert [e.topic_id for e in found_r5.empty_topics] == [topic_a]
    run_round()

    assert counts == [2, 0, 1, 1, 0]
    assert refs_per_round == [
        {
            topic_a: sorted([f"upload/{s10.source_id}@r1", f"upload/{s11.source_id}@r1"]),
            topic_b: [f"upload/{s20.source_id}@r1"],
        },
        {},
        {
            topic_a: sorted(
                [
                    f"upload/{s10.source_id}@r2",
                    f"upload/{s11.source_id}@r1",
                    f"upload/{s12.source_id}@r1",
                ]
            )
        },
        {topic_a: [f"upload/{s10.source_id}@r2"]},
        {},
    ]
    # 빈 주제 처리 후 재실행해도 무변경이므로 0건 유지
    assert discover_topics().batches == ()
    assert discover_topics().empty_topics == ()


@needs_db
def test_no_fallback_on_pg16_and_unlinked_and_topic_move(pg_world: PgWorld) -> None:
    with connect() as conn:
        topic_old = learning_topics.create(conn, f"{pg_world.me} 이동 전", "docker").topic_id
        topic_new = learning_topics.create(conn, f"{pg_world.me} 이동 후", "docker").topic_id
    pg_world.created_topics.extend([topic_old, topic_new])

    # 미연결(topic_id IS NULL) 원문은 탐지되지 않는다
    unlinked = pg_world.upload_saved(1, pg_world.md("미연결 원문", topic_id=None))
    assert unlinked.topic_id is None
    assert all(unlinked.source_id not in b.source_refs for b in discover_batches())

    # r1은 ALLOWED/SAVED, r2가 PENDING/FAILED/FORBIDDEN/DELETED면 r1으로 대체하지 않는다
    s_keep = pg_world.upload_saved(2, pg_world.md("유지 원문", topic_id=topic_old))
    s_pend = pg_world.upload_saved(3, pg_world.md("대기 원문 r1", topic_id=topic_old))
    (r2_pend,) = uploads.add(
        f"{pg_world.me}-4", pg_world.me, [pg_world.md("대기 원문 r2", revises=s_pend.source_id)]
    )
    assert r2_pend and r2_pend.status == "PENDING"
    found = {item.batch.topic_id: item for item in discover_topics().topics}
    assert found[topic_old].batch.source_refs == (f"upload/{s_keep.source_id}@r1",)

    # r2가 FAILED로 바뀌어도 r1으로 대체하지 않는다
    uploads.failed(r2_pend)
    found_failed = {item.batch.topic_id: item for item in discover_topics().topics}
    assert found_failed[topic_old].batch.source_refs == (f"upload/{s_keep.source_id}@r1",)

    # r1은 ALLOWED, r2가 FORBIDDEN이면 r1으로 대체하지 않는다
    s_forbid = pg_world.upload_saved(5, pg_world.md("금지 원문 r1", topic_id=topic_old))
    pg_world.upload_saved(
        6, pg_world.md("금지 원문 r2", sharing="FORBIDDEN", revises=s_forbid.source_id)
    )
    found_forbid = {item.batch.topic_id: item for item in discover_topics().topics}
    assert found_forbid[topic_old].batch.source_refs == (f"upload/{s_keep.source_id}@r1",)

    # r2가 SAVED/ALLOWED된 뒤 assign_topic으로 이동하면 이전·새 질문 모두 탐지된다
    uploads.saved(r2_pend, f"{pg_world.me}-r2-saved")
    mark_topic_completed(topic_old, found_forbid[topic_old].change_id, "PUBLISHED")
    uploads.assign_topic(pg_world.me, s_pend.source_id, topic_new)

    after_move = discover_topics()
    assert {item.batch.topic_id: item.batch.source_refs for item in after_move.topics} == {
        topic_old: (f"upload/{s_keep.source_id}@r1",),
        topic_new: (f"upload/{s_pend.source_id}@r2",),
    }


@needs_db
def test_cursor_monotone_and_non_terminal_and_duplicate_delivery_pg16(pg_world: PgWorld) -> None:
    with connect() as conn:
        topic = learning_topics.create(conn, f"{pg_world.me} 커서 질문", "docker").topic_id
    pg_world.created_topics.append(topic)
    s1 = pg_world.upload_saved(1, pg_world.md("커서 원문", topic_id=topic))

    discovered = discover_topics()
    assert len(discovered.topics) == 1
    c1 = discovered.topics[0].change_id
    batch = discovered.topics[0].batch
    dedup = batch_dedup_key(batch.topic_id, batch.source_refs, "cfg-cursor")

    # FAILED 및 대기 상태는 completed_change_id를 올리지 않는다
    for non_terminal in (
        None,
        "FAILED",
        "DRAFT",
        "HELD",
        "PENDING_SELECT",
        "PENDING_APPROVAL",
        "SCHEDULED",
        "PUBLISHING",
        "RENDERING",
        "MANUAL_REQUIRED",
    ):
        assert mark_topic_completed(topic, c1, non_terminal) is False
    assert [item.batch.topic_id for item in discover_topics().topics] == [topic]

    # 중복 실행 방지: workflow_runs에 이미 있으면 is_batch_started가 True이며 재시작하지 않는다
    assert is_batch_started(dedup) is False
    run_id = dedup[:32]
    pg_world.created_runs.append(run_id)
    run_records.set_status(run_id, "HELD")
    assert is_batch_started(dedup) is True

    start_calls = 0

    def never_start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        nonlocal start_calls
        start_calls += 1
        raise AssertionError("already started batch must not start again")

    summary = TilBatchRunner(
        discover=discover_batches,
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-cursor",
        is_already_started=is_batch_started,
        start_run=never_start,
    )()
    assert start_calls == 0
    assert [(o.topic_id, o.status) for o in summary.outcomes] == [(topic, "SKIPPED")]

    # 종료 상태(DISCARDED / COMPENSATED / PUBLISHED)는 단조 증가하고 뒤로 물러나지 않는다
    assert mark_topic_completed(topic, c1, "DISCARDED") is True
    assert discover_topics().topics == ()
    pg_world.upload_saved(2, pg_world.md("커서 수정", revises=s1.source_id))
    c2 = discover_topics().topics[0].change_id
    assert c2 > c1
    assert mark_topic_completed(topic, c2, "COMPENSATED") is True
    assert mark_topic_completed(topic, c1, "PUBLISHED") is True
    with connect() as conn:
        row = conn.execute(
            "select completed_change_id from learning_topic_discoveries where topic_id = %s",
            (topic,),
        ).fetchone()
    assert row == (c2,)


@needs_db
def test_re_refinement_via_scan_schedule_stops_before_b01_on_pg16(
    pg_world: PgWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    question_text = f"{pg_world.me} 재정제 질문"
    with connect() as conn:
        topic = learning_topics.create(conn, question_text, "docker").topic_id
    pg_world.created_topics.append(topic)
    s1 = pg_world.upload_saved(
        1, pg_world.md("볼륨 재정제 r1\nnamed volume은 남는다.", topic_id=topic)
    )

    schedule_rows: dict[str, str] = {}

    def advance(key: str, value: str, updated_by: str, *, given: tuple[str, str, str]) -> bool:
        other, expected, default = given
        if schedule_rows.get(key, "") < value and schedule_rows.get(other, default) == expected:
            schedule_rows[key] = value
            return True
        return False

    monkeypatch.setattr(settings_mod(), "read", schedule_rows.get)
    monkeypatch.setattr(
        settings_mod(),
        "write",
        lambda k, v, u: schedule_rows.update({k: v, "updated_by": u}),
    )
    monkeypatch.setattr(settings_mod(), "advance", advance)
    monkeypatch.delenv("SCAN_CRON", raising=False)
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-28T00:00:00+09:00")

    author = ScriptedLLM(
        lambda _: json.dumps(_draft_payload(question=question_text), ensure_ascii=False)
    )
    evaluator = ScriptedLLM(_default_evaluator)
    til = build_til_nodes(
        files=pg_world.files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda _: "docker",
        author=ModelBinding(author, "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(evaluator, "sol", *EVAL_DEST),
        approved_destinations=APPROVED,
    )

    runner = build_discovery_runner(
        notifier=QUIET,
        config_rev="cfg-pg-pipeline",
        til=til,
    )
    scan = build_discovery_schedule(
        notifier=QUIET,
        config_rev="cfg-pg-pipeline",
        til=til,
    )
    assert callable(runner)
    scan.sync()
    scan._fire("0 0 * * *")

    d1 = discover_topics().topics[0].batch
    run1_id = batch_dedup_key(d1.topic_id, d1.source_refs, "cfg-pg-pipeline")[:32]
    pg_world.created_runs.append(run1_id)
    with open_run(run1_id) as saver:
        snap1 = til_build(til, config_rev="cfg-pg-pipeline")(saver).get_state(
            {"configurable": {"thread_id": run1_id}}
        )
    assert run_status(snap1) == "HELD"  # H00 대기, B01 전 정지
    assert len(author.prompts) == 1 and len(evaluator.prompts) == 1

    # 원문 수정(r2) 후 다음 슬롯에서 재정제: 새 실행이 H00에 멈추고 B01에 도달하지 않는다
    pg_world.upload_saved(
        2, pg_world.md("볼륨 재정제 r2\nnamed volume은 남는다.", revises=s1.source_id)
    )
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-28T06:00:00+09:00")
    scan._fire("0 0 * * *")

    d2 = discover_topics().topics[0].batch
    run2_id = batch_dedup_key(d2.topic_id, d2.source_refs, "cfg-pg-pipeline")[:32]
    pg_world.created_runs.append(run2_id)
    assert run2_id != run1_id
    with open_run(run2_id) as saver:
        snap2 = til_build(til, config_rev="cfg-pg-pipeline")(saver).get_state(
            {"configurable": {"thread_id": run2_id}}
        )
    assert run_status(snap2) == "HELD"
    assert len(author.prompts) == 2 and len(evaluator.prompts) == 2

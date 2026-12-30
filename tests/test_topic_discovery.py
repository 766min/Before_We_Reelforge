"""변경된 학습 질문 탐지와 최신 유효 원문 배치 구성·커서·스케줄 연동을 검증한다."""

import json
import os
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest
from langchain_core.runnables import RunnableConfig
from langgraph.types import StateSnapshot
from test_graph import Run  # type: ignore[import-not-found]
from test_til_pipeline import (  # type: ignore[import-not-found]
    APPROVED,
    AUTHOR_DEST,
    DRAFTS_FOLDER,
    EVAL_DEST,
    MemoryFiles,
    ScriptedLLM,
    _default_evaluator,
    _draft_payload,
)

from adapters import learning_topics, migrate, run_records, uploads
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.uploads import NewFile, Source
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.files import Sharing
from ports.notifier import Notifier
from reelforge import runs, schedule
from reelforge.adoption_evidence import AdoptionEvidenceReader, _ParsedMarkdown
from reelforge.graph import RunStatus, run_status
from reelforge.pipeline import til_build
from reelforge.refine_node import CATEGORIES
from reelforge.runs import Build, Graph
from reelforge.state import Input, State
from reelforge.til_pipeline import ModelBinding, build_til_nodes
from reelforge.til_runner import ExistingRun, TopicBatch, batch_dedup_key
from reelforge.topic_discovery import (
    TERMINAL_STATUSES,
    DiscoveredTopic,
    DiscoveryResult,
    EmptyTopic,
    TopicDiscoveryRunner,
    discover_topics,
    mark_topic_completed,
    saved_split_refs,
    topic_run_id,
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

    def record_complete(topic_id: str, change_id: int, status: RunStatus | None) -> bool:
        if status not in TERMINAL_STATUSES:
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
        new_run_id=lambda batch, key, change_id: key[:32],
        find_existing=lambda run_id, build: None,
        start_run=start,
        complete_topic=record_complete,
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
    held_id = batch_dedup_key("topic-held", ("upload/S04@r1",), "cfg-1")[:32]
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
        new_run_id=lambda batch, key, change_id: key[:32],
        find_existing=lambda run_id, build: ExistingRun(
            run_id, "PUBLISHED" if run_id == held_id else "PENDING_APPROVAL"
        ),
        start_run=start,
        complete_topic=record_complete,
        read_split_refs=lambda *_: (),
    )
    summary2 = runner2()
    assert (summary2.started_count, summary2.skipped_count, summary2.failed_count) == (0, 2, 0)
    assert completed == [("topic-held", 13, "PUBLISHED")]


def test_discover_topics_and_runner_queue_pending_splits_without_advancing_cursor() -> None:
    latest = [_source("S01", topic_id="docker"), _source("S02", topic_id="docker")]
    filtered = discover_topics(
        read_changed=lambda: [("docker", 10)],
        read_latest=lambda _: latest,
        read_pending_split=lambda tid, cid: (
            ("upload/S02@r1",) if (tid, cid) == ("docker", 10) else None
        ),
    )
    assert filtered.batches == (TopicBatch("docker", ("upload/S02@r1",)),)

    emptied = discover_topics(
        read_changed=lambda: [("docker", 10)],
        read_latest=lambda _: [
            _source("S01", topic_id="docker"),
            _source("S02", topic_id="docker", sharing="FORBIDDEN"),
        ],
        read_pending_split=lambda *_: ("upload/S02@r1",),
    )
    assert emptied.topics == ()
    assert [e.topic_id for e in emptied.empty_topics] == ["docker"]

    pending: dict[tuple[str, int], tuple[str, ...]] = {}
    completed: list[tuple[str, int, RunStatus | None]] = []
    calls: list[list[str]] = []

    def discover() -> DiscoveryResult:
        return discover_topics(
            read_changed=lambda: [] if completed else [("docker", 10)],
            read_latest=lambda _: latest,
            read_pending_split=lambda tid, cid: pending.get((tid, cid)),
        )

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        calls.append(first["source_refs"])
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        splits = ["upload/S02@r1"] if len(first["source_refs"]) == 2 else []
        return StateSnapshot(
            {**first, "publication": "PUBLISHED", "split_source_refs": splits},
            (),
            config,
            None,
            None,
            None,
            (),
            (),
        )

    def queue_split(tid: str, cid: int, parent: str, refs: Sequence[str]) -> bool:
        pending[(tid, cid)] = tuple(refs)
        return True

    def complete(tid: str, cid: int, status: RunStatus | None) -> bool:
        completed.append((tid, cid, status))
        pending.pop((tid, cid), None)
        return True

    runner = TopicDiscoveryRunner(
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-split",
        discover=discover,
        new_run_id=lambda batch, key, cid: key[:32],
        find_existing=lambda run_id, build: None,
        start_run=start,
        complete_topic=complete,
        queue_split=queue_split,
        read_split_refs=lambda *_: (),
    )
    summary = runner()
    assert calls == [["upload/S01@r1", "upload/S02@r1"], ["upload/S02@r1"]]
    assert summary.started_count == 2
    assert completed == [("docker", 10, "PUBLISHED")]
    assert pending == {}


@pytest.mark.parametrize("terminal", ["DISCARDED", "COMPENSATED"])
@pytest.mark.parametrize("path", ["STARTED", "SKIPPED"])
def test_discarded_and_compensated_runs_preserve_pending_splits(
    terminal: RunStatus, path: str
) -> None:
    latest = [_source("S01", topic_id="docker"), _source("S02", topic_id="docker")]
    pending: dict[tuple[str, int], tuple[str, ...]] = {}
    completed: list[tuple[str, int, RunStatus | None]] = []
    calls: list[list[str]] = []
    first_id = batch_dedup_key("docker", ("upload/S01@r1", "upload/S02@r1"), "cfg-term")[:32]

    def discover() -> DiscoveryResult:
        return discover_topics(
            read_changed=lambda: [] if completed else [("docker", 10)],
            read_latest=lambda _: latest,
            read_pending_split=lambda tid, cid: pending.get((tid, cid)),
        )

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        calls.append(first["source_refs"])
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        if len(first["source_refs"]) == 2:
            state: dict[str, Any] = {
                **first,
                "split_source_refs": ["upload/S02@r1"],
            }
            if terminal == "COMPENSATED":
                state.update(approval_digest="digest", cleanup_verified=True, publication="FAILED")
        else:
            state = {**first, "publication": "PUBLISHED", "split_source_refs": []}
        return StateSnapshot(state, (), config, None, None, None, (), ())

    def find_existing(run_id: str, build: Build) -> ExistingRun | None:
        if path == "SKIPPED" and run_id == first_id:
            return ExistingRun(run_id, terminal)
        return None

    def read_splits(
        run_id: str, build: Build, expected_sources: Sequence[str]
    ) -> tuple[str, ...] | None:
        return ("upload/S02@r1",) if run_id == first_id else ()

    def queue_split(tid: str, cid: int, parent: str, refs: Sequence[str]) -> bool:
        pending[(tid, cid)] = tuple(refs)
        return True

    def complete(tid: str, cid: int, status: RunStatus | None) -> bool:
        completed.append((tid, cid, status))
        pending.pop((tid, cid), None)
        return True

    runner = TopicDiscoveryRunner(
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-term",
        discover=discover,
        new_run_id=lambda batch, key, cid: key[:32],
        find_existing=find_existing,
        start_run=start,
        complete_topic=complete,
        queue_split=queue_split,
        read_split_refs=read_splits,
    )
    summary = runner()
    expected_calls = (
        [["upload/S01@r1", "upload/S02@r1"], ["upload/S02@r1"]]
        if path == "STARTED"
        else [["upload/S02@r1"]]
    )
    assert calls == expected_calls
    assert completed == [("docker", 10, "PUBLISHED")]
    assert pending == {}
    assert summary.outcomes[0].run_status == terminal
    assert summary.outcomes[-1].run_status == "PUBLISHED"


@pytest.mark.parametrize("failure_mode", ["missing", "error"])
def test_missing_checkpoint_on_terminal_run_fails_closed_without_advancing_cursor(
    failure_mode: str,
) -> None:
    bad_id = batch_dedup_key("docker", ("upload/S01@r1",), "cfg-miss")[:32]
    queued: list[tuple[str, int, str, tuple[str, ...]]] = []
    completed: list[tuple[str, int, RunStatus | None]] = []

    def read_splits(
        run_id: str, build: Build, expected_sources: Sequence[str]
    ) -> tuple[str, ...] | None:
        if run_id == bad_id:
            if failure_mode == "error":
                raise RuntimeError("체크포인트 조회 오류")
            return None
        return ()

    def complete(tid: str, cid: int, status: RunStatus | None) -> bool:
        if status not in TERMINAL_STATUSES:
            return False
        completed.append((tid, cid, status))
        return True

    def queue_split(tid: str, cid: int, parent: str, refs: Sequence[str]) -> bool:
        queued.append((tid, cid, parent, tuple(refs)))
        return True

    runner = TopicDiscoveryRunner(
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-miss",
        discover=lambda: DiscoveryResult(
            topics=(
                DiscoveredTopic(
                    TopicBatch("docker", ("upload/S01@r1",)), 10, (_source("S01", "docker"),)
                ),
                DiscoveredTopic(
                    TopicBatch("rag", ("upload/S02@r1",)), 11, (_source("S02", "rag"),)
                ),
            ),
            empty_topics=(),
        ),
        new_run_id=lambda batch, key, cid: key[:32],
        find_existing=lambda run_id, build: ExistingRun(
            run_id, "DISCARDED" if run_id == bad_id else "PUBLISHED"
        ),
        complete_topic=complete,
        queue_split=queue_split,
        read_split_refs=read_splits,
    )
    summary = runner()
    expected_error = "RuntimeError" if failure_mode == "error" else "ManualRequiredError"
    assert [(o.topic_id, o.status, o.run_status, o.error_type) for o in summary.outcomes] == [
        ("docker", "FAILED", "DISCARDED", expected_error),
        ("rag", "SKIPPED", "PUBLISHED", None),
    ]
    assert queued == []
    assert completed == [("rag", 11, "PUBLISHED")]


@pytest.mark.parametrize(
    "bad_splits",
    [
        [123],
        ["upload/S02@r1", None],
        [""],
        ["upload/S99@r1"],
        ["upload/S01@r1", "upload/S02@r1"],
    ],
)
@pytest.mark.parametrize("path", ["STARTED", "SKIPPED"])
def test_invalid_split_refs_from_reader_or_started_run_do_not_advance_cursor(
    bad_splits: list[Any], path: str
) -> None:
    refs = ("upload/S01@r1", "upload/S02@r1")
    run_id = batch_dedup_key("docker", refs, "cfg-bad-split")[:32]
    queued: list[tuple[str, int, str, tuple[str, ...]]] = []
    completed: list[tuple[str, int, RunStatus | None]] = []

    def complete(tid: str, cid: int, status: RunStatus | None) -> bool:
        if status not in TERMINAL_STATUSES:
            return False
        completed.append((tid, cid, status))
        return True

    def queue_split(tid: str, cid: int, parent: str, split_refs: Sequence[str]) -> bool:
        queued.append((tid, cid, parent, tuple(split_refs)))
        return True

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        return StateSnapshot(
            {**first, "publication": "PUBLISHED", "split_source_refs": bad_splits},
            (),
            config,
            None,
            None,
            None,
            (),
            (),
        )

    def find_existing(rid: str, build: Build) -> ExistingRun | None:
        return ExistingRun(rid, "PUBLISHED") if path == "SKIPPED" and rid == run_id else None

    def read_splits(
        rid: str, build: Build, expected_sources: Sequence[str]
    ) -> tuple[str, ...] | None:
        return cast(tuple[str, ...], tuple(bad_splits))

    summary = TopicDiscoveryRunner(
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-bad-split",
        discover=lambda: DiscoveryResult(
            topics=(
                DiscoveredTopic(
                    TopicBatch("docker", refs),
                    10,
                    (_source("S01", "docker"), _source("S02", "docker")),
                ),
            ),
            empty_topics=(),
        ),
        new_run_id=lambda batch, key, cid: key[:32],
        find_existing=find_existing,
        start_run=start,
        complete_topic=complete,
        queue_split=queue_split,
        read_split_refs=read_splits,
    )()
    expected_status = "STARTED" if path == "STARTED" else "FAILED"
    expected_run_status = None if path == "STARTED" else "PUBLISHED"
    assert [(o.topic_id, o.status, o.run_status, o.error_type) for o in summary.outcomes] == [
        ("docker", expected_status, expected_run_status, "ManualRequiredError")
    ]
    assert queued == []
    assert completed == []


def test_mark_topic_completed_rejects_invalid_inputs() -> None:
    with pytest.raises(FatalError, match="주제 ID"):
        mark_topic_completed("Bad_Topic", 1)
    with pytest.raises(FatalError, match="변경 커서"):
        mark_topic_completed("topic-1", -1)
    assert mark_topic_completed("topic-1", 1, None) is False


def test_adoption_evidence_treats_deleted_source_as_unknown() -> None:
    deleted = _source("S01", "r1", deleted_at=datetime(2026, 12, 28, tzinfo=UTC))
    reader = AdoptionEvidenceReader(
        files=MemoryFiles(), find_source=lambda *_: deleted, find_latest=lambda _: deleted
    )
    parsed = _ParsedMarkdown(
        source_namespace="upload",
        topic_id="topic-1",
        sources=(("S01", "r1"),),
        question="질문",
        answer="답",
        conditions="조건",
        written_refs=("v1",),
    )
    (shared,) = reader._read_sources(parsed)
    assert shared.sharing == "UNKNOWN"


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
    ) -> NewFile:
        return NewFile(
            name=name,
            content=f"# {self.me}\n\n{body}\n".encode(),
            sharing=sharing,
            revises=revises,
            topic_id=topic_id,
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
        before_discoveries = conn.execute(
            "select topic_id, completed_change_id, updated_at"
            " from learning_topic_discoveries where topic_id = any(%s)",
            (list(learning_topics.CATEGORIES),),
        ).fetchall()
        before_run_ids = [
            str(row[0])
            for row in conn.execute(
                "select run_id from learning_topic_runs where topic_id = any(%s)",
                (list(learning_topics.CATEGORIES),),
            ).fetchall()
        ]
        before_change = conn.execute(
            "select coalesce(max(change_id), 0) from learning_topic_changes"
        ).fetchone()
        assert before_change is not None
        max_change_id = int(before_change[0])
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
            conn.execute(
                "delete from learning_topic_pending_splits where topic_id = any(%s)",
                (list(learning_topics.CATEGORIES),),
            )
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
                    "delete from learning_topic_runs where topic_id = any(%s)"
                    " and not (run_id = any(%s))",
                    (world.created_topics, before_run_ids),
                )
            conn.execute(
                "delete from learning_topic_discoveries where topic_id = any(%s)",
                (list(learning_topics.CATEGORIES),),
            )
            for row in before_discoveries:
                conn.execute(
                    "insert into learning_topic_discoveries"
                    " (topic_id, completed_change_id, updated_at) values (%s, %s, %s)",
                    row,
                )
            conn.execute(
                "delete from learning_topic_changes where change_id > %s",
                (max_change_id,),
            )
            conn.execute("delete from users where user_id = any(%s)", ([me, other],))


@needs_db
def test_five_round_regression_and_exact_refs_on_pg16(pg_world: PgWorld) -> None:
    """두 주제 첫 등록 → 무변경 → 한 주제 추가·수정 → 일부 삭제·공유 철회 → 마지막 원문 제외."""
    topic_a, topic_b = _topics(pg_world, "A", "B")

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

    runner = TopicDiscoveryRunner(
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
    topic_old, topic_new = _topics(pg_world, "이동 전", "이동 후")

    # 미연결(topic_id IS NULL) 원문은 탐지되지 않는다
    unlinked = pg_world.upload_saved(1, pg_world.md("미연결 원문", topic_id=None))
    assert unlinked.topic_id is None
    assert all(unlinked.source_id not in b.source_refs for b in discover_topics().batches)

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
    (topic,) = _topics(pg_world, "커서 질문")
    s1 = pg_world.upload_saved(1, pg_world.md("커서 원문", topic_id=topic))

    discovered = discover_topics()
    assert len(discovered.topics) == 1
    c1 = discovered.topics[0].change_id
    batch = discovered.topics[0].batch
    dedup = batch_dedup_key(batch.topic_id, batch.source_refs, "cfg-cursor")

    # FAILED 및 대기 상태는 completed_change_id를 올리지 않는다
    waiting: tuple[RunStatus | None, ...] = (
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
    )
    for non_terminal in waiting:
        assert mark_topic_completed(topic, c1, non_terminal) is False
    assert [item.batch.topic_id for item in discover_topics().topics] == [topic]

    # 중복 실행 방지: workflow_runs에 이미 있으면 재시작하지 않는다
    run_id = dedup[:32]
    pg_world.created_runs.append(run_id)
    run_records.set_status(run_id, "HELD")

    start_calls = 0

    def never_start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        nonlocal start_calls
        start_calls += 1
        raise AssertionError("already started batch must not start again")

    summary = TopicDiscoveryRunner(
        build=lambda saver: cast(Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)),
        notifier=QUIET,
        config_rev="cfg-cursor",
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
def test_next_round_resumes_only_temporary_failures_on_pg16(pg_world: PgWorld) -> None:
    kinds = ("일시 오류", "사람 확인", "끝까지")
    topics = dict(zip(kinds, _topics(pg_world, *kinds), strict=True))
    for number, topic in enumerate(topics.values(), 1):
        pg_world.upload_saved(number, pg_world.md(f"원문 {number}", topic_id=topic))
    calls: list[str] = []

    def a01(s: State) -> dict[str, object]:
        calls.append(s["topic_id"])
        if s["topic_id"] == topics["사람 확인"]:
            raise ManualRequiredError("사람 확인")
        if calls.count(s["topic_id"]) == 1:
            raise RetryableError("일시 오류")
        return {"intake": "SKIP" if s["topic_id"] == topics["끝까지"] else "NEW"}

    def start(first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        pg_world.created_runs.append(first["run_id"])
        return runs.start(first, build, notifier)

    runner = TopicDiscoveryRunner(
        build=lambda saver: cast(
            Graph, Run((80, 59, 58), A01=a01).app.builder.compile(checkpointer=saver)
        ),
        notifier=QUIET,
        config_rev="cfg-resume",
        start_run=start,
    )

    assert [o.status for o in runner().outcomes] == ["FAILED"] * 3
    assert len(discover_topics().topics) == 3
    assert [(o.status, o.run_status) for o in runner().outcomes] == [
        ("RESUMED", "PENDING_APPROVAL"),
        ("SKIPPED", "MANUAL_REQUIRED"),
        ("RESUMED", "DISCARDED"),
    ]
    # 이어서 끝난 질문만 완료하고, 사람을 기다리는 실행은 다시 돌리지 않는다
    assert [(o.status, o.run_status) for o in runner().outcomes] == [
        ("SKIPPED", "PENDING_APPROVAL"),
        ("SKIPPED", "MANUAL_REQUIRED"),
    ]
    # 조회한 뒤 실행이 바뀌었으면 잠금 안에서 다시 확인해 잇지 않는다
    stale = replace(runner, find_existing=lambda run_id, build: ExistingRun(run_id, "FAILED", True))
    assert [o.error_type for o in stale().outcomes] == ["ManualRequiredError"] * 2
    assert [calls.count(topic) for topic in topics.values()] == [2, 1, 2]


@dataclass
class Rounds:
    """시작한 실행을 (질문, 원문, 실행 ID)로 남기고 정한 상태로 끝내는 실행기."""

    world: PgWorld
    status: RunStatus = "PUBLISHED"
    started: list[tuple[str, list[str], str]] = field(default_factory=list)

    def start(self, first: Input, build: Build, notifier: Notifier) -> StateSnapshot:
        self.world.created_runs.append(first["run_id"])
        self.started.append((first["topic_id"], first["source_refs"], first["run_id"]))
        run_records.set_status(first["run_id"], self.status)
        end = {"publication": "PUBLISHED"} if self.status == "PUBLISHED" else {"til_status": "HOLD"}
        config: RunnableConfig = {"configurable": {"thread_id": first["run_id"]}}
        return StateSnapshot({**first, **end}, (), config, None, None, None, (), ())

    def run(self, found: DiscoveryResult | None = None) -> list[tuple[str, list[str], str]]:
        """한 회차를 돌리고 이번에 새로 시작한 실행만 돌려준다."""
        before = len(self.started)
        self.runner(found)()
        return self.started[before:]

    def runner(self, found: DiscoveryResult | None = None) -> TopicDiscoveryRunner:
        return TopicDiscoveryRunner(
            build=lambda saver: cast(
                Graph, Run((80, 59, 58)).app.builder.compile(checkpointer=saver)
            ),
            notifier=QUIET,
            config_rev="cfg-rounds",
            discover=(lambda: found) if found else discover_topics,
            start_run=self.start,
            read_split_refs=lambda *_: (),
        )


def _topics(world: PgWorld, *names: str) -> list[str]:
    chosen = list(learning_topics.CATEGORIES[: len(names)])
    world.created_topics.extend(chosen)
    return chosen


@needs_db
@pytest.mark.parametrize("undo", ["삭제", "공유 철회", "질문 이동"])
def test_returning_to_an_old_set_of_sources_runs_once_more_on_pg16(
    pg_world: PgWorld, undo: str
) -> None:
    topic, other = _topics(pg_world, "질문", "다른 질문")
    rounds = Rounds(pg_world)
    s1 = pg_world.upload_saved(1, pg_world.md("처음", topic_id=topic))
    ref = f"upload/{s1.source_id}@r1"
    ((_, _, first_id),) = rounds.run()
    added = pg_world.md("추가", topic_id=topic)
    s2 = pg_world.upload_saved(2, added)
    assert len(rounds.run()) == 1

    if undo == "삭제":
        uploads.delete_source(pg_world.me, s2.source_id)
    elif undo == "공유 철회":
        uploads.add(f"{pg_world.me}-3", pg_world.me, [replace(added, sharing="FORBIDDEN")])
    else:
        uploads.assign_topic(pg_world.me, s2.source_id, other)
    found = discover_topics()
    again = [row for row in rounds.run() if row[0] == topic]
    assert [refs for _, refs, _ in again] == [[ref]]
    assert again[0][2] != first_id

    # 같은 회차를 다시 보내거나 다음 회차가 돌아도 늘지 않는다
    assert rounds.run(found) == []
    assert discover_topics() == DiscoveryResult((), ())
    assert rounds.run() == []


@needs_db
def test_moving_a_source_back_runs_the_old_set_every_time_on_pg16(pg_world: PgWorld) -> None:
    topic, other = _topics(pg_world, "질문", "다른 질문")
    rounds = Rounds(pg_world)
    pg_world.upload_saved(1, pg_world.md("남는 원문", topic_id=topic))
    s2 = pg_world.upload_saved(2, pg_world.md("옮기는 원문", topic_id=topic))
    rounds.run()
    for target in (other, topic, other, topic):
        uploads.assign_topic(pg_world.me, s2.source_id, target)
        rounds.run()

    assert [len(refs) for tid, refs, _ in rounds.started if tid == topic] == [2, 1, 2, 1, 2]
    # 다른 질문은 그사이 비었을 뿐 마지막 결과가 같은 원문이라 한 번만 실행한다
    assert [len(refs) for tid, refs, _ in rounds.started if tid == other] == [1]
    assert len({run_id for _, _, run_id in rounds.started}) == 6


@needs_db
def test_change_that_keeps_the_sources_only_moves_the_cursor_on_pg16(pg_world: PgWorld) -> None:
    (topic,) = _topics(pg_world, "질문")
    rounds = Rounds(pg_world)
    source = pg_world.upload_saved(1, pg_world.md("원문", topic_id=topic))
    assert len(rounds.run()) == 1

    assert source.drive_file_id
    uploads.saved(source, source.drive_file_id)
    assert len(discover_topics().topics) == 1
    assert rounds.run() == []
    assert discover_topics().topics == ()


@needs_db
def test_unfinished_run_is_reused_when_its_sources_come_back_on_pg16(pg_world: PgWorld) -> None:
    topic, other = _topics(pg_world, "질문", "다른 질문")
    rounds = Rounds(pg_world)
    pg_world.upload_saved(1, pg_world.md("처음", topic_id=topic))
    rounds.run()
    s2 = pg_world.upload_saved(2, pg_world.md("추가", topic_id=topic))
    batch = discover_topics().batches[0]
    # ID만 적고 꺼졌어도 다음 회차가 같은 ID로 시작한다
    change_id = discover_topics().topics[0].change_id
    key = batch_dedup_key(topic, batch.source_refs, "cfg-rounds")
    recorded = topic_run_id(batch, key, change_id)
    rounds.status = "HELD"
    ((_, _, held_id),) = rounds.run()
    assert held_id == recorded
    assert rounds.run() == []

    # 마지막 완료 구성으로 돌아오면 실행하지 않고, 다시 추가되면 기다리던 실행을 그대로 쓴다
    uploads.assign_topic(pg_world.me, s2.source_id, other)
    assert [tid for tid, _, _ in rounds.run()] == [other]
    assert [item.batch.topic_id for item in discover_topics().topics] == [other]
    uploads.assign_topic(pg_world.me, s2.source_id, topic)
    assert rounds.run() == []
    assert [item.batch.topic_id for item in discover_topics().topics] == [topic]

    run_records.set_status(held_id, "PUBLISHED")
    assert rounds.run() == []
    assert discover_topics().topics == ()


def _cursor(topic: str) -> int | None:
    with connect() as conn:
        row = conn.execute(
            "select completed_change_id from learning_topic_discoveries where topic_id = %s",
            (topic,),
        ).fetchone()
    return row[0] if row else None


@needs_db
@pytest.mark.parametrize("newer", ["완료", "대기", "시작 전"])
def test_old_snapshot_starts_nothing_after_the_sources_changed_on_pg16(
    pg_world: PgWorld, newer: str
) -> None:
    (topic,) = _topics(pg_world, "질문")
    rounds = Rounds(pg_world, status="HELD" if newer == "대기" else "PUBLISHED")
    pg_world.upload_saved(1, pg_world.md("처음", topic_id=topic))
    old = discover_topics()
    pg_world.upload_saved(2, pg_world.md("추가", topic_id=topic))
    if newer != "시작 전":
        assert [len(refs) for _, refs, _ in rounds.run()] == [2]
    cursor = _cursor(topic)

    summary = rounds.runner(old)()
    assert [(o.status, o.run_id, o.error_type) for o in summary.outcomes] == [("SKIPPED", "", None)]
    assert len(rounds.started) == (newer != "시작 전")
    assert _cursor(topic) == cursor
    # 아직 처리하지 않은 변경은 다음 회차에 최신 원문으로 다시 찾는다
    assert [len(refs) for _, refs, _ in rounds.run()] == ([2] if newer == "시작 전" else [])


@needs_db
def test_snapshot_must_match_change_cursor_and_sources_on_pg16(pg_world: PgWorld) -> None:
    (topic,) = _topics(pg_world, "질문")
    source = pg_world.upload_saved(1, pg_world.md("원문", topic_id=topic))
    (found,) = discover_topics().topics
    key = batch_dedup_key(topic, found.batch.source_refs, "cfg-rounds")

    other = replace(found.batch, source_refs=(f"upload/{source.source_id}@r9",))
    assert topic_run_id(other, key, found.change_id) is None
    assert topic_run_id(found.batch, key, found.change_id - 1) is None
    assert topic_run_id(found.batch, key, found.change_id) == key[:32]
    assert mark_topic_completed(topic, found.change_id, "PUBLISHED")
    assert topic_run_id(found.batch, key, found.change_id) is None


@needs_db
def test_choosing_a_run_waits_for_the_same_topic_but_not_for_uploads_on_pg16(
    pg_world: PgWorld,
) -> None:
    (topic,) = _topics(pg_world, "질문")
    pg_world.upload_saved(1, pg_world.md("원문", topic_id=topic))
    (found,) = discover_topics().topics
    key = batch_dedup_key(topic, found.batch.source_refs, "cfg-rounds")

    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            conn.execute("select 1 from learning_topics where topic_id = %s for update", (topic,))
            conn.execute("insert into learning_topic_runs values ('first', %s, %s)", (topic, key))
            chosen = pool.submit(topic_run_id, found.batch, key, found.change_id)
            with pytest.raises(FutureTimeout):
                chosen.result(0.5)
        # 먼저 고른 쪽이 적은 실행을 본다
        assert chosen.result(5) == "first"

        # 원문을 등록하는 트랜잭션이 두 표를 잠근 채 질문 행을 참조해도 서로 기다리지 않는다
        with connect() as conn:
            for table in ("uploaded_files", "learning_topic_changes"):
                conn.execute(f"lock table {table} in share row exclusive mode")
            conn.execute("insert into learning_topic_changes (topic_id) values (%s)", (topic,))
            chosen = pool.submit(topic_run_id, found.batch, key, found.change_id)
            assert chosen.result(5) == "first"


@needs_db
def test_older_waiting_run_is_reused_after_another_set_finished_on_pg16(pg_world: PgWorld) -> None:
    (topic,) = _topics(pg_world, "질문")
    rounds = Rounds(pg_world, status="HELD")
    pg_world.upload_saved(1, pg_world.md("처음", topic_id=topic))
    ((_, _, held_id),) = rounds.run()
    s2 = pg_world.upload_saved(2, pg_world.md("추가", topic_id=topic))
    rounds.status = "PUBLISHED"
    assert len(rounds.run()) == 1

    # 처음 구성의 실행이 아직 사람을 기다리므로 하나 더 만들지 않고, 끝나면 그 결과로 완료한다
    uploads.delete_source(pg_world.me, s2.source_id)
    assert rounds.run() == []
    assert len(discover_topics().topics) == 1
    run_records.set_status(held_id, "PUBLISHED")
    assert rounds.run() == []
    assert discover_topics().topics == ()


@needs_db
def test_run_finished_between_rounds_counts_as_the_last_one_on_pg16(pg_world: PgWorld) -> None:
    (topic,) = _topics(pg_world, "질문")
    rounds = Rounds(pg_world)
    s1 = pg_world.upload_saved(1, pg_world.md("처음", topic_id=topic))
    rounds.run()
    s2 = pg_world.upload_saved(2, pg_world.md("추가", topic_id=topic))
    rounds.status = "HELD"
    ((_, _, held_id),) = rounds.run()

    # 기다리던 실행이 낮에 끝나고, 다음 회차 전에 추가한 원문을 삭제했다
    run_records.set_status(held_id, "PUBLISHED")
    uploads.delete_source(pg_world.me, s2.source_id)
    assert [refs for _, refs, _ in rounds.run()] == [[f"upload/{s1.source_id}@r1"]]


@needs_db
def test_emptied_topic_reuses_its_run_when_the_same_sources_return_on_pg16(
    pg_world: PgWorld,
) -> None:
    waiting, done, other = _topics(pg_world, "대기 질문", "끝난 질문", "다른 질문")
    rounds = Rounds(pg_world, status="HELD")
    s1 = pg_world.upload_saved(1, pg_world.md("대기", topic_id=waiting))
    rounds.run()
    rounds.status = "PUBLISHED"
    s2 = pg_world.upload_saved(2, pg_world.md("완료", topic_id=done))
    rounds.run()

    for source in (s1, s2):
        uploads.assign_topic(pg_world.me, source.source_id, other)
    assert [tid for tid, _, _ in rounds.run()] == [other]
    uploads.assign_topic(pg_world.me, s1.source_id, waiting)
    uploads.assign_topic(pg_world.me, s2.source_id, done)

    # 마지막 결과가 지금 원문과 같으므로 새로 만들지 않고, 기다리는 실행만 완료하지 않는다
    assert rounds.run() == []
    assert [item.batch.topic_id for item in discover_topics().topics] == [waiting]


@needs_db
def test_re_refinement_via_scan_schedule_stops_before_b01_on_pg16(
    pg_world: PgWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    question_text = f"{pg_world.me} 재정제 질문"
    (topic,) = _topics(pg_world, "docker")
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

    scan = schedule.ScanSchedule(
        TopicDiscoveryRunner(
            build=til_build(til, config_rev="cfg-pg-pipeline", compare_originals=False),
            notifier=QUIET,
            config_rev="cfg-pg-pipeline",
        )
    )
    scan.sync()
    scan._fire("0 0 * * *")

    d1 = next(item.batch for item in discover_topics().topics if item.batch.topic_id == topic)
    run1_id = batch_dedup_key(d1.topic_id, d1.source_refs, "cfg-pg-pipeline")[:32]
    pg_world.created_runs.append(run1_id)
    with open_run(run1_id) as saver:
        snap1 = til_build(til, config_rev="cfg-pg-pipeline")(saver).get_state(
            {"configurable": {"thread_id": run1_id}}
        )
    assert run_status(snap1) == "HELD"  # H00 대기, B01 전 정지
    assert snap1.interrupts[0].value["stage"] == "H00"
    assert snap1.values["til_adoption"] == "ASK"
    assert len(author.prompts) == 1 and len(evaluator.prompts) == 1

    # 원문 수정(r2) 후 다음 슬롯에서 재정제: 새 실행이 H00에 멈추고 B01에 도달하지 않는다
    pg_world.upload_saved(
        2, pg_world.md("볼륨 재정제 r2\nnamed volume은 남는다.", revises=s1.source_id)
    )
    monkeypatch.setattr(schedule, "_slot", lambda cron, now: "2026-12-28T06:00:00+09:00")
    scan._fire("0 0 * * *")

    d2 = next(item.batch for item in discover_topics().topics if item.batch.topic_id == topic)
    run2_id = batch_dedup_key(d2.topic_id, d2.source_refs, "cfg-pg-pipeline")[:32]
    pg_world.created_runs.append(run2_id)
    assert run2_id != run1_id
    with open_run(run2_id) as saver:
        snap2 = til_build(til, config_rev="cfg-pg-pipeline")(saver).get_state(
            {"configurable": {"thread_id": run2_id}}
        )
    assert run_status(snap2) == "HELD"
    assert snap2.interrupts[0].value["stage"] == "H00"
    assert snap2.values["til_adoption"] == "ASK"
    assert len(author.prompts) == 2 and len(evaluator.prompts) == 2


@needs_db
def test_split_pending_sources_run_followup_and_stale_split_is_superseded_on_pg16(
    pg_world: PgWorld, tmp_path: Path
) -> None:
    (topic,) = _topics(pg_world, "docker")
    s1 = pg_world.upload_saved(
        1, pg_world.md("질문 1 본문\nnamed volume은 남는다.", topic_id=topic)
    )
    s2 = pg_world.upload_saved(
        2, pg_world.md("질문 2 본문\n바인드 마운트는 호스트 경로를 쓴다.", topic_id=topic)
    )

    def make_draft(prompt: str) -> str:
        payload = json.loads(prompt.split("\n\n## 입력\n\n", 1)[1])
        count = len(payload["originals"])
        if count == 2:
            return json.dumps(
                _draft_payload(
                    evidence=[
                        {
                            "evidence_id": "EV-01",
                            "source": 1,
                            "first_line": 3,
                            "last_line": 4,
                            "confirmation_types": ["document_study"],
                            "observation": "named volume은 남는다.",
                            "supports": "질문 1",
                        },
                        {
                            "evidence_id": "EV-02",
                            "source": 2,
                            "first_line": 3,
                            "last_line": 4,
                            "confirmation_types": ["document_study"],
                            "observation": "바인드 마운트는 호스트 경로를 쓴다.",
                            "supports": "분리할 질문 2",
                        },
                    ],
                    facts=[{"text": "named volume은 남는다.", "evidence": ["EV-01"]}],
                    changes=[
                        {
                            "kind": "분리",
                            "location": "원문 2",
                            "before": "바인드 마운트 질문",
                            "after": "후속 정제 대기",
                            "evidence": ["EV-02"],
                        }
                    ],
                ),
                ensure_ascii=False,
            )
        return json.dumps(
            _draft_payload(
                question="바인드 마운트는 어떤 경로를 쓰나요?",
                answer="호스트 경로를 쓴다.",
                facts=[{"text": "바인드 마운트는 호스트 경로를 쓴다.", "evidence": ["EV-01"]}],
                changes=[],
            ),
            ensure_ascii=False,
        )

    author = ScriptedLLM(make_draft)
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
    build = til_build(til, config_rev="cfg-pg-split", compare_originals=False)
    runner = TopicDiscoveryRunner(build=build, notifier=QUIET, config_rev="cfg-pg-split")

    # 1) 첫 실행: S01 정제, S02 분리 대기 기록
    summary1 = runner()
    (out1,) = [o for o in summary1.outcomes if o.topic_id == topic]
    pg_world.created_runs.append(out1.run_id)
    assert (out1.status, out1.run_status) == ("STARTED", "HELD")
    assert out1.split_source_refs == (f"upload/{s2.source_id}@r1",)
    assert _cursor(topic) is None

    # 2) Run 1이 PUBLISHED 되면 커서를 올리지 않고 S02만 즉시 후속 실행(H00 ASK)
    run_records.set_status(out1.run_id, "PUBLISHED")
    summary2 = runner()
    run2_outcomes = [o for o in summary2.outcomes if o.topic_id == topic]
    assert [(o.status, o.run_status) for o in run2_outcomes] == [
        ("SKIPPED", "PUBLISHED"),
        ("STARTED", "HELD"),
    ]
    run2_id = run2_outcomes[1].run_id
    pg_world.created_runs.append(run2_id)
    assert run2_id != out1.run_id
    assert _cursor(topic) is None
    with open_run(run2_id) as saver:
        snap2 = build(saver).get_state({"configurable": {"thread_id": run2_id}})
    assert snap2.values["source_refs"] == [f"upload/{s2.source_id}@r1"]
    assert snap2.interrupts[0].value["stage"] == "H00"
    assert snap2.values["til_adoption"] == "ASK"
    assert snap2.values["split_source_refs"] == []
    with connect() as conn:
        pending_row = conn.execute(
            "select source_refs from learning_topic_pending_splits where topic_id = %s",
            (topic,),
        ).fetchone()
    assert pending_row == ([f"upload/{s2.source_id}@r1"],)

    # 3) Run 2가 PUBLISHED 되면 커서가 오르고 분리 대기 큐가 비워진다
    run_records.set_status(run2_id, "PUBLISHED")
    runner()
    assert _cursor(topic) is not None
    with connect() as conn:
        assert (
            conn.execute(
                "select 1 from learning_topic_pending_splits where topic_id = %s", (topic,)
            ).fetchone()
            is None
        )
    assert discover_topics().topics == ()

    # 4) 대기 중인 분리 큐가 있을 때 새 원문(S03)이 올라오면 이전 큐는 무시된다
    s3 = pg_world.upload_saved(3, pg_world.md("질문 3 본문\n새 원문이다.", topic_id=topic))
    stale_change = _cursor(topic) or 0
    with connect() as conn:
        conn.execute(
            "insert into learning_topic_pending_splits"
            " (topic_id, change_id, parent_run_id, source_refs)"
            " values (%s, %s, %s, %s::jsonb)",
            (topic, stale_change, run2_id, json.dumps([f"upload/{s2.source_id}@r1"])),
        )
    (latest_found,) = [item for item in discover_topics().topics if item.batch.topic_id == topic]
    assert set(latest_found.batch.source_refs) == {
        f"upload/{s1.source_id}@r1",
        f"upload/{s2.source_id}@r1",
        f"upload/{s3.source_id}@r1",
    }


def _split_draft_builder() -> ScriptedLLM:
    def make_draft(prompt: str) -> str:
        payload = json.loads(prompt.split("\n\n## 입력\n\n", 1)[1])
        count = len(payload["originals"])
        if count == 2:
            return json.dumps(
                _draft_payload(
                    evidence=[
                        {
                            "evidence_id": "EV-01",
                            "source": 1,
                            "first_line": 3,
                            "last_line": 4,
                            "confirmation_types": ["document_study"],
                            "observation": "named volume은 남는다.",
                            "supports": "질문 1",
                        },
                        {
                            "evidence_id": "EV-02",
                            "source": 2,
                            "first_line": 3,
                            "last_line": 4,
                            "confirmation_types": ["document_study"],
                            "observation": "바인드 마운트는 호스트 경로를 쓴다.",
                            "supports": "분리할 질문 2",
                        },
                    ],
                    facts=[{"text": "named volume은 남는다.", "evidence": ["EV-01"]}],
                    changes=[
                        {
                            "kind": "분리",
                            "location": "원문 2",
                            "before": "바인드 마운트 질문",
                            "after": "후속 정제 대기",
                            "evidence": ["EV-02"],
                        }
                    ],
                ),
                ensure_ascii=False,
            )
        return json.dumps(
            _draft_payload(
                question="바인드 마운트는 어떤 경로를 쓰나요?",
                answer="호스트 경로를 쓴다.",
                facts=[{"text": "바인드 마운트는 호스트 경로를 쓴다.", "evidence": ["EV-01"]}],
                changes=[],
            ),
            ensure_ascii=False,
        )

    return ScriptedLLM(make_draft)


@needs_db
def test_rejected_first_question_preserves_and_runs_split_question_on_pg16(
    pg_world: PgWorld, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (topic,) = _topics(pg_world, "docker")
    pg_world.upload_saved(1, pg_world.md("질문 1 본문\nnamed volume은 남는다.", topic_id=topic))
    s2 = pg_world.upload_saved(
        2, pg_world.md("질문 2 본문\n바인드 마운트는 호스트 경로를 쓴다.", topic_id=topic)
    )
    author = _split_draft_builder()
    evaluator = ScriptedLLM(_default_evaluator)
    til = build_til_nodes(
        files=pg_world.files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda tid: tid,
        author=ModelBinding(author, "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(evaluator, "sol", *EVAL_DEST),
        approved_destinations=APPROVED,
    )
    build = til_build(til, config_rev="cfg-pg-reject-split", compare_originals=False)
    runner = TopicDiscoveryRunner(build=build, notifier=QUIET, config_rev="cfg-pg-reject-split")

    # 1) 첫 실행: S01 정제, S02 분리 대기 기록 후 H00 대기
    summary1 = runner()
    (out1,) = [o for o in summary1.outcomes if o.topic_id == topic]
    pg_world.created_runs.append(out1.run_id)
    assert (out1.status, out1.run_status) == ("STARTED", "HELD")
    assert out1.split_source_refs == (f"upload/{s2.source_id}@r1",)
    with open_run(out1.run_id) as saver:
        snap1 = build(saver).get_state({"configurable": {"thread_id": out1.run_id}})
    assert snap1.interrupts[0].value["stage"] == "H00"

    # 2) 첫 질문만 H00에서 명시적으로 반려(DISCARDED)
    rejected = runs.answer(
        out1.run_id,
        {
            "request_id": snap1.interrupts[0].value["request_id"],
            "decision": "reject",
            "reviewer_id": "admin-1",
            "role": "ADMIN",
            "feedback": "첫 질문만 반려",
        },
        build,
        QUIET,
    )
    assert run_status(rejected) == "DISCARDED"

    # 3) DISCARDED 이후에도 커서를 올리지 않고 S02만 즉시 후속 실행(H00 ASK)
    summary2 = runner()
    run2_outcomes = [o for o in summary2.outcomes if o.topic_id == topic]
    assert [(o.status, o.run_status) for o in run2_outcomes] == [
        ("SKIPPED", "DISCARDED"),
        ("STARTED", "HELD"),
    ]
    run2_id = run2_outcomes[1].run_id
    pg_world.created_runs.append(run2_id)
    assert run2_id != out1.run_id
    assert _cursor(topic) is None
    with open_run(run2_id) as saver:
        snap2 = build(saver).get_state({"configurable": {"thread_id": run2_id}})
    assert snap2.values["source_refs"] == [f"upload/{s2.source_id}@r1"]
    assert snap2.interrupts[0].value["stage"] == "H00"
    assert snap2.values["til_adoption"] == "ASK"
    assert snap2.values["split_source_refs"] == []
    with connect() as conn:
        pending_row = conn.execute(
            "select source_refs from learning_topic_pending_splits where topic_id = %s",
            (topic,),
        ).fetchone()
    assert pending_row == ([f"upload/{s2.source_id}@r1"],)

    # 4) 후속 실행이 분리 대기 없이 COMPENSATED로 끝나면 커서가 오르고 큐가 비워진다
    run_records.set_status(run2_id, "COMPENSATED")
    runner()
    assert _cursor(topic) is not None
    with connect() as conn:
        assert (
            conn.execute(
                "select 1 from learning_topic_pending_splits where topic_id = %s", (topic,)
            ).fetchone()
            is None
        )

    # 5) 분리 원문이 있는 실행이 COMPENSATED로 끝나도 남은 분리 원문은 보존·후속 실행된다
    rag = "rag"
    pg_world.created_topics.append(rag)
    monkeypatch.setitem(CATEGORIES, rag, f"{pg_world.code}R")
    pg_world.upload_saved(3, pg_world.md("래그 질문 1 본문\nnamed volume은 남는다.", topic_id=rag))
    s4 = pg_world.upload_saved(
        4, pg_world.md("래그 질문 2 본문\n바인드 마운트는 호스트 경로를 쓴다.", topic_id=rag)
    )
    rag_summary1 = runner()
    (rag_out1,) = [o for o in rag_summary1.outcomes if o.topic_id == rag]
    pg_world.created_runs.append(rag_out1.run_id)
    assert rag_out1.split_source_refs == (f"upload/{s4.source_id}@r1",)
    run_records.set_status(rag_out1.run_id, "COMPENSATED")

    rag_summary2 = runner()
    rag_run2_outcomes = [o for o in rag_summary2.outcomes if o.topic_id == rag]
    assert [(o.status, o.run_status) for o in rag_run2_outcomes] == [
        ("SKIPPED", "COMPENSATED"),
        ("STARTED", "HELD"),
    ]
    rag_run2_id = rag_run2_outcomes[1].run_id
    pg_world.created_runs.append(rag_run2_id)
    assert _cursor(rag) is None
    with open_run(rag_run2_id) as saver:
        rag_snap2 = build(saver).get_state({"configurable": {"thread_id": rag_run2_id}})
    assert rag_snap2.values["source_refs"] == [f"upload/{s4.source_id}@r1"]


@needs_db
def test_terminal_run_without_checkpoint_fails_closed_on_pg16(
    pg_world: PgWorld, tmp_path: Path
) -> None:
    (topic,) = _topics(pg_world, "docker")
    pg_world.upload_saved(1, pg_world.md("질문 1 본문\nnamed volume은 남는다.", topic_id=topic))
    pg_world.upload_saved(
        2, pg_world.md("질문 2 본문\n바인드 마운트는 호스트 경로를 쓴다.", topic_id=topic)
    )
    (found,) = [item for item in discover_topics().topics if item.batch.topic_id == topic]
    dedup_key = batch_dedup_key(topic, found.batch.source_refs, "cfg-pg-missing-ckpt")
    run_id = topic_run_id(found.batch, dedup_key, found.change_id)
    assert run_id is not None
    pg_world.created_runs.append(run_id)
    run_records.set_status(run_id, "PUBLISHED")

    til = build_til_nodes(
        files=pg_world.files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda tid: tid,
        author=ModelBinding(_split_draft_builder(), "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(ScriptedLLM(_default_evaluator), "sol", *EVAL_DEST),
        approved_destinations=APPROVED,
    )
    build = til_build(til, config_rev="cfg-pg-missing-ckpt", compare_originals=False)
    assert saved_split_refs(run_id, build) is None

    summary = TopicDiscoveryRunner(build=build, notifier=QUIET, config_rev="cfg-pg-missing-ckpt")()
    actual = [
        (o.topic_id, o.run_id, o.status, o.run_status, o.error_type) for o in summary.outcomes
    ]
    assert actual == [(topic, run_id, "FAILED", "PUBLISHED", "ManualRequiredError")]
    assert _cursor(topic) is None
    assert [item.batch.topic_id for item in discover_topics().topics] == [topic]


@pytest.mark.parametrize(
    ("case", "terminal"),
    [
        ("bad_element", "PUBLISHED"),
        ("out_of_batch", "PUBLISHED"),
        ("full_batch", "DISCARDED"),
        ("source_mismatch", "PUBLISHED"),
    ],
)
@needs_db
def test_corrupted_terminal_checkpoint_split_refs_do_not_advance_cursor_on_pg16(
    pg_world: PgWorld, tmp_path: Path, case: str, terminal: RunStatus
) -> None:
    (topic,) = _topics(pg_world, "docker")
    s1 = pg_world.upload_saved(
        1, pg_world.md("질문 1 본문\nnamed volume은 남는다.", topic_id=topic)
    )
    s2 = pg_world.upload_saved(
        2, pg_world.md("질문 2 본문\n바인드 마운트는 호스트 경로를 쓴다.", topic_id=topic)
    )
    til = build_til_nodes(
        files=pg_world.files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda tid: tid,
        author=ModelBinding(_split_draft_builder(), "tera", *AUTHOR_DEST),
        evaluator=ModelBinding(ScriptedLLM(_default_evaluator), "sol", *EVAL_DEST),
        approved_destinations=APPROVED,
    )
    config_rev = f"cfg-pg-corrupt-{case}"
    build = til_build(til, config_rev=config_rev, compare_originals=False)
    runner = TopicDiscoveryRunner(build=build, notifier=QUIET, config_rev=config_rev)
    summary1 = runner()
    (out1,) = [o for o in summary1.outcomes if o.topic_id == topic]
    pg_world.created_runs.append(out1.run_id)
    assert out1.status == "STARTED"

    run_records.set_status(out1.run_id, terminal)
    ref1 = f"upload/{s1.source_id}@r1"
    ref2 = f"upload/{s2.source_id}@r1"
    cases: dict[str, dict[str, Any]] = {
        "bad_element": {"split_source_refs": [123]},
        "out_of_batch": {"split_source_refs": ["upload/S99@r1"]},
        "full_batch": {"split_source_refs": [ref1, ref2]},
        "source_mismatch": {"source_refs": [ref1], "split_source_refs": []},
    }
    updates = cases[case]
    with open_run(out1.run_id) as saver:
        build(saver).update_state({"configurable": {"thread_id": out1.run_id}}, updates)

    expected_refs = tuple(sorted((ref1, ref2)))
    assert saved_split_refs(out1.run_id, build, expected_refs) is None

    summary2 = runner()
    actual = [
        (o.topic_id, o.run_id, o.status, o.run_status, o.error_type) for o in summary2.outcomes
    ]
    assert actual == [(topic, out1.run_id, "FAILED", terminal, "ManualRequiredError")]
    assert _cursor(topic) is None
    (remaining_found,) = [item for item in discover_topics().topics if item.batch.topic_id == topic]
    assert remaining_found.batch.source_refs == expected_refs

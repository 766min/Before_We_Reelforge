import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from uuid import NAMESPACE_OID, UUID, uuid5

import pytest

from reelforge.trace_run import trace_for_run


class _SqliteTraceStore:
    """Synthetic storage shared by independent test runners."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(sqlite3.connect(path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS run_trace (run_id TEXT PRIMARY KEY, trace_id TEXT)"
            )

    def load(self, run_id: str) -> UUID | None:
        with closing(sqlite3.connect(self.path)) as connection:
            row = connection.execute(
                "SELECT trace_id FROM run_trace WHERE run_id = ?", (run_id,)
            ).fetchone()
        return UUID(row[0]) if row is not None else None

    def load_or_create(self, run_id: str, candidate: UUID) -> UUID:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute(
                "INSERT INTO run_trace VALUES (?, ?) ON CONFLICT(run_id) DO NOTHING",
                (run_id, candidate.hex),
            )
            row = connection.execute(
                "SELECT trace_id FROM run_trace WHERE run_id = ?", (run_id,)
            ).fetchone()
        assert row is not None
        return UUID(row[0])


def _resume_in_child(path: str, run_id: str) -> None:
    trace = trace_for_run(run_id, store=_SqliteTraceStore(Path(path)), resume=True)
    if trace is not None:
        print(trace.hex)


def test_resume_restores_only_its_trace_in_a_new_process(tmp_path: Path) -> None:
    store = _SqliteTraceStore(tmp_path / "trace.sqlite")
    first = trace_for_run("internal-run-1", store=store, resume=False)
    fresh = trace_for_run("internal-run-2", store=store, resume=False)
    resumed = subprocess.check_output(
        [
            sys.executable,
            "-c",
            "import runpy, sys; namespace = runpy.run_path(sys.argv[1]); "
            "namespace['_resume_in_child'](*sys.argv[2:])",
            __file__,
            str(store.path),
            "internal-run-1",
        ],
        text=True,
        encoding="utf-8",
        timeout=15,
    ).strip()

    assert first is not None and first.version == 4
    assert fresh is not None and fresh.version == 4
    assert resumed == first.hex
    assert fresh != first


def test_concurrent_starts_use_one_trace_per_run(tmp_path: Path) -> None:
    store = _SqliteTraceStore(tmp_path / "trace.sqlite")
    barrier = Barrier(4)

    def start(run_id: str) -> UUID | None:
        barrier.wait(timeout=5)
        return trace_for_run(run_id, store=store, resume=False)

    with ThreadPoolExecutor(max_workers=4) as executor:
        first, other, first_retry, other_retry = executor.map(
            start, ("first", "other", "first", "other")
        )

    assert first is not None and other is not None
    assert first != other
    assert first_retry == trace_for_run("first", store=store, resume=True) == first
    assert other_retry == trace_for_run("other", store=store, resume=True) == other


def test_resume_with_no_mapping_does_not_create_one(tmp_path: Path) -> None:
    store = _SqliteTraceStore(tmp_path / "trace.sqlite")

    assert trace_for_run("missing", store=store, resume=True) is None
    assert store.load("missing") is None


def test_resume_drops_a_name_derived_id(tmp_path: Path) -> None:
    store = _SqliteTraceStore(tmp_path / "trace.sqlite")
    run_id = "internal-run-1"
    store.load_or_create(run_id, uuid5(NAMESPACE_OID, run_id))

    assert trace_for_run(run_id, store=store, resume=True) is None


@pytest.mark.parametrize("resume", [False, True])
def test_storage_error_skips_linked_recording_without_retry(tmp_path: Path, resume: bool) -> None:
    calls: list[str] = []

    class UnavailableStore(_SqliteTraceStore):
        def load(self, run_id: str) -> UUID | None:
            calls.append("load")
            raise OSError("synthetic read failure")

        def load_or_create(self, run_id: str, candidate: UUID) -> UUID:
            calls.append("create")
            super().load_or_create(run_id, candidate)
            raise OSError("synthetic lost write response")

    store = UnavailableStore(tmp_path / "trace.sqlite")

    assert trace_for_run("internal-run-1", store=store, resume=resume) is None
    assert calls == (["load"] if resume else ["create"])


def test_missing_store_disables_linked_recording() -> None:
    assert trace_for_run("internal-run-1", store=None, resume=False) is None

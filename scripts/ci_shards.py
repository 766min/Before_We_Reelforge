"""Run pytest with -p ci_shards and SHARD=0..3. Verify reports from the repository root."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

COUNT = 4
collected: list[str] = []
completed: list[str] = []


def validate(nodes: list[str]) -> None:
    if len(nodes) < COUNT or len(set(nodes)) != len(nodes):
        raise ValueError("Duplicate node IDs or insufficient tests for four shards")


def pytest_collection_finish(session: pytest.Session) -> None:
    # Keep pytest's original paths, selection options and relative fixture order.
    collected.extend(item.nodeid for item in session.items)
    validate(collected)
    index = int(os.environ["SHARD"])
    if index not in range(COUNT):
        raise ValueError("Invalid shard")
    session.items[:] = session.items[index::COUNT]


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # Includes skipped tests. Interrupted protocols must not count as complete.
    if report.when == "teardown":
        completed.append(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if exitstatus == 0:
        path = Path(f"results-{os.environ['SHARD']}.json")
        path.write_text(json.dumps([collected, completed]), encoding="utf-8")


def verify(directory: Path) -> None:
    expected: list[str] = []
    for index in range(COUNT):
        path = directory / f"results-{index}.json"
        nodes, actual = json.loads(path.read_text(encoding="utf-8"))
        if index == 0:
            validate(nodes)
            expected = nodes
        if nodes != expected or actual != expected[index::COUNT]:
            raise ValueError(f"Collection or execution mismatch on shard {index}")
        print(f"Shard {index}: {len(actual)} completed")
    print(f"Verified {len(expected)} unique tests")


if __name__ == "__main__":
    verify(Path.cwd())

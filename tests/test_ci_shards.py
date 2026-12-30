import json
from pathlib import Path

import pytest

from ci_shards import COUNT, verify


def test_exact_coverage(tmp_path: Path) -> None:
    nodes = [f"tests/example.py::test_case[{i}]" for i in range(11)]
    with pytest.raises(FileNotFoundError):
        verify(tmp_path)
    for index in range(COUNT):
        path = tmp_path / f"results-{index}.json"
        actual = nodes[index::COUNT]
        path.write_text(json.dumps([nodes, actual]), encoding="utf-8")
    verify(tmp_path)
    for bad in ([], actual[:-1], actual + actual, [nodes[0], *actual[1:]]):
        path.write_text(json.dumps([nodes, bad]), encoding="utf-8")
        with pytest.raises(ValueError):
            verify(tmp_path)

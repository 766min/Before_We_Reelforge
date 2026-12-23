"""docs의 입출력 예시를 그대로 읽어, 문서와 코드가 어긋나면 실패한다."""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from common.exceptions import RetryableError
from storyboard.pilot import (
    CHANNEL,
    PilotInput,
    SourceConflict,
    Storyboard,
    parse_output,
    to_saved,
    warnings,
)

_DOC = Path(__file__).parents[1] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT, _SAVED, _REVISION = re.findall(
    r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S
)
SOURCES = PilotInput.model_validate_json(_INPUT).sources


def test_example_input() -> None:
    data = PilotInput.model_validate_json(_INPUT)
    assert data.missing() == []
    assert data.channel == CHANNEL
    PilotInput.model_validate({**json.loads(_INPUT), **json.loads(_REVISION)})


def test_missing_input() -> None:
    data = PilotInput.model_validate({**json.loads(_INPUT), "topic": " ", "sources": []})
    assert data.missing() == ["topic", "sources"]


def test_example_output_and_saved() -> None:
    storyboard = parse_output(_OUTPUT, SOURCES)
    assert isinstance(storyboard, Storyboard)
    assert warnings(storyboard) == []
    saved = to_saved(
        storyboard,
        candidate_id="pilot-doldori-01",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    expected = json.loads(_SAVED)
    assert {**saved, "scenes": saved["scenes"][:1]} == expected


def test_title_card_and_conflict() -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][0] |= {"visual_type": "title_card", "visual": {}}
    assert isinstance(parse_output(json.dumps(raw), SOURCES), Storyboard)
    conflict = {
        "status": "SOURCE_CONFLICT",
        "conflicts": [{"detail": "결론이 다르다", "evidence_refs": [SOURCES[0].ref]}],
    }
    assert isinstance(parse_output(json.dumps(conflict), SOURCES), SourceConflict)


@pytest.mark.parametrize(
    ("scene", "change"),
    [
        (0, {"narration": " "}),
        (0, {"evidence_refs": ["없는번호"]}),
        (0, {"visual_type": "text"}),
        (0, {"speaker_id": "doldori"}),
        (0, {"visual": {"kind": "flow", "steps": ["a"], "highlight_steps": [2]}}),
        (3, {"visual": {"kind": "comparison", "left": "a", "right": "b", "highlight": None}}),
        (4, {"visual": {"language": "bash", "code": "ls", "highlight_lines": [2]}}),
    ],
)
def test_bad_output(scene: int, change: dict[str, Any]) -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][scene] |= change
    with pytest.raises(RetryableError):
        parse_output(json.dumps(raw), SOURCES)


def test_broken_json() -> None:
    with pytest.raises(RetryableError):
        parse_output("{", SOURCES)

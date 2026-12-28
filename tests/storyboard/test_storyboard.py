"""docs의 입출력 예시를 그대로 읽어, 문서와 코드가 어긋나면 실패한다."""

import json
import re
import traceback
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from common.exceptions import RetryableError
from storyboard.pilot import (
    CHANNEL,
    PROMPT,
    PilotInput,
    SourceConflict,
    Storyboard,
    parse_output,
    to_saved,
    validate_saved,
    warnings,
)

_DOC = Path(__file__).parents[2] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT, _SAVED, _REVISION = re.findall(
    r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S
)
SOURCES = PilotInput.model_validate_json(_INPUT).sources
REF = SOURCES[0].ref
HOOK_TYPES = ["question", "situation", "claim", "myth", "result"]

# 예시 콘티의 장면 위치
FLOW, COMPARISON, CODE = 0, 3, 4


def _parse(raw: Any) -> Storyboard:
    result = parse_output(json.dumps(raw), SOURCES)
    assert isinstance(result, Storyboard)
    return result


def _assert_rejected(raw: Any, reason: str) -> None:
    """다른 이유로 우연히 막힌 것이 아닌지 이유까지 본다."""
    with pytest.raises(RetryableError, match=reason):
        parse_output(json.dumps(raw), SOURCES)


def _save(
    storyboard: Storyboard, candidate_id: str = "pilot-doldori-01", version: int = 1
) -> dict[str, Any]:
    return to_saved(
        storyboard,
        candidate_id=candidate_id,
        version=version,
        speaker_id="doldori",
        persona_version="doldori@1",
    )


# ---- 입력 ----


def test_example_input() -> None:
    data = PilotInput.model_validate_json(_INPUT)
    assert data.missing() == []
    assert data.channel == CHANNEL


def test_channel_is_filled_by_default() -> None:
    raw = json.loads(_INPUT)
    del raw["channel"]
    assert PilotInput.model_validate(raw).channel == CHANNEL


@pytest.mark.parametrize(
    ("change", "missing"),
    [
        ({"topic": " "}, ["topic"]),
        ({"answer": " "}, ["answer"]),
        ({"visual_requirement": "\n"}, ["visual_requirement"]),
        ({"persona": {"speaker_id": " ", "guide": "말투"}}, ["persona"]),
        ({"persona": {"speaker_id": "doldori", "guide": " "}}, ["persona"]),
        ({"sources": []}, ["sources"]),
        ({"topic": "", "sources": []}, ["topic", "sources"]),
    ],
)
def test_missing_input(change: dict[str, Any], missing: list[str]) -> None:
    assert PilotInput.model_validate(json.loads(_INPUT) | change).missing() == missing


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"mode": "podcast"}, "mode"),
        ({"speaker": "doldori"}, "모르는 칸"),
        ({"sources": [{"ref": "번호없음", "text": "사실"}]}, "ref"),
        ({"sources": [{"ref": "til@0#1", "text": "사실"}]}, "ref"),
        ({"sources": [{"ref": "til@1#3", "text": t} for t in ("가", "나")]}, "겹친다"),
        ({"sources": [{"ref": r, "text": "사실"} for r in ("til@2#1", "til@3#2")]}, "섞였다"),
        ({"sources": [{"ref": r, "text": "사실"} for r in ("a@1#1", "b@1#2")]}, "섞였다"),
    ],
)
def test_bad_input(change: dict[str, Any], field: str) -> None:
    with pytest.raises(ValidationError, match=field):
        PilotInput.model_validate(json.loads(_INPUT) | change)


def _previous() -> dict[str, Any]:
    """고치기 전 콘티 전체. 문서에는 마지막 장면만 있어 나머지는 출력 예시로 채운다."""
    short = json.loads(_REVISION)["revision"]["previous_storyboard"]
    raw = json.loads(_OUTPUT)
    raw["scenes"][-1] = {k: v for k, v in short["scenes"][0].items() if k != "scene_id"}
    return _save(_parse(raw), candidate_id=short["candidate_id"])


def _revise(**change: Any) -> PilotInput:
    revision = json.loads(_REVISION)["revision"] | {"previous_storyboard": _previous()} | change
    return PilotInput.model_validate(json.loads(_INPUT) | {"revision": revision})


def _feedback(location: str = "s5.narration", ref: str = REF) -> dict[str, Any]:
    return {"feedback": [{"location": location, "detail": "고칠 점", "evidence_refs": [ref]}]}


def test_example_revision() -> None:
    previous = _previous()
    short = json.loads(_REVISION)["revision"]["previous_storyboard"]
    assert {k: previous[k] for k in short} | {"scenes": previous["scenes"][-1:]} == short
    # 피드백대로 external 예외가 정말 빠진 콘티다
    assert "external" not in json.dumps(previous)
    assert _revise().revision is not None


def test_previous_storyboard_survives_db() -> None:
    """JSONB는 칸 순서를 바꿔 돌려준다."""
    _revise(previous_storyboard=json.loads(json.dumps(_previous(), sort_keys=True)))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"previous_version": 0}, "greater_than_equal"),
        ({"previous_version": 2}, "버전이"),
        ({"candidate_id": "pilot-doldori-99"}, "고치려는 콘티가 아니다"),
        ({"feedback": []}, "feedback"),
        (_feedback(ref="til-docker-volume@1#99"), r"없는 근거를 쓴 순서: \[1\]"),
    ],
)
def test_bad_revision(change: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValidationError, match=reason):
        _revise(**change)


def test_comment_and_revision_are_not_given_together() -> None:
    with pytest.raises(ValidationError, match="함께 넣었다"):
        PilotInput.model_validate(_revise().model_dump() | {"comment": "도입이 지루함"})


@pytest.mark.parametrize("location", ["전체", "title", "s5", "s4.visual.right"])
def test_feedback_location(location: str) -> None:
    _revise(**_feedback(location))


@pytest.mark.parametrize(
    "location",
    ["s6", "s6.narration", "s5.naration", "s5.visual.right", "s3,s5", "title.컨테이너", "version"],
)
def test_bad_feedback_location(location: str) -> None:
    with pytest.raises(ValidationError, match=r"없는 위치를 가리킨 순서: \[1\]"):
        _revise(**_feedback(location))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"speaker_id": "suseong"}, "화자가"),
        ({"title": " "}, "title"),
        ({"scenes": []}, "scenes too_short"),
        ({"title": "바뀐 제목"}, "저장할 때와 다르다"),
        ({"scenes": _previous()["scenes"][:-1]}, "저장할 때와 다르다"),
        ({"scenes": _previous()["scenes"][1:]}, "저장할 때와 다르다"),
    ],
)
def test_bad_previous_storyboard(change: dict[str, Any], reason: str) -> None:
    with pytest.raises(ValidationError, match=reason):
        _revise(previous_storyboard=_previous() | change)


def test_previous_storyboard_from_other_sources() -> None:
    data = json.loads(_INPUT) | json.loads(_REVISION)
    data["revision"]["previous_storyboard"] = _previous()
    del data["sources"][0]  # 2번째 장면만 쓰는 근거
    with pytest.raises(ValidationError, match=r"없는 근거를 쓴 장면: \[2\]"):
        PilotInput.model_validate(data)


def test_missing_input_comes_before_revision() -> None:
    data = json.loads(_INPUT) | json.loads(_REVISION) | {"sources": []}
    assert PilotInput.model_validate(data).missing() == ["sources"]


# ---- 프롬프트 ----


@pytest.mark.parametrize(
    "word", [*HOOK_TYPES, "title_card", "code", "flow", "comparison", "SOURCE_CONFLICT", "comment"]
)
def test_prompt_explains_every_choice(word: str) -> None:
    assert f"`{word}`" in PROMPT or f'"{word}"' in PROMPT


# ---- 출력: 받아야 하는 것 ----


def test_example_output_has_no_warnings() -> None:
    assert warnings(_parse(json.loads(_OUTPUT))) == []


@pytest.mark.parametrize("hook_type", HOOK_TYPES)
def test_every_hook_type(hook_type: str) -> None:
    assert _parse(json.loads(_OUTPUT) | {"hook_type": hook_type}).hook_type == hook_type


@pytest.mark.parametrize(
    ("scene", "change"),
    [
        (FLOW, {"visual_type": "title_card", "visual": {}}),
        (FLOW, {"evidence_refs": []}),
        (FLOW, {"visual": {"kind": "flow", "steps": ["a", "b"], "highlight_steps": [1, 2]}}),
        (CODE, {"visual": {"language": "bash", "code": "a\nb", "highlight_lines": [1, 2]}}),
    ],
)
def test_good_scene(scene: int, change: dict[str, Any]) -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][scene] |= change
    assert _parse(raw).model_dump() == raw


@pytest.mark.parametrize("highlight", ["left", "right", "both"])
def test_comparison_highlight(highlight: str) -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][COMPARISON]["visual"]["highlight"] = highlight
    assert _parse(raw).model_dump() == raw


# ---- 출력: 막아야 하는 것 ----


@pytest.mark.parametrize("text", ["{", f"```json\n{_OUTPUT}\n```"])
def test_not_json_object(text: str) -> None:
    with pytest.raises(RetryableError, match="콘티 형식 오류"):
        parse_output(text, SOURCES)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"status": "DONE"}, "union_tag_invalid"),
        ({"hook_type": "joke"}, "hook_type"),
        ({"title": " "}, "title"),
        ({"scenes": []}, "scenes"),
    ],
)
def test_bad_storyboard(change: dict[str, Any], reason: str) -> None:
    _assert_rejected(json.loads(_OUTPUT) | change, reason)


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"narration": " "}, "narration"),
        ({"speaker_id": "doldori"}, "모르는 칸"),
        ({"visual_type": "text"}, r"scenes\.0 union_tag_invalid"),
        ({"visual_type": "code", "visual": {}}, "language"),
        ({"visual_type": "title_card"}, "모르는 칸"),
        ({"evidence_refs": [REF, "없는번호"]}, r"근거 번호를 쓴 순서: \[1\]"),
    ],
)
def test_bad_scene(change: dict[str, Any], reason: str) -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][FLOW] |= change
    _assert_rejected(raw, reason)


@pytest.mark.parametrize(
    ("scene", "change", "reason"),
    [
        (FLOW, {"kind": "chart"}, r"visual union_tag_invalid"),
        (FLOW, {"steps": [], "highlight_steps": [1]}, r"flow\.steps"),
        (FLOW, {"steps": ["a", " "]}, r"flow\.steps"),
        (FLOW, {"steps": ["a", "b"], "highlight_steps": [0]}, "highlight_steps는 1~2"),
        (FLOW, {"steps": ["a", "b"], "highlight_steps": [1, 3]}, "highlight_steps는 1~2"),
        (FLOW, {"highlight_steps": []}, "highlight_steps"),
        (COMPARISON, {"highlight": None}, "highlight"),
        (CODE, {"highlight_lines": []}, "highlight_lines"),
        (CODE, {"code": "a\nb", "highlight_lines": [0]}, "highlight_lines는 1~2"),
        (CODE, {"code": "a\nb", "highlight_lines": [1, 3]}, "highlight_lines는 1~2"),
    ],
)
def test_bad_visual(scene: int, change: dict[str, Any], reason: str) -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][scene]["visual"] |= change
    _assert_rejected(raw, reason)


@pytest.mark.parametrize(
    "change",
    [{"status": "비밀값"}, {"hook_type": "비밀값"}, {"scenes": ["비밀값"]}, {"비밀값": 1}],
)
def test_output_error_hides_value(change: dict[str, Any]) -> None:
    with pytest.raises(RetryableError) as caught:
        parse_output(json.dumps(json.loads(_OUTPUT) | change), SOURCES)
    assert "비밀값" not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "change",
    [
        {"mode": "비밀값"},
        {"비밀값": 1},
        {"previous_storyboard": {"비밀값": 1}},
        {"previous_storyboard": {"scenes": [{"visual_type": "비밀값"}]}},
    ],
)
def test_input_error_hides_value(change: dict[str, Any]) -> None:
    revision = json.loads(_REVISION)["revision"]
    if "previous_storyboard" in change:
        change = {"revision": revision | change}
    with pytest.raises(ValidationError) as caught:
        PilotInput.model_validate(json.loads(_INPUT) | change)
    assert "비밀값" not in str(caught.value)


# ---- 자료끼리 결론이 다를 때 ----


def test_source_conflict() -> None:
    raw = {
        "status": "SOURCE_CONFLICT",
        "conflicts": [{"detail": "결론이 다르다", "evidence_refs": [REF]}],
    }
    result = parse_output(json.dumps(raw), SOURCES)
    assert isinstance(result, SourceConflict)
    assert result.model_dump() == raw


@pytest.mark.parametrize(
    ("conflicts", "reason"),
    [
        ([], "conflicts"),
        ([{"detail": " ", "evidence_refs": [REF]}], "detail"),
        ([{"detail": "결론이 다르다", "evidence_refs": ["없는번호"]}], r"순서: \[1\]"),
    ],
)
def test_bad_source_conflict(conflicts: list[Any], reason: str) -> None:
    _assert_rejected({"status": "SOURCE_CONFLICT", "conflicts": conflicts}, reason)


# ---- 권장 기준 경고: 기준값 바로 안쪽은 조용하고, 하나만 넘으면 알린다 ----


def _storyboard(scenes: int = 5, length: int = 300, **change: Any) -> Storyboard:
    raw = json.loads(_OUTPUT)
    base = raw["scenes"][FLOW] | {"narration": "가"} | change
    raw["scenes"] = [dict(base) for _ in range(scenes)]
    raw["scenes"][0]["narration"] = "가 " * (length - scenes + 1)  # 공백은 세지 않는다
    return _parse(raw)


@pytest.mark.parametrize("length", [200, 500])
def test_length_in_range(length: int) -> None:
    assert warnings(_storyboard(length=length)) == []


@pytest.mark.parametrize("length", [199, 501])
def test_length_out_of_range(length: int) -> None:
    assert warnings(_storyboard(length=length)) == [f"전체 대사 {length}자 (권장 200~500자)"]


@pytest.mark.parametrize("scenes", [5, 10])
def test_scene_count_in_range(scenes: int) -> None:
    assert warnings(_storyboard(scenes=scenes)) == []


@pytest.mark.parametrize("scenes", [4, 11])
def test_scene_count_out_of_range(scenes: int) -> None:
    assert warnings(_storyboard(scenes=scenes)) == [f"장면 {scenes}개 (권장 5~10개)"]


def test_subtitle_length() -> None:
    assert warnings(_storyboard(subtitle="가 " * 20)) == []
    assert warnings(_storyboard(subtitle="가" * 21)) == [
        f"s{n}.subtitle 21자 (권장 20자 이하)" for n in range(1, 6)
    ]


def test_empty_evidence_is_warned() -> None:
    raw = json.loads(_OUTPUT)
    raw["scenes"][1]["evidence_refs"] = []
    assert warnings(_parse(raw)) == ["s2.evidence_refs 비어 있음"]


# ---- 저장 ----


def test_example_saved() -> None:
    saved = _save(_parse(json.loads(_OUTPUT)))
    assert saved | {"scenes": saved["scenes"][:1]} == json.loads(_SAVED)


@pytest.mark.parametrize("version", [0, -1])
def test_saved_version_starts_at_one(version: int) -> None:
    """내용과 해시가 맞아도 버전이 1보다 작으면 읽지 않는다."""
    saved = _save(_parse(json.loads(_OUTPUT)))
    assert validate_saved(saved).version == 1
    with pytest.raises(ValidationError, match="greater_than_equal"):
        validate_saved(_save(_parse(json.loads(_OUTPUT)), version=version))


def test_state_doc_matches_saved() -> None:
    """State 문서의 콘티 원문에 다른 칸이 섞이면 previous_storyboard로 넣을 수 없다."""
    text = _DOC.with_name("flow-nodes-state.md").read_text(encoding="utf-8")
    state: dict[str, Any] = {}
    exec(text.split("```python\n")[1].split("```")[0], state)  # noqa: S102
    saved = _save(_parse(json.loads(_OUTPUT)))
    assert state["Storyboard"].__annotations__.keys() == saved.keys()
    assert state["Scene"].__annotations__.keys() == saved["scenes"][0].keys()


def test_saved_keeps_every_scene() -> None:
    raw = json.loads(_OUTPUT)
    saved = json.loads(json.dumps(_save(_parse(raw))))  # DB에 JSON으로 넣을 수 있어야 한다
    assert saved["scenes"] == [
        {"scene_id": f"s{n}", **scene} for n, scene in enumerate(raw["scenes"], start=1)
    ]

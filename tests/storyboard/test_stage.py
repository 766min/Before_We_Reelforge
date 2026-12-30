"""AI 연출의 검사와 다시 요청하기. AI는 가짜 답으로 대신한다.

tests/fixtures/video_stage_references.json은 좋다고 고른 영상 세 편의 연출이다.
"""

import copy
import json
import re
from pathlib import Path
from typing import Any

import pytest

from common.exceptions import RetryableError
from storyboard.direction import _THINGS
from storyboard.pilot import DiagramScene, Scene, TitleCardScene
from storyboard.stage import FLOOR, HELD, PLACE_NAMES, check, stage

ROOT = Path(__file__).parents[2]
REFERENCES: dict[str, Any] = json.loads(
    (ROOT / "tests/fixtures/video_stage_references.json").read_text(encoding="utf-8")
)


def scenes_of(made: list[dict[str, Any]]) -> list[Scene]:
    found: list[Scene] = []
    for one in made:
        kind = "diagram" if one["visual"] else "title_card"
        model = DiagramScene if one["visual"] else TitleCardScene
        text = {name: one[name] for name in ("narration", "subtitle", "visual")}
        found.append(
            model.model_validate(
                {**text, "visual_type": kind, "screen": "화면", "evidence_refs": []}
            )
        )
    return found


class Fake:
    """정해 둔 답을 차례로 준다."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.asked: list[str] = []

    def generate(self, prompt: str) -> str:
        self.asked.append(prompt)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, str) else json.dumps({"scenes": answer})


def run(reference: dict[str, Any], generate: Fake) -> list[dict[str, Any] | None]:
    scenes = reference["scenes"]
    captions = [one["captions"] for one in scenes]
    return stage(reference["title"], scenes_of(scenes), captions, generate)


def answers(reference: dict[str, Any]) -> list[dict[str, Any]]:
    return [copy.deepcopy(one["direction"]) for one in reference["scenes"]]


@pytest.mark.parametrize("name", REFERENCES)
def test_the_approved_videos_can_be_expressed_and_pass_the_checks(name: str) -> None:
    reference = REFERENCES[name]
    generate = Fake(f"```json\n{json.dumps({'scenes': answers(reference)})}\n```")

    made = run(reference, generate)

    assert len(generate.asked) == 1
    for plan, scene in zip(made, reference["scenes"], strict=True):
        assert plan is not None
        assert len(plan["cues"]) == len(scene["direction"]["cues"])
        assert plan["shots"]


def prop(name: str, kind: str, label: str, slot: str | None, **more: Any) -> dict[str, Any]:
    return {"id": name, "kind": kind, "label": label, "slot": slot, **more}


# 참고 영상과 겹치는 낱말이 없는 주제. 연출 규칙(direction.py)은 아무것도 모른다
HASHING = {
    "title": "비밀번호를 왜 해시로 저장할까?",
    "scenes": [
        {
            "subtitle": "비밀번호를 왜 해시로?",
            "narration": "원문을 적어 두면 바로 읽혀요. 해시로 바꾸면 원문은 지워요. "
            "원문 백업은 지울 수 있어요.",
            "visual": {
                "kind": "flow",
                "steps": ["원문 저장: 바로 읽힘", "해시 저장: 원문 삭제"],
                "highlight_steps": [2],
            },
            "captions": [
                "원문을 적어 두면,",
                "유출될 때 바로 읽혀요.",
                "해시로 바꾸면 원문은 지워요. 원문 백업은 지울 수 있어요.",
            ],
        }
    ],
}
GOOD = {
    "place": "workshop",
    "props": [
        prop("raw", "block", "원문", "left"),
        prop("hash", "mold", "해시", "right", caption=2),
    ],
    "cues": [
        {"caption": 1, "do": "shake", "prop": "raw"},
        {"caption": 2, "do": "push", "prop": "raw", "evidence": "원문은 지워요"},
        {"caption": 2, "do": "glow", "prop": "hash"},
    ],
    "shots": [{"caption": 0, "size": "wide", "on": "all", "move": "crane"}],
}


def test_an_unrelated_topic_gets_its_own_props_and_state_changes() -> None:
    (plan,) = run(HASHING, Fake([GOOD]))

    assert plan is not None
    assert [one["label"] for one in plan["props"]] == ["원문", "해시"]
    assert [cue["do"] for cue in plan["cues"]] == ["shake", "push", "glow"]
    assert plan["mood"] == "worried"


def broken(change: str) -> dict[str, Any]:
    made: dict[str, Any] = copy.deepcopy(GOOD)
    raw, hashed = made["props"]
    push = made["cues"][1]
    if change == "unknown kind":
        raw["kind"] = "rocket"
    if change == "unknown place":
        made["place"] = "moon"
    if change == "unknown field":
        raw["at"] = [0, 0]
    if change == "ungrounded label":
        raw["label"] = "99.9%"
    if change == "long label":
        raw["label"] = "원문을적어두면유출될때"
    if change == "missing target":
        made["cues"][0]["prop"] = "nothing"
    if change == "used after removal":
        made["cues"].append({"caption": 2, "do": "point", "prop": "raw"})
    if change == "used before it appears":
        made["cues"].insert(0, {"caption": 0, "do": "point", "prop": "hash"})
    if change == "removal without a quote":
        del push["evidence"]
    if change == "removal quoted from nowhere":
        push["evidence"] = "데이터베이스를 삭제해요"
    if change == "removal that only might happen":
        push["evidence"] = "원문 백업은 지울 수 있어요"
    if change == "removal of something else":
        push["prop"] = "hash"
    if change == "camera before it appears":
        made["shots"][0]["on"] = "hash"
    if change == "camera after removal":
        made["shots"].append({"caption": 2, "size": "close", "on": "raw", "move": "still"})
        made["cues"] = made["cues"][:2]  # glow는 2번에 나타나는 해시를 쓰므로 뺀다
        made["props"] = [raw]
        push["caption"] = 1
    if change == "no camera":
        made["shots"] = []
    if change == "camera on nothing":
        made["shots"][0]["on"] = "nothing"
    if change == "caption out of range":
        made["shots"][0]["caption"] = 3
    if change == "two things in one spot":
        hashed["slot"] = "left"
        hashed["caption"] = None
    if change == "small thing nobody holds":
        made["props"].append(prop("note", "file", "파일", None))
    return made


@pytest.mark.parametrize(
    "change",
    [
        "unknown kind",
        "unknown place",
        "unknown field",
        "ungrounded label",
        "long label",
        "missing target",
        "used after removal",
        "used before it appears",
        "removal without a quote",
        "removal quoted from nowhere",
        "removal that only might happen",
        "removal of something else",
        "camera before it appears",
        "camera after removal",
        "no camera",
        "camera on nothing",
        "caption out of range",
        "two things in one spot",
        "small thing nobody holds",
    ],
)
def test_a_direction_that_cannot_be_trusted_is_asked_once_more_then_dropped(change: str) -> None:
    generate = Fake([broken(change)], [broken(change)])

    assert run(HASHING, generate) == [None]
    assert len(generate.asked) == 2


@pytest.mark.parametrize(
    "said, quote, target, passes",
    [
        ("컨테이너를 지우면 볼륨은 남아요.", "컨테이너를 지우면", "box", True),
        ("컨테이너를 지우면 볼륨은 남아요.", "컨테이너를 지우면", "vol", False),
        ("컨테이너 볼륨 삭제", "컨테이너 볼륨 삭제", "box", False),
        ("컨테이너 안의 데이터를 지우면 돼요.", "컨테이너 안의 데이터를 지우면", "box", False),
        ("컨테이너를 지울 수 있어요.", "컨테이너를 지울", "box", False),
    ],
)
def test_a_removal_belongs_to_the_thing_named_before_it(
    said: str, quote: str, target: str, passes: bool
) -> None:
    scene = {"narration": said, "subtitle": "무엇이 남을까?", "visual": {}, "captions": [said]}
    direction = {
        "place": "warehouse",
        "props": [
            prop("box", "container", "컨테이너", "left"),
            prop("vol", "drum", "볼륨", "right"),
        ],
        "cues": [{"caption": 0, "do": "vanish", "prop": target, "evidence": quote}],
        "shots": [{"caption": 0, "size": "wide", "on": "all", "move": "still"}],
    }

    made = run({"title": "볼륨", "scenes": [scene]}, Fake([direction], [direction]))

    assert (made[0] is not None) is passes


@pytest.mark.parametrize(
    "change, reason",
    [("camera before it appears", "hidden"), ("camera after removal", "hidden")],
)
def test_the_camera_check_itself_rejects_it(change: str, reason: str) -> None:
    reference: dict[str, Any] = HASHING
    (scene,) = scenes_of(reference["scenes"])
    corpus = "원문해시"

    with pytest.raises(ValueError, match=reason):
        check(broken(change), scene, 3, corpus)


def test_the_second_answer_is_used_when_the_first_is_wrong() -> None:
    generate = Fake("그림으로 설명할게요", [GOOD])

    assert run(HASHING, generate)[0] is not None
    assert '"errors"' in generate.asked[1]


def test_scenes_that_passed_survive_a_failed_retry() -> None:
    reference = REFERENCES["api"]
    first = answers(reference)
    first[0] = {}

    made = run(reference, Fake(first, RetryableError("끊김")))

    assert made[0] is None and all(made[1:])


def test_a_call_that_fails_at_once_is_reported_to_the_caller() -> None:
    with pytest.raises(RetryableError):
        run(HASHING, Fake(RetryableError("끊김")))


def test_the_names_offered_to_the_ai_are_the_ones_remotion_draws() -> None:
    things = (ROOT / "remotion/src/things.tsx").read_text(encoding="utf-8")
    drawn = re.findall(r"^  (\w+): \{ make:", things, re.MULTILINE)
    places = (ROOT / "remotion/src/places.tsx").read_text(encoding="utf-8")

    assert set(drawn) == {*FLOOR, *HELD}
    assert {kind for _, _, kind, _, _ in _THINGS} <= {*FLOOR, *HELD}
    assert all(re.search(rf"\b{name}:", places) for name in PLACE_NAMES)

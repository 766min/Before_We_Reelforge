"""콘티의 글이 장소, 행동, 카메라로 바뀌는 규칙. 그리는 쪽은 remotion/test가 확인한다."""

import re
from pathlib import Path
from typing import Any

import pytest

from storyboard.direction import _THINGS, PLACES, direct
from storyboard.pilot import DiagramScene, Scene

REMOTION = Path(__file__).parents[2] / "remotion" / "src"


def flow(*steps: str, narration: str = "말한다.", subtitle: str = "제목") -> Scene:
    visual = {"kind": "flow", "steps": list(steps), "highlight_steps": [1]}
    text = {"narration": narration, "subtitle": subtitle, "screen": "화면", "evidence_refs": []}
    return DiagramScene.model_validate({**text, "visual_type": "diagram", "visual": visual})


def plan(*steps: str, captions: list[str] | None = None) -> dict[str, Any]:
    return direct([flow(*steps)], [captions or ["말한다."]], "room")[0]


def did(made: dict[str, Any]) -> list[tuple[str, str]]:
    """대사에 반응하는 몸짓을 뺀, 물건에 한 일."""
    return [(cue["do"], cue["prop"]) for cue in made["cues"] if "prop" in cue]


def test_deleting_a_container_takes_its_file_but_not_the_volume_copy() -> None:
    made = plan(
        "컨테이너에 파일 저장", "볼륨에 파일 저장", "컨테이너 삭제", "볼륨에 쓴 파일은 남음"
    )

    assert ("push", "container") in did(made)
    assert did(made)[-2:] == [("glow", "volume"), ("point", "volume")]
    puts = {cue["prop"]: cue["to"] for cue in made["cues"] if cue["do"] == "put"}
    assert puts == {"file": "container", "file@volume": "volume"}


def test_a_possibility_or_a_question_is_not_shown_as_done() -> None:
    for text in ("컨테이너가 사라질 수 있음", "컨테이너 삭제하면 사라질까?"):
        done = {name for name, _ in did(plan(text))}
        assert done == {"think", "waver"}, text


@pytest.mark.parametrize("before", ["컨테이너 삭제하지 않음", "컨테이너를 삭제하면 사라질까?"])
def test_doing_it_after_not_doing_it_is_still_shown(before: str) -> None:
    cues = [cue for cue in plan(before, "컨테이너 삭제")["cues"] if cue.get("prop") == "container"]

    assert [(cue["do"], cue["at"][1]) for cue in cues if cue["do"] in ("think", "push")] == [
        ("think", 0),
        ("push", 1),
    ]
    # 같은 말을 되풀이하면 그대로 한 번만 움직인다
    assert did(plan("컨테이너 삭제", "컨테이너 삭제")).count(("push", "container")) == 1


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        # 지운 것의 이름이 없으면 앞에서 말한 볼륨을 지우지 않는다
        (["볼륨에 파일 저장", "삭제 후: 새 컨테이너 생성"], ("push", None)),
        # 파일만 지우면 담긴 곳은 남는다
        (["컨테이너에 파일 저장", "파일 삭제"], ("vanish", "file")),
        (["캐시에 데이터 저장", "캐시 데이터 삭제"], ("vanish", "data")),
        # 뒤에 온 이름이 하려는 말이다
        (["컨테이너 삭제 후 볼륨에 파일 남음"], ("glow", "volume")),
        (["컨테이너 밖의 볼륨"], ("point", "volume")),
        # 이름의 일부를 다른 물건으로 읽지 않는다
        (["main 브랜치에 커밋 추가"], ("put", "main")),
        (["main에서 새 브랜치로 나누기"], ("pop", "branch")),
        # 이어지지 않았다는 말을 잇는 모습으로 그리지 않는다
        (["web과 db의 네트워크 미연결"], ("link", None)),
    ],
)
def test_the_right_object_is_acted_on(steps: list[str], expected: tuple[str, str | None]) -> None:
    do, target = expected
    cues = [cue for cue in plan(*steps)["cues"] if cue["do"] == do]

    assert [cue["to"] if do == "put" else cue["prop"] for cue in cues] == [target] * bool(target)


def test_narration_alone_never_changes_an_object() -> None:
    scene = flow("컨테이너 실행", narration="컨테이너를 삭제하면 파일이 사라진다.")
    made = direct([scene], [["컨테이너를 삭제하면", "파일이 사라진다."]], "room")[0]

    assert not {"push", "vanish", "shake"} & {cue["do"] for cue in made["cues"]}


def test_scenes_move_to_the_place_their_words_name() -> None:
    scenes = [
        flow("컨테이너 실행", subtitle="도커 이미지"),
        flow("새 브랜치에 커밋", subtitle="git 브랜치"),
        flow("다음", subtitle="다음"),  # 단서가 없으면 앞 장소에 머문다
    ]

    made = direct(scenes, [["말한다."]] * 3, "room")

    assert [one["place"] for one in made] == ["harbor", "orchard", "orchard"]
    assert made[2]["start"] == [cue["to"] for cue in made[1]["cues"] if cue["do"] == "walk"][-1]
    assert [one["transition"] for one in made] == ["cut", "cut", "walk"]


def test_unknown_topic_uses_the_chosen_background_and_labelled_blocks() -> None:
    made = plan("가나다", "라마바")

    assert made["place"] == "room"
    assert [(prop["kind"], prop["label"]) for prop in made["props"]] == [
        ("block", "가나다"),
        ("block", "라마바"),
    ]


def test_a_comparison_of_unknown_words_still_has_two_sides_to_show() -> None:
    visual = {
        "kind": "comparison",
        "left": "변경 전: 장소 7곳, 장소당 장면 0.6초",
        "right": "변경 후: 장소 7곳, 장소당 장면 0.2초",
        "difference": "장면 길이",
        "highlight": "right",
    }
    text = {"narration": "말한다.", "subtitle": "제목", "screen": "화면", "evidence_refs": []}
    scene = DiagramScene.model_validate({**text, "visual_type": "diagram", "visual": visual})

    made = direct([scene], [["전에는", "이제는"]], "room")[0]

    left, right = made["props"]
    assert left["at"][0] < 0 < right["at"][0]
    assert {cue.get("prop") for cue in made["cues"]} >= {left["id"], right["id"]}


def test_steps_start_with_the_caption_that_says_them() -> None:
    captions = ["먼저 파일을 만들고", "저장한다.", "그다음에", "컨테이너를 삭제하면", "끝난다."]

    assert plan("파일 만들기", "컨테이너 삭제", captions=captions)["beats"] in ([0, 2], [0, 3])


def test_what_is_said_matters_more_than_where_a_sentence_starts() -> None:
    captions = ["이미 올라간 키는", "서버에서 폐기해요.", "그러면 예전 키로 온", "요청은 막혀요."]

    assert plan("서버에 키 있음", "서버에서 키 폐기", captions=captions)["beats"] == [0, 1]


def test_parts_joined_by_arrows_follow_the_words() -> None:
    captions = ["파일을 저장해요.", "이어서 말해요.", "더 말해요.", "컨테이너를 삭제해요."]
    made = plan("컨테이너에 파일 저장 → 컨테이너 삭제", captions=captions)

    # 반씩 나누지 않고 삭제를 말할 때 넘어간다
    assert made["parts"] == [[0.0, 0.676]]
    assert next(cue["at"] for cue in made["cues"] if cue["do"] == "push") == ("step", 0, 0.676)


def test_something_cleared_before_it_was_put_was_already_inside() -> None:
    made = plan("캐시에 든 데이터 삭제")

    assert {prop["id"]: prop.get("in") for prop in made["props"]} == {
        "cache": None,
        "data": "cache",
    }
    assert ("vanish", "data") in did(made)


def test_every_name_in_the_plan_can_be_drawn() -> None:
    """이름이 어긋나면 그릴 때 멈추거나 엉뚱한 상자가 나온다."""

    def names(file: str, start: str) -> set[str]:
        body = (REMOTION / file).read_text("utf-8").split(start, 1)[1].split("\n};", 1)[0]
        return set(re.findall(r"^  (\w+): ", body, re.MULTILINE))

    rooms = {"room", "office", "warehouse", "cafe"}
    assert set(PLACES) <= names("places.tsx", "const OPEN") | rooms
    kinds = {kind for _, _, kind, _, _ in _THINGS} | {"block", "house"}
    assert kinds <= names("things.tsx", "export const THINGS")
    planner = Path(direct.__code__.co_filename).read_text("utf-8")
    acts = set(re.findall(r'\.cue\([^"\n]*(?:\([^)]*\))?[^"\n]*"(\w+)"', planner))
    moves = {"walk", "run", "step", "caption"}  # 걷기는 자리로, 나머지는 시각으로 읽는다
    drawn = names("actions.ts", "ACTIONS") | {
        *("vanish", "waver", "shake", "glow", "loop", "send", "link", "pop", "sleep")
    }
    assert acts - moves <= drawn

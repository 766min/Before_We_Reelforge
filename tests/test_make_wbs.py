"""WBS를 만드는 스크립트가 이슈 본문과 PR을 바르게 읽는지 확인한다. GitHub는 부르지 않는다."""

import pytest

from make_wbs import closed, linked, page, prerequisites, progress

OPEN_ISSUE = {
    "number": 9999,
    "title": "x",
    "state": "OPEN",
    "stateReason": None,
    "body": "",
    "assignees": {"nodes": []},
}
# 노드 표가 가리키는 이슈는 모두 있어야 한다
NODE_ISSUES = [
    {**OPEN_ISSUE, "number": n, "state": "CLOSED", "stateReason": "COMPLETED"}
    for n in (15, 16, 18, 41, 43, 44, 46, 47, 86, 104, 105, 106, 107, 108, 122)
]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("선행 이슈 #14, #16<br><br>완료 기준 #99", [([14, 16], "")]),
        ("## 선행 이슈\n\n* [BEF-28](<https://x/a>): 일부만\n\n## 참고\n#5", [([34], "일부만")]),
        ("## 선행 이슈\n\nBEF-65. 화면(#45)이 쓴다.\n", [([109], "화면(#45)이 쓴다.")]),
        (
            "## 선행 이슈\n\n* 766min/Before_We_Reelforge#34: 정의 확정. #34 전체는 아니다.\n"
            "* PR #81",
            [([34], "정의 확정. #34 전체는 아니다."), ([], "PR #81")],
        ),
        ("## 선행 이슈\n\n없음 (#34와 병렬)", [([], "없음")]),
        ("## 목적", [([], "적혀 있지 않음")]),
        (
            "## 선행 이슈\n\nBEF-28, BEF-999: 계약 확정",
            [([34], "BEF-999 · GitHub 이슈 미확인. 계약 확정")],
        ),
        ("## 선행 이슈\n\n#34, #81: 계약 확정", [([34], "#81 · 이슈가 아님. 계약 확정")]),
    ],
)
def test_prerequisites(text: str, expected: list[tuple[list[int], str]]) -> None:
    assert prerequisites(text, {5, 14, 16, 34, 45, 99, 109}) == expected


def test_page_marks_missing_owner_and_unknown_number() -> None:
    issue = {**OPEN_ISSUE, "title": "<b>"}
    pull = {"number": 7, "state": "MERGED", "author": {"login": "a"}}
    pulls = [
        {**pull, "body": "Refs BEF-1\nRefs #9999\n"},
        {**pull, "body": "Refs #99990, 설명"},
        {**pull, "body": "참고 #9999"},
    ]
    assert linked(9999, pulls) == (pulls[:1], [])
    one_line = {**pull, "body": "## 요약 고침 Refs BEF-1 Refs #9999 - 범위"}
    assert linked(9999, [one_line]) == ([one_line], [])
    made = page([issue, *NODE_ISSUES], pulls, "지금")
    assert "BEF 미확인 · #9999</a></td><td>&lt;b&gt;</td>" in made
    assert (
        '<span class="none">미정</span></td><td>적혀 있지 않음</td><td>진행 중 · 일부 머지됨'
        in made
    )


def test_pull_with_conflicting_numbers_is_not_counted() -> None:
    # PR #175: 본문은 BEF-17(#19)과 #18(BEF-16)을 함께 적었다
    pull = {"number": 175, "state": "MERGED", "body": "Refs BEF-17\nRefs #18\n"}
    assert linked(18, [pull]) == ([], [pull])
    assert linked(19, [pull]) == ([], [pull])
    assert progress({"state": "OPEN"}, [], [pull]) == "미확인 · PR 번호 확인 필요"
    right = {**pull, "body": "Refs BEF-16, BEF-17\nRefs #18, #19\n"}
    assert linked(18, [right]) == linked(19, [right]) == ([right], [])


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("COMPLETED", "완료"),
        ("NOT_PLANNED", "완료 아님 · 하지 않기로 함"),
        ("DUPLICATE", "완료 아님 · 중복"),
        (None, "닫힘 · 이유 미확인"),
    ],
)
def test_closed(reason: str | None, expected: str) -> None:
    assert closed({"stateReason": reason}) == expected


def test_page_keeps_partial_condition_and_number_clash() -> None:
    body = (
        "## 선행 이슈\n\n* 766min/Before_We_Reelforge#34: "
        "external_resources 관련 스키마·정합성 계약 확정. "
        "766min/Before_We_Reelforge#34 전체 완료가 아니라 "
        "이 테이블에 필요한 정의의 확인 범위를 대조한다."
    )
    # 18은 NODE_ISSUES에도 있어, 뒤에 적은 열린 이슈가 이긴다
    issues = [*NODE_ISSUES, *({**OPEN_ISSUE, "number": n} for n in (18, 34))]
    issues.append({**OPEN_ISSUE, "number": 95, "body": body})
    pull = {"number": 175, "state": "MERGED", "author": {"login": "a"}}
    made = page(issues, [{**pull, "body": "Refs BEF-17\nRefs #18\n"}], "지금")
    assert (
        "필요한 일부가 끝났는지 미확인<br>external_resources 관련 스키마·정합성 계약 확정. "
        "#34 전체 완료가 아니라 이 테이블에 필요한 정의의 확인 범위를 대조한다."
    ) in made
    assert "번호 충돌(BEF-17, #18)" in made
    assert "미확인 · PR 번호 확인 필요" in made

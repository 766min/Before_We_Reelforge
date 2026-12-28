"""WBS를 만드는 스크립트가 이슈 본문과 PR을 바르게 읽는지 확인한다. GitHub는 부르지 않는다."""

import pytest

from make_wbs import linked, page, prerequisites, progress


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("P1 · 선행 이슈 t/r#14, t/r#16<br><br>완료 기준 #99", ([14, 16], [])),
        (
            "## 선행 이슈\n\n* [BEF-28](<https://x/BEF-28/a>): #34 전부는 아님\n\n## 참고\n#5",
            ([34], []),
        ),
        ("## 선행 이슈\n\nBEF-65. 화면(#45)이 이것을 쓴다.\n", ([109], [])),
        ("## 선행 이슈\n\n없음 (#34와 병렬)", ([], ["없음"])),
        ("## 선행 이슈\n\n팀 스키마 확정", ([], ["팀 스키마 확정"])),
        (
            "## 선행 이슈\n\n* t/r#34: 계약\n* 비교 기능: 등록. 뒤에\n* PR #81",
            ([34], ["비교 기능: 등록", "PR #81"]),
        ),
        ("## 목적", ([], ["적혀 있지 않음"])),
    ],
)
def test_prerequisites(body: str, expected: tuple[list[int], list[str]]) -> None:
    assert prerequisites(body, {5, 14, 16, 34, 45, 99, 109}) == expected


def test_page_marks_missing_owner_and_unknown_number() -> None:
    issue = {
        "number": 9999,
        "title": "<b>",
        "state": "OPEN",
        "body": "",
        "assignees": {"nodes": []},
    }
    # 노드 표가 가리키는 이슈는 모두 있어야 한다
    others = [
        {**issue, "number": n, "title": "x", "state": "CLOSED"}
        for n in (18, 41, 44, 46, 47, 86, 104, 105, 106, 107, 108, 122)
    ]
    pull = {"number": 7, "state": "MERGED", "author": {"login": "a"}}
    pulls = [
        {**pull, "body": "Refs BEF-1\nRefs #9999\n"},
        {**pull, "body": "Refs #99990, 설명"},
        {**pull, "body": "참고 #9999"},
    ]
    assert linked(9999, pulls) == (pulls[:1], [])
    one_line = {**pull, "body": "## 요약 고침 Refs BEF-1 Refs #9999 - 범위"}
    assert linked(9999, [one_line]) == ([one_line], [])
    made = page([issue, *others], pulls, "지금")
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

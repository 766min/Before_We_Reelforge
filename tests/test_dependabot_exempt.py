"""pr-convention 워크플로의 Dependabot 예외 조건을 가짜 이벤트로 확인한다."""

import re
from pathlib import Path

import pytest

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/pr-convention.yml"
PR = "github.event.pull_request."
REPO = "owner/repo"
BOT: dict[str, str | None] = {
    "user.login": "dependabot[bot]",
    "user.type": "Bot",
    "base.ref": "dev",
    "head.repo.full_name": REPO,
    "head.ref": "dependabot/uv/uv-weekly",
}


def conditions() -> list[str]:
    text = WORKFLOW.read_text(encoding="utf-8")
    found = re.search(r"if: >-\s+\$\{\{ !\((.*?)\) \}\}", text, re.DOTALL)
    assert found
    return [part.strip() for part in found[1].split("&&")]


def exempt(event: dict[str, str | None]) -> bool:
    results = []
    for part in conditions():
        # 아는 두 형태만 읽는다. || 같은 다른 식이 섞이면 시험이 실패한다.
        if same := re.fullmatch(rf"{PR}([\w.]+) == (?:'([^']*)'|github\.repository)", part):
            results.append(event[same[1]] == (REPO if same[2] is None else same[2]))
        else:
            start = re.fullmatch(rf"startsWith\({PR}([\w.]+), '([^']*)'\)", part)
            assert start, part
            results.append((event[start[1]] or "").startswith(start[2]))
    return all(results)


def test_workflow_checks_all_five_conditions() -> None:
    assert len(conditions()) == len(BOT)


def test_real_dependabot_is_exempt() -> None:
    assert exempt(BOT)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("user.login", "someone"),
        ("user.type", "User"),
        ("base.ref", "main"),
        ("head.repo.full_name", "other/fork"),
        ("head.repo.full_name", None),
        ("head.ref", "fix/x"),
    ],
)
def test_lookalike_is_checked(key: str, value: str | None) -> None:
    assert not exempt(BOT | {key: value})

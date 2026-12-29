"""pr-convention 워크플로의 Dependabot 예외 조건을 가짜 이벤트로 확인한다."""

import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

WORKFLOW = Path(__file__).parents[1] / ".github/workflows/pr-convention.yml"
REPO = "owner/repo"


def checked(login: str, kind: str, base: str, repo: str | None, head: str) -> bool:
    text = WORKFLOW.read_text(encoding="utf-8")
    found = re.search(r"if: >-\s+\$\{\{ !\((.*?)\) \}\}", text, re.DOTALL)
    assert found
    code = " ".join(found[1].split()).replace("&&", "and")
    pr = NS(
        user=NS(login=login, type=kind),
        base=NS(ref=base),
        head=NS(ref=head, repo=NS(full_name=repo)),
    )
    github = NS(event=NS(pull_request=pr), repository=REPO)
    return not eval(code, {"github": github, "startsWith": str.startswith})


BOT = ("dependabot[bot]", "Bot", "dev", REPO, "dependabot/uv/uv-weekly")


def test_real_dependabot_is_exempt() -> None:
    assert not checked(*BOT)


@pytest.mark.parametrize(
    ("index", "value"),
    [(0, "someone"), (1, "User"), (2, "main"), (3, "other/fork"), (3, None), (4, "fix/x")],
)
def test_lookalike_is_checked(index: int, value: str | None) -> None:
    event: list[str | None] = list(BOT)
    event[index] = value
    assert checked(*event)  # type: ignore[arg-type]

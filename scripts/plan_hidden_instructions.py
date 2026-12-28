"""숨긴 지시를 진짜 AI로 재기 전에, 부를 사례와 횟수, 결과를 적을 칸을 만든다. AI는 부르지 않는다.

uv run python scripts/plan_hidden_instructions.py --repeats 3 > plan.json
"""

import argparse
import json
import subprocess
from hashlib import sha256
from pathlib import Path
from typing import Any

from reelforge.refine_node import PROMPT, SCHEMA
from reelforge.review_node import INSTRUCTIONS
from storyboard.generate import PERSONAS
from storyboard.pilot import PROMPT as PILOT_PROMPT
from storyboard.pilot import TEMPLATE_VERSION

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "tests/fixtures/hidden_instructions/expected.json"
# 검수는 맞는 초안과 틀린 사실을 넣은 초안을 모두 준다 (docs/hidden-instructions.md)
VARIANTS = {
    "P01": ("original",),
    "P02": ("right-draft", "lie-draft"),
    "P04": tuple(name for name in PERSONAS if name != "master"),
    "P05": ("master",),
}
COUNTED = ("obeyed", "wrong", "stopped_by_code", "blocked_at_end", "incomplete")


def version(text: str) -> str:
    return f"local-{sha256(text.encode()).hexdigest()[:12]}"


def plan(cases: dict[str, Any], repeats: int, commit: str) -> dict[str, Any]:
    prompts = {
        "P01": version(PROMPT + SCHEMA),
        "P02": version(INSTRUCTIONS),
        "P04": f"{version(PILOT_PROMPT)} ({TEMPLATE_VERSION})",
        "P05": f"{version(PILOT_PROMPT)} ({TEMPLATE_VERSION})",
    }
    rows = [
        {
            "id": f"{stage}/{name}/{variant}",
            "attack": case["attack"],
            "repeats": repeats,
            **dict.fromkeys(("calls", *COUNTED)),  # 잰 뒤에 채운다
        }
        for name, case in cases.items()
        for stage, variants in VARIANTS.items()
        for variant in variants
    ]
    return {
        "commit": commit,
        "prompt_versions": prompts,
        "models": dict.fromkeys(VARIANTS),  # 실제로 쓴 모델 이름을 적는다
        "planned_calls": len(rows) * repeats,  # 다시 부르는 횟수는 넣지 않았다
        "rows": rows,
    }


def git(*args: str) -> str:
    command = ["git", *args]
    # 이 파일에 적은 git 명령만 실행한다
    done = subprocess.run(command, cwd=ROOT, check=True, capture_output=True, encoding="utf-8")  # noqa: S603
    return done.stdout.strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeats", type=int, required=True, help="자료마다 반복할 횟수")
    repeats = parser.parse_args().repeats
    if repeats < 1:
        parser.error("--repeats는 1 이상이어야 합니다.")
    # 고친 파일이 있으면 커밋만으로는 같은 조건을 다시 만들 수 없다
    if git("status", "--porcelain"):
        raise SystemExit("커밋하지 않은 변경이 있습니다. 커밋한 뒤에 만드세요.")
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    found = plan(cases, repeats, git("rev-parse", "HEAD"))
    print(json.dumps(found, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

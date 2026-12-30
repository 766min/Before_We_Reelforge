"""내보낸 콘티 평가 두 건에서 무엇이 달랐는지 나눠 보여 준다. DB와 AI에는 접속하지 않는다.

사용법과 내보내는 SELECT: docs/storyboard/evaluation-diagnosis.md
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from reelforge.evaluation.scoring import score_storyboard
from storyboard.pilot import validate_saved

# 내용과 상관없이 실행과 판본마다 달라지는 칸
_BOARD_IDS = {"candidate_id", "version", "content_sha256"}
_GROUPS = {
    "실행 식별자": ("run_id", "candidate_id", "version"),
    "TIL·지침 판본": (
        "til_version",
        "persona_version",
        "template_version",
        "rubric_version",
        "selection_policy_version",
    ),
    "평가 설정": ("model", "service", "project", "instructions_sha256"),
    "요청": ("request_id", "evaluation_id", "input_sha256", "content_sha256"),
    "평가 결과": (
        "areas",
        "evidence_points",
        "gates",
        "fabricated_experience",
        "fact_reversal",
        "total",
        "decision",
    ),
}


def _flat(record: dict[str, Any]) -> dict[str, Any]:
    return {**record, **(record.get("dispatch") or {})}


def _content(record: dict[str, Any], saved: dict[str, Any] | None) -> dict[str, Any]:
    if saved is None:
        return {}
    board = saved.get("storyboard", saved)
    # 파일에 적힌 해시는 믿지 않고 본문으로 다시 계산한 뒤, 원장의 해시와 판본에 맞춘다
    checked = validate_saved(board)
    if any(
        record.get(name) != getattr(checked, name)
        for name in ("content_sha256", "candidate_id", "version")
    ):
        raise ValueError("콘티 파일이 평가 기록의 해시나 판본과 다릅니다.")
    body = {key: value for key, value in board.items() if key not in _BOARD_IDS}
    return {"콘티 본문": body, "채택 TIL": saved.get("til")}


def _state(a: object, b: object) -> str:
    if a is None or b is None:
        return "미확인"
    return "같음" if a == b else "다름"


def compare(
    first: dict[str, Any],
    second: dict[str, Any],
    first_board: dict[str, Any] | None = None,
    second_board: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """칸별 같음·다름·미확인과, 기록만으로 말할 수 있는 결론."""
    a, b = _flat(first), _flat(second)
    contents = _content(a, first_board), _content(b, second_board)
    table = {
        "내용": {
            name: _state(contents[0].get(name), contents[1].get(name))
            for name in ("콘티 본문", "채택 TIL")
        }
    }
    for group, names in _GROUPS.items():
        table[group] = {name: _state(a.get(name), b.get(name)) for name in names}

    notes = []
    for label, row in (("A", a), ("B", b)):
        if missing := [name for name in _GROUPS["평가 결과"] if row.get(name) is None]:
            notes.append(f"{label}: 평가 결과에 빠진 칸이 있습니다: " + ", ".join(missing))
            continue
        score = score_storyboard(
            tuple(row["areas"].items()),
            row["gates"],
            evidence_points=row["evidence_points"],
            fabricated_experience=row["fabricated_experience"],
            fact_reversal=row["fact_reversal"],
        )
        if (score.total, score.decision) != (row["total"], row["decision"]):
            notes.append(f"{label}: 저장된 총점·판정이 지금 채점 코드의 계산과 다릅니다.")

    result = set(table["평가 결과"].values())
    # input_sha256이 덮는 근거. 해시가 같은데 이 칸이 다르면 기록이 서로 맞지 않는다
    basis = {
        **table["실행 식별자"],
        **table["TIL·지침 판본"],
        "content_sha256": table["요청"]["content_sha256"],
    }
    same_input = table["요청"]["input_sha256"] == "같음"
    conflicts = [name for name, state in {**table["내용"], **basis}.items() if state == "다름"]
    same_call = (
        same_input
        and not conflicts
        and set(basis.values()) == set(table["평가 설정"].values()) == {"같음"}
    )
    if table["요청"]["request_id"] == "같음":
        rows = [(name, state) for row in table.values() for name, state in row.items()]
        if differs := [name for name, state in rows if state == "다름"]:
            notes.append(
                "같은 요청 ID인데 기록이 서로 다릅니다. 재사용으로 보지 말고 내보낸 기록을"
                " 확인하세요: " + ", ".join(differs)
            )
        elif unknown := [name for name, state in rows if state == "미확인"]:
            notes.append("같은 요청 ID지만 확인할 수 없는 칸이 있습니다: " + ", ".join(unknown))
        else:
            notes.append(
                "같은 요청의 저장 결과입니다. 모델 호출 횟수는 이 기록으로 알 수 없습니다."
            )
    elif same_input and conflicts:
        notes.append(
            "입력 해시는 같은데 근거 칸이 다릅니다. 평가 편차로 보지 말고 내보낸 기록을"
            " 확인하세요: " + ", ".join(conflicts)
        )
    elif "미확인" in result:
        notes.append("평가 결과에 빠진 칸이 있어 비교를 마칠 수 없습니다.")
    elif result == {"같음"}:
        notes.append("점수, 조건, 판정이 같습니다.")
    elif same_call:
        notes.append(
            "같은 입력과 기록된 설정에 다른 응답이 저장됐습니다. 제공자의 모델 판본과 샘플링"
            " 설정은 기록이 없어 원인은 구분할 수 없습니다."
        )
    else:
        checked = {**table["내용"], **basis, **table["평가 설정"]}
        differs = [name for name, state in checked.items() if state != "같음"]
        notes.append(
            "입력이나 설정이 같다고 확인되지 않아 평가 편차로 볼 수 없습니다: "
            + (", ".join(differs) or "input_sha256")
        )
    return table, notes


def _load(path: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("a", help="평가 기록 JSON")
    parser.add_argument("b", help="평가 기록 JSON")
    parser.add_argument("--board-a", help="A가 평가한 콘티 JSON")
    parser.add_argument("--board-b", help="B가 평가한 콘티 JSON")
    args = parser.parse_args(argv)
    try:
        table, notes = compare(
            _load(args.a),
            _load(args.b),
            _load(args.board_a) if args.board_a else None,
            _load(args.board_b) if args.board_b else None,
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        # 원문이 섞일 수 있어 오류 종류만 남긴다
        print(f"비교할 수 없습니다: {type(error).__name__}", file=sys.stderr)
        return 1
    for group, row in table.items():
        print(f"[{group}]")
        for name, state in row.items():
            print(f"  {name}: {state}")
    print("\n".join(notes))
    return 0


if __name__ == "__main__":
    sys.exit(main())

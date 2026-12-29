"""콘티 평가 직후 release 상태를 CLEAR·BLOCK·UNKNOWN으로 확정한다."""

import json
from collections.abc import Callable
from typing import Literal, Protocol

from adapters import storyboards
from common.exceptions import FatalError, ManualRequiredError
from ports.storyboards import StoredEvaluation, StoredStoryboard
from storyboard.pilot import validate_saved

from .graph import Node
from .preflight import _leaks, is_safe_text
from .state import State
from .storyboard_node import FoundBody
from .storyboard_selection import _REQUIRED_GATES, _recompute


class _MarkClear(Protocol):
    def __call__(
        self,
        candidate_id: str,
        version: int,
        *,
        evaluation_id: str,
        content_sha256: str,
        til_version: str,
    ) -> None: ...


def is_safe_storyboard(storyboard: object) -> bool:
    """직렬화한 JSON 전체와 문자열 리프 각각에 민감 정보·공유 금지 표시가 없는지 본다."""
    try:
        serialized = json.dumps(storyboard, ensure_ascii=False)
    except (TypeError, ValueError):
        return False
    return is_safe_text(serialized) and not _leaks(storyboard)


def _has_clear_evaluation(
    s: State,
    board: StoredStoryboard,
    evaluation_id: str,
    latest_evaluation: Callable[[str, int], StoredEvaluation | None],
) -> bool:
    ev = latest_evaluation(board.candidate_id, board.version)
    if ev is None:
        return False
    if (
        ev.evaluation_id != evaluation_id
        or ev.run_id != s["run_id"]
        or (ev.candidate_id, ev.version) != (board.candidate_id, board.version)
        or ev.til_version != board.til_version
        or ev.decision not in ("PASS", "REVISE", "EXCLUDE")
        or ev.fabricated_experience
        or ev.fact_reversal
        or ev.gates.keys() != _REQUIRED_GATES
        or any(value != "YES" for value in ev.gates.values())
    ):
        return False
    recomputed = _recompute(ev)
    return recomputed is not None and (ev.total, ev.decision) == (
        recomputed.total,
        recomputed.decision,
    )


def settle_release(
    s: State,
    candidate_id: str,
    version: int,
    evaluation_id: str,
    *,
    find_body: Callable[[StoredStoryboard], FoundBody | None],
    check_til: Callable[[State, str], bool],
    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read,
    latest_evaluation: Callable[
        [str, int], StoredEvaluation | None
    ] = storyboards.latest_evaluation,
    mark_clear: _MarkClear = storyboards.mark_clear,
    block: Callable[[str, int], None] = storyboards.block,
) -> Literal["CLEAR", "BLOCK", "UNKNOWN"]:
    """저장된 콘티 원문, TIL 공유 허용 여부, 최신 평가를 모두 확인해 release를 확정한다."""
    key = f"{candidate_id}@{version}"
    board = read_board(candidate_id, version)
    if (
        board is None
        or (board.candidate_id, board.version) != (candidate_id, version)
        or board.status != "STORED"
        or not board.drive_file_id
        or not board.drive_file_id.strip()
        or not board.til_version
        or not board.til_version.strip()
    ):
        raise ManualRequiredError(f"저장된 콘티를 확인할 수 없습니다: {key}")
    if board.release == "BLOCK":
        return "BLOCK"
    found = find_body(board)
    if found is None:
        raise ManualRequiredError(f"저장된 콘티 본문을 찾을 수 없습니다: {key}")
    try:
        validated = validate_saved(found.storyboard)
    except ValueError:  # 원래 오류에는 콘티 본문이 들어 있을 수 있다
        raise ManualRequiredError(f"저장된 콘티 본문 형식이 잘못됐습니다: {key}") from None
    if (
        validated.content_sha256 != board.content_sha256
        or found.file_id != board.drive_file_id
        or (validated.candidate_id, validated.version) != (board.candidate_id, board.version)
    ):
        raise ManualRequiredError(f"저장된 콘티 본문이나 파일 ID가 원장과 다릅니다: {key}")
    if not is_safe_storyboard(found.storyboard):
        block(candidate_id, version)
        return "BLOCK"
    if check_til(s, board.til_version) is not True:
        return "UNKNOWN"
    if not _has_clear_evaluation(s, board, evaluation_id, latest_evaluation):
        return "UNKNOWN"
    til_ok = check_til(s, board.til_version) is True
    refreshed = read_board(candidate_id, version)
    if refreshed is not None and refreshed.release == "BLOCK":
        return "BLOCK"
    if not til_ok or (
        refreshed is None
        or refreshed.status != "STORED"
        or (refreshed.content_sha256, refreshed.drive_file_id, refreshed.til_version)
        != (board.content_sha256, board.drive_file_id, board.til_version)
    ):
        return "UNKNOWN"
    try:
        mark_clear(
            candidate_id,
            version,
            evaluation_id=evaluation_id,
            content_sha256=board.content_sha256,
            til_version=board.til_version,
        )
    except FatalError:
        after = read_board(candidate_id, version)
        if after is not None and after.release == "BLOCK":
            return "BLOCK"
        raise
    return "CLEAR"


def wrap_evaluator(
    evaluate: Node,
    *,
    find_body: Callable[[StoredStoryboard], FoundBody | None],
    check_til: Callable[[State, str], bool],
    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read,
    latest_evaluation: Callable[
        [str, int], StoredEvaluation | None
    ] = storyboards.latest_evaluation,
    mark_clear: _MarkClear = storyboards.mark_clear,
    block: Callable[[str, int], None] = storyboards.block,
) -> Node:
    """평가 노드(E01)가 채점한 후보마다 release 상태를 확정하도록 감싼다."""

    def wrapped(s: State) -> dict[str, object]:
        update = evaluate(s)
        results = update.get("results") or {}
        for row in results.values():
            if row["verdict"] == "SCORED":
                settle_release(
                    s,
                    row["candidate_id"],
                    row["revision"],
                    row["evaluation_id"],
                    find_body=find_body,
                    check_til=check_til,
                    read_board=read_board,
                    latest_evaluation=latest_evaluation,
                    mark_clear=mark_clear,
                    block=block,
                )
        return update

    return wrapped

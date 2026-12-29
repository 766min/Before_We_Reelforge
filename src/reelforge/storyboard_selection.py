"""build_graph의 콘티 판정·예외·제작·재평가 확인을 storyboards 원장에 연결한다."""

from collections.abc import Callable
from dataclasses import dataclass

from adapters import storyboards
from common.exceptions import ManualRequiredError, RetryableError
from ports.storyboards import StoredEvaluation, StoredStoryboard

from .evaluation.scoring import Decision, StoryboardScore, score_storyboard
from .graph import PASS_SCORE, WRITES_STORYBOARD
from .state import Result, State

_REQUIRED_GATES = frozenset(
    {"Q1", "Q2", "Q3", "Q4", "Q5", "speaker", "evidence", "template", "screen_match"}
)


def _non_empty(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _recompute(ev: StoredEvaluation) -> StoryboardScore | None:
    try:
        return score_storyboard(
            tuple(ev.areas.items()),
            ev.gates,
            evidence_points=ev.evidence_points,
            fabricated_experience=ev.fabricated_experience,
            fact_reversal=ev.fact_reversal,
        )
    except ValueError:
        return None


def _matches_context(s: State, row: Result, ev: StoredEvaluation, board: StoredStoryboard) -> bool:
    normalized_ref = s.get("normalized_ref", "")
    return (
        ev.run_id == s["run_id"]
        and ev.candidate_id == row["candidate_id"]
        and ev.version == row["revision"]
        and type(row["score"]) is int
        and type(ev.total) is int
        and ev.total == row["score"]
        and board.status == "STORED"
        and _non_empty(board.drive_file_id)
        and board.til_version == ev.til_version
        and (not _non_empty(normalized_ref) or board.til_version == normalized_ref)
    )


def _unique_key(base: str, used: set[str]) -> str:
    if base not in used:
        return base
    suffix = 2
    while f"{base}:{suffix}" in used:
        suffix += 1
    return f"{base}:{suffix}"


_SNAPSHOT_READS = 3  # 평가가 계속 저장될 때 실행 잠금을 오래 쥐지 않게 이만큼만 다시 읽는다


def _missing_scores(s: State, candidate_id: str, counts: dict[int, int]) -> bool:
    rows = [row for row in s.get("results", {}).values() if row["candidate_id"] == candidate_id]
    return any(
        count
        > max(
            sum(row["revision"] == version and row["verdict"] == "SCORED" for row in rows),
            *(row.get("scored_evaluation_counts", {}).get(version, 0) for row in rows),
        )
        for version, count in counts.items()
    )


@dataclass(frozen=True)
class StoryboardSelection:
    """그래프 선정·제작 단계에서 콘티와 평가 기록을 DB 원장과 대조한다.

    can_override와 can_produce는 명시적인 check_til 콜백이 필요하며,
    생략(None)되었거나 True를 돌려주지 않으면 False를 반환한다.
    expected_rubric과 expected_policy도 모두 비어 있지 않은 값으로 지정해야 하며,
    하나라도 생략(None)·빈 값이면 판정·예외·제작·재평가를 모두 차단한다.
    """

    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read
    read_evaluation: Callable[[str], StoredEvaluation | None] = storyboards.read_evaluation
    latest_evaluation: Callable[[str, int], StoredEvaluation | None] = storyboards.latest_evaluation
    check_til: Callable[[State, str], bool] | None = None
    expected_rubric: str | None = None
    expected_policy: str | None = None
    scored_evaluation_counts: Callable[[str], dict[int, int]] = storyboards.scored_evaluation_counts

    def _matches_versions(self, ev: StoredEvaluation) -> bool:
        return (
            _non_empty(self.expected_rubric)
            and _non_empty(self.expected_policy)
            and _non_empty(ev.rubric_version)
            and _non_empty(ev.selection_policy_version)
            and ev.rubric_version == self.expected_rubric
            and ev.selection_policy_version == self.expected_policy
        )

    def _load(self, s: State, row: Result) -> tuple[StoredEvaluation, StoredStoryboard] | None:
        if row["verdict"] != "SCORED" or not _non_empty(row["evaluation_id"]):
            return None
        ev = self.read_evaluation(row["evaluation_id"])
        board = self.read_board(row["candidate_id"], row["revision"])
        if ev is None or board is None or not _matches_context(s, row, ev, board):
            return None
        return ev, board

    def judge(self, s: State, key: str, row: Result) -> Decision:
        """평가 기록과 저장된 콘티, 다시 계산한 점수가 모두 맞을 때 최종 판정을 돌려준다."""
        loaded = self._load(s, row)
        if loaded is None:
            raise ManualRequiredError(f"평가 기록과 저장된 콘티를 확인할 수 없습니다: {key}")
        ev, board = loaded
        if _missing_scores(s, ev.candidate_id, self.scored_evaluation_counts(ev.candidate_id)):
            latest = self.latest_evaluation(ev.candidate_id, ev.version)
            if latest is not None and not self._matches_versions(latest):
                raise ManualRequiredError(
                    f"재평가 기준·선정 정책 버전이 실행 설정과 다릅니다: {key}"
                )
            if latest is None or latest.evaluation_id != ev.evaluation_id:
                raise RetryableError(f"새 평가를 반영해 다시 집계해야 합니다: {key}")
            raise ManualRequiredError(f"체크포인트에 없는 평가가 있습니다: {key}")
        if not self._matches_versions(ev):
            raise ManualRequiredError(f"평가 기준·선정 정책 버전이 실행 설정과 다릅니다: {key}")
        recomputed = _recompute(ev)
        if (
            recomputed is None
            or (ev.total, ev.decision) != (recomputed.total, recomputed.decision)
            or ev.decision == "HOLD"
        ):
            raise ManualRequiredError(f"평가 점수와 판정이 맞지 않습니다: {key}")
        if board.release == "BLOCK":
            return "EXCLUDE"
        if board.release == "CLEAR":
            return ev.decision
        if board.release == "UNKNOWN":
            if ev.decision == "PASS":
                raise ManualRequiredError(f"콘티의 공유 허용 상태를 확인하세요: {key}")
            return ev.decision
        raise ManualRequiredError(f"콘티의 공유 허용 상태를 확인하세요: {key}")

    def can_override(self, s: State, key: str) -> bool:
        """필수 조건·사실·공유에 문제가 없고 점수만 미달한 최신 평가인지 본다."""
        row = s.get("results", {}).get(key)
        if row is None:
            return False
        loaded = self._load(s, row)
        if loaded is None:
            return False
        ev, board = loaded
        latest = self.latest_evaluation(row["candidate_id"], row["revision"])
        if latest is None or latest.evaluation_id != ev.evaluation_id:
            return False
        if not self._matches_versions(ev) or board.release not in ("CLEAR", "UNKNOWN"):
            return False
        if ev.fabricated_experience or ev.fact_reversal:
            return False
        if ev.gates.keys() != _REQUIRED_GATES or any(value != "YES" for value in ev.gates.values()):
            return False
        recomputed = _recompute(ev)
        if recomputed is None or (ev.total, ev.decision) != (recomputed.total, recomputed.decision):
            return False
        if ev.decision not in ("REVISE", "EXCLUDE") or ev.total >= PASS_SCORE:
            return False
        if self.check_til is None or self.check_til(s, board.til_version) is not True:
            return False
        current = self._load(s, row)
        latest = self.latest_evaluation(row["candidate_id"], row["revision"])
        return (
            current is not None
            and current[0] == ev
            and current[1] == board
            and board.release in ("CLEAR", "UNKNOWN")
            and latest == ev
            and not _missing_scores(
                s, ev.candidate_id, self.scored_evaluation_counts(ev.candidate_id)
            )
        )

    def can_produce(self, s: State) -> bool:
        """제작 직전에 선정된 콘티가 채택 TIL의 최신 PASS·CLEAR 평가인지 다시 확인한다."""
        selected_id = s.get("selected_id", "")
        if not selected_id or selected_id not in s.get("expected", []):
            return False
        row = s.get("results", {}).get(selected_id)
        if row is None or type(row["score"]) is not int or row["score"] < PASS_SCORE:
            return False
        if not _non_empty(s.get("normalized_ref", "")) or s.get("til_adoption") != "ADOPTED":
            return False
        loaded = self._load(s, row)
        if loaded is None:
            return False
        ev, board = loaded
        latest = self.latest_evaluation(row["candidate_id"], row["revision"])
        if latest is None or latest.evaluation_id != ev.evaluation_id:
            return False
        metadata = (
            ev.evaluator,
            ev.rubric_version,
            ev.selection_policy_version,
            ev.persona_version,
            ev.template_version,
        )
        if not all(_non_empty(value) for value in metadata):
            return False
        if not self._matches_versions(ev) or board.release != "CLEAR":
            return False
        if ev.decision != "PASS" or ev.total < PASS_SCORE:
            return False
        if ev.fabricated_experience or ev.fact_reversal:
            return False
        if ev.gates.keys() != _REQUIRED_GATES or any(value != "YES" for value in ev.gates.values()):
            return False
        recomputed = _recompute(ev)
        if recomputed is None or (ev.total, ev.decision) != (recomputed.total, recomputed.decision):
            return False
        if self.check_til is None or self.check_til(s, board.til_version) is not True:
            return False
        current = self._load(s, row)
        latest = self.latest_evaluation(row["candidate_id"], row["revision"])
        return (
            current is not None
            and current[0] == ev
            and current[1] == board
            and board.release == "CLEAR"
            and latest == ev
            and not _missing_scores(
                s, ev.candidate_id, self.scored_evaluation_counts(ev.candidate_id)
            )
        )

    def reevaluated(self, s: State) -> dict[str, Result]:
        """expected 후보마다 그 뒤에 저장된 최신 평가를 찾아 새 키의 Result로 돌려준다.

        콘티를 새로 쓰기 직전이면 끝나지 않은 평가 요청이 하나만 있어도 RetryableError를 낸다.
        기다리면 풀리는 경우만 RetryableError고, 기록이 서로 어긋나면 ManualRequiredError다.
        """
        results = s.get("results", {})
        used_ids = {row["evaluation_id"] for row in results.values()}
        used_keys = set(results)
        normalized_ref = s.get("normalized_ref", "")
        found: dict[str, Result] = {}
        pending: list[str] = []
        for key in s.get("expected", []):
            current = results[key]
            # 읽는 사이 평가가 저장되면 횟수와 최신 평가가 어긋나므로 앞뒤 횟수가 같을 때만 쓴다
            for _ in range(_SNAPSHOT_READS):
                before = self.scored_evaluation_counts(current["candidate_id"])
                latest = self.latest_evaluation(current["candidate_id"], current["revision"])
                counts = self.scored_evaluation_counts(current["candidate_id"])
                if before == counts:
                    break
            else:
                raise RetryableError(f"읽는 동안 새 평가가 계속 저장됩니다: {key}")
            if latest is None:
                pending.append(key)
                continue
            if latest.evaluation_id == current["evaluation_id"]:
                if _missing_scores(s, current["candidate_id"], counts):
                    raise ManualRequiredError(f"체크포인트에 없는 이전 평가가 있습니다: {key}")
                continue
            if (
                latest.run_id != s["run_id"]
                or (latest.candidate_id, latest.version)
                != (current["candidate_id"], current["revision"])
                or (_non_empty(normalized_ref) and latest.til_version != normalized_ref)
            ):
                raise ManualRequiredError(f"재평가 기록이 현재 실행·판본과 다릅니다: {key}")
            if not self._matches_versions(latest):
                raise ManualRequiredError(
                    f"재평가 기준·선정 정책 버전이 실행 설정과 다릅니다: {key}"
                )
            if not _non_empty(latest.evaluation_id) or latest.evaluation_id in used_ids:
                raise ManualRequiredError(f"재평가 평가 ID가 없거나 이미 썼습니다: {key}")
            new_key = _unique_key(
                f"{latest.candidate_id}@{latest.version}#{latest.evaluation_id}", used_keys
            )
            used_ids.add(latest.evaluation_id)
            used_keys.add(new_key)
            found[new_key] = {
                "candidate_id": latest.candidate_id,
                "revision": latest.version,
                "score": None if latest.decision == "HOLD" else latest.total,
                "verdict": "HOLD" if latest.decision == "HOLD" else "SCORED",
                "evaluation_id": latest.evaluation_id,
                "scored_evaluation_counts": counts,
            }
        if pending and (found or s.get("next_action") in WRITES_STORYBOARD):
            raise RetryableError(f"최신 평가 결과를 기다리고 있습니다: {pending[0]}")
        return found

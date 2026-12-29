"""콘티 저장소에 바라는 것: 버전마다 한 번만 등록하고, 평가 기록과 함께 다시 찾는다."""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation.persona import IndependentInput, Request, Result


@dataclass(frozen=True)
class StoredStoryboard:
    """콘티 한 버전을 찾는 값. 본문은 drive_file_id로 Drive에서 받는다."""

    candidate_id: str
    version: int
    content_sha256: str
    status: Literal["RESERVED", "STORED"]
    drive_file_id: str | None
    til_version: str
    release: Literal["CLEAR", "BLOCK", "UNKNOWN"]


@dataclass(frozen=True)
class StoredEvaluation:
    evaluation_id: str
    request_id: str
    run_id: str
    candidate_id: str
    version: int
    til_version: str
    persona_version: str
    template_version: str
    rubric_version: str
    selection_policy_version: str
    evaluator: str
    total: int  # decision이 HOLD면 임시 점수다
    decision: Literal["PASS", "HOLD", "REVISE", "EXCLUDE"]
    areas: dict[str, int]
    evidence_points: int
    gates: dict[str, str]
    fabricated_experience: bool
    fact_reversal: bool
    findings: list[dict[str, Any]]  # evidence_refs는 TIL의 사실, board_refs는 콘티 안의 위치
    requests: list[dict[str, Any]]


@dataclass(frozen=True)
class EvaluationDispatch:
    """The logical graph attempt and exact evaluator settings used for a request."""

    key: str
    model: str
    service: str
    project: str
    instructions_sha256: str


class StoryboardEvaluationStore(Protocol):
    def read(self, candidate_id: str, version: int) -> StoredStoryboard | None: ...

    def block(self, candidate_id: str, version: int) -> None: ...

    def begin_evaluation(
        self, packet: IndependentInput, dispatch: EvaluationDispatch
    ) -> tuple[Request, StoredEvaluation | None]:
        """Issue the current attempt or return its existing request and completed result."""
        ...

    def save_evaluation(self, result: Result) -> StoredEvaluation: ...

    def latest_evaluation(self, candidate_id: str, version: int) -> StoredEvaluation | None: ...


class StoryboardStore(Protocol):
    def reserve(
        self,
        storyboard: dict[str, Any],
        *,
        run_id: str,
        til: DocumentRef,
        facts: Collection[str],
        technical_retry_count: int,
        after_evaluation: bool,
    ) -> StoredStoryboard:
        """Drive에 저장하기 전에 to_saved가 만든 콘티의 버전을 등록한다.

        같은 콘티로 다시 불러도 행은 하나이고 횟수도 다시 세지 않는다. 같은 버전에 다른 내용이
        있거나 버전을 건너뛰면 FatalError다.
        facts: 콘티를 만들 때 넘긴 sources의 ref 전부. 여기에 없는 근거를 쓴 콘티는 거절한다.
        after_evaluation: 평가에서 걸려 고친 콘티인가. 사람이 요청해 고쳤거나 다시 생성했으면 False.
        """
        ...

    def mark_stored(self, candidate_id: str, version: int, drive_file_id: str) -> None:
        """Drive에 저장한 것을 확인한 뒤 JSON 원본의 파일 ID를 적는다. 다시 불러도 된다."""
        ...

    def block(self, candidate_id: str, version: int) -> None:
        """공유 금지 표시를 찾으면 release를 BLOCK으로 남긴다. 평가하기 전에도 부른다.

        shortcut: CLEAR로 바꾸는 함수가 없다. 확인하는 방법을 정하는 BEF-16에서 추가한다
        """
        ...

    def read(self, candidate_id: str, version: int) -> StoredStoryboard | None: ...

    def last_version(self, candidate_id: str) -> int:
        """등록한 마지막 버전. 없으면 0이다. "다시 생성"할 때 generate_storyboard에 넘긴다."""
        ...

    def request_evaluation(self, packet: IndependentInput) -> None:
        """평가를 맡기거나 다시 보내기 직전에 부른다. 같은 요청의 순서는 처음 등록한 그대로다.

        Drive 저장까지 끝났고 BLOCK이 아닌 콘티만 받는다. 내용, TIL, 실행이 등록한 콘티와
        다르면 FatalError다.
        """
        ...

    def save_evaluation(self, result: Result) -> StoredEvaluation:
        """통과, 탈락, 보류를 모두 남긴다. 같은 평가를 다시 저장하면 기존 기록을 돌려준다.

        등록한 요청의 결과만 받고, 요청 하나에 결과는 하나다. 늦게 온 예전 평가도 이력으로 남긴다.
        """
        ...

    def latest_evaluation(self, candidate_id: str, version: int) -> StoredEvaluation | None:
        """마지막으로 맡긴 평가의 결과. 결과를 기다리는 중이면 예전 평가가 있어도 None이다."""
        ...

    def read_evaluation(self, evaluation_id: str) -> StoredEvaluation | None:
        """평가 ID로 찾는다. 콘티를 고를 때 본 평가는 다시 평가한 뒤에도 이것으로 확인한다."""
        ...

    def scored_evaluation_counts(self, candidate_id: str) -> dict[int, int]:
        """후보의 판본별 유효 평가 수. 보류는 제외한다."""
        ...

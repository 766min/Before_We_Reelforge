"""E01 storyboard evaluation callable for the production graph."""

import json
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError

from adapters import adoptions, storyboards, til_evaluations, uploads
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.storyboards import (
    EvaluationDispatch,
    StoredEvaluation,
    StoredStoryboard,
    StoryboardEvaluationStore,
)
from ports.tracing import TraceScope, carry_run_trace, generate_with_trace
from storyboard.generate import load_persona, make_candidate_id, same_guides
from storyboard.pilot import PilotInput, validate_saved

from .contracts.preflight import TransmissionCheck, check_fields
from .evaluation.domain import (
    EvaluationFindings,
    Evidence,
    Finding,
    FindingLocation,
    StoryboardIdentity,
)
from .evaluation.persona import (
    IndependentInput,
    Observation,
    PersonaEvent,
    Request,
    Result,
    evaluate,
)
from .evaluation.versions import STORYBOARD_RUBRIC_VERSION, STORYBOARD_SELECTION_POLICY_VERSION
from .graph import Update
from .preflight import _leaks, _same_uploader, is_safe_text
from .raw_topic import _shareable
from .state import Result as GraphResult
from .state import State
from .storyboard_node import AdoptedTil, FoundBody, _can_retry
from .til_pipeline import ModelBinding

INSTRUCTIONS = (
    Path(__file__).with_name("storyboard_evaluator_prompt.md").read_text(encoding="utf-8")
)
_FIELDS = ("context", "storyboard", "aliases")


def confirm_current_til_sharing(
    state: State,
    til: AdoptedTil,
    *,
    allow_decider: Callable[[uploads.Source], bool] = _same_uploader,
) -> bool:
    """Recheck database records after the final Drive reads, without reading bodies again."""
    with connect() as conn:
        adoption = adoptions.latest(conn, til.ref)
        evaluation = til_evaluations.latest(conn, til.ref)
        if not til_evaluations.earlier_sharing_clear(conn, til.ref):
            return False
    if (
        adoption is None
        or evaluation is None
        or (
            adoption.run_id,
            adoption.sha256,
            adoption.evaluation_id,
            adoption.decision,
        )
        != (state["run_id"], til.sha256, state.get("til_evaluation_id"), "APPROVED")
    ):
        return False
    if (
        evaluation.run_id,
        evaluation.sha256,
        evaluation.evaluation_id,
        evaluation.decision,
        evaluation.release,
    ) != (state["run_id"], til.sha256, adoption.evaluation_id, "READY", "CLEAR"):
        return False
    sources = [
        _shareable(ref, state["topic_id"], uploads.find, uploads.latest_for_source)
        for ref in state["source_refs"]
    ]
    return (
        len(sources) == len(adoption.sources)
        and all(
            source.sharing_decided_at is not None and allow_decider(source) for source in sources
        )
        and {(src.upload_id, src.file_number, src.sha256) for src in sources}
        == {(src.upload_id, src.file_number, src.sha256) for src in adoption.sources}
    )


def _storable_text(value: str) -> str:
    if "\0" in value:
        raise ValueError("NUL is not supported in JSONB text")
    value.encode("utf-8")
    return value


_ReplyText = Annotated[str, AfterValidator(_storable_text)]


class _Reply(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Citation(_Reply):
    ref: _ReplyText
    text: _ReplyText


class _Finding(_Reply):
    scene_id: _ReplyText | None
    field: _ReplyText
    error_type: _ReplyText
    severity: _ReplyText
    description: _ReplyText
    suggestion: _ReplyText
    evidence_refs: list[_ReplyText]


class _Assessment(_Reply):
    areas: dict[_ReplyText, int]
    gates: dict[_ReplyText, Literal["YES", "NO", "UNKNOWN"]]
    evidence_points: Literal[0, 5, 10]
    fabricated_experience: bool
    fact_reversal: bool
    evidence: list[_Citation]
    findings: list[_Finding]


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate reply field")
    return result


# Only fixed validator messages may select a diagnostic. Never interpolate model keys or values.
_REPLY_ERRORS = {
    "duplicate reply field": "JSON 중복 필드",
    "restricted assessment": "전송 제한",
    "Unknown storyboard location": "evidence[].ref 또는 findings[].field 위치 불일치",
    "Invalid ref": "evidence[].ref 형식",
    "Invalid source revision or evidence number": "evidence[].ref 판본 또는 번호",
    "Mismatched observation text": "evidence[].text 콘티 인용 불일치",
    "Mismatched source evidence": "evidence[].ref/text 원문 근거 불일치",
    "Duplicate evidence ref": "evidence[].ref 중복",
    "Unknown evidence": "findings[].evidence_refs 미등록 근거",
    "Missing references": "findings[].evidence_refs 누락",
    "Invalid area score": "areas 점수 범위",
    "Missing area": "areas 항목 누락",
    "Unknown or duplicate area": "areas 항목 오류",
    "Inconsistent facts breakdown": "areas.facts/evidence_points 배점 불일치",
    "Expected all nine gates": "gates 항목 불일치",
    "revision requires a finding": "findings 수정 근거 누락",
}


def _score(answer: str, packet: IndependentInput, expected: Request, evaluator: str) -> Result:
    reason = "JSON 형식"
    try:
        parsed = _Assessment.model_validate(
            json.loads(answer, object_pairs_hook=_unique_json_object)
        )
        reason = "응답 보안 검사"
        if not is_safe_text(answer) or _leaks(parsed.model_dump()):
            raise ValueError("restricted assessment")
        event = PersonaEvent(packet.target, f"ev-{expected.request_id}", evaluator, expected)
        reason = "evidence[] 근거 형식"
        evidence = tuple(
            (Observation if item.ref.startswith("board:") else Evidence)(
                packet.target, item.ref, item.text
            )
            for item in parsed.evidence
        )
        reason = "findings[] 지적 형식"
        findings = tuple(
            Finding(
                f"f{i}",
                FindingLocation(item.field, item.scene_id),
                item.error_type,
                item.severity,
                item.description,
                item.suggestion,
                tuple(item.evidence_refs),
            )
            for i, item in enumerate(parsed.findings, 1)
        )
        reason = "평가 입력 또는 판정 검증"
        result = evaluate(
            packet,
            EvaluationFindings(event, evidence, findings),
            tuple(parsed.areas.items()),
            parsed.gates,
            expected=expected,
            evidence_points=parsed.evidence_points,
            fabricated_experience=parsed.fabricated_experience,
            fact_reversal=parsed.fact_reversal,
        )
        if result.score.decision == "REVISE" and not result.report.findings:
            raise ValueError("revision requires a finding")
        return result
    except ValidationError as error:
        location = error.errors(include_input=False, include_context=False)[0]["loc"]
        field = location[0] if location and location[0] in _Assessment.model_fields else "$"
        reason = f"{field} 필드 형식"
    except RecursionError:
        reason = "응답 중첩 깊이"
    except ValueError as error:
        reason = _REPLY_ERRORS.get(str(error), reason)
    raise RetryableError(f"콘티 평가 응답의 형식 또는 근거가 맞지 않습니다. ({reason})")


def _graph_result(saved: StoredEvaluation) -> GraphResult:
    return {
        "candidate_id": saved.candidate_id,
        "revision": saved.version,
        "score": None if saved.decision == "HOLD" else saved.total,
        "verdict": "HOLD" if saved.decision == "HOLD" else "SCORED",
        "evaluation_id": saved.evaluation_id,
    }


def _candidate_ref(key: str) -> tuple[str, int]:
    # H01 aliases the same JSON under :H01. CHECK may also add #evaluation_id.
    base, _, _ = key.partition("#")
    candidate, _, version = base.rpartition("@")
    match = re.fullmatch(r"([1-9][0-9]*)(?::H01)*", version)
    if not candidate or not match:
        raise ManualRequiredError("평가할 콘티 키에서 저장 판본을 찾을 수 없습니다.")
    return candidate, int(match[1])


@dataclass(frozen=True)
class StoryboardEvaluator:
    """E01 callable for production_build with an untraced, thread-safe model binding."""

    model: ModelBinding
    approved_destinations: frozenset[tuple[str, str]]
    load_til: Callable[[State], AdoptedTil]
    find_body: Callable[[StoredStoryboard], FoundBody | None]
    author_for: Callable[[State, StoredStoryboard], str]
    store: StoryboardEvaluationStore = storyboards
    instructions: str = INSTRUCTIONS
    confirm_til_sharing: Callable[[State, AdoptedTil], bool] = confirm_current_til_sharing

    def __call__(self, state: State) -> Update:
        existing = state.get("results", {})
        self._confirm_latest(state, existing)
        pending = [key for key in dict.fromkeys(state["expected"]) if key not in existing]
        if not pending:
            return {"results": {}}
        if (self.model.service, self.model.project) not in self.approved_destinations:
            raise ManualRequiredError("승인되지 않은 콘티 평가 전송 대상입니다.")
        if not all(
            re.fullmatch(r"\S+", value)
            for value in (self.model.model_name, self.model.service, self.model.project)
        ) or not is_safe_text(self.instructions):
            raise FatalError("콘티 평가 모델 설정과 지침을 확인하세요.")

        evaluate_one = carry_run_trace(self._evaluate)
        with ThreadPoolExecutor(max_workers=len(pending)) as pool:
            tasks = {key: pool.submit(evaluate_one, state, key) for key in pending}
        if errors := [error for task in tasks.values() if (error := task.exception())]:
            raise min(errors, key=_can_retry)
        results = {key: task.result() for key, task in tasks.items()}
        self._confirm_latest(state, existing | results)
        return {"results": results}

    def _confirm_latest(self, state: State, results: dict[str, GraphResult]) -> None:
        for key in state["expected"]:
            row = results.get(key)
            if row is None or row["verdict"] not in ("SCORED", "HOLD"):
                continue
            candidate = _candidate_ref(key)
            current = self.store.latest_evaluation(*candidate)
            # E02가 집계한 횟수는 평가 원장의 단일 결과에 포함되지 않는다.
            evaluated = row.copy()
            evaluated.pop("scored_evaluation_counts", None)
            if (
                current is None
                or (current.run_id, current.til_version)
                != (state["run_id"], state.get("normalized_ref"))
                or _graph_result(current) != evaluated
            ):
                raise ManualRequiredError("콘티의 최신 평가 요청이 바뀌었습니다.")

    def _adopted(self, state: State) -> AdoptedTil:
        if state.get("til_adoption") != "ADOPTED":
            raise ManualRequiredError("채택이 확인된 정제본만 콘티 평가에 사용할 수 있습니다.")
        til = self.load_til(state)
        if (
            (til.ref.key, til.sha256) != (state["normalized_ref"], state["til_sha256"])
            or not til.facts
            or [fact.ref for fact in til.facts]
            != [til.ref.fact(i) for i in range(1, len(til.facts) + 1)]
        ):
            raise ManualRequiredError("콘티 평가에 사용할 채택본 판본이나 근거가 다릅니다.")
        return til

    def _board(self, state: State, key: str, til: AdoptedTil) -> tuple[StoredStoryboard, FoundBody]:
        target = _candidate_ref(key)
        row = self.store.read(*target)
        if (
            row is None
            or (row.candidate_id, row.version) != target
            or row.status != "STORED"
            or not row.drive_file_id
            or row.drive_file_id != state.get("candidates", {}).get(key)
            or row.til_version != til.ref.key
            or row.release not in ("CLEAR", "UNKNOWN")
        ):
            raise ManualRequiredError("평가할 콘티의 저장 판본 또는 공유 상태를 확인하세요.")
        found = self.find_body(row)
        if found is None or found.file_id != row.drive_file_id:
            raise ManualRequiredError("평가할 콘티의 저장 파일을 확인하세요.")
        try:
            board = validate_saved(found.storyboard)
        except ValueError:
            raise ManualRequiredError("평가할 콘티의 형식 또는 해시가 다릅니다.") from None
        if (board.candidate_id, board.version, board.content_sha256) != (
            *target,
            row.content_sha256,
        ):
            raise ManualRequiredError("평가할 콘티가 저장 원장과 다릅니다.")
        if _leaks(found.storyboard):
            self.store.block(*target)
            raise ManualRequiredError("콘티에 외부로 보낼 수 없는 내용이 있습니다.")
        return row, found

    def _packet(
        self, state: State, til: AdoptedTil, row: StoredStoryboard, found: FoundBody
    ) -> tuple[IndependentInput, PilotInput]:
        author = self.author_for(state, row)
        if not author or author.casefold() == self.model.model_name.casefold():
            raise ManualRequiredError("콘티 작성 모델과 별도의 평가 모델이 필요합니다.")
        board = found.storyboard
        speaker = board["speaker_id"]
        persona, persona_version = load_persona(speaker)
        if row.candidate_id != make_candidate_id(state["run_id"], speaker) or not same_guides(
            board, persona_version
        ):
            raise ManualRequiredError("콘티 생성 실행이나 화자 지침의 판본이 다릅니다.")
        try:
            target = StoryboardIdentity(
                state["run_id"],
                row.candidate_id,
                row.version,
                til.ref.key,
                persona_version,
                board["template_version"],
                STORYBOARD_RUBRIC_VERSION,
                STORYBOARD_SELECTION_POLICY_VERSION,
            )
            source = PilotInput(
                topic=til.question,
                answer=til.answer,
                visual_requirement=til.visual_requirement,
                persona=persona,
                sources=list(til.facts),
            )
            return IndependentInput(target, source, board, author=author), source
        except ValueError:
            raise ManualRequiredError("평가 입력과 저장한 콘티 근거가 맞지 않습니다.") from None

    def _evaluate(self, state: State, key: str) -> GraphResult:
        til = self._adopted(state)
        row, found = self._board(state, key, til)
        packet, source = self._packet(state, til, row, found)
        payload = packet.payload()
        prompt = f"{self.instructions}\n\n## 입력\n\n{json.dumps(payload, ensure_ascii=False)}"
        request, saved = self.store.begin_evaluation(
            packet,
            EvaluationDispatch(
                key,
                self.model.model_name,
                self.model.service,
                self.model.project,
                sha256(self.instructions.encode("utf-8")).hexdigest(),
            ),
        )
        if saved is None:
            if request.request_id != packet.request_id:
                packet = replace(
                    packet,
                    source=source,
                    saved=payload["storyboard"],
                    request_id=request.request_id,
                )
            if packet.request != request:
                raise ManualRequiredError("저장한 콘티 평가 요청과 이번 입력이 다릅니다.")
            # Re-read the permissions and exact files after acquiring the request, on every send.
            current_row, current_body = self._board(state, key, til)
            current_til = self._adopted(state)
            permissions_ok = (current_til, current_row, current_body) == (
                til,
                row,
                found,
            ) and self.confirm_til_sharing(state, current_til) is True
            # Both final permission checks follow the potentially slow Drive reads.
            latest_row = self.store.read(row.candidate_id, row.version)
            check = TransmissionCheck(
                purpose="EVALUATE_STORYBOARD",
                target_id=row.candidate_id,
                version=row.version,
                service=self.model.service,
                project=self.model.project,
                checked_at=datetime.now(UTC).isoformat(),
                allowed_fields=_FIELDS,
                fields_ok=check_fields(_FIELDS, set(payload)),
                sharing_ok=permissions_ok and latest_row == row,
                redaction_ok=is_safe_text(prompt) and not _leaks(payload),
            )
            if not check.allowed:
                raise ManualRequiredError(f"콘티 평가 전송을 차단했습니다: {check.reason}")
            try:
                answer = generate_with_trace(
                    self.model.llm,
                    prompt,
                    TraceScope(
                        step="evaluate-storyboard", target_id=row.candidate_id, version=row.version
                    ),
                )
            except (RetryableError, TimeoutError):
                raise RetryableError("콘티 평가 모델 호출을 다시 시도해야 합니다.") from None
            except FatalError:
                raise FatalError("콘티 평가 모델 호출을 완료할 수 없습니다.") from None
            saved = self.store.save_evaluation(
                _score(answer, packet, request, self.model.model_name)
            )
        if self.store.latest_evaluation(row.candidate_id, row.version) != saved:
            raise ManualRequiredError("콘티의 최신 평가 요청이 바뀌었습니다.")
        return _graph_result(saved)

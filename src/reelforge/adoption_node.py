"""그래프의 ADOPT에 넣는 채택 확인과 저장. 규칙은 graph-design.md의 "TIL 채택과 관리자 확인"이다."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from psycopg import Connection
from pydantic import ValidationError

from adapters import adoptions
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError

from .adoption_ids import basis_of, request_id, system_id
from .contracts.adoption import AdoptionSource, OriginalComparison, TilAdoption
from .contracts.base import Contract, Identifier, Moment
from .contracts.documents import DocumentRef, StoredTil
from .evaluation import TilIdentity, til
from .state import AdoptionCheck, AdoptionTarget, State


class SharedSource(Contract):
    """원문 하나와 지금의 공유 결정."""

    source: AdoptionSource
    sharing: Literal["ALLOWED", "FORBIDDEN", "UNKNOWN"]
    sharing_decided_at: Moment | None = None


class PreviousTil(Contract):
    """이전 판의 가장 최근 평가."""

    evaluation_id: Identifier
    release: Literal["CLEAR", "BLOCK"]
    run_id: Identifier | None = None


class RevisionComparison(Contract):
    """이 판을 이전 판과 비교한 결과와, 비교에 쓴 두 평가."""

    evaluation_id: Identifier
    compared_evaluation_id: Identifier
    adopted: bool


@dataclass(frozen=True)
class Evidence:
    """채택을 판단할 때 읽는 근거. 채택 기록에서 베끼지 않고 각 원장에서 따로 읽는다."""

    assessment: til.Assessment  # 이 판본의 가장 최근 평가
    evaluated_sha256: str  # 그 평가가 본 파일의 해시
    current: StoredTil  # 지금 파일
    written_refs: tuple[str, ...]  # 파일에 적힌 문서 ID@버전과 모든 사실의 ref
    first: StoredTil  # 저장된 판본 중 가장 낮은 것. 실행이 달라도 센다
    sources: tuple[SharedSource, ...]
    comparison: OriginalComparison | None  # 원문과 first를 비교한 기록
    previous: PreviousTil | None  # first보다 뒤의 판이면 비교한 이전 판
    revision: RevisionComparison | None  # previous와 비교한 기록
    earlier_clear: bool = True  # 직전 판보다 앞선 저장 판본의 최신 공유 판정


@dataclass(frozen=True)
class AdoptionNode:
    """check는 build_graph의 check_adoption, save는 save_adoption에 넣는다.

    read: 실행 ID와 정제본으로 지금의 근거를 읽는다. 평가 기록이 없으면 None이다. 읽지 못했으면
        None이 아니라 예외를 낸다. 부를 때마다 새로 읽어야 한다.
    """

    read: Callable[[str, DocumentRef], Evidence | None]

    def check(self, s: State) -> AdoptionCheck:
        run_id, ref = s["run_id"], _ref(s["normalized_ref"])
        evidence = self.read(run_id, ref)
        if evidence is None:
            return {
                "result": "BLOCK",
                "evaluation_id": "",
                "sha256": "",
                "basis_sha256": "",
                "basis": None,
                "reason": "이 정제본의 평가 기록이 없습니다.",
            }
        target = _target(run_id, ref, evidence)
        result: Literal["ADOPTED", "ASK", "BLOCK"] = "BLOCK"
        if not (reason := _blocked(run_id, ref, evidence)):
            answers = s.get("answers", [])
            asked = request_id(
                run_id=run_id,
                normalized_ref=ref.key,
                evaluation_id=target["evaluation_id"],
                sha256=target["sha256"],
                basis_sha256=target["basis_sha256"],
                review_round=s.get("review_round", 0) - 1,  # 답을 받으면 H00이 1을 더한다
            )
            if answers and (answers[-1]["target"], answers[-1]["decision"]) == (asked, "approve"):
                target["approval"] = answers[-1]
            reason = _question(target, ref, evidence)
            result = "ASK" if reason else "ADOPTED"
        return {
            "result": result,
            "evaluation_id": target["evaluation_id"],
            "sha256": target["sha256"],
            "basis_sha256": target["basis_sha256"],
            "basis": target["basis"],
            "reason": reason,
        }

    def save(self, target: AdoptionTarget) -> None:
        """저장 직전에 근거를 다시 읽고, 확인한 때와 다르면 저장하지 않고 RetryableError를 낸다.

        shortcut: 다시 읽은 뒤 저장할 때까지 Drive 파일이나 공유 결정이 바뀌는 것은 막지 못한다.
        P04의 load_til이 한 번 더 확인한다.
        """
        run_id, ref, approval = target["run_id"], _ref(target["normalized_ref"]), target["approval"]
        if approval and approval["decision"] == "reject":
            # 근거가 그사이 바뀌었거나 읽을 수 없어도, 관리자에게 물을 때의 근거로 저장한다
            with _db() as conn:
                adoptions.save(conn, _record(target, ref))
            return
        evidence = self.read(run_id, ref)
        if (
            evidence is None
            or _blocked(run_id, ref, evidence)
            or {**_target(run_id, ref, evidence), "approval": approval} != target
        ):
            raise _changed(ref)
        record = _record(target, ref)
        if basis_of(record) != target["basis_sha256"] or not record.matches(
            evidence.assessment,
            evidence.current,
            evaluated_sha256=evidence.evaluated_sha256,
            first=evidence.first,
            comparison=evidence.comparison,
        ):
            raise _changed(ref)
        try:
            with _db() as conn:
                latest = adoptions.save(conn, record)
        except FatalError:
            # 확인한 뒤 반려나 다른 근거의 채택이 먼저 저장됐으면 관리자에게 다시 물을 수 있다
            if _question(target, ref, evidence):
                raise _changed(ref) from None
            raise
        if latest.adoption_id != record.adoption_id:
            raise _changed(ref)


def basis_sha256(evidence: Evidence) -> str:
    """확인할 때 읽은 근거의 해시. 넣는 값과 순서는 graph-design.md의 표를 따른다."""
    comparison = evidence.comparison
    value = {
        "comparison": comparison
        and {
            **comparison.model_dump(exclude={"sources"}),
            "sources": [source.model_dump() for source in sorted(comparison.sources, key=_order)],
        },
        "first": evidence.first.model_dump(include={"document_id", "version", "sha256"}),
        "sources": [
            {
                **row.source.model_dump(),
                "sharing": row.sharing,
                "sharing_decided_at": row.sharing_decided_at
                and _moment(row.sharing_decided_at).isoformat(),
            }
            for row in sorted(evidence.sources, key=lambda row: _order(row.source))
        ],
        "previous_evaluation_id": evidence.previous and evidence.previous.evaluation_id,
    }
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(text.encode()).hexdigest()


def _blocked(run_id: str, ref: DocumentRef, evidence: Evidence) -> str:
    """관리자도 승인할 수 없는 이유. 없으면 빈 문자열이다."""
    assessment, current, first = evidence.assessment, evidence.current, evidence.first
    event, comparison = assessment.record.event, evidence.comparison
    if not isinstance(event.target, TilIdentity) or (
        event.target.run_id,
        event.target.til_version,
        current.key,
    ) != (run_id, ref.key, ref.key):
        return "이 실행에서 이 정제본을 평가한 기록이 아닙니다."
    if evidence.evaluated_sha256 != current.sha256:
        return "평가한 뒤 파일이 바뀌었습니다."
    if assessment.decision != "READY":
        return "가장 최근 평가가 통과가 아닙니다."
    if assessment.release != "CLEAR":
        return "공유가 금지된 내용이 있습니다."
    if not evidence.sources or any(row.sharing != "ALLOWED" for row in evidence.sources):
        return "공유가 허용되지 않은 원문이 있습니다."
    if not evidence.written_refs or any(
        written.partition("#")[0] != ref.key for written in evidence.written_refs
    ):
        return "파일에 적힌 문서 번호나 버전이 평가한 정제본과 다릅니다."
    if first.document_id != ref.document_id or first.version > ref.version:
        return "최초 정제본을 확인할 수 없습니다."
    cross_run_first = (
        first.version < ref.version
        and evidence.previous is not None
        and evidence.previous.run_id is not None
        and evidence.previous.run_id != run_id
        and evidence.revision is None
    )
    if first.version == ref.version:
        if first.sha256 != current.sha256 or evidence.previous:
            return "최초 정제본의 기록이 서로 다릅니다."
    elif not evidence.previous:
        return "이전 판과 비교해 통과한 기록이 없습니다."
    elif evidence.previous.release != "CLEAR":
        return "이전 판의 공유가 금지됐습니다."
    elif not cross_run_first:
        if not evidence.revision or not evidence.revision.adopted:
            return "이전 판과 비교해 통과한 기록이 없습니다."
        if (evidence.revision.evaluation_id, evidence.revision.compared_evaluation_id) != (
            event.evaluation_id,
            evidence.previous.evaluation_id,
        ):
            return "비교한 뒤 이 판이나 이전 판을 다시 평가했습니다."
    if not evidence.earlier_clear:
        return "최초본 또는 이전 판의 공유 허용을 확인할 수 없습니다."
    if comparison and (
        (comparison.key, comparison.sha256) != (first.key, first.sha256)
        or sorted(comparison.sources, key=_order)
        != sorted((row.source for row in evidence.sources), key=_order)
    ):
        return "원문 비교 기록이 다른 원문이나 정제본의 것입니다."
    return ""


def _question(target: AdoptionTarget, ref: DocumentRef, evidence: Evidence) -> str:
    """관리자에게 물어야 하는 이유. 승인을 받았거나 자동 채택할 수 있으면 빈 문자열이다."""
    with _db() as conn:
        history = adoptions.history(conn, ref)
    latest = adoptions.newest(history)
    approval, own = target["approval"], _adoption_id(target, ref)
    if not approval:
        if evidence.first.version < ref.version and evidence.revision is None:
            return "새 실행에서 다시 정제한 판본이라 관리자가 원문과 대조해 확인해야 합니다."
        if evidence.comparison is None:
            return "원문과 비교한 결과가 없습니다."
        if evidence.comparison.comparison_passed is not True:
            return "원문 비교에서 누락이나 새 오류가 의심되거나 결과가 불확실합니다."
        if any(record.decision == "REJECTED" for record in history):
            return "이전에 반려한 정제본입니다."
        if any(
            (record.actor, record.run_id) == ("SYSTEM", target["run_id"])
            and record.adoption_id != own
            for record in history
        ):
            return "자동으로 채택한 뒤 다시 평가했거나 확인한 근거가 바뀌었습니다."
    saved = next((record.decided_at for record in history if record.adoption_id == own), None)
    decided_at = saved or (approval and approval["answered_at"])
    if (
        latest
        and latest.adoption_id != own
        and decided_at
        and _moment(latest.decided_at) >= _moment(decided_at)
    ):
        return "이 결정 뒤에 다른 결정이 있었습니다."
    return ""


def _target(run_id: str, ref: DocumentRef, evidence: Evidence) -> AdoptionTarget:
    comparison = evidence.comparison
    return {
        "run_id": run_id,
        "normalized_ref": ref.key,
        "evaluation_id": evidence.assessment.record.event.evaluation_id,
        "sha256": evidence.current.sha256,
        "basis_sha256": basis_sha256(evidence),
        "basis": {
            "sources": [
                source.model_dump()
                for source in sorted((row.source for row in evidence.sources), key=_order)
            ],
            "comparison_id": comparison.comparison_id if comparison else None,
            "rule_version": comparison.rule_version if comparison else None,
            "comparison_passed": comparison.comparison_passed if comparison else None,
        },
        "approval": None,
    }


@contextmanager
def _db() -> Iterator[Connection[tuple[Any, ...]]]:
    try:
        with connect() as conn:
            yield conn
    except ManualRequiredError:
        # 같은 채택 ID로 다시 저장해도 한 건만 남으므로 사람이 확인할 필요가 없다
        raise RetryableError("채택 기록이 저장됐는지 알 수 없습니다.") from None


def _record(target: AdoptionTarget, ref: DocumentRef) -> TilAdoption:
    answer, basis = target["approval"], target["basis"]
    if basis is None:
        raise FatalError(f"채택을 판단할 때 읽은 근거가 없습니다: {ref.key}")
    if answer and (answer["stage"] != "H00" or answer["decision"] not in ("approve", "reject")):
        raise FatalError(f"TIL을 확인한 답이 아닙니다: {ref.key}")
    rejected = answer is not None and answer["decision"] == "reject"
    try:
        return TilAdoption(
            adoption_id=_adoption_id(target, ref),
            run_id=target["run_id"],
            document_id=ref.document_id,
            version=ref.version,
            sha256=target["sha256"],
            evaluation_id=target["evaluation_id"],
            sources=tuple(AdoptionSource(**source) for source in basis["sources"]),
            actor="ADMIN" if answer else "SYSTEM",
            comparison_id=basis["comparison_id"],
            rule_version=basis["rule_version"],
            comparison_passed=basis["comparison_passed"],
            decision="REJECTED" if rejected else "APPROVED",
            reason=answer["feedback"] if answer and rejected else None,
            decided_by=answer["answered_by"] if answer else None,
            decided_at=answer["answered_at"] if answer else datetime.now(UTC).isoformat(),
        )
    except ValidationError:
        raise FatalError(f"채택 기록을 만들 수 없습니다: {ref.key}") from None


def _adoption_id(target: AdoptionTarget, ref: DocumentRef) -> str:
    if target["approval"]:
        return target["approval"]["target"]
    return system_id(
        run_id=target["run_id"],
        document_id=ref.document_id,
        version=ref.version,
        evaluation_id=target["evaluation_id"],
        sha256=target["sha256"],
        basis_sha256=target["basis_sha256"],
    )


def _ref(key: str) -> DocumentRef:
    document_id, _, version = key.partition("@")
    try:
        ref = DocumentRef(document_id=document_id, version=int(version))
    except ValueError:  # 형식 오류(ValidationError)도 ValueError다
        ref = None
    if ref is None or ref.key != key:
        raise FatalError("정제본 참조의 형식이 맞지 않습니다.")
    return ref


def _changed(ref: DocumentRef) -> RetryableError:
    return RetryableError(f"확인한 뒤 채택 근거나 결정이 바뀌었습니다: {ref.key}")


def _order(source: AdoptionSource) -> tuple[str, int]:
    return source.upload_id, source.file_number


def _moment(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)

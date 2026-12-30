"""TIL 채택 확인과 저장. 근거는 가짜로 읽고 채택 기록은 시험용 DB에 쌓는다. DB는 CI에만 있다."""

import json
import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any, Literal

import pytest
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import adoptions, migrate, run_records
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge import adoption_node
from reelforge.adoption_ids import basis_of, request_id
from reelforge.adoption_node import (
    AdoptionNode,
    Evidence,
    PreviousTil,
    RevisionComparison,
    SharedSource,
    basis_sha256,
)
from reelforge.contracts.adoption import AdoptionSource, OriginalComparison, TilAdoption
from reelforge.contracts.documents import DocumentRef, StoredTil
from reelforge.evaluation import EvaluationEvent, EvaluationFindings, TilIdentity, til
from reelforge.evaluation import Evidence as Proof
from reelforge.state import AdoptionTarget, HumanAnswer, State

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
FILE = "a" * 64
SOURCES = tuple(
    AdoptionSource(upload_id=f"upload-{n}", file_number=n, sha256="b" * 64) for n in (1, 2)
)


def assess(
    key: str,
    *,
    run_id: str = "run-1",
    evaluation_id: str = "ev-1",
    support: Any = "SUPPORTED",
    sharing: bool = True,
) -> til.Assessment:
    target = TilIdentity(run_id, key, "v2")
    return til.Assessment(
        EvaluationFindings(
            EvaluationEvent(target, evaluation_id, "judge"), (Proof(target, "E1", "근거"),)
        ),
        "본문",
        "질문",
        "조건",
        (til.Claim("사실", "DOCUMENT", support, ("E1",)),),
        answers_one_question=True,
        sharing_allowed=sharing,
    )


def stored(document_id: str, version: int = 1, digest: str = FILE) -> StoredTil:
    return StoredTil(document_id=document_id, version=version, drive_file_id="f", sha256=digest)


def compared(document_id: str, passed: bool | None = True, **changes: Any) -> OriginalComparison:
    base: dict[str, Any] = {
        "document_id": document_id,
        "version": 1,
        "comparison_id": "cmp-1",
        "rule_version": "v1",
        "comparison_passed": passed,
        "sha256": FILE,
        "sources": SOURCES,
    }
    return OriginalComparison(**(base | changes))


def normal(document_id: str = "TIL-DOC-001") -> Evidence:
    """모든 조건을 통과한 최초 정제본."""
    key = f"{document_id}@1"
    return Evidence(
        assessment=assess(key),
        evaluated_sha256=FILE,
        current=stored(document_id),
        written_refs=(key, f"{key}#1", f"{key}#2"),
        first=stored(document_id),
        sources=tuple(
            SharedSource(
                source=source, sharing="ALLOWED", sharing_decided_at="2026-12-25T09:00:00+09:00"
            )
            for source in SOURCES
        ),
        comparison=compared(document_id),
        previous=None,
        revision=None,
    )


def shared(evidence: Evidence, sharing: Any) -> Evidence:
    last = evidence.sources[-1].model_copy(update={"sharing": sharing})
    return replace(evidence, sources=(*evidence.sources[:-1], last))


class Til:
    """시험마다 다른 정제본 하나와 지금의 근거."""

    def __init__(self) -> None:
        self.ref = DocumentRef(document_id=f"TIL-{os.urandom(4).hex().upper()}-001", version=1)
        self.now: Evidence | None = normal(self.ref.document_id)
        self.node = AdoptionNode(lambda run_id, ref: self.now)

    @property
    def evidence(self) -> Evidence:
        assert self.now
        return self.now

    def run(self, save: Callable[[AdoptionTarget], None] | None = None) -> Run:
        ready = {"til_status": "READY", "normalized_ref": self.ref.key, "til_sha256": FILE}
        return Run(
            check_adoption=self.node.check,
            save_adoption=save or self.node.save,
            P02=lambda s: ready,
        )

    def saved(self) -> list[TilAdoption]:
        with connect() as conn:
            return adoptions.history(conn, self.ref)

    def decide(self, decision: str, at: datetime | None = None, run_id: str = "run-2") -> None:
        """다른 실행에서 관리자가 한 결정."""
        id_ = request_id(
            run_id=run_id,
            normalized_ref=self.ref.key,
            evaluation_id="ev-9",
            sha256=FILE,
            basis_sha256="d" * 64,
            review_round=0,
        )
        record = TilAdoption(
            adoption_id=id_,
            run_id=run_id,
            document_id=self.ref.document_id,
            version=1,
            sha256=FILE,
            evaluation_id="ev-9",
            sources=SOURCES,
            actor="ADMIN",
            decision=decision,  # type: ignore[arg-type]
            reason="조건 누락" if decision == "REJECTED" else None,
            decided_by="admin-9",
            decided_at=(at or datetime.now(UTC)).isoformat(),
        )
        with connect() as conn:
            adoptions.save(conn, record)


@pytest.fixture
def doc(made_runs: list[str]) -> Iterator[Til]:
    migrate.run()
    for run_id in ("run-1", "run-2"):
        made_runs.append(run_id)
        run_records.set_status(run_id, "DRAFT")
    doc = Til()
    yield doc
    with connect() as conn:
        conn.execute("delete from til_adoptions where document_id = %s", (doc.ref.document_id,))


@needs_db
def test_normal_first_version_is_adopted_without_a_person(doc: Til) -> None:
    run = doc.run().start()
    assert run.state["til_adoption"] == "ADOPTED" and run.calls.count("P04") == 1
    (record,) = doc.saved()
    assert (record.actor, record.decision, record.decided_by) == ("SYSTEM", "APPROVED", None)
    assert (record.comparison_id, record.sources) == ("cmp-1", SOURCES)


@needs_db
@pytest.mark.parametrize("passed", ["없음", False, None])
def test_unclear_comparison_waits_and_approval_is_recorded(doc: Til, passed: Any) -> None:
    comparison = None if passed == "없음" else compared(doc.ref.document_id, passed)
    doc.now = replace(doc.evidence, comparison=comparison)
    run = doc.run().start()
    assert (run.status, run.waiting["stage"], doc.saved()) == ("HELD", "H00", [])
    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED" and run.calls.count("P04") == 1
    (record,) = doc.saved()
    (answer,) = run.state["answers"]
    assert (record.actor, record.decided_by, record.adoption_id) == (
        "ADMIN",
        "u1",
        answer["target"],
    )
    assert datetime.fromisoformat(record.decided_at) == datetime.fromisoformat(
        answer["answered_at"]
    )


def later(evidence: Evidence, release: Any = "CLEAR", **revision: Any) -> Evidence:
    """최초본을 고친 2판."""
    document_id = evidence.current.document_id
    key = f"{document_id}@2"
    base: dict[str, Any] = {
        "evaluation_id": "ev-1",
        "compared_evaluation_id": "ev-0",
        "adopted": True,
    }
    return replace(
        evidence,
        assessment=assess(key),
        current=stored(document_id, 2),
        written_refs=(key, f"{key}#1"),
        previous=PreviousTil(evaluation_id="ev-0", release=release),
        revision=RevisionComparison(**(base | revision)),
    )


BLOCKED: dict[str, Callable[[Evidence], Evidence]] = {
    "다른 실행의 평가": lambda e: replace(e, assessment=assess(e.current.key, run_id="run-2")),
    "다른 판의 평가": lambda e: replace(e, assessment=assess(f"{e.current.document_id}@2")),
    "평가한 뒤 바뀐 파일": lambda e: replace(e, evaluated_sha256="c" * 64),
    "보류": lambda e: replace(e, assessment=assess(e.current.key, support="MISSING")),
    "탈락": lambda e: replace(e, assessment=assess(e.current.key, support="UNSUPPORTED")),
    "평가의 공유 금지": lambda e: replace(e, assessment=assess(e.current.key, sharing=False)),
    "원문 공유 금지": lambda e: shared(e, "FORBIDDEN"),
    "원문 공유 미확인": lambda e: shared(e, "UNKNOWN"),
    "원문 없음": lambda e: replace(e, sources=()),
    "적힌 번호 없음": lambda e: replace(e, written_refs=()),
    "다른 판의 사실": lambda e: replace(
        e, written_refs=(e.current.key, f"{e.current.document_id}@2#1")
    ),
    "다른 문서의 최초본": lambda e: replace(e, first=stored("TIL-OTHER-001")),
    "최초본 해시 불일치": lambda e: replace(e, first=stored(e.current.document_id, 1, "c" * 64)),
    "이전 판 기록 없음": lambda e: replace(later(e), previous=None),
    "이전 판 비교 실패": lambda e: later(e, adopted=False),
    "이전 판 비교 없음": lambda e: replace(later(e), revision=None),
    "비교 없이 다시 평가함": lambda e: later(e, evaluation_id="ev-old"),
    "비교한 뒤 이전 판을 다시 평가함": lambda e: later(e, compared_evaluation_id="ev-old"),
    "이전 판 공유 금지": lambda e: later(e, release="BLOCK"),
    "다른 원문의 비교": lambda e: replace(
        e, comparison=compared(e.current.document_id, sources=SOURCES[:1])
    ),
    "다른 최초본의 비교": lambda e: replace(
        e, comparison=compared(e.current.document_id, sha256="c" * 64)
    ),
}


def state(evidence: Evidence, **values: Any) -> State:
    return {"run_id": "run-1", "normalized_ref": evidence.current.key, **values}  # type: ignore[typeddict-item]


@pytest.mark.parametrize("change", BLOCKED.values(), ids=BLOCKED.keys())
def test_broken_condition_blocks_before_the_database(
    change: Callable[[Evidence], Evidence], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adoption_node, "connect", lambda: pytest.fail("DB를 읽으면 안 된다"))
    evidence = change(normal())
    node = AdoptionNode(lambda run_id, ref: evidence)
    found = node.check(state(evidence))
    assert found["result"] == "BLOCK" and found["reason"]
    # 확인한 뒤 저장하기 전에 바뀐 경우에도 저장하지 않는다
    with pytest.raises(RetryableError):
        node.save(adoption_node._target("run-1", evidence.current, evidence))


def test_missing_evaluation_is_blocked() -> None:
    node = AdoptionNode(lambda run_id, ref: None)
    assert node.check(state(normal()))["result"] == "BLOCK"


@pytest.mark.parametrize("key", ["TIL-DOC-001", "TIL-DOC-001@0", "TIL-DOC-001@01", "본문@1", ""])
def test_wrong_reference_stops_without_repeating_it(key: str) -> None:
    node = AdoptionNode(lambda run_id, ref: pytest.fail("읽으면 안 된다"))
    with pytest.raises(FatalError) as error:
        node.check({"run_id": "run-1", "normalized_ref": key})  # type: ignore[typeddict-item]
    assert not key or key not in str(error.value)


@needs_db
def test_later_version_compared_with_the_previous_one_is_adopted(doc: Til) -> None:
    doc.ref = DocumentRef(document_id=doc.ref.document_id, version=2)
    doc.now = later(doc.evidence)
    assert doc.run().start().state["til_adoption"] == "ADOPTED"
    (record,) = doc.saved()
    assert record.version == 2


@needs_db
@pytest.mark.parametrize("sharing", ["FORBIDDEN", "UNKNOWN"])
def test_approval_does_not_override_sharing(doc: Til, sharing: str) -> None:
    doc.now = replace(doc.evidence, comparison=None)
    run = doc.run().start()
    doc.now = shared(doc.evidence, sharing)
    run.resume(run.answer(decision="approve"))
    assert (run.status, run.state["til_adoption"], doc.saved()) == ("HELD", "BLOCK", [])
    assert "P04" not in run.calls


@needs_db
@pytest.mark.parametrize(
    "change",
    [
        lambda e: replace(e, assessment=assess(evaluation_id="ev-2", key=e.current.key)),
        lambda e: replace(e, comparison=compared(e.current.document_id)),
    ],
    ids=["다시 평가함", "비교를 통과함"],
)
def test_change_after_approval_is_asked_again(
    doc: Til, change: Callable[[Evidence], Evidence]
) -> None:
    doc.now = replace(doc.evidence, comparison=None)
    run = doc.run().start()
    doc.now = change(doc.evidence)
    run.resume(run.answer(decision="approve"))
    assert (run.status, run.waiting["stage"], doc.saved()) == ("HELD", "H00", [])
    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED"
    (record,) = doc.saved()
    assert record.actor == "ADMIN"


@needs_db
def test_change_between_check_and_save_is_checked_again(doc: Til) -> None:
    def save(target: AdoptionTarget) -> None:
        if not changed:
            changed.append(True)
            doc.now = shared(doc.evidence, "FORBIDDEN")
        doc.node.save(target)

    changed: list[bool] = []
    run = doc.run(save)
    with pytest.raises(RetryableError):
        run.start()
    assert (run.status, doc.saved()) == ("FAILED", [])
    run.app.invoke(None, run.config)
    assert (run.status, run.state["til_adoption"], doc.saved()) == ("HELD", "BLOCK", [])


@needs_db
def test_new_comparison_between_check_and_save_is_recorded_as_read(doc: Til) -> None:
    """확인한 근거와 다른 내용을 이전 근거 해시로 저장하지 않는다."""

    def save(target: AdoptionTarget) -> None:
        doc.now = replace(
            doc.evidence, comparison=compared(doc.ref.document_id, comparison_id="cmp-2")
        )
        doc.node.save(target)

    run = doc.run(save)
    with pytest.raises(RetryableError):
        run.start()
    assert doc.saved() == []
    run.app.invoke(None, run.config)
    (record,) = doc.saved()
    assert record.comparison_id == "cmp-2" and run.state["til_adoption"] == "ADOPTED"
    assert basis_of(record) == run.state["til_basis_sha256"]


@needs_db
def test_earlier_rejection_is_not_adopted_automatically(doc: Til) -> None:
    doc.decide("REJECTED", datetime.now(UTC) - timedelta(days=1))
    run = doc.run().start()
    assert (run.status, run.waiting["reason"]) == ("HELD", "이전에 반려한 정제본입니다.")
    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED" and len(doc.saved()) == 2


@needs_db
@pytest.mark.parametrize("passed", [True, None])
def test_rejection_between_check_and_save_is_asked_again(doc: Til, passed: bool | None) -> None:
    """다른 실행이 먼저 반려하면 실행이 끝나지 않고, 이어서 실행할 때 관리자에게 다시 묻는다."""
    doc.now = replace(doc.evidence, comparison=compared(doc.ref.document_id, passed))

    def save(target: AdoptionTarget) -> None:
        if not rejected:
            rejected.append(True)
            doc.decide("REJECTED")
        doc.node.save(target)

    rejected: list[bool] = []
    run = doc.run(save)
    with pytest.raises(RetryableError):
        run.start()
        run.resume(run.answer(decision="approve"))
    assert "P04" not in run.calls
    run.app.invoke(None, run.config)
    assert (run.status, run.waiting["stage"]) == ("HELD", "H00")
    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED" and run.calls.count("P04") == 1


@needs_db
@pytest.mark.parametrize("passed", [True, None])
def test_retry_after_recording_leaves_one_record(doc: Til, passed: bool | None) -> None:
    doc.now = replace(doc.evidence, comparison=compared(doc.ref.document_id, passed))

    def save(target: AdoptionTarget) -> None:
        doc.node.save(target)
        if not failed:
            failed.append(True)
            raise RetryableError("기록한 직후 끊김")

    failed: list[bool] = []
    run = doc.run(save)
    with pytest.raises(RetryableError):
        run.start()
        run.resume(run.answer(decision="approve"))
    before = doc.saved()
    run.app.invoke(None, run.config)
    assert run.state["til_adoption"] == "ADOPTED"
    assert len(before) == 1 and doc.saved() == before


@needs_db
def test_basis_changed_after_automatic_adoption_is_asked(doc: Til) -> None:
    doc.node.save(adoption_node._target("run-1", doc.ref, doc.evidence))
    doc.now = replace(doc.evidence, comparison=compared(doc.ref.document_id, comparison_id="cmp-2"))
    run = doc.run().start()
    assert (run.status, run.waiting["stage"], len(doc.saved())) == ("HELD", "H00", 1)
    run.resume(run.answer(decision="approve"))
    assert [record.actor for record in doc.saved()] == ["SYSTEM", "ADMIN"]


@needs_db
def test_reevaluation_after_automatic_adoption_is_asked(doc: Til) -> None:
    """채택을 저장한 직후 끊긴 사이에 다시 평가했으면 통과여도 관리자에게 묻는다."""

    def save(target: AdoptionTarget) -> None:
        doc.node.save(target)
        if not failed:
            failed.append(True)
            raise RetryableError("기록한 직후 끊김")

    failed: list[bool] = []
    run = doc.run(save)
    with pytest.raises(RetryableError):
        run.start()
    doc.now = replace(doc.evidence, assessment=assess(evaluation_id="ev-2", key=doc.ref.key))
    run.app.invoke(None, run.config)
    assert (run.status, run.waiting["stage"], len(doc.saved())) == ("HELD", "H00", 1)
    assert "P04" not in run.calls
    run.resume(run.answer(decision="approve"))
    assert [(r.actor, r.evaluation_id) for r in doc.saved()] == [
        ("SYSTEM", "ev-1"),
        ("ADMIN", "ev-2"),
    ]
    assert run.calls.count("P04") == 1


def reject(run: Run) -> None:
    run.resume(run.answer(decision="reject", feedback="조건이 빠졌습니다"))


@needs_db
@pytest.mark.parametrize("passed", [False, None])
def test_rejection_is_recorded_before_the_run_ends(doc: Til, passed: bool | None) -> None:
    doc.now = replace(doc.evidence, comparison=compared(doc.ref.document_id, passed))
    run = doc.run().start()
    basis = run.waiting["basis_sha256"]
    reject(run)
    assert (run.status, run.state["til_adoption"]) == ("DISCARDED", "REJECTED")
    assert "P04" not in run.calls
    (record,) = doc.saved()
    (answer,) = run.state["answers"]
    assert (record.actor, record.decision, record.reason, record.decided_by) == (
        *("ADMIN", "REJECTED"),
        *("조건이 빠졌습니다", "u1"),
    )
    assert datetime.fromisoformat(record.decided_at) == datetime.fromisoformat(
        answer["answered_at"]
    )
    assert basis_of(record) == basis == basis_sha256(doc.evidence)
    assert (record.comparison_id, record.comparison_passed) == ("cmp-1", passed)


@needs_db
@pytest.mark.parametrize("change_basis", [False, True])
@pytest.mark.parametrize("after_saving", [False, True])
def test_interrupted_rejection_continues_to_one_record(
    doc: Til, after_saving: bool, change_basis: bool
) -> None:
    def save(target: AdoptionTarget) -> None:
        if after_saving or failed:
            doc.node.save(target)
        if not failed:
            failed.append(True)
            raise RetryableError("끊김")

    failed: list[bool] = []
    doc.now = replace(doc.evidence, comparison=compared(doc.ref.document_id, None))
    run = doc.run(save).start()
    basis = run.waiting["basis_sha256"]
    with pytest.raises(RetryableError):
        reject(run)
    before = doc.saved()
    assert (run.status, len(before)) == ("FAILED", int(after_saving))
    if change_basis:  # 멈춘 사이에 원문 비교가 통과하고, 원문이 하나로 줄고, 공유도 금지됐다
        changed = shared(normal(doc.ref.document_id), "FORBIDDEN")
        doc.now = replace(changed, sources=changed.sources[1:])
    run.app.invoke(None, run.config)
    assert (run.status, run.state["til_adoption"]) == ("DISCARDED", "REJECTED")
    (record,) = after = doc.saved()
    assert not before or after == before
    (answer,) = run.state["answers"]
    assert datetime.fromisoformat(record.decided_at) == datetime.fromisoformat(
        answer["answered_at"]
    )
    assert (record.decision, basis_of(record)) == ("REJECTED", basis)
    # 근거가 바뀌었어도 관리자에게 물을 때의 원문과 비교를 적는다
    assert (record.sources, record.comparison_id, record.comparison_passed) == (
        *(SOURCES, "cmp-1"),
        None,
    )


@needs_db
def test_rejection_is_recorded_even_if_the_evidence_is_gone(doc: Til) -> None:
    doc.now = replace(doc.evidence, comparison=None)
    run = doc.run().start()
    doc.now = None
    reject(run)
    assert run.status == "DISCARDED"
    (record,) = doc.saved()
    assert (record.decision, record.sources) == ("REJECTED", SOURCES)


@needs_db
def test_rejected_til_is_asked_in_the_next_run_even_if_the_comparison_passes(doc: Til) -> None:
    evidence = doc.evidence
    doc.now = replace(evidence, comparison=None)
    reject(doc.run().start())

    doc.now = replace(evidence, assessment=assess(doc.ref.key, run_id="run-2"))
    run = doc.run()
    run.config = {"configurable": {"thread_id": "run-2"}}
    run.app.invoke({"run_id": "run-2", "dedup_key": "run-2"}, run.config)
    assert (run.status, run.waiting["reason"]) == ("HELD", "이전에 반려한 정제본입니다.")
    assert "P04" not in run.calls and [r.decision for r in doc.saved()] == ["REJECTED"]
    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED" and run.calls.count("P04") == 1


def answered(target: AdoptionTarget, decision: str) -> HumanAnswer:
    """이 대상을 보고 H00에서 한 답."""
    asked = request_id(
        run_id=target["run_id"],
        normalized_ref=target["normalized_ref"],
        evaluation_id=target["evaluation_id"],
        sha256=target["sha256"],
        basis_sha256=target["basis_sha256"],
        review_round=0,
    )
    return {
        "stage": "H00",
        "target": asked,
        "decision": decision,
        "answered_by": "u1",
        "role": "ADMIN",
        "answered_at": "2026-12-27T00:00:00+00:00",
        "feedback": "이유",
    }


def test_approval_of_another_basis_is_not_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    """지금 근거와 대상이 맞아도, 승인할 때 본 근거가 다르면 저장하지 않는다."""
    monkeypatch.setattr(adoption_node, "connect", lambda: pytest.fail("저장하면 안 된다"))
    evidence = normal()
    seen = adoption_node._target("run-1", evidence.current, replace(evidence, comparison=None))
    target = adoption_node._target("run-1", evidence.current, evidence)
    target["approval"] = answered(seen, "approve")
    with pytest.raises(RetryableError):
        AdoptionNode(lambda run_id, ref: evidence).save(target)


@pytest.mark.parametrize("decision", [None, "approve", "reject"])
def test_unknown_commit_can_be_retried(
    decision: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def lost() -> Any:
        raise ManualRequiredError("DB에 저장됐는지 알 수 없습니다.")

    evidence = normal()
    target = adoption_node._target("run-1", evidence.current, evidence)
    if decision:
        target["approval"] = answered(target, decision)
    monkeypatch.setattr(adoption_node, "connect", lost)
    with pytest.raises(RetryableError):
        AdoptionNode(lambda run_id, ref: evidence).save(target)


def test_basis_follows_the_document() -> None:
    """graph-design.md의 표대로 계산한 값과 같고, 읽은 순서와 시간대 표기는 상관없다."""
    evidence = normal()
    first = {"document_id": "TIL-DOC-001", "version": 1, "sha256": FILE}
    sources = [{"upload_id": f"upload-{n}", "file_number": n, "sha256": "b" * 64} for n in (1, 2)]
    comparison = {"comparison_id": "cmp-1", "rule_version": "v1", "comparison_passed": True}
    decided = {"sharing": "ALLOWED", "sharing_decided_at": "2026-12-25T00:00:00+00:00"}
    value: dict[str, Any] = {
        "comparison": comparison | first | {"sources": sources},
        "first": first,
        "sources": [source | decided for source in sources],
        "previous_evaluation_id": None,
    }

    def digest() -> str:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return sha256(text.encode()).hexdigest()

    assert basis_sha256(evidence) == digest()
    utc = [
        row.model_copy(update={"sharing_decided_at": "2026-12-25T00:00:00Z"})
        for row in evidence.sources
    ]
    turned = replace(
        evidence,
        sources=tuple(reversed(utc)),
        comparison=compared("TIL-DOC-001", sources=SOURCES[::-1]),
    )
    assert basis_sha256(turned) == digest()
    value["comparison"] = None
    assert basis_sha256(replace(evidence, comparison=None)) == digest()
    previous = PreviousTil(evaluation_id="ev-0", release="CLEAR")
    value["previous_evaluation_id"] = "ev-0"
    assert basis_sha256(replace(evidence, comparison=None, previous=previous)) == digest()


def _cross_run_v2(
    document_id: str,
    *,
    previous_run_id: str | None = "run-0",
    previous_release: Literal["CLEAR", "BLOCK"] = "CLEAR",
    earlier_clear: bool = True,
    comparison: OriginalComparison | None = None,
) -> Evidence:
    base = normal(document_id)
    key = f"{document_id}@2"
    return replace(
        base,
        assessment=assess(key, run_id="run-1"),
        current=stored(document_id, 2),
        written_refs=(key, f"{key}#1"),
        previous=PreviousTil(
            evaluation_id="ev-0",
            release=previous_release,
            run_id=previous_run_id,
        ),
        revision=None,
        earlier_clear=earlier_clear,
        comparison=comparison,
    )


@needs_db
@pytest.mark.parametrize("with_comparison", [False, True])
def test_cross_run_v2_asks_admin_even_with_passing_comparison(
    doc: Til, with_comparison: bool
) -> None:
    doc.ref = DocumentRef(document_id=doc.ref.document_id, version=2)
    comparison = compared(doc.ref.document_id, passed=True) if with_comparison else None
    doc.now = _cross_run_v2(doc.ref.document_id, comparison=comparison)

    run = doc.run().start()
    assert (run.status, run.waiting["stage"], run.state["til_adoption"]) == ("HELD", "H00", "ASK")
    assert (
        run.waiting["reason"]
        == "새 실행에서 다시 정제한 판본이라 관리자가 원문과 대조해 확인해야 합니다."
    )
    assert doc.saved() == []

    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED" and run.calls.count("P04") == 1
    (record,) = doc.saved()
    assert (record.actor, record.decision, record.version) == ("ADMIN", "APPROVED", 2)


@pytest.mark.parametrize(
    ("previous_run_id", "previous_release", "earlier_clear"),
    [
        ("run-0", "BLOCK", True),
        ("run-0", "CLEAR", False),
        ("run-1", "CLEAR", True),
        (None, "CLEAR", True),
    ],
    ids=["이전 판 공유 금지", "초기 판본 공유 미확인", "같은 실행 revision 없음", "이전 실행 불명"],
)
def test_invalid_cross_run_or_same_run_v2_without_revision_blocks(
    previous_run_id: str | None,
    previous_release: Literal["CLEAR", "BLOCK"],
    earlier_clear: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(adoption_node, "connect", lambda: pytest.fail("DB를 읽으면 안 된다"))
    evidence = _cross_run_v2(
        "TIL-DOC-001",
        previous_run_id=previous_run_id,
        previous_release=previous_release,
        earlier_clear=earlier_clear,
    )
    node = AdoptionNode(lambda run_id, ref: evidence)
    found = node.check(state(evidence))
    assert found["result"] == "BLOCK" and found["reason"]

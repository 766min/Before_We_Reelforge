from dataclasses import replace
from typing import Any

import pytest
from pydantic import ValidationError

from reelforge.contracts.adoption import OriginalComparison, TilAdoption
from reelforge.contracts.documents import StoredTil
from reelforge.evaluation import EvaluationEvent, EvaluationFindings, Evidence, TilIdentity, til

SOURCE = dict(upload_id="upload", file_number=1, sha256="b" * 64)
FILE = StoredTil(document_id="TIL-DOC-001", version=1, drive_file_id="file", sha256="a" * 64)
DATA: dict[str, Any] = dict(
    adoption_id="id",
    run_id="run",
    document_id=FILE.document_id,
    version=1,
    sha256=FILE.sha256,
    sources=(SOURCE,),
    evaluation_id="ev",
    actor="SYSTEM",
    decision="APPROVED",
    comparison_id="cmp",
    rule_version="v1",
    comparison_passed=True,
    decided_at="2026-12-25T00:00:00Z",
)
COMPARISON = OriginalComparison.model_validate(
    {key: DATA[key] for key in OriginalComparison.model_fields}
)
TARGET = TilIdentity("run", FILE.key, "rubric")
EVENT = EvaluationEvent(TARGET, "ev", "judge")
READY = til.Assessment(
    EvaluationFindings(EVENT, (Evidence(TARGET, "E1", "source"),)),
    "draft",
    "question",
    "conditions",
    (til.Claim("fact", "DOCUMENT", "SUPPORTED", ("E1",)),),
    True,
    True,
)


def test_first_version_and_retry() -> None:
    record = TilAdoption.model_validate(DATA)
    assert record.matches(
        READY, FILE, evaluated_sha256=FILE.sha256, first=FILE, comparison=COMPARISON
    )
    retry = TilAdoption.model_validate(
        DATA | {"adoption_id": "retry", "decided_at": "2026-12-25T00:01:00Z"}
    )
    assert record.system_key == retry.system_key
    assert (
        record.system_key != TilAdoption.model_validate(DATA | {"evaluation_id": "new"}).system_key
    )


@pytest.mark.parametrize(
    "change",
    [
        {"comparison_passed": False},
        {"comparison_passed": None, "comparison_id": None, "rule_version": None},
        {"comparison_id": None},
        {"rule_version": None},
        {"decided_by": "fake"},
        {"actor": "ADMIN"},
        {"decision": "REJECTED", "reason": "missing"},
        {"sources": ()},
        {"sources": (SOURCE, SOURCE)},
        {"actor": "ADMIN", "decided_by": "admin", "decision": "REJECTED"},
    ],
)
def test_invalid_adoption(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        TilAdoption.model_validate(DATA | change)


@pytest.mark.parametrize(
    "actor",
    [
        {},
        {
            "actor": "ADMIN",
            "decided_by": "admin",
            "comparison_id": None,
            "rule_version": None,
            "comparison_passed": None,
        },
    ],
)
def test_mandatory_checks(actor: dict[str, Any]) -> None:
    record = TilAdoption.model_validate(DATA | actor)
    evidence: dict[str, Any] = dict(
        evaluated_sha256=FILE.sha256, first=FILE, comparison=None if actor else COMPARISON
    )
    assert record.matches(READY, FILE, **evidence)
    assert not record.matches(
        READY, FILE, evaluated_sha256="f" * 64, first=FILE, comparison=None if actor else COMPARISON
    )
    assert not record.matches(replace(READY, sharing_allowed=False), FILE, **evidence)
    assert not record.matches(replace(READY, answers_one_question=False), FILE, **evidence)
    assert not record.matches(
        READY, StoredTil.model_validate(FILE.model_dump() | {"sha256": "c" * 64}), **evidence
    )
    assert not TilAdoption.model_validate(DATA | actor | {"evaluation_id": "other"}).matches(
        READY, FILE, **evidence
    )


def test_modified_file_and_adoption_cannot_replace_evaluated_hash() -> None:
    changed = StoredTil.model_validate(FILE.model_dump() | {"sha256": "c" * 64})
    record = TilAdoption.model_validate(DATA | {"sha256": changed.sha256})
    changed_comparison = OriginalComparison.model_validate(
        COMPARISON.model_dump() | {"sha256": changed.sha256}
    )
    assert not record.matches(
        READY, changed, evaluated_sha256=FILE.sha256, first=changed, comparison=changed_comparison
    )
    assert not record.matches(
        READY, FILE, evaluated_sha256=FILE.sha256, first=FILE, comparison=COMPARISON
    )


@pytest.mark.parametrize(
    "change",
    [
        {"sources": (SOURCE | {"sha256": "c" * 64},)},
        {"version": 2},
        {"sha256": "c" * 64},
        {"comparison_id": "other"},
        {"rule_version": "other"},
        {"comparison_passed": False},
        {"document_id": "TIL-OTHER-002"},
    ],
)
def test_cannot_reuse_unrelated_comparison(change: dict[str, Any]) -> None:
    other = OriginalComparison.model_validate(COMPARISON.model_dump() | change)
    assert not TilAdoption.model_validate(DATA).matches(
        READY, FILE, evaluated_sha256=FILE.sha256, first=FILE, comparison=other
    )


def test_later_version_still_compares_against_first_draft() -> None:
    current = StoredTil.model_validate(FILE.model_dump() | {"version": 2, "sha256": "d" * 64})
    record = TilAdoption.model_validate(
        DATA | {"version": 2, "sha256": current.sha256, "evaluation_id": "ev2"}
    )
    target = TilIdentity("run", current.key, "rubric")
    event = EvaluationEvent(target, "ev2", "judge")
    assessment = replace(
        READY, record=EvaluationFindings(event, (Evidence(target, "E1", "source"),))
    )
    assert record.matches(
        assessment, current, evaluated_sha256=current.sha256, first=FILE, comparison=COMPARISON
    )
    assert not record.matches(
        assessment, current, evaluated_sha256=current.sha256, first=FILE, comparison=None
    )
    assert not record.matches(
        assessment, current, evaluated_sha256=current.sha256, first=current, comparison=COMPARISON
    )

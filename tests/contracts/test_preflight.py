from typing import Any

import pytest
from pydantic import ValidationError

from reelforge.contracts.preflight import TransmissionCheck

CHECK = dict(
    target_id="A",
    version=2,
    purpose="EVALUATE_STORYBOARD",
    service="ai",
    project="pilot",
    checked_at="2026-12-25T12:00:00+09:00",
    allowed_fields=("scenes",),
    sharing_ok=True,
    fields_ok=True,
    redaction_ok=True,
)


@pytest.mark.parametrize(
    "purpose",
    [
        "REFINE_TIL",
        "EVALUATE_TIL",
        "GENERATE_STORYBOARD",
        "EVALUATE_STORYBOARD",
        "REVISE_STORYBOARD",
        "LANGFUSE",
    ],
)
def test_separate_checks(purpose: str) -> None:
    data: dict[str, Any] = CHECK | {"purpose": purpose, "allowed_fields": ("model",)}
    if purpose == "REFINE_TIL":
        del data["target_id"], data["version"]
        data["source"] = dict(
            source_namespace="upload", source_id="S01", revision="r2", location="L1"
        )
    if purpose in ("EVALUATE_TIL", "GENERATE_STORYBOARD"):
        data["target_id"] = "TIL-DOC-001"
    record = TransmissionCheck.model_validate(data)
    assert record.allowed and record.reason is None
    assert not TransmissionCheck.model_validate(data | {"allowed_fields": ()}).allowed


@pytest.mark.parametrize("key", ["sharing_ok", "fields_ok", "redaction_ok"])
@pytest.mark.parametrize("value", [None, False])
def test_unconfirmed(key: str, value: bool | None) -> None:
    result = TransmissionCheck.model_validate(CHECK | {key: value})
    assert not result.allowed and result.reason


@pytest.mark.parametrize(
    "change", [{"body": "SECRET"}, {"allowed": True}, {"sharing_ok": 1}, {"purpose": "other"}]
)
def test_reject_input(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        TransmissionCheck.model_validate(CHECK | change)


def test_no_body_in_trace() -> None:
    trace = TransmissionCheck.model_validate(CHECK | {"purpose": "LANGFUSE"})
    assert not trace.allowed
    assert TransmissionCheck.model_validate(CHECK).allowed


def test_source_revision_and_missing_policy() -> None:
    data = {
        k: v
        for k, v in CHECK.items()
        if k not in {"target_id", "version", "fields_ok", "allowed_fields"}
    }
    source = dict(source_namespace="upload", source_id="S01", revision="r2", location="L1")
    check = TransmissionCheck.model_validate(data | {"purpose": "REFINE_TIL", "source": source})
    assert not check.allowed
    assert check.source and check.source.revision == "r2"
    with pytest.raises(ValidationError):
        TransmissionCheck.model_validate(CHECK | {"source": source})


def test_check_actual_scope_does_not_record_payload() -> None:
    from reelforge.contracts.preflight import check_fields

    assert check_fields(("scenes",), {"scenes"}) is True
    assert check_fields(("scenes",), {"scenes", "secret"}) is False
    assert check_fields((), {"scenes"}) is False
    assert check_fields(("scenes",), set()) is False


@pytest.mark.parametrize("purpose", ["EVALUATE_TIL", "GENERATE_STORYBOARD"])
def test_til_target_must_name_a_document(purpose: str) -> None:
    with pytest.raises(ValidationError):
        TransmissionCheck.model_validate(CHECK | {"purpose": purpose, "target_id": "A"})

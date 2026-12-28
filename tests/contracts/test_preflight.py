from typing import Any

import pytest
from pydantic import ValidationError

from reelforge.contracts.preflight import TransmissionCheck, check_trace_fields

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
        "SYNTHESIZE_VOICE",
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


def test_refinement_requires_every_input_exactly_once() -> None:
    from reelforge.contracts.documents import SourceRef
    from reelforge.contracts.preflight import RefinementBatch

    a = SourceRef(source_namespace="upload", source_id="S01", revision="r1", location="L1")
    b = SourceRef(source_namespace="upload", source_id="S02", revision="r1", location="L2")
    data = CHECK | dict(target_id=None, version=None, purpose="REFINE_TIL", source=b)
    first = TransmissionCheck.model_validate(data | {"source": a})
    second = TransmissionCheck.model_validate(data)

    def allowed(*checks: TransmissionCheck) -> bool:
        return RefinementBatch(sources=(a, b), service="ai", project="pilot", checks=checks).allowed

    assert allowed(second, first)
    assert not allowed(first)
    assert not allowed(first, first)
    assert not allowed(first, second, second)
    assert not allowed()
    for change in (
        {"sharing_ok": None},
        {"sharing_ok": False},
        {"project": "other"},
        {"service": "other"},
        {"source": b.model_copy(update={"revision": "r2"})},
        {"purpose": "LANGFUSE", "allowed_fields": ("model",)},
    ):
        assert not allowed(first, TransmissionCheck.model_validate(data | change))
    for inputs in ((), (a, a)):
        assert not RefinementBatch(
            sources=inputs, service="ai", project="pilot", checks=(first,)
        ).allowed


def test_trace_fields_match_recorder_without_permitting_payloads() -> None:
    fields = ("step", "model", "tokens", "duration", "error_type", "tier", "environment")
    trace = CHECK | {"purpose": "LANGFUSE", "allowed_fields": fields}
    record = TransmissionCheck.model_validate(trace)
    assert not record.allowed
    assert record.reason == "TRACE_VALUES_UNVERIFIED"
    assert record.allows_trace(
        set(fields), tier="SOL", environment="dev", approved_environments=frozenset({"dev"})
    )
    assert not record.allows_trace({"tier"}, tier="UNKNOWN")
    assert not record.allows_trace({"environment"}, environment="dev")
    assert not record.allows_trace(
        {"environment"}, environment="other", approved_environments=frozenset({"dev"})
    )
    assert not record.allows_trace({"step", "input"})
    assert not TransmissionCheck.model_validate(CHECK).allows_trace({"step"})
    for extra in ("APP_ENV", "input", "output", "prompt", "error_message", "metadata"):
        denied = TransmissionCheck.model_validate(trace | {"allowed_fields": (*fields, extra)})
        assert denied.reason == "TRACE_FIELD_DENIED"
    for flag in ("sharing_ok", "fields_ok", "redaction_ok"):
        unchecked = TransmissionCheck.model_validate(trace | {flag: None})
        assert not unchecked.allowed
        assert not unchecked.allows_trace({"tier"}, tier="SOL")


@pytest.mark.parametrize("tier", ["LUNA", "SOL", "TERA"])
def test_trace_metadata_uses_approved_values_only(tier: str) -> None:
    fields = ("step", "tier", "environment")
    assert check_trace_fields(
        fields, set(fields), tier=tier, environment="dev", approved_environments=frozenset({"dev"})
    )
    assert check_trace_fields(fields, {"step", "tier"}, tier=tier)
    assert check_trace_fields(("step",), {"step"})


@pytest.mark.parametrize(
    "actual,tier,environment",
    [
        ({"tier"}, "SECRET", None),
        ({"tier"}, None, None),
        ({"step"}, "SOL", None),
        ({"environment"}, None, "other"),
        ({"environment"}, None, ""),
        ({"environment"}, None, None),
        ({"step"}, None, "dev"),
        ({"step", "body"}, None, None),
        ({"tokens"}, None, None),
        (set(), None, None),
    ],
)
def test_trace_metadata_cannot_bypass_scope(
    actual: set[str], tier: str | None, environment: str | None
) -> None:
    assert not check_trace_fields(
        ("step", "tier", "environment"),
        actual,
        tier=tier,
        environment=environment,
        approved_environments=frozenset({"dev"}),
    )


def test_trace_environment_needs_policy() -> None:
    assert not check_trace_fields(("environment",), {"environment"}, environment="dev")
    assert not check_trace_fields(("body",), {"body"})

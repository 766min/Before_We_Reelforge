from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock

import pytest

from reelforge.contracts.adoption import AdoptionSource
from reelforge.contracts.documents import SourceRef, StoredTil
from reelforge.contracts.preflight import TransmissionCheck
from reelforge.original_comparison import (
    Clearance,
    InputSet,
    Original,
    Request,
    Verdict,
    compare_originals,
)

FACT = "The probe returned 200."
CONDITION = "Only on port 80."
GOOD = FACT + "\n" + CONDITION


def digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def sample(text: str = GOOD) -> InputSet:
    originals = tuple(
        Original(
            SourceRef(source_namespace="lesson", source_id=f"S0{i}", revision="r1", location="lab"),
            AdoptionSource(upload_id="upload", file_number=i, sha256=digest(body)),
            body,
        )
        for i, body in enumerate((FACT, CONDITION), 1)
    )
    first = StoredTil(
        document_id="TIL-LAB-001", version=1, drive_file_id="file", sha256=digest(text)
    )
    return InputSet(
        tuple((o.ref, o.source) for o in originals), originals, first, text, "fake", "lab"
    )


def checks(data: InputSet) -> tuple[TransmissionCheck, ...]:
    def check(ref: SourceRef | None) -> TransmissionCheck:
        return TransmissionCheck(
            source=ref,
            target_id=None if ref else data.first.document_id,
            version=None if ref else data.first.version,
            purpose="REFINE_TIL" if ref else "EVALUATE_TIL",
            service="fake",
            project="lab",
            checked_at="2026-12-25T09:00:00Z",
            allowed_fields=("originals" if ref else "first", "comparison_id", "rule_version"),
            sharing_ok=True,
            fields_ok=True,
            redaction_ok=True,
        )

    return (*(check(o.ref) for o in data.originals), check(None))


def approve(data: InputSet, request: Request) -> Clearance:
    return Clearance(request.comparison_id, checks(data))


def fake(request: Request) -> Verdict:
    assert request.originals == (FACT, CONDITION)
    return Verdict(
        request.comparison_id,
        request.rule_version,
        {GOOD: "preserved", FACT: "omission", GOOD + " Always.": "error"}.get(
            request.first, "unknown"
        ),
        (1, 1),
        1,
    )


@pytest.mark.parametrize(
    ("text", "passed"), [(GOOD, True), (FACT, False), (GOOD + " Always.", False), ("?", None)]
)
def test_comparison(text: str, passed: bool | None) -> None:
    data = sample(text)
    result = compare_originals(data, approve, fake)
    assert result is not None
    assert result.comparison.comparison_passed is passed
    assert result.comparison.sources == tuple(o.source for o in data.originals)
    assert result.comparison.key == data.first.key
    assert result.comparison.sha256 == digest(text)
    assert result.verdict.comparison_id == result.comparison.comparison_id
    assert FACT not in repr(result) + repr(data)


def test_no_send() -> None:
    data = sample()
    a, b = data.originals
    ai = Mock()
    for bad in (
        replace(data, originals=(a,)),
        replace(data, originals=(a, a)),
        replace(data, originals=(a, replace(b, body=FACT))),
        replace(data, originals=(a, replace(b, ref=a.ref))),
        replace(data, first_body=FACT),
    ):
        assert compare_originals(bad, approve, ai) is None

    def denied(rows: tuple[TransmissionCheck, ...]) -> None:
        assert compare_originals(data, lambda d, r: Clearance(r.comparison_id, rows), ai) is None

    allowed = checks(data)
    denied((*allowed[:-1], allowed[-1].model_copy(update={"version": 2})))
    for items in (allowed[:-1], allowed[1:], (allowed[0], allowed[0], allowed[2])):
        denied(items)
    for index in range(3):
        for change in (
            {"sharing_ok": None},
            {"sharing_ok": False},
            {"redaction_ok": False},
            {"allowed_fields": ("other",)},
            {"service": "elsewhere"},
        ):
            items_list = list(allowed)
            items_list[index] = allowed[index].model_copy(update=change)
            denied(tuple(items_list))
    stale = Clearance("old", allowed)
    assert compare_originals(data, Mock(return_value=stale), ai) is None
    ai.assert_not_called()


def test_replay_and_failure() -> None:
    data = sample()
    old = compare_originals(data, approve, fake)
    assert old
    for other in (data, sample(FACT)):
        assert compare_originals(other, approve, Mock(return_value=old.verdict)) is None
    for value in (None, True, "pass"):
        assert compare_originals(data, approve, Mock(return_value=value)) is None
    assert compare_originals(data, approve, Mock(side_effect=TimeoutError(FACT))) is None
    for update in (
        {"rule_version": "old"},
        {"source_lines": (1,)},
        {"first_line": 99},
        {"finding": "yes"},
    ):

        def invalid(request: Request, change: Mapping[str, object] = update) -> Verdict:
            return replace(fake(request), **change)  # type: ignore[arg-type]

        assert compare_originals(data, approve, invalid) is None


@pytest.mark.parametrize(
    ("text", "version"), [(GOOD, 1), (GOOD, 2), (FACT, 1), (GOOD + " Always.", 1), ("?", 1)]
)
def test_adoption_branch(text: str, version: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_adoption_node import assess, normal  # type: ignore[import-not-found]

    from adapters import adoptions
    from reelforge import adoption_node as node

    data = sample(text)
    # A lower version can still be RESERVED when this one is first STORED.
    data = replace(data, first=data.first.model_copy(update={"version": version}))
    result = compare_originals(data, approve, fake)
    assert result
    assert result.comparison.version == version
    ref = data.first
    evidence = replace(
        normal(ref.document_id),
        assessment=assess(ref.key),
        written_refs=(ref.key, ref.fact(1), ref.fact(2)),
        current=ref,
        first=ref,
        evaluated_sha256=ref.sha256,
        sources=tuple(
            node.SharedSource(source=o.source, sharing="ALLOWED") for o in data.originals
        ),
        comparison=result.comparison,
    )
    monkeypatch.setattr(node, "_db", lambda: nullcontext(None))
    monkeypatch.setattr(adoptions, "history", lambda conn, ref: [])
    assert not node._blocked("run-1", ref, evidence)
    target = node._target("run-1", ref, evidence)
    assert bool(node._question(target, ref, evidence)) == (text != GOOD)
    if text == GOOD:
        record = node._record(target, ref)
        assert record.actor == "SYSTEM"
        assert record.matches(
            evidence.assessment,
            ref,
            evaluated_sha256=ref.sha256,
            first=ref,
            comparison=result.comparison,
        )
    wrong = result.comparison.model_copy(update={"sha256": "0" * 64})
    assert node._blocked("run-1", ref, replace(evidence, comparison=wrong))

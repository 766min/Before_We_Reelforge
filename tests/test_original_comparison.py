from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import Mock

import pytest

from reelforge.contracts.adoption import AdoptionSource
from reelforge.contracts.documents import SourceRef, StoredTil
from reelforge.original_comparison import (
    Clearance,
    ComparisonCheck,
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


def shared_now(file: AdoptionSource | StoredTil) -> bool:
    return True


def checks(data: InputSet, request: Request) -> tuple[ComparisonCheck, ...]:
    def check(ref: SourceRef | None, file: AdoptionSource | StoredTil) -> ComparisonCheck:
        return ComparisonCheck(
            comparison_id=request.comparison_id,
            file=file,
            source=ref,
            target_id=None if ref else data.first.document_id,
            version=None if ref else data.first.version,
            purpose="REFINE_TIL" if ref else "EVALUATE_TIL",
            service="fake",
            project="lab",
            checked_at=datetime.now(UTC).isoformat(),
            allowed_fields=("originals" if ref else "first", "comparison_id", "rule_version"),
            sharing_ok=True,
            fields_ok=True,
            redaction_ok=True,
        )

    return (*(check(o.ref, o.source) for o in data.originals), check(None, data.first))


def approve(data: InputSet, request: Request) -> Clearance:
    return Clearance(request.comparison_id, checks(data, request))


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
    result = compare_originals(data, shared_now, approve, fake)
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
        assert compare_originals(bad, shared_now, approve, ai) is None

    def denied(index: int, change: dict[str, object]) -> None:
        def inspect(snapshot: InputSet, request: Request) -> Clearance:
            rows = list(checks(snapshot, request))
            rows[index] = rows[index].model_copy(update=change)
            return Clearance(request.comparison_id, tuple(rows))

        assert compare_originals(data, shared_now, inspect, ai) is None

    denied(-1, {"version": 2})
    denied(-1, {"file": sample(FACT).first})
    denied(0, {"file": a.source.model_copy(update={"sha256": digest("different")})})
    denied(0, {"file": b.source})
    for index in range(3):
        for change in (
            {"sharing_ok": None},
            {"sharing_ok": False},
            {"redaction_ok": False},
            {"allowed_fields": ("other",)},
            {"service": "elsewhere"},
            {"checked_at": "2020-01-01T00:00:00Z"},
            {"checked_at": "2099-01-01T00:00:00Z"},
            {"comparison_id": "old"},
        ):
            denied(index, dict(change))
    for indices in ((0, 1), (1, 2), (0, 0, 2)):

        def partial_checks(
            snapshot: InputSet, request: Request, selected: tuple[int, ...] = indices
        ) -> Clearance:
            rows = checks(snapshot, request)
            return Clearance(request.comparison_id, tuple(rows[i] for i in selected))

        assert compare_originals(data, shared_now, partial_checks, ai) is None
    assert (
        compare_originals(data, shared_now, lambda d, r: Clearance("old", checks(d, r)), ai) is None
    )
    ai.assert_not_called()


def test_replay_and_failure() -> None:
    data = sample()
    old = compare_originals(data, shared_now, approve, fake)
    assert old
    for other in (data, sample(FACT)):
        assert compare_originals(other, shared_now, approve, Mock(return_value=old.verdict)) is None
    for value in (None, True, "pass"):
        assert compare_originals(data, shared_now, approve, Mock(return_value=value)) is None
    assert (
        compare_originals(data, shared_now, approve, Mock(side_effect=TimeoutError(FACT))) is None
    )
    for update in (
        {"rule_version": "old"},
        {"source_lines": (1,)},
        {"first_line": 99},
        {"finding": "yes"},
    ):

        def invalid(request: Request, change: Mapping[str, object] = update) -> Verdict:
            return replace(fake(request), **change)  # type: ignore[arg-type]

        assert compare_originals(data, shared_now, approve, invalid) is None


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
    result = compare_originals(data, shared_now, approve, fake)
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


@pytest.mark.parametrize("scenario", ["rewrap", "original", "first", "revoked"])
def test_cached_permission_never_sends(scenario: str) -> None:
    data = sample()
    cached: list[Clearance] = []
    shared = True

    def remember(snapshot: InputSet, request: Request) -> Clearance:
        if not cached:
            assert shared
            cached.append(approve(snapshot, request))
        return replace(cached[0], comparison_id=request.comparison_id)

    def current(file: AdoptionSource | StoredTil) -> bool:
        return shared or file != data.originals[0].source

    assert compare_originals(data, current, remember, fake)
    if scenario == "first":
        data = sample(FACT)
    elif scenario == "original":
        a, b = data.originals
        changed = replace(
            a, body="Private", source=a.source.model_copy(update={"sha256": digest("Private")})
        )
        data = replace(
            data,
            originals=(changed, b),
            manifest=((changed.ref, changed.source), (b.ref, b.source)),
        )
    elif scenario == "revoked":
        shared = False
    judge = Mock(return_value=None)
    assert compare_originals(data, current, remember, judge) is None
    if scenario == "revoked":
        # Even a freshly issued allow must lose to the current permission.
        assert compare_originals(data, current, approve, judge) is None
    judge.assert_not_called()

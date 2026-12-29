"""Compare the complete upload manifest with the first UTF-8 TIL.

The caller supplies the authoritative manifest and lowest STORED version independently of
the loaded bodies. Preflight must inspect this exact snapshot immediately before
each call. The judge receives only the approved bodies and correlation fields.
No result means manual review, never permission to adopt.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Self
from uuid import uuid4

from reelforge.contracts.adoption import AdoptionSource, OriginalComparison
from reelforge.contracts.base import Identifier
from reelforge.contracts.documents import SourceRef, StoredTil
from reelforge.contracts.preflight import RefinementBatch, TransmissionCheck, check_fields

RULE = "original-v1"
_PASS_BY_FINDING = {"preserved": True, "omission": False, "error": False, "unknown": None}
_INVALID_ROW = "Invalid original comparison row"


@dataclass(frozen=True)
class Original:
    ref: SourceRef
    source: AdoptionSource
    body: str = field(repr=False)


@dataclass(frozen=True)
class InputSet:
    manifest: tuple[tuple[SourceRef, AdoptionSource], ...]
    originals: tuple[Original, ...]
    first: StoredTil
    first_body: str = field(repr=False)
    service: str
    project: str


@dataclass(frozen=True)
class Request:
    """Report any missing fact/condition or new error. Abstain if unsure."""

    comparison_id: str
    rule_version: str
    originals: tuple[str, ...] = field(repr=False)
    first: str = field(repr=False)


class ComparisonCheck(TransmissionCheck):
    """A fresh local decision for one file, including its exact digest."""

    comparison_id: Identifier
    file: AdoptionSource | StoredTil


@dataclass(frozen=True)
class Clearance:
    comparison_id: str
    checks: tuple[ComparisonCheck, ...]


@dataclass(frozen=True)
class Verdict:
    """One nonblank line per original in request order and one in the first TIL."""

    comparison_id: str
    rule_version: str
    finding: str
    source_lines: tuple[int, ...]
    first_line: int


@dataclass(frozen=True)
class Result:
    comparison: OriginalComparison
    verdict: Verdict
    refs: tuple[SourceRef, ...]

    def to_row(self) -> dict[str, object]:
        """Build storage values for this proof, including the ordered citations."""
        comparison, verdict = self.comparison, self.verdict
        if (verdict.comparison_id, verdict.rule_version) != (
            comparison.comparison_id,
            comparison.rule_version,
        ):
            raise ValueError(_INVALID_ROW)
        row = {
            **comparison.model_dump(mode="json"),
            "finding": verdict.finding,
            "source_refs": [ref.model_dump(mode="json") for ref in self.refs],
            "source_lines": list(verdict.source_lines),
            "first_line": verdict.first_line,
        }
        self.from_row(row)
        return row

    @classmethod
    def from_row(cls, row: object) -> Self:
        """Validate stored values before exposing comparison evidence to ADOPT."""
        if not isinstance(row, Mapping):
            raise ValueError(_INVALID_ROW)
        try:
            fields = dict(row)
            finding = fields.pop("finding")
            source_rows = fields.pop("sources")
            ref_rows = fields.pop("source_refs")
            source_lines = fields.pop("source_lines")
            first_line = fields.pop("first_line")
            if (
                not isinstance(finding, str)
                or finding not in _PASS_BY_FINDING
                or not isinstance(source_rows, list)
                or not all(isinstance(source, dict) for source in source_rows)
                or not isinstance(ref_rows, list)
                or not all(isinstance(ref, dict) for ref in ref_rows)
                or not isinstance(source_lines, list)
                or not all(type(line) is int and line >= 1 for line in source_lines)
                or type(first_line) is not int
                or first_line < 1
            ):
                raise ValueError

            comparison = OriginalComparison.model_validate(
                {**fields, "sources": tuple(source_rows)}
            )
            refs = tuple(SourceRef.model_validate(ref) for ref in ref_rows)
            sources = comparison.sources
            if (
                comparison.rule_version != RULE
                or comparison.comparison_passed is not _PASS_BY_FINDING[finding]
                or len(sources) != len(refs)
                or len(sources) != len(source_lines)
                or len(set(refs)) != len(refs)
                or len({(source.upload_id, source.file_number) for source in sources})
                != len(sources)
            ):
                raise ValueError
        except (KeyError, ValueError):
            raise ValueError(_INVALID_ROW) from None

        verdict = Verdict(
            comparison.comparison_id,
            comparison.rule_version,
            finding,
            tuple(source_lines),
            first_line,
        )
        return cls(comparison, verdict, refs)


def _matches(body: str, expected: str) -> bool:
    return bool(body.strip()) and sha256(body.encode()).hexdigest() == expected


def _verified(data: InputSet) -> bool:
    actual = tuple((o.ref, o.source) for o in data.originals)
    return (
        _matches(data.first_body, data.first.sha256)
        and bool(actual)
        and len(actual) == len(data.manifest)
        and set(actual) == set(data.manifest)
        and len({ref for ref, _ in actual}) == len(actual)
        and len({(s.upload_id, s.file_number) for _, s in actual}) == len(actual)
        and all(_matches(o.body, o.source.sha256) for o in data.originals)
    )


def _allowed(data: InputSet, clearance: Clearance, started: datetime) -> bool:
    checks = clearance.checks
    if len(checks) != len(data.originals) + 1:
        return False
    finished = datetime.now(UTC)
    if any(
        c.comparison_id != clearance.comparison_id
        or not started <= datetime.fromisoformat(c.checked_at) <= finished
        for c in checks
    ):
        return False
    if {(c.source, c.file) for c in checks[:-1]} != set(data.manifest):
        return False
    first = checks[-1]
    batch = RefinementBatch(
        sources=tuple(o.ref for o in data.originals),
        service=data.service,
        project=data.project,
        checks=checks[:-1],
    )
    return (
        batch.allowed
        and first.file == data.first
        and first.allowed
        and first.purpose == "EVALUATE_TIL"
        and first.target_id == data.first.document_id
        and first.version == data.first.version
        and first.service == data.service
        and first.project == data.project
        and all(
            check_fields(
                c.allowed_fields,
                {"originals" if c.source else "first", "comparison_id", "rule_version"},
            )
            for c in checks
        )
    )


def _cited(body: str, number: int) -> bool:
    lines = body.splitlines()
    return type(number) is int and 1 <= number <= len(lines) and bool(lines[number - 1].strip())


def compare_originals(
    data: InputSet,
    read_sharing: Callable[[AdoptionSource | StoredTil], bool | None],
    preflight: Callable[[InputSet, Request], Clearance],
    judge: Callable[[Request], Verdict | None],
) -> Result | None:
    """Trust the caller to read live permissions and run preflight on these bytes.

    Never stamp cached checks with a new time or ID. These local consistency
    checks cannot authenticate a dishonest adapter or prevent a concurrent
    revocation after the final read. The judge must use the checked destination.
    """
    try:
        if not _verified(data):
            return None
        request = Request(uuid4().hex, RULE, tuple(o.body for o in data.originals), data.first_body)
        started = datetime.now(UTC)
        clearance = preflight(data, request)
        if clearance.comparison_id != request.comparison_id or not _allowed(
            data, clearance, started
        ):
            return None
        if not all(read_sharing(c.file) is True for c in clearance.checks):
            return None
        reply = judge(request)
        if (
            type(reply) is not Verdict
            or reply.comparison_id != request.comparison_id
            or reply.rule_version != RULE
            or type(reply.source_lines) is not tuple
            or not _cited(request.first, reply.first_line)
            or not all(
                _cited(body, line)
                for body, line in zip(request.originals, reply.source_lines, strict=True)
            )
        ):
            return None
        passed = _PASS_BY_FINDING[reply.finding]
        comparison = OriginalComparison(
            comparison_id=request.comparison_id,
            rule_version=RULE,
            comparison_passed=passed,
            document_id=data.first.document_id,
            version=data.first.version,
            sha256=data.first.sha256,
            sources=tuple(o.source for o in data.originals),
        )
        return Result(comparison, reply, tuple(o.ref for o in data.originals))
    except Exception:
        # Provider exceptions and invalid responses can contain private input.
        return None

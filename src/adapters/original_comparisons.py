"""원문 전체와 최초 정제본의 비교 결과를 DB에 쌓는다. 저장한 기록은 고치거나 지우지 않는다.

with connect() as conn: 안에서 부른다. 저장됐는지 모르면 connect()가 ManualRequiredError를 낸다.
같은 comparison_id로 같은 내용을 다시 저장해도 한 건만 남는다.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import Connection
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from common.exceptions import FatalError, ManualRequiredError
from reelforge.contracts.adoption import AdoptionSource, OriginalComparison
from reelforge.contracts.documents import SourceRef, StoredTil
from reelforge.original_comparison import RULE, Result, Verdict

from .resources import operation_key
from .settings import LOCK_TIMEOUT

Finding = Literal["preserved", "omission", "error", "unknown"]

_FINDING_PASSED: dict[Finding, bool | None] = {
    "preserved": True,
    "omission": False,
    "error": False,
    "unknown": None,
}

_IDENTIFIER = re.compile(r"^\S+$")

_INSERT_COLUMNS = (
    "comparison_id",
    "run_id",
    "rule_version",
    "document_id",
    "version",
    "sha256",
    "sources",
    "source_refs",
    "finding",
    "comparison_passed",
    "source_lines",
    "first_line",
    "evaluator",
)
_COLUMNS = (*_INSERT_COLUMNS, "created_at")


@dataclass(frozen=True)
class StoredComparison:
    """저장한 원문 비교 결과 한 건. created_at은 DB가 적는다."""

    comparison: OriginalComparison
    run_id: str
    finding: Finding
    refs: tuple[SourceRef, ...]
    source_lines: tuple[int, ...]
    first_line: int
    evaluator: str
    created_at: datetime


def save(
    conn: Connection[tuple[Any, ...]],
    *,
    run_id: str,
    result: Result,
    evaluator: str,
) -> StoredComparison:
    """원문 비교 결과를 저장하고 저장된 행을 돌려준다.

    같은 comparison_id가 같은 내용으로 이미 있으면 그대로 돌려주고, 다르면 FatalError를 낸다.
    Drive에 저장을 마친 최초 정제본과 업로드 기록의 원문이 맞지 않으면 ManualRequiredError를 낸다.
    """
    comparison, finding, refs, source_lines, first_line = _validate_result(
        run_id=run_id, result=result, evaluator=evaluator
    )
    conn.execute(LOCK_TIMEOUT)
    stored = conn.execute(
        "select 1 from document_versions v"
        " join external_resources r on r.external_id = v.drive_file_id"
        " where v.document_id = %s and v.version = %s and v.status = 'STORED'"
        " and v.drive_file_id is not null"
        " and not exists (select 1 from document_versions earlier"
        " where earlier.document_id = v.document_id and earlier.version < v.version"
        " and earlier.status = 'STORED')"
        " and r.operation_key = %s and r.status = 'DONE' and r.content_hash = %s for share",
        (
            comparison.document_id,
            comparison.version,
            operation_key("drive", "til_normalized", comparison.document_id, comparison.version),
            comparison.sha256,
        ),
    ).fetchone()
    if stored is None:
        raise ManualRequiredError(
            f"Drive에 저장을 마친 파일의 원문 비교가 아닙니다: {comparison.key}"
        )
    # 원문 순서가 달라도 같은 잠금 순서로 잡아 교착을 피한다. 저장할 때는 원래 쌍 순서를 유지한다
    pairs = zip(comparison.sources, refs, strict=True)
    for source, ref in sorted(pairs, key=lambda item: (item[0].upload_id, item[0].file_number)):
        found = conn.execute(
            "select 1 from uploaded_files"
            " where upload_id = %s and file_number = %s and sha256 = %s"
            " and source_namespace = %s and source_id = %s and revision = %s for share",
            (
                source.upload_id,
                source.file_number,
                source.sha256,
                ref.source_namespace,
                ref.source_id,
                ref.revision,
            ),
        ).fetchone()
        if found is None:
            raise ManualRequiredError(
                f"업로드 기록과 일치하지 않는 원문 비교입니다: {comparison.key}"
            )
    conn.execute(
        f"insert into original_comparisons ({', '.join(_INSERT_COLUMNS)})"
        f" values ({', '.join(['%s'] * len(_INSERT_COLUMNS))})"
        " on conflict (comparison_id) do nothing",
        [
            comparison.comparison_id,
            run_id,
            comparison.rule_version,
            comparison.document_id,
            comparison.version,
            comparison.sha256,
            Jsonb([source.model_dump() for source in comparison.sources]),
            Jsonb([ref.model_dump() for ref in refs]),
            finding,
            comparison.comparison_passed,
            Jsonb(list(source_lines)),
            first_line,
            evaluator,
        ],
    )
    saved = read(conn, comparison.comparison_id)
    if saved is None or not _same_content(
        saved,
        comparison=comparison,
        run_id=run_id,
        finding=finding,
        refs=refs,
        source_lines=source_lines,
        first_line=first_line,
        evaluator=evaluator,
    ):
        raise FatalError(f"같은 비교 ID가 다른 내용으로 저장돼 있습니다: {comparison.key}")
    return saved


def read(conn: Connection[tuple[Any, ...]], comparison_id: str) -> StoredComparison | None:
    """comparison_id로 저장된 원문 비교 결과를 읽는다. 형식이 깨진 행이면 FatalError다."""
    row = conn.execute(
        f"select {', '.join(_COLUMNS)} from original_comparisons where comparison_id = %s",
        (comparison_id,),
    ).fetchone()
    return _from_row(row) if row is not None else None


def latest(
    conn: Connection[tuple[Any, ...]],
    first: StoredTil,
    sources: Sequence[AdoptionSource],
    *,
    rule_version: str = RULE,
) -> OriginalComparison | None:
    """최초 정제본과 원문 집합(순서 무관)이 맞는 가장 최근 원문 비교 결과를 돌려준다.

    후보 행은 모두 형식을 검사하며, 깨진 행이 하나라도 있으면 건너뛰지 않고 FatalError를 낸다.
    """
    rows = conn.execute(
        f"select {', '.join(_COLUMNS)} from original_comparisons"
        " where document_id = %s and version = %s and sha256 = %s and rule_version = %s"
        " order by created_at desc, comparison_id desc",
        (first.document_id, first.version, first.sha256, rule_version),
    ).fetchall()
    records = [_from_row(row) for row in rows]
    wanted = set(sources)
    if not sources or len(wanted) != len(sources):
        return None
    for record in records:
        if (
            len(record.comparison.sources) == len(sources)
            and set(record.comparison.sources) == wanted
        ):
            return record.comparison
    return None


def _require_identifier(value: object, label: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise FatalError(f"{label} 형식이 맞지 않습니다.")
    return value


def _require_positive_int(value: object, label: str) -> int:
    if type(value) is not int or value < 1:
        raise FatalError(f"{label} 형식이 맞지 않습니다.")
    return value


def _require_finding(finding: object, comparison_passed: object) -> Finding:
    if not isinstance(finding, str) or finding not in _FINDING_PASSED:
        raise FatalError("원문 비교 판정 형식이 맞지 않습니다.")
    if comparison_passed is not _FINDING_PASSED[finding]:
        raise FatalError("원문 비교 판정과 통과 여부가 맞지 않습니다.")
    return finding


def _validate_pairs(
    sources: tuple[AdoptionSource, ...],
    refs: tuple[SourceRef, ...],
    source_lines: tuple[int, ...],
) -> None:
    if not sources or not (len(sources) == len(refs) == len(source_lines)):
        raise FatalError("원문 비교의 원문, 참조, 줄 번호 개수가 맞지 않습니다.")
    if len({(s.upload_id, s.file_number) for s in sources}) != len(sources):
        raise FatalError("원문 비교에 같은 원문이 중복돼 있습니다.")
    if len(set(refs)) != len(refs):
        raise FatalError("원문 비교에 같은 원문 참조가 중복돼 있습니다.")


def _validate_result(
    *,
    run_id: str,
    result: Result,
    evaluator: str,
) -> tuple[OriginalComparison, Finding, tuple[SourceRef, ...], tuple[int, ...], int]:
    _require_identifier(run_id, "실행 ID")
    _require_identifier(evaluator, "평가자")
    if (
        type(result) is not Result
        or type(result.comparison) is not OriginalComparison
        or type(result.verdict) is not Verdict
    ):
        raise FatalError("원문 비교 결과 형식이 맞지 않습니다.")
    try:
        comparison = OriginalComparison.model_validate(result.comparison.model_dump(warnings=False))
    except ValidationError:
        raise FatalError("원문 비교 결과 형식이 맞지 않습니다.") from None
    verdict = result.verdict
    if (
        comparison.comparison_id != verdict.comparison_id
        or comparison.rule_version != verdict.rule_version
    ):
        raise FatalError("원문 비교 ID나 규칙 버전이 서로 다릅니다.")
    finding = _require_finding(verdict.finding, comparison.comparison_passed)
    if type(result.refs) is not tuple or type(verdict.source_lines) is not tuple:
        raise FatalError("원문 비교 참조나 줄 번호 형식이 맞지 않습니다.")
    try:
        refs = tuple(
            SourceRef.model_validate(ref.model_dump(warnings=False))
            if type(ref) is SourceRef
            else _raise_value_error()
            for ref in result.refs
        )
    except (ValidationError, ValueError):
        raise FatalError("원문 비교 참조 형식이 맞지 않습니다.") from None
    source_lines = tuple(
        _require_positive_int(line, "원문 근거 줄 번호") for line in verdict.source_lines
    )
    first_line = _require_positive_int(verdict.first_line, "최초 정제본 근거 줄 번호")
    _validate_pairs(comparison.sources, refs, source_lines)
    return comparison, finding, refs, source_lines, first_line


def _from_row(row: tuple[Any, ...]) -> StoredComparison:
    data = dict(zip(_COLUMNS, row, strict=True))
    run_id = _require_identifier(data["run_id"], "실행 ID")
    evaluator = _require_identifier(data["evaluator"], "평가자")
    finding = _require_finding(data["finding"], data["comparison_passed"])
    first_line = _require_positive_int(data["first_line"], "최초 정제본 근거 줄 번호")
    created_at = data["created_at"]
    if not isinstance(created_at, datetime) or created_at.tzinfo is None:
        raise FatalError("원문 비교 저장 시각 형식이 맞지 않습니다.")
    raw_sources = data["sources"]
    raw_refs = data["source_refs"]
    raw_lines = data["source_lines"]
    if (
        not isinstance(raw_sources, list)
        or not isinstance(raw_refs, list)
        or not isinstance(raw_lines, list)
    ):
        raise FatalError("원문 비교 기록의 형식이 맞지 않습니다.")
    try:
        sources = tuple(AdoptionSource.model_validate(item) for item in raw_sources)
        refs = tuple(SourceRef.model_validate(item) for item in raw_refs)
        comparison = OriginalComparison.model_validate(
            {
                "comparison_id": data["comparison_id"],
                "rule_version": data["rule_version"],
                "comparison_passed": data["comparison_passed"],
                "document_id": data["document_id"],
                "version": data["version"],
                "sha256": data["sha256"],
                "sources": sources,
            }
        )
    except ValidationError:
        raise FatalError("원문 비교 기록의 형식이 맞지 않습니다.") from None
    source_lines = tuple(_require_positive_int(line, "원문 근거 줄 번호") for line in raw_lines)
    _validate_pairs(comparison.sources, refs, source_lines)
    return StoredComparison(
        comparison=comparison,
        run_id=run_id,
        finding=finding,
        refs=refs,
        source_lines=source_lines,
        first_line=first_line,
        evaluator=evaluator,
        created_at=created_at,
    )


def _same_content(
    saved: StoredComparison,
    *,
    comparison: OriginalComparison,
    run_id: str,
    finding: Finding,
    refs: tuple[SourceRef, ...],
    source_lines: tuple[int, ...],
    first_line: int,
    evaluator: str,
) -> bool:
    return (
        saved.comparison == comparison
        and saved.comparison.comparison_passed is comparison.comparison_passed
        and saved.run_id == run_id
        and saved.finding == finding
        and saved.refs == refs
        and saved.source_lines == source_lines
        and saved.first_line == first_line
        and saved.evaluator == evaluator
    )


def _raise_value_error() -> Any:
    raise ValueError("잘못된 참조 타입")

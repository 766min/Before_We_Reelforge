"""ADOPT가 평가, Drive 파일, 문서·업로드 원장을 새로 읽어 채택 근거를 만든다."""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from adapters import documents, resources, til_evaluations, uploads
from adapters.db import connect
from adapters.documents import Issued
from adapters.til_evaluations import TilEvaluation
from common.exceptions import ManualRequiredError
from ports.files import FileStore, Sharing

from .adoption_node import Evidence, PreviousTil, RevisionComparison, SharedSource
from .contracts.adoption import AdoptionSource, OriginalComparison
from .contracts.base import Text
from .contracts.documents import DocumentRef, StoredTil
from .evaluation import EvaluationEvent, EvaluationFindings, TilIdentity, til
from .evaluation.domain import Evidence as EvaluationEvidence
from .preflight import _same_uploader, is_current_source
from .refine_node import FACT_HEADER, HANDOFF, RECORDS, _file_name, _table

_SUPPORT_BY_DECISION: dict[
    Literal["READY", "HOLD", "REJECT"],
    tuple[Literal["SUPPORTED", "MISSING", "UNSUPPORTED"], tuple[str, ...]],
] = {
    "READY": ("SUPPORTED", ("E1",)),
    "HOLD": ("MISSING", ()),
    "REJECT": ("UNSUPPORTED", ()),
}


def _latest_evaluation(ref: DocumentRef) -> TilEvaluation | None:
    with connect() as conn:
        return til_evaluations.latest(conn, ref)


def _no_comparison(
    first: StoredTil, sources: tuple[AdoptionSource, ...]
) -> OriginalComparison | None:
    return None


class _Read(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, hide_input_in_errors=True)


class _Source(_Read):
    source_id: Text
    revision: Text


class _Evidence(_Source):
    evidence_id: Text
    location: Annotated[str, Field(pattern=r"^[0-9]+~[0-9]+행$")]


class _Front(_Read):
    source_namespace: Text
    topic_id: Text
    question: Text
    source_refs: Annotated[tuple[_Source, ...], Field(min_length=1)]
    evidence_refs: Annotated[tuple[_Evidence, ...], Field(min_length=1)]


@dataclass(frozen=True)
class _ParsedMarkdown:
    source_namespace: str
    topic_id: str
    sources: tuple[tuple[str, str], ...]
    question: str
    answer: str
    conditions: str
    written_refs: tuple[str, ...]


@dataclass(frozen=True)
class AdoptionEvidenceReader:
    """AdoptionNode.read에 넣는다. 호출할 때마다 각 원장과 Drive 파일을 새로 읽는다."""

    files: FileStore
    read_evaluation: Callable[[DocumentRef], TilEvaluation | None] = _latest_evaluation
    read_document: Callable[[str, int], Issued | None] = documents.read
    read_first_stored: Callable[[str], Issued | None] = documents.first_stored
    read_previous_stored: Callable[[str, int], Issued | None] = documents.previous_stored
    read_resource: Callable[[str], resources.Record | None] = resources.read
    find_source: Callable[[str, str, str], uploads.Source | None] = uploads.find
    find_latest: Callable[[str], uploads.Source | None] = uploads.latest_for_source
    read_comparison: Callable[
        [StoredTil, tuple[AdoptionSource, ...]], OriginalComparison | None
    ] = _no_comparison
    # 외부 전송 전 검사(TilPreflight)와 같은 규칙이어야 한다
    allow_decider: Callable[[uploads.Source], bool] = _same_uploader

    def __call__(self, run_id: str, ref: DocumentRef) -> Evidence | None:
        record = self.read_evaluation(ref)
        if record is None:
            return None
        current, content = self._read_stored_til(ref, record.sha256)
        markdown_text, parsed = _parse_stored(ref, content)
        assessment = _build_assessment(record, markdown_text, parsed)
        first, _ = self._read_first(ref, current, content)
        sources = self._read_sources(parsed)
        previous, revision, earlier_clear = self._read_revision(ref, first, record)
        comparison = self.read_comparison(first, tuple(row.source for row in sources))
        return Evidence(
            assessment=assessment,
            evaluated_sha256=record.sha256,
            current=current,
            written_refs=parsed.written_refs,
            first=first,
            sources=sources,
            comparison=comparison,
            previous=previous,
            revision=revision,
            earlier_clear=earlier_clear,
        )

    def _read_stored_til(
        self, ref: DocumentRef, evaluated_sha256: str | None = None
    ) -> tuple[StoredTil, bytes]:
        """저장한 해시와 다르면 멈춘다. 평가 해시를 받으면 파일 대신 그 값을 대조한다.

        지금 판은 평가 해시를 넘긴다. 파일이 바뀐 것은 AdoptionNode가 BLOCK으로 막는다.
        """
        issued = self.read_document(ref.document_id, ref.version)
        if not issued or issued.status != "STORED" or not issued.drive_file_id:
            raise ManualRequiredError(f"저장한 정제본의 문서 기록이 맞지 않습니다: {ref.key}")
        work = self.read_resource(
            resources.operation_key("drive", "til_normalized", ref.document_id, ref.version)
        )
        if (
            not work
            or work.status != "DONE"
            or work.external_id != issued.drive_file_id
            or not work.parent_id
        ):
            raise ManualRequiredError(f"저장한 정제본의 작업 기록이 맞지 않습니다: {ref.key}")
        content = self.files.read_document(
            kind="text/markdown",
            folder_id=work.parent_id,
            name=_file_name(ref),
            file_id=issued.drive_file_id,
        )
        stored = StoredTil(
            document_id=ref.document_id,
            version=ref.version,
            drive_file_id=issued.drive_file_id,
            sha256=sha256(content).hexdigest(),
        )
        if work.content_hash != (evaluated_sha256 or stored.sha256):
            raise ManualRequiredError(f"저장한 정제본의 해시가 기록과 다릅니다: {ref.key}")
        return stored, content

    def _read_first(
        self, ref: DocumentRef, current: StoredTil, content: bytes
    ) -> tuple[StoredTil, bytes]:
        first_issued = self.read_first_stored(ref.document_id)
        if not first_issued or first_issued.status != "STORED" or not first_issued.drive_file_id:
            raise ManualRequiredError(f"최초 정제본을 찾을 수 없습니다: {ref.document_id}")
        if first_issued.document_id != ref.document_id:
            raise ManualRequiredError(f"최초 정제본의 문서 ID가 다릅니다: {ref.document_id}")
        if first_issued.version == ref.version:
            return current, content
        return self._read_stored_til(
            DocumentRef(document_id=ref.document_id, version=first_issued.version)
        )

    def _read_sources(self, parsed: _ParsedMarkdown) -> tuple[SharedSource, ...]:
        found_sources: list[SharedSource] = []
        for source_id, revision in parsed.sources:
            found = self.find_source(parsed.source_namespace, source_id, revision)
            if found is None:
                raise ManualRequiredError(
                    f"등록되지 않은 원문입니다: {parsed.source_namespace}/{source_id}@{revision}"
                )
            if not is_current_source(found, parsed.topic_id, self.find_latest):
                raise ManualRequiredError(
                    f"원문의 질문이나 최신 판본이 바뀌었습니다: {source_id}@{revision}"
                )
            sharing: Sharing = (
                found.sharing
                if (found.deleted_at is None and found.status == "SAVED" and found.drive_file_id)
                else "UNKNOWN"
            )
            # 권한이 확인되지 않은 사람의 허용은 확인하지 않은 것으로 본다
            if sharing == "ALLOWED" and not self.allow_decider(found):
                sharing = "UNKNOWN"
            decided_at = (
                found.sharing_decided_at.astimezone(UTC).isoformat()
                if found.sharing_decided_at is not None
                else None
            )
            found_sources.append(
                SharedSource(
                    source=AdoptionSource(
                        upload_id=found.upload_id,
                        file_number=found.file_number,
                        sha256=found.sha256,
                    ),
                    sharing=sharing,
                    sharing_decided_at=decided_at,
                )
            )
        return tuple(found_sources)

    def _read_revision(
        self, ref: DocumentRef, first: StoredTil, record: TilEvaluation
    ) -> tuple[PreviousTil | None, RevisionComparison | None, bool]:
        if ref.version == first.version:
            return None, None, True
        prev_issued = self.read_previous_stored(ref.document_id, ref.version)
        previous = None
        if prev_issued:
            prev_ref = DocumentRef(document_id=ref.document_id, version=prev_issued.version)
            if prev_eval := self.read_evaluation(prev_ref):
                stored = (
                    first
                    if prev_ref.version == first.version
                    else self._read_stored_til(prev_ref)[0]
                )
                if prev_eval.sha256 != stored.sha256:
                    raise ManualRequiredError(f"평가한 이전 판의 파일이 다릅니다: {prev_ref.key}")
                previous = PreviousTil(
                    evaluation_id=prev_eval.evaluation_id,
                    release=prev_eval.release,
                    run_id=prev_eval.run_id,
                )
        revision = (
            RevisionComparison(
                evaluation_id=record.evaluation_id,
                compared_evaluation_id=record.compared_evaluation_id,
                adopted=record.adopted,
            )
            if (record.compared_evaluation_id is not None and record.adopted is not None)
            else None
        )
        return previous, revision, self._earlier_clear(first, prev_issued)

    def _earlier_clear(self, first: StoredTil, previous: Issued | None) -> bool:
        """직전 판보다 앞선 저장 판본에 새 공유 제한이 생겼는지 확인한다."""
        while previous and previous.version > first.version:
            older = self.read_previous_stored(first.document_id, previous.version)
            if not older or not first.version <= older.version < previous.version:
                return False
            ref = DocumentRef(document_id=first.document_id, version=older.version)
            latest = self.read_evaluation(ref)
            if not latest or latest.release != "CLEAR":
                return False
            if older.version == first.version and latest.sha256 != first.sha256:
                return False
            previous = older
        return True


def _build_assessment(
    record: TilEvaluation, markdown_text: str, parsed: _ParsedMarkdown
) -> til.Assessment:
    target = TilIdentity(record.run_id, record.key, record.rubric_version)
    event = EvaluationEvent(target, record.evaluation_id, record.evaluator)
    proof = EvaluationEvidence(target, "E1", f"til_evaluations:{record.evaluation_id}")
    support, refs = _SUPPORT_BY_DECISION[record.decision]
    claim = til.Claim(parsed.answer, "DOCUMENT", support, refs)
    return til.Assessment(
        record=EvaluationFindings(event, (proof,)),
        markdown=markdown_text,
        question=parsed.question,
        conditions=parsed.conditions,
        claims=(claim,),
        answers_one_question=True,
        sharing_allowed=(record.release == "CLEAR"),
    )


def _parse_stored(ref: DocumentRef, content: bytes) -> tuple[str, _ParsedMarkdown]:
    try:
        text = content.decode("utf-8")
        return text, _parse_markdown(text)
    except ValueError:  # 원래 오류에는 정제본 내용이 들어 있을 수 있다
        raise ManualRequiredError(f"저장한 정제본의 형식을 읽을 수 없습니다: {ref.key}") from None


def _parse_markdown(text: str) -> _ParsedMarkdown:
    before, head, body = text.split("---\n", 2)
    raw_pairs = [line.partition(": ") for line in head.removesuffix("\n").split("\n")]
    _require(not before and all(sep == ": " for _, sep, _ in raw_pairs))
    front_data = {key: json.loads(value) for key, _, value in raw_pairs}
    _require(len(front_data) == len(raw_pairs))
    front = _Front.model_validate_json(json.dumps(front_data))

    source_pairs = tuple(
        dict.fromkeys((each.source_id, each.revision) for each in front.source_refs)
    )
    _require(
        bool(source_pairs)
        and {(each.source_id, each.revision) for each in front.evidence_refs} == set(source_pairs)
    )

    _, handoff = body.split(f"\n\n{HANDOFF}\n\n")
    handoff, _ = handoff.split(f"\n\n{RECORDS}\n\n")
    listed, table = handoff.split("\n\n")
    found = re.fullmatch(
        r"- topic · (.+)\n- answer · (.+)\n- visual_requirement · .+\n- til_version · (.+)",
        listed,
    )
    conditions = re.findall(r"\n\n## 적용 조건 및 예외\n\n- 적용 조건 · (.+)\n", body)
    _require(found is not None and len(conditions) == 1)
    assert found
    question, answer, written_til_version = found.groups()

    rows = [
        tuple(cell.replace("\\|", "|") for cell in line[2:-2].split(" | "))
        for line in table.split("\n")[2:]
    ]
    known = {each.evidence_id for each in front.evidence_refs}
    _require(
        question == front.question
        and bool(answer.strip())
        and bool(conditions[0].strip())
        and bool(rows)
        and table == _table(FACT_HEADER, rows)
        and all(
            len(row) == 3 and bool(row[0].strip()) and known.issuperset(row[2].split(", "))
            for row in rows
        )
    )
    written_refs = (written_til_version, *(row[0] for row in rows))
    return _ParsedMarkdown(
        source_namespace=front.source_namespace,
        topic_id=front.topic_id,
        sources=source_pairs,
        question=question,
        answer=answer,
        conditions=conditions[0],
        written_refs=written_refs,
    )


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("정제본 형식이 다릅니다")

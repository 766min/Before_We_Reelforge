"""채택한 정제본과 그 원문, 앞 판본의 행을 Notion Documents에 한 번만 만든다."""

import re

from adapters import adoptions, documents, resources
from adapters.db import connect
from adapters.notion import _page_id
from adapters.save_once import create_row
from common.exceptions import ManualRequiredError
from ports.files import FileStore
from ports.records import RecordStore

from .adoption_evidence import AdoptionEvidenceReader, _parse_markdown, _ParsedMarkdown
from .contracts.documents import DocumentRef, StoredTil


def register(
    files: FileStore, records: RecordStore, ref: DocumentRef, sha256: str, *, run_id: str
) -> str:
    """채택한 정제본의 NORMALIZED 행을 확인하거나 만들고 페이지 ID를 돌려준다.

    sha256은 채택 기록의 파일 해시다. 채택이 아직 유효한지는 부르는 쪽이 먼저 확인한다.
    오류의 뜻은 create_row와 같다. RetryableError면 같은 인자로 다시 부른다.
    """
    reader = AdoptionEvidenceReader(files)
    adopted = _read(reader, ref)
    if adopted[0].sha256 != sha256:
        raise ManualRequiredError(f"채택한 정제본의 파일이 다릅니다: {ref.key}")
    question = adopted[1].question  # 앞 판본의 질문은 공유가 막힌 내용일 수 있어 쓰지 않는다

    older: list[DocumentRef] = []
    while found := documents.previous_stored(ref.document_id, (older or [ref])[-1].version):
        older.append(DocumentRef(document_id=ref.document_id, version=found.version))

    pages: dict[int, str] = {}
    previous = None
    for old in reversed(older):
        previous = _saved_page(records, old.document_id, old.version) or _save_til(
            reader, records, old, _read(reader, old), question, previous, "DRAFT", run_id
        )
        pages[old.version] = previous

    if not _saved_page(records, ref.document_id, ref.version):
        for old in reversed(older):
            with connect() as conn:
                history = adoptions.history(conn, old)
            if any(record.decision == "APPROVED" for record in history):
                records.set_status(
                    "Documents",
                    {"Document ID": old.document_id, "Version": old.version},
                    "Version Status",
                    "SUPERSEDED",
                    page_id=pages[old.version],
                )
    return _save_til(reader, records, ref, adopted, question, previous, "ACTIVE", run_id)


def _read(reader: AdoptionEvidenceReader, ref: DocumentRef) -> tuple[StoredTil, _ParsedMarkdown]:
    stored, content = reader._read_stored_til(ref)
    try:
        return stored, _parse_markdown(content.decode("utf-8"))
    except ValueError:  # 원래 오류에는 본문이 들어 있을 수 있다
        raise ManualRequiredError(f"저장한 정제본의 형식을 읽을 수 없습니다: {ref.key}") from None


def _save_til(
    reader: AdoptionEvidenceReader,
    records: RecordStore,
    ref: DocumentRef,
    read: tuple[StoredTil, _ParsedMarkdown],
    question: str,
    previous: str | None,
    version_status: str,
    run_id: str,
) -> str:
    stored, parsed = read
    sources = [
        _save_source(reader, records, parsed.source_namespace, source_id, revision, run_id)
        for source_id, revision in parsed.sources
    ]
    evaluation = reader.read_evaluation(ref)
    values: dict[str, str | int | float | list[str]] = {
        "Title": question,
        "Document ID": ref.document_id,
        "Version": ref.version,
        "Type": "NORMALIZED",
        "Source Documents": sources,
        "Version Status": version_status,
    }
    if evaluation:
        values["Review Status"] = evaluation.decision
    return _save(records, values, stored.drive_file_id, stored.sha256, previous, run_id)


def _save_source(
    reader: AdoptionEvidenceReader,
    records: RecordStore,
    namespace: str,
    source_id: str,
    revision: str,
    run_id: str,
) -> str:
    """원문 행의 페이지 ID. 파일 이름과 올린 사람은 개인정보일 수 있어 보내지 않는다."""
    if not re.fullmatch(r"r[1-9][0-9]*", revision):
        raise ManualRequiredError(f"원문의 revision이 시스템이 발급한 형식이 아닙니다: {source_id}")
    version = int(revision[1:])
    document_id = f"SRC::{namespace}::{source_id}"
    if page := _saved_page(records, document_id, version):
        return page
    source = reader.find_source(namespace, source_id, revision)
    if source is None or source.status != "SAVED" or not source.drive_file_id:
        raise ManualRequiredError(f"저장을 마친 원문이 아닙니다: {source_id}@{revision}")
    previous = None
    before = reader.find_source(namespace, source_id, f"r{version - 1}") if version > 1 else None
    if before and before.status == "SAVED":
        previous = _save_source(reader, records, namespace, source_id, before.revision, run_id)
    values: dict[str, str | int | float | list[str]] = {
        "Title": f"{source_id} {revision}",
        "Document ID": document_id,
        "Version": version,
        "Type": "RAW",
    }
    return _save(records, values, source.drive_file_id, source.sha256, previous, run_id)


def _save(
    records: RecordStore,
    values: dict[str, str | int | float | list[str]],
    file_id: str,
    sha256: str,
    previous: str | None,
    run_id: str,
) -> str:
    values |= {
        "Drive File ID": file_id,
        "Drive URL": f"https://drive.google.com/file/d/{file_id}/view",
        "Content Hash": sha256,
    }
    if previous:
        values["Previous Version"] = [previous]
    return _page_id(create_row(records, "Documents", values, run_id=run_id), "Documents")


def _saved_page(records: RecordStore, document_id: str, version: int) -> str | None:
    """작업 기록에 적힌 페이지 ID. Notion은 조회 횟수에 한도가 있어 부르지 않는다."""
    work = resources.read(resources.operation_key("notion", "documents", document_id, version))
    # 설정이 다른 데이터 소스로 바뀌었으면 create_row가 멈추게 둔다
    if work and work.status == "DONE" and work.parent_id == records.source_id("Documents"):
        return work.external_id
    return None

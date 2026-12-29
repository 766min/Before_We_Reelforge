"""채택한 정제본과 그 원문, 앞 판본의 행을 Notion Documents에 한 번만 만든다."""

import hashlib
import json
import re
from typing import Any

from adapters import adoptions, documents, resources
from adapters.db import connect
from adapters.notion import _DRIVE_LINK, _fixed, _page_id, _same_content
from adapters.save_once import create_row
from common.exceptions import ManualRequiredError
from ports.files import FileStore
from ports.records import RecordStore, Values

from .adoption_evidence import AdoptionEvidenceReader, _parse_markdown, _ParsedMarkdown
from .contracts.documents import DocumentRef, StoredTil

_SHA256 = re.compile(r"[0-9a-f]{64}")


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

    previous = None
    verified_older: list[tuple[DocumentRef, str, dict[str, Any]]] = []
    for old in reversed(older):
        old_page_id, old_row = _save_til(
            reader, records, old, _read(reader, old), question, previous, "DRAFT", run_id
        )
        verified_older.append((old, old_page_id, old_row))
        previous = old_page_id

    with connect() as conn:
        higher_versions = [
            int(row[0])
            for row in conn.execute(
                "select version from document_versions"
                " where document_id = %s and version > %s and status = 'STORED'"
                " order by version",
                (ref.document_id, ref.version),
            ).fetchall()
        ]
        newer_approved = any(
            (latest := adoptions.latest(conn, DocumentRef(document_id=ref.document_id, version=v)))
            is not None
            and latest.decision == "APPROVED"
            for v in higher_versions
        )
    desired_status = "SUPERSEDED" if newer_approved else "ACTIVE"

    page_id, row = _save_til(
        reader, records, ref, adopted, question, previous, desired_status, run_id
    )
    if row.get("Version Status") != desired_status:
        records.set_status(
            "Documents",
            {"Document ID": ref.document_id, "Version": ref.version},
            "Version Status",
            desired_status,
            page_id=page_id,
        )
    evaluation = reader.read_evaluation(ref)
    if evaluation and row.get("Review Status") != evaluation.decision:
        records.set_status(
            "Documents",
            {"Document ID": ref.document_id, "Version": ref.version},
            "Review Status",
            evaluation.decision,
            page_id=page_id,
        )

    if not newer_approved and verified_older:
        with connect() as conn:
            approved_versions = {
                old.version
                for old, _, _ in verified_older
                if any(record.decision == "APPROVED" for record in adoptions.history(conn, old))
            }
        for old, old_page_id, old_row in verified_older:
            if old_row.get("Version Status") != "SUPERSEDED" and (
                old.version in approved_versions or old_row.get("Version Status") == "ACTIVE"
            ):
                records.set_status(
                    "Documents",
                    {"Document ID": old.document_id, "Version": old.version},
                    "Version Status",
                    "SUPERSEDED",
                    page_id=old_page_id,
                )
    return page_id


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
) -> tuple[str, dict[str, Any]]:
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
    return _save(
        records,
        values,
        ref.document_id,
        ref.version,
        stored.drive_file_id,
        stored.sha256,
        previous,
        run_id,
    )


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
    return _save(
        records,
        values,
        document_id,
        version,
        source.drive_file_id,
        source.sha256,
        previous,
        run_id,
    )[0]


def _save(
    records: RecordStore,
    values: dict[str, str | int | float | list[str]],
    document_id: str,
    version: int,
    file_id: str,
    sha256: str,
    previous: str | None,
    run_id: str,
) -> tuple[str, dict[str, Any]]:
    full_values = values | {
        "Drive File ID": file_id,
        "Drive URL": f"https://drive.google.com/file/d/{file_id}/view",
        "Content Hash": sha256,
    }
    if previous:
        full_values["Previous Version"] = [previous]
    fixed = json.dumps(_fixed("Documents", full_values))
    expected_hash = hashlib.sha256(fixed.encode()).hexdigest()
    if verified := _verify_saved_page(
        records, document_id, version, full_values, file_id, expected_hash
    ):
        return verified
    row = create_row(records, "Documents", full_values, run_id=run_id)
    try:
        _check_drive_url(row, file_id)
    except ManualRequiredError:
        _mark_doc_unknown(document_id, version, expected_hash)
        raise
    return _page_id(row, "Documents"), row


def _verify_saved_page(
    records: RecordStore,
    document_id: str,
    version: int,
    values: Values,
    file_id: str,
    expected_hash: str,
) -> tuple[str, dict[str, Any]] | None:
    """이미 끝난 작업의 페이지를 ID로 직접 읽어, 같은 데이터 소스의 같은 행인지 확인한다."""
    work = resources.read(resources.operation_key("notion", "documents", document_id, version))
    if (
        work
        and work.status == "DONE"
        and work.external_id
        and work.parent_id == records.source_id("Documents")
        and work.content_hash == expected_hash
    ):
        try:
            row = records.read(
                "Documents", {"Document ID": document_id, "Version": version}, work.external_id
            )
            _same_content("Documents", row, values)
            _check_drive_url(row, file_id)
        except ManualRequiredError:
            _mark_doc_unknown(document_id, version, expected_hash)
            raise
        return work.external_id, row
    return None


def _check_drive_url(row: dict[str, Any], file_id: str) -> None:
    shown = row.get("Drive URL")
    link = _DRIVE_LINK.fullmatch(shown) if isinstance(shown, str) else None
    if link is None or link[1] != file_id:
        raise ManualRequiredError("Documents의 Drive URL이 저장한 파일과 다릅니다. 확인하세요.")


def _mark_doc_unknown(document_id: str, version: int, expected_hash: str) -> None:
    """만든 행을 확인 필요로 남긴다. 아직 만들지 않았으면 남길 기록이 없다."""
    work = resources.read(resources.operation_key("notion", "documents", document_id, version))
    if (
        work is not None
        and work.status == "DONE"
        and work.content_hash == expected_hash
        and _SHA256.fullmatch(work.content_hash)
    ):
        claim = resources.claim(
            "notion",
            "documents",
            document_id,
            version,
            content_hash=work.content_hash,
            parent_id=work.parent_id,
        )
        if claim.status == "DONE":
            resources.unknown(claim)
        else:
            resources.release(claim)

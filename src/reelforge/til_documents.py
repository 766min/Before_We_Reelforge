"""채택한 정제본과 그 원문, 앞 판본의 행을 Notion Documents에 한 번만 만든다."""

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from typing import Any, NamedTuple, cast

import psycopg

from adapters import adoptions, documents, resources, uploads
from adapters.checkpoint import open_locked
from adapters.db import connect
from adapters.notion import _DRIVE_LINK, _fixed, _page_id, _same_content
from adapters.save_once import create_row
from adapters.til_evaluations import TilEvaluation
from common.exceptions import ManualRequiredError, ReelforgeError, RetryableError
from ports.files import FileStore
from ports.records import RecordStore, Values

from .adoption_evidence import AdoptionEvidenceReader, _parse_markdown, _ParsedMarkdown
from .contracts.adoption import TilAdoption
from .contracts.documents import DocumentRef, StoredTil
from .preflight import _same_uploader

_SHA256 = re.compile(r"[0-9a-f]{64}")


def register(
    files: FileStore,
    records: RecordStore,
    ref: DocumentRef,
    sha256: str,
    *,
    run_id: str,
    allow_decider: Callable[[uploads.Source], bool] = _same_uploader,
) -> str:
    """채택한 정제본의 NORMALIZED 행을 확인하거나 만들고 페이지 ID를 돌려준다.

    sha256은 채택 기록의 파일 해시다. 채택이 아직 유효한지는 부르는 쪽이 먼저 확인한다.
    앞 판본과 원문 중 공유 허용을 확인하지 못한 자료가 있으면 어느 행도 만들지 않는다.
    오류의 뜻은 create_row와 같다. RetryableError면 같은 인자로 다시 부른다.
    allow_decider는 채택할 때 쓴 것과 같아야 한다.
    """
    reader = AdoptionEvidenceReader(files, allow_decider=allow_decider)
    adopted = _read(reader, ref)
    if adopted[0].sha256 != sha256:
        raise ManualRequiredError(f"채택한 정제본의 파일이 다릅니다: {ref.key}")
    question = adopted[1].question  # 앞 판본의 질문은 공유가 막힌 내용일 수 있어 쓰지 않는다

    with _document_lock(ref.document_id):
        older: list[DocumentRef] = []
        while found := documents.previous_stored(ref.document_id, (older or [ref])[-1].version):
            older.append(DocumentRef(document_id=ref.document_id, version=found.version))

        read = {old: _read(reader, old) for old in older} | {ref: adopted}

        def check() -> TilEvaluation:
            """모두 공유가 허용됐으면 그때 읽은 ref의 평가를 돌려준다."""
            checked = {til: _check_shared(reader, til, parsed) for til, (_, parsed) in read.items()}
            return checked[ref]

        check()
        previous = None
        verified_older: list[tuple[DocumentRef, str, dict[str, Any]]] = []
        for old in reversed(older):
            old_page_id, old_row = _save_til(
                reader, records, old, read[old], question, previous, "DRAFT", run_id, check
            )
            verified_older.append((old, old_page_id, old_row))
            previous = old_page_id

        desired_status = (
            "SUPERSEDED" if _has_active_higher_approved(reader, records, ref) else "ACTIVE"
        )

        page_id, row = _save_til(
            reader, records, ref, adopted, question, previous, desired_status, run_id, check
        )
        # _save_til 중 상위 승인과 행 상태가 바뀔 수 있으므로 상태 반영 직전에 다시 확인한다
        desired_status = (
            "SUPERSEDED" if _has_active_higher_approved(reader, records, ref) else "ACTIVE"
        )
        status = row.get("Version Status")

        def recheck() -> TilEvaluation:
            """공유가 철회됐으면 멈춘다. 그때 대상 행이 ACTIVE면 채택본으로 보이지 않게 내린다."""
            try:
                return check()
            except ManualRequiredError:
                if status == "ACTIVE":
                    try:
                        _set_status(records, ref, "Version Status", "DRAFT", page_id)
                    except ReelforgeError as error:
                        raise ManualRequiredError(
                            f"공유가 철회된 정제본의 행이 ACTIVE로 남았을 수 있습니다: {ref.key}"
                        ) from error
                raise

        # 이미 있는 행은 만들기 직전의 확인을 거치지 않으므로 상태를 바꾸기 직전에 다시 본다
        recheck()
        if status != desired_status:
            _set_status(records, ref, "Version Status", desired_status, page_id)
            status = desired_status
            # 지연된 ACTIVE 쓰기가 끝난 직후에도 더 높은 승인 판본이 ACTIVE면 하나로 수렴시킨다
            if desired_status == "ACTIVE" and _has_active_higher_approved(reader, records, ref):
                status = desired_status = "SUPERSEDED"
                _set_status(records, ref, "Version Status", desired_status, page_id)

        if desired_status == "ACTIVE" and verified_older:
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
                    recheck()  # 철회됐으면 유효한 앞 판본을 내리지 않는다
                    _set_status(records, old, "Version Status", "SUPERSEDED", old_page_id)

        # 따로 읽으면 그사이 BLOCK이 된 평가를 놓칠 수 있어 방금 확인한 평가를 그대로 쓴다
        evaluation = recheck()
        if row.get("Review Status") != evaluation.decision:
            _set_status(records, ref, "Review Status", evaluation.decision, page_id)
            recheck()
        return page_id


def _set_status(
    records: RecordStore, ref: DocumentRef, column: str, value: str, page_id: str
) -> None:
    key: dict[str, str | int] = {"Document ID": ref.document_id, "Version": ref.version}
    records.set_status("Documents", key, column, value, page_id=page_id)


@contextmanager
def _document_lock(document_id: str) -> Iterator[None]:
    """문서 ID 단위로 Notion 등록과 상태 동기화를 직렬화한다.

    Notion I/O 동안 DB 트랜잭션을 열어 두지 않도록 autocommit 세션 잠금을 사용한다.
    """
    lock_name = f"til_documents:{document_id}"
    with open_locked(lock_name, f"같은 문서의 Notion 등록이 진행 중입니다: {document_id}") as conn:
        try:
            yield
        finally:
            with suppress(psycopg.Error):
                conn.execute(
                    "select pg_advisory_unlock(hashtextextended(%s, 0))", (lock_name,)
                ).fetchone()


class _Higher(NamedTuple):
    """더 높은 저장 판본 하나의 채택 결정과 Notion 작업 기록."""

    ref: DocumentRef
    drive_file_id: str
    adoption: TilAdoption | None
    work: resources.Record | None


def _higher_versions(ref: DocumentRef) -> list[_Higher]:
    with connect() as conn:
        rows = conn.execute(
            "select version, drive_file_id from document_versions"
            " where document_id = %s and version > %s and status = 'STORED'"
            " order by version desc",
            (ref.document_id, ref.version),
        ).fetchall()
        refs = [
            (DocumentRef(document_id=ref.document_id, version=int(version)), str(file_id))
            for version, file_id in rows
        ]
        decided = [adoptions.latest(conn, higher) for higher, _ in refs]
    found = []
    for (higher, file_id), adoption in zip(refs, decided, strict=True):
        work = resources.read(
            resources.operation_key("notion", "documents", higher.document_id, higher.version)
        )
        # in_progress는 시간이 지나면 저절로 바뀌어 비교에서 뺀다
        found.append(_Higher(higher, file_id, adoption, work and replace(work, in_progress=False)))
    return found


def _has_active_higher_approved(
    reader: AdoptionEvidenceReader, records: RecordStore, ref: DocumentRef
) -> bool:
    """더 높은 승인 판본의 실제 Notion 행이 원장·관계 계약과 맞고 ACTIVE인지 확인한다.

    승인되지 않은 판본이 ACTIVE로 남아 있으면 ACTIVE가 둘이 되지 않게 멈춘다. 확인하는 동안
    채택 결정이나 작업 기록이 바뀌었으면 그 결과를 쓰지 않고 RetryableError를 낸다.
    """
    higher = _higher_versions(ref)
    found = any(_is_active(reader, records, each) for each in higher)
    if _higher_versions(ref) != higher:
        raise RetryableError(f"확인하는 동안 더 높은 판본의 기록이 바뀌었습니다: {ref.key}")
    return found


def _is_active(reader: AdoptionEvidenceReader, records: RecordStore, higher: _Higher) -> bool:
    """승인된 판본의 행이 ACTIVE인가. 상태는 원본과 관계를 모두 확인한 뒤 마지막에 읽는다."""
    work = higher.work
    source_id = records.source_id("Documents")
    if work is None or work.parent_id != source_id:
        return False
    if work.status == "UNKNOWN":  # 조회에 안 보여도 뒤늦게 나타날 수 있어 ID가 없어도 멈춘다
        raise ManualRequiredError(
            f"이전 요청의 결과를 사람이 확인해야 합니다: {work.operation_key}"
        )
    key: dict[str, str | int] = {
        "Document ID": higher.ref.document_id,
        "Version": higher.ref.version,
    }
    page_id = work.external_id if work.status == "DONE" else None
    if work.status == "SENT":
        row = records.find("Documents", key, source_id=source_id)
        if row is None:  # 아직 안 보이는 것일 수 있어 없다고 보지 않는다
            raise RetryableError(f"더 높은 판본의 저장 결과를 아직 모릅니다: {higher.ref.key}")
        page_id = _page_id(row, "Documents")
    if not page_id:
        return False
    approved = higher.adoption is not None and higher.adoption.decision == "APPROVED"
    if approved:
        row = _verify_higher_row(reader, records, higher, work, page_id)
    else:
        row = records.read("Documents", key, page_id)
    active = row.get("Version Status") == "ACTIVE"
    if active and not approved:
        raise ManualRequiredError(
            f"채택되지 않은 판본이 Notion에서 ACTIVE입니다. 상태를 확인하세요: {higher.ref.key}"
        )
    return active


def _verify_higher_row(
    reader: AdoptionEvidenceReader,
    records: RecordStore,
    higher: _Higher,
    work: resources.Record,
    page_id: str,
) -> dict[str, Any]:
    """상위 판본의 작업 기록과 Notion 행이 원장·관계 계약과 일치하는지 검증한다."""
    ref, adoption = higher.ref, higher.adoption
    assert adoption is not None
    stored, parsed = _read(reader, ref)
    if stored.drive_file_id != higher.drive_file_id or stored.sha256 != adoption.sha256:
        raise ManualRequiredError(f"상위 판본의 저장 파일이 채택 기록과 다릅니다: {ref.key}")
    sources = [
        _verify_source_page(reader, records, parsed.source_namespace, source_id, revision)
        for source_id, revision in parsed.sources
    ]
    previous = _verified_previous_page(records, ref)
    values: dict[str, str | int | float | list[str]] = {
        "Type": "NORMALIZED",
        "Source Documents": sources,
    }
    full_values, expected_hash = _prepare_save(
        values, higher.drive_file_id, adoption.sha256, previous
    )
    if work.content_hash != expected_hash:
        raise ManualRequiredError(f"상위 판본의 작업 기록이 원장과 다릅니다: {ref.key}")
    if work.status == "DONE":
        verified = _verify_saved_page(
            records, ref.document_id, ref.version, full_values, higher.drive_file_id, expected_hash
        )
        if verified is None:
            raise RetryableError(f"확인하는 동안 작업 기록이 바뀌었습니다: {ref.key}")
        return verified[1]
    row = records.read(
        "Documents", {"Document ID": ref.document_id, "Version": ref.version}, page_id
    )
    _same_content("Documents", row, full_values)
    _check_drive_url(row, higher.drive_file_id)
    return row


def _verified_previous_page(records: RecordStore, higher_ref: DocumentRef) -> str | None:
    prev_stored = documents.previous_stored(higher_ref.document_id, higher_ref.version)
    if prev_stored is None:
        return None
    prev_work = resources.read(
        resources.operation_key("notion", "documents", higher_ref.document_id, prev_stored.version)
    )
    if (
        prev_work is None
        or prev_work.status != "DONE"
        or not prev_work.external_id
        or prev_work.parent_id != records.source_id("Documents")
    ):
        raise ManualRequiredError(
            f"상위 판본의 이전 판본 행을 확인할 수 없습니다: {higher_ref.key}"
        )
    return prev_work.external_id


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
    check: Callable[[], object],
) -> tuple[str, dict[str, Any]]:
    stored, parsed = read
    sources = [
        _save_source(reader, records, parsed.source_namespace, source_id, revision, run_id, check)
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
        check,
    )


def _check_shared(
    reader: AdoptionEvidenceReader, til: DocumentRef, parsed: _ParsedMarkdown
) -> TilEvaluation:
    """정제본과 그 원문, 원문의 앞 판본까지 지금도 모두 공유가 허용됐는지 본다."""
    evaluation = reader.read_evaluation(til)
    if evaluation is None or evaluation.release != "CLEAR":
        raise ManualRequiredError(f"공유 허용을 확인하지 못한 정제본입니다: {til.key}")
    for source_id, cited in parsed.sources:
        revision: str | None = cited
        while revision:
            # 저장 상태와 revision 모양은 여기서 먼저 확인한다
            *_, previous = _source_details(reader, parsed.source_namespace, source_id, revision)
            source = reader.find_source(parsed.source_namespace, source_id, revision)
            if (
                source is None
                or source.deleted_at is not None
                or source.sharing != "ALLOWED"
                or not reader.allow_decider(source)
            ):
                raise ManualRequiredError(
                    f"공유 허용을 확인하지 못한 원문입니다: {source_id}@{revision}"
                )
            revision = previous
    return evaluation


def source_document_id(reader: AdoptionEvidenceReader, namespace: str, source_id: str) -> str:
    """원문의 Documents `Document ID`.

    `source_id`는 DB마다 S01부터 발급해, 팀이 같이 쓰는 Notion에서는 다른 DB의 원문과 겹친다.
    새 원문에는 첫 판본 업로드 행으로 만든 값을 붙인다. 이 DB의 작업 기록에 예전 ID로 보낸
    흔적이 있는 원문은 모든 판본이 예전 ID를 그대로 쓴다. 결과를 모르는 요청도 포함해,
    사람이 확인하기 전에는 새 ID로 옮기지 않는다.
    """
    legacy = f"SRC::{namespace}::{source_id}"
    first = reader.find_source(namespace, source_id, "r1")
    if first is None:
        raise ManualRequiredError(f"원문의 첫 판본이 없습니다: {source_id}")
    version, source = 1, cast("uploads.Source | None", first)
    while source is not None:
        work = reader.read_resource(resources.operation_key("notion", "documents", legacy, version))
        if work is not None and work.status != "PENDING":  # PENDING은 보낸 적이 없다
            return legacy
        version += 1
        source = reader.find_source(namespace, source_id, f"r{version}")
    # DB를 복제하거나 옮겨도 같고, 다른 DB에서 올린 원문과는 다르다
    origin = f"{first.upload_id}/{first.file_number}"
    return f"{legacy}::{hashlib.sha256(origin.encode()).hexdigest()[:16]}"


def _source_details(
    reader: AdoptionEvidenceReader, namespace: str, source_id: str, revision: str
) -> tuple[int, str, str, str, str | None]:
    if not re.fullmatch(r"r[1-9][0-9]*", revision):
        raise ManualRequiredError(f"원문의 revision이 시스템이 발급한 형식이 아닙니다: {source_id}")
    version = int(revision[1:])
    source = reader.find_source(namespace, source_id, revision)
    if source is None or source.status != "SAVED" or not source.drive_file_id:
        raise ManualRequiredError(f"저장을 마친 원문이 아닙니다: {source_id}@{revision}")
    before = reader.find_source(namespace, source_id, f"r{version - 1}") if version > 1 else None
    prev_rev = before.revision if before and before.status == "SAVED" else None
    document_id = source_document_id(reader, namespace, source_id)
    return version, document_id, source.drive_file_id, source.sha256, prev_rev


def _raw_values(
    document_id: str, version: int, source_id: str, revision: str
) -> dict[str, str | int | float | list[str]]:
    return {
        "Title": f"{source_id} {revision}",
        "Document ID": document_id,
        "Version": version,
        "Type": "RAW",
    }


def _save_source(
    reader: AdoptionEvidenceReader,
    records: RecordStore,
    namespace: str,
    source_id: str,
    revision: str,
    run_id: str,
    check: Callable[[], object],
) -> str:
    """원문 행의 페이지 ID. 파일 이름과 올린 사람은 개인정보일 수 있어 보내지 않는다."""
    version, document_id, file_id, sha256, prev_rev = _source_details(
        reader, namespace, source_id, revision
    )
    previous = (
        _save_source(reader, records, namespace, source_id, prev_rev, run_id, check)
        if prev_rev
        else None
    )
    return _save(
        records,
        _raw_values(document_id, version, source_id, revision),
        document_id,
        version,
        file_id,
        sha256,
        previous,
        run_id,
        check,
    )[0]


def _verify_source_page(
    reader: AdoptionEvidenceReader,
    records: RecordStore,
    namespace: str,
    source_id: str,
    revision: str,
) -> str:
    version, document_id, file_id, sha256, prev_rev = _source_details(
        reader, namespace, source_id, revision
    )
    previous = (
        _verify_source_page(reader, records, namespace, source_id, prev_rev) if prev_rev else None
    )
    full_values, expected_hash = _prepare_save(
        _raw_values(document_id, version, source_id, revision), file_id, sha256, previous
    )
    verified = _verify_saved_page(
        records, document_id, version, full_values, file_id, expected_hash
    )
    if verified is None:
        raise ManualRequiredError(
            f"상위 판본의 원문 행을 확인할 수 없습니다: {document_id}@{version}"
        )
    return verified[0]


def _prepare_save(
    values: dict[str, str | int | float | list[str]],
    file_id: str,
    sha256: str,
    previous: str | None,
) -> tuple[dict[str, str | int | float | list[str]], str]:
    full_values = values | {
        "Drive File ID": file_id,
        "Drive URL": f"https://drive.google.com/file/d/{file_id}/view",
        "Content Hash": sha256,
    }
    if previous:
        full_values["Previous Version"] = [previous]
    fixed = json.dumps(_fixed("Documents", full_values))
    return full_values, hashlib.sha256(fixed.encode()).hexdigest()


def _save(
    records: RecordStore,
    values: dict[str, str | int | float | list[str]],
    document_id: str,
    version: int,
    file_id: str,
    sha256: str,
    previous: str | None,
    run_id: str,
    check: Callable[[], object],
) -> tuple[str, dict[str, Any]]:
    full_values, expected_hash = _prepare_save(values, file_id, sha256, previous)
    if verified := _verify_saved_page(
        records, document_id, version, full_values, file_id, expected_hash
    ):
        return verified
    row = create_row(records, "Documents", full_values, run_id=run_id, before_write=check)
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
            row = _read_saved_row(records, document_id, version, values, file_id, work.external_id)
        except ManualRequiredError:
            _mark_doc_unknown(document_id, version, expected_hash)
            raise
        return work.external_id, row
    return None


def _read_saved_row(
    records: RecordStore,
    document_id: str,
    version: int,
    values: Values,
    file_id: str,
    page_id: str,
) -> dict[str, Any]:
    row = records.read("Documents", {"Document ID": document_id, "Version": version}, page_id)
    _same_content("Documents", row, values)
    _check_drive_url(row, file_id)
    return row


def check_saved_source(
    reader: AdoptionEvidenceReader,
    records: RecordStore,
    namespace: str,
    source_id: str,
    revision: str,
) -> None:
    """끝난 원문 작업이 P04의 저장 검증을 지나는지 본다. 작업 기록과 행을 바꾸지 않는다.

    끝난(`DONE`) 기록이 없으면 아무것도 보지 않는다. 다르면 ManualRequiredError다.
    """
    document_id = source_document_id(reader, namespace, source_id)

    def saved(number: int) -> resources.Record | None:
        return reader.read_resource(
            resources.operation_key("notion", "documents", document_id, number)
        )

    work = saved(int(revision[1:]))
    if work is None or work.status != "DONE":
        return
    # 저장을 마치지 못한 원문은 끝난 작업이 있을 때만 문제다
    version, _, file_id, sha256, prev_rev = _source_details(reader, namespace, source_id, revision)
    parent_id = records.source_id("Documents")
    previous = None
    if prev_rev:
        before = saved(int(prev_rev[1:]))
        if before is None or before.status != "DONE" or before.parent_id != parent_id:
            raise ManualRequiredError("이전 판본의 끝난 작업 기록이 없거나 데이터 소스가 다릅니다.")
        previous = before.external_id
    values, expected_hash = _prepare_save(
        _raw_values(document_id, version, source_id, revision), file_id, sha256, previous
    )
    if work.parent_id != parent_id:
        raise ManualRequiredError("작업 기록의 데이터 소스가 지금 설정과 다릅니다.")
    if work.content_hash != expected_hash:
        raise ManualRequiredError("저장 값 해시가 원장과 다릅니다(이전 판본 연결 포함).")
    assert work.external_id  # DONE이면 DB 제약으로 있다
    _read_saved_row(records, document_id, version, values, file_id, work.external_id)


def _has_valid_drive_url(row: dict[str, Any], file_id: str) -> bool:
    shown = row.get("Drive URL")
    link = _DRIVE_LINK.fullmatch(shown) if isinstance(shown, str) else None
    return link is not None and link[1] == file_id


def _check_drive_url(row: dict[str, Any], file_id: str) -> None:
    if not _has_valid_drive_url(row, file_id):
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

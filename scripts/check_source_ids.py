"""이 DB의 원문을 Notion Documents 행, Drive 파일과 대조한다. DB, Notion, Drive에 쓰지 않는다.

사용 예:
  uv run python scripts/check_source_ids.py
  uv run python scripts/check_source_ids.py S01 S03
"""

import argparse
import os
from collections.abc import Sequence
from typing import Any, cast

from adapters import resources, uploads
from adapters.db import connect
from adapters.drive import DriveFiles
from adapters.notion import NotionRecords
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError
from ports.files import FileStore
from ports.records import RecordStore
from reelforge.adoption_evidence import AdoptionEvidenceReader
from reelforge.til_documents import (
    _has_valid_drive_url,
    check_saved_source,
    source_document_id,
)


def sources(only: Sequence[str] = ()) -> list[uploads.Source]:
    """이 DB에 등록한 원문의 모든 판본."""
    with connect() as conn:
        keys = conn.execute(
            "select source_id, revision from uploaded_files where source_namespace = %s"
            " and (cardinality(%s::text[]) = 0 or source_id = any(%s))"
            " order by substr(source_id, 2)::integer, substr(revision, 2)::integer",
            (uploads.NAMESPACE, list(only), list(only)),
        ).fetchall()
    found = [uploads.find(uploads.NAMESPACE, str(sid), str(rev)) for sid, rev in keys]
    return [source for source in found if source]


def check_source(
    records: RecordStore, files: FileStore, source: uploads.Source
) -> tuple[bool, list[str]]:
    """사람이 확인할 것이 없는지와 판본 하나의 대조 결과. 파일 이름과 올린 사람은 넣지 않는다."""
    reader = AdoptionEvidenceReader(cast(Any, files))
    version = int(source.revision[1:])
    legacy = f"SRC::{source.source_namespace}::{source.source_id}"
    used = source_document_id(reader, source.source_namespace, source.source_id)
    ok, lines = True, [f"{source.source_id}@{source.revision} → {used}"]
    for document_id in dict.fromkeys((legacy, used)):
        work = resources.read(resources.operation_key("notion", "documents", document_id, version))
        status: str = work.status if work else "없음"
        if work and work.external_id:  # 이 DB가 만든 행의 기록. 복구할 때 지우면 안 된다
            status += "(페이지 ID 있음)"
        try:
            row = records.find("Documents", {"Document ID": document_id, "Version": version})
        except (FatalError, ManualRequiredError) as error:  # 중복, 휴지통, 모르는 형식
            ok = False
            lines.append(f"  {document_id}: 작업 기록 {status}, 읽지 못함: {error}")
            continue
        file_id = source.drive_file_id
        if row is None:
            shown = "행 없음"
            bad = document_id == used and work is not None and work.status != "PENDING"
        elif row.get("Drive File ID") != file_id:
            shown = "다른 파일의 행(다른 DB에서 올린 원문일 수 있음)"
            bad = document_id == used
        elif (row.get("Content Hash"), _has_valid_drive_url(row, str(file_id))) != (
            source.sha256,
            True,
        ):
            shown, bad = "같은 파일 ID인데 해시나 링크가 다름", True
        else:
            shown = "일치"
            # 쓰지 않는 ID에 우리 행이 있으면 다음 등록 때 행이 하나 더 생긴다
            bad = document_id != used
        bad = bad or (work is not None and work.status in ("SENT", "UNKNOWN"))
        ok = ok and not bad
        lines.append(f"  {document_id}: 작업 기록 {status}, Notion {shown}")
    try:
        check_saved_source(
            reader, records, source.source_namespace, source.source_id, source.revision
        )
    except (FatalError, ManualRequiredError) as error:
        ok = False
        lines.append(f"  저장 작업 검증: {error}")
    if not source.drive_file_id or source.sharing != "ALLOWED":
        lines.append("  Drive: 확인 안 함(저장 전이거나 공유를 허용하지 않은 원문)")
    else:
        try:
            files.read_til(source.drive_file_id, source.sha256, "ALLOWED")
            lines.append("  Drive: 해시 일치")
        except (FatalError, ManualRequiredError) as error:
            ok = False
            lines.append(f"  Drive: {error}")
    return ok, lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="원문의 DB, Notion, Drive 식별자와 해시를 대조")
    parser.add_argument(
        "source_id", nargs="*", help="원문 ID. 생략하면 모두(Notion 조회 한도 주의)"
    )
    args = parser.parse_args(argv)
    # 이 프로세스의 DB 연결은 모두 읽기 전용이다
    os.environ["PGOPTIONS"] = "-c default_transaction_read_only=on"
    try:
        records, files, all_ok = NotionRecords(), DriveFiles(), True
        found = sources(args.source_id)
        for missing in sorted(set(args.source_id) - {source.source_id for source in found}):
            all_ok = False
            print(f"[점검 필요] {missing}: 이 DB에 없는 원문 ID라 대조하지 못했습니다.")
        for source in found:
            ok, lines = check_source(records, files, source)
            all_ok = all_ok and ok
            print("\n".join([f"[{'확인' if ok else '점검 필요'}] {lines[0]}", *lines[1:]]))
        return 0 if all_ok else 1
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    raise SystemExit(main())

"""작업 기록(resources)과 저장 기능을 이어, 다시 실행해도 파일과 행을 하나만 만든다.

RetryableError면 같은 인자로 다시 부른다. 결과를 모르는 채 끝났으면 맡은 시간이 지나야 이어받는다.
"""

import hashlib
import json
from typing import Any

from adapters import resources
from adapters.notion import _FIXED, _identity, _page_ids, _same_content
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.files import DocumentKind, FileStore
from ports.records import Database, RecordStore, Values


def save_document(
    files: FileStore,
    content: bytes,
    *,
    kind: DocumentKind,
    folder_id: str,
    name: str,
    resource_type: str,
    target_id: str,
    version: int,
    run_id: str | None = None,
) -> str:
    """문서를 한 번만 저장하고 파일 ID를 돌려준다. 이미 저장했으면 내용이 맞는지 확인한다."""
    sha256 = hashlib.sha256(content).hexdigest()
    claim = resources.claim(
        "drive",
        resource_type,
        target_id,
        version,
        content_hash=sha256,
        run_id=run_id,
        parent_id=folder_id,
    )
    file_id = claim.external_id or files.new_file_id()
    sent = None
    if claim.status != "DONE":
        file_id = resources.reserve_id(claim, file_id)
        sent = resources.mark_sent(claim)
    try:
        # 이미 있으면 Drive가 409로 거절하고, 저장된 이름과 위치, 내용을 대조한다
        files.save_document(
            content, sha256, kind=kind, folder_id=folder_id, name=name, file_id=file_id
        )
    except ManualRequiredError:
        resources.unknown(claim)
        raise
    except FatalError:
        # 끝난 작업을 확인하다 거절된 것은 내용이 다르다는 근거가 아니라 DONE으로 둔다
        if sent:
            resources.rejected(sent)
        raise
    resources.done(claim, file_id)
    return file_id


def create_row(
    records: RecordStore, database: Database, values: Values, *, run_id: str | None = None
) -> dict[str, Any]:
    """행을 한 번만 만들어 돌려준다. 보낸 적이 있으면 만들지 않고 찾아서 내용을 확인한다."""
    key = _identity(database, values)
    target_id, version = key.values()
    # create처럼 만든 뒤에 바뀌는 상태나 메모는 비교하지 않는다
    fixed = json.dumps([values.get(column) for column in _FIXED[database]])
    claim = resources.claim(
        "notion",
        database.lower(),
        str(target_id),
        int(version),
        content_hash=hashlib.sha256(fixed.encode()).hexdigest(),
        run_id=run_id,
    )
    row = None
    if claim.status == "PENDING":
        sent = resources.mark_sent(claim)
        try:
            row = records.create(database, values)
        except (RetryableError, FatalError):  # create에서는 둘 다 만들지 않았다는 뜻이다
            resources.rejected(sent)
            raise
        except ManualRequiredError:
            pass  # 만들어졌을 수 있어 아래에서 찾아본다
    try:
        # create로 확인하면 조회에 잠깐 안 보일 때 하나 더 만들 수 있어 find만 쓴다
        row = row or records.find(database, key)
        if row is None:
            raise ManualRequiredError(f"{database}에 보낸 행이 보이지 않습니다. 확인하세요.")
        _same_content(database, row, values)
        (page_id,) = _page_ids(row["url"])
        if claim.external_id not in (None, page_id):
            raise ManualRequiredError(f"{database}의 행이 기록한 행과 다릅니다. 확인하세요.")
    except ManualRequiredError:
        resources.unknown(claim)
        raise
    resources.done(claim, page_id, row["url"])
    return row

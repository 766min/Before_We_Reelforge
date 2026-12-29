"""작업 기록(resources)과 저장 기능을 이어, 다시 실행해도 파일과 행을 하나만 만든다.

RetryableError면 같은 인자로 다시 부른다. 결과를 모르는 채 끝났으면 맡은 시간이 지나야 이어받는다.
"""

import hashlib
import json
from collections.abc import Callable
from typing import Any, get_args

from adapters import resources
from adapters.notion import _create_key, _fixed, _page_id, _same_content
from adapters.resources import DocumentType
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.files import DocumentKind, FileStore
from ports.records import Database, RecordStore, Values


def save_document(
    files: FileStore,
    content: bytes,
    *,
    kind: DocumentKind,
    folder_id: str,
    name: str,
    resource_type: DocumentType,
    target_id: str,
    version: int,
    run_id: str | None = None,
) -> str:
    """문서를 한 번만 저장하고 파일 ID를 돌려준다. 이미 저장했으면 읽어서 확인만 한다."""
    if resource_type not in get_args(DocumentType):
        raise FatalError("문서의 종류를 확인하세요.")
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
    file_id = claim.external_id
    if not file_id:
        try:
            file_id = files.new_file_id()
        except ReelforgeError:
            resources.release(claim)  # 보낸 것이 없어 맡은 시간을 기다리지 않아도 된다
            raise
    if claim.status == "DONE":
        try:
            files.check_document(sha256, kind=kind, folder_id=folder_id, name=name, file_id=file_id)
        except ManualRequiredError:
            resources.unknown(claim)
            raise
        resources.done(claim, file_id)  # 확인하는 사이 다른 쪽이 UNKNOWN으로 바꿨으면 실패한다
        return file_id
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
        resources.rejected(sent)
        raise
    resources.done(claim, file_id)
    return file_id


def create_row(
    records: RecordStore,
    database: Database,
    values: Values,
    *,
    run_id: str | None = None,
    before_write: Callable[[], object] | None = None,
) -> dict[str, Any]:
    """행을 한 번만 만들어 돌려준다. 보낸 적이 있으면 만들지 않고 찾아서 내용을 확인한다.

    before_write는 행을 만들기 직전에 부른다. 예외를 내면 만들지 않고 RetryableError로 바꿔 낸다.
    """
    key = _create_key(database, values)
    target_id, version = key.values()
    # create처럼 만든 뒤에 바뀌는 상태나 메모는 비교하지 않는다
    fixed = json.dumps(_fixed(database, values))
    source_id = records.source_id(database)
    claim = resources.claim(
        "notion",
        database.lower(),
        str(target_id),
        int(version),
        content_hash=hashlib.sha256(fixed.encode()).hexdigest(),
        run_id=run_id,
        parent_id=source_id,  # 설정이 바뀐 뒤 다른 데이터 소스에 만들지 않게 처음 대상을 고정한다
    )

    def ready() -> None:
        try:
            if before_write:
                before_write()
        except ReelforgeError as error:
            # 아래에서 ManualRequiredError는 만들어졌을 수 있다는 뜻이라 그대로 넘기지 않는다
            raise RetryableError(str(error)) from None
        resources.extend(claim)

    row = None
    if claim.status == "PENDING":
        sent = resources.mark_sent(claim)
        try:
            row = records.create(
                database,
                values,
                source_id=source_id,
                before_write=ready,
            )
        except (RetryableError, FatalError):  # create에서는 둘 다 만들지 않았다는 뜻이다
            resources.rejected(sent)
            raise
        except ManualRequiredError:
            pass  # 만들어졌을 수 있어 아래에서 찾아본다
    try:
        # create로 확인하면 조회에 잠깐 안 보일 때 하나 더 만들 수 있어 find만 쓴다
        row = row or records.find(database, key, source_id=source_id)
        if row is None:
            raise ManualRequiredError(f"{database}에 보낸 행이 보이지 않습니다. 확인하세요.")
        _same_content(database, row, values)
        page_id = _page_id(row, database)
        if claim.external_id not in (None, page_id):
            raise ManualRequiredError(f"{database}의 행이 기록한 행과 다릅니다. 확인하세요.")
    except ManualRequiredError:
        resources.unknown(claim)
        raise
    resources.done(claim, page_id, row["url"])
    return row

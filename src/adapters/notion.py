"""Notion MCP 연결. 로그인은 사람이 한 번 하고, 그 뒤에는 저장한 토큰을 갱신해 쓴다."""

import asyncio
import json
import math
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any

from fastmcp import Client
from fastmcp.client.auth import OAuth
from key_value.aio.stores.filetree import (
    FileTreeStore,
    FileTreeV1CollectionSanitizationStrategy,
    FileTreeV1KeySanitizationStrategy,
)

from adapters.mcp_call import UnreadableAnswerError, call, is_id, run
from common.config import optional, require
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.private_folder import make_private_folder
from ports.records import (
    CreatePreconditionFailed,
    Database,
    Key,
    PublicationWriteGuard,
    RelatedRowGuard,
    ScheduleExpectation,
    Values,
)

# 로그인 토큰을 함께 보내므로 설정으로 바꿀 수 없게 고정한다
URL = "https://mcp.notion.com/mcp"

# docs/architecture/data-storage-schema.md 3절의 컬럼.
# 값은 `형식 선택지...` 또는 `relation 연결할 DB`다.
# 선택지가 없는 select는 값 목록이 정해지지 않은 컬럼이다
COLUMNS = {
    "NOTION_DOCUMENTS_DATA_SOURCE_ID": {
        "Title": "title",
        "Document ID": "text",
        "Drive File ID": "text",
        "Content Hash": "text",
        "Review Reason": "text",
        "Version": "number",
        "Drive URL": "url",
        "Author": "person",
        "Created At": "created_time",
        "Updated At": "last_edited_time",
        "Type": "select RAW NORMALIZED",
        "Category": "select",
        "Keywords": "multi_select",
        "Review Status": "select READY REJECT HOLD SKIP",
        "Version Status": "select DRAFT ACTIVE SUPERSEDED",
        "Source Documents": "relation NOTION_DOCUMENTS_DATA_SOURCE_ID",
        "Previous Version": "relation NOTION_DOCUMENTS_DATA_SOURCE_ID",
    },
    "NOTION_PERSONAS_DATA_SOURCE_ID": {
        "Name": "title",
        "Persona ID": "text",
        "Drive File ID": "text",
        "Content Hash": "text",
        "Voice ID": "text",
        "Version": "number",
        "Drive URL": "url",
        "Owner": "person",
        "Created At": "created_time",
        "Role": "select COMMON INDIVIDUAL",
        "Status": "select DRAFT ACTIVE SUPERSEDED",
        "Previous Version": "relation NOTION_PERSONAS_DATA_SOURCE_ID",
    },
    "NOTION_STORYBOARDS_DATA_SOURCE_ID": {
        "Title": "title",
        "Candidate ID": "text",
        "Run ID": "text",
        "Drive File ID": "text",
        "Content Hash": "text",
        "Template Version": "text",
        "Prompt Version": "text",
        "Rubric Version": "text",
        "Evaluation Reason": "text",
        "Langfuse Trace ID": "text",
        "Review Comment": "text",
        "Version": "number",
        "Evaluation Score": "number",
        "Drive URL": "url",
        "Langfuse URL": "url",
        "Reviewer": "person",
        "Reviewed At": "date",
        "Created At": "created_time",
        "Mode": "select pilot",
        "Verdict": "select PASS REVISE EXCLUDE HOLD",
        "Selection Status": "select PENDING SELECTED NOT_SELECTED REJECTED",
        "Sync Status": "select PENDING PROCESSING SYNCED FAILED UNKNOWN",
        "Source TIL": "relation NOTION_DOCUMENTS_DATA_SOURCE_ID",
        "Persona": "relation NOTION_PERSONAS_DATA_SOURCE_ID",
    },
    "NOTION_PUBLICATIONS_DATA_SOURCE_ID": {
        "Title": "title",
        "Publication ID": "text",
        "Run ID": "text",
        "Video ID": "text",
        "Drive File ID": "text",
        "Drive Folder ID": "text",
        "Video Hash": "text",
        "Review Comment": "text",
        "Caption": "text",
        "Buffer Channel ID": "text",
        "Buffer Asset ID": "text",
        "Buffer Post ID": "text",
        "Error Summary": "text",
        "Video Version": "number",
        "Video URL": "url",
        "Instagram URL": "url",
        "Reviewed By": "person",
        "Scheduled At": "date",
        "Reviewed At": "date",
        "Synced At": "date",
        "Retain Until": "date",
        "Published At": "date",
        "Created At": "created_time",
        "Review Decision": "select PENDING APPROVED REJECTED",
        "Channel": "select",
        "Sync Status": "select PENDING PROCESSING SYNCED FAILED UNKNOWN",
        "Storage Status": "select PENDING APPROVED REJECTED TRASHED UNKNOWN",
        "Publish Status": (
            "status NOT_STARTED READY_TO_SCHEDULE SCHEDULED PUBLISHED CANCELLED FAILED UNKNOWN"
        ),
        "Storyboard": "relation NOTION_STORYBOARDS_DATA_SOURCE_ID",
        "Previous Version": "relation NOTION_PUBLICATIONS_DATA_SOURCE_ID",
    },
}
DATA_SOURCES = tuple(COLUMNS)


class _SavedLogin(OAuth):
    """저장한 로그인만 쓴다. 실행 중인 노드가 브라우저를 열고 기다리지 않게 한다."""

    async def redirect_handler(self, authorization_url: str) -> None:
        raise FatalError("Notion 로그인이 필요합니다. `python -m adapters.notion`을 실행하세요.")


def connect(login: bool = False) -> Client[Any]:
    mode = optional("NOTION_MCP_MODE", "").strip().lower()
    if mode == "local":
        # 자체 MCP 서버에는 Notion OAuth 토큰을 보내지 않는다
        local_url = optional(
            "NOTION_LOCAL_MCP_URL", optional("MCP_SERVER_URL", "http://127.0.0.1:8000/mcp")
        )
        auth_token = optional("MCP_AUTH_TOKEN", "")
        return Client(local_url, auth=auth_token) if auth_token else Client(local_url)
    if mode not in ("", "oauth"):
        raise FatalError("NOTION_MCP_MODE는 비우거나 oauth, local 중 하나여야 합니다.")
    folder = Path(optional("NOTION_TOKEN_DIR", "secrets/notion"))
    # 갱신 토큰이 들어 있어 본인만 열 수 있게 한다
    make_private_folder(folder)
    folder.chmod(0o700)
    auth = (OAuth if login else _SavedLogin)(
        client_name="ReelForge",
        token_storage=FileTreeStore(
            data_directory=folder,
            # 저장 키가 https://로 시작해서 파일 이름에 쓸 수 있게 바꾼다
            key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(folder),
            collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(folder),
        ),
        callback_port=8976,  # 처음 등록한 주소로만 돌아올 수 있어 포트를 고정한다
    )
    return Client(URL, auth=auth)


# shortcut: 프로세스 하나 안에서만 막는다, Notion을 부르는 프로세스를 늘리면 DB 잠금으로 바꾼다
_LOGIN_LOCK = Lock()


def _run[T](work: Callable[[Client[Any]], Awaitable[T]]) -> T:
    """Notion 연결은 한 번에 하나만 연다.

    갱신 토큰은 쓸 때마다 바뀌고, 이미 바뀐 토큰을 다시 보내면 Notion이 로그인을 끊을 수 있다.
    https://developers.notion.com/guides/mcp/build-mcp-client
    """
    with _LOGIN_LOCK:
        return run(connect, work)


# 행 하나가 판본 하나다. 상태는 이 두 컬럼으로 정확한 판본을 가리킬 때만 바꾼다
_IDENTITY: dict[Database, tuple[str, str]] = {
    "Documents": ("Document ID", "Version"),
    "Personas": ("Persona ID", "Version"),
    "Storyboards": ("Candidate ID", "Version"),
    "Publications": ("Video ID", "Video Version"),
}

# 판본마다 정해져 바뀌지 않는 컬럼. 이미 있는 행을 다시 쓸 때 비교한다.
# 상태나 메모는 만든 뒤에 바뀌므로 넣지 않는다
_FIXED: dict[Database, tuple[str, ...]] = {
    "Documents": ("Type", "Drive File ID", "Content Hash", "Source Documents", "Previous Version"),
    "Personas": ("Drive File ID", "Content Hash", "Drive URL", "Previous Version"),
    "Storyboards": ("Run ID", "Drive File ID", "Content Hash", "Source TIL", "Persona"),
    "Publications": ("Drive File ID", "Video Hash", "Storyboard", "Previous Version"),
}
_DRIVE_LINK = re.compile(
    r"https://drive\.google\.com/file/d/([A-Za-z0-9_-]+)(?:/view)?/?(?:\?[^\s#]*)?"
)
# 행을 만들지 않고 거절한 것이 분명한 코드. 그 밖의 오류는 만들어졌을 수 있다고 본다
# https://developers.notion.com/reference/status-codes
_REFUSALS: dict[str, type[ReelforgeError]] = {
    "validation_error": FatalError,
    "unauthorized": FatalError,
    "restricted_resource": FatalError,
    "object_not_found": FatalError,
    "rate_limited": RetryableError,
}
# 요금제에 따라 시간당 정해진 조회 횟수를 다 쓴 것. 조회에만 있다고 안내돼 쓰기에는 넣지 않는다
# https://developers.notion.com/guides/mcp/tools-databases-reference
_QUERY_REFUSALS = _REFUSALS | {"usage_limit_reached": RetryableError}
_READ_BACK_WAITS = (0, 1, 3)  # 방금 쓴 값은 늦게 보일 수 있다
# 한 번 적으면 실제로 일어난 일의 기록이라 다른 값으로 덮어쓰지 않는다
_PUBLISH_RECORD = ("Buffer Post ID", "Instagram URL", "Published At")
# 예약을 보내기 전의 상태. CANCELLED와 FAILED도 예약이 남아 있지 않다는 근거가 없어 넣지 않는다
_NOT_BOOKED = ("NOT_STARTED", "READY_TO_SCHEDULE")


class NotionRecords:
    """ports.records.RecordStore를 Notion MCP로 채운다."""

    supports_publication_write_guard = True

    def source_id(self, database: Database) -> str:
        return _same_id(_source_id(database))

    def find(
        self, database: Database, key: Key, *, source_id: str | None = None
    ) -> dict[str, Any] | None:
        query = _query(database, key)
        _check_source(database, query, source_id)
        return _run(lambda client: _find(client, query, key))

    def read(self, database: Database, key: Key, page_id: str) -> dict[str, Any]:
        query = _query(database, key)
        return _run(lambda client: _read_page(client, query, key, page_id))

    def create(
        self,
        database: Database,
        values: Values,
        *,
        source_id: str | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        key = _create_key(database, values)
        query = _query(database, key)
        # 설정은 _query에서 한 번만 읽는다. 도중에 바뀌어도 찾은 곳에만 만든다
        source = query["data_source_url"].removeprefix("collection://")
        parent = {"type": "data_source_id", "data_source_id": source}

        async def work(client: Client[Any]) -> dict[str, Any]:
            if row := await _find(client, query, key):
                return _same_content(database, row, values)
            if isinstance(before_write, RelatedRowGuard):
                related = _query(before_write.database, before_write.key)
                _check_source(before_write.database, related, before_write.source_id)
                try:
                    before_write.validate(await _find(client, related, before_write.key))
                except ManualRequiredError as error:
                    raise CreatePreconditionFailed(str(error)) from None
                before_write.before_write()
            elif before_write:
                before_write()  # 연결 순서를 기다리는 사이에 작업을 놓쳤으면 만들지 않는다
            page = {"parent": parent, "pages": [{"properties": dict(values)}]}
            # 뒤에서 바로 조회하므로 다 만든 뒤에 응답하게 한다
            answer = await call(
                client,
                "notion-create-pages",
                page | {"allow_async": False},
                unsure=True,
                refusals=_REFUSALS,
            )
            pages = answer.get("pages")
            made = pages[0] if isinstance(pages, list) and len(pages) == 1 else None
            if not isinstance(made, dict) or not is_id(made.get("id")):
                raise ManualRequiredError(
                    f"{database}에 만든 행의 ID를 받지 못했습니다. 확인하세요."
                )
            row = await _read_back(client, database, query, key, made["id"], {})
            return _same_content(database, row, values)

        _check_source(database, query, source_id)
        return _run(work)

    def set_status(
        self,
        database: Database,
        key: Key,
        column: str,
        value: str,
        *,
        page_id: str | None = None,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        kind, *options = COLUMNS[_env_name(database)].get(column, "없음").split()
        if kind not in ("select", "status") or value not in options:
            raise FatalError(f"{database}의 {column}에 넣을 수 없는 값입니다: {value}")
        if _identity(database, key) != key:
            raise FatalError("상태를 바꿀 행은 ID와 버전으로만 찾습니다.")
        query = _query(database, key)

        async def work(client: Client[Any]) -> None:
            row = await _find(client, query, key)
            if row is None:
                raise FatalError(f"{database}에서 상태를 바꿀 행을 찾지 못했습니다.")
            _check_page(row, page_id)
            if before_write is not None:
                before_write(row)
            if row.get(column) == value:
                return
            # 같은 값을 다시 넣어도 결과가 같아, 응답을 잃으면 다시 해도 된다
            try:
                await call(
                    client,
                    "notion-update-page",
                    {
                        "page_id": row["url"],
                        "command": "update_properties",
                        "properties": {column: value},
                    },
                    refusals=_REFUSALS,
                )
            except UnreadableAnswerError:
                pass  # 처리한 뒤의 응답이라 이미 바뀌었을 수 있어 아래에서 읽어 본다
            await _read_back(client, database, query, key, row["url"], {column: value})

        _run(work)

    def set_publish_info(
        self,
        key: Key,
        values: Mapping[str, str | datetime | None],
        *,
        page_id: str | None = None,
        expected_scheduled_at: ScheduleExpectation | None = None,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        database: Database = "Publications"
        if _identity(database, key) != key:
            raise FatalError("게시 정보를 적을 행은 ID와 버전으로만 찾습니다.")
        if not values:
            raise FatalError("적을 게시 정보가 없습니다.")
        # 기존 시각을 대조하며 None을 넘기면 그 시각을 비운다
        clear = (
            isinstance(expected_scheduled_at, datetime) and values.get("Scheduled At", 0) is None
        )
        if expected_scheduled_at is not None and values.get("Scheduled At") is None and not clear:
            raise FatalError("예약 시각을 바꿀 때만 기존 시각을 대조할 수 있습니다.")
        for column, value in values.items():
            if column not in ("Scheduled At", *_PUBLISH_RECORD):
                raise FatalError(f"게시 정보로 적을 수 없는 컬럼입니다: {column}")
            spec = COLUMNS[_env_name(database)][column]
            if value is None:
                continue
            if isinstance(value, datetime):
                fits = spec == "date" and value.utcoffset() is not None
            else:
                fits = _fits(spec, value)
            if not fits:
                raise FatalError(f"{database}의 {column}에 넣을 수 없는 값입니다.")
        query = _query(database, key)

        async def work(client: Client[Any]) -> None:
            row = await _find(client, query, key)
            if row is None:
                raise FatalError(f"{database}에서 게시 정보를 적을 행을 찾지 못했습니다.")
            _check_page(row, page_id)
            if expected_scheduled_at is not None:
                if expected_scheduled_at == "empty":
                    matches = all(
                        row.get(column) in (None, "")
                        for column in (
                            "Scheduled At",
                            "date:Scheduled At:start",
                            "date:Scheduled At:end",
                        )
                    )
                else:
                    matches = _holds(row, "Scheduled At", expected_scheduled_at) or (
                        clear and _holds(row, "Scheduled At", None)
                    )
                if not matches:
                    raise ManualRequiredError(
                        "쓰기 전에 Notion 예약 시각이 바뀌었습니다. 다시 승인받으세요."
                    )
            wanted = {
                column: value
                for column, value in values.items()
                if value is not None or (clear and column == "Scheduled At")
            }
            new = {
                column: value for column, value in wanted.items() if not _holds(row, column, value)
            }
            recorded = {column for column in _PUBLISH_RECORD if _shown(row, column)}
            if wrong := recorded & new.keys():
                raise ManualRequiredError(
                    f"{database}에 이미 적힌 기록과 다릅니다: {', '.join(sorted(wrong))}"
                )
            # 상태가 늦게 바뀌었거나 읽히지 않아도 예약된 시각을 바꾸지 않는다
            if "Scheduled At" in new and (recorded or row.get("Publish Status") not in _NOT_BOOKED):
                raise ManualRequiredError(
                    "예약이 없는 것이 분명하지 않아 Scheduled At을 고치지 않았습니다. 확인하세요."
                )
            # 일정이나 기존 예약 근거의 충돌을 미전송 영상 불일치보다 먼저 처리한다.
            if before_write is not None:
                before_write(row)
            if not new:
                return
            properties: dict[str, Any] = {}
            for column, value in new.items():
                if value is None:
                    properties[f"date:{column}:start"] = None
                elif isinstance(value, datetime):
                    start = value.astimezone(UTC).isoformat(timespec="seconds")
                    properties[f"date:{column}:start"] = start
                    properties[f"date:{column}:is_datetime"] = 1
                else:
                    properties[column] = value
            try:
                await call(
                    client,
                    "notion-update-page",
                    {
                        "page_id": row["url"],
                        "command": "update_properties",
                        "properties": properties,
                    },
                    unsure=True,
                    refusals=_REFUSALS,
                )
            except ManualRequiredError:
                pass  # 답을 잃었어도 바뀌었을 수 있어 아래에서 읽어 본다
            # 그사이 다른 실행이 바꿨을 수 있어 새로 적은 컬럼만 보지 않는다
            await _read_back(client, database, query, key, row["url"], wanted)

        _run(work)


def _env_name(database: Database) -> str:
    return f"NOTION_{database.upper()}_DATA_SOURCE_ID"


def _source_id(database: Database) -> str:
    return require(_env_name(database)).removeprefix("collection://")


def _check_source(database: Database, query: dict[str, Any], source_id: str | None) -> None:
    if source_id is not None and _same_id(source_id) != _same_id(query["data_source_url"]):
        raise FatalError(f"{database}의 데이터 소스가 작업을 등록할 때와 바뀌었습니다.")


def _identity(database: Database, values: Values) -> Key:
    id_column, version_column = _IDENTITY[database]
    logical_id, version = values.get(id_column), values.get(version_column)
    if not (isinstance(logical_id, str) and logical_id.strip()) or not (
        type(version) is int and version >= 1
    ):
        raise FatalError(f"{database}의 행에는 {id_column}와 {version_column}이 있어야 합니다.")
    return {id_column: logical_id, version_column: version}


def _create_key(database: Database, values: Values) -> Key:
    """잘못된 요청이 같은 키의 저장을 막지 않도록 작업 등록 전에 검사한다."""
    key = _identity(database, values)
    columns = COLUMNS[_env_name(database)]
    for column, value in values.items():
        if not _fits(columns.get(column, "없음"), value):
            raise FatalError(f"{database}의 {column}에 넣을 수 없는 값입니다.")
    if not any(columns[column] == "title" for column in values):
        raise FatalError(f"{database}에 만들 행의 제목이 없습니다.")
    optional_columns = {"Previous Version"}  # 첫 판본에는 없다
    if values.get("Type") == "RAW":
        optional_columns.add("Source Documents")
    if missing := set(_FIXED[database]) - optional_columns - values.keys():
        raise FatalError(f"{database}에 꼭 필요한 값이 없습니다: {', '.join(sorted(missing))}")
    for column in {"Content Hash", "Video Hash"} & values.keys():
        if not re.fullmatch(r"[0-9a-f]{64}", str(values[column])):
            raise FatalError(f"{database}의 {column}는 소문자 SHA-256 64자리여야 합니다.")
    if "Drive URL" in values:
        link = _DRIVE_LINK.fullmatch(str(values["Drive URL"]))
        # 콘티의 Drive File ID는 JSON이고 링크는 Markdown이라 서로 다른 파일이다
        if not link or (database != "Storyboards" and link[1] != values["Drive File ID"]):
            raise FatalError(f"{database}의 Drive URL이 저장한 Drive 파일의 링크가 아닙니다.")
    previous = values.get("Previous Version", [])
    assert isinstance(previous, list)  # _fits가 확인했다
    first = key[_IDENTITY[database][1]] == 1
    # 문서와 영상은 저장하지 못한 판본이 있을 수 있어 이전 판본이 없어도 받는다
    missing_previous = database == "Personas" and not first and not previous
    if missing_previous or len(previous) > 1 or (first and previous):
        raise FatalError(
            f"{database}의 Previous Version은 첫 판본이면 비우고, 다음부터는 직전 판본 하나입니다."
        )
    return key


def _fits(spec: str, value: object) -> bool:
    """컬럼에 넣을 수 있는 값인가. 사람, 날짜, 선택지를 정하지 않은 컬럼은 아직 받지 않는다."""
    kind, *options = spec.split()
    if kind == "number":
        return type(value) in (int, float) and math.isfinite(value)  # type: ignore[arg-type]
    if kind == "relation":
        return isinstance(value, list) and bool(value) and all(map(is_id, value))
    if not isinstance(value, str) or not value.strip():
        return False
    if kind == "url":
        return value.startswith("https://")
    return kind in ("title", "text") or (kind in ("select", "status") and value in options)


def _shown(row: dict[str, Any], column: str) -> Any:
    """행에 보이는 값. 날짜가 `date:컬럼:start` 대신 컬럼 이름으로 와도 빈 값으로 보지 않는다."""
    return row.get(f"date:{column}:start") or row.get(column)


def _holds(row: dict[str, Any], column: str, value: str | datetime | None) -> bool:
    shown = _shown(row, column)
    if value is None:
        names = (column, f"date:{column}:start", f"date:{column}:end")
        return all(row.get(name) in (None, "") for name in names)
    if not isinstance(value, datetime):
        return bool(shown == value)
    try:
        moment = datetime.fromisoformat(str(shown))
    except ValueError:
        return False
    # Notion은 날짜 컬럼의 초를 버릴 수 있어 분까지만 비교한다. 시간대가 없으면 같다고 보지 않는다
    same = moment.replace(second=0, microsecond=0) == value.replace(second=0, microsecond=0)
    return same and not row.get(f"date:{column}:end")


def _fixed(database: Database, values: Mapping[str, Any]) -> dict[str, Any]:
    """바뀌지 않는 컬럼의 값. 연결한 페이지는 순서와 주소 모양이 달라도 같은 값이 된다."""
    columns = COLUMNS[_env_name(database)]
    return {
        name: sorted(_page_ids(values.get(name)))
        if columns[name].startswith("relation")
        else values.get(name)
        for name in _FIXED[database]
    }


def _same_content(database: Database, row: dict[str, Any], values: Values) -> dict[str, Any]:
    old, new = _fixed(database, row), _fixed(database, values)
    wrong = [name for name in new if old[name] != new[name]]
    # _FIXED에 넣으면 작업 해시가 바뀌어 이미 끝낸 문서가 막힌다. 빈 링크는 다른 파일이 아니다
    if database == "Documents" and "Drive URL" in values and row.get("Drive URL"):
        link = _DRIVE_LINK.fullmatch(str(row["Drive URL"]))
        if not link or link[1] != values["Drive File ID"]:
            wrong.append("Drive URL")
    if wrong:
        raise ManualRequiredError(
            f"{database}의 같은 버전에 다른 내용이 있습니다: {', '.join(wrong)}"
        )
    return row


def _page_ids(value: object) -> set[str]:
    """연결한 페이지들의 ID. 같은 페이지도 주소 모양이 달라 ID만 꺼내 비교한다."""
    if isinstance(value, str):  # 목록을 JSON 글로 줄 수도 있다
        try:
            value = json.loads(value)
        except ValueError:
            value = [value]
    pages = value if isinstance(value, list) else [value] if value else []
    ids = set()
    for page in map(str, pages):
        found = re.search(r"[0-9a-f]{32}$", re.split(r"[?#]", page)[0].replace("-", "").lower())
        ids.add(found[0] if found else page)
    return ids


def _page_id(row: dict[str, Any], place: str) -> str:
    """행의 주소에 있는 페이지 ID 하나. 하나로 알 수 없으면 ManualRequiredError다."""
    url = row.get("url")
    page_id, *others = _page_ids(url) or {""}
    # _page_ids는 ID를 찾지 못하면 받은 글자를 그대로 돌려준다
    if not isinstance(url, str) or others or not re.fullmatch(r"[0-9a-f]{32}", page_id):
        raise ManualRequiredError(f"{place}의 행에서 페이지 ID를 알 수 없습니다. 확인하세요.")
    return page_id


# 하이픈 없는 ID나 UUID, 또는 그 ID로 끝나는 Notion 주소. 주소 뒤에는 ?나 #만 더 붙을 수 있다
_PAGE = re.compile(
    r"(https://(?:app\.notion\.com/p|www\.notion\.so)/)?"
    r"((?i:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}))"
    r"(?(1)(?:[?#].*)?)"
)


def _check_page(row: dict[str, Any], page_id: str | None) -> None:
    """키가 같아도 부르는 쪽이 아는 페이지가 아니면 쓰지 않는다. page_id가 None이면 보지 않는다."""
    if page_id is None:
        return
    found = _PAGE.fullmatch(page_id)
    if found is None or _same_id(found[2]) != _page_id(row, "Notion"):
        raise ManualRequiredError("Notion에서 찾은 행이 요청한 페이지와 다른 행입니다. 확인하세요.")


def _query(database: Database, key: Key) -> dict[str, Any]:
    name = _env_name(database)
    if not key:
        raise FatalError("찾을 행의 컬럼 값이 없습니다.")
    filters = []
    for column, value in key.items():
        kind = COLUMNS[name].get(column, "없음").split()[0]
        if kind not in ("title", "text", "number"):
            raise FatalError(f"{database}의 {column}으로는 행을 찾을 수 없습니다.")
        filters.append(
            {
                "type": "property",
                "property": column,
                "propertyType": kind,
                "operator": "number_equals" if kind == "number" else "string_is",
                "value": {"type": "exact", "value": value},
            }
        )
    return {
        "mode": "rows",
        "data_source_url": f"collection://{_source_id(database)}",
        "filter": {"type": "group", "operator": "and", "filters": filters},
        "limit": 2,
    }


def _unescaped(row: dict[str, Any]) -> dict[str, Any]:
    """Notion이 글의 특수 문자 앞에 붙인 역슬래시를 뗀다. `_`와 `:`에도 붙는다."""
    return {
        name: re.sub(r"\\([\\*~`$\[\]<>{}|^_:])", r"\1", value) if isinstance(value, str) else value
        for name, value in row.items()
    }


async def _find(client: Client[Any], query: dict[str, Any], key: Key) -> dict[str, Any] | None:
    data = await call(
        client, "notion-query-data-sources", {"data": query}, refusals=_QUERY_REFUSALS
    )
    rows, has_more = data.get("results"), data.get("has_more")
    if not isinstance(rows, list) or not isinstance(has_more, bool):
        raise FatalError("Notion 조회 응답 형식이 예상과 다릅니다.")
    if len(rows) > 1 or has_more:
        raise ManualRequiredError("Notion에 조건이 같은 행이 여러 개 있습니다.")
    if not rows:
        return None
    row = _unescaped(rows[0])
    # 필터가 무시되면 엉뚱한 행을 고칠 수 있어 받은 값도 대조한다
    if any(str(row.get(name)) != str(value) for name, value in key.items()):
        raise FatalError("Notion이 돌려준 행이 찾는 행과 다릅니다.")
    _page_id(row, "Notion")
    # 조회 결과에는 실제 부모가 없고 그 뒤에 바뀌었을 수도 있어, 직접 읽은 값으로만 판단하고 쓴다
    return await _read_page(client, query, key, row["url"])


async def _read_page(
    client: Client[Any], query: dict[str, Any], key: Key, page: str
) -> dict[str, Any]:
    """페이지를 ID로 직접 읽은 컬럼 값. 시간당 조회 한도를 쓰지 않는다.

    요청한 페이지, 조회한 데이터 소스, 찾는 행이 아니거나, 휴지통에 있거나, 모르는 형식이면
    ManualRequiredError다.
    """
    unreadable = "Notion 페이지의 응답 형식이 예상과 다릅니다. 확인하세요."
    try:
        data = await call(client, "notion-fetch", {"id": page}, refusals=_QUERY_REFUSALS)
    except UnreadableAnswerError:
        raise ManualRequiredError(unreadable) from None
    try:
        # 본문이나 컬럼 값에 같은 태그가 있어도 속지 않게 맨 앞부터 순서대로만 읽는다
        head, _, rest = data["text"].partition("</ancestor-path>")
        found = re.match(
            r'[^<]*<page url="([^"]+)"([^>]*)>\s*'
            r'<ancestor-path>\s*<parent-data-source url="(collection://[^"]+)"',
            head,
        )
        start = re.match(r"\s*<properties>\s*", rest)
        if data["metadata"]["type"] != "page" or found is None or start is None:
            raise ValueError
        if re.search("<(properties|content)>", head):  # 맨 앞의 태그가 아니라 값이나 본문의 글이다
            raise ValueError
        row, end = json.JSONDecoder().raw_decode(rest, start.end())
        if not isinstance(row, dict) or not re.match(r"\s*</properties>", rest[end:]):
            raise ValueError
        row = _unescaped(row)
        same = (
            _page_ids(data["url"]) == _page_ids(found[1]) == _page_ids(page)
            and _same_id(found[3]) == _same_id(query["data_source_url"])
            and all(str(row.get(name)) == str(value) for name, value in key.items())
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ManualRequiredError(unreadable) from None
    if not same:
        raise ManualRequiredError("Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요.")
    # 휴지통에 있어도 내용이 그대로 온다. 2026-12-29에 실제 응답으로 확인했다
    if re.search(r"\sdeleted\b", found[2]):
        raise ManualRequiredError("Notion에서 찾는 행이 휴지통에 있습니다. 확인하세요.")
    return row | {"url": found[1]}


async def _read_back(
    client: Client[Any],
    database: Database,
    query: dict[str, Any],
    key: Key,
    page: str,
    wanted: Mapping[str, str | datetime | None],
) -> dict[str, Any]:
    """쓴 페이지를 다시 읽어 wanted가 모두 보이는지 확인한다.

    이미 쓴 뒤라 확인하지 못하면 모두 ManualRequiredError다.
    """
    problem = f"적은 정보가 요청과 다르게 보입니다: {', '.join(wanted)}"
    for wait in _READ_BACK_WAITS:
        await asyncio.sleep(wait)
        try:
            row = await _read_page(client, query, key, page)
        except FatalError as error:  # 방금 만든 페이지는 아직 없다고 나올 수 있다
            problem = str(error)
            continue
        except ReelforgeError as error:
            raise ManualRequiredError(f"{database}에 쓴 결과를 확인하세요. {error}") from None
        if all(_holds(row, column, value) for column, value in wanted.items()):
            return row
    raise ManualRequiredError(f"{database}에 쓴 결과를 확인하세요. {problem}")


def _same_id(value: str) -> str:
    """하이픈이 있든 없든 같은 ID로 비교한다."""
    return value.removeprefix("collection://").replace("-", "").lower()


def _read_columns(text: str, name: str, ids: dict[str, str]) -> dict[str, set[str]]:
    """notion-fetch 응답에서 컬럼마다 형식과 선택지(또는 연결한 DB)를 꺼낸다."""
    names = {_same_id(source_id): db for db, source_id in ids.items()}
    state = re.search(
        r"<data-source-state>(.*?)</data-source-state>", json.loads(text)["text"], re.DOTALL
    )
    if state is None:
        raise ValueError
    source = json.loads(state[1])
    if _same_id(source["url"]) != _same_id(ids[name]):
        raise FatalError(f"{name}로 요청했는데 다른 DB가 응답했습니다. ID를 확인하세요.")
    columns = {}
    for title, column in source["schema"].items():
        found = {column["type"]}
        if column["type"] == "relation":
            found.add(names.get(_same_id(column["dataSourceUrl"]), "다른 DB"))
        for options in [column.get("options", []), *column.get("groups", {}).values()]:
            found |= {option["name"] for option in options}
        columns[title] = found
    return columns


def _differences(name: str, actual: dict[str, set[str]]) -> list[str]:
    """문서와 다른 컬럼. 사람이 더 만든 컬럼은 문제 삼지 않는다."""
    wrong = []
    for column, spec in COLUMNS[name].items():
        expected = set(spec.split())
        found = actual.get(column, set())
        undecided = spec in ("select", "multi_select")
        if not (expected <= found if undecided else expected == found):
            wrong.append(column)
    return wrong


async def check(login: bool = False) -> None:
    """네 DB의 컬럼이 문서와 같은지 본다. 읽기만 한다."""
    ids = {name: require(name) for name in DATA_SOURCES}
    if len({_same_id(source_id) for source_id in ids.values()}) < len(ids):
        raise FatalError("NOTION_ 데이터 소스 ID가 서로 같습니다. DB마다 다른 ID를 넣으세요.")
    client = connect(login)
    try:
        async with asyncio.timeout(300 if login else 60), client:
            for name, source_id in ids.items():
                result = await client.call_tool(
                    "notion-fetch", {"id": f"collection://{source_id}"}, raise_on_error=False
                )
                if result.is_error:
                    raise FatalError(f"{name}를 읽지 못했습니다. ID와 공유 권한을 확인하세요.")
                content: Any = result.content[0] if result.content else None
                try:
                    actual = _read_columns(content.text, name, ids)
                except (AttributeError, KeyError, TypeError, ValueError):
                    raise FatalError(
                        f"{name}의 응답 형식이 예상과 달라 컬럼을 확인하지 못했습니다."
                    ) from None
                if wrong := _differences(name, actual):
                    raise FatalError(f"{name}의 컬럼이 문서와 다릅니다: {', '.join(wrong)}")
    except ReelforgeError:
        raise
    except Exception as error:
        # 원래 문구에 토큰이 섞일 수 있어 종류만 남긴다
        raise RetryableError(f"Notion MCP 호출 실패: {type(error).__name__}") from None


def main() -> None:
    try:
        asyncio.run(check(login=True))
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None
    print(f"Notion 연결 확인: DB {len(DATA_SOURCES)}개의 컬럼이 문서와 같음")


if __name__ == "__main__":
    main()

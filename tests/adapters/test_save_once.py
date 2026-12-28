"""재시작, 동시 실행, 응답 유실에도 파일과 행은 하나다. 시험용 DB는 CI에만 있다."""

import hashlib
import json
import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from typing import Any, cast

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from test_service_adapters import DRIVE_URL, FIXED, NEW_URL, FakeNotion  # type: ignore[import-not-found]

from adapters import migrate, notion, resources, save_once
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
PAGE = "26ab1f9f4c5f80b18d3bd10a6b1d2f4e"
OTHER_PAGE = "36ab1f9f4c5f80b18d3bd10a6b1d2f4e"
SOURCE = "46ab1f9f-4c5f-80b1-8d3b-d10a6b1d2f4e"
OTHER_SOURCE = "56ab1f9f-4c5f-80b1-8d3b-d10a6b1d2f4e"
URL = "https://www.notion.so/" + PAGE


class Killed(BaseException):
    """그 줄에서 프로그램이 죽은 것."""


class Service:
    """가짜 Drive와 Notion. before는 저장하기 전에, after는 저장한 뒤에 낼 오류다."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        self.target = "bef50_" + os.urandom(4).hex()
        self.made: list[dict[str, Any]] = []
        self.before: list[BaseException] = []
        self.after: list[BaseException] = []
        self.finding: list[BaseException] = []
        self.naming: list[BaseException] = []  # 파일 ID를 받다가 낼 오류
        self.checked: list[Callable[[], None]] = []  # 확인에 성공한 직후에 일어날 일
        self.sent = 0  # 만들어 달라고 한 횟수
        self.source = SOURCE  # 지금 설정된 데이터 소스
        self.pages = [PAGE]
        self.address: dict[str, Any] = {"url": URL}  # 새로 만든 행의 주소

    def _make(self, item: dict[str, Any], same: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        self.sent += 1
        if self.before:
            raise self.before.pop()
        found = next(filter(same, self.made), None)
        if not found:
            time.sleep(0.05)  # 동시에 부르면 둘 다 없다고 보게 한다
            self.made.append(found := item)
        if self.after:
            raise self.after.pop()
        return found

    def new_file_id(self) -> str:
        if self.naming:
            raise self.naming.pop()
        return "file-" + os.urandom(4).hex()

    def save_document(self, content: bytes, sha256: str, **values: Any) -> None:
        item = values | {"content": content}
        if self._make(item, lambda made: made["file_id"] == item["file_id"]) != item:
            raise ManualRequiredError("다른 내용")

    def check_document(self, sha256: str, **values: Any) -> None:
        if self.finding:
            raise self.finding.pop()
        for made in self.made:
            found = made | {"content": hashlib.sha256(made["content"]).hexdigest()}
            if found == values | {"content": sha256}:
                if self.checked:
                    self.checked.pop()()
                return
        raise ManualRequiredError("없거나 다른 내용")

    def source_id(self, database: str) -> str:
        return notion._same_id(self.source)

    def find(
        self, database: str, key: dict[str, Any], *, source_id: str | None = None
    ) -> dict[str, Any] | None:
        assert source_id == self.source_id(database)
        if self.finding:
            raise self.finding.pop()
        rows = [row for row in self.made if key.items() <= row.items()]
        if len(rows) > 1:
            raise ManualRequiredError("여러 개")
        if self.checked:
            self.checked.pop()()
        return rows[0] if rows else None

    def create(
        self,
        database: str,
        values: dict[str, Any],
        *,
        source_id: str | None = None,
        before_write: Callable[[], None],
    ) -> dict[str, Any]:
        assert source_id == self.source_id(database)
        before_write()
        # Notion이 중복을 막아 준다는 근거가 없어, 부를 때마다 새 행이 생긴다고 본다
        return self._make(values | self.address, lambda row: False)

    def run(self, content: str = "a") -> str:
        """저장하고 외부 ID를 돌려준다."""
        if self.provider == "drive":
            return save_once.save_document(
                cast(Any, self),
                content.encode(),
                kind="text/markdown",
                folder_id="folder-1",
                name="v001.md",
                resource_type="til_normalized",
                target_id=self.target,
                version=1,
            )
        values: dict[str, Any] = {"Title": "제목", "Document ID": self.target, "Version": 1}
        values |= {"Type": "NORMALIZED", "Drive File ID": "file-1"}
        values |= {"Content Hash": hashlib.sha256(content.encode()).hexdigest()}
        values |= {"Source Documents": self.pages}
        assert save_once.create_row(cast(Any, self), "Documents", values)["url"] == URL
        return PAGE

    def saved(self) -> tuple[Any, ...]:
        with connect() as conn:
            rows = conn.execute(
                "select status, external_id from external_resources where operation_key like %s",
                (f"%:{self.target}:v1",),
            ).fetchall()
        return rows[0] if rows else (None, None)

    def expire(self) -> None:
        with connect() as conn:
            conn.execute(
                "update external_resources set claim_expires_at = now() - interval '1 second'"
                " where operation_key like %s and claim_expires_at is not null",
                (f"%:{self.target}:v1",),
            )

    def check(self, status: str, made: int) -> None:
        assert (self.saved()[0], len(self.made)) == (status, made)


@pytest.fixture(params=["drive", "notion"])
def service(request: pytest.FixtureRequest) -> Iterator[Service]:
    migrate.run()
    yield (made := Service(request.param))
    with connect() as conn:
        conn.execute(
            "delete from external_resources where operation_key like %s or operation_key = %s",
            (f"%:{made.target}:v1", f"notion:personas:{made.target}:v2"),
        )


only_drive = pytest.mark.parametrize("service", ["drive"], indirect=True)
only_notion = pytest.mark.parametrize("service", ["notion"], indirect=True)


@only_notion
@pytest.mark.parametrize(
    ("version", "column", "wrong"),
    [
        *[
            (1, "Drive URL", url)
            for url in (
                None,
                "",
                "https://",
                "https://drive.google.com",
                "https://drive.google.com/file/d/",
                "https://example.com/file/d/file-1/view",
                "https://drive.google.com@example.com/file/d/file-1/view",
                "https://drive.google.com/file/d/file-1/view 메모",
                "https://drive.google.com/file/d/file-2/view",  # 다른 파일의 링크
            )
        ],
        *[
            (1, "Content Hash", value)
            for value in (None, "", "bad-hash", "a" * 63, "a" * 65, "A" * 64, "g" * 64)
        ],
        (1, "Previous Version", [PAGE]),
        (2, "Previous Version", None),
        (2, "Previous Version", [PAGE, OTHER_PAGE]),
    ],
)
def test_invalid_persona_does_not_block_corrected_request(
    service: Service, monkeypatch: pytest.MonkeyPatch, version: int, column: str, wrong: Any
) -> None:
    fake = FakeNotion(monkeypatch, source="personas-fake")
    values = FIXED["Personas"] | {"Persona ID": service.target, "Version": version}
    if version > 1:
        values["Previous Version"] = [PAGE]
    invalid = values | {column: wrong}
    if wrong is None:
        del invalid[column]
    with pytest.raises(FatalError, match=column):
        save_once.create_row(notion.NotionRecords(), "Personas", invalid)
    assert fake.queries == fake.created == []
    assert resources.read(f"notion:personas:{service.target}:v{version}") is None
    assert save_once.create_row(notion.NotionRecords(), "Personas", values)["url"] == NEW_URL
    assert fake.created == [values]


@only_notion
@pytest.mark.parametrize("lost", [False, True])
def test_persona_version_is_saved_once(
    service: Service, monkeypatch: pytest.MonkeyPatch, lost: bool
) -> None:
    first = FIXED["Personas"] | {"Persona ID": service.target}
    fake = FakeNotion(monkeypatch, first | {"url": URL}, source="personas-fake")
    fake.lost = lost
    second = first | {
        "Version": 2,
        "Drive File ID": "file-2",
        "Drive URL": DRIVE_URL.replace("file-1", "file-2"),
        "Content Hash": "b" * 64,
        "Previous Version": [PAGE],
    }
    for _ in range(2):
        assert save_once.create_row(notion.NotionRecords(), "Personas", first)["url"] == URL
        row = save_once.create_row(notion.NotionRecords(), "Personas", second)
        assert row == second | {"url": NEW_URL}
    assert fake.created == [second]
    assert service.saved() == ("DONE", PAGE)
    work = resources.read(f"notion:personas:{service.target}:v2")
    assert work and work.status == "DONE" and work.url == NEW_URL
    assert work.external_id == NEW_URL.rsplit("/", 1)[1]


@only_notion
def test_concurrent_persona_saves_create_only_one_page(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeNotion(monkeypatch, source="personas-fake")
    values = FIXED["Personas"] | {"Persona ID": service.target}

    def attempt(_: int) -> None:
        with suppress(RetryableError):
            assert (
                save_once.create_row(notion.NotionRecords(), "Personas", values)["url"] == NEW_URL
            )

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(attempt, range(8)))
    assert fake.created == [values]
    assert service.saved() == ("DONE", NEW_URL.rsplit("/", 1)[1])


@only_notion
@pytest.mark.parametrize(
    "changed",
    [
        {"Drive File ID": "file-2"},
        {"Content Hash": "b" * 64},
        {"Drive URL": DRIVE_URL.replace("file-1", "file-2")},
        {"Previous Version": [OTHER_PAGE]},
        None,  # 같은 키의 행이 두 개
    ],
)
def test_conflicting_persona_is_unknown(
    service: Service, monkeypatch: pytest.MonkeyPatch, changed: dict[str, Any] | None
) -> None:
    values = FIXED["Personas"] | {"Persona ID": service.target}
    row = values | {"url": URL}
    fake = FakeNotion(monkeypatch, row, source="personas-fake")
    if changed:
        fake.shown = changed  # 조회 결과와 달라도 직접 읽은 페이지를 기준으로 판단한다
        fake.early = True
    else:
        fake.rows.append(values | {"url": NEW_URL})
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            save_once.create_row(notion.NotionRecords(), "Personas", values)
        assert service.saved() == ("UNKNOWN", None)
    assert fake.created == []


@only_notion
def test_missing_persona_after_lost_answer_is_not_recreated(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeNotion(monkeypatch, source="personas-fake")
    fake.lost = True
    fake.more = {"has_more": False, "results": []}  # 만들었지만 조회에 아직 보이지 않는다
    values = FIXED["Personas"] | {"Persona ID": service.target}
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            save_once.create_row(notion.NotionRecords(), "Personas", values)
        assert service.saved() == ("UNKNOWN", None)
    assert fake.created == [values]


@only_notion
def test_persona_with_old_work_hash_is_not_rewritten(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeNotion(monkeypatch, source="personas-fake")
    values = FIXED["Personas"] | {"Persona ID": service.target}
    old = {"Drive File ID": values["Drive File ID"], "Content Hash": values["Content Hash"]}
    old["Previous Version"] = []
    claim = resources.claim(
        "notion",
        "personas",
        service.target,
        1,
        parent_id=notion.NotionRecords().source_id("Personas"),
        content_hash=hashlib.sha256(json.dumps(old).encode()).hexdigest(),
    )
    resources.mark_sent(claim)
    resources.done(claim, PAGE, URL)
    with pytest.raises(FatalError, match="다른 내용"):
        save_once.create_row(notion.NotionRecords(), "Personas", values)
    assert service.saved() == ("DONE", PAGE)
    assert fake.queries == fake.created == []


@only_notion
def test_finished_document_with_a_link_to_another_file_is_unknown(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeNotion(monkeypatch, source="documents-fake")
    values = FIXED["Documents"] | {"Document ID": service.target}
    page_id = NEW_URL.rsplit("/", 1)[1]
    # 링크 없이 끝낸 작업에 나중에 링크를 넘겨도 같은 작업이다
    for request in (values, values | {"Drive URL": DRIVE_URL}):
        assert save_once.create_row(notion.NotionRecords(), "Documents", request)["url"] == NEW_URL
        assert service.saved() == ("DONE", page_id)
    fake.rows[0]["Drive URL"] = DRIVE_URL.replace("file-1", "file-2")
    save_once.create_row(notion.NotionRecords(), "Documents", values)  # 링크를 넘기지 않았다
    assert service.saved() == ("DONE", page_id)
    with pytest.raises(ManualRequiredError, match="Drive URL"):
        save_once.create_row(notion.NotionRecords(), "Documents", values | {"Drive URL": DRIVE_URL})
    assert service.saved() == ("UNKNOWN", page_id)
    assert fake.created == [values]


def test_saved_once_and_other_content_is_refused(service: Service) -> None:
    first = service.run()
    assert service.run() == first
    assert service.saved() == ("DONE", first)
    with pytest.raises(FatalError, match="다른 내용"):
        service.run("b")
    service.check("DONE", 1)


def test_only_one_of_many_saves(service: Service) -> None:
    def attempt(_: int) -> str | None:
        try:
            return service.run()
        except RetryableError:
            return None

    with ThreadPoolExecutor(8) as pool:
        ids = set(pool.map(attempt, range(8))) - {None}
    assert ids == {service.run()}
    service.check("DONE", 1)
    assert service.sent == 1


@only_notion
def test_many_runs_after_a_lost_answer_only_look_up(service: Service) -> None:
    def attempt(_: int) -> None:
        with suppress(RetryableError):
            service.run()

    service.after = [ManualRequiredError()]
    service.finding = [RetryableError()]
    attempt(0)
    assert service.saved()[0] == "SENT"
    service.expire()
    for _ in range(2):  # SENT에서 한 번, DONE에서 한 번
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(attempt, range(8)))
        service.check("DONE", 1)
    assert service.sent == 1


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("step", ["claim", "reserve_id", "mark_sent", "save", "done"])
def test_resumes_after_dying_at_any_step(
    service: Service, monkeypatch: pytest.MonkeyPatch, step: str, moment: str
) -> None:
    if step == "reserve_id" and service.provider == "notion":
        pytest.skip("Notion은 ID를 미리 받지 않는다")
    if step == "save":
        getattr(service, moment).append(Killed())
    else:
        real = getattr(resources, step)

        def dying(*args: Any, **values: Any) -> None:
            if moment == "after":
                real(*args, **values)
            raise Killed

        monkeypatch.setattr(resources, step, dying)
    with pytest.raises(Killed):
        service.run()
    monkeypatch.undo()
    if service.saved()[0] in ("PENDING", "SENT"):
        with pytest.raises(RetryableError):  # 살아 있을 수 있어 맡은 시간까지는 기다린다
            service.run()
        service.expire()
    if service.provider == "notion" and (step, moment) in [
        ("mark_sent", "after"),
        ("save", "before"),
    ]:
        for _ in range(2):  # 보냈는지 알 수 없으면 다시 만들지 않는다
            with pytest.raises(ManualRequiredError):
                service.run()
        service.check("UNKNOWN", 0)
    else:
        assert service.saved()[1] in (None, service.run())
        service.check("DONE", 1)


@only_drive
def test_lost_drive_answer_is_sent_again_with_the_same_id(service: Service) -> None:
    service.after = [RetryableError()]
    with pytest.raises(RetryableError):
        service.run()
    service.check("SENT", 1)
    service.expire()
    service.before = [FatalError()]
    with pytest.raises(FatalError):  # 이번에 거절됐어도 앞선 요청은 저장됐을 수 있다
        service.run()
    service.check("SENT", 1)
    assert service.run() == service.made[0]["file_id"]
    service.check("DONE", 1)


@only_notion
@pytest.mark.parametrize(("moment", "status"), [("after", "DONE"), ("before", "UNKNOWN")])
def test_lost_notion_answer_is_looked_up(service: Service, moment: str, status: str) -> None:
    getattr(service, moment).append(ManualRequiredError())
    service.finding = [RetryableError()]
    with pytest.raises(RetryableError):  # 찾다가 난 일시 오류는 결과가 아니다
        service.run()
    assert service.saved()[0] == "SENT"
    service.expire()
    if status == "DONE":
        service.run()
    else:
        with pytest.raises(ManualRequiredError):
            service.run()
    service.check(status, int(moment == "after"))
    assert service.sent == 1


@pytest.mark.parametrize("error", [FatalError, RetryableError])
def test_clear_refusal_can_be_retried_at_once(service: Service, error: type[Exception]) -> None:
    if service.provider == "drive" and error is RetryableError:
        pytest.skip("Drive의 RetryableError는 저장됐을 수도 있다")
    service.before = [error()]
    with pytest.raises(error):
        service.run()
    service.check("PENDING", 0)
    service.run()
    service.check("DONE", 1)


@only_drive
@pytest.mark.parametrize("error", [FatalError, RetryableError])
def test_failed_file_id_can_be_retried_at_once(service: Service, error: type[Exception]) -> None:
    service.naming = [error()]
    with pytest.raises(error):
        service.run()
    assert service.saved() == ("PENDING", None)
    service.run()
    service.check("DONE", 1)


@only_drive
@pytest.mark.parametrize("status", ["DONE", "SENT"])
def test_recorded_file_id_needs_no_new_one(service: Service, status: str) -> None:
    if status == "SENT":
        service.after = [RetryableError()]
        with pytest.raises(RetryableError):
            service.run()
        service.expire()
    else:
        service.run()
    assert service.saved()[0] == status
    service.naming = [FatalError()]
    assert service.run() == service.saved()[1]
    service.check("DONE", 1)
    assert service.naming  # 새 ID를 달라고 하지 않았다


@only_drive
def test_unclear_drive_result_is_left_to_a_person(service: Service) -> None:
    service.after = [ManualRequiredError()]
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            service.run()
    service.check("UNKNOWN", 1)
    assert service.sent == 1


@pytest.mark.parametrize("error", [FatalError, RetryableError])
def test_failed_check_does_not_undo_finished_work(service: Service, error: type[Exception]) -> None:
    service.run()
    service.finding = [error()]
    with pytest.raises(error):
        service.run()
    service.check("DONE", 1)
    service.run()
    assert service.sent == 1


@pytest.mark.parametrize(
    ("service", "changed"),
    [("drive", {"content": b"b"}), ("drive", {"folder_id": "folder-2"})]
    + [("drive", {"file_id": "gone"}), ("notion", {"Content Hash": "b"})]
    + [("notion", {"Source Documents": [OTHER_PAGE]}), ("notion", {"Document ID": "gone"})]
    + [("notion", {"url": "https://www.notion.so/" + OTHER_PAGE})],
    indirect=["service"],
)
def test_finished_work_with_other_content_is_unknown(
    service: Service, changed: dict[str, Any]
) -> None:
    file_id = service.run()
    service.made[0] |= changed
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            service.run()
    assert service.saved() == ("UNKNOWN", file_id)
    service.check("UNKNOWN", 1)
    assert service.sent == 1


def test_work_found_wrong_by_another_run_is_not_success(service: Service) -> None:
    file_id = service.run()

    def another_run() -> None:
        service.finding = [ManualRequiredError()]
        with pytest.raises(ManualRequiredError):
            service.run()

    service.checked = [another_run]
    with pytest.raises(RetryableError):  # 다시 부르면 아래처럼 사람에게 넘어간다
        service.run()
    assert service.saved() == ("UNKNOWN", file_id)
    with pytest.raises(ManualRequiredError):
        service.run()
    assert service.sent == 1


@only_notion
def test_status_changed_by_a_person_is_not_other_content(service: Service) -> None:
    service.run()
    service.made[0] |= {"Title": "새 제목", "Review Status": "READY"}
    service.run()
    service.check("DONE", 1)


@only_notion
def test_row_never_moves_to_another_data_source(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    def dying(*args: Any) -> None:
        raise Killed

    monkeypatch.setattr(resources, "mark_sent", dying)
    with pytest.raises(Killed):
        service.run()
    monkeypatch.undo()
    service.expire()
    service.source = OTHER_SOURCE
    with pytest.raises(FatalError, match="위치"):
        service.run()
    service.check("PENDING", 0)
    assert service.sent == 0
    service.source = "collection://" + SOURCE.replace("-", "").upper()  # 같은 곳이다
    service.run()
    service.check("DONE", 1)
    service.source = OTHER_SOURCE
    with pytest.raises(FatalError, match="위치"):
        service.run()
    service.check("DONE", 1)
    assert service.sent == 1


@only_notion
def test_lost_row_is_not_looked_up_in_another_data_source(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """실제 NotionRecords로, 행을 만드는 사이에 설정이 바뀐 경우를 본다."""
    name = "NOTION_DOCUMENTS_DATA_SOURCE_ID"
    asked: list[str] = []

    async def call(client: Any, tool: str, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
        if tool == "notion-create-pages":
            asked.append(arguments["parent"]["data_source_id"])
            monkeypatch.setenv(name, OTHER_SOURCE)
            raise ManualRequiredError("응답을 잃음")
        asked.append(arguments["data"]["data_source_url"].removeprefix("collection://"))
        return {"results": [], "has_more": False}

    monkeypatch.setenv(name, SOURCE)
    monkeypatch.setattr(notion, "call", call)
    monkeypatch.setattr(notion, "connect", nullcontext)
    values: dict[str, Any] = {"Title": "제목", "Document ID": service.target, "Version": 1}
    values |= {"Type": "RAW", "Drive File ID": "file-1", "Content Hash": "a" * 64}
    with pytest.raises(FatalError, match="바뀌었습니다"):
        save_once.create_row(notion.NotionRecords(), "Documents", values)
    assert asked == [SOURCE, SOURCE]  # 만들기 전 조회와 생성
    assert service.saved()[0] == "SENT"


@only_notion
@pytest.mark.parametrize("wait", ["짧음", "만료", "이어받음"])
def test_row_is_not_made_after_losing_the_work_while_waiting(
    service: Service, monkeypatch: pytest.MonkeyPatch, wait: str
) -> None:
    """실제 NotionRecords로, 연결 순서를 기다리는 사이에 맡은 시간이 지난 경우를 본다."""
    made: list[str] = []
    values: dict[str, Any] = {"Title": "제목", "Document ID": service.target, "Version": 1}
    values |= {"Type": "RAW", "Drive File ID": "file-1", "Content Hash": "a" * 64}

    def remaining() -> float:
        with connect() as conn:
            row = conn.execute(
                "select extract(epoch from claim_expires_at - clock_timestamp())"
                " from external_resources where operation_key like %s",
                (f"%:{service.target}:v1",),
            ).fetchone()
        assert row
        return float(row[0])

    async def call(client: Any, tool: str, arguments: dict[str, Any], **_: Any) -> dict[str, Any]:
        if tool == "notion-create-pages":
            assert remaining() > 590  # 쓰는 동안 다른 쪽이 이어받지 못하게 다시 늘렸다
            made.append(tool)
            raise FatalError("거절")
        return {"results": [], "has_more": False}

    monkeypatch.setenv("NOTION_DOCUMENTS_DATA_SOURCE_ID", SOURCE)
    monkeypatch.setattr(notion, "call", call)
    monkeypatch.setattr(notion, "connect", nullcontext)

    def save() -> None:
        save_once.create_row(notion.NotionRecords(), "Documents", values)

    with ThreadPoolExecutor(1) as pool:
        with notion._LOGIN_LOCK:
            waiting = pool.submit(save)
            deadline = time.monotonic() + 10
            while service.saved()[0] != "SENT":
                assert time.monotonic() < deadline
                time.sleep(0.01)
            with connect() as conn:
                conn.execute(
                    "update external_resources set claim_expires_at = clock_timestamp()"
                    " + make_interval(secs => %s), claimed_by = coalesce(%s, claimed_by)"
                    " where operation_key like %s",
                    (
                        -1 if wait == "만료" else 60,
                        "other" if wait == "이어받음" else None,
                        f"%:{service.target}:v1",
                    ),
                )
        with pytest.raises(FatalError if wait == "짧음" else RetryableError):
            waiting.result(timeout=10)
    assert len(made) == (wait == "짧음")
    # 이어받은 쪽의 기록은 건드리지 않고, 만료됐으면 보내지 않은 상태로 되돌린다
    assert service.saved()[0] == ("SENT" if wait == "이어받음" else "PENDING")


@only_notion
@pytest.mark.parametrize("start", ["SENT", "PENDING", "DONE"])
@pytest.mark.parametrize(
    "address",
    [{}, {"url": None}, {"url": ""}, {"url": "https://www.notion.so/secret-text"}],
)
def test_notion_query_page_id_is_unknown(
    service: Service, monkeypatch: pytest.MonkeyPatch, start: str, address: dict[str, Any]
) -> None:
    values: dict[str, Any] = {
        "Title": "secret-text",
        "Document ID": service.target,
        "Version": 1,
        "Type": "RAW",
        "Drive File ID": "file-1",
        "Content Hash": "a" * 64,
    }
    rows = [values] if start == "PENDING" else []
    broken = start != "DONE"
    calls: list[str] = []
    server = FastMCP("fake-notion")
    monkeypatch.setenv("NOTION_DOCUMENTS_DATA_SOURCE_ID", SOURCE)
    monkeypatch.setattr(notion, "connect", lambda: Client(server))

    @server.tool(name="notion-query-data-sources")
    def query(data: dict[str, Any]) -> dict[str, Any]:
        calls.append("query")
        return {
            "results": [row | (address if broken else {"url": URL}) for row in rows],
            "has_more": False,
        }

    @server.tool(name="notion-create-pages")
    def create(
        parent: dict[str, str], pages: list[dict[str, Any]], allow_async: bool
    ) -> dict[str, Any]:
        calls.append("create")
        rows.append(pages[0]["properties"])
        if start == "SENT":
            raise ToolError("token-fake 502")
        return {"pages": [{"id": PAGE}]}

    @server.tool(name="notion-fetch")
    def fetch(id: str) -> dict[str, Any]:
        calls.append("fetch")
        if broken:
            raise ToolError('{"code":"validation_error","message":"token-fake secret-text"}')
        return {
            "metadata": {"type": "page"},
            "url": URL,
            "text": (
                f'<page url="{URL}"><ancestor-path>'
                f'<parent-data-source url="collection://{SOURCE}"/></ancestor-path>'
                f"<properties>{json.dumps(rows[0])}</properties>"
            ),
        }

    def save() -> dict[str, Any]:
        return save_once.create_row(notion.NotionRecords(), "Documents", values)

    if start == "DONE":
        for _ in range(2):
            assert save()["url"] == URL
            assert service.saved() == ("DONE", PAGE)
        broken = True
        calls.clear()
    for _ in range(2):
        with pytest.raises(ManualRequiredError) as caught:
            save()
        assert "token-fake" not in str(caught.value) and "secret-text" not in str(caught.value)
        assert service.saved() == ("UNKNOWN", PAGE if start == "DONE" else None)
    assert rows == [values]
    expected = {
        "SENT": ["query", "create", "query"],
        "PENDING": ["query", "query"],
        "DONE": ["query"],
    }
    assert calls == expected[start]


@only_notion
def test_same_pages_in_other_order_or_address_are_the_same_work(service: Service) -> None:
    service.pages = [PAGE, OTHER_PAGE]
    service.run()
    dashed = "36AB1F9F-4c5f-80b1-8d3b-d10a6b1d2f4e"
    service.pages = [f"https://app.notion.com/p/{dashed}?pvs=204", URL]
    service.run()
    service.check("DONE", 1)
    service.pages = [PAGE]
    with pytest.raises(FatalError, match="다른 내용"):
        service.run()
    service.check("DONE", 1)
    assert service.sent == 1


@only_drive
def test_undefined_document_type_is_refused(service: Service) -> None:
    with pytest.raises(FatalError, match="종류"):
        save_once.save_document(
            cast(Any, service),
            b"a",
            kind="text/markdown",
            folder_id="folder-1",
            name="v001.md",
            resource_type=cast(Any, "til"),
            target_id=service.target,
            version=1,
        )
    assert service.saved() == (None, None) and service.sent == 0


@only_notion
@pytest.mark.parametrize("found_later", [False, True])
@pytest.mark.parametrize(
    "address",
    [{}, {"url": None}, {"url": ""}, {"url": 1}, {"url": [URL]}, {"url": "[]"}]
    + [{"url": "https://www.notion.so/new"}, {"url": URL[:-1]}, {"url": URL[:-1] + "g"}]
    + [{"url": f'["{URL}", "{OTHER_PAGE}"]'}],
)
def test_row_without_one_page_id_is_unknown(
    service: Service, address: dict[str, Any], found_later: bool
) -> None:
    service.address = address
    if found_later:
        service.after = [ManualRequiredError()]
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            service.run()
    assert service.saved() == ("UNKNOWN", None)
    assert service.sent == 1

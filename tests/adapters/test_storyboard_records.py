"""콘티 JSON·Markdown Drive 저장과 Notion Storyboards 연결을 검증한다."""

import hashlib
import json
import os
import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from test_service_adapters import FakeDrive  # type: ignore[import-not-found]
from test_storyboard_node import (  # type: ignore[import-not-found]
    OUTPUT,
    REF,
    TIL,
    three_speakers,  # noqa: F401
)

from adapters import (
    migrate,
    notion,
    resources,
    run_records,
    storyboard_records,
    storyboards,
)
from adapters.db import connect
from adapters.drive import DriveFiles
from adapters.notion import NotionRecords
from adapters.save_once import create_row, save_document
from adapters.storyboard_bodies import StoryboardBodies
from adapters.storyboard_records import (
    StoredStoryboardRecord,
    StoryboardRecords,
    render_markdown,
)
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.storyboards import StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from storyboard.pilot import Storyboard, to_saved, validate_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

TIL_V1_PAGE = "11111111111111111111111111111111"
TIL_V2_PAGE = "22222222222222222222222222222222"
PERSONA_V1_PAGE = "33333333333333333333333333333333"
PERSONA_V2_PAGE = "44444444444444444444444444444444"
SB_V1_ID = "55555555-5555-5555-5555-555555555555"
SB_V2_ID = "66666666-6666-6666-6666-666666666666"


def _page_url(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"


def _sample_board(
    candidate_id: str = "run-1-ieum",
    version: int = 1,
    persona_version: str = "ieum@1",
    til_key: str = REF.key,
    **change: Any,
) -> dict[str, Any]:
    raw = json.loads(OUTPUT.replace(REF.key, til_key)) | change
    output = Storyboard.model_validate(raw)
    return to_saved(
        output,
        candidate_id=candidate_id,
        version=version,
        speaker_id="ieum",
        persona_version=persona_version,
    )


def _escaped(row: dict[str, Any]) -> dict[str, Any]:
    """실제 Notion처럼 글의 특수 문자 앞에 역슬래시를 붙인다. 주소에는 붙이지 않는다."""
    return {
        name: re.sub(r"([\\*~`$\[\]<>{}|^_])", r"\\\1", value)
        if isinstance(value, str) and not value.startswith("https://")
        else value
        for name, value in row.items()
    }


class FakeMultiNotion:
    """Documents, Personas, Storyboards 세 데이터 소스를 흉내 내는 가짜 Notion MCP."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources = {
            "documents-fake": "Documents",
            "personas-fake": "Personas",
            "storyboards-fake": "Storyboards",
            "publications-fake": "Publications",
        }
        self.tables: dict[str, list[dict[str, Any]]] = {
            "Documents": [],
            "Personas": [],
            "Storyboards": [],
            "Publications": [],
        }
        self.queries: list[dict[str, Any]] = []
        self.query_errors: list[str] = []
        self.created: list[dict[str, Any]] = []
        self.refusal = ""
        self.lost = False
        self.hide_created = False
        self.trashed: set[str] = set()
        self.next_ids = [SB_V1_ID, SB_V2_ID]
        self.more: dict[str, Any] = {"has_more": False}

        for env_name in notion.DATA_SOURCES:
            db_key = f"{env_name.split('_')[1].lower()}-fake"
            monkeypatch.setenv(env_name, db_key)
        monkeypatch.setattr(notion, "connect", lambda: Client(self._server()))

    def _server(self) -> FastMCP:
        server: FastMCP = FastMCP("fake-multi-notion")

        @server.tool(name="notion-query-data-sources")
        def query(data: dict[str, Any]) -> dict[str, Any]:
            self.queries.append(data)
            if self.query_errors:
                if err := self.query_errors.pop(0):
                    raise ToolError(err)
            source_id = str(data["data_source_url"]).removeprefix("collection://")
            db_name = self.sources[source_id]
            filters = data["filter"]["filters"]
            matched = [
                row
                for row in self.tables[db_name]
                if row["url"] not in self.trashed
                and all(row.get(item["property"]) == item["value"]["value"] for item in filters)
            ]
            return {"results": [_escaped(row) for row in matched]} | self.more

        @server.tool(name="notion-fetch")
        def fetch(id: str) -> dict[str, Any]:
            wanted = notion._page_ids(id)
            for db_name, rows in self.tables.items():
                for row in rows:
                    if notion._page_ids(row["url"]) == wanted:
                        source_id = next(
                            sid for sid, name in self.sources.items() if name == db_name
                        )
                        text = (
                            # 2026-12-29에 실제 응답에서 확인한 휴지통 표시
                            f'<page url="{row["url"]}"'
                            f"{' deleted' * (row['url'] in self.trashed)}>\n<ancestor-path>\n"
                            f'<parent-data-source url="collection://{source_id}"'
                            f' name="{db_name}"/>\n'
                            f"</ancestor-path>\n<properties>\n{json.dumps(_escaped(row))}\n</properties>\n"
                            "</page>"
                        )
                        return {"metadata": {"type": "page"}, "url": row["url"], "text": text}
            raise ToolError('{"code":"object_not_found"}')

        @server.tool(name="notion-create-pages")
        def create(
            parent: dict[str, str], pages: list[dict[str, Any]], allow_async: bool
        ) -> dict[str, Any]:
            assert allow_async is False
            source_id = parent["data_source_id"]
            db_name = self.sources[source_id]
            assert db_name == "Storyboards"
            if self.refusal:
                raise ToolError(self.refusal)
            (page,) = pages
            props = dict(page["properties"])
            self.created.append(props)
            new_id = self.next_ids.pop(0) if self.next_ids else f"77777777{len(self.created):024d}"
            new_url = _page_url(new_id)
            if not self.hide_created:
                self.tables[db_name].append({"url": new_url} | props)
            if self.lost:
                raise ToolError("token-fake 502")
            return {"pages": [{"id": new_id, "url": new_url}]}

        return server


class Case:
    """실행 하나의 DB 등록, 가짜 Drive, 가짜 Notion을 묶는다."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.run_id = "bef51r-" + os.urandom(4).hex()
        self.candidate_id = f"{self.run_id}-ieum"
        self.drive = FakeDrive(monkeypatch)
        folder_kind = "application/vnd.google-apps.folder"
        self.json_folder = self.drive.add("root", "04_sb_json", folder_kind)
        self.md_folder = self.drive.add("root", "04_sb_md", folder_kind)
        self.notion = FakeMultiNotion(monkeypatch)
        self.notion.tables["Documents"].extend(
            [
                {
                    "url": _page_url(TIL_V1_PAGE),
                    "Title": "정제 TIL v1",
                    "Document ID": REF.document_id,
                    "Version": 1,
                    "Type": "NORMALIZED",
                },
                {
                    "url": _page_url(TIL_V2_PAGE),
                    "Title": "정제 TIL v2",
                    "Document ID": REF.document_id,
                    "Version": 2,
                    "Type": "NORMALIZED",
                },
            ]
        )
        self.notion.tables["Personas"].extend(
            [
                {
                    "url": _page_url(PERSONA_V1_PAGE),
                    "Name": "이음 v1",
                    "Persona ID": "ieum",
                    "Version": 1,
                },
                {
                    "url": _page_url(PERSONA_V2_PAGE),
                    "Name": "이음 v2",
                    "Persona ID": "ieum",
                    "Version": 2,
                },
            ]
        )
        self.bodies = StoryboardBodies(DriveFiles(), self.json_folder["id"])
        self.records = StoryboardRecords(
            bodies=self.bodies,
            records=NotionRecords(),
            markdown_folder_id=self.md_folder["id"],
        )

    def board(
        self,
        version: int = 1,
        persona_version: str = "ieum@1",
        til_key: str = REF.key,
        **change: Any,
    ) -> dict[str, Any]:
        return _sample_board(
            candidate_id=self.candidate_id,
            version=version,
            persona_version=persona_version,
            til_key=til_key,
            **change,
        )

    def reserve(self, board: dict[str, Any], *, til: Any = REF) -> StoredStoryboard:
        facts = [fact.ref.replace(REF.key, til.key) for fact in TIL.facts]
        return storyboards.reserve(
            board,
            run_id=self.run_id,
            til=til,
            facts=facts,
            technical_retry_count=0,
            after_evaluation=False,
        )

    def drive_files(self, mime_type: str) -> list[dict[str, Any]]:
        return [file for file in self.drive.files if file["mimeType"] == mime_type]

    def expire(self, provider: resources.Provider, resource_type: str, version: int = 1) -> None:
        key = resources.operation_key(provider, resource_type, self.candidate_id, version)
        with connect() as conn:
            conn.execute(
                "update external_resources set claim_expires_at = now() - interval '1 second'"
                " where operation_key = %s",
                (key,),
            )


@pytest.fixture
def case(monkeypatch: pytest.MonkeyPatch, made_runs: list[str]) -> Iterator[Case]:
    migrate.run()
    made = Case(monkeypatch)
    made_runs.append(made.run_id)
    run_records.set_status(made.run_id, "DRAFT")
    yield made
    with connect() as conn:
        conn.execute(
            "delete from external_resources where operation_key like %s",
            (f"%:{made.candidate_id}:%",),
        )
        for table in ("versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id = %s",
                (made.candidate_id,),
            )


# ---- 순수 렌더링 및 입력 검사 (DB 불필요) ----


def test_render_markdown_is_deterministic_utf8_without_scores() -> None:
    raw = json.loads(OUTPUT)
    raw["scenes"][0]["visual_type"] = "title_card"
    raw["scenes"][0]["visual"] = {}
    board = to_saved(
        Storyboard.model_validate(raw),
        candidate_id="run-1-ieum",
        version=1,
        speaker_id="ieum",
        persona_version="ieum@1",
    )
    rendered = render_markdown(board)
    reordered = render_markdown(dict(reversed(board.items())))
    validated = render_markdown(validate_saved(board))
    assert rendered == reordered == validated
    assert rendered.endswith("\n")
    assert f"# {board['title']}" in rendered
    assert board["caption"] in rendered
    assert board["content_sha256"] in rendered
    assert "title_card" in rendered
    assert "flow" in rendered
    assert "comparison" in rendered
    assert "```bash" in rendered
    for forbidden in ("Evaluation Score", "Verdict", "Selection Status", "Rubric Version"):
        assert forbidden not in rendered


def test_render_markdown_escapes_backticks_in_code() -> None:
    raw = json.loads(OUTPUT)
    raw["scenes"][-1]["visual"]["code"] = "```sh\necho hi\n```"
    board = to_saved(
        Storyboard.model_validate(raw),
        candidate_id="run-1-ieum",
        version=1,
        speaker_id="ieum",
        persona_version="ieum@1",
    )
    rendered = render_markdown(board)
    assert "````bash\n```sh\necho hi\n```\n````" in rendered


def _rendered(**change: Any) -> str:
    raw = json.loads(OUTPUT)
    for name, value in change.items():
        if name in raw:
            raw[name] = value
        elif name in raw["scenes"][0]:
            raw["scenes"][0][name] = value
        else:
            raw["scenes"][-1]["visual"][name] = value
    return render_markdown(
        to_saved(
            Storyboard.model_validate(raw),
            candidate_id="run-1-ieum",
            version=1,
            speaker_id="ieum",
            persona_version="ieum@1",
        )
    )


@pytest.mark.parametrize("field", ["title", "caption", "narration", "subtitle", "screen"])
def test_render_markdown_keeps_generated_text_as_plain_text(field: str) -> None:
    text = "- 첫 줄 `a` <b>*굵게*</b> [글](x)\r\n\n# 가짜 제목\n```"
    rendered = _rendered(**{field: text})
    shown = r"\- 첫 줄 \`a\` \<b\>\*굵게\*\</b\> \[글\](x)<br><br>\# 가짜 제목<br>\`\`\`"
    (line,) = [line for line in rendered.split("\n") if "가짜 제목" in line]
    prefix = {"title": "# ", "caption": ""}.get(field, f"- {field.capitalize()}: ")
    assert line == prefix + shown
    # 줄이 늘어나지 않아 뒤의 장면과 코드 블록이 그대로다
    assert rendered.count("\n") == _rendered().count("\n")


def test_render_markdown_does_not_start_a_list_or_heading_from_text() -> None:
    assert "\n1\\. 순서\n" in _rendered(caption="1. 순서")
    assert "\n\\===\n" in _rendered(caption="===")


@pytest.mark.parametrize("language", ["docker compose", "bash\n# 가짜 제목", "ba`sh"])
def test_render_markdown_puts_only_a_single_token_after_the_fence(language: str) -> None:
    rendered = _rendered(language=language)
    code = json.loads(OUTPUT)["scenes"][-1]["visual"]["code"]
    assert f"\n```\n{code}\n```\n" in rendered
    assert "\n# 가짜 제목" not in rendered
    assert "- Language: " in rendered


def test_render_markdown_keeps_normal_language_names() -> None:
    for language in ("bash", "c++", "c#", "objective-c", "asp.net"):
        assert f"\n```{language}\n" in _rendered(language=language)


def test_invalid_storyboard_never_exposes_content(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_connect() -> Any:
        pytest.fail("DB에 연결하면 안 됩니다")

    monkeypatch.setattr("adapters.storyboard_records.connect", fail_connect)
    board = _sample_board(title="비밀 제목")
    tampered = board | {"title": "비밀 제목 변경"}
    with pytest.raises(FatalError, match="형식이나 해시") as error:
        render_markdown(tampered)
    assert "비밀" not in str(error.value)

    records = StoryboardRecords(StoryboardBodies(DriveFiles(), "folder"), NotionRecords())
    with pytest.raises(FatalError, match="형식이나 해시") as error:
        records.save(tampered)
    assert "비밀" not in str(error.value)

    with pytest.raises(FatalError, match="페르소나 판본"):
        records.save(_sample_board(persona_version="invalid-no-version"))

    with pytest.raises(FatalError, match="화자와 페르소나"):
        records.save(_sample_board(persona_version="doldori@1"))

    bad_stored = StoredStoryboard(
        candidate_id=board["candidate_id"],
        version=board["version"],
        content_sha256=board["content_sha256"],
        status="STORED",
        drive_file_id="   ",
        til_version=REF.key,
        release="UNKNOWN",
    )
    with pytest.raises(FatalError, match="Drive 파일 ID"):
        records.save(board, stored=bad_stored)

    bad_folder = StoryboardRecords(
        StoryboardBodies(DriveFiles(), "folder"),
        NotionRecords(),
        markdown_folder_id="   ",
    )
    with pytest.raises(FatalError, match="Markdown"):
        bad_folder.save(board)


# ---- 정상 저장·재시도·부분 실패·오류 처리 (PG16 + 가짜 외부 서비스) ----


@needs_db
def test_normal_save_connects_drive_and_notion(case: Case) -> None:
    board = case.board()
    reserved = case.reserve(board)

    result = case.records.save(board, stored=reserved)

    assert isinstance(result, StoredStoryboardRecord)
    assert (result.candidate_id, result.version, result.run_id, result.content_sha256) == (
        case.candidate_id,
        1,
        case.run_id,
        board["content_sha256"],
    )
    assert (result.source_til_page_id, result.persona_page_id) == (
        TIL_V1_PAGE,
        PERSONA_V1_PAGE,
    )
    assert result.json_file_id != result.markdown_file_id
    assert result.markdown_url == f"https://drive.google.com/file/d/{result.markdown_file_id}/view"
    assert result.notion_page_id == notion._same_id(SB_V1_ID)
    assert result.notion_url == _page_url(SB_V1_ID)

    (json_file,) = case.drive_files("application/json")
    (md_file,) = case.drive_files("text/markdown")
    assert (json_file["id"], json_file["title"], json_file["parentId"]) == (
        result.json_file_id,
        f"{case.candidate_id}-v001.json",
        case.json_folder["id"],
    )
    assert json.loads(json_file["content"].decode("utf-8")) == board
    assert (md_file["id"], md_file["title"], md_file["parentId"]) == (
        result.markdown_file_id,
        f"{case.candidate_id}-v001.md",
        case.md_folder["id"],
    )
    assert md_file["content"] == render_markdown(board).encode("utf-8")

    db_row = storyboards.read(case.candidate_id, 1)
    assert db_row is not None
    assert (db_row.status, db_row.drive_file_id, db_row.content_sha256) == (
        "STORED",
        result.json_file_id,
        board["content_sha256"],
    )

    (created_row,) = case.notion.created
    assert created_row == {
        "Title": board["title"],
        "Candidate ID": case.candidate_id,
        "Version": 1,
        "Run ID": case.run_id,
        "Drive File ID": result.json_file_id,
        "Drive URL": result.markdown_url,
        "Content Hash": board["content_sha256"],
        "Template Version": board["template_version"],
        "Mode": "pilot",
        "Source TIL": [TIL_V1_PAGE],
        "Persona": [PERSONA_V1_PAGE],
    }
    for score_col in ("Evaluation Score", "Verdict", "Selection Status", "Rubric Version"):
        assert score_col not in created_row

    json_sha256 = hashlib.sha256(
        json.dumps(board, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    md_sha256 = hashlib.sha256(render_markdown(board).encode("utf-8")).hexdigest()
    entries: tuple[tuple[resources.Provider, str, str, str, str | None, str | None], ...] = (
        (
            "drive",
            "storyboard_json",
            result.json_file_id,
            case.json_folder["id"],
            json_sha256,
            None,
        ),
        (
            "drive",
            "storyboard_markdown",
            result.markdown_file_id,
            case.md_folder["id"],
            md_sha256,
            None,
        ),
        (
            "notion",
            "storyboards",
            result.notion_page_id,
            notion._same_id("storyboards-fake"),
            None,
            result.notion_url,
        ),
    )
    for provider, rtype, ext_id, parent_id, content_hash, url in entries:
        op_key = resources.operation_key(provider, rtype, case.candidate_id, 1)
        work = resources.read(op_key)
        assert work is not None and work.status == "DONE" and work.external_id == ext_id
        assert work.parent_id == parent_id
        if content_hash is not None:
            assert work.content_hash == content_hash
        if url is not None:
            assert work.url == url
        with connect() as conn:
            (stored_run_id,) = conn.execute(
                "select run_id from external_resources where operation_key = %s",
                (op_key,),
            ).fetchone()  # type: ignore[misc]
        assert stored_run_id == case.run_id


@needs_db
def test_idempotent_retry_creates_no_duplicates(case: Case) -> None:
    board = case.board()
    case.reserve(board)

    first = case.records.save(board)
    second = case.records.save(dict(reversed(board.items())))

    assert first == second
    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 1
    assert case.drive.calls.count("upload") == 2
    assert case.drive.calls.count("generateIds") == 2
    assert len(case.notion.created) == 1
    assert len(case.notion.tables["Storyboards"]) == 1


@needs_db
def test_mark_stored_failure_recovers_without_reuploading_json(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = case.board()
    case.reserve(board)
    real_mark_stored = storyboards.mark_stored

    def fail_once(candidate_id: str, version: int, drive_file_id: str) -> None:
        raise RetryableError("임시 DB 오류")

    with monkeypatch.context() as patch:
        patch.setattr(storyboards, "mark_stored", fail_once)
        with pytest.raises(RetryableError, match="임시 DB 오류"):
            case.records.save(board)

    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 0
    assert case.notion.created == []
    before = storyboards.read(case.candidate_id, 1)
    assert before is not None and before.status == "RESERVED" and before.drive_file_id is None

    monkeypatch.setattr(storyboards, "mark_stored", real_mark_stored)
    recovered = case.records.save(board)
    assert recovered.json_file_id == case.drive_files("application/json")[0]["id"]
    assert case.drive.calls.count("upload") == 2
    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 1
    assert len(case.notion.created) == 1
    after = storyboards.read(case.candidate_id, 1)
    assert after is not None and after.status == "STORED"
    assert after.drive_file_id == recovered.json_file_id


@needs_db
@pytest.mark.parametrize("lost", [False, True])
def test_json_saved_then_markdown_fails_recovers_without_duplicate(case: Case, lost: bool) -> None:
    board = case.board()
    case.reserve(board)

    if lost:
        case.drive.answers = {"upload": [None, httpx.ReadTimeout("t"), httpx.ReadTimeout("t")]}
        with pytest.raises(RetryableError):
            case.records.save(board)
        md_work = resources.read(
            resources.operation_key("drive", "storyboard_markdown", case.candidate_id, 1)
        )
        assert md_work is not None and md_work.status == "SENT"
        allocated_md_id = md_work.external_id
        with pytest.raises(RetryableError):
            case.records.save(board)
        case.expire("drive", "storyboard_markdown")
    else:
        case.drive.answers = {"create": [None, 404]}
        with pytest.raises(FatalError):
            case.records.save(board)
        md_work = resources.read(
            resources.operation_key("drive", "storyboard_markdown", case.candidate_id, 1)
        )
        assert md_work is not None and md_work.status == "PENDING"
        allocated_md_id = md_work.external_id

    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 0
    assert case.notion.created == []

    recovered = case.records.save(board)
    assert recovered.markdown_file_id == allocated_md_id
    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 1
    assert case.drive.calls.count("generateIds") == 2
    assert len(case.notion.created) == 1


@needs_db
@pytest.mark.parametrize(
    ("mode", "expected_error"),
    [
        ("rate_limited", RetryableError),
        ("validation_error", FatalError),
        ("lost_then_retryable", RetryableError),
    ],
)
def test_drive_saved_then_notion_fails_recovers_without_reupload(
    case: Case, mode: str, expected_error: type[Exception]
) -> None:
    board = case.board()
    case.reserve(board)

    if mode == "lost_then_retryable":
        case.notion.lost = True
        # Documents, Personas, create 직전 Storyboards 조회 후, create 실패 뒤 재조회에서 일시 오류
        case.notion.query_errors = [""] * 3 + ['{"code":"rate_limited"}']
    else:
        case.notion.refusal = json.dumps({"code": mode, "retry_after_seconds": 1})

    with pytest.raises(expected_error):
        case.records.save(board)

    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 1
    uploads_before = case.drive.calls.count("upload")
    assert uploads_before == 2

    case.notion.refusal = ""
    case.notion.lost = False
    if mode == "lost_then_retryable":
        work = resources.read(
            resources.operation_key("notion", "storyboards", case.candidate_id, 1)
        )
        assert work is not None and work.status == "SENT"
        case.expire("notion", "storyboards")

    recovered = case.records.save(board)
    assert recovered.notion_page_id == notion._same_id(SB_V1_ID)
    assert case.drive.calls.count("upload") == uploads_before
    assert len(case.notion.created) == 1
    assert len(case.notion.tables["Storyboards"]) == 1


@needs_db
def test_lost_notion_answer_recovers_immediately_when_visible(case: Case) -> None:
    board = case.board()
    case.reserve(board)
    case.notion.lost = True

    saved = case.records.save(board)
    assert saved.notion_page_id == notion._same_id(SB_V1_ID)
    assert len(case.notion.created) == 1


@needs_db
@pytest.mark.parametrize(
    ("provider", "resource_type"),
    [
        ("drive", "storyboard_json"),
        ("drive", "storyboard_markdown"),
        ("notion", "storyboards"),
    ],
)
def test_unknown_resource_stops_with_manual_required(
    case: Case, provider: resources.Provider, resource_type: str
) -> None:
    board = case.board()
    case.reserve(board)
    case.records.save(board)

    key = resources.operation_key(provider, resource_type, case.candidate_id, 1)
    with connect() as conn:
        conn.execute(
            "update external_resources set status = 'UNKNOWN' where operation_key = %s",
            (key,),
        )

    case.drive.calls.clear()
    case.notion.queries.clear()
    case.notion.created.clear()
    with pytest.raises(ManualRequiredError):
        case.records.save(board)
    assert case.drive.calls == []
    assert case.notion.queries == []
    assert case.notion.created == []


@needs_db
def test_lost_notion_creation_missing_row_becomes_unknown(case: Case) -> None:
    board = case.board()
    case.reserve(board)
    case.notion.lost = True
    case.notion.hide_created = True

    with pytest.raises(ManualRequiredError):
        case.records.save(board)

    case.notion.lost = False
    case.expire("notion", "storyboards")
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            case.records.save(board)
        work = resources.read(
            resources.operation_key("notion", "storyboards", case.candidate_id, 1)
        )
        assert work is not None and work.status == "UNKNOWN"
    assert len(case.notion.created) == 1


@needs_db
def test_v2_save_preserves_v1_untouched(case: Case) -> None:
    v1_board = case.board(1, persona_version="ieum@1", title="첫 번째 콘티")
    case.reserve(v1_board, til=REF)
    v1_saved = case.records.save(v1_board)

    til_v2 = DocumentRef(document_id=REF.document_id, version=2)
    v2_board = case.board(2, persona_version="ieum@2", til_key=til_v2.key, title="두 번째 콘티")
    case.reserve(v2_board, til=til_v2)
    v2_saved = case.records.save(v2_board)

    assert v2_saved.version == 2
    assert v2_saved.json_file_id != v1_saved.json_file_id
    assert v2_saved.markdown_file_id != v1_saved.markdown_file_id
    assert v2_saved.notion_page_id != v1_saved.notion_page_id
    assert (v2_saved.source_til_page_id, v2_saved.persona_page_id) == (
        TIL_V2_PAGE,
        PERSONA_V2_PAGE,
    )

    assert len(case.drive_files("application/json")) == 2
    assert len(case.drive_files("text/markdown")) == 2
    assert len(case.notion.tables["Storyboards"]) == 2
    # v1이 그대로 유지되고 다시 저장해도 같은 결과를 돌려준다
    assert case.records.save(v1_board) == v1_saved
    v1_row = next(row for row in case.notion.tables["Storyboards"] if row["Version"] == 1)
    assert v1_row["Source TIL"] == [TIL_V1_PAGE]
    assert v1_row["Persona"] == [PERSONA_V1_PAGE]
    assert v1_row["Drive File ID"] == v1_saved.json_file_id
    assert v1_row["Drive URL"] == v1_saved.markdown_url


@needs_db
@pytest.mark.parametrize("present_version", [1, 2])
def test_missing_exact_source_til_version_never_guesses_latest(
    case: Case, present_version: int
) -> None:
    # 요구한 판본만 빼고 다른 판본만 Notion에 남겨 둔다
    wanted_version = 2 if present_version == 1 else 1
    case.notion.tables["Documents"] = [
        row for row in case.notion.tables["Documents"] if row["Version"] == present_version
    ]
    til_wanted = DocumentRef(document_id=REF.document_id, version=wanted_version)
    board = case.board(til_key=til_wanted.key)
    case.reserve(board, til=til_wanted)

    with pytest.raises(FatalError, match="Source TIL"):
        case.records.save(board)
    assert case.drive.files[2:] == []
    assert case.notion.created == []


@needs_db
@pytest.mark.parametrize("doc_type", ["RAW", None, "OTHER"])
def test_non_normalized_document_is_rejected_as_source_til(
    case: Case, doc_type: str | None
) -> None:
    if doc_type is None:
        case.notion.tables["Documents"][0].pop("Type")
    else:
        case.notion.tables["Documents"][0]["Type"] = doc_type
    board = case.board()
    case.reserve(board)

    with pytest.raises(FatalError, match="정제본"):
        case.records.save(board)
    assert case.drive.files[2:] == []
    assert case.notion.created == []


@needs_db
@pytest.mark.parametrize("present_version", [1, 2])
def test_missing_exact_persona_version_never_guesses_latest(
    case: Case, present_version: int
) -> None:
    wanted_version = 2 if present_version == 1 else 1
    case.notion.tables["Personas"] = [
        row for row in case.notion.tables["Personas"] if row["Version"] == present_version
    ]
    board = case.board(persona_version=f"ieum@{wanted_version}")
    case.reserve(board)

    with pytest.raises(FatalError, match="페르소나"):
        case.records.save(board)
    assert case.drive.files[2:] == []
    assert case.notion.created == []


@needs_db
def test_unregistered_storyboard_is_blocked(case: Case) -> None:
    board = case.board()
    with pytest.raises(FatalError, match="등록한 콘티"):
        case.records.save(board)
    assert case.drive.files[2:] == []
    assert case.notion.created == []


@needs_db
@pytest.mark.parametrize(
    ("mismatch", "expected_error", "match"),
    [
        ("stored_hash", FatalError, "본문이 다릅니다"),
        ("stored_til", FatalError, "TIL 판본"),
        ("db_hash", FatalError, "등록한 콘티와 다릅니다"),
        ("db_speaker", FatalError, "등록한 콘티와 다릅니다"),
        ("stored_drive_id", ManualRequiredError, "Drive 파일이 다릅니다"),
        ("notion_run_id", ManualRequiredError, "Run ID"),
    ],
)
def test_metadata_mismatches_are_blocked(
    case: Case, mismatch: str, expected_error: type[Exception], match: str
) -> None:
    board = case.board()
    reserved = case.reserve(board)
    stored: StoredStoryboard | None = reserved
    if mismatch == "stored_hash":
        stored = replace(reserved, content_sha256="0" * 64)
    elif mismatch == "stored_til":
        stored = replace(reserved, til_version=f"{REF.document_id}@2")
    elif mismatch == "db_hash":
        with connect() as conn:
            conn.execute(
                "update storyboard_versions set content_sha256 = %s"
                " where candidate_id = %s and version = 1",
                ("0" * 64, case.candidate_id),
            )
    elif mismatch == "db_speaker":
        with connect() as conn:
            conn.execute(
                "update storyboard_candidates set speaker_id = %s where candidate_id = %s",
                ("doldori", case.candidate_id),
            )
    elif mismatch == "stored_drive_id":
        storyboards.mark_stored(case.candidate_id, 1, "db-json-id")
        stored = replace(reserved, status="STORED", drive_file_id="other-json-id")
    elif mismatch == "notion_run_id":
        case.notion.tables["Storyboards"].append(
            {
                "url": _page_url(SB_V1_ID),
                "Title": board["title"],
                "Candidate ID": case.candidate_id,
                "Version": 1,
                "Run ID": "other-run",
                "Drive File ID": "stale-json-id",
                "Drive URL": "https://drive.google.com/file/d/stale-md-id/view",
                "Content Hash": board["content_sha256"],
                "Template Version": board["template_version"],
                "Mode": "pilot",
                "Source TIL": [TIL_V1_PAGE],
                "Persona": [PERSONA_V1_PAGE],
            }
        )

    with pytest.raises(expected_error, match=match):
        case.records.save(board, stored=stored)
    if mismatch == "notion_run_id":
        assert case.notion.created == []
    else:
        assert case.drive.files[2:] == []
        assert case.notion.created == []


@needs_db
@pytest.mark.parametrize("mime_type", ["application/json", "text/markdown"])
def test_drive_content_hash_mismatch_marks_unknown(case: Case, mime_type: str) -> None:
    board = case.board()
    case.reserve(board)
    case.records.save(board)

    (target_file,) = case.drive_files(mime_type)
    target_file["content"] = b"tampered"
    rtype = "storyboard_json" if mime_type == "application/json" else "storyboard_markdown"

    with pytest.raises(ManualRequiredError):
        case.records.save(board)
    work = resources.read(resources.operation_key("drive", rtype, case.candidate_id, 1))
    assert work is not None and work.status == "UNKNOWN"


@needs_db
def test_stored_db_without_registered_resource_is_blocked(case: Case) -> None:
    board = case.board()
    case.reserve(board)
    storyboards.mark_stored(case.candidate_id, 1, "unregistered-drive-id")

    with pytest.raises(ManualRequiredError, match="작업 기록"):
        case.records.save(board)
    assert case.drive.files[2:] == []
    assert case.notion.created == []


@needs_db
def test_mismatched_notion_markdown_url_marks_unknown(case: Case) -> None:
    board = case.board()
    case.reserve(board)
    saved = case.records.save(board)

    case.notion.tables["Storyboards"][0]["Drive URL"] = (
        "https://drive.google.com/file/d/wrong-md-id/view"
    )
    with pytest.raises(ManualRequiredError, match="Markdown"):
        case.records.save(board)
    work = resources.read(resources.operation_key("notion", "storyboards", case.candidate_id, 1))
    assert work is not None and work.status == "UNKNOWN"
    assert work.external_id == saved.notion_page_id


@needs_db
def test_fresh_save_with_mismatched_existing_notion_url_marks_unknown(case: Case) -> None:
    board = case.board()
    case.reserve(board)
    # Notion에 이미 같은 후보·판본 행이 있지만 Drive URL만 다른 파일을 가리키는 경우
    case.records.save(board)
    with connect() as conn:
        conn.execute(
            "delete from external_resources where operation_key = %s",
            (resources.operation_key("notion", "storyboards", case.candidate_id, 1),),
        )
    case.notion.tables["Storyboards"][0]["Drive URL"] = (
        "https://drive.google.com/file/d/wrong-md-id/view"
    )
    with pytest.raises(ManualRequiredError, match="Markdown"):
        case.records.save(board)
    work = resources.read(resources.operation_key("notion", "storyboards", case.candidate_id, 1))
    assert work is not None and work.status == "UNKNOWN"
    assert len(case.notion.created) == 1


@needs_db
def test_concurrent_saves_produce_single_drive_and_notion_records(case: Case) -> None:
    board = case.board()
    case.reserve(board)

    def attempt(_: int) -> StoredStoryboardRecord | None:
        with suppress(RetryableError):
            return case.records.save(board)
        return None

    with ThreadPoolExecutor(6) as pool:
        results = {item for item in pool.map(attempt, range(6)) if item is not None}

    final = case.records.save(board)
    assert results <= {final}
    assert len(case.drive_files("application/json")) == 1
    assert len(case.drive_files("text/markdown")) == 1
    assert len(case.notion.created) == 1
    assert len(case.notion.tables["Storyboards"]) == 1


def _changed(case: Case, change: str) -> None:
    """저장하는 사이에 사람이 Notion에서 고친 것을 흉내 낸다."""
    database, what = change.split(" ")
    rows = case.notion.tables[database]
    if what == "version":
        rows[0]["Version"] = 9
    elif what == "type":
        rows[0]["Type"] = "RAW"
    else:
        case.notion.trashed.add(rows[0]["url"])
        if what == "replaced":
            rows.append(rows[0] | {"url": _page_url("9" * 32)})


CHANGES = [
    *("Documents version", "Documents type", "Documents trashed", "Documents replaced"),
    *("Personas version", "Personas trashed", "Personas replaced"),
]


@needs_db
@pytest.mark.parametrize("change", CHANGES)
def test_link_changed_while_saving_to_drive_creates_no_row(
    case: Case, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def save_then_change(*args: Any, **kwargs: Any) -> str:
        file_id = save_document(*args, **kwargs)
        _changed(case, change)
        return file_id

    board = case.board()
    case.reserve(board)
    monkeypatch.setattr(storyboard_records, "save_document", save_then_change)
    with pytest.raises(ManualRequiredError, match="바뀌었습니다"):
        case.records.save(board)
    assert case.notion.created == []
    # 보낸 것이 없으므로 작업 기록도 없다. 고친 뒤 다시 부르면 이어서 한다
    key = resources.operation_key("notion", "storyboards", case.candidate_id, 1)
    assert resources.read(key) is None


@needs_db
@pytest.mark.parametrize("change", CHANGES)
def test_link_changed_while_creating_the_row_marks_unknown(
    case: Case, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def create_then_change(*args: Any, **kwargs: Any) -> dict[str, Any]:
        row = create_row(*args, **kwargs)
        _changed(case, change)
        return row

    board = case.board()
    case.reserve(board)
    monkeypatch.setattr(storyboard_records, "create_row", create_then_change)
    with pytest.raises(ManualRequiredError, match="바뀌었습니다"):
        case.records.save(board)
    work = resources.read(resources.operation_key("notion", "storyboards", case.candidate_id, 1))
    assert work is not None and work.status == "UNKNOWN"
    assert len(case.notion.created) == 1


@needs_db
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("Source TIL", [TIL_V2_PAGE]),
        ("Persona", [PERSONA_V2_PAGE]),
        ("Drive URL", "https://drive.google.com/file/d/wrong-md-id/view"),
        ("Drive File ID", "wrong-json-id"),
        ("trashed", None),
    ],
)
def test_row_changed_while_checking_the_links_marks_unknown(
    case: Case, monkeypatch: pytest.MonkeyPatch, column: str, value: Any
) -> None:
    check_links = StoryboardRecords._check_links

    def check_then_change(*args: Any) -> None:
        check_links(*args)
        rows = case.notion.tables["Storyboards"]
        if rows and column == "trashed":
            case.notion.trashed.add(rows[0]["url"])
        elif rows:
            rows[0][column] = value

    board = case.board()
    case.reserve(board)
    monkeypatch.setattr(StoryboardRecords, "_check_links", check_then_change)
    with pytest.raises(ManualRequiredError):
        case.records.save(board)
    work = resources.read(resources.operation_key("notion", "storyboards", case.candidate_id, 1))
    assert work is not None and work.status == "UNKNOWN"
    assert len(case.notion.created) == 1


@needs_db
def test_rechecks_do_not_spend_the_hourly_query_limit(case: Case) -> None:
    board = case.board()
    case.reserve(board)
    case.records.save(board)
    # Documents, Personas, Storyboards를 한 번씩만 조회하고 나머지는 페이지 ID로 읽는다
    assert len(case.notion.queries) == 3


@needs_db
def test_ids_with_underscores_are_the_same_after_notion_escapes_them(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = iter(["1a9joK_5fMtkqy5_naWY", "1Jbj_B0z__NePk"])
    monkeypatch.setattr(DriveFiles, "new_file_id", lambda _: next(ids))
    board = case.board(title="[시험] a_b_c \\ *굵게*")
    case.reserve(board)
    saved = case.records.save(board)
    assert saved.json_file_id == "1a9joK_5fMtkqy5_naWY"
    assert case.records.save(board) == saved
    key: dict[str, str | int] = {"Candidate ID": case.candidate_id, "Version": 1}
    row = NotionRecords().read("Storyboards", key, saved.notion_page_id)
    assert row["Title"] == board["title"]

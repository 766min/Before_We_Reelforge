"""페르소나 4화자 Drive 저장, Notion Personas 등록, 상태 확인 CLI를 검증한다."""

import hashlib
import json
import os
import re
from collections.abc import Iterator, Mapping
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from test_service_adapters import FakeDrive  # type: ignore[import-not-found]
from test_storyboard_node import OUTPUT, REF, TIL  # type: ignore[import-not-found]

import register_personas
from adapters import migrate, notion, persona_records, resources, run_records, storyboards
from adapters.db import connect
from adapters.drive import DriveFiles
from adapters.notion import NotionRecords
from adapters.persona_records import (
    PERSONA_NAMES,
    PERSONA_ROLES,
    check_personas,
    env_voice_ids,
    persona_guide_bytes,
    register_persona,
    resolve_persona_targets,
)
from adapters.persona_records import register_personas as register_all_personas
from adapters.storyboard_bodies import StoryboardBodies
from adapters.storyboard_records import StoryboardRecords
from common.exceptions import FatalError, ManualRequiredError
from ports.files import DocumentKind, Sharing, VideoFolder
from ports.records import Database, Key, ScheduleExpectation, Values
from storyboard.generate import PERSONAS
from storyboard.pilot import Storyboard, to_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

TIL_PAGE = "11111111111111111111111111111111"
_SPEAKERS = ("doldori", "ieum", "suseong", "master")


def _page_url(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"


def _escaped(row: dict[str, Any]) -> dict[str, Any]:
    return {
        name: re.sub(r"([\\*~`$\[\]<>{}|^_])", r"\\\1", value)
        if isinstance(value, str) and not value.startswith("https://")
        else value
        for name, value in row.items()
    }


class _MemoryFiles:
    def __init__(self) -> None:
        self.saved: dict[str, dict[str, Any]] = {}
        self.seq = 0

    def read_til(self, file_id: str, sha256: str, sharing: Sharing) -> str:
        return ""

    def new_file_id(self) -> str:
        self.seq += 1
        return f"file-{self.seq}"

    def save_document(
        self,
        content: bytes,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        self.saved[file_id] = {
            "content": content,
            "sha256": sha256,
            "kind": kind,
            "folder_id": folder_id,
            "name": name,
        }

    def check_document(
        self,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        stored = self.saved[file_id]
        assert (
            stored["sha256"],
            stored["kind"],
            stored["folder_id"],
            stored["name"],
        ) == (sha256, kind, folder_id, name)

    def read_document(
        self, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> bytes:
        return bytes(self.saved[file_id]["content"])

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        return "v"

    def move_video(
        self, file_id: str, sha256: str, run_id: str, version: int, folder: VideoFolder
    ) -> None:
        return None

    def trash_video(self, file_id: str, sha256: str, run_id: str, version: int) -> None:
        return None


class _MemoryRecords:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows: list[dict[str, Any]] = list(rows or [])

    def source_id(self, database: Database) -> str:
        return "personas-mem"

    def find(
        self, database: Database, key: Key, *, source_id: str | None = None
    ) -> dict[str, Any] | None:
        for row in self.rows:
            if all(row.get(k) == v for k, v in key.items()):
                return row
        return None

    def read(self, database: Database, key: Key, page_id: str) -> dict[str, Any]:
        raise NotImplementedError

    def create(
        self,
        database: Database,
        values: Values,
        *,
        source_id: str | None = None,
        before_write: Any = None,
    ) -> dict[str, Any]:
        raise NotImplementedError

    def set_status(
        self,
        database: Database,
        key: Key,
        column: str,
        value: str,
        *,
        page_id: str | None = None,
    ) -> None:
        raise NotImplementedError

    def set_publish_info(
        self,
        key: Key,
        values: Mapping[str, str | datetime | None],
        *,
        page_id: str | None = None,
        expected_scheduled_at: ScheduleExpectation | None = None,
    ) -> None:
        raise NotImplementedError


class _FakePersonasNotion:
    """Documents, Personas, Storyboards를 지원하는 가짜 Notion MCP."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.sources = {
            "documents-fake": "Documents",
            "personas-fake": "Personas",
            "storyboards-fake": "Storyboards",
            "publications-fake": "Publications",
        }
        self.tables: dict[str, list[dict[str, Any]]] = {
            "Documents": [
                {
                    "url": _page_url(TIL_PAGE),
                    "Title": "정제 TIL v1",
                    "Document ID": REF.document_id,
                    "Version": 1,
                    "Type": "NORMALIZED",
                }
            ],
            "Personas": [],
            "Storyboards": [],
            "Publications": [],
        }
        self.created_calls: list[tuple[str, dict[str, Any]]] = []
        self.seq = 0
        for env_name in notion.DATA_SOURCES:
            db_key = f"{env_name.split('_')[1].lower()}-fake"
            monkeypatch.setenv(env_name, db_key)
        monkeypatch.setattr(notion, "connect", lambda: Client(self._server()))

    def _server(self) -> FastMCP:
        server: FastMCP = FastMCP("fake-personas-notion")

        @server.tool(name="notion-query-data-sources")
        def query(data: dict[str, Any]) -> dict[str, Any]:
            source_id = str(data["data_source_url"]).removeprefix("collection://")
            db_name = self.sources[source_id]
            filters = data["filter"]["filters"]
            matched = [
                row
                for row in self.tables[db_name]
                if all(row.get(item["property"]) == item["value"]["value"] for item in filters)
            ]
            return {"results": [_escaped(row) for row in matched], "has_more": False}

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
                            f'<page url="{row["url"]}">\n<ancestor-path>\n'
                            f'<parent-data-source url="collection://{source_id}"'
                            f' name="{db_name}"/>\n'
                            f"</ancestor-path>\n<properties>\n{json.dumps(_escaped(row))}\n"
                            "</properties>\n</page>"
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
            (page,) = pages
            props = dict(page["properties"])
            self.seq += 1
            new_id = f"aaaaaaaa{self.seq:024d}"
            new_url = _page_url(new_id)
            self.created_calls.append((db_name, props))
            self.tables[db_name].append({"url": new_url} | props)
            return {"pages": [{"id": new_id, "url": new_url}]}

        return server


# ---- 단위 테스트 (DB 없음) ----


def test_persona_guide_bytes_and_metadata_cover_all_speakers() -> None:
    assert tuple(PERSONAS) == _SPEAKERS
    for speaker_id in _SPEAKERS:
        version, raw, digest = persona_guide_bytes(speaker_id)
        assert version == 1
        assert hashlib.sha256(raw).hexdigest() == digest
        assert speaker_id in PERSONA_NAMES
        assert PERSONA_ROLES[speaker_id] == ("COMMON" if speaker_id == "master" else "INDIVIDUAL")

    with pytest.raises(FatalError, match="등록하지 않은 화자"):
        persona_guide_bytes("unknown")


def test_register_persona_validates_previous_version(monkeypatch: pytest.MonkeyPatch) -> None:
    files = _MemoryFiles()
    records = _MemoryRecords()
    with pytest.raises(FatalError, match="Previous Version"):
        register_persona(
            files,
            records,
            "ieum",
            folder_id="folder-1",
            previous_page_id="11111111111111111111111111111111",
        )

    monkeypatch.setitem(PERSONAS, "ieum", 2)
    with pytest.raises(FatalError, match="Previous Version"):
        register_persona(files, records, "ieum", folder_id="folder-1")


def test_resolve_persona_targets_uses_subfolders_or_root_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drive = FakeDrive(monkeypatch)
    monkeypatch.delenv("DRIVE_PERSONAS_FOLDER_ID", raising=False)
    with pytest.raises(FatalError, match="01_personas"):
        resolve_persona_targets()

    folder_kind = "application/vnd.google-apps.folder"
    singular_folder = drive.add("root", "01_persona", folder_kind)
    assert resolve_persona_targets(("ieum",)) == {
        "ieum": (singular_folder["id"], "ieum-v001.md"),
    }

    personas_folder = drive.add("root", "01_personas", folder_kind)
    with pytest.raises(ManualRequiredError, match="모두 있습니다"):
        resolve_persona_targets(("ieum",))

    drive.files.remove(singular_folder)
    ieum_folder = drive.add(personas_folder["id"], "ieum", folder_kind)

    targets = resolve_persona_targets(("ieum", "suseong"))
    assert targets == {
        "ieum": (ieum_folder["id"], "v001.md"),
        "suseong": (personas_folder["id"], "suseong-v001.md"),
    }

    with pytest.raises(FatalError, match="폴더 ID"):
        resolve_persona_targets(("ieum",), personas_folder_id="bad folder id")


def test_check_personas_and_cli_check(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    hashes = {speaker: persona_guide_bytes(speaker)[2] for speaker in _SPEAKERS}
    records = _MemoryRecords(
        [
            {
                "url": _page_url("11111111111111111111111111111111"),
                "Persona ID": "doldori",
                "Version": 1,
                "Drive File ID": "f-doldori",
                "Content Hash": hashes["doldori"],
            },
            {
                "url": _page_url("22222222222222222222222222222222"),
                "Persona ID": "ieum",
                "Version": 1,
                "Drive File ID": "f-ieum",
                "Content Hash": "0" * 64,
            },
        ]
    )
    checked = check_personas(records)
    assert [
        (item.speaker_id, item.notion_page_id is not None, item.hash_matches) for item in checked
    ] == [
        ("doldori", True, True),
        ("ieum", True, False),
        ("suseong", False, False),
        ("master", False, False),
    ]

    monkeypatch.setattr(register_personas, "NotionRecords", lambda: records)
    assert register_personas.main(["--check"]) == 1
    out = capsys.readouterr().out
    assert "[확인] doldori@1" in out
    assert "[불일치] ieum@1" in out
    assert "[누락] suseong@1" in out
    assert "[누락] master@1" in out

    # 4화자 모두 맞으면 0을 돌려준다
    records.rows = [
        {
            "url": _page_url(f"{idx}" * 32),
            "Persona ID": speaker,
            "Version": 1,
            "Drive File ID": f"f-{speaker}",
            "Content Hash": hashes[speaker],
        }
        for idx, speaker in enumerate(_SPEAKERS, start=1)
    ]
    assert register_personas.main(["--check"]) == 0


def test_env_voice_ids_validates_all_speakers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTS_VOICE_ID_A", "voiceA1")
    monkeypatch.setenv("TTS_VOICE_ID_B", "voiceB2")
    monkeypatch.setenv("TTS_VOICE_ID_C", "voiceC3")
    monkeypatch.setenv("TTS_VOICE_ID_MS", "voiceMS4")
    assert env_voice_ids() == {
        "doldori": "voiceC3",
        "ieum": "voiceB2",
        "suseong": "voiceA1",
        "master": "voiceMS4",
    }

    monkeypatch.setenv("TTS_VOICE_ID_MS", "bad/voice")
    with pytest.raises(FatalError, match="TTS_VOICE_ID_MS"):
        env_voice_ids()


# ---- PG16 통합 테스트 ----


@pytest.fixture
def pg_personas(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[FakeDrive, _FakePersonasNotion]]:
    migrate.run()
    fake_drive = FakeDrive(monkeypatch)
    folder_kind = "application/vnd.google-apps.folder"
    fake_drive.add("root", "01_personas", folder_kind)
    fake_notion = _FakePersonasNotion(monkeypatch)
    try:
        yield fake_drive, fake_notion
    finally:
        with connect() as conn:
            conn.execute(
                "delete from external_resources where operation_key like %s",
                ("drive:persona_markdown:%",),
            )
            conn.execute(
                "delete from external_resources where operation_key like %s",
                ("notion:personas:%",),
            )


@needs_db
def test_register_all_four_personas_is_idempotent_and_connects_storyboards(
    pg_personas: tuple[FakeDrive, _FakePersonasNotion], monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_drive, fake_notion = pg_personas
    monkeypatch.delenv("DRIVE_PERSONAS_FOLDER_ID", raising=False)
    monkeypatch.setenv("TTS_VOICE_ID_A", "voiceSuseong")
    monkeypatch.setenv("TTS_VOICE_ID_B", "voiceIeum")
    monkeypatch.setenv("TTS_VOICE_ID_C", "voiceDoldori")
    monkeypatch.setenv("TTS_VOICE_ID_MS", "voiceMaster")

    assert register_personas.main(["--include-voice-ids"]) == 0
    assert len(fake_notion.tables["Personas"]) == 4
    assert len(fake_notion.created_calls) == 4
    assert {row["Persona ID"] for row in fake_notion.tables["Personas"]} == set(_SPEAKERS)
    assert {
        row["Persona ID"]: (row["Name"], row["Role"], row["Status"], row["Voice ID"])
        for row in fake_notion.tables["Personas"]
    } == {
        "doldori": ("돌돌이", "INDIVIDUAL", "ACTIVE", "voiceDoldori"),
        "ieum": ("이음", "INDIVIDUAL", "ACTIVE", "voiceIeum"),
        "suseong": ("수성", "INDIVIDUAL", "ACTIVE", "voiceSuseong"),
        "master": ("마스터", "COMMON", "ACTIVE", "voiceMaster"),
    }

    for speaker in _SPEAKERS:
        drive_work = resources.read(
            resources.operation_key("drive", "persona_markdown", speaker, 1)
        )
        notion_work = resources.read(resources.operation_key("notion", "personas", speaker, 1))
        assert drive_work is not None and drive_work.status == "DONE"
        assert notion_work is not None and notion_work.status == "DONE"
        with connect() as conn:
            run_ids = conn.execute(
                "select run_id from external_resources where operation_key in (%s, %s)",
                (drive_work.operation_key, notion_work.operation_key),
            ).fetchall()
        assert run_ids == [(None,), (None,)]

    # 두 번째 실행에서는 새로 만들지 않고 기존 행과 파일을 확인만 한다
    assert register_personas.main(["--include-voice-ids"]) == 0
    assert len(fake_notion.created_calls) == 4
    assert register_personas.main(["--check"]) == 0

    # 등록한 4화자로 Storyboards 저장 시 Personas 조회가 모두 통과한다
    run_id = "bef58sb-" + os.urandom(4).hex()
    folder_kind = "application/vnd.google-apps.folder"
    sb_json = fake_drive.add("root", "04_sb_json", folder_kind)
    sb_md = fake_drive.add("root", "04_sb_md", folder_kind)
    records = StoryboardRecords(
        bodies=StoryboardBodies(DriveFiles(), sb_json["id"]),
        records=NotionRecords(),
        markdown_folder_id=sb_md["id"],
    )
    run_records.set_status(run_id, "DRAFT")
    try:
        for speaker in _SPEAKERS:
            cand_id = f"{run_id}-{speaker}"
            board = to_saved(
                Storyboard.model_validate(json.loads(OUTPUT)),
                candidate_id=cand_id,
                version=1,
                speaker_id=speaker,
                persona_version=f"{speaker}@1",
            )
            facts = [fact.ref for fact in TIL.facts]
            stored = storyboards.reserve(
                board,
                run_id=run_id,
                til=REF,
                facts=facts,
                technical_retry_count=0,
                after_evaluation=False,
            )
            saved = records.save(board, stored=stored)
            assert saved.persona_page_id
    finally:
        with connect() as conn:
            for speaker in _SPEAKERS:
                cand_id = f"{run_id}-{speaker}"
                for key in (
                    resources.operation_key("drive", "storyboard_json", cand_id, 1),
                    resources.operation_key("drive", "storyboard_markdown", cand_id, 1),
                    resources.operation_key("notion", "storyboards", cand_id, 1),
                ):
                    conn.execute("delete from external_resources where operation_key = %s", (key,))
            conn.execute(
                "delete from storyboard_versions where candidate_id like %s", (f"{run_id}-%",)
            )
            conn.execute("delete from storyboard_candidates where run_id = %s", (run_id,))
            conn.execute("delete from execution_events where run_id = %s", (run_id,))
            with suppress(Exception):
                conn.execute("delete from workflow_runs where run_id = %s", (run_id,))


@needs_db
def test_register_personas_stops_on_changed_guide_without_duplicate(
    pg_personas: tuple[FakeDrive, _FakePersonasNotion], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, fake_notion = pg_personas
    targets = resolve_persona_targets(("ieum",))
    register_all_personas(DriveFiles(), NotionRecords(), targets, speakers=("ieum",))
    assert len(fake_notion.tables["Personas"]) == 1

    monkeypatch.setattr(
        persona_records,
        "persona_guide_bytes",
        lambda speaker: (1, b"# modified", hashlib.sha256(b"# modified").hexdigest()),
    )
    with pytest.raises(FatalError, match="다른 내용"):
        register_all_personas(DriveFiles(), NotionRecords(), targets, speakers=("ieum",))
    assert len(fake_notion.tables["Personas"]) == 1


@needs_db
def test_register_persona_voice_id_mismatch_and_idempotency(
    pg_personas: tuple[FakeDrive, _FakePersonasNotion],
) -> None:
    _, fake_notion = pg_personas
    (folder_id, file_name) = resolve_persona_targets(("ieum",))["ieum"]
    files, records = DriveFiles(), NotionRecords()

    # Voice ID 없이 등록한 뒤 Voice ID를 붙여 재실행하면 중복 없이 ManualRequiredError를 낸다
    register_persona(files, records, "ieum", folder_id=folder_id, file_name=file_name)
    assert len(fake_notion.tables["Personas"]) == 1
    with pytest.raises(ManualRequiredError, match="Voice ID가 요청값과 다릅니다: ieum@1"):
        register_persona(
            files,
            records,
            "ieum",
            folder_id=folder_id,
            file_name=file_name,
            voice_id="voiceIeum",
        )
    assert len(fake_notion.tables["Personas"]) == 1

    # Voice ID를 넣어 등록한 뒤 같은 값 또는 생략으로 재실행하면 멱등하게 성공한다
    (suseong_folder, suseong_file) = resolve_persona_targets(("suseong",))["suseong"]
    first = register_persona(
        files,
        records,
        "suseong",
        folder_id=suseong_folder,
        file_name=suseong_file,
        voice_id="voiceSuseong",
    )
    same = register_persona(
        files,
        records,
        "suseong",
        folder_id=suseong_folder,
        file_name=suseong_file,
        voice_id="voiceSuseong",
    )
    omitted = register_persona(
        files,
        records,
        "suseong",
        folder_id=suseong_folder,
        file_name=suseong_file,
    )
    assert first.notion_page_id == same.notion_page_id == omitted.notion_page_id
    assert len(fake_notion.tables["Personas"]) == 2

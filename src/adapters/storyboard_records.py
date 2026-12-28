"""콘티 JSON·Markdown을 Drive에 저장하고 Notion Storyboards 행과 영속 기록을 연결한다."""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.records import RecordStore, Values
from ports.storyboards import StoredStoryboard
from storyboard.pilot import (
    CodeVisual,
    ComparisonVisual,
    FlowVisual,
    SavedStoryboard,
    validate_saved,
)

from . import resources, storyboards
from .db import connect
from .notion import _DRIVE_LINK, _page_id, _same_content
from .save_once import create_row, save_document
from .storyboard_bodies import StoryboardBodies

_VERSION_REF = re.compile(r"^([^@#\s]+)@([1-9][0-9]*)$")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MARKUP = re.compile(r"[\\`*_\[\]<>#|~&]")
_LIST_START = re.compile(r"^(\d*)([-+=.)])")
_LANGUAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_+#.-]*")


@dataclass(frozen=True)
class StoredStoryboardRecord:
    """Drive JSON·Markdown과 Notion Storyboards 연결을 마친 콘티 기록."""

    candidate_id: str
    version: int
    run_id: str
    content_sha256: str
    json_file_id: str
    markdown_file_id: str
    markdown_url: str
    notion_page_id: str
    notion_url: str
    source_til_page_id: str
    persona_page_id: str


def render_markdown(storyboard: dict[str, Any] | SavedStoryboard) -> str:
    """콘티를 평가 점수 없이 결정적인 UTF-8 Markdown으로 렌더링한다."""
    raw = storyboard.model_dump() if isinstance(storyboard, SavedStoryboard) else storyboard
    try:
        board = validate_saved(raw)
    except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
        raise FatalError("콘티의 형식이나 해시가 맞지 않습니다.") from None

    lines = [
        f"# {_plain(board.title)}",
        "",
        f"- Candidate ID: {board.candidate_id}",
        f"- Version: {board.version}",
        f"- Speaker: {board.speaker_id}",
        f"- Persona Version: {board.persona_version}",
        f"- Template Version: {board.template_version}",
        f"- Hook Type: {board.hook_type}",
        f"- Content Hash: {board.content_sha256}",
        "",
        "## Caption",
        "",
        _plain(board.caption),
        "",
        "## Scenes",
    ]
    for scene in board.scenes:
        evidence = ", ".join(scene.evidence_refs) if scene.evidence_refs else "(none)"
        lines.extend(
            [
                "",
                f"### {scene.scene_id} ({scene.visual_type})",
                "",
                f"- Subtitle: {_plain(scene.subtitle)}",
                f"- Narration: {_plain(scene.narration)}",
                f"- Screen: {_plain(scene.screen)}",
                f"- Evidence Refs: {evidence}",
            ]
        )
        visual = scene.visual
        if isinstance(visual, CodeVisual):
            highlights = ", ".join(map(str, visual.highlight_lines))
            fence = _code_fence(visual.code)
            language = visual.language if _LANGUAGE.fullmatch(visual.language) else ""
            if not language:  # 울타리 뒤에 적으면 코드 블록이 깨질 수 있다
                lines.append(f"- Language: {_plain(visual.language)}")
            lines.extend(
                [
                    f"- Highlight Lines: {highlights}",
                    "",
                    f"{fence}{language}",
                    visual.code,
                    fence,
                ]
            )
        elif isinstance(visual, FlowVisual):
            highlights = ", ".join(map(str, visual.highlight_steps))
            lines.extend(["- Visual Kind: flow", f"- Highlight Steps: {highlights}"])
            lines.extend(
                f"{index}. {_plain(step)}" for index, step in enumerate(visual.steps, start=1)
            )
        elif isinstance(visual, ComparisonVisual):
            lines.extend(
                [
                    "- Visual Kind: comparison",
                    f"- Left: {_plain(visual.left)}",
                    f"- Right: {_plain(visual.right)}",
                    f"- Difference: {_plain(visual.difference)}",
                    f"- Highlight: {visual.highlight}",
                ]
            )
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class StoryboardRecords:
    """콘티 JSON·Markdown을 Drive에 남기고 정확한 TIL·Persona 판본으로 Storyboards 행을 만든다."""

    bodies: StoryboardBodies
    records: RecordStore
    markdown_folder_id: str | None = None

    def save(
        self, storyboard: dict[str, Any], *, stored: StoredStoryboard | None = None
    ) -> StoredStoryboardRecord:
        """등록된 콘티의 JSON과 Markdown을 저장하고 Notion Storyboards 행과 연결한다."""
        try:
            board = validate_saved(storyboard)
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise FatalError("콘티의 형식이나 해시가 맞지 않습니다.") from None

        key = f"{board.candidate_id}@{board.version}"
        if stored is not None:
            if (
                stored.candidate_id,
                stored.version,
                stored.content_sha256,
            ) != (board.candidate_id, board.version, board.content_sha256):
                raise FatalError(f"요청한 콘티 판본과 본문이 다릅니다: {key}")
            if stored.status == "STORED" and (
                not stored.drive_file_id or not stored.drive_file_id.strip()
            ):
                raise FatalError(f"저장 완료된 콘티에 Drive 파일 ID가 없습니다: {key}")

        md_folder = self.markdown_folder_id
        if md_folder is None:
            md_folder = self.bodies.folder_id
        elif not md_folder.strip():
            raise FatalError("Markdown을 저장할 Drive 폴더 ID를 확인하세요.")

        persona_id, persona_ver = _split_version(board.persona_version, "페르소나 판본")
        if persona_id != board.speaker_id:
            raise FatalError(f"콘티 화자와 페르소나 판본이 다릅니다: {key}")

        with connect() as conn:
            row = conn.execute(
                "select c.run_id, c.speaker_id, v.content_sha256, v.status, v.drive_file_id,"
                " v.til_version from storyboard_versions v"
                " join storyboard_candidates c using (candidate_id)"
                " where v.candidate_id = %s and v.version = %s",
                (board.candidate_id, board.version),
            ).fetchone()
        if not row:
            raise FatalError(f"등록한 콘티가 없습니다: {key}")

        run_id, speaker_id, db_hash, db_status, db_drive_file_id, til_version = row
        if (db_hash, speaker_id) != (board.content_sha256, board.speaker_id):
            raise FatalError(f"등록한 콘티와 다릅니다: {key}")
        if stored is not None and stored.til_version != til_version:
            raise FatalError(f"등록한 콘티의 TIL 판본이 다릅니다: {key}")

        doc_id, doc_ver = _split_version(til_version, "TIL 판본")
        _check_prior_resources(
            board.candidate_id,
            board.version,
            db_drive_file_id=db_drive_file_id,
            stored_drive_file_id=stored.drive_file_id if stored is not None else None,
        )

        source_til_page_id = self._resolve_til(doc_id, doc_ver, til_version)
        persona_page_id = self._resolve_persona(persona_id, persona_ver, board.persona_version)

        json_bytes = json.dumps(storyboard, ensure_ascii=False, sort_keys=True).encode("utf-8")
        json_file_id = self.bodies.save_body(storyboard)
        if db_drive_file_id is not None and json_file_id != db_drive_file_id:
            raise ManualRequiredError(f"DB와 작업 기록의 Drive 파일이 다릅니다: {key}")
        storyboards.mark_stored(board.candidate_id, board.version, json_file_id)

        markdown_bytes = render_markdown(board).encode("utf-8")
        markdown_file_id = save_document(
            self.bodies.files,
            markdown_bytes,
            kind="text/markdown",
            folder_id=md_folder,
            name=_markdown_name(board.candidate_id, board.version),
            resource_type="storyboard_markdown",
            target_id=board.candidate_id,
            version=board.version,
            run_id=run_id,
        )
        markdown_url = _drive_url(markdown_file_id)

        notion_values: dict[str, str | int | float | list[str]] = {
            "Title": board.title,
            "Candidate ID": board.candidate_id,
            "Version": board.version,
            "Run ID": run_id,
            "Drive File ID": json_file_id,
            "Drive URL": markdown_url,
            "Content Hash": board.content_sha256,
            "Template Version": board.template_version,
            "Mode": "pilot",
            "Source TIL": [source_til_page_id],
            "Persona": [persona_page_id],
        }
        values: Values = notion_values
        links = (source_til_page_id, persona_page_id)
        # Drive에 저장하는 사이에 사람이 Notion에서 고쳤을 수 있어 만들기 직전과 만든 뒤에 다시 본다
        self._check_links(board, doc_id, doc_ver, persona_ver, links)
        notion_row = create_row(self.records, "Storyboards", values, run_id=run_id)
        notion_page_id = _page_id(notion_row, "Storyboards")
        self._check_links(board, doc_id, doc_ver, persona_ver, links)
        notion_row = self._read_row(board, values, notion_page_id)
        _verify_markdown_link(notion_row, markdown_file_id, board.candidate_id, board.version)
        self._verify_registered(
            board=board,
            db_status=db_status,
            json_file_id=json_file_id,
            json_sha256=hashlib.sha256(json_bytes).hexdigest(),
            markdown_file_id=markdown_file_id,
            markdown_sha256=hashlib.sha256(markdown_bytes).hexdigest(),
            notion_page_id=notion_page_id,
        )

        return StoredStoryboardRecord(
            candidate_id=board.candidate_id,
            version=board.version,
            run_id=run_id,
            content_sha256=board.content_sha256,
            json_file_id=json_file_id,
            markdown_file_id=markdown_file_id,
            markdown_url=markdown_url,
            notion_page_id=notion_page_id,
            notion_url=str(notion_row["url"]),
            source_til_page_id=source_til_page_id,
            persona_page_id=persona_page_id,
        )

    def _resolve_til(self, document_id: str, version: int, raw: str) -> str:
        row = self.records.find("Documents", {"Document ID": document_id, "Version": version})
        if row is None:
            raise FatalError(f"Documents에서 정확한 Source TIL 판본을 찾지 못했습니다: {raw}")
        if row.get("Type") != "NORMALIZED":
            raise FatalError(f"Source TIL은 정제본이어야 합니다: {raw}")
        return _page_id(row, "Documents")

    def _resolve_persona(self, persona_id: str, version: int, raw: str) -> str:
        row = self.records.find("Personas", {"Persona ID": persona_id, "Version": version})
        if row is None:
            raise FatalError(f"Personas에서 정확한 페르소나 판본을 찾지 못했습니다: {raw}")
        return _page_id(row, "Personas")

    def _check_links(
        self,
        board: SavedStoryboard,
        document_id: str,
        document_version: int,
        persona_version: int,
        expected: tuple[str, str],
    ) -> None:
        """두 관계의 판본과 페이지가 처음 찾은 그대로가 아니면 행을 확인 필요로 남긴다."""
        try:
            til = self.records.find(
                "Documents", {"Document ID": document_id, "Version": document_version}
            )
            persona = self.records.find(
                "Personas", {"Persona ID": board.speaker_id, "Version": persona_version}
            )
            same = (
                til is not None
                and til.get("Type") == "NORMALIZED"
                and persona is not None
                and (_page_id(til, "Documents"), _page_id(persona, "Personas")) == expected
            )
        except ManualRequiredError:  # 같은 판본의 행이 둘이 됐을 때도 여기로 온다
            same = False
        if not same:
            _mark_row_unknown(board.candidate_id, board.version)
            raise ManualRequiredError(
                "저장하는 사이에 Source TIL이나 Persona 행이 바뀌었습니다:"
                f" {board.candidate_id}@{board.version}"
            )

    def _read_row(self, board: SavedStoryboard, values: Values, page_id: str) -> dict[str, Any]:
        """연결을 확인하는 사이에 사람이 행을 고쳤을 수 있어 마지막에 다시 읽어 대조한다."""
        key = f"{board.candidate_id}@{board.version}"
        try:
            row = self.records.find(
                "Storyboards", {"Candidate ID": board.candidate_id, "Version": board.version}
            )
            # 방금 만든 행은 조회에 늦게 보일 수 있다. 지워졌으면 다음 저장이 멈춘다
            if row is None:
                raise RetryableError(f"Storyboards 행이 아직 조회되지 않습니다: {key}")
            _same_content("Storyboards", row, values)
            if _page_id(row, "Storyboards") != page_id:
                raise ManualRequiredError(f"Storyboards 행이 만든 행과 다릅니다: {key}")
        except ManualRequiredError:
            _mark_row_unknown(board.candidate_id, board.version)
            raise
        return row

    def _verify_registered(
        self,
        *,
        board: SavedStoryboard,
        db_status: str,
        json_file_id: str,
        json_sha256: str,
        markdown_file_id: str,
        markdown_sha256: str,
        notion_page_id: str,
    ) -> None:
        key = f"{board.candidate_id}@{board.version}"
        stored_row = storyboards.read(board.candidate_id, board.version)
        if (
            stored_row is None
            or stored_row.status != "STORED"
            or stored_row.drive_file_id != json_file_id
            or stored_row.content_sha256 != board.content_sha256
        ):
            raise ManualRequiredError(
                f"콘티 DB 저장 상태({db_status})가 확인되지 않았습니다: {key}"
            )

        json_work = resources.read(
            resources.operation_key("drive", "storyboard_json", board.candidate_id, board.version)
        )
        md_work = resources.read(
            resources.operation_key(
                "drive", "storyboard_markdown", board.candidate_id, board.version
            )
        )
        notion_work = resources.read(
            resources.operation_key("notion", "storyboards", board.candidate_id, board.version)
        )
        if (
            json_file_id == markdown_file_id
            or json_work is None
            or json_work.status != "DONE"
            or json_work.external_id != json_file_id
            or json_work.content_hash != json_sha256
            or md_work is None
            or md_work.status != "DONE"
            or md_work.external_id != markdown_file_id
            or md_work.content_hash != markdown_sha256
            or notion_work is None
            or notion_work.status != "DONE"
            or notion_work.external_id != notion_page_id
        ):
            raise ManualRequiredError(f"저장된 외부 작업 기록이 일치하지 않습니다: {key}")


def _split_version(value: str, label: str) -> tuple[str, int]:
    match = _VERSION_REF.fullmatch(value)
    if match is None:
        raise FatalError(f"{label} 형식이 잘못됐습니다: {value}")
    return match[1], int(match[2])


def _markdown_name(candidate_id: str, version: int) -> str:
    return f"{candidate_id}-v{version:03}.md"


def _drive_url(file_id: str) -> str:
    return f"https://drive.google.com/file/d/{file_id}/view"


def _plain(text: str) -> str:
    """AI가 쓴 글이 제목이나 목록, 코드 블록이 되지 않게 한 줄의 일반 글로 적는다."""
    lines = [_MARKUP.sub(r"\\\g<0>", line.strip()) for line in text.strip().splitlines()]
    return _LIST_START.sub(r"\1\\\2", "<br>".join(lines))


def _code_fence(code: str) -> str:
    longest = max((len(run) for run in re.findall(r"`+", code)), default=0)
    return "`" * max(3, longest + 1)


def _check_prior_resources(
    candidate_id: str,
    version: int,
    *,
    db_drive_file_id: str | None,
    stored_drive_file_id: str | None,
) -> None:
    key = f"{candidate_id}@{version}"
    if (
        db_drive_file_id is not None
        and stored_drive_file_id is not None
        and db_drive_file_id != stored_drive_file_id
    ):
        raise ManualRequiredError(f"DB와 요청의 Drive 파일이 다릅니다: {key}")

    json_work = resources.read(
        resources.operation_key("drive", "storyboard_json", candidate_id, version)
    )
    md_work = resources.read(
        resources.operation_key("drive", "storyboard_markdown", candidate_id, version)
    )
    notion_work = resources.read(
        resources.operation_key("notion", "storyboards", candidate_id, version)
    )
    for work in (json_work, md_work, notion_work):
        if work and work.status == "UNKNOWN":
            raise ManualRequiredError(f"이전 저장 결과를 사람이 확인해야 합니다: {key}")

    expected_json_id = db_drive_file_id or stored_drive_file_id
    if expected_json_id is not None:
        if json_work is None or json_work.status == "PENDING":
            raise ManualRequiredError(f"DB와 작업 기록의 Drive 파일이 다릅니다: {key}")
        if json_work.external_id != expected_json_id:
            raise ManualRequiredError(f"DB와 작업 기록의 Drive 파일이 다릅니다: {key}")


def _verify_markdown_link(
    notion_row: dict[str, Any],
    markdown_file_id: str,
    candidate_id: str,
    version: int,
) -> None:
    shown = notion_row.get("Drive URL")
    match = _DRIVE_LINK.fullmatch(shown) if isinstance(shown, str) else None
    if match is None or match[1] != markdown_file_id:
        _mark_row_unknown(candidate_id, version)
        raise ManualRequiredError(
            f"Storyboards의 Drive URL이 Markdown 파일과 다릅니다: {candidate_id}@{version}"
        )


def _mark_row_unknown(candidate_id: str, version: int) -> None:
    """만든 행을 확인 필요로 남긴다. 아직 만들지 않았으면 남길 기록이 없다."""
    work = resources.read(resources.operation_key("notion", "storyboards", candidate_id, version))
    if (
        work is not None
        and work.status == "DONE"
        and work.content_hash is not None
        and _SHA256.fullmatch(work.content_hash)
    ):
        claim = resources.claim(
            "notion",
            "storyboards",
            candidate_id,
            version,
            content_hash=work.content_hash,
            parent_id=work.parent_id,
        )
        if claim.status == "DONE":
            resources.unknown(claim)
        else:
            resources.release(claim)

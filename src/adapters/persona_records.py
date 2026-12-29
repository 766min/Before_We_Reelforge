"""페르소나 Markdown을 Drive에 저장하고 Notion Personas DB에 판본을 등록·확인한다."""

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastmcp import Client

from common.config import optional, require
from common.exceptions import FatalError, ManualRequiredError
from ports.files import FileStore
from ports.records import RecordStore, Values
from storyboard import generate
from storyboard.generate import PERSONAS, load_persona

from . import drive
from .elevenlabs import _VOICES, speaker_voices
from .mcp_call import run
from .notion import _page_id
from .save_once import create_row, save_document
from .storyboard_records import _drive_url

PERSONA_NAMES: dict[str, str] = {
    "doldori": "돌돌이",
    "ieum": "이음",
    "suseong": "수성",
    "master": "마스터",
}
PERSONA_ROLES: dict[str, str] = {
    "doldori": "INDIVIDUAL",
    "ieum": "INDIVIDUAL",
    "suseong": "INDIVIDUAL",
    "master": "COMMON",
}
PERSONAS_FOLDER_NAME = "01_personas"
PERSONAS_FOLDER_FALLBACK = "01_persona"
_FOLDER_ID = re.compile(r"[A-Za-z0-9_-]+")


@dataclass(frozen=True)
class RegisteredPersona:
    """Drive 저장과 Notion Personas 등록을 마친 화자 판본."""

    speaker_id: str
    version: int
    file_id: str
    sha256: str
    drive_url: str
    notion_page_id: str
    notion_url: str


@dataclass(frozen=True)
class PersonaCheck:
    """Notion Personas DB에 화자 판본이 등록돼 있는지 조회한 결과."""

    speaker_id: str
    version: int
    local_sha256: str
    notion_page_id: str | None
    notion_url: str | None
    drive_file_id: str | None
    content_hash: str | None
    hash_matches: bool


def _validate_speaker(speaker_id: str) -> int:
    if speaker_id not in PERSONAS or speaker_id not in PERSONA_NAMES:
        raise FatalError(f"등록하지 않은 화자입니다: {speaker_id}")
    return PERSONAS[speaker_id]


def persona_guide_bytes(speaker_id: str) -> tuple[int, bytes, str]:
    """등록된 화자의 현재 판본, Markdown 바이트, SHA-256 해시를 돌려준다."""
    version = _validate_speaker(speaker_id)
    persona, _ = load_persona(speaker_id)
    path = Path(generate.__file__).parent / "personas" / f"{speaker_id}.md"
    raw = path.read_bytes()
    if raw.decode("utf-8") != persona.guide:
        raise FatalError(f"화자 지침 파일 내용이 일치하지 않습니다: {speaker_id}")
    return version, raw, hashlib.sha256(raw).hexdigest()


def resolve_persona_targets(
    speakers: Sequence[str] = tuple(PERSONAS),
    *,
    root_folder_id: str | None = None,
    personas_folder_id: str | None = None,
) -> dict[str, tuple[str, str]]:
    """Drive의 01_personas(없으면 01_persona) 폴더를 찾아 화자별 저장 위치와 파일 이름을 정한다.

    선택한 폴더 아래에 {speaker_id} 하위 폴더가 미리 만들어져 있으면 그 안에 vNNN.md로 저장하고,
    없으면 선택한 폴더 바로 아래에 {speaker_id}-vNNN.md로 저장한다.
    """
    selected = tuple(speakers)
    for speaker_id in selected:
        _validate_speaker(speaker_id)
    if not selected:
        return {}

    explicit = (personas_folder_id or optional("DRIVE_PERSONAS_FOLDER_ID", "")).strip()
    if explicit:
        if not _FOLDER_ID.fullmatch(explicit):
            raise FatalError("페르소나 Drive 폴더 ID를 확인하세요.")
        base_id_override: str | None = explicit
    else:
        base_id_override = None
        root = (root_folder_id or require("DRIVE_ROOT_FOLDER_ID")).strip()
        if not _FOLDER_ID.fullmatch(root):
            raise FatalError("Drive 루트 폴더 ID를 확인하세요.")

    async def work(client: Client[Any]) -> dict[str, tuple[str, str]]:
        if base_id_override:
            base_id = base_id_override
        else:
            plural = await drive._find(client, root, PERSONAS_FOLDER_NAME, is_folder=True)
            singular = await drive._find(client, root, PERSONAS_FOLDER_FALLBACK, is_folder=True)
            if plural is not None and singular is not None:
                raise ManualRequiredError(
                    "Drive에 01_personas와 01_persona 폴더가 모두 있습니다. "
                    "DRIVE_PERSONAS_FOLDER_ID 또는 --folder-id로 지정하세요."
                )
            found = plural or singular
            if found is None:
                raise FatalError(
                    "Drive에 01_personas(또는 01_persona) 폴더가 없습니다. 먼저 만들어 주세요."
                )
            base_id = found
        targets: dict[str, tuple[str, str]] = {}
        for speaker_id in selected:
            version = PERSONAS[speaker_id]
            subfolder = await drive._find(client, base_id, speaker_id, is_folder=True)
            if subfolder is not None:
                targets[speaker_id] = (subfolder, f"v{version:03d}.md")
            else:
                targets[speaker_id] = (base_id, f"{speaker_id}-v{version:03d}.md")
        return targets

    return run(drive.connect, work)


def register_persona(
    files: FileStore,
    records: RecordStore,
    speaker_id: str,
    *,
    folder_id: str,
    file_name: str | None = None,
    voice_id: str | None = None,
    previous_page_id: str | None = None,
) -> RegisteredPersona:
    """화자 한 명의 현재 지침을 Drive에 올리고 Notion Personas에 한 번만 등록한다."""
    version, content, content_sha256 = persona_guide_bytes(speaker_id)
    if version == 1 and previous_page_id is not None:
        raise FatalError(f"첫 판본({speaker_id}@1)에는 Previous Version을 넣을 수 없습니다.")
    if version > 1 and not (previous_page_id and previous_page_id.strip()):
        raise FatalError(f"다음 판본({speaker_id}@{version})에는 Previous Version이 필요합니다.")

    target_name = file_name or f"{speaker_id}-v{version:03d}.md"
    file_id = save_document(
        files,
        content,
        kind="text/markdown",
        folder_id=folder_id,
        name=target_name,
        resource_type="persona_markdown",
        target_id=speaker_id,
        version=version,
        run_id=None,
    )
    drive_url = _drive_url(file_id)

    notion_values: dict[str, str | int | float | list[str]] = {
        "Name": PERSONA_NAMES[speaker_id],
        "Persona ID": speaker_id,
        "Version": version,
        "Role": PERSONA_ROLES[speaker_id],
        "Status": "ACTIVE",
        "Drive File ID": file_id,
        "Content Hash": content_sha256,
        "Drive URL": drive_url,
    }
    if voice_id is not None and voice_id.strip():
        notion_values["Voice ID"] = voice_id.strip()
    if previous_page_id is not None:
        notion_values["Previous Version"] = [previous_page_id]

    values: Values = notion_values
    row = create_row(records, "Personas", values, run_id=None)
    if voice_id is not None and voice_id.strip() and row.get("Voice ID") != voice_id.strip():
        raise ManualRequiredError(
            f"이미 등록된 페르소나 행의 Voice ID가 요청값과 다릅니다: {speaker_id}@{version}"
        )
    notion_page_id = _page_id(row, "Personas")
    return RegisteredPersona(
        speaker_id=speaker_id,
        version=version,
        file_id=file_id,
        sha256=content_sha256,
        drive_url=drive_url,
        notion_page_id=notion_page_id,
        notion_url=str(row["url"]),
    )


def register_personas(
    files: FileStore,
    records: RecordStore,
    targets: str | Mapping[str, tuple[str, str]],
    *,
    speakers: Sequence[str] = tuple(PERSONAS),
    voice_ids: Mapping[str, str] | None = None,
    previous_page_ids: Mapping[str, str] | None = None,
) -> tuple[RegisteredPersona, ...]:
    """지정한 화자 목록(기본 4화자)을 순서대로 Drive와 Notion Personas에 등록한다."""
    voices = voice_ids or {}
    previous = previous_page_ids or {}
    registered: list[RegisteredPersona] = []
    for speaker_id in speakers:
        _validate_speaker(speaker_id)
        if isinstance(targets, str):
            folder_id, file_name = targets, None
        else:
            if speaker_id not in targets:
                raise FatalError(f"화자 저장 폴더를 찾지 못했습니다: {speaker_id}")
            folder_id, file_name = targets[speaker_id]
        registered.append(
            register_persona(
                files,
                records,
                speaker_id,
                folder_id=folder_id,
                file_name=file_name,
                voice_id=voices.get(speaker_id),
                previous_page_id=previous.get(speaker_id),
            )
        )
    return tuple(registered)


def check_personas(
    records: RecordStore,
    speakers: Sequence[str] = tuple(PERSONAS),
) -> tuple[PersonaCheck, ...]:
    """Notion Personas DB에서 화자별 현재 판본 존재 여부와 해시 일치를 읽기만 해 확인한다."""
    checks: list[PersonaCheck] = []
    for speaker_id in speakers:
        version, _, local_sha256 = persona_guide_bytes(speaker_id)
        row = records.find("Personas", {"Persona ID": speaker_id, "Version": version})
        if row is None:
            checks.append(
                PersonaCheck(
                    speaker_id=speaker_id,
                    version=version,
                    local_sha256=local_sha256,
                    notion_page_id=None,
                    notion_url=None,
                    drive_file_id=None,
                    content_hash=None,
                    hash_matches=False,
                )
            )
            continue
        page_id = _page_id(row, "Personas")
        stored_hash = row.get("Content Hash")
        stored_file = row.get("Drive File ID")
        checks.append(
            PersonaCheck(
                speaker_id=speaker_id,
                version=version,
                local_sha256=local_sha256,
                notion_page_id=page_id,
                notion_url=str(row.get("url") or ""),
                drive_file_id=str(stored_file) if isinstance(stored_file, str) else None,
                content_hash=str(stored_hash) if isinstance(stored_hash, str) else None,
                hash_matches=stored_hash == local_sha256,
            )
        )
    return tuple(checks)


def env_voice_ids(speakers: Sequence[str] = tuple(PERSONAS)) -> dict[str, str]:
    """환경변수 TTS_VOICE_ID_*에서 지정한 화자의 음성 ID를 검증해 읽어온다."""
    all_voices = speaker_voices()
    for speaker_id in speakers:
        if speaker_id not in _VOICES:
            raise FatalError(f"음성 설정이 없는 화자입니다: {speaker_id}")
    return {speaker_id: all_voices[speaker_id] for speaker_id in speakers}

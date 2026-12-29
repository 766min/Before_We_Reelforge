"""콘티 생성(GENERATE_STORYBOARD)과 수정(REVISE_STORYBOARD) 직전의 전송 검사.

호출마다 허용 목적지, 대상, 연결된 TIL 공유 허용 여부, 입력 JSON 구조와 허용 필드,
직렬화 텍스트와 JSON 리프의 민감 정보·공유 금지 표시를 새로 확인한다.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError

from adapters import storyboards
from ports.storyboards import StoredStoryboard
from storyboard.pilot import PilotInput

from .contracts.documents import DocumentRef
from .contracts.preflight import TransmissionCheck
from .preflight import _leaks, is_safe_text

_PAYLOAD_MARKER = "\n\n## 입력\n\n"
_ALLOWED_KEYS = frozenset(PilotInput.model_fields)
_REQUIRED_KEYS = frozenset({"topic", "answer", "visual_requirement", "persona", "sources"})


def _is_identifier(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\S+", value) is not None


def _reject_constant(_value: str) -> object:
    raise ValueError("Invalid JSON constant")


def _extract_payload(text: object) -> dict[str, object] | None:
    if not isinstance(text, str):
        return None
    parts = text.split(_PAYLOAD_MARKER)
    if len(parts) != 2:
        return None
    try:
        parsed: object = json.loads(parts[1], parse_constant=_reject_constant)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _sources_match_til(sources: object, til_version: str) -> bool:
    prefix = f"{til_version}#"
    return (
        isinstance(sources, list)
        and bool(sources)
        and all(
            isinstance(item, dict)
            and isinstance(item.get("ref"), str)
            and item["ref"].startswith(prefix)
            for item in sources
        )
    )


def _revision_matches_target(revision: object, target_id: str, version: int) -> bool:
    if not isinstance(revision, dict):
        return False
    prev = revision.get("previous_storyboard")
    return (
        revision.get("candidate_id") == target_id
        and type(revision.get("previous_version")) is int
        and revision.get("previous_version") == version
        and isinstance(prev, dict)
        and prev.get("candidate_id") == target_id
        and type(prev.get("version")) is int
        and prev.get("version") == version
    )


def _allowed_fields(
    payload: dict[str, object] | None,
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    *,
    target_id: str,
    version: int,
    til_version: str | None,
) -> tuple[str, ...]:
    if payload is None:
        return ()
    keys = payload.keys()
    if not keys <= _ALLOWED_KEYS or not _REQUIRED_KEYS <= keys:
        return ()
    if any(payload[key] is None for key in _REQUIRED_KEYS):
        return ()
    revision = payload.get("revision")
    if (revision is not None) != (purpose == "REVISE_STORYBOARD"):
        return ()
    if purpose == "REVISE_STORYBOARD" and not _revision_matches_target(
        revision, target_id, version
    ):
        return ()
    if til_version is not None and not _sources_match_til(payload.get("sources"), til_version):
        return ()
    return tuple(
        field
        for field in PilotInput.model_fields
        if field in payload and payload[field] is not None
    )


def _valid_target(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    target_id: str,
    version: int,
) -> bool:
    if not _is_identifier(target_id) or type(version) is not int or version < 1:
        return False
    if purpose == "GENERATE_STORYBOARD":
        try:
            DocumentRef(document_id=target_id, version=version)
        except ValidationError:
            return False
    return True


def _read_revisable_board(
    target_id: str,
    version: int,
    read_board: Callable[[str, int], StoredStoryboard | None],
) -> StoredStoryboard | None:
    board = read_board(target_id, version)
    if (
        board is None
        or type(board.version) is not int
        or (board.candidate_id, board.version) != (target_id, version)
    ):
        return None
    if board.status != "STORED" or not board.drive_file_id or not board.drive_file_id.strip():
        return None
    if board.release == "BLOCK":
        return None
    if not board.til_version or not board.til_version.strip():
        return None
    return board


def _checked_til_version(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    target_id: str,
    version: int,
    read_board: Callable[[str, int], StoredStoryboard | None],
    check_til: Callable[[str], bool | None] | None,
) -> str | None:
    if check_til is None:
        return None
    if purpose == "GENERATE_STORYBOARD":
        til_version = f"{target_id}@{version}"
        return til_version if check_til(til_version) is True else None
    board = _read_revisable_board(target_id, version, read_board)
    if board is None:
        return None
    if check_til(board.til_version) is not True:
        return None
    refreshed = _read_revisable_board(target_id, version, read_board)
    if refreshed is None or (
        refreshed.content_sha256,
        refreshed.drive_file_id,
        refreshed.til_version,
    ) != (
        board.content_sha256,
        board.drive_file_id,
        board.til_version,
    ):
        return None
    return board.til_version


@dataclass(frozen=True)
class StoryboardPreflight:
    """P04/P05(MaySend) 콘티 AI 전송 전 검사 구현체."""

    destinations: frozenset[tuple[str, str]]
    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read
    check_til: Callable[[str], bool | None] | None = None
    service: str = "openai"
    project: str = "default"

    def check(
        self,
        text: str,
        *,
        purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
        target_id: str,
        version: int,
        service: str | None = None,
        project: str | None = None,
    ) -> TransmissionCheck:
        """이번 콘티 생성/수정 전송에 대한 구조화된 검사 결과(TransmissionCheck)를 돌려준다."""
        if purpose not in ("GENERATE_STORYBOARD", "REVISE_STORYBOARD"):
            raise ValueError("지원하지 않는 콘티 전송 목적입니다")
        resolved_service = self.service if service is None else service
        resolved_project = self.project if project is None else project
        valid_destination = _is_identifier(resolved_service) and _is_identifier(resolved_project)
        valid_target = _valid_target(purpose, target_id, version)
        destination_ok = (
            valid_destination and (resolved_service, resolved_project) in self.destinations
        )
        checked_til = (
            _checked_til_version(purpose, target_id, version, self.read_board, self.check_til)
            if destination_ok and valid_target
            else None
        )
        sharing_ok = checked_til is not None
        payload = _extract_payload(text)
        allowed_fields = _allowed_fields(
            payload,
            purpose,
            target_id=target_id,
            version=version,
            til_version=checked_til,
        )
        fields_ok = bool(allowed_fields)
        redaction_ok = is_safe_text(text) and not _leaks(payload)
        return TransmissionCheck(
            target_id=target_id,
            version=version,
            purpose=purpose,
            service=resolved_service,
            project=resolved_project,
            checked_at=datetime.now(UTC).isoformat(),
            allowed_fields=allowed_fields,
            sharing_ok=sharing_ok,
            fields_ok=fields_ok,
            redaction_ok=redaction_ok,
        )

    def __call__(
        self,
        text: str,
        *,
        purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
        target_id: str,
        version: int,
    ) -> bool:
        """MaySend 프로토콜 구현. 모든 검사 조건이 확인된 경우에만 True를 돌려준다."""
        return self.check(text, purpose=purpose, target_id=target_id, version=version).allowed

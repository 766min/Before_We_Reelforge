"""콘티 생성, 수정, 평가(GENERATE·REVISE·EVALUATE_STORYBOARD) 직전의 전송 검사.

호출마다 허용 목적지, 대상, 연결된 TIL 공유 허용 여부, 입력 JSON 구조와 허용 필드,
직렬화 텍스트와 JSON 리프의 민감 정보·공유 금지 표시를 새로 확인한다.
"""

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import ValidationError

from adapters import storyboards
from common.exceptions import ManualRequiredError
from ports.storyboards import StoredStoryboard
from storyboard.pilot import CHANNEL, PilotInput, validate_saved

from .contracts.documents import DocumentRef
from .contracts.preflight import TransmissionCheck
from .evaluation.persona import IndependentInput
from .preflight import _leaks, is_safe_text
from .storyboard_node import AdoptedTil, FoundBody
from .storyboard_release import is_safe_storyboard

_PAYLOAD_MARKER = "\n\n## 입력\n\n"
_ALLOWED_KEYS = frozenset(PilotInput.model_fields)
_REQUIRED_KEYS = frozenset({"topic", "answer", "visual_requirement", "persona", "sources"})


def _is_identifier(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\S+", value) is not None


def _reject_constant(_value: str) -> object:
    raise ValueError("Invalid JSON constant")


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _extract_payload(text: object) -> dict[str, object] | None:
    if not isinstance(text, str):
        return None
    parts = text.split(_PAYLOAD_MARKER)
    if len(parts) != 2:
        return None
    try:
        parsed: object = json.loads(
            parts[1],
            object_pairs_hook=_unique_object_pairs,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _load_til(
    til_version: str, read_til: Callable[[str], AdoptedTil | None] | None
) -> AdoptedTil | None:
    til = read_til(til_version) if read_til else None
    if til is None or til.ref.key != til_version or not til.facts:
        return None
    refs = {fact.ref for fact in til.facts}
    if len(refs) != len(til.facts) or not all(ref.startswith(f"{til_version}#") for ref in refs):
        return None
    return til


def _load_stored_body(
    board: StoredStoryboard,
    find_body: Callable[[StoredStoryboard], FoundBody | None],
) -> dict[str, Any] | None:
    found = find_body(board)
    if found is None or found.file_id != board.drive_file_id:
        return None
    try:
        stored = validate_saved(found.storyboard)
    except ValueError:
        return None
    if (stored.candidate_id, stored.version, stored.content_sha256) != (
        board.candidate_id,
        board.version,
        board.content_sha256,
    ):
        return None
    return stored.model_dump()


def _allowed_fields(
    payload: dict[str, object] | None,
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    *,
    target_id: str,
    version: int,
    board: StoredStoryboard | None,
    til: AdoptedTil | None,
    stored_body: dict[str, Any] | None,
    body_ok: bool,
) -> tuple[str, ...]:
    if payload is None or til is None or not body_ok:
        return ()
    keys = payload.keys()
    if not keys <= _ALLOWED_KEYS or not _REQUIRED_KEYS <= keys:
        return ()
    if any(payload[key] is None for key in _REQUIRED_KEYS):
        return ()
    try:
        validated = PilotInput.model_validate(payload, strict=True)
    except ValidationError:
        return ()
    if validated.missing() or validated.channel != CHANNEL:
        return ()
    if (validated.revision is not None) != (purpose == "REVISE_STORYBOARD"):
        return ()
    if (
        validated.topic,
        validated.answer,
        validated.visual_requirement,
        tuple(validated.sources),
    ) != (til.question, til.answer, til.visual_requirement, til.facts):
        return ()
    if purpose == "REVISE_STORYBOARD":
        if board is None or validated.revision is None:
            return ()
        try:
            previous = validate_saved(validated.revision.previous_storyboard)
        except ValueError:
            return ()
        if (
            validated.revision.candidate_id != target_id
            or validated.revision.previous_version != version
            or previous.candidate_id != target_id
            or previous.version != version
            or previous.content_sha256 != board.content_sha256
        ):
            return ()
        if stored_body is not None and previous.model_dump() != stored_body:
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


def _board_unchanged(
    target_id: str,
    version: int,
    board: StoredStoryboard,
    read_board: Callable[[str, int], StoredStoryboard | None],
) -> bool:
    refreshed = _read_revisable_board(target_id, version, read_board)
    return refreshed is not None and (
        refreshed.content_sha256,
        refreshed.drive_file_id,
        refreshed.til_version,
    ) == (
        board.content_sha256,
        board.drive_file_id,
        board.til_version,
    )


def _checked_context(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    target_id: str,
    version: int,
    read_board: Callable[[str, int], StoredStoryboard | None],
    check_til: Callable[[str], bool | None] | None,
) -> tuple[str, StoredStoryboard | None] | None:
    if check_til is None:
        return None
    if purpose == "GENERATE_STORYBOARD":
        til_version = f"{target_id}@{version}"
        return (til_version, None) if check_til(til_version) is True else None
    board = _read_revisable_board(target_id, version, read_board)
    if board is None:
        return None
    if check_til(board.til_version) is not True:
        return None
    if not _board_unchanged(target_id, version, board, read_board):
        return None
    return board.til_version, board


@dataclass(frozen=True)
class StoryboardPreflight:
    """P04/P05(MaySend) 콘티 AI 전송 전 검사 구현체.

    check_til, read_til: 그래프를 조립할 때 이번 실행의 채택본을 보게 넣는다. 하나라도 없으면
    모두 막는다. read_til은 부를 때마다 원본을 새로 읽어야 한다(TilReader).
    """

    destinations: frozenset[tuple[str, str]]
    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read
    check_til: Callable[[str], bool | None] | None = None
    read_til: Callable[[str], AdoptedTil | None] | None = None
    find_body: Callable[[StoredStoryboard], FoundBody | None] | None = None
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
        checked = (
            _checked_context(purpose, target_id, version, self.read_board, self.check_til)
            if destination_ok and valid_target
            else None
        )
        til: AdoptedTil | None = None
        stored_body: dict[str, Any] | None = None
        body_ok = True
        sharing_ok = checked is not None
        checked_board: StoredStoryboard | None = None
        if checked is not None:
            til_version, checked_board = checked
            til = _load_til(til_version, self.read_til)
            if checked_board is not None and self.find_body is not None:
                stored_body = _load_stored_body(checked_board, self.find_body)
                body_ok = stored_body is not None
            # 원본을 읽는 사이에 정제본이 바뀌거나 공유가 철회됐을 수 있어 마지막에 다시 본다
            if til is not None and (
                _load_til(til_version, self.read_til) != til
                or self.check_til is None
                or self.check_til(til_version) is not True
            ):
                sharing_ok = False
            if checked_board is not None and not _board_unchanged(
                target_id, version, checked_board, self.read_board
            ):
                sharing_ok = False
        payload = _extract_payload(text)
        allowed_fields = (
            _allowed_fields(
                payload,
                purpose,
                target_id=target_id,
                version=version,
                board=checked_board,
                til=til,
                stored_body=stored_body,
                body_ok=body_ok,
            )
            if sharing_ok
            else ()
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


@dataclass(frozen=True)
class EvaluationPreflight:
    """E01이 콘티 하나를 외부 AI에 보내기 직전에 부르는 검사. 막히면 ManualRequiredError를 낸다.

    재시도를 포함해 AI를 부를 때마다 새로 부른다. 허용한 결과를 보관했다가 다시 쓰지 않는다.
    service, project: 평가 AI가 실제로 보내는 곳.
    check_til, read_til: 이번 실행의 채택본을 보게 넣는다. read_til은 매번 원본을 새로 읽는다.
    """

    destinations: frozenset[tuple[str, str]]
    service: str
    project: str
    check_til: Callable[[str], bool | None]
    read_til: Callable[[str], AdoptedTil | None]
    find_body: Callable[[StoredStoryboard], FoundBody | None]
    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read
    block: Callable[[str, int], None] = storyboards.block
    expected_run_id: str | None = None
    expected_rubric: str | None = None
    expected_policy: str | None = None

    def __call__(self, packet: IndependentInput, text: str) -> None:
        """text는 packet으로 만든, 실제로 보낼 요청 전체다."""
        checked = self.check(packet, text)
        if not checked.allowed:
            key = f"{checked.target_id}@{checked.version}"
            raise ManualRequiredError(f"평가 AI에 보낼 수 없는 콘티입니다: {key} {checked.reason}")

    def check(self, packet: IndependentInput, text: str) -> TransmissionCheck:
        target, payload = packet.target, packet.payload()
        place = (target.candidate_id, target.version)
        destination_ok = (
            _is_identifier(self.service)
            and _is_identifier(self.project)
            and (self.service, self.project) in self.destinations
            and _valid_target("REVISE_STORYBOARD", *place)
        )
        checked = (
            _checked_context("REVISE_STORYBOARD", *place, self.read_board, self.check_til)
            if destination_ok
            else None
        )
        sharing_ok = fields_ok = False
        body_safe = True
        if checked is not None and (board := checked[1]) is not None:
            body = _load_stored_body(board, self.find_body)
            til = _load_til(board.til_version, self.read_til)
            body_safe = body is None or is_safe_storyboard(body)
            if body is not None and not body_safe:
                self.block(*place)
            identity_ok = (
                (self.expected_run_id is None or target.run_id == self.expected_run_id)
                and (self.expected_rubric is None or target.rubric_version == self.expected_rubric)
                and (
                    self.expected_policy is None
                    or target.selection_policy_version == self.expected_policy
                )
            )
            fields_ok = (
                body is not None
                and til is not None
                and identity_ok
                and target.til_version == board.til_version
                and payload.keys() <= {"context", "storyboard", "aliases"}
                and payload.get("storyboard") == body
                and _same_context(payload.get("context"), til)
            )
            # 읽는 사이에 정제본이나 콘티가 바뀌거나 공유가 철회됐을 수 있어 마지막에 다시 본다
            sharing_ok = (
                til is not None
                and _load_til(board.til_version, self.read_til) == til
                and self.check_til(board.til_version) is True
                and _board_unchanged(*place, board, self.read_board)
            )
        return TransmissionCheck(
            target_id=target.candidate_id,
            version=target.version,
            purpose="EVALUATE_STORYBOARD",
            service=self.service,
            project=self.project,
            checked_at=datetime.now(UTC).isoformat(),
            allowed_fields=tuple(sorted(payload)) if fields_ok else (),
            sharing_ok=sharing_ok,
            fields_ok=fields_ok,
            redaction_ok=body_safe and is_safe_text(text) and not _leaks(payload),
        )


def _same_context(context: object, til: AdoptedTil) -> bool:
    return (
        isinstance(context, dict)
        and context.get("channel") == CHANNEL.model_dump()
        and (context.get("topic"), context.get("visual_requirement"))
        == (til.question, til.visual_requirement)
        and context.get("sources") == [fact.model_dump() for fact in til.facts]
    )

"""음성 합성(M01) 직전의 전송 검사.

보관한 검사 결과를 재사용하지 않고 호출마다 허용 목적지, 콘티 저장·안전 상태,
연결된 TIL 공유 허용 여부, 비어 있지 않은 대사, 민감 정보·공유 금지 표시를 새로 확인한다.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from adapters import storyboards
from ports.storyboards import StoredStoryboard

from .contracts.preflight import TransmissionCheck
from .preflight import is_safe_text


def _is_identifier(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\S+", value) is not None


def _read_clear_board(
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
    if board.release != "CLEAR":
        return None
    if not board.til_version or not board.til_version.strip():
        return None
    return board


def _board_sharing_ok(
    target_id: str,
    version: int,
    read_board: Callable[[str, int], StoredStoryboard | None],
    check_til: Callable[[str], bool | None] | None,
) -> bool:
    """저장된 콘티와 연결된 TIL이 현재 음성 합성 전송에 허용되는지 확인한다."""
    if check_til is None:
        return False
    board = _read_clear_board(target_id, version, read_board)
    if board is None:
        return False
    if check_til(board.til_version) is not True:
        return False
    # check_til 조회 사이에 콘티의 공유 상태·내용·연결 TIL이 바뀌었을 수 있어 다시 대조한다
    refreshed = _read_clear_board(target_id, version, read_board)
    return refreshed is not None and (
        refreshed.content_sha256,
        refreshed.drive_file_id,
        refreshed.til_version,
    ) == (
        board.content_sha256,
        board.drive_file_id,
        board.til_version,
    )


@dataclass(frozen=True)
class VoicePreflight:
    """M01(MaySpeak) 음성 합성 전송 전 검사 구현체."""

    destinations: frozenset[tuple[str, str]]
    read_board: Callable[[str, int], StoredStoryboard | None] = storyboards.read
    check_til: Callable[[str], bool | None] | None = None
    service: str = "elevenlabs"
    project: str = "default"

    def check(
        self,
        text: str,
        *,
        target_id: str,
        version: int,
        service: str | None = None,
        project: str | None = None,
    ) -> TransmissionCheck:
        """이번 음성 합성 전송에 대한 구조화된 검사 결과(TransmissionCheck)를 돌려준다."""
        resolved_service = self.service if service is None else service
        resolved_project = self.project if project is None else project
        valid_destination = _is_identifier(resolved_service) and _is_identifier(resolved_project)
        valid_target = _is_identifier(target_id) and type(version) is int and version >= 1
        destination_ok = (
            valid_destination and (resolved_service, resolved_project) in self.destinations
        )
        sharing_ok = (
            destination_ok
            and valid_target
            and _board_sharing_ok(target_id, version, self.read_board, self.check_til)
        )
        fields_ok = isinstance(text, str) and bool(text.strip())
        allowed_fields: tuple[str, ...] = ("narration",) if fields_ok else ()
        redaction_ok = is_safe_text(text)
        return TransmissionCheck(
            target_id=target_id,
            version=version,
            purpose="SYNTHESIZE_VOICE",
            service=resolved_service,
            project=resolved_project,
            checked_at=datetime.now(UTC).isoformat(),
            allowed_fields=allowed_fields,
            sharing_ok=sharing_ok,
            fields_ok=fields_ok,
            redaction_ok=redaction_ok,
        )

    def __call__(self, text: str, *, target_id: str, version: int) -> bool:
        """MaySpeak 프로토콜 구현. 모든 검사 조건이 확인된 경우에만 True를 돌려준다."""
        return self.check(text, target_id=target_id, version=version).allowed

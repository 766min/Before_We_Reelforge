"""음성 합성 전송 목적(SYNTHESIZE_VOICE) 및 VoicePreflight 단위·PG16 통합 시험."""

import os
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError
from test_voice_node import LINES, World, board, sound, state  # type: ignore[import-not-found]

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import ManualRequiredError
from ports.speech import Speech
from ports.storyboards import StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.contracts.preflight import TransmissionCheck
from reelforge.voice_node import MaySpeak, VoiceNode
from reelforge.voice_preflight import VoicePreflight

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
DEST = ("elevenlabs", "pilot")
TIL = DocumentRef(document_id="TIL-DOC-001", version=1)
BOARD_ID = "run-1-ieum"
SHA = "a" * 64


def _stored_board(
    *,
    candidate_id: str = BOARD_ID,
    version: int = 1,
    status: str = "STORED",
    drive_file_id: str | None = "file-1",
    til_version: str = TIL.key,
    release: str = "CLEAR",
) -> StoredStoryboard:
    return StoredStoryboard(
        candidate_id=candidate_id,
        version=version,
        content_sha256=SHA,
        status=cast(Any, status),
        drive_file_id=drive_file_id,
        til_version=til_version,
        release=cast(Any, release),
    )


def _guard(
    *,
    destinations: frozenset[tuple[str, str]] = frozenset({DEST}),
    board: StoredStoryboard | None = None,
    missing_board: bool = False,
    check_til: Callable[[str], bool | None] | None = lambda _: True,
    service: str = DEST[0],
    project: str = DEST[1],
) -> VoicePreflight:
    resolved = None if missing_board else (board or _stored_board())
    return VoicePreflight(
        destinations=destinations,
        read_board=lambda candidate_id, version: resolved,
        check_til=check_til,
        service=service,
        project=project,
    )


# ---- 계약(SYNTHESIZE_VOICE) ----


def test_synthesize_voice_contract_requires_target_and_forbids_source() -> None:
    base: dict[str, Any] = {
        "target_id": BOARD_ID,
        "version": 1,
        "purpose": "SYNTHESIZE_VOICE",
        "service": DEST[0],
        "project": DEST[1],
        "checked_at": "2026-12-28T12:00:00+09:00",
        "allowed_fields": ("narration",),
        "sharing_ok": True,
        "fields_ok": True,
        "redaction_ok": True,
    }
    valid = TransmissionCheck.model_validate(base)
    assert valid.allowed and valid.reason is None

    source = {"source_namespace": "upload", "source_id": "S01", "revision": "r1", "location": "L1"}
    with pytest.raises(ValidationError):
        TransmissionCheck.model_validate(base | {"source": source})
    with pytest.raises(ValidationError):
        TransmissionCheck.model_validate(
            {k: v for k, v in base.items() if k not in {"target_id", "version"}}
            | {"source": source}
        )
    for missing in ("target_id", "version"):
        with pytest.raises(ValidationError):
            TransmissionCheck.model_validate({k: v for k, v in base.items() if k != missing})
    for bad in ({"target_id": ""}, {"target_id": "bad id"}, {"version": 0}):
        with pytest.raises(ValidationError):
            TransmissionCheck.model_validate(base | bad)


def test_voice_preflight_conforms_to_may_speak_protocol() -> None:
    guard = _guard()
    may_speak: MaySpeak = guard
    assert callable(may_speak)


# ---- 단위 검사 ----


def test_valid_narration_passes_check_and_call() -> None:
    seen: list[tuple[str, int]] = []
    seen_tils: list[str] = []

    def read_board(candidate_id: str, version: int) -> StoredStoryboard | None:
        seen.append((candidate_id, version))
        return _stored_board(candidate_id=candidate_id, version=version)

    def check_til(til_version: str) -> bool:
        seen_tils.append(til_version)
        return True

    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=read_board,
        check_til=check_til,
        service=DEST[0],
        project=DEST[1],
    )
    decision = guard.check("도커 볼륨은 컨테이너를 지워도 남습니다.", target_id=BOARD_ID, version=1)
    assert decision.purpose == "SYNTHESIZE_VOICE"
    assert decision.source is None
    assert (decision.target_id, decision.version) == (BOARD_ID, 1)
    assert (decision.service, decision.project) == DEST
    assert decision.allowed is True
    assert decision.reason is None
    assert decision.allowed_fields == ("narration",)
    assert guard("도커 볼륨은 컨테이너를 지워도 남습니다.", target_id=BOARD_ID, version=1) is True
    assert seen == [(BOARD_ID, 1)] * 4
    assert seen_tils == [TIL.key, TIL.key]


@pytest.mark.parametrize(
    "narration",
    [
        "담당자 alice.kim@company.co.kr 로 연락하세요.",
        "연락처는 010-1234-5678 입니다.",
        "국제번호 +82-10-1234-5678 로 주세요.",
        "주민번호 900101-1234567 확인",
        "비밀키 " + "sk-" + "test12345678",
        "헤더 " + "Bearer " + "eyJhbGci.OiJIUzI1",
        "토큰 " + "ghp_" + "a" * 36,
        "슬랙 " + "xoxb-" + "1234567890-abcdef",
        "AWS " + "AKIA" + "0" * 16,
        "Google " + "AIza" + "A" * 35,
        "-----BEGIN " + "PRIVATE KEY-----\nabc",
        "문서 https://www.notion.so/team/page-123 참고",
        "드라이브 https://drive.google.com/file/d/abc123/view 확인",
        "구글독스 https://docs.google.com/document/d/abc123/edit 확인",
        "이슈 https://linear.app/team/issue/BEF-62 확인",
        "슬랙 https://myteam.slack.com/archives/C12345 확인",
        "내부 https://wiki.company.internal/docs 확인",
        "이 대사는 공유 금지 내용입니다.",
        "공유\n금지 표시 포함",
        "[FAKE_ONLY] 예시 대사",
    ],
)
def test_sensitive_or_restricted_narration_is_blocked_without_leaking(narration: str) -> None:
    guard = _guard()
    decision = guard.check(narration, target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.redaction_ok is False
    assert decision.reason == "REDACTION_UNVERIFIED"
    assert guard(narration, target_id=BOARD_ID, version=1) is False
    assert narration not in (decision.reason or "")
    for secret_part in ("alice.kim", "010-1234", "900101", "sk-", "ghp_", "notion.so", "공유 금지"):
        assert secret_part not in (decision.reason or "")


def test_env_secret_in_narration_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "runtime-voice-secret-998877"
    monkeypatch.setenv("TTS_API_KEY", secret)
    guard = _guard()
    narration = f"테스트 키 {secret} 포함"
    decision = guard.check(narration, target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.redaction_ok is False
    assert secret not in (decision.reason or "")


@pytest.mark.parametrize("blank", ["", "   ", "\n\t", None, 123, b"narration"])
def test_blank_or_non_str_narration_is_blocked(blank: Any) -> None:
    guard = _guard()
    decision = guard.check(blank, target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.fields_ok is False
    assert decision.allowed_fields == ()
    assert decision.redaction_ok is False
    assert guard(blank, target_id=BOARD_ID, version=1) is False


@pytest.mark.parametrize(
    ("destinations", "service", "project"),
    [
        (frozenset(), "elevenlabs", "pilot"),
        (frozenset({("other", "pilot")}), "elevenlabs", "pilot"),
        (frozenset({("elevenlabs", "other")}), "elevenlabs", "pilot"),
        (frozenset({("elevenlabs", "pilot")}), "elevenlabs", "default"),
    ],
)
def test_disallowed_destination_is_blocked(
    destinations: frozenset[tuple[str, str]], service: str, project: str
) -> None:
    guard = _guard(destinations=destinations, service=service, project=project)
    decision = guard.check("정상 대사입니다.", target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.sharing_ok is False
    assert decision.reason == "SHARING_UNVERIFIED"
    assert guard("정상 대사입니다.", target_id=BOARD_ID, version=1) is False


def test_default_destination_does_not_bypass_allowlist() -> None:
    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=lambda candidate_id, version: _stored_board(
            candidate_id=candidate_id, version=version
        ),
        check_til=lambda _: True,
    )
    decision = guard.check("정상 대사입니다.", target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.sharing_ok is False
    assert decision.reason == "SHARING_UNVERIFIED"


@pytest.mark.parametrize(
    ("target_id", "version", "service", "project"),
    [
        ("", 1, DEST[0], DEST[1]),
        ("   ", 1, DEST[0], DEST[1]),
        ("secret target", 1, DEST[0], DEST[1]),
        ("secret\n", 1, DEST[0], DEST[1]),
        (BOARD_ID, 0, DEST[0], DEST[1]),
        (BOARD_ID, -1, DEST[0], DEST[1]),
        (BOARD_ID, True, DEST[0], DEST[1]),
        (BOARD_ID, 1, "", DEST[1]),
        (BOARD_ID, 1, "bad svc", DEST[1]),
        (BOARD_ID, 1, DEST[0], ""),
        (BOARD_ID, 1, DEST[0], "bad prj"),
    ],
)
def test_invalid_target_or_destination_skips_lookup_and_hides_input(
    target_id: str,
    version: Any,
    service: str,
    project: str,
) -> None:
    called = False

    def fail_lookup(*_args: Any) -> Any:
        nonlocal called
        called = True
        raise AssertionError("유효하지 않은 입력으로 저장소나 TIL 조회를 호출하면 안 됩니다")

    guard = VoicePreflight(
        destinations=frozenset({DEST, (service, project)}),
        read_board=fail_lookup,
        check_til=fail_lookup,
        service=DEST[0],
        project=DEST[1],
    )
    with pytest.raises(ValidationError) as error:
        guard.check(
            "정상 대사입니다.",
            target_id=target_id,
            version=version,
            service=service,
            project=project,
        )
    assert called is False
    for secret_part in ("secret target", "secret\n", "bad svc", "bad prj"):
        assert secret_part not in str(error.value)


def test_check_override_destination_is_validated() -> None:
    guard = _guard(destinations=frozenset({DEST}))
    blocked = guard.check(
        "정상 대사입니다.",
        target_id=BOARD_ID,
        version=1,
        service="elevenlabs",
        project="unapproved",
    )
    assert blocked.allowed is False and blocked.sharing_ok is False


@pytest.mark.parametrize(
    "guard",
    [
        _guard(missing_board=True),
        _guard(board=_stored_board(status="RESERVED")),
        _guard(board=_stored_board(status="STORED", drive_file_id=None)),
        _guard(board=_stored_board(status="STORED", drive_file_id="   ")),
        _guard(board=_stored_board(release="UNKNOWN")),
        _guard(board=_stored_board(release="BLOCK")),
        _guard(board=_stored_board(candidate_id="other-id")),
        _guard(board=_stored_board(version=2)),
        _guard(board=_stored_board(version=cast(Any, True))),
        _guard(board=_stored_board(til_version="")),
        _guard(board=_stored_board(til_version="   ")),
        _guard(check_til=None),
        _guard(check_til=lambda _: None),
        _guard(check_til=lambda _: False),
        _guard(check_til=cast(Any, lambda _: 1)),
    ],
)
def test_invalid_board_or_til_state_fails_closed(guard: VoicePreflight) -> None:
    narration = "비공개가 될 수 있는 정상 대사"
    decision = guard.check(narration, target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.sharing_ok is False
    assert decision.reason == "SHARING_UNVERIFIED"
    assert guard(narration, target_id=BOARD_ID, version=1) is False
    assert narration not in (decision.reason or "")


def test_check_til_lookup_error_propagates() -> None:
    def boom(_til_version: str) -> bool:
        raise RuntimeError("db unavailable")

    guard = _guard(check_til=boom)
    with pytest.raises(RuntimeError, match="db unavailable"):
        guard.check("정상 대사입니다.", target_id=BOARD_ID, version=1)


@pytest.mark.parametrize(
    "after",
    [
        None,
        _stored_board(release="BLOCK"),
        _stored_board(status="RESERVED"),
        _stored_board(til_version="TIL-DOC-001@2"),
        _stored_board(drive_file_id="file-2"),
        replace(_stored_board(), content_sha256="b" * 64),
    ],
)
def test_board_changed_during_check_til_is_blocked(after: StoredStoryboard | None) -> None:
    current: StoredStoryboard | None = _stored_board()

    def mutate_during_til_check(_til_version: str) -> bool:
        nonlocal current
        current = after
        return True

    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=lambda _candidate_id, _version: current,
        check_til=mutate_during_til_check,
        service=DEST[0],
        project=DEST[1],
    )
    decision = guard.check("정상 대사입니다.", target_id=BOARD_ID, version=1)
    assert decision.allowed is False
    assert decision.sharing_ok is False
    assert decision.reason == "SHARING_UNVERIFIED"


# ---- VoiceNode + PG16 통합 시험 ----


def _setup_pg_board(
    tmp_path: Path, *, lines: tuple[str, ...] = LINES
) -> tuple[World, dict[str, Any], str, str]:
    migrate.run()
    run_id = "run-" + os.urandom(4).hex()
    run_records.set_status(run_id, "DRAFT")
    candidate_id = f"{run_id}-ieum"
    file_id = f"file-{run_id}"
    key = f"{candidate_id}@1"
    saved = board(lines=lines, run_id=run_id)
    storyboards.reserve(
        saved,
        run_id=run_id,
        til=TIL,
        facts=[],
        technical_retry_count=0,
        after_evaluation=False,
    )
    storyboards.mark_stored(candidate_id, 1, file_id)
    with connect() as conn:
        conn.execute(
            "update storyboard_versions set release = 'CLEAR'"
            " where candidate_id = %s and version = 1",
            (candidate_id,),
        )
    world = World(tmp_path / "videos", saved)
    world.file_id = file_id
    world.row = storyboards.read(candidate_id, 1)
    s = state(
        run_id=run_id,
        selected_id=key,
        results={
            key: {
                "candidate_id": candidate_id,
                "revision": 1,
                "score": 90,
                "verdict": "SCORED",
                "evaluation_id": "ev-1",
            }
        },
        candidates={key: file_id},
    )
    return world, dict(s), candidate_id, run_id


def _cleanup_pg_board(candidate_id: str, run_id: str) -> None:
    with connect() as conn:
        conn.execute("delete from storyboard_versions where candidate_id = %s", (candidate_id,))
        conn.execute("delete from storyboard_candidates where candidate_id = %s", (candidate_id,))
        conn.execute("delete from workflow_runs where run_id = %s", (run_id,))


@pytest.fixture
def pg_board(tmp_path: Path) -> Iterator[tuple[World, dict[str, Any], str]]:
    world, s, candidate_id, run_id = _setup_pg_board(tmp_path)
    try:
        yield world, s, candidate_id
    finally:
        _cleanup_pg_board(candidate_id, run_id)


def _wire_voice_node(
    world: World,
    guard: VoicePreflight,
    *,
    on_speak: Callable[[], None] | None = None,
) -> VoiceNode:
    """VoiceNode의 speech는 실제 speak 전 may_send를 통해 VoicePreflight를 거친다."""

    class SpeechSpy:
        model = world.model

        def speak(self, text: str, voice_id: str) -> Speech:
            world.spoken.append((text, voice_id))
            if on_speak is not None:
                on_speak()
            starts = [n / 2 for n in range(len(text))]
            return Speech(
                sound(len(world.spoken), len(text) / 2),
                len(text) / 2,
                list(text),
                starts,
                [t + 0.5 for t in starts],
            )

    return cast(
        VoiceNode, replace(world.node, store=storyboards, speech=SpeechSpy(), may_send=guard)
    )


@needs_db
def test_voice_node_with_pg16_and_voice_preflight_succeeds(
    pg_board: tuple[World, dict[str, Any], str],
) -> None:
    world, s, _ = pg_board
    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda til_version: til_version == TIL.key,
        service=DEST[0],
        project=DEST[1],
    )
    node = _wire_voice_node(world, guard)
    done = node(cast(Any, s))
    assert world.spoken == [(line, "voiceA") for line in LINES]
    assert len(done["audio_refs"]) == 3
    assert Path(done["timings_ref"]).exists()


@needs_db
def test_voice_node_pg16_scene2_pii_stops_with_zero_speak_calls(
    tmp_path: Path,
) -> None:
    pii_line = "문의는 alice.kim@company.co.kr 로 보내세요"
    world, s, candidate_id, run_id = _setup_pg_board(
        tmp_path, lines=("첫 장면 대사", pii_line, "셋째")
    )
    try:
        guard = VoicePreflight(
            destinations=frozenset({DEST}),
            read_board=storyboards.read,
            check_til=lambda _: True,
            service=DEST[0],
            project=DEST[1],
        )
        node = _wire_voice_node(world, guard)
        with pytest.raises(ManualRequiredError) as error:
            node(cast(Any, s))
        assert world.spoken == []
        assert "alice.kim" not in str(error.value)
        assert pii_line not in str(error.value)
    finally:
        _cleanup_pg_board(candidate_id, run_id)


@needs_db
def test_voice_node_pg16_til_revocation_midway_stops_before_second_speak(
    pg_board: tuple[World, dict[str, Any], str],
) -> None:
    world, s, _ = pg_board
    til_allowed = True

    def revoke() -> None:
        nonlocal til_allowed
        til_allowed = False  # 첫 장면 합성 직후 TIL 공유가 철회된다

    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda _: til_allowed,
        service=DEST[0],
        project=DEST[1],
    )
    node = _wire_voice_node(world, guard, on_speak=revoke)
    with pytest.raises(ManualRequiredError):
        node(cast(Any, s))
    assert world.spoken == [(LINES[0], "voiceA")]


@needs_db
def test_voice_node_pg16_board_blocked_midway_stops_before_second_speak(
    pg_board: tuple[World, dict[str, Any], str],
) -> None:
    world, s, candidate_id = pg_board
    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda _: True,
        service=DEST[0],
        project=DEST[1],
    )
    node = _wire_voice_node(
        world,
        guard,
        on_speak=lambda: storyboards.block(candidate_id, 1),
    )
    with pytest.raises(ManualRequiredError):
        node(cast(Any, s))
    assert world.spoken == [(LINES[0], "voiceA")]


@needs_db
def test_voice_node_pg16_board_blocked_during_check_til_makes_zero_speak_calls(
    pg_board: tuple[World, dict[str, Any], str],
) -> None:
    world, s, candidate_id = pg_board

    def block_during_til_check(_til_version: str) -> bool:
        # TIL 자체는 허용이지만 조회 사이에 콘티 공유가 BLOCK으로 바뀐다
        storyboards.block(candidate_id, 1)
        return True

    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=block_during_til_check,
        service=DEST[0],
        project=DEST[1],
    )
    node = _wire_voice_node(world, guard)
    with pytest.raises(ManualRequiredError):
        node(cast(Any, s))
    assert world.spoken == []


@needs_db
def test_voice_node_pg16_check_til_none_makes_zero_speak_calls(
    pg_board: tuple[World, dict[str, Any], str],
) -> None:
    world, s, _ = pg_board
    guard = VoicePreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=None,
        service=DEST[0],
        project=DEST[1],
    )
    node = _wire_voice_node(world, guard)
    with pytest.raises(ManualRequiredError):
        node(cast(Any, s))
    assert world.spoken == []

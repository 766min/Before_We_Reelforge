"""StoryboardPreflight 단위, PG16 및 StoryboardNode 연동 시험."""

import json
import os
import re
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import FatalError
from ports.prompt import Prompt
from ports.storyboards import StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.state import State
from reelforge.storyboard_node import AdoptedTil, FoundBody, MaySend, StoryboardNode
from reelforge.storyboard_preflight import StoryboardPreflight
from storyboard.pilot import Feedback, Persona, PilotInput, Revision, Storyboard, to_saved

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

DEST = ("openai", "pilot")
TIL = DocumentRef(document_id="TIL-DOC-001", version=1)
BOARD_ID = "run-1-ieum"
SHA = "a" * 64

_DOC = Path(__file__).parents[1] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT = (
    text.replace("til-docker-volume@1", TIL.key)
    for text in re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)[:2]
)
SOURCE = PilotInput.model_validate_json(_INPUT)


def _prompt(payload: dict[str, object], *, guide: str = "콘티 지침") -> str:
    return f"{guide}\n\n## 입력\n\n{json.dumps(payload, ensure_ascii=False)}"


def _gen_payload(**override: Any) -> dict[str, object]:
    base: dict[str, object] = {
        "mode": "pilot",
        "topic": SOURCE.topic,
        "answer": SOURCE.answer,
        "visual_requirement": SOURCE.visual_requirement,
        "persona": SOURCE.persona.model_dump(),
        "sources": [s.model_dump() for s in SOURCE.sources],
        "channel": SOURCE.channel.model_dump(),
        "comment": None,
        "revision": None,
    }
    return base | override


def _revise_payload(saved: dict[str, Any] | None = None, **override: Any) -> dict[str, object]:
    board = saved or to_saved(
        Storyboard.model_validate_json(_OUTPUT),
        candidate_id=BOARD_ID,
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    revision = Revision(
        candidate_id=board["candidate_id"],
        previous_version=board["version"],
        previous_storyboard=board,
        feedback=[Feedback(location="전체", detail="도입을 짧게 고친다", evidence_refs=[])],
    ).model_dump()
    return _gen_payload(revision=revision, **override)


def _stored_board(
    *,
    candidate_id: str = BOARD_ID,
    version: int = 1,
    status: str = "STORED",
    drive_file_id: str | None = "file-1",
    til_version: str = TIL.key,
    release: str = "UNKNOWN",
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
) -> StoryboardPreflight:
    resolved = None if missing_board else (board or _stored_board())
    return StoryboardPreflight(
        destinations=destinations,
        read_board=lambda candidate_id, version: resolved,
        check_til=check_til,
        service=service,
        project=project,
    )


# ---- 프로토콜 적합성 & 허용 케이스 ----


def test_storyboard_preflight_conforms_to_may_send_protocol() -> None:
    guard = _guard()
    may_send: MaySend = guard
    assert callable(may_send)


def test_generate_and_revise_valid_payloads_pass() -> None:
    guard = _guard(board=_stored_board(release="UNKNOWN"))
    gen_text = _prompt(_gen_payload())
    gen_check = guard.check(
        gen_text,
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert gen_check.allowed is True
    assert gen_check.reason is None
    assert gen_check.allowed_fields == (
        "mode",
        "topic",
        "answer",
        "visual_requirement",
        "persona",
        "sources",
        "channel",
    )
    assert (
        guard(
            gen_text,
            purpose="GENERATE_STORYBOARD",
            target_id=TIL.document_id,
            version=TIL.version,
        )
        is True
    )

    rev_text = _prompt(_revise_payload())
    rev_check = guard.check(
        rev_text,
        purpose="REVISE_STORYBOARD",
        target_id=BOARD_ID,
        version=1,
    )
    assert rev_check.allowed is True
    assert rev_check.allowed_fields == (
        "mode",
        "topic",
        "answer",
        "visual_requirement",
        "persona",
        "sources",
        "channel",
        "revision",
    )
    assert guard(rev_text, purpose="REVISE_STORYBOARD", target_id=BOARD_ID, version=1) is True


def test_generate_with_comment_includes_comment_in_allowed_fields() -> None:
    guard = _guard()
    text = _prompt(_gen_payload(comment="도입을 더 짧게"))
    check = guard.check(
        text,
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert check.allowed is True
    assert "comment" in check.allowed_fields


def test_revise_allows_clear_and_unknown_but_blocks_block() -> None:
    rev_text = _prompt(_revise_payload())
    for release, allowed in (("CLEAR", True), ("UNKNOWN", True), ("BLOCK", False)):
        guard = _guard(board=_stored_board(release=release))
        check = guard.check(rev_text, purpose="REVISE_STORYBOARD", target_id=BOARD_ID, version=1)
        assert check.allowed is allowed
        assert check.sharing_ok is allowed


# ---- 목적지, 대상, TIL/콘티 상태 차단 ----


@pytest.mark.parametrize(
    ("destinations", "service", "project"),
    [
        (frozenset(), "openai", "pilot"),
        (frozenset({("other", "pilot")}), "openai", "pilot"),
        (frozenset({("openai", "other")}), "openai", "pilot"),
        (frozenset({("openai", "pilot")}), "openai", "default"),
    ],
)
def test_disallowed_destination_is_blocked(
    destinations: frozenset[tuple[str, str]], service: str, project: str
) -> None:
    guard = _guard(destinations=destinations, service=service, project=project)
    check = guard.check(
        _prompt(_gen_payload()),
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert check.allowed is False
    assert check.sharing_ok is False
    assert check.reason == "SHARING_UNVERIFIED"


@pytest.mark.parametrize(
    ("purpose", "target_id", "version", "service", "project"),
    [
        ("GENERATE_STORYBOARD", "bad-til-id", 1, DEST[0], DEST[1]),
        ("GENERATE_STORYBOARD", "", 1, DEST[0], DEST[1]),
        ("GENERATE_STORYBOARD", TIL.document_id, 0, DEST[0], DEST[1]),
        ("REVISE_STORYBOARD", "", 1, DEST[0], DEST[1]),
        ("REVISE_STORYBOARD", "   ", 1, DEST[0], DEST[1]),
        ("REVISE_STORYBOARD", "secret target", 1, DEST[0], DEST[1]),
        ("REVISE_STORYBOARD", BOARD_ID, 0, DEST[0], DEST[1]),
        ("REVISE_STORYBOARD", BOARD_ID, True, DEST[0], DEST[1]),
        ("GENERATE_STORYBOARD", TIL.document_id, 1, "", DEST[1]),
        ("GENERATE_STORYBOARD", TIL.document_id, 1, "bad svc", DEST[1]),
        ("GENERATE_STORYBOARD", TIL.document_id, 1, DEST[0], ""),
        ("GENERATE_STORYBOARD", TIL.document_id, 1, DEST[0], "bad prj"),
    ],
)
def test_invalid_target_or_destination_skips_lookup_and_hides_input(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    target_id: str,
    version: Any,
    service: str,
    project: str,
) -> None:
    def fail_lookup(*_args: Any) -> Any:
        raise AssertionError("유효하지 않은 대상으로 저장소나 TIL을 조회하면 안 됩니다")

    guard = StoryboardPreflight(
        destinations=frozenset({DEST, (service, project)}),
        read_board=fail_lookup,
        check_til=fail_lookup,
        service=DEST[0],
        project=DEST[1],
    )
    with pytest.raises(ValidationError) as err:
        guard.check(
            _prompt(_gen_payload() if purpose == "GENERATE_STORYBOARD" else _revise_payload()),
            purpose=purpose,
            target_id=target_id,
            version=version,
            service=service,
            project=project,
        )
    for secret in ("secret target", "bad svc", "bad prj"):
        assert secret not in str(err.value)


@pytest.mark.parametrize(
    "check_til", [None, lambda _: None, lambda _: False, cast(Any, lambda _: 1)]
)
def test_check_til_fails_closed_for_both_purposes(
    check_til: Callable[[str], bool | None] | None,
) -> None:
    guard = _guard(check_til=check_til)
    assert (
        guard(
            _prompt(_gen_payload()),
            purpose="GENERATE_STORYBOARD",
            target_id=TIL.document_id,
            version=TIL.version,
        )
        is False
    )
    assert (
        guard(
            _prompt(_revise_payload()),
            purpose="REVISE_STORYBOARD",
            target_id=BOARD_ID,
            version=1,
        )
        is False
    )


@pytest.mark.parametrize(
    "board",
    [
        None,
        _stored_board(status="RESERVED"),
        _stored_board(status="STORED", drive_file_id=None),
        _stored_board(status="STORED", drive_file_id="  "),
        _stored_board(release="BLOCK"),
        _stored_board(candidate_id="other"),
        _stored_board(version=2),
        _stored_board(til_version=""),
        _stored_board(til_version="   "),
    ],
)
def test_revise_invalid_board_state_fails_closed(board: StoredStoryboard | None) -> None:
    guard = _guard(board=board, missing_board=board is None)
    check = guard.check(
        _prompt(_revise_payload()),
        purpose="REVISE_STORYBOARD",
        target_id=BOARD_ID,
        version=1,
    )
    assert check.allowed is False
    assert check.sharing_ok is False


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
def test_revise_blocks_when_board_changes_during_check_til(
    after: StoredStoryboard | None,
) -> None:
    current: StoredStoryboard | None = _stored_board()

    def mutate_during_check(_til: str) -> bool:
        nonlocal current
        current = after
        return True

    guard = StoryboardPreflight(
        destinations=frozenset({DEST}),
        read_board=lambda *_: current,
        check_til=mutate_during_check,
        service=DEST[0],
        project=DEST[1],
    )
    check = guard.check(
        _prompt(_revise_payload()),
        purpose="REVISE_STORYBOARD",
        target_id=BOARD_ID,
        version=1,
    )
    assert check.allowed is False
    assert check.sharing_ok is False


# ---- 페이로드 구조 및 민감 정보 차단 ----


@pytest.mark.parametrize(
    ("purpose", "text"),
    [
        ("GENERATE_STORYBOARD", "마커 없는 글"),
        ("GENERATE_STORYBOARD", "## 입력\n\n{}"),
        ("GENERATE_STORYBOARD", "안내\n\n## 입력\n\n{}\n\n## 입력\n\n{}"),
        ("GENERATE_STORYBOARD", "안내\n\n## 입력\n\n{not-json"),
        ("GENERATE_STORYBOARD", "안내\n\n## 입력\n\n[]"),
        ("GENERATE_STORYBOARD", '안내\n\n## 입력\n\n{"topic": NaN}'),
        ("GENERATE_STORYBOARD", _prompt(_gen_payload(smuggled="비밀키"))),
        ("GENERATE_STORYBOARD", _prompt({k: v for k, v in _gen_payload().items() if k != "topic"})),
        ("GENERATE_STORYBOARD", _prompt(_gen_payload(answer=None))),
        ("GENERATE_STORYBOARD", _prompt(_revise_payload())),
        ("REVISE_STORYBOARD", _prompt(_gen_payload())),
        (
            "REVISE_STORYBOARD",
            _prompt({k: v for k, v in _gen_payload().items() if k != "revision"}),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(_gen_payload(revision="not-a-dict")),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload(
                    saved=to_saved(
                        Storyboard.model_validate_json(_OUTPUT),
                        candidate_id="other-board",
                        version=1,
                        speaker_id="doldori",
                        persona_version="doldori@1",
                    )
                )
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload(
                    saved=to_saved(
                        Storyboard.model_validate_json(_OUTPUT),
                        candidate_id=BOARD_ID,
                        version=2,
                        speaker_id="doldori",
                        persona_version="doldori@1",
                    )
                )
            ),
        ),
        ("GENERATE_STORYBOARD", _prompt(_gen_payload(sources=[]))),
        (
            "GENERATE_STORYBOARD",
            _prompt(_gen_payload(sources=[{"ref": "OTHER-TIL@1#1", "text": "다른 TIL"}])),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(_revise_payload(sources=[{"ref": "OTHER-TIL@1#1", "text": "다른 TIL"}])),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload()
                | {
                    "revision": cast(dict[str, Any], _revise_payload()["revision"])
                    | {
                        "previous_storyboard": cast(
                            dict[str, Any],
                            cast(dict[str, Any], _revise_payload()["revision"])[
                                "previous_storyboard"
                            ],
                        )
                        | {"candidate_id": "other-board"}
                    }
                }
            ),
        ),
    ],
)
def test_bad_payload_or_purpose_mismatch_fails_fields_without_leaking(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"], text: str
) -> None:
    guard = _guard()
    target_id, version = (
        (TIL.document_id, TIL.version) if purpose == "GENERATE_STORYBOARD" else (BOARD_ID, 1)
    )
    check = guard.check(text, purpose=purpose, target_id=target_id, version=version)
    assert check.allowed is False
    assert check.fields_ok is False
    assert check.allowed_fields == ()
    assert check.reason == "FIELDS_UNVERIFIED"
    assert "smuggled" not in (check.reason or "")
    assert "비밀키" not in (check.reason or "")


@pytest.mark.parametrize(
    "secret",
    [
        "alice.kim@company.co.kr",
        "010-1234-5678",
        "900101-1234567",
        "sk-" + "test12345678",
        "ghp_" + "a" * 36,
        "https://www.notion.so/team/page-123",
        "https://myteam.slack.com/archives/C12345",
        "공유 금지",
        "공유\n금지",  # JSON 직렬화 시 "공유\\n금지"로 이스케이프돼도 리프 검사에서 잡혀야 한다
        "[FAKE_ONLY]",
    ],
)
def test_sensitive_or_json_escaped_leak_is_blocked_without_leaking(secret: str) -> None:
    guard = _guard()
    # 1) payload 리프 안에 포함 (JSON 이스케이프 포함)
    text_in_payload = _prompt(_gen_payload(comment=f"메모 {secret} 확인"))
    check1 = guard.check(
        text_in_payload,
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert check1.allowed is False
    assert check1.redaction_ok is False
    assert check1.reason == "REDACTION_UNVERIFIED"
    assert secret not in (check1.reason or "")

    # 2) 프롬프트 본문 앞부분에 포함
    text_in_prefix = _prompt(_gen_payload(), guide=f"지침 {secret}")
    check2 = guard.check(
        text_in_prefix,
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert check2.allowed is False
    assert check2.redaction_ok is False
    assert secret not in (check2.reason or "")


def test_env_secret_in_storyboard_payload_is_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    val = 'sb"secret\\value-998877'
    monkeypatch.setenv("STORYBOARD_API_KEY", val)
    guard = _guard()
    text = _prompt(_gen_payload(comment=f"키 {val} 포함"))
    check = guard.check(
        text,
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert check.allowed is False
    assert check.redaction_ok is False
    assert val not in (check.reason or "")


# ---- PG16 + StoryboardNode 통합 시험 ----


@pytest.fixture
def pg_run(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "sbp-" + os.urandom(4).hex()
    made_runs.append(name)
    run_records.set_status(name, "DRAFT")
    yield name
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )


def _persona(speaker_id: str) -> tuple[Persona, str]:
    return Persona(speaker_id=speaker_id, guide=f"{speaker_id} 지침"), f"{speaker_id}@1"


@needs_db
def test_storyboard_node_with_pg16_and_preflight_allows_and_blocks(
    pg_run: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("storyboard.generate.load_persona", _persona)
    monkeypatch.setattr("reelforge.storyboard_node.load_persona", _persona)

    til_allowed = True
    til_sha = "c" * 64
    til = AdoptedTil(
        TIL,
        til_sha,
        SOURCE.topic,
        SOURCE.answer,
        SOURCE.visual_requirement,
        tuple(SOURCE.sources),
    )
    bodies: dict[str, dict[str, Any]] = {}
    calls: list[str] = []

    class FakeLLM:
        def generate(self, prompt: str) -> str:
            data = json.loads(prompt.partition("## 입력\n\n")[2])
            speaker = data["persona"]["speaker_id"]
            calls.append(speaker)
            return json.dumps(json.loads(_OUTPUT) | {"title": f"{speaker} 제목"})

    def save_body(storyboard: dict[str, Any]) -> str:
        fid = f"drv-{storyboard['candidate_id']}@{storyboard['version']}"
        bodies[fid] = storyboard
        return fid

    def find_body(row: StoredStoryboard) -> FoundBody | None:
        fid = f"drv-{row.candidate_id}@{row.version}"
        return FoundBody(fid, bodies[fid]) if fid in bodies else None

    guard = StoryboardPreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda key: til_allowed and key == TIL.key,
        service=DEST[0],
        project=DEST[1],
    )
    node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: til,
        store=storyboards,
        folder=tmp_path / "sb",
        save_body=save_body,
        find_body=find_body,
        load_prompt=lambda _: Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
        llm=FakeLLM(),
        may_send=guard,
    )
    base_state = cast(
        State,
        {
            "run_id": pg_run,
            "dedup_key": pg_run,
            "config_rev": "1",
            "topic_id": "volume",
            "source_refs": ["upload/S01@r1"],
            "normalized_ref": TIL.key,
            "til_sha256": til_sha,
        },
    )

    # 1) 생성 허용
    done = node(base_state)
    assert len(calls) == 3
    assert len(done["expected"]) == 3

    # 2) 재생성 의견에 민감 정보/공유 금지 포함 시 0회 호출로 차단 + 내용 비노출
    calls.clear()
    regen_state = cast(
        State,
        {
            **base_state,
            "expected": done["expected"],
            "to_revise": done["expected"],
            "next_action": "HUMAN_SELECT",
            "feedback": "문의는 secret@example.com 으로 주세요",
            "results": {
                key: {
                    "candidate_id": key.split("@")[0],
                    "revision": 1,
                    "score": 82,
                    "verdict": "SCORED",
                    "evaluation_id": f"ev-{idx}",
                }
                for idx, key in enumerate(done["expected"])
            },
        },
    )
    with pytest.raises(FatalError, match="보낼 수 없습니다") as err:
        node(regen_state)
    assert "secret@example.com" not in str(err.value)
    assert calls == []

    # 3) TIL 공유 철회 시 0회 호출로 차단
    til_allowed = False
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        node({**regen_state, "feedback": "정상 의견"})
    assert calls == []


@needs_db
def test_pg_revise_storyboard_allows_unknown_and_blocks_blocked_board(
    pg_run: str,
) -> None:
    saved = to_saved(
        Storyboard.model_validate_json(_OUTPUT),
        candidate_id=f"{pg_run}-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    storyboards.reserve(
        saved,
        run_id=pg_run,
        til=TIL,
        facts=[s.ref for s in SOURCE.sources],
        technical_retry_count=0,
        after_evaluation=False,
    )
    storyboards.mark_stored(saved["candidate_id"], 1, f"drv-{pg_run}-1")

    guard = StoryboardPreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda key: key == TIL.key,
        service=DEST[0],
        project=DEST[1],
    )
    rev_text = _prompt(_revise_payload(saved))
    assert (
        guard(
            rev_text,
            purpose="REVISE_STORYBOARD",
            target_id=saved["candidate_id"],
            version=1,
        )
        is True
    )

    storyboards.block(saved["candidate_id"], 1)
    blocked = guard.check(
        rev_text,
        purpose="REVISE_STORYBOARD",
        target_id=saved["candidate_id"],
        version=1,
    )
    assert blocked.allowed is False
    assert blocked.sharing_ok is False

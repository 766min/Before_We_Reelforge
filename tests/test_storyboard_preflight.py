"""StoryboardPreflight 단위, PG16 및 StoryboardNode 연동 시험."""

import json
import os
import re
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError
from ports.prompt import Prompt
from ports.storyboards import StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation.domain import StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput
from reelforge.state import State
from reelforge.storyboard_node import AdoptedTil, FoundBody, MaySend, StoryboardNode
from reelforge.storyboard_preflight import EvaluationPreflight, StoryboardPreflight
from storyboard.generate import generate_storyboard
from storyboard.pilot import Feedback, Persona, PilotInput, Revision, Source, Storyboard, to_saved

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


_DEFAULT_BOARD = to_saved(
    Storyboard.model_validate_json(_OUTPUT),
    candidate_id=BOARD_ID,
    version=1,
    speaker_id="doldori",
    persona_version="doldori@1",
)
_DEFAULT_TIL = AdoptedTil(
    TIL, SHA, SOURCE.topic, SOURCE.answer, SOURCE.visual_requirement, tuple(SOURCE.sources)
)
_UNSET: Any = object()


def _revise_payload(saved: dict[str, Any] | None = None, **override: Any) -> dict[str, object]:
    board = _DEFAULT_BOARD if saved is None else saved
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
    content_sha256: str = _DEFAULT_BOARD["content_sha256"],
    status: str = "STORED",
    drive_file_id: str | None = "file-1",
    til_version: str = TIL.key,
    release: str = "UNKNOWN",
) -> StoredStoryboard:
    return StoredStoryboard(
        candidate_id=candidate_id,
        version=version,
        content_sha256=content_sha256,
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
    read_til: Any = _UNSET,
    find_body: Callable[[StoredStoryboard], FoundBody | None] | None = None,
    service: str = DEST[0],
    project: str = DEST[1],
) -> StoryboardPreflight:
    resolved = None if missing_board else (board or _stored_board())
    til_reader: Callable[[str], AdoptedTil | None] | None = (
        (lambda key: _DEFAULT_TIL if key == TIL.key else None) if read_til is _UNSET else read_til
    )
    return StoryboardPreflight(
        destinations=destinations,
        read_board=lambda candidate_id, version: resolved,
        check_til=check_til,
        read_til=til_reader,
        find_body=find_body,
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
        read_til=fail_lookup,
        find_body=fail_lookup,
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
        read_til=lambda key: _DEFAULT_TIL if key == TIL.key else None,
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
        read_til=lambda key: _DEFAULT_TIL if key == TIL.key else None,
        find_body=find_body,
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
        read_til=lambda key: _DEFAULT_TIL if key == TIL.key else None,
        find_body=lambda b: FoundBody(f"drv-{pg_run}-1", saved),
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


# ---- 중첩 스키마, 원장 해시·저장 원본, TIL 사실 원문 및 AI 호출 0회 회귀 시험 ----


def _with_extra(
    mapping: dict[str, Any], key: str = "smuggled", val: str = "비밀값"
) -> dict[str, Any]:
    return {**mapping, key: val}


def _revise_with_mutated_prev(
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, object]:
    base = _revise_payload()
    revision = dict(cast(dict[str, Any], base["revision"]))
    revision["previous_storyboard"] = mutator(dict(revision["previous_storyboard"]))
    return base | {"revision": revision}


def _other_body_same_id_and_version() -> dict[str, Any]:
    return to_saved(
        Storyboard.model_validate(json.loads(_OUTPUT) | {"title": "다른 본문 제목"}),
        candidate_id=BOARD_ID,
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )


def test_revise_rejects_same_id_version_with_different_body_or_hash() -> None:
    guard = _guard(find_body=lambda b: FoundBody(b.drive_file_id or "", _DEFAULT_BOARD))

    # (a) 본문을 바꾸고 해시도 다시 계산해 validate_saved는 통과하지만 DB 원장 해시와 다름
    rehashed_other = _other_body_same_id_and_version()
    assert rehashed_other["content_sha256"] != _DEFAULT_BOARD["content_sha256"]
    check_rehashed = guard.check(
        _prompt(_revise_payload(rehashed_other)),
        purpose="REVISE_STORYBOARD",
        target_id=BOARD_ID,
        version=1,
    )
    assert check_rehashed.allowed is False
    assert check_rehashed.fields_ok is False
    assert check_rehashed.reason == "FIELDS_UNVERIFIED"

    # (b) 본문만 바꾸고 이전 해시를 그대로 남긴 위조 입력
    forged_prev = {**_DEFAULT_BOARD, "title": "위조된 제목"}
    check_forged = guard.check(
        _prompt(_revise_with_mutated_prev(lambda _prev: forged_prev)),
        purpose="REVISE_STORYBOARD",
        target_id=BOARD_ID,
        version=1,
    )
    assert check_forged.allowed is False
    assert check_forged.fields_ok is False
    assert check_forged.reason == "FIELDS_UNVERIFIED"

    # (c) find_body가 없거나 file_id 불일치 또는 다른 본문을 돌려줌
    for bad_find in (
        lambda _b: None,
        lambda _b: FoundBody("other-file-id", _DEFAULT_BOARD),
        lambda b: FoundBody(b.drive_file_id or "", rehashed_other),
    ):
        bad_guard = _guard(find_body=bad_find)
        check_body = bad_guard.check(
            _prompt(_revise_payload(_DEFAULT_BOARD)),
            purpose="REVISE_STORYBOARD",
            target_id=BOARD_ID,
            version=1,
        )
        assert check_body.allowed is False
        assert check_body.fields_ok is False
        assert check_body.reason == "FIELDS_UNVERIFIED"


@pytest.mark.parametrize("mutate_during", ["read_til", "find_body"])
def test_revise_blocks_when_board_changes_during_til_or_body_lookup(mutate_during: str) -> None:
    current = _stored_board()

    def read_til(key: str) -> AdoptedTil | None:
        nonlocal current
        if mutate_during == "read_til":
            current = _stored_board(release="BLOCK")
        return _DEFAULT_TIL if key == TIL.key else None

    def find_body(b: StoredStoryboard) -> FoundBody | None:
        nonlocal current
        if mutate_during == "find_body":
            current = _stored_board(release="BLOCK")
        return FoundBody(b.drive_file_id or "", _DEFAULT_BOARD)

    guard = StoryboardPreflight(
        destinations=frozenset({DEST}),
        read_board=lambda *_: current,
        check_til=lambda _: True,
        read_til=read_til,
        find_body=find_body,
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
    assert check.reason == "SHARING_UNVERIFIED"


@pytest.mark.parametrize(
    ("purpose", "text"),
    [
        (
            "GENERATE_STORYBOARD",
            _prompt(_gen_payload(persona=_with_extra(SOURCE.persona.model_dump()))),
        ),
        (
            "GENERATE_STORYBOARD",
            _prompt(
                _gen_payload(
                    sources=[
                        _with_extra(SOURCE.sources[0].model_dump()),
                        *[s.model_dump() for s in SOURCE.sources[1:]],
                    ]
                )
            ),
        ),
        (
            "GENERATE_STORYBOARD",
            _prompt(_gen_payload(channel=_with_extra(SOURCE.channel.model_dump()))),
        ),
        (
            "GENERATE_STORYBOARD",
            _prompt(
                _gen_payload(channel=SOURCE.channel.model_dump() | {"restrictions": ["완화됨"]})
            ),
        ),
        (
            "GENERATE_STORYBOARD",
            _prompt(_gen_payload(topic="   ")),
        ),
        (
            "GENERATE_STORYBOARD",
            "콘티 지침\n\n## 입력\n\n"
            + json.dumps(_gen_payload(), ensure_ascii=False)[:-1]
            + ', "topic": "중복"}',
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload()
                | {"revision": _with_extra(cast(dict[str, Any], _revise_payload()["revision"]))}
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload()
                | {
                    "revision": cast(dict[str, Any], _revise_payload()["revision"])
                    | {
                        "feedback": [
                            _with_extra({"location": "전체", "detail": "수정", "evidence_refs": []})
                        ]
                    }
                }
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload()
                | {
                    "revision": cast(dict[str, Any], _revise_payload()["revision"])
                    | {"previous_version": True}
                }
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload()
                | {
                    "revision": cast(dict[str, Any], _revise_payload()["revision"])
                    | {"feedback": []}
                }
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_payload()
                | {
                    "revision": cast(dict[str, Any], _revise_payload()["revision"])
                    | {
                        "feedback": [
                            {"location": "s99.narration", "detail": "수정", "evidence_refs": []}
                        ]
                    }
                }
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(_revise_payload(comment="동시 금지 의견")),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(_revise_with_mutated_prev(lambda prev: _with_extra(prev))),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_with_mutated_prev(
                    lambda prev: (
                        prev | {"scenes": [_with_extra(prev["scenes"][0]), *prev["scenes"][1:]]}
                    )
                )
            ),
        ),
        (
            "REVISE_STORYBOARD",
            _prompt(
                _revise_with_mutated_prev(
                    lambda prev: (
                        prev
                        | {
                            "scenes": [
                                prev["scenes"][0]
                                | {"visual": _with_extra(prev["scenes"][0]["visual"])},
                                *prev["scenes"][1:],
                            ]
                        }
                    )
                )
            ),
        ),
    ],
)
def test_nested_schema_violations_and_extra_fields_are_rejected_without_leaking(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"], text: str
) -> None:
    guard = _guard()
    target_id, version = (
        (TIL.document_id, TIL.version) if purpose == "GENERATE_STORYBOARD" else (BOARD_ID, 1)
    )
    check = guard.check(text, purpose=purpose, target_id=target_id, version=version)
    assert check.allowed is False
    assert check.fields_ok is False
    assert check.reason == "FIELDS_UNVERIFIED"
    assert "smuggled" not in (check.reason or "")
    assert "비밀값" not in (check.reason or "")


def test_sources_must_match_allowed_til_facts_verbatim() -> None:
    guard = _guard()
    dumped = [s.model_dump() for s in SOURCE.sources]

    cases = [
        # 같은 ref인데 사실 본문이 다름
        [dumped[0] | {"text": "조작된 사실"}, *dumped[1:]],
        # 사실 누락
        dumped[:-1],
        # 추가 사실 삽입
        [*dumped, {"ref": TIL.fact(len(dumped) + 1), "text": "허용되지 않은 추가 사실"}],
        # 두 사실 본문 맞바꿈
        [
            dumped[0] | {"text": dumped[1]["text"]},
            dumped[1] | {"text": dumped[0]["text"]},
            *dumped[2:],
        ],
    ]
    for bad_sources in cases:
        check = guard.check(
            _prompt(_gen_payload(sources=bad_sources)),
            purpose="GENERATE_STORYBOARD",
            target_id=TIL.document_id,
            version=TIL.version,
        )
        assert check.allowed is False
        assert check.fields_ok is False
        assert check.reason == "FIELDS_UNVERIFIED"


@pytest.mark.parametrize(
    "reader",
    [
        None,
        lambda _k: None,
        lambda _k: replace(_DEFAULT_TIL, facts=()),
        lambda _k: replace(_DEFAULT_TIL, facts=_DEFAULT_TIL.facts + _DEFAULT_TIL.facts[:1]),
        lambda _k: replace(_DEFAULT_TIL, ref=TIL.model_copy(update={"version": 2})),
    ],
)
def test_missing_or_mismatched_til_fails_closed(reader: Any) -> None:
    guard = _guard(read_til=reader)
    check = guard.check(
        _prompt(_gen_payload()),
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    )
    assert check.allowed is False
    assert check.fields_ok is False
    assert check.reason == "FIELDS_UNVERIFIED"


@pytest.mark.parametrize("purpose", ["GENERATE_STORYBOARD", "REVISE_STORYBOARD"])
@pytest.mark.parametrize("field", ["topic", "answer", "visual_requirement"])
@pytest.mark.parametrize("value", ["다른 문서의 내용", " 앞뒤 빈칸만 다름 "])
def test_every_til_field_must_match_the_original(
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"], field: str, value: str
) -> None:
    if value.startswith(" "):
        value = f" {getattr(SOURCE, field)} "
    generating = purpose == "GENERATE_STORYBOARD"
    payload = (_gen_payload() if generating else _revise_payload()) | {field: value}
    check = _guard().check(
        _prompt(payload),
        purpose=purpose,
        target_id=TIL.document_id if generating else BOARD_ID,
        version=1,
    )
    assert check.sharing_ok is True
    assert check.reason == "FIELDS_UNVERIFIED"
    assert "다른 문서의 내용" not in repr(check)


@pytest.mark.parametrize(
    ("purpose", "during"),
    [
        ("GENERATE_STORYBOARD", "read_til"),
        ("REVISE_STORYBOARD", "read_til"),
        ("REVISE_STORYBOARD", "find_body"),
    ],
)
@pytest.mark.parametrize("change", ["none", "revoked", "sha", "answer", "gone"])
def test_til_changed_while_reading_originals_calls_no_ai(
    monkeypatch: pytest.MonkeyPatch,
    purpose: Literal["GENERATE_STORYBOARD", "REVISE_STORYBOARD"],
    during: str,
    change: str,
) -> None:
    monkeypatch.setattr("storyboard.generate.load_persona", lambda _: (SOURCE.persona, "doldori@1"))
    # generate_storyboard는 이번 실행의 콘티만 고친다
    saved = to_saved(
        Storyboard.model_validate_json(_OUTPUT),
        candidate_id="run-1-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    allowed = True
    til: AdoptedTil | None = _DEFAULT_TIL
    calls: list[str] = []

    def happen(place: str) -> None:
        nonlocal allowed, til
        if place != during or change == "none":
            return
        if change == "revoked":
            allowed = False
        elif change == "sha":
            til = replace(_DEFAULT_TIL, sha256="b" * 64)
        elif change == "answer":
            til = replace(_DEFAULT_TIL, answer="바뀐 답")
        else:
            til = None

    def read_til(_key: str) -> AdoptedTil | None:
        found = til
        happen("read_til")  # 읽은 직후에 바뀐다
        return found

    def find_body(board: StoredStoryboard) -> FoundBody:
        happen("find_body")
        return FoundBody(board.drive_file_id or "", saved)

    class CountingLLM:
        def generate(self, prompt: str) -> str:
            calls.append(prompt)
            return str(_OUTPUT)

    guard = _guard(
        board=_stored_board(
            candidate_id=saved["candidate_id"], content_sha256=saved["content_sha256"]
        ),
        check_til=lambda _: allowed,
        read_til=read_til,
        find_body=find_body,
    )
    generating = purpose == "GENERATE_STORYBOARD"
    payload = _gen_payload() if generating else _revise_payload(saved)
    with nullcontext() if change == "none" else pytest.raises(FatalError, match="보낼 수 없습니다"):
        generate_storyboard(
            PilotInput.model_validate(payload),
            run_id="run-1",
            prompt=Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
            llm=CountingLLM(),
            may_send=lambda text: guard(
                text,
                purpose=purpose,
                target_id=TIL.document_id if generating else saved["candidate_id"],
                version=1,
            ),
        )
    assert len(calls) == (1 if change == "none" else 0)


def test_rejected_inputs_cause_zero_llm_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("storyboard.generate.load_persona", _persona)
    calls: list[str] = []

    class FailIfCalledLLM:
        def generate(self, prompt: str) -> str:
            calls.append(prompt)
            raise AssertionError("사전 검사 거절 시 AI를 호출하면 안 됩니다")

    # (a) 같은 ref인데 다른 사실 본문
    bad_facts = [
        Source(ref=SOURCE.sources[0].ref, text="다른 사실"),
        *SOURCE.sources[1:],
    ]
    gen_data = PilotInput(
        topic=SOURCE.topic,
        answer=SOURCE.answer,
        visual_requirement=SOURCE.visual_requirement,
        persona=_persona("doldori")[0],
        sources=bad_facts,
    )
    gen_guard = _guard()
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        generate_storyboard(
            gen_data,
            run_id="run-1",
            prompt=Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
            llm=FailIfCalledLLM(),
            may_send=lambda text: gen_guard(
                text,
                purpose="GENERATE_STORYBOARD",
                target_id=TIL.document_id,
                version=TIL.version,
            ),
        )
    assert calls == []

    # (b) 같은 ID/버전이지만 원장 해시와 본문이 다른 이전 콘티
    other_prev = to_saved(
        Storyboard.model_validate(json.loads(_OUTPUT) | {"title": "다른 이전 본문"}),
        candidate_id="run-1-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    rev_data = PilotInput(
        topic=SOURCE.topic,
        answer=SOURCE.answer,
        visual_requirement=SOURCE.visual_requirement,
        persona=_persona("doldori")[0],
        sources=list(SOURCE.sources),
        revision=Revision(
            candidate_id="run-1-doldori",
            previous_version=1,
            previous_storyboard=other_prev,
            feedback=[Feedback(location="전체", detail="수정", evidence_refs=[])],
        ),
    )
    rev_guard = _guard(board=_stored_board(candidate_id="run-1-doldori"))
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        generate_storyboard(
            rev_data,
            run_id="run-1",
            prompt=Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
            llm=FailIfCalledLLM(),
            may_send=lambda text: rev_guard(
                text,
                purpose="REVISE_STORYBOARD",
                target_id="run-1-doldori",
                version=1,
            ),
        )
    assert calls == []

    # (c) 허용되지 않은 중첩 필드 포함 전송 텍스트
    nested_text = _prompt(_gen_payload(persona=_with_extra(SOURCE.persona.model_dump())))
    if gen_guard(
        nested_text,
        purpose="GENERATE_STORYBOARD",
        target_id=TIL.document_id,
        version=TIL.version,
    ):
        FailIfCalledLLM().generate(nested_text)
    assert calls == []


@needs_db
def test_pg_storyboard_node_preflight_blocks_wrong_facts_and_tampered_body_with_zero_ai_calls(
    pg_run: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("storyboard.generate.load_persona", _persona)
    monkeypatch.setattr("reelforge.storyboard_node.load_persona", _persona)

    til_sha = "e" * 64
    wrong_facts = (
        Source(ref=SOURCE.sources[0].ref, text="위조된 사실 본문"),
        *SOURCE.sources[1:],
    )
    wrong_til = AdoptedTil(
        TIL,
        til_sha,
        SOURCE.topic,
        SOURCE.answer,
        SOURCE.visual_requirement,
        wrong_facts,
    )
    calls: list[str] = []

    class FailIfCalledLLM:
        def generate(self, prompt: str) -> str:
            calls.append(prompt)
            raise AssertionError("AI가 호출되면 안 됩니다")

    guard = StoryboardPreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda key: key == TIL.key,
        read_til=lambda key: _DEFAULT_TIL if key == TIL.key else None,
        service=DEST[0],
        project=DEST[1],
    )
    node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: wrong_til,
        store=storyboards,
        folder=tmp_path / "sb",
        save_body=lambda sb: f"drv-{sb['candidate_id']}@{sb['version']}",
        find_body=lambda _: None,
        load_prompt=lambda _: Prompt("storyboard-pilot", "local-test", "지침", "bundled"),
        llm=FailIfCalledLLM(),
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
    with pytest.raises(FatalError, match="보낼 수 없습니다"):
        node(base_state)
    assert calls == []

    # 저장된 콘티가 있을 때 find_body의 저장 원본이 다르면 전송 거절 + AI 호출 0회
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
    storyboards.mark_stored(saved["candidate_id"], 1, f"drv-{pg_run}-doldori@1")

    other_saved = to_saved(
        Storyboard.model_validate(json.loads(_OUTPUT) | {"title": "변경된 Drive 본문"}),
        candidate_id=f"{pg_run}-doldori",
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    rev_guard = StoryboardPreflight(
        destinations=frozenset({DEST}),
        read_board=storyboards.read,
        check_til=lambda key: key == TIL.key,
        read_til=lambda key: _DEFAULT_TIL if key == TIL.key else None,
        find_body=lambda b: FoundBody(b.drive_file_id or "", other_saved),
        service=DEST[0],
        project=DEST[1],
    )
    rev_check = rev_guard.check(
        _prompt(_revise_payload(saved)),
        purpose="REVISE_STORYBOARD",
        target_id=saved["candidate_id"],
        version=1,
    )
    assert rev_check.allowed is False
    assert rev_check.fields_ok is False
    assert rev_check.reason == "FIELDS_UNVERIFIED"
    assert calls == []


def _eval_packet(
    *,
    run_id: str = "run-1",
    til_version: str = TIL.key,
    rubric_version: str = "v2",
    selection_policy_version: str = "p1",
    saved: dict[str, Any] | None = None,
) -> IndependentInput:
    board = _DEFAULT_BOARD if saved is None else saved
    source = SOURCE.model_copy(
        update={
            "persona": Persona(
                speaker_id=board["speaker_id"],
                guide=SOURCE.persona.guide,
            )
        }
    )
    target = StoryboardIdentity(
        run_id=run_id,
        candidate_id=board["candidate_id"],
        version=board["version"],
        til_version=til_version,
        persona_version=board["persona_version"],
        template_version=board["template_version"],
        rubric_version=rubric_version,
        selection_policy_version=selection_policy_version,
    )
    return IndependentInput(target, source, board, author="writer", request_id="req-eval-1")


def _eval_guard(
    *,
    board: StoredStoryboard | None = None,
    destinations: frozenset[tuple[str, str]] = frozenset({DEST}),
    check_til: Callable[[str], bool | None] = lambda key: key == TIL.key,
    read_til: Callable[[str], AdoptedTil | None] = lambda key: (
        _DEFAULT_TIL if key == TIL.key else None
    ),
    saved: dict[str, Any] | None = None,
    block: Callable[[str, int], None] = lambda *_: None,
    expected_run_id: str | None = "run-1",
    expected_rubric: str | None = "v2",
    expected_policy: str | None = "p1",
) -> EvaluationPreflight:
    resolved = _stored_board() if board is None else board
    body = _DEFAULT_BOARD if saved is None else saved
    return EvaluationPreflight(
        destinations=destinations,
        service=DEST[0],
        project=DEST[1],
        check_til=check_til,
        read_til=read_til,
        find_body=lambda b: FoundBody(b.drive_file_id or "", body),
        read_board=lambda *_: resolved,
        block=block,
        expected_run_id=expected_run_id,
        expected_rubric=expected_rubric,
        expected_policy=expected_policy,
    )


def test_evaluation_preflight_allows_verified_input() -> None:
    packet = _eval_packet()
    text = json.dumps(packet.payload(), ensure_ascii=False)
    check = _eval_guard().check(packet, text)
    assert check.allowed is True
    assert check.purpose == "EVALUATE_STORYBOARD"
    assert check.reason is None


@pytest.mark.parametrize(
    ("board", "destinations", "check_til", "expected_reason"),
    [
        (_stored_board(release="BLOCK"), frozenset({DEST}), lambda _: True, "SHARING_UNVERIFIED"),
        (_stored_board(status="DRAFT"), frozenset({DEST}), lambda _: True, "SHARING_UNVERIFIED"),
        (
            _stored_board(drive_file_id=" "),
            frozenset({DEST}),
            lambda _: True,
            "SHARING_UNVERIFIED",
        ),
        (_stored_board(), frozenset(), lambda _: True, "SHARING_UNVERIFIED"),
        (_stored_board(), frozenset({DEST}), lambda _: False, "SHARING_UNVERIFIED"),
    ],
)
def test_evaluation_preflight_blocks_unconfirmed_or_blocked_before_external_call(
    board: StoredStoryboard,
    destinations: frozenset[tuple[str, str]],
    check_til: Callable[[str], bool | None],
    expected_reason: str,
) -> None:
    packet = _eval_packet()
    text = json.dumps(packet.payload(), ensure_ascii=False)
    guard = _eval_guard(board=board, destinations=destinations, check_til=check_til)
    check = guard.check(packet, text)
    assert check.allowed is False
    assert check.reason == expected_reason
    external_calls: list[str] = []
    with pytest.raises(ManualRequiredError, match=expected_reason):
        guard(packet, text)
        external_calls.append("called")
    assert external_calls == []


@pytest.mark.parametrize(
    ("override", "expected_reason"),
    [
        ({"run_id": "other-run"}, "FIELDS_UNVERIFIED"),
        ({"rubric_version": "v99"}, "FIELDS_UNVERIFIED"),
        ({"selection_policy_version": "p99"}, "FIELDS_UNVERIFIED"),
    ],
)
def test_evaluation_preflight_rejects_identity_mismatches(
    override: dict[str, Any], expected_reason: str
) -> None:
    packet = _eval_packet(**override)
    text = json.dumps(packet.payload(), ensure_ascii=False)
    check = _eval_guard().check(packet, text)
    assert check.allowed is False
    assert check.reason == expected_reason


def test_evaluation_preflight_blocks_unsafe_body_and_marks_board_block() -> None:
    unsafe_raw = json.loads(_OUTPUT)
    unsafe_raw["scenes"][0]["narration"] = "문의는 someone@example.com 으로 주세요."
    unsafe_saved = to_saved(
        Storyboard.model_validate(unsafe_raw),
        candidate_id=BOARD_ID,
        version=1,
        speaker_id="doldori",
        persona_version="doldori@1",
    )
    blocked: list[tuple[str, int]] = []
    guard = _eval_guard(
        board=_stored_board(content_sha256=unsafe_saved["content_sha256"]),
        saved=unsafe_saved,
        block=lambda cid, ver: blocked.append((cid, ver)),
    )
    packet = _eval_packet(saved=unsafe_saved)
    text = json.dumps(packet.payload(), ensure_ascii=False)
    check = guard.check(packet, text)
    assert check.allowed is False
    assert check.reason == "REDACTION_UNVERIFIED"
    assert blocked == [(BOARD_ID, 1)]

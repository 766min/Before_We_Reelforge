"""콘티의 버전과 평가 기록을 DB에 저장한다. 함수의 약속은 ports/storyboards.py에 있다."""

import re
from collections.abc import Collection
from dataclasses import asdict, fields
from typing import Any

from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from common.exceptions import FatalError, ManualRequiredError
from ports.storyboards import EvaluationDispatch, StoredEvaluation, StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation.domain import Finding, StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, Request, Result
from reelforge.evaluation.scoring import score_storyboard
from storyboard.pilot import validate_saved

from .db import connect
from .settings import LOCK_TIMEOUT

VERSION = ", ".join(field.name for field in fields(StoredStoryboard))
EVALUATION = ", ".join(field.name for field in fields(StoredEvaluation))
_REQUIRED_GATES = frozenset(
    {"Q1", "Q2", "Q3", "Q4", "Q5", "speaker", "evidence", "template", "screen_match"}
)


def reserve(
    storyboard: dict[str, Any],
    *,
    run_id: str,
    til: DocumentRef,
    facts: Collection[str],
    technical_retry_count: int,
    after_evaluation: bool,
) -> StoredStoryboard:
    try:
        board = validate_saved(storyboard)
    except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
        raise FatalError("콘티의 형식이나 해시가 맞지 않습니다.") from None
    key = f"{board.candidate_id}@{board.version}"
    if (
        not re.fullmatch(r"\S+", run_id)
        or not re.fullmatch(r"\S+", board.candidate_id)
        or type(technical_retry_count) is not int
        or technical_retry_count < 0
    ):
        raise FatalError("콘티의 실행 ID, 콘티 ID, 재시도 횟수를 확인하세요.")
    # 이 TIL로 공유 여부를 확인하므로 실제로 쓴 근거와 달라서는 안 된다
    if not all(re.fullmatch(rf"{re.escape(til.key)}#[1-9][0-9]*", ref) for ref in facts):
        raise FatalError(f"{til.key}의 사실 목록이 아닙니다: {key}")
    if not {ref for scene in board.scenes for ref in scene.evidence_refs} <= set(facts):
        raise FatalError(f"콘티에 {til.key}의 사실 목록에 없는 근거가 있습니다: {key}")
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        conn.execute(
            "insert into storyboard_candidates (candidate_id, run_id, speaker_id)"
            " values (%s, %s, %s) on conflict do nothing",
            (board.candidate_id, run_id, board.speaker_id),
        )
        # 잠가서 같은 콘티의 등록을 한 번에 하나씩만 한다
        owner = conn.execute(
            "select run_id, speaker_id from storyboard_candidates"
            " where candidate_id = %s for update",
            (board.candidate_id,),
        ).fetchone()
        if owner != (run_id, board.speaker_id):
            raise FatalError(f"다른 실행이나 화자가 쓴 콘티 ID입니다: {board.candidate_id}")
        if old := _version(conn, board.candidate_id, board.version):
            if (old.content_sha256, old.til_version) != (board.content_sha256, til.key):
                raise FatalError(f"같은 버전에 다른 콘티가 등록돼 있습니다: {key}")
            return old
        last = _last(conn, board.candidate_id)
        if board.version != last + 1:
            raise FatalError(f"다음 버전은 {last + 1}이어야 합니다: {key}")
        conn.execute(
            "insert into storyboard_versions"
            " (candidate_id, version, content_sha256, status, til_version)"
            " values (%s, %s, %s, 'RESERVED', %s)",
            (board.candidate_id, board.version, board.content_sha256, til.key),
        )
        # 마스터가 쓴 횟수는 State의 master_revision_count가 따로 센다
        conn.execute(
            "update storyboard_candidates set revision_count = revision_count + %s,"
            " technical_retry_count = technical_retry_count + %s where candidate_id = %s",
            (
                int(after_evaluation and board.speaker_id != "master"),
                technical_retry_count,
                board.candidate_id,
            ),
        )
        saved = _version(conn, board.candidate_id, board.version)
        assert saved
        return saved


def mark_stored(candidate_id: str, version: int, drive_file_id: str) -> None:
    if not re.fullmatch(r"\S+", drive_file_id):
        raise FatalError("Drive 파일 ID를 확인하세요.")
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        try:
            changed = conn.execute(
                "update storyboard_versions set status = 'STORED', drive_file_id = %s"
                " where candidate_id = %s and version = %s"
                " and (status = 'RESERVED' or drive_file_id = %s)",
                (drive_file_id, candidate_id, version, drive_file_id),
            )
        except UniqueViolation:
            raise FatalError(
                f"다른 콘티에 이미 쓴 Drive 파일입니다: {candidate_id}@{version}"
            ) from None
        if not changed.rowcount:
            raise FatalError(
                f"등록하지 않았거나 다른 파일로 저장한 콘티입니다: {candidate_id}@{version}"
            )


def block(candidate_id: str, version: int) -> None:
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        changed = conn.execute(
            "update storyboard_versions set release = 'BLOCK'"
            " where candidate_id = %s and version = %s",
            (candidate_id, version),
        )
        if not changed.rowcount:
            raise FatalError(f"등록하지 않은 콘티입니다: {candidate_id}@{version}")


def mark_clear(
    candidate_id: str,
    version: int,
    *,
    evaluation_id: str,
    content_sha256: str,
    til_version: str,
) -> None:
    if (
        not isinstance(candidate_id, str)
        or not re.fullmatch(r"\S+", candidate_id)
        or type(version) is not int
        or version < 1
        or not isinstance(evaluation_id, str)
        or not re.fullmatch(r"\S+", evaluation_id)
        or not isinstance(content_sha256, str)
        or not re.fullmatch(r"[0-9a-f]{64}", content_sha256)
        or not isinstance(til_version, str)
        or not re.fullmatch(r"\S+", til_version)
    ):
        raise FatalError("CLEAR로 바꿀 콘티와 평가 정보를 확인하세요.")
    key = f"{candidate_id}@{version}"
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        prefixed_version = ", ".join(f"v.{field.name}" for field in fields(StoredStoryboard))
        row = conn.execute(
            f"select {prefixed_version}, c.run_id from storyboard_versions v"
            " join storyboard_candidates c using (candidate_id)"
            " where v.candidate_id = %s and v.version = %s for update of v",
            (candidate_id, version),
        ).fetchone()
        if row is None:
            raise FatalError(f"등록하지 않은 콘티입니다: {key}")
        board = StoredStoryboard(*row[:-1])
        run_id = row[-1]
        if board.release == "BLOCK":
            raise FatalError(f"공유가 금지된 콘티는 CLEAR로 바꿀 수 없습니다: {key}")
        if (
            board.status != "STORED"
            or not board.drive_file_id
            or not board.drive_file_id.strip()
            or (board.content_sha256, board.til_version) != (content_sha256, til_version)
        ):
            raise FatalError(f"CLEAR로 바꿀 수 있는 저장된 콘티가 아닙니다: {key}")
        ev_row = conn.execute(
            f"select {EVALUATION} from storyboard_evaluations"
            " where request_id = ("
            "select request_id from storyboard_evaluation_requests"
            " where candidate_id = %s and version = %s order by issued_order desc limit 1"
            ")",
            (candidate_id, version),
        ).fetchone()
        if ev_row is None:
            raise FatalError(f"최신 평가가 없어 CLEAR로 바꿀 수 없습니다: {key}")
        ev = StoredEvaluation(*ev_row)
        try:
            recomputed = score_storyboard(
                tuple(ev.areas.items()),
                ev.gates,
                evidence_points=ev.evidence_points,
                fabricated_experience=ev.fabricated_experience,
                fact_reversal=ev.fact_reversal,
            )
        except ValueError:
            recomputed = None
        if (
            ev.evaluation_id != evaluation_id
            or ev.run_id != run_id
            or (ev.candidate_id, ev.version) != (candidate_id, version)
            or ev.til_version != til_version
            or ev.decision not in ("PASS", "REVISE", "EXCLUDE")
            or ev.fabricated_experience
            or ev.fact_reversal
            or ev.gates.keys() != _REQUIRED_GATES
            or any(value != "YES" for value in ev.gates.values())
            or recomputed is None
            or (ev.total, ev.decision) != (recomputed.total, recomputed.decision)
        ):
            raise FatalError(f"CLEAR 전환 조건을 충족하지 않은 평가입니다: {key}")
        if board.release != "CLEAR":
            conn.execute(
                "update storyboard_versions set release = 'CLEAR'"
                " where candidate_id = %s and version = %s and release <> 'BLOCK'",
                (candidate_id, version),
            )


def read(candidate_id: str, version: int) -> StoredStoryboard | None:
    with connect() as conn:
        return _version(conn, candidate_id, version)


def last_version(candidate_id: str) -> int:
    with connect() as conn:
        return _last(conn, candidate_id)


def has_run_history(run_id: str) -> bool:
    if not isinstance(run_id, str) or not re.fullmatch(r"\S+", run_id):
        raise FatalError("실행 ID를 확인하세요.")
    with connect() as conn:
        row = conn.execute(
            "select 1 from storyboard_candidates where run_id = %s limit 1",
            (run_id,),
        ).fetchone()
    return row is not None


def request_evaluation(packet: IndependentInput) -> None:
    target, request = packet.target, packet.request
    key = f"{target.candidate_id}@{target.version}"
    with connect() as conn:
        _lock_evaluation_board(conn, packet)
        new = (target.candidate_id, target.version, request.input_sha256)
        old = conn.execute(
            "select candidate_id, version, input_sha256 from storyboard_evaluation_requests"
            " where request_id = %s",
            (request.request_id,),
        ).fetchone()
        if old and old != new:
            raise FatalError(f"같은 요청 ID에 다른 평가가 있습니다: {key}")
        if not old:
            _insert_evaluation_request(conn, packet)


def begin_evaluation(
    packet: IndependentInput, dispatch: EvaluationDispatch
) -> tuple[Request, StoredEvaluation | None]:
    """Resume the latest matching graph attempt or issue a new request under the board lock."""
    target, request = packet.target, packet.request
    version = (target.candidate_id, target.version)
    settings = asdict(dispatch)
    with connect() as conn:
        _lock_evaluation_board(conn, packet)
        latest = conn.execute(
            "select request_id, input_sha256, target, dispatch from storyboard_evaluation_requests"
            " where candidate_id = %s and version = %s order by issued_order desc limit 1",
            version,
        ).fetchone()
        if latest and latest[1:] == (request.input_sha256, asdict(target), settings):
            original = Request(latest[0], request.input_sha256, request.content_sha256)
            result = conn.execute(
                f"select {EVALUATION} from storyboard_evaluations where request_id = %s",
                (original.request_id,),
            ).fetchone()
            return original, StoredEvaluation(*result) if result else None
        if latest and (latest[3] or {}).get("key") != dispatch.key:
            if conn.execute(
                "select 1 from storyboard_evaluation_requests"
                " where candidate_id = %s and version = %s and dispatch->>'key' = %s limit 1",
                (*version, dispatch.key),
            ).fetchone():
                raise ManualRequiredError("이 콘티 평가 회차보다 새로 맡긴 요청이 있습니다.")
        _insert_evaluation_request(conn, packet, dispatch)
        return request, None


def _lock_evaluation_board(conn: Connection[tuple[Any, ...]], packet: IndependentInput) -> None:
    target, request = packet.target, packet.request
    key = f"{target.candidate_id}@{target.version}"
    conn.execute(LOCK_TIMEOUT)
    board = conn.execute(
        "select v.content_sha256, v.til_version, c.run_id, v.status, v.release"
        " from storyboard_versions v"
        " join storyboard_candidates c using (candidate_id)"
        " where v.candidate_id = %s and v.version = %s for update of v",
        (target.candidate_id, target.version),
    ).fetchone()
    expected = (request.content_sha256, target.til_version, target.run_id, "STORED")
    if not board or board[:4] != expected:
        raise FatalError(f"저장을 마친 콘티와 평가할 콘티가 다릅니다: {key}")
    if board[4] == "BLOCK":
        raise FatalError(f"공유가 금지된 콘티는 평가를 맡기지 않습니다: {key}")


def _insert_evaluation_request(
    conn: Connection[tuple[Any, ...]],
    packet: IndependentInput,
    dispatch: EvaluationDispatch | None = None,
) -> None:
    target, request = packet.target, packet.request
    conn.execute(
        "insert into storyboard_evaluation_requests"
        " (candidate_id, version, input_sha256, request_id, target, dispatch)"
        " values (%s, %s, %s, %s, %s, %s)",
        (
            target.candidate_id,
            target.version,
            request.input_sha256,
            request.request_id,
            Jsonb(asdict(target)),
            Jsonb(asdict(dispatch)) if dispatch is not None else None,
        ),
    )


def save_evaluation(result: Result) -> StoredEvaluation:
    new, event = _evaluation(result)
    asked = event.request
    key = f"{new.candidate_id}@{new.version}"
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 요청만 믿지 않고 결과에 적힌 값도 등록한 콘티와 대조한다
        request = conn.execute(
            "select r.target, r.input_sha256, v.content_sha256, r.dispatch"
            " from storyboard_evaluation_requests r"
            " join storyboard_versions v using (candidate_id, version)"
            " where r.request_id = %s for update of r",
            (new.request_id,),
        ).fetchone()
        expected = (asdict(event.target), asked.input_sha256, asked.content_sha256)
        if (
            request is None
            or request[:3] != expected
            or result.content_sha256 != asked.content_sha256
            or (request[3] is not None and request[3]["model"] != event.evaluator)
        ):
            raise FatalError(f"등록한 요청의 평가가 아닙니다: {key}")
        old = conn.execute(
            f"select {EVALUATION} from storyboard_evaluations"
            " where evaluation_id = %s or request_id = %s",
            (new.evaluation_id, new.request_id),
        ).fetchall()
        if any(StoredEvaluation(*row) != new for row in old):
            raise FatalError(f"같은 평가 ID나 요청에 다른 결과가 있습니다: {key}")
        if not old:
            values = [
                Jsonb(value) if isinstance(value, dict | list) else value
                for value in asdict(new).values()
            ]
            conn.execute(
                f"insert into storyboard_evaluations ({EVALUATION})"
                f" values ({', '.join(['%s'] * len(values))})",
                values,
            )
    return new


def latest_evaluation(candidate_id: str, version: int) -> StoredEvaluation | None:
    return _find_evaluation(
        "request_id = (select request_id from storyboard_evaluation_requests"
        " where candidate_id = %s and version = %s order by issued_order desc limit 1)",
        candidate_id,
        version,
    )


def read_evaluation(evaluation_id: str) -> StoredEvaluation | None:
    return _find_evaluation("evaluation_id = %s", evaluation_id)


def scored_evaluation_counts(candidate_id: str) -> dict[int, int]:
    """후보의 판본별 유효 평가 수. 보류는 세지 않는다."""
    with connect() as conn:
        rows = conn.execute(
            "select version, count(*) from storyboard_evaluations"
            " where candidate_id = %s and decision <> 'HOLD' group by version",
            (candidate_id,),
        ).fetchall()
    return {version: int(count) for version, count in rows}


def _find_evaluation(where: str, *values: object) -> StoredEvaluation | None:
    with connect() as conn:
        row = conn.execute(
            f"select {EVALUATION} from storyboard_evaluations where {where}", values
        ).fetchone()
    return StoredEvaluation(*row) if row else None


def _version(
    conn: Connection[tuple[Any, ...]], candidate_id: str, version: int
) -> StoredStoryboard | None:
    row = conn.execute(
        f"select {VERSION} from storyboard_versions where candidate_id = %s and version = %s",
        (candidate_id, version),
    ).fetchone()
    return StoredStoryboard(*row) if row else None


def _last(conn: Connection[tuple[Any, ...]], candidate_id: str) -> int:
    row = conn.execute(
        "select coalesce(max(version), 0) from storyboard_versions where candidate_id = %s",
        (candidate_id,),
    ).fetchone()
    assert row
    return int(row[0])


def _evaluation(result: Result) -> tuple[StoredEvaluation, PersonaEvent]:
    """저장할 평가와 그 평가가 답한 요청, 대상."""
    event = result.report.event
    if not isinstance(event, PersonaEvent) or not isinstance(event.target, StoryboardIdentity):
        raise FatalError("콘티 평가가 아닙니다.")
    stored = StoredEvaluation(
        **asdict(event.target),
        request_id=event.request.request_id,
        evaluation_id=event.evaluation_id,
        evaluator=event.evaluator,
        total=result.score.total,
        decision=result.score.decision,
        areas=dict(result.areas),
        evidence_points=result.evidence_points,
        gates=dict(result.gates),
        fabricated_experience=result.fabricated_experience,
        fact_reversal=result.fact_reversal,
        findings=[_finding(finding) for finding in result.report.findings],
        requests=[asdict(request) for request in result.report.requests],
    )
    return stored, event


def _finding(finding: Finding) -> dict[str, Any]:
    """근거 원문은 빼고 참조만 남긴다. 콘티를 관찰한 위치는 TIL 근거와 나눈다."""
    refs = finding.evidence_refs
    return asdict(finding) | {
        "evidence_refs": [ref for ref in refs if not ref.startswith("board:")],
        "board_refs": [ref for ref in refs if ref.startswith("board:")],
    }

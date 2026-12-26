"""콘티의 버전과 평가 기록을 DB에 저장한다. 함수의 약속은 ports/storyboards.py에 있다."""

import re
from collections.abc import Collection
from dataclasses import asdict, fields
from typing import Any

from psycopg import Connection
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb

from common.exceptions import FatalError
from ports.storyboards import StoredEvaluation, StoredStoryboard
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation.domain import Finding, StoryboardIdentity
from reelforge.evaluation.persona import Result
from storyboard.pilot import validate_saved

from .db import connect
from .settings import LOCK_TIMEOUT

VERSION = ", ".join(field.name for field in fields(StoredStoryboard))
EVALUATION = ", ".join(field.name for field in fields(StoredEvaluation))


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


def read(candidate_id: str, version: int) -> StoredStoryboard | None:
    with connect() as conn:
        return _version(conn, candidate_id, version)


def last_version(candidate_id: str) -> int:
    with connect() as conn:
        return _last(conn, candidate_id)


def save_evaluation(result: Result) -> StoredEvaluation:
    new = _evaluation(result)
    key = f"{new.candidate_id}@{new.version}"
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 잠가서 저장한 순서와 created_at의 순서를 맞춘다
        target = conn.execute(
            "select v.content_sha256, v.til_version, c.run_id from storyboard_versions v"
            " join storyboard_candidates c using (candidate_id)"
            " where v.candidate_id = %s and v.version = %s for update of v",
            (new.candidate_id, new.version),
        ).fetchone()
        if target != (result.content_sha256, new.til_version, new.run_id):
            raise FatalError(f"등록한 콘티와 평가한 콘티가 다릅니다: {key}")
        old = conn.execute(
            f"select {EVALUATION} from storyboard_evaluations where evaluation_id = %s",
            (new.evaluation_id,),
        ).fetchone()
        if old:
            if StoredEvaluation(*old) != new:
                raise FatalError(f"같은 평가 ID에 다른 평가가 있습니다: {new.evaluation_id}")
            return new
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
    with connect() as conn:
        row = conn.execute(
            f"select {EVALUATION} from storyboard_evaluations"
            " where candidate_id = %s and version = %s"
            " order by created_at desc, evaluation_id limit 1",
            (candidate_id, version),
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


def _evaluation(result: Result) -> StoredEvaluation:
    event = result.report.event
    if not isinstance(event.target, StoryboardIdentity):
        raise FatalError("콘티 평가가 아닙니다.")
    return StoredEvaluation(
        **asdict(event.target),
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


def _finding(finding: Finding) -> dict[str, Any]:
    """근거 원문은 빼고 참조만 남긴다. 콘티를 관찰한 위치는 TIL 근거와 나눈다."""
    refs = finding.evidence_refs
    return asdict(finding) | {
        "evidence_refs": [ref for ref in refs if not ref.startswith("board:")],
        "board_refs": [ref for ref in refs if ref.startswith("board:")],
    }

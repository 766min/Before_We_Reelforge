"""Retention decisions and a locked entry point for applying them to one video."""

import json
import re
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import file_digest, sha256
from pathlib import Path
from typing import Any, Literal, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver

from adapters import run_records
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import ManualRequiredError, ReelforgeError
from ports.files import FileStore

from .runs import Build
from .state import State

type Place = Literal["SERVER", "PENDING", "APPROVED", "REJECTED"]
type Disposition = Literal[
    "AWAITING_APPROVAL", "DISCARDED_BEFORE_APPROVAL", "DISCARDED_AFTER_APPROVAL", "PUBLISHED"
]
type Publication = Literal["UNPUBLISHED", "ACTIVE", "PUBLISHED", "UNKNOWN"]
type Action = Literal[
    "WAIT", "MANUAL", "NOTIFY_APPROVAL", "NOTIFY_DISCARD", "MOVE_REJECTED", "TRASH", "DELETE_SERVER"
]
type Outcome = Literal["WAITING", "MANUAL", "APPLIED", "ALREADY_RECORDED", "NOTIFIED"]


@dataclass(frozen=True)
class VideoTarget:
    run_id: str
    video_id: str
    version: int
    sha256: str
    place: Place
    file_ref: str


@dataclass(frozen=True)
class RetentionFacts:
    target: VideoTarget
    disposition: Disposition
    publication: Publication
    since: datetime
    decision_ref: str
    decided_by: str | None = None
    owned_video: bool = False
    cleanup_allowed: bool = False
    server_only: bool = False


@dataclass(frozen=True)
class TrashConfirmation:
    target: VideoTarget
    decision_ref: str
    actor: str
    role: Literal["USER", "ADMIN"]
    at: datetime
    answer_ref: str


@dataclass(frozen=True)
class RetentionResult:
    action: Action
    outcome: Outcome
    reason: str


type EvidenceReader = Callable[[BaseCheckpointSaver[Any]], RetentionFacts]
type ConfirmationReader = Callable[[BaseCheckpointSaver[Any], str, str], TrashConfirmation | None]
type StorageGuard = Callable[[VideoTarget], AbstractContextManager[bool]]
type RetentionNotice = Callable[[VideoTarget, str | None, Action], None]

_KEEP = timedelta(days=7)
_AUDIT_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}")
_FILE_EFFECT_PREFIXES = ("RETENTION:DELETE_SERVER:", "RETENTION:MOVE_REJECTED:", "RETENTION:TRASH:")


def _aware(value: datetime) -> bool:
    return value.utcoffset() is not None


def _identity(target: VideoTarget) -> bool:
    return (
        all(field.strip() for field in (target.run_id, target.video_id, target.file_ref))
        and type(target.version) is int
        and target.version > 0
        and re.fullmatch(r"[0-9a-f]{64}", target.sha256) is not None
    )


def retention_action(
    facts: RetentionFacts, now: datetime, confirmation: TrashConfirmation | None = None
) -> Action:
    """Choose an action for one observation. Applying it requires fresh protected evidence."""
    target = facts.target
    if (
        not _identity(target)
        or not facts.decision_ref.strip()
        or not _aware(facts.since)
        or not _aware(now)
        or now < facts.since
    ):
        return "MANUAL"
    due = facts.since.astimezone(UTC) + _KEEP
    if facts.disposition == "AWAITING_APPROVAL":
        return "NOTIFY_APPROVAL" if now >= due else "WAIT"
    if facts.disposition == "PUBLISHED":
        return (
            "DELETE_SERVER"
            if facts.publication == "PUBLISHED" and target.place == "SERVER"
            else "MANUAL"
        )
    if facts.publication != "UNPUBLISHED":
        return "MANUAL"
    if facts.disposition == "DISCARDED_BEFORE_APPROVAL":
        if target.place != "SERVER":
            return "MANUAL"
        return "DELETE_SERVER" if now >= due else "WAIT"
    if facts.disposition != "DISCARDED_AFTER_APPROVAL" or not facts.decided_by:
        return "MANUAL"
    if target.place in ("PENDING", "APPROVED"):
        return "MOVE_REJECTED"
    if target.place != "REJECTED":
        return "MANUAL"
    if now < due:
        return "WAIT"
    if confirmation is None:
        return "NOTIFY_DISCARD"
    if (
        confirmation.target != target
        or confirmation.decision_ref != facts.decision_ref
        or confirmation.role != "ADMIN"
        or not _AUDIT_ID.fullmatch(confirmation.actor)
        or not _AUDIT_ID.fullmatch(confirmation.answer_ref)
        or not _aware(confirmation.at)
        or not due <= confirmation.at <= now
    ):
        return "MANUAL"
    return "TRASH"


def process_retention(
    expected: VideoTarget,
    *,
    now: datetime,
    read: EvidenceReader,
    hold: StorageGuard | None = None,
    files: FileStore | None = None,
    delete_server: Callable[[VideoTarget], None] | None = None,
    notify: RetentionNotice | None = None,
    confirmation: TrashConfirmation | None = None,
    read_confirmation: ConfirmationReader | None = None,
) -> RetentionResult:
    """Apply one action while holding the lock also used by runs.start/answer/proceed.

    The reader must resolve exact versioned records and storage identity each
    time. `hold` must prevent competing writes to the evidence and file, including
    external moves or edits, through completion. For trash, read_confirmation
    resolves the persisted answer by run ID and opaque answer reference. Missing
    evidence or protection blocks writes.
    """
    if not _identity(expected):
        return RetentionResult("MANUAL", "MANUAL", "INVALID_TARGET")
    with open_run(expected.run_id) as saver:
        facts = _read(read, saver)
        if facts is None or facts.target != expected or facts.owned_video is not True:
            return _manual(expected, "MANUAL", "TARGET_UNVERIFIED")
        action = retention_action(facts, now, confirmation)
        if action == "WAIT":
            return RetentionResult(action, "WAITING", "RETENTION_NOT_DUE")
        if action == "MANUAL":
            return _manual(expected, action, "DISPOSITION_OR_CONFIRMATION_UNVERIFIED")
        if action in ("NOTIFY_APPROVAL", "NOTIFY_DISCARD"):
            return _notify(facts, action, notify)
        if facts.cleanup_allowed is not True or hold is None:
            return _manual(expected, action, "CLEANUP_AUTHORITY_UNVERIFIED")
        effect: Callable[[], None]
        if action == "DELETE_SERVER":
            if delete_server is None or (
                facts.disposition == "DISCARDED_BEFORE_APPROVAL" and facts.server_only is not True
            ):
                return _manual(expected, action, "SERVER_DELETE_UNAVAILABLE")
            effect = partial(delete_server, expected)
        else:
            if files is None:
                return _manual(expected, action, "DRIVE_ADAPTER_UNAVAILABLE")
            effect = _drive_effect(files, expected, action)

        try:
            with hold(expected) as exclusive:
                if exclusive is not True:
                    return _manual(expected, action, "STORAGE_EXCLUSIVITY_UNVERIFIED")
                if _read(read, saver) != facts:
                    return _manual(expected, action, "EVIDENCE_CHANGED")
                confirmed = None
                if action == "TRASH":
                    if confirmation is None or read_confirmation is None:
                        return _manual(expected, action, "CONFIRMATION_RECORD_UNVERIFIED")
                    confirmed = read_confirmation(saver, expected.run_id, confirmation.answer_ref)
                    if confirmed != confirmation:
                        return _manual(expected, action, "CONFIRMATION_RECORD_UNVERIFIED")
                return _apply(facts, action, effect, confirmed)
        except (ReelforgeError, OSError):
            return _manual(expected, action, "PROTECTED_OPERATION_UNVERIFIED")


def read_pending_approval(
    run_id: str, build: Build, saver: BaseCheckpointSaver[Any]
) -> RetentionFacts:
    """Read the current H02 wait and find the first checkpoint of that request."""
    graph = build(saver)
    config: RunnableConfig = {"configurable": {"thread_id": run_id}}
    current = graph.get_state(config)
    state = cast(State, current.values)
    waiting = current.interrupts[0].value if current.interrupts else {}
    request_id = waiting.get("request_id")
    if state.get("run_id") != run_id or waiting.get("stage") != "H02" or not request_id:
        raise ManualRequiredError("저장된 영상 승인 대기가 없습니다.")
    try:
        target = VideoTarget(
            run_id,
            state["video_id"],
            state["video_version"],
            state["preview_sha256"],
            "SERVER",
            state["preview_ref"],
        )
        since = min(
            datetime.fromisoformat(snapshot.created_at)
            for snapshot in graph.get_state_history(config)
            if snapshot.created_at
            and snapshot.values.get("run_id") == run_id
            and any(item.value.get("request_id") == request_id for item in snapshot.interrupts)
        )
    except (KeyError, TypeError, ValueError) as error:
        raise ManualRequiredError(
            "승인할 영상과 첫 승인 대기 시각을 확인할 수 없습니다."
        ) from error
    return RetentionFacts(
        target, "AWAITING_APPROVAL", "UNKNOWN", since, request_id, owned_video=True
    )


def delete_local_video(root: Path, target: VideoTarget) -> None:
    """Remove a verified MP4 from the private video root while its storage guard is held."""
    root = root.resolve(strict=True)
    path = Path(target.file_ref)
    if (
        target.place != "SERVER"
        or not path.is_absolute()
        or not path.is_relative_to(root)
        or path.suffix.lower() != ".mp4"
        or path != path.resolve(strict=True)
        or not path.is_file()
        or path.stat().st_nlink != 1
    ):
        raise ManualRequiredError("전용 영상 저장 위치의 파일이 아닙니다.")
    with path.open("rb") as body:
        if file_digest(body, "sha256").hexdigest() != target.sha256:
            raise ManualRequiredError("서버 영상의 해시가 다릅니다.")
    path.unlink()


def _read(read: EvidenceReader, saver: BaseCheckpointSaver[Any]) -> RetentionFacts | None:
    try:
        return read(saver)
    except (ReelforgeError, OSError):
        return None


def _node(target: VideoTarget, action: Action, decision: str = "") -> str:
    # Stable evidence reference without putting a path or a provider error in the event log.
    evidence = json.dumps(
        [target.video_id, target.version, target.sha256, target.place, target.file_ref, decision]
    )
    return f"RETENTION:{action}:v{target.version}:{sha256(evidence.encode()).hexdigest()}"


def _target_key(target: VideoTarget) -> str:
    # A Drive file keeps its identity when it moves between folders.
    storage = "SERVER" if target.place == "SERVER" else "DRIVE"
    identity = json.dumps([target.video_id, target.version, storage, target.file_ref])
    return sha256(identity.encode()).hexdigest()


def _effect_keys(node: str) -> tuple[str, str | None]:
    intent = node.partition(":CONFIRMATION:")[0]
    key, _, target = intent.partition(":TARGET:")
    return key, target or None


def unresolved_retention_effects(events: Sequence[run_records.Event]) -> list[run_records.Event]:
    """Return pending file effects newest first. Reconciliation is scoped to the exact intent."""
    seen: set[str] = set()
    pending = []
    for event in reversed(events):
        if (
            event.node in seen
            or not event.node.startswith(_FILE_EFFECT_PREFIXES)
            or event.status not in ("STARTED", "UNKNOWN", "SUCCEEDED", "FAILED")
        ):
            continue
        seen.add(event.node)
        if event.status in ("STARTED", "UNKNOWN"):
            pending.append(event)
    return pending


def _manual(target: VideoTarget, action: Action, reason: str) -> RetentionResult:
    run_records.finished(target.run_id, _node(target, action), "WAITING", error=reason)
    return RetentionResult(action, "MANUAL", reason)


def _notify(
    facts: RetentionFacts, action: Action, notify: RetentionNotice | None
) -> RetentionResult:
    target = facts.target
    node = _node(target, action, facts.decision_ref)
    if notify is None:
        return _manual(target, action, "NOTIFICATION_ADAPTER_UNAVAILABLE")
    if not run_records.claim_notice(target.run_id, node, node):
        return RetentionResult(action, "ALREADY_RECORDED", "NOTICE_ATTEMPT_RECORDED")
    recipient = facts.decided_by if action == "NOTIFY_DISCARD" else None
    try:
        notify(target, recipient, action)
    except Exception:
        run_records.finished(target.run_id, node, "UNKNOWN", error="NOTICE_RESULT_UNVERIFIED")
        return RetentionResult(action, "MANUAL", "NOTICE_RESULT_UNVERIFIED")
    run_records.finished(target.run_id, node, "SUCCEEDED")
    return RetentionResult(action, "NOTIFIED", "NOTICE_SENT")


def _drive_effect(
    files: FileStore, target: VideoTarget, action: Literal["MOVE_REJECTED", "TRASH"]
) -> Callable[[], None]:
    args = (target.file_ref, target.sha256, target.run_id, target.version)
    if action == "MOVE_REJECTED":
        return lambda: files.move_video(*args, "rejected")
    return lambda: files.trash_video(*args)


def _apply(
    facts: RetentionFacts,
    action: Action,
    effect: Callable[[], None],
    confirmation: TrashConfirmation | None,
) -> RetentionResult:
    run_id = facts.target.run_id
    key = _node(facts.target, action, facts.decision_ref)
    target_key = _target_key(facts.target)
    events = run_records.read(run_id)
    # Older intents lack a target key, so unresolved ones hold file effects for the run.
    if any(
        _effect_keys(event.node)[1] in (None, target_key)
        for event in unresolved_retention_effects(events)
    ):
        return RetentionResult(action, "MANUAL", "PRIOR_EFFECT_UNVERIFIED")
    if any(event.status == "SUCCEEDED" and _effect_keys(event.node)[0] == key for event in events):
        return RetentionResult(action, "ALREADY_RECORDED", "EFFECT_COMPLETED")

    node = f"{key}:TARGET:{target_key}"
    if confirmation is not None:
        evidence = {
            "answer_ref": confirmation.answer_ref,
            "actor": confirmation.actor,
            "at": confirmation.at.astimezone(UTC).isoformat(),
        }
        node += ":CONFIRMATION:" + json.dumps(evidence, separators=(",", ":"))
    # Record intent before writing, without allocating an answer number or changing run status.
    with connect() as conn:
        conn.execute(
            "insert into execution_events (run_id, node, status) values (%s, %s, 'STARTED')",
            (run_id, node),
        )
    try:
        effect()
    except Exception:
        run_records.finished(run_id, node, "UNKNOWN", error="EFFECT_RESULT_UNVERIFIED")
        return RetentionResult(action, "MANUAL", "EFFECT_RESULT_UNVERIFIED")
    run_records.finished(run_id, node, "SUCCEEDED")
    return RetentionResult(action, "APPLIED", "EFFECT_COMPLETED")

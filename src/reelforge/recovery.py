"""Inspect a saved run before anyone resumes an uncertain operation."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from hashlib import sha256
from typing import Literal, cast

from langchain_core.runnables import RunnableConfig
from langgraph.types import StateSnapshot

from adapters import resources, run_records, videos
from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError
from ports.publisher import PostResult, Publisher

from . import publication_nodes, runs
from .cleanup import unresolved_retention_effects
from .graph import approval_digest, run_status
from .publication_flow import _page
from .runs import Build
from .state import State

type Action = Literal["MANUAL", "ANSWER", "VERIFY_POST", "RESUME", "COMPLETE"]
type BookingLookup = Callable[[State], resources.Record | None]
type ReviewRecorded = Callable[[State], bool]


@dataclass(frozen=True)
class RecoveryPlan:
    action: Action
    stage: str | None
    reason: str
    last_event: run_records.EventStatus | None = None
    post: PostResult | None = None
    retention_event: str | None = None


def _saved_review_recorded(state: State) -> bool:
    """Compare review history, then bind the final discard to the current video ledger."""
    recorded = runs.review_recorded(state)
    last = next(
        (answer for answer in reversed(state.get("answers", [])) if answer["stage"] == "H02"),
        None,
    )
    if last is None or last["decision"] != "discard":
        return recorded
    try:
        if state.get("decision") != "discard" or last["target"] != approval_digest(state):
            raise ManualRequiredError("폐기한 답이 현재 영상과 게시 조건의 것이 아닙니다.")
        selected = state["results"][state["selected_id"]]
        expected = videos.Video(
            state["run_id"],
            state["video_id"],
            state["video_version"],
            selected["candidate_id"],
            selected["revision"],
            state["preview_sha256"],
        )
    except (KeyError, TypeError, ValueError):
        raise ManualRequiredError("폐기한 현재 영상의 비교 근거가 없습니다.") from None
    made = videos.videos(state["run_id"])
    if not made or replace(made[-1], drive_file_id=None) != expected:
        raise ManualRequiredError("폐기한 현재 영상과 영상 원장의 기록이 다릅니다.")
    return recorded


def _saved_cancelled_sync(state: State) -> resources.Record | None:
    if not state.get("notion_id") or not state.get("video_id") or not state.get("video_version"):
        return None
    return resources.read(
        resources.operation_key(
            "notion", "publication_cancelled", state["video_id"], state["video_version"]
        )
    )


def _saved_publication_card(state: State) -> resources.Record | None:
    if not state.get("notion_id") or not state.get("video_id") or not state.get("video_version"):
        return None
    return resources.read(
        resources.operation_key("notion", "publications", state["video_id"], state["video_version"])
    )


def _cancelled_sync_matches(
    state: State,
    sync: resources.Record,
    card: resources.Record | None,
    *,
    post_id: str | None = None,
) -> bool:
    try:
        page_id = _page(state.get("notion_id"))
    except ManualRequiredError:
        return False
    effective_post_id = post_id or state.get("buffer_post_id")
    if not effective_post_id:
        return False
    expected_digest = sha256(
        json.dumps([page_id, effective_post_id, "CANCELLED"]).encode("utf-8")
    ).hexdigest()
    return (
        card is not None
        and card.status == "DONE"
        and card.external_id == page_id
        and bool(card.parent_id)
        and (sync.parent_id, sync.external_id, sync.content_hash)
        == (card.parent_id, page_id, expected_digest)
    )


def _cancelled_notion_reason(
    state: State,
    read_cancelled_sync: BookingLookup | None,
    read_publication_card: BookingLookup | None,
    *,
    checked_post: bool,
) -> str:
    base = "POST_CANCELLED" if checked_post else "BOOKING_CANCELLED_REQUIRES_REVIEW"
    unverified = (
        "POST_CANCELLED_NOTION_UNVERIFIED"
        if checked_post
        else "BOOKING_CANCELLED_NOTION_UNVERIFIED"
    )
    if read_cancelled_sync is None or not state.get("notion_id"):
        return base
    try:
        sync = read_cancelled_sync(state)
        if sync is not None and sync.status == "DONE":
            if read_publication_card is None:
                return unverified
            card = read_publication_card(state)
            return base if _cancelled_sync_matches(state, sync, card) else unverified
    except (ReelforgeError, OSError):
        return "POST_LOOKUP_FAILED" if checked_post else "BOOKING_CANCELLED_NOTION_UNSYNCED"
    if sync is not None and sync.status == "UNKNOWN":
        return (
            "POST_CANCELLED_NOTION_UNKNOWN" if checked_post else "BOOKING_CANCELLED_NOTION_UNKNOWN"
        )
    return "POST_CANCELLED_NOTION_UNSYNCED" if checked_post else "BOOKING_CANCELLED_NOTION_UNSYNCED"


def inspect_saved_run(
    run_id: str, build: Build, *, publisher: Publisher | None = None
) -> RecoveryPlan:
    """Inspect with the existing read-only review and booking ledger adapters.

    No publisher is created implicitly. Supplying one opts into result lookup
    after the saved booking evidence is checked; no execution or repair is run.
    Use inspect_recovery directly when injecting a different evidence source.
    """
    return inspect_recovery(
        run_id,
        build,
        read_booking=publication_nodes.read_booking,
        publisher=publisher,
        review_recorded=_saved_review_recorded,
        read_cancelled_sync=_saved_cancelled_sync,
        read_publication_card=_saved_publication_card,
    )


def _saved_cleanup_retry(snapshot: StateSnapshot) -> bool:
    """The CONFIRM task wrote an answer, but the next checkpoint may be missing."""
    if (
        snapshot.next
        or snapshot.interrupts
        or not any(task.name == "CONFIRM" for task in snapshot.tasks)
    ):
        return False
    answers = snapshot.values.get("answers", [])
    if not answers:
        return False
    latest = answers[-1]
    return (latest.get("stage"), latest.get("target"), latest.get("decision")) == (
        "CONFIRM",
        "C01",
        "not_done",
    )


def plan_recovery(snapshot: StateSnapshot, events: Sequence[run_records.Event]) -> RecoveryPlan:
    """Use the checkpoint for position and the append-only log as supporting evidence."""
    state = snapshot.values
    waiting = snapshot.interrupts[0].value if snapshot.interrupts else {}
    stages = snapshot.next or tuple(task.name for task in snapshot.tasks)
    stage = waiting.get("stage") or (stages[0] if len(stages) == 1 else None)
    event = next((row.status for row in reversed(events) if row.node == stage), None)

    def plan(action: Action, reason: str) -> RecoveryPlan:
        return RecoveryPlan(action, stage, reason, event)

    cleanup_confirmation = stage == "CONFIRM" and "C01" in (
        waiting.get("node"),
        state.get("unconfirmed"),
    )
    if "C01" in stages or cleanup_confirmation or _saved_cleanup_retry(snapshot):
        return plan("MANUAL", "REVALIDATE_CLEANUP_BEFORE_RESUMING")
    if waiting.get("stage") != "V01" and snapshot.interrupts:
        return plan("ANSWER", "SAVED_HUMAN_REQUEST")
    if state.get("unconfirmed"):
        return plan("MANUAL", "EXTERNAL_WRITE_UNCONFIRMED")
    if stage == "B01" or "B01" in stages or state.get("publication") == "UNKNOWN":
        return plan("MANUAL", "BOOKING_OR_PUBLICATION_UNCERTAIN")
    if state.get("publication") == "CANCELLED":
        return plan("MANUAL", "BOOKING_CANCELLED_REQUIRES_REVIEW")
    if stage in ("V01", "LATER", "X01") or state.get("publication") == "PENDING":
        return plan("VERIFY_POST", "LOOK_UP_POST_BEFORE_RESUMING")
    if not stages:
        if pending := unresolved_retention_effects(events):
            return RecoveryPlan(
                "MANUAL",
                stage,
                "RETENTION_EFFECT_UNVERIFIED",
                pending[0].status,
                retention_event=pending[0].node,
            )
        if run_status(snapshot) == "HELD":
            return plan("MANUAL", "RUN_HELD_FOR_REVIEW")
        if state.get("publication") == "FAILED" or (
            state.get("approval_digest") and state.get("publication") != "PUBLISHED"
        ):
            return plan("MANUAL", "APPROVED_RUN_WITHOUT_PROVEN_PUBLICATION")
        return plan("COMPLETE", "NO_SAVED_STEP")
    if stage is None:
        return plan("MANUAL", "MULTIPLE_SAVED_STEPS")
    if any(
        task.error and not str(task.error).startswith("RetryableError(") for task in snapshot.tasks
    ):
        return plan("MANUAL", "FAILED_STEP_REQUIRES_INVESTIGATION")
    return plan("RESUME", "CONTINUE_SAVED_STEP")


def _discard_review_hold(state: State, review_recorded: ReviewRecorded | None) -> str | None:
    if not any(
        (answer.get("stage"), answer.get("decision")) == ("H02", "discard")
        for answer in state.get("answers", [])
    ):
        return None
    if review_recorded is None:
        return "VIDEO_REVIEW_LOOKUP_REQUIRED"
    try:
        if review_recorded(state) is not True:
            return "VIDEO_REVIEW_NOT_RECORDED"
    except ManualRequiredError:
        return "VIDEO_REVIEW_UNVERIFIED"
    except (ReelforgeError, OSError, ValueError):
        return "VIDEO_REVIEW_LOOKUP_FAILED"
    return None


def inspect_recovery(
    run_id: str,
    build: Build,
    *,
    read_booking: BookingLookup | None = None,
    publisher: Publisher | None = None,
    review_recorded: ReviewRecorded | None = None,
    read_cancelled_sync: BookingLookup | None = None,
    read_publication_card: BookingLookup | None = None,
) -> RecoveryPlan:
    """Read the checkpoint, execution log and optionally the confirmed Buffer operation.

    read_booking must bind its lookup to this run, approved video revision and
    approval digest. A caller opens the saved request separately after inspection.
    review_recorded must be a trusted, read-only comparison of the saved H02
    answers and the review ledger for this run and its video revisions.
    read_cancelled_sync reads the notion:publication_cancelled journal entry when
    a Notion card exists so unsynced or unknown cancellations are explicit.
    read_publication_card reads the notion:publications journal entry so a DONE
    cancellation sync is checked against the card's page, data source, and digest.
    """
    if not run_id.strip():
        raise FatalError("실행 ID가 필요합니다.")
    with open_run(run_id) as saver:
        graph = build(saver)
        config: RunnableConfig = {"configurable": {"thread_id": run_id}}
        snapshot = graph.get_state(config)
        state = cast(State, snapshot.values)
        if state.get("run_id") != run_id:
            raise FatalError("요청한 실행의 체크포인트가 없습니다.")
        plan = plan_recovery(snapshot, run_records.read(run_id))
        if plan.action == "COMPLETE" and (reason := _discard_review_hold(state, review_recorded)):
            return replace(plan, action="MANUAL", reason=reason)
        needs_lookup = plan.action == "VERIFY_POST" or plan.reason in (
            "BOOKING_OR_PUBLICATION_UNCERTAIN",
            "BOOKING_CANCELLED_REQUIRES_REVIEW",
            "APPROVED_RUN_WITHOUT_PROVEN_PUBLICATION",
        )
        if not needs_lookup or not read_booking or not publisher:
            if plan.reason == "BOOKING_CANCELLED_REQUIRES_REVIEW":
                return replace(
                    plan,
                    reason=_cancelled_notion_reason(
                        state, read_cancelled_sync, read_publication_card, checked_post=False
                    ),
                )
            return plan
        try:
            booking = read_booking(state)
            if booking and booking.in_progress:
                return RecoveryPlan("MANUAL", plan.stage, "BOOKING_IN_PROGRESS", plan.last_event)
            post_id = state.get("buffer_post_id")
            digest = state.get("approval_digest")
            if (
                not booking
                or not booking.operation_key.startswith("buffer:")
                or booking.status != "DONE"
                or not post_id
                or post_id != booking.external_id
                or not digest
                or digest != booking.content_hash
            ):
                return RecoveryPlan(
                    "MANUAL", plan.stage, "BOOKING_EVIDENCE_INCOMPLETE", plan.last_event
                )
            post = publisher.result(post_id)
        except (ReelforgeError, OSError):
            return RecoveryPlan("MANUAL", plan.stage, "POST_LOOKUP_FAILED", plan.last_event)
        if post.status == "UNKNOWN":
            return RecoveryPlan("MANUAL", plan.stage, "POST_STATUS_UNKNOWN", plan.last_event, post)
        if post.status == "CANCELLED":
            return RecoveryPlan(
                "MANUAL",
                plan.stage,
                _cancelled_notion_reason(
                    state, read_cancelled_sync, read_publication_card, checked_post=True
                ),
                plan.last_event,
                post,
            )
        return RecoveryPlan(plan.action, plan.stage, plan.reason, plan.last_event, post)

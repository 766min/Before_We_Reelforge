"""Replay one candidate's attempts and check a selected evaluation before production."""

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal

from . import persona
from .domain import StoryboardIdentity, _identifier
from .revision import RevisionReview, _bind
from .scoring import StoryboardScore


@dataclass(frozen=True)
class Attempt:
    score: StoryboardScore
    comparison: Literal["ACCEPT", "REJECT", "HOLD"] | None = None


@dataclass(frozen=True)
class AdminEdit:
    """An authorized new version following a selected candidate."""

    previous_version: int
    version: int


type Event = (
    AdminEdit
    | Literal["rescore"]
    | Attempt
    | Literal["edit", "error", "retry", "hold", "attach", "warn", "source_conflict", "self"]
)


@dataclass(frozen=True)
class Outcome:
    action: str
    valid: int
    edits: int
    admin_edit: AdminEdit | None = None
    automatic_after_admin: int = 0


def _action(attempt: Attempt, master: bool, valid: int, revision_due: bool) -> str:
    decision = attempt.score.decision
    if decision == "PASS" and not revision_due and attempt.comparison != "REJECT":
        return "PRODUCTION_CHECK" if master else "PASS"
    if master:
        # W10 and W11 are provisional pilot cases pending team confirmation.
        if valid == 3 or decision == "EXCLUDE":
            return "HUMAN_REVIEW_REQUIRED"
        return "REVISE_MASTER"
    return "EXCLUDE" if valid == 2 or decision == "EXCLUDE" else "REVISE"


def decide(events: Sequence[Event], *, master: bool) -> Outcome:
    """Replay trusted, chronological events for a single lane, including explicit edits."""
    limit = 3 if master else 2
    admin = None
    automatic_after_admin = 0
    exempt = False
    terminal_failure: str | None = None
    revision_due = False
    comparison_pending = False
    valid = edits = 0
    action = "EVALUATE"
    if type(master) is not bool:
        return Outcome("BLOCK", 0, 0)
    for event in events:
        if action in ("PASS", "PRODUCTION_CHECK") and isinstance(event, AdminEdit):
            if (
                type(event.previous_version) is not int
                or type(event.version) is not int
                or not 0 < event.previous_version < event.version
                or (
                    admin is not None
                    and (
                        event.previous_version < admin.version + automatic_after_admin
                        if automatic_after_admin
                        else event.previous_version != admin.version
                    )
                )
            ):
                return Outcome("BLOCK", valid, edits)
            admin = event
            automatic_after_admin = 0
            exempt = True
            action = "EVALUATE"
        elif event == "rescore" and action not in ("EVALUATE", "VERIFY_TIL", "RETRY_SAME"):
            # Count each newly issued assessment regardless of the previous verdict.
            # It cannot replace a required edit or reverse a terminal failure.
            comparison_pending = False
            action = "EVALUATE"
        elif action in ("REVISE", "REVISE_MASTER") and event == "edit":
            # The first-score exemption is spent, but the group still waits on this candidate.
            if admin is not None:
                automatic_after_admin += 1
            revision_due = False
            edits += 1
            action = "EVALUATE"
        elif not comparison_pending and (action, event) in (
            ("HOLD", "attach"),
            ("EDIT_ON_HOLD", "attach"),
            ("RETRY_SAME", "retry"),
        ):
            action = "EVALUATE"
        elif action != "EVALUATE":
            return Outcome("BLOCK", valid, edits)
        elif event == "warn":
            continue
        elif event == "error":
            action = "RETRY_SAME"
        elif event == "source_conflict":
            action = "VERIFY_TIL"
        elif event == "hold":
            action = "EDIT_ON_HOLD" if admin else "HOLD"
        elif isinstance(event, Attempt):
            score = event.score
            if (
                not isinstance(score, StoryboardScore)
                or type(score.total) is not int
                or not 0 <= score.total <= 100
                or score.decision not in ("PASS", "REVISE", "EXCLUDE", "HOLD")
                or (score.decision == "PASS" and score.total < 80)
                or (score.decision == "REVISE" and score.total < 60)
                or event.comparison not in (None, "ACCEPT", "REJECT", "HOLD")
            ):
                return Outcome("BLOCK", valid, edits)
            if score.decision == "HOLD":
                action = "EDIT_ON_HOLD" if admin else "HOLD"
                continue
            if exempt:
                exempt = False
            elif valid >= limit:
                return Outcome("OVER_LIMIT", valid, edits)
            else:
                valid += 1
            if terminal_failure is not None:
                action = terminal_failure
                continue
            # A pending comparison cannot erase a scored failure or admit another score.
            if (
                not revision_due
                and score.decision == "PASS"
                and (event.comparison == "HOLD" or ((edits or admin) and event.comparison is None))
            ):
                comparison_pending = True
                action = "EDIT_ON_HOLD" if admin else "HOLD"
            else:
                action = _action(event, master, valid, revision_due)
            if action in ("EXCLUDE", "HUMAN_REVIEW_REQUIRED"):
                terminal_failure = action
            revision_due = action in ("REVISE", "REVISE_MASTER")
        else:
            return Outcome("BLOCK", valid, edits)
    return Outcome(action, valid, edits, admin, automatic_after_admin)


@dataclass(frozen=True, kw_only=True)
class Context:
    """Application-owned selection and fresh checks for the exact target."""

    target: StoryboardIdentity
    state: str
    author: str
    selected_id: str
    saved: persona.Request
    current: persona.Request
    sharing: str
    til_release: str
    board_release: str
    master: bool
    history: tuple[Event, ...]
    revision_required: bool
    waiting_reason: str | None


def record(result: persona.Result) -> str:
    """Encode an independent evaluation without workflow actions or release authority."""
    event = result.report.event
    if not isinstance(event, persona.PersonaEvent) or not isinstance(
        event.request, persona.Request
    ):
        raise ValueError("Missing persona request")
    _bind(event, result)
    _identifier(event.request.request_id, "request_id")
    for digest in (event.request.input_sha256, event.request.content_sha256):
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid request digest")
    if type(result.score.total) is not int:
        raise ValueError("Invalid score")
    return json.dumps(
        {
            **asdict(event.target),
            "evaluation_id": event.evaluation_id,
            "evaluator": event.evaluator,
            "request": asdict(event.request),
            "result": result.score.decision,
            "score": result.score.total,
            "mandatory_pass": all(v == "YES" for _, v in result.gates),
            "areas": result.areas,
            "gates": result.gates,
            "evidence_points": result.evidence_points,
            "fabricated_experience": result.fabricated_experience,
            "fact_reversal": result.fact_reversal,
            "warnings": result.warnings,
            "findings": [asdict(item) for item in result.report.findings],
            "requests": [asdict(item) for item in result.report.requests],
            "evidence": [
                {"ref": e.ref, "text": e.text, "observation": isinstance(e, persona.Observation)}
                for e in result.report.evidence
            ],
        },
        sort_keys=True,
        allow_nan=False,
    )


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return data


def handoff(
    payload: str,
    latest: persona.Result | None,
    ctx: Context,
    *,
    revision: tuple[persona.Result, RevisionReview] | None = None,
) -> dict[str, str | bool]:
    """Check the received JSON against the authoritative latest assessment and selection."""
    block: dict[str, str | bool] = {"action": "BLOCK", "auto_publish": False}
    if latest is None:
        return block
    try:
        _identifier(ctx.author, "author")
        event = latest.report.event
        if (
            ctx.state != "selected"
            or ctx.waiting_reason is not None
            or ctx.sharing != "ALLOWED"
            or ctx.til_release != "CLEAR"
            or ctx.board_release != "CLEAR"
            or not isinstance(event, persona.PersonaEvent)
            or ctx.target != event.target
            or ctx.selected_id != event.evaluation_id
            or ctx.author == event.evaluator
            or event.request != ctx.saved
            or ctx.saved != ctx.current
            or type(ctx.revision_required) is not bool
            or not isinstance(ctx.history, tuple)
            or latest.score.decision != "PASS"
        ):
            return block
        received = json.loads(payload, object_pairs_hook=_unique)
        if json.dumps(received, sort_keys=True, allow_nan=False) != record(latest):
            return block
        comparison = None
        if revision is not None:
            previous, review = revision
            comparison = review.decide(previous, latest)
            if comparison != "ACCEPT":
                return block
        elif ctx.revision_required or "edit" in ctx.history:
            return block
        outcome = decide((*ctx.history, Attempt(latest.score, comparison)), master=ctx.master)
        edit = outcome.admin_edit
        if edit is not None:
            if revision is None or not isinstance(revision[1].previous.target, StoryboardIdentity):
                return block
            previous_version = revision[1].previous.target.version
            if outcome.automatic_after_admin:
                # Versions may skip numbers. The first automatic edit must compare to
                # the administrator's version, and any later edit to a newer version.
                if outcome.automatic_after_admin == 1 and previous_version != edit.version:
                    return block
                if previous_version < edit.version + outcome.automatic_after_admin - 1:
                    return block
            elif ctx.target.version != edit.version or previous_version != edit.previous_version:
                return block
        if outcome.action in ("PASS", "PRODUCTION_CHECK"):
            return {"action": "PRODUCE", "auto_publish": False}
    except (ValueError, TypeError, AttributeError, RecursionError):
        return block
    return block

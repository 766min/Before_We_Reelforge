"""Replay one candidate's attempts and check a selected evaluation before production."""

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from typing import Any, Literal

from . import persona
from .domain import EvaluationEvent, StoryboardIdentity, _identifier
from .revision import RevisionReview, _bind
from .scoring import StoryboardScore


@dataclass(frozen=True)
class Attempt:
    score: StoryboardScore
    comparison: Literal["ACCEPT", "REJECT", "HOLD"] | None = None
    event: EvaluationEvent | None = None


@dataclass(frozen=True)
class AdminEdit:
    """An authorized new version following a selected candidate."""

    previous_version: int
    version: int


@dataclass(frozen=True)
class Regenerate:
    """Trusted H01 group decision to write fresh content for the same candidate."""

    previous_version: int
    version: int
    group_action: str
    basis: EvaluationEvent | None = None


type Event = (
    Regenerate
    | AdminEdit
    | Literal["rescore"]
    | Attempt
    | Literal["edit", "error", "retry", "hold", "attach", "warn", "source_conflict", "self"]
)


@dataclass(frozen=True)
class Outcome:
    action: str
    valid: int
    edits: int
    version_change: AdminEdit | Regenerate | None = None
    automatic_since_change: int = 0
    eligible_for_reselection: bool = False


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


def _generation_history_matches(events: Sequence[Event]) -> bool:
    """Bind each H01 snapshot to the last assessment and its newly written successor."""
    target: StoryboardIdentity | None = None
    last: persona.PersonaEvent | None = None
    evaluations: set[str] = set()
    requests: set[str] = set()
    content: dict[int, str] = {}
    new_generation = False
    for item in events:
        if isinstance(item, Attempt):
            event = item.event
            if (
                not isinstance(event, persona.PersonaEvent)
                or not isinstance(event.target, StoryboardIdentity)
                or not isinstance(event.request, persona.Request)
                or not isinstance(event.request.request_id, str)
                or not event.request.request_id.strip()
                or event.evaluation_id in evaluations
                or event.request.request_id in requests
                or not isinstance(event.request.content_sha256, str)
                or not re.fullmatch("[0-9a-f]{64}", event.request.content_sha256)
            ):
                return False
            # A new request may change the judging rules, never the stored board.
            board = event.target
            if target is not None:
                if (target.run_id, target.candidate_id, target.version, target.til_version) != (
                    board.run_id,
                    board.candidate_id,
                    board.version,
                    board.til_version,
                ):
                    return False
                # H01 writes fresh content using the current guides. Edits and
                # rescores keep the guides of the board they operate on.
                if not new_generation and (
                    target.persona_version != board.persona_version
                    or target.template_version != board.template_version
                ):
                    return False
            new_generation = False
            digest = event.request.content_sha256
            if content.setdefault(board.version, digest) != digest:
                return False
            evaluations.add(event.evaluation_id)
            requests.add(event.request.request_id)
            target = event.target
            last = event
        elif isinstance(item, Regenerate | AdminEdit):
            if (
                target is None
                or item.previous_version != target.version
                or type(item.version) is not int
                or item.version <= target.version
            ):
                return False
            if isinstance(item, Regenerate) and (
                last is None or item.basis != last or item.version != target.version + 1
            ):
                return False
            new_generation = isinstance(item, Regenerate)
            target = replace(target, version=item.version)
            last = None
        elif item == "edit":
            if target is None:
                return False
            target = replace(target, version=target.version + 1)
            last = None
        elif item == "hold":
            # A bare hold has no evaluation ID to pin for the next H01 decision.
            last = None
    return True


def decide(events: Sequence[Event], *, master: bool) -> Outcome:
    """Replay trusted, chronological events for a single lane, including explicit edits."""
    limit = 3 if master else 2
    change: AdminEdit | Regenerate | None = None
    regenerations = 0
    needs_comparison = False
    automatic_since_change = 0
    exempt = False
    over_limit = False
    terminal_failure: str | None = None
    revision_due = False
    comparison_pending = False
    valid = edits = 0
    action = "EVALUATE"
    if any(isinstance(item, Regenerate) for item in events) and not _generation_history_matches(
        events
    ):
        return Outcome("BLOCK", 0, 0)
    if type(master) is not bool:
        return Outcome("BLOCK", 0, 0)
    for event in events:
        if isinstance(event, AdminEdit | Regenerate):
            if isinstance(event, Regenerate):
                if (
                    master
                    or regenerations >= 2
                    # Another candidate may have resolved this lane’s old wait.
                    or event.group_action != "HUMAN_SELECT"
                    or action not in ("PASS", "EXCLUDE", "HOLD", "EDIT_ON_HOLD")
                ):
                    return Outcome("BLOCK", valid, edits)
            elif action not in ("PASS", "PRODUCTION_CHECK"):
                return Outcome("BLOCK", valid, edits)
            if (
                type(event.previous_version) is not int
                or type(event.version) is not int
                or not 0 < event.previous_version < event.version
                or (
                    change is not None
                    and (
                        event.previous_version < change.version + automatic_since_change
                        if automatic_since_change
                        else event.previous_version != change.version
                    )
                )
            ):
                return Outcome("BLOCK", valid, edits)
            change = event
            automatic_since_change = 0
            needs_comparison = isinstance(change, AdminEdit)
            if isinstance(change, Regenerate):
                regenerations += 1
                comparison_pending = False
                revision_due = False
                terminal_failure = None
            # A trusted H02 edit follows a completed selection. Clear that wait,
            # keeping the existing counts. A fresh H01 generation also retains them.
            over_limit = False
            # A held automatic edit spent the edit but has no score yet.
            # Its replacement fills that slot on the first valid assessment.
            exempt = valid > edits if isinstance(change, Regenerate) else valid > 0
            action = "EVALUATE"
        elif event == "rescore" and action not in ("EVALUATE", "VERIFY_TIL", "RETRY_SAME"):
            # Count each newly issued assessment regardless of the previous verdict.
            # It cannot replace a required edit or reverse a terminal failure.
            comparison_pending = False
            action = "EVALUATE"
        elif action in ("REVISE", "REVISE_MASTER") and event == "edit":
            # The first-score exemption is spent, but the group still waits on this candidate.
            if change is not None:
                automatic_since_change += 1
            needs_comparison = True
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
            action = "EDIT_ON_HOLD" if isinstance(change, AdminEdit) else "HOLD"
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
                action = "EDIT_ON_HOLD" if isinstance(change, AdminEdit) else "HOLD"
                continue
            if exempt:
                exempt = False
            elif valid >= limit:
                over_limit = True
            else:
                valid += 1
            if terminal_failure is not None:
                action = terminal_failure
                continue
            # A pending comparison cannot erase a scored failure or admit another score.
            if (
                not revision_due
                and score.decision == "PASS"
                and (event.comparison == "HOLD" or (needs_comparison and event.comparison is None))
            ):
                comparison_pending = True
                action = "EDIT_ON_HOLD" if isinstance(change, AdminEdit) else "HOLD"
            else:
                action = _action(event, master, valid, revision_due)
            if action in ("EXCLUDE", "HUMAN_REVIEW_REQUIRED"):
                terminal_failure = action
            revision_due = action in ("REVISE", "REVISE_MASTER")
        else:
            return Outcome("BLOCK", valid, edits)
    if over_limit and action not in ("EDIT_ON_HOLD", "VERIFY_TIL", "RETRY_SAME"):
        # Replay the entire history. Only the latest passing result may be selected by H01.
        return Outcome(
            "OVER_LIMIT",
            valid,
            edits,
            change,
            automatic_since_change,
            eligible_for_reselection=action in ("PASS", "PRODUCTION_CHECK"),
        )
    return Outcome(action, valid, edits, change, automatic_since_change)


@dataclass(frozen=True)
class Reselection:
    """Server-verified H01 decision for the current over-limit wait."""

    role: str
    selected_by: str
    basis: str
    event: EvaluationEvent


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
    revision_basis: EvaluationEvent | None = None
    reselection: Reselection | None = None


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


def _edit_source(history: tuple[Event, ...]) -> Attempt | None:
    """Find the assessment that triggered the current edit, even after retries."""
    for index in range(len(history) - 1, 0, -1):
        item = history[index]
        if isinstance(item, Regenerate):
            break
        if item == "edit" or isinstance(item, AdminEdit):
            source = history[index - 1]
            return source if isinstance(source, Attempt) else None
    return None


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
            if not isinstance(ctx.revision_basis, persona.PersonaEvent) or (
                ctx.revision_basis != review.previous
            ):
                return block
            source = _edit_source(ctx.history)
            if (
                source is not None
                and source.event is not None
                and (source.event != review.previous or source.score != previous.score)
            ):
                return block
            comparison = review.decide(previous, latest)
            if comparison != "ACCEPT":
                return block
        elif ctx.revision_required or ctx.revision_basis is not None:
            return block
        outcome = decide(
            (*ctx.history, Attempt(latest.score, comparison, event)), master=ctx.master
        )
        edit = outcome.version_change
        if isinstance(edit, Regenerate) and not outcome.automatic_since_change:
            if ctx.target.version != edit.version or revision is not None:
                return block
        elif edit is not None:
            if revision is None or not isinstance(revision[1].previous.target, StoryboardIdentity):
                return block
            previous_version = revision[1].previous.target.version
            if outcome.automatic_since_change:
                # Versions may skip numbers. The first automatic edit must compare to
                # the new version, and any later edit to a newer version.
                if outcome.automatic_since_change == 1 and previous_version != edit.version:
                    return block
                if previous_version < edit.version + outcome.automatic_since_change - 1:
                    return block
            elif ctx.target.version != edit.version or previous_version != edit.previous_version:
                return block
        choice = ctx.reselection
        if choice is not None:
            if (
                not isinstance(choice, Reselection)
                or choice.role != "ADMIN"
                or choice.basis != "HUMAN_CHOICE"
                or choice.event != event
            ):
                return block
            _identifier(choice.selected_by, "selected_by")
        if outcome.action in ("PASS", "PRODUCTION_CHECK") or (
            outcome.eligible_for_reselection and choice is not None
        ):
            return {"action": "PRODUCE", "auto_publish": False}
    except (ValueError, TypeError, AttributeError, RecursionError):
        return block
    return block

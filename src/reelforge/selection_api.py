"""자동으로 정하지 못한 콘티(H01)를 관리자가 비교해서 고르는 API."""

import logging
from collections.abc import Callable
from typing import Any, Literal, cast

from fastapi import APIRouter

from adapters import storyboards
from adapters.storyboard_bodies import StoryboardMismatch
from common.exceptions import ReelforgeError
from ports.notifier import Notifier
from ports.storyboards import StoredStoryboard

from .auth import Token, current_admin
from .runs import Build
from .state import Result, State
from .storyboard_node import FoundBody
from .storyboard_release import _has_clear_evaluation
from .waiting import Reply, Waiting

logger = logging.getLogger(__name__)

SHOWN = ("request_id", "reason", "held_id", "choices", "override", "can_regenerate", "error")


class SelectionReply(Reply):
    decision: Literal["select", "regenerate", "reevaluate", "discard"]
    selected_id: str | None = None


def _release_reason(
    state: State, row: Result, stored: StoredStoryboard | None, found: FoundBody | None
) -> str | None:
    if stored is None:
        return "UNVERIFIED"
    if stored.release == "BLOCK":
        return "BLOCKED"
    if stored.release == "CLEAR":
        return None
    if stored.status != "STORED" or not stored.drive_file_id or not stored.til_version:
        return "INVALID_RECORD"
    if found is None:
        return "UNVERIFIED"
    if (
        found.file_id != stored.drive_file_id
        or found.storyboard.get("content_sha256") != stored.content_sha256
    ):
        return "RECORD_MISMATCH"
    try:
        latest = storyboards.latest_evaluation(stored.candidate_id, stored.version)
        if latest is None:
            return "UNVERIFIED"
        if latest.evaluation_id != row["evaluation_id"]:
            return "EVALUATION_CHANGED"
        if not _has_clear_evaluation(state, stored, row["evaluation_id"], lambda *_: latest):
            return "EVALUATION_UNVERIFIED"
    except ReelforgeError:
        return "UNVERIFIED"
    return "UNVERIFIED"


def selection_router(
    build: Build, notifier: Notifier, find_body: Callable[[StoredStoryboard], FoundBody | None]
) -> APIRouter:
    """find_body: 저장한 콘티의 원문을 읽기만 하는 StoryboardBodies.find_body."""
    waiting = Waiting("H01", "PENDING_SELECT", SHOWN, build, notifier)
    router = waiting.router("/admin/selections", current_admin)

    def candidate(state: State, key: str, row: Result) -> dict[str, Any]:
        stored = storyboards.read(row["candidate_id"], row["revision"])
        # 그 뒤에 다시 평가했어도 이번에 점수를 낸 평가를 보여 준다
        judged = storyboards.read_evaluation(row["evaluation_id"])
        mismatch = False
        found = None
        board = None
        try:
            found = find_body(stored) if stored else None
            board = found and found.storyboard
        except StoryboardMismatch:
            mismatch = True
        except ReelforgeError as error:  # 한 편을 못 읽어도 나머지는 보여 준다
            logger.warning("콘티를 읽지 못함: %s %s", key, type(error).__name__)
        return {
            "key": key,
            "score": row["score"],
            "release_reason": "RECORD_MISMATCH"
            if mismatch and stored and stored.release == "UNKNOWN"
            else _release_reason(state, row, stored, found),
            "release": stored and stored.release,
            "board": board
            and {
                "speaker_id": board["speaker_id"],
                "title": board["title"],
                "caption": board["caption"],
                "scenes": [
                    {name: scene[name] for name in ("scene_id", "narration", "subtitle", "screen")}
                    for scene in board["scenes"]
                ],
            },
            "findings": [
                {
                    "scene_id": finding["location"]["scene_id"],
                    "description": finding["description"],
                    "suggestion": finding["suggestion"],
                }
                for finding in (judged.findings if judged else [])
            ],
        }

    @router.get("/{run_id}/storyboards")
    def boards(run_id: str, request_id: str, token: Token) -> list[dict[str, Any]]:
        """이번에 비교할 콘티. 고를 수 없는 것도 견줘 볼 수 있게 함께 준다."""
        _, snapshot = waiting.asked(run_id, request_id)
        state = cast(State, snapshot)
        boards = [candidate(state, key, state["results"][key]) for key in state["expected"]]
        waiting.recheck(run_id, request_id, token)
        return boards

    @router.post("/{run_id}")
    def answer(run_id: str, body: SelectionReply, token: Token) -> dict[str, Any]:
        return waiting.answer(run_id, body, token)

    return router

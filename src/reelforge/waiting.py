"""사람의 답을 기다리는 실행을 보여 주고 답을 넘기는 공통 부분.

누가 무엇을 고를 수 있는지는 graph.py가 정한다. 여기서는 로그인한 사람을 채워 넘긴다.
"""

import logging
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Thread
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, HTTPException
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot
from pydantic import BaseModel, Field

from adapters import run_views
from adapters.users import User
from ports.notifier import Notifier

from . import runs
from .auth import Token, current_admin, current_user, logged_in
from .graph import approval_digest, run_status
from .state import HumanAnswer, State

logger = logging.getLogger(__name__)

# 답이 잘못됐으면 바로 끝나고, 영상을 만들면 10분이 넘는다. 이만큼만 기다리고 나머지는 뒤에서 돈다
WAIT_SECONDS = 3


class Reply(BaseModel, extra="forbid"):
    # 화면이 보여 준 요청의 번호. 그사이 내용이 바뀌었으면 받지 않는다
    request_id: str
    decision: str
    feedback: Annotated[str, Field(max_length=2000)] = ""


@dataclass(frozen=True)
class Waiting:
    """한 단계에서 멈춘 실행들.

    shown: 요청에서 화면에 보낼 칸. 서버 안의 파일 위치 같은 값은 넣지 않는다.
    build, notifier: 실행을 시작할 때 runs.start에 넣은 것과 같아야 한다.
    """

    stage: Literal["H01", "H02"]
    status: str
    shown: tuple[str, ...]
    build: runs.Build
    notifier: Notifier

    def router(self, prefix: str, allowed: Callable[..., object]) -> APIRouter:
        """목록과 작업 하나를 보여 주는 API. 답을 받는 API는 부르는 쪽이 더한다."""
        router = APIRouter(prefix=prefix, dependencies=[Depends(allowed)])
        router.get("")(self.everything)
        router.get("/{run_id}")(self.one)
        return router

    def everything(self, token: Token) -> list[dict[str, Any]]:
        found = []
        with run_views.open_to_read() as saver:
            for run_id in run_views.with_status(self.status):
                try:
                    found.append(self._view(saver, run_id))
                except HTTPException:  # 저장된 실행이 없는 기록 하나가 목록을 막지 않게 한다
                    logger.warning("목록에서 뺀 실행: %s", run_id)
        self._authorized(token)
        return found

    def one(self, run_id: str, token: Token) -> dict[str, Any]:
        with run_views.open_to_read() as saver:
            result = self._view(saver, run_id)
        self._authorized(token)
        return result

    def asked(self, run_id: str, request_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """기다리는 요청과 State. 그사이 다른 요청이 됐으면 409다."""
        with run_views.open_to_read() as saver:
            snapshot = self._read(saver, run_id)
        request = self._request(snapshot)
        if not request or request["request_id"] != request_id:
            raise HTTPException(409, "이미 처리했거나 내용이 바뀌었어요. 다시 확인해 주세요.")
        return request, snapshot.values

    def recheck(self, run_id: str, request_id: str, token: Token) -> User:
        """파일을 읽는 동안 요청이나 권한이 바뀌었을 수 있어 쿠키로 다시 조회한다."""
        self.asked(run_id, request_id)
        return self._authorized(token)

    def _authorized(self, token: Token) -> User:
        user = current_user(logged_in(token))
        if self.stage == "H01":
            current_admin(user)
        return user

    def answer(
        self,
        run_id: str,
        body: Reply,
        token: Token,
        *,
        check: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """답을 넣고 지금 상태를 돌려준다. 200이어도 받아들여졌는지는 request로 확인해야 한다.

        같은 request_id가 그대로면 답을 받지 않은 것이고, 이유가 있으면 error에 있다.
        """
        request, before = self.asked(run_id, body.request_id)
        if check:
            check(before)
        user = self.recheck(run_id, body.request_id, token)
        # 보내지 않은 칸은 빼야 그래프가 정해 둔 값을 쓴다
        reply = body.model_dump(exclude_none=True)

        def authorize() -> None:
            # runs.answer가 잠금 안에서 단계와 요청 번호를 대조한 직후 호출한다.
            fresh = self._authorized(token)
            reply.update(reviewer_id=fresh.user_id, role=fresh.role)

        # 데몬이 아니라서 서버를 끄면 외부에 쓰던 단계가 끝날 때까지 기다린다
        work = Thread(target=self._resume, args=(run_id, reply, authorize))
        work.start()
        work.join(WAIT_SECONDS)
        with run_views.open_to_read() as saver:
            found = self._view(saver, run_id)
            after = self._read(saver, run_id).values
        self._authorized(token)
        # 두 사람이 함께 답하면 하나만 들어간다. 버려진 답을 처리하고 있다고 알리면 안 된다
        new = after.get("answers", [])[len(before.get("answers", [])) :]
        mine = new and self._matches(new[0], user, body, request, cast(State, before))
        request = found["request"]
        unchanged = request and request["request_id"] == body.request_id
        if not mine and (new or (not work.is_alive() and (found["working"] or not unchanged))):
            raise HTTPException(409, "다른 사람이 먼저 답해서 이 답은 저장하지 않았어요.")
        return found

    def _matches(
        self,
        saved: HumanAnswer,
        user: User,
        body: Reply,
        request: dict[str, Any],
        before: State,
    ) -> bool:
        # 같은 계정의 두 탭에서 같은 결정을 내려도 고른 대상과 이유는 다를 수 있다.
        if (
            saved["stage"] != self.stage
            or saved["answered_by"] != user.user_id
            or saved["decision"] != body.decision
            or saved["feedback"] != body.feedback
        ):
            return False
        if self.stage == "H01":
            if body.decision == "reevaluate":
                return bool(saved["target"] == request["held_id"])
            return bool(saved["target"] == (getattr(body, "selected_id", None) or ""))
        if body.decision == "approve":
            # H02는 한국 시각 등으로 받은 게시 시각을 UTC 초 단위로 저장한다.
            value = body.model_dump(exclude_none=True).get("publish_at", before["publish_at"])
            if value == "asap":
                # 서버가 정한 승인 기준 시각은 응답을 재전송해도 바뀌지 않는다.
                return saved["target"] == approval_digest(
                    {
                        **before,
                        "publish_at": datetime.fromisoformat(saved["answered_at"])
                        .replace(microsecond=0)
                        .isoformat(),
                        "publish_asap": True,
                    }
                )
            try:
                at = datetime.fromisoformat(value)
                if at.tzinfo is None:
                    return False
                normalized = at.astimezone(UTC).replace(microsecond=0).isoformat()
            except (ValueError, OverflowError):
                return False
            return saved["target"] == approval_digest(
                {**before, "publish_at": normalized, "publish_asap": False}
            )
        return saved["target"] == approval_digest(before)

    def _resume(self, run_id: str, reply: dict[str, object], authorize: Callable[[], None]) -> None:
        try:
            runs.answer(
                run_id, reply, self.build, self.notifier, expected_stage=self.stage, check=authorize
            )
        except HTTPException as error:
            if error.status_code not in (401, 403):
                raise
            logger.info("%s 답변 권한 만료: %s", self.stage, error.status_code)
        except Exception as error:
            # 예외 문구에는 비공개 자료가 섞일 수 있어 종류와 코드 위치만 남긴다
            where = "".join(traceback.format_tb(error.__traceback__))
            kind = type(error).__name__
            logger.error("%s에 답한 뒤 멈춤: %s %s\n%s", self.stage, run_id, kind, where)

    def _read(self, saver: BaseCheckpointSaver[Any], run_id: str) -> StateSnapshot:
        graph = self.build(saver)
        latest = graph.get_state({"configurable": {"thread_id": run_id}})
        # 저장 전의 임시 답이 섞이지 않게 체크포인트 번호를 지정한다 (runs._stopped).
        snapshot = graph.get_state(latest.config) if latest.values else latest
        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(404, "없는 작업이에요.")
        return snapshot

    def _request(self, snapshot: StateSnapshot) -> dict[str, Any] | None:
        request = snapshot.interrupts[0].value if snapshot.interrupts else {}
        return request if request.get("stage") == self.stage else None

    def _view(self, saver: BaseCheckpointSaver[Any], run_id: str) -> dict[str, Any]:
        # 먼저 보면 그사이 끝난 실행을 멈춘 것으로 보여 주지 않는다
        working = run_views.is_working(run_id)
        snapshot = self._read(saver, run_id)
        request = self._request(snapshot)
        return {
            "run_id": run_id,
            "working": working,
            "status": run_status(snapshot),
            "request": request and {name: request[name] for name in self.shown},
        }

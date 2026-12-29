"""팀장이 게시 예약을 취소하거나 시각을 바꾸는 API. 목록은 progress_api가 준다."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Protocol, cast

from fastapi import APIRouter, Depends, HTTPException, Path
from langgraph.types import StateSnapshot
from pydantic import AwareDatetime, BaseModel

from adapters import bookings, videos
from adapters.bookings import Post
from common.exceptions import FatalError, ManualRequiredError
from ports.notifier import Notifier

from . import runs
from .auth import Token, current_admin, recheck_admin
from .contracts.publication import PublicationRequest
from .publication_nodes import _approved_request, _confirmed_booking
from .runs import Build
from .state import State

logger = logging.getLogger(__name__)
# 임시값. 이보다 가까우면 바꾸는 사이에 올라갈 수 있다
SOON = timedelta(minutes=2)

RunId = Annotated[str, Path(pattern=r"^[a-z0-9_-]+$")]
Admin = Annotated[str, Depends(current_admin)]


class Bookings(Protocol):
    def read(self, post_id: str) -> Post | None: ...
    def delete(self, post_id: str) -> bool: ...
    def move(self, post_id: str, due: datetime) -> Post | None: ...


class NewTime(BaseModel, extra="forbid"):
    publish_at: AwareDatetime


def booking_router(build: Build, notifier: Notifier, buffer: Bookings) -> APIRouter:
    router = APIRouter(prefix="/admin/bookings", dependencies=[Depends(current_admin)])

    def change(
        run_id: str, what: str, token: str | None, admin_id: str, act: Callable[..., None]
    ) -> None:
        """실행을 잠근 채 act로 Buffer를 바꾸고, V01을 다시 돌려 원장과 노션에 잇는다."""
        changed = False

        def check(snapshot: StateSnapshot) -> None:
            nonlocal changed
            recheck_admin(token)
            waiting = snapshot.interrupts[0].value if snapshot.interrupts else {}
            if waiting.get("stage") != "V01":
                raise HTTPException(409, "지금은 바꿀 수 있는 예약이 아니에요.")
            state = cast(State, snapshot.values)
            try:
                request, _ = _approved_request(state)
                entry, booking = _confirmed_booking(state, request)
            except (FatalError, ManualRequiredError) as error:
                raise HTTPException(409, str(error)) from None
            if booking.in_progress:
                raise HTTPException(409, "예약이 아직 처리 중이에요. 잠시 뒤 다시 해 주세요.")
            act(request, entry)
            changed = True

        result = "실패"
        try:
            runs.proceed(run_id, build, notifier, check=check)
            result = "완료"
        except runs.RunNotFoundError:
            raise HTTPException(404, "예약을 찾을 수 없어요.") from None
        except Exception as error:
            if not changed:
                raise
            # Buffer는 이미 바뀌었다. 노션 반영이 남았으면 게시 확인이 V01부터 다시 한다
            result = f"완료, 이어 가기 실패 {type(error).__name__}"
        finally:
            logger.info("예약 %s: %s 관리자 %s 결과 %s", what, run_id, admin_id, result)

    def scheduled(entry: videos.Publication) -> Post | None:
        """아직 바꿀 수 있는 예약인지 Buffer에서 다시 본다. 지워졌으면 None이다."""
        assert entry.buffer_post_id  # _confirmed_booking이 확인했다
        if entry.status != "SCHEDULED":
            raise HTTPException(409, "이미 취소했거나 끝난 예약이에요.")
        post = buffer.read(entry.buffer_post_id)
        if post is None:
            return None
        if post.status != "scheduled" or not post.due_at:
            raise HTTPException(409, "이미 올라가고 있거나 올라간 릴스예요.")
        if post.due_at <= datetime.now(UTC) + SOON:
            raise HTTPException(409, "곧 올라갈 릴스라 지금은 바꿀 수 없어요.")
        return post

    @router.post("/{run_id}/cancel", status_code=204)
    def cancel(run_id: RunId, admin_id: Admin, token: Token = None) -> None:
        def act(request: PublicationRequest, entry: videos.Publication) -> None:
            if entry.status == "CANCELLED":  # 원장까지 적고 멈췄다. 이어 가기만 한다
                return
            post, asked = scheduled(entry), bookings.cancelling(run_id)
            if post is None and asked is None:
                raise HTTPException(409, "Buffer에 이 예약이 없어요. Buffer를 직접 확인해 주세요.")
            if post is not None:
                asked = bookings.start(run_id, "CANCEL", admin_id)
                if not buffer.delete(str(entry.buffer_post_id)):
                    raise HTTPException(502, "취소하지 못했어요. 잠시 뒤 다시 눌러 주세요.")
            videos.save_publication(request, "CANCELLED", buffer_post_id=entry.buffer_post_id)
            bookings.done(cast(int, asked))

        change(run_id, "취소", token, admin_id, act)

    @router.post("/{run_id}/time", status_code=204)
    def move(run_id: RunId, body: NewTime, admin_id: Admin, token: Token = None) -> None:
        due = body.publish_at.astimezone(UTC).replace(second=0, microsecond=0)
        if due <= datetime.now(UTC) + SOON:
            raise HTTPException(422, "지금부터 2분이 지난 시각으로 정해 주세요.")

        def act(_: PublicationRequest, entry: videos.Publication) -> None:
            before = scheduled(entry)
            if before is None:
                raise HTTPException(409, "Buffer에 이 예약이 없어요. Buffer를 직접 확인해 주세요.")
            asked = bookings.start(run_id, "MOVE", admin_id, due)
            after = buffer.move(str(entry.buffer_post_id), due)
            if after != Post("scheduled", due, before.content):
                raise HTTPException(
                    502, "시각이 바뀌었는지 확인하지 못했어요. Buffer에서 확인해 주세요."
                )
            bookings.done(asked)

        change(run_id, "시각 변경", token, admin_id, act)

    return router

"""팀장이 게시 예약을 취소하거나 시각을 바꾸고, 거절된 예약을 다시 하는 API."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, Protocol, cast

from fastapi import APIRouter, Depends, HTTPException, Path
from langchain_core.runnables import RunnableConfig
from langgraph.types import StateSnapshot
from pydantic import AwareDatetime, BaseModel

from adapters import bookings, resources, videos
from adapters.bookings import Card, Post
from adapters.checkpoint import open_run
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.notifications import notify
from ports.notifier import Notifier
from ports.publisher import SEND_MARGIN
from ports.records import Key, RecordStore

from . import runs
from .auth import Token, current_admin, recheck_admin
from .contracts.publication import PublicationRequest
from .graph import NOT_APPROVED, approval_digest, run_status
from .notices import ERRORS
from .publication_flow import (
    _CANCELLED_SYNC,
    _SCHEDULED_SYNC,
    PublicationCardNode,
    StoreApprovedVideoNode,
    _empty_published_evidence,
    _page,
    _scheduled_at_matches,
    _write_publication_info,
    _write_publication_status,
)
from .publication_nodes import (
    _approved_request,
    _approved_video,
    _confirmed_booking,
    read_booking,
)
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


class Cards(Protocol):
    def write(
        self,
        card: Card,
        known: list[datetime],
        sync: Literal["PROCESSING", "SYNCED", "FAILED", "UNKNOWN"],
        due: datetime | None = None,
        *,
        same_video: Callable[[dict[str, Any]], None],
    ) -> datetime: ...


class NewTime(BaseModel, extra="forbid"):
    publish_at: AwareDatetime


class Rebook(BaseModel, extra="forbid"):
    # GET에서 받은 지금 승인의 해시. 늦게 온 요청이 새 승인을 덮지 않는다
    request_id: str
    publish_at: AwareDatetime


def _rebookable(snapshot: StateSnapshot) -> tuple[State, PublicationRequest]:
    """Buffer에 게시물이 없는 것이 작업 기록으로 분명한 실행만 다시 예약한다. 아니면 409다.

    빈 검색 결과는 근거로 쓰지 않는다. 보낸 뒤 결과를 모르는 예약은 사람이 확인한다.
    """
    state = cast(State, snapshot.values)
    refused = HTTPException(409, "다시 예약할 수 있는 실패가 아니에요.")
    stopped = snapshot.next == ("B01",) or (
        not snapshot.next and run_status(snapshot) in ("MANUAL_REQUIRED", "COMPENSATED")
    )
    if snapshot.interrupts or not stopped or state.get("publication") in ("PUBLISHED", "CANCELLED"):
        raise refused
    try:
        request, _ = _approved_request(state)
        work, entry = read_booking(state), videos.publication(state["run_id"])
    except (FatalError, ManualRequiredError) as error:
        raise HTTPException(409, str(error)) from None
    if (entry and entry.status == "UNKNOWN") or (
        work and (work.status != "PENDING" or work.external_id or work.in_progress)
    ):
        raise HTTPException(
            409,
            "Buffer에 예약됐는지 확인할 수 없어 다시 예약하지 않아요."
            " Buffer와 인스타그램을 직접 확인해 주세요.",
        )
    if entry and (
        entry.status != "FAILED"
        or entry.approval_digest != request.digest()
        or entry.buffer_post_id
        or entry.published_at
        or entry.permalink
    ):
        raise refused
    return state, request


def _request_id(state: State, request: PublicationRequest) -> str:
    # 승인 해시는 같은 시각으로 다시 승인하면 같아서, 검수 회차까지 대조해야 지난 요청을 가른다
    return f"{request.digest()}:{state.get('review_round', 0)}"


def _synced(kind: str, state: State) -> bool:
    """V01이 노션 카드의 게시 상태까지 바꾸고 확인했는가."""
    key = resources.operation_key("notion", kind, state["video_id"], state["video_version"])
    record = resources.read(key)
    return record is not None and record.status == "DONE"


def booking_router(
    build: Build, notifier: Notifier, buffer: Bookings, cards: Cards, records: RecordStore
) -> APIRouter:
    router = APIRouter(prefix="/admin/bookings", dependencies=[Depends(current_admin)])
    # S02와 V01이 쓰는 카드 검사다. check와 write_guard는 stored를 쓰지 않는다
    approved_card = PublicationCardNode(cast(StoreApprovedVideoNode, None), records)

    def change(
        run_id: str, what: str, token: str | None, admin_id: str, act: Callable[..., None]
    ) -> StateSnapshot | None:
        """실행을 잠근 채 act로 Buffer를 바꾸고, V01을 다시 돌려 원장과 노션에 잇는다.

        Buffer는 바뀌었는데 이어 가지 못하면 None이다. 부르는 쪽이 성공으로 답하면 안 된다.
        """
        changed = False

        def check(snapshot: StateSnapshot) -> None:
            nonlocal changed
            recheck_admin(token)
            waiting = snapshot.interrupts[0].value if snapshot.interrupts else {}
            # 취소를 반영한 V01이 끝났지만 체크포인트를 저장하지 못한 실행. 이어 가기만 하면 된다
            unsaved = not waiting and [task.name for task in snapshot.tasks] == ["V01"]
            refused = HTTPException(409, "지금은 바꿀 수 있는 예약이 아니에요.")
            if waiting.get("stage") != "V01" and not unsaved:
                raise refused
            state = cast(State, snapshot.values)
            try:
                request, _ = _approved_request(state)
                entry, booking = _confirmed_booking(state, request)
            except (FatalError, ManualRequiredError) as error:
                raise HTTPException(409, str(error)) from None
            if booking.in_progress:
                raise HTTPException(409, "예약이 아직 처리 중이에요. 잠시 뒤 다시 해 주세요.")
            if unsaved and entry.status != "CANCELLED":
                raise refused
            act(state, request, entry)
            changed = True

        result = "실패"
        try:
            after = runs.proceed(run_id, build, notifier, check=check)
            result = "완료"
            return after
        except runs.RunNotFoundError:
            raise HTTPException(404, "예약을 찾을 수 없어요.") from None
        except Exception as error:
            if not changed:
                raise
            # Buffer는 이미 바뀌었다. 노션 반영이 남았으면 게시 확인이 V01부터 다시 한다
            result = f"완료, 이어 가기 실패 {type(error).__name__}"
            return None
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

    @router.get("/{run_id}/rebook")
    def rebookable(run_id: RunId) -> dict[str, str]:
        with open_run(run_id) as saver:
            snapshot = build(saver).get_state({"configurable": {"thread_id": run_id}})
        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(404, "실행을 찾을 수 없어요.")
        reason = str(snapshot.values.get("publication_error") or "")
        for task in snapshot.tasks:  # 오류로 멈추면 State에 사유가 없다. 알림과 같은 문구만 쓴다
            if not reason and task.error:
                reason = ERRORS.get(str(task.error).partition("(")[0], "")
        try:
            state, request = _rebookable(snapshot)
        except HTTPException as error:
            return {
                "request_id": "",
                "publish_at": "",
                "blocked": str(error.detail),
                "reason": reason,
            }
        return {
            "request_id": _request_id(state, request),
            "publish_at": request.publish_at,
            "blocked": "",
            "reason": reason,
        }

    def ready_card(state: State, due: datetime | None = None) -> datetime | None:
        """카드가 예약 전 그대로인지 보고 적힌 예약 시각을 돌려준다.

        due가 있으면 예약 준비됨과 새 시각을 적는다. 인정하는 시각은 지금 승인의 것과,
        이번 회차로 다시 예약하다 끊겼을 때 그 전에 확인해 둔 것뿐이다.
        """
        row = approved_card.check(state)
        request, _ = _approved_request(state)
        # 바로 올리기의 publish_at은 승인한 때라 카드에 없다. 카드의 예약 시각은 비어 있다
        known = [None if request.publish_asap else datetime.fromisoformat(request.publish_at)]
        known += videos.rebook_card(state["run_id"], state.get("review_round", 0))
        columns = ("Scheduled At", "date:Scheduled At:start", "date:Scheduled At:end")
        empty = all(row.get(column) in (None, "") for column in columns)
        found = [
            at
            for at in known
            if (empty if at is None else _scheduled_at_matches(row, at.astimezone(UTC).isoformat()))
        ]
        if (
            row.get("Publish Status") not in ("NOT_STARTED", "READY_TO_SCHEDULE", "FAILED")
            or row.get("Buffer Post ID") not in (None, "")
            or not _empty_published_evidence(row)
            or not found
        ):
            raise ManualRequiredError("노션 카드가 예약 전 상태나 승인한 시각과 다릅니다.")
        shown = found[0]
        if due is None:
            return shown
        key: Key = {"Video ID": state["video_id"], "Video Version": state["video_version"]}
        page_id, guard = _page(state["notion_id"]), approved_card.write_guard(row)
        # 실패 상태의 카드는 예약 시각을 고칠 수 없어 상태부터 되돌린다
        _write_publication_status(
            records,
            "Publications",
            key,
            "Publish Status",
            "READY_TO_SCHEDULE",
            page_id=page_id,
            guard=guard,
        )
        _write_publication_info(
            records,
            key,
            {"Scheduled At": due},
            page_id=page_id,
            guard=guard,
            expected_scheduled_at=shown or "empty",
        )
        return shown

    @router.post("/{run_id}/rebook")
    def rebook(run_id: RunId, body: Rebook, admin_id: Admin, token: Token = None) -> dict[str, str]:
        """저장한 영상과 콘티를 그대로 두고, 새 게시 시각의 승인을 남긴 뒤 B01만 다시 돌린다."""
        due = body.publish_at.astimezone(UTC).replace(second=0, microsecond=0)
        if due <= datetime.now(UTC) + SEND_MARGIN:
            raise HTTPException(422, "지금부터 1분이 지난 시각으로 정해 주세요.")
        notice, result = None, "실패"
        try:
            with open_run(run_id) as saver:
                graph = build(saver)
                config: RunnableConfig = {"configurable": {"thread_id": run_id}}
                try:
                    snapshot = runs._saved(graph, config, run_id)
                except runs.RunNotFoundError:
                    raise HTTPException(404, "실행을 찾을 수 없어요.") from None
                recheck_admin(token)
                state, request = _rebookable(snapshot)
                if _request_id(state, request) != body.request_id:
                    raise HTTPException(409, "그사이 바뀌었어요. 다시 진단해 주세요.")
                try:
                    # 승인을 저장하다 끊긴 재예약이면 검수 기록부터 채운다
                    runs._record_review(state)
                    _approved_video(state, *_approved_request(state))
                    shown = ready_card(state)
                    videos.save_rebook_card(run_id, state.get("review_round", 0) + 1, shown)
                    if videos.publication(run_id):
                        videos.retire_publication(request, admin_id)
                    state = approve_again(graph, config, state, due, admin_id)
                    ready_card(state, due)
                    videos.forget_rebook_card(run_id, state["review_round"])
                    after = runs._run(graph, config, None, notifier)
                except ReelforgeError as error:
                    logger.warning("다시 예약하지 못함: %s %s", run_id, type(error).__name__)
                    raise HTTPException(
                        502, "다시 예약하지 못했어요. 실행 복구에서 다시 진단해 주세요."
                    ) from None
                finally:
                    notice = runs._stopped(graph, config, run_id)
            result = run_status(after)
            return {"run_status": result}
        finally:
            logger.info("예약 다시 하기: %s 관리자 %s 결과 %s", run_id, admin_id, result)
            if notice:
                notify(notifier, run_id, notice.alert, notice.details)

    def approve_again(
        graph: runs.Graph, config: RunnableConfig, state: State, due: datetime, admin_id: str
    ) -> State:
        """H02의 승인과 같은 기록을 새 시각으로 남기고 S02 다음(B01)으로 보낸다."""
        publish_at = due.isoformat()
        # 다시 예약은 팀장이 시각을 정하므로 바로 올리기였어도 지정 시각 승인이 된다
        fixed: State = {**state, "publish_at": publish_at, "publish_asap": False}
        digest = approval_digest(fixed)
        now = datetime.now(UTC).isoformat()
        graph.update_state(
            config,
            {
                **NOT_APPROVED,
                "publish_at": publish_at,
                "publish_asap": False,
                "scheduled_at": "",
                "approval_digest": digest,
                "reviewer_id": admin_id,
                "reviewed_at": now,
                "decision": "approve",
                "answers": [
                    {
                        "stage": "H02",
                        "target": digest,
                        "decision": "approve",
                        "answered_by": admin_id,
                        "role": "ADMIN",
                        "answered_at": now,
                        "feedback": "",
                    }
                ],
                "review_round": state.get("review_round", 0) + 1,
                "publication": "",
                "publication_error": "",
                "cleanup_verified": False,
                "scheduled_sync_after": "",
            },
            as_node="S02",
        )
        saved = cast(State, graph.get_state(config).values)
        runs._record_review(saved)
        return saved

    @router.post("/{run_id}/cancel", status_code=204)
    def cancel(run_id: RunId, admin_id: Admin, token: Token = None) -> None:
        card = cast(State, {})

        def act(state: State, request: PublicationRequest, entry: videos.Publication) -> None:
            nonlocal card
            card = state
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

        after = change(run_id, "취소", token, admin_id, act)
        if not _synced(_CANCELLED_SYNC, card):
            raise HTTPException(
                502,
                "Buffer 예약은 취소했지만 노션 카드에는 아직 적지 못했어요."
                " 잠시 뒤에도 노션이 그대로면 실행 복구에서 확인해 주세요.",
            )
        if after is None or after.values.get("publication") != "CANCELLED":
            raise HTTPException(
                502,
                "예약은 취소했지만 실행을 마무리하지 못했어요."
                " 다음 게시 확인 뒤에도 그대로면 실행 복구에서 확인해 주세요.",
            )

    @router.post("/{run_id}/time", status_code=204)
    def move(run_id: RunId, body: NewTime, admin_id: Admin, token: Token = None) -> None:
        due = body.publish_at.astimezone(UTC).replace(second=0, microsecond=0)
        if due <= datetime.now(UTC) + SOON:
            raise HTTPException(422, "지금부터 2분이 지난 시각으로 정해 주세요.")

        unwritten = False  # Buffer는 옮겼는데 노션에 적지 못했다

        def act(state: State, request: PublicationRequest, entry: videos.Publication) -> None:
            nonlocal unwritten
            if request.publish_asap:
                raise HTTPException(409, "바로 올리기는 게시 시각을 바꿀 수 없어요.")
            before = scheduled(entry)
            if before is None:
                raise HTTPException(409, "Buffer에 이 예약이 없어요. Buffer를 직접 확인해 주세요.")
            # 카드가 SCHEDULED가 되기 전에는 V01이 노션 시각을 승인한 시각과 대조한다
            if not _synced(_SCHEDULED_SYNC, state):
                raise HTTPException(409, "노션에 예약을 아직 적고 있어요. 잠시 뒤 다시 해 주세요.")
            post_id = str(entry.buffer_post_id)
            card = Card(
                {"Video ID": state["video_id"], "Video Version": state["video_version"]},
                state["notion_id"],
                post_id,
            )
            known = [datetime.fromisoformat(request.publish_at), *bookings.moves(run_id)]

            def note(sync: Literal["SYNCED", "FAILED", "UNKNOWN"]) -> None:
                """적지 못해도 카드는 PROCESSING으로 남아 맞는 것처럼 보이지 않는다."""
                try:
                    cards.write(card, [*known, due], sync, same_video=same_video)
                except ReelforgeError as error:
                    logger.warning("노션 동기화 상태를 남기지 못함: %s %s", run_id, error)

            try:
                same_video = approved_card.write_guard(approved_card.check(state)).validate
                shown = cards.write(card, known, "PROCESSING", same_video=same_video)
                shown = shown.replace(second=0, microsecond=0)
            except RetryableError:
                raise HTTPException(
                    503, "노션에 연결하지 못해 시각을 바꾸지 않았어요. 잠시 뒤 다시 해 주세요."
                ) from None
            except (FatalError, ManualRequiredError) as error:
                raise HTTPException(409, f"시각을 바꾸지 않았어요. {error}") from None

            asked = bookings.start(run_id, "MOVE", admin_id, due)
            after = None
            try:
                after = buffer.move(post_id, due)
            finally:
                moved = after == Post("scheduled", due, before.content)
                if not moved:
                    assert before.due_at  # scheduled가 확인했다
                    same = shown == before.due_at.replace(second=0, microsecond=0)
                    note("SYNCED" if after == before and same else "UNKNOWN")
            if not moved:
                raise HTTPException(
                    502, "시각이 바뀌었는지 확인하지 못했어요. Buffer에서 확인해 주세요."
                )
            bookings.done(asked)
            try:
                cards.write(card, [*known, due], "SYNCED", due, same_video=same_video)
            except ReelforgeError as error:
                logger.warning("옮긴 시각을 노션에 적지 못함: %s %s", run_id, error)
                unwritten = True
                note("UNKNOWN" if isinstance(error, ManualRequiredError) else "FAILED")

        waiting = change(run_id, "시각 변경", token, admin_id, act)
        if unwritten:
            raise HTTPException(
                502,
                "Buffer 시각은 바꿨지만 노션 카드에는 적지 못했어요."
                " 같은 시각으로 한 번 더 바꾸면 노션에 다시 적어요.",
            )
        if waiting is None or not waiting.interrupts:
            raise HTTPException(
                502, "시각은 바꿨지만 게시 확인을 이어 가지 못했어요. 실행 복구에서 확인해 주세요."
            )

    return router

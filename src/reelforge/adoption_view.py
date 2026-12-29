"""관리자가 답할 TIL 채택 요청(H00)의 목록과 본문을 읽는 API. 답을 받는 API는 따로 있다."""

import logging
from collections.abc import Callable
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, HTTPException, Path
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot

from adapters import documents, run_views, til_evaluations, uploads
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError

from .adoption_ids import request_id
from .adoption_node import Evidence, _blocked, _order, _ref, basis_sha256
from .auth import Token, current_admin, current_user, logged_in
from .contracts.documents import DocumentRef
from .raw_topic import _shareable
from .refine_node import RECORDS, RawTopic, read_sources
from .runs import Build
from .state import State

logger = logging.getLogger(__name__)

RunId = Annotated[str, Path(pattern=r"^[a-z0-9_-]+$")]


def adoption_view_router(
    build: Build,
    read: Callable[[str, DocumentRef], Evidence | None],
    load: Callable[[State], RawTopic],
) -> APIRouter:
    """build, read, load는 실행에 쓰는 것과 같아야 한다. 다르면 요청 번호가 맞지 않아 막힌다.

    read: AdoptionNode에 넣은 것. 부를 때마다 지금의 근거를 새로 읽는다.
    """
    router = APIRouter(prefix="/admin/til-adoptions", dependencies=[Depends(current_admin)])

    def saved(saver: BaseCheckpointSaver[Any], run_id: str) -> StateSnapshot:
        graph = build(saver)
        latest = graph.get_state({"configurable": {"thread_id": run_id}})
        # 저장 전의 임시 답이 섞이지 않게 체크포인트 번호를 지정한다 (runs._stopped)
        return graph.get_state(latest.config) if latest.values else latest

    def admin(token: str | None) -> str:
        return current_admin(current_user(logged_in(token)))

    @router.get("")
    def everything(token: Token = None) -> list[dict[str, str]]:
        found = []
        with run_views.open_to_read() as saver:
            # shortcut: 다른 이유로 멈춘 HELD도 모두 열어 본다. 목록이 느려지면 단계를 DB에서 거른다
            for run_id in run_views.with_status("HELD"):
                request = _request(saved(saver, run_id))
                if request and not run_views.is_working(run_id):
                    shown = ("request_id", "reason", "normalized_ref")
                    found.append({"run_id": run_id, **{name: request[name] for name in shown}})
        # 훑는 사이에 로그아웃했거나 권한이 바뀌었으면 막는다
        admin(token)
        return found

    def waiting(run_id: str) -> tuple[dict[str, Any], State]:
        """지금 H00에서 기다리는 요청과 그 실행의 상태."""
        with run_views.open_to_read() as saver:
            snapshot = saved(saver, run_id)
        if snapshot.values.get("run_id") != run_id:
            raise HTTPException(404, "실행을 찾을 수 없습니다.")
        request = _request(snapshot)
        if not request:
            raise HTTPException(409, "지금 기다리는 요청이 아닙니다.")
        return request, cast(State, snapshot.values)

    def checked(run_id: str) -> tuple[str, State, Evidence]:
        """기다리는 요청과 지금의 근거. 물을 때와 하나라도 다르면 오류를 낸다."""
        request, s = waiting(run_id)
        ref = _ref(request["normalized_ref"])
        evidence = read(run_id, ref)
        if (
            evidence is None
            or _blocked(run_id, ref, evidence)
            or request["request_id"]
            != request_id(
                run_id=run_id,
                normalized_ref=ref.key,
                evaluation_id=evidence.assessment.record.event.evaluation_id,
                sha256=evidence.current.sha256,
                basis_sha256=basis_sha256(evidence),
                review_round=s.get("review_round", 0),
            )
        ):
            raise ManualRequiredError("관리자에게 물은 뒤 근거가 바뀌었습니다.")
        return request["request_id"], s, evidence

    def originals(s: State, evidence: Evidence) -> list[dict[str, str]]:
        """이 실행의 원문 전부. 공유 허용은 채택 근거와 load가 각각 확인한다."""
        sources = read_sources(load, s).sources
        shown = sorted((raw.source for raw in sources), key=_order)
        if shown != sorted((row.source for row in evidence.sources), key=_order):
            raise ManualRequiredError("채택할 때 확인하는 원문과 다릅니다.")
        return [
            {"name": f"{raw.ref.source_id}@{raw.ref.revision}", "text": raw.body} for raw in sources
        ]

    def now(run_id: str, token: str | None) -> tuple[object, ...]:
        """파일을 읽지 않고 DB만 보는 지금의 요청, 원문, 평가, 관리자."""
        request, s = waiting(run_id)
        sources = [
            _shareable(ref, s["topic_id"], uploads.find, uploads.latest_for_source)
            for ref in s["source_refs"]
        ]
        # 2판부터는 바로 앞 판과 그 평가도 채택 근거다
        ref = _ref(request["normalized_ref"])
        previous = documents.previous_stored(ref.document_id, ref.version)
        refs = [ref]
        if previous:
            refs.append(DocumentRef(document_id=ref.document_id, version=previous.version))
        with connect() as conn:
            evaluations = [til_evaluations.latest(conn, each) for each in refs]
        return request["request_id"], sources, previous, evaluations, admin(token)

    @router.get("/{run_id}/texts")
    def texts(run_id: RunId, token: Token = None) -> dict[str, Any]:
        """원문 전부와 정제본. 요청 번호는 주소 대신 답에 넣어 접속 기록에 남지 않게 한다."""
        try:
            before = now(run_id, token)
            asked, s, evidence = checked(run_id)
            found = originals(s, evidence)
            # Drive에서 읽는 사이에 공유가 금지되거나 다른 사람이 답했을 수 있다
            if checked(run_id)[0] != asked:
                raise ManualRequiredError("본문을 읽는 사이에 요청이 바뀌었습니다.")
            # 두 번 이어 읽어도 처음과 같아야 파일을 다 읽은 뒤에 모두 함께 유효했던 순간이 있다.
            # 이 마지막 조회 뒤 응답을 보내기까지의 변경은 막지 못한다
            if not before == now(run_id, token) == now(run_id, token):
                raise ManualRequiredError("본문을 읽는 사이에 원문이나 요청이 바뀌었습니다.")
        except (FatalError, ManualRequiredError) as error:
            logger.warning("TIL 본문을 보내지 않음: %s %s", run_id, type(error).__name__)
            detail = "물어본 뒤 원문이나 정제본, 공유 결정이 바뀌어 본문을 보여 줄 수 없어요."
            raise HTTPException(409, detail) from None
        # 머리말과 시스템 기록에는 내부 번호가 있다. 두 부분이 있는 것은 read가 확인했다
        body = evidence.assessment.markdown.split("---\n", 2)[2].split(f"\n\n{RECORDS}\n\n")[0]
        return {"request_id": asked, "originals": found, "refined": body.strip()}

    return router


def _request(snapshot: StateSnapshot) -> dict[str, Any] | None:
    request = snapshot.interrupts[0].value if snapshot.interrupts else {}
    return request if request.get("stage") == "H00" else None

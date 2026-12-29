"""그래프 실행과 관련된 관리자 라우터·스케줄러를 웹 서버에 조립한다."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from fastapi import APIRouter, FastAPI

from ports.files import FileStore
from ports.notifier import Notifier

from .adoption_api import adoption_router
from .adoption_node import Evidence
from .adoption_view import adoption_view_router
from .confirm_api import confirm_router, drive_video_sha256
from .contracts.documents import DocumentRef
from .publication_schedule import publication_schedule_router
from .refine_node import RawTopic
from .runs import Build
from .server import create_app
from .state import State


@dataclass(frozen=True)
class GraphAppConfig:
    """그래프 기반 웹 앱을 조립하는 데 필요한 의존성과 설정."""

    files: FileStore
    build: Build
    notifier: Notifier
    scheduled_run: Callable[[], object] | None = None
    adoption_view: (
        tuple[
            Callable[[str, DocumentRef], Evidence | None],
            Callable[[State], RawTopic],
        ]
        | None
    ) = None
    read_drive_sha256: Callable[[str], str] | None = drive_video_sha256
    confirm_cleanup: Callable[[State], None] | None = None
    publication_check_interval: int = 60
    extra_routers: Sequence[APIRouter] = ()


def build_graph_routers(config: GraphAppConfig) -> tuple[APIRouter, ...]:
    """CONFIRM, 게시 확인 스케줄러, (선택) TIL 채택 보기·답변과 추가 라우터를 묶어 돌려준다."""
    routers: list[APIRouter] = [
        confirm_router(
            config.build,
            config.notifier,
            read_drive_sha256=config.read_drive_sha256,
            confirm_cleanup=config.confirm_cleanup,
        ),
        publication_schedule_router(
            config.build,
            config.notifier,
            interval_seconds=config.publication_check_interval,
        ),
    ]
    if config.adoption_view is not None:
        read, load = config.adoption_view
        routers.append(adoption_view_router(config.build, read, load))
        routers.append(adoption_router(config.build, config.notifier))
    routers.extend(config.extra_routers)
    return tuple(routers)


def create_graph_app(config: GraphAppConfig) -> FastAPI:
    """웹 앱 기본 라우터에 그래프 관련 라우터와 스케줄러를 함께 붙여 FastAPI 앱을 만든다."""
    return create_app(
        files=config.files,
        scheduled_run=config.scheduled_run,
        extra_routers=build_graph_routers(config),
    )

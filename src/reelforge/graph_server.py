"""환경 변수의 설정으로 A01~F01 그래프, 스케줄러, 답을 받는 API를 한 앱에 켠다."""

import json
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from pathlib import Path

from fastapi import FastAPI

from adapters import learning_topics, videos
from adapters.bookings import BookingCards, BufferBookings
from adapters.drive import DriveFiles
from adapters.elevenlabs import _VOICES
from adapters.llm import LangChainGenerator
from adapters.notion import DATA_SOURCES
from adapters.slack import SlackNotifier
from adapters.storyboard_bodies import StoryboardBodies
from adapters.tracing import TraceApproval
from common.config import langfuse_base_url, optional, require
from common.exceptions import FatalError

from .booking_api import booking_router
from .notices import PublishedPost, SharingCheck
from .pipeline import _evidence, production_build, services_from_env
from .publication_flow import _reviewed
from .recovery_api import recovery_router
from .recovery_wiring import PrivateVideoStorage
from .review_api import review_router
from .runs import NoticeBuild
from .selection_api import selection_router
from .server_wiring import GraphAppConfig, create_graph_app
from .state import State
from .storyboard_evaluator import confirm_current_til_sharing
from .storyboard_node import AdoptedTil
from .til_pipeline import build_til_nodes_from_env, model_from_env
from .til_reader import TilReader
from .topic_discovery import TopicDiscoveryRunner

PROMPT_LABEL = "REELFORGE_PROMPT_LABEL"
CLEANUP_ENABLED = "REELFORGE_VIDEO_CLEANUP_ENABLED"
# 결과가 달라지는 설정. config_rev를 이 값으로 만들므로 비밀값을 넣지 않는다
SETTINGS = (
    *("LLM_PROVIDER", "LLM_MODEL_TERA", "LLM_MODEL_SOL", "LLM_PROJECT_ID"),
    *("TTS_WORKSPACE", "TTS_MODEL_ID", *_VOICES.values()),
    "APPROVED_DESTINATIONS",
    *("DRIVE_ROOT_FOLDER_ID", "DRIVE_TIL_RAW_FOLDER_ID"),
    *("DRIVE_TIL_DRAFTS_FOLDER_ID", "DRIVE_STORYBOARDS_FOLDER_ID"),
    *DATA_SOURCES,
    *("BUFFER_ORGANIZATION_ID", "BUFFER_CHANNEL_ID"),
    "REELFORGE_DATA_DIR",
)
# 접속에만 쓰는 값. 키를 바꿔도 기다리던 실행을 잇도록 config_rev에 넣지 않는다
ACCESS = ("DATABASE_URL", "LLM_API_KEY", "TTS_API_KEY", "BUFFER_API_KEY", "DRIVE_TOKEN_PATH")
LANGFUSE = ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_BASE_URL")


def graph_app_from_env(*, trace_approval: TraceApproval | None = None) -> FastAPI:
    """설정이 빠졌거나 허용하지 않은 곳으로 보내게 돼 있으면 외부를 부르기 전에 멈춘다."""
    needed = SETTINGS + ACCESS + (LANGFUSE if optional(PROMPT_LABEL, "") else ())
    if missing := [name for name in needed if not optional(name, "").strip()]:
        raise FatalError(f".env에 값이 없습니다: {', '.join(missing)}")

    cleanup_enabled = _video_cleanup_enabled()
    settings = {name: optional(name, "") for name in (*SETTINGS, PROMPT_LABEL)}
    if cleanup_enabled:
        settings[CLEANUP_ENABLED] = "true"
    if settings[PROMPT_LABEL]:
        # 라벨이 같아도 저장소가 다르면 다른 프롬프트다. prompts.py가 출처를 가리는 두 값과 같다
        settings["LANGFUSE_BASE_URL"] = langfuse_base_url().rstrip("/")
        settings["LANGFUSE_PUBLIC_KEY"] = require("LANGFUSE_PUBLIC_KEY")
    config_rev = sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:16]
    project = require("LLM_PROJECT_ID")
    folder = Path(require("REELFORGE_DATA_DIR")).resolve()
    files, notifier = DriveFiles(), SlackNotifier()
    make_llm = partial(LangChainGenerator, trace_approval=trace_approval)

    til = build_til_nodes_from_env(
        files=files,
        drafts_folder_id=require("DRIVE_TIL_DRAFTS_FOLDER_ID"),
        runtime_folder=folder / "til",
        category=lambda topic_id: learning_topics.find(topic_id).category,
        author_project=project,
        evaluator_project=project,
        approved_destinations=_approved_destinations(),
        make_llm=make_llm,
    )
    storyboards_folder_id = require("DRIVE_STORYBOARDS_FOLDER_ID")
    services = services_from_env(voice_project=require("TTS_WORKSPACE"))
    video_folder = (folder / "videos").resolve()
    storage = PrivateVideoStorage(video_folder, cleanup_enabled=cleanup_enabled)
    build = production_build(
        til,
        config_rev=config_rev,
        services=services,
        # 배정안은 둘 다 SOL이지만 같은 모델로는 평가할 수 없다. P01처럼 쓰는 쪽을 TERA로 둔다
        writer=model_from_env("TERA", project=project, make_llm=make_llm),
        evaluator=model_from_env("SOL", project=project, make_llm=make_llm),
        storyboards_folder_id=storyboards_folder_id,
        storyboard_folder=folder / "storyboards",
        video_folder=video_folder,
        cleanup_enabled=cleanup_enabled,
    )
    build = NoticeBuild(build, PublicationSharing(TilReader(_evidence(til), files)))
    find_body = StoryboardBodies(files, storyboards_folder_id).find_body
    return create_graph_app(
        GraphAppConfig(
            files=files,
            build=build,
            notifier=notifier,
            scheduled_run=TopicDiscoveryRunner(build, notifier, config_rev),
            adoption_view=(_evidence(til), til.load),
            confirm_cleanup=storage.confirm_cleanup,
            extra_routers=(
                selection_router(build, notifier, find_body),
                review_router(build, notifier),
                booking_router(build, notifier, BufferBookings(), BookingCards(), services.records),
                recovery_router(
                    build, notifier, publisher=services.publisher, records=services.records
                ),
            ),
        )
    )


def _video_cleanup_enabled() -> bool:
    """REELFORGE_VIDEO_CLEANUP_ENABLED가 true일 때만 C01 서버 영상 정리를 허용한다."""
    value = optional(CLEANUP_ENABLED, "false")
    if value not in ("true", "false"):
        raise FatalError("REELFORGE_VIDEO_CLEANUP_ENABLED에는 true나 false를 적으세요.")
    return value == "true"


def _approved_destinations() -> frozenset[tuple[str, str]]:
    """사람이 적은 "서비스/프로젝트" 목록. 모델 설정에서 만들어 채우지 않는다."""
    pairs = [
        pair.strip().partition("/")[::2] for pair in require("APPROVED_DESTINATIONS").split(",")
    ]
    if not all(service and project for service, project in pairs):
        raise FatalError("APPROVED_DESTINATIONS는 서비스/프로젝트를 쉼표로 나눠 적어야 합니다.")
    return frozenset(pairs)


class PublicationSharing:
    """공개 조회는 동일 게시물의 현재 공개 상태를 확인한 경우에만 그 식별값을 반환한다."""

    def __init__(
        self,
        read_til: Callable[[State], AdoptedTil],
        public_post: Callable[[PublishedPost], PublishedPost | None] | None = None,
    ) -> None:
        self.read_til = read_til
        self.public_post = public_post

    def __call__(self, state: State, post: PublishedPost) -> SharingCheck | None:
        # Buffer의 sent와 externalLink만으로는 계정 공개 여부를 판단할 수 없다.
        if self.public_post is None:
            return None
        _reviewed(state)
        record = videos.publication(post.run_id)
        if (
            record is None
            or record.status != "PUBLISHED"
            or (record.run_id, record.approval_digest, record.buffer_post_id, record.permalink)
            != (post.run_id, post.approval_digest, post.buffer_post_id, post.permalink)
        ):
            return None
        if self.public_post(post) != post:
            return None
        til = self.read_til(state)
        if til.sha256 != state["til_sha256"] or not confirm_current_til_sharing(state, til):
            return None
        return SharingCheck(post, True, True)

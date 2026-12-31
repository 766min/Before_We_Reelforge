"""실제 단계를 실행 그래프로 조립한다. 정제와 채택까지만, 또는 게시 기록(F01)까지 잇는다."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, NoReturn
from uuid import UUID

from langgraph.checkpoint.base import BaseCheckpointSaver

from adapters import notion, original_comparisons, storyboards
from adapters.approved_video import ApprovedVideos
from adapters.buffer import BufferPublisher
from adapters.db import connect
from adapters.elevenlabs import ElevenLabs, speaker_voices
from adapters.media_tracing import MediaTraceApproval, media_observer
from adapters.persona_records import check_personas
from adapters.storyboard_bodies import StoryboardBodies
from adapters.storyboard_records import StoryboardRecords
from adapters.video import MediaObserver
from common.config import require
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.notifier import Notifier
from ports.prompt import Prompt
from ports.publisher import Publisher
from ports.records import RecordStore
from ports.speech import SpeechMaker
from ports.storyboards import StoredStoryboard
from storyboard.generate import PERSONAS

from . import til_documents
from .adoption_evidence import AdoptionEvidenceReader
from .adoption_node import AdoptionNode, _blocked, _ref
from .contracts.adoption import AdoptionSource, OriginalComparison
from .contracts.documents import StoredTil
from .evaluation.versions import STORYBOARD_RUBRIC_VERSION, STORYBOARD_SELECTION_POLICY_VERSION
from .graph import NODES, Node, Update, build_graph
from .intake_node import IntakeNode
from .original_comparison import Result
from .original_judge import OriginalJudge
from .prompts import PinnedPilotPrompt
from .publication_flow import ApprovedVideoStore, build_publication_nodes
from .recovery_nodes import CleanupRunVideoNode, RecoverPublicationNode
from .recovery_wiring import PrivateVideoStorage
from .runs import Build, Graph
from .state import State
from .storyboard_evaluator import StoryboardEvaluator, confirm_current_til_sharing
from .storyboard_node import MASTER, AdoptedTil, FoundBody, MaySend, StoryboardNode
from .storyboard_preflight import StoryboardPreflight
from .storyboard_release import wrap_evaluator
from .storyboard_selection import StoryboardSelection
from .til_pipeline import ModelBinding, TilNodes, _require_token
from .til_reader import TilReader
from .til_runner import TilBatchRunner, TopicBatch, lookup_recorded_run, resume_recorded_run
from .video_node import video_nodes
from .voice_node import VoiceNode
from .voice_preflight import VoicePreflight, _board_sharing_ok


@dataclass(frozen=True)
class Services:
    """제작과 게시에 쓰는 외부 서비스. 실제 실행에서는 services_from_env로 만든다.

    voice_destination: speech가 실제로 보내는 (서비스, 프로젝트). 허용 목록과 이 값을 대조한다.
    """

    records: RecordStore
    storage: ApprovedVideoStore
    publisher: Publisher
    speech: SpeechMaker
    voices: Mapping[str, str]
    voice_destination: tuple[str, str]


def services_from_env(*, voice_project: str) -> Services:
    """실제 서비스를 만든다. 나중 단계에서 쓰는 설정도 시작하기 전에 모두 확인한다.

    voice_project: TTS_API_KEY가 속한 작업 공간의 이름. 키로는 알 수 없어 사람이 적는다.
    """
    for name in (
        *("DRIVE_TOKEN_PATH", *notion.DATA_SOURCES),
        *("BUFFER_API_KEY", "BUFFER_ORGANIZATION_ID", "BUFFER_CHANNEL_ID"),
    ):
        require(name)
    return Services(
        records=notion.NotionRecords(),
        storage=ApprovedVideos(require("DRIVE_ROOT_FOLDER_ID")),
        publisher=BufferPublisher(),
        speech=ElevenLabs(),
        voices=speaker_voices(),
        # 주소가 코드에 고정돼 있어 서비스 이름은 바뀌지 않는다
        voice_destination=("elevenlabs", voice_project),
    )


def _read_comparison(
    first: StoredTil, sources: tuple[AdoptionSource, ...]
) -> OriginalComparison | None:
    with connect() as conn:
        return original_comparisons.latest(conn, first, sources)


def _save_comparison(run_id: str, result: Result, evaluator: str) -> None:
    saving = False
    try:
        with connect() as conn:
            original_comparisons.save(conn, run_id=run_id, result=result, evaluator=evaluator)
            saving = True
    except ManualRequiredError:
        # 저장 직전 커밋 결과가 불분명한 경우만 재시도해 이미 저장된 행을 재사용한다
        if saving:
            raise RetryableError("원문 비교 기록이 저장됐는지 알 수 없습니다.") from None
        raise


def til_build(til: TilNodes, *, config_rev: str, compare_originals: bool = True) -> Build:
    """runs의 start, answer, proceed에 넣는 build. 채택한 뒤 P04에서 멈춘다.

    config_rev: til을 만든 설정의 버전. runs가 다른 설정으로 시작한 실행을 막는다.
    compare_originals: P02가 READY를 돌려준 뒤 원문 비교를 실행하고 저장한다.
    """
    # P04에서 멈춰 쓰이지 않는다. 설정이 없는 StoryboardSelection은 모두 막는다
    return _build(
        til,
        _evidence(til, compare_originals=compare_originals),
        StoryboardSelection(),
        {},
        config_rev=config_rev,
        compare_originals=compare_originals,
    )


def production_build(
    til: TilNodes,
    *,
    config_rev: str,
    services: Services,
    writer: ModelBinding,
    evaluator: ModelBinding,
    may_send: MaySend | None = None,
    load_prompt: Callable[[State], Prompt] | None = None,
    storyboards_folder_id: str,
    storyboard_folder: Path,
    video_folder: Path,
    compare_originals: bool = False,
    cleanup_enabled: bool = False,
    media_trace_approval: MediaTraceApproval | None = None,
    media_trace_id: Callable[[], UUID | None] | None = None,
) -> Build:
    """til_build에 콘티, 제작, 게시·복구(P04부터 F01·X01·C01까지)를 더 잇는다.

    server.py 연결(H01·H02·CONFIRM API, V01 스케줄),
    Personas 행 사전 등록은 밖에서 채워야 한다.

    빠지거나 허용되지 않은 설정은 여기서 막아 외부를 한 번도 부르지 않는다.

    config_rev: til_build와 같다. 아래 설정이나 프롬프트 라벨을 바꿀 때도 함께 바꾼다.
    compare_originals: #99의 기준을 확인한 환경에서만 원문 비교와 자동 채택을 켠다.
    writer: P04와 P05의 AI. 보낼 곳이 P01·P02와 같은 허용 목록에 있어야 한다.
    evaluator: E01의 AI. writer와 다른 모델이어야 하고 보낼 곳도 같은 허용 목록에 있어야 한다.
    may_send: 생략하면 허용 목록·TIL 공유·입력 필드·민감 정보를 매번 검사하는
        StoryboardPreflight를 쓴다.
    load_prompt: 생략하면 실행 ID별로 프롬프트 참조를 storyboard_folder에 고정하는
        PinnedPilotPrompt를 쓴다.
    storyboards_folder_id: 콘티 JSON과 Markdown을 모으는 Drive 폴더.
    storyboard_folder: AI가 쓴 콘티와 고정한 프롬프트 참조를 남기는 서버 폴더.
        본인만 열 수 있어야 한다.
    video_folder: 음성과 승인 전 영상을 두는 서버 폴더(/app/videos).
    cleanup_enabled: True일 때만 C01의 전용 서버 영상 삭제를 허용한다. 기본값은 False다.
    media_trace_approval: 음성과 영상 관측의 별도 전송 승인. 없으면 로컬에서만 측정한다.
    media_trace_id: 현재 제작 실행의 외부 전용 ID를 읽는 함수. 넣었는데 ID가 없으면 보내지 않는다.
    """
    for label, value in (
        ("설정 버전", config_rev),
        ("콘티 Drive 폴더 ID", storyboards_folder_id),
    ):
        _require_token(value, label)
    destinations = til.preflight.destinations
    if (
        not {
            (writer.service, writer.project),
            (evaluator.service, evaluator.project),
            services.voice_destination,
        }
        <= destinations
    ):
        raise FatalError("승인되지 않은 외부 AI나 음성 전송 대상입니다.")
    if writer.model_name.casefold() == evaluator.model_name.casefold():
        raise FatalError("콘티를 쓰는 AI와 평가하는 AI는 달라야 합니다.")
    if silent := sorted(name for name in PERSONAS if not services.voices.get(name)):
        raise FatalError(f"음성을 정하지 않은 화자입니다: {', '.join(silent)}")

    evidence = _evidence(til, compare_originals=compare_originals)
    read_til = TilReader(evidence, til.load.files)
    confirm_sharing = partial(
        confirm_current_til_sharing, allow_decider=til.preflight.allow_decider
    )

    def load_til(s: State) -> AdoptedTil:
        found = read_til(s)
        # 파일을 읽는 사이에 공유나 채택이 철회됐을 수 있어 DB만 한 번 더 본다
        if confirm_sharing(s, found) is not True:
            raise ManualRequiredError(
                f"정제본을 읽는 동안 공유나 채택이 바뀌었습니다: {found.ref.key}"
            )
        return found

    def til_ok(s: State, til_version: str) -> bool:
        try:
            found = load_til(s)
        except ManualRequiredError:  # 채택한 뒤 공유나 결정, 파일이 바뀌었다
            return False
        return (found.ref.key, found.sha256) == (til_version, s["til_sha256"])

    selection = StoryboardSelection(
        check_til=til_ok,
        expected_rubric=STORYBOARD_RUBRIC_VERSION,
        expected_policy=STORYBOARD_SELECTION_POLICY_VERSION,
    )
    bodies = StoryboardBodies(til.load.files, storyboards_folder_id)
    records = StoryboardRecords(bodies, services.records)

    def find_recorded(row: StoredStoryboard) -> FoundBody | None:
        found = bodies.settle_body(row)
        if found:
            # DB에는 JSON만 저장해도 STORED로 남는다. Markdown과 Notion 행까지 마쳤는지 본다
            records.save(found.storyboard, stored=row)
        return found

    board_preflight: StoryboardPreflight | None = None
    if may_send is None:
        board_preflight = StoryboardPreflight(
            destinations, service=writer.service, project=writer.project
        )
        initial_may_send: MaySend = board_preflight
    else:
        initial_may_send = may_send
    prompt_loader = PinnedPilotPrompt(storyboard_folder) if load_prompt is None else load_prompt
    p04 = StoryboardNode(
        speakers=tuple(name for name in PERSONAS if name not in MASTER),
        load_til=load_til,
        store=storyboards,
        folder=storyboard_folder,
        save_body=lambda storyboard: records.save(storyboard).json_file_id,
        find_body=find_recorded,
        load_prompt=prompt_loader,
        llm=writer.llm,
        may_send=initial_may_send,
    )
    p05 = replace(p04, speakers=MASTER)

    def run_board(node: StoryboardNode, s: State) -> Update:
        # 채택·공유 검증이 실패하면 Documents를 등록하거나 AI를 부르기 전에 멈춘다
        found = load_til(s)
        # 저장할 때에야 알면 콘티를 쓰는 AI 비용이 먼저 든다. 문구는 저장할 때와 같아 복구도 같다
        for persona in check_personas(services.records, node.speakers):
            if not persona.hash_matches:  # 행이 없어도 거짓이다
                raise FatalError(
                    "Personas에서 정확한 페르소나 판본을 찾지 못했습니다: "
                    f"{persona.speaker_id}@{persona.version}"
                )
        til_documents.register(
            til.load.files,
            services.records,
            found.ref,
            found.sha256,
            run_id=s["run_id"],
            allow_decider=til.preflight.allow_decider,
        )
        if board_preflight is not None:
            # 콘티 전송 검사는 State를 받지 않아, 이 실행이 채택한 TIL을 보게 여기서 묶는다
            may_send = replace(
                board_preflight,
                check_til=partial(til_ok, s),
                read_til=lambda _: load_til(s),
                find_body=bodies.settle_body,
            )
            node = replace(node, may_send=may_send)
        return node(s)

    evaluate = StoryboardEvaluator(
        model=evaluator,
        approved_destinations=destinations,
        load_til=load_til,
        find_body=bodies.settle_body,
        author_for=lambda s, board: writer.model_name,  # 설정이 다른 실행은 runs가 막는다
        confirm_til_sharing=confirm_sharing,
    )

    service, project = services.voice_destination
    preflight = VoicePreflight(destinations, service=service, project=project)
    voice = VoiceNode(
        store=storyboards,
        find_body=bodies.settle_body,
        voices=services.voices,
        speech=services.speech,
        may_send=preflight,
        can_produce=selection.can_produce,
        reevaluated=selection.reevaluated,
        folder=video_folder,
    )

    def observe(s: State) -> MediaObserver | None:
        if media_trace_approval is None:
            return None
        selected = s.get("selected_id")
        row = s.get("results", {}).get(selected) if selected else None
        if row is None:
            return None
        return media_observer(
            media_trace_approval,
            target_id=row["candidate_id"],
            version=row["revision"],
            trace_id=media_trace_id,
        )

    def speak(s: State) -> Update:
        # 음성 전송 검사는 State를 받지 않아, 이 실행이 채택한 TIL을 보게 여기서 묶는다
        observer = observe(s)
        speech = voice.speech
        if observer is not None and isinstance(speech, ElevenLabs):
            speech = speech.with_media_observer(observer)
        return replace(
            voice,
            may_send=replace(preflight, check_til=partial(til_ok, s)),
            speech=speech,
            media_observer=observer,
        )(s)

    def can_share(s: State) -> bool:
        row = s["results"][s["selected_id"]]
        return _board_sharing_ok(
            row["candidate_id"], row["revision"], storyboards.read, partial(til_ok, s)
        )

    publication = build_publication_nodes(
        storage=services.storage,
        records=services.records,
        publisher=services.publisher,
        can_share=can_share,
    )
    storage = PrivateVideoStorage(video_folder.resolve(), cleanup_enabled=cleanup_enabled)
    return _build(
        til,
        evidence,
        selection,
        {
            "P04": partial(run_board, p04),
            "P05": partial(run_board, p05),
            "E01": wrap_evaluator(evaluate, find_body=bodies.settle_body, check_til=til_ok),
            **video_nodes(
                voice,
                load_til=load_til,
                observer_for=observe if media_trace_approval is not None else None,
            ),
            "M01": speak,
            **publication.as_graph_nodes(),
            "X01": RecoverPublicationNode(
                services.publisher.result, storage.root, storage.can_cleanup
            ),
            "C01": CleanupRunVideoNode(
                storage.root, storage.can_cleanup, storage.hold_storage, storage.remove_video
            ),
        },
        config_rev=config_rev,
        compare_originals=compare_originals,
    )


def scheduled_runner(
    build: Build,
    *,
    discover: Callable[[], Sequence[TopicBatch]],
    notifier: Notifier,
    config_rev: str,
) -> TilBatchRunner:
    """create_app의 scheduled_run에 넣는다. build와 notifier는 adoption에 넣는 것과 같아야 한다."""
    return TilBatchRunner(
        discover=discover,
        build=build,
        notifier=notifier,
        config_rev=config_rev,
        # 둘을 함께 써야 예약이나 정리처럼 다시 하면 안 되는 단계를 자동으로 이어 가지 않는다
        find_existing=lookup_recorded_run,
        proceed_run=resume_recorded_run,
    )


def _evidence(til: TilNodes, *, compare_originals: bool = False) -> AdoptionEvidenceReader:
    # 정제할 때와 다른 파일이나 공유 기준으로 채택하지 않게 P01·P02의 것을 그대로 쓴다
    reader = AdoptionEvidenceReader(files=til.load.files, allow_decider=til.preflight.allow_decider)
    return replace(reader, read_comparison=_read_comparison) if compare_originals else reader


def _build(
    til: TilNodes,
    evidence: AdoptionEvidenceReader,
    selection: StoryboardSelection,
    connected: Mapping[str, Node],
    *,
    config_rev: str,
    compare_originals: bool,
) -> Build:
    adoption = AdoptionNode(evidence)
    judge = OriginalJudge(
        reader=evidence,
        destinations=til.preflight.destinations,
        model=til.review.model,
        author=til.review.author,
        evaluator=til.review.evaluator,
    )

    def review(s: State) -> Update:
        update = til.review(s)
        raw_ref = update.get("normalized_ref")
        if update.get("til_status") == "READY" and raw_ref:
            ref = _ref(raw_ref)
            run_id = s["run_id"]
            checked = evidence(run_id, ref)
            if checked and not checked.comparison and not _blocked(run_id, ref, checked):
                result = judge(ref)
                if result is not None:
                    _save_comparison(run_id, result, til.review.evaluator)
        return update

    nodes: dict[str, Node] = {
        **dict.fromkeys(NODES, _not_connected),
        "A01": IntakeNode(),
        **til.as_graph_nodes(),
        "P02": review if compare_originals else til.review,
        **connected,
    }

    def build(checkpointer: BaseCheckpointSaver[Any]) -> Graph:
        graph = build_graph(
            nodes,
            judge=selection.judge,
            can_override=selection.can_override,
            can_produce=selection.can_produce,
            reevaluated=selection.reevaluated,
            check_adoption=adoption.check,
            save_adoption=adoption.save,
            checkpointer=checkpointer,
        )
        # 없으면 runs가 실행할 때의 설정과 대조하지 않고 넘어간다
        return graph.with_config({"metadata": {"config_rev": config_rev}})

    return build


def _not_connected(*_: object) -> NoReturn:
    raise RetryableError("아직 연결하지 않은 단계입니다.")

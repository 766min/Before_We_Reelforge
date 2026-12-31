"""M02와 M03. 고른 콘티와 음성으로 시간표를 쓰고 영상을 만든다. 넘기는 값은 docs/video.md에 있다."""

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from adapters import videos
from adapters.buffer import publishing_channel
from adapters.video import (
    FPS,
    MediaObserver,
    Stager,
    VideoStage,
    choose_background,
    make_timeline,
    make_video,
    measure_video_stage,
)
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.llm import TextGenerator
from ports.storyboards import StoredStoryboard, StoryboardStore
from storyboard.pilot import Scene
from storyboard.stage import VERSION, stage

from .contracts.video import RenderOutput, TimelineOutput, VoiceOutput
from .graph import Node, Update
from .state import Result, State
from .storyboard_node import AdoptedTil, FoundBody
from .voice_node import VoiceNode


@dataclass(frozen=True)
class _Producing:
    """can_produce, reevaluated: build_graph에 넣는 것과 같다.

    멈췄다 이어 가면 CHECK를 거치지 않아 M01처럼 직접 다시 확인한다.
    """

    can_produce: Callable[[State], bool]
    reevaluated: Callable[[State], Mapping[str, Result]]

    def _check_production(self, s: State) -> None:
        # 영상만 다시 만들 때는 이미 제작을 시작한 선정을 그대로 쓴다
        newer = s.get("decision") != "redo_video" and self.reevaluated(s)
        if newer or self.can_produce(s) is not True:
            raise ManualRequiredError(f"제작 조건이 더는 맞지 않는 콘티입니다: {s['selected_id']}")


@dataclass(frozen=True)
class TimelineNode(_Producing):
    """build_graph에 넣는 M02. 시간표를 M01의 timings.json 옆에 쓴다.

    find_body, load_til: StoryboardNode에 넣는 것과 같다. 배경은 TIL의 질문으로 고른다.
    director: 넣으면 AI가 장면별 연출을 제안한다. may_direct가 참인 실행만 콘티를 보낸다.
    """

    store: StoryboardStore
    find_body: Callable[[StoredStoryboard], FoundBody | None]
    load_til: Callable[[State], AdoptedTil]
    director: TextGenerator | None = None
    may_direct: Callable[[State], bool] = lambda _: False
    media_observer: MediaObserver | None = field(default=None, kw_only=True)

    def _stager(self, s: State, folder: Path) -> Stager | None:
        director = self.director
        if director is None or self.may_direct(s) is not True:
            return None

        def make(
            title: str, scenes: list[Scene], captions: list[list[str]]
        ) -> list[dict[str, Any] | None]:
            # 콘티와 음성의 해시, 지시 버전이 같으면 다시 부르지 않는다
            key = json.dumps([VERSION, s["timings_sha256"], captions])
            saved = folder / f"direction-{sha256(key.encode()).hexdigest()}.json"
            if saved.exists():
                kept: list[dict[str, Any] | None] = json.loads(saved.read_bytes())
                return kept
            try:
                plans = stage(title, scenes, captions, director)
            except ReelforgeError as error:  # 연출 때문에 제작을 멈추지 않는다
                logging.getLogger(__name__).warning("연출 생성 실패: %s", type(error).__name__)
                return [None] * len(scenes)
            partial = saved.with_suffix(".tmp")  # 쓰다 끊긴 파일을 다음에 읽지 않게 한다
            partial.write_text(json.dumps(plans, ensure_ascii=False), encoding="utf-8")
            partial.replace(saved)
            return plans

        return make

    def __call__(self, s: State) -> Update:
        self._check_production(s)
        til = self.load_til(s)
        if (til.ref.key, til.sha256) != (s["normalized_ref"], s["til_sha256"]):
            raise ManualRequiredError(f"채택한 정제본이 아닙니다: {til.ref.key}")
        selected = s["results"][s["selected_id"]]
        row = self.store.read(selected["candidate_id"], selected["revision"])
        found = self.find_body(row) if row and row.release == "CLEAR" else None
        if found is None:
            raise ManualRequiredError(f"제작할 수 있는 콘티 원문이 없습니다: {s['selected_id']}")
        timings = Path(s["timings_ref"])
        # M01이 확인하고 음성을 만든 콘티와 다르면 여기서 멈춘다
        with measure_video_stage(VideoStage.TIMELINE, media_observer=self.media_observer):
            timeline = make_timeline(
                found.storyboard,
                _read(timings),
                s["timings_sha256"],
                choose_background(til.question),
                self._stager(s, timings.parent),
            )
            content = json.dumps(timeline, ensure_ascii=False).encode()
            # State에 해시를 둘 칸이 없어 이름에 적는다. M03이 쓰기 전에 내용과 비교한다
            path = timings.with_name(f"timeline-{sha256(content).hexdigest()}.json")
            path.write_bytes(content)
        return TimelineOutput(
            visual_refs=[str(path)], caption=found.storyboard["caption"]
        ).model_dump()


@dataclass(frozen=True)
class RenderNode(_Producing):
    """build_graph에 넣는 M03. 47초 영상에 10분이 넘게 걸린다.

    check_channel: 게시 가능한 Buffer 채널을 확인해 ID를 반환한다.
    folder: M01과 같은 폴더(/app/videos).
    """

    check_channel: Callable[[], str]
    folder: Path
    media_observer: MediaObserver | None = field(default=None, kw_only=True)

    def __call__(self, s: State) -> Update:
        self._check_production(s)
        # 체크포인트에서 바로 재개하면 앞 단계의 반환값 검사를 다시 거치지 않는다.
        try:
            voice = VoiceOutput.model_validate(
                {k: v for k, v in s.items() if k in VoiceOutput.model_fields}
            )
            layout = TimelineOutput.model_validate(
                {k: v for k, v in s.items() if k in TimelineOutput.model_fields}
            )
        except ValidationError:
            raise FatalError("음성 또는 영상 시간표의 전달 항목이 잘못됐습니다.") from None
        if sha256(_read(Path(voice.timings_ref))).hexdigest() != voice.timings_sha256:
            raise FatalError("음성 시간표가 만든 뒤에 바뀌었습니다.")
        path = Path(layout.visual_refs[0])
        content = _read(path)
        if path.stem != f"timeline-{sha256(content).hexdigest()}":
            raise FatalError("영상 시간표가 만든 뒤에 바뀌었습니다.")
        timeline = json.loads(content)
        selected = s["results"][s["selected_id"]]
        # 콘티의 내용은 timings.json에 해시로 들어 있어 timings_sha256이 같으면 내용도 같다
        made_from = [timeline[name] for name in ("candidate_id", "version", "timings_sha256")]
        if made_from != [selected["candidate_id"], selected["revision"], s["timings_sha256"]]:
            raise FatalError("영상 시간표가 지금 고른 콘티로 만든 것이 아닙니다.")
        # 장면 전환까지 포함한 총 프레임 수는 make_video가 새 파일과 재개 파일 모두에서 대조한다.
        frames = sum(scene["frames"] for scene in timeline["scenes"])
        if not 45 * FPS <= frames <= 90 * FPS:
            raise FatalError(f"영상 길이가 45~90초 범위를 벗어났습니다({frames}프레임).")
        # 검수 원장의 버전은 완성해 보여 준 영상만 센다. 넘쳐서 못 만든 시도(video_retry)는 빼야
        # add_video의 다음 순번과 맞는다. 같은 State로 다시 돌면 같은 번호다
        version = 1 + sum(
            said["stage"] == "H02" and said["decision"] in ("redo_video", "edit_conti")
            for said in s.get("answers", [])
        )
        audio = [Path(name) for name in voice.audio_refs]
        channel_id = self.check_channel()
        if self.media_observer is None:
            made = make_video(timeline, audio, s["run_id"], version, self.folder)
        else:
            made = make_video(
                timeline,
                audio,
                s["run_id"],
                version,
                self.folder,
                media_observer=self.media_observer,
            )
        self._check_production(s)  # 그리는 사이에 금지됐을 수 있다
        if self.check_channel() != channel_id:
            raise ManualRequiredError("렌더링 중 게시 채널이 변경됐습니다. 다시 확인하세요.")
        output = RenderOutput(
            video_id=f"{s['run_id']}-video",
            video_version=version,
            preview_ref=str(made.path),
            preview_sha256=made.sha256,
            qc=True,
            channel_id=channel_id,
            publish_at="",
        )
        video = videos.Video(
            s["run_id"],
            output.video_id,
            output.video_version,
            selected["candidate_id"],
            selected["revision"],
            output.preview_sha256,
        )
        try:
            videos.add_video(video)
        except ManualRequiredError:
            # 커밋 응답만 유실됐으면 저장한 판본과 현재 파일이 모두 일치해야 한다.
            try:
                saved = videos.videos(video.run_id)
            except RetryableError as error:
                raise ManualRequiredError("영상 저장 여부를 확인할 수 없습니다.") from error
            if video not in saved:
                raise
            if sha256(_read(made.path)).hexdigest() != video.sha256:
                raise ManualRequiredError("저장 확인 중 영상 파일이 바뀌었습니다.") from None
        return output.model_dump()


def video_nodes(
    voice: VoiceNode,
    *,
    load_til: Callable[[State], AdoptedTil],
    director: TextGenerator | None = None,
    may_direct: Callable[[State], bool] = lambda _: False,
    observer_for: Callable[[State], MediaObserver | None] | None = None,
) -> dict[str, Node]:
    """build_graph의 nodes에 합칠 제작 단계. 음성과 같은 저장소와 제작 조건을 쓴다."""
    timeline = TimelineNode(
        can_produce=voice.can_produce,
        reevaluated=voice.reevaluated,
        store=voice.store,
        find_body=voice.find_body,
        load_til=load_til,
        director=director,
        may_direct=may_direct,
    )
    render = RenderNode(
        can_produce=voice.can_produce,
        reevaluated=voice.reevaluated,
        check_channel=publishing_channel,
        folder=voice.folder,
    )
    if observer_for is None:
        return {"M01": voice, "M02": timeline, "M03": render}

    def observe(node: TimelineNode | RenderNode, s: State) -> Update:
        return replace(node, media_observer=observer_for(s))(s)

    return {
        "M01": voice,
        "M02": lambda s: observe(timeline, s),
        "M03": lambda s: observe(render, s),
    }


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise FatalError(f"앞 단계가 만든 파일이 없습니다: {path.name}") from None

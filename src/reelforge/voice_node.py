"""M01. 고른 콘티의 대사를 장면마다 음성으로 만들고 시간표를 남긴다. 결과의 모양은 docs/voice.md."""

import io
import json
import logging
import os
import re
import sys
import tempfile
import wave
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from common.private_folder import make_private_folder
from ports.speech import Speech, SpeechMaker, Word, words_match
from ports.storyboards import StoredStoryboard, StoryboardStore
from storyboard.generate import make_candidate_id
from storyboard.pilot import SavedStoryboard, validate_saved

from .contracts.video import VoiceOutput
from .graph import Update
from .state import Result, State
from .storyboard_node import FoundBody

logger = logging.getLogger(__name__)


class MaySpeak(Protocol):
    def __call__(self, text: str, *, target_id: str, version: int) -> bool: ...


class _Scene(BaseModel):
    """장면마다 남기는 기록(001.json)."""

    model_config = ConfigDict(strict=True)

    request: str
    wav_sha256: str
    duration: float
    words: list[Word]


@dataclass(frozen=True)
class VoiceNode:
    """build_graph에 넣는 M01.

    find_body: StoryboardNode에 넣는 것과 같다.
    voices: 화자 ID마다 쓸 음성 ID.
    may_send: 이 콘티의 대사를 지금 음성 서비스에 보내도 되는가. 보내기 직전마다 부른다.
    can_produce, reevaluated: build_graph에 넣는 것과 같다. 멈췄다 이어 가면 CHECK를 거치지 않아,
        앞서 만든 음성이 있어도 시작할 때, 장면마다 부르기 직전, 결과를 돌려주기 직전에 확인한다.
    folder: 영상과 같은 폴더(/app/videos). 서버를 다시 켜도 남아 있어야 한다.
    media_observer: 검증된 장면 재사용을 받는 선택적 로컬 콜백.
    """

    store: StoryboardStore
    find_body: Callable[[StoredStoryboard], FoundBody | None]
    voices: Mapping[str, str]
    speech: SpeechMaker
    may_send: MaySpeak
    can_produce: Callable[[State], bool]
    reevaluated: Callable[[State], Mapping[str, Result]]
    folder: Path
    media_observer: Callable[[str, str, float | None], None] | None = field(
        default=None, kw_only=True
    )

    def __call__(self, s: State) -> Update:
        # 폴더 이름이 된다. Windows와 macOS에서는 대소문자만 다르면 같은 폴더다
        if not re.fullmatch(r"[a-z0-9_-]+", s["run_id"]):
            raise FatalError("실행 ID를 폴더 이름으로 쓸 수 없습니다.")
        self._check_production(s)
        board = self._board(s)
        key = f"{board.candidate_id}@{board.version}"
        voice = self.voices.get(board.speaker_id)
        if not voice:
            raise FatalError(f"음성을 정하지 않은 화자입니다: {board.speaker_id}")
        lines = [scene.narration.strip() for scene in board.scenes]
        if silent := [
            n for n, line in enumerate(lines, start=1) if not any(map(str.isalnum, line))
        ]:
            raise ManualRequiredError(f"읽을 대사가 없는 장면이 있습니다: {key} {silent}")

        # 영상마다 새 폴더다. 영상만 다시 만들 때는 앞 영상의 음성을 확인해 옮겨 온다
        folder = self.folder / s["run_id"] / f"voice-v{s.get('video_retry', 0) + 1:03}"
        make_private_folder(folder)
        requests = [_hash(json.dumps([line, voice, self.speech.model]).encode()) for line in lines]
        # 앞서 만들다 멈췄으면 이어서 한다. 같은 대사에 비용을 두 번 쓰지 않는다
        before = self._approved(s, board)
        made = [
            _read(folder, n, request, line) or _reuse(before, folder, n, request, line)
            for n, (request, line) in enumerate(zip(requests, lines, strict=True), start=1)
        ]
        # 한 장면이라도 보낼 수 없으면 하나도 보내지 않는다
        for line, old in zip(lines, made, strict=True):
            if old is None:
                self._check(line, board)
        scenes, start = [], 0.0
        for n, (scene, line, request, old) in enumerate(
            zip(board.scenes, lines, requests, made, strict=True), start=1
        ):
            if old is None:
                self._check_production(s)
                # 앞 장면이나 제작 조건을 확인하는 사이에 금지됐을 수 있어 보내기 직전에 본다
                self._check(line, board)
                old = _save(folder, n, request, line, self.speech.speak(line, voice))
            else:
                # POST 측정과 같이 로그 핸들러를 거치지 않는다.
                with suppress(Exception):
                    if logger.isEnabledFor(logging.INFO):
                        sys.stderr.write("voice-reuse\n")
                if self.media_observer is not None:
                    with suppress(Exception):
                        self.media_observer("voice-reuse", "ok", None)
            scenes.append(
                {
                    "scene_id": scene.scene_id,
                    "audio": _name(n),
                    "audio_sha256": old.wav_sha256,
                    "start": round(start, 3),
                    "end": round(start + old.duration, 3),
                    "words": [
                        {
                            "text": word.text,
                            "start": round(start + word.start, 3),
                            "end": round(start + word.end, 3),
                        }
                        for word in old.words
                    ],
                }
            )
            start += old.duration
        self._check_production(s)  # 음성을 만드는 사이에 금지됐을 수 있다
        timings = _json(
            {
                "candidate_id": board.candidate_id,
                "version": board.version,
                "content_sha256": board.content_sha256,
                "duration": round(start, 3),
                "scenes": scenes,
            }
        )
        _write(folder / "timings.json", timings)
        return VoiceOutput(
            audio_refs=[str(folder / _name(n)) for n in range(1, len(lines) + 1)],
            timings_ref=str(folder / "timings.json"),
            timings_sha256=_hash(timings),
        ).model_dump()

    def _check_production(self, s: State) -> None:
        # 그래프의 CHECK처럼, 영상만 다시 만들 때는 이미 제작을 시작한 선정을 그대로 쓴다
        newer = s.get("decision") != "redo_video" and self.reevaluated(s)
        if newer or self.can_produce(s) is not True:
            raise ManualRequiredError(f"제작 조건이 더는 맞지 않는 콘티입니다: {s['selected_id']}")

    def _board(self, s: State) -> SavedStoryboard:
        """고른 콘티의 원문. 그래프, DB, Drive가 모두 같은 콘티를 가리킬 때만 돌려준다."""
        selected = s["results"][s["selected_id"]]
        candidate_id, version = selected["candidate_id"], selected["revision"]
        key = f"{candidate_id}@{version}"
        row = self.store.read(candidate_id, version)
        if row is None or row.status != "STORED":
            raise ManualRequiredError(f"저장을 마친 콘티가 아닙니다: {key}")
        if row.release != "CLEAR":
            raise ManualRequiredError(f"제작해도 되는지 확인되지 않은 콘티입니다: {key}")
        found = self.find_body(row)
        if found is None:
            raise ManualRequiredError(f"저장한 콘티의 원문이 없습니다: {key}")
        try:
            board = validate_saved(found.storyboard)
        except ValueError:  # 원래 오류에는 콘티 내용이 들어 있을 수 있다
            raise ManualRequiredError(f"저장한 콘티의 내용이 바뀌었습니다: {key}") from None
        if (
            (board.candidate_id, board.version, board.content_sha256)
            != (candidate_id, version, row.content_sha256)
            or make_candidate_id(s["run_id"], board.speaker_id) != candidate_id
            or not s["candidates"].get(s["selected_id"]) == row.drive_file_id == found.file_id
        ):
            raise ManualRequiredError(f"고른 콘티와 저장한 콘티가 다릅니다: {key}")
        return board

    def _approved(self, s: State, board: SavedStoryboard) -> tuple[Path, list[Any]] | None:
        """영상만 다시 만들 때 앞 영상의 음성 폴더와 그 시간표의 장면. 확인되지 않으면 None."""
        if s.get("decision") != "redo_video":
            return None
        folder = self.folder / s["run_id"] / f"voice-v{s.get('video_retry', 0):03}"
        try:
            content = (folder / "timings.json").read_bytes()
        except FileNotFoundError:
            return None
        if _hash(content) != s.get("timings_sha256"):
            return None
        timings = json.loads(content)  # 해시가 같으면 이 노드가 쓴 내용이다
        made_from = [timings[k] for k in ("candidate_id", "version", "content_sha256")]
        if made_from != [board.candidate_id, board.version, board.content_sha256]:
            return None
        return folder, timings["scenes"]

    def _check(self, text: str, board: SavedStoryboard) -> None:
        if not self.may_send(text, target_id=board.candidate_id, version=board.version):
            raise ManualRequiredError(
                f"음성 서비스에 보낼 수 없는 콘티입니다: {board.candidate_id}@{board.version}"
            )


def _name(n: int) -> str:
    return f"{n:03}.wav"


def _hash(content: bytes) -> str:
    return sha256(content).hexdigest()


def _json(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode()


def _wav_duration(sound: bytes) -> float:
    with wave.open(io.BytesIO(sound)) as wav:
        rate = wav.getframerate()
        nframes = wav.getnframes()
        if rate <= 0:
            raise ValueError("invalid framerate")
        size = nframes * wav.getnchannels() * wav.getsampwidth()
        if len(wav.readframes(nframes)) != size:  # 뒤가 잘려도 헤더에는 원래 길이가 남는다
            raise ValueError("truncated wav")
        return float(nframes / rate)


def _matches_scene(scene: _Scene, line: str, wav_duration: float) -> bool:
    # 받을 때와 같은 기준으로 본다. 더 엄격하면 이어서 할 때마다 비용이 든다
    return abs(scene.duration - wav_duration) < 0.001 and words_match(
        scene.words, line, scene.duration
    )


def _read(folder: Path, n: int, request: str, line: str) -> _Scene | None:
    """앞서 만든 장면. 대사, 음성, 모델이 같고 소리 파일과 시각이 올바를 때만 다시 쓴다."""
    path = folder / _name(n)
    try:
        saved = _Scene.model_validate_json(path.with_suffix(".json").read_bytes())
        sound = path.read_bytes()
        if (saved.request, saved.wav_sha256) != (request, _hash(sound)):
            return None
        duration = _wav_duration(sound)
    except (FileNotFoundError, ValueError, wave.Error, EOFError):
        return None
    return saved if _matches_scene(saved, line, duration) else None


def _reuse(
    before: tuple[Path, list[Any]] | None, folder: Path, n: int, request: str, line: str
) -> _Scene | None:
    """앞 영상의 장면을 새 폴더로 옮긴다. 시간표와 소리나 시각이 다르면 옮기지 않는다."""
    if before is None:
        return None
    source, scenes = before
    scene = _read(source, n, request, line)
    approved = scenes[n - 1]
    if scene is None or scene.wav_sha256 != approved["audio_sha256"]:
        return None
    # 장면 기록(json)은 시간표에 해시가 없어 길이와 단어 시각을 대조한다. 반올림 오차만 받는다
    start = approved["start"]
    kept = [(start, start + scene.duration)]
    kept += [(start + word.start, start + word.end) for word in scene.words]
    wanted = [(approved["start"], approved["end"])]
    wanted += [(word["start"], word["end"]) for word in approved["words"]]
    if len(kept) != len(wanted) or any(
        abs(a - c) > 0.002 or abs(b - d) > 0.002
        for (a, b), (c, d) in zip(kept, wanted, strict=True)
    ):
        return None
    try:
        sound = (source / _name(n)).read_bytes()
    except FileNotFoundError:  # 확인한 뒤에 사라졌으면 다시 합성한다
        return None
    if _hash(sound) != scene.wav_sha256:
        return None
    path = folder / _name(n)
    _write(path, sound)
    _write(path.with_suffix(".json"), scene.model_dump_json().encode())
    return scene


def _save(folder: Path, n: int, request: str, line: str, speech: Speech) -> _Scene:
    try:
        wav_duration = _wav_duration(speech.wav)
        scene = _Scene(
            request=request,
            wav_sha256=_hash(speech.wav),
            duration=speech.duration,
            words=speech.words(),
        )
    except (ValueError, wave.Error, EOFError):
        raise RetryableError("음성 합성 응답의 소리나 시각이 올바르지 않습니다.") from None
    if not _matches_scene(scene, line, wav_duration):
        raise RetryableError("음성 합성 응답의 소리나 시각이 올바르지 않습니다.")
    path = folder / _name(n)
    # 소리를 먼저 쓴다. 사이에 꺼지면 해시가 맞지 않아 그 장면만 다시 만든다
    _write(path, speech.wav)
    _write(path.with_suffix(".json"), scene.model_dump_json().encode())
    return scene


def _write(path: Path, content: bytes) -> None:
    """임시 파일에 다 쓴 뒤 이름을 바꾼다. 쓰다가 꺼져도 반쯤 쓴 파일을 읽지 않는다."""
    handle, temporary = tempfile.mkstemp(dir=path.parent)
    with os.fdopen(handle, "wb") as file:
        file.write(content)
    os.replace(temporary, path)

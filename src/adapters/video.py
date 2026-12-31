"""콘티와 장면별 음성으로 세로 영상을 만든다. 화면은 Remotion이 그리고 소리는 ffmpeg가 합친다.

M02가 make_timeline으로 장면과 자막의 시간표를 만들고, M03이 make_video로 영상을 만든다.
"""

import hashlib
import io
import json
import logging
import math
import os
import re
import subprocess
import sys
import wave
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns
from typing import Any

from pydantic import BaseModel, FiniteFloat

from common.exceptions import DoesNotFitError, FatalError, ManualRequiredError, RetryableError
from common.private_folder import make_private_folder
from ports.speech import Word, words_match
from storyboard.direction import direct
from storyboard.pilot import Scene, validate_saved

# 임시값. 영상 규격은 팀에서 아직 정하지 않았다 (BEF-5)
WIDTH, HEIGHT, FPS = 1080, 1920, 30
MAX_VIDEO_BYTES = 100_000_000
PAUSE = 0.4  # 장면이 바뀌기 전에 쉬는 시간(초)
CAPTION_LENGTH = 15  # 자막 하나에 넣는 최대 글자 수
# 앞말에 붙여 읽는 말의 앞, 뒷말을 꾸미는 말의 뒤에서는 자막을 나누지 않는다
_LEANS_BACK = re.compile(
    r"(?:것|거|건|게|걸|수|때|줄|뿐|만큼)(?:[은는이가을를도만에로]|$)|것|거[다예야]"
)
_LEANS_ON = re.compile(r"[A-Za-z0-9]+|새|예전|이|그|저|더|안|못|잘|한|두|첫|수|그대로")
# 조사나 어미 없이 끝난 낱말("제한")은 뒷말("시간")과 한 덩어리일 때가 많아 되도록 안 끊는다
_CLOSED = re.compile(r".*[은는이가을를에서로고며면도와과의다요죠지까만럼해게어아건걸것.,?!]")
STEP_FRAMES = 23  # 한 단계를 보여 주는 가장 짧은 시간. remotion/src/beats.ts의 STEP과 같다
BACKGROUNDS = ("room", "office", "warehouse", "cafe")  # remotion/src/Stage.tsx에 있는 배경
# TIL의 질문에 이 말이 있으면 고르는 배경. 위에 적은 것부터 본다
_TOPICS = {
    "warehouse": r"docker|container|volume|db|database|sql|mysql|postgres|postgresql|redis"
    r"|도커|컨테이너|볼륨|데이터베이스|저장|백업",
    "office": r"error|bug|debug|test|deploy|git|github|ci|cd|api|server"
    r"|에러|오류|버그|디버깅|테스트|배포|협업|리뷰|서버|코드",
}

RENDER_SECONDS = 180  # 그리기를 준비하는 시간. render.mjs가 첫 화면을 기다리는 120초보다 길다
FRAME_SECONDS = 1  # 한 장을 그리는 시간. CPU 4개로 재면 0.65~0.96초다
FFMPEG_SECONDS = 300
_REMOTION = Path(__file__).parents[2] / "remotion"
_DOES_NOT_FIT = 2  # render.mjs의 종료 코드
# 앱의 키가 다른 프로그램으로 넘어가지 않게 필요한 것만 넘긴다
_ENV = ("PATH", "HOME", "SYSTEMROOT", "USERPROFILE", "LOCALAPPDATA", "TEMP", "TMP")

type _Piece = tuple[str, int]  # 글, 나오는 프레임
# 장면과 자막을 받아 장면마다 연출 계획을 준다. 못 만든 장면은 None이다
type Stager = Callable[[str, list[Scene], list[list[str]]], list[dict[str, Any] | None]]
type MediaObserver = Callable[[str, str, float | None], None]


@dataclass(frozen=True)
class Video:
    path: Path
    sha256: str


class VideoStage(StrEnum):
    TIMELINE = "timeline"
    REMOTION = "remotion"
    FFMPEG_SOUND = "ffmpeg_sound"
    COMPRESSION = "compression"
    FINAL_QUALITY = "final_quality"
    TILE_CHECK = "tile_check"
    REUSE = "reuse"


@dataclass
class _StageResult:
    rejected: bool = False


@contextmanager
def measure_video_stage(
    stage: VideoStage, *, media_observer: MediaObserver | None = None
) -> Iterator[_StageResult]:
    """Record a local duration without attaching media data or exception details."""
    started = monotonic_ns()
    result = _StageResult()
    error_kind = "none"
    try:
        yield result
    except BaseException as error:
        match error:
            case DoesNotFitError():
                error_kind = "does_not_fit"
            case FatalError():
                error_kind = "fatal"
            case RetryableError():
                error_kind = "retryable"
            case ManualRequiredError():
                error_kind = "manual_required"
            case _:
                error_kind = "unexpected"
        raise
    finally:
        if result.rejected and error_kind == "none":
            error_kind = "rejected"
        log_to_stderr = False
        with suppress(Exception):
            log_to_stderr = logging.getLogger(__name__).isEnabledFor(logging.INFO)
        elapsed_ns = None
        if log_to_stderr or media_observer is not None:
            with suppress(Exception):
                elapsed_ns = monotonic_ns() - started
        if elapsed_ns is not None and log_to_stderr:
            # Handler error diagnostics can print the active business exception.
            with suppress(Exception):
                sys.stderr.write(
                    f"video_stage stage={stage.value} duration_ms={elapsed_ns // 1_000_000} "
                    f"error_kind={error_kind}\n"
                )
        if elapsed_ns is not None and media_observer is not None:
            with suppress(Exception):
                media_observer(stage.value, error_kind, elapsed_ns / 1_000_000)


class _Word(BaseModel, strict=True):
    text: str
    start: FiniteFloat
    end: FiniteFloat


class _VoiceScene(BaseModel, strict=True):
    scene_id: str
    audio_sha256: str
    start: FiniteFloat
    end: FiniteFloat
    words: list[_Word]


class _Timings(BaseModel, strict=True):
    """음성(M01)이 남기는 timings.json에서 쓰는 칸. 시각은 음성을 빈틈없이 이은 위치(초)다."""

    candidate_id: str
    version: int
    content_sha256: str
    scenes: list[_VoiceScene]


def choose_background(question: str) -> str:
    """TIL의 질문에 어울리는 배경을 고른다. 맞는 말이 없으면 방이다."""
    for background, words in _TOPICS.items():
        # 영어는 낱말 전체가 같아야 한다. feedback에 들어 있는 db를 데이터베이스로 보지 않는다
        if re.search(rf"(?<![a-z])(?:{words})(?![a-z])", question.lower()):
            return background
    return "room"


def make_timeline(
    storyboard: dict[str, Any],
    timings: bytes,
    timings_sha256: str,
    background: str,
    stager: Stager | None = None,
) -> dict[str, Any]:
    """장면마다 무엇을 몇 프레임 동안 보여 줄지 정한다. 그대로 make_video와 Remotion에 넘긴다.

    timings는 M01이 만든 timings.json의 내용, timings_sha256은 M01이 State로 넘긴 해시다.
    background는 장면의 글에 어울리는 장소가 없을 때 쓴다.
    stager가 없거나 못 만든 장면은 콘티 글의 낱말로 정하는 규칙 연출을 쓴다.
    """
    if background not in BACKGROUNDS:
        raise FatalError(f"없는 배경입니다. 고를 수 있는 배경: {', '.join(BACKGROUNDS)}")
    try:
        board = validate_saved(storyboard)
    except ValueError:
        raise FatalError("저장한 콘티의 형식이나 내용이 다릅니다.") from None
    if hashlib.sha256(timings).hexdigest() != timings_sha256:
        raise FatalError("음성 시간표가 만든 뒤에 바뀌었습니다.")
    try:
        voice = _Timings.model_validate_json(timings)
    except ValueError:  # 원래 오류에는 대사가 들어 있을 수 있다
        raise FatalError("음성 시간표의 형식이 다릅니다.") from None
    same_board = all(
        getattr(voice, name) == getattr(board, name)
        for name in ("candidate_id", "version", "content_sha256")
    )
    if not same_board or [s.scene_id for s in voice.scenes] != [s.scene_id for s in board.scenes]:
        raise FatalError("음성 시간표가 이 콘티로 만든 것이 아닙니다.")

    scenes = []
    said = []
    before = 0.0
    for n, (scene, spoken) in enumerate(zip(board.scenes, voice.scenes, strict=True), start=1):
        if abs(spoken.start - before) > 0.001:  # M01은 소수 셋째 자리에서 반올림한다
            raise FatalError(f"{n}번째 장면의 시각이 앞 장면에 이어지지 않습니다.")
        before = spoken.end
        seconds = spoken.end - spoken.start
        if not _fits(spoken, scene.narration) or round(seconds * FPS) < 1:
            raise FatalError(f"{n}번째 장면의 대사와 음성 시각이 맞지 않습니다.")
        visual = scene.visual.model_dump()
        # 뺄셈에서 생긴 아주 작은 차이로 한 프레임이 늘지 않게 한다
        frames = math.ceil(round((seconds + PAUSE) * FPS, 3))
        # 비교는 왼쪽과 오른쪽의 결과가 차례로 나온다
        steps = 2 if visual.get("kind") == "comparison" else len(visual.get("steps", []))
        if steps * STEP_FRAMES > frames:
            raise FatalError(
                f"{n}번째 장면이 짧아 {steps}단계를 다 보여 줄 수 없습니다. 콘티를 고쳐야 합니다."
            )
        captions = _captions(spoken, round(seconds * FPS))
        said.append([caption["text"] for caption in captions])
        scenes.append(
            {
                "subtitle": scene.subtitle,
                "visual": visual,
                "frames": frames,
                "captions": captions,
                "audio_sha256": spoken.audio_sha256,
            }
        )
    rules = direct(board.scenes, said, background)
    staged = stager(board.title, list(board.scenes), said) if stager else [None] * len(rules)
    for n, (made, rule, plan) in enumerate(zip(scenes, rules, staged, strict=True)):
        # 앞 장면이 다른 방식의 연출이면 걸어서 이어지지 않으므로 끊는다
        if plan is None and n and staged[n - 1] is not None and rule["transition"] == "walk":
            rule = {**rule, "transition": "cut"}
        made["direction"] = plan or rule
    return {
        # 화면에는 쓰지 않는다. M03이 지금 고른 콘티와 음성의 것인지 확인한다
        "candidate_id": board.candidate_id,
        "version": board.version,
        "timings_sha256": timings_sha256,
        "speaker": board.speaker_id,
        "title": board.title,
        "background": background,
        "width": WIDTH,
        "height": HEIGHT,
        "fps": FPS,
        "scenes": scenes,
    }


def _fits(spoken: _VoiceScene, narration: str) -> bool:
    """단어가 대사와 같고 시각이 장면 안에서 앞으로 가는가. M01이 음성을 받을 때와 같은 기준이다."""
    words = [Word(word.text, word.start, word.end) for word in spoken.words]
    return words_match(words, narration, spoken.end) and all(
        spoken.start <= word.start for word in words
    )


def _captions(spoken: _VoiceScene, frames: int) -> list[dict[str, Any]]:
    """단어를 짧은 자막으로 묶는다. 첫 단어를 말할 때 나와서 다음 자막까지 보인다."""
    words: list[_Piece] = []
    for word in spoken.words:
        for i in range(0, len(word.text), CAPTION_LENGTH):
            piece = word.text[i : i + CAPTION_LENGTH]
            # 긴 단어를 나누면 뒤 조각의 시각은 글자 수로 짐작한다
            seconds = word.start - spoken.start + (word.end - word.start) * i / len(word.text)
            start = round(seconds * FPS)
            if not words:
                words.append((piece, 0))
            elif words[-1][1] < start < frames:
                words.append((piece, start))
            else:  # 보일 틈이 없으면 앞 단어에 붙인다. 문장부호만 있는 단어는 길이가 0일 수 있다
                words[-1] = (f"{words[-1][0]}{'' if i else ' '}{piece}", words[-1][1])
    # 쉬는 곳에서 나누고, 한 토막 안에서는 길이를 고르게 한 뒤, 너무 짧은 것은 이웃과 합친다
    clauses: list[list[_Piece]] = [[]]
    for one in words:
        clauses[-1].append(one)
        if one[0][-1] in ".?!,":
            clauses.append([])
    parts = _join([part for clause in clauses for part in _even(clause)])
    ends = [*(start for _, start in parts[1:]), frames]
    return [
        {"text": text, "from": start, "to": end}
        for (text, start), end in zip(parts, ends, strict=True)
    ]


def _join(pieces: list[_Piece]) -> list[_Piece]:
    """자막 하나에 들어가면 이웃과 잇는다. 문장이 끝나면 잇지 않는다."""
    done: list[_Piece] = []
    for text, start in pieces:
        longer = f"{done[-1][0]} {text}" if done else ""
        if done and done[-1][0][-1] not in ".?!" and len(longer) <= CAPTION_LENGTH:
            done[-1] = (longer, done[-1][1])
        else:
            done.append((text, start))
    return done


def _clings(before: str, after: str) -> bool:
    """붙여 읽는 두 말인가. "API 키를", "올라가는 건" 같은 것이다."""
    return bool(_LEANS_ON.fullmatch(before) or _LEANS_BACK.match(after))


def _even(clause: list[_Piece]) -> list[_Piece]:
    """자막 수와 어색하게 끊은 곳이 가장 적은 것 중에서 길이가 가장 고르게 나눈다."""
    # 자막 수+어색한 곳, 명사에서 끊은 수, 길이 제곱의 합, 자막
    best: list[tuple[int, int, int, list[_Piece]]] = [(0, 0, 0, [])]
    for end in range(1, len(clause) + 1):
        options = []
        for begin, (count, bare, squares, parts) in enumerate(best):
            text = " ".join(text for text, _ in clause[begin:end])
            if len(text) <= CAPTION_LENGTH or begin == end - 1:
                part = (text, clause[begin][1])
                split = begin > 0 and _clings(clause[begin - 1][0], clause[begin][0])
                noun = begin > 0 and not _CLOSED.fullmatch(clause[begin - 1][0])
                cost = count + 1 + split + noun
                options.append((cost, bare + noun, squares + len(text) ** 2, [*parts, part]))
        best.append(min(options))
    return best[-1][3]


def make_video(
    timeline: dict[str, Any],
    audio: Sequence[Path],
    run_id: str,
    version: int,
    folder: Path = Path("videos"),
    *,
    media_observer: MediaObserver | None = None,
) -> Video:
    """{folder}/{run_id}/video-vNNN.mp4를 만든다. audio는 장면 순서대로 하나씩이다.

    같은 시간표와 음성으로 다시 부르면 이미 만든 영상을 확인하고 돌려준다. 같은 버전에 다른 영상은
    만들지 않는다. 오류가 나면 완성된 이름의 영상은 남지 않는다. 승인 전 영상이라 본인만 읽을 수
    있고, 만들었을 때의 해시를 옆의 video-vNNN.sha256에 적어 둔다.
    """
    # 음성(M01)과 같은 폴더를 쓴다. Windows와 macOS에서는 대소문자만 다르면 같은 폴더다
    if not re.fullmatch(r"[a-z0-9_-]+", run_id) or version < 1:
        raise FatalError("실행 ID나 영상 버전이 파일 이름으로 쓸 수 없는 값입니다.")
    scenes = timeline["scenes"]
    if len(audio) != len(scenes):
        raise FatalError(f"장면은 {len(scenes)}개인데 음성은 {len(audio)}개입니다.")
    voices = [
        _voice(path, scene, n)
        for n, (scene, path) in enumerate(zip(scenes, audio, strict=True), start=1)
    ]
    frames = [scene["frames"] for scene in scenes]
    # 무엇으로 만든 영상인지 파일 안에 적어 두고 다시 실행할 때 비교한다. 음성의 해시도 들어 있다
    source = hashlib.sha256(json.dumps(timeline, sort_keys=True).encode()).hexdigest()
    target = folder / run_id / f"video-v{version:03}.mp4"
    if target.exists():
        return _made_before(target, sum(frames), source, media_observer)

    make_private_folder(target.parent)
    with TemporaryDirectory(dir=target.parent, prefix=".making-") as name:
        work = Path(name)
        silent, done = work / "silent.mp4", work / "done.mp4"
        with measure_video_stage(VideoStage.REMOTION, media_observer=media_observer):
            _render(timeline, sum(frames), work / "timeline.json", silent)
        # 그리는 동안 원래 파일이 바뀌어도 확인한 음성을 쓴다
        checked = [work / f"{n:03}.wav" for n in range(1, len(voices) + 1)]
        for path, voice in zip(checked, voices, strict=True):
            path.write_bytes(voice)
        with measure_video_stage(VideoStage.FFMPEG_SOUND, media_observer=media_observer):
            _add_sound(silent, checked, frames, source, done)
        done = _fit_upload(done, sum(frames), source, media_observer)
        if problem := _problem(done, sum(frames), source, media_observer):
            raise RetryableError(problem)
        sha256, note = _hash(done), work / "sha256"
        note.write_text(sha256, encoding="ascii")
        for path in (done, note):
            path.chmod(0o600)
        try:
            os.link(done, target)  # 그사이 다른 쪽이 만들었으면 덮어쓰지 않고 실패한다
        except FileExistsError:
            return _made_before(target, sum(frames), source, media_observer)
        # 영상을 둔 쪽만 적는다. 그 직전에 꺼지면 기록이 없어 다음에 사람이 확인한다
        os.replace(note, target.with_suffix(".sha256"))
    return Video(target, sha256)


def _voice(path: Path, scene: dict[str, Any], number: int) -> bytes:
    try:
        voice = path.read_bytes()
    except FileNotFoundError:
        raise FatalError(f"{number}번째 장면의 음성 파일이 없습니다.") from None
    if hashlib.sha256(voice).hexdigest() != scene["audio_sha256"]:
        raise FatalError(f"{number}번째 장면의 음성이 시간표를 만들 때와 다릅니다.")
    try:
        with wave.open(io.BytesIO(voice)) as wav:
            frames = wav.getnframes() / wav.getframerate() * FPS
            size = wav.getnframes() * wav.getnchannels() * wav.getsampwidth()
            whole = len(wav.readframes(wav.getnframes())) == size
    except (wave.Error, EOFError):
        raise FatalError(f"{number}번째 장면의 음성을 WAV로 읽을 수 없습니다.") from None
    if not whole:  # 뒤가 잘려도 헤더에는 원래 길이가 남는다
        raise FatalError(f"{number}번째 장면의 음성이 중간에 잘렸습니다.")
    # 길면 ffmpeg가 뒤를 자르고 짧으면 무음으로 채운다. 마지막 자막은 반올림한 프레임에 끝난다
    if abs(frames - scene["captions"][-1]["to"]) > 1:
        raise FatalError(f"{number}번째 장면의 음성 길이가 시간표와 다릅니다.")
    return voice


def _render(timeline: dict[str, Any], frames: int, file: Path, output: Path) -> None:
    seconds = RENDER_SECONDS + frames * FRAME_SECONDS
    file.write_text(json.dumps(timeline), encoding="utf-8")
    args = ["node", "render.mjs", str(file.resolve()), str(output.resolve())]
    # 시간이 지나면 render.mjs가 브라우저까지 닫고 스스로 끝난다. 여기서는 그것도 안 될 때 멈춘다
    done = _run([*args, str(seconds)], seconds + 30, cwd=_REMOTION)
    if done.returncode == _DOES_NOT_FIT:
        raise DoesNotFitError("콘티의 글이 길어 화면에 다 들어가지 않습니다. 콘티를 줄여야 합니다.")
    if done.returncode:
        raise RetryableError(f"화면을 그리지 못했습니다 (종료 코드 {done.returncode}).")


def _add_sound(
    silent: Path, audio: Sequence[Path], frames: Sequence[int], source: str, output: Path
) -> None:
    inputs = [arg for path in (silent, *audio) for arg in ("-i", str(path))]
    # 장면 길이에 맞춰 뒤를 무음으로 채운 뒤 이어 붙인다
    padded = [
        f"[{n}:a:0]aresample=48000,aformat=channel_layouts=stereo,"
        f"apad,atrim=end_sample={count * 48000 // FPS}[a{n}]"
        for n, count in enumerate(frames, start=1)
    ]
    joined = "".join(f"[a{n}]" for n in range(1, len(frames) + 1))
    graph = ";".join([*padded, f"{joined}concat=n={len(frames)}:v=0:a=1[sound]"])
    done = _run(
        ["ffmpeg", "-v", "error", "-nostdin", *inputs, "-filter_complex", graph]
        + ["-map", "0:v:0", "-map", "[sound]", "-map_metadata", "-1"]
        + ["-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
        + ["-metadata", f"comment={source}", str(output)],
        FFMPEG_SECONDS,
    )
    if done.returncode:
        raise RetryableError(f"소리를 합치지 못했습니다 (종료 코드 {done.returncode}).")


def _fit_upload(
    path: Path, frames: int, source: str, media_observer: MediaObserver | None = None
) -> Path:
    if path.stat().st_size <= MAX_VIDEO_BYTES:
        return path

    # 컨테이너 여유 5%와 AAC 160kbps를 빼고 화면에 남은 비트율을 배정한다.
    bitrate = MAX_VIDEO_BYTES * 95 * 8 * FPS // (100 * frames) - 160_000
    output = path.with_name("compressed.mp4")
    streams = _probe(path).get("streams", [])
    picture: dict[str, Any] = next((s for s in streams if s.get("codec_type") == "video"), {})
    colors = []
    for key, flag in (
        ("color_space", "-colorspace"),
        ("color_transfer", "-color_trc"),
        ("color_primaries", "-color_primaries"),
        ("color_range", "-color_range"),
    ):
        if picture.get(key) and picture[key] != "unknown":
            colors.extend([flag, picture[key]])
    with measure_video_stage(VideoStage.COMPRESSION, media_observer=media_observer):
        result = _run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-i",
                str(path),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:a",
                "copy",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-b:v",
                str(bitrate),
                *colors,
                "-movflags",
                "+faststart",
                "-metadata",
                f"comment={source}",
                str(output),
            ],
            FFMPEG_SECONDS,
        )
        if result.returncode or not output.is_file():
            raise RetryableError("영상 용량을 줄이지 못했습니다. 다시 제작해 주세요.")
        if output.stat().st_size > MAX_VIDEO_BYTES:
            raise DoesNotFitError(
                "압축 후에도 100 MB를 초과합니다. 장면을 줄여 다시 제작해 주세요."
            )
    return output


def _problem(path: Path, frames: int, source: str, media_observer: MediaObserver | None) -> str:
    with measure_video_stage(VideoStage.FINAL_QUALITY, media_observer=media_observer) as quality:
        problem = _quality_problem(path, frames, source)
        quality.rejected = bool(problem)
    if problem:
        return problem
    with measure_video_stage(VideoStage.TILE_CHECK, media_observer=media_observer) as tiles:
        problem = _check_tiles(path, frames)
        tiles.rejected = bool(problem)
    return problem


def _quality_problem(path: Path, frames: int, source: str) -> str:
    """규격이 다르거나 장면이 빠졌으면 무엇이 다른지. 검사하지 못했으면 RetryableError다."""
    info = _probe(path, "-count_frames")
    streams = info.get("streams", [])
    kinds = sorted(str(stream.get("codec_type")) for stream in streams)
    if kinds != ["audio", "video"]:
        return "영상에 화면과 소리가 하나씩 있지 않습니다."
    sound, picture = sorted(streams, key=lambda stream: str(stream["codec_type"]))
    wanted = {
        "codec_name": "h264",
        "width": WIDTH,
        "height": HEIGHT,
        "pix_fmt": "yuv420p",
        "avg_frame_rate": f"{FPS}/1",
        "nb_read_frames": str(frames),
    }
    wrong = [name for name, value in wanted.items() if picture.get(name) != value]
    if sound.get("codec_name") != "aac":
        wrong.append("audio codec_name")
    if abs(float(sound.get("duration", 0)) - frames / FPS) > 0.1:
        wrong.append("audio duration")
    if info.get("format", {}).get("tags", {}).get("comment") != source:
        wrong.append("source")
    if wrong:
        return f"만든 영상이 규격과 다릅니다: {', '.join(wrong)}"
    return ""


def _check_tiles(path: Path, frames: int) -> str:
    """상단 약 413px이 세로로 반복된 캡처를 찾는다. 새 파일과 재개 파일에 같이 적용한다."""
    width, height = 32, 192
    size = width * height
    done = _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-xerror",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-vf",
            f"scale={width}:{height},format=gray",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(frames),
            "-f",
            "rawvideo",
            "-",
        ],
        FFMPEG_SECONDS,
    )
    if done.returncode or len(done.stdout) != size * frames:
        raise RetryableError("영상의 전체 프레임을 검사하지 못했습니다.")

    # 1920행을 192행으로 줄이면 반복 간격은 41행이다. 절반 간격에서도
    # 비슷한 단색 화면은 제외한다. 3칸씩 읽어 행마다 다른 열을 비교한다.
    def difference(frame: bytes, rows: int) -> float:
        offset = width * rows
        samples = range(0, size - offset, 3)
        return sum(abs(frame[i] - frame[i + offset]) for i in samples) / len(samples)

    for start in range(0, len(done.stdout), size):
        frame = done.stdout[start : start + size]
        if difference(frame, 41) < 3 and difference(frame, 20) > 8:
            return f"영상의 {start // size + 1}번째 프레임에서 화면 상단이 반복됩니다."
    return ""


def _made_before(
    target: Path, frames: int, source: str, media_observer: MediaObserver | None
) -> Video:
    with measure_video_stage(VideoStage.REUSE, media_observer=media_observer):
        note, sha256 = target.with_suffix(".sha256"), _hash(target)
        if not note.exists() or note.read_text(encoding="ascii") != sha256:
            raise ManualRequiredError(
                f"{target.name}이 만든 뒤에 바뀌었는지 사람이 확인해야 합니다."
            )
        if target.stat().st_size > MAX_VIDEO_BYTES:
            raise ManualRequiredError(
                "저장 영상이 100 MB를 초과합니다. 기존 파일을 보존하고 관리자에게 문의하세요. "
                "같은 판본은 재개할 수 없습니다."
            )
        if _problem(target, frames, source, media_observer):
            raise FatalError(
                f"{target.name}이 이미 있는데 내용이 다릅니다. 영상 버전을 올려 다시 만드세요."
            )
        return Video(target, sha256)


def _hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _probe(path: Path, *options: str) -> dict[str, Any]:
    args = ["ffprobe", "-v", "error", *options, "-show_streams", "-show_format"]
    done = _run([*args, "-of", "json", str(path)], FFMPEG_SECONDS)
    if done.returncode:
        raise RetryableError("파일을 검사하지 못했습니다.")
    info: dict[str, Any] = json.loads(done.stdout)
    return info


def _run(
    args: list[str], seconds: int, cwd: Path | None = None
) -> subprocess.CompletedProcess[bytes]:
    """출력에는 콘티 글이 섞일 수 있어 오류에 싣지 않는다."""
    env = {name: os.environ[name] for name in _ENV if name in os.environ}
    try:
        return subprocess.run(args, capture_output=True, timeout=seconds, cwd=cwd, env=env)
    except subprocess.TimeoutExpired:
        raise RetryableError(f"{args[0]}이 {seconds}초 안에 끝나지 않았습니다.") from None
    except OSError as error:
        raise FatalError(f"{args[0]}을 실행하지 못했습니다: {type(error).__name__}") from None

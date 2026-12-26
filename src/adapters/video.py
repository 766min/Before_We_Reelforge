"""콘티와 장면별 음성으로 세로 영상을 만든다. 화면은 Remotion이 그리고 소리는 ffmpeg가 합친다."""

import hashlib
import json
import math
import os
import re
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from common.exceptions import FatalError, RetryableError
from storyboard.pilot import validate_saved

# 임시값. 영상 규격은 팀에서 아직 정하지 않았다 (BEF-5)
WIDTH, HEIGHT, FPS = 1080, 1920, 30
PAUSE = 0.4  # 장면이 바뀌기 전에 쉬는 시간(초)
CAPTION_LENGTH = 32  # 말풍선 하나에 넣는 최대 글자 수. 세 줄까지 들어간다

RENDER_SECONDS = 900
FFMPEG_SECONDS = 300
_REMOTION = Path(__file__).parents[2] / "remotion"
_DOES_NOT_FIT = 2  # render.mjs의 종료 코드
# 앱의 키가 다른 프로그램으로 넘어가지 않게 필요한 것만 넘긴다
_ENV = ("PATH", "HOME", "SYSTEMROOT", "USERPROFILE", "LOCALAPPDATA", "TEMP", "TMP")


@dataclass(frozen=True)
class Video:
    path: Path
    sha256: str


def make_video(
    storyboard: dict[str, Any],
    audio: Sequence[Path],
    run_id: str,
    version: int,
    folder: Path = Path("videos"),
) -> Video:
    """{folder}/{run_id}/video-vNNN.mp4를 만든다. audio는 장면 순서대로 하나씩이다.

    같은 콘티와 음성으로 다시 부르면 이미 만든 영상을 확인하고 돌려준다. 같은 버전에 다른 영상은
    만들지 않는다. 오류가 나면 완성된 이름의 파일은 남지 않는다.
    """
    if not re.fullmatch(r"\w[\w.-]*", run_id) or version < 1:
        raise FatalError("실행 ID나 영상 버전이 파일 이름으로 쓸 수 없는 값입니다.")
    try:
        board = validate_saved(storyboard)
    except ValueError:
        raise FatalError("저장한 콘티의 형식이나 내용이 다릅니다.") from None
    if len(audio) != len(board.scenes):
        raise FatalError(f"장면은 {len(board.scenes)}개인데 음성은 {len(audio)}개입니다.")

    lengths = [_audio_seconds(path, n) for n, path in enumerate(audio, start=1)]
    frames = [math.ceil((seconds + PAUSE) * FPS) for seconds in lengths]
    props = {
        "speaker": board.speaker_id,
        "width": WIDTH,
        "height": HEIGHT,
        "fps": FPS,
        "scenes": [
            {
                "subtitle": scene.subtitle,
                "visual": scene.visual.model_dump(),
                "frames": count,
                "captions": captions(scene.narration, round(seconds * FPS)),
            }
            for scene, seconds, count in zip(board.scenes, lengths, frames, strict=True)
        ],
    }
    source = _source(props, audio)
    target = folder / run_id / f"video-v{version:03}.mp4"
    if target.exists():
        return _made_before(target, sum(frames), source)

    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".making-") as name:
        work = Path(name)
        silent, done = work / "silent.mp4", work / "done.mp4"
        _render(props, work / "props.json", silent)
        _add_sound(silent, audio, frames, source, done)
        _check(done, sum(frames), source)
        try:
            os.link(done, target)  # 그사이 다른 쪽이 만들었으면 덮어쓰지 않고 실패한다
        except FileExistsError:
            return _made_before(target, sum(frames), source)
    return _video(target)


def captions(narration: str, frames: int) -> list[dict[str, Any]]:
    """대사를 말풍선에 들어갈 만큼 나누고, 글자 수에 맞춰 시간을 나눈다."""
    # shortcut: 장면 안에서의 시간은 짐작이다. 음성(M01)이 문장별 시간을 주면 그 값으로 바꾼다
    parts: list[str] = []
    for word in narration.split():
        same_sentence = parts and parts[-1][-1] not in ".?!"
        if same_sentence and len(parts[-1]) + 1 + len(word) <= CAPTION_LENGTH:
            parts[-1] += f" {word}"
        else:
            parts += [word[i : i + CAPTION_LENGTH] for i in range(0, len(word), CAPTION_LENGTH)]
    total = sum(map(len, parts))
    ends = [round(frames * spoken / total) for spoken in accumulate(map(len, parts))]
    return [
        {"text": text, "from": start, "to": end}
        for text, start, end in zip(parts, [0, *ends[:-1]], ends, strict=True)
    ]


def _source(props: dict[str, Any], audio: Sequence[Path]) -> str:
    """무엇으로 만든 영상인지. 파일 안에 적어 두고 다시 실행할 때 비교한다."""
    digest = hashlib.sha256(json.dumps(props, sort_keys=True).encode())
    for path in audio:
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _render(props: dict[str, Any], props_file: Path, output: Path) -> None:
    props_file.write_text(json.dumps(props), encoding="utf-8")
    args = ["node", "render.mjs", str(props_file.resolve()), str(output.resolve())]
    # 시간이 지나면 render.mjs가 브라우저까지 닫고 스스로 끝난다. 여기서는 그것도 안 될 때 멈춘다
    done = _run([*args, str(RENDER_SECONDS)], RENDER_SECONDS + 30, cwd=_REMOTION)
    if done.returncode == _DOES_NOT_FIT:
        raise FatalError("콘티의 글이 길어 화면에 다 들어가지 않습니다. 콘티를 줄여야 합니다.")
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


def _check(path: Path, frames: int, source: str) -> None:
    """규격이 다르거나 장면이 빠진 영상은 다음 단계로 넘기지 않는다."""
    info = _probe(path, "-count_frames")
    streams = info.get("streams", [])
    kinds = sorted(str(stream.get("codec_type")) for stream in streams)
    if kinds != ["audio", "video"]:
        raise RetryableError("영상에 화면과 소리가 하나씩 있지 않습니다.")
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
        raise RetryableError(f"만든 영상이 규격과 다릅니다: {', '.join(wrong)}")


def _made_before(target: Path, frames: int, source: str) -> Video:
    try:
        _check(target, frames, source)
    except RetryableError:
        raise FatalError(
            f"{target.name}이 이미 있는데 내용이 다릅니다. 영상 버전을 올려 다시 만드세요."
        ) from None
    return _video(target)


def _video(path: Path) -> Video:
    return Video(path, hashlib.sha256(path.read_bytes()).hexdigest())


def _audio_seconds(path: Path, number: int) -> float:
    if not path.is_file():
        raise FatalError(f"{number}번째 장면의 음성 파일이 없습니다.")
    try:
        info = _probe(path, "-select_streams", "a:0")
        seconds = float(info["format"]["duration"]) if info["streams"] else 0
    except (RetryableError, LookupError, ValueError):
        seconds = 0
    if not 0 < seconds < math.inf:
        raise FatalError(f"{number}번째 장면의 음성을 읽을 수 없거나 길이가 0입니다.")
    return seconds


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

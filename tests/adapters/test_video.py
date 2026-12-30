"""콘티와 음성으로 영상을 만든다. 여기서는 node와 ffmpeg를 흉내 낸다.

실제로 그리는 것은 CI의 image 작업이 scripts/check_video.py로 확인한다.
"""

import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import wave
from asyncio import CancelledError
from collections.abc import Callable
from itertools import count
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Never

import pytest

from adapters import video
from adapters.video import BACKGROUNDS, Video, choose_background, make_timeline, make_video
from common.exceptions import (
    DoesNotFitError,
    FatalError,
    ManualRequiredError,
    ReelforgeError,
    RetryableError,
)
from storyboard.pilot import Storyboard, to_saved

SECRET = "비공개 대사"
SCENES: list[dict[str, Any]] = [
    {"visual_type": "title_card", "visual": {}},
    {
        "visual_type": "diagram",
        "visual": {"kind": "flow", "steps": ["하나"], "highlight_steps": [1]},
    },
    {
        "visual_type": "code",
        "visual": {"language": "bash", "code": "a\nb", "highlight_lines": [1]},
    },
]


def storyboard(narration: str = f"{SECRET}다.") -> dict[str, Any]:
    text = {"narration": narration, "subtitle": "강조", "screen": "설명", "evidence_refs": []}
    board = Storyboard.model_validate(
        {
            "status": "OK",
            "hook_type": "question",
            "title": "제목",
            "caption": "본문",
            "scenes": [{**text, **scene} for scene in SCENES],
        }
    )
    return to_saved(
        board, candidate_id="r-doldori", version=1, speaker_id="doldori", persona_version="d@1"
    )


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def sound(level: int, seconds: float) -> bytes:
    file = io.BytesIO()
    with wave.open(file, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(100)
        wav.writeframes(bytes([level, 0]) * round(seconds * 100))
    return file.getvalue()


SOUNDS = [sound(1, 2.0), sound(2, 3.01), sound(3, 1.5)]


def make(board: dict[str, Any], timings: dict[str, Any]) -> dict[str, Any]:
    content = json.dumps(timings, ensure_ascii=False).encode()
    return make_timeline(board, content, sha256(content), "cafe")


def voice(board: dict[str, Any], *seconds: float) -> dict[str, Any]:
    """M01이 남기는 timings.json. 단어마다 같은 시간씩 말한 것으로 한다."""
    scenes: list[dict[str, Any]] = []
    start = 0.0
    for scene, length in zip(board["scenes"], seconds, strict=True):
        words = scene["narration"].split()
        times = [round(start + length * n / len(words), 3) for n in range(len(words) + 1)]
        spoken = [
            {"text": text, "start": a, "end": b}
            for text, a, b in zip(words, times, times[1:], strict=False)
        ]
        scenes.append(
            {
                "scene_id": scene["scene_id"],
                "audio": f"{len(scenes) + 1}.wav",
                "audio_sha256": sha256(SOUNDS[len(scenes)]),  # audio 픽스처가 쓰는 내용
                "start": times[0],
                "end": times[-1],
                "words": spoken,
            }
        )
        start += length
    same = {name: board[name] for name in ("candidate_id", "version", "content_sha256")}
    return {**same, "duration": round(start, 3), "scenes": scenes}


def timeline(narration: str = f"{SECRET}다.") -> dict[str, Any]:
    board = storyboard(narration)
    return make(board, voice(board, 2.0, 3.01, 1.5))


def captions(narration: str, *words: tuple[float, float], end: float) -> list[tuple[str, int, int]]:
    """둘째 장면에서 이 시각에 말했을 때의 자막. 시각은 장면이 시작한 뒤의 초로 쓴다."""
    board = storyboard(narration)
    timings = voice(board, 2.0, end, 1.5)
    for word, (start, stop) in zip(timings["scenes"][1]["words"], words, strict=True):
        word |= {"start": 2.0 + start, "end": 2.0 + stop}
    made = make(board, timings)["scenes"][1]["captions"]
    return [(caption["text"], caption["from"], caption["to"]) for caption in made]


class Tools:
    """node, ffmpeg, ffprobe 대신 부른 것을 적어 두고 정해 둔 답을 준다."""

    def __init__(self) -> None:
        self.exits: dict[str, int] = {}
        self.picture: dict[str, Any] = {}
        self.sound: dict[str, Any] = {}
        self.streams: list[dict[str, Any]] | None = None
        self.props: dict[str, Any] = {}
        self.calls: list[list[str]] = []
        self.seconds: list[int] = []
        self.mixed: list[bytes] = []
        self.tail = ""  # 출처와 규격은 같고 바이트만 다른 영상을 만든다
        self.tiles: dict[int, bytes] = {}
        self.decoded_frames = 232
        self.while_rendering: Callable[[], object] = lambda: None

    def __call__(
        self, args: list[str], seconds: int, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        self.seconds.append(seconds)
        answer: dict[str, Any] = {}
        if args[0] == "node":
            self.props = json.loads(Path(args[2]).read_text(encoding="utf-8"))
            Path(args[3]).write_bytes(b"silent")
            self.while_rendering()
        elif args[0] == "ffmpeg" and "rawvideo" in args:
            plain = bytes(32 * 192)
            data = b"".join(self.tiles.get(i, plain) for i in range(self.decoded_frames))
            return subprocess.CompletedProcess(args, 0, data, b"")
        elif "libx264" in args:
            assert args[args.index("-c:a") + 1] == "copy"
            Path(args[-1]).write_bytes(Path(args[args.index("-i") + 1]).read_bytes()[:64])
            return subprocess.CompletedProcess(args, self.exits.get("libx264", 0), b"", b"")
        elif args[0] == "ffmpeg":
            source = args[args.index("-metadata") + 1].removeprefix("comment=")
            Path(args[-1]).write_bytes((source + self.tail).encode())
            self.mixed = [Path(args[i + 1]).read_bytes() for i, a in enumerate(args) if a == "-i"]
        else:
            answer = self._finished(Path(args[-1]))
        done = json.dumps(answer).encode()
        return subprocess.CompletedProcess(args, self.exits.get(args[0], 0), done, SECRET.encode())

    def _finished(self, path: Path) -> dict[str, Any]:
        frames = 72 + 103 + 57
        picture = {
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1080,
            "height": 1920,
            "pix_fmt": "yuv420p",
            "avg_frame_rate": "30/1",
            "nb_read_frames": str(frames),
        }
        sound = {"codec_type": "audio", "codec_name": "aac", "duration": str(frames / 30)}
        streams = [{**picture, **self.picture}, {**sound, **self.sound}]
        return {
            "streams": streams if self.streams is None else self.streams,
            "format": {"tags": {"comment": path.read_bytes().decode().split("|")[0]}},
        }

    def count(self, name: str) -> int:
        return sum(call[0] == name for call in self.calls)


@pytest.fixture
def tools(monkeypatch: pytest.MonkeyPatch) -> Tools:
    fake = Tools()
    monkeypatch.setattr(video, "_run", fake)
    return fake


@pytest.fixture
def audio(tmp_path: Path) -> list[Path]:
    paths = [tmp_path / f"{n}.wav" for n in (1, 2, 3)]
    for path, content in zip(paths, SOUNDS, strict=True):
        path.write_bytes(content)
    return paths


def files(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.rglob("*") if path.is_file())


def test_video_is_saved_where_the_next_step_reads_it(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    made = make_video(timeline(), audio, "run-1", 2, tmp_path / "videos")

    assert made.path == tmp_path / "videos" / "run-1" / "video-v002.mp4"
    assert made.sha256 == hashlib.sha256(made.path.read_bytes()).hexdigest()
    assert files(tmp_path / "videos") == ["video-v002.mp4", "video-v002.sha256"]


def test_each_scene_lasts_as_long_as_its_voice(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    make_video(timeline(), audio, "run-1", 1, tmp_path)

    scenes = tools.props["scenes"]
    # 음성에 0.4초를 더하고, 끝소리가 잘리지 않게 올림한다
    assert [scene["frames"] for scene in scenes] == [72, 103, 57]
    assert [scene["captions"][-1]["to"] for scene in scenes] == [60, 90, 45]
    mixed = next(call for call in tools.calls if call[0] == "ffmpeg")
    assert tools.mixed == [b"silent", *SOUNDS]
    graph = mixed[mixed.index("-filter_complex") + 1]
    assert [f"end_sample={frames * 1600}[a" in graph for frames in (72, 103, 57)] == [True] * 3


def test_longer_video_gets_more_time_to_render(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    make_video(timeline(), audio, "run-1", 1, tmp_path)

    # 232장이면 준비 180초에 한 장마다 1초를 더한다. 스스로 끝나지 않을 때만 밖에서 멈춘다
    assert (tools.calls[0][-1], tools.seconds[0]) == ("412", 442)


def test_screen_gets_only_what_viewers_see(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    make_video(timeline(), audio, "run-1", 1, tmp_path)

    assert (tools.props["speaker"], tools.props["background"]) == ("doldori", "cafe")
    assert [scene["visual"] for scene in tools.props["scenes"]] == [s["visual"] for s in SCENES]
    assert tools.props["scenes"][0].keys() == {
        *("subtitle", "visual", "frames", "captions", "audio_sha256", "direction")
    }


@pytest.mark.parametrize("run_id", ["", "..", "a.", "a/b", "a\\b", "a b", "a\n", "Run-1"])
def test_run_id_cannot_leave_the_folder(
    tools: Tools, audio: list[Path], tmp_path: Path, run_id: str
) -> None:
    with pytest.raises(FatalError, match="실행 ID"):
        make_video(timeline(), audio, run_id, 1, tmp_path / "videos")
    assert not (tmp_path / "videos").exists()


def test_version_starts_at_one(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    with pytest.raises(FatalError, match="버전"):
        make_video(timeline(), audio, "run-1", 0, tmp_path)


def test_every_scene_needs_a_voice(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    for paths in (audio[:2], [*audio, audio[0]], []):
        with pytest.raises(FatalError, match="장면은 3개"):
            make_video(timeline(), paths, "run-1", 1, tmp_path)
    audio[1].unlink()
    with pytest.raises(FatalError, match="2번째 장면의 음성 파일이 없습니다"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert tools.count("node") == 0


def test_voice_changed_after_the_timeline_is_rejected(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    made = timeline()
    with pytest.raises(FatalError, match="1번째 장면의 음성이 시간표를"):
        make_video(made, [audio[1], audio[0], audio[2]], "run-1", 1, tmp_path)
    audio[1].write_bytes(b"other voice")
    with pytest.raises(FatalError, match="2번째 장면의 음성이 시간표를"):
        make_video(made, audio, "run-1", 1, tmp_path)
    assert tools.calls == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (sound(2, 3.04), "2번째 장면의 음성 길이가"),  # 두면 끝이 잘린다
        (sound(2, 2.96), "2번째 장면의 음성 길이가"),  # 두면 나머지가 무음이 된다
        (SOUNDS[1][:-2], "2번째 장면의 음성이 중간에 잘렸"),  # 헤더의 길이는 그대로다
        (b"not a wav", "2번째 장면의 음성을 WAV로"),
    ],
    ids=["long", "short", "cut", "not wav"],
)
def test_voice_unlike_its_timeline_is_not_rendered(
    tools: Tools, audio: list[Path], tmp_path: Path, content: bytes, message: str
) -> None:
    made = timeline()
    audio[1].write_bytes(content)
    made["scenes"][1]["audio_sha256"] = sha256(content)
    with pytest.raises(FatalError, match=message):
        make_video(made, audio, "run-1", 1, tmp_path)
    assert tools.calls == []


@pytest.mark.parametrize("seconds", [2.97, 3.03])
def test_voice_within_a_frame_of_its_timeline_is_rendered(
    tools: Tools, audio: list[Path], tmp_path: Path, seconds: float
) -> None:
    made = timeline()  # 둘째 장면의 자막은 90프레임에 끝난다
    audio[1].write_bytes(sound(2, seconds))
    made["scenes"][1]["audio_sha256"] = sha256(sound(2, seconds))
    make_video(made, audio, "run-1", 1, tmp_path)
    assert tools.count("node") == 1


def test_voice_changed_while_rendering_is_not_used(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    tools.while_rendering = lambda: audio[1].write_bytes(b"other voice")
    make_video(timeline(), audio, "run-1", 1, tmp_path / "videos")
    assert tools.mixed == [b"silent", *SOUNDS]
    assert files(tmp_path / "videos") == ["video-v001.mp4", "video-v001.sha256"]


@pytest.mark.parametrize(
    ("tool", "code", "error", "message", "kind"),
    [
        ("node", 2, FatalError, "화면에 다 들어가지 않습니다", "does_not_fit"),
        ("node", 1, RetryableError, "화면을 그리지 못했습니다", "retryable"),
        ("node", 3, RetryableError, "종료 코드 3", "retryable"),
        ("ffmpeg", 1, RetryableError, "소리를 합치지 못했습니다", "retryable"),
    ],
)
def test_failure_leaves_no_video(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    code: int,
    error: type[ReelforgeError],
    message: str,
    kind: str,
) -> None:
    tools.exits[tool] = code
    caplog.set_level(logging.INFO, logger="adapters.video")
    with pytest.raises(error, match=message) as raised:
        make_video(timeline(), audio, "run-1", 1, tmp_path / "videos")
    assert SECRET not in str(raised.value)
    assert files(tmp_path / "videos") == []
    stage = "remotion" if tool == "node" else "ffmpeg_sound"
    messages = capsys.readouterr().err.splitlines()
    assert re.fullmatch(
        rf"video_stage stage={stage} duration_ms=\d+ error_kind={kind}",
        messages[-1],
    )
    assert len(messages) == (1 if tool == "node" else 2)


@pytest.mark.parametrize("ffmpeg_exit", [0, 1])
def test_logging_failure_preserves_the_render_result(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ffmpeg_exit: int,
) -> None:
    attempts = 0
    seen: list[str] = []

    def observe(stage: str, outcome: str, duration: float | None) -> None:
        seen.append(stage)

    class BrokenStream(io.StringIO):
        def write(self, text: str) -> int:
            nonlocal attempts
            attempts += 1
            raise OSError("cannot write log")

    caplog.set_level(logging.INFO, logger="adapters.video")
    monkeypatch.setattr(sys, "stderr", BrokenStream())
    tools.exits["ffmpeg"] = ffmpeg_exit
    if ffmpeg_exit:
        with pytest.raises(RetryableError, match="소리를 합치지 못했습니다"):
            make_video(timeline(), audio, "run-1", 1, tmp_path, media_observer=observe)
    else:
        assert make_video(
            timeline(), audio, "run-1", 1, tmp_path, media_observer=observe
        ).path.is_file()
    assert attempts == (2 if ffmpeg_exit else 4)
    assert seen == ["remotion", "ffmpeg_sound"] + (
        [] if ffmpeg_exit else ["final_quality", "tile_check"]
    )
    assert tools.count("node") == 1


def test_failing_file_logger_cannot_expose_the_business_exception(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    private_path = tmp_path / "private-render-input"
    private_error = "private render error"
    original = OSError(5, private_error, str(private_path))

    def fail_render() -> None:
        raise original

    def fail_rollover(record: logging.LogRecord) -> bool:
        raise OSError("cannot write log")

    tools.while_rendering = fail_render
    caplog.set_level(logging.INFO, logger="adapters.video")
    monkeypatch.setattr(logging, "raiseExceptions", True)
    logger = logging.getLogger("adapters.video")
    handler = RotatingFileHandler(tmp_path / "video.log", encoding="utf-8")
    monkeypatch.setattr(handler, "shouldRollover", fail_rollover)
    logger.addHandler(handler)
    try:
        with pytest.raises(OSError) as raised:
            make_video(timeline(), audio, "run-1", 1, tmp_path)
    finally:
        logger.removeHandler(handler)
        handler.close()

    assert raised.value is original
    captured = capsys.readouterr().err
    assert re.fullmatch(
        r"video_stage stage=remotion duration_ms=\d+ error_kind=unexpected\n", captured
    )
    assert str(private_path) not in captured
    assert private_error not in captured
    assert "Traceback" not in captured


@pytest.mark.parametrize(
    ("picture", "sound", "wrong"),
    [
        ({"codec_name": "hevc"}, {}, "codec_name"),
        ({"width": 720}, {}, "width"),
        ({"height": 1280}, {}, "height"),
        ({"pix_fmt": "yuv444p"}, {}, "pix_fmt"),
        ({"pix_fmt": "yuvj420p"}, {}, "pix_fmt"),  # Windows에서 색 지정 없이 그리면 나온다
        ({"avg_frame_rate": "24/1"}, {}, "avg_frame_rate"),
        ({"nb_read_frames": "231"}, {}, "nb_read_frames"),  # 한 장이라도 빠지면 안 된다
        ({}, {"codec_name": "mp3"}, "audio codec_name"),
        ({}, {"duration": "7.0"}, "audio duration"),
    ],
)
def test_video_out_of_spec_is_not_handed_over(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    picture: dict[str, Any],
    sound: dict[str, Any],
    wrong: str,
) -> None:
    tools.picture, tools.sound = picture, sound
    with pytest.raises(RetryableError, match=f"규격과 다릅니다: {wrong}$"):
        make_video(timeline(), audio, "run-1", 1, tmp_path / "videos")
    assert files(tmp_path / "videos") == []


@pytest.mark.parametrize("kinds", [["video"], ["audio"], ["audio", "audio", "video"], []])
def test_video_needs_one_picture_and_one_sound(
    tools: Tools, audio: list[Path], tmp_path: Path, kinds: list[str]
) -> None:
    tools.streams = [{"codec_type": kind} for kind in kinds]
    with pytest.raises(RetryableError, match="하나씩"):
        make_video(timeline(), audio, "run-1", 1, tmp_path / "videos")
    assert files(tmp_path / "videos") == []


def test_tiled_title_is_rejected_before_save_and_on_resume(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.INFO, logger="adapters.video")
    # 정상적인 단색 배경과 한 번만 나타나는 제목은 통과한다.
    stripe = bytes([180]) * (32 * 30) + bytes([30]) * (32 * 11)
    tools.tiles[28] = stripe + bytes([180]) * (32 * 151)
    made = make_video(timeline(), audio, "run-1", 1, tmp_path)
    capsys.readouterr()
    tools.tiles[28] = (stripe * 5)[: 32 * 192]
    with pytest.raises(RetryableError, match="반복"):
        make_video(timeline(), audio, "run-1", 2, tmp_path)
    assert not made.path.with_name("video-v002.mp4").exists()
    assert re.fullmatch(
        r"video_stage stage=tile_check duration_ms=\d+ error_kind=rejected",
        capsys.readouterr().err.splitlines()[-1],
    )
    with pytest.raises(FatalError):
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert re.fullmatch(
        r"video_stage stage=reuse duration_ms=\d+ error_kind=fatal",
        capsys.readouterr().err.splitlines()[-1],
    )
    assert hashlib.sha256(made.path.read_bytes()).hexdigest() == made.sha256


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg가 있어야 한다")
@pytest.mark.parametrize(("period", "repeated"), [(192, False), (41, True)])
def test_the_installed_ffmpeg_runs_the_repeat_check(
    period: int, repeated: bool, tmp_path: Path
) -> None:
    """옵션이 없어진 ffmpeg에서는 정상 영상도 멈춘다. 그래서 여기서만 진짜 ffmpeg를 부른다."""
    frame = b"".join(bytes([row % period * (192 // period)]) * 32 for row in range(192))
    made = tmp_path / "made.mkv"
    raw = ["-f", "rawvideo", "-pix_fmt", "gray", "-s", "32x192", "-r", "30", "-i", "-"]
    command = ["ffmpeg", "-v", "error", *raw, "-c:v", "ffv1", str(made)]
    subprocess.run(command, input=frame * 3, check=True)

    assert ("반복" in video._check_tiles(made, 3)) is repeated


def test_incomplete_frame_scan_cannot_pass_qc(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    tools.decoded_frames -= 1
    with pytest.raises(RetryableError, match="프레임"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)


def test_running_again_returns_the_same_video(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = count(0, 1_000_000)
    monkeypatch.setattr(video, "monotonic_ns", clock.__next__)
    caplog.set_level(logging.INFO, logger="adapters.video")
    layout = timeline()
    first = make_video(layout, audio, "run-1", 1, tmp_path)
    assert sorted(capsys.readouterr().err.splitlines()) == [
        f"video_stage stage={stage} duration_ms=1 error_kind=none"
        for stage in ("ffmpeg_sound", "final_quality", "remotion", "tile_check")
    ]
    render_calls = tools.count("node")
    assert make_video(layout, audio, "run-1", 1, tmp_path) == first
    assert tools.count("node") == render_calls == 1
    assert sorted(capsys.readouterr().err.splitlines()) == [
        "video_stage stage=final_quality duration_ms=1 error_kind=none",
        "video_stage stage=reuse duration_ms=5 error_kind=none",
        "video_stage stage=tile_check duration_ms=1 error_kind=none",
    ]


def _edit_video(made: Path) -> None:
    made.write_bytes(made.read_bytes() + b"|other")  # 규격과 적어 둔 출처는 그대로다


def _lose_hash(made: Path) -> None:
    made.with_suffix(".sha256").unlink()


@pytest.mark.parametrize("change", [_edit_video, _lose_hash])
def test_video_changed_after_it_was_made_is_not_used(
    tools: Tools, audio: list[Path], tmp_path: Path, change: Callable[[Path], None]
) -> None:
    change(make_video(timeline(), audio, "run-1", 1, tmp_path).path)
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert tools.count("node") == 1


def test_output_of_a_stopped_run_is_never_accepted(
    tools: Tools, audio: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """다 그리고 꺼진 영상은 확정된 적이 없다. 다시 만든 뒤에 그 파일로 바꿔도 쓰지 않는다."""
    stopped: list[bytes] = []

    def stop(done: Path, target: Path) -> None:
        stopped.append(done.read_bytes())
        raise KeyboardInterrupt

    tools.tail = "|stopped"
    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(os, "link", stop)
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    tools.tail = ""
    made = make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert make_video(timeline(), audio, "run-1", 1, tmp_path) == made

    made.path.write_bytes(stopped[0])
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)


def test_video_without_a_record_waits_for_a_person(
    tools: Tools, audio: list[Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """영상을 두고 해시를 적기 직전에 꺼진 경우."""

    def stop(note: Path, target: Path) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(os, "replace", stop)
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)


def test_finished_video_is_kept_when_it_cannot_be_checked_for_now(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    made = make_video(timeline(), audio, "run-1", 1, tmp_path)
    tools.exits["ffprobe"] = 1
    with pytest.raises(RetryableError, match="검사하지 못했습니다"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    tools.exits.clear()
    assert make_video(timeline(), audio, "run-1", 1, tmp_path) == made
    assert tools.count("node") == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Windows는 폴더의 ACL을 따른다")
def test_unapproved_video_is_private(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    made = make_video(timeline(), audio, "run-1", 1, tmp_path / "videos").path
    assert {path.stat().st_mode & 0o777 for path in made.parent.iterdir()} == {0o600}
    assert made.parent.stat().st_mode & 0o777 == 0o700


def test_other_content_does_not_replace_a_video(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    first = make_video(timeline(), audio, "run-1", 1, tmp_path)
    before = first.path.read_bytes()

    with pytest.raises(FatalError, match="버전을 올려"):
        make_video(timeline("다른 대사다."), audio, "run-1", 1, tmp_path)
    other = timeline()
    audio[0].write_bytes(sound(9, 2.0))
    other["scenes"][0]["audio_sha256"] = sha256(sound(9, 2.0))
    with pytest.raises(FatalError, match="버전을 올려"):
        make_video(other, audio, "run-1", 1, tmp_path)

    assert first.path.read_bytes() == before
    assert make_video(other, audio, "run-1", 2, tmp_path).path != first.path


@pytest.mark.parametrize("tails", [("", "|late", "|late"), ("", "", "")])
def test_first_of_three_runs_is_kept(
    tools: Tools, audio: list[Path], tmp_path: Path, tails: tuple[str, str, str]
) -> None:
    """같은 콘티를 동시에 그려도 먼저 끝난 영상과 그 기록이 남고, 모두 그것을 돌려받는다."""
    first, second, third = tails
    made: list[Video] = []

    def run(tail: str) -> None:
        made.append(make_video(timeline(), audio, "run-1", 1, tmp_path))
        tools.tail = tail  # 다음에 끝나는 작업이 만드는 바이트

    def second_starts() -> None:
        tools.while_rendering = first_runs
        run(third)

    def first_runs() -> None:
        tools.while_rendering = lambda: None
        tools.tail = first
        run(second)

    tools.while_rendering = second_starts
    run("")
    assert made == [made[0]] * 3
    assert tools.count("node") == 3
    assert files(tmp_path / "run-1") == ["video-v001.mp4", "video-v001.sha256"]
    assert make_video(timeline(), audio, "run-1", 1, tmp_path) == made[0]


def test_storyboard_changed_after_saving_is_rejected() -> None:
    board = storyboard()
    timings = voice(board, 2.0, 3.01, 1.5)
    for changed in (board | {"title": SECRET}, board | {"scenes": SECRET}):
        with pytest.raises(FatalError, match="저장한 콘티") as error:
            make(changed, timings)
        assert SECRET not in str(error.value)


@pytest.mark.parametrize(
    "changed",
    [
        {"candidate_id": "r-ieum"},
        {"version": 2},
        {"content_sha256": "0" * 64},
        {"scenes": voice(storyboard(), 2.0, 3.01, 1.5)["scenes"][:2]},
        {"scenes": voice(storyboard(), 2.0, 3.01, 1.5)["scenes"][::-1]},
    ],
)
def test_voice_of_another_storyboard_is_rejected(changed: dict[str, Any]) -> None:
    board = storyboard()
    with pytest.raises(FatalError, match="이 콘티로 만든 것이 아닙니다"):
        make(board, voice(board, 2.0, 3.01, 1.5) | changed)


@pytest.mark.parametrize("wrong", [SECRET, "1.0", None, float("nan"), float("inf")])
def test_broken_times_are_rejected(wrong: object) -> None:
    board = storyboard()
    timings = voice(board, 2.0, 3.01, 1.5)
    timings["scenes"][1]["words"][0]["start"] = wrong
    with pytest.raises(FatalError, match="시간표의 형식") as error:
        make(board, timings)
    assert SECRET not in str(error.value)


@pytest.mark.parametrize(
    "words",
    [
        [("비공개", 2.0, 3.0)],  # 단어가 빠짐
        [("비공개", 2.0, 3.0), ("다른말", 3.0, 4.0)],
        [("비공개", 1.9, 3.0), ("대사다.", 3.0, 4.0)],  # 장면보다 먼저 시작
        [("비공개", 2.0, 3.0), ("대사다.", 3.0, 5.1)],  # 장면보다 늦게 끝
        [("비공개", 3.0, 2.5), ("대사다.", 3.0, 4.0)],  # 시작하기 전에 끝
        [("비공개", 3.0, 4.0), ("대사다.", 2.5, 4.0)],  # 뒤 단어가 먼저
        [("비공개", 2.0, 4.0), ("대사다.", 2.5, 3.0)],  # 앞 단어가 더 늦게 끝
        [("비공개", 2.0, 2.0), ("대사다.", 2.5, 3.0)],  # 말하는 단어에 길이가 없음
    ],
)
def test_words_must_match_the_narration_and_stay_in_the_scene(
    words: list[tuple[str, float, float]],
) -> None:
    board = storyboard()
    timings = voice(board, 2.0, 3.01, 1.5)
    timings["scenes"][1]["words"] = [{"text": w, "start": a, "end": b} for w, a, b in words]
    with pytest.raises(FatalError, match="2번째 장면의 대사와 음성 시각") as error:
        make(board, timings)
    assert "비공개" not in str(error.value)


@pytest.mark.parametrize("moved", [1.0, -0.5], ids=["gap", "overlap"])
def test_scenes_must_follow_each_other(moved: float) -> None:
    board = storyboard()
    timings = voice(board, 2.0, 3.01, 1.5)
    scene = timings["scenes"][1]
    for one in (scene, *scene["words"]):
        one |= {"start": one["start"] + moved, "end": one["end"] + moved}
    with pytest.raises(FatalError, match="2번째 장면의 시각이 앞 장면에"):
        make(board, timings)


def test_scene_too_short_to_show_is_rejected() -> None:
    board = storyboard()
    with pytest.raises(FatalError, match="2번째 장면의 대사와 음성 시각"):
        make(board, voice(board, 2.0, 0.01, 1.5))


@pytest.mark.parametrize(
    ("visual", "seconds", "fits"),
    [
        # 쉬는 시간까지 46장이면 두 단계가 23장씩 나온다
        ({"kind": "flow", "steps": ["가: 나", "다"], "highlight_steps": [1]}, 1.13, True),
        ({"kind": "flow", "steps": ["가: 나", "다"], "highlight_steps": [1]}, 1.1, False),
        (
            {
                **{"kind": "comparison", "left": "가: 나", "right": "다: 라"},
                **{"difference": "마", "highlight": "both"},
            },
            1.1,
            False,
        ),
    ],
)
def test_every_step_needs_time_to_be_read(
    monkeypatch: pytest.MonkeyPatch, visual: dict[str, Any], seconds: float, fits: bool
) -> None:
    monkeypatch.setitem(SCENES[1], "visual", visual)
    board = storyboard()
    if fits:
        assert make(board, voice(board, 2.0, seconds, 1.5))["scenes"][1]["frames"] == 46
    else:
        with pytest.raises(FatalError, match="2번째 장면이 짧아 2단계를"):
            make(board, voice(board, 2.0, seconds, 1.5))


def test_time_lost_in_subtraction_does_not_add_a_frame() -> None:
    board = storyboard()
    # 앞 장면의 시각을 빼면 1.0이 1.0000000000000002가 된다
    made = make(board, voice(board, 1.2, 1.0, 1.5))
    assert made["scenes"][1]["frames"] == 42


def test_caption_appears_when_its_first_word_is_spoken() -> None:
    made = captions(
        "맞제? 상자는 바꿔도 창고는 그대로다. 즉, 볼륨이다.",
        *((0.2, 0.5), (1.0, 1.4), (1.5, 1.9), (2.0, 2.4), (2.5, 3.0), (3.5, 3.7), (3.8, 4.4)),
        end=4.5,
    )
    # 첫 자막은 장면과 함께 나오고, 말이 쉬는 동안에는 앞 자막이 남는다
    assert made == [
        ("맞제?", 0, 30),
        ("상자는 바꿔도", 30, 60),
        ("창고는 그대로다.", 60, 105),
        ("즉, 볼륨이다.", 105, 135),
    ]


def even_times(count: int) -> list[tuple[float, float]]:
    return [(n * 0.5, n * 0.5 + 0.4) for n in range(count)]


@pytest.mark.parametrize(
    ("narration", "shown"),
    [
        # 앞에서부터 꽉 채우면 "다시"가 앞에 붙고 뒤가 짧아진다
        ("거기 쓴 데이터를 다시 읽을 수 있다.", ["거기 쓴 데이터를", "다시 읽을 수 있다."]),
        ("열다섯글자까지는 한줄에들어.", ["열다섯글자까지는 한줄에들어."]),
        ("쉼표가 있으면, 거기서 먼저 나눈다.", ["쉼표가 있으면,", "거기서 먼저 나눈다."]),
        ("네, 짧으면 합친다.", ["네, 짧으면 합친다."]),
        ("맞다. 문장은 안 합친다.", ["맞다.", "문장은 안 합친다."]),
        # 길이만 맞추면 "코드에 API / 키를", "올라가는 / 건"으로 끊긴다
        (
            "내 컴퓨터 코드에 API 키를 바로 적었어요?",
            ["내 컴퓨터 코드에", "API 키를 바로 적었어요?"],
        ),
        ("저장소에 올라가는 건 코드뿐이에요.", ["저장소에 올라가는 건", "코드뿐이에요."]),
    ],
)
def test_captions_are_short_and_even(narration: str, shown: list[str]) -> None:
    count = len(narration.split())
    made = captions(narration, *even_times(count), end=count * 0.5)
    assert [text for text, _, _ in made] == shown


def test_word_longer_than_a_caption_is_split_by_letters() -> None:
    made = captions("앞 " + "가" * 40, (0, 1), (1, 3), end=3.0)

    assert made == [("앞", 0, 30), ("가" * 15, 30, 52), ("가" * 15, 52, 75), ("가" * 10, 75, 90)]


@pytest.mark.parametrize(
    ("narration", "words", "shown"),
    [
        ("좋다. — 끝", [(0, 1), (1, 1), (1, 2)], [("좋다.", 0, 30), ("— 끝", 30, 60)]),
        ("... 좋다", [(0, 0), (0, 2)], [("... 좋다", 0, 60)]),
        ("좋다. ...", [(0, 2), (2, 2)], [("좋다. ...", 0, 60)]),
        ("네. 좋다", [(0, 0.005), (0.01, 2)], [("네. 좋다", 0, 60)]),
    ],
)
def test_no_word_disappears_when_there_is_no_time_to_show_it(
    narration: str, words: list[tuple[float, float]], shown: list[tuple[str, int, int]]
) -> None:
    assert captions(narration, *words, end=2.0) == shown


def test_only_drawn_backgrounds_can_be_chosen() -> None:
    board = storyboard()
    content = json.dumps(voice(board, 2.0, 3.01, 1.5)).encode()
    for name in BACKGROUNDS:
        assert make_timeline(board, content, sha256(content), name)["background"] == name
    with pytest.raises(FatalError, match="고를 수 있는 배경: room, office, warehouse, cafe"):
        make_timeline(board, content, sha256(content), "beach")


@pytest.mark.parametrize(
    ("question", "background"),
    [
        ("컨테이너를 지우면 파일은 어디로 가나?", "warehouse"),
        ("Docker volume은 왜 쓰나?", "warehouse"),
        ("DB는 왜 느려지나?", "warehouse"),
        ("DB 에러는 어떻게 찾나?", "warehouse"),  # 둘 다 맞으면 창고가 먼저다
        ("배포는 왜 실패하나?", "office"),
        ("feedback은 왜 필요한가?", "room"),  # 낱말 속의 db는 데이터베이스가 아니다
        ("청킹은 왜 하나?", "room"),
    ],
)
def test_background_follows_the_question(question: str, background: str) -> None:
    assert choose_background(question) == background


def test_times_changed_after_the_voice_was_made_are_rejected() -> None:
    board = storyboard()
    content = json.dumps(voice(board, 2.0, 3.01, 1.5)).encode()
    with pytest.raises(FatalError, match="시간표가 만든 뒤에 바뀌었습니다"):
        make_timeline(board, content + b" ", sha256(content), "cafe")


def test_keys_are_not_given_to_other_programs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    given: dict[str, str] = {}

    def run(args: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        given.update(options["env"])
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", run)
    video._run(["node"], 1)

    assert "PATH" in given
    assert "OPENAI_API_KEY" not in given


@pytest.mark.parametrize(
    ("raised", "error", "message"),
    [
        (subprocess.TimeoutExpired([SECRET], 1, SECRET.encode()), RetryableError, "1초 안에"),
        (FileNotFoundError(SECRET), FatalError, "실행하지 못했습니다: FileNotFoundError"),
    ],
)
def test_program_errors_do_not_show_the_storyboard(
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    error: type[ReelforgeError],
    message: str,
) -> None:
    def run(*args: object, **options: object) -> None:
        raise raised

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(error, match=message) as caught:
        video._run(["node"], 1)
    assert SECRET not in str(caught.value)


def test_made_video_is_what_the_drive_adapter_reads(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    from adapters.mcp_call import read_approved

    made: Video = make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert read_approved(made.path, made.sha256)


def test_a_noun_is_not_left_at_the_end_of_a_caption() -> None:
    narration = "CI에서 영상 검사가 제한 시간을 넘길 것 같아요."
    made = captions(narration, *even_times(8), end=4.0)

    assert not any(text.endswith("제한") for text, _, _ in made)


def test_a_staged_scene_replaces_the_rule_direction() -> None:
    board = storyboard()
    content = json.dumps(voice(board, 2.0, 3.01, 1.5)).encode()
    asked: list[str] = []

    def stager(title: str, scenes: list[Any], said: list[list[str]]) -> list[Any]:
        asked.append(title)
        return [None, {"place": "town", "transition": "cut"}, None]

    made = make_timeline(board, content, sha256(content), "cafe", stager)

    assert asked == ["제목"] and made["title"] == "제목"
    assert [scene["direction"]["place"] for scene in made["scenes"]] == ["cafe", "town", "cafe"]


@pytest.mark.parametrize("extra", [0, 1])
def test_final_size_boundary(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    extra: int,
) -> None:
    monkeypatch.setattr(video, "monotonic_ns", count(0, 1_000_000).__next__)
    caplog.set_level(logging.INFO, logger="adapters.video")
    monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 200_000)
    tools.tail = "|" * (200_000 - 64 + extra)
    tools.picture["color_primaries"] = "bt709"
    made = make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert made.path.stat().st_size == (64 if extra else 200_000)
    assert made.sha256 == hashlib.sha256(made.path.read_bytes()).hexdigest()
    assert sum("libx264" in call for call in tools.calls) == extra
    if extra:
        command = next(call for call in tools.calls if "libx264" in call)
        assert command[command.index("-color_primaries") + 1] == "bt709"
    measurements = capsys.readouterr().err.splitlines()
    assert [line for line in measurements if "stage=compression " in line] == [
        "video_stage stage=compression duration_ms=1 error_kind=none"
    ] * extra

    assert make_video(timeline(), audio, "run-1", 1, tmp_path) == made
    assert "stage=compression " not in capsys.readouterr().err
    assert sum("libx264" in call for call in tools.calls) == extra
    monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 63)
    with pytest.raises(ManualRequiredError, match="같은 판본"):
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert hashlib.sha256(made.path.read_bytes()).hexdigest() == made.sha256


@pytest.mark.parametrize(
    ("failure", "compression_error_kind"),
    [("size", "does_not_fit"), ("codec", "none"), ("exit", "retryable")],
)
def test_failed_compression_leaves_no_video(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    compression_error_kind: str,
) -> None:
    monkeypatch.setattr(video, "monotonic_ns", count(0, 1_000_000).__next__)
    caplog.set_level(logging.INFO, logger="adapters.video")
    monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 200_000)
    if failure == "size":
        monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 63)
    tools.tail = "|" * 200_000
    if failure == "codec":
        tools.picture["codec_name"] = "vp9"
    if failure == "exit":
        tools.exits["libx264"] = 1
    with pytest.raises(DoesNotFitError if failure == "size" else RetryableError):
        make_video(timeline(), audio, "run-1", 1, tmp_path)
    assert sum("libx264" in call for call in tools.calls) == 1
    assert files(tmp_path) == sorted(path.name for path in audio)
    assert [
        line for line in capsys.readouterr().err.splitlines() if "stage=compression " in line
    ] == [f"video_stage stage=compression duration_ms=1 error_kind={compression_error_kind}"]


def test_video_observer_reports_only_work_performed(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(video, "monotonic_ns", count(0, 1_500_000).__next__)
    monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 200_000)
    tools.tail = "|" * 200_000
    caplog.set_level(logging.INFO, logger="adapters.video")
    seen: list[tuple[str, str, float | None]] = []
    seen_types: list[type[str]] = []

    def observe(stage: str, outcome: str, duration: float | None) -> None:
        seen.append((stage, outcome, duration))
        seen_types.append(type(stage))

    made = make_video(timeline(), audio, "run-1", 1, tmp_path, media_observer=observe)
    stages = ["remotion", "ffmpeg_sound", "compression", "final_quality", "tile_check"]
    assert seen == [(stage, "none", 1.5) for stage in stages]
    assert seen_types == [str] * len(stages)
    assert capsys.readouterr().err.splitlines() == [
        f"video_stage stage={stage} duration_ms=1 error_kind=none" for stage in stages
    ]

    caplog.set_level(logging.WARNING, logger="adapters.video")
    seen.clear()
    tools.calls.clear()
    assert make_video(timeline(), audio, "run-1", 1, tmp_path, media_observer=observe) == made
    assert seen == [
        ("final_quality", "none", 1.5),
        ("tile_check", "none", 1.5),
        ("reuse", "none", 7.5),
    ]
    assert tools.count("node") == 0
    assert capsys.readouterr().err == ""

    seen.clear()
    tools.picture["codec_name"] = "vp9"
    with pytest.raises(FatalError, match="내용이 다릅니다"):
        make_video(timeline(), audio, "run-1", 1, tmp_path, media_observer=observe)
    assert seen == [("final_quality", "rejected", 1.5), ("reuse", "fatal", 4.5)]


@pytest.mark.parametrize("failure", ["log_level", "clock"])
def test_measurement_failure_preserves_business_error(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    original = RetryableError("synthetic render failure")
    seen: list[tuple[str, str, float | None]] = []

    def fail(*args: object) -> Never:
        raise OSError("synthetic instrumentation failure")

    if failure == "log_level":
        monkeypatch.setattr(logging.getLogger("adapters.video"), "isEnabledFor", fail)
        monkeypatch.setattr(video, "monotonic_ns", count(0, 1_500_000).__next__)
    else:

        def broken_end_clock() -> int:
            if next(reads):
                fail()
            return 0

        reads = count()
        monkeypatch.setattr(video, "monotonic_ns", broken_end_clock)

    def observe(stage: str, outcome: str, duration: float | None) -> None:
        seen.append((stage, outcome, duration))

    with pytest.raises(RetryableError) as raised:
        with video.measure_video_stage(video.VideoStage.REMOTION, media_observer=observe):
            raise original
    assert raised.value is original
    assert seen == ([("remotion", "retryable", 1.5)] if failure == "log_level" else [])


def test_video_observer_propagates_cancellation() -> None:
    cancelled = CancelledError()

    def observe(stage: str, outcome: str, duration: float | None) -> None:
        raise cancelled

    with pytest.raises(CancelledError) as raised:
        with video.measure_video_stage(video.VideoStage.REMOTION, media_observer=observe):
            pass
    assert raised.value is cancelled

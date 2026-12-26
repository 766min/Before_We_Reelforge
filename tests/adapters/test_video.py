"""콘티와 음성으로 영상을 만든다. 여기서는 node와 ffmpeg를 흉내 낸다.

실제로 그리는 것은 CI의 image 작업이 scripts/check_video.py로 확인한다.
"""

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from adapters import video
from adapters.video import CAPTION_LENGTH, Video, captions, make_video
from common.exceptions import FatalError, ReelforgeError, RetryableError
from storyboard.pilot import Storyboard, to_saved

SECRET = "비공개 대사"
SCENES: list[dict[str, Any]] = [
    {"visual_type": "title_card", "visual": {}},
    {
        "visual_type": "diagram",
        "visual": {"kind": "flow", "steps": ["하나", "둘"], "highlight_steps": [2]},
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


class Tools:
    """node, ffmpeg, ffprobe 대신 부른 것을 적어 두고 정해 둔 답을 준다."""

    def __init__(self) -> None:
        self.seconds: dict[str, Any] = {"1.mp3": 2.0, "2.mp3": 3.01, "3.mp3": 1.5}
        self.exits: dict[str, int] = {}
        self.picture: dict[str, Any] = {}
        self.sound: dict[str, Any] = {}
        self.streams: list[dict[str, Any]] | None = None
        self.props: dict[str, Any] = {}
        self.calls: list[list[str]] = []

    def __call__(
        self, args: list[str], seconds: int, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        self.calls.append(args)
        answer: dict[str, Any] = {}
        if args[0] == "node":
            self.props = json.loads(Path(args[2]).read_text(encoding="utf-8"))
            Path(args[3]).write_bytes(b"silent")
        elif args[0] == "ffmpeg":
            source = args[args.index("-metadata") + 1].removeprefix("comment=")
            Path(args[-1]).write_bytes(source.encode())
        elif (name := Path(args[-1]).name) in self.seconds:
            answer = {"streams": [{}], "format": {"duration": str(self.seconds[name])}}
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
            "format": {"tags": {"comment": path.read_bytes().decode()}},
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
    paths = [tmp_path / f"{n}.mp3" for n in (1, 2, 3)]
    for path in paths:
        path.write_bytes(path.name.encode())
    return paths


def files(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.rglob("*") if path.is_file())


def test_video_is_saved_where_the_next_step_reads_it(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    made = make_video(storyboard(), audio, "run-1", 2, tmp_path / "videos")

    assert made.path == tmp_path / "videos" / "run-1" / "video-v002.mp4"
    assert made.sha256 == hashlib.sha256(made.path.read_bytes()).hexdigest()
    assert files(tmp_path / "videos") == ["video-v002.mp4"]


def test_each_scene_lasts_as_long_as_its_voice(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    make_video(storyboard(), audio, "run-1", 1, tmp_path)

    scenes = tools.props["scenes"]
    # 음성에 0.4초를 더하고, 끝소리가 잘리지 않게 올림한다
    assert [scene["frames"] for scene in scenes] == [72, 103, 57]
    assert [scene["captions"][-1]["to"] for scene in scenes] == [60, 90, 45]
    mixed = next(call for call in tools.calls if call[0] == "ffmpeg")
    assert [Path(mixed[i + 1]).name for i, arg in enumerate(mixed) if arg == "-i"] == [
        "silent.mp4",
        *("1.mp3", "2.mp3", "3.mp3"),
    ]
    graph = mixed[mixed.index("-filter_complex") + 1]
    assert [f"end_sample={frames * 1600}[a" in graph for frames in (72, 103, 57)] == [True] * 3


def test_screen_gets_only_what_viewers_see(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    make_video(storyboard(), audio, "run-1", 1, tmp_path)

    assert tools.props["speaker"] == "doldori"
    assert [scene["visual"] for scene in tools.props["scenes"]] == [s["visual"] for s in SCENES]
    assert tools.props["scenes"][0].keys() == {"subtitle", "visual", "frames", "captions"}


@pytest.mark.parametrize("run_id", ["", "..", ".hidden", "a/b", "a\\b", "a b", "a\n"])
def test_run_id_cannot_leave_the_folder(
    tools: Tools, audio: list[Path], tmp_path: Path, run_id: str
) -> None:
    with pytest.raises(FatalError, match="실행 ID"):
        make_video(storyboard(), audio, run_id, 1, tmp_path / "videos")
    assert not (tmp_path / "videos").exists()


def test_version_starts_at_one(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    with pytest.raises(FatalError, match="버전"):
        make_video(storyboard(), audio, "run-1", 0, tmp_path)


def test_changed_storyboard_is_not_rendered(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    changed = storyboard() | {"title": SECRET}
    broken = storyboard() | {"scenes": SECRET}
    for board in (changed, broken):
        with pytest.raises(FatalError, match="저장한 콘티") as error:
            make_video(board, audio, "run-1", 1, tmp_path)
        assert SECRET not in str(error.value)
    assert tools.calls == []


def test_every_scene_needs_a_voice(tools: Tools, audio: list[Path], tmp_path: Path) -> None:
    for paths in (audio[:2], [*audio, audio[0]], []):
        with pytest.raises(FatalError, match="장면은 3개"):
            make_video(storyboard(), paths, "run-1", 1, tmp_path)
    audio[1].unlink()
    with pytest.raises(FatalError, match="2번째 장면의 음성 파일이 없습니다"):
        make_video(storyboard(), audio, "run-1", 1, tmp_path)
    assert tools.count("node") == 0


@pytest.mark.parametrize("seconds", [0, -1, "N/A", "nan", "inf"])
def test_voice_without_length_is_rejected(
    tools: Tools, audio: list[Path], tmp_path: Path, seconds: object
) -> None:
    tools.seconds["2.mp3"] = seconds
    with pytest.raises(FatalError, match="2번째 장면의 음성"):
        make_video(storyboard(), audio, "run-1", 1, tmp_path)
    assert tools.count("node") == 0


@pytest.mark.parametrize(
    ("tool", "code", "error", "message"),
    [
        ("node", 2, FatalError, "화면에 다 들어가지 않습니다"),
        ("node", 1, RetryableError, "화면을 그리지 못했습니다"),
        ("node", 3, RetryableError, "종료 코드 3"),
        ("ffmpeg", 1, RetryableError, "소리를 합치지 못했습니다"),
    ],
)
def test_failure_leaves_no_video(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    tool: str,
    code: int,
    error: type[ReelforgeError],
    message: str,
) -> None:
    tools.exits[tool] = code
    with pytest.raises(error, match=message) as raised:
        make_video(storyboard(), audio, "run-1", 1, tmp_path / "videos")
    assert SECRET not in str(raised.value)
    assert files(tmp_path / "videos") == []


@pytest.mark.parametrize(
    ("picture", "sound", "wrong"),
    [
        ({"codec_name": "hevc"}, {}, "codec_name"),
        ({"width": 720}, {}, "width"),
        ({"height": 1280}, {}, "height"),
        ({"pix_fmt": "yuv444p"}, {}, "pix_fmt"),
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
        make_video(storyboard(), audio, "run-1", 1, tmp_path / "videos")
    assert files(tmp_path / "videos") == []


@pytest.mark.parametrize("kinds", [["video"], ["audio"], ["audio", "audio", "video"], []])
def test_video_needs_one_picture_and_one_sound(
    tools: Tools, audio: list[Path], tmp_path: Path, kinds: list[str]
) -> None:
    tools.streams = [{"codec_type": kind} for kind in kinds]
    with pytest.raises(RetryableError, match="하나씩"):
        make_video(storyboard(), audio, "run-1", 1, tmp_path / "videos")
    assert files(tmp_path / "videos") == []


def test_running_again_returns_the_same_video(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    first = make_video(storyboard(), audio, "run-1", 1, tmp_path)
    assert make_video(storyboard(), audio, "run-1", 1, tmp_path) == first
    assert tools.count("node") == 1


def test_other_content_does_not_replace_a_video(
    tools: Tools, audio: list[Path], tmp_path: Path
) -> None:
    first = make_video(storyboard(), audio, "run-1", 1, tmp_path)
    before = first.path.read_bytes()

    with pytest.raises(FatalError, match="버전을 올려"):
        make_video(storyboard("다른 대사다."), audio, "run-1", 1, tmp_path)
    audio[0].write_bytes(b"other voice")
    with pytest.raises(FatalError, match="버전을 올려"):
        make_video(storyboard(), audio, "run-1", 1, tmp_path)

    assert first.path.read_bytes() == before
    assert make_video(storyboard(), audio, "run-1", 2, tmp_path).path != first.path


@pytest.mark.parametrize("same", [True, False])
def test_video_finished_by_another_run_first_is_kept(
    tools: Tools,
    audio: list[Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    same: bool,
) -> None:
    link = os.link
    theirs = b"their source"

    def other_run_wins(done: Path, target: Path) -> None:
        target.write_bytes(done.read_bytes() if same else theirs)
        link(done, target)

    monkeypatch.setattr(os, "link", other_run_wins)
    target = tmp_path / "run-1" / "video-v001.mp4"
    if same:
        assert make_video(storyboard(), audio, "run-1", 1, tmp_path).path == target
    else:
        with pytest.raises(FatalError, match="이미 있는데"):
            make_video(storyboard(), audio, "run-1", 1, tmp_path)
        assert target.read_bytes() == theirs


def test_captions_follow_the_narration_without_gaps() -> None:
    made = captions("그니깐, 상자는 바꿔도 창고는 그대로란 말이제? 맞제?\n즉, 볼륨에 둔다.", 90)

    assert [c["text"] for c in made] == [
        "그니깐, 상자는 바꿔도 창고는 그대로란 말이제?",
        "맞제?",
        "즉, 볼륨에 둔다.",
    ]
    assert made[0]["from"] == 0
    assert made[-1]["to"] == 90
    assert all(a["to"] == b["from"] for a, b in zip(made, made[1:], strict=False))


@pytest.mark.parametrize("text", ["가" * 100, "긴 문장을 끝없이 " * 20, f"앞 {'https://a.b/' * 9}"])
def test_long_captions_are_split_without_losing_text(text: str) -> None:
    made = captions(text, 600)

    assert max(len(c["text"]) for c in made) <= CAPTION_LENGTH
    assert "".join(c["text"] for c in made).replace(" ", "") == text.replace(" ", "")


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

    made: Video = make_video(storyboard(), audio, "run-1", 1, tmp_path)
    assert read_approved(made.path, made.sha256)

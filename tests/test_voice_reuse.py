"""영상만 다시 만들 때 M01이 앞 영상의 음성을 옮겨 쓰는지. 음성 서비스는 가짜다."""

import json
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from test_voice_node import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    LINES,
    World,
    board,
    state,
)

from common.exceptions import ManualRequiredError


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "videos")


def redo(done: dict[str, Any], retry: int = 1) -> Any:
    return state(decision="redo_video", video_retry=retry, **done)


def test_redo_video_speaks_nothing_and_keeps_the_timeline(world: World) -> None:
    first = world.node(state())
    second = world.node(redo(first))
    third = world.node(redo(second, 2))
    assert len(world.spoken) == 3
    assert "voice-v002" in second["timings_ref"] and "voice-v003" in third["timings_ref"]
    assert first["timings_sha256"] == second["timings_sha256"] == third["timings_sha256"]
    assert [Path(p).read_bytes() for p in third["audio_refs"]] == [
        Path(p).read_bytes() for p in first["audio_refs"]
    ]


def _scene(done: dict[str, Any], name: str) -> Path:
    return Path(done["timings_ref"]).with_name(name)


def _rewrite(done: dict[str, Any], **changed: Any) -> None:
    path = _scene(done, "002.json")
    saved = json.loads(path.read_bytes())
    path.write_text(json.dumps({**saved, **changed}), encoding="utf-8")


def _replaced_together(done: dict[str, Any]) -> None:
    """소리와 장면 기록을 서로 맞게 바꿔도 시간표의 해시와 다르다."""
    wav = _scene(done, "002.wav")
    content = wav.read_bytes()
    wav.write_bytes(content[:-1] + b"\x07")
    _rewrite(done, wav_sha256=sha256(wav.read_bytes()).hexdigest())


def _moved_words(done: dict[str, Any]) -> None:
    words = json.loads(_scene(done, "002.json").read_bytes())["words"]
    words[0]["end"] = 0.7
    _rewrite(done, words=words)


@pytest.mark.parametrize(
    "damage",
    [
        lambda done: _scene(done, "002.wav").write_bytes(b"changed"),
        lambda done: _scene(done, "002.wav").unlink(),
        lambda done: _scene(done, "002.json").unlink(),
        _replaced_together,
        _moved_words,
    ],
)
def test_only_the_damaged_scene_is_spoken_again(
    world: World, damage: Callable[[dict[str, Any]], object]
) -> None:
    first = world.node(state())
    damage(first)
    world.node(redo(first))
    assert world.spoken[3:] == [(LINES[1], "voiceA")]


@pytest.mark.parametrize(
    "changed",
    [
        {"timings_sha256": "0" * 64},
        {"decision": "edit_conti"},
    ],
)
def test_unverified_timeline_or_other_request_speaks_every_line(
    world: World, changed: dict[str, Any]
) -> None:
    first = world.node(state())
    world.node({**redo(first), **changed})
    assert len(world.spoken) == 6


@pytest.mark.parametrize("change", ["voice", "model", "storyboard"])
def test_changed_input_is_not_reused(world: World, change: str) -> None:
    first = world.node(state())
    node = world.node
    if change == "voice":
        node = replace(node, voices={"ieum": "voiceB"})
    elif change == "model":
        world.model = "model-2"
    else:  # 한 대사만 달라도 앞 콘티의 시간표는 쓰지 않는다
        world.body = board((*LINES[:2], "넷째"))
        assert world.row
        world.row = replace(world.row, content_sha256=world.body["content_sha256"])
    node(redo(first))
    assert len(world.spoken) == 6


def test_another_runs_voice_is_not_reused(world: World) -> None:
    first = world.node(state())
    folder = world.node.folder
    (folder / "run-1").rename(folder / "run-0")
    moved = {**first, "timings_ref": first["timings_ref"].replace("run-1", "run-0")}
    world.node(redo(moved))
    assert len(world.spoken) == 6


def test_stopped_sharing_copies_nothing(world: World) -> None:
    first = world.node(state())
    world.producible = False
    with pytest.raises(ManualRequiredError, match="제작 조건"):
        world.node(redo(first))
    assert len(world.spoken) == 3 and not list(world.node.folder.rglob("voice-v002/*"))


def test_copy_cut_between_sound_and_record_is_completed_without_speaking(world: World) -> None:
    first = world.node(state())
    second = world.node(redo(first))
    _scene(second, "002.json").unlink()
    _scene(second, "timings.json").unlink()
    world.node(redo(first))
    assert len(world.spoken) == 3 and _scene(second, "002.json").exists()


def test_sound_lost_after_it_was_checked_is_spoken_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.node(state())
    target, read = _scene(first, "002.wav"), Path.read_bytes

    def read_then_lose(path: Path) -> bytes:
        content = read(path)
        if path == target:
            path.unlink()
        return content

    monkeypatch.setattr(Path, "read_bytes", read_then_lose)
    world.node(redo(first))
    assert world.spoken[3:] == [(LINES[1], "voiceA")]

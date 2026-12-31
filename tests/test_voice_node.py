"""M01. 콘티 저장소, Drive, 음성 서비스는 가짜다."""

import base64
import io
import json
import logging
import sys
import wave
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from test_graph import VIDEO, Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import elevenlabs
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.speech import Speech, Word, words_match
from ports.storyboards import StoredStoryboard, StoryboardStore
from reelforge.state import Result, State
from reelforge.storyboard_node import FoundBody
from reelforge.voice_node import VoiceNode
from storyboard.pilot import Storyboard, to_saved

LINES = ("첫 장면  대사", "둘째 장면", "셋째")
NAME = "run-1-ieum"


def board(
    lines: tuple[str, ...] = LINES, speaker: str = "ieum", run_id: str = "run-1", version: int = 1
) -> dict[str, Any]:
    scene = {
        "subtitle": "강조",
        "screen": "화면",
        "evidence_refs": [],
        "visual_type": "title_card",
        "visual": {},
    }
    return to_saved(
        Storyboard.model_validate(
            {
                "status": "OK",
                "hook_type": "question",
                "title": "제목",
                "caption": "설명",
                "scenes": [{**scene, "narration": line} for line in lines],
            }
        ),
        candidate_id=f"{run_id}-{speaker}",
        version=version,
        speaker_id=speaker,
        persona_version=f"{speaker}@1",
    )


def sound(level: int, seconds: float) -> bytes:
    file = io.BytesIO()
    with wave.open(file, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(100)
        wav.writeframes(bytes([level, 0]) * int(seconds * 100))
    return file.getvalue()


class World:
    """M01이 부르는 바깥. 음성은 글자마다 0.5초다."""

    model = "model-1"

    def __init__(self, folder: Path, storyboard: dict[str, Any] | None = None) -> None:
        self.body = storyboard or board()
        self.row: StoredStoryboard | None = StoredStoryboard(
            self.body["candidate_id"],
            1,
            self.body["content_sha256"],
            "STORED",
            "file-1",
            "TIL-DOC-001@1",
            "CLEAR",
        )
        self.file_id = "file-1"
        self.spoken: list[tuple[str, str]] = []
        self.checked: list[tuple[str, str, int]] = []
        self.allowed: Callable[[str], bool] = lambda text: True
        self.fails: dict[str, Exception] = {}
        self.producible = True
        self.newer: dict[str, Result] = {}
        self.node = VoiceNode(
            store=cast(StoryboardStore, self),
            find_body=lambda row: FoundBody(self.file_id, self.body),
            voices={"ieum": "voiceA"},
            speech=self,
            may_send=self.may_send,
            can_produce=lambda s: self.producible,
            reevaluated=lambda s: self.newer,
            folder=folder,
        )

    def read(self, candidate_id: str, version: int) -> StoredStoryboard | None:
        assert (candidate_id, version) == (NAME, 1)
        return self.row

    def may_send(self, text: str, *, target_id: str, version: int) -> bool:
        self.checked.append((text, target_id, version))
        return self.allowed(text)

    def speak(self, text: str, voice_id: str) -> Speech:
        assert self.checked[-1] == (text, NAME, 1)  # 보내기 직전에 확인한다
        self.spoken.append((text, voice_id))
        if error := self.fails.pop(text, None):
            raise error
        starts = [n / 2 for n in range(len(text))]
        return Speech(
            sound(len(self.spoken), len(text) / 2),
            len(text) / 2,
            list(text),
            starts,
            [t + 0.5 for t in starts],
        )


def state(**changed: Any) -> State:
    key = f"{NAME}@1"
    row = {
        "candidate_id": NAME,
        "revision": 1,
        "score": 90,
        "verdict": "SCORED",
        "evaluation_id": "ev-1",
    }
    values = {
        "run_id": "run-1",
        "selected_id": key,
        "results": {key: row},
        "candidates": {key: "file-1"},
        **changed,
    }
    return cast(State, values)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path / "videos")


def test_scenes_are_spoken_in_order_and_put_on_one_timeline(world: World, tmp_path: Path) -> None:
    done = world.node(state())
    folder = tmp_path / "videos/run-1/voice-v001"
    assert world.spoken == [(line, "voiceA") for line in LINES]
    assert done == {
        "audio_refs": [str(folder / f"00{n}.wav") for n in (1, 2, 3)],
        "timings_ref": str(folder / "timings.json"),
        "timings_sha256": sha256((folder / "timings.json").read_bytes()).hexdigest(),
    }
    assert [Path(ref).read_bytes() for ref in done["audio_refs"]] == [
        sound(n, len(line) / 2) for n, line in enumerate(LINES, start=1)
    ]
    timings = json.loads(Path(done["timings_ref"]).read_bytes())
    assert (timings["candidate_id"], timings["version"]) == (NAME, 1)
    assert timings["content_sha256"] == world.body["content_sha256"]
    assert [(s["scene_id"], s["audio"], s["start"], s["end"]) for s in timings["scenes"]] == [
        ("s1", "001.wav", 0, 4),
        ("s2", "002.wav", 4, 6.5),
        ("s3", "003.wav", 6.5, 7.5),
    ]
    assert [s["audio_sha256"] for s in timings["scenes"]] == [
        sha256(Path(ref).read_bytes()).hexdigest() for ref in done["audio_refs"]
    ]
    assert timings["duration"] == 7.5
    assert timings["scenes"][0]["words"] == [
        {"text": "첫", "start": 0, "end": 0.5},
        {"text": "장면", "start": 1, "end": 2},
        {"text": "대사", "start": 3, "end": 4},
    ]
    assert timings["scenes"][1]["words"][1] == {"text": "장면", "start": 5.5, "end": 6.5}


def test_failed_scene_gives_nothing_and_is_the_first_to_continue(world: World) -> None:
    world.fails[LINES[1]] = RetryableError("HTTP 503")
    with pytest.raises(RetryableError):
        world.node(state())
    assert [text for text, _ in world.spoken] == list(LINES[:2])
    assert not list(world.node.folder.rglob("timings.json"))
    world.node(state())
    assert [text for text, _ in world.spoken] == [*LINES[:2], *LINES[1:]]


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING])
def test_resume_counts_four_posts_and_four_reuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    level: int,
) -> None:
    monkeypatch.setenv("TTS_API_KEY", "test-tts-key")
    monkeypatch.setenv("TTS_MODEL_ID", "test-model")
    caplog.set_level(level, logger="adapters.elevenlabs")
    caplog.set_level(level, logger="reelforge.voice_node")
    lines = tuple(f"합성용 대사 {n}" for n in range(8))
    storyboard = board(lines)
    posted: list[str] = []
    events: list[tuple[str, str, float | None]] = []
    reject_fifth = True

    def observe(stage: str, outcome: str, duration_ms: float | None) -> None:
        events.append((stage, outcome, duration_ms))

    def reply(request: httpx.Request) -> httpx.Response:
        text = json.loads(request.content)["text"]
        assert request.method == "POST"
        posted.append(text)
        if reject_fifth and text == lines[4]:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "audio_base64": base64.b64encode(b"\x01\x00" * elevenlabs.RATE).decode(),
                "alignment": {
                    "characters": list(text),
                    "character_start_times_seconds": [n / len(text) for n in range(len(text))],
                    "character_end_times_seconds": [(n + 1) / len(text) for n in range(len(text))],
                },
            },
        )

    client = httpx.Client
    monkeypatch.setattr(elevenlabs, "_client", lambda: client(transport=httpx.MockTransport(reply)))

    def build(folder: Path) -> VoiceNode:
        return replace(
            World(folder, storyboard).node,
            speech=elevenlabs.ElevenLabs(media_observer=observe),
            media_observer=observe,
        )

    def check(folder: Path, new: tuple[str, ...], reused: int) -> None:
        capsys.readouterr()
        posted.clear()
        events.clear()
        assert len(build(folder)(state())["audio_refs"]) == 8
        assert posted == list(new)
        assert events[:reused] == [("voice-reuse", "ok", None)] * reused
        attempts = events[reused:]
        assert [(stage, outcome) for stage, outcome, _ in attempts] == [
            ("voice-tts-post", "ok")
        ] * len(new)
        assert all(elapsed is not None and elapsed >= 0 for _, _, elapsed in attempts)
        records = capsys.readouterr().err.splitlines()
        assert records.count("voice-reuse") == (reused if level == logging.INFO else 0)
        assert sum(message.startswith("voice-tts-post outcome=ok ") for message in records) == len(
            new
        ) * (level == logging.INFO)

    folder = tmp_path / "resume"
    denied = replace(build(folder), may_send=lambda text, *, target_id, version: False)
    with pytest.raises(ManualRequiredError):
        denied(state())
    assert not posted and not events
    first = build(folder)
    with pytest.raises(RetryableError, match="HTTP 503"):
        first(state())
    assert posted == list(lines[:5])
    assert len(list(folder.rglob("*.wav"))) == 4
    reject_fifth = False
    check(folder, lines[4:], reused=4)
    check(tmp_path / "fresh", lines, reused=0)


def test_failed_reuse_observer_preserves_existing_result(
    world: World, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    original = world.node(state())
    events: list[tuple[str, str, float | None]] = []

    def observe(stage: str, outcome: str, duration_ms: float | None) -> None:
        events.append((stage, outcome, duration_ms))
        raise OSError("synthetic observer failure")

    caplog.set_level(logging.INFO, logger="reelforge.voice_node")
    assert replace(world.node, media_observer=observe)(state()) == original
    assert events == [("voice-reuse", "ok", None)] * len(LINES)
    assert world.spoken == [(line, "voiceA") for line in LINES]
    assert capsys.readouterr().err.splitlines() == ["voice-reuse"] * len(LINES)
    assert "synthetic observer failure" not in caplog.text


@pytest.mark.parametrize(
    "bad_speech",
    [
        # ① WAV 실제 길이(1.0초)와 다른 duration(2.5초)
        Speech(
            sound(1, 1.0),
            2.5,
            list(LINES[0]),
            [0.0, 0.5, 0.5, 1.0, 1.5, 1.5, 1.5, 2.0],
            [0.5, 0.5, 1.0, 1.5, 1.5, 1.5, 2.0, 2.5],
        ),
        # ② WAV가 아닌 깨진 바이트
        Speech(
            b"not a wav",
            4.0,
            list(LINES[0]),
            [n / 2 for n in range(len(LINES[0]))],
            [n / 2 + 0.5 for n in range(len(LINES[0]))],
        ),
        # ③ words_match에 어긋나는 대사/시각 (단어 불일치)
        Speech(
            sound(1, 4.0),
            4.0,
            list("첫 장면  다른"),
            [n / 2 for n in range(len(LINES[0]))],
            [n / 2 + 0.5 for n in range(len(LINES[0]))],
        ),
        # ③ words_match에 어긋나는 대사/시각 (시각 불일치)
        Speech(
            sound(1, 4.0),
            4.0,
            list(LINES[0]),
            [0.0] * len(LINES[0]),
            [0.0] * len(LINES[0]),
        ),
        # ④ 헤더 길이는 정상이지만 뒤 PCM 바이트가 잘린 WAV
        Speech(
            sound(1, 4.0)[:-4],
            4.0,
            list(LINES[0]),
            [n / 2 for n in range(len(LINES[0]))],
            [n / 2 + 0.5 for n in range(len(LINES[0]))],
        ),
    ],
    ids=[
        "wav_duration_mismatch",
        "invalid_wav_bytes",
        "word_text_mismatch",
        "word_time_mismatch",
        "truncated_pcm_wav",
    ],
)
def test_invalid_speech_is_not_saved_and_can_resume(
    world: World, monkeypatch: pytest.MonkeyPatch, bad_speech: Speech
) -> None:
    def return_bad_speech(text: str, voice_id: str) -> Speech:
        world.spoken.append((text, voice_id))
        return bad_speech

    monkeypatch.setattr(world, "speak", return_bad_speech)
    with pytest.raises(RetryableError):
        world.node(state())

    folder = world.node.folder / "run-1/voice-v001"
    assert [text for text, _ in world.spoken] == [LINES[0]]
    assert not (folder / "001.wav").exists()
    assert not (folder / "001.json").exists()
    assert not (folder / "timings.json").exists()
    assert list(folder.iterdir()) == []

    monkeypatch.undo()
    done = world.node(state())
    assert [text for text, _ in world.spoken] == [LINES[0], *LINES]
    assert len(done["audio_refs"]) == 3
    assert Path(done["timings_ref"]).exists()
    assert all(Path(ref).exists() for ref in done["audio_refs"])


def test_finished_voice_is_not_paid_for_twice(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempted: list[str] = []

    def broken_write(value: str) -> int:
        attempted.append(value)
        raise OSError("local sink failed")

    finished = world.node(state())
    caplog.set_level(logging.INFO, logger="reelforge.voice_node")
    monkeypatch.setattr(sys.stderr, "write", broken_write)
    assert world.node(state()) == finished
    assert len(world.spoken) == 3
    assert attempted == ["voice-reuse\n"] * 3


@pytest.mark.parametrize("name", ["002.wav", "002.json"])
@pytest.mark.parametrize("content", [b"changed", b"{}", sound(9, 2.5), None])
def test_changed_file_is_made_again(world: World, name: str, content: bytes | None) -> None:
    path = Path(world.node(state())["audio_refs"][0]).with_name(name)
    path.unlink() if content is None else path.write_bytes(content)
    world.node(state())
    assert world.spoken[3:] == [(LINES[1], "voiceA")]


def _words(*times: float, texts: tuple[str, str] = ("둘째", "장면")) -> dict[str, Any]:
    """둘째 장면(2.5초)의 단어 기록."""
    first, second = texts
    a, b, c, d = times
    return {
        "words": [
            {"text": first, "start": a, "end": b},
            {"text": second, "start": c, "end": d},
        ]
    }


RIGHT = (0, 1, 1.5, 2.5)


@pytest.mark.parametrize(
    "changed",
    [
        {"duration": 25},
        {"duration": 2.4},
        {"duration": "2.5"},
        {"duration": float("nan")},
        {"words": []},
        {"words": None},
        {"words": _words(*RIGHT)["words"][:1]},
        _words(*RIGHT, texts=("둘째", "장명")),
        _words(*RIGHT, texts=("장면", "둘째")),
        _words(-0.1, 1, 1.5, 2.5),
        _words(0, 1, 1.5, 2.6),
        _words(0, 1, 1.5, float("nan")),
        _words(0, 1, 1.5, float("inf")),
        _words(0, True, 1.5, 2.5),
        _words(1, 0, 1.5, 2.5),
        _words(1.5, 2.5, 0, 1),
        _words(0, 2.5, 0, 2.5),
        _words(0, 0, 0, 0),
    ],
)
def test_wrong_times_are_not_used_again(world: World, changed: dict[str, Any]) -> None:
    """소리 파일과 요청은 그대로이고 기록한 시각이나 단어만 다르다."""
    right = json.loads(Path(world.node(state())["timings_ref"]).read_bytes())
    path = next(world.node.folder.rglob("002.json"))
    saved = json.loads(path.read_bytes())
    assert saved["words"] == _words(*RIGHT)["words"]
    path.write_text(json.dumps({**saved, **changed}), encoding="utf-8")
    done = world.node(state())
    assert world.spoken[3:] == [(LINES[1], "voiceA")]
    # 다시 만든 소리의 해시만 바뀌고 시각은 처음과 같다
    remade = sha256(path.with_suffix(".wav").read_bytes()).hexdigest()
    assert remade != right["scenes"][1]["audio_sha256"]
    right["scenes"][1]["audio_sha256"] = remade
    assert json.loads(Path(done["timings_ref"]).read_bytes()) == right


def test_truncated_pcm_wav_is_not_reused(world: World) -> None:
    """헤더 길이가 시간표와 같고 해시를 다시 맞춰도 PCM이 잘린 WAV는 재사용하지 않는다."""
    right = json.loads(Path(world.node(state())["timings_ref"]).read_bytes())
    wav_path = next(world.node.folder.rglob("002.wav"))
    truncated = wav_path.read_bytes()[:-4]
    wav_path.write_bytes(truncated)
    json_path = wav_path.with_suffix(".json")
    saved = json.loads(json_path.read_bytes())
    saved["wav_sha256"] = sha256(truncated).hexdigest()
    json_path.write_text(json.dumps(saved), encoding="utf-8")

    done = world.node(state())
    assert world.spoken[3:] == [(LINES[1], "voiceA")]
    remade = sha256(wav_path.read_bytes()).hexdigest()
    assert remade != right["scenes"][1]["audio_sha256"]
    right["scenes"][1]["audio_sha256"] = remade
    assert json.loads(Path(done["timings_ref"]).read_bytes()) == right


@pytest.mark.parametrize(
    ("words", "right"),
    [
        ([("가", 0, 0.5), ("-", 0.5, 0.5), ("나", 0.5, 1)], True),
        ([("가", 0, 0.5), ("-", 0.6, 0.55), ("나", 0.6, 1)], False),
        ([("가", 0, 0.5), ("-", 0.2, 0.3), ("나", 0.6, 1)], False),
        ([("가", 0, 0.5), ("-", 0.5, 0.5), ("나", 0, 1)], False),
        ([("가", 0, 0.5), ("나", 0, 1)], False),
    ],
)
def test_words_go_forward(words: list[tuple[str, float, float]], right: bool) -> None:
    text = " ".join(word[0] for word in words)
    assert words_match([Word(*word) for word in words], text, 1) is right


def test_what_elevenlabs_accepts_is_not_paid_for_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """어댑터가 받은 시각을 여기서 거절하면 이어서 할 때마다 비용이 든다."""
    monkeypatch.setenv("TTS_API_KEY", "fake")
    monkeypatch.setenv("TTS_MODEL_ID", "model-1")
    text = "자, - 3번!"
    asked: list[httpx.Request] = []

    def reply(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        alignment = {
            "characters": list(text),
            "character_start_times_seconds": [0.0, 0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.35],
            "character_end_times_seconds": [0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.35, 0.37],
        }
        pcm = base64.b64encode(b"\x01\x00" * 6961).decode()  # 0.29004초. 시각이 0.08초쯤 넘는다
        return httpx.Response(200, json={"audio_base64": pcm, "alignment": alignment})

    monkeypatch.setattr(
        elevenlabs, "_client", lambda: httpx.Client(transport=httpx.MockTransport(reply))
    )
    world = World(tmp_path / "videos", board((text,)))
    node = replace(world.node, speech=elevenlabs.ElevenLabs())
    assert node(state()) == node(state()) and len(asked) == 1


def test_other_voice_or_model_is_made_again(world: World) -> None:
    world.node(state())
    replace(world.node, voices={"ieum": "voiceB"})(state())
    assert world.spoken[3:] == [(line, "voiceB") for line in LINES]
    world.model = "model-2"
    replace(world.node, voices={"ieum": "voiceB"})(state())
    assert len(world.spoken) == 9


def test_video_made_again_gets_a_new_voice(world: World) -> None:
    first = world.node(state())
    again = world.node(state(video_retry=1))
    assert len(world.spoken) == 6 and "voice-v002" in again["timings_ref"]
    assert all(Path(ref).exists() for ref in first["audio_refs"])


@pytest.mark.parametrize("line", ["…", " ?! ", "\u200b"])
def test_line_without_words_is_refused_before_speaking(tmp_path: Path, line: str) -> None:
    world = World(tmp_path / "videos", board(("첫 장면", line)))
    with pytest.raises(ManualRequiredError, match=r"\[2\]"):
        world.node(state())
    assert world.spoken == []


def test_one_refused_line_stops_every_line(world: World) -> None:
    world.allowed = lambda text: text != LINES[2]
    with pytest.raises(ManualRequiredError, match="보낼 수 없는") as error:
        world.node(state())
    assert world.spoken == [] and LINES[2] not in str(error.value)


def test_sharing_stopped_midway_stops_the_rest(world: World) -> None:
    world.allowed = lambda text: not world.spoken
    with pytest.raises(ManualRequiredError, match="보낼 수 없는"):
        world.node(state())
    assert len(world.spoken) == 1


@pytest.mark.parametrize("release", ["UNKNOWN", "BLOCK"])
def test_board_not_cleared_is_refused_even_after_it_was_spoken(world: World, release: str) -> None:
    world.node(state())
    assert world.row
    world.row = replace(world.row, release=cast(Any, release))
    with pytest.raises(ManualRequiredError, match="확인되지 않은"):
        world.node(state())
    assert len(world.spoken) == 3


def _not_producible(world: World) -> None:
    world.producible = False


def _reevaluated(world: World) -> None:
    world.newer = {f"{NAME}@1#2": state()["results"][f"{NAME}@1"]}


@pytest.mark.parametrize("stop", [_not_producible, _reevaluated])
@pytest.mark.parametrize("made", [0, 1, 3])
def test_production_is_checked_again_whatever_was_made(
    world: World, stop: Callable[[World], None], made: int
) -> None:
    """콘티는 그대로 CLEAR인데 원문 공유가 철회됐거나 다시 평가한 경우."""
    if made < 3:
        world.fails[LINES[made]] = RetryableError("HTTP 503")
        with pytest.raises(RetryableError):
            world.node(state())
    else:
        world.node(state())
    spoken, checked = len(world.spoken), len(world.checked)
    stop(world)
    with pytest.raises(ManualRequiredError, match="제작 조건"):
        world.node(state())
    assert (len(world.spoken), len(world.checked)) == (spoken, checked)


@pytest.mark.parametrize("stop", [_not_producible, _reevaluated])
@pytest.mark.parametrize(
    ("moment", "spoken"),
    # 전송 확인이 보내기 직전의 마지막 검사라, 그 사이에 바뀌면 그 장면까지만 만들고 결과는 막는다
    [("셋째 전송 확인", 3), ("둘째 합성", 2), ("셋째 합성", 3)],
)
def test_production_stopped_midway_pays_for_no_more(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    stop: Callable[[World], None],
    moment: str,
    spoken: int,
) -> None:
    speak = world.speak

    def allowed(text: str) -> bool:
        if moment == "셋째 전송 확인" and len(world.spoken) == 2:
            stop(world)
        return True

    def speak_and_stop(text: str, voice_id: str) -> Speech:
        if moment == f"{text[:2]} 합성":
            stop(world)
        return speak(text, voice_id)

    world.allowed = allowed
    monkeypatch.setattr(world, "speak", speak_and_stop)
    with pytest.raises(ManualRequiredError, match="제작 조건"):
        world.node(state())
    assert [text for text, _ in world.spoken] == list(LINES[:spoken])
    made = {path.name: path.read_bytes() for path in world.node.folder.rglob("*.*")}
    assert made.keys() == {
        f"00{n}.{kind}" for n in range(1, spoken + 1) for kind in ("wav", "json")
    }

    # 조건이 다시 맞으면 남은 장면만 만든다
    monkeypatch.undo()
    world.allowed = lambda text: True
    world.producible, world.newer = True, {}
    done = world.node(state())
    assert [text for text, _ in world.spoken] == list(LINES)
    folder = Path(done["timings_ref"]).parent
    assert all((folder / name).read_bytes() == content for name, content in made.items())


def test_video_made_again_keeps_the_selection_after_reevaluation(world: World) -> None:
    """그래프의 CHECK와 같다."""
    _reevaluated(world)
    assert world.node(state(decision="redo_video", video_retry=1))["audio_refs"]


def test_speaker_without_a_voice_is_refused(world: World) -> None:
    with pytest.raises(FatalError, match="ieum"):
        replace(world.node, voices={"doldori": "voiceA"})(state())
    assert world.checked == [] and world.spoken == []


def _no_row(world: World) -> None:
    world.row = None


def _change_row(**changed: Any) -> Callable[[World], None]:
    def change(world: World) -> None:
        assert world.row
        world.row = replace(world.row, **changed)

    return change


def _other_file(world: World) -> None:
    world.file_id = "file-2"


def _edited(world: World) -> None:
    world.body = {**world.body, "title": "비밀"}


def _other_board(**changed: Any) -> Callable[[World], None]:
    """해시는 DB와 맞지만 다른 콘티의 원문."""

    def change(world: World) -> None:
        world.body = board(**changed)
        _change_row(content_sha256=world.body["content_sha256"])(world)

    return change


def _no_body(world: World) -> None:
    world.node = replace(world.node, find_body=lambda row: None)


@pytest.mark.parametrize(
    "change",
    [
        _no_row,
        _change_row(status="RESERVED"),
        _change_row(content_sha256="0" * 64),
        _change_row(drive_file_id="file-2"),
        _other_file,
        _edited,
        _other_board(speaker="doldori"),
        _other_board(run_id="run-2"),
        _other_board(version=2),
        _no_body,
    ],
    ids=(
        "행 없음,저장 전,해시 다름,DB 파일 다름,찾은 파일 다름,내용 바뀜,"
        "다른 화자,다른 실행,다른 버전,원문 없음"
    ).split(","),
)
def test_other_board_is_refused(world: World, change: Callable[[World], None]) -> None:
    change(world)
    with pytest.raises(ManualRequiredError) as error:
        world.node(state())
    assert world.spoken == [] and "비밀" not in str(error.value)


def test_state_pointing_at_another_file_or_run_is_refused(world: World) -> None:
    wrong: list[dict[str, Any]] = [
        {"candidates": {f"{NAME}@1": "file-2"}},
        {"candidates": {}},
        {"run_id": "r"},
    ]
    for changed in wrong:
        with pytest.raises(ManualRequiredError):
            world.node(state(**changed))
    assert world.spoken == []


@pytest.mark.parametrize("run_id", ["..", "a/b", "../x", "", "Run-1", "run-1.", "실행", "run-1\n"])
def test_run_id_cannot_leave_or_share_the_folder(world: World, run_id: str) -> None:
    with pytest.raises(FatalError, match="폴더 이름"):
        world.node(state(run_id=run_id))


def test_uuid_can_be_the_run_id(tmp_path: Path) -> None:
    run_id = str(uuid4())
    world = World(tmp_path / "videos", board(run_id=run_id))
    with pytest.raises(ManualRequiredError, match="고른 콘티"):  # 폴더 이름 검사는 지났다
        world.node(state(run_id=run_id))


@pytest.mark.skipif(sys.platform == "win32", reason="macOS와 Linux 권한 전용")
def test_files_are_private(world: World) -> None:
    done = world.node(state())
    folder = Path(done["timings_ref"]).parent
    assert folder.stat().st_mode & 0o777 == 0o700
    assert {path.stat().st_mode & 0o777 for path in folder.iterdir()} == {0o600}
    assert len(list(folder.iterdir())) == 7  # 임시 파일이 남지 않는다


def test_graph_goes_from_voice_to_video_review(world: World) -> None:
    """실제 그래프의 M01 자리에 넣는다. 영상을 다시 만들면 음성도 다시 만든다."""
    key = f"{NAME}@1"
    row = state()["results"][key]

    def evaluate(s: State) -> Any:
        return {
            "results": {
                **{k: {**row, "candidate_id": k[:-2], "score": 50} for k in s["expected"]},
                key: row,
            }
        }

    def render(s: State) -> Any:
        assert s["timings_sha256"] == sha256(Path(s["timings_ref"]).read_bytes()).hexdigest()
        assert len(s["audio_refs"]) == 3
        return VIDEO

    run = Run(
        P04=lambda s: {
            "phase": "GENERAL",
            "expected": [key, "b@1", "c@1"],
            "candidates": {key: "file-1"},
        },
        E01=evaluate,
        M01=world.node,
        M03=render,
    ).start()
    assert run.waiting["stage"] == "H02" and len(world.spoken) == 3
    run.resume(run.answer(decision="redo_video", feedback="다시"))
    assert run.waiting["stage"] == "H02" and len(world.spoken) == 3
    assert "voice-v002" in run.state["timings_ref"]

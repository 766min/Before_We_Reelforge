"""가짜 HTTP로 음성 합성 요청과 응답 검사를 본다. 실제 ElevenLabs는 부르지 않는다."""

import base64
import io
import json
import logging
import re
import sys
import wave
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import httpx
import pytest

from adapters import elevenlabs
from adapters.elevenlabs import RATE, ElevenLabs, speaker_voices
from common.exceptions import FatalError, RetryableError
from ports.speech import Word
from storyboard.generate import PERSONAS

KEY = "fake-tts-key"
LINE = "비밀 대사"
VOICE = "voice123"
PCM = b"\x01\x00" * RATE  # 1초
Reply = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TTS_API_KEY", KEY)
    monkeypatch.setenv("TTS_MODEL_ID", "model-1")


def body(pcm: bytes = PCM, **changed: Any) -> dict[str, Any]:
    alignment = {
        "characters": list(LINE),
        "character_start_times_seconds": [0.0, 0.2, 0.4, 0.6, 0.8],
        "character_end_times_seconds": [0.2, 0.4, 0.6, 0.8, 1.0],
        **changed,
    }
    return {"audio_base64": base64.b64encode(pcm).decode(), "alignment": alignment}


def serve(monkeypatch: pytest.MonkeyPatch, reply: Reply) -> list[httpx.Request]:
    """진짜 클라이언트의 설정은 그대로 두고 연결만 가짜로 바꾼다."""
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return reply(request)

    real = httpx.Client

    def client(**options: Any) -> httpx.Client:
        return real(transport=httpx.MockTransport(handle), **options)

    monkeypatch.setattr(httpx, "Client", client)
    return asked


def test_line_becomes_wav_with_times(monkeypatch: pytest.MonkeyPatch) -> None:
    asked = serve(monkeypatch, lambda _: httpx.Response(200, json=body()))
    speech = ElevenLabs().speak(LINE, VOICE)
    (request,) = asked
    assert request.method == "POST" and str(request.url) == (
        "https://api.elevenlabs.io/v1/text-to-speech/voice123/with-timestamps"
        "?output_format=pcm_24000"
    )
    assert request.headers["xi-api-key"] == KEY
    assert json.loads(request.content) == {"text": LINE, "model_id": "model-1"}
    with wave.open(io.BytesIO(speech.wav)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, RATE)
        assert wav.readframes(RATE + 1) == PCM
    assert speech.duration == 1 and "".join(speech.characters) == LINE
    assert speech.starts[1] == 0.2 and speech.ends[-1] == 1


@pytest.mark.parametrize(
    ("status", "outcome", "error"),
    [
        (200, "ok", None),
        (201, "http_rejected", FatalError),
        (429, "rate_limit", RetryableError),
        (503, "server_error", RetryableError),
        (None, "transport_error", RetryableError),
        (0, "invalid_response", RetryableError),
    ],
)
def test_post_records_only_fixed_outcome_and_elapsed_time(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    status: int | None,
    outcome: str,
    error: type[Exception] | None,
) -> None:
    def reply(_: httpx.Request) -> httpx.Response:
        if status is None:
            raise httpx.ReadTimeout(f"{KEY} {LINE} {VOICE} /private/voice.wav")
        if status == 200:
            return httpx.Response(200, json=body())
        return httpx.Response(status or 200, text=f"{KEY} {LINE} {VOICE} /private/voice.wav")

    caplog.set_level("INFO", logger=elevenlabs.__name__)
    asked = serve(monkeypatch, reply)
    clock = iter((10.0, 10.125))
    monkeypatch.setattr(elevenlabs, "monotonic", lambda: next(clock), raising=False)
    events: list[tuple[str, str, float | None]] = []

    def observe(stage: str, result: str, duration_ms: float | None) -> None:
        events.append((stage, result, duration_ms))

    tts = ElevenLabs(media_observer=observe)
    if error is None:
        tts.speak(LINE, VOICE)
    else:
        with pytest.raises(error):
            tts.speak(LINE, VOICE)
    assert len(asked) == 1
    assert events == [("voice-tts-post", outcome, 125.0)]
    assert capsys.readouterr().err == f"voice-tts-post outcome={outcome} duration_ms=125.000\n"
    assert not any(record.name == elevenlabs.__name__ for record in caplog.records)


@pytest.mark.parametrize("status", [200, 429])
def test_recording_failure_keeps_result_and_does_not_repeat_post(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    def broken_write(_: str) -> int:
        raise OSError("local sink failed")

    asked = serve(
        monkeypatch, lambda _: httpx.Response(status, json=body(), headers={"Retry-After": "7"})
    )
    caplog.set_level(logging.INFO, logger=elevenlabs.__name__)
    monkeypatch.setattr(sys.stderr, "write", broken_write)
    if status == 200:
        assert ElevenLabs().speak(LINE, VOICE).duration == 1
    else:
        with pytest.raises(RetryableError, match="HTTP 429") as caught:
            ElevenLabs().speak(LINE, VOICE)
        assert caught.value.retry_after == 7
    assert len(asked) == 1


def test_post_event_respects_info_level(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.WARNING, logger=elevenlabs.__name__)
    asked = serve(monkeypatch, lambda _: httpx.Response(200, json=body()))
    events: list[tuple[str, str, float | None]] = []

    def observe(stage: str, outcome: str, duration_ms: float | None) -> None:
        events.append((stage, outcome, duration_ms))

    tts = ElevenLabs(media_observer=observe)
    with pytest.raises(FatalError):
        tts.speak(LINE, "invalid/voice")
    assert not asked and not events
    assert tts.speak(LINE, VOICE).duration == 1
    [(stage, outcome, elapsed)] = events
    assert (stage, outcome) == ("voice-tts-post", "ok")
    assert elapsed is not None and elapsed >= 0
    assert len(asked) == 1
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("status", [200, 429])
def test_observer_failure_keeps_result_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    def observe(stage: str, outcome: str, duration_ms: float | None) -> None:
        raise OSError("synthetic observer failure")

    asked = serve(
        monkeypatch, lambda _: httpx.Response(status, json=body(), headers={"Retry-After": "7"})
    )
    caplog.set_level(logging.INFO, logger=elevenlabs.__name__)
    tts = ElevenLabs(media_observer=observe)
    if status == 200:
        assert tts.speak(LINE, VOICE).duration == 1
    else:
        with pytest.raises(RetryableError, match="HTTP 429") as caught:
            tts.speak(LINE, VOICE)
        assert caught.value.retry_after == 7
    assert len(asked) == 1
    outcome = "ok" if status == 200 else "rate_limit"
    assert capsys.readouterr().err.startswith(f"voice-tts-post outcome={outcome} duration_ms=")
    assert "synthetic observer failure" not in caplog.text


@pytest.mark.parametrize(
    ("failure", "raised", "outcome"),
    [
        (httpx.ReadTimeout, RetryableError, "transport_error"),
        (RuntimeError, RuntimeError, "unexpected_error"),
    ],
)
def test_transport_error_stays_private_when_file_handler_cannot_roll_over(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    failure: type[Exception],
    raised: type[Exception],
    outcome: str,
) -> None:
    def disconnect(_: httpx.Request) -> httpx.Response:
        raise failure("synthetic provider exception marker")

    def broken_rollover(_: logging.LogRecord) -> bool:
        raise OSError("synthetic rollover exception marker")

    logger = logging.getLogger(elevenlabs.__name__)
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setattr(logging, "raiseExceptions", True)
    asked = serve(monkeypatch, disconnect)
    handler = RotatingFileHandler(tmp_path / "test.log", maxBytes=1, backupCount=1)
    monkeypatch.setattr(handler, "shouldRollover", broken_rollover)
    logger.addHandler(handler)
    try:
        with pytest.raises(raised):
            ElevenLabs().speak(LINE, VOICE)
    finally:
        logger.removeHandler(handler)
        handler.close()

    stderr = capsys.readouterr().err
    assert len(asked) == 1
    assert "synthetic provider exception marker" not in stderr
    assert "synthetic rollover exception marker" not in stderr
    assert stderr.startswith(f"voice-tts-post outcome={outcome} duration_ms=")


@pytest.mark.parametrize(("start", "end"), [(0.8, 1.08), (1.02, 1.09)])
def test_time_after_the_sound_is_cut(
    monkeypatch: pytest.MonkeyPatch, start: float, end: float
) -> None:
    """실제로 받은 음성은 마지막 시각이 소리보다 0.08초 길었다."""
    answer = body(
        character_start_times_seconds=[0.0, 0.2, 0.4, 0.6, start],
        character_end_times_seconds=[0.2, 0.4, 0.6, 1.02, end],
    )
    serve(monkeypatch, lambda _: httpx.Response(200, json=answer))
    speech = ElevenLabs().speak(LINE, VOICE)
    assert (speech.starts[-1], speech.ends[-1]) == (min(start, 1), 1)


def test_sign_and_single_character_may_have_no_length(monkeypatch: pytest.MonkeyPatch) -> None:
    text = "비밀 - 대사!"
    answer = body(
        characters=list(text),
        character_start_times_seconds=[0.0, 0.2, 0.4, 0.4, 0.4, 0.4, 0.4, 0.9],
        character_end_times_seconds=[0.2, 0.4, 0.4, 0.4, 0.4, 0.4, 0.9, 0.9],
    )
    serve(monkeypatch, lambda _: httpx.Response(200, json=answer))
    assert ElevenLabs().speak(text, VOICE).words() == [
        Word("비밀", 0, 0.4),
        Word("-", 0.4, 0.4),
        Word("대사!", 0.4, 0.9),
    ]


@pytest.mark.parametrize(
    "answer",
    [
        body(b"", character_start_times_seconds=[0] * 5, character_end_times_seconds=[0] * 5),
        body(PCM + b"\x01"),
        body(PCM[: len(PCM) // 2]),  # 소리가 시각보다 짧다
        body(PCM[: RATE * 2 * 85 // 100]),  # 끝 음절이 잘렸다
        body(character_end_times_seconds=[0.2, 0.4, 0.6, 0.8, 1.11]),
        body(
            character_start_times_seconds=[0.0, 0.2, 0.4, 1.0, 1.04],
            character_end_times_seconds=[0.2, 0.4, 1.0, 1.04, 1.08],
        ),
        body(characters=list("다른 대사")),
        body(characters=list(LINE)[:-1]),
        body(character_start_times_seconds=[0.0, 0.2, 0.4, 0.6]),
        body(character_end_times_seconds=[0.2, 0.4, 0.6, 0.8]),
        body(
            character_start_times_seconds=[0.0, 0.2, 0.4, 0.6],
            character_end_times_seconds=[0.2, 0.4, 0.6, 0.8],
        ),
        body(character_start_times_seconds=[0.0, 0.3, 0.2, 0.6, 0.8]),
        body(character_end_times_seconds=[0.2, 0.6, 0.5, 0.8, 1.0]),
        body(character_start_times_seconds=[0.0, 0.2, 0.4, 0.6, 1.02]),
        body(character_start_times_seconds=[-0.1, 0.2, 0.4, 0.6, 0.8]),
        body(character_start_times_seconds=[float("nan"), 0.2, 0.4, 0.6, 0.8]),
        body(character_start_times_seconds=[0] * 5, character_end_times_seconds=[0] * 5),
        body(character_start_times_seconds=[0] * 5, character_end_times_seconds=[1] * 5),
        body(
            character_start_times_seconds=[0.0, 0.2, 0.4, 0.6, 0.6],
            character_end_times_seconds=[0.2, 0.4, 0.6, 0.6, 0.6],
        ),
        body(
            character_start_times_seconds=[0.0, 0.2, 0.4, 0.6, 0.8],
            character_end_times_seconds=[0.2, 1, 1, 1, 1],
        ),
        body(characters=["비밀 대", "사", "", "", ""]),
        {**body(), "alignment": None},
        {**body(), "audio_base64": "**" + body()["audio_base64"]},
        [],
    ],
    ids=(
        "빈 소리,잘린 소리,소리보다 긴 시각,끝이 잘린 소리,허용 범위를 넘은 시각,"
        "마지막 단어가 소리 밖,다른 글,글자 부족,시작 부족,끝 부족,시각 부족,"
        "시작 역전,끝 역전,끝보다 늦은 시작,음수,숫자 아님,모두 0초,모든 단어가 같은 구간,"
        "길이 없는 단어,함께 끝나는 단어,단어로 나눌 수 없음,시각 없음,base64 아님,모양 다름"
    ).split(","),
)
def test_incomplete_answer_is_refused(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    serve(monkeypatch, lambda _: httpx.Response(200, content=json.dumps(answer)))
    with pytest.raises(RetryableError, match="응답") as error:
        ElevenLabs().speak(LINE, VOICE)
    assert LINE not in str(error.value) and error.value.__suppress_context__


@pytest.mark.parametrize(
    ("status", "headers", "kind", "wait"),
    [
        (429, {"Retry-After": "7"}, RetryableError, 7),
        (429, {"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}, RetryableError, 0),
        (503, {}, RetryableError, 0),
        *((status, {}, FatalError, 0) for status in (400, 401, 403, 404, 422)),
        (307, {"Location": "https://example.com/steal"}, FatalError, 0),
    ],
)
def test_refusal_says_whether_to_try_again(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    headers: dict[str, str],
    kind: type[Exception],
    wait: int,
) -> None:
    text = f"{KEY} {LINE}"
    asked = serve(monkeypatch, lambda _: httpx.Response(status, headers=headers, text=text))
    with pytest.raises(kind) as error:
        ElevenLabs().speak(LINE, VOICE)
    assert len(asked) == 1  # 다른 주소로 키를 들고 가지 않는다
    assert KEY not in str(error.value) and LINE not in str(error.value)
    assert getattr(error.value, "retry_after", 0) == wait


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ReadTimeout])
def test_lost_connection_can_be_tried_again(
    monkeypatch: pytest.MonkeyPatch, kind: type[httpx.TransportError]
) -> None:
    def lost(_: httpx.Request) -> httpx.Response:
        raise kind(f"{KEY} {LINE}")

    serve(monkeypatch, lost)
    with pytest.raises(RetryableError) as error:
        ElevenLabs().speak(LINE, VOICE)
    assert KEY not in str(error.value) and error.value.__suppress_context__


@pytest.mark.parametrize("voice", ["", "../history", "a?b=c", "음성"])
def test_voice_id_cannot_change_the_address(
    monkeypatch: pytest.MonkeyPatch,
    voice: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level("INFO", logger=elevenlabs.__name__)
    asked = serve(monkeypatch, lambda _: httpx.Response(200, json=body()))
    with pytest.raises(FatalError):
        ElevenLabs().speak(LINE, voice)
    assert asked == []
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("name", ["TTS_API_KEY", "TTS_MODEL_ID"])
def test_missing_setting_is_named(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "")
    with pytest.raises(FatalError, match=name):
        ElevenLabs()


def test_every_speaker_has_its_own_voice(monkeypatch: pytest.MonkeyPatch) -> None:
    names = {"suseong": "A", "ieum": "B", "doldori": "C", "master": "MS"}
    for speaker, name in names.items():
        monkeypatch.setenv(f"TTS_VOICE_ID_{name}", f"voice{speaker}")
    assert speaker_voices() == {speaker: f"voice{speaker}" for speaker in PERSONAS}


@pytest.mark.parametrize("value", ["", " ", "bad/id"])
@pytest.mark.parametrize("wrong", ["A", "B", "C", "MS"])
def test_wrong_voice_setting_is_named(
    monkeypatch: pytest.MonkeyPatch, wrong: str, value: str
) -> None:
    for name in ("A", "B", "C", "MS"):
        monkeypatch.setenv(f"TTS_VOICE_ID_{name}", "voice")
    monkeypatch.setenv(f"TTS_VOICE_ID_{wrong}", value)
    with pytest.raises(FatalError) as caught:
        speaker_voices()
    assert re.findall(r"TTS_VOICE_ID_\w+", str(caught.value)) == [f"TTS_VOICE_ID_{wrong}"]
    assert "bad/id" not in str(caught.value)

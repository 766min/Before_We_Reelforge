"""ElevenLabs 음성 합성. 설정과 오류의 뜻은 docs/voice.md에 있다."""

import base64
import io
import logging
import re
import sys
import wave
from collections.abc import Callable
from contextlib import suppress
from copy import copy
from itertools import pairwise
from time import monotonic

import httpx
from pydantic import BaseModel, Field, FiniteFloat

from common.config import require
from common.exceptions import FatalError, RetryableError
from ports.speech import Speech, words_match

logger = logging.getLogger(__name__)

# 키를 함께 보내므로 설정으로 바꿀 수 없게 고정한다
URL = "https://api.elevenlabs.io/v1/text-to-speech"
RATE = 24000  # output_format의 pcm_24000. 16비트 모노라 ffprobe 없이 길이를 정확히 안다
# 마지막 시각이 소리보다 이만큼 길어도 받는다. MP3 16개와 PCM 5개가 모두 0.08초 길었다
# 더 넓히면 끝 음절이 잘린 소리도 받는다
_OVERRUN = 0.1
# 화자 ID와 음성 ID를 적는 설정
_VOICES = {
    "suseong": "TTS_VOICE_ID_A",
    "ieum": "TTS_VOICE_ID_B",
    "doldori": "TTS_VOICE_ID_C",
    "master": "TTS_VOICE_ID_MS",
}


def speaker_voices() -> dict[str, str]:
    """화자 ID마다 쓸 음성 ID. VoiceNode의 voices에 넣는다. 비었거나 형식이 다르면 FatalError다."""
    voices = {speaker: require(name) for speaker, name in _VOICES.items()}
    if wrong := [_VOICES[speaker] for speaker, voice in voices.items() if not _is_voice_id(voice)]:
        raise FatalError(f"음성 ID의 형식이 다릅니다: {', '.join(wrong)}")
    return voices


def _is_voice_id(value: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9]+", value) is not None  # 주소에 들어가는 값이다


class _Alignment(BaseModel):
    characters: list[str]
    starts: list[FiniteFloat] = Field(alias="character_start_times_seconds")
    ends: list[FiniteFloat] = Field(alias="character_end_times_seconds")


class _Answer(BaseModel):
    audio_base64: str
    alignment: _Alignment


class ElevenLabs:
    """ports.speech.SpeechMaker를 ElevenLabs로 채운다."""

    def __init__(
        self, *, media_observer: Callable[[str, str, float | None], None] | None = None
    ) -> None:
        self._key = require("TTS_API_KEY")
        self.model = require("TTS_MODEL_ID")
        self._media_observer = media_observer

    def with_media_observer(
        self, observer: Callable[[str, str, float | None], None]
    ) -> "ElevenLabs":
        # Shared adapters may serve concurrent storyboard runs.
        scoped = copy(self)
        previous = self._media_observer

        def combined(step: str, outcome: str, duration_ms: float | None) -> None:
            if previous is not None:
                with suppress(Exception):
                    previous(step, outcome, duration_ms)
            observer(step, outcome, duration_ms)

        scoped._media_observer = combined
        return scoped

    def speak(self, text: str, voice_id: str) -> Speech:
        if not _is_voice_id(voice_id):
            raise FatalError("음성 ID의 형식이 다릅니다.")
        duration_ms: float | None = None
        outcome = "unexpected_error"
        # 원래 오류와 응답에는 키나 대사가 섞일 수 있어 종류와 상태만 남긴다
        try:
            try:
                with _client() as client:
                    started = monotonic()
                    try:
                        answer = client.post(
                            f"{URL}/{voice_id}/with-timestamps",
                            params={"output_format": f"pcm_{RATE}"},
                            headers={"xi-api-key": self._key},
                            json={"text": text, "model_id": self.model},
                        )
                    finally:
                        duration_ms = (monotonic() - started) * 1000
            except httpx.HTTPError as error:
                outcome = "transport_error"
                raise RetryableError(f"음성 합성 연결 실패: {type(error).__name__}") from None
            status = answer.status_code
            if status == 429 or status >= 500:
                outcome = "rate_limit" if status == 429 else "server_error"
                failure = RetryableError(f"음성 합성 일시 오류: HTTP {status}")
                wait = answer.headers.get("Retry-After", "")
                if re.fullmatch(r"[0-9]{1,5}", wait):
                    failure.retry_after = int(wait)
                raise failure
            if status != 200:
                outcome = "http_rejected"
                raise FatalError(
                    f"음성 합성 거절. TTS 설정과 남은 사용량을 확인하세요: HTTP {status}"
                )
            try:
                speech = _speech(answer.content, text)
            except ValueError:
                outcome = "invalid_response"
                raise RetryableError("음성 합성 응답의 소리나 시각이 올바르지 않습니다.") from None
            outcome = "ok"
            return speech
        finally:
            if duration_ms is not None:
                # 로그 실패가 합성 결과나 재시도 판단을 바꾸지 않게 한다.
                with suppress(Exception):
                    if logger.isEnabledFor(logging.INFO):
                        # 파일 핸들러의 오류 출력은 처리 중인 예외까지 노출할 수 있다.
                        sys.stderr.write(
                            f"voice-tts-post outcome={outcome} duration_ms={duration_ms:.3f}\n"
                        )
                if self._media_observer is not None:
                    with suppress(Exception):
                        self._media_observer("voice-tts-post", outcome, duration_ms)


def _speech(body: bytes, text: str) -> Speech:
    answer = _Answer.model_validate_json(body)
    pcm = base64.b64decode(answer.audio_base64, validate=True)
    if not pcm or len(pcm) % 2:
        raise ValueError("소리가 비었거나 잘렸다")
    duration = len(pcm) / 2 / RATE
    found = answer.alignment
    if not len(found.characters) == len(found.starts) == len(found.ends):
        raise ValueError("글자와 시각의 수가 다르다")
    if not text or "".join(found.characters) != text:
        raise ValueError("보낸 글과 다르다")
    if (
        found.starts[0] < 0
        or found.ends[-1] > duration + _OVERRUN
        or any(start > end for start, end in zip(found.starts, found.ends, strict=True))
        or any(a > b for times in (found.starts, found.ends) for a, b in pairwise(times))
    ):
        raise ValueError("시각이 거꾸로 가거나 소리보다 길다")
    file = io.BytesIO()
    with wave.open(file, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(RATE)
        wav.writeframes(pcm)
    speech = Speech(
        file.getvalue(),
        duration,
        found.characters,
        [min(time, duration) for time in found.starts],
        [min(time, duration) for time in found.ends],
    )
    if not words_match(speech.words(), text, duration):
        raise ValueError("단어의 시각이 몰려 있다")
    return speech


def _client() -> httpx.Client:
    # 다른 주소로 넘기는 답을 따라가면 키가 나갈 수 있다. httpx는 기본으로 따라가지 않지만 적어 둔다
    return httpx.Client(timeout=httpx.Timeout(120, connect=10), follow_redirects=False)

"""음성 합성에 바라는 것: 글과 음성 ID를 주면 소리와 글자별 시각을 받는다."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Speech:
    """characters를 이으면 보낸 글과 같다. 시각은 초이고 duration을 넘지 않는다."""

    wav: bytes
    duration: float
    characters: list[str]
    starts: list[float]
    ends: list[float]


class SpeechMaker(Protocol):
    @property
    def model(self) -> str:
        """모델이 바뀌면 앞서 만든 음성을 다시 쓰지 않는다."""
        ...

    def speak(self, text: str, voice_id: str) -> Speech:
        """부를 때마다 비용이 든다. 완전하지 않은 결과는 돌려주지 않고 예외를 낸다."""
        ...

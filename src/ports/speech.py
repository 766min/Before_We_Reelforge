"""음성 합성에 바라는 것: 글과 음성 ID를 주면 소리와 글자별 시각을 받는다."""

from dataclasses import dataclass
from itertools import pairwise
from typing import Protocol


@dataclass(frozen=True)
class Word:
    """띄어쓰기로 나눈 단어. 자막에 쓴다."""

    text: str
    start: float
    end: float


@dataclass(frozen=True)
class Speech:
    """characters를 이으면 보낸 글과 같다. 시각은 초이고 duration을 넘지 않는다."""

    wav: bytes
    duration: float
    characters: list[str]
    starts: list[float]
    ends: list[float]

    def words(self) -> list[Word]:
        words: list[Word] = []
        inside = False
        for text, start, end in zip(self.characters, self.starts, self.ends, strict=True):
            if text.isspace():
                inside = False
            elif inside:
                words[-1] = Word(words[-1].text + text, words[-1].start, end)
            else:
                words.append(Word(text, start, end))
                inside = True
        return words


def words_match(words: list[Word], text: str, duration: float) -> bool:
    """단어가 글과 같고 시각이 소리 안에서 앞으로 가는가.

    문장부호만 있는 단어는 읽지 않아 길이가 없어도 된다.
    """
    spoken = [word for word in words if any(map(str.isalnum, word.text))]
    return (
        [word.text for word in words] == text.split()
        and all(0 <= word.start <= word.end <= duration for word in words)
        and all(a.start <= b.start and a.end <= b.end for a, b in pairwise(words))
        and all(word.start < word.end for word in spoken)
        and all(a.start < b.start and a.end < b.end for a, b in pairwise(spoken))
    )


class SpeechMaker(Protocol):
    @property
    def model(self) -> str:
        """모델이 바뀌면 앞서 만든 음성을 다시 쓰지 않는다."""
        ...

    def speak(self, text: str, voice_id: str) -> Speech:
        """부를 때마다 비용이 든다. 완전하지 않은 결과는 돌려주지 않고 예외를 낸다."""
        ...

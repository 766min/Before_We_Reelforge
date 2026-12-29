"""AI에게 바라는 것: 글을 주면 글을 받는다."""

from typing import Any, Protocol


class SplitPrompt(str):
    """고정 지시와 자료를 따로 보낼 글. 나뉜 자리는 만들 때 한 번만 정하고 바꿀 수 없다."""

    _at: int

    def __new__(cls, instructions: str, data: str) -> "SplitPrompt":
        prompt = super().__new__(cls, instructions + data)
        # 나뉜 자리. 아래 두 값은 여기서 자른다
        object.__setattr__(prompt, "_at", len(instructions))
        return prompt

    @property
    def instructions(self) -> str:
        return self[: self._at]

    @property
    def data(self) -> str:
        return self[self._at :]

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("AI 입력은 만든 뒤에 바꿀 수 없습니다")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("AI 입력은 만든 뒤에 지울 수 없습니다")


class TextGenerator(Protocol):
    def generate(self, prompt: str) -> str: ...

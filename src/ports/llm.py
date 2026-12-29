"""AI에게 바라는 것: 글을 주면 글을 받는다."""

from typing import Protocol


class SplitPrompt(str):
    """고정 지시와 자료를 따로 보낼 글. 값은 둘을 이어 붙인 그대로라 전송 검사가 전부 본다."""

    instructions: str
    data: str

    def __new__(cls, instructions: str, data: str) -> "SplitPrompt":
        prompt = super().__new__(cls, instructions + data)
        prompt.instructions, prompt.data = instructions, data
        return prompt


class TextGenerator(Protocol):
    def generate(self, prompt: str) -> str: ...

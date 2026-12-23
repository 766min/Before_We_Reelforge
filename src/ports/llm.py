"""AI에게 바라는 것: 글을 주면 글을 받는다."""

from typing import Protocol


class TextGenerator(Protocol):
    def generate(self, prompt: str) -> str: ...

"""프롬프트 저장소에 바라는 것: 이름으로 글과 버전을 받는다."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str  # 결과와 함께 남긴다. 저장소 파일이면 "local", Langfuse면 버전 번호
    text: str


class PromptSource(Protocol):
    def get(self, name: str) -> Prompt: ...

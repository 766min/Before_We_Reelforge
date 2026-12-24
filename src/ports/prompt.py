"""프롬프트 저장소에 바라는 것: 이름으로 글과 버전을 받는다."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str  # 결과와 함께 남긴다. Langfuse면 버전 번호, 저장소 파일이면 "local-내용 해시"
    text: str


class PromptSource(Protocol):
    def get(self, name: str, version: str | None = None) -> Prompt:
        """새 실행은 version 없이 읽는다. 멈췄던 실행은 처음 읽은 version을 넘겨 같은 글을 받는다.

        그 버전을 찾지 못하면 다른 글로 바꾸지 않고 FatalError를 낸다.
        """
        ...

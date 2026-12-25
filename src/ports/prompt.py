"""프롬프트 저장소에 바라는 것: 이름으로 글과 버전을 받는다."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Protocol


@dataclass(frozen=True)
class PromptRef:
    name: str
    version: str
    source_id: str
    content_sha256: str


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str  # 결과와 함께 남긴다. Langfuse면 버전 번호, 저장소 파일이면 "local-내용 해시"
    text: str
    source_id: str

    @property
    def ref(self) -> PromptRef:
        return PromptRef(
            self.name, self.version, self.source_id, sha256(self.text.encode("utf-8")).hexdigest()
        )


class PromptSource(Protocol):
    def get(self, name: str, ref: PromptRef | None = None) -> Prompt:
        """새 실행은 ref 없이 읽는다. 재개 시 최초 참조와 일치하지 않으면 중단한다."""
        ...

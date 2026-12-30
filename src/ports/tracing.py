"""한 번의 모델 호출에 전달하는 기록 범위."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from ports.llm import TextGenerator

if TYPE_CHECKING:
    from uuid import UUID

    from reelforge.contracts.documents import SourceRef


# 이름이 그대로 전송되므로 정해 둔 단계만 받는다.
Step = Literal[
    "refine-til",
    "evaluate-til",
    "compare-original",
    "generate-storyboard",
    "revise-storyboard",
    "evaluate-storyboard",
]


@dataclass(frozen=True, kw_only=True)
class TraceScope:
    step: Step
    sources: tuple[SourceRef, ...] = ()
    target_id: str | None = None
    version: int | None = None
    external_trace_id: UUID | None = field(default=None, repr=False)


@runtime_checkable
class _ScopedGenerator(Protocol):
    def generate_traced(self, prompt: str, scope: TraceScope) -> str: ...


def generate_with_trace(generator: TextGenerator, prompt: str, scope: TraceScope | None) -> str:
    """기록 범위를 받을 수 있는 모델에만 전달한다."""
    if scope is not None and isinstance(generator, _ScopedGenerator):
        return generator.generate_traced(prompt, scope)
    return generator.generate(prompt)

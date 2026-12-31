"""한 번의 모델 호출에 전달하는 기록 범위."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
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
    lineage: tuple[SourceRef, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class _RunTrace:
    trace_id: UUID | None


_RUN_TRACE: ContextVar[_RunTrace | None] = ContextVar("run_trace", default=None)


@contextmanager
def bind_run_trace(trace_id: UUID | None, *, enabled: bool) -> Iterator[None]:
    """Bind the execution ID only for the active graph invocation."""
    token = _RUN_TRACE.set(_RunTrace(trace_id) if enabled else None)
    try:
        yield
    finally:
        _RUN_TRACE.reset(token)


def current_run_trace_id() -> UUID | None:
    """Return the external identifier for the active invocation, when available."""
    run = _RUN_TRACE.get()
    return run.trace_id if run is not None else None


def carry_run_trace[**P, R](work: Callable[P, R]) -> Callable[P, R]:
    """Copy only the run trace binding into an application worker."""
    run = _RUN_TRACE.get()

    def invoke(*args: P.args, **kwargs: P.kwargs) -> R:
        token = _RUN_TRACE.set(run)
        try:
            return work(*args, **kwargs)
        finally:
            _RUN_TRACE.reset(token)

    return invoke


@runtime_checkable
class _ScopedGenerator(Protocol):
    def generate_traced(self, prompt: str, scope: TraceScope) -> str: ...


def generate_with_trace(generator: TextGenerator, prompt: str, scope: TraceScope | None) -> str:
    """기록 범위를 받을 수 있는 모델에만 전달한다."""
    if scope is not None and isinstance(generator, _ScopedGenerator):
        run = _RUN_TRACE.get()
        if run is None:
            return generator.generate_traced(prompt, scope)
        if run.trace_id is not None:
            return generator.generate_traced(prompt, replace(scope, external_trace_id=run.trace_id))
    return generator.generate(prompt)

"""AI 호출 기록을 Langfuse에 보낸다. LANGFUSE_TRACING_ENABLED=true일 때만 보낸다.

단계 이름, 모델, 토큰 수, 걸린 시간, 오류 종류만 골라 보낸다. 질문과 답은 보내지 않는다.
본문은 버전마다 전송 허용을 확인한 뒤에만 보낼 수 있다 (docs/schema.md 3절).
"""

import logging
from functools import lru_cache
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langfuse import Langfuse, LangfuseGeneration
from langfuse.span_filter import is_langfuse_span

from common.config import langfuse_base_url, optional, require
from common.exceptions import FatalError

_log = logging.getLogger(__name__)


class _Recorder(BaseCallbackHandler):
    """Langfuse의 기본 CallbackHandler는 질문, 답, 오류 문구를 모두 보내서 쓰지 않는다."""

    def __init__(self, client: Langfuse) -> None:
        self._client = client
        self._running: dict[UUID, LangfuseGeneration] = {}

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        self._running[run_id] = self._client.start_observation(
            name=kwargs.get("name") or "generate-text",
            as_type="generation",
            model=(kwargs.get("invocation_params") or {}).get("model"),
            metadata={"tier": (kwargs.get("metadata") or {}).get("tier")},
        )

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        if generation := self._running.pop(run_id, None):
            message = _message(response)
            if message:
                generation.update(
                    model=message.response_metadata.get("model_name"),
                    usage_details=_usage(message),
                )
            generation.end()

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        if generation := self._running.pop(run_id, None):
            # 오류 문구에는 입력이나 키 일부가 섞일 수 있어 종류만 남긴다
            generation.update(level="ERROR", status_message=type(error).__name__)
            generation.end()


def tracing_callbacks() -> list[BaseCallbackHandler]:
    """AI 모델에 붙일 기록기. 꺼져 있거나 설정이 잘못되면 빈 목록이라 AI 호출은 그대로 된다."""
    if optional("LANGFUSE_TRACING_ENABLED", "").lower() != "true":
        return []
    try:
        # 하나라도 빠진 채 두면 SDK가 Langfuse Cloud로 보내려 하므로 모두 확인한다
        public_key = require("LANGFUSE_PUBLIC_KEY")
        secret_key = require("LANGFUSE_SECRET_KEY")
        return [_recorder(public_key, secret_key, langfuse_base_url())]
    except FatalError as error:
        _log.warning("Langfuse 기록을 끕니다. %s", error)
    except Exception as error:
        # 원래 문구에는 설정값이 섞일 수 있다
        _log.warning("Langfuse 기록을 끕니다. 설정을 확인하세요: %s", type(error).__name__)
    return []


@lru_cache
def _recorder(public_key: str, secret_key: str, base_url: str) -> BaseCallbackHandler:
    return _Recorder(
        Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=base_url,
            environment=optional("APP_ENV", "").lower() or None,
            # MCP처럼 다른 라이브러리가 만든 기록에는 본문이나 오류 문구가 담길 수 있다
            should_export_span=is_langfuse_span,
        )
    )


def _message(response: LLMResult) -> AIMessage | None:
    for generations in response.generations:
        for generation in generations:
            if isinstance(generation, ChatGeneration) and isinstance(generation.message, AIMessage):
                return generation.message
    return None


def _usage(message: AIMessage) -> dict[str, int] | None:
    """Langfuse가 비용을 계산하는 이름으로 바꾼다. 캐시처럼 단가가 다른 토큰은 따로 센다."""
    usage = message.usage_metadata
    if not usage:
        return None
    counts = {
        "input": usage["input_tokens"],
        "output": usage["output_tokens"],
        "total": usage["total_tokens"],
    }
    details: dict[str, dict[str, Any]] = {
        "input": {**usage.get("input_token_details", {})},
        "output": {**usage.get("output_token_details", {})},
    }
    for side, parts in details.items():
        for name, count in parts.items():
            if not isinstance(count, int):
                continue
            counts[f"{side}_{name}"] = count
            # priority는 요금제 구분이라 다른 항목과 겹친다. 빼면 두 번 빠진다
            if name != "priority" and not name.startswith("priority_"):
                counts[side] = max(0, counts[side] - count)
    return counts

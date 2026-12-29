"""AI 호출 기록을 Langfuse에 보낸다. 켜는 방법과 보내는 항목은 docs/tracing.md에 있다.

단계 이름, 모델, 토큰 수, 걸린 시간, 오류 종류만 골라 보낸다. 질문과 답은 보내지 않는다.
본문은 버전마다 전송 허용을 확인한 뒤에만 보낼 수 있다 (docs/schema.md 3절).
"""

import logging
import re
from collections.abc import Callable
from os import getenv
from threading import Lock
from typing import Any, Literal, get_args
from uuid import UUID, uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langfuse import Langfuse, LangfuseGeneration
from langfuse.span_filter import is_langfuse_span
from opentelemetry.context import Context, attach, detach
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

from common.config import langfuse_base_url, optional, require
from common.exceptions import FatalError

# 이름이 그대로 전송되므로 정해 둔 것만 쓴다. 새 단계는 여기에 추가한다
Step = Literal["refine-til", "generate-storyboard", "evaluate-storyboard"]

_PARTS = {
    "input": ("audio", "cache_read", "cache_creation"),
    "output": ("audio", "reasoning"),
}
_OWNER = "langfuse_recorder"
_log = logging.getLogger(__name__)
_clients: dict[str, tuple[tuple[str, str, str], Langfuse]] = {}
_lock = Lock()


class _Recorder(BaseCallbackHandler):
    """Langfuse의 기본 CallbackHandler는 질문, 답, 오류 문구를 모두 보내서 쓰지 않는다."""

    def __init__(self, client: Langfuse, step: Step, tier: str, model: str) -> None:
        self._client = client
        self._step = step
        self._tier = tier
        self._model = model
        self._running: dict[UUID, LangfuseGeneration] = {}
        self.owner = uuid4().hex

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: UUID,
        **kwargs: Any,
    ) -> None:
        # 그래프에 붙으면 다른 모델의 호출도 온다. 두 번 세거나 허용하지 않은 호출을 남기지 않는다
        if (kwargs.get("metadata") or {}).get(_OWNER) != self.owner:
            return
        # SDK가 상위 호출의 사용자 ID나 메타데이터를 물려받지 않게 한다
        token = attach(Context())
        try:
            self._running[run_id] = self._client.start_observation(
                name=self._step,
                as_type="generation",
                model=self._model,
                metadata={"tier": self._tier},
            )
        except Exception as error:
            _warn(error)
        finally:
            detach(token)

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs: Any) -> None:
        self._finish(run_id, lambda: self._result(response))

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        # 오류 문구에는 입력이나 키 일부가 섞일 수 있어 종류만 남긴다
        kind = type(error).__name__
        self._finish(run_id, lambda: {"level": "ERROR", "status_message": kind})

    def _finish(self, run_id: UUID, fields: Callable[[], dict[str, Any]]) -> None:
        generation = self._running.pop(run_id, None)
        if generation is None:
            return
        try:
            try:
                generation.update(**fields())
            finally:
                generation.end()
        except Exception as error:
            _warn(error)

    def _result(self, response: LLMResult) -> dict[str, Any]:
        message = _message(response)
        if message is None:
            return {}
        # 공급자는 설정한 이름 뒤에 날짜를 붙여 돌려준다. 다른 값이면 설정한 이름을 둔다
        returned = str(message.response_metadata.get("model_name"))
        dated = re.escape(self._model) + r"-([0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2})"
        return {
            "model": returned if re.fullmatch(dated, returned) else self._model,
            "usage_details": _usage(message),
        }


def attach_tracing(model: BaseChatModel, step: Step | None, tier: str) -> None:
    """이 모델의 호출만 기록한다. 허용되지 않았거나 설정이 잘못되면 AI 호출만 계속된다."""
    if (
        step is None
        or optional("LANGFUSE_TRACING_ENABLED", "").lower() != "true"
        or optional("OTEL_TRACES_SAMPLER", "").lower() == "always_off"
    ):
        return
    try:
        if step not in get_args(Step):
            raise FatalError("목록에 없는 단계 이름입니다.")
        recorder = _Recorder(_client(), step, tier, require(f"LLM_MODEL_{tier}"))
    except FatalError as error:
        _log.warning("Langfuse 기록을 끕니다. %s", error)
    except Exception as error:
        # 원래 문구에는 설정값이 섞일 수 있다
        _log.warning("Langfuse 기록을 끕니다. 설정을 확인하세요: %s", type(error).__name__)
    else:
        # invoke 설정에 넣으면 LangGraph가 넘겨주는 callback을 덮어쓴다
        model.callbacks = [recorder]
        model.metadata = {**(model.metadata or {}), _OWNER: recorder.owner}


def _client() -> Langfuse:
    if optional("OTEL_EXPORTER_OTLP_TRACES_HEADERS", "") or optional(
        "OTEL_EXPORTER_OTLP_HEADERS", ""
    ):
        raise FatalError("공용 OTLP 헤더를 Langfuse에 보낼 수 없습니다.")
    # 하나라도 빠진 채 두면 SDK가 Langfuse Cloud로 보내려 하므로 모두 확인한다
    public_key = require("LANGFUSE_PUBLIC_KEY")
    secret_key = require("LANGFUSE_SECRET_KEY")
    environment = optional("APP_ENV", "").lower()
    if not environment and getenv("LANGFUSE_TRACING_ENVIRONMENT") is not None:
        raise FatalError("Langfuse에 보낼 실행 환경은 APP_ENV로 지정하세요.")
    settings = (secret_key, langfuse_base_url(), environment)
    with _lock:
        if public_key not in _clients:
            sample_rate = float(getenv("LANGFUSE_SAMPLE_RATE", "1"))
            # Resource.create()와 전역 공급자는 프로세스의 OTEL 속성을 함께 보낸다
            provider = TracerProvider(
                resource=Resource({}),
                sampler=TraceIdRatioBased(sample_rate) if sample_rate < 1 else None,
            )
            try:
                client = Langfuse(
                    public_key=public_key,
                    secret_key=secret_key,
                    base_url=settings[1],
                    environment=environment or None,
                    sample_rate=sample_rate,
                    tracer_provider=provider,
                    # MCP처럼 다른 라이브러리가 만든 기록에는 본문이나 오류 문구가 담길 수 있다
                    should_export_span=is_langfuse_span,
                )
            except Exception:
                provider.shutdown()
                raise
            _clients[public_key] = (settings, client)
        first, client = _clients[public_key]
    if first != settings:
        # SDK는 공개키마다 첫 연결을 계속 쓴다. 그대로 두면 바꾸기 전 서버로 보낸다
        raise FatalError("실행 중에 Langfuse 설정이 바뀌었습니다. 프로그램을 다시 시작하세요.")
    return client


def _warn(error: Exception) -> None:
    # LangChain에 맡기면 오류 문구까지 로그에 남는다
    _log.warning("Langfuse 기록에 실패했습니다: %s", type(error).__name__)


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
    for side, parts in _PARTS.items():
        # priority와 flex는 OpenAI 요금제다. 켜면 항목 이름 앞에도 붙는다
        plans = ("priority", "flex")
        for name in (*parts, *plans, *(f"{plan}_{part}" for plan in plans for part in parts)):
            count = details[side].get(name)
            if not isinstance(count, int):
                continue
            counts[f"{side}_{name}"] = count
            # priority는 다른 항목과 겹쳐서 빼지 않는다. Langfuse SDK와 같은 계산이다
            if not name.startswith("priority"):
                counts[side] = max(0, counts[side] - count)
    return counts

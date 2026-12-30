"""AI 모델 만들기. 모델 이름과 시간 제한은 .env에서 읽는다."""

from typing import Any, Literal
from uuid import uuid4

from langchain.chat_models import init_chat_model
from langchain_core.callbacks import CallbackManager
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig, ensure_config

from adapters.tracing import TraceApproval, attach_tracing, scoped_recorder
from common.config import positive_int, require
from common.exceptions import FatalError, RetryableError
from ports.llm import SplitPrompt
from ports.tracing import Step, TraceScope

OPENAI_URL = "https://api.openai.com/v1"


def get_llm(
    tier: Literal["LUNA", "SOL", "TERA"] = "LUNA", project: str | None = None
) -> BaseChatModel:
    """project를 주면 요청에 싣고, 접속 주소가 OpenAI의 것이 아니면 멈춘다.

    키가 다른 프로젝트의 것이면 제공자가 거절해야 한다.
    """
    model = require(f"LLM_MODEL_{tier}")
    provider = require("LLM_PROVIDER")
    api_key = require("LLM_API_KEY")
    timeout = positive_int("LLM_TIMEOUT", 60)
    options: dict[str, Any] = {}
    if project is not None:
        if provider != "openai":
            raise FatalError("프로젝트를 지정할 수 없는 AI 제공자입니다.")
        options["default_headers"] = {"OpenAI-Project": project}
    try:
        llm: BaseChatModel = init_chat_model(
            model=model,
            model_provider=provider,
            api_key=api_key,
            timeout=timeout,
            max_retries=0,  # 재시도는 워크플로우에서만 한다. 여기서도 하면 횟수가 곱해진다
            **options,
        )
    except Exception as error:
        kind = type(error).__name__
        raise FatalError(f"AI 모델을 만들 수 없습니다. LLM 설정을 확인하세요: {kind}") from None
    # 주소를 바꾸는 환경변수가 여럿이라 변수 대신 실제로 접속할 주소를 본다
    client = getattr(llm, "root_client", None)
    if project is not None and str(getattr(client, "base_url", "")).rstrip("/") != OPENAI_URL:
        raise FatalError("AI 접속 주소가 OpenAI의 것이 아닙니다.")
    return llm


class LangChainGenerator:
    """ports.llm.TextGenerator를 LangChain 모델로 채운다."""

    def __init__(
        self,
        tier: Literal["LUNA", "SOL", "TERA"] = "LUNA",
        *,
        project: str | None = None,
        trace: Step | None = None,
        trace_approval: TraceApproval | None = None,
    ) -> None:
        """trace는 Langfuse 기록이 허용된 실행에서만 넣는다. 비우면 기록하지 않는다."""
        self._llm = get_llm(tier, project)
        self._tier = tier
        self._trace_approval = trace_approval
        self._model = require(f"LLM_MODEL_{tier}") if trace_approval is not None else ""
        # 기존 생성자 옵션은 보존하되 호출별 검사 경로에는 물려주지 않는다.
        self._scoped_llm = self._llm if trace is None else self._llm.model_copy()
        attach_tracing(self._llm, trace, tier)

    def generate(self, prompt: str) -> str:
        return self._generate(self._llm, prompt)

    def generate_traced(self, prompt: str, scope: TraceScope) -> str:
        call_id = uuid4()
        recorder = scoped_recorder(self._trace_approval, scope, self._tier, self._model, call_id)
        config = None
        if recorder is not None:
            callbacks = CallbackManager.configure(
                inheritable_callbacks=ensure_config().get("callbacks"),
                local_callbacks=[recorder],
            )
            config = RunnableConfig(callbacks=callbacks, run_id=call_id)
        return self._generate(self._scoped_llm, prompt, config)

    @staticmethod
    def _generate(model: BaseChatModel, prompt: str, config: RunnableConfig | None = None) -> str:
        request: Any = (
            [SystemMessage(prompt.instructions), HumanMessage(prompt.data)]
            if isinstance(prompt, SplitPrompt)
            else prompt
        )
        try:
            message = model.invoke(request) if config is None else model.invoke(request, config)
            return str(message.text)
        except Exception as error:
            # 원래 문구와 code에는 입력이나 키 일부가 섞일 수 있어 남기지 않는다
            # 한도 소진은 요청이 몰린 것과 같은 오류로 오지만, 다시 해도 풀리지 않는다
            if getattr(error, "code", None) == "insufficient_quota":
                raise FatalError("AI 사용 한도를 다 썼습니다.") from None
            # is_retryable은 LangChain이 붙인다. 없으면 모르는 오류라 멈춘다
            kind = RetryableError if getattr(error, "is_retryable", False) else FatalError
            raise kind(f"AI 호출 실패: {type(error).__name__}") from None

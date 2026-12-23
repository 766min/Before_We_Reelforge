"""AI 모델 만들기. 모델 이름과 시간 제한은 .env에서 읽는다."""

from typing import Literal

from langchain.chat_models import init_chat_model
from langchain_core.language_models import BaseChatModel

from common.config import optional, require
from common.exceptions import FatalError, RetryableError


def get_llm(tier: Literal["LUNA", "SOL", "TERA"] = "LUNA") -> BaseChatModel:
    return init_chat_model(
        model=require(f"LLM_MODEL_{tier}"),
        model_provider=require("LLM_PROVIDER"),
        api_key=require("LLM_API_KEY"),
        timeout=int(optional("LLM_TIMEOUT", "60")),
        max_retries=2,
    )


class LangChainGenerator:
    """ports.llm.TextGenerator를 LangChain 모델로 채운다."""

    def __init__(self, tier: Literal["LUNA", "SOL", "TERA"] = "LUNA") -> None:
        self._llm = get_llm(tier)

    def generate(self, prompt: str) -> str:
        try:
            return str(self._llm.invoke(prompt).text)
        except Exception as error:
            # is_retryable은 LangChain이 붙인다. 없으면 모르는 오류라 멈춘다
            code = getattr(error, "code", None)
            # 잔액 부족은 요청이 몰린 것과 같은 오류로 오지만, 다시 해도 풀리지 않는다
            retry = getattr(error, "is_retryable", False) and code != "insufficient_quota"
            # 원래 문구에는 입력이나 키 일부가 섞일 수 있어 종류만 남긴다
            message = f"AI 호출 실패: {type(error).__name__} {code or ''}".rstrip()
            raise (RetryableError if retry else FatalError)(message) from None

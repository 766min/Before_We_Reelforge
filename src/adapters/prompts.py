"""프롬프트 읽기와 등록. 저장소 파일이나 Langfuse에서 가져온다."""

from collections.abc import Mapping

import httpx
from langfuse import Langfuse
from langfuse.api import CreateTextPromptRequest, Prompt_Text
from langfuse.api.core import ApiError, RequestOptions

from common.exceptions import FatalError, ReelforgeError, RetryableError
from ports.prompt import Prompt

# 재시도는 워크플로우에서만 한다. SDK가 등록을 다시 보내면 같은 글이 여러 버전으로 쌓인다
_ONCE: RequestOptions = {"max_retries": 0, "timeout_in_seconds": 10}


class BundledPrompts:
    """ports.prompt.PromptSource를 저장소 파일로 채운다."""

    def __init__(self, prompts: Mapping[str, str]) -> None:
        self._prompts = prompts

    def get(self, name: str) -> Prompt:
        if name not in self._prompts:
            raise FatalError(f"저장소에 없는 프롬프트입니다: {name}")
        return Prompt(name, "local", self._prompts[name])


class LangfusePrompts:
    """ports.prompt.PromptSource를 Langfuse 라벨로 채운다.

    client.get_prompt는 실패한 응답을 로그에 남기고, create_prompt는 재시도를 끌 수 없어
    client.api를 쓴다.
    """

    def __init__(self, client: Langfuse, label: str) -> None:
        self._api = client.api.prompts
        self._label = label

    def get(self, name: str) -> Prompt:
        found = self._find(name)
        if found is None:
            raise FatalError(
                f"Langfuse에 등록한 프롬프트가 없습니다: {name} ({self._label}). "
                "라벨과 LANGFUSE_BASE_URL을 확인하세요."
            )
        if not found.text.strip():
            raise FatalError(f"Langfuse 프롬프트가 비어 있습니다: {name} ({self._label})")
        return found

    def publish(self, name: str, text: str) -> tuple[Prompt, bool]:
        """라벨이 가리키는 글과 다를 때만 새 버전을 만든다. 만들었으면 True를 함께 돌려준다."""
        found = self._find(name)
        if found is not None and found.text == text:
            return found, False
        request = CreateTextPromptRequest(name=name, prompt=text, labels=[self._label])
        try:
            created = self._api.create(request=request, request_options=_ONCE)
        except Exception as error:
            raise self._failure(name, error) from None
        return Prompt(name, str(created.version), text), True

    def _find(self, name: str) -> Prompt | None:
        try:
            found = self._api.get(name, label=self._label, request_options=_ONCE)
        except Exception as error:
            if isinstance(error, ApiError) and error.status_code == 404:
                return None
            raise self._failure(name, error) from None
        if not isinstance(found, Prompt_Text):
            raise FatalError(f"Langfuse 프롬프트가 text 형식이 아닙니다: {name} ({self._label})")
        return Prompt(name, str(found.version), found.prompt)

    def _failure(self, name: str, error: Exception) -> ReelforgeError:
        # 원래 문구에는 서버 응답이 섞여 있어 종류와 상태 코드만 남긴다
        status = error.status_code if isinstance(error, ApiError) else None
        # 주소 형식이 틀리면 TransportError로 오지만 다시 해도 같다
        disconnected = isinstance(error, httpx.TransportError) and not isinstance(
            error, httpx.UnsupportedProtocol
        )
        retryable = disconnected or (status is not None and (status in (408, 429) or status >= 500))
        kind = RetryableError if retryable else FatalError
        reason = status or type(error).__name__
        return kind(f"Langfuse 호출 실패: {name} ({self._label}), {reason}")

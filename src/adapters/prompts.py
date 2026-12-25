"""프롬프트 읽기와 등록. 저장소 파일이나 Langfuse에서 가져온다."""

from collections.abc import Mapping
from hashlib import sha256
from urllib.parse import quote

import httpx
from langfuse.api import CreateTextPromptRequest, LangfuseAPI, Prompt_Text
from langfuse.api.core import ApiError, RequestOptions

from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.prompt import Prompt, PromptRef

# 재시도는 워크플로우에서만 한다. SDK가 등록을 다시 보내면 같은 글이 여러 버전으로 쌓인다
_ONCE: RequestOptions = {"max_retries": 0, "timeout_in_seconds": 10}
# 요청이 서버에 닿기 전에 난 오류. 등록되지 않은 것이 확실하다
_BAD_SETTING = (httpx.UnsupportedProtocol, httpx.LocalProtocolError, httpx.InvalidURL)
_NOT_SENT = (*_BAD_SETTING, httpx.ConnectError, httpx.ConnectTimeout)


def _check_source(name: str, ref: PromptRef | None, source_id: str) -> None:
    if ref is not None and (
        not isinstance(ref, PromptRef)
        or ref.name != name
        or ref.source_id != source_id
        or not isinstance(ref.version, str)
        or not ref.version
    ):
        raise FatalError("프롬프트 이름, 저장소 또는 버전 참조가 일치하지 않습니다.")


class BundledPrompts:
    """ports.prompt.PromptSource를 저장소 파일로 채운다."""

    def __init__(self, prompts: Mapping[str, str]) -> None:
        self._prompts = prompts

    def get(self, name: str, ref: PromptRef | None = None) -> Prompt:
        if name not in self._prompts:
            raise FatalError(f"저장소에 없는 프롬프트입니다: {name}")
        text = self._prompts[name]
        current = f"local-{sha256(text.encode()).hexdigest()[:12]}"
        _check_source(name, ref, "bundled")
        prompt = Prompt(name, current, text, "bundled")
        if ref is not None and ref != prompt.ref:
            raise FatalError(
                f"저장소의 프롬프트가 바뀌어 처음 버전이 없습니다: {name} {ref.version}"
            )
        return prompt


class LangfusePrompts:
    """ports.prompt.PromptSource를 Langfuse 라벨로 채운다.

    client.get_prompt는 실패한 응답을 로그에 남기고, create_prompt는 재시도를 끌 수 없어
    독립된 LangfuseAPI를 쓴다. approved를 주면 새 실행은 그 글과 똑같을 때만 읽는다.
    """

    def __init__(
        self,
        client: LangfuseAPI,
        label: str,
        *,
        source_id: str,
        approved: Mapping[str, str] | None = None,
    ) -> None:
        self._source_id = source_id
        self._approved = approved
        self._api = client.prompts
        self._label = label

    def get(self, name: str, ref: PromptRef | None = None) -> Prompt:
        _check_source(name, ref, self._source_id)
        version = ref.version if ref is not None else None
        found = self._find(name, version)
        if found is None:
            wanted = self._label if version is None else f"버전 {version}"
            raise FatalError(
                f"Langfuse에 등록한 프롬프트가 없습니다: {name} ({wanted}). "
                "라벨이나 버전, LANGFUSE_BASE_URL을 확인하세요."
            )
        if not found.text.strip():
            raise FatalError(f"Langfuse 프롬프트가 비어 있습니다: {name} ({self._label})")
        if ref is not None and found.ref != ref:
            raise FatalError("고정한 프롬프트의 버전 또는 본문이 다릅니다.")
        # 이어서 하는 실행은 시작할 때의 글을 쓴다. 그 뒤 승인된 글이 바뀌어도 막지 않는다
        if ref is None and self._approved is not None and self._approved.get(name) != found.text:
            raise FatalError(
                f"승인된 저장소의 글과 다릅니다: {name} ({self._label}, 버전 {found.version}). "
                "docs/prompts.md의 '승인된 글과 다르다고 나올 때'를 확인하세요."
            )
        return found

    def publish(self, name: str, text: str) -> tuple[Prompt, bool]:
        """라벨이 가리키는 글과 다를 때만 새 버전을 만든다. 만들었으면 True를 함께 돌려준다.

        만들어졌는지 모르면 다시 보내지 않고 ManualRequiredError를 낸다.
        """
        found = self._find(name)
        if found is not None and found.text == text:
            return found, False
        request = CreateTextPromptRequest(name=name, prompt=text, labels=[self._label])
        try:
            answer = self._api.create(request=request, request_options=_ONCE)
        except Exception as error:
            if self._was_rejected(error):
                raise self._failure(name, error) from None
            raise self._unknown(name, "등록됐는지 알 수 없습니다") from None
        created = self._matching(answer, name, self._label, None)
        if created is None or created.text != text:
            raise self._unknown(name, "등록 응답이 보낸 내용과 다릅니다")
        self._read_back(created)
        return created, True

    def _read_back(self, created: Prompt) -> None:
        number = int(created.version)
        try:
            answer = self._api.get(
                quote(created.name, safe=""), version=number, request_options=_ONCE
            )
        except Exception:
            answer = None
        if self._matching(answer, created.name, self._label, number) != created:
            raise self._unknown(
                created.name, f"버전 {number}을 등록했지만 다시 읽어 확인하지 못했습니다"
            )

    def _find(self, name: str, version: str | None = None) -> Prompt | None:
        label = self._label if version is None else None
        number = None
        if version is not None:
            if not (
                len(version) <= 20 and version.isascii() and version.isdigit() and int(version) > 0
            ):
                raise FatalError(f"Langfuse 버전이 아닙니다: {name} ({version!r})")
            number = int(version)
        try:
            answer = self._api.get(
                quote(name, safe=""), version=number, label=label, request_options=_ONCE
            )
        except Exception as error:
            if isinstance(error, ApiError) and error.status_code == 404:
                return None
            raise self._failure(name, error) from None
        if not isinstance(answer, Prompt_Text):
            raise FatalError(f"Langfuse 프롬프트가 text 형식이 아닙니다: {name} ({self._label})")
        found = self._matching(answer, name, label, number)
        if found is None:
            raise FatalError(f"Langfuse가 다른 프롬프트를 돌려줬습니다: {name} ({self._label})")
        return found

    def _matching(
        self, answer: object, name: str, label: str | None, version: int | None
    ) -> Prompt | None:
        """요청한 이름, 라벨, 버전의 응답일 때만 Prompt로 바꾼다."""
        if (
            not isinstance(answer, Prompt_Text)
            or answer.name != name
            or answer.version < 1
            or (label is not None and label not in answer.labels)
            or (version is not None and answer.version != version)
        ):
            return None
        return Prompt(name, str(answer.version), answer.prompt, self._source_id)

    @staticmethod
    def _was_rejected(error: Exception) -> bool:
        """등록되지 않은 것이 확실한가. 시간 초과(408)와 서버 오류는 저장한 뒤에도 올 수 있다."""
        if isinstance(error, ApiError):
            status = error.status_code
            return status is not None and 400 <= status < 500 and status != 408
        return isinstance(error, _NOT_SENT)

    def _unknown(self, name: str, reason: str) -> ManualRequiredError:
        return ManualRequiredError(
            f"{reason}: {name} ({self._label}). "
            "다시 등록하기 전에 Langfuse 화면에서 버전을 확인하세요."
        )

    def _failure(self, name: str, error: Exception) -> ReelforgeError:
        # 원래 문구에는 서버 응답이 섞여 있어 종류와 상태 코드만 남긴다
        status = error.status_code if isinstance(error, ApiError) else None
        # 주소나 키의 형식이 틀리면 TransportError로 오지만 다시 해도 같다
        disconnected = isinstance(error, httpx.TransportError) and not isinstance(
            error, _BAD_SETTING
        )
        retryable = disconnected or (status is not None and (status in (408, 429) or status >= 500))
        kind = RetryableError if retryable else FatalError
        reason = status or type(error).__name__
        return kind(f"Langfuse 호출 실패: {name} ({self._label}), {reason}")

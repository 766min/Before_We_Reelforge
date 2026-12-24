"""쓰는 프롬프트 목록. 실행하면 저장소의 글을 Langfuse에 등록한다."""

from urllib.parse import urlsplit

from langfuse import Langfuse

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.config import optional, require
from common.exceptions import FatalError, ReelforgeError
from ports.prompt import PromptSource
from storyboard.pilot import PROMPT

BUNDLED = {"storyboard-pilot": PROMPT}


def get_prompt_source() -> PromptSource:
    """REELFORGE_PROMPT_LABEL이 비어 있으면 저장소 파일, 있으면 그 라벨의 Langfuse 버전을 쓴다."""
    label = optional("REELFORGE_PROMPT_LABEL", "")
    return _langfuse(label) if label else BundledPrompts(BUNDLED)


def _langfuse(label: str) -> LangfusePrompts:
    client = Langfuse(
        public_key=require("LANGFUSE_PUBLIC_KEY"),
        secret_key=require("LANGFUSE_SECRET_KEY"),
        base_url=_base_url(),
        tracing_enabled=False,  # 실행 기록은 아직 보내지 않는다
    )
    return LangfusePrompts(client, label)


def _base_url() -> str:
    """키를 암호화하지 않고 보내지 않도록 https만 받는다. 내 컴퓨터의 가짜 서버만 http를 쓴다."""
    url = require("LANGFUSE_BASE_URL")
    try:
        parts = urlsplit(url)
        host, _ = parts.hostname, parts.port  # 포트가 숫자가 아니면 ValueError
    except ValueError:
        host = None
    local = host in ("localhost", "127.0.0.1", "::1")
    if not host or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise FatalError("LANGFUSE_BASE_URL은 https://로 시작하는 주소여야 합니다.")
    return url


def main() -> None:
    try:
        prompts = _langfuse(require("REELFORGE_PROMPT_LABEL"))
        for name, text in BUNDLED.items():
            prompt, created = prompts.publish(name, text)
            print(f"{name} 버전 {prompt.version} ({'새로 등록' if created else '변경 없음'})")
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()

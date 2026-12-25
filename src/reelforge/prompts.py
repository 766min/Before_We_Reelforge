"""쓰는 프롬프트 목록. 실행하면 저장소의 글을 Langfuse에 등록한다."""

from hashlib import sha256
from urllib.parse import urlsplit

from langfuse.api import LangfuseAPI

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.config import optional, require
from common.exceptions import FatalError, ReelforgeError
from ports.prompt import PromptSource
from storyboard.pilot import PROMPT

# PR로 확인한 글. production 라벨의 새 실행은 이 글과 똑같아야 한다
BUNDLED = {"storyboard-pilot": PROMPT}
PRODUCTION = "production"


def get_prompt_source() -> PromptSource:
    """REELFORGE_PROMPT_LABEL이 비어 있으면 저장소 파일, 있으면 그 라벨의 Langfuse 버전을 쓴다."""
    label = optional("REELFORGE_PROMPT_LABEL", "")
    return _langfuse(label) if label else BundledPrompts(BUNDLED)


def _langfuse(label: str) -> LangfusePrompts:
    public_key = require("LANGFUSE_PUBLIC_KEY")
    base_url = _base_url()
    source_id = (
        "langfuse-" + sha256((base_url.rstrip("/") + "\0" + public_key).encode("utf-8")).hexdigest()
    )
    # 상위 SDK는 같은 공개 키의 이전 주소를 재사용할 수 있어 저장소마다 연결을 만든다.
    client = LangfuseAPI(
        username=public_key,
        x_langfuse_public_key=public_key,
        password=require("LANGFUSE_SECRET_KEY"),
        base_url=base_url,
        follow_redirects=False,
    )
    approved = BUNDLED if label == PRODUCTION else None
    return LangfusePrompts(client, label, source_id=source_id, approved=approved)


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
        # 시험 라벨에 등록하면 팀원이 시험하던 버전에서 라벨이 떨어진다
        if require("REELFORGE_PROMPT_LABEL") != PRODUCTION:
            raise FatalError(f"등록은 REELFORGE_PROMPT_LABEL={PRODUCTION}일 때만 합니다.")
        prompts = _langfuse(PRODUCTION)
        for name, text in BUNDLED.items():
            prompt, created = prompts.publish(name, text)
            print(f"{name} 버전 {prompt.version} ({'새로 등록' if created else '변경 없음'})")
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None


if __name__ == "__main__":
    main()

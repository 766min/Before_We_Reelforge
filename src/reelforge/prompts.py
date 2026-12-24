"""쓰는 프롬프트 목록. 실행하면 저장소의 글을 Langfuse에 등록한다."""

from langfuse import Langfuse

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.config import optional, require
from common.exceptions import ReelforgeError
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
        base_url=require("LANGFUSE_BASE_URL"),
        tracing_enabled=False,  # 실행 기록은 아직 보내지 않는다
    )
    return LangfusePrompts(client, label)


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

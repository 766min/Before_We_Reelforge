"""쓰는 프롬프트 목록. 실행하면 저장소의 글을 Langfuse에 등록한다."""

import re
from hashlib import sha256

from langfuse.api import LangfuseAPI

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.config import langfuse_base_url, optional, require
from common.exceptions import FatalError, ReelforgeError
from ports.prompt import Prompt, PromptRef, PromptSource
from storyboard.pilot import PROMPT, TEMPLATE_VERSION

# PR로 확인한 글. production 라벨의 새 실행은 이 글과 똑같아야 한다
PILOT = "storyboard-pilot"
BUNDLED = {PILOT: PROMPT}
PRODUCTION = "production"


def get_prompt_source() -> PromptSource:
    """REELFORGE_PROMPT_LABEL이 비어 있으면 저장소 파일, 있으면 그 라벨의 Langfuse 버전을 쓴다."""
    return _source_for_label(optional("REELFORGE_PROMPT_LABEL", ""))


def _source_for_label(label: str) -> PromptSource:
    return _langfuse(label) if label else BundledPrompts(BUNDLED)


def start_pilot_prompt() -> tuple[Prompt, str, bool]:
    """첫 콘티를 쓰기 전에 호출한다. 호출자는 참조, 템플릿, 운영 여부를 함께 보관한다."""
    label = optional("REELFORGE_PROMPT_LABEL", "")
    return _source_for_label(label).get(PILOT), TEMPLATE_VERSION, label == PRODUCTION


def resume_pilot_prompt(
    saved: object, template_version: str | None, *, started_in_production: bool | None
) -> Prompt:
    """첫 콘티가 없어도 시작 시점의 템플릿과 저장된 참조가 모두 있어야 재개한다."""
    if template_version != TEMPLATE_VERSION:
        raise FatalError("실행 시작 당시의 콘티 템플릿 버전을 확인할 수 없거나 변경됐습니다.")
    if not isinstance(saved, dict) or not all(
        isinstance(value, str) and value.strip() for value in saved.values()
    ):
        raise FatalError("저장된 프롬프트 참조가 없거나 불완전합니다.")
    try:
        ref = PromptRef(**saved)
    except TypeError:
        raise FatalError("저장된 프롬프트 참조 형식이 잘못됐습니다.") from None
    if ref.name != PILOT or not re.fullmatch(r"[0-9a-f]{64}", ref.content_sha256):
        raise FatalError("저장된 콘티 프롬프트 이름 또는 해시가 잘못됐습니다.")
    version_pattern = r"local-[0-9a-f]{12}" if ref.source_id == "bundled" else r"[1-9][0-9]{0,19}"
    if not re.fullmatch(version_pattern, ref.version):
        raise FatalError("저장된 콘티 프롬프트 버전 형식이 잘못됐습니다.")
    label = optional("REELFORGE_PROMPT_LABEL", "")
    if started_in_production is not (label == PRODUCTION):
        raise FatalError("실행 시작 당시의 운영 여부가 없거나 현재 설정과 다릅니다.")
    return _source_for_label(label).get(PILOT, ref)


def _langfuse(label: str) -> LangfusePrompts:
    public_key = require("LANGFUSE_PUBLIC_KEY")
    base_url = langfuse_base_url()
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

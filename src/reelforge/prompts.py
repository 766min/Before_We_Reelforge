"""쓰는 프롬프트 목록. 실행하면 저장소의 글을 Langfuse에 등록한다."""

import json
import os
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from langfuse.api import LangfuseAPI

from adapters.prompts import BundledPrompts, LangfusePrompts
from common.config import langfuse_base_url, optional, require
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError
from common.private_folder import make_private_folder, others_allowed
from ports.prompt import Prompt, PromptRef, PromptSource
from reelforge.state import State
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


_PIN_LOCK = threading.Lock()


class _ResumePrompt(Protocol):
    def __call__(
        self,
        saved: object,
        template_version: str | None,
        *,
        started_in_production: bool | None,
    ) -> Prompt: ...


@dataclass(frozen=True)
class PinnedPilotPrompt:
    """실행 ID별로 파일럿 프롬프트 참조와 템플릿·운영 여부를 파일에 고정한다."""

    folder: Path
    start_prompt: Callable[[], tuple[Prompt, str, bool]] = start_pilot_prompt
    resume_prompt: _ResumePrompt = resume_pilot_prompt

    def __call__(self, s: State) -> Prompt:
        run_id = s["run_id"]
        if not isinstance(run_id, str) or not re.fullmatch(r"[a-z0-9_-]+", run_id):
            raise FatalError("실행 ID를 프롬프트 파일 이름으로 쓸 수 없습니다.")
        make_private_folder(self.folder)
        if sys.platform != "win32" and self.folder.stat().st_mode & 0o077:
            raise FatalError(f"{self.folder} 폴더를 본인만 열 수 있게 하세요 (chmod 700).")
        path = self.folder / f"{run_id}.prompt.json"
        with _PIN_LOCK:
            existing = self._read_if_present(path)
        if existing is not None:
            return self._resume(existing)

        prompt, template_version, started_in_production = self.start_prompt()
        payload = json.dumps(
            {
                "ref": asdict(prompt.ref),
                "template_version": template_version,
                "started_in_production": started_in_production,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        with _PIN_LOCK:
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                existing = self._read_if_present(path)
            else:
                file_obj = None
                try:
                    file_obj = os.fdopen(fd, "wb")
                    file_obj.write(payload)
                    file_obj.close()
                except BaseException:
                    if file_obj is not None:
                        file_obj.close()
                    else:
                        os.close(fd)
                    path.unlink(missing_ok=True)
                    raise
                return prompt
        if existing is None:
            raise ManualRequiredError("저장한 프롬프트 파일을 읽을 수 없습니다.")
        return self._resume(existing)

    def _read_if_present(self, path: Path) -> bytes | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        if others_allowed(path):
            raise ManualRequiredError("다른 사용자도 열 수 있던 프롬프트 파일입니다.")
        return raw

    def _resume(self, raw: bytes) -> Prompt:
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("프롬프트 파일 형식이 잘못됐습니다.")
            ref = data["ref"]
            template_version = data["template_version"]
            started_in_production = data["started_in_production"]
        except (ValueError, KeyError, TypeError):
            raise ManualRequiredError("저장한 프롬프트 파일을 읽을 수 없습니다.") from None
        return self.resume_prompt(
            ref,
            template_version,
            started_in_production=started_in_production,
        )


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

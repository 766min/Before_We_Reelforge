"""쓰는 프롬프트 목록. 실행하면 저장소의 글을 Langfuse에 등록한다."""

import json
import os
import re
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol

from langfuse.api import LangfuseAPI

from adapters import storyboards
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
_PIN_KEYS = frozenset({"ref", "template_version", "started_in_production"})
_HISTORY_KEYS = (
    "phase",
    "expected",
    "candidates",
    "results",
    "to_revise",
    "revision_counts",
    "master_revision_count",
    "reselect_count",
    "selected_id",
    "closed_selections",
)


def _reject_constant(_value: str) -> object:
    raise ValueError("Invalid JSON constant")


def _state_has_storyboard_history(s: State) -> bool:
    return any(s.get(key) for key in _HISTORY_KEYS)


def _extract_record(data: object) -> dict[str, Any]:
    if not isinstance(data, dict) or data.keys() != _PIN_KEYS:
        raise ManualRequiredError("저장한 프롬프트 파일을 읽을 수 없습니다.")
    return {
        "ref": data["ref"],
        "template_version": data["template_version"],
        "started_in_production": data["started_in_production"],
    }


def _canonical_record(record: dict[str, Any]) -> str:
    try:
        return json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        raise ManualRequiredError("저장한 프롬프트 파일을 읽을 수 없습니다.") from None


def _parse_pin_bytes(raw: bytes) -> dict[str, Any]:
    try:
        data = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, TypeError):
        raise ManualRequiredError("저장한 프롬프트 파일을 읽을 수 없습니다.") from None
    return _extract_record(data)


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
    """실행 ID별로 파일럿 프롬프트 참조와 템플릿·운영 여부를 고정한다.

    read_pin, save_pin: 고정 정보를 폴더 밖에도 남기는 저장소. 없으면 폴더의 파일을 잃은
    기존 실행은 복구하지 못하고 ManualRequiredError로 멈춘다. 새 프롬프트로 잇지 않는다.
    """

    folder: Path
    start_prompt: Callable[[], tuple[Prompt, str, bool]] = start_pilot_prompt
    resume_prompt: _ResumePrompt = resume_pilot_prompt
    has_history: Callable[[str], bool] | None = storyboards.has_run_history
    read_pin: Callable[[str], dict[str, Any] | None] | None = None
    save_pin: Callable[[str, dict[str, Any]], None] | None = None

    def __post_init__(self) -> None:
        if (self.read_pin is None) != (self.save_pin is None):
            raise FatalError("프롬프트 영속 저장소에는 read_pin과 save_pin을 함께 지정해야 합니다.")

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
        local_record = _parse_pin_bytes(existing) if existing is not None else None

        if self.read_pin is not None:
            persisted = self.read_pin(run_id)
            if persisted is not None:
                persisted_record = _extract_record(persisted)
                canonical_persisted = _canonical_record(persisted_record)
                if local_record is not None and _canonical_record(local_record) != (
                    canonical_persisted
                ):
                    raise ManualRequiredError("저장한 프롬프트 파일이 실행 원장과 다릅니다.")
                prompt = self._resume_record(persisted_record)
                if local_record is None:
                    raced = self._write_atomic_if_absent(path, persisted_record)
                    if raced is not None and _canonical_record(raced) != canonical_persisted:
                        raise ManualRequiredError("저장한 프롬프트 파일이 실행 원장과 다릅니다.")
                return prompt
            if local_record is not None:
                raise ManualRequiredError("실행 원장에 프롬프트 고정 정보가 없습니다.")
        elif local_record is not None:
            return self._resume_record(local_record)

        if (
            _state_has_storyboard_history(s)
            or self.has_history is None
            or self.has_history(run_id) is not False
        ):
            raise ManualRequiredError(
                "이미 콘티 생성 이력이 있는 실행의 프롬프트 고정 정보를 찾을 수 없습니다."
            )

        prompt, template_version, started_in_production = self.start_prompt()
        record = {
            "ref": asdict(prompt.ref),
            "template_version": template_version,
            "started_in_production": started_in_production,
        }
        canonical_new = _canonical_record(record)
        if self.save_pin is not None:
            assert self.read_pin is not None
            self.save_pin(run_id, record)
            confirmed = self.read_pin(run_id)
            if confirmed is None:
                raise ManualRequiredError("프롬프트 고정 정보를 실행 원장에 저장하지 못했습니다.")
            confirmed_record = _extract_record(confirmed)
            canonical_confirmed = _canonical_record(confirmed_record)
            if canonical_confirmed != canonical_new:
                resumed = self._resume_record(confirmed_record)
                raced = self._write_atomic_if_absent(path, confirmed_record)
                if raced is not None and _canonical_record(raced) != canonical_confirmed:
                    raise ManualRequiredError("저장한 프롬프트 파일이 실행 원장과 다릅니다.")
                return resumed
            expected_record = confirmed_record
            expected_canonical = canonical_confirmed
        else:
            expected_record = record
            expected_canonical = canonical_new

        raced = self._write_atomic_if_absent(path, expected_record)
        if raced is None:
            return prompt
        if self.read_pin is not None and _canonical_record(raced) != expected_canonical:
            raise ManualRequiredError("저장한 프롬프트 파일이 실행 원장과 다릅니다.")
        return self._resume_record(raced)

    def _write_atomic_if_absent(self, path: Path, record: dict[str, Any]) -> dict[str, Any] | None:
        payload = _canonical_record(record).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=self.folder)
        tmp_path = Path(tmp_name)
        try:
            try:
                file_obj = os.fdopen(fd, "wb")
            except BaseException:
                os.close(fd)
                raise
            try:
                file_obj.write(payload)
            finally:
                file_obj.close()
            with _PIN_LOCK:
                try:
                    os.link(tmp_path, path)
                except FileExistsError:
                    existing = self._read_if_present(path)
                else:
                    return None
        finally:
            tmp_path.unlink(missing_ok=True)
        if existing is None:
            raise ManualRequiredError("저장한 프롬프트 파일을 읽을 수 없습니다.")
        return _parse_pin_bytes(existing)

    def _read_if_present(self, path: Path) -> bytes | None:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None
        if others_allowed(path):
            raise ManualRequiredError("다른 사용자도 열 수 있던 프롬프트 파일입니다.")
        return raw

    def _resume_record(self, record: dict[str, Any]) -> Prompt:
        return self.resume_prompt(
            record["ref"],
            record["template_version"],
            started_in_production=record["started_in_production"],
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

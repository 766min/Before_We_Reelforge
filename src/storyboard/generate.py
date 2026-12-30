"""화자 한 명의 콘티 한 편을 AI로 만든다. 병렬 실행, 저장, 평가는 부르는 쪽이 한다."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from common.exceptions import FatalError, RetryableError
from ports.llm import SplitPrompt, TextGenerator
from ports.prompt import Prompt, PromptRef
from ports.tracing import TraceScope, generate_with_trace

from .pilot import (
    CHANNEL,
    TEMPLATE_VERSION,
    Persona,
    PilotInput,
    SourceConflict,
    parse_output,
    to_saved,
)

# 지침 파일을 고치면 번호를 올린다. 저장한 콘티가 어떤 지침으로 쓰였는지 이 번호로 안다
PERSONAS = {"doldori": 1, "ieum": 1, "suseong": 1, "master": 1}
MAX_CALLS = 3  # 콘티 한 편에 AI를 부르는 횟수. 처음 부른 것까지 센다


@dataclass(frozen=True)
class Draft:
    storyboard: dict[str, Any]  # to_saved가 만든 원문. 아래 두 값은 원문에 섞지 않는다
    prompt_ref: PromptRef
    technical_retry_count: int


@dataclass(frozen=True)
class NeedsInput:
    missing: list[str]


def make_candidate_id(run_id: str, speaker_id: str) -> str:
    return f"{run_id}-{speaker_id}"


def load_persona(speaker_id: str) -> tuple[Persona, str]:
    """화자 지침과 persona_version."""
    if speaker_id not in PERSONAS:
        raise FatalError("등록하지 않은 화자입니다.")
    path = Path(__file__).parent / "personas" / f"{speaker_id}.md"
    persona = Persona(speaker_id=speaker_id, guide=path.read_text(encoding="utf-8"))
    return persona, f"{speaker_id}@{PERSONAS[speaker_id]}"


def same_guides(previous: dict[str, Any], persona_version: str) -> bool:
    """지금과 같은 템플릿과 화자 지침으로 썼는가. 다르면 고치기 전과 후의 평가를 비교할 수 없다."""
    return (previous["template_version"], previous["persona_version"]) == (
        TEMPLATE_VERSION,
        persona_version,
    )


def _trace_scope(data: PilotInput) -> TraceScope | None:
    if old := data.revision:
        return TraceScope(
            step="revise-storyboard",
            target_id=old.candidate_id,
            version=old.previous_version,
        )
    # 입력 검증에서 모든 근거가 같은 TIL 판본을 가리키는지 확인했다.
    til_id, raw_version = data.sources[0].ref.split("#", 1)[0].split("@")
    try:
        version = int(raw_version)
    except ValueError:
        return None
    return TraceScope(step="generate-storyboard", target_id=til_id, version=version)


def generate_storyboard(
    data: PilotInput,
    *,
    run_id: str,
    prompt: Prompt,
    llm: TextGenerator,
    may_send: Callable[[str], bool],
    last_version: int = 0,
) -> Draft | NeedsInput | SourceConflict:
    """revision이 있으면 그 콘티의 다음 버전을, 없으면 새 콘티를 만든다.

    may_send: 이 글을 지금 외부 AI에 보내도 되는가. 부를 때마다 확인하고, 확인한 글만 보낸다.
    last_version: 관리자가 "다시 생성"을 골라 새로 쓸 때, 이 화자가 이번 실행에서 쓴 마지막 버전.
    """
    if type(last_version) is not int or last_version < 0:
        raise FatalError("마지막 콘티 버전은 0 이상의 정수여야 합니다.")
    try:
        # 만든 뒤에 바뀐 값까지 다시 검사한 복사본. 도중에 원본이 바뀌어도 그대로다
        data = PilotInput.model_validate_json(data.model_dump_json(warnings=False))
    except ValueError:
        raise FatalError("콘티 입력이 형식에 맞지 않습니다.") from None
    if missing := data.missing():
        return NeedsInput(missing)
    persona, persona_version = load_persona(data.persona.speaker_id)
    if data.persona != persona:
        # 다른 지침으로 쓴 콘티에 등록된 버전 번호가 붙는 것을 막는다
        raise FatalError("화자 지침이 등록한 파일과 다릅니다.")
    if data.channel != CHANNEL:
        raise FatalError("채널 기준이 공통 설정과 다릅니다.")
    old = data.revision
    candidate_id = make_candidate_id(run_id, persona.speaker_id)
    if old and old.candidate_id != candidate_id:
        raise FatalError("다른 실행의 콘티는 고칠 수 없습니다.")
    if old and not same_guides(old.previous_storyboard, persona_version):
        raise FatalError("다른 템플릿이나 화자 지침으로 쓴 콘티는 고칠 수 없습니다.")

    # 원문은 자료 메시지에만 넣는다
    original = f"## 입력\n\n{data.model_dump_json()}"
    feedback = ""

    def remember(category: str, field: str) -> None:
        nonlocal feedback
        feedback = f"이전 응답 검증 오류: {category} {field}\n\n"

    retries = 0
    while True:
        text = SplitPrompt(f"{prompt.text}\n\n", feedback + original)
        if may_send(text) is not True:
            raise FatalError("콘티 입력을 외부 AI에 보낼 수 없습니다.")
        try:
            answer = generate_with_trace(llm, text, _trace_scope(data))
            output = parse_output(answer, data.sources, on_invalid=remember)
            break
        except RetryableError:
            retries += 1
            if retries == MAX_CALLS:
                raise
            time.sleep(retries)
    if isinstance(output, SourceConflict):
        return output

    storyboard = to_saved(
        output,
        candidate_id=candidate_id,
        version=(old.previous_version if old else last_version) + 1,
        speaker_id=persona.speaker_id,
        persona_version=persona_version,
    )
    return Draft(storyboard, prompt.ref, retries)

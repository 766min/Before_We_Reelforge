"""파일럿 콘티: AI에게 줄 입력, AI 출력 검사, 저장할 모양."""

from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from common.exceptions import RetryableError

TEMPLATE_VERSION = "pilot@0.9.7"
_HERE = Path(__file__).parent
PROMPT = (_HERE / "pilot_prompt.md").read_text(encoding="utf-8")

Text = Annotated[str, Field(pattern=r"\S")]  # 빈칸만 있으면 안 된다


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- 입력 (코드 → AI) ----


class Persona(_Model):
    speaker_id: str
    guide: str


class Source(_Model):
    ref: Text
    text: Text


class Channel(_Model):
    audience: Text
    concept: Text
    restrictions: list[Text]


class Feedback(_Model):
    location: Text
    detail: Text
    evidence_refs: list[str]


class Revision(_Model):
    previous_version: int = Field(ge=1)
    previous_storyboard: dict[str, Any]
    feedback: list[Feedback] = Field(min_length=1)


CHANNEL = Channel.model_validate_json((_HERE / "channel.json").read_text(encoding="utf-8"))


class PilotInput(_Model):
    mode: Literal["pilot"] = "pilot"
    topic: str
    answer: str
    visual_requirement: str
    persona: Persona
    sources: list[Source]
    channel: Channel = CHANNEL
    revision: Revision | None = None

    def missing(self) -> list[str]:
        """빠진 자료 이름. 하나라도 있으면 AI를 부르지 않는다 (NEEDS_INPUT)."""
        filled = {
            "topic": self.topic.strip(),
            "answer": self.answer.strip(),
            "visual_requirement": self.visual_requirement.strip(),
            "persona": self.persona.speaker_id.strip() and self.persona.guide.strip(),
            "sources": self.sources,
        }
        return [name for name, value in filled.items() if not value]


# ---- 출력 (AI → 코드) ----


class _Scene(_Model):
    narration: Text
    subtitle: Text
    screen: Text
    evidence_refs: list[str]


class EmptyVisual(_Model):
    pass


def _check_numbers(name: str, numbers: list[int], last: int) -> None:
    if any(not 1 <= number <= last for number in numbers):
        raise ValueError(f"{name}는 1~{last} 안에 있어야 한다")


class CodeVisual(_Model):
    language: Text
    code: Text
    highlight_lines: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _lines_exist(self) -> Self:
        _check_numbers("highlight_lines", self.highlight_lines, len(self.code.splitlines()))
        return self


class FlowVisual(_Model):
    kind: Literal["flow"]
    steps: list[Text] = Field(min_length=1)
    highlight_steps: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _steps_exist(self) -> Self:
        _check_numbers("highlight_steps", self.highlight_steps, len(self.steps))
        return self


class ComparisonVisual(_Model):
    kind: Literal["comparison"]
    left: Text
    right: Text
    difference: Text
    highlight: Literal["left", "right", "both"]


class TitleCardScene(_Scene):
    visual_type: Literal["title_card"]
    visual: EmptyVisual


class CodeScene(_Scene):
    visual_type: Literal["code"]
    visual: CodeVisual


class DiagramScene(_Scene):
    visual_type: Literal["diagram"]
    visual: Annotated[FlowVisual | ComparisonVisual, Field(discriminator="kind")]


Scene = Annotated[TitleCardScene | CodeScene | DiagramScene, Field(discriminator="visual_type")]


class Storyboard(_Model):
    status: Literal["OK"]
    hook_type: Literal["question", "situation", "claim", "myth", "result"]
    title: Text
    caption: Text
    scenes: list[Scene] = Field(min_length=1)


class Conflict(_Model):
    detail: Text
    evidence_refs: list[str]


class SourceConflict(_Model):
    status: Literal["SOURCE_CONFLICT"]
    conflicts: list[Conflict] = Field(min_length=1)


_OUTPUT: TypeAdapter[Storyboard | SourceConflict] = TypeAdapter(
    Annotated[Storyboard | SourceConflict, Field(discriminator="status")]
)


def parse_output(raw: str, sources: list[Source]) -> Storyboard | SourceConflict:
    """형식이 틀리면 RetryableError. 같은 입력으로 다시 부르고, 고칠 기회에서 빼지 않는다."""
    try:
        output = _OUTPUT.validate_json(raw)
    except ValidationError as error:
        raise RetryableError(f"콘티 형식 오류: {error}") from error

    items = output.scenes if isinstance(output, Storyboard) else output.conflicts
    unknown = {ref for item in items for ref in item.evidence_refs} - {s.ref for s in sources}
    if unknown:
        raise RetryableError(f"sources에 없는 근거 번호: {sorted(unknown)}")
    return output


def warnings(storyboard: Storyboard) -> list[str]:
    """권장 기준을 벗어난 곳. 탈락시키지 않고 표시만 한다."""
    found = []
    length = sum(_length(scene.narration) for scene in storyboard.scenes)
    if not 200 <= length <= 500:
        found.append(f"전체 대사 {length}자 (권장 200~500자)")
    if not 5 <= len(storyboard.scenes) <= 10:
        found.append(f"장면 {len(storyboard.scenes)}개 (권장 5~10개)")
    for number, scene in enumerate(storyboard.scenes, start=1):
        if _length(scene.subtitle) > 20:
            found.append(f"s{number}.subtitle {_length(scene.subtitle)}자 (권장 20자 이하)")
        if not scene.evidence_refs:
            found.append(f"s{number}.evidence_refs 비어 있음")
    return found


def _length(text: str) -> int:
    return len("".join(text.split()))


def to_saved(
    storyboard: Storyboard,
    *,
    candidate_id: str,
    version: int,
    speaker_id: str,
    persona_version: str,
) -> dict[str, Any]:
    """저장할 모양. ID, 버전, 화자, 장면 번호는 AI가 아니라 코드가 붙인다."""
    body = storyboard.model_dump(exclude={"status"})
    scenes = [{"scene_id": f"s{n}", **scene} for n, scene in enumerate(body["scenes"], start=1)]
    return {
        "candidate_id": candidate_id,
        "version": version,
        "speaker_id": speaker_id,
        "persona_version": persona_version,
        "template_version": TEMPLATE_VERSION,
        **body,
        "scenes": scenes,
    }

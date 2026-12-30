"""파일럿 콘티: AI에게 줄 입력, AI 출력 검사, 저장할 모양."""

import hashlib
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

from common.exceptions import RetryableError

# 입력 칸, 출력 형식, 공통 프롬프트를 바꾸면 올린다. 저장한 콘티가 무엇으로 쓰였는지 이 번호로 안다
TEMPLATE_VERSION = "pilot@0.9.10"
_HERE = Path(__file__).parent
PROMPT = (_HERE / "pilot_prompt.md").read_text(encoding="utf-8")

Text = Annotated[str, Field(pattern=r"\S")]  # 빈칸만 있으면 안 된다
Ref = Annotated[str, Field(pattern=r"^[^@#\s]+@[1-9][0-9]*#[1-9][0-9]*$")]  # TIL이름@버전#번호


class _Model(BaseModel):
    # 오류 문구에 입력값(개인정보, 비공개 자료)을 넣지 않는다
    model_config = ConfigDict(hide_input_in_errors=True)

    @model_validator(mode="before")
    @classmethod
    def _no_unknown_fields(cls, data: Any) -> Any:
        # extra="forbid"는 모르는 칸의 이름을 오류에 그대로 적어서 직접 막는다
        if isinstance(data, dict) and not data.keys() <= cls.model_fields.keys():
            raise ValueError("모르는 칸이 있다")
        return data


# ---- 입력 (코드 → AI) ----


class Persona(_Model):
    speaker_id: str
    guide: str


class Source(_Model):
    ref: Ref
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
    candidate_id: Text  # 고치려는 콘티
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
    comment: Text | None = None  # 관리자가 "다시 생성"을 고르며 남긴 의견
    revision: Revision | None = None

    @model_validator(mode="after")
    def _refs_fit(self) -> Self:
        if len({source.ref for source in self.sources}) != len(self.sources):
            raise ValueError("sources의 근거 번호가 겹친다")
        if len({source.ref.split("#")[0] for source in self.sources}) > 1:
            raise ValueError("sources에 다른 TIL이나 다른 버전의 사실이 섞였다")
        return self

    @model_validator(mode="after")
    def _revision_fits(self) -> Self:
        if self.revision and self.comment:
            raise ValueError("새로 쓰라는 comment와 고치라는 revision을 함께 넣었다")
        if self.revision is None or self.missing():
            return self
        raw = self.revision.previous_storyboard
        try:
            previous = SavedStoryboard.model_validate(raw)
        except ValidationError as error:
            raise ValueError(f"previous_storyboard 형식 오류: {_summary(error)}") from None
        if previous.candidate_id != self.revision.candidate_id:
            raise ValueError("previous_storyboard가 고치려는 콘티가 아니다")
        if previous.speaker_id != self.persona.speaker_id:
            raise ValueError("previous_storyboard의 화자가 persona와 다르다")
        if previous.version != self.revision.previous_version:
            raise ValueError("previous_storyboard의 버전이 previous_version과 다르다")
        if previous.content_sha256 != _content_sha256(raw):
            raise ValueError("previous_storyboard의 내용이 저장할 때와 다르다")

        if unknown := _unknown_refs(previous.scenes, self.sources):
            raise ValueError(f"previous_storyboard에서 sources에 없는 근거를 쓴 장면: {unknown}")
        feedback = self.revision.feedback
        if unknown := _unknown_refs(feedback, self.sources):
            raise ValueError(f"feedback에서 sources에 없는 근거를 쓴 순서: {unknown}")
        if lost := [n for n, f in enumerate(feedback, start=1) if not has_place(raw, f.location)]:
            raise ValueError(f"feedback에서 이전 콘티에 없는 위치를 가리킨 순서: {lost}")
        return self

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


HookType = Literal["question", "situation", "claim", "myth", "result"]
Scene = Annotated[TitleCardScene | CodeScene | DiagramScene, Field(discriminator="visual_type")]


class Storyboard(_Model):
    status: Literal["OK"]
    hook_type: HookType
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


# ---- 저장한 콘티 (to_saved가 만든 모양) ----


class _SavedTitleCard(TitleCardScene):
    scene_id: str


class _SavedCode(CodeScene):
    scene_id: str


class _SavedDiagram(DiagramScene):
    scene_id: str


_SavedScene = Annotated[
    _SavedTitleCard | _SavedCode | _SavedDiagram, Field(discriminator="visual_type")
]


class SavedStoryboard(_Model):
    candidate_id: Text
    version: int = Field(ge=1)
    speaker_id: Text
    persona_version: Text
    template_version: Text
    hook_type: HookType
    title: Text
    caption: Text
    scenes: list[_SavedScene] = Field(min_length=1)
    content_sha256: Text


def _content_sha256(saved: dict[str, Any]) -> str:
    """저장한 뒤 장면이 빠지거나 내용이 바뀌면 값이 달라진다. 칸 순서는 상관없다."""
    body = {key: value for key, value in saved.items() if key != "content_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def validate_saved(raw: dict[str, Any]) -> SavedStoryboard:
    saved = SavedStoryboard.model_validate(raw, strict=True)
    if saved.content_sha256 != _content_sha256(saved.model_dump()):
        raise ValueError("Invalid storyboard checksum")
    return saved


def place_value(saved: dict[str, Any], location: str) -> object:
    """Resolve feedback paths, with one-based indices only for flow steps."""
    here: Any = {"전체": None, **{key: saved[key] for key in ("hook_type", "title", "caption")}}
    here |= {scene["scene_id"]: scene for scene in saved["scenes"]}
    parts = location.split(".")
    for index, key in enumerate(parts):
        if isinstance(here, list) and index == 3 and parts[1:3] == ["visual", "steps"]:
            here = {str(n): step for n, step in enumerate(here, start=1)}
        if not isinstance(here, dict) or key not in here:
            raise ValueError("Unknown storyboard location")
        here = here[key]
    return here


def has_place(saved: dict[str, Any], location: str) -> bool:
    try:
        place_value(saved, location)
    except ValueError:
        return False
    return True


def parse_output(
    raw: str, sources: list[Source], *, on_invalid: Callable[[str, str], None] | None = None
) -> Storyboard | SourceConflict:
    """기술 재시도에는 검증 종류와 알려진 출력 필드만 전달한다."""
    try:
        output = _OUTPUT.validate_json(raw)
    except ValidationError as error:
        if on_invalid:
            first = error.errors(include_input=False, include_context=False, include_url=False)[0]
            kind = first["type"]
            # 판별자(OK/SOURCE_CONFLICT) 다음의 최상위 필드만 허용한다.
            fields = Storyboard.model_fields.keys() | SourceConflict.model_fields.keys()
            loc = first["loc"]
            field = loc[1] if len(loc) > 1 and loc[1] in fields else "output"
            on_invalid(kind if kind in ("missing", "json_invalid") else "invalid", str(field))
        # 원래 오류에는 AI가 쓴 값이 들어 있어, 위치와 종류만 남기고 끊는다
        raise RetryableError(f"콘티 형식 오류: {_summary(error)}") from None

    items = output.scenes if isinstance(output, Storyboard) else output.conflicts
    if unknown := _unknown_refs(items, sources):
        if on_invalid:
            on_invalid("evidence", "scenes" if isinstance(output, Storyboard) else "conflicts")
        raise RetryableError(f"sources에 없는 근거 번호를 쓴 순서: {unknown}")
    return output


def _unknown_refs(
    items: Sequence[_Scene | Conflict | Feedback], sources: list[Source]
) -> list[int]:
    """sources에 없는 근거 번호를 쓴 항목이 몇 번째인지. 번호 자체는 오류에 남기지 않는다."""
    refs = {source.ref for source in sources}
    return [n for n, item in enumerate(items, start=1) if not refs.issuperset(item.evidence_refs)]


def _summary(error: ValidationError) -> str:
    # value_error는 우리가 쓴 문구라 값이 섞이지 않는다
    return "; ".join(
        f"{'.'.join(map(str, e['loc']))} {e['msg'] if e['type'] == 'value_error' else e['type']}"
        for e in error.errors(include_url=False, include_input=False)
    )


def warnings(storyboard: Storyboard) -> list[str]:
    """권장 기준을 벗어난 곳. 탈락시키지 않고 표시만 한다."""
    return render_warnings(storyboard.scenes)


def length_warnings(narrations: Sequence[str]) -> list[str]:
    found = []
    length = sum(_length(line) for line in narrations)
    if not 200 <= length <= 500:
        found.append(f"전체 대사 {length}자 (권장 200~500자)")
    if not 5 <= len(narrations) <= 10:
        found.append(f"장면 {len(narrations)}개 (권장 5~10개)")
    return found


def render_warnings(scenes: Sequence[Scene]) -> list[str]:
    found = length_warnings([scene.narration for scene in scenes])
    for number, scene in enumerate(scenes, start=1):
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
    saved = {
        "candidate_id": candidate_id,
        "version": version,
        "speaker_id": speaker_id,
        "persona_version": persona_version,
        "template_version": TEMPLATE_VERSION,
        **body,
        "scenes": scenes,
    }
    return {**saved, "content_sha256": _content_sha256(saved)}

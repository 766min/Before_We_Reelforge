"""제작 그래프에서 각 단계가 넘기는 필수값. Drive 저장 전까지는 로컬 경로를 쓴다."""

from typing import Literal

from pydantic import Field, field_validator

from .base import Contract, Identifier, Sha256, Text, Version


class VoiceOutput(Contract):
    audio_refs: list[Text] = Field(min_length=1)
    timings_ref: Text
    timings_sha256: Sha256


class TimelineOutput(Contract):
    visual_refs: list[Text] = Field(min_length=1, max_length=1)
    caption: Text


class RenderOutput(Contract):
    video_id: Identifier
    video_version: Version
    preview_ref: Text
    preview_sha256: Sha256
    qc: bool = Field(strict=True)
    channel_id: Identifier
    publish_at: Literal[""]

    @field_validator("qc")
    @classmethod
    def passed(cls, value: bool) -> bool:
        if not value:
            raise ValueError("규격 검사에 통과한 영상만 검수할 수 있습니다")
        return value

from typing import Literal, Self, cast

from pydantic import model_validator

from reelforge.graph import approval_digest
from reelforge.state import State

from .base import Contract, Identifier, Moment, Sha256, Text, Version


class VideoRef(Contract):
    run_id: Identifier
    video_id: Identifier
    version: Version
    candidate_id: Identifier
    candidate_version: Version
    drive_file_id: Identifier
    sha256: Sha256


class PublicationRequest(Contract):
    run_id: Identifier
    video_id: Identifier
    video_version: Version
    video_sha256: Sha256
    caption: Text
    channel_id: Identifier
    publish_at: Moment
    publish_asap: bool = False

    def matches(self, video: VideoRef) -> bool:
        return (
            self.run_id == video.run_id
            and self.video_id == video.video_id
            and self.video_version == video.version
            and self.video_sha256 == video.sha256
        )

    def digest(self) -> str:
        # 승인 해시 계산에만 쓰는 일곱 항목. 그래프 실행용 State로 저장하지 않는다.
        fields = self.model_dump(exclude={"video_sha256"})
        fields["preview_sha256"] = self.video_sha256
        return approval_digest(cast(State, fields))


class Approval(Contract):
    approval_digest: Sha256
    reviewer_id: Identifier
    reviewed_at: Moment

    def covers(self, request: PublicationRequest) -> bool:
        return self.approval_digest == request.digest()


class PublicationState(Contract):
    review: Literal["PENDING", "APPROVED", "REJECTED"]
    storage: Literal["PENDING", "APPROVED", "REJECTED", "TRASHED", "UNKNOWN"]
    sync: Literal["PENDING", "PROCESSING", "SYNCED", "FAILED", "UNKNOWN"]
    publish: Literal[
        "NOT_STARTED",
        "READY_TO_SCHEDULE",
        "SCHEDULED",
        "PUBLISHED",
        "CANCELLED",
        "FAILED",
        "UNKNOWN",
    ]

    @model_validator(mode="after")
    def check_review(self) -> Self:
        if (
            self.publish in ("READY_TO_SCHEDULE", "SCHEDULED", "PUBLISHED")
            and self.review != "APPROVED"
        ):
            raise ValueError("승인된 영상만 예약하고 게시할 수 있습니다")
        return self

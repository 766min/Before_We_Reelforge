"""게시 서비스에 바라는 것: 승인된 영상을 예약하고 결과를 알려 준다."""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol


@dataclass(frozen=True)
class PostResult:
    status: Literal["SCHEDULED", "PUBLISHED", "FAILED", "UNKNOWN"]
    url: str | None  # 게시된 뒤에도 늦게 올 수 있다
    # 실제 게시 시각. 모르면 None이고, 예약 시각이나 조회한 시각으로 채우지 않는다
    published_at: datetime | None = None


class Publisher(Protocol):
    def schedule(
        self, video: Path, sha256: str, caption: str, channel_id: str, publish_at: datetime
    ) -> str:
        """예약하고 게시물 ID를 돌려준다.

        ManualRequiredError면 이미 예약됐을 수 있다. 사람이 확인하기 전에 다시 부르지 않는다.
        """
        ...

    def result(self, post_id: str) -> PostResult: ...

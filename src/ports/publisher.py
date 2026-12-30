"""게시 서비스에 바라는 것: 승인된 영상을 예약하고 결과를 알려 준다."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

from common.exceptions import FatalError

type BeforeCreate = Callable[[], None]


@dataclass(frozen=True)
class PostResult:
    # #33: Buffer get_post 취소/삭제 응답 문자열을 실제 계정에서 확인하기 전에는
    # "CANCELLED"를 반환하지 않는다.
    status: Literal["SCHEDULED", "PUBLISHED", "CANCELLED", "FAILED", "UNKNOWN"]
    url: str | None  # 게시된 뒤에도 늦게 올 수 있다
    # 실제 게시 시각. 모르면 None이고, 예약 시각이나 조회한 시각으로 채우지 않는다
    published_at: datetime | None = None
    due_at: datetime | None = None  # 지금 예약된 시각. 승인한 뒤 팀장이 옮겼을 수 있다


# 지정 시각이 이만큼도 남지 않았으면 승인과 예약을 거절한다. Buffer는 미래여야 한다고만
# 안내해 우리가 정한 값이다.
SEND_MARGIN = timedelta(minutes=1)


@dataclass(frozen=True)
class Immediately:
    """예약 없이 바로 게시한다. record로 영상 자산 ID를 남긴 뒤 before_create를 부르고 보낸다."""

    record: Callable[[str], None]


class ScheduleExpired(FatalError):
    """승인 시각이 지나 외부 예약을 만들지 않았다."""


class Publisher(Protocol):
    def schedule(
        self,
        video: Path,
        sha256: str,
        caption: str,
        channel_id: str,
        publish_at: datetime | Immediately,
        *,
        before_create: BeforeCreate | None = None,
    ) -> str:
        """예약하고 게시물 ID를 돌려준다.

        before_create는 업로드를 마치고 게시물을 만들기 직전에 부른다.
        이 함수가 실패하면 게시물을 만들지 않고 어댑터의 오류 규칙에 따라 실패를 알린다.
        ManualRequiredError면 이미 예약됐을 수 있다. 사람이 확인하기 전에 다시 부르지 않는다.
        """
        ...

    def find(self, asset_id: str, channel_id: str, since: datetime) -> str | None:
        """since 무렵부터 만든 게시물 중 이 영상 자산이 붙은 것의 ID. 읽기만 한다."""
        ...

    def result(self, post_id: str) -> PostResult: ...


def storable_permalink(url: str | None) -> str | None:
    """PostgreSQL에 기록할 수 없는 링크는 게시 결과와 따로 처리한다."""
    if url is None or "\x00" in url or not re.fullmatch(r"https://\S+", url):
        return None
    try:
        url.encode("utf-8")
    except UnicodeEncodeError:
        return None
    return url

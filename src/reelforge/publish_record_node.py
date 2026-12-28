"""F01. 게시를 확인한 영상의 링크와 게시 시각을 Notion 발행 카드에 적는다. 다시 게시하지 않는다."""

import re
from dataclasses import dataclass

from common.exceptions import ManualRequiredError
from ports.publisher import Publisher
from ports.records import Key, RecordStore

from .graph import Update
from .state import State

# 괄호 안이 게시물마다 다른 코드다. 같은 게시물도 reel과 p, 계정 이름이 섞여 주소 표기가 다르다
_INSTAGRAM = r"https://(?:www\.)?instagram\.com/(?:[\w.]+/)?(?:reels?|p)/([\w-]+)/?(?:[?#]|$)"


@dataclass(frozen=True)
class PublishRecordNode:
    """build_graph에 넣는 F01. 중간에 멈춰도 처음부터 다시 부르면 된다.

    publisher는 조회만 한다. State에 실제 게시 시각이 없고, 링크도 V01 뒤에 늦게 올 수 있다.
    """

    publisher: Publisher
    records: RecordStore

    def __call__(self, s: State) -> Update:
        try:
            post = self.publisher.result(s["buffer_post_id"])
            status = post.status
        except ManualRequiredError:
            status = "UNKNOWN"
        if status != "PUBLISHED":
            # 예외로 넘기면 관리자가 기록만 확인하고 게시된 것으로 끝낼 수 있다
            error = f"게시를 확인했는데 다시 보니 {status}입니다."
            return {"publication": "UNKNOWN", "publication_error": error}
        url = _same_post(s.get("permalink"), post.url)
        card: Key = {"Video ID": s["video_id"], "Video Version": s["video_version"]}
        self._check_card(s, card)
        self.records.set_publish_info(
            card,
            {
                "Buffer Post ID": s["buffer_post_id"],
                "Instagram URL": url,
                "Published At": post.published_at,  # 모르면 None. 예약 시각으로 채우지 않는다
            },
        )
        # 상태를 마지막에 바꿔야 PUBLISHED인 카드에 기록이 빠져 있지 않다
        self.records.set_status("Publications", card, "Publish Status", "PUBLISHED")
        # 쓸 때마다 카드를 다시 찾으므로 그사이 다른 카드로 바뀌지 않았는지 본다
        self._check_card(s, card)
        return {"permalink": url} if url else {}

    def _check_card(self, s: State, card: Key) -> None:
        """영상 ID와 버전으로 찾은 카드가 S02가 남긴 카드이고 승인한 영상의 것인지 확인한다."""
        row = self.records.find("Publications", card)
        if row is None or (
            _page_id(row["url"]),
            row.get("Drive File ID"),
            row.get("Video Hash"),
        ) != (
            _page_id(s["notion_id"]),
            s["drive_file_id"],
            s["preview_sha256"],
        ):
            raise ManualRequiredError("Notion에서 찾은 카드가 승인한 영상의 카드와 다릅니다.")


def _page_id(value: str) -> str:
    """행의 주소와 ID를 같은 모양으로 맞춘다."""
    return re.split(r"[?#]", value)[0].replace("-", "").lower()[-32:]


def _same_post(seen: str | None, found: str | None) -> str | None:
    """V01이 본 링크와 지금 받은 링크 중 적을 것. 같은 게시물이면 먼저 본 표기를 쓴다."""
    urls = [url for url in (seen, found) if url]
    codes = {match[1] if (match := re.match(_INSTAGRAM, url)) else None for url in urls}
    if None in codes or len(codes) > 1:
        raise ManualRequiredError("인스타그램 게시물 링크가 아니거나 V01이 확인한 링크와 다릅니다.")
    return urls[0] if urls else None

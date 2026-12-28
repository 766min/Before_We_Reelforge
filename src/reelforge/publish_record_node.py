"""F01. 게시를 확인한 영상의 링크와 게시 시각을 Notion 발행 카드에 적는다. 다시 게시하지 않는다."""

import re
from dataclasses import dataclass

from common.exceptions import ManualRequiredError
from ports.publisher import Publisher, storable_permalink
from ports.records import Key, RecordStore

from .graph import Update
from .publication_nodes import read_confirmed_publication
from .state import State

# 괄호 안이 게시물마다 다른 코드다. 같은 게시물도 reel과 p, 계정 이름이 섞여 주소 표기가 다르다
_INSTAGRAM = r"https://(?:www\.)?instagram\.com/(?:[\w.]+/)?(?:reels?|p)/([\w-]+)/?(?:[?#]|$)"


@dataclass(frozen=True)
class PublishRecordNode:
    """build_graph에 넣는 F01. 중간에 멈춰도 처음부터 다시 부르면 된다.

    publisher는 조회만 한다. V01의 확인 참조가 있으면 원장의 시각과 링크를 우선한다.
    """

    publisher: Publisher
    records: RecordStore

    def __call__(self, s: State) -> Update:
        confirmed = read_confirmed_publication(s) if s.get("verification_ref") else None
        try:
            post = self.publisher.result(s["buffer_post_id"])
            status = post.status
        except ManualRequiredError:
            status = "UNKNOWN"
        if status != "PUBLISHED":
            return _unsure(f"게시를 확인했는데 다시 보니 {status}입니다.")
        seen = confirmed.url if confirmed else s.get("permalink")
        refreshed = storable_permalink(post.url) if confirmed else post.url
        urls = [url for url in (seen, refreshed) if url]
        posts = [re.match(_INSTAGRAM, url) for url in urls]
        if len({found[1] if found else url for found, url in zip(posts, urls, strict=True)}) > 1:
            return _unsure("V01이 확인한 링크와 지금 받은 링크가 다른 게시물입니다.")
        if None in posts:
            raise ManualRequiredError("받은 링크가 인스타그램 게시물 주소가 아닙니다.")
        url = urls[0] if urls else None  # 표기만 다르면 V01이 본 링크를 쓴다
        card: Key = {"Video ID": s["video_id"], "Video Version": s["video_version"]}
        self._check_card(s, card)
        self.records.set_publish_info(
            card,
            {
                "Buffer Post ID": s["buffer_post_id"],
                "Instagram URL": url,
                "Published At": (confirmed.published_at if confirmed else None)
                or post.published_at,
            },
            page_id=s["notion_id"],  # 쓸 때 카드를 다시 찾으므로 그사이 바뀐 카드에는 쓰지 않는다
        )
        # page_id는 다른 카드만 막는다. 같은 카드의 영상이 바뀌었는지는 쓸 때마다 앞뒤로 본다
        self._check_card(s, card)
        # 상태를 마지막에 바꿔야 PUBLISHED인 카드에 기록이 빠져 있지 않다
        self.records.set_status(
            "Publications", card, "Publish Status", "PUBLISHED", page_id=s["notion_id"]
        )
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


def _unsure(error: str) -> Update:
    """예외로 넘기면 관리자가 기록만 확인하고 게시된 것으로 끝낼 수 있어 모르는 것으로 끝낸다."""
    return {"publication": "UNKNOWN", "publication_error": error}

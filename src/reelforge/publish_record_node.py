"""F01. 게시를 확인한 영상의 링크와 게시 시각을 Notion 발행 카드에 적는다. 다시 게시하지 않는다."""

import re
from dataclasses import dataclass

from adapters.videos import save_publication
from common.exceptions import ManualRequiredError, RetryableError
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

    PublicationResultNode와 연결할 때는 require_ledger를 켠다.
    기본 호출도 확인 참조 키가 있으면 원장으로 검증한다.
    확인 참조 키가 없는 기존 호출은 원장 없이 동작한다.
    """

    publisher: Publisher
    records: RecordStore
    require_ledger: bool = False

    def __call__(self, s: State) -> Update:
        use_ledger = self.require_ledger or "verification_ref" in s
        confirmed = read_confirmed_publication(s) if use_ledger else None
        try:
            post = self.publisher.result(s["buffer_post_id"])
            status = post.status
        except ManualRequiredError:
            status = "UNKNOWN"
        if status != "PUBLISHED":
            return _unsure(f"게시를 확인했는데 다시 보니 {status}입니다.")
        seen = confirmed[1].permalink if confirmed else s.get("permalink")
        refreshed = storable_permalink(post.url) if confirmed else post.url
        urls = [url for url in (seen, refreshed) if url]
        posts = [re.match(_INSTAGRAM, url) for url in urls]
        if len({found[1] if found else url for found, url in zip(posts, urls, strict=True)}) > 1:
            return _unsure("V01이 확인한 링크와 지금 받은 링크가 다른 게시물입니다.")
        if None in posts:
            raise ManualRequiredError("받은 링크가 인스타그램 게시물 주소가 아닙니다.")
        url = urls[0] if urls else None  # 표기만 다르면 V01이 본 링크를 쓴다
        card: Key = {"Video ID": s["video_id"], "Video Version": s["video_version"]}
        card_error: RetryableError | None = None
        try:
            self._check_card(s, card)
        except RetryableError as error:
            if confirmed is None:
                raise
            # 카드 조회를 다시 하기 전에 같은 게시물에서 이미 확인한 값은 원장에 남긴다.
            card_error = error
        published_at = post.published_at
        if confirmed:
            request, entry = confirmed
            late_url = url if entry.permalink is None else None
            late_time = published_at if entry.published_at is None else None
            enriched = late_url is not None or late_time is not None
            if enriched:
                entry = save_publication(
                    request,
                    "PUBLISHED",
                    buffer_post_id=s["buffer_post_id"],
                    permalink=late_url,
                    published_at=late_time,
                )
            if card_error is not None:
                raise card_error
            if enriched:
                self._check_card(s, card)
            url, published_at = entry.permalink, entry.published_at
        self.records.set_publish_info(
            card,
            {
                "Buffer Post ID": s["buffer_post_id"],
                "Instagram URL": url,
                "Published At": published_at,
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

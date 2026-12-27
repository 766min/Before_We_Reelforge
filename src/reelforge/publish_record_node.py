"""F01. 게시를 확인한 영상의 링크와 게시 시각을 Notion 발행 카드에 적는다. 다시 게시하지 않는다."""

from dataclasses import dataclass

from common.exceptions import ManualRequiredError
from ports.publisher import Publisher
from ports.records import Key, RecordStore

from .graph import Update
from .state import State


@dataclass(frozen=True)
class PublishRecordNode:
    """build_graph에 넣는 F01. 중간에 멈춰도 처음부터 다시 부르면 된다.

    publisher는 조회만 한다. State에 실제 게시 시각이 없고, 링크도 V01 뒤에 늦게 올 수 있다.
    """

    publisher: Publisher
    records: RecordStore

    def __call__(self, s: State) -> Update:
        post = self.publisher.result(s["buffer_post_id"])
        if post.status != "PUBLISHED":
            raise ManualRequiredError(f"게시를 확인했는데 다시 보니 {post.status}입니다.")
        url = post.url or s.get("permalink") or None
        card: Key = {"Video ID": s["video_id"], "Video Version": s["video_version"]}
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
        return {"permalink": url} if url else {}

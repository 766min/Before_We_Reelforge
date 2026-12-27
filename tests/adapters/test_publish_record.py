"""F01을 실제 Buffer·Notion 어댑터와 가짜 서버에 이어, 넘긴 이름과 값을 받는지 본다."""

import pytest
from test_service_adapters import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    KEY,
    REEL,
    FakeBuffer,
    FakeNotion,
    _row,
)

from adapters.buffer import BufferPublisher
from adapters.notion import NotionRecords
from common.exceptions import ManualRequiredError
from reelforge.publish_record_node import PublishRecordNode
from reelforge.state import State


def test_card_is_filled_once_and_another_link_is_not_overwritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    notion = FakeNotion(monkeypatch, _row(**{"Publish Status": "SCHEDULED"}))
    buffer = FakeBuffer(monkeypatch)
    sent = {"status": "sent", "dueAt": "2099-01-01T00:00:00Z", "sentAt": "2099-01-01T00:07:42Z"}
    buffer.posts = [{"id": "post-1", "externalLink": REEL, **sent}]
    node = PublishRecordNode(BufferPublisher(), NotionRecords())
    state: State = {  # type: ignore[typeddict-item]  # F01이 읽는 값만 넣는다
        "video_id": str(KEY["Video ID"]),
        "video_version": int(KEY["Video Version"]),
        "buffer_post_id": "post-1",
    }
    for _ in range(2):
        assert node(state) == {"permalink": REEL}
    assert notion.updates == [
        {
            "Buffer Post ID": "post-1",
            "Instagram URL": REEL,
            "date:Published At:start": "2099-01-01T00:07:42+00:00",
            "date:Published At:is_datetime": 1,
        },
        {"Publish Status": "PUBLISHED"},
    ]
    assert buffer.created == 0
    buffer.posts[0]["externalLink"] = REEL + "other"
    with pytest.raises(ManualRequiredError):
        node(state)
    assert len(notion.updates) == 2

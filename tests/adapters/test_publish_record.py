"""F01을 실제 Buffer·Notion 어댑터와 가짜 서버에 이어, 넘긴 이름과 값을 받는지 본다."""

import pytest
from test_service_adapters import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    KEY,
    PAGE_URL,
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

APPROVED = {"Drive File ID": "drive", "Video Hash": "a" * 64}
SENT = {"status": "sent", "dueAt": "2099-01-01T00:00:00Z", "sentAt": "2099-01-01T00:07:42Z"}
STATE: State = {  # type: ignore[typeddict-item]  # F01이 읽는 값만 넣는다
    "video_id": str(KEY["Video ID"]),
    "video_version": int(KEY["Video Version"]),
    "buffer_post_id": "post-1",
    "notion_id": PAGE_URL[-32:],
    "drive_file_id": "drive",
    "preview_sha256": "a" * 64,
}


@pytest.fixture
def notion(monkeypatch: pytest.MonkeyPatch) -> FakeNotion:
    return FakeNotion(monkeypatch, _row(**{"Publish Status": "SCHEDULED"}, **APPROVED))


@pytest.fixture
def buffer(monkeypatch: pytest.MonkeyPatch) -> FakeBuffer:
    fake = FakeBuffer(monkeypatch)
    fake.posts = [{"id": "post-1", "externalLink": REEL, **SENT}]
    return fake


@pytest.mark.parametrize("before", ["set_publish_info", "set_status"])
def test_card_replaced_before_a_write_is_not_written(
    notion: FakeNotion, buffer: FakeBuffer, monkeypatch: pytest.MonkeyPatch, before: str
) -> None:
    """대조한 뒤나 게시 정보를 적은 뒤에 같은 키의 다른 카드로 바뀐 경우."""
    write = getattr(NotionRecords, before)

    def replaced(*args: object, **options: object) -> None:
        notion.rows[0]["url"] = PAGE_URL[:-32] + "b" * 32
        write(*args, **options)

    monkeypatch.setattr(NotionRecords, before, replaced)
    with pytest.raises(ManualRequiredError):
        PublishRecordNode(BufferPublisher(), NotionRecords())(STATE)
    assert len(notion.updates) == (before == "set_status")  # 바뀌기 전 카드에 적은 것뿐이다


def test_another_post_from_buffer_is_not_finished(
    notion: FakeNotion, buffer: FakeBuffer, monkeypatch: pytest.MonkeyPatch
) -> None:
    publisher = BufferPublisher()
    other = {"id": "post-2", "externalLink": REEL, **SENT}
    monkeypatch.setattr("adapters.buffer.call", lambda *args, **options: _answer(other))
    update = PublishRecordNode(publisher, NotionRecords())(STATE)
    assert update["publication"] == "UNKNOWN" and notion.updates == []


async def _answer(value: dict[str, str]) -> dict[str, str]:
    return value


def test_card_is_filled_once_and_another_link_is_not_overwritten(
    notion: FakeNotion, buffer: FakeBuffer
) -> None:
    node = PublishRecordNode(BufferPublisher(), NotionRecords())
    for _ in range(2):
        assert node(STATE) == {"permalink": REEL}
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
    buffer.posts[0]["externalLink"] = REEL.replace("fake", "other")
    with pytest.raises(ManualRequiredError):
        node(STATE)
    notion.rows[0]["Drive File ID"] = "other"
    buffer.posts[0]["externalLink"] = REEL
    with pytest.raises(ManualRequiredError, match="승인한 영상"):
        node(STATE)
    assert len(notion.updates) == 2

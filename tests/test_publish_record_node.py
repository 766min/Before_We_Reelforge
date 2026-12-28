"""F01을 가짜 Buffer와 Notion으로 그래프에 넣어 돌린다. 외부 서비스는 부르지 않는다."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from common.exceptions import ManualRequiredError, RetryableError
from ports.publisher import PostResult, Publisher
from ports.records import RecordStore
from reelforge.notices import notice_for
from reelforge.publish_record_node import PublishRecordNode

SENT = datetime(2026, 12, 29, 0, 3, tzinfo=UTC)
REEL = "https://www.instagram.com/reel/Abc_1-x/"
PAGE = "26ab1f9f4c5f80b18d3bd10a6b1d2f4e"
CARD = {"Video ID": "video", "Video Version": 1}
ROW = {
    **CARD,
    "url": f"https://www.notion.so/{PAGE}",
    "Drive File ID": "drive",
    "Video Hash": "0" * 63 + "1",
}


class World:
    """Buffer와 Notion. calls에 부른 순서와 넘긴 값이 남고, fails의 오류를 차례로 낸다."""

    def __init__(
        self,
        post: PostResult,
        fails: dict[str, list[Exception]] | None = None,
        *rows: dict[str, Any] | None,
    ) -> None:
        self.post = post
        self.fails = fails or {}
        self.rows = list(rows)  # 찾을 때마다 차례로 돌려준다. 비면 S02가 만든 카드다
        self.calls: list[tuple[object, ...]] = []

    def _call(self, name: str, *values: object) -> None:
        self.calls.append((name, *values))
        if errors := self.fails.get(name):
            raise errors.pop(0)

    def result(self, post_id: str) -> PostResult:
        self._call("result", post_id)
        return self.post

    def find(self, database: str, key: object) -> dict[str, Any] | None:
        assert (database, key) == ("Publications", CARD)
        return self.rows.pop(0) if self.rows else ROW

    def set_publish_info(self, key: object, values: object, *, page_id: str) -> None:
        self._call("info", key, values, page_id)

    def set_status(self, *values: object, page_id: str) -> None:
        self._call("status", *values, page_id)

    @property
    def written(self) -> list[object]:
        return [name for name, *_ in self.calls if name != "result"]

    def run(self, seen: str = "", **nodes: Callable[..., Any]) -> Run:
        """V01이 게시를 확인하고 seen 링크를 남긴 뒤 F01이 돈다."""
        node = PublishRecordNode(cast(Publisher, self), cast(RecordStore, self))
        found = {"publication": "PUBLISHED", "permalink": seen}
        run = Run(F01=node, S02=lambda s: {"notion_id": PAGE}, V01=lambda s: found, **nodes)
        return run.start()


def test_records_the_post_then_marks_it_published() -> None:
    world = World(PostResult("PUBLISHED", REEL, SENT))
    run = world.run()
    run.approve()
    values = {"Buffer Post ID": "post", "Instagram URL": REEL, "Published At": SENT}
    assert world.calls == [
        ("result", "post"),
        ("info", CARD, values, PAGE),
        ("status", "Publications", CARD, "Publish Status", "PUBLISHED", PAGE),
    ]
    assert (run.status, run.state["permalink"]) == ("PUBLISHED", REEL)


@pytest.mark.parametrize("seen", [REEL, ""])
def test_unknown_time_and_link_are_not_made_up(seen: str) -> None:
    world = World(PostResult("PUBLISHED", None))
    run = world.run(seen)
    run.approve()
    values = {"Buffer Post ID": "post", "Instagram URL": seen or None, "Published At": None}
    assert world.calls[1][2] == values
    assert (run.status, run.state["permalink"]) == ("PUBLISHED", seen)


@pytest.mark.parametrize(
    ("post", "fails"),
    [
        (PostResult("SCHEDULED", None), None),
        (PostResult("FAILED", None), None),
        (PostResult("UNKNOWN", None), None),
        (PostResult("PUBLISHED", REEL), {"result": [ManualRequiredError("답을 읽을 수 없음")]}),
        (PostResult("PUBLISHED", "https://www.instagram.com/reel/Other/", SENT), None),
        (PostResult("PUBLISHED", "https://example.com/reel/Abc_1-x/", SENT), None),
    ],
    ids=["scheduled", "failed", "unknown", "unclear", "other post", "other site"],
)
def test_post_that_is_no_longer_sure_is_never_finished(
    post: PostResult, fails: dict[str, list[Exception]] | None
) -> None:
    world = World(post, fails)
    run = world.run(REEL)
    run.approve()
    snapshot = run.app.get_state(run.config)
    assert world.written == [] and not snapshot.interrupts
    assert (run.state["publication"], run.status) == ("UNKNOWN", "MANUAL_REQUIRED")
    notice = notice_for(snapshot)
    assert notice and notice.alert.name == "CHECK_POST"
    assert run.calls.count("B01") == 1 and "C01" not in run.calls


@pytest.mark.parametrize(
    "found",
    [
        "https://example.com/reel/Abc_1-x/",
        "https://www.instagram.com/someone/",
        "https://instagram.com.example.com/reel/Abc_1-x/",
    ],
)
def test_link_that_is_not_a_post_is_not_recorded(found: str) -> None:
    world = World(PostResult("PUBLISHED", found, SENT))
    run = world.run()
    run.approve()
    assert world.written == []
    assert (run.waiting["node"], run.status) == ("F01", "MANUAL_REQUIRED")


@pytest.mark.parametrize(
    "again",
    ["https://instagram.com/p/Abc_1-x", "https://www.instagram.com/someone/reel/Abc_1-x/?igsh=x"],
)
def test_same_post_written_differently_keeps_the_first_link(again: str) -> None:
    world = World(PostResult("PUBLISHED", again, SENT))
    run = world.run(REEL)
    run.approve()
    assert (run.status, run.state["permalink"]) == ("PUBLISHED", REEL)


@pytest.mark.parametrize(
    "row",
    [
        None,
        {**ROW, "url": f"https://www.notion.so/{'a' * 32}"},
        {**ROW, "Drive File ID": "other"},
        {**ROW, "Video Hash": "f" * 64},
    ],
)
def test_another_card_is_not_written(row: dict[str, Any] | None) -> None:
    world = World(PostResult("PUBLISHED", REEL, SENT), None, row)
    run = world.run()
    run.approve()
    assert world.written == []
    assert (run.waiting["node"], run.status) == ("F01", "MANUAL_REQUIRED")


@pytest.mark.parametrize("changed", [{"Drive File ID": "other"}, {"Video Hash": "f" * 64}])
@pytest.mark.parametrize("written", [["info"], ["info", "status"]])
def test_card_whose_video_changed_while_writing_is_not_finished(
    changed: dict[str, str], written: list[str]
) -> None:
    """같은 카드에서 영상만 바뀐 경우. 쓴 횟수만큼은 바뀌기 전의 카드가 보인다."""
    world = World(PostResult("PUBLISHED", REEL, SENT), None, *[ROW] * len(written), ROW | changed)
    run = world.run()
    run.approve()
    assert world.written == written
    assert (run.waiting["node"], run.status) == ("F01", "MANUAL_REQUIRED")


@pytest.mark.parametrize("step", ["result", "info", "status"])
def test_retry_repeats_the_record_but_not_the_post(step: str) -> None:
    world = World(PostResult("PUBLISHED", REEL, SENT), {step: [RetryableError("잠시 안 됨")]})
    run = world.run()
    with pytest.raises(RetryableError):
        run.approve()
    assert run.status == "FAILED"
    run.app.invoke(None, run.config)
    assert run.status == "PUBLISHED"
    assert (run.calls.count("B01"), run.calls.count("F01")) == (1, 2)


@pytest.mark.parametrize("step", ["info", "status"])
def test_unsure_record_waits_for_a_person(step: str) -> None:
    fails: dict[str, list[Exception]] = {step: [ManualRequiredError("적혔는지 모름")]}
    world = World(PostResult("PUBLISHED", REEL, SENT), fails)
    run = world.run()
    run.approve()
    assert (run.waiting["node"], run.status) == ("F01", "MANUAL_REQUIRED")
    run.resume(run.answer(decision="not_done", feedback="Notion에 없음"))
    assert run.status == "PUBLISHED"
    assert (run.calls.count("B01"), run.calls.count("F01")) == (1, 2)

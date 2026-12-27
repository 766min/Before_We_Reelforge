"""F01을 가짜 Buffer와 Notion으로 그래프에 넣어 돌린다. 외부 서비스는 부르지 않는다."""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal, cast

import pytest
from test_graph import Run  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from common.exceptions import ManualRequiredError, RetryableError
from ports.publisher import PostResult, Publisher
from ports.records import RecordStore
from reelforge.publish_record_node import PublishRecordNode

SENT = datetime(2026, 12, 29, 0, 3, tzinfo=UTC)
LATE = "https://www.instagram.com/reel/late"
SEEN = "https://example.com/p"  # 가짜 V01이 State에 남긴 링크


class World:
    """Buffer와 Notion. calls에 부른 순서와 넘긴 값이 남고, fails의 오류를 차례로 낸다."""

    def __init__(self, post: PostResult, fails: dict[str, list[Exception]] | None = None) -> None:
        self.post = post
        self.fails = fails or {}
        self.calls: list[tuple[object, ...]] = []

    def _call(self, name: str, *values: object) -> None:
        self.calls.append((name, *values))
        if errors := self.fails.get(name):
            raise errors.pop(0)

    def result(self, post_id: str) -> PostResult:
        self._call("result", post_id)
        return self.post

    def set_publish_info(self, key: object, values: object) -> None:
        self._call("info", key, values)

    def set_status(self, *values: object) -> None:
        self._call("status", *values)

    def run(self, **nodes: Callable[..., Any]) -> Run:
        node = PublishRecordNode(cast(Publisher, self), cast(RecordStore, self))
        return Run(F01=node, **nodes).start()


def test_records_the_post_then_marks_it_published() -> None:
    world = World(PostResult("PUBLISHED", LATE, SENT))
    run = world.run()
    run.approve()
    card = {"Video ID": "video", "Video Version": 1}
    values = {"Buffer Post ID": "post", "Instagram URL": LATE, "Published At": SENT}
    assert world.calls == [
        ("result", "post"),
        ("info", card, values),
        ("status", "Publications", card, "Publish Status", "PUBLISHED"),
    ]
    assert (run.status, run.state["permalink"]) == ("PUBLISHED", LATE)


@pytest.mark.parametrize(("seen", "url"), [({"permalink": SEEN}, SEEN), ({}, None)])
def test_unknown_time_and_link_are_not_made_up(seen: dict[str, str], url: str | None) -> None:
    world = World(PostResult("PUBLISHED", None))
    run = world.run(V01=lambda s: {"publication": "PUBLISHED", **seen})
    run.approve()
    values = {"Buffer Post ID": "post", "Instagram URL": url, "Published At": None}
    assert world.calls[1][2] == values
    assert (run.status, run.state.get("permalink")) == ("PUBLISHED", url)


@pytest.mark.parametrize("status", ["SCHEDULED", "FAILED", "UNKNOWN"])
def test_changed_answer_from_buffer_is_left_to_a_person(
    status: Literal["SCHEDULED", "FAILED", "UNKNOWN"],
) -> None:
    world = World(PostResult(status, None))
    run = world.run()
    run.approve()
    assert world.calls == [("result", "post")]
    assert (run.waiting["stage"], run.waiting["node"]) == ("CONFIRM", "F01")


@pytest.mark.parametrize("step", ["result", "info", "status"])
def test_retry_repeats_the_record_but_not_the_post(step: str) -> None:
    world = World(PostResult("PUBLISHED", LATE, SENT), {step: [RetryableError("잠시 안 됨")]})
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
    world = World(PostResult("PUBLISHED", LATE, SENT), fails)
    run = world.run()
    run.approve()
    assert (run.waiting["node"], run.status) == ("F01", "MANUAL_REQUIRED")
    run.resume(run.answer(decision="not_done", feedback="Notion에 없음"))
    assert run.status == "PUBLISHED"
    assert (run.calls.count("B01"), run.calls.count("F01")) == (1, 2)

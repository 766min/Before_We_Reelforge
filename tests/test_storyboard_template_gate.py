"""템플릿 버전을 올리면 이전 버전 콘티의 평가가 어디서 멈추는지 고정한다(콘티 템플릿 11절)."""

from dataclasses import replace
from typing import cast

import pytest
from test_storyboard_evaluator import (  # type: ignore[import-not-found]
    Case,
    case,  # noqa: F401  (픽스처)
    saved_board,
)

from common.exceptions import ManualRequiredError
from reelforge.state import State
from reelforge.storyboard_node import FoundBody
from storyboard import generate, pilot


def test_old_template_board_stops_only_evaluations_not_yet_in_state(
    case: Case,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    node, state, judge, ledger = case
    with monkeypatch.context() as old:
        old.setattr(pilot, "TEMPLATE_VERSION", "pilot@0.9.9")
        old.setattr(generate, "TEMPLATE_VERSION", "pilot@0.9.9")
        board = saved_board(node.load_til(state), "ieum")
        ledger.board = replace(ledger.board, content_sha256=board["content_sha256"])
        node = replace(node, find_body=lambda _: FoundBody("drive-1", board))

        # 새 코드에서 처음 평가하거나 다시 시도할 때
        with monkeypatch.context() as new:
            new.setattr(generate, "TEMPLATE_VERSION", "pilot@0.9.10")
            with pytest.raises(ManualRequiredError, match="판본"):
                node(state)
        assert not judge.calls
        results = node(state)["results"]

    # 평가는 저장했지만 상태에 못 남긴 실행도 막히고, 상태에 남은 평가는 다시 검사하지 않는다
    with pytest.raises(ManualRequiredError, match="판본"):
        node(state)
    assert node(cast(State, {**state, "results": results})) == {"results": {}}
    assert len(judge.calls) == 1

"""멈춘 실행을 DB에서 이어 받는다. 시험용 DB는 CI에만 있다."""

import os
from typing import TypedDict

import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from psycopg.conninfo import make_conninfo

from adapters import migrate
from adapters.checkpoint import open_run
from common.exceptions import FatalError, RetryableError

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class Answer(TypedDict, total=False):
    answer: str


def _ask(state: Answer) -> Answer:
    return {"answer": interrupt("질문")}


graph = StateGraph(Answer)
graph.add_node("ask", _ask)
graph.add_edge(START, "ask")
graph.add_edge("ask", END)


@needs_db
def test_resumes_from_a_new_connection() -> None:
    migrate.run()
    run_id = "bef35_" + os.urandom(4).hex()
    with open_run(run_id) as saver:
        graph.compile(checkpointer=saver).invoke({}, {"configurable": {"thread_id": run_id}})
    with open_run(run_id) as saver:
        app = graph.compile(checkpointer=saver)
        assert app.get_state({"configurable": {"thread_id": run_id}}).next == ("ask",)
        result = app.invoke(Command(resume="답"), {"configurable": {"thread_id": run_id}})
        saver.delete_thread(run_id)
    assert result == {"answer": "답"}


@needs_db
def test_same_run_cannot_be_opened_twice() -> None:
    run_id = "bef35_" + os.urandom(4).hex()
    with open_run(run_id):
        with pytest.raises(RetryableError, match="이미 진행 중"), open_run(run_id):
            pass
        with open_run(run_id + "_other"):
            pass
    with open_run(run_id):  # 끝나면 다시 열 수 있다
        pass


@needs_db
def test_wrong_password_is_not_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    url = make_conninfo(os.environ["DATABASE_URL"], password="wrong-secret")
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(FatalError) as caught, open_run("bef35"):
        pass
    assert "wrong-secret" not in str(caught.value)


def test_unreachable_db_can_be_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:1/db")
    with pytest.raises(RetryableError), open_run("bef35"):
        pass

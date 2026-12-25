import os
import threading
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import LiteralString

import psycopg
import pytest
from langchain_core.exceptions import (
    ModelAuthenticationError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_openai import ChatOpenAI
from psycopg.conninfo import make_conninfo
from psycopg.sql import SQL, Identifier

from adapters.db import connect
from adapters.llm import LangChainGenerator, get_llm
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.llm import TextGenerator


@pytest.fixture
def llm_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "fake-value-1234")
    monkeypatch.setenv("LLM_MODEL_SOL", "fake-sol")


def _shown(error: BaseException) -> str:
    return "".join(traceback.format_exception(error))


@pytest.mark.usefixtures("llm_env")
def test_model_name_comes_from_env() -> None:
    llm = get_llm("SOL")
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "fake-sol"


@pytest.mark.usefixtures("llm_env")
def test_wrong_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "비밀값")
    with pytest.raises(FatalError) as caught:
        get_llm("SOL")
    assert "비밀값" not in _shown(caught.value)


@pytest.mark.usefixtures("llm_env")
def test_llm_is_called_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    class BrokenServer(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            calls.append(self.path)
            self.send_error(500)

    with HTTPServer(("127.0.0.1", 0), BrokenServer) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
        with pytest.raises(RetryableError):
            LangChainGenerator("SOL").generate("질문")
        server.shutdown()
    assert len(calls) == 1


class _SecretCodeError(ModelRateLimitError):
    code = "비밀값"


class _NoCreditError(ModelRateLimitError):
    code = "insufficient_quota"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ModelTimeoutError("비밀값"), RetryableError),
        (ModelRateLimitError("비밀값"), RetryableError),
        (_SecretCodeError("비밀값"), RetryableError),
        (_NoCreditError("비밀값"), FatalError),
        (ModelAuthenticationError("비밀값"), FatalError),
        (ValueError("비밀값"), FatalError),
    ],
)
def test_llm_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: type[ReelforgeError]
) -> None:
    class BrokenModel:
        def invoke(self, prompt: str, config: object = None) -> None:
            raise error

    monkeypatch.setattr("adapters.llm.get_llm", lambda tier: BrokenModel())
    generator: TextGenerator = LangChainGenerator()
    with pytest.raises(expected) as caught:
        generator.generate("질문")
    assert "비밀값" not in _shown(caught.value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("connection refused 비밀값", RetryableError),
        ("password authentication failed 비밀값", FatalError),
    ],
)
def test_db_error(
    monkeypatch: pytest.MonkeyPatch, text: str, expected: type[ReelforgeError]
) -> None:
    def broken(*args: object, **kwargs: object) -> None:
        raise psycopg.OperationalError(text)

    monkeypatch.setenv("DATABASE_URL", "postgresql://user:fake@127.0.0.1/db")
    monkeypatch.setattr(psycopg, "connect", broken)
    with pytest.raises(expected) as caught:
        with connect():
            pass
    assert "비밀값" not in _shown(caught.value)


def test_bad_db_url_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "user:비밀값 broken")
    with pytest.raises(FatalError) as caught:
        with connect():
            pass
    assert "비밀값" not in _shown(caught.value)


needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


@needs_db
def test_db_connects() -> None:
    with connect() as conn:
        assert conn.execute("select 1").fetchone() == (1,)


@needs_db
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("select '비밀값'::int", FatalError),
        ("select pg_terminate_backend(pg_backend_pid())", RetryableError),
    ],
)
def test_query_error(query: LiteralString, expected: type[ReelforgeError]) -> None:
    with pytest.raises(expected) as caught, connect() as conn:
        conn.execute(query)
    assert "비밀값" not in _shown(caught.value)


@needs_db
def test_lost_while_saving() -> None:
    with pytest.raises(ManualRequiredError), connect() as conn:
        with connect() as other:  # 쿼리는 끝났고 저장만 남았을 때 연결을 끊는다
            other.execute("select pg_terminate_backend(%s, 5000)", (conn.info.backend_pid,))


@needs_db
def test_db_refuses_to_save() -> None:
    """서로 읽은 표에 둘 다 쓰면, 늦게 저장하는 쪽을 DB가 거절한다."""
    serializable = "set transaction isolation level serializable"
    table = Identifier("bef18_" + os.urandom(4).hex())
    read = SQL("select count(*) from {}").format(table)
    write = SQL("insert into {} values (1)").format(table)
    with connect() as conn:
        conn.execute(SQL("create table {} (n int)").format(table))
    try:
        with pytest.raises(RetryableError, match="SerializationFailure"), connect() as late:
            late.execute(serializable)
            late.execute(read)
            late.execute(write)
            with connect() as early:
                early.execute(serializable)
                early.execute(read)
                early.execute(write)
    finally:
        with connect() as conn:
            count = conn.execute(read).fetchone()
            conn.execute(SQL("drop table {}").format(table))
    assert count == (1,)


@needs_db
def test_commit_only_at_the_end() -> None:
    with pytest.raises(FatalError), connect() as conn:
        conn.commit()


@needs_db
def test_saves_on_success_and_undoes_on_error() -> None:
    table = "bef18_" + os.urandom(4).hex()
    with connect() as conn:
        conn.execute(SQL("create table {} (n int)").format(Identifier(table)))
    insert = SQL("insert into {} values (1)").format(Identifier(table))
    with connect() as conn:
        conn.execute(insert)
    with pytest.raises(ValueError), connect() as conn:
        conn.execute(insert)
        raise ValueError
    with connect() as conn:
        count = conn.execute(SQL("select count(*) from {}").format(Identifier(table))).fetchone()
        conn.execute(SQL("drop table {}").format(Identifier(table)))
    assert count == (1,)


@needs_db
def test_wrong_db_password(monkeypatch: pytest.MonkeyPatch) -> None:
    url = make_conninfo(os.environ["DATABASE_URL"], password="wrong")
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(FatalError):
        with connect():
            pass

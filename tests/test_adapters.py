import os
import traceback

import pytest
from langchain_core.exceptions import (
    ModelAuthenticationError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_openai import ChatOpenAI
from psycopg.conninfo import make_conninfo

from adapters.db import connect
from adapters.llm import LangChainGenerator, get_llm
from common.exceptions import FatalError, ReelforgeError, RetryableError
from ports.llm import TextGenerator


def test_model_name_comes_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "fake-value-1234")
    monkeypatch.setenv("LLM_MODEL_SOL", "fake-sol")
    llm = get_llm("SOL")
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "fake-sol"


class _NoCreditError(ModelRateLimitError):
    code = "insufficient_quota"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ModelTimeoutError("비밀값"), RetryableError),
        (ModelRateLimitError("비밀값"), RetryableError),
        (_NoCreditError("비밀값"), FatalError),
        (ModelAuthenticationError("비밀값"), FatalError),
        (ValueError("비밀값"), FatalError),
    ],
)
def test_llm_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: type[ReelforgeError]
) -> None:
    class BrokenModel:
        def invoke(self, prompt: str) -> None:
            raise error

    monkeypatch.setattr("adapters.llm.get_llm", lambda tier: BrokenModel())
    generator: TextGenerator = LangChainGenerator()
    with pytest.raises(expected) as caught:
        generator.generate("질문")
    assert "비밀값" not in "".join(traceback.format_exception(caught.value))


def test_db_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:fake@127.0.0.1:1/db")
    with pytest.raises(RetryableError):
        connect()


def test_bad_db_url_hides_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "user:비밀값 broken")
    with pytest.raises(FatalError) as caught:
        connect()
    assert "비밀값" not in "".join(traceback.format_exception(caught.value))


needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


@needs_db
def test_db_connects() -> None:
    with connect() as conn:
        assert conn.execute("select 1").fetchone() == (1,)


@needs_db
def test_wrong_db_password(monkeypatch: pytest.MonkeyPatch) -> None:
    url = make_conninfo(os.environ["DATABASE_URL"], password="wrong")
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(FatalError):
        connect()

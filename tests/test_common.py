import logging

import pytest

from common.config import require
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from common.logger import MaskingFormatter, setup_logging


def _format(message: str) -> str:
    record = logging.LogRecord("t", logging.INFO, "", 0, message, None, None)
    return MaskingFormatter("%(message)s").format(record)


def test_require_returns_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "value")
    assert require("SOME_KEY") == "value"


def test_require_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOME_KEY", raising=False)
    with pytest.raises(FatalError, match="SOME_KEY"):
        require("SOME_KEY")


def test_require_empty_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "")
    with pytest.raises(FatalError, match="SOME_KEY"):
        require("SOME_KEY")


def test_exceptions_do_not_overlap() -> None:
    """다시 시도할 오류만 잡으려다 다른 오류까지 잡으면 안 된다."""
    kinds = (RetryableError, FatalError, ManualRequiredError)
    for kind in kinds:
        assert issubclass(kind, ReelforgeError)
        assert [other for other in kinds if issubclass(kind, other)] == [kind]


@pytest.mark.parametrize("name", ["SOME_KEY", "SOME_SECRET", "SOME_TOKEN", "SOME_PASSWORD"])
def test_log_hides_env_secrets(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv(name, "fake-value-1234")
    assert _format("a fake-value-1234 b fake-value-1234") == "a *** b ***"


def test_log_keeps_normal_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_NAME", "normal-value")
    monkeypatch.setenv("SOME_KEY", "short")  # 짧은 값까지 가리면 평범한 글자가 지워진다
    assert _format("normal-value short") == "normal-value short"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("Authorization: Bearer abc.def-1", "Authorization: Bearer ***"),
        ("authorization: bearer abc", "authorization: bearer ***"),
        ("/me?access_token=abc&fields=id", "/me?access_token=***&fields=id"),
        ("postgresql://user:pw@host/db", "postgresql://user:***@host/db"),
        ("https://example.com/a:b", "https://example.com/a:b"),
    ],
)
def test_log_hides_patterns(message: str, expected: str) -> None:
    assert _format(message) == expected


def test_setup_logging_hides_secret_in_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(logging.root, "handlers", [])  # 끝나면 pytest의 설정으로 되돌아간다
    monkeypatch.setattr(logging.root, "level", logging.WARNING)
    monkeypatch.setenv("SOME_TOKEN", "fake-value-1234")
    setup_logging()
    log = logging.getLogger("t")
    log.debug("안 보임")
    try:
        raise ValueError("fake-value-1234")
    except ValueError:
        log.exception("실패")
    output = capsys.readouterr().err
    assert "[ERROR] t - 실패" in output
    assert "ValueError: ***" in output
    assert "fake-value-1234" not in output
    assert "안 보임" not in output

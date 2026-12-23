import logging

import pytest

from common.config import require
from common.exceptions import FatalError
from common.logger import MaskingFormatter


def test_require_missing_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SOME_KEY", raising=False)
    with pytest.raises(FatalError):
        require("SOME_KEY")


def test_log_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_TOKEN", "fake-value-1234")
    message = "fake-value-1234 access_token=abc postgresql://user:pw@host/db"
    record = logging.LogRecord("t", logging.INFO, "", 0, message, None, None)
    text = MaskingFormatter("%(message)s").format(record)
    assert text == "*** access_token=*** postgresql://user:***@host/db"

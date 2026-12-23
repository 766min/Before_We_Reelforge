import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, ManualRequiredError, RetryableError


def _client(error: Exception) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/")
    def broken(count: int = 0) -> None:
        raise error

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (RetryableError("비밀값"), 503, "RETRYABLE"),
        (FatalError("비밀값"), 500, "FATAL"),
        (ManualRequiredError("비밀값"), 500, "MANUAL_REQUIRED"),
        (ValueError("비밀값"), 500, "INTERNAL_ERROR"),
    ],
)
def test_error_response(
    caplog: pytest.LogCaptureFixture, error: Exception, status: int, code: str
) -> None:
    response = _client(error).get("/")
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert "비밀값" not in response.text
    assert "비밀값" in caplog.text  # 원인은 로그에서 찾는다


def test_invalid_request_does_not_echo_value() -> None:
    response = _client(ValueError()).get("/", params={"count": "비밀값"})
    assert response.status_code == 422
    assert response.json()["fields"] == ["query.count"]
    assert "비밀값" not in response.text

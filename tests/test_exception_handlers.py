from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, ManualRequiredError, RetryableError


class _Scene(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order: int


class _Body(BaseModel):
    scenes: list[_Scene] = []
    scores: dict[str, int] = {}


def _client(error: Exception) -> TestClient:
    """처리기가 놓친 예외는 웹 서버로 넘어가는 대신 테스트에서 그대로 터진다."""
    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/til/{name}")
    def broken(name: str, body: _Body, count: int = 0) -> None:
        raise error

    return TestClient(app)


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (RetryableError("비밀값"), 503, "RETRYABLE"),
        (FatalError("비밀값"), 500, "FATAL"),
        (ManualRequiredError("비밀값"), 500, "MANUAL_REQUIRED"),
        (ValueError("비밀값"), 500, "INTERNAL_ERROR"),
    ],
)
def test_error_hides_message(
    caplog: pytest.LogCaptureFixture, error: Exception, status: int, code: str
) -> None:
    response = _client(error).post("/til/secret-name", json={})
    assert (response.status_code, response.json()["code"]) == (status, code)
    assert "비밀값" not in response.text
    # 로그에는 어디서 무슨 오류가 났는지만 남는다
    assert f"POST /til/{{name}} [{code}] {type(error).__name__}" in caplog.text
    assert "in broken" in caplog.text
    assert "비밀값" not in caplog.text
    assert "secret-name" not in caplog.text


@pytest.mark.parametrize(
    ("count", "body", "field"),
    [
        ("비밀값", {}, "query.count"),
        ("1", {"scenes": [{"order": "비밀값"}]}, "body.scenes.0.order"),
        ("1", {"scenes": [{"order": 1, "비밀값": 1}]}, "body.scenes.0.알 수 없는 필드"),
        ("1", {"scores": {"비밀값": "x"}}, "body.scores.알 수 없는 필드"),
    ],
)
def test_invalid_request_hides_input(count: str, body: dict[str, Any], field: str) -> None:
    response = _client(ValueError()).post("/til/a", params={"count": count}, json=body)
    assert response.status_code == 422
    assert response.json()["fields"] == [field]
    assert "비밀값" not in response.text

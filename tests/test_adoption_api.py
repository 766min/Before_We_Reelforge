"""관리자 TIL 채택 답은 로그인 ID를 쓰고 H00 요청에만 전달한다."""

from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from common.exception_handlers import register_exception_handlers
from common.exceptions import ManualRequiredError, RetryableError
from reelforge import adoption_api
from reelforge.adoption_ids import request_id
from reelforge.auth import current_admin
from reelforge.runs import RunNotFoundError, StaleAnswerError


def test_adoption_reply_uses_session_admin_and_rejects_invalid_requests(monkeypatch: Any) -> None:
    calls: list[tuple[Any, ...]] = []

    def answer(*args: Any, **kwargs: Any) -> Any:
        calls.append((args, kwargs))
        return object()

    monkeypatch.setattr(adoption_api, "answer", answer)
    monkeypatch.setattr(adoption_api, "run_status", lambda _: "HELD")
    app = FastAPI()
    app.include_router(adoption_api.adoption_router(Mock(), Mock()))
    client = TestClient(app)
    body = {"request_id": "request-1", "decision": "approve"}
    path = "/admin/til-adoptions/run-1"

    assert client.post(path, json=body).status_code == 401
    app.dependency_overrides[current_admin] = lambda: (_ for _ in ()).throw(HTTPException(403))
    assert client.post(path, json=body).status_code == 403
    app.dependency_overrides[current_admin] = lambda: "admin-1"
    assert client.post(path, json=body | {"reviewer_id": "fake"}).status_code == 422
    assert client.post(path, json=body | {"decision": "reject"}).status_code == 422
    assert client.post(path, json=body | {"feedback": "bad\x00text"}).status_code == 422
    assert (
        client.post(path, json=body | {"decision": "reject", "feedback": "bad\x00text"}).status_code
        == 422
    )
    assert not calls
    assert client.post(path, json=body).json() == {"run_status": "HELD"}
    args, kwargs = calls.pop()
    assert args[0] == "run-1"
    assert args[1] == {
        "request_id": "request-1",
        "decision": "approve",
        "feedback": "",
        "reviewer_id": "admin-1",
        "role": "ADMIN",
    }
    assert callable(kwargs.pop("on_adopted"))
    assert callable(kwargs.pop("defer_notice"))
    assert kwargs.pop("check") and kwargs == {"expected_stage": "H00"}
    assert not calls
    monkeypatch.setattr(adoption_api, "answer", Mock(side_effect=StaleAnswerError("private")))
    conflict = client.post(path, json=body)
    assert conflict.status_code == 409
    assert "private" not in conflict.text
    monkeypatch.setattr(adoption_api, "answer", Mock(side_effect=RunNotFoundError("private")))
    missing = client.post(path, json=body)
    assert missing.status_code == 404
    assert "private" not in missing.text


def test_generated_h00_request_and_long_run_id_are_accepted(monkeypatch: Any) -> None:
    reply = Mock(return_value=object())
    monkeypatch.setattr(adoption_api, "answer", reply)
    monkeypatch.setattr(adoption_api, "run_status", lambda _: "HELD")
    app = FastAPI()
    app.include_router(adoption_api.adoption_router(Mock(), Mock()))
    app.dependency_overrides[current_admin] = lambda: "admin-1"
    run_id = "r" * 129
    generated = request_id(
        run_id=run_id,
        normalized_ref="TIL-DOC-001@2",
        evaluation_id="evaluation-1",
        sha256="a" * 64,
        basis_sha256="b" * 64,
        review_round=1,
    )
    assert len(generated) > 256
    response = TestClient(app).post(
        f"/admin/til-adoptions/{run_id}",
        json={"request_id": generated, "decision": "approve"},
    )
    assert response.status_code == 200
    assert reply.call_args.args[0] == run_id
    assert reply.call_args.args[1]["request_id"] == generated


@pytest.mark.parametrize(
    ("failure", "expected"),
    [(RetryableError("private"), "FAILED"), (ManualRequiredError("private"), "MANUAL_REQUIRED")],
)
def test_generation_failure_reports_only_confirmed_adoption(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, expected: str
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        if stored:
            kwargs["on_adopted"](True)
        raise failure

    monkeypatch.setattr(adoption_api, "answer", fail)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(adoption_api.adoption_router(Mock(), Mock()))
    app.dependency_overrides[current_admin] = lambda: "admin-1"
    path = "/admin/til-adoptions/run-1"
    body = {"request_id": "request-1", "decision": "approve"}
    with TestClient(app) as client:
        stored = False
        rejected = client.post(path, json=body)
        assert rejected.status_code == (503 if isinstance(failure, RetryableError) else 500)
        assert "adoption_saved" not in rejected.json()
        stored = True
        accepted = client.post(path, json=body)
        assert accepted.status_code == 200
        assert accepted.json() == {"run_status": expected, "working": False, "adoption_saved": True}

"""원인을 없앤 P04·M03 실행을 이어 가는 관리자 API. DB와 외부 서비스 없이 메모리에서 돈다."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_graph import VIDEO, Run  # type: ignore[import-not-found]

from adapters import users, video
from adapters.persona_records import persona_guide_bytes
from common.exception_handlers import register_exception_handlers
from common.exceptions import DoesNotFitError, FatalError
from reelforge import recovery_api, runs
from reelforge.auth import COOKIE
from storyboard.generate import PERSONAS

NO_PERSONA = "Personas에서 정확한 페르소나 판본을 찾지 못했습니다: doldori@1"
TOO_LONG = "콘티의 글이 길어 화면에 다 들어가지 않습니다. 콘티를 줄여야 합니다."


class Records:
    """Notion Personas. registered가 참일 때만 현재 판본과 해시가 맞는 행이 있다."""

    registered = False

    def find(self, database: str, key: Any, **kw: Any) -> Any:
        if not self.registered:
            return None
        _, _, sha = persona_guide_bytes(key["Persona ID"])
        return {"url": "https://www.notion.so/" + "a" * 32, "Content Hash": sha}


def _client(
    run: Any, monkeypatch: pytest.MonkeyPatch, records: Any, role: str = "ADMIN"
) -> TestClient:
    @contextmanager
    def open_run(run_id: str) -> Iterator[Any]:
        yield run.saver

    monkeypatch.setattr(recovery_api, "open_run", open_run)
    monkeypatch.setattr(runs, "open_run", open_run)
    monkeypatch.setattr(runs, "run_records", MagicMock())
    monkeypatch.setattr(runs, "videos", MagicMock(reviews=lambda run_id: []))
    account = users.User("u1", "u1@example.org", role, None, "테스터")  # type: ignore[arg-type]
    monkeypatch.setattr(users, "find", {"tok": account}.get)
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(
        recovery_api.recovery_router(lambda saver: run.app, MagicMock(), records=records)
    )
    return TestClient(app, cookies={COOKIE: "tok"})


def _failing(node: str, message: str) -> tuple[Any, list[bool]]:
    """node가 message로 멈춘 실행. 돌려준 목록을 비우면 원인이 없어진다."""
    broken = [True]

    def fail(s: Any) -> Any:
        if broken:
            raise FatalError(message)
        if node == "P04":
            return {"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]}
        return {**VIDEO, "video_version": 1, "preview_sha256": "1" * 64}

    run = Run(**{node: fail})
    with pytest.raises(FatalError):
        run.start()
    return run, broken


def _resume(api: TestClient, **change: str) -> Any:
    found = api.get("/admin/recovery/run-1/resume").json()
    body = {"stage": found["stage"], "target": found["target"], "feedback": "확인", **change}
    return api.post("/admin/recovery/run-1/resume", json=body)


def test_p04_resumes_only_after_every_persona_is_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run, broken = _failing("P04", NO_PERSONA)
    records = Records()
    api = _client(run, monkeypatch, records)
    found = api.get("/admin/recovery/run-1/resume").json()
    assert (found["stage"], found["target"]) == ("P04", "doldori@1")

    refused = _resume(api)
    assert refused.status_code == 409
    assert all(f"{name}@" in refused.text for name in PERSONAS if name != "master")
    assert run.calls.count("P04") == 1

    records.registered, broken[:] = True, []
    assert _resume(api, target="doldori@2").status_code == 409
    done = _resume(api)
    assert done.status_code == 200, done.text
    assert run.waiting["stage"] == "H02"
    assert [run.calls.count(name) for name in ("A01", "P01", "P02", "P04")] == [1, 1, 1, 2]
    # 이미 이어 간 실행은 다시 돌리지 않는다
    again = api.post(
        "/admin/recovery/run-1/resume",
        json={"stage": "P04", "target": "doldori@1", "feedback": "확인"},
    )
    assert again.status_code == 409


def test_other_fatal_errors_and_non_admins_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    run, broken = _failing("P04", "키가 틀렸습니다.")
    broken.clear()
    api = _client(run, monkeypatch, Records())
    assert api.get("/admin/recovery/run-1/resume").json()["stage"] is None
    body = {"stage": "P04", "target": "doldori@1", "feedback": "확인"}
    assert api.post("/admin/recovery/run-1/resume", json=body).status_code == 409
    assert (
        _client(run, monkeypatch, Records(), "USER")
        .post("/admin/recovery/run-1/resume", json=body)
        .status_code
        == 403
    )
    assert run.calls.count("P04") == 1


def test_stored_m03_failure_resumes_without_redoing_voice(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    run, broken = _failing("M03", TOO_LONG)
    api = _client(run, monkeypatch, Records())
    broken.clear()
    caplog.set_level("INFO", logger=recovery_api.__name__)
    assert _resume(api, target="a@9", feedback="비밀-사유").status_code == 409
    assert _resume(api, feedback="비밀-사유").status_code == 200
    logged = [r.getMessage() for r in caplog.records if r.name == recovery_api.__name__]
    assert logged == [
        "실행 재개: run-1 M03 관리자 u1 결과 거절 409",
        "실행 재개: run-1 M03 관리자 u1 결과 PENDING_APPROVAL",
    ]
    assert run.waiting["stage"] == "H02"
    assert [run.calls.count(name) for name in ("P04", "M01", "M02", "M03")] == [1, 1, 1, 2]


@pytest.mark.parametrize("oversized", [False, True])
def test_too_long_board_is_edited_evaluated_and_rendered_again(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    oversized: bool,
) -> None:
    renders: list[int] = []

    def render(s: Any) -> Any:
        renders.append(1)
        if len(renders) == 1:
            if oversized:

                def encode(args: list[str], seconds: int) -> Any:
                    Path(args[-1]).write_bytes(b"large")
                    return MagicMock(returncode=0, stdout=b"{}")

                monkeypatch.setattr(video, "_run", encode)
                monkeypatch.setattr(video, "MAX_VIDEO_BYTES", 4)
                original = tmp_path / "done.mp4"
                original.write_bytes(b"large")
                video._fit_upload(original, 1350, "source")
                pytest.fail("용량 초과가 승인 단계로 넘어갔습니다.")
            raise DoesNotFitError(TOO_LONG)
        return {**VIDEO, "video_version": 1, "preview_sha256": "2" * 64}

    run = Run(M03=render).start()
    assert (run.waiting["stage"], run.status) == ("SHORTEN", "MANUAL_REQUIRED")
    api = _client(run, monkeypatch, Records())
    body = {"request_id": run.waiting["request_id"], "decision": "edit_conti", "feedback": "줄여요"}
    assert api.post("/admin/recovery/run-1/shorten", json=body).status_code == 200
    assert run.waiting["stage"] == "H02"
    assert run.evaluated.count("a@2") == 1
    assert [run.calls.count(name) for name in ("P04", "M01", "M02", "M03")] == [2, 2, 2, 2]
    assert api.post("/admin/recovery/run-1/shorten", json=body).status_code == 409


def test_shorten_offers_only_discard_after_the_video_retry_limit() -> None:
    def render(s: Any) -> Any:
        raise DoesNotFitError(TOO_LONG)

    run = Run(M03=render).start()
    for _ in range(2):
        run.resume(run.answer(decision="edit_conti", feedback="줄여요"))
    assert run.waiting["can_retry"] is False
    run.resume(run.answer(decision="edit_conti", feedback="줄여요"))
    assert run.waiting["error"]
    run.resume(run.answer(decision="discard", feedback="폐기"))
    assert run.status == "DISCARDED"

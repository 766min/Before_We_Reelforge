"""팀장이 보는 지난 업로드 결과 API. 실제 DB와 로그인, 업로드 API를 쓰고 Drive만 가짜다."""

import os
from collections.abc import Iterator
from typing import Any, cast
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from test_upload_api import Drive  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from adapters import migrate, uploads, users
from adapters.db import connect
from adapters.upload_history import Upload, recent
from adapters.uploads import NOT_MARKDOWN, NewFile
from common.exceptions import RetryableError
from ports.files import FileStore
from reelforge import auth, server, upload_history

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
URL = "/admin/uploads"


class World:
    def __init__(self) -> None:
        self.drive = Drive()
        self.app = server.create_app(files=cast(FileStore, self.drive))
        self.app.include_router(upload_history.router)  # 기본 앱에는 아직 붙이지 않았다

    def join(self, name: str, role: users.Role | None = None) -> tuple[str, TestClient]:
        """가입하고 실제 세션으로 로그인한 사람의 ID와 브라우저."""
        token = users.google_login(name, f"{name}@example.com")
        assert token
        user = users.find(token)
        assert user
        if role:
            assert users.set_role(user.user_id, role) and users.set_name(user.user_id, name)
        cookie = {"Cookie": f"{auth.COOKIE}={token}"}
        return user.user_id, TestClient(self.app, base_url=server.ORIGIN, headers=cookie)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    """시험마다 빈 DB를 새로 만든다. 다른 시험의 업로드까지 읽지 않게 한다."""
    url = os.environ["DATABASE_URL"]
    name = "bef57_" + os.urandom(4).hex()
    monkeypatch.setenv("DRIVE_TIL_RAW_FOLDER_ID", "folder-raw")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create database {name}".encode())
        monkeypatch.setenv("DATABASE_URL", make_conninfo(url, dbname=name))
        migrate.run()
        yield World()
        conn.execute(f"drop database {name} with (force)".encode())


def test_default_app_does_not_serve_history_yet(world: World) -> None:
    _, admin = world.join("lead", "ADMIN")
    app = server.create_app(files=cast(FileStore, world.drive))
    admin = TestClient(app, base_url=server.ORIGIN, headers={"Cookie": admin.headers["Cookie"]})
    assert admin.get(URL).status_code == 404


def test_admin_sees_each_result_once_even_after_a_retry(world: World) -> None:
    _, admin = world.join("lead", "ADMIN")
    _, member = world.join("member", "USER")
    assert admin.get(URL).json() == {"uploads": [], "next": None}

    upload_id = str(uuid4())

    def send() -> None:
        topic = '{"question": "질문", "category": "docker"}'
        answer = member.post(
            "/uploads",
            data={"upload_id": upload_id, "sharing": "ALLOWED", "topics": f"[{topic}, {topic}]"},
            files=[("file", ("a.md", b"text")), ("file", ("b.png", b"x"))],
        )
        assert answer.status_code == 200

    def statuses() -> list[str]:
        (upload,) = admin.get(URL).json()["uploads"]
        return [file["status"] for file in upload["files"]]

    world.drive.fails.append(RetryableError("비밀 token-1"))
    send()
    assert statuses() == ["PENDING", "FAILED"]
    with connect() as conn:  # 앞선 작업을 맡은 시간이 지났다
        conn.execute("update external_resources set claim_expires_at = now()")
    send()
    answer = admin.get(URL)
    (upload,) = answer.json()["uploads"]
    assert upload.pop("uploaded_at")
    # 이메일, 원문 번호, 해시, Drive 파일 ID, 오류 문구가 없다
    assert upload == {
        "upload_id": upload_id,
        "uploader": "member",
        "files": [
            {"file_number": 1, "file_name": "a.md", "status": "SAVED", "failure_reason": None},
            {
                **{"file_number": 2, "file_name": "b.png", "status": "FAILED"},
                "failure_reason": NOT_MARKDOWN,
            },
        ],
    }
    assert answer.headers["cache-control"] == "no-store"


def test_pages_are_newest_first_without_gaps(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(upload_history, "PAGE", 2)
    user_id, admin = world.join("lead", "ADMIN")
    ids = sorted((str(uuid4()) for _ in range(4)), reverse=True)
    for one in ids:
        uploads.add(
            one, user_id, [NewFile("a.png", b"", "UNKNOWN"), NewFile("b.png", b"", "UNKNOWN")]
        )
    with connect() as conn:  # 시각이 같아도 빠지거나 겹치지 않는다. 가장 오래된 것만 다르다
        conn.execute("update uploaded_files set uploaded_at = '2026-12-02Z'")
        conn.execute(
            "update uploaded_files set uploaded_at = '2026-12-01Z' where upload_id = %s", (ids[0],)
        )

    def page(**params: Any) -> tuple[list[str], str | None]:
        body = admin.get(URL, params=params).json()
        assert all(len(one["files"]) == 2 for one in body["uploads"])
        return [one["upload_id"] for one in body["uploads"]], body["next"]

    assert page() == (ids[1:3], ids[2])
    assert page(before=ids[2]) == ([ids[3], ids[0]], None)
    assert admin.get(URL, params={"before": str(uuid4())}).status_code == 404
    assert admin.get(URL, params={"before": "x"}).status_code == 422


def test_only_a_current_admin_can_read(world: World) -> None:
    boss_id, boss = world.join("boss", "ADMIN")
    lead_id, lead = world.join("lead", "ADMIN")
    member_id, member = world.join("member", "USER")
    _, waiting = world.join("waiting")
    uploads.add(str(uuid4()), member_id, [NewFile("a.png", b"", "UNKNOWN")])

    assert TestClient(world.app, base_url=server.ORIGIN).get(URL).status_code == 401
    assert [one.get(URL).status_code for one in (waiting, member, lead)] == [403, 403, 200]

    # 승인을 취소하면 로그인한 채로도 바로 막힌다. 올린 사람의 승인을 취소해도 기록은 남는다
    for user_id in (lead_id, member_id):
        assert users.set_role(user_id, None, admin_id=boss_id)
    assert lead.get(URL).status_code == 403
    assert [one["uploader"] for one in boss.get(URL).json()["uploads"]] == ["member"]


@pytest.mark.parametrize("empty", [False, True])  # 없는 before는 404가 되는 길이다
@pytest.mark.parametrize(
    ("change", "status"), [("none", 200), ("demote", 403), ("revoke", 403), ("logout", 401)]
)
def test_rights_lost_while_reading_return_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str, status: int, empty: bool
) -> None:
    boss_id, _ = world.join("boss", "ADMIN")
    lead_id, lead = world.join("lead", "ADMIN")
    member_id, _ = world.join("member", "USER")
    uploads.add(str(uuid4()), member_id, [NewFile("a.png", b"", "UNKNOWN")])
    read = recent

    def then_lose(limit: int, before: str | None = None) -> list[Upload]:
        found = read(limit, before)
        if change == "logout":
            users.logout(lead.headers["Cookie"].split("=", 1)[1])
        elif change != "none":
            role: users.Role | None = "USER" if change == "demote" else None
            assert users.set_role(lead_id, role, admin_id=boss_id)
        return found

    monkeypatch.setattr(upload_history, "recent", then_lose)
    answer = lead.get(URL, params={"before": str(uuid4())} if empty else {})
    assert answer.status_code == (404 if empty and status == 200 else status)
    if status != 200:
        assert set(answer.json()) == {"detail"}
        assert "a.png" not in answer.text and "member" not in answer.text

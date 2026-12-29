"""지난 업로드 결과 API. 실제 DB와 로그인, 업로드 API를 쓰고 Drive만 가짜다."""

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
MINE = "/uploads/history"


class World:
    def __init__(self) -> None:
        self.drive = Drive()
        self.app = server.create_app(files=cast(FileStore, self.drive))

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
    monkeypatch.delenv("UPLOAD_HISTORY_ADMIN_ALL", raising=False)  # 기본값은 꺼짐
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"create database {name}".encode())
        monkeypatch.setenv("DATABASE_URL", make_conninfo(url, dbname=name))
        migrate.run()
        yield World()
        conn.execute(f"drop database {name} with (force)".encode())


def test_admin_sees_each_result_once_even_after_a_retry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", "true")
    _, admin = world.join("lead", "ADMIN")
    _, member = world.join("member", "USER")
    assert admin.get(URL).json() == {"uploads": [], "next": None, "all_available": True}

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
    mine = member.get(MINE)
    assert mine.json()["uploads"] == answer.json()["uploads"]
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
    assert answer.headers["cache-control"] == mine.headers["cache-control"] == "no-store"


def test_pages_are_newest_first_without_gaps(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", "true")
    monkeypatch.setattr(upload_history, "PAGE", 2)
    user_id, admin = world.join("lead", "ADMIN")
    ids = sorted((str(uuid4()) for _ in range(4)), reverse=True)
    for one in ids:
        uploads.add(
            one, user_id, [NewFile("a.png", b"", "UNKNOWN"), NewFile("b.png", b"", "UNKNOWN")]
        )
    with connect() as conn:  # 시각이 같아도 빠지거나 겹치지 않는다. 가장 오래된 것만 다르다
        conn.execute("update uploaded_files set uploaded_at = now()")
        conn.execute(
            "update uploaded_files set uploaded_at = now() - interval '1 day' where upload_id = %s",
            (ids[0],),
        )

    def page(**params: Any) -> tuple[list[str], str | None]:
        body = admin.get(URL, params=params).json()
        assert all(len(one["files"]) == 2 for one in body["uploads"])
        return [one["upload_id"] for one in body["uploads"]], body["next"]

    assert page() == (ids[1:3], ids[2])
    assert page(before=ids[2]) == ([ids[3], ids[0]], None)
    assert admin.get(URL, params={"before": str(uuid4())}).status_code == 404
    assert admin.get(URL, params={"before": "x"}).status_code == 422


def test_only_a_current_admin_can_read(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", "true")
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


def test_member_sees_only_own_uploads(world: World) -> None:
    me_id, me = world.join("me", "USER")
    other_id, other = world.join("other", "USER")
    _, waiting = world.join("waiting")
    mine, theirs = str(uuid4()), str(uuid4())
    uploads.add(mine, me_id, [NewFile("mine.png", b"", "UNKNOWN")])
    uploads.add(theirs, other_id, [NewFile("theirs.png", b"", "UNKNOWN")])

    assert [one["upload_id"] for one in me.get(MINE).json()["uploads"]] == [mine]
    assert [one["upload_id"] for one in other.get(MINE).json()["uploads"]] == [theirs]
    # 남의 업로드 ID는 없는 ID와 똑같이 답한다
    unknown = me.get(MINE, params={"before": str(uuid4())})
    others = me.get(MINE, params={"before": theirs})
    assert (others.status_code, others.json()) == (404, unknown.json())
    assert unknown.status_code == 404
    assert waiting.get(MINE).status_code == 403
    assert TestClient(world.app, base_url=server.ORIGIN).get(MINE).status_code == 401


def test_uploads_older_than_a_year_are_hidden_but_kept(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", "true")
    _, admin = world.join("lead", "ADMIN")
    member_id, member = world.join("member", "USER")
    ids = [str(uuid4()), str(uuid4())]
    for one, age in zip(ids, ("1 year -1 minute", "1 year 1 minute"), strict=True):
        uploads.add(one, member_id, [NewFile("a.png", b"", "UNKNOWN")])
        with connect() as conn:
            conn.execute(
                "update uploaded_files set uploaded_at = now() - %s::interval where upload_id = %s",
                (age, one),
            )
    for browser, url in ((admin, URL), (member, MINE)):
        assert [one["upload_id"] for one in browser.get(url).json()["uploads"]] == ids[:1]
    with connect() as conn:
        assert conn.execute("select count(*) from uploaded_files").fetchone() == (2,)


@pytest.mark.parametrize(("change", "status"), [("none", 200), ("revoke", 403), ("logout", 401)])
def test_member_losing_access_while_reading_gets_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str, status: int
) -> None:
    boss_id, _ = world.join("boss", "ADMIN")
    member_id, member = world.join("member", "USER")
    uploads.add(str(uuid4()), member_id, [NewFile("a.png", b"", "UNKNOWN")])

    def then_lose(limit: int, before: str | None, *, user_id: str | None) -> list[Upload]:
        found = recent(limit, before, user_id=user_id)
        if change == "logout":
            users.logout(member.headers["Cookie"].split("=", 1)[1])
        elif change == "revoke":
            assert users.set_role(member_id, None, admin_id=boss_id)
        return found

    monkeypatch.setattr(upload_history, "recent", then_lose)
    answer = member.get(MINE)
    assert answer.status_code == status
    assert ("a.png" in answer.text) == (status == 200)


@pytest.mark.parametrize("empty", [False, True])  # 없는 before는 404가 되는 길이다
@pytest.mark.parametrize(
    ("change", "status"), [("none", 200), ("demote", 403), ("revoke", 403), ("logout", 401)]
)
def test_rights_lost_while_reading_return_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str, status: int, empty: bool
) -> None:
    monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", "true")
    boss_id, _ = world.join("boss", "ADMIN")
    lead_id, lead = world.join("lead", "ADMIN")
    member_id, _ = world.join("member", "USER")
    uploads.add(str(uuid4()), member_id, [NewFile("a.png", b"", "UNKNOWN")])
    read = recent

    def then_lose(limit: int, before: str | None, *, user_id: str | None) -> list[Upload]:
        found = read(limit, before, user_id=user_id)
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


@pytest.mark.parametrize("value", [None, "", "false", "1", "yes", "tru"])
def test_everyones_history_is_off_unless_the_setting_is_exactly_true(
    world: World, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is not None:
        monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", value)
    lead_id, admin = world.join("lead", "ADMIN")
    member_id, _ = world.join("member", "USER")
    uploads.add(str(uuid4()), lead_id, [NewFile("mine.png", b"", "UNKNOWN")])
    uploads.add(str(uuid4()), member_id, [NewFile("theirs.png", b"", "UNKNOWN")])

    denied = admin.get(URL)
    assert denied.status_code == 403
    assert "theirs.png" not in denied.text and "member" not in denied.text
    own = admin.get(MINE).json()
    assert [one["uploader"] for one in own["uploads"]] == ["lead"]
    assert own["all_available"] is False


def test_setting_on_lets_an_admin_read_everyones_history(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UPLOAD_HISTORY_ADMIN_ALL", "true")
    lead_id, admin = world.join("lead", "ADMIN")
    member_id, member = world.join("member", "USER")
    uploads.add(str(uuid4()), lead_id, [NewFile("mine.png", b"", "UNKNOWN")])
    uploads.add(str(uuid4()), member_id, [NewFile("theirs.png", b"", "UNKNOWN")])

    everyone = admin.get(URL).json()
    assert everyone["all_available"] is True
    assert sorted(one["uploader"] for one in everyone["uploads"]) == ["lead", "member"]
    assert admin.get(MINE).json()["all_available"] is True
    assert member.get(URL).status_code == 403
    assert member.get(MINE).json()["all_available"] is False

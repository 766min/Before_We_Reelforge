"""TIL 올리기 API. 실제 DB에 저장하고 Drive만 가짜로 대신한다. DB는 CI에만 있다."""

import json
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from typing import Any, cast
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adapters import learning_topics, migrate, uploads
from adapters.db import connect
from adapters.uploads import NOT_MARKDOWN, NOT_SAVED
from adapters.users import Role, User
from common.exception_handlers import register_exception_handlers
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.files import FileStore
from reelforge import auth
from reelforge.upload_api import CONFLICT, MAX_BYTES, MAX_FILES, limit_body, upload_router

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
_DEFAULT_TOPICS = object()


def _default_topics(name: str, files: tuple[tuple[str, str], ...]) -> str:
    return json.dumps(
        [
            {
                "question": f"{name} 질문 {sha256(body.encode()).hexdigest()[:12]}",
                "category": "docker",
            }
            for _, body in files
        ]
    )


class Drive:
    """파일 ID마다 내용을 하나만 갖는 가짜 Drive."""

    def __init__(self) -> None:
        self.stored: dict[str, tuple[str, str, bytes]] = {}
        self.fails: list[ReelforgeError] = []
        self.while_saving: list[Callable[[], None]] = []

    def new_file_id(self) -> str:
        return "file-" + uuid4().hex

    def save_document(self, content: bytes, sha256: str, **where: Any) -> None:
        if self.while_saving:
            self.while_saving.pop()()
        if self.fails:
            raise self.fails.pop(0)
        self.stored[where["file_id"]] = (where["folder_id"], where["name"], content)

    def check_document(self, sha256: str, **where: Any) -> None:
        assert where["file_id"] in self.stored


class World:
    def __init__(self, name: str) -> None:
        self.name = name
        self.drive = Drive()

    def client(
        self, person: str = "me", role: Role | None = "USER", name: str | None = "이름"
    ) -> TestClient:
        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(upload_router(cast(FileStore, self.drive)))
        user = User(f"{self.name}-{person}", "x", role, verify_code=None, name=name)
        app.dependency_overrides[auth.logged_in] = lambda: user
        return TestClient(app)

    def send(
        self,
        *files: tuple[str, str],
        upload_id: str = "",
        sharing: str = "ALLOWED",
        revises: str | None = None,
        topics: Any = _DEFAULT_TOPICS,
        client: TestClient | None = None,
    ) -> Any:
        # 시험마다 본문을 다르게 해 다른 시험의 원문과 겹치지 않게 한다
        parts = [("file", (name, f"{self.name} {body}".encode())) for name, body in files]
        data = {"upload_id": upload_id or str(uuid4()), "sharing": sharing}
        if revises is not None:
            data["revises"] = revises
        if topics is _DEFAULT_TOPICS:
            if revises is None:
                data["topics"] = _default_topics(self.name, files)
        elif topics is not None:
            data["topics"] = topics
        return (client or self.client()).post("/uploads", data=data, files=parts)

    def rows(self, columns: str) -> list[tuple[Any, ...]]:
        with connect() as conn:
            return conn.execute(
                f"select {columns} from uploaded_files where uploaded_by like %s"
                " order by uploaded_at, file_number",
                (f"{self.name}-%",),
            ).fetchall()


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    migrate.run()
    monkeypatch.setenv("DRIVE_TIL_RAW_FOLDER_ID", "folder-raw")
    made = World("up-" + os.urandom(4).hex())
    with connect() as conn:
        for person in ("me", "other"):
            conn.execute(
                "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                (f"{made.name}-{person}", f"{made.name}-{person}@example.com", made.name + person),
            )
    yield made
    keys = [
        f"drive:til_raw:upload/{source_id}:v{revision.removeprefix('r')}"
        for source_id, revision in made.rows("source_id, revision")
        if source_id and revision
    ]
    with connect() as conn:
        topic_ids = [
            row[0]
            for row in conn.execute(
                "select distinct topic_id from uploaded_files"
                " where uploaded_by like %s and topic_id is not null",
                (f"{made.name}-%",),
            ).fetchall()
        ]
        conn.execute("delete from uploaded_files where uploaded_by like %s", (f"{made.name}-%",))
        extra_ids = [
            row[0]
            for row in conn.execute(
                "select topic_id from learning_topics where question like %s",
                (f"{made.name} %",),
            ).fetchall()
        ]
        all_topics = list({*topic_ids, *extra_ids})
        if all_topics:
            conn.execute(
                "delete from learning_topic_changes where topic_id = any(%s)", (all_topics,)
            )
            conn.execute("delete from learning_topics where topic_id = any(%s)", (all_topics,))
        conn.execute("delete from users where user_id like %s", (f"{made.name}-%",))
        conn.execute("delete from external_resources where operation_key = any(%s)", (keys,))


def test_only_markdown_is_saved_and_each_file_gets_its_result(world: World) -> None:
    answer = world.send(("첫 글.md", "하나"), ("사진.png", "x"), ("둘째.MD", "둘"))
    assert answer.status_code == 200
    # 원문 번호나 Drive 파일 ID는 화면에 보내지 않는다
    assert answer.json() == [
        {"file_number": 1, "file_name": "첫 글.md", "status": "SAVED", "failure_reason": None},
        {
            **{"file_number": 2, "file_name": "사진.png", "status": "FAILED"},
            "failure_reason": NOT_MARKDOWN,
        },
        {"file_number": 3, "file_name": "둘째.MD", "status": "SAVED", "failure_reason": None},
    ]
    sources = [row[0] for row in world.rows("source_id") if row[0]]
    assert sorted(world.drive.stored.values()) == sorted(
        ("folder-raw", f"upload-{source}-r1.md", f"{world.name} {body}".encode())
        for source, body in zip(sources, ("하나", "둘"), strict=True)
    )


def test_sending_the_same_upload_again_saves_nothing_twice(world: World) -> None:
    upload_id = str(uuid4())
    first = world.send(("a.md", "글"), ("b.md", "글"), upload_id=upload_id)
    assert world.send(("a.md", "글"), ("b.md", "글"), upload_id=upload_id).json() == first.json()
    assert len(world.drive.stored) == 1 and len(world.rows("file_name")) == 2


def test_two_people_uploading_the_same_file_share_one_original(world: World) -> None:
    clients = [world.client(person) for person in ("me", "other")]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda client: world.send(("a.md", "같은 글"), client=client), clients))
    # 동시에 맡지 못한 쪽은 확인 중으로 남지만, 저장이 끝나면 함께 바뀐다
    assert {row[0] for row in world.rows("status")} == {"SAVED"}
    assert len(world.drive.stored) == 1
    assert len({row[0] for row in world.rows("drive_file_id")}) == 1


def test_request_during_a_save_is_unclear_and_follows_the_first_result(world: World) -> None:
    upload_id, during = str(uuid4()), []

    def send_again() -> None:
        during.append(world.send(("a.md", "글"), upload_id=upload_id).json()[0]["status"])
        during.append(world.send(("b.md", "글"), client=world.client("other")).json()[0]["status"])

    world.drive.while_saving = [send_again]
    assert world.send(("a.md", "글"), upload_id=upload_id).json()[0]["status"] == "SAVED"
    assert during == ["PENDING", "PENDING"]
    assert world.rows("file_name, status") == [("a.md", "SAVED"), ("b.md", "SAVED")]
    assert len(world.drive.stored) == 1


def _disconnected(*_: object) -> int:
    raise RetryableError("비공개")


def _different_file(*_: object) -> int:
    return 0  # 다른 Drive 파일로 기록돼 있어 바꾸지 못했다


@pytest.mark.parametrize(
    ("finish", "status", "code"),
    [(_disconnected, 503, "RETRYABLE"), (_different_file, 500, "FATAL")],
)
def test_upload_can_be_finished_after_the_result_was_not_recorded(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    finish: Callable[..., int],
    status: int,
    code: str,
) -> None:
    upload_id, files = str(uuid4()), (("a.md", "하나"), ("b.md", "둘"))
    with monkeypatch.context() as patch:
        patch.setattr(uploads, "_finish", finish)
        answer = world.send(*files, upload_id=upload_id)
    # Drive에는 첫 파일이 저장됐지만 결과를 적지 못했다. 화면은 code를 보고 다시 보내게 할지 정한다
    assert (answer.status_code, answer.json()["code"]) == (status, code)
    assert "비공개" not in answer.text
    assert len(world.drive.stored) == 1
    assert [row[0] for row in world.rows("status")] == ["PENDING", "PENDING"]

    again = world.send(*files, upload_id=upload_id).json()
    assert [one["status"] for one in again] == ["SAVED", "SAVED"]
    assert len(world.drive.stored) == 2


@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (FatalError("비공개"), "FAILED", NOT_SAVED),
        # 저장됐을 수도 있어 실패했다고 하지 않는다
        (RetryableError("비공개"), "PENDING", None),
        (ManualRequiredError("비공개"), "PENDING", None),
    ],
)
def test_one_failure_does_not_stop_the_other_files(
    world: World,
    caplog: pytest.LogCaptureFixture,
    error: ReelforgeError,
    status: str,
    reason: str | None,
) -> None:
    world.drive.fails = [error]
    answer = world.send(("a.md", "하나"), ("b.md", "둘")).json()
    assert [(one["status"], one["failure_reason"]) for one in answer] == [
        (status, reason),
        ("SAVED", None),
    ]
    assert type(error).__name__ in caplog.text
    assert "비공개" not in caplog.text and "a.md" not in caplog.text


@pytest.mark.parametrize(
    ("errors", "statuses"),
    [
        # 끊긴 요청이 저장했을 수 있어, 뒤의 요청이 거절돼도 실패라고 하지 않는다
        ([RetryableError("끊김"), FatalError("거절")], ["PENDING", "PENDING"]),
        ([FatalError("거절"), FatalError("거절")], ["FAILED", "FAILED"]),
        ([FatalError("거절"), RetryableError("끊김")], ["FAILED", "PENDING"]),
    ],
    ids=["unclear then refused", "always refused", "refused then unclear"],
)
def test_failure_is_shown_only_when_nothing_could_be_saved(
    world: World, errors: list[ReelforgeError], statuses: list[str]
) -> None:
    world.drive.fails = errors
    upload_id = str(uuid4())
    for status in statuses:
        answer = world.send(("a.md", "글"), upload_id=upload_id).json()[0]
        assert (answer["status"], answer["failure_reason"]) == (
            status,
            NOT_SAVED if status == "FAILED" else None,
        )
        _claim_expires()
    assert world.send(("a.md", "글"), upload_id=upload_id).json()[0]["status"] == "SAVED"
    assert len(world.drive.stored) == 1


def _claim_expires() -> None:
    with connect() as conn:
        conn.execute(
            "update external_resources set claim_expires_at = now() - interval '1 second'"
            " where operation_key like 'drive:til_raw:%' and status <> 'DONE'"
        )


def test_sharing_is_unknown_until_the_person_confirms(world: World) -> None:
    world.send(("a.md", "글"), sharing="UNKNOWN")
    assert world.rows("sharing, sharing_decided_by") == [("UNKNOWN", None)]
    assert world.send(("a.md", "글"), sharing="확인함").status_code == 422


@pytest.mark.parametrize("role", ["USER", "ADMIN"])
def test_approved_people_can_upload(world: World, role: Role) -> None:
    assert world.send(("a.md", "글"), client=world.client(role=role)).status_code == 200
    assert world.rows("uploaded_by") == [(f"{world.name}-me",)]


@pytest.mark.parametrize(("role", "name"), [(None, None), ("USER", None), ("ADMIN", None)])
def test_person_without_role_or_name_cannot_upload(
    world: World, role: Role | None, name: str | None
) -> None:
    answer = world.send(("a.md", "글"), client=world.client(role=role, name=name))
    assert answer.status_code == 403
    assert world.rows("file_name") == [] and world.drive.stored == {}


def _assert_conflict(world: World, answer: Any, file_name: str) -> None:
    """저장 장애(500)와 구분되고, 누구의 어떤 파일과 겹쳤는지는 알리지 않는다."""
    assert answer.status_code == 409
    assert answer.json() == {"detail": CONFLICT}
    assert file_name not in answer.text and world.name not in answer.text


def test_upload_id_of_another_person_shows_nothing(world: World) -> None:
    upload_id = str(uuid4())
    world.send(("a.md", "글"), upload_id=upload_id)
    answer = world.send(("a.md", "글"), upload_id=upload_id, client=world.client("other"))
    _assert_conflict(world, answer, "a.md")
    assert len(world.rows("file_name")) == len(world.drive.stored) == 1
    assert uploads.results(upload_id, f"{world.name}-other") == []


def _large(world: World) -> Any:
    return world.send(("작은.md", "글"), ("큰.md", "가" * (MAX_BYTES // 3 + 1)))


def _many(world: World) -> Any:
    return world.send(*[(f"{n}.md", str(n)) for n in range(MAX_FILES + 1)])


def _with_content(world: World, name: str, content: bytes) -> Any:
    data = {
        "upload_id": str(uuid4()),
        "sharing": "ALLOWED",
        "topics": _default_topics(world.name, (("먼저.md", "정상 글"), (name, "내용"))),
    }
    parts = [("file", ("먼저.md", "정상 글".encode())), ("file", (name, content))]
    return world.client().post("/uploads", data=data, files=parts)


def _korean_encoding(world: World) -> Any:
    return _with_content(world, "메모장.md", "한글".encode("cp949"))


def _blank(world: World) -> Any:
    return _with_content(world, "빈 글.md", b" \n\t")


@pytest.mark.parametrize(
    ("send", "status", "message"),
    [
        (_large, 413, "큰.md: 1MB보다 큰"),
        (_many, 413, "20개까지"),
        (_korean_encoding, 422, "메모장.md: UTF-8로"),
        (_blank, 422, "빈 글.md: 내용이 없는"),
    ],
)
def test_file_that_cannot_be_read_later_registers_nothing(
    world: World, send: Callable[[World], Any], status: int, message: str
) -> None:
    answer = send(world)
    assert answer.status_code == status and message in answer.json()["detail"]
    assert world.rows("file_name") == [] and world.drive.stored == {}


def test_missing_folder_setting_registers_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DRIVE_TIL_RAW_FOLDER_ID", "")
    assert world.send(("a.md", "글")).status_code == 500
    assert world.rows("file_name") == []


def test_originals_lists_only_own_latest_markdown_sources_with_no_store(world: World) -> None:
    assert world.send(("mine-v1.md", "내 원문 1"), ("pic.png", "이미지")).status_code == 200
    mine_id = next(sid for (sid,) in world.rows("source_id") if sid)
    assert world.send(("mine-dup.md", "내 원문 1")).status_code == 200
    assert world.send(("mine-v2.md", "내 원문 2"), revises=mine_id).status_code == 200
    assert world.send(("other.md", "남의 원문"), client=world.client("other")).status_code == 200

    app = FastAPI()
    register_exception_handlers(app)
    app.middleware("http")(limit_body)
    app.include_router(upload_router(cast(FileStore, world.drive)))
    user = User(f"{world.name}-me", "x", "USER", verify_code=None, name="이름")
    app.dependency_overrides[auth.logged_in] = lambda: user
    answer = TestClient(app).get("/uploads/originals")

    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert len(body) == 1
    assert body[0]["source_id"] == mine_id
    assert body[0]["file_name"] == "mine-v2.md"
    assert body[0]["revision"] == "r2"
    assert body[0]["uploaded_at"]


def test_originals_rejects_unauthenticated_request(world: World) -> None:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(upload_router(cast(FileStore, world.drive)))
    assert TestClient(app).get("/uploads/originals").status_code == 401


@pytest.mark.parametrize(("role", "name"), [(None, None), ("USER", None), ("ADMIN", None)])
def test_originals_rejects_unapproved_or_unnamed_person(
    world: World, role: Role | None, name: str | None
) -> None:
    answer = world.client(role=role, name=name).get("/uploads/originals")
    assert answer.status_code == 403


def test_revises_saves_next_revision_and_keeps_r1_untouched(world: World) -> None:
    first = world.send(("v1.md", "처음 내용"))
    assert first.status_code == 200
    source_id, r1_drive_id, r1_sha = next(
        row for row in world.rows("source_id, drive_file_id, sha256") if row[0]
    )

    second = world.send(("v2.md", "고친 내용"), revises=source_id)
    assert second.status_code == 200
    assert second.json() == [
        {"file_number": 1, "file_name": "v2.md", "status": "SAVED", "failure_reason": None}
    ]
    assert world.drive.stored[r1_drive_id] == (
        "folder-raw",
        f"upload-{source_id}-r1.md",
        f"{world.name} 처음 내용".encode(),
    )
    r1_after = uploads.find("upload", source_id, "r1")
    r2_after = uploads.find("upload", source_id, "r2")
    assert r1_after is not None and r1_after.drive_file_id == r1_drive_id
    assert r1_after.sha256 == r1_sha
    assert r2_after is not None and r2_after.drive_file_id is not None
    assert r2_after.drive_file_id != r1_drive_id
    assert world.drive.stored[r2_after.drive_file_id] == (
        "folder-raw",
        f"upload-{source_id}-r2.md",
        f"{world.name} 고친 내용".encode(),
    )

    originals = world.client().get("/uploads/originals").json()
    assert [(one["source_id"], one["file_name"], one["revision"]) for one in originals] == [
        (source_id, "v2.md", "r2")
    ]


def test_revises_inherits_forbidden_sharing_from_earlier_revision(world: World) -> None:
    assert world.send(("v1.md", "금지 원문"), sharing="FORBIDDEN").status_code == 200
    source_id = next(sid for (sid,) in world.rows("source_id") if sid)

    answer = world.send(("v2.md", "수정 원문"), sharing="ALLOWED", revises=source_id)
    assert answer.status_code == 200
    r2 = uploads.find("upload", source_id, "r2")
    assert r2 is not None and r2.sharing == "FORBIDDEN"
    assert r2.sharing_decided_by == f"{world.name}-me"


def test_revises_retry_and_same_bytes_allocate_no_extra_revision(world: World) -> None:
    assert world.send(("first.md", "원문 1")).status_code == 200
    assert world.send(("second.md", "원문 2")).status_code == 200
    source_ids = [sid for (sid,) in world.rows("source_id") if sid]
    s1, s2 = source_ids

    upload_id = str(uuid4())
    r2 = world.send(("v2.md", "원문 1 수정"), upload_id=upload_id, revises=s1)
    assert r2.status_code == 200
    retry = world.send(("v2.md", "원문 1 수정"), upload_id=upload_id, revises=s1)
    assert retry.status_code == 200 and retry.json() == r2.json()
    assert len(world.drive.stored) == 3

    assert world.send(("same-r1.md", "원문 1"), revises=s1).status_code == 200
    assert world.send(("same-r2.md", "원문 1 수정"), revises=s1).status_code == 200
    revisions = [rev for sid, rev in world.rows("source_id, revision") if sid == s1]
    assert revisions == ["r1", "r2"]
    assert len(world.drive.stored) == 3

    before = world.rows("*")
    for changed in (None, s2):
        answer = world.send(("v2.md", "원문 1 수정"), upload_id=upload_id, revises=changed)
        _assert_conflict(world, answer, "v2.md")
    assert world.rows("*") == before and len(world.drive.stored) == 3

    # 새 업로드 ID로 대상을 바로잡으면 이어서 저장된다
    fixed = world.send(("v3.md", "원문 2 수정"), revises=s2)
    assert fixed.status_code == 200 and fixed.json()[0]["status"] == "SAVED"
    assert [rev for sid, rev in world.rows("source_id, revision") if sid == s2] == ["r1", "r2"]


@pytest.mark.parametrize("bad_revises", ["", "S1", "../x"])
def test_revises_rejects_invalid_source_id_format(world: World, bad_revises: str) -> None:
    answer = world.send(("v2.md", "수정"), revises=bad_revises)
    assert answer.status_code == 422
    assert world.rows("file_name") == [] and world.drive.stored == {}


@pytest.mark.parametrize(
    "parts",
    [
        [("revises", (None, "S01")), ("revises", (None, "S01"))],
        [("revises", (None, "S01")), ("revises", (None, ""))],
        [("revises", ("S01.md", b"S01"))],
    ],
    ids=["repeated", "repeated with blank", "file part"],
)
def test_revises_rejects_repeated_field_or_file_part(world: World, parts: list[Any]) -> None:
    data = {"upload_id": str(uuid4()), "sharing": "ALLOWED"}
    files = [*parts, ("file", ("v2.md", "수정".encode()))]
    assert world.client().post("/uploads", data=data, files=files).status_code == 422
    assert world.rows("file_name") == [] and world.drive.stored == {}


def test_revises_rejects_multiple_files(world: World) -> None:
    assert world.send(("v1.md", "원문")).status_code == 200
    source_id = next(sid for (sid,) in world.rows("source_id") if sid)
    before_rows = len(world.rows("file_name"))
    before_drive = len(world.drive.stored)

    answer = world.send(("a.md", "수정 1"), ("b.md", "수정 2"), revises=source_id)
    assert answer.status_code == 422
    assert len(world.rows("file_name")) == before_rows
    assert len(world.drive.stored) == before_drive


def test_revises_rejects_other_users_or_unknown_source_without_leaking(world: World) -> None:
    assert world.send(("other.md", "남의 글"), client=world.client("other")).status_code == 200
    other_id = next(sid for (sid,) in world.rows("source_id") if sid)
    before_rows = len(world.rows("file_name"))
    before_drive = len(world.drive.stored)

    for_other = world.send(("hack.md", "덮어쓰기"), revises=other_id)
    for_unknown = world.send(("miss.md", "없는 원문"), revises="S999")
    assert for_other.status_code == 404
    assert for_unknown.status_code == 404
    assert for_other.json()["detail"] == for_unknown.json()["detail"]
    assert len(world.rows("file_name")) == before_rows
    assert len(world.drive.stored) == before_drive


def test_revises_rejects_bytes_already_belonging_to_another_source(world: World) -> None:
    assert world.send(("mine.md", "내 글")).status_code == 200
    mine_id = next(sid for (sid,) in world.rows("source_id") if sid)
    assert world.send(("other.md", "남의 글"), client=world.client("other")).status_code == 200
    before = world.rows("*")
    before_drive = len(world.drive.stored)

    upload_id = str(uuid4())
    answer = world.send(("steal.md", "남의 글"), upload_id=upload_id, revises=mine_id)
    _assert_conflict(world, answer, "steal.md")
    assert world.rows("*") == before
    assert len(world.drive.stored) == before_drive

    # 거절된 요청은 아무것도 남기지 않아 같은 업로드 ID로도 바로잡을 수 있다
    fixed = world.send(("mine-v2.md", "내 글 수정"), upload_id=upload_id, revises=mine_id)
    assert fixed.status_code == 200 and fixed.json()[0]["status"] == "SAVED"
    assert [r for sid, r in world.rows("source_id, revision") if sid == mine_id] == ["r1", "r2"]


def test_revises_with_non_markdown_fails_without_allocating_r2(world: World) -> None:
    assert world.send(("v1.md", "원문")).status_code == 200
    source_id = next(sid for (sid,) in world.rows("source_id") if sid)
    before_drive = len(world.drive.stored)

    answer = world.send(("photo.png", "png"), revises=source_id)
    assert answer.status_code == 200
    assert answer.json() == [
        {
            "file_number": 1,
            "file_name": "photo.png",
            "status": "FAILED",
            "failure_reason": NOT_MARKDOWN,
        }
    ]
    assert [rev for sid, rev in world.rows("source_id, revision") if sid == source_id] == ["r1"]
    assert len(world.drive.stored) == before_drive


def test_topics_endpoint_requires_name_and_returns_public_metadata(world: World) -> None:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(upload_router(cast(FileStore, world.drive)))
    assert TestClient(app).get("/uploads/topics").status_code == 401
    assert world.client(role="USER", name=None).get("/uploads/topics").status_code == 403

    question = f"{world.name} 공개 질문"
    assert (
        world.send(
            ("a.md", "본문"),
            topics=json.dumps([{"question": question, "category": "langgraph"}]),
        ).status_code
        == 200
    )
    answer = world.client().get("/uploads/topics")
    assert answer.status_code == 200
    assert answer.headers["cache-control"] == "no-store"
    mine = [item for item in answer.json() if item["question"] == question]
    assert len(mine) == 1
    assert set(mine[0]) == {"topic_id", "question", "category"}
    assert mine[0]["category"] == "langgraph"
    assert world.name not in answer.text.replace(question, "")


@pytest.mark.parametrize(
    "topics",
    [
        None,
        "not-json",
        json.dumps([]),
        json.dumps([{}]),
        json.dumps([{"topic_id": ""}]),
        json.dumps([{"topic_id": "topic-1", "question": "q", "category": "docker"}]),
        json.dumps([{"question": "   ", "category": "docker"}]),
        json.dumps([{"question": "q" * 501, "category": "docker"}]),
        json.dumps([{"question": "질문", "category": "unregistered"}]),
        json.dumps([{"question": "질문"}]),
        json.dumps([{"topic_id": "topic-missing-999"}]),
    ],
)
def test_topics_validation_rejects_invalid_choices(world: World, topics: str | None) -> None:
    answer = world.send(("a.md", "본문"), topics=topics)
    assert answer.status_code == 422
    assert world.rows("file_name") == [] and world.drive.stored == {}


@pytest.mark.parametrize(
    "parts",
    [
        [("topics", (None, "[]")), ("topics", (None, "[]"))],
        [("topics", ("t.json", b"[]"))],
    ],
    ids=["repeated", "file part"],
)
def test_topics_rejects_repeated_or_file_part(world: World, parts: list[Any]) -> None:
    data = {"upload_id": str(uuid4()), "sharing": "ALLOWED"}
    files = [*parts, ("file", ("a.md", "본문".encode()))]
    assert world.client().post("/uploads", data=data, files=files).status_code == 422
    assert world.rows("file_name") == []


def test_revises_rejects_topics_even_when_blank(world: World) -> None:
    assert world.send(("v1.md", "원문")).status_code == 200
    source_id = next(sid for (sid,) in world.rows("source_id") if sid)
    for raw_topics in (
        json.dumps([{"question": f"{world.name} 다른 질문", "category": "rag"}]),
        "",
    ):
        answer = world.send(("v2.md", "수정"), revises=source_id, topics=raw_topics)
        assert answer.status_code == 422
    assert [rev for sid, rev in world.rows("source_id, revision") if sid == source_id] == ["r1"]


def test_non_markdown_with_new_question_creates_no_orphan_topic(world: World) -> None:
    orphan = f"{world.name} 고아 질문"
    answer = world.send(
        ("photo.png", "png"),
        topics=json.dumps([{"question": orphan, "category": "rag"}]),
    )
    assert answer.status_code == 200
    assert answer.json()[0]["status"] == "FAILED"
    assert all(t.question != orphan for t in learning_topics.list_topics())


def test_topic_conflicts_return_409_without_leaking(world: World) -> None:
    q1 = f"{world.name} 충돌 질문 1"
    q2 = f"{world.name} 충돌 질문 2"
    upload_id = str(uuid4())
    assert (
        world.send(
            ("secret-name.md", "공유 본문"),
            upload_id=upload_id,
            topics=json.dumps([{"question": q1, "category": "docker"}]),
        ).status_code
        == 200
    )
    # 같은 질문 + 다른 대주제 -> 409
    diff_cat = world.send(
        ("other-cat.md", "다른 본문"),
        topics=json.dumps([{"question": q1, "category": "testing"}]),
    )
    assert diff_cat.status_code == 409

    # 같은 upload_id + 다른 질문 -> 409, 고아 질문 없음
    retry_diff = world.send(
        ("secret-name.md", "공유 본문"),
        upload_id=upload_id,
        topics=json.dumps([{"question": q2, "category": "testing"}]),
    )
    _assert_conflict(world, retry_diff, "secret-name.md")
    assert all(t.question != q2 for t in learning_topics.list_topics())

    # 다른 사용자 + 같은 바이트 + 다른 질문 -> 409, 비공개 정보 노출 없음
    cross = world.send(
        ("other.md", "공유 본문"),
        topics=json.dumps([{"question": q2, "category": "testing"}]),
        client=world.client("other"),
    )
    _assert_conflict(world, cross, "other.md")
    assert q1 not in cross.text and q2 not in cross.text
    assert all(t.question != q2 for t in learning_topics.list_topics())


def test_assign_topic_endpoint_for_owner_admin_and_non_owner(world: World) -> None:
    with connect() as conn:
        t1 = learning_topics.create(conn, f"{world.name} 연결 질문 1", "docker")
        t2 = learning_topics.create(conn, f"{world.name} 연결 질문 2", "rag")
    assert (
        world.send(
            ("mine.md", "본문"),
            topics=json.dumps([{"topic_id": t1.topic_id}]),
        ).status_code
        == 200
    )
    source_id = next(sid for (sid,) in world.rows("source_id") if sid)
    # 수정판이 질문 ID를 이어받는다
    assert world.send(("mine-v2.md", "수정"), revises=source_id).status_code == 200
    assert uploads.find("upload", source_id, "r2").topic_id == t1.topic_id  # type: ignore[union-attr]

    assert (
        world.client(name=None)
        .post(f"/uploads/originals/{source_id}/topic", data={"topic_id": t2.topic_id})
        .status_code
        == 403
    )
    assert (
        world.client()
        .post("/uploads/originals/bad/topic", data={"topic_id": t2.topic_id})
        .status_code
        == 422
    )
    assert (
        world.client()
        .post(f"/uploads/originals/{source_id}/topic", data={"topic_id": "   "})
        .status_code
        == 422
    )
    assert (
        world.client()
        .post(f"/uploads/originals/{source_id}/topic", data={"topic_id": "topic-missing-999"})
        .status_code
        == 404
    )

    # 다른 사용자 vs 없는 원문은 동일한 404 응답
    non_owner = world.client("other").post(
        f"/uploads/originals/{source_id}/topic", data={"topic_id": t2.topic_id}
    )
    missing = world.client("other").post(
        "/uploads/originals/S999/topic", data={"topic_id": t2.topic_id}
    )
    assert non_owner.status_code == 404 and missing.status_code == 404
    assert non_owner.json()["detail"] == missing.json()["detail"]

    # 소유자 이동 -> 200, 모든 판본 + originals 응답 갱신
    owner_move = world.client().post(
        f"/uploads/originals/{source_id}/topic", data={"topic_id": t2.topic_id}
    )
    assert owner_move.status_code == 200
    assert owner_move.headers["cache-control"] == "no-store"
    assert owner_move.json() == {"topic_id": t2.topic_id}
    assert uploads.find("upload", source_id, "r1").topic_id == t2.topic_id  # type: ignore[union-attr]
    assert uploads.find("upload", source_id, "r2").topic_id == t2.topic_id  # type: ignore[union-attr]
    assert world.client().get("/uploads/originals").json()[0]["topic_id"] == t2.topic_id

    # 관리자 이동 -> 200
    admin_move = world.client("other", role="ADMIN").post(
        f"/uploads/originals/{source_id}/topic", data={"topic_id": t1.topic_id}
    )
    assert admin_move.status_code == 200
    assert uploads.find("upload", source_id, "r1").topic_id == t1.topic_id  # type: ignore[union-attr]


def test_multifile_upload_mixes_existing_and_new_topics(world: World) -> None:
    with connect() as conn:
        existing = learning_topics.create(conn, f"{world.name} 기존 질문", "docker")
    new_q = f"{world.name} 새 질문"
    answer = world.send(
        ("first.md", "첫 글"),
        ("second.md", "둘째 글"),
        topics=json.dumps(
            [{"topic_id": existing.topic_id}, {"question": new_q, "category": "n8n"}]
        ),
    )
    assert answer.status_code == 200
    assert [row["status"] for row in answer.json()] == ["SAVED", "SAVED"]
    rows = world.rows("file_name, topic_id")
    by_name = dict(rows)
    assert by_name["first.md"] == existing.topic_id
    assert by_name["second.md"] and by_name["second.md"] != existing.topic_id
    assert learning_topics.find(by_name["second.md"]).category == "n8n"

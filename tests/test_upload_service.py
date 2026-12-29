"""TIL 업로드 서비스의 단위 시험과 DB 통합 시험."""

import hashlib
import os
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from adapters import migrate, resources, uploads
from adapters.db import connect
from adapters.resources import DocumentType
from adapters.uploads import NOT_MARKDOWN, NOT_SAVED, NewFile, Result, Source
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.files import DocumentKind, FileStore, Sharing, VideoFolder
from reelforge.raw_topic import REF, LoadTopic
from reelforge.state import State
from reelforge.upload_service import UploadService, _revision_number, source_ref

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


class FakeFileStore(FileStore):
    """원문 저장과 조회만 흉내 내는 메모리 저장소."""

    def __init__(self) -> None:
        self.files: dict[str, dict[str, Any]] = {}
        self.save_errors: list[BaseException] = []
        self.before_save: list[Callable[[], object]] = []
        self.save_calls: int = 0
        self.check_calls: int = 0
        self.next_index: int = 1

    def read_til(self, file_id: str, sha256: str, sharing: Sharing) -> str:
        if sharing != "ALLOWED":
            raise ManualRequiredError("공유가 허용되지 않았습니다.")
        item = self.files.get(file_id)
        if item is None:
            raise ManualRequiredError("파일이 없습니다.")
        content: bytes = item["content"]
        if hashlib.sha256(content).hexdigest() != sha256:
            raise ManualRequiredError("내용이 바뀌었습니다.")
        return content.decode("utf-8")

    def new_file_id(self) -> str:
        file_id = f"drive-file-{self.next_index}"
        self.next_index += 1
        return file_id

    def save_document(
        self,
        content: bytes,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        self.save_calls += 1
        if self.before_save:
            self.before_save.pop(0)()
        if self.save_errors:
            raise self.save_errors.pop(0)
        item = {
            "content": content,
            "sha256": sha256,
            "kind": kind,
            "folder_id": folder_id,
            "name": name,
            "file_id": file_id,
        }
        existing = self.files.get(file_id)
        if existing is not None and existing != item:
            raise ManualRequiredError("다른 내용의 파일이 이미 있습니다.")
        self.files[file_id] = item

    def check_document(
        self, sha256: str, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> None:
        self.check_calls += 1
        item = self.files.get(file_id)
        expected = {
            "sha256": sha256,
            "kind": kind,
            "folder_id": folder_id,
            "name": name,
            "file_id": file_id,
        }
        if item is None:
            raise ManualRequiredError("파일이 없습니다.")
        actual = {key: item[key] for key in expected}
        if actual != expected:
            raise ManualRequiredError("파일 정보가 다릅니다.")

    def read_document(
        self, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> bytes:
        raise NotImplementedError

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        raise NotImplementedError

    def move_video(
        self, file_id: str, sha256: str, run_id: str, version: int, folder: VideoFolder
    ) -> None:
        raise NotImplementedError

    def trash_video(self, file_id: str, sha256: str, run_id: str, version: int) -> None:
        raise NotImplementedError


def _make_source(
    source_id: str,
    content: bytes,
    *,
    upload_id: str = "up-1",
    file_number: int = 1,
    status: str = "PENDING",
    drive_file_id: str | None = None,
    sharing: Sharing = "ALLOWED",
    revision: str = "r1",
    namespace: str = "upload",
    uploaded_by: str = "user-1",
) -> Source:
    return Source(
        source_namespace=namespace,
        source_id=source_id,
        revision=revision,
        upload_id=upload_id,
        file_number=file_number,
        sha256=hashlib.sha256(content).hexdigest(),
        status=status,  # type: ignore[arg-type]
        drive_file_id=drive_file_id,
        sharing=sharing,
        sharing_decided_at=None,
        uploaded_by=uploaded_by,
    )


@dataclass
class _Harness:
    registered: list[Source | None]
    files: FakeFileStore = field(default_factory=FakeFileStore)
    saved_calls: list[tuple[Source, str]] = field(default_factory=list)
    failed_calls: list[Source] = field(default_factory=list)
    unsaved_calls: list[tuple[Source, str]] = field(default_factory=list)
    save_raw_calls: list[dict[str, Any]] = field(default_factory=list)
    save_raw_side_effects: dict[str, str | BaseException] = field(default_factory=dict)
    register_calls: list[tuple[str, str, list[NewFile]]] = field(default_factory=list)
    file_names: list[str] = field(default_factory=list)
    _file_id_by_target: dict[tuple[str, int], str] = field(default_factory=dict)

    def register(self, upload_id: str, user_id: str, batch: list[NewFile]) -> list[Source | None]:
        self.register_calls.append((upload_id, user_id, batch))
        self.file_names = [item.name for item in batch]
        return list(self.registered)

    def save_raw(
        self,
        files: FileStore,
        content: bytes,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        resource_type: DocumentType,
        target_id: str,
        version: int,
        run_id: str | None = None,
    ) -> str:
        assert files is self.files
        self.save_raw_calls.append(
            {
                "content": content,
                "kind": kind,
                "folder_id": folder_id,
                "name": name,
                "resource_type": resource_type,
                "target_id": target_id,
                "version": version,
                "run_id": run_id,
            }
        )
        effect = self.save_raw_side_effects.get(target_id)
        if isinstance(effect, BaseException):
            raise effect
        if isinstance(effect, str):
            return effect
        return self._file_id_by_target.setdefault(
            (target_id, version), f"file-{len(self._file_id_by_target) + 1}"
        )

    def mark_saved(self, source: Source, file_id: str) -> None:
        self.saved_calls.append((source, file_id))

    def mark_failed(self, source: Source) -> None:
        self.failed_calls.append(source)

    def mark_unsaved(self, source: Source, operation_key: str) -> None:
        self.unsaved_calls.append((source, operation_key))

    def read_outcomes(self, upload_id: str, user_id: str) -> list[tuple[Result, Source | None]]:
        saved_ids = {s.source_id: file_id for s, file_id in self.saved_calls}
        failed_ids = {s.source_id for s in self.failed_calls}
        out: list[tuple[Result, Source | None]] = []
        for idx, (name, source) in enumerate(zip(self.file_names, self.registered, strict=True), 1):
            if source is None:
                out.append((Result(idx, name, "FAILED", NOT_MARKDOWN), None))
                continue
            if source.source_id in saved_ids:
                source = replace(source, status="SAVED", drive_file_id=saved_ids[source.source_id])
            elif source.source_id in failed_ids:
                source = replace(source, status="FAILED", drive_file_id=None)
            reason = NOT_SAVED if source.status == "FAILED" else None
            out.append((Result(idx, name, source.status, reason), source))
        return out

    def service(self, folder_id: str = "raw-folder") -> UploadService:
        return UploadService(
            files=self.files,
            folder_id=folder_id,
            register=self.register,
            mark_saved=self.mark_saved,
            mark_failed=self.mark_failed,
            mark_unsaved=self.mark_unsaved,
            read_outcomes=self.read_outcomes,
            save_raw=self.save_raw,
        )


def test_mixed_batch_saves_only_markdown_with_safe_names() -> None:
    first_bytes = "첫 번째 TIL".encode()
    second_bytes = "두 번째 TIL".encode()
    first = _make_source("S01", first_bytes, file_number=1)
    second = _make_source("S02", second_bytes, file_number=3)
    harness = _Harness([first, None, second])

    outcome = harness.service().upload(
        "up-1",
        "user-1",
        [
            NewFile("../../secret.md", first_bytes, "ALLOWED"),
            NewFile("notes.pdf", b"%PDF", "ALLOWED"),
            NewFile("til 2.MD", second_bytes, "ALLOWED"),
        ],
    )

    assert harness.save_raw_calls == [
        {
            "content": first_bytes,
            "kind": "text/markdown",
            "folder_id": "raw-folder",
            "name": "upload-S01-r1.md",
            "resource_type": "til_raw",
            "target_id": "upload/S01",
            "version": 1,
            "run_id": None,
        },
        {
            "content": second_bytes,
            "kind": "text/markdown",
            "folder_id": "raw-folder",
            "name": "upload-S02-r1.md",
            "resource_type": "til_raw",
            "target_id": "upload/S02",
            "version": 1,
            "run_id": None,
        },
    ]
    assert harness.saved_calls == [(first, "file-1"), (second, "file-2")]
    assert harness.failed_calls == []
    assert outcome.upload_id == "up-1"
    assert outcome.results == (
        Result(1, "../../secret.md", "SAVED", None),
        Result(2, "notes.pdf", "FAILED", NOT_MARKDOWN),
        Result(3, "til 2.MD", "SAVED", None),
    )
    assert outcome.sources == (
        replace(first, status="SAVED", drive_file_id="file-1"),
        None,
        replace(second, status="SAVED", drive_file_id="file-2"),
    )
    assert outcome.saved_refs == ("upload/S01@r1", "upload/S02@r1")
    assert all(REF.fullmatch(ref) for ref in outcome.saved_refs)


def test_duplicate_files_in_same_batch_save_once() -> None:
    content = "중복 내용".encode()
    shared = _make_source("S01", content, file_number=1, sharing="FORBIDDEN")
    harness = _Harness([shared, shared])

    outcome = harness.service().upload(
        "up-1",
        "user-1",
        [NewFile("a.md", content, "ALLOWED"), NewFile("b.md", content, "FORBIDDEN")],
    )

    assert len(harness.save_raw_calls) == 1
    assert harness.saved_calls == [(shared, "file-1")]
    saved_source = replace(shared, status="SAVED", drive_file_id="file-1")
    assert outcome.sources == (saved_source, saved_source)
    assert outcome.saved_refs == ("upload/S01@r1",)
    assert all(src is not None and src.sharing == "FORBIDDEN" for src in outcome.sources)


def test_reupload_already_saved_skips_drive_save() -> None:
    content = "이미 저장된 내용".encode()
    saved = _make_source(
        "S01", content, status="SAVED", drive_file_id="existing-file", sharing="FORBIDDEN"
    )
    harness = _Harness([saved])

    outcome = harness.service().upload("up-2", "user-2", [NewFile("til.md", content, "ALLOWED")])

    assert harness.save_raw_calls == []
    assert harness.saved_calls == []
    assert harness.failed_calls == []
    assert outcome.sources == (saved,)
    assert outcome.saved_refs == ("upload/S01@r1",)


def test_retry_previously_failed_upload_finishes_saving() -> None:
    content = "재시도 본문".encode()
    failed_src = _make_source("S01", content, status="FAILED", drive_file_id=None)
    harness = _Harness([failed_src])

    outcome = harness.service().upload("up-2", "user-1", [NewFile("til.md", content, "ALLOWED")])

    assert len(harness.save_raw_calls) == 1
    assert harness.saved_calls == [(failed_src, "file-1")]
    assert harness.failed_calls == []
    assert outcome.sources == (replace(failed_src, status="SAVED", drive_file_id="file-1"),)
    assert outcome.saved_refs == ("upload/S01@r1",)


@pytest.mark.parametrize("error_cls", [RetryableError, FatalError, ManualRequiredError])
def test_failure_goes_to_ledger_check_and_batch_continues(
    error_cls: type[ReelforgeError], caplog: pytest.LogCaptureFixture
) -> None:
    first_bytes = "실패 파일".encode()
    second_bytes = "성공 파일".encode()
    first = _make_source("S01", first_bytes, file_number=1)
    second = _make_source("S02", second_bytes, file_number=2)
    harness = _Harness([first, second])
    harness.save_raw_side_effects["upload/S01"] = error_cls("sensitive detail")

    outcome = harness.service().upload(
        "up-1",
        "user-1",
        [
            NewFile("first.md", first_bytes, "ALLOWED"),
            NewFile("second.md", second_bytes, "ALLOWED"),
        ],
    )

    assert harness.unsaved_calls == [(first, "drive:til_raw:upload/S01:v1")]
    assert harness.failed_calls == []
    assert harness.saved_calls == [(second, "file-1")]
    assert outcome.saved_refs == ("upload/S02@r1",)
    assert error_cls.__name__ in caplog.text
    assert "sensitive detail" not in caplog.text


@pytest.mark.parametrize("content", [b"", b"   \n\t  ", b"\xff\xfe"])
def test_blank_or_invalid_utf8_markdown_marks_failed_without_drive(content: bytes) -> None:
    source = _make_source("S01", content)
    harness = _Harness([source, source])

    outcome = harness.service().upload(
        "up-1",
        "user-1",
        [NewFile("bad.md", content, "ALLOWED"), NewFile("bad-dup.md", content, "ALLOWED")],
    )

    assert harness.save_raw_calls == []
    assert harness.saved_calls == []
    assert harness.failed_calls == [source]
    failed_source = replace(source, status="FAILED", drive_file_id=None)
    assert outcome.sources == (failed_source, failed_source)
    assert outcome.saved_refs == ()


@pytest.mark.parametrize("sharing", ["FORBIDDEN", "UNKNOWN"])
def test_forbidden_and_unknown_markdown_still_saved_with_sharing_preserved(
    sharing: Sharing,
) -> None:
    content = f"{sharing} 원문".encode()
    source = _make_source("S01", content, sharing=sharing)
    harness = _Harness([source])

    outcome = harness.service().upload("up-1", "user-1", [NewFile("private.md", content, sharing)])

    assert len(harness.save_raw_calls) == 1
    assert harness.saved_calls == [(source, "file-1")]
    assert outcome.sources == (replace(source, status="SAVED", drive_file_id="file-1"),)
    assert outcome.sources[0] is not None
    assert outcome.sources[0].sharing == sharing


@pytest.mark.parametrize(
    ("folder_id", "upload_id", "user_id", "files"),
    [
        ("", "up-1", "user-1", [NewFile("a.md", b"ok", "ALLOWED")]),
        ("bad folder", "up-1", "user-1", [NewFile("a.md", b"ok", "ALLOWED")]),
        ("raw-folder", "", "user-1", [NewFile("a.md", b"ok", "ALLOWED")]),
        ("raw-folder", "bad id", "user-1", [NewFile("a.md", b"ok", "ALLOWED")]),
        ("raw-folder", "up-1", "", [NewFile("a.md", b"ok", "ALLOWED")]),
        ("raw-folder", "up-1", "bad user", [NewFile("a.md", b"ok", "ALLOWED")]),
        ("raw-folder", "up-1", "user-1", []),
    ],
)
def test_invalid_upload_arguments_raise_fatal(
    folder_id: str, upload_id: str, user_id: str, files: list[NewFile]
) -> None:
    harness = _Harness([])
    with pytest.raises(FatalError):
        harness.service(folder_id=folder_id).upload(upload_id, user_id, files)
    assert harness.register_calls == []


def test_register_length_mismatch_raises_fatal() -> None:
    harness = _Harness([])
    with pytest.raises(FatalError, match="원문 수"):
        harness.service().upload("up-1", "user-1", [NewFile("a.md", b"ok", "ALLOWED")])


@pytest.mark.parametrize("bad_revision", ["", "1", "r0", "r01", "v1", "r1\n"])
def test_invalid_revision_raises_fatal(bad_revision: str) -> None:
    with pytest.raises(FatalError, match="리비전"):
        _revision_number(bad_revision)


def test_invalid_source_ref_raises_fatal_without_marking_failed() -> None:
    bad = _make_source("S1", b"ok")
    with pytest.raises(FatalError, match="형식"):
        source_ref(bad)
    harness = _Harness([bad])
    with pytest.raises(FatalError, match="형식"):
        harness.service().upload("up-1", "user-1", [NewFile("a.md", b"ok", "ALLOWED")])
    assert harness.save_raw_calls == []
    assert harness.failed_calls == []


@needs_db
def test_db_backed_upload_service_end_to_end() -> None:
    migrate.run()
    user_id = "user-" + os.urandom(4).hex()
    folder_id = f"raw-{user_id}"
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=folder_id)
    created_keys: list[str] = []

    def track(src: Source | None) -> None:
        if src is not None:
            key = resources.operation_key(
                "drive", "til_raw", f"{src.source_namespace}/{src.source_id}", 1
            )
            if key not in created_keys:
                created_keys.append(key)

    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", user_id),
        )
    try:
        first_file = NewFile("../untrusted.md", f"{user_id} first".encode(), "ALLOWED")
        pdf_file = NewFile("ignored.pdf", b"%PDF", "ALLOWED")
        outcome1 = service.upload(f"{user_id}-1", user_id, [first_file, pdf_file])
        src1, pdf_src = outcome1.sources
        assert src1 is not None and pdf_src is None
        track(src1)
        assert src1.status == "SAVED" and src1.drive_file_id is not None
        assert outcome1.results == (
            Result(1, "../untrusted.md", "SAVED", None),
            Result(2, "ignored.pdf", "FAILED", NOT_MARKDOWN),
        )
        ref1 = source_ref(src1)
        assert outcome1.saved_refs == (ref1,)
        assert REF.fullmatch(ref1)
        assert (
            store.files[src1.drive_file_id]["name"] == f"upload-{src1.source_id}-{src1.revision}.md"
        )
        assert store.files[src1.drive_file_id]["folder_id"] == folder_id
        assert len(store.files) == 1

        loader = LoadTopic(
            store,
            category=lambda _: "backend",
            contributor=lambda uid: f"nick-{uid}",
        )
        state: State = {
            "run_id": "run-1",
            "dedup_key": "run-1",
            "config_rev": "1",
            "topic_id": "topic-1",
            "source_refs": [ref1],
        }
        topic = loader(state)
        assert topic.sources[0].body == f"{user_id} first"

        # 2. Lost response followed by retry finishes with a single Drive file ID
        retry_file = NewFile("retry.md", f"{user_id} retry".encode(), "ALLOWED")
        store.save_errors.append(RetryableError("transient"))
        outcome_fail = service.upload(f"{user_id}-2", user_id, [retry_file])
        (failed_src,) = outcome_fail.sources
        assert failed_src is not None
        track(failed_src)
        assert failed_src.status == "PENDING" and failed_src.drive_file_id is None
        assert outcome_fail.results == (Result(1, "retry.md", "PENDING", None),)
        assert outcome_fail.saved_refs == ()
        retry_key = resources.operation_key(
            "drive", "til_raw", f"{failed_src.source_namespace}/{failed_src.source_id}", 1
        )
        rec_before = resources.read(retry_key)
        assert rec_before is not None and rec_before.status == "SENT"
        assert rec_before.external_id is not None

        with connect() as conn:
            conn.execute(
                "update external_resources set claim_expires_at = clock_timestamp()"
                " - interval '1 second' where operation_key = %s",
                (retry_key,),
            )
        outcome_retry = service.upload(f"{user_id}-3", user_id, [retry_file])
        (retried_src,) = outcome_retry.sources
        assert retried_src is not None
        assert retried_src.status == "SAVED"
        assert retried_src.drive_file_id == rec_before.external_id
        assert outcome_retry.results == (Result(1, "retry.md", "SAVED", None),)
        assert uploads.results(f"{user_id}-2", user_id) == [Result(1, "retry.md", "SAVED", None)]
        assert len(store.files) == 2

        # 3. Re-uploading with FORBIDDEN then ALLOWED never lifts the ban or re-saves
        saves_before = store.save_calls
        outcome_forbid = service.upload(
            f"{user_id}-4", user_id, [replace(first_file, sharing="FORBIDDEN")]
        )
        outcome_allow = service.upload(
            f"{user_id}-5", user_id, [replace(first_file, sharing="ALLOWED")]
        )
        assert store.save_calls == saves_before
        assert outcome_forbid.sources[0] is not None
        assert outcome_forbid.sources[0].sharing == "FORBIDDEN"
        assert outcome_allow.sources[0] is not None
        assert outcome_allow.sources[0].sharing == "FORBIDDEN"
        found = uploads.find(src1.source_namespace, src1.source_id, src1.revision)
        assert found is not None and found.sharing == "FORBIDDEN"
        with pytest.raises(ManualRequiredError, match="공유가 허용되지"):
            loader(state)
    finally:
        with connect() as conn:
            if created_keys:
                conn.execute(
                    "delete from external_resources where operation_key = any(%s)",
                    (created_keys,),
                )
            conn.execute("delete from uploaded_files where uploaded_by = %s", (user_id,))
            conn.execute("delete from users where user_id = %s", (user_id,))


@pytest.fixture
def db_user() -> Iterator[str]:
    migrate.run()
    user_id = "user-" + os.urandom(4).hex()
    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", user_id),
        )
    yield user_id
    with connect() as conn:
        conn.execute("delete from external_resources where parent_id = %s", (f"raw-{user_id}",))
        conn.execute("delete from uploaded_files where uploaded_by = %s", (user_id,))
        conn.execute("delete from users where user_id = %s", (user_id,))


def _expire_claims(folder_id: str) -> None:
    with connect() as conn:
        conn.execute(
            "update external_resources set claim_expires_at = clock_timestamp()"
            " - interval '1 second' where parent_id = %s and claimed_by is not null",
            (folder_id,),
        )


@needs_db
def test_db_rejection_after_lost_response_stays_unconfirmed(db_user: str) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    batch = [NewFile("til.md", f"{db_user} lost".encode(), "ALLOWED")]
    pending = (Result(1, "til.md", "PENDING", None),)

    store.save_errors = [RetryableError("응답 유실")]
    assert service.upload(f"{db_user}-1", db_user, batch).results == pending
    # 앞선 요청을 맡은 시간이 남아 있으면 보내지 않는다
    assert service.upload(f"{db_user}-1", db_user, batch).results == pending
    assert store.save_calls == 1

    _expire_claims(service.folder_id)
    store.save_errors = [FatalError("거절")]
    assert service.upload(f"{db_user}-1", db_user, batch).results == pending
    assert store.save_calls == 2

    outcome = service.upload(f"{db_user}-1", db_user, batch)
    assert outcome.results == (Result(1, "til.md", "SAVED", None),)
    assert len(store.files) == 1


@needs_db
def test_db_first_rejection_is_failed_and_can_be_retried(db_user: str) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    batch = [NewFile("til.md", f"{db_user} rejected".encode(), "ALLOWED")]

    store.save_errors = [FatalError("거절")]
    outcome = service.upload(f"{db_user}-1", db_user, batch)
    assert outcome.results == (Result(1, "til.md", "FAILED", NOT_SAVED),)

    outcome = service.upload(f"{db_user}-1", db_user, batch)
    assert outcome.results == (Result(1, "til.md", "SAVED", None),)


@needs_db
def test_db_retry_after_delete_does_not_save_to_drive(db_user: str) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    gone = NewFile("gone.md", f"{db_user} gone".encode(), "ALLOWED")
    kept = NewFile("kept.md", f"{db_user} kept".encode(), "ALLOWED")
    source, _ = uploads.add(f"{db_user}-1", db_user, [gone, kept])
    assert source is not None
    uploads.delete_source(db_user, source.source_id)

    outcome = service.upload(f"{db_user}-1", db_user, [gone, kept])

    assert [item["content"] for item in store.files.values()] == [kept.content]
    assert [result.status for result in outcome.results] == ["PENDING", "SAVED"]


@needs_db
def test_db_lost_response_after_rejection_is_no_longer_failed(db_user: str) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    batch = [
        NewFile("til.md", f"{db_user} rejected then lost".encode(), "ALLOWED"),
        NewFile("ok.md", f"{db_user} ok".encode(), "ALLOWED"),
    ]
    ok = Result(2, "ok.md", "SAVED", None)

    store.save_errors = [FatalError("거절")]
    outcome = service.upload(f"{db_user}-1", db_user, batch)
    assert outcome.results == (Result(1, "til.md", "FAILED", NOT_SAVED), ok)

    # 다시 올린 묶음에서 응답이 유실되면 처음 묶음의 결과도 실패가 아니다
    store.save_errors = [RetryableError("응답 유실")]
    outcome = service.upload(f"{db_user}-2", db_user, batch)
    assert outcome.results == (Result(1, "til.md", "PENDING", None), ok)
    assert [source and source.status for source in outcome.sources] == ["PENDING", "SAVED"]
    assert tuple(uploads.results(f"{db_user}-1", db_user)) == outcome.results

    _expire_claims(service.folder_id)
    outcome = service.upload(f"{db_user}-1", db_user, batch)
    assert outcome.results == (Result(1, "til.md", "SAVED", None), ok)
    assert len(store.files) == 2


@needs_db
def test_db_manual_check_keeps_other_files_going(db_user: str) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    batch = [
        NewFile("unknown.md", f"{db_user} unknown".encode(), "ALLOWED"),
        NewFile("ok.md", f"{db_user} ok".encode(), "ALLOWED"),
    ]
    expected = (Result(1, "unknown.md", "PENDING", None), Result(2, "ok.md", "SAVED", None))

    store.save_errors = [ManualRequiredError("결과 불명")]
    outcome = service.upload(f"{db_user}-1", db_user, batch)
    assert outcome.results == expected
    first = outcome.sources[0]
    assert first is not None
    key = resources.operation_key("drive", "til_raw", f"upload/{first.source_id}", 1)
    record = resources.read(key)
    assert record is not None and record.status == "UNKNOWN"

    assert service.upload(f"{db_user}-1", db_user, batch).results == expected
    assert store.save_calls == 2


def _registered(db_user: str) -> tuple[Source, str]:
    (source,) = uploads.add(
        f"{db_user}-1", db_user, [NewFile("til.md", f"{db_user} raw".encode(), "ALLOWED")]
    )
    assert source is not None
    return source, resources.operation_key("drive", "til_raw", f"upload/{source.source_id}", 1)


def _claim(db_user: str, source: Source) -> resources.Claim:
    return resources.claim(
        "drive",
        "til_raw",
        f"upload/{source.source_id}",
        1,
        content_hash=source.sha256,
        parent_id=f"raw-{db_user}",
    )


@needs_db
@pytest.mark.parametrize(
    ("ledger", "expected"),
    [
        pytest.param(None, "FAILED", id="등록 전 실패"),
        pytest.param("RELEASED", "FAILED", id="보내지 않았거나 확실히 거절됨"),
        pytest.param("PENDING", "PENDING", id="다른 쪽이 진행 중"),
        pytest.param("SENT", "PENDING", id="보낸 결과를 모름"),
        pytest.param("UNKNOWN", "PENDING", id="사람이 확인해야 함"),
        pytest.param("DONE", "PENDING", id="저장했지만 확인 실패"),
    ],
)
def test_db_unsaved_is_failed_only_when_ledger_says_so(
    db_user: str, ledger: str | None, expected: str
) -> None:
    source, key = _registered(db_user)
    if ledger:
        claim = _claim(db_user, source)
        if ledger == "RELEASED":
            resources.release(claim)
        elif ledger != "PENDING":
            resources.reserve_id(claim, f"file-{db_user}")
            resources.mark_sent(claim)
            if ledger == "UNKNOWN":
                resources.unknown(claim)
            elif ledger == "DONE":
                resources.done(claim, f"file-{db_user}")

    uploads.unsaved(source, key)

    ((result, stored),) = uploads.outcomes(f"{db_user}-1", db_user)
    assert result.status == expected
    assert stored is not None and stored.status == expected


@needs_db
def test_db_unsaved_waits_for_another_claim(db_user: str) -> None:
    source, key = _registered(db_user)
    resources.release(_claim(db_user, source))
    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            # 다른 요청이 작업을 맡는 중이고 아직 커밋하지 않았다
            conn.execute(
                "update external_resources set claimed_by = 'other', claim_expires_at ="
                " clock_timestamp() + interval '10 minutes' where operation_key = %s",
                (key,),
            )
            late = pool.submit(uploads.unsaved, source, key)
            with pytest.raises(FutureTimeout):
                late.result(timeout=0.5)
        late.result(timeout=5)
    assert uploads.results(f"{db_user}-1", db_user) == [Result(1, "til.md", "PENDING", None)]


@needs_db
def test_db_unsaved_waits_for_the_first_claim(db_user: str) -> None:
    source, key = _registered(db_user)
    with ThreadPoolExecutor(1) as pool:
        with connect() as conn:
            # 다른 요청이 작업을 처음 등록하는 중이고 아직 커밋하지 않아 행이 보이지 않는다
            conn.execute(
                "insert into external_resources (resource_id, provider, resource_type,"
                " operation_key, status, claimed_by, claim_expires_at, parent_id, content_hash,"
                " version) values (%s, 'drive', 'til_raw', %s, 'PENDING', 'other',"
                " clock_timestamp() + interval '10 minutes', %s, %s, 1)",
                (f"first-{db_user}", key, f"raw-{db_user}", source.sha256),
            )
            late = pool.submit(uploads.unsaved, source, key)
            with pytest.raises(FutureTimeout):
                late.result(timeout=0.5)
        late.result(timeout=5)
    assert uploads.results(f"{db_user}-1", db_user) == [Result(1, "til.md", "PENDING", None)]


@needs_db
def test_db_unsaved_does_not_wait_for_a_row_locked_after_the_first_read(
    db_user: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """행을 잠근 쪽은 이어서 표에 쓴다. 표를 잠근 채 그 행을 기다리면 서로 멈춘다."""
    source, key = _registered(db_user)
    with connect() as sender:

        class Racing:
            def __init__(self, conn: Any) -> None:
                self.conn = conn

            def execute(self, query: str, *args: Any) -> Any:
                if query.startswith("lock table external_resources"):
                    _claim(db_user, source)
                    sender.execute(
                        "select 1 from external_resources where operation_key = %s for update",
                        (key,),
                    )
                return self.conn.execute(query, *args)

        @contextmanager
        def racing() -> Iterator[Racing]:
            with connect() as conn:
                yield Racing(conn)

        with monkeypatch.context() as patch:
            patch.setattr(uploads, "connect", racing)
            uploads.unsaved(source, key)
        # mark_sent처럼 잠가 둔 행을 이어서 바꿀 수 있다
        sender.execute(
            "update external_resources set status = 'SENT', sent_at = clock_timestamp(),"
            " external_id = %s where operation_key = %s",
            (f"file-{db_user}", key),
        )
    record = resources.read(key)
    assert record and record.status == "SENT"
    assert uploads.results(f"{db_user}-1", db_user) == [Result(1, "til.md", "PENDING", None)]


@needs_db
def test_db_unsaved_changes_nothing_when_the_lock_times_out(
    db_user: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, key = _registered(db_user)
    monkeypatch.setattr(uploads, "LOCK_TIMEOUT", "set local lock_timeout = '100ms'")
    with connect() as conn:
        conn.execute("lock table external_resources in row exclusive mode")
        with pytest.raises(RetryableError):
            uploads.unsaved(source, key)
    assert uploads.results(f"{db_user}-1", db_user) == [Result(1, "til.md", "PENDING", None)]


@needs_db
@pytest.mark.parametrize("error_cls", [RetryableError, FatalError, ManualRequiredError])
def test_db_late_error_returns_the_save_finished_by_another_request(
    db_user: str, error_cls: type[ReelforgeError]
) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    batch = [NewFile("til.md", f"{db_user} raced".encode(), "ALLOWED")]

    def other_request_finishes() -> None:
        _expire_claims(service.folder_id)
        assert service.upload(f"{db_user}-2", db_user, batch).results[0].status == "SAVED"
        store.save_errors = [error_cls("늦은 오류")]

    store.before_save = [other_request_finishes]
    outcome = service.upload(f"{db_user}-1", db_user, batch)

    assert outcome.results == (Result(1, "til.md", "SAVED", None),)
    (source,) = outcome.sources
    assert source is not None and source.status == "SAVED" and source.drive_file_id in store.files
    assert outcome.saved_refs == (source_ref(source),)
    assert len(store.files) == 1


@needs_db
def test_db_late_error_stays_pending_while_another_request_works(db_user: str) -> None:
    store = FakeFileStore()
    service = UploadService(files=store, folder_id=f"raw-{db_user}")
    batch = [NewFile("til.md", f"{db_user} taken".encode(), "ALLOWED")]

    def other_request_claims() -> None:
        _expire_claims(service.folder_id)
        (source,) = uploads.add(f"{db_user}-2", db_user, batch)
        assert source is not None
        _claim(db_user, source)

    store.before_save = [other_request_claims]
    store.save_errors = [FatalError("거절")]
    outcome = service.upload(f"{db_user}-1", db_user, batch)

    assert outcome.results == (Result(1, "til.md", "PENDING", None),)
    assert [source and source.status for source in outcome.sources] == ["PENDING"]
    assert outcome.saved_refs == ()

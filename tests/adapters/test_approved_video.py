"""실제 작업 원장과 가짜 Drive HTTP/MCP로 승인 영상 저장을 확인한다."""

import os
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from test_publication_flow import FakeDrive, install_transport  # type: ignore[import-not-found]
from test_publication_nodes import CONTENT, HASH  # type: ignore[import-not-found]
from test_publication_nodes import run_id as run_id

from adapters import drive, resources, videos
from adapters.approved_video import ApprovedVideos
from common.exceptions import FatalError, ManualRequiredError
from reelforge.contracts.publication import VideoRef

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="격리한 시험용 DB가 필요하다")


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeDrive:
    return install_transport(monkeypatch)


def video(run_id: str) -> videos.Video:
    return videos.Video(run_id, run_id + "-video", 1, run_id, 1, HASH)


def ref(run_id: str) -> VideoRef:
    return VideoRef(
        run_id=run_id,
        video_id=run_id + "-video",
        version=1,
        candidate_id=run_id,
        candidate_version=1,
        drive_file_id="video-file",
        sha256=HASH,
    )


def test_approved_video_reserved_ids_and_verified_read_survive_restart(
    run_id: str, tmp_path: Path, transport: FakeDrive
) -> None:
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    guard_calls: list[str] = []
    store = ApprovedVideos(root_folder_id="root")
    file_id = store.save(path, video(run_id), before_write=lambda: guard_calls.append("guard"))
    assert file_id == "video-file"
    assert [row["id"] for row in transport.uploads] == ["run-folder", "video-file"]
    assert guard_calls
    assert ApprovedVideos(root_folder_id="root").read(ref(run_id)) == CONTENT
    assert store.save(path, video(run_id), before_write=lambda: None) == file_id
    assert len(transport.uploads) == 2
    for kind, target, version in (
        ("approved_video_folder", run_id, 1),
        ("approved_video", run_id + "-video", 1),
    ):
        record = resources.read(resources.operation_key("drive", kind, target, version))
        assert record and record.status == "DONE" and record.external_id


@pytest.mark.parametrize(
    "mismatch", ["bytes", "hash", "name", "location", "trash", "run", "version", "id"]
)
def test_approved_video_reader_rejects_wrong_identity_or_bytes(
    run_id: str, tmp_path: Path, transport: FakeDrive, mismatch: str
) -> None:
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    store = ApprovedVideos(root_folder_id="root")
    store.save(path, video(run_id), before_write=lambda: None)
    wanted = ref(run_id)
    match mismatch:
        case "bytes":
            transport.bodies["video-file"] = b"changed"
        case "hash":
            transport.rows["video-file"]["sha256Checksum"] = "f" * 64
        case "name":
            transport.rows["video-file"]["name"] = "other.mp4"
        case "location":
            transport.rows["video-file"]["parents"] = ["other-run"]
        case "trash":
            transport.rows["video-file"]["trashed"] = True
        case "run":
            wanted = wanted.model_copy(update={"run_id": "other-run"})
        case "version":
            wanted = wanted.model_copy(update={"version": 2})
        case "id":
            wanted = wanted.model_copy(update={"drive_file_id": "other-file"})
    with pytest.raises(ManualRequiredError):
        store.read(wanted)
    assert len(transport.uploads) == 2


@pytest.mark.parametrize("stage", ["folder", "video"])
def test_approved_video_unknown_upload_never_resends_or_creates_another_folder(
    run_id: str, tmp_path: Path, transport: FakeDrive, stage: str
) -> None:
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    transport.lose_response = True
    transport.reject_ids.add("run-folder" if stage == "folder" else "video-file")
    store = ApprovedVideos(root_folder_id="root")
    with pytest.raises(ManualRequiredError):
        store.save(path, video(run_id), before_write=lambda: None)
    sent = list(transport.uploads)
    with pytest.raises(ManualRequiredError):
        ApprovedVideos(root_folder_id="root").save(path, video(run_id), before_write=lambda: None)
    assert transport.uploads == sent


def test_approved_video_live_guard_failure_prevents_upload(
    run_id: str, tmp_path: Path, transport: FakeDrive
) -> None:
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)

    def denied() -> None:
        raise FatalError("approval revoked")

    with pytest.raises(FatalError):
        ApprovedVideos(root_folder_id="root").save(path, video(run_id), before_write=denied)
    assert transport.uploads == []


@pytest.mark.parametrize("stage", ["folder", "video"])
def test_approved_video_sent_result_is_read_only_after_interruption(
    run_id: str, tmp_path: Path, transport: FakeDrive, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    class Interrupted(BaseException):
        pass

    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    upload = drive._upload
    interrupted = False

    async def stop_after_upload(api: Any, metadata: Any, content: Any, **kw: Any) -> None:
        nonlocal interrupted
        await upload(api, metadata, content, **kw)
        if not interrupted and ((content is None) == (stage == "folder")):
            interrupted = True
            raise Interrupted()

    monkeypatch.setattr(drive, "_upload", stop_after_upload)
    store = ApprovedVideos(root_folder_id="root")
    with pytest.raises(Interrupted):
        store.save(path, video(run_id), before_write=lambda: None)
    before = len(transport.uploads)
    assert before == (1 if stage == "folder" else 2)
    assert (
        ApprovedVideos(root_folder_id="root").save(path, video(run_id), before_write=lambda: None)
        == "video-file"
    )
    assert len(transport.uploads) == 2
    assert store.read(ref(run_id)) == CONTENT


def test_approved_video_records_sent_before_each_external_effect(
    run_id: str, tmp_path: Path, transport: FakeDrive, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    upload = drive._upload

    async def checked(api: Any, metadata: Any, content: Any, **kw: Any) -> None:
        kind = "approved_video" if content is not None else "approved_video_folder"
        target = run_id + "-video" if content is not None else run_id
        record = resources.read(resources.operation_key("drive", kind, target, 1))
        assert record and record.status == "SENT" and record.external_id == metadata["id"]
        assert record.in_progress
        await upload(api, metadata, content, **kw)

    monkeypatch.setattr(drive, "_upload", checked)
    ApprovedVideos(root_folder_id="root").save(path, video(run_id), before_write=lambda: None)


@pytest.mark.parametrize("matches", [True, False])
def test_approved_video_adopts_only_verified_existing_file_without_duplicate_upload(
    run_id: str, tmp_path: Path, transport: FakeDrive, matches: bool
) -> None:
    path = tmp_path / "approved.mp4"
    path.write_bytes(CONTENT)
    content = CONTENT if matches else b"unrelated existing file"
    transport.rows["run-folder"] = {
        "id": "run-folder",
        "name": run_id,
        "parents": ["pending"],
        "mimeType": drive._FOLDER,
        "trashed": False,
    }
    transport.rows["video-file"] = {
        "id": "video-file",
        "name": "video-v001.mp4",
        "parents": ["run-folder"],
        "mimeType": "video/mp4",
        "trashed": False,
        "sha256Checksum": sha256(content).hexdigest(),
    }
    transport.bodies["video-file"] = content
    store = ApprovedVideos(root_folder_id="root")
    if matches:
        assert store.save(path, video(run_id), before_write=lambda: None) == "video-file"
        assert store.read(ref(run_id)) == CONTENT
    else:
        with pytest.raises(ManualRequiredError):
            store.save(path, video(run_id), before_write=lambda: None)
        record = resources.read(
            resources.operation_key("drive", "approved_video", run_id + "-video", 1)
        )
        assert record and record.status == "UNKNOWN"
    assert transport.uploads == []

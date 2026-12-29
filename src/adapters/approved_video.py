"""승인 영상과 실행 폴더를 미리 받은 Drive ID로 저장하고 원장으로 확인한다."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

import httpx
from fastmcp import Client

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge.contracts.publication import VideoRef

from . import drive, resources, videos
from .mcp_call import read_approved, run


@dataclass(frozen=True)
class ApprovedVideos:
    """S01 저장 및 B01의 검증된 리더. root_folder_id는 실행 중 바꾸지 않는다.

    SENT는 같은 ID를 읽어서만 복구한다. 없거나 다르면 UNKNOWN으로 멈추며 다시 보내지 않는다.
    공용 폴더는 미리 있어야 한다. 실행 폴더도 예약 ID로 만들어 응답 유실 시 중복을 막는다.
    """

    root_folder_id: str

    def save(self, path: Path, video: videos.Video, *, before_write: Callable[[], None]) -> str:
        if not re.fullmatch(r"[a-z0-9_-]+", video.run_id) or video.version < 1:
            raise FatalError("실행 ID와 영상 판본을 확인하세요.")
        content = read_approved(path, video.sha256)
        if not content:
            raise FatalError("빈 영상은 저장할 수 없습니다.")

        async def work(client: Client[Any]) -> str:
            parent = await self._parent(client)
            async with drive.api() as api:
                folder = await self._save_one(
                    api,
                    resource_type="approved_video_folder",
                    target_id=video.run_id,
                    version=1,
                    run_id=video.run_id,
                    parent=parent,
                    name=video.run_id,
                    kind=drive._FOLDER,
                    content=None,
                    digest=sha256(video.run_id.encode()).hexdigest(),
                    before_write=before_write,
                    existing=await drive._find(client, parent, video.run_id, is_folder=True),
                )
                return await self._save_one(
                    api,
                    resource_type="approved_video",
                    target_id=video.video_id,
                    version=video.version,
                    run_id=video.run_id,
                    parent=folder,
                    name=drive._video_name(video.version),
                    kind="video/mp4",
                    content=content,
                    digest=video.sha256,
                    before_write=before_write,
                    existing=await drive._find(
                        client, folder, drive._video_name(video.version), is_folder=False
                    ),
                )

        return run(drive.connect, work)

    async def _parent(self, client: Client[Any]) -> str:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", self.root_folder_id):
            raise FatalError("Drive 루트 폴더 ID를 확인하세요.")
        media = await drive._shared(client, self.root_folder_id, "05_media")
        return await drive._shared(client, media, "pending")

    async def _save_one(
        self,
        api: httpx.AsyncClient,
        *,
        resource_type: str,
        target_id: str,
        version: int,
        run_id: str,
        parent: str,
        name: str,
        kind: str,
        content: bytes | None,
        digest: str,
        before_write: Callable[[], None],
        existing: str | None = None,
    ) -> str:
        claim = resources.claim(
            "drive",
            resource_type,
            target_id,
            version,
            content_hash=digest,
            run_id=run_id,
            parent_id=parent,
        )
        try:
            file_id = claim.external_id
            if not file_id:
                if claim.status != "PENDING":
                    resources.unknown(claim)
                    raise ManualRequiredError("보낸 Drive 작업의 파일 ID가 없습니다.")
                file_id = resources.reserve_id(claim, existing or await drive._new_id(api))
            elif existing not in (None, file_id):
                resources.unknown(claim)
                raise ManualRequiredError("실행 폴더가 작업 기록과 다릅니다.")
            metadata = {"id": file_id, "name": name, "parents": [parent], "mimeType": kind}
            if claim.status == "PENDING":
                before_write()
                resources.extend(claim)
                sent = resources.mark_sent(claim)
                try:
                    if existing is None:
                        await drive._upload(api, metadata, content, unknown=ManualRequiredError)
                except (FatalError, RetryableError):
                    resources.rejected(sent)
                    raise
            # 재시작한 SENT는 업로드하지 않는다. 예약한 ID의 실제 결과를 확인할 뿐이다.
            await drive._check_stored(api, metadata, unknown=RetryableError)
            if content is not None:
                await _read_video(api, file_id, digest, version, parent)
            resources.done(claim, file_id)
            return file_id
        except ManualRequiredError:
            resources.unknown(claim)
            raise
        finally:
            resources.release(claim)

    def read(self, video: VideoRef) -> bytes:
        """원장의 ID·실행·판본·위치와 Drive 메타데이터 및 실제 바이트를 새로 대조한다."""
        folder_key = resources.operation_key("drive", "approved_video_folder", video.run_id, 1)
        video_key = resources.operation_key(
            "drive", "approved_video", video.video_id, video.version
        )
        folder, stored = resources.read(folder_key), resources.read(video_key)
        if (
            folder is None
            or stored is None
            or folder.status != "DONE"
            or stored.status != "DONE"
            or stored.external_id != video.drive_file_id
            or stored.content_hash != video.sha256
            or folder.external_id != stored.parent_id
            or folder.content_hash != sha256(video.run_id.encode()).hexdigest()
        ):
            raise ManualRequiredError("승인 영상의 Drive 저장 원장과 요청이 다릅니다.")
        folder_id = folder.external_id
        assert folder_id is not None

        async def work(client: Client[Any]) -> bytes:
            parent = await self._parent(client)
            if folder.parent_id != parent:
                raise ManualRequiredError("실행 폴더의 저장 위치가 바뀌었습니다.")
            metadata = {
                "id": folder_id,
                "name": video.run_id,
                "parents": [parent],
                "mimeType": drive._FOLDER,
            }
            async with drive.api() as api:
                await drive._check_stored(api, metadata, unknown=RetryableError)
                content = await _read_video(
                    api, video.drive_file_id, video.sha256, video.version, folder_id
                )
                await drive._check_stored(api, metadata, unknown=RetryableError)
                return content

        content = run(drive.connect, work)
        if (resources.read(folder_key), resources.read(video_key)) != (folder, stored):
            raise ManualRequiredError("확인 중 Drive 작업 기록이 바뀌었습니다.")
        return content


async def _read_video(
    api: httpx.AsyncClient, file_id: str, digest: str, version: int, folder: str
) -> bytes:
    for check in range(2):
        placed = await drive._stored_video(api, file_id, digest, version, unknown=RetryableError)
        drive._check_place(placed, [folder])
        if check == 0:
            content = await drive._download_large(api, file_id, unknown=RetryableError)
            if not content or sha256(content).hexdigest() != digest:
                raise ManualRequiredError("Drive 영상 바이트가 승인본과 다릅니다.")
    return content

"""TIL 업로드 등록, 원문 Drive 저장, 저장 결과 기록을 하나로 잇는다."""

import logging
import re
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from adapters import resources, save_once, uploads
from adapters.resources import DocumentType, Record
from adapters.uploads import NewFile, Source
from common.exceptions import FatalError, ReelforgeError
from ports.files import DocumentKind, FileStore

from .raw_topic import REF

logger = logging.getLogger(__name__)

_NON_BLANK_TOKEN = re.compile(r"\S+")
_REVISION = re.compile(r"r([1-9][0-9]*)")


class SaveRawDocument(Protocol):
    def __call__(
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
    ) -> str: ...


def source_ref(source: Source) -> str:
    """State의 source_refs 형식(예: upload/S01@r1)으로 바꾼다."""
    ref = f"{source.source_namespace}/{source.source_id}@{source.revision}"
    if not REF.fullmatch(ref):
        raise FatalError("원문 참조의 형식을 확인하세요.")
    return ref


def _revision_number(revision: str) -> int:
    match = _REVISION.fullmatch(revision)
    if not match:
        raise FatalError("원문 리비전의 형식을 확인하세요.")
    return int(match[1])


def _is_valid_markdown(content: bytes) -> bool:
    try:
        decoded = content.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return bool(decoded.strip())


@dataclass(frozen=True)
class UploadOutcome:
    """업로드 한 번의 파일별 결과와 등록할 때 읽은 원문 정보.

    sources의 공유 여부는 그 뒤에 바뀔 수 있다. 외부로 보내기 전에는 uploads.find로 다시 읽는다.
    """

    upload_id: str
    results: tuple[uploads.Result, ...]
    sources: tuple[Source | None, ...]

    @property
    def saved_refs(self) -> tuple[str, ...]:
        """저장이 끝난 원문 참조를 중복 없이 입력 순서대로 돌려준다. 공유 허용 목록이 아니다."""
        return tuple(
            dict.fromkeys(
                source_ref(src)
                for src in self.sources
                if src is not None and src.status == "SAVED" and src.drive_file_id
            )
        )


@dataclass(frozen=True)
class UploadService:
    """업로드 파일을 등록하고 원문 .md만 비공개 Drive 폴더에 한 번 저장한다."""

    files: FileStore
    folder_id: str
    register: Callable[[str, str, list[NewFile]], list[Source | None]] = uploads.add
    mark_saved: Callable[[Source, str], None] = uploads.saved
    mark_failed: Callable[[Source], None] = uploads.failed
    mark_pending: Callable[[Source], None] = uploads.pending
    read_results: Callable[[str, str], list[uploads.Result]] = uploads.results
    save_raw: SaveRawDocument = save_once.save_document
    read_record: Callable[[str], Record | None] = resources.read

    def _surely_not_saved(self, source: Source, version: int) -> bool:
        """예외 종류만으로는 앞선 요청이나 다른 쪽이 저장했는지 알 수 없어 작업 기록을 본다."""
        target_id = f"{source.source_namespace}/{source.source_id}"
        record = self.read_record(resources.operation_key("drive", "til_raw", target_id, version))
        return record is None or (record.status == "PENDING" and not record.in_progress)

    def upload(self, upload_id: str, user_id: str, files: Sequence[NewFile]) -> UploadOutcome:
        """업로드 묶음을 등록하고 아직 저장하지 않은 원문을 Drive에 저장한다.

        하나가 실패해도 나머지는 저장한다. 저장됐는지 모르면 FAILED로 적지 않는다.
        """
        if (
            not _NON_BLANK_TOKEN.fullmatch(self.folder_id)
            or not _NON_BLANK_TOKEN.fullmatch(upload_id)
            or not _NON_BLANK_TOKEN.fullmatch(user_id)
            or not files
        ):
            raise FatalError("업로드 폴더 ID, 업로드 ID, 사용자 ID, 파일을 확인하세요.")

        batch = list(files)
        registered = self.register(upload_id, user_id, batch)
        if len(registered) != len(batch):
            raise FatalError("등록된 원문 수가 업로드 파일 수와 다릅니다.")

        outcomes_by_key: dict[tuple[str, str, str], Source] = {}
        for new_file, source in zip(batch, registered, strict=True):
            if source is None:
                continue
            key = (source.source_namespace, source.source_id, source.revision)
            if key in outcomes_by_key:
                continue
            if source.status == "SAVED" and source.drive_file_id:
                outcomes_by_key[key] = source
                continue
            source_ref(source)
            version = _revision_number(source.revision)
            if not _is_valid_markdown(new_file.content):
                self.mark_failed(source)
                outcomes_by_key[key] = replace(source, status="FAILED", drive_file_id=None)
                continue
            try:
                file_id = self.save_raw(
                    self.files,
                    new_file.content,
                    kind="text/markdown",
                    folder_id=self.folder_id,
                    name=f"{source.source_namespace}-{source.source_id}-{source.revision}.md",
                    resource_type="til_raw",
                    target_id=f"{source.source_namespace}/{source.source_id}",
                    version=version,
                    run_id=None,
                )
            except ReelforgeError as error:
                # 예외 문구에는 비공개 자료가 섞일 수 있어 종류와 코드 위치만 남긴다
                where = "".join(traceback.format_tb(error.__traceback__))
                logger.error(
                    "원문 저장 실패: %s %s\n%s", source.source_id, type(error).__name__, where
                )
                if self._surely_not_saved(source, version):
                    self.mark_failed(source)
                    source = replace(source, status="FAILED", drive_file_id=None)
                else:
                    self.mark_pending(source)
                    source = replace(source, status="PENDING", drive_file_id=None)
                outcomes_by_key[key] = source
                continue
            self.mark_saved(source, file_id)
            outcomes_by_key[key] = replace(source, status="SAVED", drive_file_id=file_id)

        final_sources = tuple(
            None
            if source is None
            else outcomes_by_key[(source.source_namespace, source.source_id, source.revision)]
            for source in registered
        )
        return UploadOutcome(
            upload_id=upload_id,
            results=tuple(self.read_results(upload_id, user_id)),
            sources=final_sources,
        )

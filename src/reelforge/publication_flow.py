"""승인 후 S01/S02 저장과 운영 B01/V01/F01을 같은 경계로 조립한다."""

import json
import re
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Protocol, TypedDict, cast

from adapters import resources, save_once, storyboards, videos
from adapters.mcp_call import read_approved
from common.exceptions import FatalError, ManualRequiredError, ReelforgeError, RetryableError
from ports.publisher import Publisher
from ports.records import (
    CreatePreconditionFailed,
    Database,
    GuardedPublicationWrites,
    Key,
    PublicationWriteGuard,
    PublicationWritePreconditionFailed,
    RecordStore,
    RelatedRowGuard,
    ScheduleExpectation,
    Values,
)

from .contracts.publication import VideoRef
from .graph import Node, Update
from .publication_nodes import (
    BookingNode,
    PublicationResultNode,
    _approved_request,
    read_booking,
)
from .publish_record_node import PublishRecordNode, _page_id
from .state import State

# 첫 예약 시각을 쓴 작업의 resource_type. 작업 키에 들어가므로 바꾸지 않는다
_FIRST_SCHEDULE = "publication_first_schedule"
_SCHEDULED_SYNC = "publication_scheduled"
_CANCELLED_SYNC = "publication_cancelled"
_SCHEDULED_SYNC_RETRY_SECONDS = 300
_PUBLISHED_EVIDENCE = (
    "Instagram URL",
    "Published At",
    "date:Published At:start",
    "date:Published At:end",
)
_VIDEO_CARD_FIELDS = (
    "Run ID",
    "Video ID",
    "Video Version",
    "Drive File ID",
    "Video Hash",
    "Caption",
    "Buffer Channel ID",
    "Review Decision",
)


class ApprovedVideoStore(Protocol):
    """운영 구현은 adapters.approved_video.ApprovedVideos다. 시험용 저장소도 주입할 수 있다.

    save는 전송 전 ID 예약을 영구 기록하고 결과 불명 시 재전송을 금지한다.
    read는 참조의 실행·판본·ID·위치·메타데이터와 실제 바이트를 새로 검증한다.
    """

    def save(self, path: Path, video: videos.Video, *, before_write: Callable[[], None]) -> str: ...

    def read(self, video: VideoRef) -> bytes: ...


def _reviewed(s: State) -> videos.Video:
    request, approval = _approved_request(s)
    made, reviews = videos.videos(request.run_id), videos.reviews(request.run_id)
    if not made or not reviews:
        raise FatalError("저장된 영상과 승인 이력이 필요합니다.")
    video, review = made[-1], reviews[-1]
    selected = s.get("results", {}).get(s.get("selected_id", ""))
    if (
        (video.video_id, video.version, video.sha256)
        != (request.video_id, request.video_version, request.video_sha256)
        or review.request != request
        or review.decision != "approve"
        or review.reviewer_id != approval.reviewer_id
        or review.reviewed_at != datetime.fromisoformat(approval.reviewed_at)
        or not selected
        or (selected["candidate_id"], selected["revision"])
        != (video.candidate_id, video.candidate_version)
    ):
        raise FatalError("현재 승인·선택한 콘티 판본과 저장 이력이 다릅니다.")
    if s.get("drive_file_id") not in (None, "", video.drive_file_id):
        raise ManualRequiredError("현재 Drive ID와 영상 저장 기록이 다릅니다.")
    return video


def _stored_video(s: State) -> videos.Video:
    video = _reviewed(s)
    if not video.drive_file_id or s.get("drive_file_id") != video.drive_file_id:
        raise FatalError("S01에서 확인한 영상의 Drive ID가 필요합니다.")
    return video


def _ref(video: videos.Video, file_id: str | None = None) -> VideoRef:
    return VideoRef(
        run_id=video.run_id,
        video_id=video.video_id,
        version=video.version,
        candidate_id=video.candidate_id,
        candidate_version=video.candidate_version,
        drive_file_id=file_id or video.drive_file_id or "",
        sha256=video.sha256,
    )


def _page(value: object) -> str:
    if not isinstance(value, str):
        raise ManualRequiredError("Notion 카드의 ID를 확인할 수 없습니다.")
    value = re.split(r"[?#]", value)[0]
    if value.startswith(("https://www.notion.so/", "https://app.notion.com/p/")):
        value = _page_id(value)
    else:
        value = value.replace("-", "").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ManualRequiredError("Notion 카드의 ID를 확인할 수 없습니다.")
    return value


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.utcoffset() is not None else None


def _empty_published_evidence(row: Mapping[str, Any]) -> bool:
    return all(row.get(name) in (None, "") for name in _PUBLISHED_EVIDENCE)


def _guarded_writer(
    records: RecordStore, key: Key, guard: PublicationWriteGuard
) -> GuardedPublicationWrites | None:
    if isinstance(records, GuardedPublicationWrites) and records.supports_publication_write_guard:
        return records
    # 기존 저장소는 호출 형태를 유지하고, 갱신 직전에 읽을 수 있는 행을 대조한다.
    latest = records.find("Publications", key)
    if latest is None:
        raise ManualRequiredError("쓰기 전에 Notion 게시 카드를 찾지 못했습니다.")
    # 저장소의 시각·예약 검사 전이므로 최초 쓰기를 재시도 가능으로 판정하지 않는다.
    guard.validate(latest)
    return None


class _ScheduleWriteOptions(TypedDict, total=False):
    expected_scheduled_at: ScheduleExpectation


def _write_publication_info(
    records: RecordStore,
    key: Key,
    values: Mapping[str, str | datetime | None],
    *,
    page_id: str | None,
    guard: PublicationWriteGuard,
    expected_scheduled_at: ScheduleExpectation | None = None,
) -> None:
    schedule: _ScheduleWriteOptions = {}
    if expected_scheduled_at is not None:
        schedule["expected_scheduled_at"] = expected_scheduled_at
    if (writer := _guarded_writer(records, key, guard)) is not None:
        writer.set_publish_info(
            key,
            values,
            page_id=page_id,
            before_write=guard,
            **schedule,
        )
        return
    records.set_publish_info(key, values, page_id=page_id, **schedule)


def _write_publication_status(
    records: RecordStore,
    database: Database,
    key: Key,
    column: str,
    value: str,
    *,
    page_id: str | None,
    guard: PublicationWriteGuard,
) -> None:
    if (writer := _guarded_writer(records, key, guard)) is not None:
        writer.set_status(database, key, column, value, page_id=page_id, before_write=guard)
        return
    records.set_status(database, key, column, value, page_id=page_id)


@dataclass(frozen=True)
class StoreApprovedVideoNode:
    storage: ApprovedVideoStore
    can_share: Callable[[State], bool]

    def guard(self, s: State) -> None:
        _reviewed(s)
        if self.can_share(s) is not True:
            raise FatalError("원문·TIL·콘티의 현재 공유 조건을 확인하세요.")

    def __call__(self, s: State) -> Update:
        video = _reviewed(s)
        self.guard(s)
        file_id = video.drive_file_id
        if not file_id:
            content = read_approved(Path(s["preview_ref"]), video.sha256)
            if not content:
                raise FatalError("빈 영상은 저장할 수 없습니다.")
            # 저장 중 원본 변경이 섞이지 않도록 확인한 바이트의 별도 파일을 넘긴다.
            with TemporaryDirectory(prefix="reelforge-approved-") as directory:
                path = Path(directory) / "approved.mp4"
                path.write_bytes(content)
                file_id = self.storage.save(path, video, before_write=lambda: self.guard(s))
        if not isinstance(file_id, str) or not re.fullmatch(r"\S+", file_id):
            raise ManualRequiredError("저장한 Drive 파일 ID를 확인할 수 없습니다.")
        self.verify(_ref(video, file_id))
        self.guard(s)
        videos.stored(video.video_id, video.version, file_id)
        return {"drive_file_id": file_id}

    def verify(self, video: VideoRef) -> None:
        try:
            content = self.storage.read(video)
            if not content or sha256(content).hexdigest() != video.sha256:
                raise ManualRequiredError("Drive 영상 바이트가 승인본과 다릅니다.")
        except ManualRequiredError as error:
            raise _StorageUnverified(str(error)) from None


class _StorageUnverified(ManualRequiredError):
    """Drive에 저장한 승인본을 확인하지 못했다. 카드의 저장 위치를 믿을 수 없다."""


@dataclass(frozen=True)
class _CardWriter:
    records: RecordStore
    guard: Callable[[], None]
    storyboard_key: Key
    storyboard_source: str
    check_storyboard: Callable[[dict[str, Any] | None], None]

    def source_id(self, database: Database) -> str:
        return self.records.source_id(database)

    def find(self, database: Database, key: Key, *, source_id: str | None = None) -> Any:
        return self.records.find(database, key, source_id=source_id)

    def create(
        self,
        database: Database,
        values: Values,
        *,
        source_id: str | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        def guard() -> None:
            self.guard()
            if before_write:
                before_write()

        def read_storyboard() -> dict[str, Any] | None:
            return self.records.find(
                "Storyboards", self.storyboard_key, source_id=self.storyboard_source
            )

        check = RelatedRowGuard(
            "Storyboards",
            self.storyboard_key,
            self.storyboard_source,
            read_storyboard,
            self.check_storyboard,
            guard,
        )
        return self.records.create(database, values, source_id=source_id, before_write=check)


class _StoryboardMismatch(ManualRequiredError):
    """영상 카드 확인 이후 발견한 콘티 연결 오류."""


@dataclass(frozen=True)
class PublicationCardNode:
    stored: StoreApprovedVideoNode
    records: RecordStore

    def _check_storyboard(
        self, video: videos.Video, board: dict[str, Any], page_id: str, *, verify_hash: bool
    ) -> None:
        saved = storyboards.read(video.candidate_id, video.candidate_version)
        if saved is None or saved.status != "STORED" or not saved.drive_file_id:
            raise ManualRequiredError("선택한 콘티의 저장 기록을 확인할 수 없습니다.")
        if board.get("Drive File ID") != saved.drive_file_id or (
            verify_hash and board.get("Content Hash") != saved.content_sha256
        ):
            raise ManualRequiredError(
                "Notion 콘티의 내용 해시 또는 Drive 파일이 저장 기록과 다릅니다."
            )
        registration = resources.read(
            resources.operation_key(
                "notion", "storyboards", video.candidate_id, video.candidate_version
            )
        )
        if (
            registration is None
            or registration.status != "DONE"
            or registration.external_id != page_id
            or registration.parent_id != self.records.source_id("Storyboards")
        ):
            raise ManualRequiredError("Notion 콘티가 등록한 페이지 또는 데이터 소스와 다릅니다.")

    def _storyboard_page(
        self, video: videos.Video, board: dict[str, Any] | None, *, verify_hash: bool
    ) -> str:
        if board is None or board.get("Run ID") != video.run_id:
            raise ManualRequiredError("선택한 콘티의 Notion 카드가 실행과 다릅니다.")
        storyboard_page = _page(board.get("url"))
        self._check_storyboard(video, board, storyboard_page, verify_hash=verify_hash)
        return storyboard_page

    @staticmethod
    def _storyboard_key(video: videos.Video) -> Key:
        return {"Candidate ID": video.candidate_id, "Version": video.candidate_version}

    @staticmethod
    def _video_values(s: State, video: videos.Video) -> Values:
        assert video.drive_file_id
        return {
            "Title": f"{video.video_id} v{video.version}",
            "Run ID": video.run_id,
            "Video ID": video.video_id,
            "Video Version": video.version,
            "Drive File ID": video.drive_file_id,
            "Video Hash": video.sha256,
            "Video URL": f"https://drive.google.com/file/d/{video.drive_file_id}/view",
            "Review Decision": "APPROVED",
            "Storage Status": "PENDING",
            "Sync Status": "SYNCED",
            "Publish Status": "READY_TO_SCHEDULE",
            "Caption": s["caption"],
            "Buffer Channel ID": s["channel_id"],
        }

    def _previous_relation(self, video: videos.Video) -> list[str]:
        previous = videos.videos(video.run_id)[:-1]
        if previous:
            old = previous[-1]
            row = self.records.find(
                "Publications", {"Video ID": old.video_id, "Video Version": old.version}
            )
            if row is not None:
                if (row.get("Drive File ID"), row.get("Video Hash"), row.get("Run ID")) != (
                    old.drive_file_id,
                    old.sha256,
                    old.run_id,
                ):
                    raise ManualRequiredError("이전 판본의 카드와 영상 기록이 다릅니다.")
                return [_page(row.get("url"))]
        return []

    def __call__(self, s: State) -> Update:
        self.stored.guard(s)
        try:
            self.stored.verify(_ref(_stored_video(s)))
        except _StorageUnverified as error:
            self.mark_storage(s, "PENDING", "UNKNOWN")
            raise ManualRequiredError(str(error)) from None
        video = _stored_video(s)
        storyboard_key = self._storyboard_key(video)
        storyboard_source = self.records.source_id("Storyboards")
        board = self.records.find("Storyboards", storyboard_key, source_id=storyboard_source)
        storyboard_page = self._storyboard_page(video, board, verify_hash=True)
        values = dict(self._video_values(s, video))
        values["Storyboard"] = [storyboard_page]
        if previous := self._previous_relation(video):
            values["Previous Version"] = previous
        if s.get("notion_id"):
            self.check(s)

        def check_storyboard(current: dict[str, Any] | None) -> None:
            if self._storyboard_page(video, current, verify_hash=True) != storyboard_page:
                raise ManualRequiredError("게시 카드를 만들기 전에 콘티 페이지가 바뀌었습니다.")

        guarded = cast(
            RecordStore,
            _CardWriter(
                self.records,
                lambda: self.stored.guard(s),
                storyboard_key,
                storyboard_source,
                check_storyboard,
            ),
        )
        try:
            row = save_once.create_row(guarded, "Publications", values, run_id=s["run_id"])
        except CreatePreconditionFailed as error:
            raise ManualRequiredError(str(error)) from None
        page_id = _page(row.get("url"))
        # 공유를 확인하는 사이에 바뀐 시각도 보도록 카드는 쓰기 직전에 읽는다.
        self.stored.guard(s)
        row = self.check({**s, "notion_id": page_id})
        if row.get("Storage Status") == "UNKNOWN":
            self.mark_storage(s, "UNKNOWN", "PENDING")
        # 재개 중 이미 있는 시각을 승인값으로 덮으면 운영자의 변경을 숨기게 된다.
        empty = not any(
            row.get(column) not in (None, "")
            for column in ("Scheduled At", "date:Scheduled At:start", "date:Scheduled At:end")
        )
        # 바로 올리기는 예약 시각이 없다. 지정 시각이 지나 다시 승인한 카드는 그 시각을 비운다.
        if s.get("publish_asap") and empty:
            return {"notion_id": page_id}
        if not s.get("notion_id") and empty and self._never_scheduled(s):
            self._write_first_time(s, page_id, self.write_guard(row))
            row = self.check({**s, "notion_id": page_id})
        elif (
            not _schedule_holds(row, s)
            and (previous_time := self._reapproved_time(s, row)) is not None
        ):
            self._write_time(s, page_id, previous_time, self.write_guard(row))
            row = self.check({**s, "notion_id": page_id})
        if not _schedule_holds(row, s):
            raise ManualRequiredError(
                "Notion 예약 시각이 승인받은 시각과 다릅니다. 값을 유지하고 다시 승인받으세요."
            )
        return {"notion_id": page_id}

    def mark_storage(self, s: State, before: str, after: str) -> None:
        """S01·S02의 Drive 확인 결과를 이 영상의 카드에 적는다. before일 때만 바꾼다.

        적지 못해도 원래 결과는 바꾸지 않는다. 카드가 없으면 아무것도 하지 않는다.
        """
        with suppress(ReelforgeError):
            video = videos.videos(s["run_id"])[-1]
            work = resources.read(
                resources.operation_key("notion", "publications", s["video_id"], s["video_version"])
            )
            if (
                not video.drive_file_id
                or (video.video_id, video.version) != (s["video_id"], s["video_version"])
                or work is None
                or work.external_id is None
            ):
                return
            # 카드를 만든 직후 멈춘 실행은 State에 notion_id가 없어 작업 기록의 페이지를 쓴다
            row = self._check_video_card({**s, "notion_id": work.external_id}, video)
            if row.get("Storage Status") != before:
                return
            base = self.write_guard(row)

            def validate(latest: dict[str, Any]) -> None:
                base.validate(latest)
                if latest.get("Storage Status") != before:
                    raise ManualRequiredError("쓰기 전에 Notion 저장 상태가 바뀌었습니다.")
                if after == "PENDING":
                    # 저장됐다고 적기 직전의 증거를 쓴다. 공유 철회는 내려받는 동안에도 생긴다
                    self.stored.verify(_ref(video))
                    self.stored.guard(s)

            _write_publication_status(
                self.records,
                "Publications",
                {"Video ID": s["video_id"], "Video Version": s["video_version"]},
                "Storage Status",
                after,
                page_id=work.external_id,
                guard=PublicationWriteGuard(validate),
            )

    def _write_time(
        self, s: State, page_id: str, expected: ScheduleExpectation, guard: PublicationWriteGuard
    ) -> None:
        key: Key = {"Video ID": s["video_id"], "Video Version": s["video_version"]}
        _write_publication_info(
            self.records,
            key,
            {
                "Scheduled At": None
                if s.get("publish_asap")
                else datetime.fromisoformat(s["publish_at"])
            },
            page_id=page_id,
            expected_scheduled_at=expected,
            guard=guard,
        )

    def _never_scheduled(self, s: State) -> bool:
        """첫 시각을 보낸 적이 없는가. 빈 카드만으로는 쓰기 전인지 쓴 뒤 지웠는지 알 수 없다."""
        work = resources.read(
            resources.operation_key("notion", _FIRST_SCHEDULE, s["video_id"], s["video_version"])
        )
        return work is None or work.status == "PENDING"

    def _write_first_time(self, s: State, page_id: str, guard: PublicationWriteGuard) -> None:
        """보내기 전에 작업 기록을 남겨, 체크포인트를 잃어도 첫 시각을 두 번 쓰지 않는다."""
        claim = resources.claim(
            "notion",
            _FIRST_SCHEDULE,
            s["video_id"],
            s["video_version"],
            content_hash=sha256(page_id.encode()).hexdigest(),
            run_id=s["run_id"],
            parent_id=self.records.source_id("Publications"),
        )
        sent = resources.mark_sent(claim)
        try:
            self._write_time(s, page_id, "empty", guard)
        except PublicationWritePreconditionFailed:
            resources.rejected(sent)
            raise
        except ManualRequiredError:
            resources.unknown(claim)
            raise
        except (RetryableError, FatalError):  # set_publish_info에서는 둘 다 쓰지 않았다는 뜻이다
            resources.rejected(sent)
            raise
        resources.done(claim, page_id)

    def _reapproved_time(self, s: State, row: dict[str, Any]) -> datetime | None:
        """재승인으로 갱신할 수 있으면 쓰기 직전에 다시 대조할 직전 승인 시각을 반환한다."""
        if not s.get("notion_id") or _page(s["notion_id"]) != _page(row.get("url")):
            return None
        request, approval = _approved_request(s)
        history = videos.reviews(request.run_id)
        if len(history) < 2:
            return None
        previous, current = history[-2:]
        if (
            previous.decision != "approve"
            or previous.request is None
            or current.decision != "approve"
            or current.request != request
            or current.reviewer_id != approval.reviewer_id
            or current.reviewed_at != datetime.fromisoformat(approval.reviewed_at)
            or current.review_round != previous.review_round + 1
            or previous.request == request
            or previous.request.publish_asap
            or previous.request.model_copy(
                update={"publish_at": request.publish_at, "publish_asap": request.publish_asap}
            )
            != request
            or not _scheduled_at_matches(row, previous.request.publish_at)
            or not videos.can_book(request)
            or row.get("Publish Status") not in ("NOT_STARTED", "READY_TO_SCHEDULE")
            or row.get("Buffer Post ID") not in (None, "")
            or not _empty_published_evidence(row)
        ):
            return None
        # 이전 승인으로 예약을 시도했다면 새 승인으로 우회해 다시 보내지 않는다.
        if any(
            resources.read(
                resources.operation_key(
                    "buffer",
                    "publication",
                    f"{past.request.run_id}:{past.request.digest()}",
                    past.request.video_version,
                )
            )
            is not None
            for past in history
            if past.request is not None
        ):
            return None
        return datetime.fromisoformat(previous.request.publish_at)

    def _check_video_card(self, s: State, video: videos.Video) -> dict[str, Any]:
        values = self._video_values(s, video)
        key: Key = {"Video ID": s["video_id"], "Video Version": s["video_version"]}
        row = self.records.find("Publications", key)
        work = resources.read(
            resources.operation_key("notion", "publications", s["video_id"], s["video_version"])
        )
        if (
            row is None
            or work is None
            or work.status != "DONE"
            or work.parent_id != self.records.source_id("Publications")
            or work.external_id != _page(s.get("notion_id"))
            or _page(row.get("url")) != work.external_id
        ):
            raise ManualRequiredError("Notion 카드가 S02의 소유 기록과 다릅니다.")
        for name in _VIDEO_CARD_FIELDS:
            if row.get(name) != values[name]:
                raise ManualRequiredError("Notion 카드와 승인한 영상이 다릅니다.")
        return row

    @staticmethod
    def write_guard(row: dict[str, Any]) -> PublicationWriteGuard:
        video_fields = {name: row.get(name) for name in _VIDEO_CARD_FIELDS}
        relations = {name: _relations(row.get(name)) for name in ("Storyboard", "Previous Version")}

        def validate(latest: dict[str, Any]) -> None:
            if any(latest.get(name) != value for name, value in video_fields.items()):
                raise ManualRequiredError("쓰기 전에 Notion 카드의 승인 영상 정보가 바뀌었습니다.")
            if any(_relations(latest.get(name)) != pages for name, pages in relations.items()):
                raise ManualRequiredError(
                    "쓰기 전에 Notion 카드의 콘티 또는 이전 판본이 바뀌었습니다."
                )

        return PublicationWriteGuard(validate)

    @staticmethod
    def _check_previous_version(row: dict[str, Any], previous: list[str]) -> None:
        if _relations(row.get("Previous Version")) != set(previous):
            raise ManualRequiredError("Notion 카드의 이전 영상 판본이 다릅니다.")

    @staticmethod
    def _check_storyboard_relation(row: dict[str, Any], page: str) -> None:
        if _relations(row.get("Storyboard")) != {page}:
            raise ManualRequiredError("Notion 카드의 콘티 판본이 다릅니다.")

    def check(self, s: State, *, verify_storyboard: bool = True) -> dict[str, Any]:
        """예약 시각을 쓰거나 예약하기 전에 최신 카드와 연결 관계를 확인한다."""
        video = _stored_video(s)
        board = self.records.find("Storyboards", self._storyboard_key(video))
        page = self._storyboard_page(video, board, verify_hash=verify_storyboard)
        previous = self._previous_relation(video)
        # 콘티와 이전 판본을 읽는 동안 바뀐 영상, 관계, 예약 시각도 확인한다.
        row = self._check_video_card(s, video)
        self._check_previous_version(row, previous)
        self._check_storyboard_relation(row, page)
        return row

    def check_result_card(self, s: State) -> dict[str, Any]:
        video = _stored_video(s)
        first = self._check_video_card(s, video)
        board_error: ManualRequiredError | RetryableError | None = None
        page: str | None = None
        try:
            previous = self._previous_relation(video)
            self._check_previous_version(first, previous)
            try:
                board = self.records.find("Storyboards", self._storyboard_key(video))
                page = self._storyboard_page(video, board, verify_hash=False)
            except (ManualRequiredError, RetryableError) as error:
                board_error = error
            # 콘티 조회 도중 바뀐 영상과 관계를 확인한 뒤에만 결과를 기록한다.
            row = self._check_video_card(s, video)
            self._check_previous_version(row, previous)
        except RetryableError as error:
            raise _ResultOwnershipUnavailable(error) from None
        if isinstance(board_error, ManualRequiredError):
            raise _StoryboardMismatch(str(board_error)) from None
        if board_error is not None:
            raise board_error
        assert page is not None
        try:
            self._check_storyboard_relation(row, page)
        except ManualRequiredError as error:
            raise _StoryboardMismatch(str(error)) from None
        return row

    def check_new_booking(self, s: State) -> None:
        """새 예약 전용 검사. 같은 시각이어도 기존 예약·게시 근거를 무시하지 않는다."""
        row = self.check(s)
        if (
            row.get("Publish Status") not in ("NOT_STARTED", "READY_TO_SCHEDULE")
            or row.get("Buffer Post ID") not in (None, "")
            or not _empty_published_evidence(row)
        ):
            raise ManualRequiredError(
                "Notion 카드에 기존 예약·게시 근거가 있습니다. 새로 예약하지 않고 확인하세요."
            )
        if not _schedule_holds(row, s):
            raise ManualRequiredError(
                "Notion 예약 시각이 승인받은 시각과 다릅니다. 다시 승인받으세요."
            )


def _schedule_holds(row: dict[str, Any], s: State) -> bool:
    """카드의 예약 시각이 승인과 맞는가. 바로 올리기는 비어 있어야 한다."""
    if s.get("publish_asap"):
        columns = ("Scheduled At", "date:Scheduled At:start", "date:Scheduled At:end")
        return all(row.get(column) in (None, "") for column in columns)
    return _scheduled_at_matches(row, s["publish_at"])


def _scheduled_at_matches(row: dict[str, Any], publish_at: str) -> bool:
    # Notion 날짜 확인과 동일하게 펼친 날짜를 우선하고 시간대를 포함해 분까지만 비교한다.
    shown = row.get("date:Scheduled At:start") or row.get("Scheduled At")
    try:
        current = datetime.fromisoformat(str(shown))
        approved = datetime.fromisoformat(publish_at)
    except ValueError:
        return False
    return (
        current.utcoffset() is not None
        and approved.utcoffset() is not None
        and current.replace(second=0, microsecond=0) == approved.replace(second=0, microsecond=0)
        and not row.get("date:Scheduled At:end")
    )


def _relations(value: object) -> set[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [value] if value else []
    if value is None:
        return set()
    if not isinstance(value, list):
        raise ManualRequiredError("Notion 관계 값의 형식을 확인하세요.")
    return {_page(page) for page in value}


class _ResultCardMismatch(RetryableError):
    """F01이 카드 오류를 내기 전에 확인한 게시 결과를 원장에 저장하도록 한다."""


class _ResultOwnershipUnavailable(ReelforgeError):
    """영상 소유권 재확인에 실패하면 F01 원장을 변경하지 않고 재시도한다."""

    def __init__(self, error: RetryableError) -> None:
        super().__init__(str(error))
        self.error = error


@dataclass
class _ResultCards:
    card: PublicationCardNode
    state: State
    before_write: PublicationWriteGuard | None = field(default=None, init=False)

    def find(self, database: Database, key: Key) -> dict[str, Any]:
        if database != "Publications" or key != {
            "Video ID": self.state["video_id"],
            "Video Version": self.state["video_version"],
        }:
            raise ManualRequiredError("결과를 기록할 카드가 현재 영상과 다릅니다.")
        try:
            row = self.card.check_result_card(self.state)
        except _StoryboardMismatch as error:
            # 나중에 받은 링크와 시각을 먼저 저장하고 카드에는 쓰지 않는다.
            raise _ResultCardMismatch(str(error)) from None
        self.before_write = self.card.write_guard(row)
        return row

    def set_publish_info(
        self, key: Key, values: Mapping[str, str | datetime | None], *, page_id: str | None = None
    ) -> None:
        assert self.before_write is not None
        _write_publication_info(
            self.card.records, key, values, page_id=page_id, guard=self.before_write
        )

    def set_status(
        self,
        database: Database,
        key: Key,
        column: str,
        value: str,
        *,
        page_id: str | None = None,
    ) -> None:
        assert self.before_write is not None
        _write_publication_status(
            self.card.records,
            database,
            key,
            column,
            value,
            page_id=page_id,
            guard=self.before_write,
        )


@dataclass(frozen=True)
class PublicationNodes:
    stored: StoreApprovedVideoNode
    card: PublicationCardNode
    booking: BookingNode
    result: PublicationResultNode
    record: PublishRecordNode

    def as_graph_nodes(self) -> dict[str, Node]:
        return {
            "S01": self.store,
            "S02": self.card,
            "B01": self.book,
            "V01": self.verify,
            "F01": self.finish,
        }

    def store(self, s: State) -> Update:
        try:
            return self.stored(s)
        except _StorageUnverified as error:
            # 다시 승인받아 S01로 돌아오면 카드가 이미 있을 수 있다
            self.card.mark_storage(s, "PENDING", "UNKNOWN")
            raise ManualRequiredError(str(error)) from None

    def verify(self, s: State) -> Update:
        update = self.result(s)
        if update.get("publication") == "PENDING":
            return self._sync_scheduled_card(s, update)
        if update.get("publication") == "CANCELLED":
            return self._sync_cancelled_card(s, update)
        return update

    def _sync_scheduled_card(self, s: State, update: Update) -> Update:
        return self._sync_card_status(
            s,
            update,
            resource_type=_SCHEDULED_SYNC,
            target_status="SCHEDULED",
            allowed_from=("NOT_STARTED", "READY_TO_SCHEDULE"),
            check_scheduled_at=True,
            defer_retry=True,
        )

    def _sync_cancelled_card(self, s: State, update: Update) -> Update:
        return self._sync_card_status(
            s,
            update,
            resource_type=_CANCELLED_SYNC,
            target_status="CANCELLED",
            allowed_from=("NOT_STARTED", "READY_TO_SCHEDULE", "SCHEDULED"),
            check_scheduled_at=False,
            defer_retry=False,
        )

    def _sync_card_status(
        self,
        s: State,
        update: Update,
        *,
        resource_type: str,
        target_status: str,
        allowed_from: tuple[str, ...],
        check_scheduled_at: bool,
        defer_retry: bool,
    ) -> Update:
        label = "예약" if target_status == "SCHEDULED" else "취소"
        if defer_retry:
            wait_until = _parse_utc(s.get("scheduled_sync_after"))
            if wait_until is not None and datetime.now(UTC) < wait_until:
                base = datetime.fromisoformat(update["next_check_at"])
                return {**update, "next_check_at": min(base, wait_until).isoformat()}

        def _done_update() -> Update:
            if s.get("scheduled_sync_after"):
                return {**update, "scheduled_sync_after": ""}
            return update

        try:
            page_id = _page(s.get("notion_id"))
            post_id = s["buffer_post_id"]
            source_id = self.card.records.source_id("Publications")
            digest_payload = (
                [page_id, post_id]
                if target_status == "SCHEDULED"
                else [page_id, post_id, target_status]
            )
            digest = sha256(json.dumps(digest_payload).encode("utf-8")).hexdigest()
            key = resources.operation_key(
                "notion", resource_type, s["video_id"], s["video_version"]
            )
            record = resources.read(key)
            if record is not None:
                if record.status == "DONE":
                    if (record.parent_id, record.external_id, record.content_hash) != (
                        source_id,
                        page_id,
                        digest,
                    ):
                        raise ManualRequiredError(
                            f"Notion {label} 상태 작업 기록이 현재 카드와 다릅니다."
                        )
                    return _done_update()
                if record.status == "UNKNOWN":
                    raise ManualRequiredError(
                        f"이전 Notion {label} 상태 반영 결과를 확인해야 합니다."
                    )

            claim = resources.claim(
                "notion",
                resource_type,
                s["video_id"],
                s["video_version"],
                content_hash=digest,
                run_id=s["run_id"],
                parent_id=source_id,
            )
            try:
                if claim.status == "DONE":
                    if claim.external_id != page_id:
                        raise ManualRequiredError(
                            f"Notion {label} 상태 작업 기록이 현재 카드와 다릅니다."
                        )
                    return _done_update()
                if claim.status == "SENT":
                    row = self.card.check(s, verify_storyboard=False)
                    if (
                        row.get("Publish Status") == target_status
                        and row.get("Buffer Post ID") == post_id
                        and (not check_scheduled_at or _schedule_holds(row, s))
                        and _empty_published_evidence(row)
                    ):
                        resources.done(claim, page_id)
                        return _done_update()
                    resources.unknown(claim)
                    raise ManualRequiredError(
                        f"이전 Notion {label} 상태 반영 결과를 확인해야 합니다."
                    )
                if claim.status == "PENDING":
                    row = self.card.check(s, verify_storyboard=False)
                    bp = row.get("Buffer Post ID")
                    if bp not in (None, "", post_id):
                        raise ManualRequiredError("Notion 카드에 다른 Buffer Post ID가 있습니다.")
                    if not _empty_published_evidence(row):
                        raise ManualRequiredError("Notion 카드에 이미 게시 근거가 있습니다.")
                    if check_scheduled_at and not _schedule_holds(row, s):
                        raise ManualRequiredError("Notion 예약 시각이 승인받은 시각과 다릅니다.")
                    if row.get("Publish Status") == target_status and bp == post_id:
                        sent = resources.mark_sent(claim)
                        resources.done(sent.claim, page_id)
                        return _done_update()
                    if row.get("Publish Status") not in allowed_from:
                        raise ManualRequiredError(
                            f"Notion 카드 상태를 {label} 상태로 바꿀 수 없습니다."
                        )

                    base_guard = self.card.write_guard(row)

                    def check_before_info(latest: dict[str, Any]) -> None:
                        if _page(latest.get("url")) != page_id:
                            raise ManualRequiredError("Notion 카드가 S02의 소유 기록과 다릅니다.")
                        base_guard.validate(latest)
                        latest_bp = latest.get("Buffer Post ID")
                        if latest_bp not in (None, "", post_id):
                            raise ManualRequiredError(
                                "Notion 카드에 다른 Buffer Post ID가 있습니다."
                            )
                        if not _empty_published_evidence(latest):
                            raise ManualRequiredError("Notion 카드에 이미 게시 근거가 있습니다.")
                        if check_scheduled_at and not _schedule_holds(latest, s):
                            raise ManualRequiredError(
                                "Notion 예약 시각이 승인받은 시각과 다릅니다."
                            )
                        status = latest.get("Publish Status")
                        if status not in allowed_from and not (
                            status == target_status and latest_bp == post_id
                        ):
                            raise ManualRequiredError(
                                f"Notion 카드 상태를 {label} 상태로 바꿀 수 없습니다."
                            )

                    def check_before_status(latest: dict[str, Any]) -> None:
                        if _page(latest.get("url")) != page_id:
                            raise ManualRequiredError("Notion 카드가 S02의 소유 기록과 다릅니다.")
                        base_guard.validate(latest)
                        if latest.get("Buffer Post ID") != post_id:
                            raise ManualRequiredError(
                                "Notion 카드의 Buffer Post ID가 쓰기 전에 달라졌습니다."
                            )
                        if not _empty_published_evidence(latest):
                            raise ManualRequiredError("Notion 카드에 이미 게시 근거가 있습니다.")
                        if check_scheduled_at and not _schedule_holds(latest, s):
                            raise ManualRequiredError(
                                "Notion 예약 시각이 승인받은 시각과 다릅니다."
                            )
                        if latest.get("Publish Status") not in (*allowed_from, target_status):
                            raise ManualRequiredError(
                                f"Notion 카드 상태를 {label} 상태로 바꿀 수 없습니다."
                            )

                    sent = resources.mark_sent(claim)
                    key_dict: Key = {
                        "Video ID": s["video_id"],
                        "Video Version": s["video_version"],
                    }
                    wrote_any = False
                    try:
                        if bp != post_id:
                            _write_publication_info(
                                self.card.records,
                                key_dict,
                                {"Buffer Post ID": post_id},
                                page_id=page_id,
                                guard=PublicationWriteGuard(check_before_info),
                            )
                            wrote_any = True
                        _write_publication_status(
                            self.card.records,
                            "Publications",
                            key_dict,
                            "Publish Status",
                            target_status,
                            page_id=page_id,
                            guard=PublicationWriteGuard(check_before_status),
                        )
                    except PublicationWritePreconditionFailed as error:
                        if wrote_any:
                            with suppress(RetryableError):
                                resources.unknown(sent.claim)
                        else:
                            with suppress(RetryableError):
                                resources.rejected(sent)
                        raise ManualRequiredError(str(error)) from None
                    except ManualRequiredError:
                        with suppress(RetryableError):
                            resources.unknown(sent.claim)
                        raise
                    except (FatalError, RetryableError):
                        with suppress(RetryableError):
                            resources.rejected(sent)
                        raise
                    resources.done(sent.claim, page_id)
                    return _done_update()
                return _done_update()
            finally:
                with suppress(RetryableError):
                    resources.release(claim)
        except RetryableError as error:
            if not defer_retry:
                raise
            base = datetime.fromisoformat(update["next_check_at"])
            retry_at = datetime.now(UTC) + timedelta(
                seconds=max(_SCHEDULED_SYNC_RETRY_SECONDS, error.retry_after)
            )
            return {
                **update,
                "next_check_at": min(base, retry_at).isoformat(),
                "scheduled_sync_after": retry_at.isoformat(),
            }

    def book(self, s: State) -> Update:
        # CONFIRM에서 완료로 확인하면 S02를 다시 돌지 않아 카드가 UNKNOWN으로 남을 수 있다.
        with suppress(ReelforgeError):
            if (work := read_booking(s)) is None or work.status == "PENDING":
                self.card.mark_storage(s, "UNKNOWN", "PENDING")
        # DONE 복구는 DB 원장만으로 먼저 끝낸다. 새 전송의 검사는 gate가 전후로 수행한다.
        try:
            update = self.booking(s)
        except FatalError:
            self._mark_unbooked(s, "FAILED")
            raise
        except ManualRequiredError:
            self._mark_unbooked(s, "UNKNOWN")
            raise
        if update.get("publication") == "FAILED":
            self._mark_unbooked(s, "FAILED")
        return update

    def _mark_unbooked(self, s: State, status: str) -> None:
        """예약하지 못했거나 결과를 모르면 카드가 예약 준비됨으로 남지 않게 적는다.

        적지 못해도 예약 결과는 바꾸지 않는다. UNKNOWN은 보낸 기록이 있을 때만 적는다.
        """
        with suppress(ReelforgeError):
            entry, work = videos.publication(s["run_id"]), read_booking(s)
            if (work and work.status == "DONE") or (
                entry.status != status if entry else status == "UNKNOWN"
            ):
                return
            row = self.card.check(s, verify_storyboard=False)
            if (
                row.get("Publish Status") not in ("NOT_STARTED", "READY_TO_SCHEDULE")
                or row.get("Buffer Post ID") not in (None, "")
                or not _empty_published_evidence(row)
            ):
                return
            _write_publication_status(
                self.card.records,
                "Publications",
                {"Video ID": s["video_id"], "Video Version": s["video_version"]},
                "Publish Status",
                status,
                page_id=_page(s.get("notion_id")),
                guard=self.card.write_guard(row),
            )

    def finish(self, s: State) -> Update:
        # F01의 원장 검증 → Buffer 조회 → 카드 확인 순서를 유지한다.
        # 첫 카드 조회의 일시 실패는 기존대로 처리한다. 이후 소유권을 확인하지
        # 못했다면 새 게시값을 쓰지 않고 원래 재시도 오류를 돌려준다.
        records = cast(RecordStore, _ResultCards(self.card, s))
        try:
            return replace(self.record, records=records)(s)
        except _ResultCardMismatch as error:
            raise ManualRequiredError(str(error)) from None
        except _ResultOwnershipUnavailable as error:
            raise error.error from None


def build_publication_nodes(
    *,
    storage: ApprovedVideoStore,
    records: RecordStore,
    publisher: Publisher,
    can_share: Callable[[State], bool],
) -> PublicationNodes:
    """build_graph에 넣을 다섯 노드. 공유 판정은 매번 최신 기록을 읽는 함수를 넘긴다.

    runs.start/answer/proceed로 실행하면 H02의 승인과 단계 이력을 영구 기록한다.
    storage는 운영에서 ApprovedVideos를 쓴다. 검증된 리더를 생략하는 기본값은 없다.
    """
    stored = StoreApprovedVideoNode(storage, can_share)
    card = PublicationCardNode(stored, records)

    def gate(s: State) -> bool:
        card.check_new_booking(s)
        return can_share(s)

    return PublicationNodes(
        stored,
        card,
        BookingNode(publisher, storage.read, gate),
        PublicationResultNode(publisher),
        PublishRecordNode(publisher, records, require_ledger=True),
    )

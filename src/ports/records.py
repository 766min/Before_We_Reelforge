"""사람이 보는 표에 바라는 것: 행을 만들고, 찾고, 상태와 게시 정보를 바꾼다."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable

from common.exceptions import ManualRequiredError, RetryableError

Database = Literal["Documents", "Personas", "Storyboards", "Publications"]
Key = Mapping[str, str | int]
Values = Mapping[str, str | int | float | list[str]]
ScheduleExpectation = datetime | Literal["empty"]


class CreatePreconditionFailed(RetryableError):
    """관련 행 검증에서 멈췄으며 생성 요청은 보내지 않았다."""


@dataclass(frozen=True)
class RelatedRowGuard:
    """생성 직전 관련 행을 확인한다. 연결을 재사용하는 저장소는 같은 세션에서 조회한다."""

    database: Database
    key: Key
    source_id: str
    read: Callable[[], dict[str, Any] | None]
    validate: Callable[[dict[str, Any] | None], None]
    before_write: Callable[[], None]

    def __call__(self) -> None:
        try:
            self.validate(self.read())
        except ManualRequiredError as error:
            raise CreatePreconditionFailed(str(error)) from None
        self.before_write()


class PublicationWritePreconditionFailed(ManualRequiredError):
    """최종 조회에서 게시 카드가 달라 갱신 요청을 보내지 않았다."""


@dataclass(frozen=True)
class PublicationWriteGuard:
    """이미 확인한 게시 카드와 쓰기 직전에 읽은 행을 대조한다."""

    validate: Callable[[dict[str, Any]], None]

    def __call__(self, row: dict[str, Any]) -> None:
        try:
            self.validate(row)
        except ManualRequiredError as error:
            raise PublicationWritePreconditionFailed(str(error)) from None


@runtime_checkable
class GuardedPublicationWrites(Protocol):
    """최종 조회 행을 갱신 전에 검사할 수 있는 저장소의 추가 계약."""

    @property
    def supports_publication_write_guard(self) -> bool: ...

    def set_status(
        self,
        database: Database,
        key: Key,
        column: str,
        value: str,
        *,
        page_id: str | None = None,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        """갱신에 사용할 최종 조회 행에서 before_write를 실행한다."""
        ...

    def set_publish_info(
        self,
        key: Key,
        values: Mapping[str, str | datetime | None],
        *,
        page_id: str | None = None,
        expected_scheduled_at: ScheduleExpectation | None = None,
        before_write: PublicationWriteGuard | None = None,
    ) -> None:
        """기존 시각과 게시 근거를 확인한 뒤 같은 조회 행에서 before_write를 실행한다."""
        ...


class RecordStore(Protocol):
    def source_id(self, database: Database) -> str:
        """지금 설정된 데이터 소스의 ID. 표기만 다른 설정이면 같은 값이 나온다."""
        ...

    def find(
        self, database: Database, key: Key, *, source_id: str | None = None
    ) -> dict[str, Any] | None:
        """key의 컬럼 값이 모두 같은 행. 없으면 None이고, 여러 개면 실패한다.

        source_id를 넘기면 지금 설정이 그 데이터 소스일 때만 찾고, 아니면 FatalError를 낸다.
        """
        ...

    def read(self, database: Database, key: Key, page_id: str) -> dict[str, Any]:
        """이미 아는 페이지를 ID로 다시 읽는다. 시간당 정해진 조회 횟수를 쓰지 않는다.

        휴지통에 있거나 key와 다른 행이면 ManualRequiredError, 읽을 수 없으면 FatalError다.
        같은 key의 다른 행이 더 있는지는 알 수 없다. 그것까지 보려면 find를 쓴다.
        """
        ...

    def create(
        self,
        database: Database,
        values: Values,
        *,
        source_id: str | None = None,
        before_write: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """행을 만들어 돌려준다. ID와 버전이 같은 행이 있으면 만들지 않고 그 행을 돌려준다.

        ManualRequiredError면 만들어졌을 수 있어 다시 부르지 않는다. 재시작이나 동시 실행에서
        중복을 막으려면 부르는 쪽이 보내기 전에 기록을 남겨야 한다. source_id는 find와 같다.
        before_write는 행을 만들기 직전에 부르고, 예외를 내면 만들지 않고 그대로 넘긴다.
        RelatedRowGuard를 받으면 관련 행 검증을 거쳐 before_write를 실행한다. 한 번에
        하나의 연결만 여는 구현은 guard의 read 대신 현재 연결로 관련 행을 조회한다.
        """
        ...

    def set_status(
        self,
        database: Database,
        key: Key,
        column: str,
        value: str,
        *,
        page_id: str | None = None,
    ) -> None:
        """상태를 바꾸고 다시 읽어 확인한다. 같은 값으로 여러 번 불러도 된다.

        key에는 그 DB의 ID와 버전을 함께 넣는다. 하나라도 빠지면 실패한다.
        바꾼 뒤 확인하지 못하면 ManualRequiredError다. 이미 바뀌었을 수 있다.
        page_id를 넘기면 찾은 행의 페이지 ID가 그것일 때만 쓰고, 아니면 ManualRequiredError를 낸다.
        """
        ...

    def set_publish_info(
        self,
        key: Key,
        values: Mapping[str, str | datetime | None],
        *,
        page_id: str | None = None,
        expected_scheduled_at: ScheduleExpectation | None = None,
    ) -> None:
        """이미 있는 Publications 행에 예약과 게시 정보를 적고 다시 읽어 확인한다.

        `Scheduled At`, `Published At`, `Buffer Post ID`, `Instagram URL`만 받는다. None은 아직
        모른다는 뜻이라 그 컬럼은 건드리지 않는다. 같은 값으로 여러 번 불러도 된다.
        이미 적힌 게시 기록과 다르거나, 예약이 없는 것이 분명하지 않은데 `Scheduled At`을
        바꾸려 하면 덮어쓰지 않고 ManualRequiredError를 낸다. page_id는 set_status와 같다.

        expected_scheduled_at은 예약 시각과 함께 넘긴다. "empty"면 빈 시각을, datetime이면
        그 시각을 쓰기 직전 조회 결과와 대조한다. 다르면 쓰지 않고 ManualRequiredError를 낸다.
        datetime과 함께 `Scheduled At`에 None을 넘기면 그 시각을 비운다.
        새 시각의 승인 확인과 같은 행의 동시 작업 방지는 부르는 쪽에서 담당한다.
        마지막 조회와 갱신 요청 사이에는 Notion에서 행이 바뀔 수 있다.
        """
        ...

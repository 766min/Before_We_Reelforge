"""사람이 보는 표에 바라는 것: 행을 만들고, 찾고, 상태를 바꾼다."""

from collections.abc import Mapping
from typing import Any, Literal, Protocol

Database = Literal["Documents", "Personas", "Storyboards", "Publications"]
Key = Mapping[str, str | int]
Values = Mapping[str, str | int | float | list[str]]


class RecordStore(Protocol):
    def find(self, database: Database, key: Key) -> dict[str, Any] | None:
        """key의 컬럼 값이 모두 같은 행. 없으면 None이고, 여러 개면 실패한다."""
        ...

    def create(self, database: Database, values: Values) -> dict[str, Any]:
        """행을 만들어 돌려준다. ID와 버전이 같은 행이 있으면 만들지 않고 그 행을 돌려준다.

        ManualRequiredError면 만들어졌을 수 있어 다시 부르지 않는다. 재시작이나 동시 실행에서
        중복을 막으려면 부르는 쪽이 보내기 전에 기록을 남겨야 한다.
        """
        ...

    def set_status(self, database: Database, key: Key, column: str, value: str) -> None:
        """상태를 바꾸고 다시 읽어 확인한다. 같은 값으로 여러 번 불러도 된다.

        key에는 그 DB의 ID와 버전을 함께 넣는다. 하나라도 빠지면 실패한다.
        """
        ...

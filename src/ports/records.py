"""사람이 보는 표에 바라는 것: 행을 찾고 상태를 바꾼다."""

from collections.abc import Mapping
from typing import Any, Literal, Protocol

Database = Literal["Documents", "Personas", "Storyboards", "Publications"]
Key = Mapping[str, str | int]


class RecordStore(Protocol):
    def find(self, database: Database, key: Key) -> dict[str, Any] | None:
        """key의 컬럼 값이 모두 같은 행. 없으면 None이고, 여러 개면 실패한다."""
        ...

    def set_status(self, database: Database, key: Key, column: str, value: str) -> None:
        """상태를 바꾸고 다시 읽어 확인한다. 같은 값으로 여러 번 불러도 된다.

        key에는 그 DB의 ID와 버전을 함께 넣는다. 하나라도 빠지면 실패한다.
        """
        ...

"""알림에 바라는 것: 글을 주면 사람에게 보낸다."""

from typing import Protocol


class Notifier(Protocol):
    def send(self, text: str) -> None: ...

import pytest

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from common.notifications import Alert, notify


class FakeNotifier:
    def __init__(self, *errors: Exception) -> None:
        self.sent: list[str] = []
        self.errors = list(errors)

    def send(self, text: str) -> None:
        if self.errors:
            raise self.errors.pop(0)
        self.sent.append(text)


@pytest.fixture(autouse=True)
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """실제로 기다리지 않고 기다린 시간만 적는다."""
    waits: list[float] = []
    monkeypatch.setattr("common.notifications.time.sleep", waits.append)
    return waits


def test_message_shows_details_in_order() -> None:
    notifier = FakeNotifier()
    details = {"제목": "도커 볼륨", "예약": "12월 25일 (금) 18:00", "영상": "https://example.com/v"}
    notify(notifier, "run-1", Alert.SCHEDULED, details)
    notify(notifier, "run-2", Alert.PUBLISHED)
    assert notifier.sent == [
        "📅 *게시가 예약됐어요*\n\n"
        "제목: 도커 볼륨\n⏰ *`12월 25일 (금) 18:00`*\n영상: https://example.com/v\n\n"
        "`실행 ID: run-1`",
        "🎉 *인스타그램에 올라갔어요*\n\n`실행 ID: run-2`",
    ]


def test_sends_again_until_connected(caplog: pytest.LogCaptureFixture, waits: list[float]) -> None:
    notifier = FakeNotifier(RetryableError("연결 안 됨"), RetryableError("연결 안 됨"))
    notify(notifier, "run-1", Alert.PUBLISHED)
    assert len(notifier.sent) == 1
    assert waits == [2, 5]
    assert "알림 전송 실패" not in caplog.text


@pytest.mark.parametrize(("retry_after", "expected"), [(1, [2]), (60, [60]), (61, [])])
def test_waits_as_long_as_told_up_to_a_minute(
    waits: list[float], retry_after: int, expected: list[float]
) -> None:
    error = RetryableError("너무 많이 보냄")
    error.retry_after = retry_after
    notifier = FakeNotifier(error)
    notify(notifier, "run-1", Alert.PUBLISHED)
    assert waits == expected
    assert len(notifier.sent) == len(expected)  # 포기하면 보내지 않는다


def test_gives_up_after_three_tries(caplog: pytest.LogCaptureFixture) -> None:
    notifier = FakeNotifier(*[RetryableError("연결 안 됨")] * 4)
    notify(notifier, "run-1", Alert.FAILED)
    assert len(notifier.errors) == 1  # 네 번째는 보내지 않는다
    assert "알림 전송 실패: 실행 ID run-1, FAILED" in caplog.text


@pytest.mark.parametrize(
    "error",
    [
        ManualRequiredError("갔는지 모름"),
        FatalError("주소가 틀림"),
        RuntimeError("예상 못 한 오류"),
    ],
)
def test_other_failures_are_not_sent_again(
    caplog: pytest.LogCaptureFixture, waits: list[float], error: Exception
) -> None:
    notifier = FakeNotifier(error)
    notify(notifier, "run-1", Alert.FAILED)
    assert notifier.sent == []
    assert waits == []
    assert "알림 전송 실패: 실행 ID run-1, FAILED" in caplog.text

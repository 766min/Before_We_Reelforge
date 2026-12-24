import pytest

from common.exceptions import RetryableError
from common.notifications import Alert, notify


class FakeNotifier:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[str] = []
        self.error = error

    def send(self, text: str) -> None:
        if self.error:
            raise self.error
        self.sent.append(text)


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


def test_message_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "fake-value-1234")
    notifier = FakeNotifier()
    notify(notifier, "run-1", Alert.FAILED, {"이유": "fake-value-1234 fake@example.com"})
    assert "이유: *** ***\n" in notifier.sent[0]


@pytest.mark.parametrize("error", [RetryableError("느림"), RuntimeError("예상 못 한 오류")])
def test_send_failure_only_logs(caplog: pytest.LogCaptureFixture, error: Exception) -> None:
    notify(FakeNotifier(error), "run-1", Alert.FAILED)
    assert "알림 전송 실패: 실행 ID run-1, FAILED" in caplog.text

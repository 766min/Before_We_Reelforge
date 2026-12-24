import pytest

from common.exceptions import RetryableError
from common.notify import notify


class FakeNotifier:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[str] = []
        self.error = error

    def send(self, text: str) -> None:
        if self.error:
            raise self.error
        self.sent.append(text)


def test_message_has_run_id_status_reason() -> None:
    notifier = FakeNotifier()
    notify(notifier, "run-1", "FAILED", "시간 초과")
    notify(notifier, "run-2", "DONE")
    assert notifier.sent == [
        "[FAILED] 실행 ID: run-1\n이유: 시간 초과",
        "[DONE] 실행 ID: run-2",
    ]


def test_message_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "fake-value-1234")
    notifier = FakeNotifier()
    notify(notifier, "run-1", "FAILED", "fake-value-1234 fake@example.com")
    assert notifier.sent == ["[FAILED] 실행 ID: run-1\n이유: *** ***"]


@pytest.mark.parametrize("error", [RetryableError("느림"), RuntimeError("예상 못 한 오류")])
def test_send_failure_only_logs(caplog: pytest.LogCaptureFixture, error: Exception) -> None:
    notify(FakeNotifier(error), "run-1", "FAILED")
    assert "알림 전송 실패: 실행 ID run-1, 상태 FAILED" in caplog.text

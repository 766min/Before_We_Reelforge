import pytest

from common.exceptions import RetryableError
from common.notify import Alert, notify


class FakeNotifier:
    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[str] = []
        self.error = error

    def send(self, text: str) -> None:
        if self.error:
            raise self.error
        self.sent.append(text)


def test_message_has_alert_run_id_detail() -> None:
    notifier = FakeNotifier()
    notify(notifier, "run-1", Alert.PUBLISH_FAILED, "시간 초과")
    notify(notifier, "run-2", Alert.CHECK_VIDEO)
    assert notifier.sent == [
        "[실패] 인스타그램에 올리지 못했어요\n실행 ID: run-1\n내용: 시간 초과",
        "[확인 필요] 영상이 완성됐어요. 올리기 전에 확인해 주세요\n실행 ID: run-2",
    ]


def test_message_hides_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOME_KEY", "fake-value-1234")
    notifier = FakeNotifier()
    notify(notifier, "run-1", Alert.FAILED, "fake-value-1234 fake@example.com")
    assert notifier.sent[0].endswith("내용: *** ***")


@pytest.mark.parametrize("error", [RetryableError("느림"), RuntimeError("예상 못 한 오류")])
def test_send_failure_only_logs(caplog: pytest.LogCaptureFixture, error: Exception) -> None:
    notify(FakeNotifier(error), "run-1", Alert.FAILED)
    assert "알림 전송 실패: 실행 ID run-1, [실패]" in caplog.text

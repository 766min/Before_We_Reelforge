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


VIDEO = "https://example.com/video"
REEL = "https://example.com/reel"
# docs/slack.md "상황별 알림 보내기" 표의 "넣을 값"으로 만든 시험 메시지. 링크는 시험용 주소다
# 값은 자료를 공유해도 된다고 가정한다.
# Enum 별칭은 list(Alert)에 안 나와서 키를 이벤트 이름으로 잡는다
SAMPLES: dict[str, tuple[dict[str, str], str]] = {
    "CHECK_TIL": (
        {"제목": "도커 볼륨", "이유": "결론이 달라요", "TIL": "https://example.com/til"},
        "👀 *TIL을 확인해 주세요*",
    ),
    "SELECT_STORYBOARD": (
        {"후보 1": "콘티 A", "후보 2": "콘티 B", "이유": "고친 콘티를 평가할 자료가 부족해요"},
        "👀 *콘티를 골라 주세요*",
    ),
    "CHECK_STORYBOARD": (
        {"제목": "도커 볼륨", "이유": "점수가 모자라요"},
        "👀 *콘티를 확인해 주세요*\n마스터 콘티도 통과하지 못했어요.",
    ),
    "STORYBOARD_SELECTED": ({"제목": "도커 볼륨", "콘티": "콘티 A"}, "📝 *콘티가 정해졌어요*"),
    "CHECK_VIDEO": (
        {"제목": "도커 볼륨", "영상": VIDEO},
        "👀 *영상을 확인해 주세요*\n확인해야 인스타그램에 올라가요.",
    ),
    "SCHEDULED": (
        {"제목": "도커 볼륨", "예약": "12월 25일 (금) 18:00", "영상": VIDEO},
        "📅 *게시가 예약됐어요*",
    ),
    "REQUESTED": (
        {"제목": "도커 볼륨", "게시 요청": "12월 25일 (금) 18:00", "영상": VIDEO},
        "📤 *바로 게시를 요청했어요. 게시 확인 중이에요*",
    ),
    "PUBLISHED": ({"제목": "도커 볼륨", "릴스": REEL}, "🎉 *인스타그램에 올라갔어요*"),
    "PUBLISH_CANCELLED": (
        {"제목": "도커 볼륨", "영상": VIDEO},
        "🚫 *게시가 취소됐어요*\n"
        "Buffer와 인스타그램을 확인하세요. "
        "다시 올릴 때는 중복 게시를 확인한 뒤 새 실행으로 진행하세요.",
    ),
    "PUBLISH_FAILED": (
        {"제목": "도커 볼륨", "이유": "인스타그램이 거절했어요", "영상": VIDEO},
        "🚨 *인스타그램에 올리지 못했어요*",
    ),
    "CHECK_POST": (
        {"제목": "도커 볼륨", "영상": VIDEO},
        "👀 *올라갔는지 확인해 주세요*\n"
        "인스타그램에서 답이 안 왔어요. 두 번 올라갈 수 있으니 확인하기 전에 다시 올리지 마세요.",
    ),
    "CHECK_RESULT": (
        {"제목": "도커 볼륨", "확인할 것": "Drive에 영상이 저장됐는지"},
        "👀 *제대로 됐는지 확인해 주세요*\n답이 안 와서 결과를 몰라요. 확인해야 다음으로 넘어가요.",
    ),
    "CHECK_RECORD": (
        {"제목": "도커 볼륨", "릴스": REEL},
        "👀 *노션에 기록됐는지 확인해 주세요*\n"
        "인스타그램에는 올라갔어요. 기록이 없을 때만 직접 적어 주세요.",
    ),
    "RECORD_FAILED": (
        {"제목": "도커 볼륨", "릴스": REEL, "이유": "잠시 안 된 거라 이어서 실행하면 돼요"},
        "🚨 *노션에 기록하지 못했어요*\n인스타그램에는 올라갔어요. 영상을 다시 올리지 마세요.",
    ),
    "FAILED": (
        {
            "제목": "도커 볼륨",
            "이유": "원인을 고쳐야 이어서 할 수 있어요",
            "주의": "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요",
        },
        "🚨 *작업이 중간에 멈췄어요*",
    ),
}


def test_every_alert_has_a_sample_message() -> None:
    assert set(SAMPLES) == set(Alert.__members__)


@pytest.mark.parametrize("name", list(Alert.__members__))
def test_message_of_each_alert_has_its_text_values_and_run_id(name: str) -> None:
    alert = Alert[name]
    details, head = SAMPLES[name]
    notifier = FakeNotifier()
    notify(notifier, "run-9", alert, details)
    lines = "\n".join(
        f"⏰ *`{value}`*" if label == "예약" else f"{label}: {value}"
        for label, value in details.items()
    )
    assert notifier.sent == [f"{head}\n\n{lines}\n\n`실행 ID: run-9`"]


@pytest.mark.parametrize(
    ("alert", "label", "value"),
    [
        (Alert.FAILED, "이유", "원인을 고쳐야 이어서 할 수 있어요"),
        (Alert.PUBLISH_FAILED, "이유", "인스타그램이 거절했어요"),
        (Alert.RECORD_FAILED, "이유", "잠시 안 된 거라 이어서 실행하면 돼요"),
        (Alert.PUBLISHED, "릴스", REEL),
        (Alert.CHECK_RESULT, "확인할 것", "Drive에 영상이 저장됐는지"),
    ],
)
def test_missing_value_is_visible_in_the_message(alert: Alert, label: str, value: str) -> None:
    """실패에는 이유, 게시에는 링크, 결과 확인에는 확인할 것이 있어야 받는 사람이 움직인다."""
    details = SAMPLES[alert.name][0]
    full, without = FakeNotifier(), FakeNotifier()
    notify(full, "run-9", alert, details)
    notify(without, "run-9", alert, {k: v for k, v in details.items() if k != label})
    assert f"{label}: {value}" in full.sent[0]
    assert label not in without.sent[0]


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

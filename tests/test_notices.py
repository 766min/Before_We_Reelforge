"""그래프가 멈춘 상태마다 docs/slack.md의 표대로 알림을 고르는지 본다."""

from collections.abc import Callable
from typing import Any

import pytest
from test_graph import Run, checked, one_by_one  # type: ignore[import-not-found]  # tests는 패키지가 아니다

from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge.graph import Update
from reelforge.notices import Notice, SharingCheck, notice_for

SECRET = "TIL 본문과 비밀"


def fails(error: Exception) -> Callable[[Any], Update]:
    def node(s: Any) -> Update:
        raise error

    return node


def gives(**values: Any) -> Callable[[Any], Update]:
    return lambda s: values


def stopped(*args: Any, answers: int = 0, **options: Any) -> Any:
    """멈출 때까지 돌린다. answers만큼 영상 승인 같은 답을 이어서 준다."""
    run = Run(*args, **options)
    for step in range(answers + 1):
        try:
            run.approve() if step else run.start()
        except (FatalError, KeyError, ManualRequiredError, RetryableError):
            pass
    return run


def notice(run: Any) -> Notice | None:
    return notice_for(run.app.get_state(run.config))


def _edit_on_hold() -> Any:
    """영상을 보고 콘티를 고치게 했는데 고친 콘티가 보류됐다."""
    run = stopped(((95, "HOLD"), 84, 59))
    run.resume(run.answer(decision="edit_conti", feedback=SECRET))
    return run


UNKNOWN = ManualRequiredError(SECRET)
NOT_POSTED = gives(cleanup_verified=True)
CASES: dict[str, tuple[Callable[[], Any], str, dict[str, str]]] = {
    "동점": (lambda: stopped((90, 90, 50)), "SELECT_STORYBOARD", {}),
    "마스터도 탈락": (lambda: stopped((50, 50, 50), 50), "CHECK_STORYBOARD", {}),
    "수정본 보류": (
        _edit_on_hold,
        "SELECT_STORYBOARD",
        {"이유": "고친 콘티를 평가할 자료가 부족해요"},
    ),
    "영상 확인": (lambda: stopped(), "CHECK_VIDEO", {}),
    "TIL 확인": (
        lambda: stopped(check_adoption=lambda s: checked("ASK", SECRET)),
        "CHECK_TIL",
        {},
    ),
    "제작 막힘": (
        lambda: stopped(can_produce=lambda s: False),
        "FAILED",
        {"이유": "제작 전 확인을 통과하지 못했어요"},
    ),
    "일시 오류": (
        lambda: stopped(M02=fails(RetryableError(SECRET))),
        "FAILED",
        {"멈춘 단계": "M02", "이유": "잠시 안 된 거라 이어서 실행하면 돼요"},
    ),
    "고쳐야 하는 오류": (
        lambda: stopped(M02=fails(FatalError(SECRET))),
        "FAILED",
        {"멈춘 단계": "M02", "이유": "원인을 고쳐야 이어서 할 수 있어요"},
    ),
    "예약": (
        lambda: stopped(answers=1, V01=gives(publication="PENDING")),
        "SCHEDULED",
        {"예약": "12월 25일 (금) 09:00"},
    ),
    "게시": (lambda: stopped(answers=1), "PUBLISHED", {}),
    "링크 없는 게시": (
        lambda: stopped(answers=1, V01=gives(publication="PUBLISHED")),
        "PUBLISHED",
        {"릴스": "링크 확인 필요"},
    ),
    "게시 확인 중 오류": (
        lambda: stopped(answers=1, V01=fails(FatalError(SECRET))),
        "FAILED",
        {
            "멈춘 단계": "V01",
            "이유": "원인을 고쳐야 이어서 할 수 있어요",
            "주의": "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요",
        },
    ),
    "예약을 모른 채 복구 중 오류": (
        lambda: stopped(answers=1, B01=fails(UNKNOWN), X01=fails(RetryableError(SECRET))),
        "FAILED",
        {
            "멈춘 단계": "X01",
            "이유": "잠시 안 된 거라 이어서 실행하면 돼요",
            "주의": "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요",
        },
    ),
    "게시 실패를 확인하던 중 결과 모름": (
        lambda: stopped(answers=1, V01=gives(publication="FAILED"), X01=fails(UNKNOWN)),
        "FAILED",
        {
            "멈춘 단계": "X01",
            "이유": "결과를 사람이 확인해야 해요",
            "주의": "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요",
        },
    ),
    "예약하다 뜻밖의 오류": (
        lambda: stopped(answers=1, B01=fails(KeyError(SECRET))),
        "FAILED",
        {
            "멈춘 단계": "B01",
            "이유": "원인을 고쳐야 이어서 할 수 있어요",
            "주의": "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요",
        },
    ),
    "예약 거절": (
        lambda: stopped(answers=1, B01=fails(FatalError(SECRET))),
        "FAILED",
        {"멈춘 단계": "B01", "이유": "원인을 고쳐야 이어서 할 수 있어요"},
    ),
    "게시 뒤 노션 기록 실패": (
        lambda: stopped(answers=1, F01=fails(RetryableError(SECRET))),
        "RECORD_FAILED",
        {"이유": "잠시 안 된 거라 이어서 실행하면 돼요"},
    ),
    "Drive 결과 모름": (
        lambda: stopped(answers=1, S01=fails(UNKNOWN)),
        "CHECK_RESULT",
        {"확인할 것": "Drive에 영상이 저장됐는지"},
    ),
    "노션 결과 모름": (
        lambda: stopped(answers=1, S02=fails(UNKNOWN)),
        "CHECK_RESULT",
        {"확인할 것": "노션에 발행 카드가 만들어졌는지"},
    ),
    "정리 결과 모름": (
        lambda: stopped(
            answers=1, V01=gives(publication="FAILED"), X01=NOT_POSTED, C01=fails(UNKNOWN)
        ),
        "CHECK_RESULT",
        {"확인할 것": "이번에 만든 파일이 지워졌는지"},
    ),
    "게시 기록 모름": (
        lambda: stopped(answers=1, F01=fails(UNKNOWN)),
        "CHECK_RECORD",
        {},
    ),
    "예약 결과 모름": (lambda: stopped(answers=1, B01=fails(UNKNOWN)), "CHECK_POST", {}),
    "게시 결과 모름": (lambda: stopped(answers=1, V01=fails(UNKNOWN)), "CHECK_POST", {}),
    "게시 취소": (
        lambda: stopped(answers=1, V01=gives(publication="CANCELLED")),
        "PUBLISH_CANCELLED",
        {},
    ),
    "게시 실패": (
        lambda: stopped(answers=1, V01=gives(publication="FAILED")),
        "PUBLISH_FAILED",
        {},
    ),
}


@pytest.mark.parametrize(("make", "alert", "details"), CASES.values(), ids=CASES)
def test_each_stop_has_its_notice(
    make: Callable[[], Any], alert: str, details: dict[str, str]
) -> None:
    found = notice(make())
    assert found and (found.alert.name, found.details) == (alert, details)
    assert SECRET not in repr(found) and "://" not in repr(found)


def test_discarded_run_is_not_announced() -> None:
    run = stopped((90, 90, 50))
    run.resume(run.answer(decision="discard"))
    assert run.status == "DISCARDED"
    assert notice(run) is None


def test_same_question_has_the_same_key_but_a_new_question_does_not() -> None:
    run = stopped()
    asked = notice(run)
    run.resume(run.answer(decision="없는 답"))
    assert run.waiting["error"]
    assert notice(run) == asked
    run.resume(run.answer(decision="redo_video", feedback=SECRET))
    again = notice(run)
    assert asked and again and again.alert == asked.alert and again.key != asked.key


def test_asking_again_after_an_answer_is_a_new_question() -> None:
    """고른 뒤 재평가가 들어와 또 물으면 다시 알린다."""
    found = one_by_one(("a@1", 90), ("a@1", 99), ("b@1", 99))
    run = stopped((95, 84, 59), reevaluated=found)
    first = notice(run)
    run.resume(run.answer(decision="select", selected_id="b@1"))
    second = notice(run)
    assert first and second and first.alert == second.alert and first.key != second.key
    assert second.details == {"이유": "평가 횟수를 넘은 재평가가 들어왔어요"}


REEL = "https://www.instagram.com/reel/Ab_12-c/"


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"production": "BLOCK"},
        {"til_adoption": "REJECTED"},
        {"til_adoption": None},
        {"til_adoption": "ADOPTED"},
        {"approval_digest": ""},
        {"buffer_post_id": ""},
        {"publication": "UNKNOWN"},
        {"publication": "CANCELLED"},
        {"publication": "PENDING"},
        {"permalink": REEL + "?token=secret"},
        {"permalink": REEL + "#private"},
        {"permalink": "https://instagram.com.evil.invalid/reel/a"},
        {"permalink": "https://user@instagram.com/reel/a"},
        {"permalink": "https://instagram.com:443/reel/a"},
        {"permalink": REEL + "> <https://example.org"},
    ],
)
def test_unverified_reel_is_hidden(changes: dict[str, str | None]) -> None:
    from unittest.mock import Mock

    from common.notifications import notify

    run = stopped(answers=1, V01=gives(publication="PUBLISHED", permalink=REEL))
    snapshot = run.app.get_state(run.config)
    state = snapshot._replace(values={**snapshot.values, **changes})
    found = notice_for(state)
    assert found
    fake = Mock()
    notify(fake, "run-12", found.alert, found.details)
    fake.send.assert_called_once()
    message = fake.send.call_args.args[0]
    assert "://" not in message
    assert SECRET not in message


def test_record_failure_hides_published_reel() -> None:
    run = stopped(
        answers=1,
        V01=gives(publication="PUBLISHED", permalink=REEL),
        F01=fails(RetryableError(SECRET)),
    )
    found = notice(run)
    assert found and found.alert.name == "RECORD_FAILED"
    assert "이유" in found.details and REEL not in repr(found)


@pytest.mark.parametrize("public,allowed", [(True, False), (False, True), (True, True)])
def test_current_sharing(public: bool, allowed: bool) -> None:
    run = stopped(
        answers=1,
        V01=gives(
            publication="PUBLISHED",
            permalink=REEL,
            approval_digest="old",
            buffer_post_id="post",
            channel_id="channel",
        ),
    )
    snapshot = run.app.get_state(run.config)
    found = notice_for(
        snapshot, check_sharing=lambda post: SharingCheck(post, public, allowed, "영상 제목")
    )
    assert found
    assert found.delivery_details() == (
        {"제목": "영상 제목", "릴스": REEL} if public and allowed else {}
    )


@pytest.mark.parametrize("revoked", [True, False])
def test_published_reel_claimed_once(monkeypatch: pytest.MonkeyPatch, revoked: bool) -> None:
    from functools import partial
    from unittest.mock import Mock

    from adapters import run_records
    from reelforge import runs

    run = stopped(
        answers=1,
        V01=gives(
            publication="PUBLISHED",
            permalink=REEL,
            approval_digest="approved",
            buffer_post_id="post",
            channel_id="channel",
        ),
    )
    monkeypatch.setattr(run_records, "set_status", Mock())
    monkeypatch.setattr(runs, "_record_answers", Mock())
    monkeypatch.setattr(runs, "_record_review", Mock())
    claim = Mock(side_effect=[True, False])
    monkeypatch.setattr(run_records, "claim_notice", claim)
    fake = Mock()
    allowed = True
    deferred = []
    for _ in range(2):
        found = runs._stopped(
            run.app,
            run.config,
            "run-1",
            check_sharing=lambda post: SharingCheck(post, True, allowed, "영상 제목"),
        )
        if found:
            deferred.append(partial(runs._send_notice, fake, "run-1", found))
    allowed = not revoked
    for send in deferred:
        send()
    assert len(claim.call_args_list) == 2
    assert claim.call_args_list[0] == claim.call_args_list[1]
    fake.send.assert_called_once()
    assert fake.send.call_args.args[0].count(REEL) == int(allowed)
    assert ("영상 제목" in fake.send.call_args.args[0]) == allowed


@pytest.mark.parametrize("case", ["timeout", "old", "wrong_post", "invalid", "missing"])
def test_sharing_evidence_must_match(case: str) -> None:
    from dataclasses import replace

    from reelforge.notices import PublishedPost

    def check(post: PublishedPost) -> SharingCheck | None:
        if case == "timeout":
            raise TimeoutError
        if case == "missing":
            return None
        if case == "old":
            post = replace(post, approval_digest="previous")
        if case == "wrong_post":
            post = replace(post, buffer_post_id="other")
        return SharingCheck(post, True, True, "영상 제목")

    url = REEL + "?token=secret" if case == "invalid" else REEL
    run = stopped(
        answers=1,
        V01=gives(
            publication="PUBLISHED",
            permalink=url,
            approval_digest="current",
            buffer_post_id="post",
            channel_id="channel",
        ),
    )
    found = notice_for(run.app.get_state(run.config), check_sharing=check)
    assert found and found.alert.name == "PUBLISHED" and found.delivery_details() == {}


@pytest.mark.parametrize("title", ["a" * 101, "<@everyone>", "https://example.org"])
def test_unsafe_title_and_retry(title: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from common.notifications import notify
    from reelforge.notices import PublishedPost

    run = stopped(
        answers=1,
        V01=gives(
            publication="PUBLISHED",
            permalink=REEL,
            approval_digest="current",
            buffer_post_id="post",
            channel_id="channel",
        ),
    )
    allowed = True

    def check(post: PublishedPost) -> SharingCheck:
        return SharingCheck(post, True, allowed, title)

    found = notice_for(run.app.get_state(run.config), check_sharing=check)
    assert found and found.resolve

    def revoke(wait: float) -> None:
        nonlocal allowed
        allowed = False

    monkeypatch.setattr("common.notifications.time.sleep", revoke)
    fake = Mock()
    fake.send.side_effect = [RetryableError("retry"), None]
    notify(fake, "run-1", found.alert, found.resolve)
    first, second = fake.send.call_args_list
    assert REEL in first.args[0] and title not in first.args[0]
    assert REEL not in second.args[0] and title not in second.args[0]

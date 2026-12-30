"""그래프가 멈춘 뒤 어떤 알림을 보낼지 정한다. 규칙은 docs/slack.md의 "그래프가 멈췄을 때"에 있다.

게시 완료 상세는 전송 시점에 공유가 확인된 경우에만 넣는다.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from langgraph.types import PregelTask, StateSnapshot

from common.notifications import Alert

from .graph import run_status

REASONS = {
    "EDIT_ON_HOLD": "고친 콘티를 평가할 자료가 부족해요",
    "OVER_LIMIT": "평가 횟수를 넘은 재평가가 들어왔어요",
}
CHECKS = {
    "S01": "Drive에 영상이 저장됐는지",
    "S02": "노션에 발행 카드가 만들어졌는지",
    "C01": "이번에 만든 파일이 지워졌는지",
    "M03": "콘티 글이 화면에 넘쳐 고치거나 폐기할지",
}
ERRORS = {
    "RetryableError": "잠시 안 된 거라 이어서 실행하면 돼요",
    "ManualRequiredError": "결과를 사람이 확인해야 해요",
    "ScheduleExpired": "게시 시각이 지나 예약하지 않았어요. 새 시각으로 다시 예약해야 해요",
}


@dataclass(frozen=True)
class Notice:
    alert: Alert
    # 같은 실행에서 key가 같은 알림은 한 번만 보낸다
    key: str
    details: dict[str, str] = field(default_factory=dict)
    resolve: Callable[[], dict[str, str]] | None = field(default=None, repr=False, compare=False)

    def delivery_details(self) -> dict[str, str]:
        return self.resolve() if self.resolve else self.details


@dataclass(frozen=True)
class PublishedPost:
    run_id: str
    approval_digest: str
    buffer_post_id: str
    channel_id: str
    permalink: str


@dataclass(frozen=True)
class SharingCheck:
    post: PublishedPost
    public: bool
    sharing_allowed: bool
    slack_title: str | None = None


CheckSharing = Callable[[PublishedPost], SharingCheck | None]


def notice_for(
    snapshot: StateSnapshot, *, check_sharing: CheckSharing | None = None
) -> Notice | None:
    """멈춘 상태에 맞는 알림. 알릴 것이 없으면 None."""
    s = snapshot.values
    status = run_status(snapshot)
    waiting = snapshot.interrupts[0].value if snapshot.interrupts else {}
    # 잘못된 답으로 다시 물으면 답 수가 그대로라 key가 같다. 받아들인 답 뒤에 다시 물으면 달라진다.
    # 같은 단계에서 또 실패해도 체크포인트는 그대로라 key가 같다
    where = (
        f"{waiting['request_id']}:{len(s.get('answers', []))}"
        if "request_id" in waiting
        else snapshot.config["configurable"]["checkpoint_id"]
    )
    publication = s.get("publication")

    def notice(alert: Alert, **details: str) -> Notice:
        return Notice(alert, f"{alert.name}:{where}", details)

    if status == "PENDING_SELECT":
        if waiting["override"]:
            return notice(Alert.CHECK_STORYBOARD)
        reason = REASONS.get(waiting["reason"])
        return notice(Alert.SELECT_STORYBOARD, **({"이유": reason} if reason else {}))
    if status == "PENDING_APPROVAL":
        return notice(Alert.CHECK_VIDEO)
    if status == "SCHEDULED":
        # 게시를 다시 조회할 때마다 체크포인트가 바뀌어 처음 한 번만 보내려면 key가 고정이어야 한다
        if s.get("publish_asap"):
            requested = _korean_time(s.get("scheduled_at") or s["publish_at"])
            return Notice(Alert.REQUESTED, "SCHEDULED", {"게시 요청": requested})
        return Notice(Alert.SCHEDULED, "SCHEDULED", {"예약": _korean_time(s["publish_at"])})
    if status == "PUBLISHED":
        # 지연 발송 중 철회될 수 있으므로 원장에는 키만 쓰고 발송할 때 조회한다.
        if check_sharing is None:
            return notice(Alert.PUBLISHED, **_reel(s))
        return Notice(
            Alert.PUBLISHED,
            f"PUBLISHED:{where}",
            _reel(s),
            lambda: _published_details(s, check_sharing),
        )
    if status == "HELD":
        if s.get("production") == "BLOCK":
            return notice(Alert.FAILED, 이유="제작 전 확인을 통과하지 못했어요")
        return notice(Alert.CHECK_TIL)
    # X01이 멈췄으면 publication이 FAILED여도 예약이 남았을 수 있어 오류부터 본다
    if task := next((task for task in snapshot.tasks if task.error), None):
        return _failed(task, s, where)
    if status in ("MANUAL_REQUIRED", "COMPENSATED"):
        if waiting:
            if waiting["node"] == "F01":
                return notice(Alert.CHECK_RECORD, **_reel(s))
            return notice(Alert.CHECK_RESULT, **{"확인할 것": CHECKS[waiting["node"]]})
        if publication == "UNKNOWN" or (s.get("approval_digest") and not publication):
            return notice(Alert.CHECK_POST)
        if publication == "CANCELLED":
            return notice(Alert.PUBLISH_CANCELLED)
        if publication == "FAILED":
            return notice(Alert.PUBLISH_FAILED)
    if status in ("MANUAL_REQUIRED", "FAILED"):
        return notice(Alert.FAILED)
    return None


def _failed(task: PregelTask, s: Mapping[str, Any], where: str) -> Notice:
    # DB에서 읽은 오류는 "종류('문구')" 모양의 문자열이다. 문구에는 무엇이 있을지 몰라 종류만 쓴다
    kind = str(task.error).partition("(")[0]
    if not kind.isidentifier():  # pydantic 오류처럼 종류 대신 넣은 값이 섞인 글로 시작한다
        kind = "Error"
    reason = ERRORS.get(kind, "원인을 고쳐야 이어서 할 수 있어요")
    alert, details = Alert.FAILED, {"멈춘 단계": task.name, "이유": reason}
    if task.name == "F01":  # 게시를 확인한 뒤에만 온다
        alert, details = Alert.RECORD_FAILED, {**_reel(s), "이유": reason}
    elif task.name in ("V01", "X01") or (
        # 예약하지 않은 것이 분명한 오류가 아니면 예약됐을 수 있다
        task.name == "B01" and kind not in ("RetryableError", "FatalError", "ScheduleExpired")
    ):
        details["주의"] = "Buffer 예약과 인스타그램을 확인하기 전에 다시 올리지 마세요"
    # 같은 단계라도 다른 이유로 멈췄으면 다시 알린다
    return Notice(alert, f"{alert.name}:{where}:{kind}", details)


def _published_details(s: Mapping[str, Any], check: CheckSharing | None) -> dict[str, str]:
    fallback = _reel(s)
    if check is None or s.get("publication") != "PUBLISHED":
        return fallback
    fields = ("run_id", "approval_digest", "buffer_post_id", "channel_id", "permalink")
    if any(not isinstance(s.get(key), str) or not s[key].strip() for key in fields):
        return fallback
    post = PublishedPost(*(s[key] for key in fields))
    if not re.fullmatch(r"https://(?:www\.)?instagram\.com/reel/[A-Za-z0-9_-]+/?", post.permalink):
        return fallback
    try:
        result = check(post)
    except Exception:
        return fallback
    if not isinstance(result, SharingCheck) or result.post != post:
        return fallback
    if result.public is not True or result.sharing_allowed is not True:
        return fallback
    title = result.slack_title
    if (
        isinstance(title, str)
        and re.fullmatch(r"[가-힣A-Za-z0-9 ,!?()-]{1,100}", title)
        and title.strip()
    ):
        return {"제목": title, "릴스": post.permalink}
    return {"릴스": post.permalink}


def _reel(s: Mapping[str, Any]) -> dict[str, str]:
    """링크는 공유해도 되는지 알 수 없어 보내지 않는다. 받지 못했을 때만 확인하라고 알린다."""
    return {} if s.get("permalink") else {"릴스": "링크 확인 필요"}


def _korean_time(value: str) -> str:
    time = datetime.fromisoformat(value).astimezone(ZoneInfo("Asia/Seoul"))
    day = "월화수목금토일"[time.weekday()]
    return f"{time.month}월 {time.day}일 ({day}) {time:%H:%M}"

"""영상 게시 파일럿에서 Buffer의 채널 조회만 오프라인으로 제공한다."""

from typing import Any

import pytest

from adapters import buffer


@pytest.fixture(autouse=True)
def pilot_buffer_channel(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "pilot" not in request.fixturenames:
        return

    # 파일럿이 등록한 모의 전송 함수에 조회 응답만 추가한다.
    pilot = request.getfixturevalue("pilot")
    original = pilot.external.buffer_call
    monkeypatch.setenv("BUFFER_CHANNEL_ID", "pilot-channel")

    async def with_channel(
        client: Any, name: str, args: dict[str, Any], **options: Any
    ) -> dict[str, Any]:
        if name != "get_channel":
            answer: dict[str, Any] = await original(client, name, args, **options)
            return answer
        assert args == {"channelId": "pilot-channel"}
        return {
            "id": "pilot-channel",
            "organizationId": "pilot-organization",
            "service": "instagram",
            "type": "business",
            "isDisconnected": False,
            "isLocked": False,
        }

    monkeypatch.setattr(buffer, "call", with_channel)

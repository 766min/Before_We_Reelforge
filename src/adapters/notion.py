"""Notion MCP 연결. 로그인은 사람이 한 번 하고, 그 뒤에는 저장한 토큰을 갱신해 쓴다."""

import asyncio
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.auth import OAuth
from key_value.aio.stores.filetree import (
    FileTreeStore,
    FileTreeV1CollectionSanitizationStrategy,
    FileTreeV1KeySanitizationStrategy,
)

from common.config import optional, require
from common.exceptions import FatalError, ReelforgeError, RetryableError

DATA_SOURCES = (
    "NOTION_DOCUMENTS_DATA_SOURCE_ID",
    "NOTION_PERSONAS_DATA_SOURCE_ID",
    "NOTION_STORYBOARDS_DATA_SOURCE_ID",
    "NOTION_PUBLICATIONS_DATA_SOURCE_ID",
)


class _SavedLogin(OAuth):
    """저장한 로그인만 쓴다. 실행 중인 노드가 브라우저를 열고 기다리지 않게 한다."""

    async def redirect_handler(self, authorization_url: str) -> None:
        raise FatalError("Notion 로그인이 필요합니다. `python -m adapters.notion`을 실행하세요.")


def connect(login: bool = False) -> Client[Any]:
    url = optional("NOTION_MCP_URL", "https://mcp.notion.com/mcp")
    folder = Path(optional("NOTION_TOKEN_DIR", "secrets/notion"))
    # 갱신 토큰이 들어 있어 본인만 열 수 있게 한다
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.chmod(0o700)
    auth = (OAuth if login else _SavedLogin)(
        client_name="ReelForge",
        token_storage=FileTreeStore(
            data_directory=folder,
            # 저장 키가 https://로 시작해서 파일 이름에 쓸 수 있게 바꾼다
            key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(folder),
            collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(folder),
        ),
        callback_port=8976,  # 처음 등록한 주소로만 돌아올 수 있어 포트를 고정한다
    )
    return Client(url, auth=auth)


async def check(login: bool = False) -> None:
    """네 DB를 모두 읽을 수 있는지 본다. 읽기만 한다."""
    ids = {name: require(name) for name in DATA_SOURCES}
    client = connect(login)
    try:
        async with asyncio.timeout(300 if login else 60), client:
            for name, source_id in ids.items():
                result = await client.call_tool(
                    "notion-fetch", {"id": f"collection://{source_id}"}, raise_on_error=False
                )
                if result.is_error:
                    raise FatalError(f"{name}를 읽지 못했습니다. ID와 공유 권한을 확인하세요.")
    except ReelforgeError:
        raise
    except Exception as error:
        # 원래 문구에 토큰이 섞일 수 있어 종류만 남긴다
        raise RetryableError(f"Notion MCP 호출 실패: {type(error).__name__}") from None


def main() -> None:
    try:
        asyncio.run(check(login=True))
    except ReelforgeError as error:
        raise SystemExit(str(error)) from None
    print(f"Notion 연결 확인: DB {len(DATA_SOURCES)}개 조회")


if __name__ == "__main__":
    main()

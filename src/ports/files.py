"""파일 저장소에 바라는 것: 승인된 내용 그대로 읽고, 영상을 한 번만 저장한다."""

from pathlib import Path
from typing import Literal, Protocol

Sharing = Literal["ALLOWED", "FORBIDDEN", "UNKNOWN"]


class FileStore(Protocol):
    def read_til(self, file_id: str, sha256: str, sharing: Sharing) -> str:
        """외부 AI에 넘길 TIL을 읽는다. 공유가 허용되지 않았거나 내용이 바뀌었으면 실패한다."""
        ...

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        """영상을 저장하고 파일 ID를 돌려준다. 같은 영상이 이미 있으면 그 ID를 돌려준다."""
        ...

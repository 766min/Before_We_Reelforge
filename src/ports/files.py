"""파일 저장소에 바라는 것: 승인된 내용 그대로 읽고, 문서와 영상을 한 번만 저장하고 옮긴다."""

from pathlib import Path
from typing import Literal, Protocol

Sharing = Literal["ALLOWED", "FORBIDDEN", "UNKNOWN"]
DocumentKind = Literal["text/markdown", "application/json"]
VideoFolder = Literal["approved", "rejected"]


class FileStore(Protocol):
    def read_til(self, file_id: str, sha256: str, sharing: Sharing) -> str:
        """외부 AI에 넘길 TIL을 읽는다. 공유가 허용되지 않았거나 내용이 바뀌었으면 실패한다."""
        ...

    def new_file_id(self) -> str:
        """save_document에 쓸 파일 ID를 미리 받는다. 저장하기 전에 기록해 둔다."""
        ...

    def save_document(
        self,
        content: bytes,
        sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        """문서를 file_id로 저장하고 내용을 확인한다. 같은 인자로 다시 불러도 파일은 하나다.

        RetryableError면 같은 file_id로 다시 부른다. 새 ID를 받으면 파일이 두 개 생길 수 있다.
        ManualRequiredError면 저장됐을 수 있어 사람이 확인한 뒤 같은 file_id로 다시 부른다.
        FatalError는 이번 호출의 내용이 저장되지 않았다는 뜻이다. 앞서 RetryableError가 났다면
        그때 저장됐을 수 있다.
        """
        ...

    def check_document(
        self, sha256: str, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> None:
        """저장이 끝난 문서가 그대로 있는지 읽어서만 확인한다.

        ManualRequiredError면 없거나, 휴지통에 있거나, 위치나 이름, 내용이 다르다.
        RetryableError와 FatalError는 확인하지 못했다는 뜻이라 문서의 상태를 알 수 없다.
        """
        ...

    def read_document(
        self, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> bytes:
        """저장이 끝난 문서를 file_id로 읽는다. 내용이 맞는지는 부르는 쪽이 확인한다.

        오류의 뜻은 check_document와 같다.
        """
        ...

    def save_video(self, video: Path, sha256: str, run_id: str, version: int) -> str:
        """영상을 저장하고 파일 ID를 돌려준다. 같은 영상이 이미 있으면 그 ID를 돌려준다."""
        ...

    def move_video(
        self, file_id: str, sha256: str, run_id: str, version: int, folder: VideoFolder
    ) -> None:
        """저장한 영상을 예약하면 approved로, 폐기하면 rejected로 옮긴다. 파일 ID는 그대로다.

        이미 옮겼으면 아무것도 하지 않는다. RetryableError면 옮겼을 수도 있지만, 상태를 먼저
        확인하므로 이동만 다시 부른다. ManualRequiredError도 옮겼을 수 있어 사람이 확인한 뒤
        같은 인자로 다시 부른다. FatalError는 이번 호출이 영상을 옮기지 않았다는 뜻이다.
        앞서 다른 오류가 났다면 그때 옮겼을 수 있다.
        확인과 변경은 한 번에 되지 않는다. 부르는 쪽이 같은 영상의 작업을 하나만 실행한다.
        """
        ...

    def trash_video(self, file_id: str, sha256: str, run_id: str, version: int) -> None:
        """rejected에 있는 영상만 휴지통으로 보낸다. 이미 휴지통에 있으면 아무것도 하지 않는다.

        보관 기간이 지났는지는 부르는 쪽이 확인한다. 오류의 뜻과 동시 실행 조건은
        move_video와 같다.
        """
        ...

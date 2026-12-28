"""P01과 P02에 넘길 원문을 업로드 기록과 Drive에서 새로 읽는다. 저장하는 것은 없다."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from adapters import uploads, users
from adapters.uploads import Source
from common.exceptions import FatalError, ManualRequiredError
from ports.files import FileStore

from .contracts.adoption import AdoptionSource
from .contracts.documents import SourceRef
from .refine_node import RawSource, RawTopic
from .state import State

# State의 source_refs 값. 예: upload/S01@r1
REF = re.compile(r"([^/@\s]+)/(S[0-9]{2,})@(r[1-9][0-9]*)")
# 닉네임 자리에 이메일이 섞여 정제본이나 외부로 나가지 않게 막는다
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[^\s@]+")


def _safe_contributor(value: str) -> str:
    cleaned = " ".join(value.split())
    if not cleaned or not cleaned.isprintable() or _EMAIL.search(cleaned):
        raise ManualRequiredError("작성자 이름에 쓸 수 없는 값이 있습니다.")
    return cleaned


def contributor_name(user_id: str) -> str:
    """올린 사람의 user_id로 정제본에 적을 별명을 찾는다. 이메일은 읽지도 돌려주지도 않는다."""
    name = users.name_of(user_id)
    if name is None:
        raise ManualRequiredError("원문 작성자의 이름이 등록되지 않았습니다.")
    return _safe_contributor(name)


@dataclass(frozen=True)
class LoadTopic:
    """RefineNode의 load. 부를 때마다 최신 공유 결정과 본문을 읽는다.

    category: topic_id의 대주제.
    contributor: 올린 사람의 user_id로 정제본에 적을 이름을 찾는다. 기본값은 contributor_name으로
        users.name만 읽는다. 이메일을 돌려주지 않는다.
    """

    files: FileStore
    category: Callable[[str], str]
    contributor: Callable[[str], str] = contributor_name

    def __call__(self, s: State) -> RawTopic:
        requested = s["source_refs"]
        sources = [_shareable(ref) for ref in requested]  # 하나라도 안 되면 본문을 읽지 않는다
        names = [_safe_contributor(self.contributor(source.uploaded_by)) for source in sources]
        topic = RawTopic(
            category=self.category(s["topic_id"]),
            sources=tuple(map(self._read, requested, sources, names)),
        )
        # 본문을 읽는 사이에 공유가 금지됐을 수 있다. 이 뒤에 바로 외부 AI로 보낸다
        if [_shareable(ref) for ref in requested] != sources:
            raise ManualRequiredError("원문을 읽는 사이에 업로드 기록이 바뀌었습니다.")
        return topic

    def _read(self, requested: str, source: Source, contributor: str) -> RawSource:
        assert source.drive_file_id  # _shareable이 확인했다
        return RawSource(
            requested=requested,
            ref=SourceRef(
                source_namespace=source.source_namespace,
                source_id=source.source_id,
                revision=source.revision,
                location="전체",
            ),
            source=AdoptionSource(
                upload_id=source.upload_id, file_number=source.file_number, sha256=source.sha256
            ),
            sharing=source.sharing,
            contributor=contributor,
            learned="미기재",  # 업로드 기록에 학습일이 없다
            body=self.files.read_til(source.drive_file_id, source.sha256, source.sharing),
        )


def _shareable(requested: str) -> Source:
    """지금 외부 AI에 보내도 되고 Drive에 저장된 원문."""
    found = REF.fullmatch(requested)
    if not found:
        raise FatalError("원문 참조의 형식을 확인하세요.")
    source = uploads.find(*found.groups())
    if source is None:
        raise ManualRequiredError(f"등록하지 않은 원문입니다: {requested}")
    if source.sharing != "ALLOWED":
        raise ManualRequiredError(f"공유가 허용되지 않은 원문입니다: {requested}")
    if source.status != "SAVED" or not source.drive_file_id:
        raise ManualRequiredError(f"Drive에 저장하지 못한 원문입니다: {requested}")
    return source

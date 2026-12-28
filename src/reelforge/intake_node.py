"""A01. 실행 입력과 업로드 기록을 확인해 P01로 넘길지 건너뛸지 정한다.

Drive 본문은 읽지 않고 AI도 부르지 않는다.
"""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from hashlib import sha256

from adapters import documents, uploads
from adapters.uploads import Source
from common.exceptions import FatalError, ManualRequiredError

from . import raw_topic
from .graph import Update
from .preflight import _same_uploader
from .state import State

RUN_ID = re.compile(r"[a-z0-9_-]+")
DEDUP_KEY = re.compile(r"\S+")


def _not_duplicate(s: State) -> bool:
    return False


def _parse_refs(source_refs: Sequence[str]) -> list[tuple[str, str, str]]:
    parsed: list[tuple[str, str, str]] = []
    for ref in source_refs:
        found = raw_topic.REF.fullmatch(ref)
        if not found:
            raise FatalError("원문 참조의 형식을 확인하세요.")
        parsed.append((found.group(1), found.group(2), found.group(3)))
    if len(set(source_refs)) != len(source_refs):
        raise ManualRequiredError("같은 원문을 두 번 요청했습니다.")
    if len({ns for ns, _, _ in parsed}) != 1:
        raise ManualRequiredError("등록 범위가 다른 원문은 함께 정제할 수 없습니다.")
    return parsed


def make_dedup_key(topic_id: str, source_refs: Sequence[str], config_rev: str) -> str:
    """실행 중복을 가릴 결정적 SHA-256 hex digest를 계산한다.

    source_refs 순서와 무관하게 같은 주제·원문 집합·설정 버전이면 같은 키를 만든다.

    Raises:
        FatalError: topic_id 형식 오류, 빈/공백 config_rev, 빈 source_refs,
            원문 참조 형식 오류.
        ManualRequiredError: 중복된 원문 참조, 서로 다른 source_namespace 혼용.
    """
    if not re.fullmatch(documents.TOPIC_ID, topic_id):
        raise FatalError("주제 ID의 형식을 확인하세요.")
    if not config_rev.strip():
        raise FatalError("설정 버전을 확인하세요.")
    if not source_refs:
        raise FatalError("원문 참조가 비어 있습니다.")
    _parse_refs(source_refs)
    payload = json.dumps(
        {
            "config_rev": config_rev,
            "source_refs": sorted(source_refs),
            "topic_id": topic_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    return sha256(payload).hexdigest()


@dataclass(frozen=True)
class IntakeNode:
    """build_graph에 넣는 A01 (graph.Node).

    find_source: (source_namespace, source_id, revision)으로 최신 업로드 기록을 찾는다.
    is_duplicate: 같은 dedup_key를 다른 run_id가 먼저 차지했는지 확인한다. 기본값은 항상 False다.
        연결할 때는 조회와 등록을 한 번에 해야 한다. 같은 run_id의 재개는 중복이 아니다.
    """

    find_source: Callable[[str, str, str], Source | None] = uploads.find
    is_duplicate: Callable[[State], bool] = _not_duplicate

    def __call__(self, s: State) -> Update:
        if not RUN_ID.fullmatch(s["run_id"]):
            raise FatalError("실행 ID의 형식을 확인하세요.")
        if not DEDUP_KEY.fullmatch(s["dedup_key"]):
            raise FatalError("중복 방지 키의 형식을 확인하세요.")
        if not s["config_rev"].strip():
            raise FatalError("설정 버전을 확인하세요.")
        if not re.fullmatch(documents.TOPIC_ID, s["topic_id"]):
            raise FatalError("주제 ID의 형식을 확인하세요.")

        requested = s["source_refs"]
        if not requested:
            return {
                "intake": "SKIP",
                "til_status": "SKIP",
                "til_reason": "처리할 원문이 없습니다.",
            }

        parsed = _parse_refs(requested)
        if s["dedup_key"] != make_dedup_key(s["topic_id"], requested, s["config_rev"]):
            raise FatalError("중복 방지 키가 실행 입력과 다릅니다.")
        if self.is_duplicate(s):
            return {
                "intake": "SKIP",
                "til_status": "SKIP",
                "til_reason": "이미 처리한 실행입니다.",
            }

        loaded: list[Source] = []
        for ref, key in zip(requested, parsed, strict=True):
            source = self.find_source(*key)
            if source is None:
                raise ManualRequiredError(f"등록하지 않은 원문입니다: {ref}")
            if (source.source_namespace, source.source_id, source.revision) != key:
                raise ManualRequiredError(f"요청과 다른 원문을 찾았습니다: {ref}")
            if source.deleted_at is not None:
                raise ManualRequiredError(f"삭제된 원문입니다: {ref}")
            if source.status != "SAVED" or not source.drive_file_id:
                raise ManualRequiredError(f"Drive에 저장하지 못한 원문입니다: {ref}")
            if source.sharing != "ALLOWED":
                raise ManualRequiredError(f"공유가 허용되지 않은 원문입니다: {ref}")
            # P01 직전 검사(preflight)와 같은 기준이다
            if source.sharing_decided_at is None or not _same_uploader(source):
                raise ManualRequiredError(
                    f"올린 사람이 공유를 허용한 기록이 없는 원문입니다: {ref}"
                )
            loaded.append(source)

        if len({(src.upload_id, src.file_number) for src in loaded}) != len(loaded):
            raise ManualRequiredError("같은 원문이 두 번 들어 있습니다.")

        return {"intake": "NEW"}

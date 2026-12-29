"""외부 AI 전송 및 정제본 저장 직전의 구체적 검사.

보관한 검사 결과를 재사용하지 않고 매 호출마다 원문 공유 결정, 저장 기록, 목적지,
허용 필드, 민감 정보 패턴을 새로 확인한다. 확인되지 않은 값은 모두 거절한다.
"""

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from adapters import documents, resources, uploads
from adapters.documents import Issued
from adapters.uploads import Source

from .contracts.adoption import AdoptionSource
from .contracts.documents import SourceRef, StoredTil
from .contracts.preflight import RefinementBatch, TransmissionCheck
from .evaluation.til import _restricted
from .original_comparison import Clearance, ComparisonCheck

_PAYLOAD_MARKER = "\n\n## 입력\n\n"
_SECRET_ENV_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_WEBHOOK_URL")

# 한글도 \w라서, 바로 붙은 한글 옆에서도 \b가 경계가 되도록 re.ASCII를 쓴다
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}", re.ASCII),
    # \s는 줄바꿈 없는 공백(U+00A0)도 잡아야 해서 \b에만 ASCII를 적용한다
    re.compile(r"(?i)(?a:\b)bearer\s+[A-Za-z0-9._~+/=\-]{8,}"),
    re.compile(r"access_token=[^&\s]+"),
    re.compile(r"""["'](?:\w*token|client_secret)["']\s*:\s*["'][^"']+"""),
    re.compile(r"://[^:/\s@]+:[^\s/]+@"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b", re.ASCII),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b", re.ASCII),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b", re.ASCII),
    re.compile(r"https://hooks\.slack\.com/services/\S+"),
    # 키가 -로 끝나면 뒤에 \b가 없다
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}(?:\b|(?<=-))", re.ASCII),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b", re.ASCII),
    re.compile(r"\b(?:secret_|ntn_)[A-Za-z0-9]{20,}\b", re.ASCII),
    re.compile(r"\blin_api_[A-Za-z0-9]{20,}\b", re.ASCII),
)

_PII_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b", re.ASCII),
    re.compile(r"(?:\+82[- ]?0?|\b0)1\d[- ]?\d{3,4}[- ]?\d{4}\b", re.ASCII),
    re.compile(r"\b\d{6}-[1-4]\d{6}\b", re.ASCII),
)

_INTERNAL_LINK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"https?://(?:www\.)?(?:notion\.so|app\.notion\.com|drive\.google\.com|docs\.google\.com|linear\.app)/\S+",
        re.IGNORECASE,
    ),
    re.compile(r"https?://[A-Za-z0-9-]+\.slack\.com/\S+", re.IGNORECASE),
    re.compile(
        r"https?://[A-Za-z0-9.-]+\.(?:internal|corp|intranet)(?::\d+)?(?:/\S*)?",
        re.IGNORECASE,
    ),
)

_ALL_BLOCK_PATTERNS: tuple[re.Pattern[str], ...] = (
    *_SECRET_PATTERNS,
    *_PII_PATTERNS,
    *_INTERNAL_LINK_PATTERNS,
)

# RefineNode.FIELDS / REVISE_FIELDS 는 단수 "original", 전송 JSON 키는 복수 "originals" 다.
_REFINE_PAYLOAD_FIELDS: dict[frozenset[str], tuple[str, ...]] = {
    frozenset({"topic_id", "category", "originals"}): ("topic_id", "category", "original"),
    frozenset({"topic_id", "category", "originals", "draft", "requests"}): (
        "topic_id",
        "category",
        "original",
        "draft",
        "requests",
    ),
    frozenset({"topic_id", "category", "question", "originals"}): (
        "topic_id",
        "category",
        "question",
        "original",
    ),
    frozenset({"topic_id", "category", "question", "originals", "draft", "requests"}): (
        "topic_id",
        "category",
        "question",
        "original",
        "draft",
        "requests",
    ),
}

_REVIEW_PAYLOAD_FIELDS: dict[frozenset[str], tuple[tuple[str, ...], tuple[str, ...]]] = {
    frozenset({"originals", "draft", "items"}): (("originals",), ("draft", "items")),
    frozenset({"topic_id", "category", "originals", "draft", "requests"}): (
        ("originals",),
        ("draft", "requests"),
    ),
    frozenset({"topic_id", "category", "question", "originals", "draft", "requests"}): (
        ("originals",),
        ("draft", "requests"),
    ),
    frozenset({"originals", "previous", "revised", "requests"}): (
        ("originals",),
        ("previous", "requests", "revised"),
    ),
}


def _contains_env_secret(text: str) -> bool:
    for key, value in os.environ.items():
        if key.endswith(_SECRET_ENV_SUFFIXES) and len(value) >= 8:
            # 저장할 글의 머리말 값은 JSON으로 적혀 따옴표와 역슬래시가 이스케이프된다
            if value in text or json.dumps(value, ensure_ascii=False)[1:-1] in text:
                return True
    return False


def _leaks(value: object) -> bool:
    """글이나 JSON 값 안의 모든 글에 민감 정보·공유 금지 표시가 하나라도 있는지 본다."""
    if isinstance(value, dict):
        return any(_leaks(item) for pair in value.items() for item in pair)
    if isinstance(value, list):
        return any(_leaks(item) for item in value)
    return isinstance(value, str) and (
        _restricted(value)
        or _contains_env_secret(value)
        or any(pattern.search(value) for pattern in _ALL_BLOCK_PATTERNS)
    )


def is_safe_text(text: str) -> bool:
    """외부 전송이나 저장 전에 민감 정보·공유 금지 표시가 없는지 확인한다."""
    return isinstance(text, str) and bool(text.strip()) and not _leaks(text)


def may_save(markdown: str) -> bool:
    """정제본 Markdown 전체를 Drive에 저장해도 되는지 확인한다."""
    return is_safe_text(markdown)


def _extract_payload(text: str) -> dict[str, object] | None:
    if not isinstance(text, str):
        return None
    parts = text.split(_PAYLOAD_MARKER)
    if len(parts) != 2:
        return None
    try:
        parsed: object = json.loads(parts[1])
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _originals_valid(payload: dict[str, object], expected_count: int) -> bool:
    originals = payload.get("originals")
    if not isinstance(originals, list) or len(originals) != expected_count:
        return False
    for item in originals:
        if not isinstance(item, dict) or set(item) != {"source", "lines"}:
            return False
        if type(item["source"]) is not int or not isinstance(item["lines"], list):
            return False
        if not all(isinstance(line, str) for line in item["lines"]):
            return False
    return True


def _same_uploader(source: Source) -> bool:
    decider = source.sharing_decided_by
    return bool(decider and decider.strip()) and decider == source.uploaded_by


def is_current_source(
    source: Source,
    topic_id: str | None,
    find_latest: Callable[[str], Source | None] | None,
) -> bool:
    """원문이 지금도 이 질문의 최신 판본인지. 질문에 연결하지 않은 예전 원문은 보지 않는다."""
    return source.topic_id is None or (
        (topic_id is None or source.topic_id == topic_id)
        and (find_latest is None or find_latest(source.source_id) == source)
    )


def _source_sharing_ok(
    ref: SourceRef,
    expected: AdoptionSource | None,
    find_source: Callable[[str, str, str], Source | None],
    allow_decider: Callable[[Source], bool],
    topic_id: str | None = None,
    find_latest: Callable[[str], Source | None] | None = None,
) -> bool:
    source = find_source(ref.source_namespace, ref.source_id, ref.revision)
    if source is None:
        return False
    if source.deleted_at is not None:
        return False
    if not is_current_source(source, topic_id, find_latest):
        return False
    if (source.source_namespace, source.source_id, source.revision) != (
        ref.source_namespace,
        ref.source_id,
        ref.revision,
    ):
        return False
    if source.status != "SAVED" or not source.drive_file_id or not source.drive_file_id.strip():
        return False
    if source.sharing != "ALLOWED":
        return False
    if source.sharing_decided_at is None:
        return False
    if not source.sharing_decided_by or not source.sharing_decided_by.strip():
        return False
    if not allow_decider(source):
        return False
    if expected is not None and (
        (source.upload_id, source.file_number, source.sha256)
        != (expected.upload_id, expected.file_number, expected.sha256)
    ):
        return False
    return True


def _draft_ok(
    draft: StoredTil,
    read_document: Callable[[str, int], Issued | None],
    read_resource: Callable[[str], resources.Record | None],
) -> bool:
    issued = read_document(draft.document_id, draft.version)
    if issued is None or issued.status != "STORED" or issued.drive_file_id != draft.drive_file_id:
        return False
    work = read_resource(
        resources.operation_key("drive", "til_normalized", draft.document_id, draft.version)
    )
    return (
        work is not None
        and work.status == "DONE"
        and work.external_id == draft.drive_file_id
        and work.content_hash == draft.sha256
    )


@dataclass(frozen=True)
class TilPreflight:
    """P01(MayRefine)·P02(MayReview)·저장 전 검사(may_save) 구현체."""

    destinations: frozenset[tuple[str, str]]
    find_source: Callable[[str, str, str], Source | None] = uploads.find
    read_document: Callable[[str, int], Issued | None] = documents.read
    read_resource: Callable[[str], resources.Record | None] = resources.read
    allow_decider: Callable[[Source], bool] = _same_uploader
    find_latest: Callable[[str], Source | None] | None = None

    def _latest_lookup(self) -> Callable[[str], Source | None] | None:
        if self.find_latest is not None:
            return self.find_latest
        return uploads.latest_for_source if self.find_source is uploads.find else None

    def refine(
        self,
        text: str,
        *,
        sources: tuple[SourceRef, ...],
        service: str,
        project: str,
    ) -> RefinementBatch:
        destination_ok = (service, project) in self.destinations
        payload = _extract_payload(text)
        allowed_fields: tuple[str, ...] = ()
        if payload is not None and _originals_valid(payload, len(sources)):
            allowed_fields = _REFINE_PAYLOAD_FIELDS.get(frozenset(payload), ())
        fields_ok = bool(allowed_fields)
        # JSON으로 바뀐 글에서는 따옴표 등이 이스케이프돼 놓치므로 풀어 낸 값도 본다
        redaction_ok = is_safe_text(text) and not _leaks(payload)
        checked_at = datetime.now(UTC).isoformat()
        checked_topic_id = payload.get("topic_id") if isinstance(payload, dict) else None
        latest_lookup = self._latest_lookup()
        checks = tuple(
            TransmissionCheck(
                source=ref,
                purpose="REFINE_TIL",
                service=service,
                project=project,
                checked_at=checked_at,
                allowed_fields=allowed_fields,
                sharing_ok=destination_ok
                and _source_sharing_ok(
                    ref,
                    None,
                    self.find_source,
                    self.allow_decider,
                    checked_topic_id if isinstance(checked_topic_id, str) else None,
                    latest_lookup,
                ),
                fields_ok=fields_ok,
                redaction_ok=redaction_ok,
            )
            for ref in sources
        )
        return RefinementBatch(
            sources=sources,
            service=service,
            project=project,
            checks=checks,
        )

    def review(
        self,
        text: str,
        *,
        evaluation_id: str,
        sources: tuple[tuple[SourceRef, AdoptionSource], ...],
        draft: StoredTil,
        service: str,
        project: str,
    ) -> Clearance:
        destination_ok = (service, project) in self.destinations
        payload = _extract_payload(text)
        orig_fields: tuple[str, ...] = ()
        draft_fields: tuple[str, ...] = ()
        if payload is not None and _originals_valid(payload, len(sources)):
            orig_fields, draft_fields = _REVIEW_PAYLOAD_FIELDS.get(frozenset(payload), ((), ()))
        fields_ok = bool(orig_fields and draft_fields)
        # JSON으로 바뀐 글에서는 따옴표 등이 이스케이프돼 놓치므로 풀어 낸 값도 본다
        redaction_ok = is_safe_text(text) and not _leaks(payload)
        checked_at = datetime.now(UTC).isoformat()
        checked_topic_id = payload.get("topic_id") if isinstance(payload, dict) else None
        latest_lookup = self._latest_lookup()
        orig_oks = [
            destination_ok
            and _source_sharing_ok(
                ref,
                adoption_source,
                self.find_source,
                self.allow_decider,
                checked_topic_id if isinstance(checked_topic_id, str) else None,
                latest_lookup,
            )
            for ref, adoption_source in sources
        ]
        orig_checks = tuple(
            ComparisonCheck(
                source=ref,
                purpose="REFINE_TIL",
                service=service,
                project=project,
                checked_at=checked_at,
                allowed_fields=orig_fields,
                sharing_ok=ok,
                fields_ok=fields_ok,
                redaction_ok=redaction_ok,
                comparison_id=evaluation_id,
                file=adoption_source,
            )
            for (ref, adoption_source), ok in zip(sources, orig_oks, strict=True)
        )
        all_originals_ok = bool(orig_oks) and all(orig_oks)
        draft_check = ComparisonCheck(
            target_id=draft.document_id,
            version=draft.version,
            purpose="EVALUATE_TIL",
            service=service,
            project=project,
            checked_at=checked_at,
            allowed_fields=draft_fields,
            sharing_ok=destination_ok
            and all_originals_ok
            and _draft_ok(draft, self.read_document, self.read_resource),
            fields_ok=fields_ok,
            redaction_ok=redaction_ok,
            comparison_id=evaluation_id,
            file=draft,
        )
        return Clearance(evaluation_id, (*orig_checks, draft_check))

    def may_save(self, markdown: str) -> bool:
        return is_safe_text(markdown)

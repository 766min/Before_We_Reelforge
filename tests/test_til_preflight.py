"""구체적 전송·저장 전 검사(TilPreflight, is_safe_text, may_save)와 P01/P02 연동 시험."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from test_refine_node import (  # type: ignore[import-not-found]
    BODY,
    World,
    raw,
    state,
    written,
)
from test_review_node import Review, judged  # type: ignore[import-not-found]

from adapters import documents, resources, til_evaluations
from adapters.documents import Issued
from adapters.til_evaluations import TilEvaluation
from adapters.uploads import Source
from common.exceptions import ManualRequiredError
from reelforge import preflight, refine_node, review_node
from reelforge.contracts.documents import DocumentRef, SourceRef, StoredTil
from reelforge.preflight import TilPreflight, is_safe_text, may_save
from reelforge.refine_node import MayRefine
from reelforge.review_node import MayReview

DEST = ("ai", "p")


def _make_source(
    ref: SourceRef | None = None,
    *,
    body: str = BODY,
    upload_id: str = "up-1",
    file_number: int = 1,
    status: str = "SAVED",
    drive_file_id: str | None = "drive-src-1",
    sharing: str = "ALLOWED",
    sharing_decided_at: datetime | None = None,
    uploaded_by: str = "user-a",
    sharing_decided_by: str | None = "user-a",
    decided_unset: bool = False,
    topic_id: str | None = None,
) -> Source:
    target = ref or raw().ref
    decided_at = (
        None if decided_unset else (sharing_decided_at or datetime(2026, 12, 28, tzinfo=UTC))
    )
    return Source(
        source_namespace=target.source_namespace,
        source_id=target.source_id,
        revision=target.revision,
        upload_id=upload_id,
        file_number=file_number,
        sha256=sha256(body.encode()).hexdigest(),
        status=status,  # type: ignore[arg-type]
        drive_file_id=drive_file_id,
        sharing=sharing,  # type: ignore[arg-type]
        sharing_decided_at=decided_at,
        uploaded_by=uploaded_by,
        sharing_decided_by=sharing_decided_by,
        topic_id=topic_id,
    )


def _prompt(payload: dict[str, object]) -> str:
    return f"안내 문장\n\n## 입력\n\n{json.dumps(payload, ensure_ascii=False)}"


@dataclass
class FakeLedger:
    """Postgres 없이 P01·P02 전체 흐름을 돌리는 메모리 원장."""

    drive: dict[str, dict[str, Any]]
    docs: dict[tuple[str, int], Issued] = field(default_factory=dict)
    doc_requests: dict[str, tuple[str, int]] = field(default_factory=dict)
    next_version: dict[str, int] = field(default_factory=dict)
    topic_to_doc: dict[str, str] = field(default_factory=dict)
    work: dict[str, resources.Record] = field(default_factory=dict)
    evaluations: dict[str, TilEvaluation] = field(default_factory=dict)
    seq: int = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(documents, "issue", self.issue)
        monkeypatch.setattr(documents, "read", self.read_document)
        monkeypatch.setattr(documents, "mark_stored", self.mark_stored)
        monkeypatch.setattr(resources, "read", self.read_resource)
        monkeypatch.setattr(resources, "claim", self.claim)
        monkeypatch.setattr(resources, "done", self.done)
        monkeypatch.setattr(resources, "unknown", self.unknown)
        monkeypatch.setattr(refine_node, "save_document", self.save_document)
        monkeypatch.setattr(review_node, "connect", self._connect)
        monkeypatch.setattr(til_evaluations, "save", self.save_eval)
        monkeypatch.setattr(til_evaluations, "read", self.read_eval)
        monkeypatch.setattr(til_evaluations, "stored_between", self.stored_between)

    @contextmanager
    def _connect(self) -> Iterator[None]:
        yield None

    def issue(
        self,
        topic_id: str,
        category_code: str,
        content_sha256: str,
        operation_key: str,
        sources: tuple[tuple[str, int], ...] = (),
        draft_operation: str | None = None,
    ) -> Issued:
        topic_id = f"{topic_id}:{sorted(sources)}"
        if operation_key in self.doc_requests:
            return self.docs[self.doc_requests[operation_key]]
        doc_id = self.topic_to_doc.get(topic_id)
        if doc_id is None:
            self.seq += 1
            doc_id = f"TIL-{category_code}-{self.seq:03d}"
            self.topic_to_doc[topic_id] = doc_id
        version = self.next_version.get(doc_id, 0) + 1
        self.next_version[doc_id] = version
        issued = Issued(doc_id, version, "RESERVED", None, content_sha256)
        self.docs[(doc_id, version)] = issued
        self.doc_requests[operation_key] = (doc_id, version)
        return issued

    def read_document(self, document_id: str, version: int) -> Issued | None:
        return self.docs.get((document_id, version))

    def mark_stored(self, document_id: str, version: int, drive_file_id: str) -> None:
        current = self.docs[(document_id, version)]
        self.docs[(document_id, version)] = replace(
            current, status="STORED", drive_file_id=drive_file_id
        )

    def read_resource(self, key: str) -> resources.Record | None:
        return self.work.get(key)

    def claim(
        self,
        provider: resources.Provider,
        resource_type: str,
        target_id: str,
        version: int,
        *,
        content_hash: str,
        run_id: str | None = None,
        parent_id: str | None = None,
    ) -> resources.Claim:
        key = resources.operation_key(provider, resource_type, target_id, version)
        existing = self.work.get(key)
        assert existing is not None
        return resources.Claim(key, existing.status, existing.external_id, existing.url, "owner")

    def done(self, claim: resources.Claim, external_id: str, url: str | None = None) -> None:
        return None

    def unknown(self, claim: resources.Claim) -> None:
        current = self.work[claim.operation_key]
        self.work[claim.operation_key] = replace(current, status="UNKNOWN")

    def save_document(
        self,
        files: Any,
        content: bytes,
        *,
        kind: str,
        folder_id: str,
        name: str,
        resource_type: str,
        target_id: str,
        version: int,
        run_id: str,
    ) -> str:
        digest = sha256(content).hexdigest()
        file_id = str(files.new_file_id())
        files.save_document(
            content, digest, kind=kind, folder_id=folder_id, name=name, file_id=file_id
        )
        key = resources.operation_key("drive", resource_type, target_id, version)
        self.work[key] = resources.Record(key, "DONE", file_id, None, folder_id, digest, False)
        return file_id

    def save_eval(self, conn: Any, record: TilEvaluation) -> None:
        self.evaluations[record.evaluation_id] = record

    def read_eval(self, conn: Any, evaluation_id: str) -> TilEvaluation | None:
        return self.evaluations.get(evaluation_id)

    def stored_between(self, conn: Any, before: DocumentRef, after: DocumentRef) -> bool:
        return any(
            doc_id == after.document_id
            and before.version < version < after.version
            and issued.status == "STORED"
            for (doc_id, version), issued in self.docs.items()
        )


def _setup_pipeline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source_record: Source | None = None,
    destinations: frozenset[tuple[str, str]] = frozenset({DEST}),
    raw_body: str = BODY,
    draft_answer: dict[str, Any] | None = None,
    revised_answer: dict[str, Any] | None = None,
    judge_answer: Callable[[str], Any] = judged,
) -> tuple[World, Review, FakeLedger, dict[tuple[str, str, str], Source], TilPreflight]:
    src = raw(body=raw_body)
    record = source_record or _make_source(src.ref, body=raw_body)
    sources_db = {(record.source_namespace, record.source_id, record.revision): record}
    world = World(
        tmp_path / "drafts",
        sources=[src],
        answer=draft_answer if draft_answer is not None else written(),
        revised=revised_answer,
    )
    ledger = FakeLedger(world.drive)
    ledger.install(monkeypatch)
    guard = TilPreflight(
        destinations=destinations,
        find_source=lambda ns, sid, rev: sources_db.get((ns, sid, rev)),
        read_document=ledger.read_document,
        read_resource=ledger.read_resource,
    )
    world.check = guard.refine
    world.safe = guard.may_save
    review = Review(world, state(world, "run-1"), answer=judge_answer, check=guard.review)
    return world, review, ledger, sources_db, guard


# ---- 프로토콜 적합성 ----


def test_preflight_conforms_to_node_protocols() -> None:
    guard = TilPreflight(destinations=frozenset({DEST}))
    refine_fn: MayRefine = guard.refine
    review_fn: MayReview = guard.review
    save_fn: Callable[[str], bool] = guard.may_save
    assert callable(refine_fn) and callable(review_fn) and callable(save_fn)
    assert may_save is not None and is_safe_text is not None


# ---- is_safe_text / may_save ----


def test_clean_technical_markdown_is_allowed() -> None:
    clean = (
        "# TIL-DOC-001@1\n"
        "원문 S01@r1에서 react@18.2.0과 actions/checkout@v4.1을 비교했다.\n"
        "로컬 주소 http://localhost:8080, 컨테이너 172.17.0.2, 서비스 http://web:80은 정상이다.\n"
        "공식 문서는 https://docs.python.org/3/ 에서 확인했다.\n"
        "Notion 안내는 https://developers.notion.com/guides/mcp , https://www.notion.com/help 다.\n"
    )
    assert is_safe_text(clean) is True
    assert may_save(clean) is True


@pytest.mark.parametrize("bad", ["", "   ", "\n\t", None, 123])
def test_empty_or_non_string_text_is_blocked(bad: Any) -> None:
    assert is_safe_text(bad) is False
    assert may_save(bad) is False


@pytest.mark.parametrize(
    "sample",
    [
        "이 문서는 공유 금지 대상입니다.",
        "공유\n금지 표시가 있다.",
        "[FAKE_ONLY] 예시 문서",
        "담당자 alice.kim+til@company.co.kr 에게 문의",
        "연락처 010-1234-5678",
        "연락처01012345678",
        "국제번호 +82-10-1234-5678",
        "주민번호 900101-1234567",
        "-----BEGIN " + "PRIVATE KEY-----\nabc",
        "-----BEGIN RSA " + "PRIVATE KEY-----",
        "키 " + "sk-" + "test12345678",
        "헤더 " + "Bearer " + "eyJhbGci.OiJIUzI1",
        "https://api.example.com/cb?" + "access_token=" + "dummy_value",
        '{"api_token": "' + "dummy_value" + '"}',
        '{"client_secret": "' + "dummy_value" + '"}',
        "https://" + "alice" + ":" + "secretpw" + "@example.com/repo",
        "ghp_" + "a" * 36,
        "gho_" + "b" * 24,
        "ghu_" + "c" * 24,
        "ghs_" + "d" * 24,
        "ghr_" + "e" * 24,
        "github_pat_" + "a" * 22,
        "xoxb-" + "1234567890-abcdef",
        "https://hooks.slack.com/services/" + "T000/B000/XXXX",
        "AIza" + "A" * 35,
        "AKIA" + "0" * 16,
        "secret_" + "A" * 24,
        "ntn_" + "A" * 24,
        "lin_api_" + "A" * 24,
        "https://www.notion.so/team/page-123",
        "https://app.notion.com/p/" + "0" * 32,
        "https://drive.google.com/file/d/abc123/view",
        "https://docs.google.com/document/d/abc123/edit",
        "https://linear.app/team/issue/BEF-60",
        "https://myteam.slack.com/archives/C12345",
        "https://wiki.company.internal/docs",
        "http://portal.example.corp:8080/login",
        "https://git.dev.intranet/org/repo",
    ],
)
def test_sensitive_content_is_blocked(sample: str) -> None:
    assert is_safe_text(sample) is False
    assert may_save(sample) is False


@pytest.mark.parametrize("wrap", ["키는{}", "{}입니다", "키는{}입니다"])
@pytest.mark.parametrize(
    "sample",
    [
        "sk-" + "test12345678",
        "Bearer " + "eyJhbGci.OiJIUzI1",
        "Bearer\u00a0" + "eyJhbGci.OiJIUzI1",
        "ghp_" + "a" * 36,
        "github_pat_" + "a" * 22,
        "xoxb-" + "1234567890-abcdef",
        "AIza" + "A" * 35,
        "AIza" + "A" * 34 + "-",
        "AKIA" + "0" * 16,
        "secret_" + "A" * 24,
        "ntn_" + "A" * 24,
        "lin_api_" + "A" * 24,
        "foo@example.com",
        "010-1234-5678",
        "900101-1234567",
    ],
)
def test_sensitive_content_next_to_hangul_is_blocked(sample: str, wrap: str) -> None:
    assert is_safe_text(wrap.format(sample)) is False


@pytest.mark.parametrize(
    "text",
    [
        "버전 1234567 확인",
        "데코레이터 @app.get 사용",
        "데코레이터@app.get을 사용",
        "user@localhost",
        "접속은user@localhost입니다",
        "버전은react@18.2.0입니다",
        "이름은risk-management12입니다",
        "값은my_" + "sk-" + "test12345678",
        "값은AKIA" + "0" * 17 + "입니다",
    ],
)
def test_similar_text_next_to_hangul_is_allowed(text: str) -> None:
    assert is_safe_text(text) is True


@pytest.mark.parametrize(
    "env_name",
    [
        "TEST_API_KEY",
        "TEST_CLIENT_SECRET",
        "TEST_AUTH_TOKEN",
        "TEST_DB_PASSWORD",
        "TEST_WEBHOOK_URL",
    ],
)
def test_environment_secret_values_are_blocked(
    monkeypatch: pytest.MonkeyPatch, env_name: str
) -> None:
    val = "runtime-" + "val-" + "998877"
    monkeypatch.setenv(env_name, val)
    assert is_safe_text(f"설정에 {val} 값이 섞였다.") is False
    assert may_save(val) is False


def test_json_escaped_environment_secret_in_front_matter_is_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    val = 'fake"quoted' + "\\value-998877"
    monkeypatch.setenv("TEST_DB_PASSWORD", val)
    # 머리말 값은 JSON으로 적힌다 (refine_node.py)
    assert may_save(f"---\nkeywords: {json.dumps([val])}\n---\n본문") is False
    assert may_save(f"본문 {val}") is False


def test_short_env_secret_value_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHORT_TEST_TOKEN", "1234567")
    assert is_safe_text("버전 1234567 확인") is True


# ---- 단위 검사: payload / destination / source / draft ----


def test_refine_rejects_bad_payload_and_extra_fields() -> None:
    src = raw()
    rec = _make_source(src.ref)
    guard = TilPreflight(destinations=frozenset({DEST}), find_source=lambda *_: rec)

    bad_texts = [
        "구분자 없는 글",
        "a\n\n## 입력\n\nb\n\n## 입력\n\nc",
        _prompt({"topic_id": "t", "category": "docker", "originals": [], "extra": 1}),
        "안내\n\n## 입력\n\n{not-json",
        _prompt({"topic_id": "t", "category": "docker", "originals": []}),
        _prompt(
            {
                "topic_id": "t",
                "category": "docker",
                "originals": [{"source": 1, "lines": ["1: ok"], "smuggled": "x"}],
            }
        ),
        _prompt(
            {
                "topic_id": "t",
                "category": "docker",
                "originals": [{"source": True, "lines": ["1: ok"]}],
            }
        ),
    ]
    for text in bad_texts:
        batch = guard.refine(text, sources=(src.ref,), service=DEST[0], project=DEST[1])
        assert not batch.allowed
        assert batch.checks[0].fields_ok is False
        assert batch.checks[0].allowed_fields == ()


def test_leak_outside_payload_is_blocked() -> None:
    src = raw()
    guard = TilPreflight(destinations=frozenset({DEST}), find_source=lambda *_: None)
    originals = [{"source": 1, "lines": ["1: ok"]}]
    leak = "문의 alice@example.com "
    batch = guard.refine(
        leak + _prompt({"topic_id": "t", "category": "docker", "originals": originals}),
        sources=(src.ref,),
        service=DEST[0],
        project=DEST[1],
    )
    clearance = guard.review(
        leak + _prompt({"originals": originals, "draft": ["1: ok"], "items": ["ok"]}),
        evaluation_id="eval-1",
        sources=((src.ref, src.source),),
        draft=_stored_til(),
        service=DEST[0],
        project=DEST[1],
    )
    for check in (*batch.checks, *clearance.checks):
        assert check.fields_ok is True and check.redaction_ok is False


def test_empty_sources_never_passes() -> None:
    guard = TilPreflight(destinations=frozenset({DEST}))
    valid = _prompt({"topic_id": "t", "category": "docker", "originals": []})
    batch = guard.refine(valid, sources=(), service=DEST[0], project=DEST[1])
    assert not batch.allowed

    doc = _stored_til()
    clearance = guard.review(
        _prompt({"originals": [], "draft": [], "items": []}),
        evaluation_id="eval-1",
        sources=(),
        draft=doc,
        service=DEST[0],
        project=DEST[1],
    )
    assert clearance.checks[-1].sharing_ok is False


def _stored_til() -> StoredTil:
    return StoredTil(
        document_id="TIL-DOC-001",
        version=1,
        drive_file_id="drive-draft-1",
        sha256="a" * 64,
    )


def test_empty_destinations_blocks_all() -> None:
    src = raw()
    rec = _make_source(src.ref)
    guard = TilPreflight(destinations=frozenset(), find_source=lambda *_: rec)
    valid = _prompt(
        {
            "topic_id": "t",
            "category": "docker",
            "originals": [{"source": 1, "lines": ["1: ok"]}],
        }
    )
    batch = guard.refine(valid, sources=(src.ref,), service=DEST[0], project=DEST[1])
    assert not batch.allowed
    assert batch.checks[0].sharing_ok is False


def test_review_payload_extra_field_blocks() -> None:
    src = raw()
    rec = _make_source(src.ref)
    doc = _stored_til()
    guard = TilPreflight(
        destinations=frozenset({DEST}),
        find_source=lambda *_: rec,
        read_document=lambda *_: Issued("TIL-DOC-001", 1, "STORED", "drive-draft-1", "b" * 64),
        read_resource=lambda *_: resources.Record(
            "drive:til_normalized:TIL-DOC-001:v1",
            "DONE",
            "drive-draft-1",
            None,
            "folder",
            "a" * 64,
            False,
        ),
    )
    text = _prompt(
        {
            "originals": [{"source": 1, "lines": ["1: ok"]}],
            "draft": ["1: line"],
            "items": ["answer"],
            "unexpected": True,
        }
    )
    clearance = guard.review(
        text,
        evaluation_id="eval-1",
        sources=((src.ref, src.source),),
        draft=doc,
        service=DEST[0],
        project=DEST[1],
    )
    assert all(c.fields_ok is False and not c.allowed for c in clearance.checks)


# ---- 실제 RefineNode / ReviewNode 통합 시험 (Postgres 없음) ----


def test_real_refine_and_review_rewrite_and_compare_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revised = written(
        answer="이름을 붙인 볼륨의 파일은 남는다.",
        facts=written()["facts"][1:],
    )

    def judge_answer(prompt: str) -> Any:
        if "처럼 사라진다" in prompt:
            return judged(prompt, f1={"support": "UNSUPPORTED"})
        return judged(prompt)

    world, review, ledger, _, _ = _setup_pipeline(
        tmp_path,
        monkeypatch,
        revised_answer=revised,
        judge_answer=judge_answer,
    )
    p01_out = world.node(state(world, "run-1"))
    assert p01_out["draft_ref"] == "TIL-DOC-001@1"
    assert len(world.asked) == 1 and len(world.drive) == 1 and len(world.inspected) == 1

    review.s.update(p01_out)
    p02_out = review.node(review.s)
    assert p02_out["til_status"] == "READY"
    assert p02_out["normalized_ref"] == "TIL-DOC-001@2"
    assert len(world.asked) == 2  # 최초 작성 + P02 요청 재작성
    assert len(review.asked) == 3  # 1판 판정 + 2판 판정 + 비교
    assert len(world.drive) == 2 and len(world.inspected) == 2
    assert len(ledger.evaluations) == 2


def test_cross_user_allowed_escalation_blocks_both_refine_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = raw()
    # P01 차단 확인
    escalated = _make_source(src.ref, uploaded_by="user-a", sharing_decided_by="user-b")
    world, _, _, _, _ = _setup_pipeline(tmp_path / "p01", monkeypatch, source_record=escalated)
    with pytest.raises(ManualRequiredError):
        world.node(state(world, "run-1"))
    assert not world.asked and not world.drive

    # P01은 정상 통과시키고, P02 직전에 다른 사용자의 결정으로 바뀐 상황을 검증
    world2, review2, _, sources_db, _ = _setup_pipeline(tmp_path / "p02", monkeypatch)
    review2.s.update(world2.node(state(world2, "run-1")))
    key = (src.ref.source_namespace, src.ref.source_id, src.ref.revision)
    sources_db[key] = _make_source(src.ref, uploaded_by="user-a", sharing_decided_by="user-b")
    with pytest.raises(ManualRequiredError):
        review2.node(review2.s)
    assert not review2.asked


@pytest.mark.parametrize(
    "source_kwargs",
    [
        {"sharing": "FORBIDDEN"},
        {"sharing": "UNKNOWN", "sharing_decided_by": None, "decided_unset": True},
        {"decided_unset": True},
        {"sharing_decided_by": None},
        {"status": "PENDING"},
        {"drive_file_id": None},
    ],
)
def test_invalid_source_records_block_refine_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_kwargs: dict[str, Any]
) -> None:
    src = raw()
    bad_record = _make_source(src.ref, **source_kwargs)
    world, _, _, _, _ = _setup_pipeline(tmp_path / "p01", monkeypatch, source_record=bad_record)
    with pytest.raises(ManualRequiredError):
        world.node(state(world, "run-1"))
    assert not world.asked and not world.drive

    world2, review2, _, sources_db, _ = _setup_pipeline(tmp_path / "p02", monkeypatch)
    review2.s.update(world2.node(state(world2, "run-1")))
    sources_db[(src.ref.source_namespace, src.ref.source_id, src.ref.revision)] = bad_record
    with pytest.raises(ManualRequiredError):
        review2.node(review2.s)
    assert not review2.asked


@pytest.mark.parametrize(
    "source_kwargs",
    [
        {"upload_id": "other-upload"},
        {"file_number": 99},
        {"body": "다른 원문 내용\n"},
    ],
)
def test_mismatched_adoption_source_blocks_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source_kwargs: dict[str, Any]
) -> None:
    src = raw()
    bad_record = _make_source(src.ref, **source_kwargs)
    world, review, _, sources_db, _ = _setup_pipeline(tmp_path, monkeypatch)
    review.s.update(world.node(state(world, "run-1")))
    sources_db[(src.ref.source_namespace, src.ref.source_id, src.ref.revision)] = bad_record
    with pytest.raises(ManualRequiredError):
        review.node(review.s)
    assert not review.asked


def test_unregistered_source_blocks_refine_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, _, _, sources_db, _ = _setup_pipeline(tmp_path / "p01", monkeypatch)
    sources_db.clear()
    with pytest.raises(ManualRequiredError):
        world.node(state(world, "run-1"))
    assert not world.asked and not world.drive

    world2, review2, _, sources_db2, _ = _setup_pipeline(tmp_path / "p02", monkeypatch)
    review2.s.update(world2.node(state(world2, "run-1")))
    sources_db2.clear()
    with pytest.raises(ManualRequiredError):
        review2.node(review2.s)
    assert not review2.asked


def test_unapproved_destination_blocks_refine_and_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = frozenset({("other", "p")})
    world, _, _, _, _ = _setup_pipeline(tmp_path / "p01", monkeypatch, destinations=other)
    with pytest.raises(ManualRequiredError):
        world.node(state(world, "run-1"))
    assert not world.asked and not world.drive

    world2, review2, _, _, guard2 = _setup_pipeline(tmp_path / "p02", monkeypatch)
    review2.s.update(world2.node(state(world2, "run-1")))
    review2.check = replace(guard2, destinations=other).review
    with pytest.raises(ManualRequiredError):
        review2.node(review2.s)
    assert not review2.asked


@pytest.mark.parametrize(
    "leak",
    [
        "연락처 alice@example.com",
        "토큰 " + "ghp_" + "a" * 36,
        "링크 https://www.notion.so/team/internal",
        "카드 https://app.notion.com/p/" + "0" * 32,
        '설정 {"api_token": "' + "dummy_value" + '"}',  # JSON에 넣으면 따옴표가 이스케이프된다
    ],
)
def test_sensitive_text_in_payload_blocks_before_llm_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leak: str
) -> None:
    dirty_body = f"{BODY}{leak}\n"
    world, _, _, _, _ = _setup_pipeline(tmp_path, monkeypatch, raw_body=dirty_body)
    with pytest.raises(ManualRequiredError):
        world.node(state(world, "run-1"))
    assert not world.asked and not world.drive


@pytest.mark.parametrize("sent", range(5))  # 작성, 1판 판정, 재작성, 2판 판정, 비교
def test_json_escaped_environment_secret_blocks_every_llm_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: int
) -> None:
    val = 'fake"quoted' + "\\value-998877"

    def judge_answer(prompt: str) -> Any:
        if "처럼 사라진다" in prompt:
            return judged(prompt, f1={"support": "UNSUPPORTED"})
        return judged(prompt)

    world, review, _, _, _ = _setup_pipeline(
        tmp_path,
        monkeypatch,
        raw_body=f"{BODY}{val}\n",
        revised_answer=written(facts=written()["facts"][1:]),
        judge_answer=judge_answer,
    )

    def leak_after_sent() -> None:
        if len(world.asked) + len(review.asked) == sent:
            monkeypatch.setenv("TEST_DB_PASSWORD", val)

    world.after_ask = review.after_ask = leak_after_sent
    leak_after_sent()
    with pytest.raises(ManualRequiredError):
        review.s.update(world.node(state(world, "run-1")))
        review.node(review.s)
    assert len(world.asked) + len(review.asked) == sent


@pytest.mark.parametrize(
    "leak",
    [
        "작성자 alice@example.com",
        "내부 https://app.notion.com/p/" + "0" * 32,
        "내부 https://docs.google.com/document/d/abc/edit",
        "키 " + "sk-" + "generated12345",
    ],
)
def test_sensitive_text_generated_by_llm_blocks_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leak: str
) -> None:
    dirty_draft = written(reason=f"참고 {leak} [EV-01]")
    world, _, _, _, _ = _setup_pipeline(tmp_path, monkeypatch, draft_answer=dirty_draft)
    with pytest.raises(ManualRequiredError):
        world.node(state(world, "run-1"))
    assert len(world.asked) == 1
    assert not world.drive
    assert len(world.inspected) == 1


@pytest.mark.parametrize(
    "leak",
    [
        "alice@example.com",
        "https://app.notion.com/p/" + "0" * 32,
        '{"api_token": "' + "dummy_value" + '"}',
    ],
)
def test_sensitive_draft_in_review_blocks_before_llm_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leak: str
) -> None:
    dirty_draft = written(reason=f"참고 {leak} [EV-01]")
    world, review, _, _, _ = _setup_pipeline(tmp_path, monkeypatch, draft_answer=dirty_draft)
    world.safe = lambda text: True  # 저장 전 검사를 우회해 Drive에 올라갔다고 가정
    review.s.update(world.node(state(world, "run-1")))
    with pytest.raises(ManualRequiredError):
        review.node(review.s)
    assert not review.asked


def test_draft_ledger_mismatch_blocks_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # documents.read 상태가 STORED가 아닐 때
    world, review, ledger, _, _ = _setup_pipeline(tmp_path / "doc", monkeypatch)
    review.s.update(world.node(state(world, "run-1")))
    doc_key = (review.ref.document_id, review.ref.version)
    orig_doc = ledger.docs[doc_key]
    ledger.docs[doc_key] = replace(orig_doc, status="RESERVED", drive_file_id=None)
    with pytest.raises(ManualRequiredError):
        review.node(review.s)
    assert not review.asked

    # resources.read content_hash 불일치 시 (read_stored 통과 후 preflight가 차단하도록 별도 주입)
    world2, review2, ledger2, sources_db2, _ = _setup_pipeline(tmp_path / "res", monkeypatch)
    review2.s.update(world2.node(state(world2, "run-1")))
    res_key = resources.operation_key(
        "drive", "til_normalized", review2.ref.document_id, review2.ref.version
    )
    bad_work = replace(ledger2.work[res_key], content_hash="0" * 64)
    tampered_guard = TilPreflight(
        destinations=frozenset({DEST}),
        find_source=lambda ns, sid, rev: sources_db2.get((ns, sid, rev)),
        read_document=ledger2.read_document,
        read_resource=lambda k: bad_work if k == res_key else ledger2.read_resource(k),
    )
    review2.check = tampered_guard.review
    with pytest.raises(ManualRequiredError):
        review2.node(review2.s)
    assert not review2.asked

    # documents.read 의 drive_file_id 불일치 시 (read_stored 통과 후 차단되도록 별도 주입)
    doc_key2 = (review2.ref.document_id, review2.ref.version)
    wrong_doc = replace(ledger2.docs[doc_key2], drive_file_id="other-drive-file")
    tampered_doc_guard = replace(
        tampered_guard,
        read_document=lambda d, v: wrong_doc if (d, v) == doc_key2 else ledger2.read_document(d, v),
        read_resource=ledger2.read_resource,
    )
    review2.check = tampered_doc_guard.review
    with pytest.raises(ManualRequiredError):
        review2.node(review2.s)
    assert not review2.asked


def test_preflight_module_exports_may_save() -> None:
    assert preflight.may_save is may_save


def test_preflight_checks_payload_topic_match_and_latest_revision() -> None:
    src = raw()
    linked = _make_source(src.ref, topic_id="topic-1")
    newer = _make_source(src.ref.model_copy(update={"revision": "r2"}), topic_id="topic-1")
    originals = [{"source": 1, "lines": ["1: ok"]}]
    base_payload: dict[str, object] = {
        "topic_id": "topic-1",
        "category": "docker",
        "originals": originals,
    }
    revise_payload: dict[str, object] = {**base_payload, "draft": {}, "requests": []}

    guard = TilPreflight(
        destinations=frozenset({DEST}),
        find_source=lambda *_: linked,
        find_latest=lambda _: linked,
    )
    ok = guard.refine(_prompt(base_payload), sources=(src.ref,), service=DEST[0], project=DEST[1])
    assert ok.allowed
    assert set(ok.checks[0].allowed_fields) == refine_node.FIELDS

    ok_rev = guard.refine(
        _prompt(revise_payload), sources=(src.ref,), service=DEST[0], project=DEST[1]
    )
    assert ok_rev.allowed
    assert set(ok_rev.checks[0].allowed_fields) == refine_node.REVISE_FIELDS

    # question 필드는 더 이상 허용하지 않는다
    rejected_q = guard.refine(
        _prompt({**base_payload, "question": "등록된 질문?"}),
        sources=(src.ref,),
        service=DEST[0],
        project=DEST[1],
    )
    assert not rejected_q.allowed and rejected_q.checks[0].fields_ok is False
    rejected_q_rev = guard.refine(
        _prompt({**revise_payload, "question": "등록된 질문?"}),
        sources=(src.ref,),
        service=DEST[0],
        project=DEST[1],
    )
    assert not rejected_q_rev.allowed and rejected_q_rev.checks[0].fields_ok is False

    # topic_id 불일치
    wrong_topic = guard.refine(
        _prompt({**base_payload, "topic_id": "topic-2"}),
        sources=(src.ref,),
        service=DEST[0],
        project=DEST[1],
    )
    assert not wrong_topic.allowed and wrong_topic.checks[0].sharing_ok is False

    # 최신 판본 아님
    stale_guard = replace(guard, find_latest=lambda _: newer)
    stale = stale_guard.refine(
        _prompt(base_payload), sources=(src.ref,), service=DEST[0], project=DEST[1]
    )
    assert not stale.allowed and stale.checks[0].sharing_ok is False

    # 삭제된 원문은 refine/review 모두 차단
    deleted_src = replace(linked, deleted_at=datetime(2026, 12, 28, tzinfo=UTC))
    deleted_guard = TilPreflight(
        destinations=frozenset({DEST}),
        find_source=lambda *_: deleted_src,
        find_latest=lambda _: deleted_src,
        read_document=lambda *_: Issued("TIL-DOC-001", 1, "STORED", "drive-draft-1", "b" * 64),
        read_resource=lambda *_: resources.Record(
            "drive:til_normalized:TIL-DOC-001:v1",
            "DONE",
            "drive-draft-1",
            None,
            "folder",
            "a" * 64,
            False,
        ),
    )
    del_refine = deleted_guard.refine(
        _prompt(base_payload), sources=(src.ref,), service=DEST[0], project=DEST[1]
    )
    assert not del_refine.allowed and del_refine.checks[0].sharing_ok is False
    del_review = deleted_guard.review(
        _prompt({"originals": originals, "draft": ["1: line"], "items": ["answer"]}),
        evaluation_id="eval-1",
        sources=(
            (
                src.ref,
                src.source.model_copy(
                    update={
                        "upload_id": "up-1",
                        "file_number": 1,
                        "sha256": deleted_src.sha256,
                    }
                ),
            ),
        ),
        draft=_stored_til(),
        service=DEST[0],
        project=DEST[1],
    )
    assert not del_review.checks[0].allowed and del_review.checks[0].sharing_ok is False


@pytest.mark.parametrize(
    ("payload", "source", "service", "blocked_by"),
    [
        ({}, {}, "ai", None),
        ({"unexpected": True}, {}, "ai", "fields_ok"),
        ({"question": "등록된 질문?"}, {}, "ai", "fields_ok"),
        ({"category": "문의 alice@example.com"}, {}, "ai", "redaction_ok"),
        ({"draft": {"answer": "이 문서는 공유 금지 대상입니다."}}, {}, "ai", "redaction_ok"),
        ({"topic_id": "topic-2"}, {}, "ai", "sharing_ok"),
        ({}, {"sharing": "DENIED"}, "ai", "sharing_ok"),
        ({}, {"sha256": "f" * 64}, "ai", "sharing_ok"),
        ({}, {}, "other", "sharing_ok"),
    ],
)
def test_review_checks_rewrite_payload(
    payload: dict[str, object], source: dict[str, Any], service: str, blocked_by: str | None
) -> None:
    src = raw()
    record = replace(_make_source(src.ref, topic_id="topic-1"), **source)
    draft = _stored_til()
    guard = TilPreflight(
        destinations=frozenset({DEST}),
        find_source=lambda *_: record,
        find_latest=lambda _: record,
        read_document=lambda *_: Issued("TIL-DOC-001", 1, "STORED", "drive-draft-1", "b" * 64),
        read_resource=lambda key: resources.Record(
            key, "DONE", "drive-draft-1", None, "folder", draft.sha256, False
        ),
    )
    base: dict[str, object] = {
        "topic_id": "topic-1",
        "category": "docker",
        "originals": [{"source": 1, "lines": ["1: ok"]}],
        "draft": {},
        "requests": [],
    }
    checks = guard.review(
        _prompt(base | payload),
        evaluation_id="eval-1",
        sources=((src.ref, src.source),),
        draft=draft,
        service=service,
        project=DEST[1],
    ).checks
    if blocked_by is None:
        assert all(c.allowed for c in checks)
        assert [set(c.allowed_fields) for c in checks] == [
            review_node.ORIGINAL_FIELDS,
            review_node.REWRITE_FIELDS,
        ]
    else:
        flags = {"sharing_ok", "fields_ok", "redaction_ok"}
        for check in checks:
            assert not check.allowed
            assert {name for name in flags if not getattr(check, name)} == {blocked_by}

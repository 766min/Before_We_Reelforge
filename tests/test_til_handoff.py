"""P01 → P02 → ADOPT 인계 통합 시험. 인메모리 원장으로 로컬에서 돌리고 CI에서는 DB도 검증한다."""

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, cast

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from adapters import adoptions, documents, migrate, resources, run_records, til_evaluations, uploads
from adapters.db import connect
from adapters.documents import Issued
from adapters.resources import Claim, Record, Sent
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError, ManualRequiredError
from ports.files import Sharing
from reelforge import adoption_evidence, adoption_node, refine_node, review_node
from reelforge.adoption_evidence import AdoptionEvidenceReader
from reelforge.adoption_node import AdoptionNode, PreviousTil, RevisionComparison
from reelforge.contracts.adoption import AdoptionSource, OriginalComparison, TilAdoption
from reelforge.contracts.documents import DocumentRef, SourceRef, StoredTil
from reelforge.contracts.preflight import RefinementBatch, TransmissionCheck
from reelforge.graph import NODES, Node, Update, build_graph, run_status
from reelforge.original_comparison import Clearance, ComparisonCheck
from reelforge.refine_node import CATEGORIES, RawSource, RawTopic, RefineModel, RefineNode
from reelforge.review_node import ReviewNode
from reelforge.state import AdoptionCheck, AdoptionTarget, Result, State
from reelforge.til_reader import TilReader

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

BODY_1 = "# 볼륨\n\n컨테이너를 지우면 내부 파일도 사라진다.\nnamed volume은 남는다.\n"
BODY_2 = "# 볼륨 비교\n\n익명 볼륨은 삭제 옵션에 따라 사라진다.\nnamed volume 유지 여부와 다르다.\n"
DECIDED_AT = datetime(2026, 12, 27, 0, 0, 0, tzinfo=UTC)


def _evidence_item(number: int = 1, source: int = 1, **change: Any) -> dict[str, Any]:
    return {
        "evidence_id": f"EV-{number:02}",
        "source": source,
        "first_line": 3,
        "last_line": 4,
        "confirmation_types": ["document_study"],
        "observation": "원문 줄 확인",
        "supports": "볼륨 수명 조건",
    } | change


def _draft_payload(**change: Any) -> dict[str, Any]:
    text = dict.fromkeys(
        (
            "situation",
            "mechanism",
            "conditions",
            "when_changed",
            "exceptions",
            "unverified",
            "criterion",
            "reason",
            "next_action",
            "check_question",
            "check_answer",
        ),
        "내용 [EV-01]",
    )
    return {
        **text,
        "title": "도커 볼륨 수명",
        "question": "컨테이너를 지우면 어떤 파일이 남을까?",
        "answer": "named volume의 파일만 남는다.",
        "answer_evidence": ["EV-01"],
        "keywords": ["docker", "volume"],
        "synthesis": "컨테이너 삭제 후에도 named volume은 남는다. [EV-01]",
        "steps": [],
        "check_kind": "설명을 위한 가상 조건",
        "evidence": [_evidence_item()],
        "cross_checks": [],
        "visual_requirement": "삭제 후 남는 파일의 차이를 비교한다.",
        "facts": [
            {"text": "컨테이너 내부 파일은 삭제 시 사라진다.", "evidence": ["EV-01"]},
            {"text": "named volume 파일은 남는다.", "evidence": ["EV-01"]},
        ],
        "changes": [],
    } | change


def _allow_refine(
    text: str, *, sources: tuple[SourceRef, ...], service: str, project: str
) -> RefinementBatch:
    now = datetime.now(UTC).isoformat()
    checks = tuple(
        TransmissionCheck(
            source=ref,
            purpose="REFINE_TIL",
            service=service,
            project=project,
            checked_at=now,
            allowed_fields=tuple(refine_node.REVISE_FIELDS),
            sharing_ok=True,
            fields_ok=True,
            redaction_ok=True,
        )
        for ref in sources
    )
    return RefinementBatch(sources=sources, service=service, project=project, checks=checks)


def _clear_review(
    text: str, *, evaluation_id: str, sources: Any, draft: Any, service: str, project: str
) -> Clearance:
    now = datetime.now(UTC).isoformat()
    fields = ("originals", "draft", "items", "previous", "requests", "revised")
    originals = [
        ComparisonCheck(
            comparison_id=evaluation_id,
            source=ref,
            purpose="REFINE_TIL",
            service=service,
            project=project,
            checked_at=now,
            allowed_fields=fields,
            sharing_ok=True,
            fields_ok=True,
            redaction_ok=True,
            file=file,
        )
        for ref, file in sources
    ]
    target = ComparisonCheck(
        comparison_id=evaluation_id,
        purpose="EVALUATE_TIL",
        target_id=draft.document_id,
        version=draft.version,
        service=service,
        project=project,
        checked_at=now,
        allowed_fields=fields,
        sharing_ok=True,
        fields_ok=True,
        redaction_ok=True,
        file=draft,
    )
    return Clearance(evaluation_id, (*originals, target))


def _judged(prompt: str, **change: Any) -> dict[str, Any]:
    items = json.loads(prompt.split("## 입력\n\n")[1])["items"]
    ready: dict[str, Any] = {
        "basis": "DOCUMENT",
        "support": "SUPPORTED",
        "cited": [{"source": 1, "first_line": 3, "last_line": 4}],
    }
    names = ["answer", *(f"f{n}" for n in range(1, len(items)))]
    claims = [
        {"item": item, **ready, **change.get(name, {})}
        for item, name in zip(items, names, strict=True)
    ]
    return {"claims": claims, "others": [], "answers_one_question": True}


class _TextModel:
    def __init__(self, handler: Callable[[str], dict[str, Any]]) -> None:
        self.handler = handler
        self.prompts: list[str] = []

    def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return json.dumps(self.handler(prompt), ensure_ascii=False)


@dataclass
class _SourceEntry:
    requested: str
    record: uploads.Source
    body: str
    contributor: str = "작성자1"
    learned: str = "미기재"


@dataclass
class InMemoryLedger:
    """documents, resources, til_evaluations, adoptions, uploads, Drive의 인메모리 대역."""

    folder: Path
    category: str = "docker"
    sources: dict[tuple[str, str, str], _SourceEntry] = field(default_factory=dict)
    topic_docs: dict[str, str] = field(default_factory=dict)
    doc_counters: dict[str, int] = field(default_factory=dict)
    versions: dict[tuple[str, int], Issued] = field(default_factory=dict)
    version_requests: dict[str, tuple[str, int]] = field(default_factory=dict)
    works: dict[str, dict[str, Any]] = field(default_factory=dict)
    drive: dict[str, dict[str, Any]] = field(default_factory=dict)
    evaluations: dict[str, TilEvaluation] = field(default_factory=dict)
    eval_seq: dict[str, int] = field(default_factory=dict)
    adoptions_log: list[TilAdoption] = field(default_factory=list)
    file_counter: int = 0
    seq: int = 0
    comparison_mode: str = "pass"  # "pass" | "none"
    comparison_calls: list[tuple[StoredTil, tuple[AdoptionSource, ...]]] = field(
        default_factory=list
    )

    def add_source(
        self,
        number: int = 1,
        body: str = BODY_1,
        *,
        sharing: Sharing = "ALLOWED",
        status: uploads.Status = "SAVED",
        namespace: str = "upload",
    ) -> _SourceEntry:
        source_id = f"S{number:02}"
        digest = sha256(body.encode("utf-8")).hexdigest()
        record = uploads.Source(
            source_namespace=namespace,
            source_id=source_id,
            revision="r1",
            upload_id="up-1",
            file_number=number,
            sha256=digest,
            status=status,
            drive_file_id=f"src-file-{number}" if status == "SAVED" else None,
            sharing=sharing,
            sharing_decided_at=None if sharing == "UNKNOWN" else DECIDED_AT,
            uploaded_by="user-1",
            sharing_decided_by=None if sharing == "UNKNOWN" else "user-1",
        )
        entry = _SourceEntry(
            requested=f"{namespace}/{source_id}@r1",
            record=record,
            body=body,
            contributor=f"작성자{number}",
        )
        self.sources[(namespace, source_id, "r1")] = entry
        return entry

    def set_source_sharing(
        self,
        number: int,
        sharing: Sharing,
        *,
        status: uploads.Status = "SAVED",
        namespace: str = "upload",
        decided_by: str | None = "user-1",
    ) -> None:
        key = (namespace, f"S{number:02}", "r1")
        entry = self.sources[key]
        self.sources[key] = replace(
            entry,
            record=replace(
                entry.record,
                sharing=sharing,
                status=status,
                drive_file_id=f"src-file-{number}" if status == "SAVED" else None,
                sharing_decided_at=(
                    None if sharing == "UNKNOWN" else DECIDED_AT + timedelta(hours=1)
                ),
                sharing_decided_by=None if sharing == "UNKNOWN" else decided_by,
            ),
        )

    def load_topic(self, s: State) -> RawTopic:
        raws = []
        for entry in self.sources.values():
            rec = entry.record
            raws.append(
                RawSource(
                    requested=entry.requested,
                    ref=SourceRef(
                        source_namespace=rec.source_namespace,
                        source_id=rec.source_id,
                        revision=rec.revision,
                        location="전체",
                    ),
                    source=AdoptionSource(
                        upload_id=rec.upload_id,
                        file_number=rec.file_number,
                        sha256=rec.sha256,
                    ),
                    sharing=rec.sharing,
                    contributor=entry.contributor,
                    learned=entry.learned,
                    body=entry.body,
                )
            )
        return RawTopic(category=self.category, sources=tuple(raws))

    def read_comparison(
        self, first: StoredTil, sources: tuple[AdoptionSource, ...]
    ) -> OriginalComparison | None:
        self.comparison_calls.append((first, sources))
        if self.comparison_mode == "none":
            return None
        return OriginalComparison(
            document_id=first.document_id,
            version=first.version,
            comparison_id="cmp-1",
            rule_version="v1",
            comparison_passed=True,
            sha256=first.sha256,
            sources=sources,
        )

    # ---- FileStore 대역 ----

    def new_file_id(self) -> str:
        self.file_counter += 1
        return f"til-file-{self.file_counter}"

    def save_document(self, content: bytes, digest: str, **values: Any) -> None:
        item = values | {"content": content}
        existing = self.drive.setdefault(values["file_id"], item)
        assert existing == item

    def read_document(self, **values: Any) -> bytes:
        saved = self.drive.get(values["file_id"])
        if saved is None or saved != values | {"content": saved["content"]}:
            raise ManualRequiredError("없거나 다른 파일입니다.")
        return bytes(saved["content"])

    def check_document(self, digest: str, **values: Any) -> None:
        if sha256(self.read_document(**values)).hexdigest() != digest:
            raise ManualRequiredError("해시가 다릅니다.")

    # ---- adapters 대역 ----

    def doc_issue(
        self,
        topic_id: str,
        category_code: str,
        content_sha256: str,
        operation_key: str,
        sources: tuple[tuple[str, int], ...] = (),
        draft_operation: str | None = None,
    ) -> Issued:
        topic_id = f"{topic_id}:{sorted(sources)}"
        if operation_key in self.version_requests:
            return self.versions[self.version_requests[operation_key]]
        doc_id = self.topic_docs.get(topic_id)
        if doc_id is None:
            number = self.doc_counters.get(category_code, 0) + 1
            self.doc_counters[category_code] = number
            doc_id = f"TIL-{category_code}-{number:03d}"
            self.topic_docs[topic_id] = doc_id
        existing_versions = [v for d, v in self.versions if d == doc_id]
        last = max(existing_versions, default=0)
        if not last or self.versions[(doc_id, last)].content_sha256 != content_sha256:
            last += 1
            self.versions[(doc_id, last)] = Issued(doc_id, last, "RESERVED", None, content_sha256)
        self.version_requests[operation_key] = (doc_id, last)
        return self.versions[(doc_id, last)]

    def doc_read(self, document_id: str, version: int) -> Issued | None:
        return self.versions.get((document_id, version))

    def doc_mark_stored(self, document_id: str, version: int, drive_file_id: str) -> None:
        current = self.versions[(document_id, version)]
        if current.status == "STORED" and current.drive_file_id != drive_file_id:
            raise FatalError("다른 파일로 저장한 버전입니다.")
        self.versions[(document_id, version)] = replace(
            current, status="STORED", drive_file_id=drive_file_id
        )

    def doc_first_stored(self, document_id: str) -> Issued | None:
        stored = [
            row
            for (doc_id, _), row in self.versions.items()
            if doc_id == document_id and row.status == "STORED"
        ]
        return min(stored, key=lambda row: row.version) if stored else None

    def doc_previous_stored(self, document_id: str, version: int) -> Issued | None:
        stored = [
            row
            for (doc_id, ver), row in self.versions.items()
            if doc_id == document_id and ver < version and row.status == "STORED"
        ]
        return max(stored, key=lambda row: row.version) if stored else None

    def res_read(self, key: str) -> Record | None:
        row = self.works.get(key)
        if row is None:
            return None
        return Record(
            key,
            row["status"],
            row["external_id"],
            row["url"],
            row["parent_id"],
            row["content_hash"],
            row["in_progress"],
        )

    def res_claim(
        self,
        provider: resources.Provider,
        resource_type: str,
        target_id: str,
        version: int,
        *,
        content_hash: str,
        run_id: str | None = None,
        parent_id: str | None = None,
    ) -> Claim:
        key = resources.operation_key(provider, resource_type, target_id, version)
        row = self.works.get(key)
        if row is None:
            row = {
                "status": "PENDING",
                "external_id": None,
                "url": None,
                "parent_id": parent_id,
                "content_hash": content_hash,
                "in_progress": True,
                "owner": "owner-1",
            }
            self.works[key] = row
        elif row["status"] == "UNKNOWN":
            raise ManualRequiredError(f"확인 필요: {key}")
        row["in_progress"] = True
        return Claim(key, row["status"], row["external_id"], row["url"], row["owner"])

    def res_reserve_id(self, claim: Claim, external_id: str) -> str:
        row = self.works[claim.operation_key]
        if not row["external_id"]:
            row["external_id"] = external_id
        return str(row["external_id"])

    def res_mark_sent(self, claim: Claim) -> Sent:
        row = self.works[claim.operation_key]
        row["status"] = "SENT"
        return Sent(claim, datetime.now(UTC), first=True)

    def res_done(self, claim: Claim, external_id: str, url: str | None = None) -> None:
        row = self.works[claim.operation_key]
        if row["status"] == "UNKNOWN":
            raise ManualRequiredError(f"UNKNOWN 작업: {claim.operation_key}")
        row["status"] = "DONE"
        row["external_id"] = external_id
        row["url"] = url
        row["in_progress"] = False

    def res_unknown(self, claim: Claim) -> None:
        self.works[claim.operation_key]["status"] = "UNKNOWN"

    def eval_save(self, conn: object, record: TilEvaluation) -> None:
        issued = self.doc_read(record.document_id, record.version)
        work = self.res_read(
            resources.operation_key("drive", "til_normalized", record.document_id, record.version)
        )
        if (
            not issued
            or issued.status != "STORED"
            or not work
            or work.status != "DONE"
            or work.external_id != issued.drive_file_id
            or work.content_hash != record.sha256
        ):
            raise ManualRequiredError(f"Drive 저장 파일 평가가 아닙니다: {record.key}")
        if record.evaluation_id in self.evaluations:
            if self.evaluations[record.evaluation_id] != record:
                raise FatalError("같은 평가 ID에 다른 내용")
            return
        self.seq += 1
        self.evaluations[record.evaluation_id] = record
        self.eval_seq[record.evaluation_id] = self.seq

    def eval_read(self, conn: object, evaluation_id: str) -> TilEvaluation | None:
        return self.evaluations.get(evaluation_id)

    def eval_latest(self, conn: object, til: DocumentRef) -> TilEvaluation | None:
        matching = [
            rec
            for rec in self.evaluations.values()
            if (rec.document_id, rec.version) == (til.document_id, til.version)
        ]
        if not matching:
            return None
        return max(matching, key=lambda rec: (self.eval_seq[rec.evaluation_id], rec.evaluation_id))

    def eval_stored_between(self, conn: object, before: DocumentRef, after: DocumentRef) -> bool:
        return any(
            row.document_id == after.document_id
            and before.version < row.version < after.version
            and row.status == "STORED"
            for row in self.versions.values()
        )

    def adopt_history(self, conn: object, til: DocumentRef) -> list[TilAdoption]:
        found = [
            rec
            for rec in self.adoptions_log
            if (rec.document_id, rec.version) == (til.document_id, til.version)
        ]
        return sorted(
            found,
            key=lambda rec: (datetime.fromisoformat(rec.decided_at), rec.decision, rec.adoption_id),
        )

    def adopt_save(self, conn: object, record: TilAdoption) -> TilAdoption:
        same = [
            old
            for old in self.adoptions_log
            if old.adoption_id == record.adoption_id
            or (
                record.actor == "SYSTEM"
                and old.actor == "SYSTEM"
                and (old.run_id, old.document_id, old.version, old.evaluation_id)
                == (record.run_id, record.document_id, record.version, record.evaluation_id)
            )
        ]
        if same:
            if any(old.decision != record.decision for old in same):
                raise FatalError("같은 채택 ID에 다른 결정")
            return adoptions.newest(self.adopt_history(conn, record)) or record
        if record.actor == "SYSTEM" and any(
            old.decision == "REJECTED" for old in self.adopt_history(conn, record)
        ):
            raise FatalError("반려한 적이 있어 자동 채택할 수 없습니다.")
        self.adoptions_log.append(record)
        return adoptions.newest(self.adopt_history(conn, record)) or record

    def upload_find(self, namespace: str, source_id: str, revision: str) -> uploads.Source | None:
        entry = self.sources.get((namespace, source_id, revision))
        return entry.record if entry else None

    def evidence_reader(self) -> AdoptionEvidenceReader:
        return AdoptionEvidenceReader(
            files=self,  # type: ignore[arg-type]
            read_evaluation=lambda ref: self.eval_latest(object(), ref),
            read_document=self.doc_read,
            read_first_stored=self.doc_first_stored,
            read_previous_stored=self.doc_previous_stored,
            read_resource=self.res_read,
            find_source=self.upload_find,
            read_comparison=self.read_comparison,
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        @contextmanager
        def fake_db() -> Iterator[object]:
            yield object()

        monkeypatch.setattr(documents, "issue", self.doc_issue)
        monkeypatch.setattr(documents, "read", self.doc_read)
        monkeypatch.setattr(documents, "mark_stored", self.doc_mark_stored)
        monkeypatch.setattr(documents, "first_stored", self.doc_first_stored)
        monkeypatch.setattr(documents, "previous_stored", self.doc_previous_stored)
        monkeypatch.setattr(resources, "read", self.res_read)
        monkeypatch.setattr(resources, "claim", self.res_claim)
        monkeypatch.setattr(resources, "reserve_id", self.res_reserve_id)
        monkeypatch.setattr(resources, "mark_sent", self.res_mark_sent)
        monkeypatch.setattr(resources, "done", self.res_done)
        monkeypatch.setattr(resources, "unknown", self.res_unknown)
        monkeypatch.setattr(til_evaluations, "save", self.eval_save)
        monkeypatch.setattr(til_evaluations, "read", self.eval_read)
        monkeypatch.setattr(til_evaluations, "latest", self.eval_latest)
        monkeypatch.setattr(til_evaluations, "stored_between", self.eval_stored_between)
        monkeypatch.setattr(adoptions, "save", self.adopt_save)
        monkeypatch.setattr(adoptions, "history", self.adopt_history)
        monkeypatch.setattr(uploads, "find", self.upload_find)
        monkeypatch.setattr(review_node, "connect", fake_db)
        monkeypatch.setattr(adoption_node, "connect", fake_db)
        monkeypatch.setattr(adoption_evidence, "connect", fake_db)


@dataclass
class HandoffRun:
    ledger: InMemoryLedger
    app: Any
    calls: list[str]
    config: Any
    initial_state: State
    interrupt_stages: list[str] = field(default_factory=list)

    def start(self) -> "HandoffRun":
        self.app.invoke(self.initial_state, self.config)
        self._record_interrupt()
        return self

    def resume(self, answer: dict[str, object]) -> None:
        self.app.invoke(Command(resume=answer), self.config)
        self._record_interrupt()

    def _record_interrupt(self) -> None:
        interrupts = self.app.get_state(self.config).interrupts
        if interrupts:
            self.interrupt_stages.append(str(interrupts[0].value["stage"]))

    @property
    def waiting(self) -> dict[str, Any]:
        (request,) = self.app.get_state(self.config).interrupts
        value: dict[str, Any] = request.value
        return value

    @property
    def state(self) -> dict[str, Any]:
        values: dict[str, Any] = self.app.get_state(self.config).values
        return values

    @property
    def status(self) -> str:
        return run_status(self.app.get_state(self.config))

    def answer(self, **values: object) -> dict[str, object]:
        return {
            "request_id": self.waiting["request_id"],
            "reviewer_id": "admin-1",
            "role": "ADMIN",
            **values,
        }


def _build_handoff(
    ledger: InMemoryLedger,
    *,
    write_draft: Callable[[str], dict[str, Any]] | None = None,
    judge_draft: Callable[[str], dict[str, Any]] | None = None,
    after_p02: Callable[[], None] | None = None,
    run_id: str = "run-1",
    topic_id: str = "docker-volume",
) -> HandoffRun:
    writer = _TextModel(write_draft or (lambda prompt: _draft_payload()))
    reviewer = _TextModel(
        judge_draft
        or (
            lambda prompt: (
                {
                    "requests": [
                        {"request_id": each["request_id"], "fixed": True}
                        for each in json.loads(prompt.split("## 입력\n\n")[1])["requests"]
                    ],
                    "preserved": True,
                    "new_error": False,
                }
                if prompt.startswith(review_node.COMPARE)
                else _judged(prompt)
            )
        )
    )
    refine = RefineNode(
        load=ledger.load_topic,
        check=_allow_refine,
        model=RefineModel(writer, "ai", "p"),
        may_save=lambda text: True,
        files=ledger,  # type: ignore[arg-type]
        folder_id="til-folder",
        folder=ledger.folder,
    )
    review = ReviewNode(
        refine=refine,
        check=_clear_review,
        model=RefineModel(reviewer, "ai", "p"),
        author="writer",
        evaluator="judge",
    )
    reader = ledger.evidence_reader()
    adoption = AdoptionNode(reader)
    calls: list[str] = []

    def p02(s: State) -> Update:
        out = review(s)
        if after_p02 is not None:
            after_p02()
        return out

    def evaluate(s: State) -> Update:
        found: dict[str, Result] = {}
        for key in s["expected"]:
            name = key.partition("@")[0]
            score = {"a": 85, "b": 55, "c": 50}.get(name, 80)
            found[key] = {
                "candidate_id": name,
                "revision": 1,
                "score": score,
                "verdict": "SCORED",
                "evaluation_id": f"sb-{key}",
            }
        return {"results": found}

    stubs: dict[str, Update] = {
        "A01": {"intake": "NEW"},
        "P04": {"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]},
        "M01": {"audio_refs": ["audio-1"]},
        "M02": {"visual_refs": ["visual-1"]},
        "M03": {
            "video_id": "vid-1",
            "video_version": 1,
            "preview_ref": "prev-1",
            "preview_sha256": "0" * 64,
            "qc": True,
            "caption": "caption",
            "channel_id": "ch-1",
            "publish_at": "2099-12-25T09:00:00+09:00",
        },
        "S01": {"drive_file_id": "v-drive"},
        "S02": {"notion_id": "v-notion"},
        "B01": {"buffer_post_id": "post-1"},
        "V01": {"publication": "PUBLISHED", "permalink": "https://example.com/1"},
        "F01": {},
        "X01": {},
        "C01": {},
        "P05": {"phase": "MASTER", "expected": ["m@1"]},
    }

    def wrap(name: str, fn: Node) -> Node:
        def run(s: State) -> Update:
            calls.append(name)
            return fn(s)

        return run

    nodes: dict[str, Node] = {
        name: wrap(
            name,
            refine
            if name == "P01"
            else p02
            if name == "P02"
            else evaluate
            if name == "E01"
            else (lambda s, n=name: stubs[n]),  # type: ignore[misc]
        )
        for name in NODES
    }

    def check_adoption(s: State) -> AdoptionCheck:
        calls.append("ADOPT_CHECK")
        return adoption.check(s)

    def save_adoption(target: AdoptionTarget) -> None:
        calls.append("ADOPT_SAVE")
        adoption.save(target)

    app = build_graph(
        nodes,
        judge=lambda s, key, row: "PASS" if (row["score"] or 0) >= 80 else "EXCLUDE",
        can_override=lambda s, key: True,
        can_produce=lambda s: True,
        reevaluated=lambda s: {},
        check_adoption=check_adoption,
        save_adoption=save_adoption,
        checkpointer=InMemorySaver(),
    )
    initial: State = {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": topic_id,
        "source_refs": [entry.requested for entry in ledger.sources.values()],
    }
    return HandoffRun(
        ledger=ledger,
        app=app,
        calls=calls,
        config={"configurable": {"thread_id": run_id}},
        initial_state=initial,
    )


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InMemoryLedger:
    box = InMemoryLedger(folder=tmp_path / "drafts")
    box.install(monkeypatch)
    return box


def _default_judge(prompt: str, first_support: dict[str, Any] | None = None) -> dict[str, Any]:
    if prompt.startswith(review_node.COMPARE):
        asked = json.loads(prompt.split("## 입력\n\n")[1])["requests"]
        return {
            "requests": [{"request_id": each["request_id"], "fixed": True} for each in asked],
            "preserved": True,
            "new_error": False,
        }
    if first_support is not None:
        return _judged(prompt, **first_support)
    return _judged(prompt)


# ---- 1. 정상 최초본 자동 채택 (#99 통과 시) ----


def test_first_version_auto_adopted_reaches_p04(ledger: InMemoryLedger) -> None:
    entry = ledger.add_source(1, BODY_1)
    run = _build_handoff(ledger).start()

    assert run.state["til_status"] == "READY"
    assert run.state["til_adoption"] == "ADOPTED"
    assert run.calls.count("P04") == 1
    assert "H00" not in run.interrupt_stages
    assert run.waiting["stage"] == "H02"

    (saved,) = ledger.adoptions_log
    assert saved.actor == "SYSTEM"
    assert saved.decision == "APPROVED"
    assert saved.decided_by is None
    assert saved.evaluation_id == run.state["til_evaluation_id"]
    assert saved.sha256 == run.state["til_sha256"]
    assert saved.comparison_id == "cmp-1"
    assert saved.comparison_passed is True
    assert saved.sources == (
        AdoptionSource(
            upload_id=entry.record.upload_id,
            file_number=entry.record.file_number,
            sha256=entry.record.sha256,
        ),
    )
    first_seen, _ = ledger.comparison_calls[-1]
    assert first_seen.version == 1 and first_seen.sha256 == saved.sha256


# ---- 2. 정상 최초본 (#99 미연결 / comparison=None 시) ----


def test_first_version_without_comparison_waits_for_h00_approve(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)
    ledger.comparison_mode = "none"
    run = _build_handoff(ledger).start()

    assert run.status == "HELD"
    assert run.waiting["stage"] == "H00"
    assert "P04" not in run.calls
    assert ledger.adoptions_log == []

    run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "ADOPTED"
    assert run.calls.count("P04") == 1
    (saved,) = ledger.adoptions_log
    assert saved.actor == "ADMIN"
    assert saved.decision == "APPROVED"
    assert saved.decided_by == "admin-1"
    assert saved.comparison_id is None
    assert saved.adoption_id == run.state["answers"][-1]["target"]


def test_first_version_without_comparison_h00_reject_discards(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)
    ledger.comparison_mode = "none"
    run = _build_handoff(ledger).start()
    assert run.waiting["stage"] == "H00"

    run.resume(run.answer(decision="reject", feedback="원문 비교가 필요합니다"))
    assert run.status == "DISCARDED"
    assert run.state["til_adoption"] == "REJECTED"
    assert "P04" not in run.calls
    (saved,) = ledger.adoptions_log
    assert saved.actor == "ADMIN"
    assert saved.decision == "REJECTED"
    assert saved.reason == "원문 비교가 필요합니다"


# ---- 3. 누락(MISSING) 후 1회 수정 성공 → v2 채택 인계 ----


@pytest.mark.parametrize("comparison_mode", ["pass", "none"])
def test_missing_fixed_once_adopts_v2(ledger: InMemoryLedger, comparison_mode: str) -> None:
    ledger.add_source(1, BODY_1)
    ledger.comparison_mode = comparison_mode
    narrow = _draft_payload(
        answer="이름이 붙은 볼륨의 파일은 남는다.",
        facts=[{"text": "named volume 파일은 남는다.", "evidence": ["EV-01"]}],
    )

    def write(prompt: str) -> dict[str, Any]:
        return narrow if refine_node.REVISE in prompt else _draft_payload()

    def judge(prompt: str) -> dict[str, Any]:
        if "컨테이너 내부 파일은 삭제 시 사라진다." in prompt and not prompt.startswith(
            review_node.COMPARE
        ):
            return _judged(prompt, f1={"support": "MISSING", "cited": []})
        return _default_judge(prompt)

    run = _build_handoff(ledger, write_draft=write, judge_draft=judge).start()
    assert run.state["til_status"] == "READY"
    assert run.state["normalized_ref"].endswith("@2")

    v1_eval, v2_eval = sorted(ledger.evaluations.values(), key=lambda rec: rec.version)
    assert (v1_eval.decision, v2_eval.decision, v2_eval.adopted) == ("HOLD", "READY", True)

    reader = ledger.evidence_reader()
    doc_id = v2_eval.document_id
    ev = reader("run-1", DocumentRef(document_id=doc_id, version=2))
    assert ev is not None
    assert (ev.first.version, ev.current.version) == (1, 2)
    assert ev.previous == PreviousTil(
        evaluation_id=v1_eval.evaluation_id, release="CLEAR", run_id=v1_eval.run_id
    )
    assert ev.revision == RevisionComparison(
        evaluation_id=v2_eval.evaluation_id,
        compared_evaluation_id=v1_eval.evaluation_id,
        adopted=True,
    )

    if comparison_mode == "pass":
        assert run.state["til_adoption"] == "ADOPTED"
        assert "H00" not in run.interrupt_stages
        assert run.calls.count("P04") == 1
        assert ledger.adoptions_log[-1].actor == "SYSTEM"
        assert ledger.comparison_calls[-1][0].version == 1
    else:
        assert run.waiting["stage"] == "H00"
        assert "P04" not in run.calls
        run.resume(run.answer(decision="approve"))
        assert run.state["til_adoption"] == "ADOPTED"
        assert run.calls.count("P04") == 1
        assert ledger.adoptions_log[-1].actor == "ADMIN"
    assert ledger.adoptions_log[-1].version == 2


# ---- 4. 누락(MISSING) 미해결 → 보류(HOLD) ----


def test_unresolved_missing_holds_before_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)
    revised = _draft_payload(answer="컨테이너 삭제 후 남는 범위가 아직 부족하다.")

    def write(prompt: str) -> dict[str, Any]:
        return revised if refine_node.REVISE in prompt else _draft_payload()

    def judge(prompt: str) -> dict[str, Any]:
        return _default_judge(prompt, {"f1": {"support": "MISSING", "cited": []}})

    run = _build_handoff(ledger, write_draft=write, judge_draft=judge).start()
    assert run.status == "HELD"
    assert run.state["til_status"] == "HOLD"
    assert any("자료 부족" in line for line in run.state["review_log"])
    assert "ADOPT_CHECK" not in run.calls
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls


# ---- 5. 출처 충돌(CONFLICT, 복수 원문) → 보류(HOLD) ----


def test_conflict_across_multiple_sources_holds_before_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)
    ledger.add_source(2, BODY_2)
    both = [_evidence_item(1, 1), _evidence_item(2, 2)]
    first = _draft_payload(evidence=both)
    revised = _draft_payload(evidence=both, answer="두 원문의 볼륨 유지 조건이 서로 다르다.")

    def write(prompt: str) -> dict[str, Any]:
        return revised if refine_node.REVISE in prompt else first

    def judge(prompt: str) -> dict[str, Any]:
        return _default_judge(prompt, {"f2": {"support": "CONFLICT", "cited": []}})

    run = _build_handoff(ledger, write_draft=write, judge_draft=judge).start()
    assert run.status == "HELD"
    assert run.state["til_status"] == "HOLD"
    assert any("자료끼리 충돌" in line for line in run.state["review_log"])
    assert "ADOPT_CHECK" not in run.calls
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls


# ---- 6. 근거 없는 단정(UNSUPPORTED) → 반려(REJECT) ----


def test_unresolved_unsupported_rejects_before_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)
    revised = _draft_payload(answer="모든 파일이 항상 복구된다.")

    def write(prompt: str) -> dict[str, Any]:
        return revised if refine_node.REVISE in prompt else _draft_payload()

    def judge(prompt: str) -> dict[str, Any]:
        return _default_judge(prompt, {"f1": {"support": "UNSUPPORTED", "cited": []}})

    run = _build_handoff(ledger, write_draft=write, judge_draft=judge).start()
    assert run.status == "DISCARDED"
    assert run.state["til_status"] == "REJECT"
    assert any("근거와 다르거나 근거를 벗어남" in line for line in run.state["review_log"])
    assert "ADOPT_CHECK" not in run.calls
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls


# ---- 7. 전달 무결성 / 공유 철회 차단 ----


@pytest.mark.parametrize(
    ("sharing", "status", "decided_by"),
    [
        ("FORBIDDEN", "SAVED", "user-1"),
        ("UNKNOWN", "SAVED", None),
        ("ALLOWED", "PENDING", "user-1"),
        ("ALLOWED", "SAVED", "user-2"),  # 올린 사람이 아닌 사람이 허용했다
        ("ALLOWED", "SAVED", None),
    ],
)
def test_source_sharing_revoked_after_p02_blocks_adopt(
    ledger: InMemoryLedger, sharing: Sharing, status: uploads.Status, decided_by: str | None
) -> None:
    ledger.add_source(1, BODY_1)

    def revoke() -> None:
        ledger.set_source_sharing(1, sharing, status=status, decided_by=decided_by)

    run = _build_handoff(ledger, after_p02=revoke).start()
    assert run.status == "HELD"
    assert run.state["til_adoption"] == "BLOCK"
    assert run.state["til_reason"] == "공유가 허용되지 않은 원문이 있습니다."
    assert "H00" not in run.interrupt_stages
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls


def test_tampered_drive_markdown_after_p02_blocks_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)

    def tamper() -> None:
        (file_id,) = ledger.drive
        ledger.drive[file_id]["content"] += b"\nextra"

    run = _build_handoff(ledger, after_p02=tamper).start()
    assert run.status == "HELD"
    assert run.state["til_adoption"] == "BLOCK"
    assert run.state["til_reason"] == "평가한 뒤 파일이 바뀌었습니다."
    assert "H00" not in run.interrupt_stages
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls


def test_restricted_marker_in_stored_markdown_blocks_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)

    def inject_marker() -> None:
        (file_id,) = ledger.drive
        content = ledger.drive[file_id]["content"].decode("utf-8")
        tampered = content.replace("판단 기준 · ", "판단 기준 · 공유 금지 ").encode("utf-8")
        ledger.drive[file_id]["content"] = tampered
        digest = sha256(tampered).hexdigest()
        for key, row in ledger.works.items():
            row["content_hash"] = digest
            ledger.works[key] = row
        for ev_id, rec in list(ledger.evaluations.items()):
            ledger.evaluations[ev_id] = rec.model_copy(update={"sha256": digest})

    run = _build_handoff(ledger, after_p02=inject_marker).start()
    assert run.status == "HELD"
    assert run.state["til_adoption"] == "BLOCK"
    assert run.state["til_reason"] == "공유가 금지된 내용이 있습니다."
    assert "H00" not in run.interrupt_stages
    assert "P04" not in run.calls


def test_v1_reevaluated_after_v2_comparison_blocks_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)
    narrow = _draft_payload(
        answer="이름이 붙은 볼륨의 파일은 남는다.",
        facts=[{"text": "named volume 파일은 남는다.", "evidence": ["EV-01"]}],
    )

    def write(prompt: str) -> dict[str, Any]:
        return narrow if refine_node.REVISE in prompt else _draft_payload()

    def judge(prompt: str) -> dict[str, Any]:
        if "컨테이너 내부 파일은 삭제 시 사라진다." in prompt and not prompt.startswith(
            review_node.COMPARE
        ):
            return _judged(prompt, f1={"support": "MISSING", "cited": []})
        return _default_judge(prompt)

    def reevaluate_v1() -> None:
        v1 = next(rec for rec in ledger.evaluations.values() if rec.version == 1)
        ledger.eval_save(object(), v1.model_copy(update={"evaluation_id": "v1-re-eval"}))

    run = _build_handoff(
        ledger, write_draft=write, judge_draft=judge, after_p02=reevaluate_v1
    ).start()
    assert run.status == "HELD"
    assert run.state["til_adoption"] == "BLOCK"
    assert run.state["til_reason"] == "비교한 뒤 이 판이나 이전 판을 다시 평가했습니다."
    assert "H00" not in run.interrupt_stages
    assert "P04" not in run.calls


def _third_version_run(ledger: InMemoryLedger, after_p02: Callable[[], None]) -> HandoffRun:
    """run-1이 v1을, run-2가 v2와 이를 고친 v3를 만든다. 최초판과 직전판이 다르다."""
    ledger.add_source(1, BODY_1)
    first = _draft_payload(answer="이름이 붙은 볼륨만 남는다.")
    earlier = _build_handoff(ledger, write_draft=lambda prompt: first).start()
    assert earlier.state["til_adoption"] == "ADOPTED"
    fixed = _draft_payload(
        answer="이름이 붙은 볼륨의 파일은 남는다.",
        facts=[{"text": "named volume 파일은 남는다.", "evidence": ["EV-01"]}],
    )

    def write(prompt: str) -> dict[str, Any]:
        return fixed if refine_node.REVISE in prompt else _draft_payload()

    def judge(prompt: str) -> dict[str, Any]:
        if "컨테이너 내부 파일은 삭제 시 사라진다." in prompt and not prompt.startswith(
            review_node.COMPARE
        ):
            return _judged(prompt, f1={"support": "MISSING", "cited": []})
        return _default_judge(prompt)

    return _build_handoff(
        ledger, write_draft=write, judge_draft=judge, after_p02=after_p02, run_id="run-2"
    )


@pytest.mark.parametrize("admin", [False, True])
def test_first_version_block_prevents_third_version_adoption(
    ledger: InMemoryLedger, admin: bool
) -> None:
    def block_first() -> None:
        first = next(rec for rec in ledger.evaluations.values() if rec.version == 1)
        ledger.eval_save(
            object(), first.model_copy(update={"evaluation_id": "v1-block", "release": "BLOCK"})
        )

    def after_p02() -> None:
        if admin:
            ledger.comparison_mode = "none"
        else:
            block_first()

    run = _third_version_run(ledger, after_p02).start()
    if admin:
        assert run.waiting["stage"] == "H00"
        block_first()
        run.resume(run.answer(decision="approve"))
    assert run.state["til_adoption"] == "BLOCK"
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls
    assert len(ledger.adoptions_log) == 1


def test_third_version_is_adopted_when_every_record_matches(ledger: InMemoryLedger) -> None:
    run = _third_version_run(ledger, lambda: None).start()
    assert run.state["normalized_ref"] == "TIL-DOC-001@3"
    assert run.state["til_adoption"] == "ADOPTED"
    assert run.calls.count("P04") == 1
    evidence = ledger.evidence_reader()("run-2", DocumentRef(document_id="TIL-DOC-001", version=3))
    assert evidence and evidence.previous
    assert evidence.first.version == 1
    assert ledger.evaluations[evidence.previous.evaluation_id].version == 2


@pytest.mark.parametrize(
    ("version", "changed"),
    [
        (1, "file"),
        (1, "ledger"),
        (2, "file"),
        (2, "ledger"),
        (2, "evaluation"),
        (3, "file"),
        (3, "ledger"),
        (3, "evaluation"),
    ],
)
def test_any_version_changed_after_p02_never_reaches_p04(
    ledger: InMemoryLedger, version: int, changed: str
) -> None:
    def change() -> None:
        issued = ledger.versions["TIL-DOC-001", version]
        assert issued.drive_file_id
        if changed == "file":
            ledger.drive[issued.drive_file_id]["content"] += b"\nextra"
        elif changed == "ledger":
            ledger.works[f"drive:til_normalized:TIL-DOC-001:v{version}"]["content_hash"] = "0" * 64
        else:
            for key, record in ledger.evaluations.items():
                if record.version == version:
                    ledger.evaluations[key] = record.model_copy(update={"sha256": "0" * 64})

    run = _third_version_run(ledger, change)
    if (version, changed) == (3, "file"):
        run.start()
        assert run.status == "HELD"
        assert run.state["til_reason"] == "평가한 뒤 파일이 바뀌었습니다."
    else:
        with pytest.raises(ManualRequiredError, match=f"TIL-DOC-001@{version}"):
            run.start()
        assert run.status == "MANUAL_REQUIRED"
    assert run.calls.count("ADOPT_CHECK") == 1
    assert "ADOPT_SAVE" not in run.calls
    assert "P04" not in run.calls


def test_mismatched_written_refs_in_markdown_blocks_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)

    def mismatch_ref() -> None:
        (file_id,) = ledger.drive
        text = ledger.drive[file_id]["content"].decode("utf-8")
        old = "- til_version · TIL-DOC-001@1"
        assert old in text
        tampered = text.replace(old, "- til_version · TIL-DOC-001@9").encode("utf-8")
        ledger.drive[file_id]["content"] = tampered
        digest = sha256(tampered).hexdigest()
        for key, row in ledger.works.items():
            row["content_hash"] = digest
            ledger.works[key] = row
        for ev_id, rec in list(ledger.evaluations.items()):
            ledger.evaluations[ev_id] = rec.model_copy(update={"sha256": digest})

    run = _build_handoff(ledger, after_p02=mismatch_ref).start()
    assert run.status == "HELD"
    assert run.state["til_adoption"] == "BLOCK"
    assert run.state["til_reason"] == "파일에 적힌 문서 번호나 버전이 평가한 정제본과 다릅니다."
    assert "H00" not in run.interrupt_stages
    assert "P04" not in run.calls


def test_missing_evaluation_record_blocks_adopt(ledger: InMemoryLedger) -> None:
    ledger.add_source(1, BODY_1)

    def drop_eval() -> None:
        ledger.evaluations.clear()

    run = _build_handoff(ledger, after_p02=drop_eval).start()
    assert run.status == "HELD"
    assert run.state["til_adoption"] == "BLOCK"
    assert run.state["til_reason"] == "이 정제본의 평가 기록이 없습니다."
    assert "H00" not in run.interrupt_stages
    assert "P04" not in run.calls


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda raw: b"\xff\xfe",
        lambda raw: b"not frontmatter",
        lambda raw: raw.replace("- 적용 조건 · ".encode(), "- 조건 · ".encode()),
    ],
)
def test_unreadable_markdown_raises_manual_required(
    ledger: InMemoryLedger, corrupt: Callable[[bytes], bytes]
) -> None:
    ledger.add_source(1, BODY_1)
    run = _build_handoff(ledger).start()
    (file_id,) = ledger.drive
    ledger.drive[file_id]["content"] = corrupt(ledger.drive[file_id]["content"])
    reader = ledger.evidence_reader()
    doc_id, version = run.state["normalized_ref"].split("@")
    with pytest.raises(ManualRequiredError):
        reader("run-1", DocumentRef(document_id=doc_id, version=int(version)))


# ---- 8. CI용 실제 Postgres 통합 시험 ----


@dataclass
class _FakeDrive:
    files: dict[str, dict[str, Any]] = field(default_factory=dict)
    counter: int = 0

    def new_file_id(self) -> str:
        self.counter += 1
        return f"ci-til-{os.urandom(4).hex()}-{self.counter}"

    def save_document(self, content: bytes, digest: str, **values: Any) -> None:
        item = values | {"content": content}
        assert self.files.setdefault(values["file_id"], item) == item

    def read_document(self, **values: Any) -> bytes:
        saved = self.files.get(values["file_id"])
        if saved is None or saved != values | {"content": saved["content"]}:
            raise ManualRequiredError("없거나 다른 파일입니다.")
        return bytes(saved["content"])

    def check_document(self, digest: str, **values: Any) -> None:
        if sha256(self.read_document(**values)).hexdigest() != digest:
            raise ManualRequiredError("해시가 다릅니다.")

    def read_til(self, file_id: str, digest: str, sharing: Sharing) -> str:
        content = bytes(self.files[file_id]["content"])
        assert (sha256(content).hexdigest(), sharing) == (digest, "ALLOWED")
        return content.decode("utf-8")


@needs_db
def test_db_backed_p01_p02_adopt_handoff(
    tmp_path: Path, made_runs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    migrate.run()
    suffix = os.urandom(4).hex()
    code = f"T{suffix.upper()}"
    user_id, other_id = f"user-{suffix}", f"other-{suffix}"
    upload_id = f"up-{suffix}"
    run_id = f"handoff-{suffix}"
    topic_id = f"topic-{suffix}"
    monkeypatch.setitem(CATEGORIES, "docker", code)
    made_runs.append(run_id)
    drive = _FakeDrive()

    with connect() as conn:
        for each in (user_id, other_id):
            conn.execute(
                "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                (each, f"{each}@example.com", each),
            )
    run_records.set_status(run_id, "DRAFT")

    try:
        (source,) = uploads.add(
            upload_id, user_id, [uploads.NewFile("volume.md", BODY_1.encode("utf-8"), "ALLOWED")]
        )
        assert source is not None
        uploads.saved(source, f"ci-src-{suffix}")
        requested = f"{source.source_namespace}/{source.source_id}@{source.revision}"

        writer = _TextModel(lambda prompt: _draft_payload())
        reviewer = _TextModel(_judged)
        refine = RefineNode(
            load=lambda s: RawTopic(
                category="docker",
                sources=(
                    RawSource(
                        requested=requested,
                        ref=SourceRef(
                            source_namespace=source.source_namespace,
                            source_id=source.source_id,
                            revision=source.revision,
                            location="전체",
                        ),
                        source=AdoptionSource(
                            upload_id=source.upload_id,
                            file_number=source.file_number,
                            sha256=source.sha256,
                        ),
                        sharing="ALLOWED",
                        contributor="작성자1",
                        learned="미기재",
                        body=BODY_1,
                    ),
                ),
            ),
            check=_allow_refine,
            model=RefineModel(writer, "ai", "p"),
            may_save=lambda text: True,
            files=drive,  # type: ignore[arg-type]
            folder_id="til-folder",
            folder=tmp_path / "drafts",
        )
        review = ReviewNode(
            refine=refine,
            check=_clear_review,
            model=RefineModel(reviewer, "ai", "p"),
            author="writer",
            evaluator="judge",
        )
        reader = AdoptionEvidenceReader(
            files=drive,  # type: ignore[arg-type]
            read_comparison=lambda first, sources: OriginalComparison(
                document_id=first.document_id,
                version=first.version,
                comparison_id=f"cmp-{suffix}",
                rule_version="v1",
                comparison_passed=True,
                sha256=first.sha256,
                sources=sources,
            ),
        )
        adoption = AdoptionNode(reader)
        calls: list[str] = []

        stubs: dict[str, Update] = {
            "A01": {"intake": "NEW"},
            "P04": {"phase": "GENERAL", "expected": ["a@1", "b@1", "c@1"]},
            "E01": {
                "results": {
                    "a@1": {
                        "candidate_id": "a",
                        "revision": 1,
                        "score": 85,
                        "verdict": "SCORED",
                        "evaluation_id": f"sb-{suffix}-a",
                    },
                    "b@1": {
                        "candidate_id": "b",
                        "revision": 1,
                        "score": 55,
                        "verdict": "SCORED",
                        "evaluation_id": f"sb-{suffix}-b",
                    },
                    "c@1": {
                        "candidate_id": "c",
                        "revision": 1,
                        "score": 50,
                        "verdict": "SCORED",
                        "evaluation_id": f"sb-{suffix}-c",
                    },
                }
            },
            "M01": {"audio_refs": ["audio-1"]},
            "M02": {"visual_refs": ["visual-1"]},
            "M03": {
                "video_id": "vid-1",
                "video_version": 1,
                "preview_ref": "prev-1",
                "preview_sha256": "0" * 64,
                "qc": True,
                "caption": "caption",
                "channel_id": "ch-1",
                "publish_at": "2099-12-25T09:00:00+09:00",
            },
            "S01": {"drive_file_id": "v-drive"},
            "S02": {"notion_id": "v-notion"},
            "B01": {"buffer_post_id": "post-1"},
            "V01": {"publication": "PUBLISHED", "permalink": "https://example.com/1"},
            "F01": {},
            "X01": {},
            "C01": {},
            "P05": {"phase": "MASTER", "expected": ["m@1"]},
        }

        def wrap(name: str, fn: Node) -> Node:
            def run(s: State) -> Update:
                calls.append(name)
                return fn(s)

            return run

        nodes: dict[str, Node] = {
            name: wrap(
                name,
                refine
                if name == "P01"
                else review
                if name == "P02"
                else (lambda s, n=name: stubs[n]),  # type: ignore[misc]
            )
            for name in NODES
        }
        app = build_graph(
            nodes,
            judge=lambda s, key, row: "PASS" if (row["score"] or 0) >= 80 else "EXCLUDE",
            can_override=lambda s, key: True,
            can_produce=lambda s: True,
            reevaluated=lambda s: {},
            check_adoption=adoption.check,
            save_adoption=adoption.save,
            checkpointer=InMemorySaver(),
        )
        config: Any = {"configurable": {"thread_id": run_id}}
        out = app.invoke(
            {
                "run_id": run_id,
                "dedup_key": run_id,
                "config_rev": "1",
                "topic_id": topic_id,
                "source_refs": [requested],
            },
            config,
        )
        assert out["til_status"] == "READY"
        assert out["til_adoption"] == "ADOPTED"
        assert calls.count("P04") == 1
        doc_id, version = out["normalized_ref"].split("@")
        with connect() as conn:
            saved = adoptions.history(conn, DocumentRef(document_id=doc_id, version=int(version)))
        assert len(saved) == 1
        assert saved[0].actor == "SYSTEM"
        assert saved[0].comparison_id == f"cmp-{suffix}"

        load_til = TilReader(reader, drive)  # type: ignore[arg-type]
        adopted = cast(State, out)
        assert load_til(adopted).ref.key == out["normalized_ref"]
        # 올린 사람은 확인하지 않았고, 같은 파일을 다시 올린 다른 사람이 허용한 원문이다
        with connect() as conn:
            conn.execute(
                "update uploaded_files set sharing = 'UNKNOWN', sharing_decided_by = null,"
                " sharing_decided_at = null where upload_id = %s",
                (upload_id,),
            )
        again = uploads.NewFile("volume.md", BODY_1.encode("utf-8"), "ALLOWED")
        uploads.add(f"{upload_id}-2", other_id, [again])
        found = uploads.find(source.source_namespace, source.source_id, source.revision)
        assert found and (found.sharing, found.sharing_decided_by) == ("ALLOWED", other_id)
        checked = adoption.check(adopted)
        assert checked["result"] == "BLOCK"
        assert checked["reason"] == "공유가 허용되지 않은 원문이 있습니다."
        with pytest.raises(ManualRequiredError, match="근거가 바뀐"):
            load_til(adopted)
    finally:
        with connect() as conn:
            conn.execute("delete from til_adoptions where run_id = %s", (run_id,))
            conn.execute("delete from til_evaluations where run_id = %s", (run_id,))
            conn.execute("delete from external_resources where run_id = %s", (run_id,))
            for table in ("document_version_requests", "document_versions", "document_registry"):
                conn.execute(f"delete from {table} where document_id like %s", (f"TIL-{code}%",))
            for each in (other_id, user_id):  # 나중에 올린 행이 처음 행을 참조한다
                conn.execute("delete from uploaded_files where uploaded_by = %s", (each,))
            conn.execute("delete from users where user_id in (%s, %s)", (user_id, other_id))

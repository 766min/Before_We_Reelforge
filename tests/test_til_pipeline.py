"""P01/P02 조립 팩토리(til_pipeline) 검증 및 4모듈 종단 연동 시험."""

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, cast

import pytest
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver

from adapters import documents, migrate, resources, run_records, til_evaluations, uploads
from adapters.db import connect
from adapters.documents import Issued
from adapters.llm import get_llm
from adapters.til_evaluations import TilEvaluation
from adapters.tracing import Step
from adapters.uploads import NewFile, Source
from common.exceptions import FatalError, ManualRequiredError
from ports.files import DocumentKind, Sharing, VideoFolder
from reelforge import refine_node, review_node
from reelforge.contracts.documents import DocumentRef
from reelforge.graph import NODES, Node, Update, build_graph
from reelforge.raw_topic import contributor_name
from reelforge.refine_node import CATEGORIES
from reelforge.state import AdoptionCheck, State
from reelforge.til_pipeline import (
    ModelBinding,
    TilNodes,
    build_til_nodes,
    build_til_nodes_from_env,
    model_from_env,
)

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

AUTHOR_DEST = ("openai", "til-author")
EVAL_DEST = ("openai", "til-eval")
APPROVED = frozenset({AUTHOR_DEST, EVAL_DEST})
DRAFTS_FOLDER = "drive-drafts-folder"
BODY = "# 볼륨\n\n컨테이너를 지우면 내부 파일도 사라진다.\nnamed volume은 남는다.\n"
INPUT_MARKER = "## 입력\n\n"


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
    base: dict[str, Any] = {
        **text,
        "title": "볼륨 수명",
        "question": "컨테이너를 지우면 어떤 파일이 남을까?",
        "answer": "named volume의 파일만 남는다.",
        "answer_evidence": ["EV-01"],
        "keywords": ["docker", "volume"],
        "synthesis": "볼륨 수명을 비교한다. [EV-01]",
        "steps": [],
        "check_kind": "설명을 위한 가상 조건",
        "evidence": [
            {
                "evidence_id": "EV-01",
                "source": 1,
                "first_line": 3,
                "last_line": 4,
                "confirmation_types": ["document_study"],
                "observation": "컨테이너 내부와 볼륨의 차이를 기록함",
                "supports": "볼륨을 삭제하지 않을 때",
            }
        ],
        "cross_checks": [],
        "visual_requirement": "삭제 후 남는 파일의 차이를 비교한다.",
        "facts": [
            {"text": "컨테이너 내부의 파일은 사라진다.", "evidence": ["EV-01"]},
            {"text": "named volume의 파일은 남는다.", "evidence": ["EV-01"]},
        ],
        "changes": [],
    }
    return base | change


def _judge_payload(prompt: str, **change: Any) -> dict[str, Any]:
    items = json.loads(prompt.split(INPUT_MARKER, 1)[1])["items"]
    supported = {
        "basis": "DOCUMENT",
        "support": "SUPPORTED",
        "cited": [{"source": 1, "first_line": 3, "last_line": 4}],
    }
    names = ["answer", *(f"f{n}" for n in range(1, len(items)))]
    claims = [
        {"item": item, **supported, **change.get(name, {})}
        for item, name in zip(items, names, strict=True)
    ]
    return {"claims": claims, "others": [], "answers_one_question": True}


def _make_source(
    *,
    namespace: str = "upload",
    source_id: str = "S01",
    revision: str = "r1",
    upload_id: str = "up-1",
    file_number: int = 1,
    body: str = BODY,
    status: str = "SAVED",
    drive_file_id: str | None = "drive-raw-1",
    sharing: Sharing = "ALLOWED",
    uploaded_by: str = "user-a",
    sharing_decided_by: str | None = "user-a",
    sharing_decided_at: datetime | None = None,
) -> Source:
    return Source(
        source_namespace=namespace,
        source_id=source_id,
        revision=revision,
        upload_id=upload_id,
        file_number=file_number,
        sha256=sha256(body.encode("utf-8")).hexdigest(),
        status=status,  # type: ignore[arg-type]
        drive_file_id=drive_file_id,
        sharing=sharing,
        sharing_decided_at=sharing_decided_at or datetime(2026, 12, 28, tzinfo=UTC),
        uploaded_by=uploaded_by,
        sharing_decided_by=sharing_decided_by,
    )


def _merge(state: State, update: Update) -> State:
    return cast(State, {**state, **update})


def _replace_binding_field(binding: ModelBinding, field_name: str, value: str) -> ModelBinding:
    if field_name == "model_name":
        return replace(binding, model_name=value)
    if field_name == "service":
        return replace(binding, service=value)
    return replace(binding, project=value)


def _state(
    run_id: str = "run-1", topic_id: str = "volume", source_ref: str = "upload/S01@r1"
) -> State:
    return {
        "run_id": run_id,
        "dedup_key": run_id,
        "config_rev": "1",
        "topic_id": topic_id,
        "source_refs": [source_ref],
    }


@dataclass
class ScriptedLLM:
    handler: Callable[[str], str]
    prompts: list[str] = field(default_factory=list)
    after_call: Callable[[], None] = lambda: None

    def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        reply = self.handler(prompt)
        self.after_call()
        return reply


@dataclass
class MemoryFiles:
    raw_tils: dict[str, tuple[str, str]] = field(default_factory=dict)
    docs: dict[str, dict[str, Any]] = field(default_factory=dict)
    seq: int = 0

    def read_til(self, file_id: str, expected_sha256: str, sharing: Sharing) -> str:
        if sharing != "ALLOWED":
            raise ManualRequiredError("공유가 허용되지 않았습니다.")
        body, digest = self.raw_tils[file_id]
        if digest != expected_sha256:
            raise ManualRequiredError("원문 해시가 다릅니다.")
        return body

    def new_file_id(self) -> str:
        self.seq += 1
        return f"drive-draft-{self.seq}"

    def save_document(
        self,
        content: bytes,
        expected_sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        assert sha256(content).hexdigest() == expected_sha256
        entry = {"content": content, "kind": kind, "folder_id": folder_id, "name": name}
        existing = self.docs.setdefault(file_id, entry)
        assert existing == entry

    def check_document(
        self,
        expected_sha256: str,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        file_id: str,
    ) -> None:
        content = self.read_document(kind=kind, folder_id=folder_id, name=name, file_id=file_id)
        if sha256(content).hexdigest() != expected_sha256:
            raise ManualRequiredError("문서 내용이 다릅니다.")

    def read_document(
        self, *, kind: DocumentKind, folder_id: str, name: str, file_id: str
    ) -> bytes:
        entry = self.docs.get(file_id)
        expected = {"kind": kind, "folder_id": folder_id, "name": name}
        if entry is None or {k: entry[k] for k in expected} != expected:
            raise ManualRequiredError("문서를 찾을 수 없습니다.")
        data = entry["content"]
        assert isinstance(data, bytes)
        return data

    def save_video(self, video: Path, expected_sha256: str, run_id: str, version: int) -> str:
        raise NotImplementedError

    def move_video(
        self, file_id: str, expected_sha256: str, run_id: str, version: int, folder: VideoFolder
    ) -> None:
        raise NotImplementedError

    def trash_video(self, file_id: str, expected_sha256: str, run_id: str, version: int) -> None:
        raise NotImplementedError


@dataclass
class MemoryLedger:
    sources: dict[tuple[str, str, str], Source] = field(default_factory=dict)
    docs: dict[tuple[str, int], Issued] = field(default_factory=dict)
    doc_requests: dict[str, tuple[str, int]] = field(default_factory=dict)
    next_version: dict[str, int] = field(default_factory=dict)
    topic_to_doc: dict[str, str] = field(default_factory=dict)
    work: dict[str, resources.Record] = field(default_factory=dict)
    evaluations: dict[str, TilEvaluation] = field(default_factory=dict)
    seq: int = 0

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(uploads, "find", self.find_source)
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

    def find_source(self, namespace: str, source_id: str, revision: str) -> Source | None:
        return self.sources.get((namespace, source_id, revision))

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
        files: MemoryFiles,
        content: bytes,
        *,
        kind: DocumentKind,
        folder_id: str,
        name: str,
        resource_type: str,
        target_id: str,
        version: int,
        run_id: str,
    ) -> str:
        digest = sha256(content).hexdigest()
        file_id = files.new_file_id()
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


@dataclass
class PipelineHarness:
    nodes: TilNodes
    files: MemoryFiles
    ledger: MemoryLedger
    author_llm: ScriptedLLM
    evaluator_llm: ScriptedLLM
    contributor_names: dict[str, str]


def _default_author(prompt: str) -> str:
    return json.dumps(_draft_payload(), ensure_ascii=False)


def _default_evaluator(prompt: str) -> str:
    if prompt.startswith(review_node.COMPARE):
        requests = json.loads(prompt.split(INPUT_MARKER, 1)[1])["requests"]
        fixed = [{"request_id": r["request_id"], "fixed": True} for r in requests]
        return json.dumps(
            {"requests": fixed, "preserved": True, "new_error": False}, ensure_ascii=False
        )
    return json.dumps(_judge_payload(prompt), ensure_ascii=False)


def _build_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    source: Source | None = None,
    body: str = BODY,
    author_handler: Callable[[str], str] = _default_author,
    evaluator_handler: Callable[[str], str] = _default_evaluator,
    allow_decider: Callable[[Source], bool] | None = None,
) -> PipelineHarness:
    record = source or _make_source(body=body)
    files = MemoryFiles(
        raw_tils={record.drive_file_id: (body, record.sha256)} if record.drive_file_id else {}
    )
    ledger = MemoryLedger(
        sources={(record.source_namespace, record.source_id, record.revision): record}
    )
    ledger.install(monkeypatch)
    author_llm = ScriptedLLM(author_handler)
    evaluator_llm = ScriptedLLM(evaluator_handler)
    names = {record.uploaded_by: "초기작성자"}
    nodes = build_til_nodes(
        files=files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda topic_id: "docker",
        contributor=lambda user_id: names[user_id],
        author=ModelBinding(
            llm=author_llm,
            model_name="tera-writer",
            service=AUTHOR_DEST[0],
            project=AUTHOR_DEST[1],
        ),
        evaluator=ModelBinding(
            llm=evaluator_llm,
            model_name="sol-judge",
            service=EVAL_DEST[0],
            project=EVAL_DEST[1],
        ),
        approved_destinations=APPROVED,
        allow_decider=allow_decider,
    )
    return PipelineHarness(
        nodes=nodes,
        files=files,
        ledger=ledger,
        author_llm=author_llm,
        evaluator_llm=evaluator_llm,
        contributor_names=names,
    )


def _dummy_binding(
    model_name: str,
    service: str = AUTHOR_DEST[0],
    project: str = AUTHOR_DEST[1],
) -> ModelBinding:
    return ModelBinding(
        llm=ScriptedLLM(lambda prompt: "{}"),
        model_name=model_name,
        service=service,
        project=project,
    )


# ---- 설정·모델 분리·승인 목적지 검증 ----


def test_model_from_env_reads_tera_and_sol_with_trace_none_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    monkeypatch.setenv("LLM_MODEL_SOL", "sol-v1")
    calls: list[tuple[str, str, Step | None]] = []

    def fake_make_llm(tier: str, *, project: str, trace: Step | None = None) -> ScriptedLLM:
        calls.append((tier, project, trace))
        return ScriptedLLM(lambda prompt: f"{tier}-reply")

    tera = model_from_env("TERA", project="til-author", make_llm=fake_make_llm)
    sol = model_from_env("SOL", project="til-eval", make_llm=fake_make_llm)

    assert (tera.service, tera.project, tera.model_name) == ("openai", "til-author", "tera-v1")
    assert (sol.service, sol.project, sol.model_name) == ("openai", "til-eval", "sol-v1")
    assert calls == [("TERA", "til-author", None), ("SOL", "til-eval", None)]


def test_model_from_env_forwards_explicit_trace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    seen: list[tuple[str, Step | None]] = []

    def fake_make_llm(tier: str, *, project: str, trace: Step | None = None) -> ScriptedLLM:
        seen.append((tier, trace))
        return ScriptedLLM(lambda prompt: "{}")

    model_from_env("TERA", project="til-author", trace="refine-til", make_llm=fake_make_llm)
    assert seen == [("TERA", "refine-til")]


@contextmanager
def _rejecting_server() -> Iterator[tuple[str, list[str | None]]]:
    """받은 요청의 프로젝트 헤더를 적고 401로 거절하는 로컬 서버."""
    seen: list[str | None] = []

    class Rejecting(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            seen.append(self.headers["OpenAI-Project"])
            self.send_error(401)

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with HTTPServer(("127.0.0.1", 0), Rejecting) as server:
        Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
        server.shutdown()


@pytest.fixture
def openai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_API_KEY", "fake-value-1234")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    for name in ("OPENAI_API_BASE", "OPENAI_BASE_URL", "LANGSMITH_GATEWAY"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures("openai_env")
def test_model_from_env_sends_the_checked_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """허용 목록과 대조한 프로젝트가 실제 요청에 실리고, 서버가 거절하면 멈춘다."""
    monkeypatch.setenv("OPENAI_PROJECT_ID", "other-project")
    with _rejecting_server() as (url, seen):
        monkeypatch.setattr("adapters.llm.OPENAI_URL", url)
        monkeypatch.setenv("OPENAI_BASE_URL", url)
        binding = model_from_env("TERA", project="til-author")
        with pytest.raises(FatalError):
            binding.llm.generate("질문")
    assert seen == ["til-author"]


@pytest.mark.usefixtures("openai_env")
def test_model_from_env_goes_only_to_openai() -> None:
    llm = get_llm("TERA", "til-author")
    assert isinstance(llm, ChatOpenAI)
    assert str(llm.root_client.base_url) == "https://api.openai.com/v1/"


@pytest.mark.usefixtures("openai_env")
@pytest.mark.parametrize("name", ["OPENAI_API_BASE", "OPENAI_BASE_URL", "LANGSMITH_GATEWAY"])
def test_model_from_env_never_reaches_another_address(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    with _rejecting_server() as (url, seen):
        monkeypatch.setenv(name, url)
        monkeypatch.setenv("LANGSMITH_GATEWAY_API_KEY", "fake-value-5678")
        with pytest.raises(FatalError, match="접속 주소") as caught:
            model_from_env("TERA", project="til-author").llm.generate("질문")
        assert url not in str(caught.value)
    assert seen == []


def test_model_from_env_stops_when_project_cannot_be_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_API_KEY", "fake-value-1234")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    with pytest.raises(FatalError, match="프로젝트를 지정할 수 없는"):
        model_from_env("TERA", project="til-author")


@pytest.mark.parametrize("missing", ["LLM_PROVIDER", "LLM_MODEL_TERA"])
def test_model_from_env_missing_env_raises_fatal(
    monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    monkeypatch.delenv(missing, raising=False)

    with pytest.raises(FatalError):
        model_from_env("TERA", project="til-author", make_llm=lambda *a, **kw: ScriptedLLM(str))


@pytest.mark.parametrize("bad", ["", "   ", "a b", " leading", "trailing "])
@pytest.mark.parametrize("field_name", ["LLM_PROVIDER", "LLM_MODEL_TERA", "project"])
def test_model_from_env_rejects_blank_or_whitespace(
    monkeypatch: pytest.MonkeyPatch, field_name: str, bad: str
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    project = "til-author"
    if field_name == "project":
        project = bad
    else:
        monkeypatch.setenv(field_name, bad)
    called = False

    def fake_make_llm(tier: str, *, project: str, trace: Step | None = None) -> ScriptedLLM:
        nonlocal called
        called = True
        return ScriptedLLM(str)

    with pytest.raises(FatalError):
        model_from_env("TERA", project=project, make_llm=fake_make_llm)
    assert called is False


@pytest.mark.parametrize(
    ("author_name", "eval_name"),
    [("gpt-5", "gpt-5"), ("GPT-5", "gpt-5"), ("Gpt-5", "gPt-5")],
)
def test_build_til_nodes_rejects_same_model_case_insensitively(
    tmp_path: Path, author_name: str, eval_name: str
) -> None:
    with pytest.raises(FatalError, match="초안을 쓴 모델로 평가할 수 없습니다."):
        build_til_nodes(
            files=MemoryFiles(),
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=tmp_path / "runtime",
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "이름",
            author=_dummy_binding(author_name, *AUTHOR_DEST),
            evaluator=_dummy_binding(eval_name, *EVAL_DEST),
            approved_destinations=APPROVED,
        )


@pytest.mark.parametrize(
    ("author_dest", "eval_dest", "approved"),
    [
        (("other", "p"), EVAL_DEST, APPROVED),
        (AUTHOR_DEST, ("other", "p"), APPROVED),
        (AUTHOR_DEST, EVAL_DEST, frozenset()),
    ],
)
def test_build_til_nodes_rejects_unapproved_destination(
    tmp_path: Path,
    author_dest: tuple[str, str],
    eval_dest: tuple[str, str],
    approved: frozenset[tuple[str, str]],
) -> None:
    with pytest.raises(FatalError, match="승인되지 않은 외부 AI 전송 대상입니다."):
        build_til_nodes(
            files=MemoryFiles(),
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=tmp_path / "runtime",
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "이름",
            author=_dummy_binding("tera-v1", *author_dest),
            evaluator=_dummy_binding("sol-v1", *eval_dest),
            approved_destinations=approved,
        )


@pytest.mark.parametrize(
    "target",
    [
        "drafts_folder_id",
        "author.model_name",
        "author.service",
        "author.project",
        "evaluator.model_name",
        "evaluator.service",
        "evaluator.project",
    ],
)
@pytest.mark.parametrize("bad", ["", "   ", "a b"])
def test_build_til_nodes_rejects_blank_or_whitespace_fields(
    tmp_path: Path, target: str, bad: str
) -> None:
    folder_id = bad if target == "drafts_folder_id" else DRAFTS_FOLDER
    author = _dummy_binding("tera-v1", *AUTHOR_DEST)
    evaluator = _dummy_binding("sol-v1", *EVAL_DEST)
    if target.startswith("author."):
        author = _replace_binding_field(author, target.removeprefix("author."), bad)
    elif target.startswith("evaluator."):
        evaluator = _replace_binding_field(evaluator, target.removeprefix("evaluator."), bad)

    with pytest.raises(FatalError):
        build_til_nodes(
            files=MemoryFiles(),
            drafts_folder_id=folder_id,
            runtime_folder=tmp_path / "runtime",
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "이름",
            author=author,
            evaluator=evaluator,
            approved_destinations=APPROVED,
        )


def test_build_til_nodes_from_env_uses_tera_and_sol_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL_TERA", "tera-v1")
    monkeypatch.setenv("LLM_MODEL_SOL", "sol-v1")
    calls: list[tuple[str, str, Step | None]] = []

    def fake_make_llm(tier: str, *, project: str, trace: Step | None = None) -> ScriptedLLM:
        calls.append((tier, project, trace))
        return ScriptedLLM(lambda prompt: "{}")

    nodes = build_til_nodes_from_env(
        files=MemoryFiles(),
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=tmp_path / "runtime",
        category=lambda topic_id: "docker",
        contributor=lambda user_id: "이름",
        author_project=AUTHOR_DEST[1],
        evaluator_project=EVAL_DEST[1],
        approved_destinations=APPROVED,
        make_llm=fake_make_llm,
    )

    assert calls == [("TERA", "til-author", None), ("SOL", "til-eval", None)]
    assert (nodes.refine.model.service, nodes.refine.model.project) == AUTHOR_DEST
    assert (nodes.review.model.service, nodes.review.model.project) == EVAL_DEST
    assert (nodes.review.author, nodes.review.evaluator) == ("tera-v1", "sol-v1")


def test_build_til_nodes_from_env_rejects_same_model_and_unapproved_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL_TERA", "shared-model")
    monkeypatch.setenv("LLM_MODEL_SOL", "SHARED-MODEL")
    with pytest.raises(FatalError, match="초안을 쓴 모델로 평가할 수 없습니다."):
        build_til_nodes_from_env(
            files=MemoryFiles(),
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=tmp_path / "runtime",
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "이름",
            author_project=AUTHOR_DEST[1],
            evaluator_project=EVAL_DEST[1],
            approved_destinations=APPROVED,
            make_llm=lambda *a, **kw: ScriptedLLM(str),
        )

    monkeypatch.setenv("LLM_MODEL_SOL", "sol-v1")
    with pytest.raises(FatalError, match="승인되지 않은 외부 AI 전송 대상입니다."):
        build_til_nodes_from_env(
            files=MemoryFiles(),
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=tmp_path / "runtime",
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "이름",
            author_project=AUTHOR_DEST[1],
            evaluator_project="unapproved",
            approved_destinations=APPROVED,
            make_llm=lambda *a, **kw: ScriptedLLM(str),
        )


def test_build_til_nodes_passes_allow_decider_or_uses_fail_closed_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cross_user = _make_source(uploaded_by="user-a", sharing_decided_by="user-b")
    default_h = _build_harness(tmp_path / "default", monkeypatch, source=cross_user)
    with pytest.raises(ManualRequiredError):
        default_h.nodes.refine(_state())
    assert not default_h.author_llm.prompts and not default_h.files.docs

    allowed_h = _build_harness(
        tmp_path / "custom",
        monkeypatch,
        source=cross_user,
        allow_decider=lambda src: src.sharing_decided_by == "user-b",
    )
    p01_out = allowed_h.nodes.refine(_state())
    assert p01_out["draft_ref"] == "TIL-DOC-001@1"
    assert len(allowed_h.author_llm.prompts) == 1


# ---- 4모듈 전체 종단 통합 시험 (Postgres 없음) ----


def test_end_to_end_happy_path_p01_to_p02(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    h = _build_harness(tmp_path, monkeypatch)
    s = _state()
    p01_out = h.nodes.refine(s)
    assert p01_out["draft_ref"] == "TIL-DOC-001@1"
    assert p01_out["evidence_refs"] == ["EV-01"]

    p02_out = h.nodes.review(_merge(s, p01_out))
    (stored,) = h.files.docs.values()
    expected_sha = sha256(stored["content"]).hexdigest()
    (kept,) = h.ledger.evaluations.values()

    assert p02_out["til_status"] == "READY"
    assert p02_out["normalized_ref"] == "TIL-DOC-001@1"
    assert p02_out["til_sha256"] == expected_sha
    assert p02_out["til_evaluation_id"] == kept.evaluation_id
    assert (kept.evaluator, kept.decision, kept.release) == ("sol-judge", "READY", "CLEAR")
    assert len(h.author_llm.prompts) == 1
    assert len(h.evaluator_llm.prompts) == 1
    assert len(h.files.docs) == 1


def test_end_to_end_one_time_rewrite_to_ready_v2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def author(prompt: str) -> str:
        if refine_node.REVISE in prompt:
            return json.dumps(
                _draft_payload(facts=[_draft_payload()["facts"][1]]), ensure_ascii=False
            )
        return json.dumps(_draft_payload(), ensure_ascii=False)

    def evaluator(prompt: str) -> str:
        if prompt.startswith(review_node.COMPARE):
            return _default_evaluator(prompt)
        if "컨테이너 내부의 파일은 사라진다." in prompt:
            return json.dumps(_judge_payload(prompt, f1={"support": "MISSING"}), ensure_ascii=False)
        return json.dumps(_judge_payload(prompt), ensure_ascii=False)

    h = _build_harness(tmp_path, monkeypatch, author_handler=author, evaluator_handler=evaluator)
    s = _state()
    p02_out = h.nodes.review(_merge(s, h.nodes.refine(s)))

    assert p02_out["til_status"] == "READY"
    assert p02_out["normalized_ref"] == "TIL-DOC-001@2"
    assert len(h.author_llm.prompts) == 2
    assert len(h.evaluator_llm.prompts) == 3
    assert len(h.files.docs) == 2
    assert len(h.ledger.evaluations) == 2
    by_version = {ev.version: ev for ev in h.ledger.evaluations.values()}
    assert by_version[1].decision == "HOLD"
    assert by_version[2].compared_evaluation_id == by_version[1].evaluation_id
    assert by_version[2].decision == "READY"
    assert by_version[2].adopted is True


def test_end_to_end_cross_user_allowed_blocks_before_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cross_user = _make_source(uploaded_by="user-a", sharing="ALLOWED", sharing_decided_by="user-b")
    h = _build_harness(tmp_path, monkeypatch, source=cross_user)
    s = _state()
    # LoadTopic은 ALLOWED라 통과하고, RefineNode 내부 TilPreflight가 LLM 호출 전에 차단해야 한다
    loaded = h.nodes.load(s)
    assert len(loaded.sources) == 1
    with pytest.raises(ManualRequiredError):
        h.nodes.refine(s)
    assert not h.author_llm.prompts
    assert not h.evaluator_llm.prompts
    assert not h.files.docs


def test_end_to_end_mid_run_contributor_rename_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _build_harness(tmp_path, monkeypatch)
    s = _state()
    s = _merge(s, h.nodes.refine(s))
    # P01 이후 P02 전에 작성자 표시 이름이 바뀌어도 초안 작성 시점 이름으로 계속 대조한다
    h.contributor_names["user-a"] = "변경된이름"

    p02_out = h.nodes.review(s)
    assert p02_out["til_status"] == "READY"
    assert p02_out["normalized_ref"] == "TIL-DOC-001@1"
    (stored,) = h.files.docs.values()
    text = stored["content"].decode("utf-8")
    assert "초기작성자" in text and "변경된이름" not in text


@pytest.mark.parametrize(
    "leak",
    [
        "문의 alice@example.com",
        "카드 https://app.notion.com/p/" + "0" * 32,
        '설정 {"api_' + 'token": "' + "dummy_" + 'value"}',
    ],
)
def test_end_to_end_sensitive_raw_input_blocks_p01_with_zero_llm_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, leak: str
) -> None:
    dirty_body = f"{BODY}{leak}\n"
    h = _build_harness(tmp_path, monkeypatch, body=dirty_body)
    with pytest.raises(ManualRequiredError):
        h.nodes.refine(_state())
    assert not h.author_llm.prompts
    assert not h.evaluator_llm.prompts
    assert not h.files.docs


def test_end_to_end_escaped_env_secret_in_raw_input_blocks_p01(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret_val = 'fake"quoted' + "\\value-" + "998877"
    monkeypatch.setenv("TEST_PIPE_SECRET", secret_val)
    dirty_body = f"{BODY}{secret_val}\n"
    h = _build_harness(tmp_path, monkeypatch, body=dirty_body)
    with pytest.raises(ManualRequiredError):
        h.nodes.refine(_state())
    assert not h.author_llm.prompts
    assert not h.evaluator_llm.prompts
    assert not h.files.docs


def test_end_to_end_sensitive_llm_output_blocks_may_save_with_zero_drive_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def leaky_author(prompt: str) -> str:
        payload = _draft_payload(reason="참고 alice@example.com [EV-01]")
        return json.dumps(payload, ensure_ascii=False)

    h = _build_harness(tmp_path, monkeypatch, author_handler=leaky_author)
    with pytest.raises(ManualRequiredError):
        h.nodes.refine(_state())
    assert len(h.author_llm.prompts) == 1
    assert not h.evaluator_llm.prompts
    assert not h.files.docs


def test_as_graph_nodes_runs_in_build_graph_with_in_memory_saver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = _build_harness(tmp_path, monkeypatch)
    til_nodes = h.nodes.as_graph_nodes()
    assert set(til_nodes) == {"P01", "P02"}
    calls: list[str] = []

    def stub(name: str, result: Update) -> Node:
        def run(s: State) -> Update:
            calls.append(name)
            return result

        return run

    nodes: dict[str, Node] = {name: stub(name, {}) for name in NODES}
    nodes["A01"] = stub("A01", {"intake": "NEW"})
    nodes["P04"] = stub("P04", {"expected": ["a@1", "b@1", "c@1"], "phase": "GENERAL"})

    def e01(s: State) -> Update:
        calls.append("E01")
        return {
            "results": {
                key: {
                    "candidate_id": key.split("@")[0],
                    "revision": 1,
                    "evaluation_id": f"ev-{key}",
                    "score": None,
                    "verdict": "HOLD",
                }
                for key in s["expected"]
            }
        }

    nodes["E01"] = e01
    nodes.update(til_nodes)

    def check_adoption(s: State) -> AdoptionCheck:
        calls.append("ADOPT")
        return {
            "result": "ADOPTED",
            "evaluation_id": s["til_evaluation_id"],
            "sha256": s["til_sha256"],
            "basis_sha256": "0" * 64,
            "basis": None,
            "reason": "",
        }

    graph = build_graph(
        nodes,
        judge=lambda s, key, row: "PASS",
        can_override=lambda s, key: False,
        can_produce=lambda s: False,
        reevaluated=lambda s: {},
        check_adoption=check_adoption,
        save_adoption=lambda target: None,
        checkpointer=InMemorySaver(),
    )
    result = graph.invoke(_state(), {"configurable": {"thread_id": "run-1"}})

    assert calls == ["A01", "ADOPT", "P04", "E01"]
    assert result["til_status"] == "READY"
    assert result["normalized_ref"] == "TIL-DOC-001@1"
    assert result["til_adoption"] == "ADOPTED"
    assert len(h.author_llm.prompts) == 1
    assert len(h.evaluator_llm.prompts) == 1


# ---- 진짜 PostgreSQL 종단 연동 시험 (CI 전용) ----


@needs_db
def test_db_backed_til_pipeline_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    migrate.run()
    code = "T" + os.urandom(4).hex().upper()
    monkeypatch.setitem(CATEGORIES, "docker", code)
    user_id = f"user-{code.lower()}"
    run_id = f"{code.lower()}-1"
    topic_id = code.lower()
    body = f"# 볼륨 {user_id}\n\n컨테이너를 지우면 내부 파일도 사라진다.\nnamed volume은 남는다.\n"
    raw_file = NewFile("til.md", body.encode("utf-8"), "ALLOWED")
    assert raw_file.sha256 is not None
    files = MemoryFiles(raw_tils={f"{user_id}-raw": (body, raw_file.sha256)})
    author_llm = ScriptedLLM(_default_author)
    evaluator_llm = ScriptedLLM(_default_evaluator)

    with connect() as conn:
        conn.execute(
            "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
            (user_id, f"{user_id}@example.com", user_id),
        )
    try:
        uploaded = uploads.add(f"{user_id}-up", user_id, [raw_file])[0]
        assert uploaded is not None
        uploads.saved(uploaded, f"{user_id}-raw")
        run_records.set_status(run_id, "DRAFT")

        nodes = build_til_nodes(
            files=files,
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=tmp_path / "runtime",
            category=lambda tid: "docker",
            contributor=lambda uid: "DB작성자",
            author=ModelBinding(
                llm=author_llm,
                model_name="tera-db",
                service=AUTHOR_DEST[0],
                project=AUTHOR_DEST[1],
            ),
            evaluator=ModelBinding(
                llm=evaluator_llm,
                model_name="sol-db",
                service=EVAL_DEST[0],
                project=EVAL_DEST[1],
            ),
            approved_destinations=APPROVED,
        )
        source_ref = f"upload/{uploaded.source_id}@{uploaded.revision}"
        s = _state(run_id=run_id, topic_id=topic_id, source_ref=source_ref)
        p02_out = nodes.review(_merge(s, nodes.refine(s)))

        assert p02_out["til_status"] == "READY"
        assert p02_out["normalized_ref"].startswith(f"TIL-{code}-")
        assert p02_out["normalized_ref"].endswith("@1")
        with connect() as conn:
            saved_eval = til_evaluations.read(conn, p02_out["til_evaluation_id"])
            assert saved_eval is not None
            assert (saved_eval.run_id, saved_eval.evaluator, saved_eval.decision) == (
                run_id,
                "sol-db",
                "READY",
            )
            doc = documents.read(saved_eval.document_id, saved_eval.version)
            assert doc is not None and doc.status == "STORED"
            req_row = conn.execute(
                "select 1 from document_version_requests where document_id = %s and version = %s",
                (saved_eval.document_id, saved_eval.version),
            ).fetchone()
            assert req_row is not None
            res = resources.read(
                resources.operation_key(
                    "drive", "til_normalized", saved_eval.document_id, saved_eval.version
                )
            )
            assert res is not None and res.status == "DONE"
    finally:
        with connect() as conn:
            conn.execute("delete from til_evaluations where run_id = %s", (run_id,))
            conn.execute("delete from external_resources where run_id = %s", (run_id,))
            conn.execute(
                "delete from document_version_requests where document_id like %s",
                (f"TIL-{code}%",),
            )
            conn.execute(
                "delete from document_versions where document_id like %s",
                (f"TIL-{code}%",),
            )
            conn.execute(
                "delete from document_registry where document_id like %s",
                (f"TIL-{code}%",),
            )
            conn.execute("delete from workflow_runs where run_id = %s", (run_id,))
            conn.execute("delete from uploaded_files where uploaded_by = %s", (user_id,))
            conn.execute("delete from users where user_id = %s", (user_id,))


def test_build_til_nodes_uses_contributor_name_by_default() -> None:
    files = cast(Any, object())
    author = ModelBinding(cast(Any, object()), "tera", *AUTHOR_DEST)
    evaluator = ModelBinding(cast(Any, object()), "sol", *EVAL_DEST)
    nodes = build_til_nodes(
        files=files,
        drafts_folder_id=DRAFTS_FOLDER,
        runtime_folder=Path("."),
        category=CATEGORIES.__getitem__,
        author=author,
        evaluator=evaluator,
        approved_destinations=APPROVED,
    )
    assert nodes.load.contributor is contributor_name

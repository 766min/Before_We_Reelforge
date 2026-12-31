"""P01이 실제로 만든 초안을 판정한다. AI와 Drive, 업로드 기록만 가짜다."""

import json
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import ANY

import jsonschema  # type: ignore[import-untyped]
import pytest
import yaml  # type: ignore[import-untyped]
from test_graph import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    Run,
)
from test_graph import checked as adoption
from test_refine_node import (  # type: ignore[import-not-found]
    BODY,
    SCHEMA,
    Killed,
    World,
    allow,
    checked,
    evidence,
    raw,
    saved,
    state,
    world,
    written,
)

from adapters import documents, resources, til_evaluations
from adapters.db import connect
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.tracing import TraceScope
from reelforge import refine_node, review_node
from reelforge.contracts.documents import DocumentRef
from reelforge.evaluation import til
from reelforge.original_comparison import Clearance, ComparisonCheck
from reelforge.refine_node import RawTopic, RefineModel
from reelforge.review_node import ReviewNode, _parse
from reelforge.state import AdoptionCheck, AdoptionTarget, State

__all__ = ["saved", "world"]  # fixture
needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
posix = pytest.mark.skipif(sys.platform == "win32", reason="macOS와 Linux 권한 전용")
REF = DocumentRef(document_id="TIL-DOC-001", version=1)


def clear(
    text: str, *, evaluation_id: str, sources: Any, draft: Any, service: str, project: str
) -> Clearance:
    values: dict[str, Any] = {
        "comparison_id": evaluation_id,
        "service": service,
        "project": project,
    }
    fields = ("originals", "draft", "items", "previous", "requests", "revised")
    first = checked(sources[0][0], service=service, project=project)
    base = first.model_dump(exclude={"source"}) | values | {"allowed_fields": fields}
    originals = [ComparisonCheck(**base, source=ref, file=file) for ref, file in sources]
    target = {
        "purpose": "EVALUATE_TIL",
        "target_id": draft.document_id,
        "version": draft.version,
        "file": draft,
    }
    return Clearance(evaluation_id, (*originals, ComparisonCheck(**(base | target))))


def cite(source: int = 1, first: int = 3, last: int = 4) -> dict[str, int]:
    return {"source": source, "first_line": first, "last_line": last}


def judged(prompt: str, **change: Any) -> dict[str, Any]:
    """모두 지지한다는 답. change의 키는 answer나 사실 번호(f1)다."""
    items = json.loads(prompt.split("## 입력\n\n")[1])["items"]
    ready = {"basis": "DOCUMENT", "support": "SUPPORTED", "cited": [cite()]}
    names = ["answer", *(f"f{n}" for n in range(1, len(items)))]
    claims = [
        {"item": item, **ready, **change.get(name, {})}
        for item, name in zip(items, names, strict=True)
    ]
    return {"claims": claims, "others": [], "answers_one_question": True}


def numbers(prompt: str, text: str) -> list[int]:
    """보낸 초안에서 이 글이 있는 줄 번호."""
    lines = json.loads(prompt.split("## 입력\n\n")[1])["draft"]
    return [int(line.split(": ")[0]) for line in lines if text in line]


@dataclass
class Review:
    """P02의 가짜 바깥. world는 P01과 함께 쓰는 원문과 Drive다."""

    world: World
    s: State
    answer: Callable[[str], Any] = judged
    asked: list[str] = field(default_factory=list)
    scopes: list[TraceScope] = field(default_factory=list)
    check: Callable[..., Clearance] = clear
    after_ask: Callable[[], None] = lambda: None
    compared: dict[str, Any] = field(default_factory=dict)  # 비교한 답에서 바꿀 값

    @property
    def node(self) -> ReviewNode:
        return ReviewNode(
            refine=self.world.node,
            check=self.check,
            model=RefineModel(self, "ai", "p"),
            author="writer",
            evaluator="judge",
        )

    def generate(self, prompt: str) -> str:
        self.asked.append(prompt)
        if prompt.startswith(review_node.COMPARE):
            asked = json.loads(prompt.split("## 입력\n\n")[1])["requests"]
            fixed = [{"request_id": each["request_id"], "fixed": True} for each in asked]
            found: Any = {"requests": fixed, "preserved": True, "new_error": False, **self.compared}
        else:
            found = self.answer(prompt)
        self.after_ask()
        return found if isinstance(found, str) else json.dumps(found)

    def generate_traced(self, prompt: str, scope: TraceScope) -> str:
        self.scopes.append(scope)
        return self.generate(prompt)

    @property
    def kept(self) -> list[TilEvaluation]:
        with connect() as conn:
            ids = conn.execute(
                "select evaluation_id from til_evaluations where run_id = %s", (self.s["run_id"],)
            ).fetchall()
            found = [til_evaluations.read(conn, evaluation_id) for (evaluation_id,) in ids]
        return [each for each in found if each]

    @property
    def ref(self) -> DocumentRef:
        document_id, version = self.s["draft_ref"].split("@")
        return DocumentRef(document_id=document_id, version=int(version))

    @property
    def file(self) -> dict[str, Any]:
        (found,) = self.world.drive.values()
        return dict(found)

    def rewrite(self, old: str, new: str) -> None:
        """기록까지 맞는, 내용만 다른 초안."""
        text = self.file["content"].decode()
        assert old in text
        content = text.replace(old, new).encode()
        self.world.drive[self.file["file_id"]]["content"] = content
        with connect() as conn:
            conn.execute(
                "update external_resources set content_hash = %s where operation_key = %s",
                (sha256(content).hexdigest(), self.key),
            )

    @property
    def key(self) -> str:
        return str(
            resources.operation_key(
                "drive", "til_normalized", self.ref.document_id, self.ref.version
            )
        )

    def status(self) -> str:
        found = resources.read(self.key)
        assert found
        return found.status

    def refused(self, error: type[Exception] = ManualRequiredError, asked: int = 0) -> str:
        with pytest.raises(error) as caught:
            self.node(self.s)
        assert len(self.asked) == len(self.scopes) == asked and not self.kept
        assert "비밀문장" not in str(caught.value)
        return str(caught.value)


@pytest.fixture
def stored(saved: World, made_runs: list[str]) -> Iterator[World]:
    yield saved
    with connect() as conn:
        conn.execute("delete from til_evaluations where run_id = any(%s)", (made_runs,))


def drafted(world: World, run_id: str) -> Review:
    """P01까지 끝난 실행."""
    s: State = state(world, run_id)
    s.update(world.node(s))
    return Review(world, s)


@pytest.fixture
def review(stored: World, made_runs: list[str]) -> Review:
    return drafted(stored, made_runs[0])


# ---- 초안 읽기 ----


def markdown(topic: RawTopic, **change: Any) -> str:
    draft = refine_node._Written.model_validate_json(json.dumps(written(**change)))
    local = refine_node._Local(basis="b", created_at="2026-12-28", written=draft)
    return refine_node._markdown(REF, "volume", topic, local)


TOPIC = RawTopic(category="docker", sources=(raw(),))


@pytest.mark.parametrize(
    "text",
    ["a|b", "|a|", "a | b", r"a \| b", "끝 \\", r"\\|", "| ref | text |", "여러\n줄", "a \\ | b"],
)
def test_fact_text_comes_back_exactly(text: str) -> None:
    facts = [{"text": text, "evidence": ["EV-01"]}, {"text": "둘째", "evidence": ["EV-01"]}]
    draft = _parse(markdown(TOPIC, facts=facts, answer=text).encode(), REF, "volume", TOPIC)
    flat = " ".join(text.split())
    assert draft.items == {"answer": flat, "TIL-DOC-001@1#1": flat, "TIL-DOC-001@1#2": "둘째"}
    assert draft.question == "컨테이너를 지우면 어떤 파일이 남을까?"
    assert draft.conditions == "내용 [EV-01]"
    assert "작성자1" not in "\n".join(draft.lines)  # 머리말의 이름은 보내지 않는다


def test_prose_cannot_pose_as_the_conditions() -> None:
    fake = "## 적용 조건 및 예외\n- 적용 조건 · 가짜"
    draft = _parse(markdown(TOPIC, synthesis=fake).encode(), REF, "volume", TOPIC)
    assert draft.conditions == "내용 [EV-01]"


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("TIL-DOC-001@1#2 |", "TIL-DOC-001@1#3 |"),
        ("TIL-DOC-001@1#2 |", "TIL-DOC-001@1#1 |"),
        ("TIL-DOC-001@1#2 |", "TIL-DOC-001@2#2 |"),
        ("남는다. | EV-01 |", "남는다. | EV-09 |"),
        ("남는다. | EV-01 |", "남는다. | EV-01 | 더 |"),
        ("남는다. | EV-01 |", "남는다. |"),
        ("- til_version · TIL-DOC-001@1", "- til_version · TIL-DOC-001@2"),
        ("| ref | text |", "| ref | 내용 |"),
        ("- 주제 ID(topic_id) · ", "- 주제 · "),
        ("- topic · ", "- topic · 다른 "),
        ("- answer · ", "- answer: "),
        ("## 콘티 인계용 공통 학습 자료\n\n-", "## 콘티 인계용\n\n-"),
        ("## P01·P02", "## 콘티 인계용 공통 학습 자료\n\n## P01·P02"),
        ("- 적용 조건 · ", "- 조건 · "),
        ('document_id: "TIL-DOC-001"', 'document_id: "TIL-DOC-002"'),
        ("\nversion: 1\n", "\nversion: 2\n"),
        ("\nversion: 1\n", '\nversion: "1"\n'),
        ('topic_id: "volume"', 'topic_id: "other"'),
        ('category: "docker"', 'category: "rag"'),
        ('source_namespace: "team"', 'source_namespace: "other"'),
        ('"revision": "r1"', '"revision": "r2"'),
        ('"source_id": "S01"', '"source_id": "S02"'),
        ('source_refs: [{"source_id": "S01"', 'source_refs: [{"source_id": "S02"'),
        ('"EV-01", "source_id": "S01"', '"EV-01", "source_id": "S02"'),
        ("3~4행", "3~9행"),
        ("3~4행", "2~4행"),
        ("3~4행", "4~3행"),
        ("3~4행", "0~4행"),
        ("3~4행", "전체"),
        ("---\n", ""),
        ("---\nschema_version", "앞글\n---\nschema_version"),
    ],
)
def test_other_shapes_need_a_person(old: str, new: str) -> None:
    text = markdown(TOPIC)
    assert old in text
    with pytest.raises(ManualRequiredError) as caught:
        _parse(text.replace(old, new).encode(), REF, "volume", TOPIC)
    assert "named" not in str(caught.value) and caught.value.__suppress_context__


@pytest.mark.parametrize("content", [b"", b"\xff", b"---\na\n---\n", b"---\n[]: 1\n---\n"])
def test_unreadable_draft_needs_a_person(content: bytes) -> None:
    with pytest.raises(ManualRequiredError):
        _parse(content, REF, "volume", TOPIC)


def test_draft_without_facts_is_never_judged() -> None:
    with pytest.raises(ManualRequiredError):
        _parse(markdown(TOPIC, facts=[]).encode(), REF, "volume", TOPIC)


def test_draft_must_use_exactly_these_sources() -> None:
    both = RawTopic(category="docker", sources=(raw(), raw(2)))
    with pytest.raises(ManualRequiredError):
        _parse(markdown(TOPIC).encode(), REF, "volume", both)
    text = markdown(both, evidence=[evidence(), evidence(2, 2)]).encode()
    assert _parse(text, REF, "volume", both)
    with pytest.raises(ManualRequiredError):
        _parse(text, REF, "volume", TOPIC)


# ---- 판정 ----


@needs_db
def test_supported_draft_is_ready(review: Review) -> None:
    found = review.node(review.s)
    digest = sha256(review.file["content"]).hexdigest()
    key = review.s["draft_ref"]
    (kept,) = review.kept
    assert found == {
        "til_status": "READY",
        "review_log": ["답 · 지지됨", f"{key}#1 · 지지됨", f"{key}#2 · 지지됨"],
        "normalized_ref": key,
        "til_sha256": digest,
        "til_evaluation_id": kept.evaluation_id,
    }
    assert (kept.document_id, kept.version, kept.sha256) == (review.ref.document_id, 1, digest)
    assert (kept.run_id, kept.rubric_version, kept.evaluator) == (review.s["run_id"], "v2", "judge")
    assert (kept.decision, kept.release) == ("READY", "CLEAR")
    assert kept.compared_evaluation_id is None and kept.adopted is None
    (prompt,) = review.asked
    assert "3: 컨테이너를 지우면 비밀문장" in prompt and "| EV-01 |" in prompt
    assert "작성자1" not in prompt


@needs_db
@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"answer": {"support": "UNSUPPORTED"}}, "REJECT"),
        ({"f2": {"support": "UNSUPPORTED", "cited": []}}, "REJECT"),
        ({"f1": {"support": "MISSING", "cited": []}}, "HOLD"),
        ({"f2": {"support": "CONFLICT"}}, "HOLD"),
        ({"f1": {"support": "MISSING"}, "f2": {"support": "UNSUPPORTED"}}, "REJECT"),
    ],
)
def test_one_weak_claim_decides(review: Review, change: dict[str, Any], status: str) -> None:
    review.answer = lambda prompt: judged(prompt, **change)
    found = review.node(review.s)
    assert found["til_status"] == status and set(found) == {"til_status", "review_log"}
    assert review.kept[0].decision == status and review.kept[0].release == "CLEAR"
    assert "남는다" not in str(found) and "사라진다" not in str(found)


@needs_db
def test_wrong_claim_outside_the_facts_also_rejects(review: Review) -> None:
    def answer(prompt: str) -> Any:
        number = numbers(prompt, "| EV-01 |")[0]
        other = {"draft_line": number, "basis": "EXECUTION", "support": "UNSUPPORTED", "cited": []}
        return judged(prompt) | {"others": [other]}

    review.answer = answer
    found = review.node(review.s)
    assert found["til_status"] == "REJECT"
    assert found["review_log"][-2].startswith("본문 ")


@needs_db
def test_two_questions_are_held(review: Review) -> None:
    review.answer = lambda prompt: judged(prompt) | {"answers_one_question": False}
    found = review.node(review.s)
    assert found["til_status"] == "HOLD" and "질문 하나" in found["review_log"][-2]


@needs_db
def test_blocked_release_is_not_ready(review: Review, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(til.Assessment, "release", "BLOCK")
    found = review.node(review.s)
    assert found["til_status"] == "HOLD" and "normalized_ref" not in found
    assert (review.kept[0].decision, review.kept[0].release) == ("READY", "BLOCK")


@needs_db
def test_blank_edges_of_a_citation_are_dropped(review: Review) -> None:
    review.answer = lambda prompt: judged(prompt, answer={"cited": [cite(1, 2, 3)]})
    assert review.node(review.s)["til_status"] == "READY"
    claims = json.loads(_local(review).read_text(encoding="utf-8"))["verdict"]["claims"]
    assert claims[0]["cited"] == [cite(1, 3, 3)]


@needs_db
def test_record_lines_are_neither_sent_nor_judged(review: Review) -> None:
    review.node(review.s)
    (prompt,) = review.asked
    for hidden in ("주제 ID(topic_id)", "학습일 ·", "한 줄 답 ·", "자료 유형 ·", "P01·P02 처리"):
        assert hidden in review.file["content"].decode() and not numbers(prompt, hidden)
    # 분류처럼 보여도 원문과 다를 수 있는 단정은 그대로 판정한다
    body = review.file["content"].decode().split("---\n", 2)[2].strip("\n").split("\n")
    for shown in ("- 구분 ·", "| EV-01 | S01@r1", "# 팀 통합 TIL", "## 질문 ·", "- answer ·"):
        (number,) = numbers(prompt, shown)
        assert body[number - 1].startswith(shown)
    records = body.index(refine_node.RECORDS) + 1
    review.world.folder.joinpath(_local(review).name).unlink()
    for number in (5, records, records + 2, len(body)):
        spoil = _other(draft_line=number)

        def answer(prompt: str, spoil: Callable[[dict[str, Any]], None] = spoil) -> Any:
            found = judged(prompt)
            spoil(found)
            return found

        review.answer = answer
        with pytest.raises(RetryableError):
            review.node(review.s)


def _drop(a: dict[str, Any]) -> None:
    a["claims"].pop()


def _twice(a: dict[str, Any]) -> None:
    a["claims"].append(a["claims"][0])


def _extra(a: dict[str, Any]) -> None:
    a["claims"].append(a["claims"][0] | {"item": "비밀문장"})


def _cited(*spans: dict[str, int]) -> Callable[[dict[str, Any]], None]:
    return lambda a: a["claims"][0].update(cited=list(spans))


def _other(**change: Any) -> Callable[[dict[str, Any]], None]:
    base = {"draft_line": 1, "basis": "DOCUMENT", "support": "MISSING", "cited": []}
    return lambda a: a.update(others=[base | change])


@needs_db
@pytest.mark.parametrize(
    "spoil",
    [
        _drop,
        _twice,
        _extra,
        _cited(),
        _cited(cite(2)),
        _cited(cite(0)),
        _cited(cite(1, 4, 3)),
        _cited(cite(1, 3, 9)),
        _cited(cite(1, 2, 2)),  # 빈 줄뿐이다
        _other(support="SUPPORTED"),
        _other(draft_line=9999),
        _other(draft_line=2),  # 빈 줄
        _other(draft_line=5),  # 보내지 않은 주제 ID 줄
        _other(cited=[cite(1, 9, 9)]),
        lambda a: a.update(answers_one_question="yes"),
        lambda a: a.update(비밀문장=1),
        lambda a: a["claims"][0].update(basis="비밀문장"),
        lambda a: a.clear(),
    ],
)
def test_bad_answer_is_not_kept(review: Review, spoil: Callable[[Any], None]) -> None:
    def answer(prompt: str) -> Any:
        found = judged(prompt)
        spoil(found)
        return found

    review.answer = answer
    review.refused(RetryableError, asked=1)
    review.answer = judged
    assert review.node(review.s)["til_status"] == "READY"  # 다시 부르면 이어 간다


# ---- AI를 부르기 전 ----


@needs_db
@pytest.mark.parametrize(
    "change",
    [
        {"evaluator": "writer"},
        {"evaluator": "Writer"},
        {"evaluator": " "},
        {"evaluator": "a b"},
        {"author": ""},
    ],
)
def test_writer_cannot_judge(review: Review, change: dict[str, str]) -> None:
    with pytest.raises(FatalError):
        replace(review.node, **change)(review.s)  # type: ignore[arg-type]
    assert not review.asked


@needs_db
def test_run_id_must_be_a_safe_file_name(review: Review) -> None:
    review.s["run_id"] = "../Run"
    review.refused(FatalError)


@needs_db
@posix
def test_open_folder_is_refused(review: Review) -> None:
    os.chmod(review.world.folder, 0o755)
    review.refused(FatalError)


@needs_db
@pytest.mark.parametrize("ref", ["", "x", "TIL-DOC-001", "TIL-DOC-001@01", "TIL-DOC-001@0"])
def test_bad_draft_ref_is_refused(review: Review, ref: str) -> None:
    review.s["draft_ref"] = ref
    review.refused(FatalError)


@needs_db
def test_unknown_or_unstored_draft_is_refused(review: Review) -> None:
    review.s["draft_ref"] = f"{review.ref.document_id}@2"
    review.refused()
    review.s["draft_ref"] = f"{review.ref.document_id}@1"
    with connect() as conn:
        conn.execute(
            "update document_versions set status = 'RESERVED', drive_file_id = null"
            " where document_id = %s",
            (review.ref.document_id,),
        )
    review.refused()


@needs_db
@pytest.mark.parametrize(
    "change",
    [
        "status = 'UNKNOWN'",
        "status = 'PENDING', sent_at = null, claimed_by = 'x', claim_expires_at = now()",
        "external_id = 'other'",
    ],
)
def test_unfinished_save_is_refused(review: Review, change: str) -> None:
    with connect() as conn:
        conn.execute(
            f"update external_resources set {change} where operation_key = %s", (review.key,)
        )
    review.refused()


@needs_db
@pytest.mark.parametrize("lost", [True, False])
def test_lost_or_changed_file_is_recorded(review: Review, lost: bool) -> None:
    if lost:
        review.world.drive.clear()
    else:
        review.world.drive[review.file["file_id"]]["content"] += b"x"
    review.refused()
    assert review.status() == "UNKNOWN"


@needs_db
def test_drive_outage_changes_nothing(review: Review, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(self: World, **values: Any) -> bytes:
        raise RetryableError("잠시 뒤")

    with monkeypatch.context() as patch:
        patch.setattr(World, "read_document", down)
        review.refused(RetryableError)
    assert review.status() == "DONE"
    assert review.node(review.s)["til_status"] == "READY"


@needs_db
@pytest.mark.parametrize(
    "source", [raw(sharing="FORBIDDEN"), raw(sharing="UNKNOWN"), raw(body=BODY + "공유 금지")]
)
def test_unshared_source_is_not_sent(review: Review, source: Any) -> None:
    review.world.sources = [source]
    review.refused()


@needs_db
@pytest.mark.parametrize("mark", ["공유 금지", "[FAKE_ONLY]"])
def test_marked_draft_is_not_sent(review: Review, mark: str) -> None:
    review.rewrite("판단 기준 · ", f"판단 기준 · {mark} ")
    review.refused()
    assert review.status() == "DONE"


@needs_db
def test_malformed_draft_is_not_sent(review: Review) -> None:
    review.rewrite("#2 |", "#3 |")
    review.refused()


@needs_db
def test_draft_of_another_topic_is_not_sent(review: Review) -> None:
    review.s["topic_id"] = "other"
    review.refused()


type Spoil = Callable[[Clearance], Clearance]


def _each(index: int, **change: Any) -> Spoil:
    def spoil(c: Clearance) -> Clearance:
        checks = list(c.checks)
        checks[index] = checks[index].model_copy(update=change)
        return Clearance(c.comparison_id, tuple(checks))

    return spoil


BAD: list[dict[str, Any]] = [
    {"sharing_ok": None},
    {"fields_ok": False},
    {"redaction_ok": None},
    {"service": "other"},
    {"project": "other"},
    {"comparison_id": "other"},
    {"checked_at": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
    {"checked_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
    {"file": raw(body="다른 글").source},
]


@needs_db
@pytest.mark.parametrize(
    "spoil",
    [
        *(_each(index, **change) for index in (0, 1) for change in BAD),
        _each(0, allowed_fields=("draft", "items")),
        _each(1, allowed_fields=("originals", "draft")),
        _each(1, allowed_fields=("originals", "items")),
        _each(1, target_id="TIL-DOC-999"),
        _each(1, version=2),
        _each(1, purpose="GENERATE_STORYBOARD"),
        _each(0, source=raw(2).ref),
        lambda c: Clearance("other", c.checks),
        lambda c: Clearance(c.comparison_id, c.checks[1:]),
        lambda c: Clearance(c.comparison_id, c.checks[:1]),
        lambda c: Clearance(c.comparison_id, ()),
        lambda c: Clearance(c.comparison_id, c.checks[::-1]),
        lambda c: Clearance(c.comparison_id, (c.checks[0], *c.checks)),
    ],
)
def test_every_check_must_pass_for_this_call(review: Review, spoil: Spoil) -> None:
    review.check = lambda text, **to: spoil(clear(text, **to))
    review.refused()


@needs_db
def test_check_sees_exactly_what_is_sent(review: Review) -> None:
    seen: list[Any] = []

    def check(text: str, **to: Any) -> Clearance:
        seen.append((text, to["draft"].sha256, to["draft"].drive_file_id))
        return clear(text, **to)

    review.check = check
    review.node(review.s)
    digest = sha256(review.file["content"]).hexdigest()
    assert seen == [(review.asked[0], digest, review.file["file_id"])]


# ---- 멈췄다가 다시 ----


@needs_db
@pytest.mark.parametrize(
    ("module", "name", "rows"), [(til_evaluations, "save", 0), (review_node, "_result", 1)]
)
def test_resume_asks_once_and_keeps_one_record(
    review: Review, monkeypatch: pytest.MonkeyPatch, module: Any, name: str, rows: int
) -> None:
    """저장하기 전에 죽어도, 저장한 뒤 결과를 돌려주기 전에 죽어도 같다."""

    def killed(*args: Any) -> None:
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(module, name, killed)
        with pytest.raises(Killed):
            review.node(review.s)
    assert len(review.kept) == rows
    (path,) = review.world.folder.glob("*.review.json")
    evaluation_id = json.loads(path.read_text(encoding="utf-8"))["evaluation_id"]
    found = review.node(review.s)
    assert review.node(review.s) == found and found["til_status"] == "READY"
    assert len(review.asked) == 1 and [r.evaluation_id for r in review.kept] == [evaluation_id]
    assert review.scopes[0].lineage == tuple(raw.ref for raw in review.world.sources)
    assert review.scopes == [
        TraceScope(
            step="evaluate-til", target_id=review.ref.document_id, version=review.ref.version
        )
    ]


@needs_db
def test_source_order_does_not_matter(stored: World, made_runs: list[str]) -> None:
    stored.sources = [raw(), raw(2, body="첫 줄\n둘째 줄\n셋째\n넷째\n")]
    stored.answer = written(evidence=[evidence(), evidence(2, 2)])
    review = drafted(stored, made_runs[0])
    first = review.node(review.s)
    stored.sources.reverse()
    assert review.node(review.s) == first and len(review.asked) == 1


@needs_db
def test_failed_save_returns_nothing(review: Review, monkeypatch: pytest.MonkeyPatch) -> None:
    def down(conn: Any, record: TilEvaluation) -> None:
        raise RetryableError("DB")

    monkeypatch.setattr(til_evaluations, "save", down)
    review.refused(RetryableError, asked=1)


@needs_db
def test_revoked_or_changed_while_asking_is_not_saved(review: Review) -> None:
    def revoke() -> None:
        review.world.sources = [raw(sharing="FORBIDDEN")]

    review.after_ask = revoke
    review.refused(asked=1)
    review.world.sources = [raw()]
    assert review.node(review.s)["til_status"] == "READY" and len(review.asked) == 1


@needs_db
def test_source_changed_while_asking_is_not_saved(review: Review) -> None:
    def change() -> None:
        review.world.sources = [raw(body=BODY + "더\n")]

    review.after_ask = change
    review.refused(asked=1)


@needs_db
def test_draft_changed_while_asking_is_not_saved(review: Review) -> None:
    review.after_ask = lambda: review.world.drive.clear()
    review.refused(asked=1)
    assert review.status() == "UNKNOWN"


@needs_db
def test_draft_replaced_while_asking_is_not_saved(review: Review) -> None:
    review.after_ask = lambda: review.rewrite("named volume은 남는다. |", "모두 남는다. |")
    review.refused(asked=1)


@needs_db
def test_draft_marked_unknown_while_reading_is_not_used(
    review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = World.read_document

    def late(self: World, **values: Any) -> bytes:
        with connect() as conn:
            conn.execute(
                "update external_resources set status = 'UNKNOWN' where operation_key = %s",
                (review.key,),
            )
        return bytes(read(self, **values))

    monkeypatch.setattr(World, "read_document", late)
    review.refused(RetryableError)
    review.refused()  # 다시 불러도 사람이 확인하기 전에는 쓰지 않는다


@needs_db
@pytest.mark.parametrize("change", [{"evaluator": "judge-2"}, {"author": "writer-2"}])
def test_judgement_of_another_setting_is_not_reused(review: Review, change: Any) -> None:
    review.node(review.s)
    with pytest.raises(ManualRequiredError):
        replace(review.node, **change)(review.s)
    assert len(review.asked) == 1


@needs_db
@pytest.mark.parametrize("change", [{"service": "other"}, {"project": "other"}])
def test_judgement_of_another_destination_is_not_reused(review: Review, change: Any) -> None:
    review.node(review.s)
    moved = replace(review.node, model=replace(review.node.model, **change))
    with pytest.raises(ManualRequiredError):
        moved(review.s)
    assert len(review.asked) == 1


@needs_db
def test_judgement_by_another_prompt_is_not_reused(
    review: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    review.node(review.s)
    sent = review_node.INSTRUCTIONS
    schema = json.dumps(review_node._Verdict.model_json_schema(), ensure_ascii=False)
    # 해시에 넣는 글이 실제로 보낸 안내와 출력 형식 전체다
    assert review.asked[0].startswith(sent) and review_node.PROMPT in sent and schema in sent
    monkeypatch.setattr(review_node, "INSTRUCTIONS", sent + " ")
    with pytest.raises(ManualRequiredError):
        review.node(review.s)
    assert len(review.asked) == 1


def _local(review: Review) -> Path:
    folder: Path = review.world.folder
    (path,) = folder.glob("*.review.json")
    return path


@needs_db
@posix
def test_local_answer_is_private(review: Review) -> None:
    review.node(review.s)
    path = _local(review)
    assert path.stat().st_mode & 0o777 == 0o600
    os.chmod(path, 0o644)
    with pytest.raises(ManualRequiredError):
        review.node(review.s)


@needs_db
def test_broken_local_answer_needs_a_person(review: Review) -> None:
    review.node(review.s)
    _local(review).write_text("비밀문장", encoding="utf-8")
    with pytest.raises(ManualRequiredError) as caught:
        review.node(review.s)
    assert "비밀문장" not in str(caught.value) and len(review.asked) == 1


@needs_db
@pytest.mark.parametrize(("support", "last"), [("SUPPORTED", "ADOPT"), ("MISSING", "P02")])
def test_node_fits_the_graph(review: Review, support: str, last: str) -> None:
    review.answer = lambda prompt: judged(prompt, f1={"support": support})
    run = Run(P01=lambda s: review.world.node(s), P02=review.node)
    found = run.app.invoke(state(review.world, review.s["run_id"]), run.config)
    assert found["til_status"] == ("READY" if last == "ADOPT" else "HOLD")
    assert ("til_adoption" in found) == (last == "ADOPT")


@needs_db
@pytest.mark.parametrize("again", [False, True])
def test_only_the_evaluation_p02_saw_is_adopted(review: Review, again: bool) -> None:
    """P02가 판정한 뒤 같은 판을 다시 평가했으면 자동으로 채택하지 않는다."""
    adopted: list[AdoptionTarget] = []

    def check(s: State) -> AdoptionCheck:
        (mine,) = review.kept
        with connect() as conn:
            if again:
                til_evaluations.save(
                    conn, mine.model_copy(update={"evaluation_id": f"{mine.evaluation_id}-2"})
                )
            latest = til_evaluations.latest(conn, mine)
        assert latest
        found: AdoptionCheck = adoption(
            "ADOPTED", evaluation_id=latest.evaluation_id, sha256=latest.sha256
        )
        return found

    run = Run(
        P01=lambda s: review.world.node(s),
        P02=review.node,
        check_adoption=check,
        save_adoption=adopted.append,
    )
    found = run.app.invoke(state(review.world, review.s["run_id"]), run.config)
    evaluation_id = json.loads(_local(review).read_text(encoding="utf-8"))["evaluation_id"]
    if again:
        assert found["til_adoption"] == "ASK" and not adopted and "P04" not in run.calls
    else:
        assert found["til_adoption"] == "ADOPTED" and "P04" in run.calls
        assert [target["evaluation_id"] for target in adopted] == [evaluation_id]


# ---- 한 번 고치기 ----

LABEL = "근거와 다르거나 근거를 벗어남"
NARROW = {"answer": "이름을 붙인 볼륨의 파일은 남는다.", "facts": written()["facts"][1:]}


@pytest.fixture
def weak(review: Review) -> Review:
    """처음 초안은 첫 사실이 틀렸고, 그 사실을 뺀 새 판은 모두 지지된다."""
    review.world.revised = written(**NARROW)
    review.answer = lambda prompt: judged(
        prompt, **({"f1": {"support": "UNSUPPORTED"}} if "처럼 사라진다" in prompt else {})
    )
    return review


def by_version(review: Review) -> list[TilEvaluation]:
    return sorted(review.kept, key=lambda each: each.version)


@needs_db
def test_rejected_draft_is_improved_once(weak: Review) -> None:
    found = weak.node(weak.s)
    first, second = by_version(weak)
    assert (first.version, first.decision, first.adopted) == (1, "REJECT", None)
    assert first.compared_evaluation_id is None
    assert (second.version, second.decision, second.adopted) == (2, "READY", True)
    assert second.compared_evaluation_id == first.evaluation_id
    assert (second.requests_resolved, second.facts_and_limits_preserved) == (True, True)
    assert second.new_errors is False
    key = weak.s["draft_ref"].replace("@1", "@2")
    assert (found["normalized_ref"], found["til_status"]) == (key, "READY")
    assert (found["til_sha256"], found["til_evaluation_id"]) == (
        second.sha256,
        second.evaluation_id,
    )
    log = found["review_log"]
    assert log.index(f"한 번 고침 · {key}") > log.index(f"{weak.s['draft_ref']}#1 · {LABEL}")
    assert "남는다" not in str(log) and "사라진다" not in str(log)
    # 쓴 모델에게 고칠 점을 보내고, 판정한 모델은 새 판만 먼저 본 뒤 두 판을 비교한다
    assert len(weak.world.asked) == 2 and len(weak.asked) == 3
    source_scope = TraceScope(
        step="refine-til", sources=tuple(raw.ref for raw in weak.world.sources)
    )
    assert weak.world.scopes == [source_scope, source_scope]
    assert weak.scopes == [
        TraceScope(step="evaluate-til", target_id=weak.ref.document_id, version=version)
        for version in (first.version, second.version, second.version)
    ]
    sent = json.loads(weak.world.asked[1].split("## 입력\n\n")[1])
    assert sent["draft"]["facts"] == [
        {"text": "컨테이너 안의 파일은 `a|b`처럼\n사라진다.", "evidence": ["EV-01"]},
        {"text": "named volume은 남는다.", "evidence": ["EV-01"]},
    ]
    assert sent["requests"] == [
        {
            "request_id": "R1",
            "problem": LABEL,
            "text": "컨테이너 안의 파일은 `a|b`처럼 사라진다.",
            "instruction": f"{review_node.ADVICE['UNSUPPORTED']} 평가가 본 원문 근거의 종류: "
            f"{review_node.BASES['DOCUMENT']}.",
            "cited": [ANY],
        }
    ]
    assert "requests" not in json.loads(weak.asked[1].split("## 입력\n\n")[1])
    both = json.loads(weak.asked[2].split("## 입력\n\n")[1])
    assert both["requests"] == sent["requests"]
    old, new = ("\n".join(both[name]) for name in ("previous", "revised"))
    assert r"`a\|b`처럼" in old and r"`a\|b`처럼" not in new
    assert refine_node.RECORDS in both["revised"]  # 분리한 내용은 처리 기록에 있다


@needs_db
@pytest.mark.parametrize("fixed", [True, False])
def test_rewrite_gets_what_the_evaluator_saw_behind_observation_rows(
    stored: World, made_runs: list[str], fixed: bool
) -> None:
    # 모두 지어낸 합성 원문이다. 설정과 설명만 있고 실행 기록은 없다
    lines = ["제한은 20분으로 둔다.", "0.6초가 0.2초가 된다고 적혀 있다.", "장소는 7개다.", "끝."]
    stored.sources = [raw(body="\n".join(lines))]

    def draft(kind: str, note: str) -> dict[str, Any]:
        rows = [
            evidence(n, first_line=n, last_line=n, confirmation_types=[kind], observation=note)
            for n in (1, 2, 3)
        ]
        facts = [{"text": f"사실 {n}", "evidence": [f"EV-0{n}"]} for n in (1, 2, 3)]
        found: dict[str, Any] = written(evidence=rows, facts=facts)
        return found

    stored.answer = draft("direct_observation", "관찰")
    stored.revised = draft("document_study" if fixed else "direct_observation", "다시 씀")
    run = drafted(stored, made_runs[0])

    def judge(prompt: str) -> dict[str, Any]:
        found: dict[str, Any] = judged(prompt)
        rows = numbers(prompt, "| 직접 관찰 |")
        found["others"] = [
            {
                "draft_line": row,
                "basis": "DOCUMENT",
                "support": "UNSUPPORTED",
                "cited": [cite(first=n, last=n)],
            }
            for n, row in enumerate(rows, 1)
        ]
        return found

    run.answer = judge
    result = run.node(run.s)
    sent = json.loads(stored.asked[1].split("## 입력\n\n")[1])["requests"]
    assert [each["cited"] for each in sent] == [[line] for line in lines[:3]]
    assert all("| 직접 관찰 |" in each["text"] for each in sent)
    assert all(review_node.BASES["DOCUMENT"] in each["instruction"] for each in sent)
    assert result["til_status"] == ("READY" if fixed else "REJECT")
    assert len(stored.asked) == 2 and len(run.asked) == 3  # 같은 오류여도 더 부르지 않는다


@needs_db
def test_improved_draft_points_at_the_one_it_fixed(weak: Review) -> None:
    weak.world.revised = written(
        **NARROW,
        changes=[{"kind": "정정", "location": "a", "before": "b", "after": "c", "evidence": []}],
    )
    weak.node(weak.s)
    files = sorted(weak.world.drive.values(), key=lambda each: str(each["name"]))
    assert len(files) == 2
    text = files[1]["content"].decode()
    topic = weak.s["topic_id"]
    assert f'previous_draft_ref: "{topic}@draft-1"' in text
    assert f'draft_ref: "{topic}@draft-2"' in text
    assert 'change_reason: "판정에서 나온 고칠 점 반영"' in text
    assert f"최초 통합 초안 {topic}@draft-1\n" in text
    assert f"- P02 · {topic}@draft-1의 고칠 점 반영" in text and "| P02 | 정정 | a |" in text
    front = yaml.safe_load(text.split("---\n")[1])
    jsonschema.validate(front, SCHEMA)


@needs_db
def test_version_taken_by_another_run_is_not_the_one_we_fixed(weak: Review) -> None:
    documents.issue(
        weak.s["topic_id"], "DOC", "0" * 64, "other-run", (("up-1", 1),)
    )  # 2판을 먼저 가져간 실행
    assert weak.node(weak.s)["normalized_ref"].endswith("@3")
    text = next(f["content"].decode() for f in weak.world.drive.values() if "v003" in f["name"])
    assert f'previous_draft_ref: "{weak.s["topic_id"]}@draft-1"' in text


def take_next(review: Review) -> Callable[[], None]:
    """다른 실행이 다음 판을 가져간다. 돌려준 함수를 부르면 저장까지 마친다."""
    issued = documents.issue(review.s["topic_id"], "DOC", "0" * 64, "other-run", (("up-1", 1),))
    return lambda: documents.mark_stored(
        issued.document_id, issued.version, f"other-{os.urandom(4).hex()}"
    )


@needs_db
@pytest.mark.parametrize("while_comparing", [False, True])
@pytest.mark.parametrize(("support", "status"), [("SUPPORTED", "HOLD"), ("UNSUPPORTED", "REJECT")])
def test_version_stored_in_between_leaves_the_revision_uncompared(
    weak: Review, while_comparing: bool, support: str, status: str
) -> None:
    finish, answer = take_next(weak), weak.answer
    if while_comparing:
        weak.after_ask = lambda: finish() if len(weak.asked) == 3 else None
    else:
        finish()
    weak.answer = lambda prompt: (
        answer(prompt) if len(weak.asked) == 1 else judged(prompt, f1={"support": support})
    )
    found = weak.node(weak.s)
    assert found["til_status"] == status and "비교하지 않음" in found["review_log"][-1]
    assert "normalized_ref" not in found
    third = by_version(weak)[1]
    assert (third.version, third.compared_evaluation_id, third.adopted) == (3, None, None)
    assert third.decision == ("READY" if support == "SUPPORTED" else "REJECT")
    assert len(weak.asked) == 2 + while_comparing
    assert weak.node(weak.s) == found and len(weak.asked) == 2 + while_comparing


@needs_db
def test_version_stored_after_the_comparison_changes_nothing(weak: Review) -> None:
    finish = take_next(weak)
    found = weak.node(weak.s)
    kept = by_version(weak)
    finish()
    assert found["til_status"] == "READY" and weak.node(weak.s) == found
    assert by_version(weak) == kept and len(weak.asked) == 3


@needs_db
def test_every_problem_becomes_one_request(weak: Review) -> None:
    def answer(prompt: str) -> Any:
        if "처럼 사라진다" not in prompt:
            return judged(prompt)
        other = {"basis": "INFERENCE", "support": "CONFLICT", "cited": []}
        found = judged(prompt, answer={"support": "MISSING", "cited": []})
        line = numbers(prompt, "- 판단 기준 ·")[0]
        return found | {"others": [other | {"draft_line": line}], "answers_one_question": False}

    weak.answer = answer
    assert weak.node(weak.s)["til_status"] == "READY"
    sent = json.loads(weak.world.asked[1].split("## 입력\n\n")[1])["requests"]
    assert [(r["request_id"], r["problem"], r["text"]) for r in sent] == [
        ("R1", "자료 부족", "named volume의 파일만 남는다."),
        ("R2", "자료끼리 충돌", "- 판단 기준 · 내용 [EV-01]"),
        ("R3", "질문 하나에 맞게 답하지 않음", "컨테이너를 지우면 어떤 파일이 남을까?"),
    ]


def _fixed(value: bool | None) -> dict[str, Any]:
    return {"requests": [{"request_id": "R1", "fixed": value}]}


@needs_db
@pytest.mark.parametrize(
    ("compared", "status", "adopted", "resolved"),
    [
        (_fixed(False), "REJECT", False, False),
        ({"preserved": False}, "REJECT", False, True),
        ({"new_error": True}, "REJECT", False, True),
        (_fixed(None), "HOLD", None, None),
        ({"preserved": None}, "HOLD", None, True),
        ({"new_error": None}, "HOLD", None, True),
    ],
)
def test_ready_revision_still_needs_the_comparison(
    weak: Review, compared: dict[str, Any], status: str, adopted: Any, resolved: Any
) -> None:
    weak.compared = compared
    found = weak.node(weak.s)
    assert found["til_status"] == status and set(found) == {"til_status", "review_log"}
    second = by_version(weak)[1]
    assert (second.decision, second.adopted) == ("READY", adopted)
    assert second.requests_resolved is resolved


@needs_db
@pytest.mark.parametrize(
    ("support", "status", "adopted"), [("UNSUPPORTED", "REJECT", False), ("MISSING", "HOLD", None)]
)
def test_revision_that_is_still_weak_is_not_improved_again(
    weak: Review, support: str, status: str, adopted: Any
) -> None:
    weak.answer = lambda prompt: judged(prompt, f1={"support": support})
    for _ in range(2):
        assert weak.node(weak.s)["til_status"] == status
    assert by_version(weak)[1].adopted is adopted
    assert (len(weak.world.asked), len(weak.asked), len(weak.world.drive)) == (2, 3, 2)


@needs_db
def test_unsupported_revision_is_rejected_even_if_the_comparison_is_unsure(weak: Review) -> None:
    weak.answer = lambda prompt: judged(prompt, f1={"support": "UNSUPPORTED"})
    weak.compared = {"preserved": None}
    assert weak.node(weak.s)["til_status"] == "REJECT"


@needs_db
@pytest.mark.parametrize("revised", [None, written(facts=[])], ids=["그대로", "확인된 사실이 없음"])
def test_no_new_version_keeps_the_first_verdict(weak: Review, revised: Any) -> None:
    weak.world.revised = revised
    for _ in range(2):
        found = weak.node(weak.s)
        assert found["til_status"] == "REJECT" and found["review_log"][-1] == "고쳐 쓴 새 판이 없음"
    assert (len(weak.world.asked), len(weak.asked), len(weak.world.drive)) == (2, 1, 1)
    assert len(weak.kept) == 1


@needs_db
def test_blocked_draft_is_not_improved(weak: Review, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(til.Assessment, "release", "BLOCK")
    assert weak.node(weak.s)["til_status"] == "REJECT"
    assert len(weak.world.asked) == 1 and len(weak.kept) == 1


STOPS: list[tuple[Any, str]] = [
    (til_evaluations, "save"),
    (refine_node, "write_private"),
    (documents, "issue"),
    (refine_node, "save_document"),
    (documents, "mark_stored"),
    (review_node, "write_private"),
    (review_node, "_comparison_log"),
]


@needs_db
@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(("module", "name"), STOPS, ids=[name for _, name in STOPS])
def test_improvement_resumes_wherever_it_stopped(
    weak: Review, monkeypatch: pytest.MonkeyPatch, module: Any, name: str, late: bool
) -> None:
    """부르는 순서마다 그 직전과 직후에 죽여 본다. 끝난 단계는 다시 하지 않는다."""
    real, stops = getattr(module, name), 0
    while True:
        calls = 0

        def die(*args: Any, stop: int = stops, **values: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls <= stop:
                return real(*args, **values)
            if late:
                real(*args, **values)
            raise Killed

        with monkeypatch.context() as patch:
            patch.setattr(module, name, die)
            try:
                found = weak.node(weak.s)
                break
            except Killed:
                stops += 1
    assert stops and weak.node(weak.s) == found and found["til_status"] == "READY"
    extra = 0 if late or name != "write_private" else stops
    judged_again, written_again = (extra, 0) if module is review_node else (0, extra)
    assert len(weak.asked) == 3 + judged_again and len(weak.world.asked) == 2 + written_again
    assert len(weak.world.drive) == 2 and [r.version for r in by_version(weak)] == [1, 2]


@needs_db
@pytest.mark.parametrize("asked", [2, 3])
@pytest.mark.parametrize(
    "source", [raw(sharing="FORBIDDEN"), raw(body=BODY + "더\n")], ids=["sharing", "body"]
)
def test_sources_changed_during_the_improvement_stop_it(
    weak: Review, asked: int, source: Any
) -> None:
    def change() -> None:
        if len(weak.asked) == asked:
            weak.world.sources = [source]

    weak.after_ask = change
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.asked) == asked and [r.version for r in weak.kept] == [1]


@needs_db
@pytest.mark.parametrize("asked", [0, 1, 2, 3])
def test_contributor_renamed_during_the_review_keeps_the_first_name(
    weak: Review, asked: int
) -> None:
    def rename() -> None:
        if len(weak.asked) == asked:
            weak.world.sources = [raw(contributor="새 이름")]

    rename()
    weak.after_ask = rename
    assert weak.node(weak.s)["til_status"] == "READY"
    assert len(weak.asked) == 3 and len(weak.world.drive) == 2
    for file in weak.world.drive.values():
        assert 'contributors: ["작성자1"]' in file["content"].decode()


@needs_db
def test_sources_revoked_while_rewriting_save_no_new_version(weak: Review) -> None:
    def change() -> None:
        weak.world.sources = [raw(sharing="FORBIDDEN")]

    weak.world.after_ask = change
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 2 and len(weak.world.drive) == 1 and len(weak.kept) == 1


@needs_db
@pytest.mark.parametrize("version", [1, 2])
def test_either_draft_lost_while_comparing_is_not_saved(weak: Review, version: int) -> None:
    def lose() -> None:
        if len(weak.asked) == 3:
            for file_id, each in list(weak.world.drive.items()):
                if each["name"].endswith(f"v{version:03}.md"):
                    del weak.world.drive[file_id]

    weak.after_ask = lose
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert [r.version for r in weak.kept] == [1]


@needs_db
@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("change", [{"sharing_ok": None}, {"allowed_fields": ("draft", "items")}])
def test_comparison_needs_clearance_for_both_drafts(
    weak: Review, version: int, change: dict[str, Any]
) -> None:
    def check(text: str, **to: Any) -> Clearance:
        found = clear(text, **to)
        if text.startswith(review_node.COMPARE) and to["draft"].version == version:
            return _each(1, **change)(found)
        return found

    weak.check = check
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.asked) == 2 and [r.version for r in weak.kept] == [1]


@needs_db
@pytest.mark.parametrize("fields", [refine_node.FIELDS, refine_node.REVISE_FIELDS - {"requests"}])
def test_rewriting_needs_its_own_clearance(weak: Review, fields: set[str]) -> None:
    weak.world.check = lambda text, **to: allow(text, **to, allowed_fields=tuple(fields))
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1 and len(weak.world.drive) == 1


@needs_db
@pytest.mark.parametrize(
    "compared",
    [
        {"requests": []},
        {"requests": [{"request_id": "R2", "fixed": True}]},
        {"requests": [{"request_id": "R1", "fixed": True}] * 2},
        {"preserved": "비밀문장"},
        {"비밀문장": 1},
    ],
)
def test_bad_comparison_is_not_kept(weak: Review, compared: dict[str, Any]) -> None:
    weak.compared = compared
    with pytest.raises(RetryableError) as caught:
        weak.node(weak.s)
    assert "비밀문장" not in str(caught.value) and len(weak.kept) == 1
    weak.compared = {}
    assert weak.node(weak.s)["til_status"] == "READY"
    assert (len(weak.world.asked), len(weak.asked)) == (2, 4)
    assert weak.scopes == [
        TraceScope(step="evaluate-til", target_id=weak.ref.document_id, version=version)
        for version in (1, 2, 2, 2)
    ]


@needs_db
@pytest.mark.parametrize("suffix", [".revised.json", ".2.compare.json"])
def test_kept_answer_for_another_evaluation_is_not_reused(weak: Review, suffix: str) -> None:
    weak.node(weak.s)
    path = weak.world.folder / f"{weak.s['run_id']}{suffix}"
    local = json.loads(path.read_text(encoding="utf-8"))
    if "revised" in local:
        local["revised"]["evaluation_id"] = "other"
    else:
        local["basis"] = "other"
    path.write_text(json.dumps(local), encoding="utf-8")
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert (len(weak.world.asked), len(weak.asked)) == (2, 3)


@needs_db
def test_sources_changed_before_the_rewriting_are_not_sent(
    weak: Review, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = til_evaluations.save

    def change(conn: Any, record: TilEvaluation) -> None:
        save(conn, record)
        weak.world.sources = [raw(body=BODY + "더\n")]

    monkeypatch.setattr(til_evaluations, "save", change)
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1


def before_revising(monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]) -> None:
    """처음 판정을 저장한 뒤, 고쳐 쓰기 전에 바깥이 바뀐다."""
    revise = refine_node.RefineNode.revise

    def late(*args: Any, **values: Any) -> DocumentRef:
        change()
        return revise(*args, **values)

    monkeypatch.setattr(refine_node.RefineNode, "revise", late)


def spoil_file(review: Review) -> None:
    for each in review.world.drive.values():
        each["content"] += b"x"


def lose_track(review: Review) -> None:
    with connect() as conn:
        conn.execute(
            "update external_resources set status = 'UNKNOWN' where operation_key = %s",
            (review.key,),
        )


@needs_db
@pytest.mark.parametrize("change", [spoil_file, lose_track])
@pytest.mark.parametrize("kept", [False, True], ids=["새로", "남긴 글로"])
def test_judged_draft_changed_before_the_rewriting_stops_it(
    weak: Review, monkeypatch: pytest.MonkeyPatch, change: Callable[[Review], None], kept: bool
) -> None:
    if kept:  # 고친 글을 남긴 뒤 새 판을 발급하기 전에 멈췄다
        with monkeypatch.context() as patch:
            patch.setattr(documents, "issue", lambda *a: (_ for _ in ()).throw(Killed))
            with pytest.raises(Killed):
                weak.node(weak.s)
    before_revising(monkeypatch, lambda: change(weak))
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1 + kept
    assert len(weak.world.drive) == 1 and len(weak.kept) == 1


@needs_db
def test_original_changed_while_clearing_the_rewriting_is_not_sent(weak: Review) -> None:
    check = weak.world.node.check

    def late(*args: Any, **to: Any) -> Any:
        weak.world.sources = [raw(body=BODY + "더\n")]
        return check(*args, **to)

    weak.world.check = late
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1 and len(weak.kept) == 1


@needs_db
def test_draft_changed_while_rewriting_is_not_followed(weak: Review) -> None:
    weak.world.after_ask = lambda: spoil_file(weak)
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 2 and len(weak.world.drive) == 1


@needs_db
def test_local_draft_must_be_what_was_judged(weak: Review) -> None:
    path = weak.world.folder / f"{weak.s['run_id']}.json"
    local = json.loads(path.read_text(encoding="utf-8"))
    local["written"]["reason"] = "바꾼 이유"
    path.write_text(json.dumps(local), encoding="utf-8")
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1 and len(weak.kept) == 1


@needs_db
@pytest.mark.parametrize(
    "spoil",
    [
        _each(1, version=2),
        _each(1, target_id="TIL-DOC-999"),
        _each(1, file=raw(body="다른 글").source),
        _each(1, allowed_fields=("draft", "items")),
        _each(1, allowed_fields=("requests",)),
        _each(1, service="other"),
        _each(1, project="other"),
        _each(1, sharing_ok=None),
        _each(1, redaction_ok=None),
        _each(0, sharing_ok=None),
        lambda c: Clearance("other", c.checks),
        lambda c: Clearance(c.comparison_id, c.checks[:1]),
    ],
)
def test_judged_draft_needs_clearance_before_the_rewriting(weak: Review, spoil: Spoil) -> None:
    weak.check = lambda text, **to: (
        spoil(clear(text, **to)) if refine_node.REVISE in text else clear(text, **to)
    )
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1 and len(weak.kept) == 1


@needs_db
def test_rewriting_is_cleared_for_the_model_that_rewrites(weak: Review) -> None:
    seen: list[Any] = []

    def check(text: str, **to: Any) -> Clearance:
        seen.append((text, to["service"], to["project"], to["evaluation_id"], to["draft"].key))
        return clear(text, **to)

    weak.check = check
    weak.world.place = ("writer-ai", "writer-p")
    weak.node(weak.s)
    first = by_version(weak)[0]
    assert seen[1] == (
        weak.world.asked[1],
        "writer-ai",
        "writer-p",
        first.evaluation_id,
        weak.s["draft_ref"],
    )
    assert {each[1:3] for each in (seen[0], *seen[2:])} == {("ai", "p")}


@needs_db
@pytest.mark.parametrize("what", ["원문", 1, 2])
def test_change_before_the_comparison_is_not_sent(weak: Review, what: Any) -> None:
    """새 판을 판정하고 다시 확인한 뒤, 비교를 부르기 전에 바뀐다."""
    read, reads = World.read_document, 0

    def change() -> None:
        if what == "원문":
            weak.world.sources = [raw(body=BODY + "더\n")]
        else:
            for each in weak.world.drive.values():
                if each["name"].endswith(f"v{what:03}.md"):
                    each["content"] += b"x"

    def late(self: World, **values: Any) -> bytes:
        nonlocal reads
        content = bytes(read(self, **values))
        if len(weak.asked) == 2 and values["name"].endswith("v002.md"):
            reads += 1
            if reads == 1:
                change()
        return content

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(World, "read_document", late)
        with pytest.raises(ManualRequiredError):
            weak.node(weak.s)
    assert reads and len(weak.asked) == 2 and [r.version for r in weak.kept] == [1]


@needs_db
def test_first_draft_of_this_run_must_still_be_here(weak: Review) -> None:
    (weak.world.folder / f"{weak.s['run_id']}.json").unlink()
    with pytest.raises(ManualRequiredError):
        weak.node(weak.s)
    assert len(weak.world.asked) == 1


@needs_db
def test_improved_draft_goes_on_to_adoption(weak: Review) -> None:
    run = Run(P01=lambda s: weak.world.node(s), P02=weak.node)
    found = run.app.invoke(state(weak.world, weak.s["run_id"]), run.config)
    assert found["normalized_ref"].endswith("@2") and "til_adoption" in found

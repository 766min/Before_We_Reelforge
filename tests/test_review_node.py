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

import pytest
from test_graph import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    Run,
)
from test_graph import checked as adoption
from test_refine_node import (  # type: ignore[import-not-found]
    BODY,
    Killed,
    World,
    checked,
    evidence,
    raw,
    saved,
    state,
    world,
    written,
)

from adapters import resources, til_evaluations
from adapters.db import connect
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError, ManualRequiredError, RetryableError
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
    fields = ("originals", "draft", "items")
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
    check: Callable[..., Clearance] = clear
    after_ask: Callable[[], None] = lambda: None

    @property
    def node(self) -> ReviewNode:
        return ReviewNode(
            load=lambda s: RawTopic(
                category=self.world.category, sources=tuple(self.world.sources)
            ),
            check=self.check,
            model=RefineModel(self, "ai", "p"),
            author="writer",
            evaluator="judge",
            files=self.world,
            folder=self.world.folder,
        )

    def generate(self, prompt: str) -> str:
        self.asked.append(prompt)
        found = self.answer(prompt)
        self.after_ask()
        return found if isinstance(found, str) else json.dumps(found)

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
        assert len(self.asked) == asked and not self.kept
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
    assert found["review_log"][-1].startswith("본문 ")


@needs_db
def test_two_questions_are_held(review: Review) -> None:
    review.answer = lambda prompt: judged(prompt) | {"answers_one_question": False}
    found = review.node(review.s)
    assert found["til_status"] == "HOLD" and "질문 하나" in found["review_log"][-1]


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
    ("module", "name", "rows"), [(til_evaluations, "save", 0), (review_node, "_log", 1)]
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

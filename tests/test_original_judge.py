"""원문 전체와 최초 저장 정제본의 비교 실행. AI와 Drive, 원장은 모두 가짜다."""

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from test_til_handoff import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    BODY_1,
    BODY_2,
    InMemoryLedger,
    _draft_payload,
    _evidence_item,
)

from adapters import resources
from adapters.documents import Issued
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from ports.files import Sharing
from ports.tracing import TraceScope
from reelforge.adoption_evidence import _parse_stored
from reelforge.contracts.documents import DocumentRef
from reelforge.original_comparison import Result
from reelforge.original_judge import OriginalJudge
from reelforge.refine_node import RefineModel, _file_name, _Local, _markdown, _Written

DOC = "TIL-DOC-001"
FACT = "named volume 파일은 남는다."


@dataclass
class Box(InMemoryLedger):  # type: ignore[misc]
    """원장과 Drive에, 받은 글을 남기고 정한 대로 답하는 AI를 더했다."""

    change: dict[str, Any] = field(default_factory=dict)  # 정상 답에서 바꿀 값
    failure: Exception | None = None
    before_answer: Callable[[], None] = lambda: None
    prompts: list[str] = field(default_factory=list)
    scopes: list[TraceScope] = field(default_factory=list)
    opened: list[str] = field(default_factory=list)  # Drive에서 읽은 파일
    on_open: Callable[[str], None] = lambda file_id: None

    def read_til(self, file_id: str, digest: str, sharing: Sharing) -> str:
        self.opened.append(file_id)
        self.on_open(file_id)
        assert sharing == "ALLOWED"
        (entry,) = [e for e in self.sources.values() if e.record.drive_file_id == file_id]
        if sha256(entry.body.encode()).hexdigest() != digest:
            raise FatalError("TIL 내용이 저장할 때와 다릅니다.")
        return str(entry.body)

    def read_document(self, **values: Any) -> bytes:
        self.opened.append(values["file_id"])
        return bytes(super().read_document(**values))

    def generate(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.failure:
            raise self.failure
        data = sent(prompt)
        answer = {
            "comparison_id": data["comparison_id"],
            "rule_version": data["rule_version"],
            "finding": "preserved",
            "source_lines": [3] * len(data["originals"]),
            "first_line": line_of(data["first"], f"- answer · {ANSWER}"),
        }
        return json.dumps(answer | self.change, ensure_ascii=False)

    def generate_traced(self, prompt: str, scope: TraceScope) -> str:
        self.scopes.append(scope)
        return self.generate(prompt)

    def store(self, version: int = 1, status: str = "STORED", **change: Any) -> str:
        """P01이 저장한 모양 그대로 정제본을 남기고 본문을 돌려준다."""
        topic = self.load_topic({})
        count = len(topic.sources)
        payload = _draft_payload(evidence=[_evidence_item(n, n) for n in range(1, count + 1)])
        local = _Local(
            basis="b",
            created_at="2026-12-29",
            written=_Written.model_validate_json(json.dumps(payload | change)),
        )
        ref = DocumentRef(document_id=DOC, version=version)
        text: str = _markdown(ref, "docker-volume", topic, local)
        self.put(ref, text, status)
        return text

    def put(self, ref: DocumentRef, text: str, status: str = "STORED") -> None:
        file_id = f"til-{ref.version}"
        self.versions[(DOC, ref.version)] = Issued(
            DOC,
            ref.version,
            status,  # type: ignore[arg-type]
            file_id if status == "STORED" else None,
            "0" * 64,
        )
        self.works[resources.operation_key("drive", "til_normalized", DOC, ref.version)] = {
            "status": "DONE",
            "external_id": file_id,
            "url": None,
            "parent_id": "folder",
            "content_hash": sha256(text.encode()).hexdigest(),
            "in_progress": False,
        }
        self.drive[file_id] = {
            "kind": "text/markdown",
            "folder_id": "folder",
            "name": _file_name(ref),
            "file_id": file_id,
            "content": text.encode(),
        }
        self.evaluate(ref.version)

    def evaluated(self, version: int, **change: Any) -> TilEvaluation:
        work = self.works[resources.operation_key("drive", "til_normalized", DOC, version)]
        values = {
            "document_id": DOC,
            "version": version,
            "evaluation_id": f"ev-{len(self.evaluations) + 1}",
            "run_id": "run-1",
            "rubric_version": "v2",
            "evaluator": "judge",
            "sha256": work["content_hash"],
            "decision": "READY",
            "release": "CLEAR",
        }
        return TilEvaluation(**(values | change))

    def evaluate(self, version: int, **change: Any) -> None:
        """이 판의 가장 최근 평가를 남긴다."""
        record = self.evaluated(version, **change)
        self.evaluations[record.evaluation_id] = record
        self.eval_seq[record.evaluation_id] = len(self.evaluations)

    def judge(self, **change: Any) -> OriginalJudge:
        values: dict[str, Any] = {
            "reader": self.evidence_reader(),
            "destinations": frozenset({("ai", "p")}),
            "model": RefineModel(self, "ai", "p"),
            "author": "writer",
            "evaluator": "judge",
        }
        return OriginalJudge(**(values | change))

    def compare(self, version: int = 1, **change: Any) -> Result | None:
        return self.judge(**change)(DocumentRef(document_id=DOC, version=version))


ANSWER = "named volume의 파일만 남는다."


def sent(prompt: str) -> Any:
    return json.loads(prompt.split("\n\n## 입력\n\n")[1])


def line_of(lines: list[str], text: str) -> int:
    """AI처럼 받은 줄 앞에 적힌 번호를 읽는다."""
    return next(int(line.partition(": ")[0]) for line in lines if text in line)


@pytest.fixture
def box(tmp_path: Path) -> Box:
    made = Box(folder=tmp_path)
    made.add_source(1, BODY_1)
    made.add_source(2, BODY_2)
    return made


def test_preserved_result_names_every_original_and_the_first_til(box: Box) -> None:
    text = box.store()
    found = box.compare()
    assert found is not None
    assert found.comparison.comparison_passed is True
    assert (found.comparison.key, found.comparison.sha256) == (
        f"{DOC}@1",
        sha256(text.encode()).hexdigest(),
    )
    assert [(s.upload_id, s.file_number) for s in found.comparison.sources] == [
        ("up-1", 1),
        ("up-1", 2),
    ]
    assert [ref.source_id for ref in found.refs] == ["S01", "S02"]
    assert found.verdict.source_lines == (3, 3)
    # AI가 고른 번호는 저장한 파일 전체에서 센 줄이다
    assert ANSWER in text.splitlines()[found.verdict.first_line - 1]
    # 같은 파일을 두 번 읽지 않는다
    assert sorted(box.opened) == ["src-file-1", "src-file-2", "til-1"]


def test_sends_whole_originals_and_til_body_as_numbered_data(box: Box) -> None:
    text = box.store()
    box.compare()
    (prompt,) = box.prompts
    data = sent(prompt)
    assert data.keys() == {"comparison_id", "rule_version", "originals", "first"}
    assert [each["lines"] for each in data["originals"]] == [
        [f"{n}: {line}" for n, line in enumerate(body.splitlines(), 1)] for body in (BODY_1, BODY_2)
    ]
    whole = [f"{n}: {line}" for n, line in enumerate(text.splitlines(), 1)]
    # 머리말에는 작성자 이름이 있다
    assert data["first"] == whole[whole.index(next(x for x in whole if ": # 팀 통합" in x)) - 1 :]
    assert "작성자1" in text and "작성자1" not in prompt


@pytest.mark.parametrize(
    ("finding", "passed"), [("omission", False), ("error", False), ("unknown", None)]
)
def test_other_findings_do_not_pass(box: Box, finding: str, passed: bool | None) -> None:
    box.store()
    box.change = {"finding": finding}
    found = box.compare()
    assert found is not None
    assert found.comparison.comparison_passed is passed


def test_first_stored_version_is_compared_not_the_current(box: Box) -> None:
    box.store(1, "RESERVED")
    first = box.store(2, facts=[{"text": FACT, "evidence": ["EV-01"]}])
    box.store(3)
    found = box.compare(3)
    assert found is not None
    assert found.comparison.key == f"{DOC}@2"
    assert found.comparison.sha256 == sha256(first.encode()).hexdigest()
    assert "컨테이너 내부 파일은 삭제 시 사라진다." not in box.prompts[0]
    assert f"{DOC}@2" in box.prompts[0] and f"{DOC}@3" not in box.prompts[0]
    assert box.scopes == [TraceScope(step="compare-original", target_id=DOC, version=2)]
    assert box.scopes[0].lineage == tuple(raw.ref for raw in box.load_topic({}).sources)


BLOCKED: list[tuple[Sharing, str, str | None]] = [
    ("FORBIDDEN", "SAVED", "user-1"),
    ("UNKNOWN", "SAVED", None),
    ("ALLOWED", "PENDING", "user-1"),
    ("ALLOWED", "SAVED", "user-2"),  # 올린 사람이 아닌 사람이 허용했다
]


@pytest.mark.parametrize(("sharing", "status", "decided_by"), BLOCKED)
def test_one_unshared_original_stops_before_reading_or_sending(
    box: Box, sharing: Sharing, status: Any, decided_by: str | None
) -> None:
    box.store()
    box.set_source_sharing(2, sharing, status=status, decided_by=decided_by)
    assert box.compare() is None
    assert box.prompts == []
    assert box.opened == ["til-1"]


@pytest.mark.parametrize(("sharing", "status", "decided_by"), BLOCKED)
def test_sharing_revoked_while_reading_is_never_sent(
    box: Box, sharing: Sharing, status: Any, decided_by: str | None
) -> None:
    box.store()

    def revoke(file_id: str) -> None:
        if file_id == "src-file-2":
            box.set_source_sharing(1, sharing, status=status, decided_by=decided_by)

    box.on_open = revoke
    assert box.compare() is None
    assert len(box.opened) == 3
    assert box.prompts == []


def test_sharing_revoked_after_preflight_is_never_sent(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    """검사를 통과한 뒤, AI를 부르기 바로 전에 다시 읽은 값으로 막는다."""
    box.store()
    clear = OriginalJudge._clear
    seen: list[bool] = []  # 안에서 단언하면 compare_originals가 예외를 삼킨다

    def then_revoke(self: OriginalJudge, *values: Any) -> Any:
        clearance = clear(self, *values)
        seen.extend(check.allowed for check in clearance.checks)
        box.set_source_sharing(2, "FORBIDDEN")
        return clearance

    monkeypatch.setattr(OriginalJudge, "_clear", then_revoke)
    assert box.compare() is None
    assert seen == [True, True, True]
    assert not box.prompts and not box.scopes


def test_preflight_itself_records_the_revoked_original(
    box: Box, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.store()
    box.on_open = lambda file_id: (
        box.set_source_sharing(1, "FORBIDDEN") if file_id == "src-file-2" else None
    )
    seen: list[Any] = []
    clear = OriginalJudge._clear

    def keep(self: OriginalJudge, *values: Any) -> Any:
        seen.append(clear(self, *values))
        return seen[-1]

    monkeypatch.setattr(OriginalJudge, "_clear", keep)
    assert box.compare() is None
    assert [check.sharing_ok for check in seen[0].checks] == [False, True, True]


def swap_revision(box: Box) -> None:
    old = box.sources.pop(("upload", "S02", "r1"))
    box.sources[("upload", "S02", "r2")] = replace(
        old, requested="upload/S02@r2", record=replace(old.record, revision="r2")
    )


@pytest.mark.parametrize(
    "change",
    [
        lambda box: box.add_source(3, "# 셋째\n\n새 원문이다.\n둘째 줄이다.\n"),
        lambda box: box.sources.pop(("upload", "S02", "r1")),
        swap_revision,
    ],
    ids=["added", "removed", "revised"],
)
def test_first_til_written_from_other_originals_is_not_compared(
    box: Box, change: Callable[[Box], object]
) -> None:
    """최초본과 지금 판의 원문이 다르면 어느 쪽과 비교해도 자동으로 통과시킬 수 없다."""
    box.store(1)
    kept = dict(box.sources)
    change(box)
    box.store(2)
    box.sources = kept | box.sources  # 빠진 원문도 업로드 기록에는 남아 있다
    assert box.compare(2) is None
    assert box.prompts == []
    assert sorted(box.opened) == ["til-1", "til-2"]


def test_same_originals_in_another_order_are_compared(box: Box) -> None:
    box.store(1)
    box.store(2, evidence=[_evidence_item(1, 2), _evidence_item(2, 1)])
    found = box.compare(2)
    assert found is not None
    assert [ref.source_id for ref in found.refs] == ["S02", "S01"]


@pytest.mark.parametrize(
    "change",
    [{"release": "BLOCK"}, {"sha256": "1" * 64}, {"version": 2}, {"document_id": "TIL-DOC-002"}],
    ids=["blocked", "other-file", "other-version", "other-document"],
)
@pytest.mark.parametrize("when", ["before", "after-preflight"])
def test_first_til_needs_its_latest_evaluation_clear(
    box: Box, change: dict[str, Any], when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    box.store()
    latest = {"now": box.evaluated(1)}
    reader = replace(box.evidence_reader(), read_evaluation=lambda ref: latest["now"])
    changed = latest["now"].model_copy(update=change)
    if when == "before":
        latest["now"] = changed
    clear = OriginalJudge._clear
    seen: list[bool] = []

    def then_change(self: OriginalJudge, *values: Any) -> Any:
        clearance = clear(self, *values)
        seen.append(clearance.checks[-1].allowed)
        latest["now"] = changed
        return clearance

    monkeypatch.setattr(OriginalJudge, "_clear", then_change)
    assert box.compare(reader=reader) is None
    assert seen == [when != "before"]
    assert box.prompts == []


def test_first_til_without_evaluation_is_never_sent(box: Box) -> None:
    box.store()
    box.evaluations.clear()
    assert box.compare() is None
    assert box.prompts == []


def test_held_first_til_is_compared_when_a_fixed_version_is_adopted(box: Box) -> None:
    box.store(1)
    box.evaluate(1, decision="HOLD")
    box.store(2)
    found = box.compare(2)
    assert found is not None
    assert found.comparison.key == f"{DOC}@1"


def test_blocked_first_til_stops_a_clear_later_version(box: Box) -> None:
    box.store(1)
    box.evaluate(1, release="BLOCK")
    box.store(2)
    assert box.compare(2) is None
    assert box.prompts == []


def test_til_record_changed_while_reading_is_never_sent(box: Box) -> None:
    box.store()

    def reserve(file_id: str) -> None:
        box.versions[(DOC, 1)] = replace(box.versions[(DOC, 1)], drive_file_id="other")

    box.on_open = reserve
    assert box.compare() is None
    assert box.prompts == []


@pytest.mark.parametrize(
    "secret",
    ["연락처 010-1234-5678", "공유\n금지", 'say "hunter2-hunter2"'],
    ids=["phone", "marker-over-two-lines", "env-secret-escaped-in-json"],
)
@pytest.mark.parametrize("where", ["original", "first"])
def test_private_text_is_never_sent(
    box: Box, secret: str, where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_SECRET", 'say "hunter2-hunter2"')
    if where == "original":
        box.add_source(2, f"{BODY_2}\n{secret}\n")
        box.store()
    else:
        text = box.store()
        box.put(DocumentRef(document_id=DOC, version=1), f"{text}\n{secret}\n")
    assert box.compare() is None
    assert box.prompts == []


def test_unapproved_destination_is_never_sent(box: Box) -> None:
    box.store()
    for place in (("ai", "other"), ("other", "p")):
        assert box.compare(model=RefineModel(box, *place)) is None
    assert box.prompts == []


@pytest.mark.parametrize("names", [("same", "SAME"), ("", "judge"), ("writer", " ")])
def test_model_that_wrote_the_til_cannot_judge_it(box: Box, names: tuple[str, str]) -> None:
    box.store()
    with pytest.raises(FatalError, match="모델"):
        box.compare(author=names[0], evaluator=names[1])
    assert box.prompts == box.opened == []


def test_changed_files_are_never_sent(box: Box) -> None:
    box.store()
    key = ("upload", "S02", "r1")
    kept = box.sources[key]
    box.sources[key] = replace(kept, body=BODY_2 + "비밀 문장\n")
    with pytest.raises(FatalError) as original:
        box.compare()
    box.sources[key] = kept
    box.drive["til-1"]["content"] += "비밀 문장\n".encode()
    with pytest.raises(ManualRequiredError) as til:
        box.compare()
    assert box.prompts == []
    assert "비밀 문장" not in str(original.value) + str(til.value)


@pytest.mark.parametrize(
    "change",
    [
        {"source_lines": [3]},  # 원문 하나를 빠뜨렸다
        {"source_lines": [3, 3, 3]},
        {"source_lines": [0, 3]},
        {"source_lines": [2, 3]},  # 빈 줄
        {"source_lines": [3, 99]},
        {"source_lines": ["3", 3]},
        {"first_line": 0},
        {"first_line": 2},  # 보내지 않은 머리말
        {"first_line": 9999},
        {"first_line": True},
        {"comparison_id": "0" * 32},
        {"rule_version": "original-v0"},
        {"finding": "passed"},
        {"note": "더한 항목"},
    ],
)
def test_wrong_answer_is_not_a_result(box: Box, change: dict[str, Any]) -> None:
    box.store()
    box.change = change
    assert box.compare() is None
    assert len(box.prompts) == 1


@pytest.mark.parametrize("failure", [TimeoutError(BODY_1), RetryableError("AI 호출 실패")])
def test_failed_call_is_not_a_result(box: Box, failure: Exception) -> None:
    box.store()
    box.failure = failure
    assert box.compare() is None
    assert len(box.prompts) == 1


def test_bodies_stay_out_of_logs_and_repr(
    box: Box, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    caplog.set_level(0)
    box.store()
    found = box.compare()
    box.failure = TimeoutError(BODY_1)
    assert box.compare() is None
    out = capsys.readouterr()
    shown = repr(found) + caplog.text + out.out + out.err
    assert ANSWER not in shown and "컨테이너를 지우면" not in shown


def test_result_fits_the_adoption_check(box: Box) -> None:
    """채택 단계가 읽은 최초본, 원문과 같은 것을 비교했다."""
    box.store()
    found = box.compare()
    assert found is not None
    reader = box.evidence_reader()
    ref = DocumentRef(document_id=DOC, version=1)
    _, content = reader._read_stored_til(ref)
    sources = reader._read_sources(_parse_stored(ref, content)[1])
    assert found.comparison.sources == tuple(row.source for row in sources)

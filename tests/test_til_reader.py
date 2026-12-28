"""채택한 정제본 읽기. 근거와 Drive는 가짜이고 채택 기록은 시험용 DB에 쌓는다. DB는 CI에만 있다."""

import os
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_adoption_node import (  # type: ignore[import-not-found]  # tests는 패키지가 아니다
    FILE,
    Til,
    assess,
    compared,
    doc,
    later,
    shared,
)

from adapters.db import connect
from common.exceptions import ManualRequiredError
from reelforge.adoption_node import Evidence
from reelforge.contracts.documents import DocumentRef
from reelforge.storyboard_node import AdoptedTil
from reelforge.til_reader import TilReader, _parse
from storyboard.pilot import Source

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
__all__ = ["doc"]  # pytest가 이름으로 찾는 fixture
REF = DocumentRef(document_id="TIL-DOC-001", version=1)
SAMPLE = "docs/til/sample/docker/TIL-DOC-001_docker-volume-lifecycle.md"


def text(ref: DocumentRef = REF) -> str:
    """docs/til/til-template-v2.2.md의 콘티 인계용 표와 그 앞뒤."""
    return f"""\
## 원문별 근거와 결론

| 근거 ID | 출처와 위치 |
|---|---|
| EV-01 | S01 |

## 콘티 인계용 공통 학습 자료

- topic · 컨테이너를 지우면 무엇이 남을까?
- answer · named volume의 파일만 남는다.
- visual_requirement · 지운 뒤 남는 파일을 비교한다.
- til_version · {ref.key}

| ref | text | 원문 근거 ID |
|---|---|---|
| {ref.fact(1)} | `a\\|b`로 나눈 파일은 사라진다. | EV-01 |
| {ref.fact(2)} | named volume은 남는다. | EV-01, EV-02 |

## P01·P02 처리 기록 (시스템 작성)

| 단계 | 처리 유형 |
|---|---|
| P01 | 통합 |
"""


class Files:
    def __init__(self, body: str) -> None:
        self.body = body
        self.read: list[tuple[str, str, str]] = []

    def read_til(self, file_id: str, sha256: str, sharing: str) -> str:
        self.read.append((file_id, sha256, sharing))
        return self.body


def reader(doc: Til) -> tuple[TilReader, Files, Any]:
    files = Files(text(doc.ref))
    state = {"run_id": "run-1", "normalized_ref": doc.ref.key}
    return TilReader(lambda run_id, ref: doc.now, files), files, state  # type: ignore[arg-type]


@needs_db
def test_adopted_til_is_read_for_the_storyboard(doc: Til) -> None:
    doc.run().start()
    read, files, state = reader(doc)
    til = read(state)
    assert (til.ref, til.sha256) == (doc.ref, FILE)
    assert (til.question, til.answer, til.visual_requirement) == (
        "컨테이너를 지우면 무엇이 남을까?",
        "named volume의 파일만 남는다.",
        "지운 뒤 남는 파일을 비교한다.",
    )
    assert til.facts == (
        Source(ref=doc.ref.fact(1), text="`a|b`로 나눈 파일은 사라진다."),
        Source(ref=doc.ref.fact(2), text="named volume은 남는다."),
    )
    assert files.read == [("f", FILE, "ALLOWED")]


@needs_db
@pytest.mark.parametrize("revoke", [False, True])
def test_adopted_til_reaches_three_speakers(
    doc: Til, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revoke: bool
) -> None:
    from test_storyboard_node import OUTPUT, SPEAKERS, World  # type: ignore[import-not-found]

    doc.run().start()
    read, files, state = reader(doc)
    state.update(til_sha256=FILE, expected=[])
    monkeypatch.setattr(World, "folder", tmp_path / "storyboards")
    world = World()
    world.node = replace(world.node, load_til=read)
    # 예시 콘티의 근거를 이 시험의 두 사실로 바꾼다.
    reply = OUTPUT.replace(REF.key, doc.ref.key)
    for n in range(3, 7):
        reply = reply.replace(doc.ref.fact(n), doc.ref.fact(2))
    world.replies = {speaker: [reply] for speaker in SPEAKERS}
    if revoke:

        def withdraw(s: Any) -> AdoptedTil:
            if files.read:
                doc.now = shared(doc.evidence, "FORBIDDEN")
            return read(s)

        world.node = replace(world.node, load_til=withdraw)
        with pytest.raises(ManualRequiredError, match="바뀐 정제본"):
            world.node(state)
        assert not world.inputs
        return

    try:
        result = world.node(state)
        assert result["expected"] == [f"run-1-{speaker}@1" for speaker in SPEAKERS]
        for speaker in SPEAKERS:
            (data,) = world.asked(speaker)
            assert data["topic"] == "컨테이너를 지우면 무엇이 남을까?"
            assert [item["ref"] for item in data["sources"]] == [doc.ref.fact(1), doc.ref.fact(2)]
    finally:
        with connect() as conn:
            for table in ("versions", "candidates"):
                conn.execute(
                    f"delete from storyboard_{table} where candidate_id = any(%s)",
                    ([f"run-1-{speaker}" for speaker in SPEAKERS],),
                )


CHANGED: dict[str, Callable[[Til], object]] = {
    "뒤에 반려함": lambda doc: doc.decide("REJECTED"),
    "평가 기록 없음": lambda doc: setattr(doc, "now", None),
    "다시 평가함": lambda doc: setattr(
        doc, "now", replace(doc.evidence, assessment=assess(evaluation_id="ev-2", key=doc.ref.key))
    ),
    "공유가 금지됨": lambda doc: setattr(doc, "now", shared(doc.evidence, "FORBIDDEN")),
    "다시 비교함": lambda doc: setattr(
        doc,
        "now",
        replace(doc.evidence, comparison=compared(doc.ref.document_id, comparison_id="cmp-2")),
    ),
}


@needs_db
@pytest.mark.parametrize("change", CHANGED.values(), ids=CHANGED.keys())
def test_til_changed_after_adoption_is_not_read(doc: Til, change: Callable[[Til], object]) -> None:
    doc.run().start()
    change(doc)
    read, files, state = reader(doc)
    with pytest.raises(ManualRequiredError, match="바뀐 정제본"):
        read(state)
    assert not files.read


@needs_db
def test_til_without_a_decision_is_not_read(doc: Til) -> None:
    read, files, state = reader(doc)
    with pytest.raises(ManualRequiredError, match="바뀐 정제본"):
        read(state)
    assert not files.read


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("| EV-01, EV-02 |", "|"),  # 마지막 사실을 건너뛰면 번호로는 알 수 없다
        ("- answer · named volume의 파일만 남는다.\n", ""),
        (f"til_version · {REF.key}", "til_version · TIL-DOC-001@2"),
        ("## 원문별 근거와 결론", "## 콘티 인계용 공통 학습 자료"),
        ("## 콘티 인계용 공통 학습 자료", "## 다른 제목"),
        (REF.fact(2), REF.fact(3)),
        (REF.fact(1), "TIL-DOC-002@1#1"),
        (f"| {REF.fact(2)} |", f"{REF.fact(2)} |"),  # 마지막 행의 여는 |가 빠짐
        (f"| {REF.fact(2)} |", f"  | {REF.fact(2)} |"),
        ("남는다.\n- visual", "남는다.\n단, 백업은 따로 한다.\n- visual"),
        ("- visual_requirement", "- answer · 다른 답\n- visual_requirement"),
        ("- visual_requirement", "- limit · 백업은 따로 한다.\n- visual_requirement"),
        ("- topic · 컨테이너를 지우면 무엇이 남을까?\n", ""),
        ("| named volume은 남는다. |", "| named volume은 남는다. | 덧붙인 칸 |"),
    ],
)
def test_unreadable_handoff_stops(old: str, new: str) -> None:
    assert old in text()
    with pytest.raises(ManualRequiredError, match="읽을 수 없습니다: TIL-DOC-001@1$"):
        _parse(REF, FILE, text().replace(old, new))


def test_real_document_is_read_with_every_fact() -> None:
    body = (Path(__file__).parents[1] / SAMPLE).read_text(encoding="utf-8")
    til = _parse(REF, FILE, body)
    assert til.question == "컨테이너를 지우고 다시 만들면 데이터는 어떻게 되나?"
    assert [fact.ref for fact in til.facts] == [REF.fact(n) for n in range(1, 6)]


def adopted_revision(doc: Til) -> None:
    """이전 판과 비교해 통과한 2판을 채택한다."""
    doc.ref = DocumentRef(document_id=doc.ref.document_id, version=2)
    doc.now = later(doc.evidence)
    doc.run().start()


MISSING_AFTER_ADOPTION: dict[str, Callable[[Evidence], Evidence]] = {
    "비교 기록 없음": lambda e: replace(e, revision=None),
    "비교 불합격": lambda e: replace(
        e, revision=e.revision and e.revision.model_copy(update={"adopted": False})
    ),
    "이전 판 공유 금지": lambda e: replace(
        e, previous=e.previous and e.previous.model_copy(update={"release": "BLOCK"})
    ),
}


@needs_db
def test_adopted_revision_is_read(doc: Til) -> None:
    adopted_revision(doc)
    read, files, state = reader(doc)
    assert read(state).ref == doc.ref
    assert len(files.read) == 1


@needs_db
@pytest.mark.parametrize(
    "change", MISSING_AFTER_ADOPTION.values(), ids=MISSING_AFTER_ADOPTION.keys()
)
def test_revision_without_its_comparison_is_not_read(
    doc: Til, change: Callable[[Evidence], Evidence]
) -> None:
    adopted_revision(doc)
    doc.now = change(doc.evidence)
    read, files, state = reader(doc)
    with pytest.raises(ManualRequiredError, match="바뀐 정제본"):
        read(state)
    assert not files.read


@needs_db
@pytest.mark.parametrize("field", ["run_id", "normalized_ref"])
def test_other_run_or_version_is_not_read(doc: Til, field: str) -> None:
    doc.run().start()
    read, files, state = reader(doc)
    other = {"run_id": "run-2", "normalized_ref": f"{doc.ref.document_id}@2"}
    mismatch = {field: other[field]}
    with pytest.raises(ManualRequiredError, match="바뀐 정제본"):
        read(state | mismatch)
    assert not files.read

"""채택한 정제본과 원문의 Documents 행. DB는 진짜고 Drive와 Notion은 가짜다. DB는 CI에만 있다."""

import json
import os
from collections.abc import Iterator
from hashlib import sha256
from typing import Any, cast

import pytest
from test_adoptions import APPROVE, REJECT, Til  # type: ignore[import-not-found]
from test_save_once import Killed, Service  # type: ignore[import-not-found]
from test_uploads import me  # type: ignore[import-not-found]

from adapters import (
    adoptions,
    documents,
    notion,
    resources,
    run_records,
    save_once,
    til_evaluations,
    uploads,
)
from adapters.db import connect
from adapters.storyboard_bodies import StoryboardBodies
from adapters.storyboard_records import StoryboardRecords
from adapters.til_evaluations import TilEvaluation
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from reelforge.contracts.documents import DocumentRef
from reelforge.refine_node import FACT_HEADER, HANDOFF, RECORDS, _file_name, _table
from reelforge.til_documents import register

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
__all__ = ["me"]  # pytest가 이름으로 찾는 fixture
SECRET_NAME = "홍길동-비공개.md"
OTHER_SOURCE = "56ab1f9f-4c5f-80b1-8d3b-d10a6b1d2f4e"


class Drive(Service):  # type: ignore[misc]
    def __init__(self) -> None:
        super().__init__("drive")

    def read_document(self, **values: Any) -> bytes:
        self.sent += 1
        for made in self.made:
            if made == values | {"content": made["content"]}:
                return bytes(made["content"])
        raise ManualRequiredError("없거나 다른 파일")


class Notion(Service):  # type: ignore[misc]
    """행마다 다른 페이지를 만들고, 작업 공간이 나눠 쓰는 rows 조회를 센다."""

    def __init__(self) -> None:
        super().__init__("notion")
        self.queries = 0
        self.fail_at = 0  # 몇 번째로 만들 때 error를 낼지
        self.error: BaseException = RetryableError("한도")
        self.after_making = False
        self.statuses: list[tuple[int, int]] = []  # 상태를 바꾼 판과 그때의 행 수

    def find(self, database: str, key: Any, *, source_id: str | None = None) -> Any:
        self.queries += 1
        return super().find(database, key, source_id=source_id or self.source_id(database))

    def create(self, database: str, values: dict[str, Any], **options: Any) -> Any:
        self.queries += 1
        self.address = {"url": "https://www.notion.so/" + os.urandom(16).hex()}
        if self.sent + 1 == self.fail_at:
            (self.after if self.after_making else self.before).append(self.error)
        return super().create(database, values, **options)

    def set_status(
        self, database: str, key: Any, column: str, value: str, *, page_id: str | None = None
    ) -> None:
        assert value in notion.COLUMNS["NOTION_DOCUMENTS_DATA_SOURCE_ID"][column].split()[1:]
        row = self.find(database, key)
        notion._check_page(row, page_id)
        row[column] = value
        self.statuses.append((row["Version"], len(self.made)))


class World:
    def __init__(self, me: str) -> None:
        self.me = me
        self.run_id = me
        self.drive, self.notion = Drive(), Notion()
        self.til = Til()
        self.code = os.urandom(4).hex().upper()
        self.uploads = 0
        self.hashes: dict[DocumentRef, str] = {}

    def source(self, revises: uploads.Source | None = None, *, save: bool = True) -> uploads.Source:
        self.uploads += 1
        name = f"{self.me}-{self.uploads}"
        file = uploads.NewFile(
            SECRET_NAME, name.encode(), "ALLOWED", revises.source_id if revises else None
        )
        (made,) = uploads.add(name, self.me, [file])
        assert made
        if save:
            uploads.saved(made, f"{name}-file")
        return made

    def document(
        self,
        *sources: uploads.Source | tuple[str, str],
        topic: str = "a",
        question: str = "무엇이 남을까?",
        stored: bool = True,
    ) -> DocumentRef:
        """정제본 한 판을 발급하고 Drive에 저장한다. 원문은 (번호, revision)으로 써도 된다."""
        body = os.urandom(8).hex()
        topic_id = f"{self.code.lower()}-{topic}"
        digest = sha256(body.encode()).hexdigest()
        issued = documents.issue(topic_id, self.code, digest, f"{topic_id}-{body}")
        ref = DocumentRef(document_id=issued.document_id, version=issued.version)
        if stored:
            pairs = [s if isinstance(s, tuple) else (s.source_id, s.revision) for s in sources]
            self._store(ref, markdown(ref, pairs, question))
        return ref

    def _store(self, ref: DocumentRef, text: str) -> None:
        file_id = save_once.save_document(
            cast(Any, self.drive),
            text.encode(),
            kind="text/markdown",
            folder_id="folder-1",
            name=_file_name(ref),
            resource_type="til_normalized",
            target_id=ref.document_id,
            version=ref.version,
            run_id=self.run_id,
        )
        documents.mark_stored(ref.document_id, ref.version, file_id)
        self.hashes[ref] = sha256(text.encode()).hexdigest()

    def evaluate(self, ref: DocumentRef, decision: Any) -> None:
        record = TilEvaluation(
            **ref.model_dump(),
            evaluation_id=f"{ref.key}-ev",
            run_id=self.run_id,
            rubric_version="v2",
            evaluator="judge",
            sha256=self.hashes[ref],
            decision=decision,
            release="CLEAR",
        )
        with connect() as conn:
            til_evaluations.save(conn, record)

    def decide(self, ref: DocumentRef, base: dict[str, Any]) -> None:
        change = ref.model_dump() | {"run_id": self.run_id, "sha256": self.hashes[ref]}
        with connect() as conn:
            adoptions.save(conn, self.til.record(base, base["decision"], **change))

    def register(self, ref: DocumentRef) -> str:
        return register(
            cast(Any, self.drive), self.notion, ref, self.hashes[ref], run_id=self.run_id
        )

    def rows(self, type_: str) -> list[dict[str, Any]]:
        return [row for row in self.notion.made if row["Type"] == type_]

    def row(self, document_id: str, version: int) -> dict[str, Any]:
        rows: list[dict[str, Any]] = self.notion.made
        (row,) = [
            row for row in rows if (row["Document ID"], row["Version"]) == (document_id, version)
        ]
        return row

    def raw(self, source: uploads.Source) -> dict[str, Any]:
        return self.row(f"SRC::upload::{source.source_id}", int(source.revision[1:]))

    def expire(self) -> None:
        with connect() as conn:
            conn.execute(
                "update external_resources set claim_expires_at = now() - interval '1 second'"
                " where run_id = %s and claim_expires_at is not null",
                (self.run_id,),
            )


def markdown(ref: DocumentRef, sources: list[tuple[str, str]], question: str) -> str:
    refs = [
        {"source_id": id_, "revision": revision, "location": "3~4행"} for id_, revision in sources
    ]
    front = {
        "source_namespace": "upload",
        "question": question,
        "source_refs": refs,
        "evidence_refs": [r | {"evidence_id": f"EV-{n:02}"} for n, r in enumerate(refs, 1)],
    }
    head = "".join(f"{key}: {json.dumps(value)}\n" for key, value in front.items())
    listed = f"- topic · {question}\n- answer · 비밀 답\n- visual_requirement · 비교"
    parts = [
        f"---\n{head}---\n",
        "## 적용 조건 및 예외",
        "- 적용 조건 · 비밀 조건\n",
        HANDOFF,
        f"{listed}\n- til_version · {ref.key}",
        _table(FACT_HEADER, [(ref.fact(1), "비밀 사실", "EV-01")]),
        RECORDS,
        "없음",
    ]
    return "\n\n".join(parts)


def page(row: dict[str, Any]) -> str:
    return notion._page_id(row, "Documents")


@pytest.fixture
def world(me: str, made_runs: list[str]) -> Iterator[World]:  # noqa: F811
    made_runs.append(me)
    run_records.set_status(me, "DRAFT")
    made = World(me)
    yield made
    with connect() as conn:
        for table in ("til_adoptions", "til_evaluations", "external_resources"):
            conn.execute(f"delete from {table} where run_id = %s", (me,))
        mine = f"TIL-{made.code}-%"
        for table in ("document_version_requests", "document_versions", "document_registry"):
            conn.execute(f"delete from {table} where document_id like %s", (mine,))


def test_first_version_links_its_source_and_is_found_by_storyboards(world: World) -> None:
    source = world.source()
    ref = world.document(source)
    world.evaluate(ref, "READY")
    made = world.register(ref)

    raw, til = world.notion.made
    file_id = f"{world.me}-1-file"
    assert raw == {
        "url": raw["url"],
        "Title": f"{source.source_id} r1",
        "Document ID": f"SRC::upload::{source.source_id}",
        "Version": 1,
        "Type": "RAW",
        "Drive File ID": file_id,
        "Drive URL": f"https://drive.google.com/file/d/{file_id}/view",
        "Content Hash": source.sha256,
    }
    (saved,) = world.drive.made
    assert til == {
        "url": til["url"],
        "Title": "무엇이 남을까?",
        "Document ID": ref.document_id,
        "Version": 1,
        "Type": "NORMALIZED",
        "Source Documents": [page(raw)],
        "Version Status": "ACTIVE",
        "Review Status": "READY",
        "Drive File ID": saved["file_id"],
        "Drive URL": f"https://drive.google.com/file/d/{saved['file_id']}/view",
        "Content Hash": world.hashes[ref],
    }
    assert made == page(til)
    storyboards = StoryboardRecords(
        StoryboardBodies(cast(Any, world.drive), "folder-1"), world.notion
    )
    assert storyboards._resolve_til(ref.document_id, ref.version, ref.key) == made
    sent = json.dumps(world.notion.made, ensure_ascii=False)
    assert SECRET_NAME not in sent and "비밀" not in sent
    assert not {"Author", "Review Reason"} & (raw.keys() | til.keys())
    assert all(world.me not in str(raw[name]) for name in ("Title", "Document ID"))


def test_registering_again_asks_notion_once_and_adds_nothing(world: World) -> None:
    first = world.source()
    world.document(first)
    ref = world.document(world.source(first), world.source())
    made = world.register(ref)
    count = len(world.notion.made)
    world.notion.queries = world.drive.sent = 0
    assert world.register(ref) == made
    assert (world.notion.queries, len(world.notion.made)) == (1, count)
    assert world.drive.sent == 1  # 앞 판본의 파일은 다시 읽지 않는다


def test_sources_are_linked_once_each_in_order(world: World) -> None:
    one, two = world.source(), world.source()
    ref = world.document(two, one, two)
    world.register(ref)
    linked = world.row(ref.document_id, 1)["Source Documents"]
    assert linked == [page(world.raw(two)), page(world.raw(one))]
    assert len(world.rows("RAW")) == 2


def test_two_tils_share_one_source_row(world: World) -> None:
    source = world.source()
    refs = [world.document(source, topic=topic) for topic in "ab"]
    for ref in refs:
        world.register(ref)
    (raw,) = world.rows("RAW")
    assert [row["Source Documents"] for row in world.rows("NORMALIZED")] == [[page(raw)]] * 2


def test_second_version_follows_the_stored_one(world: World) -> None:
    old_source, new_source = world.source(), world.source()
    first = world.document(old_source, question="막힌 질문")
    skipped = world.document(stored=False)
    third = world.document(new_source)
    world.evaluate(first, "HOLD")
    world.register(third)
    assert (skipped.version, third.version) == (2, 3)
    old, new = world.rows("NORMALIZED")
    assert (old["Version"], old["Version Status"], old["Review Status"]) == (1, "DRAFT", "HOLD")
    assert old["Source Documents"] == [page(world.raw(old_source))]
    assert "Previous Version" not in old
    assert (new["Version"], new["Version Status"]) == (3, "ACTIVE")
    assert "Review Status" not in new
    assert new["Previous Version"] == [page(old)]
    assert old["Title"] == new["Title"] == "무엇이 남을까?"
    assert world.notion.statuses == []


def test_revised_source_follows_the_saved_one(world: World) -> None:
    first = world.source()
    second = world.source(first)
    world.register(world.document(second))
    assert world.raw(second)["Previous Version"] == [page(world.raw(first))]
    assert "Previous Version" not in world.raw(first)


def test_unsaved_earlier_revision_is_not_linked(world: World) -> None:
    second = world.source(world.source(save=False))
    world.register(world.document(second))
    assert [row["Version"] for row in world.rows("RAW")] == [2]
    assert "Previous Version" not in world.raw(second)


@pytest.mark.parametrize("rejected_later", [False, True])
def test_earlier_adopted_version_is_superseded_first(world: World, rejected_later: bool) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    world.register(first)
    if rejected_later:
        world.decide(first, REJECT)
    second = world.document(source)
    world.decide(second, REJECT)
    third = world.document(source)
    world.decide(third, APPROVE)
    world.register(third)
    shown = {row["Version"]: row["Version Status"] for row in world.rows("NORMALIZED")}
    assert shown == {1: "SUPERSEDED", 2: "DRAFT", 3: "ACTIVE"}
    assert world.notion.statuses == [(1, 3)]  # 새 채택본의 행을 만들기 전이다
    world.register(third)
    assert len(world.notion.statuses) == 1


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("how", ["거절", "응답 유실", "종료"])
def test_stopping_midway_never_adds_a_second_row(world: World, fail_at: int, how: str) -> None:
    source = world.source()
    old = world.document(source)
    world.decide(old, APPROVE)
    ref = world.document(world.source(source), world.source())
    world.notion.fail_at = fail_at
    if how != "거절":
        world.notion.after_making = True
        world.notion.error = ManualRequiredError("모름") if how == "응답 유실" else Killed()
    if how == "응답 유실":  # create_row가 바로 찾아 확인한다
        world.register(ref)
    else:
        with pytest.raises(type(world.notion.error)):
            world.register(ref)
        world.expire()
    made = world.register(ref)
    keys = [(row["Document ID"], row["Version"]) for row in world.notion.made]
    assert len(keys) == len(set(keys)) == 5
    assert made == page(world.row(ref.document_id, 2))
    assert world.row(ref.document_id, 1)["Version Status"] == "SUPERSEDED"


def test_lost_row_that_is_not_found_stays_for_a_person(world: World) -> None:
    ref = world.document(world.source())
    world.notion.fail_at, world.notion.error = 1, ManualRequiredError("모름")
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            world.register(ref)
    assert world.notion.made == []


def test_other_file_than_the_adopted_one_stops(world: World) -> None:
    ref = world.document(world.source())
    with pytest.raises(ManualRequiredError, match="파일이 다릅니다"):
        register(cast(Any, world.drive), world.notion, ref, "a" * 64, run_id=world.run_id)
    assert world.notion.queries == 0


def test_changed_file_of_an_earlier_version_stops(world: World) -> None:
    source = world.source()
    world.document(source)
    ref = world.document(source)
    world.drive.made[0]["content"] += "\n고침".encode()
    with pytest.raises(ManualRequiredError, match="해시가 기록과 다릅니다"):
        world.register(ref)
    assert world.notion.queries == 0


def test_unreadable_til_stops_without_showing_it(world: World) -> None:
    ref = world.document(stored=False)
    world._store(ref, '---\nquestion: "비밀\n---\n비밀 본문')
    with pytest.raises(ManualRequiredError, match="형식") as error:
        world.register(ref)
    assert "비밀" not in str(error.value) and error.value.__suppress_context__
    assert world.notion.queries == 0


@pytest.mark.parametrize("revision", ["r0", "r01", "R1", "1", "r1a", "r١", "2026-12-23-r3"])
def test_revision_the_system_did_not_issue_stops(world: World, revision: str) -> None:
    source = world.source()
    with pytest.raises(ManualRequiredError, match="revision"):
        world.register(world.document((source.source_id, revision)))
    assert world.notion.queries == 0


def test_source_that_is_not_saved_stops(world: World) -> None:
    source = world.source(save=False)
    for topic, pair in (("a", source), ("b", (source.source_id, "r9"))):
        with pytest.raises(ManualRequiredError, match="저장을 마친 원문") as error:
            world.register(world.document(pair, topic=topic))
        assert SECRET_NAME not in str(error.value)
    assert world.notion.queries == 0


def test_rows_in_another_data_source_are_not_reused(world: World) -> None:
    source = world.source()
    world.register(world.document(source))
    count = len(world.notion.made)
    world.notion.source = OTHER_SOURCE
    with pytest.raises(FatalError, match="다른 내용이나 위치"):
        world.register(world.document(source, topic="b"))
    assert len(world.notion.made) == count


def test_row_changed_by_a_person_is_marked_unknown(world: World) -> None:
    ref = world.document(world.source())
    world.register(ref)
    world.row(ref.document_id, 1)["Content Hash"] = "b" * 64
    with pytest.raises(ManualRequiredError, match="Content Hash"):
        world.register(ref)
    work = resources.read(f"notion:documents:{ref.document_id}:v1")
    assert work and work.status == "UNKNOWN"


def test_row_waiting_for_a_person_is_not_linked(world: World) -> None:
    source = world.source()
    world.register(world.document(source))
    # 끝낸 뒤 UNKNOWN이 된 작업에는 페이지 ID가 남아 있다
    with connect() as conn:
        conn.execute(
            "update external_resources set status = 'UNKNOWN' where operation_key = %s",
            (f"notion:documents:SRC::upload::{source.source_id}:v1",),
        )
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        world.register(world.document(source, topic="b"))
    assert len(world.notion.made) == 2

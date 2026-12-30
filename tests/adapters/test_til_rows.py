"""채택한 정제본과 원문의 Documents 행. DB는 진짜고 Drive와 Notion은 가짜다. DB는 CI에만 있다."""

import dataclasses
import json
import os
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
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
from reelforge.adoption_evidence import AdoptionEvidenceReader
from reelforge.contracts.documents import DocumentRef
from reelforge.refine_node import FACT_HEADER, HANDOFF, RECORDS, _file_name, _table
from reelforge.til_documents import register, source_document_id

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
        self.trashed: set[str] = set()
        self.row_sources: dict[str, str] = {}
        self.status_errors: list[tuple[BaseException, bool]] = []

    def _trashed_ids(self) -> set[str]:
        return {pid for item in self.trashed for pid in notion._page_ids(item)}

    def find(self, database: str, key: Any, *, source_id: str | None = None) -> Any:
        self.queries += 1
        assert (source_id or self.source_id(database)) == self.source_id(database)
        if self.finding:
            raise self.finding.pop()
        trashed = self._trashed_ids()
        rows = [
            row
            for row in self.made
            if key.items() <= row.items() and notion._page_id(row, database) not in trashed
        ]
        if len(rows) > 1:
            raise ManualRequiredError("여러 개")
        if self.checked:
            self.checked.pop()()
        return rows[0] if rows else None

    def read(self, database: str, key: Any, page_id: str) -> dict[str, Any]:
        if notion._PAGE.fullmatch(page_id) is None:
            raise ManualRequiredError("Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요.")
        wanted = notion._page_ids(page_id)
        matches = [row for row in self.made if notion._page_ids(row["url"]) == wanted]
        if len(matches) != 1:
            raise ManualRequiredError("Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요.")
        row = matches[0]
        pid = notion._page_id(row, database)
        if self.row_sources.get(pid, self.source_id(database)) != self.source_id(database):
            raise ManualRequiredError("Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요.")
        if any(str(row.get(name)) != str(value) for name, value in key.items()):
            raise ManualRequiredError("Notion에서 찾는 행과 다른 페이지가 왔습니다. 확인하세요.")
        if pid in self._trashed_ids():
            raise ManualRequiredError("Notion에서 찾는 행이 휴지통에 있습니다. 확인하세요.")
        return dict(row)

    def create(self, database: str, values: dict[str, Any], **options: Any) -> Any:
        self.queries += 1
        self.address = {"url": "https://www.notion.so/" + os.urandom(16).hex()}
        if self.sent + 1 == self.fail_at:
            (self.after if self.after_making else self.before).append(self.error)
        row = super().create(database, values, **options)
        self.row_sources[notion._page_id(row, database)] = self.source_id(database)
        return row

    def set_status(
        self, database: str, key: Any, column: str, value: str, *, page_id: str | None = None
    ) -> None:
        assert value in notion.COLUMNS["NOTION_DOCUMENTS_DATA_SOURCE_ID"][column].split()[1:]
        row = self.find(database, key)
        notion._check_page(row, page_id)
        if self.status_errors:
            error, applied = self.status_errors.pop(0)
            if not applied:
                raise error
            row[column] = value
            self.statuses.append((row["Version"], len(self.made)))
            raise error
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
        self.evaluate(ref, "READY", evaluation_id=f"{ref.key}-first")

    def evaluate(
        self,
        ref: DocumentRef,
        decision: Any,
        *,
        evaluation_id: str | None = None,
        release: Any = "CLEAR",
    ) -> None:
        record = TilEvaluation(
            **ref.model_dump(),
            evaluation_id=evaluation_id or f"{ref.key}-ev",
            run_id=self.run_id,
            rubric_version="v2",
            evaluator="judge",
            sha256=self.hashes[ref],
            decision=decision,
            release=release,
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
        return self.row(source_id(source), int(source.revision[1:]))

    def expire(self) -> None:
        with connect() as conn:
            conn.execute(
                "update external_resources set claim_expires_at = now() - interval '1 second'"
                " where run_id = %s and claim_expires_at is not null",
                (self.run_id,),
            )


def source_id(source: uploads.Source) -> str:
    """새 원문의 Documents Document ID."""
    reader = AdoptionEvidenceReader(cast(Any, None))
    return source_document_id(reader, source.source_namespace, source.source_id)


def markdown(ref: DocumentRef, sources: list[tuple[str, str]], question: str) -> str:
    refs = [
        {"source_id": id_, "revision": revision, "location": "3~4행"} for id_, revision in sources
    ]
    front = {
        "source_namespace": "upload",
        "topic_id": "topic",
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
        "Document ID": source_id(source),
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


def test_registering_again_verifies_pages_without_querying(world: World) -> None:
    first = world.source()
    world.document(first)
    ref = world.document(world.source(first), world.source())
    made = world.register(ref)
    count = len(world.notion.made)
    world.notion.queries = world.drive.sent = 0
    assert world.register(ref) == made
    assert (world.notion.queries, len(world.notion.made)) == (0, count)
    assert world.drive.sent == 2  # 앞 판본의 파일도 함께 확인한다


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
    assert new["Review Status"] == "READY"
    assert new["Previous Version"] == [page(old)]
    assert old["Title"] == new["Title"] == "무엇이 남을까?"
    assert world.notion.statuses == []


def test_revised_source_follows_the_saved_one(world: World) -> None:
    first = world.source()
    second = world.source(first)
    world.register(world.document(second))
    assert world.raw(second)["Previous Version"] == [page(world.raw(first))]
    assert "Previous Version" not in world.raw(first)


Withdraw = Callable[[World, uploads.Source, DocumentRef], None]


def _forbid(world: World, source: uploads.Source, til: DocumentRef) -> None:
    _set_upload(source, "sharing", "FORBIDDEN")


def _delete(world: World, source: uploads.Source, til: DocumentRef) -> None:
    _set_upload(source, "deleted_at", datetime.now(UTC))


def _block(world: World, source: uploads.Source, til: DocumentRef) -> None:
    world.evaluate(til, "READY", evaluation_id=f"{til.key}-block", release="BLOCK")


def _set_upload(source: uploads.Source, column: str, value: Any) -> None:
    with connect() as conn:
        changed = conn.execute(
            f"update uploaded_files set {column} = %s"  # noqa: S608
            " where upload_id = %s and file_number = %s",
            (value, source.upload_id, source.file_number),
        )
    assert changed.rowcount == 1


@pytest.mark.parametrize("withdraw", [_forbid, _delete, _block])
def test_nothing_is_written_when_an_earlier_version_is_not_shared(
    world: World, withdraw: Withdraw
) -> None:
    old_source = world.source()
    first = world.document(old_source)
    second = world.document(world.source())
    withdraw(world, old_source, first)
    for _ in range(2):
        with pytest.raises(ManualRequiredError, match="공유 허용을 확인하지 못한"):
            world.register(second)
    assert (world.notion.made, world.notion.queries, world.notion.statuses) == ([], 0, [])


def test_sharing_decided_by_an_unknown_person_is_not_enough(world: World) -> None:
    til = world.document(world.source())
    with pytest.raises(ManualRequiredError, match="공유 허용을 확인하지 못한 원문"):
        register(
            cast(Any, world.drive),
            world.notion,
            til,
            world.hashes[til],
            run_id=world.run_id,
            allow_decider=lambda source: False,
        )
    assert (world.notion.made, world.notion.queries) == ([], 0)


def test_nothing_is_written_when_an_earlier_revision_is_not_shared(world: World) -> None:
    old = world.source()
    til = world.document(world.source(old))
    _forbid(world, old, til)
    with pytest.raises(ManualRequiredError, match="공유 허용을 확인하지 못한 원문"):
        world.register(til)
    assert (world.notion.made, world.notion.queries) == ([], 0)


@pytest.mark.parametrize("withdraw", [_forbid, _delete, _block])
@pytest.mark.parametrize("nth", [1, 2, 3, 4], ids=["raw1", "til1", "raw2", "til2"])
def test_sharing_withdrawn_while_searching_writes_no_more_links(
    world: World, monkeypatch: pytest.MonkeyPatch, nth: int, withdraw: Withdraw
) -> None:
    old_source = world.source()
    first = world.document(old_source)
    second = world.document(world.source())
    real_create, calls = world.notion.create, 0

    def create(database: str, values: dict[str, Any], **options: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == nth:  # 진짜 create는 먼저 조회하고, 만들기 직전에 before_write를 부른다
            withdraw(world, old_source, first)
        return real_create(database, values, **options)

    monkeypatch.setattr(world.notion, "create", create)
    with pytest.raises(RetryableError, match="공유 허용을 확인하지 못한"):
        world.register(second)
    assert len(world.notion.made) == nth - 1
    with pytest.raises(ManualRequiredError, match="공유 허용을 확인하지 못한"):
        world.register(second)
    assert len(world.notion.made) == nth - 1
    with connect() as conn:
        unknown = conn.execute(
            "select count(*) from external_resources where run_id = %s and status = 'UNKNOWN'",
            (world.run_id,),
        ).fetchone()
    assert unknown == (0,)  # 만들지 않은 행을 사람이 확인하게 남기지 않는다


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
    assert world.notion.statuses == [(1, 4)]  # 새 채택본의 행을 만들고 확인한 뒤다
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
            (f"notion:documents:{source_id(source)}:v1",),
        )
    with pytest.raises(ManualRequiredError, match="사람이 확인"):
        world.register(world.document(source, topic="b"))
    assert len(world.notion.made) == 2


@pytest.mark.parametrize(
    "tamper",
    [
        {"Drive File ID": "other-file"},
        {"Content Hash": "b" * 64},
        {"Version": 99},
        {"Drive URL": ""},
        {"Drive URL": None},
        {"Drive URL": "https://drive.google.com/file/d/other-file/view"},
        "trashed",
    ],
)
def test_tampered_or_trashed_raw_row_is_marked_unknown_and_not_linked(
    world: World, tamper: dict[str, Any] | str
) -> None:
    source = world.source()
    world.register(world.document(source, topic="a"))
    raw = world.raw(source)
    if tamper == "trashed":
        world.notion.trashed.add(page(raw))
    else:
        assert isinstance(tamper, dict)
        raw |= tamper
    second = world.document(source, topic="b")
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            world.register(second)
    work = resources.read(f"notion:documents:{source_id(source)}:v1")
    assert work and work.status == "UNKNOWN"
    assert len(world.notion.made) == 2


@pytest.mark.parametrize("tamper", [{"Drive File ID": "other-file"}, {"Drive URL": ""}, "trashed"])
def test_tampered_or_trashed_previous_raw_revision_stops_newer_revision(
    world: World, tamper: dict[str, Any] | str
) -> None:
    first = world.source()
    second = world.source(first)
    world.register(world.document(second, topic="a"))
    raw = world.raw(first)
    if tamper == "trashed":
        world.notion.trashed.add(page(raw))
    else:
        assert isinstance(tamper, dict)
        raw |= tamper
    next_til = world.document(second, topic="b")
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            world.register(next_til)
    work = resources.read(f"notion:documents:{source_id(first)}:v1")
    assert work and work.status == "UNKNOWN"
    assert len(world.notion.made) == 3


@pytest.mark.parametrize(
    "tamper",
    [
        {"Drive File ID": "other-file"},
        {"Content Hash": "b" * 64},
        {"Source Documents": [OTHER_SOURCE]},
        {"Version": 99},
        {"Drive URL": ""},
        {"Drive URL": None},
        {"Drive URL": "https://drive.google.com/file/d/other-file/view"},
        "trashed",
    ],
)
def test_tampered_or_trashed_earlier_normalized_row_is_marked_unknown(
    world: World, tamper: dict[str, Any] | str
) -> None:
    source = world.source()
    first = world.document(source)
    world.register(first)
    second = world.document(source)
    first_row = world.row(first.document_id, 1)
    if tamper == "trashed":
        world.notion.trashed.add(page(first_row))
    else:
        assert isinstance(tamper, dict)
        first_row |= tamper
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            world.register(second)
    work = resources.read(f"notion:documents:{first.document_id}:v1")
    assert work and work.status == "UNKNOWN"
    assert len(world.notion.made) == 2


def test_skipped_earlier_version_stored_later_raises_fatal_without_marking_unknown(
    world: World,
) -> None:
    source = world.source()
    world.document(source)
    skipped = world.document(stored=False)
    third = world.document(source)
    world.register(third)

    world._store(skipped, markdown(skipped, [(source.source_id, source.revision)], "질문"))
    with pytest.raises(FatalError, match="다른 내용이나 위치"):
        world.register(third)
    work = resources.read(f"notion:documents:{third.document_id}:v3")
    assert work and work.status == "DONE"
    assert len(world.rows("NORMALIZED")) == 3  # v1, v3 + 새로 만든 v2만 있고 중복은 없다


def test_blank_drive_url_on_created_row_is_marked_unknown(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = world.source()
    ref = world.document(source)
    real_create = world.notion.create

    def create_blank_url(database: str, values: dict[str, Any], **options: Any) -> Any:
        row = real_create(database, values, **options)
        if values.get("Type") == "NORMALIZED":
            row["Drive URL"] = ""
        return row

    monkeypatch.setattr(world.notion, "create", create_blank_url)
    with pytest.raises(ManualRequiredError, match="Drive URL"):
        world.register(ref)
    work = resources.read(f"notion:documents:{ref.document_id}:v1")
    assert work and work.status == "UNKNOWN"


def test_existing_draft_hold_row_is_synced_to_active_and_ready(world: World) -> None:
    source = world.source()
    first = world.document(source)
    world.evaluate(first, "HOLD")
    second = world.document(source)
    world.register(second)
    # 채택하지 않은 판본은 부르는 쪽이 등록하지 않는다. 앞 판본의 DRAFT 행만 쓰고 이 행은 물린다
    world.row(second.document_id, 2)["Version Status"] = "DRAFT"
    assert world.row(first.document_id, 1)["Version Status"] == "DRAFT"
    assert world.row(first.document_id, 1)["Review Status"] == "HOLD"

    world.evaluate(first, "READY", evaluation_id=f"{first.key}-ev2")
    world.decide(first, APPROVE)
    made = world.register(first)
    row = world.row(first.document_id, 1)
    assert made == page(row)
    assert (row["Version Status"], row["Review Status"]) == ("ACTIVE", "READY")
    assert len(world.rows("NORMALIZED")) == 2


def test_out_of_order_adoption_syncs_older_to_superseded_and_keeps_newer_active(
    world: World,
) -> None:
    source = world.source()
    first = world.document(source)
    second = world.document(source)
    world.decide(second, APPROVE)
    world.register(second)
    assert world.row(first.document_id, 1)["Version Status"] == "DRAFT"
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"

    world.decide(first, APPROVE)
    world.register(first)
    assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"
    assert len(world.rows("NORMALIZED")) == 2


@pytest.mark.parametrize("error", [RetryableError("한도"), ManualRequiredError("모름")])
def test_older_stays_active_when_newer_creation_fails_and_recovers_on_retry(
    world: World, error: BaseException
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)

    world.notion.fail_at = world.notion.sent + 1
    world.notion.error = error
    with pytest.raises(type(error)):
        world.register(second)
    assert world.row(first.document_id, 1)["Version Status"] == "ACTIVE"
    assert len(world.rows("NORMALIZED")) == 1

    if isinstance(error, RetryableError):
        world.register(second)
        assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
        assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"


@pytest.mark.parametrize("applied", [False, True])
def test_set_status_error_propagates_and_retry_converges(world: World, applied: bool) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)

    world.notion.status_errors.append((RetryableError("한도"), applied))
    with pytest.raises(RetryableError):
        world.register(second)
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"
    assert world.row(first.document_id, 1)["Version Status"] == (
        "SUPERSEDED" if applied else "ACTIVE"
    )

    world.register(second)
    assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"


def _active_versions(world: World, document_id: str) -> list[int]:
    return sorted(
        row["Version"]
        for row in world.rows("NORMALIZED")
        if row["Document ID"] == document_id and row.get("Version Status") == "ACTIVE"
    )


def _create_active_v2_row(
    world: World,
    source: uploads.Source,
    v2: DocumentRef,
    *,
    previous_page_id: str | None = None,
) -> dict[str, Any]:
    issued = documents.read(v2.document_id, v2.version)
    assert issued is not None and issued.drive_file_id is not None
    values: dict[str, str | int | float | list[str]] = {
        "Title": "무엇이 남을까?",
        "Document ID": v2.document_id,
        "Version": v2.version,
        "Type": "NORMALIZED",
        "Source Documents": [page(world.raw(source))],
        "Version Status": "ACTIVE",
        "Drive File ID": issued.drive_file_id,
        "Drive URL": f"https://drive.google.com/file/d/{issued.drive_file_id}/view",
        "Content Hash": world.hashes[v2],
    }
    if previous_page_id is not None:
        values["Previous Version"] = [previous_page_id]
    return save_once.create_row(world.notion, "Documents", values, run_id=world.run_id)


@pytest.mark.parametrize(
    "error", [None, RetryableError("한도"), ManualRequiredError("모름"), Killed()]
)
def test_v1_stays_active_on_reregister_when_approved_v2_creation_fails(
    world: World, error: BaseException | None
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)

    if error is not None:
        world.notion.fail_at = world.notion.sent + 1
        world.notion.after_making = False
        world.notion.error = error
        with pytest.raises(type(error)):
            world.register(second)

    # 만들었는지 모르는 상위 행은 뒤늦게 나타날 수 있어 없다고 보고 진행하지 않는다
    unsure = isinstance(error, (ManualRequiredError, Killed))
    if unsure:
        stop = ManualRequiredError if isinstance(error, ManualRequiredError) else RetryableError
        with pytest.raises(stop):
            world.register(first)
    else:
        world.register(first)
    assert len(world.rows("NORMALIZED")) == 1
    assert _active_versions(world, first.document_id) == [1]

    if unsure:
        if isinstance(error, Killed):
            world.expire()
        with pytest.raises(ManualRequiredError):
            world.register(second)
        assert _active_versions(world, first.document_id) == [1]
    else:
        world.register(second)
        assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
        assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"
        assert _active_versions(world, first.document_id) == [2]


@pytest.mark.parametrize("error", [ManualRequiredError("모름"), Killed()], ids=["unknown", "sent"])
def test_draft_is_not_activated_while_higher_row_may_appear_late(
    world: World, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    source = world.source()
    first = world.document(source)
    second = world.document(source)
    world.decide(second, APPROVE)
    # v2의 행은 만들어졌지만 응답을 잃었고 조회에도 아직 안 보인다
    world.notion.fail_at, world.notion.after_making = 3, True
    world.notion.error = error
    real_find, hidden = world.notion.find, True

    def find(database: str, key: Any, *, source_id: str | None = None) -> Any:
        row = real_find(database, key, source_id=source_id)
        return None if hidden and key["Document ID"] == second.document_id else row

    monkeypatch.setattr(world.notion, "find", find)
    with pytest.raises(type(error)):
        world.register(second)
    work = resources.read(f"notion:documents:{second.document_id}:v2")
    assert work and work.external_id is None
    assert work.status == ("SENT" if isinstance(error, Killed) else "UNKNOWN")

    world.decide(first, APPROVE)
    stop = RetryableError if isinstance(error, Killed) else ManualRequiredError
    with pytest.raises(stop):
        world.register(first)
    hidden = False  # 뒤늦게 나타난다
    if isinstance(error, Killed):
        world.register(first)
        assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
    else:
        with pytest.raises(ManualRequiredError):
            world.register(first)
        assert world.notion.statuses == []
    assert _active_versions(world, first.document_id) == [2]


@pytest.mark.parametrize("withdraw", [_forbid, _delete, _block])
def test_sharing_withdrawn_while_reading_existing_rows_changes_no_status(
    world: World, monkeypatch: pytest.MonkeyPatch, withdraw: Withdraw
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)
    world.notion.status_errors.append((RetryableError("한도"), False))
    with pytest.raises(RetryableError):
        world.register(second)
    row = world.row(second.document_id, 2)
    row["Version Status"] = "DRAFT"
    before = [dict(each) for each in world.notion.made]
    real_read = world.notion.read
    armed = True

    def read(database: str, key: Any, page_id: str) -> dict[str, Any]:
        nonlocal armed
        found = real_read(database, key, page_id)
        if armed and key["Document ID"] == second.document_id and key["Version"] == 2:
            armed = False
            withdraw(world, source, second)
        return found

    monkeypatch.setattr(world.notion, "read", read)
    with pytest.raises(ManualRequiredError, match="공유 허용을 확인하지 못한"):
        world.register(second)
    assert not armed
    assert (world.notion.made, world.notion.statuses) == (before, [])


@pytest.mark.parametrize("existing", [True, False], ids=["draft_row", "new_row"])
@pytest.mark.parametrize("undo_fails", [False, True])
def test_only_new_version_blocked_after_activation_keeps_the_valid_one(
    world: World, monkeypatch: pytest.MonkeyPatch, undo_fails: bool, existing: bool
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    first_page = world.register(first)
    second = world.document(source)
    world.evaluate(second, "READY", evaluation_id=f"{second.key}-ev2")
    world.decide(second, APPROVE)
    if existing:
        row = _create_active_v2_row(world, source, second, previous_page_id=first_page)
        row |= {"Version Status": "DRAFT", "Review Status": "READY"}
    real_set, real_create = world.notion.set_status, world.notion.create

    def set_status(database: str, key: Any, column: str, value: str, **options: Any) -> None:
        if value == "DRAFT" and undo_fails:
            raise RetryableError("한도")
        real_set(database, key, column, value, **options)
        if value == "ACTIVE":
            _block(world, source, second)

    def create(database: str, values: dict[str, Any], **options: Any) -> Any:
        made = real_create(database, values, **options)
        _block(world, source, second)
        return made

    monkeypatch.setattr(world.notion, "set_status", set_status)
    if not existing:
        monkeypatch.setattr(world.notion, "create", create)
    match = "ACTIVE로 남았을 수" if undo_fails else "공유 허용을 확인하지 못한 정제본"
    with pytest.raises(ManualRequiredError, match=match):
        world.register(second)
    shown = world.row(second.document_id, 2)
    assert world.row(first.document_id, 1)["Version Status"] == "ACTIVE"
    assert shown["Version Status"] == ("ACTIVE" if undo_fails else "DRAFT")
    assert shown["Review Status"] == "READY"
    if not undo_fails:
        world.register(first)  # 유효한 앞 판본은 그대로 다시 쓸 수 있다
        assert _active_versions(world, first.document_id) == [1]


@pytest.mark.parametrize("nth_from_last", [1, 2])
def test_block_seen_only_by_a_late_evaluation_read_never_succeeds(
    world: World, monkeypatch: pytest.MonkeyPatch, nth_from_last: int
) -> None:
    source = world.source()
    ref = world.document(source)
    world.evaluate(ref, "READY", evaluation_id=f"{ref.key}-ev2")
    world.decide(ref, APPROVE)
    world.register(ref)
    row = world.row(ref.document_id, 1)
    assert (row["Version Status"], row["Review Status"]) == ("ACTIVE", "READY")
    real, reads, block_at = AdoptionEvidenceReader, 0, 0

    def reader(*args: Any, **options: Any) -> Any:
        made = real(*args, **options)

        def read_evaluation(asked: DocumentRef) -> Any:
            nonlocal reads
            reads += 1
            found = made.read_evaluation(asked)
            return (
                found.model_copy(update={"release": "BLOCK"})
                if found and reads == block_at
                else found
            )

        return dataclasses.replace(made, read_evaluation=read_evaluation)

    monkeypatch.setattr("reelforge.til_documents.AdoptionEvidenceReader", reader)
    world.register(ref)  # 평가를 몇 번 읽는지 센다
    reads, block_at = 0, reads - nth_from_last + 1
    with pytest.raises(ManualRequiredError, match="공유 허용을 확인하지 못한 정제본"):
        world.register(ref)
    assert (row["Version Status"], row["Review Status"]) == ("DRAFT", "READY")


def test_v1_stays_active_on_reregister_when_approved_v2_is_still_draft(world: World) -> None:
    source = world.source()
    first = world.document(source)
    second = world.document(source)
    third = world.document(source)
    world.register(third)
    # 채택하지 않은 판본은 부르는 쪽이 등록하지 않는다. 앞 판본의 DRAFT 행만 쓰고 이 행은 물린다
    world.row(third.document_id, 3)["Version Status"] = "DRAFT"
    assert world.row(first.document_id, 1)["Version Status"] == "DRAFT"
    assert world.row(second.document_id, 2)["Version Status"] == "DRAFT"

    world.decide(first, APPROVE)
    world.register(first)
    assert world.row(first.document_id, 1)["Version Status"] == "ACTIVE"
    assert world.row(second.document_id, 2)["Version Status"] == "DRAFT"

    world.decide(second, APPROVE)
    world.notion.status_errors.append((RetryableError("한도"), False))
    with pytest.raises(RetryableError):
        world.register(second)
    assert world.row(second.document_id, 2)["Version Status"] == "DRAFT"

    world.register(first)
    assert world.row(first.document_id, 1)["Version Status"] == "ACTIVE"
    assert world.row(second.document_id, 2)["Version Status"] == "DRAFT"

    world.register(second)
    assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"


def test_concurrent_v1_and_v2_registration_is_serialized_and_converges_to_v2_active(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    second = world.document(source)
    other = world.document(source, topic="b")

    entered = threading.Event()
    release = threading.Event()
    real_create = world.notion.create

    def blocking_create(database: str, values: dict[str, Any], **options: Any) -> Any:
        if (
            values.get("Type") == "NORMALIZED"
            and values.get("Document ID") == first.document_id
            and values.get("Version") == 1
        ):
            entered.set()
            assert release.wait(timeout=5)
        return real_create(database, values, **options)

    monkeypatch.setattr(world.notion, "create", blocking_create)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(world.register, first)
        try:
            assert entered.wait(timeout=5)
            world.decide(second, APPROVE)
            with pytest.raises(RetryableError, match="진행 중"):
                world.register(second)
            world.register(other)
        finally:
            release.set()
        future.result(timeout=5)

    world.register(second)
    assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"
    assert _active_versions(world, first.document_id) == [2]


@pytest.mark.parametrize("delay_point", ["before_lock", "during_create", "during_set_status"])
def test_delayed_v1_write_after_v2_active_converges_to_single_v2_active(
    world: World, monkeypatch: pytest.MonkeyPatch, delay_point: str
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    second = world.document(source)
    triggered = False

    if delay_point == "before_lock":
        real_read = world.drive.read_document

        def delayed_read(**values: Any) -> bytes:
            nonlocal triggered
            data = real_read(**values)
            if not triggered:
                triggered = True
                world.decide(second, APPROVE)
                world.register(second)
            return data

        monkeypatch.setattr(world.drive, "read_document", delayed_read)
    elif delay_point == "during_create":
        real_create = world.notion.create

        def delayed_create(database: str, values: dict[str, Any], **options: Any) -> Any:
            nonlocal triggered
            row = real_create(database, values, **options)
            if (
                not triggered
                and values.get("Type") == "NORMALIZED"
                and values.get("Document ID") == first.document_id
                and values.get("Version") == 1
            ):
                triggered = True
                world.decide(second, APPROVE)
                _create_active_v2_row(world, source, second, previous_page_id=page(row))
            return row

        monkeypatch.setattr(world.notion, "create", delayed_create)
    else:
        v1_page_id = world.register(first)
        world.row(first.document_id, 1)["Version Status"] = "DRAFT"
        real_set_status = world.notion.set_status

        def delayed_set_status(
            database: str, key: Any, column: str, value: str, *, page_id: str | None = None
        ) -> None:
            nonlocal triggered
            if (
                not triggered
                and key == {"Document ID": first.document_id, "Version": 1}
                and column == "Version Status"
                and value == "ACTIVE"
            ):
                triggered = True
                world.decide(second, APPROVE)
                _create_active_v2_row(world, source, second, previous_page_id=v1_page_id)
            real_set_status(database, key, column, value, page_id=page_id)

        monkeypatch.setattr(world.notion, "set_status", delayed_set_status)

    world.register(first)
    assert triggered
    assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
    assert world.row(second.document_id, 2)["Version Status"] == "ACTIVE"
    assert _active_versions(world, first.document_id) == [2]


@pytest.mark.parametrize("change", ["draft", "rejected", "trashed"])
@pytest.mark.parametrize("v1_was_active", [True, False])
def test_v1_not_demoted_when_higher_version_becomes_invalid_during_save_til(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str, v1_was_active: bool
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    v1_page_id = world.register(first)
    if not v1_was_active:
        world.row(first.document_id, 1)["Version Status"] = "DRAFT"
    second = world.document(source)
    world.decide(second, APPROVE)
    v2_row = _create_active_v2_row(world, source, second, previous_page_id=v1_page_id)

    triggered = False
    real_read = world.notion.read

    def mutate_higher_during_save_til(database: str, key: Any, page_id: str) -> dict[str, Any]:
        nonlocal triggered
        row = real_read(database, key, page_id)
        if not triggered and key == {"Document ID": first.document_id, "Version": 1}:
            triggered = True
            if change == "draft":
                v2_row["Version Status"] = "DRAFT"
            elif change == "rejected":
                world.decide(second, REJECT)
            else:
                world.notion.trashed.add(page(v2_row))
        return row

    monkeypatch.setattr(world.notion, "read", mutate_higher_during_save_til)

    if change == "draft":
        world.register(first)
        assert triggered
        assert _active_versions(world, first.document_id) == [1]
        return

    # 다시 불러도 사람이 상위 행을 정리하기 전에는 새 ACTIVE를 만들지 않는다
    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            world.register(first)
    assert triggered
    assert _active_versions(world, first.document_id) == ([1, 2] if v1_was_active else [2])
    if change == "rejected":
        with connect() as conn:
            decided = adoptions.latest(conn, second)
        assert decided is not None and decided.decision == "REJECTED"
        work = resources.read(f"notion:documents:{second.document_id}:v2")
        assert work is not None and work.status == "DONE"
        v2_row["Version Status"] = "SUPERSEDED"
        world.register(first)
        assert _active_versions(world, first.document_id) == [1]


@pytest.mark.parametrize("sent", [False, True], ids=["done", "sent"])
@pytest.mark.parametrize("change", ["rejected", "draft", "ledger"])
def test_higher_version_changed_while_it_is_verified_is_not_used(
    world: World, monkeypatch: pytest.MonkeyPatch, change: str, sent: bool
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    v1_page_id = world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)
    v2_row = _create_active_v2_row(world, source, second, previous_page_id=v1_page_id)
    v2_work = f"notion:documents:{second.document_id}:v2"
    if sent:
        _mark_sent(v2_work)
    issued = documents.read(second.document_id, 2)
    assert issued is not None
    armed = True
    real_read = world.drive.read_document

    def change_during_verification(**values: Any) -> bytes:
        nonlocal armed
        data = bytes(real_read(**values))
        # 상위 판본의 파일은 채택 목록과 작업 기록을 읽은 뒤에 읽는다
        if armed and values.get("file_id") == issued.drive_file_id:
            armed = False
            if change == "rejected":
                world.decide(second, REJECT)
            elif change == "draft":
                v2_row["Version Status"] = "DRAFT"
            else:
                with connect() as conn:
                    conn.execute(
                        "update external_resources set content_hash = %s where operation_key = %s",
                        ("e" * 64, v2_work),
                    )
        return data

    monkeypatch.setattr(world.drive, "read_document", change_during_verification)
    if change == "draft":
        world.register(first)
        assert _active_versions(world, first.document_id) == [1]
    else:
        with pytest.raises(RetryableError, match="확인하는 동안"):
            world.register(first)
        assert world.notion.statuses == []
        assert _active_versions(world, first.document_id) == [1, 2]
        with pytest.raises(ManualRequiredError):
            world.register(first)
        assert world.notion.statuses == []
    assert not armed


def _mark_sent(operation_key: str) -> None:
    with connect() as conn:
        conn.execute(
            "update external_resources set status = 'SENT', external_id = null, url = null,"
            " claimed_by = 'worker', claim_expires_at = now() + interval '5 minutes'"
            " where operation_key = %s",
            (operation_key,),
        )


@pytest.mark.parametrize(
    "tamper",
    [
        {"Source Documents": [OTHER_SOURCE]},
        {"Previous Version": [OTHER_SOURCE]},
        {"Previous Version": []},
        "work_content_hash",
        "raw_tampered",
    ],
)
def test_v1_stays_active_when_higher_active_row_has_tampered_relations_or_ledger_mismatch(
    world: World, tamper: dict[str, Any] | str
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    v1_page_id = world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)
    v2_row = _create_active_v2_row(world, source, second, previous_page_id=v1_page_id)

    if tamper == "work_content_hash":
        with connect() as conn:
            conn.execute(
                "update external_resources set content_hash = %s where operation_key = %s",
                ("c" * 64, f"notion:documents:{second.document_id}:v2"),
            )
    elif tamper == "raw_tampered":
        world.raw(source)["Drive File ID"] = "other-raw-file"
    else:
        assert isinstance(tamper, dict)
        v2_row |= tamper

    for _ in range(2):
        with pytest.raises(ManualRequiredError):
            world.register(first)
    assert world.row(first.document_id, 1)["Version Status"] == "ACTIVE"
    if isinstance(tamper, dict):
        work = resources.read(f"notion:documents:{second.document_id}:v2")
        assert work and work.status == "UNKNOWN"


@pytest.mark.parametrize(
    ("case", "should_demote"),
    [
        ("valid", True),
        ("tampered_source", False),
        ("tampered_previous", False),
        ("work_content_hash", False),
    ],
)
def test_v1_stays_active_when_higher_sent_row_differs_from_ledger(
    world: World, case: str, should_demote: bool
) -> None:
    source = world.source()
    first = world.document(source)
    world.decide(first, APPROVE)
    v1_page_id = world.register(first)
    second = world.document(source)
    world.decide(second, APPROVE)
    v2_row = _create_active_v2_row(world, source, second, previous_page_id=v1_page_id)

    _mark_sent(f"notion:documents:{second.document_id}:v2")
    if case == "tampered_source":
        v2_row["Source Documents"] = [OTHER_SOURCE]
    elif case == "tampered_previous":
        v2_row["Previous Version"] = [OTHER_SOURCE]
    elif case == "work_content_hash":
        with connect() as conn:
            conn.execute(
                "update external_resources set content_hash = %s where operation_key = %s",
                ("d" * 64, f"notion:documents:{second.document_id}:v2"),
            )

    if should_demote:
        world.register(first)
        assert world.row(first.document_id, 1)["Version Status"] == "SUPERSEDED"
        assert _active_versions(world, first.document_id) == [2]
    else:
        for _ in range(2):
            with pytest.raises(ManualRequiredError):
                world.register(first)
        assert world.row(first.document_id, 1)["Version Status"] == "ACTIVE"

"""업로드 결과와 공유 여부 저장. docs/schema.md 7절의 업로드 사례를 따른다. DB는 CI에만 있다."""

import os
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import psycopg
import pytest

from adapters import learning_topics, migrate
from adapters.db import connect
from adapters.uploads import (
    NOT_MARKDOWN,
    NOT_SAVED,
    NewFile,
    Result,
    Source,
    SourceNotFound,
    UploadConflict,
    _update,
    add,
    assign_topic,
    delete_source,
    failed,
    find,
    latest_for_source,
    latest_for_topic,
    originals,
    results,
    saved,
    topic_changes,
)
from common.exceptions import FatalError
from ports.files import Sharing
from reelforge.contracts.documents import SourceRef
from reelforge.preflight import TilPreflight

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")


@pytest.fixture
def me() -> Iterator[str]:
    """시험마다 다른 사람. 업로드 ID와 본문의 앞에도 붙인다."""
    migrate.run()
    name = "user-" + os.urandom(4).hex()
    people = [name, f"{name}-other"]
    with connect() as conn:
        for person in people:
            conn.execute(
                "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                (person, f"{person}@example.com", person),
            )
    yield name
    with connect() as conn:
        topic_ids = [
            row[0]
            for row in conn.execute(
                "select distinct topic_id from uploaded_files"
                " where uploaded_by = any(%s) and topic_id is not null",
                (people,),
            ).fetchall()
        ]
        # 다시 올린 행이 처음 행을 가리키므로 한꺼번에 지운다
        conn.execute("delete from uploaded_files where uploaded_by = any(%s)", (people,))
        extra_ids = [
            row[0]
            for row in conn.execute(
                "select topic_id from learning_topics where question like %s",
                (f"{name}%",),
            ).fetchall()
        ]
        all_topics = list({*topic_ids, *extra_ids})
        if all_topics:
            conn.execute(
                "delete from learning_topic_changes where topic_id = any(%s)", (all_topics,)
            )
            conn.execute("delete from learning_topics where topic_id = any(%s)", (all_topics,))
        conn.execute("delete from users where user_id = any(%s)", (people,))


def md(me: str, sharing: Sharing = "ALLOWED", name: str = "til.md", body: str = "본문") -> NewFile:
    return NewFile(name, f"{me} {body}".encode(), sharing)


def upload(me: str, number: int, *files: NewFile, by: str = "") -> Source:
    source = add(f"{me}-{number}", by or me, list(files))[0]
    assert source
    return source


def test_each_file_gets_its_own_result(me: str) -> None:
    files = [md(me), NewFile("메모.pdf", b"x", "ALLOWED"), md(me, name="B.MD", body="다른 글")]
    first, pdf, second = add(f"{me}-1", me, files)
    assert first and second and pdf is None
    assert first.source_id != second.source_id
    SourceRef(
        source_namespace=first.source_namespace,
        source_id=first.source_id,
        revision=first.revision,
        location="1행",
    )
    saved(first, f"{me}-file")
    failed(second)
    assert results(f"{me}-1", me) == [
        Result(1, "til.md", "SAVED", None),
        Result(2, "메모.pdf", "FAILED", NOT_MARKDOWN),
        Result(3, "B.MD", "FAILED", NOT_SAVED),
    ]
    assert results(f"{me}-1", f"{me}-other") == []

    found = find(first.source_namespace, first.source_id, first.revision)
    assert found == replace(first, status="SAVED", drive_file_id=f"{me}-file")
    assert found.sharing_decided_at and found.sharing_decided_at.tzinfo
    assert found.sharing_decided_by == me
    assert find(first.source_namespace, first.source_id, "r2") is None


def test_same_request_does_not_add_files(me: str) -> None:
    files = [md(me), md(me), NewFile("a.txt", b"", "UNKNOWN")]
    assert add(f"{me}-1", me, files) == add(f"{me}-1", me, files)
    assert len(results(f"{me}-1", me)) == 3
    for user, changed in [(f"{me}-other", files), (me, files[:2]), (me, [md(me, body="고침")])]:
        with pytest.raises(UploadConflict, match="같은 업로드 ID"):
            add(f"{me}-1", user, changed)
    assert len(results(f"{me}-1", me)) == 3


@pytest.mark.parametrize(
    ("before", "again", "after"),
    [
        ("ALLOWED", "FORBIDDEN", "FORBIDDEN"),
        ("FORBIDDEN", "ALLOWED", "FORBIDDEN"),
        ("UNKNOWN", "ALLOWED", "ALLOWED"),
        ("UNKNOWN", "FORBIDDEN", "FORBIDDEN"),
        ("ALLOWED", "UNKNOWN", "ALLOWED"),
    ],
)
def test_uploading_again_never_lifts_a_ban(
    me: str, before: Sharing, again: Sharing, after: Sharing
) -> None:
    first = upload(me, 1, md(me, before))
    assert (first.sharing, first.sharing_decided_at is None) == (before, before == "UNKNOWN")
    assert first.sharing_decided_by == (None if before == "UNKNOWN" else me)
    second = upload(me, 2, md(me, again), by=f"{me}-other")
    assert second.sharing == after
    assert second.sharing_decided_by == (me if after == before else f"{me}-other")
    assert (second.source_id, second.upload_id) == (first.source_id, first.upload_id)
    with connect() as conn:
        row = conn.execute(
            "select sharing_decided_by from uploaded_files where upload_id = %s", (f"{me}-1",)
        ).fetchone()
    assert row == (me if after == before else f"{me}-other",)


def test_first_uploader_can_confirm_what_another_person_allowed(me: str) -> None:
    other = f"{me}-other"
    check = TilPreflight(frozenset({("ai", "project")}))
    seen = []
    steps: list[tuple[str, Sharing]] = [
        *((me, "UNKNOWN"), (other, "ALLOWED"), (me, "ALLOWED")),
        *((other, "ALLOWED"), (other, "FORBIDDEN"), (me, "ALLOWED")),
    ]
    for number, (user, sharing) in enumerate(steps, start=1):
        source = upload(me, number, md(me, sharing), by=user)
        saved(source, f"{me}-file")
        ref = SourceRef(
            source_namespace=source.source_namespace,
            source_id=source.source_id,
            revision=source.revision,
            location="1행",
        )
        sent = check.refine("{}", sources=(ref,), service="ai", project="project")
        seen.append((source.sharing_decided_by, sent.checks[0].sharing_ok))
    # 외부 AI로는 처음 올린 사람이 허용한 동안에만 보낼 수 있고, 금지는 풀리지 않는다
    assert seen == [
        *((None, False), (other, False), (me, True)),
        *((me, True), (other, False), (other, False)),
    ]


@pytest.mark.parametrize("order", [("ALLOWED", "FORBIDDEN"), ("FORBIDDEN", "ALLOWED")])
def test_same_file_twice_in_one_upload_shows_the_final_decision(
    me: str, order: tuple[Sharing, Sharing]
) -> None:
    first, second = add(f"{me}-1", me, [md(me, sharing) for sharing in order])
    assert first and first.sharing == "FORBIDDEN"
    assert first == second == find(first.source_namespace, first.source_id, first.revision)


def test_failed_save_is_finished_by_uploading_again(me: str) -> None:
    failed(upload(me, 1, md(me)))
    again = upload(me, 2, md(me), by=f"{me}-other")
    assert again.drive_file_id is None
    failed(again)
    for number, user in [(1, me), (2, f"{me}-other")]:
        assert results(f"{me}-{number}", user) == [Result(1, "til.md", "FAILED", NOT_SAVED)]
    for _ in range(2):
        saved(again, f"{me}-file")
    failed(again)  # 늦게 온 실패
    upload(me, 3, md(me))
    for number, user in [(1, me), (2, f"{me}-other"), (3, me)]:
        assert results(f"{me}-{number}", user) == [Result(1, "til.md", "SAVED", None)]


def test_drive_file_belongs_to_one_source(me: str) -> None:
    first, second = upload(me, 1, md(me)), upload(me, 2, md(me, body="다른 글"))
    saved(first, f"{me}-file")
    with pytest.raises(FatalError, match="다른 파일로 저장"):
        saved(first, f"{me}-file2")
    with pytest.raises(FatalError, match="이미 쓴 Drive"):
        saved(second, f"{me}-file")


def test_uploading_at_once_registers_one_source(me: str) -> None:
    with ThreadPoolExecutor(8) as pool:
        same = list(pool.map(lambda n: upload(me, n, md(me)).source_id, range(8)))
        other = list(pool.map(lambda n: upload(me, n, md(me, body=str(n))).source_id, range(8, 16)))
    assert len(set(same)) == 1
    assert len({*same, *other}) == 9


def test_revised_file_becomes_the_next_revision_of_the_same_source(me: str) -> None:
    first = upload(me, 1, md(me))
    saved(first, f"{me}-file")
    before = find(first.source_namespace, first.source_id, "r1")
    second = upload(me, 2, replace(md(me, body="고침"), revises=first.source_id))
    third = upload(me, 3, replace(md(me, body="또 고침"), revises=first.source_id))
    assert [(s.source_id, s.revision) for s in (second, third)] == [
        (first.source_id, "r2"),
        (first.source_id, "r3"),
    ]
    assert second.drive_file_id is None
    saved(second, f"{me}-file2")
    assert find(first.source_namespace, first.source_id, "r1") == before
    assert upload(me, 4, md(me, body="새 글")).source_id != first.source_id


def test_retry_or_same_content_adds_no_revision(me: str) -> None:
    first = upload(me, 1, md(me))
    revised = replace(md(me, body="고침"), revises=first.source_id)
    assert upload(me, 2, revised) == upload(me, 2, revised) == upload(me, 3, revised)
    with pytest.raises(UploadConflict, match="같은 업로드 ID"):
        add(f"{me}-2", me, [replace(revised, revises=None)])
    with pytest.raises(UploadConflict, match="같은 업로드 ID"):
        add(f"{me}-1", me, [replace(md(me), revises=first.source_id)])
    # 예전 내용으로 되돌려도 그 판본을 다시 쓴다
    assert upload(me, 4, replace(md(me), revises=first.source_id)).revision == "r1"
    assert find(first.source_namespace, first.source_id, "r3") is None


def test_retry_of_reused_content_rejects_changed_revises(me: str) -> None:
    first = upload(me, 1, md(me))
    second = upload(me, 2, replace(md(me, body="고침"), revises=first.source_id))
    other_mine = upload(me, 3, md(me, body="다른 글"))

    reused_rev = replace(md(me, body="고침"), revises=first.source_id)
    assert upload(me, 4, reused_rev) == second
    assert upload(me, 4, reused_rev) == second
    for changed in (None, other_mine.source_id):
        with pytest.raises(UploadConflict, match="같은 업로드 ID"):
            add(f"{me}-4", me, [replace(reused_rev, revises=changed)])

    plain_dup = md(me, body="고침")
    assert upload(me, 5, plain_dup) == second
    assert upload(me, 5, plain_dup) == second
    with pytest.raises(UploadConflict, match="같은 업로드 ID"):
        add(f"{me}-5", me, [replace(plain_dup, revises=first.source_id)])

    reused_r1 = replace(md(me), revises=first.source_id)
    assert upload(me, 6, reused_r1) == first
    assert upload(me, 6, reused_r1) == first
    with pytest.raises(UploadConflict, match="같은 업로드 ID"):
        add(f"{me}-6", me, [replace(reused_r1, revises=None)])

    pdf_rev = NewFile("메모.pdf", b"x", "ALLOWED", revises=first.source_id)
    assert add(f"{me}-7", me, [pdf_rev]) == [None]
    assert add(f"{me}-7", me, [pdf_rev]) == [None]
    with pytest.raises(UploadConflict, match="같은 업로드 ID"):
        add(f"{me}-7", me, [replace(pdf_rev, revises=None)])


def test_db_requires_the_revised_source_on_later_revisions(me: str) -> None:
    source_id = upload(me, 1, md(me)).source_id
    revised = replace(md(me, body="고침"), revises=source_id)
    upload(me, 2, revised)
    upload(me, 3, revised)  # 원문 번호가 없는 중복 행
    other = upload(me, 4, md(me, body="다른 글")).source_id

    def update(number: int, target: str | None) -> None:
        with connect() as conn:
            conn.execute(
                "update uploaded_files set revises_source_id = %s where upload_id = %s",
                (target, f"{me}-{number}"),
            )

    def insert(revision: str, target: str | None) -> None:
        with connect() as conn:
            conn.execute(
                "insert into uploaded_files (upload_id, file_number, file_name, status, sharing,"
                " source_namespace, source_id, revision, sha256, uploaded_by, revises_source_id)"
                " values (%s, 1, 'a.md', 'PENDING', 'UNKNOWN', 'upload', %s, %s, %s, %s, %s)",
                (f"{me}-{revision}", source_id, revision, os.urandom(32).hex(), me, target),
            )

    for target in (None, other):
        with pytest.raises(FatalError, match="CheckViolation"):
            insert("r3", target)
        with pytest.raises(FatalError, match="CheckViolation"):
            update(2, target)
        update(3, target)
    with pytest.raises(FatalError, match="CheckViolation"):
        update(1, source_id)
    update(1, None)
    insert("r3", source_id)


@pytest.mark.parametrize("asked", ["ALLOWED", "UNKNOWN", "FORBIDDEN"])
def test_ban_on_any_earlier_revision_continues(me: str, asked: Sharing) -> None:
    first = upload(me, 1, md(me))
    upload(me, 2, replace(md(me, body="고침"), revises=first.source_id))
    # 다른 사람이 첫 판본만 금지해도 뒤 판본은 다시 올리기 전에 바로 금지된다
    upload(me, 3, md(me, "FORBIDDEN"), by=f"{me}-other")
    second = find(first.source_namespace, first.source_id, "r2")
    assert second and second.sharing == "FORBIDDEN"
    assert second.sharing_decided_by == f"{me}-other"
    third = upload(me, 4, replace(md(me, asked, body="또 고침"), revises=first.source_id))
    assert (third.revision, third.sharing) == ("r3", "FORBIDDEN")
    assert third.sharing_decided_by == f"{me}-other"
    assert third.sharing_decided_at
    # 이미 있는 판본의 내용을 다시 올려도 금지를 이어받고, 허용으로 풀리지 않는다
    again = upload(me, 5, replace(md(me, body="고침"), revises=first.source_id))
    assert (again.revision, again.sharing) == ("r2", "FORBIDDEN")
    assert upload(me, 6, md(me, body="또 고침")).sharing == "FORBIDDEN"


@pytest.mark.parametrize("reverse", [False, True])
def test_ban_and_new_revision_in_one_upload_forbids_both(me: str, reverse: bool) -> None:
    first = upload(me, 1, md(me))
    batch = [md(me, "FORBIDDEN"), replace(md(me, "ALLOWED", body="고침"), revises=first.source_id)]
    if reverse:
        batch.reverse()
    sources = add(f"{me}-2", me, batch)
    assert all(source and source.sharing == "FORBIDDEN" for source in sources)
    second = find(first.source_namespace, first.source_id, "r2")
    assert second and second.sharing == "FORBIDDEN"
    assert second.sharing_decided_by == me


def test_ban_on_later_revision_does_not_forbid_earlier_revision(me: str) -> None:
    first = upload(me, 1, md(me, "ALLOWED"))
    upload(me, 2, replace(md(me, "FORBIDDEN", body="고침"), revises=first.source_id))
    third = upload(me, 3, replace(md(me, "ALLOWED", body="또 고침"), revises=first.source_id))
    earlier = find(first.source_namespace, first.source_id, "r1")
    assert earlier and earlier.sharing == "ALLOWED"
    assert (third.revision, third.sharing, third.sharing_decided_by) == ("r3", "FORBIDDEN", me)


@pytest.mark.parametrize("asked", ["ALLOWED", "UNKNOWN", "FORBIDDEN"])
def test_revision_without_a_ban_needs_its_own_confirmation(me: str, asked: Sharing) -> None:
    first = upload(me, 1, md(me))
    second = upload(me, 2, replace(md(me, asked, body="고침"), revises=first.source_id))
    assert (second.sharing, second.sharing_decided_by) == (
        asked,
        None if asked == "UNKNOWN" else me,
    )


def test_only_my_own_source_can_be_revised(me: str) -> None:
    other_user = f"{me}-other"
    mine, other = upload(me, 1, md(me)), upload(me, 2, md(me, body="남의 글"), by=other_user)
    # 같은 내용을 다시 올린 사람은 원문 주인이 아니므로 목록에 나오지 않고 고칠 수도 없다
    upload(me, 3, md(me), by=other_user)
    assert originals(other_user) == [
        o for o in originals(other_user) if o.source_id != mine.source_id
    ]
    revised = md(me, body="고침")
    with pytest.raises(FatalError, match="고칠 원문"):
        add(f"{me}-4", other_user, [replace(revised, revises=mine.source_id)])
    for wrong in (other.source_id, "S999999", ""):
        with pytest.raises(FatalError, match="고칠 원문"):
            add(f"{me}-5", me, [md(me, body="함께 올린 글"), replace(revised, revises=wrong)])
    # 이미 다른 원문으로 등록한 내용은 이 원문의 판본이 될 수 없다
    with pytest.raises(UploadConflict, match="다른 원문으로"):
        add(f"{me}-5", me, [replace(md(me, body="남의 글"), revises=mine.source_id)])
    with pytest.raises(FatalError, match="하나만"):
        add(
            f"{me}-5",
            me,
            [replace(md(me, body=body), revises=mine.source_id) for body in ("고침", "또 고침")],
        )
    for pair in (
        [revised, replace(revised, revises=mine.source_id)],
        [replace(revised, revises=mine.source_id), revised],
    ):
        with pytest.raises(FatalError, match="서로 다른 원문"):
            add(f"{me}-5", me, pair)
    assert results(f"{me}-5", me) == []
    assert add(f"{me}-6", me, [NewFile("메모.pdf", b"x", "ALLOWED", revises=mine.source_id)]) == [
        None
    ]
    assert results(f"{me}-6", me) == [Result(1, "메모.pdf", "FAILED", NOT_MARKDOWN)]
    assert find(mine.source_namespace, mine.source_id, "r2") is None


def test_revising_at_once_never_shares_a_number(me: str) -> None:
    source_id = upload(me, 0, md(me)).source_id

    def revise(number: int) -> str:
        # 두 요청씩 내용이 같다
        body = f"고침 {number // 2}"
        return upload(me, number, replace(md(me, body=body), revises=source_id)).revision

    with ThreadPoolExecutor(8) as pool:
        made = list(pool.map(revise, range(2, 10)))
    assert made[::2] == made[1::2]
    assert set(made) == {"r2", "r3", "r4", "r5"}


def test_my_originals_show_the_latest_revision_once(me: str) -> None:
    first = upload(me, 1, md(me, name="처음.md"))
    second, third = add(
        f"{me}-2",
        me,
        [md(me, name="둘.md", body="둘"), md(me, name="셋.md", body="셋")],
    )
    assert second and third
    upload(me, 3, md(me, name="남.md", body="남의 글"), by=f"{me}-other")
    upload(me, 4, md(me, name="다시.md"))
    add(f"{me}-5", me, [NewFile("메모.pdf", b"x", "ALLOWED")])
    upload(me, 6, replace(md(me, name="고침.md", body="고침"), revises=first.source_id))
    assert [(o.source_id, o.file_name, o.revision) for o in originals(me)] == [
        (first.source_id, "고침.md", "r2"),
        (third.source_id, "셋.md", "r1"),
        (second.source_id, "둘.md", "r1"),
    ]


def test_learning_topic_validation_conflict_and_concurrency(me: str) -> None:
    question = f"{me} 동시 질문"
    for bad_q, bad_c in [
        ("", "docker"),
        ("   ", "docker"),
        ("x" * 501, "docker"),
        ("질문\x00", "docker"),
        (question, "unknown"),
        (question, "docker\x00"),
    ]:
        with pytest.raises(learning_topics.InvalidTopic):
            learning_topics.validate_new(bad_q, bad_c)

    def register(_: int) -> str:
        with connect() as conn:
            return learning_topics.create(conn, f"  {question}  ", "docker").topic_id

    with ThreadPoolExecutor(8) as pool:
        created = list(pool.map(register, range(8)))
    assert len(set(created)) == 1
    topic = learning_topics.find(created[0])
    assert topic == learning_topics.Topic(created[0], question, "docker")

    with connect() as conn:
        with pytest.raises(learning_topics.TopicConflict):
            learning_topics.create(conn, question, "testing")
        with pytest.raises(learning_topics.TopicNotFound):
            learning_topics.get(conn, "topic-does-not-exist")
        with pytest.raises(learning_topics.InvalidTopic):
            learning_topics.get(conn, "bad\x00id")


def test_topics_upload_retry_non_md_revision_and_assign(me: str) -> None:
    other = f"{me}-other"
    q1 = f"{me} 질문 1"
    q2 = f"{me} 질문 2"
    orphan_q = f"{me} 비마크다운 고아 금지"

    # 비 .md 파일만 올리면 새 질문이 생성되지 않는다
    assert add(
        f"{me}-png",
        me,
        [NewFile("photo.png", b"png", "ALLOWED", question=orphan_q, category="docker")],
    ) == [None]
    assert all(t.question != orphan_q for t in learning_topics.list_topics())
    with pytest.raises(learning_topics.InvalidTopic):
        add(
            f"{me}-bad-png",
            me,
            [NewFile("photo.png", b"png", "ALLOWED", question=orphan_q, category="bad")],
        )

    # 같은 묶음에서 새 질문 등록 + 기존 질문 선택
    with connect() as conn:
        existing = learning_topics.create(conn, q1, "docker")
    first, second = add(
        f"{me}-mix",
        me,
        [
            replace(md(me, name="a.md", body="a"), topic_id=existing.topic_id),
            replace(md(me, name="b.md", body="b"), question=q2, category="testing"),
        ],
    )
    assert first and second
    assert first.topic_id == existing.topic_id
    assert second.topic_id and second.topic_id != existing.topic_id

    # 같은 upload_id로 재시도: 같으면 멱등, 질문이 다르면 UploadConflict
    assert add(
        f"{me}-mix",
        me,
        [
            replace(md(me, name="a.md", body="a"), topic_id=existing.topic_id),
            replace(md(me, name="b.md", body="b"), question=q2, category="testing"),
        ],
    ) == [first, second]
    with pytest.raises(UploadConflict):
        add(
            f"{me}-mix",
            me,
            [
                replace(md(me, name="a.md", body="a"), topic_id=second.topic_id),
                replace(md(me, name="b.md", body="b"), question=q2, category="testing"),
            ],
        )

    # 다른 사용자가 같은 바이트를 다른 질문으로 올리면 UploadConflict
    with pytest.raises(UploadConflict):
        add(f"{me}-dup", other, [replace(md(me, body="a"), topic_id=second.topic_id)])

    # 수정판은 원문 질문을 이어받고, 질문 인자를 함께 주면 InvalidTopic
    with pytest.raises(learning_topics.InvalidTopic):
        add(
            f"{me}-rev-bad",
            me,
            [replace(md(me, body="a2"), revises=first.source_id, topic_id=existing.topic_id)],
        )
    rev2 = upload(me, 20, replace(md(me, body="a2"), revises=first.source_id))
    assert rev2.topic_id == existing.topic_id
    assert latest_for_source(first.source_id) == rev2
    assert [s.revision for s in latest_for_topic(existing.topic_id)] == ["r2"]

    # r2가 FORBIDDEN이면 r1이 아니라 r2를 반환한다 (금지 행 포함)
    saved(rev2, f"{me}-rev2-file")
    add(
        f"{me}-forbid",
        me,
        [replace(md(me, sharing="FORBIDDEN", body="a2"), revises=first.source_id)],
    )
    latest = latest_for_topic(existing.topic_id)
    assert len(latest) == 1 and latest[0].revision == "r2" and latest[0].sharing == "FORBIDDEN"

    # 소유자 외에는 assign_topic 거부, 이동 시 모든 판본 이동 + 이전/새 topic_id 변경 기록
    cursor = max((cid for cid, _ in topic_changes()), default=0)
    with pytest.raises(SourceNotFound):
        assign_topic(other, first.source_id, second.topic_id)
    assign_topic(me, first.source_id, second.topic_id)
    moved_changes = [tid for _, tid in topic_changes(cursor)]
    assert set(moved_changes) == {existing.topic_id, second.topic_id}
    assert latest_for_topic(existing.topic_id) == []
    assert sorted(s.source_id for s in latest_for_topic(second.topic_id)) == sorted(
        [first.source_id, second.source_id]
    )
    assert find(first.source_namespace, first.source_id, "r1").topic_id == second.topic_id  # type: ignore[union-attr]
    assert find(first.source_namespace, first.source_id, "r2").topic_id == second.topic_id  # type: ignore[union-attr]
    assert {o.topic_id for o in originals(me)} == {second.topic_id}

    # 관리자는 다른 사용자의 원문도 옮길 수 있고, 같은 질문으로 재지정하면 변경 기록을 늘리지 않는다
    cursor2 = max((cid for cid, _ in topic_changes()), default=0)
    assign_topic(other, first.source_id, second.topic_id, is_admin=True)
    assert topic_changes(cursor2) == []
    assign_topic(other, first.source_id, existing.topic_id, is_admin=True)
    assert {tid for _, tid in topic_changes(cursor2)} == {existing.topic_id, second.topic_id}


def test_topic_changes_serializes_insert_and_commit_order(me: str) -> None:
    with connect() as conn:
        topic_a = learning_topics.create(conn, f"{me} 직렬화 질문 A", "docker")
        topic_b = learning_topics.create(conn, f"{me} 직렬화 질문 B", "testing")
    s1 = upload(me, 1, replace(md(me, body="하나"), topic_id=topic_a.topic_id))
    s2 = upload(me, 2, replace(md(me, body="둘"), topic_id=topic_b.topic_id))
    base = max((cid for cid, _ in topic_changes()), default=0)

    errors: list[BaseException] = []

    def save_second() -> None:
        try:
            saved(s2, f"{me}-f2")
        except BaseException as error:  # pragma: no cover - assertion reports failure below
            errors.append(error)

    url = os.environ["DATABASE_URL"]
    worker: threading.Thread | None = None
    with (
        psycopg.connect(url, autocommit=False) as conn1,
        psycopg.connect(url, autocommit=True) as watcher,
    ):
        try:
            _update(conn1, s1, "SAVED", f"{me}-f1", None)
            worker = threading.Thread(target=save_second)
            worker.start()
            deadline = time.monotonic() + 5.0
            waiting = False
            while time.monotonic() < deadline:
                row = watcher.execute(
                    "select 1 from pg_locks l join pg_class c on c.oid = l.relation"
                    " where c.relname = 'learning_topic_changes' and not l.granted"
                ).fetchone()
                if row is not None:
                    waiting = True
                    break
                time.sleep(0.01)
            assert waiting, "두 번째 트랜잭션이 learning_topic_changes 잠금을 기다리지 않았습니다."
            assert topic_changes(after=base) == []
            conn1.commit()
        finally:
            if (
                not conn1.closed
                and conn1.info.transaction_status != psycopg.pq.TransactionStatus.IDLE
            ):
                conn1.rollback()
            if worker is not None:
                worker.join(timeout=10)
                assert not worker.is_alive()
    assert not errors
    rows = topic_changes(after=base)
    assert [tid for _, tid in rows] == [topic_a.topic_id, topic_b.topic_id]
    id1, id2 = rows[0][0], rows[1][0]
    assert id1 < id2
    assert topic_changes(after=id1) == [(id2, topic_b.topic_id)]


def test_assign_topic_syncs_duplicates_and_guards_retry(me: str) -> None:
    other = f"{me}-other"
    with connect() as conn:
        topic_a = learning_topics.create(conn, f"{me} 이동 질문 A", "docker")
        topic_b = learning_topics.create(conn, f"{me} 이동 질문 B", "testing")
    f1 = replace(md(me, sharing="ALLOWED", body="공유 원문"), topic_id=topic_a.topic_id)
    f2 = replace(md(me, sharing="UNKNOWN", body="공유 원문"), topic_id=topic_a.topic_id)
    s1 = upload(me, 1, f1)
    assert upload(me, 2, f2, by=other) == s1
    r2_file = replace(md(me, sharing="ALLOWED", body="공유 수정"), revises=s1.source_id)
    r2 = upload(me, 3, r2_file)
    assert upload(me, 4, r2_file) == r2

    assign_topic(me, s1.source_id, topic_b.topic_id)
    with connect() as conn:
        rows = conn.execute(
            "select upload_id, topic_id from uploaded_files where upload_id = any(%s)"
            " order by upload_id",
            ([f"{me}-1", f"{me}-2", f"{me}-3", f"{me}-4"],),
        ).fetchall()
    assert rows == [
        (f"{me}-1", topic_b.topic_id),
        (f"{me}-2", topic_b.topic_id),
        (f"{me}-3", topic_b.topic_id),
        (f"{me}-4", topic_b.topic_id),
    ]

    with pytest.raises(UploadConflict):
        add(f"{me}-2", other, [replace(f2, sharing="FORBIDDEN")])
    with pytest.raises(UploadConflict):
        add(f"{me}-1", me, [replace(f1, sharing="FORBIDDEN")])
    current = find(s1.source_namespace, s1.source_id, s1.revision)
    assert current and current.sharing == "ALLOWED"

    # 수정판 참조 행(U4)은 이동 후 동일 재시도가 성공한다
    retried_r2 = upload(me, 4, r2_file)
    assert retried_r2.revision == "r2" and retried_r2.topic_id == topic_b.topic_id

    # 새 질문(topic_b)으로 바로잡아 재시도하면 성공하고 변경 이력에도 남는다
    after_move = max((cid for cid, _ in topic_changes()), default=0)
    updated = upload(
        me,
        2,
        replace(f2, topic_id=topic_b.topic_id, sharing="FORBIDDEN"),
        by=other,
    )
    assert updated.source_id == s1.source_id
    assert updated.topic_id == topic_b.topic_id
    assert updated.sharing == "FORBIDDEN"
    assert [tid for _, tid in topic_changes(after=after_move)] == [topic_b.topic_id]

    # DB의 참조 행이 원문보다 예전 질문으로 어긋나 있어도 재시도에서 _share 전에 막는다
    g1 = replace(md(me, sharing="ALLOWED", body="어긋난 원문"), topic_id=topic_a.topic_id)
    g2 = replace(md(me, sharing="UNKNOWN", body="어긋난 원문"), topic_id=topic_a.topic_id)
    s2 = upload(me, 5, g1)
    assert upload(me, 6, g2, by=other) == s2
    assign_topic(me, s2.source_id, topic_b.topic_id)
    with connect() as conn:
        conn.execute(
            "update uploaded_files set topic_id = %s where upload_id = %s",
            (topic_a.topic_id, f"{me}-6"),
        )
    with pytest.raises(UploadConflict, match="이미 등록된 원문의 질문과 다릅니다"):
        add(f"{me}-6", other, [replace(g2, sharing="FORBIDDEN")])
    after_guard = find(s2.source_namespace, s2.source_id, s2.revision)
    assert after_guard and after_guard.sharing == "ALLOWED"


def test_delete_source_marks_revisions_and_duplicates_records_changes_and_blocks_reuse(
    me: str,
) -> None:
    other = f"{me}-other"
    with connect() as conn:
        topic = learning_topics.create(conn, f"{me} 삭제 질문", "docker")
        other_topic = learning_topics.create(conn, f"{me} 다른 삭제 질문", "testing")
    f1 = replace(md(me, sharing="ALLOWED", body="삭제 원문"), topic_id=topic.topic_id)
    f2 = replace(md(me, sharing="ALLOWED", body="삭제 원문"), topic_id=topic.topic_id)
    s1 = upload(me, 1, f1)
    assert upload(me, 2, f2, by=other) == s1
    s1_r2 = upload(
        me, 3, replace(md(me, sharing="ALLOWED", body="삭제 수정판"), revises=s1.source_id)
    )
    s2 = upload(
        me, 4, replace(md(me, sharing="ALLOWED", body="관리자 삭제 원문"), topic_id=topic.topic_id)
    )

    with pytest.raises(SourceNotFound):
        delete_source(other, s1.source_id)

    cursor = max((cid for cid, _ in topic_changes()), default=0)
    delete_source(me, s1.source_id)
    assert [tid for _, tid in topic_changes(after=cursor)] == [topic.topic_id]

    # 재호출은 멱등이며 중복 변경 이력을 쌓지 않는다
    cursor_after = max((cid for cid, _ in topic_changes()), default=0)
    delete_source(me, s1.source_id)
    assert topic_changes(after=cursor_after) == []

    # find()와 latest_for_topic()은 삭제된 최신 판본을 그대로 돌려주어 과거 판본 대체가 안 된다
    found_r1 = find(s1.source_namespace, s1.source_id, "r1")
    found_r2 = find(s1.source_namespace, s1.source_id, s1_r2.revision)
    assert found_r1 and found_r1.deleted_at is not None
    assert found_r2 and found_r2.deleted_at is not None
    with connect() as conn:
        dup_deleted = conn.execute(
            "select deleted_at from uploaded_files where upload_id = %s", (f"{me}-2",)
        ).fetchone()
    assert dup_deleted and dup_deleted[0] is not None

    latest = latest_for_topic(topic.topic_id)
    assert [(s.source_id, s.revision, s.deleted_at is not None) for s in latest] == sorted(
        [(s1.source_id, "r2", True), (s2.source_id, "r1", False)]
    )

    # originals()에서는 제외되고, 수정판 추가나 질문 이동은 거부된다
    assert [o.source_id for o in originals(me)] == [s2.source_id]
    with pytest.raises(SourceNotFound):
        add(f"{me}-5", me, [replace(md(me, body="삭제 후 수정"), revises=s1.source_id)])
    with pytest.raises(SourceNotFound):
        assign_topic(me, s1.source_id, other_topic.topic_id)

    # 삭제된 원문과 같은 바이트의 새 업로드는 UploadConflict이고 중복 행이 남지 않는다
    with pytest.raises(UploadConflict):
        add(f"{me}-6", me, [f1])
    with connect() as conn:
        found_dup = conn.execute(
            "select 1 from uploaded_files where upload_id = %s", (f"{me}-6",)
        ).fetchone()
    assert found_dup is None

    # 삭제 전 UNKNOWN 업로드의 같은 upload_id를 ALLOWED로 재시도해도 삭제 행은 바뀌지 않는다
    u_unknown = replace(md(me, sharing="UNKNOWN", body="삭제 전 미확인"), topic_id=topic.topic_id)
    s3 = upload(me, 7, u_unknown)
    delete_source(me, s3.source_id)
    cursor_before_retry = max((cid for cid, _ in topic_changes()), default=0)
    (retried,) = add(f"{me}-7", me, [replace(u_unknown, sharing="ALLOWED")])
    assert retried is not None and retried.deleted_at is not None and retried.sharing == "UNKNOWN"
    assert topic_changes(after=cursor_before_retry) == []

    # 관리자는 다른 사용자의 원문을 삭제할 수 있다
    delete_source(other, s2.source_id, is_admin=True)
    assert originals(me) == []
    found_s2 = find(s2.source_namespace, s2.source_id, "r1")
    assert found_s2 and found_s2.deleted_at is not None

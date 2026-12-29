"""실제 그래프를 H00까지 돌린 뒤 관리자가 볼 목록과 본문을 읽는다. AI와 Drive만 가짜다."""

import json
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_login import PASSWORD, _join, email  # type: ignore[import-not-found]  # noqa: F401
from test_pipeline import (  # type: ignore[import-not-found]  # noqa: F401
    Silent,
    World,
    world,
)
from test_til_pipeline import (  # type: ignore[import-not-found]
    APPROVED,
    AUTHOR_DEST,
    DRAFTS_FOLDER,
    EVAL_DEST,
    ScriptedLLM,
    _default_evaluator,
    _draft_payload,
    _judge_payload,
)

from adapters import run_views, til_evaluations, uploads, users
from adapters.checkpoint import open_run
from adapters.db import connect
from adapters.uploads import NewFile
from common.exceptions import RetryableError
from reelforge import refine_node, review_node, server
from reelforge.adoption_evidence import AdoptionEvidenceReader
from reelforge.adoption_node import _ref
from reelforge.adoption_view import adoption_view_router
from reelforge.auth import COOKIE
from reelforge.intake_node import make_dedup_key
from reelforge.pipeline import til_build
from reelforge.refine_node import RawTopic
from reelforge.runs import answer, start
from reelforge.state import State
from reelforge.til_pipeline import ModelBinding, build_til_nodes

pytestmark = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")

LIST = "/admin/til-adoptions"


class Opened:
    """H00에서 기다리는 실행 하나와, 그 실행을 보는 화면."""

    def __init__(self, world: World, email: str) -> None:  # noqa: F811
        self.world, self.run_id, self.email = world, world.first["run_id"], email
        til = build_til_nodes(
            files=world.files,
            drafts_folder_id=DRAFTS_FOLDER,
            runtime_folder=world.folder,
            category=lambda topic_id: "docker",
            contributor=lambda user_id: "작성자",
            author=ModelBinding(world.author, "tera", *AUTHOR_DEST),
            evaluator=ModelBinding(world.evaluator, "sol", *EVAL_DEST),
            approved_destinations=APPROVED,
        )
        self.build = til_build(til, config_rev="1", compare_originals=False)
        self.til = til
        read = AdoptionEvidenceReader(
            files=til.load.files, allow_decider=til.preflight.allow_decider
        )
        self.read = read
        waiting = start(world.first, self.build, Silent())
        self.request = waiting.interrupts[0].value
        self.app = server.create_app()
        self.app.include_router(adoption_view_router(self.build, read, til.load))
        _join(email, "ADMIN")
        self.client = self.login(email)
        self.path = f"{LIST}/{self.run_id}/texts"

    def login(self, email: str) -> TestClient:  # noqa: F811
        token = users.login(email, PASSWORD, "")
        assert token
        return TestClient(self.app, base_url=server.ORIGIN, cookies={COOKIE: token})

    def listed(self) -> list[dict[str, str]]:
        rows = self.client.get(LIST).json()
        return [row for row in rows if row["run_id"] == self.run_id]

    def source(self, change: str) -> None:
        with connect() as conn:
            query = f"update uploaded_files set {change} where uploaded_by = %s"
            conn.execute(query.encode(), (self.run_id,))


@pytest.fixture
def opened(email: str, world: World) -> Opened:  # noqa: F811
    # world를 나중에 만들어야 먼저 지워져, 계정을 가리키는 원문이 남지 않는다
    return Opened(world, email)


def _two_originals(
    email: str,  # noqa: F811
    world: World,  # noqa: F811
) -> tuple[Opened, list[str], NewFile]:
    name = world.first["run_id"]
    raw = NewFile("more.md", f"둘째 원문 {name}\n".encode(), "ALLOWED")
    (extra,) = uploads.add(f"{name}-up2", name, [raw])
    assert extra and raw.sha256
    uploads.saved(extra, f"{name}-raw2")
    world.files.raw_tils[f"{name}-raw2"] = (raw.content.decode(), raw.sha256)
    refs = [*world.first["source_refs"], f"upload/{extra.source_id}@{extra.revision}"]
    key = make_dedup_key(name, refs, "1")
    first = {**world.first, "source_refs": refs, "dedup_key": key}
    first_evidence = _draft_payload()["evidence"][0]
    second = {"evidence_id": "EV-02", "source": 2, "first_line": 1, "last_line": 1}
    draft = _draft_payload(evidence=[first_evidence, first_evidence | second])
    draft["facts"].append({"text": "둘째 원문의 사실이다.", "evidence": ["EV-02"]})
    author = ScriptedLLM(lambda prompt: json.dumps(draft))
    return Opened(replace(world, first=first, author=author), email), refs, raw


def test_shows_every_original_beside_the_refined_text(
    email: str,  # noqa: F811
    world: World,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    opened, refs, raw = _two_originals(email, world)
    name = opened.run_id
    events = world.events()

    with caplog.at_level(logging.DEBUG):
        listed, answered = opened.client.get(LIST), opened.client.get(opened.path)
    assert opened.listed() == [
        {
            "run_id": name,
            "request_id": opened.request["request_id"],
            "reason": "원문과 비교한 결과가 없습니다.",
            "normalized_ref": opened.request["normalized_ref"],
        }
    ]
    found = answered.json()
    assert found.keys() == {"request_id", "originals", "refined"}
    assert found["request_id"] == opened.request["request_id"]
    assert found["originals"] == [
        {"name": ref.removeprefix("upload/"), "text": world.files.raw_tils[file][0]}
        for ref, file in zip(refs, (f"{name}-raw", f"{name}-raw2"), strict=True)
    ]
    assert "named volume의 파일은 남는다." in found["refined"]
    # 머리말, 처리 기록, Drive 파일 ID는 보내지 않는다
    for hidden in ("source_namespace", "처리 기록", "drive-draft", f"{name}-raw", f"{name}-up"):
        assert hidden not in answered.text
    assert "named volume" not in caplog.text and raw.content.decode().strip() not in caplog.text
    assert {each.headers["cache-control"] for each in (listed, answered)} == {"no-store"}
    # 보기만 해서는 실행이 움직이지 않고, 본 요청 번호로 답할 수 있다
    assert world.events() == events
    reply = world.reply(found, "reject")
    answer(name, reply, opened.build, Silent())
    assert opened.listed() == []
    assert opened.client.get(opened.path).status_code == 409


def test_only_a_logged_in_admin_can_read(opened: Opened) -> None:
    member = "you@" + opened.email.partition("@")[2]
    _join(member, "USER")
    for client, status in (
        (TestClient(opened.app, base_url=server.ORIGIN), 401),
        (opened.login(member), 403),
    ):
        assert client.get(LIST).status_code == status
        refused = client.get(opened.path)
        assert refused.status_code == status
        assert "named volume" not in refused.text


@pytest.mark.parametrize(
    ("ended", "status"),
    [
        ("update users set role = 'USER' where email = %s", 403),
        (
            "update login_sessions set expires_at = now() where user_id ="
            " (select user_id from users where email = %s)",
            401,
        ),
    ],
)
def test_access_lost_while_reading_is_refused(
    opened: Opened, monkeypatch: pytest.MonkeyPatch, ended: str, status: int
) -> None:
    def lose() -> None:
        with connect() as conn:
            conn.execute(ended.encode(), (opened.email,))

    _after_reading(opened, monkeypatch, lose)
    refused = opened.client.get(opened.path)
    assert refused.status_code == status
    assert "named volume" not in refused.text


def _after_reading(
    opened: Opened, monkeypatch: pytest.MonkeyPatch, change: Callable[[], None]
) -> None:
    """원문을 Drive에서 읽은 직후에 change가 일어나게 한다."""
    files = opened.world.files
    read = files.read_til

    def slow(*args: Any) -> str:
        text: str = read(*args)
        change()
        return text

    monkeypatch.setattr(files, "read_til", slow)


def _change_original(opened: Opened) -> None:
    tils = opened.world.files.raw_tils
    tils.update({file: (text + "몰래 고침", "0" * 64) for file, (text, _) in tils.items()})


def _change_refined(opened: Opened) -> None:
    for doc in opened.world.files.docs.values():
        doc["content"] += b"changed"


CHANGES: dict[str, Callable[[Opened], None]] = {
    "공유 금지": lambda opened: opened.source("sharing = 'FORBIDDEN'"),
    "공유 확인 전": lambda opened: opened.source(
        "sharing = 'UNKNOWN', sharing_decided_by = null, sharing_decided_at = null"
    ),
    "올린 사람이 아닌 사람의 허용": lambda opened: opened.source(
        "sharing_decided_by = (select user_id from users where role = 'ADMIN' limit 1)"
    ),
    # 지금도 허용이지만 물을 때와 다른 결정이라 요청 번호가 달라진다
    "다시 정한 공유": lambda opened: opened.source("sharing_decided_at = now()"),
    "바뀐 원문": _change_original,
    "바뀐 정제본": _change_refined,
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_changed_basis_is_refused_without_the_text(
    opened: Opened, caplog: pytest.LogCaptureFixture, change: Callable[[Opened], None]
) -> None:
    assert opened.client.get(opened.path).status_code == 200
    change(opened)
    refused = opened.client.get(opened.path)
    assert refused.status_code == 409
    assert refused.json().keys() == {"detail"}
    assert "named volume" not in refused.text + caplog.text
    # 본문을 볼 수 없어도 반려할 수 있게 목록에는 남는다
    assert len(opened.listed()) == 1


@pytest.mark.parametrize(
    ("method", "nth"),
    [("read_document", 1), ("read_til", 1), ("read_document", 2)],
    ids=["정제본을 읽을 때", "원문을 읽을 때", "마지막으로 다시 확인할 때"],
)
def test_sharing_withdrawn_while_reading_returns_no_text(
    opened: Opened, monkeypatch: pytest.MonkeyPatch, method: str, nth: int
) -> None:
    """정제할 때 허용됐고 파일도 그대로지만, 보는 순간의 공유 결정을 따른다."""
    files = opened.world.files
    read, calls = getattr(files, method), 0

    def withdrawn(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        found = read(*args, **kwargs)
        calls += 1
        if calls == nth:
            opened.source("sharing = 'FORBIDDEN'")
        return found

    monkeypatch.setattr(files, method, withdrawn)
    refused = opened.client.get(opened.path)
    assert calls >= nth
    assert refused.status_code == 409
    assert refused.json().keys() == {"detail"}
    assert "named volume" not in refused.text


def test_originals_must_be_the_ones_to_adopt(opened: Opened) -> None:
    def other(s: State) -> RawTopic:
        topic: RawTopic = opened.til.load(s)
        source = topic.sources[0].source.model_copy(update={"file_number": 2})
        return topic.model_copy(
            update={"sources": (topic.sources[0].model_copy(update={"source": source}),)}
        )

    app = server.create_app()
    app.include_router(adoption_view_router(opened.build, opened.read, other))
    client = TestClient(app, base_url=server.ORIGIN, cookies=opened.client.cookies)
    assert client.get(opened.path).status_code == 409


def test_answered_while_reading_is_refused(opened: Opened, monkeypatch: pytest.MonkeyPatch) -> None:
    def reject() -> None:
        reply = opened.world.reply(opened.request, "reject")
        answer(opened.run_id, reply, opened.build, Silent())

    _after_reading(opened, monkeypatch, reject)
    assert opened.client.get(opened.path).status_code == 409


def test_drive_trouble_can_be_retried(opened: Opened, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> None:
        raise RetryableError("비공개 문구")

    _after_reading(opened, monkeypatch, broken)
    refused = opened.client.get(opened.path)
    assert refused.status_code == 503
    assert "비공개" not in refused.text


def test_run_being_answered_is_not_listed(opened: Opened) -> None:
    with open_run(opened.run_id):
        assert opened.listed() == []
    assert len(opened.listed()) == 1


def test_unknown_run(opened: Opened) -> None:
    assert opened.client.get(f"{LIST}/no-such-run/texts").status_code == 404
    assert opened.client.get(f"{LIST}/NO..RUN/texts").status_code == 422


def _client(opened: Opened, **hooks: Any) -> TestClient:
    """근거를 읽는 중간에 끼어들 수 있게 reader의 함수를 바꾼 화면."""
    app = server.create_app()
    read = replace(opened.read, **hooks)
    app.include_router(adoption_view_router(opened.build, read, opened.til.load))
    return TestClient(app, base_url=server.ORIGIN, cookies=opened.client.cookies)


def _on_call(nth: int, change: Callable[[], None], then: Callable[..., Any]) -> Callable[..., Any]:
    """then을 nth번째로 부를 때 먼저 change가 일어나게 한다."""
    calls = 0

    def hooked(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == nth:
            change()
        return then(*args)

    hooked.calls = lambda: calls  # type: ignore[attr-defined]
    return hooked


@pytest.fixture
def linked(opened: Opened) -> Any:
    """원문을 실행의 질문에 연결한다. 두 번째 질문은 옮길 곳이다."""
    topics = (opened.run_id, f"{opened.run_id}-moved")
    with connect() as conn:
        for topic in topics:
            conn.execute(
                "insert into learning_topics (topic_id, question, category)"
                " values (%s, %s, 'docker')",
                (topic, topic),
            )
    opened.source(f"topic_id = '{opened.run_id}'")
    yield opened
    opened.source("topic_id = null")
    with connect() as conn:
        for table in ("learning_topic_changes", "learning_topics"):
            conn.execute(f"delete from {table} where topic_id in (%s, %s)", topics)


def _revise(opened: Opened) -> None:
    source_id = opened.world.first["source_refs"][0].removeprefix("upload/").partition("@")[0]
    file = NewFile("v2.md", f"고친 {opened.run_id}".encode(), "ALLOWED", revises=source_id)
    uploads.add(f"{opened.run_id}-v2", opened.run_id, [file])


def _move(opened: Opened) -> None:
    source_id = opened.world.first["source_refs"][0].removeprefix("upload/").partition("@")[0]
    uploads.assign_topic(opened.run_id, source_id, f"{opened.run_id}-moved")


def _reject(opened: Opened) -> None:
    reply = opened.world.reply(opened.request, "reject")
    answer(opened.run_id, reply, opened.build, Silent())


def _block(opened: Opened, version: int | None = None) -> None:
    """물은 판(version을 주면 그 판)에 공유 금지 평가를 새로 쌓는다."""
    ref = _ref(opened.request["normalized_ref"])
    with connect() as conn:
        latest = til_evaluations.latest(
            conn, ref.model_copy(update={"version": version or ref.version})
        )
        assert latest
        update = {"evaluation_id": f"{latest.evaluation_id}-block", "release": "BLOCK"}
        til_evaluations.save(conn, latest.model_copy(update=update))


LATE: dict[str, Callable[[Opened], None] | None] = {
    "바꾸지 않음": None,
    "공유 금지": CHANGES["공유 금지"],
    "다른 관리자의 반려": _reject,
    "새 판본": _revise,
    "질문 이동": _move,
    "새 BLOCK 평가": _block,
}


@pytest.mark.parametrize("change", LATE.values(), ids=LATE.keys())
def test_change_during_the_last_evidence_read(
    linked: Opened, change: Callable[[Opened], None] | None
) -> None:
    """공유 결정까지 읽은 뒤 비교 결과를 읽을 때 바뀐 것도 놓치지 않는다."""
    hook = _on_call(2, lambda: change and change(linked), linked.read.read_comparison)
    got = _client(linked, read_comparison=hook).get(linked.path)
    assert hook.calls() == 2  # type: ignore[attr-defined]
    expected = (409, False) if change else (200, True)
    assert (got.status_code, "named volume" in got.text) == expected


def test_previous_version_blocked_during_the_last_evidence_read(
    email: str,  # noqa: F811
    world: World,  # noqa: F811
) -> None:
    """2판을 물었을 때는 1판의 평가도 채택 근거다."""
    first, second = _draft_payload()["facts"]

    def author(prompt: str) -> str:
        facts = [second] if refine_node.REVISE in prompt else [first, second]
        return json.dumps(_draft_payload(facts=facts))

    def evaluator(prompt: str) -> str:
        if prompt.startswith(review_node.COMPARE) or first["text"] not in prompt:
            return str(_default_evaluator(prompt))
        return json.dumps(_judge_payload(prompt, f1={"support": "MISSING"}))

    scripted = replace(world, author=ScriptedLLM(author), evaluator=ScriptedLLM(evaluator))
    opened = Opened(scripted, email)
    assert opened.request["normalized_ref"].endswith("@2")
    assert "named volume" in opened.client.get(opened.path).text
    hook = _on_call(2, lambda: _block(opened, 1), opened.read.read_comparison)
    got = _client(opened, read_comparison=hook).get(opened.path)
    assert hook.calls() == 2  # type: ignore[attr-defined]
    assert (got.status_code, "named volume" in got.text) == (409, False)


def test_sharing_withdrawn_during_the_last_login_lookup(
    opened: Opened, monkeypatch: pytest.MonkeyPatch
) -> None:
    find, armed, fired = users.find, False, False

    def late(token: str) -> Any:
        nonlocal armed, fired
        if armed:
            armed, fired = False, True
            opened.source("sharing = 'FORBIDDEN'")
        return find(token)

    def arm() -> None:
        nonlocal armed
        armed = True

    monkeypatch.setattr(users, "find", late)
    hook = _on_call(2, arm, opened.read.read_comparison)
    got = _client(opened, read_comparison=hook).get(opened.path)
    assert fired
    assert (got.status_code, "named volume" in got.text) == (409, False)


def test_first_original_withdrawn_while_the_second_is_looked_up(
    email: str,  # noqa: F811
    world: World,  # noqa: F811
) -> None:
    opened, _, _ = _two_originals(email, world)

    def withdraw() -> None:
        with connect() as conn:
            conn.execute(
                "update uploaded_files set sharing = 'FORBIDDEN' where upload_id = %s",
                (f"{opened.run_id}-up",),
            )

    # 근거를 읽을 때마다 원문 둘을 차례로 찾는다. 4번째는 마지막 확인의 둘째 원문이다
    hook = _on_call(4, withdraw, opened.read.find_source)
    got = _client(opened, find_source=hook).get(opened.path)
    assert hook.calls() == 4  # type: ignore[attr-defined]
    assert (got.status_code, "named volume" in got.text) == (409, False)


def test_admin_role_lost_while_listing(opened: Opened, monkeypatch: pytest.MonkeyPatch) -> None:
    def demote() -> None:
        with connect() as conn:
            conn.execute("update users set role = 'USER' where email = %s", (opened.email,))

    monkeypatch.setattr(run_views, "with_status", _on_call(1, demote, run_views.with_status))
    got = opened.client.get(LIST)
    assert (got.status_code, opened.run_id in got.text) == (403, False)

"""PinnedPilotPrompt 단위·동시성·StoryboardNode 연동 시험."""

import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Barrier
from typing import Any, cast

import pytest

from adapters import migrate, run_records, storyboards
from adapters.db import connect
from common.exceptions import FatalError, ManualRequiredError, RetryableError
from common.private_folder import others_allowed
from ports.prompt import Prompt
from ports.storyboards import StoredStoryboard
from reelforge import prompts
from reelforge.contracts.documents import DocumentRef
from reelforge.prompts import PinnedPilotPrompt
from reelforge.state import State
from reelforge.storyboard_node import AdoptedTil, FoundBody, StoryboardNode
from storyboard.pilot import TEMPLATE_VERSION, Persona, PilotInput

needs_db = pytest.mark.skipif("CI" not in os.environ, reason="CI에만 시험용 DB가 있다")
windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL 전용")
posix = pytest.mark.skipif(sys.platform == "win32", reason="macOS와 Linux 권한 전용")

TIL = DocumentRef(document_id="TIL-DOC-001", version=1)
_DOC = Path(__file__).parents[1] / "docs/storyboard/파일럿_콘티_입출력예시.md"
_INPUT, _OUTPUT = (
    text.replace("til-docker-volume@1", TIL.key)
    for text in re.findall(r"```json\n(.*?)\n```", _DOC.read_text(encoding="utf-8"), re.S)[:2]
)
SOURCE = PilotInput.model_validate_json(_INPUT)


def _state(run_id: str = "run-1", **extra: Any) -> State:
    return cast(State, {"run_id": run_id, **extra})


def _prompt(
    version: str = "3", text: str = "프롬프트 본문", source_id: str = "langfuse-test"
) -> Prompt:
    return Prompt("storyboard-pilot", version, text, source_id)


def _pinned(folder: Path, **kwargs: Any) -> PinnedPilotPrompt:
    has_history = kwargs.pop("has_history", lambda _: False)
    return PinnedPilotPrompt(folder, has_history=has_history, **kwargs)


def test_default_has_history_uses_storyboards_run_history(tmp_path: Path) -> None:
    assert PinnedPilotPrompt(tmp_path).has_history is storyboards.has_run_history


def test_pins_on_first_call_and_resumes_on_restart(tmp_path: Path) -> None:
    folder = tmp_path / "pinned"
    first_prompt = _prompt()
    starts = 0
    resumed_args: list[tuple[Any, Any, Any]] = []

    def start() -> tuple[Prompt, str, bool]:
        nonlocal starts
        starts += 1
        return first_prompt, TEMPLATE_VERSION, False

    def resume(
        saved: object, template_version: str | None, *, started_in_production: bool | None
    ) -> Prompt:
        resumed_args.append((saved, template_version, started_in_production))
        return first_prompt

    pinned = _pinned(folder, start_prompt=start, resume_prompt=resume)
    assert pinned(_state("run-1")) == first_prompt
    assert starts == 1
    assert resumed_args == []

    pin_file = folder / "run-1.prompt.json"
    assert pin_file.exists()
    assert not others_allowed(folder)
    assert not others_allowed(pin_file)
    if sys.platform != "win32":
        assert folder.stat().st_mode & 0o777 == 0o700
        assert pin_file.stat().st_mode & 0o777 == 0o600

    saved = json.loads(pin_file.read_text(encoding="utf-8"))
    assert saved == {
        "ref": asdict(first_prompt.ref),
        "template_version": TEMPLATE_VERSION,
        "started_in_production": False,
    }

    # 재시작을 흉내 내어 새 인스턴스로 호출해도 start_prompt를 다시 부르지 않는다
    restarted = _pinned(folder, start_prompt=start, resume_prompt=resume)
    assert restarted(_state("run-1")) == first_prompt
    assert starts == 1
    assert resumed_args == [(asdict(first_prompt.ref), TEMPLATE_VERSION, False)]


def test_survives_label_move_with_real_prompt_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSource:
        def __init__(self) -> None:
            self.versions: dict[str, Prompt] = {
                "3": _prompt("3", "처음 글"),
                "4": _prompt("4", "바뀐 글"),
            }
            self.latest = "3"

        def get(self, name: str, ref: Any = None) -> Prompt:
            assert name == "storyboard-pilot"
            if ref is None:
                return self.versions[self.latest]
            found = self.versions[ref.version]
            if found.ref != ref:
                raise FatalError("프롬프트 내용이 다릅니다.")
            return found

    source = FakeSource()
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "dev")
    monkeypatch.setattr(prompts, "_source_for_label", lambda _label: source)

    pinned = _pinned(tmp_path / "pinned")
    first = pinned(_state("run-move"))
    assert (first.version, first.text) == ("3", "처음 글")

    # 라벨이 새 버전으로 옮겨 가도 기존 실행은 처음 고정한 버전 3으로 이어 간다
    source.latest = "4"
    resumed = _pinned(tmp_path / "pinned")(_state("run-move"))
    assert resumed == first

    # 운영 여부(label)가 바뀌면 재개하지 않는다
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "production")
    with pytest.raises(FatalError, match="운영 여부"):
        _pinned(tmp_path / "pinned")(_state("run-move"))


def test_rejects_template_change_and_server_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    pinned = _pinned(tmp_path / "pinned")
    first = pinned(_state("run-tpl"))
    assert first.source_id == "bundled"

    # 템플릿 버전이 바뀌면 FatalError
    monkeypatch.setattr(prompts, "TEMPLATE_VERSION", "pilot@9.9.9")
    with pytest.raises(FatalError, match="템플릿"):
        _pinned(tmp_path / "pinned")(_state("run-tpl"))

    # 저장 파일의 해시를 변조하면 FatalError
    monkeypatch.setattr(prompts, "TEMPLATE_VERSION", TEMPLATE_VERSION)
    pin_file = tmp_path / "pinned" / "run-tpl.prompt.json"
    data = json.loads(pin_file.read_text(encoding="utf-8"))
    data["ref"]["content_sha256"] = "0" * 64
    pin_file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(FatalError):
        _pinned(tmp_path / "pinned")(_state("run-tpl"))


@pytest.mark.parametrize(
    "raw",
    [
        "비밀 내용이 들어간 깨진 파일",
        "[]",
        json.dumps({"ref": {}}),
        json.dumps({"ref": {}, "template_version": TEMPLATE_VERSION}),
        json.dumps(
            {
                "ref": asdict(_prompt().ref),
                "template_version": TEMPLATE_VERSION,
                "started_in_production": False,
                "extra": "비밀",
            }
        ),
    ],
)
def test_corrupted_pin_file_raises_manual_required_without_leaking(
    tmp_path: Path, raw: str
) -> None:
    folder = tmp_path / "pinned"
    folder.mkdir(mode=0o700)
    pin_file = folder / "run-corrupt.prompt.json"
    pin_file.write_text(raw, encoding="utf-8")
    pin_file.chmod(0o600)

    pinned = _pinned(folder)
    with pytest.raises(ManualRequiredError, match="읽을 수 없습니다") as err:
        pinned(_state("run-corrupt"))
    assert "비밀" not in str(err.value)


@posix
@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711])
def test_open_folder_is_rejected(tmp_path: Path, mode: int) -> None:
    folder = tmp_path / "open-dir"
    folder.mkdir(mode=mode)
    folder.chmod(mode)
    pinned = _pinned(folder)
    with pytest.raises(FatalError, match="본인만"):
        pinned(_state("run-dir"))


@pytest.mark.parametrize(
    "share",
    [
        pytest.param(lambda p: p.chmod(0o644), marks=posix),
        pytest.param(lambda p: p.chmod(0o640), marks=posix),
        pytest.param(
            lambda p: subprocess.run(["icacls", str(p), "/grant", "*S-1-1-0:R"], check=True),
            marks=windows,
        ),
    ],
)
def test_others_allowed_pin_file_is_rejected(tmp_path: Path, share: Any) -> None:
    pinned = _pinned(tmp_path / "pinned")
    pinned(_state("run-perm"))
    pin_file = tmp_path / "pinned" / "run-perm.prompt.json"
    share(pin_file)
    with pytest.raises(ManualRequiredError, match="다른 사용자"):
        pinned(_state("run-perm"))


@pytest.mark.parametrize("bad_run_id", ["", "run 1", "../etc", "Run-1", "a/b"])
def test_invalid_run_id_is_rejected(tmp_path: Path, bad_run_id: str) -> None:
    pinned = _pinned(tmp_path / "pinned")
    with pytest.raises(FatalError, match="실행 ID"):
        pinned(_state(bad_run_id))


def test_concurrent_calls_do_not_overwrite_and_all_succeed(tmp_path: Path) -> None:
    folder = tmp_path / "concurrent"
    barrier = Barrier(6)
    first_prompt = _prompt("3", "동시 첫 프롬프트")

    def start() -> tuple[Prompt, str, bool]:
        barrier.wait(timeout=5)
        return first_prompt, TEMPLATE_VERSION, False

    def resume(
        saved: object, template_version: str | None, *, started_in_production: bool | None
    ) -> Prompt:
        assert template_version == TEMPLATE_VERSION
        assert started_in_production is False
        assert saved == asdict(first_prompt.ref)
        return first_prompt

    pinned = _pinned(folder, start_prompt=start, resume_prompt=resume)
    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda _: pinned(_state("run-conc")), range(6)))
    assert all(res == first_prompt for res in results)
    assert (folder / "run-conc.prompt.json").exists()


def test_file_exists_error_race_resumes_existing_pin_without_overwriting(tmp_path: Path) -> None:
    folder = tmp_path / "race"
    existing_prompt = _prompt("3", "먼저 고정된 프롬프트")
    other_prompt = _prompt("4", "나중 프롬프트")
    resumed_calls: list[Any] = []

    def racing_start() -> tuple[Prompt, str, bool]:
        # start_prompt가 도는 사이에 다른 워커가 이미 파일을 써 둔 상황을 만든다
        pin_file = folder / "run-race.prompt.json"
        pin_file.write_text(
            json.dumps(
                {
                    "ref": asdict(existing_prompt.ref),
                    "template_version": TEMPLATE_VERSION,
                    "started_in_production": False,
                }
            ),
            encoding="utf-8",
        )
        pin_file.chmod(0o600)
        return other_prompt, TEMPLATE_VERSION, False

    def resume(
        saved: object, template_version: str | None, *, started_in_production: bool | None
    ) -> Prompt:
        resumed_calls.append((saved, template_version, started_in_production))
        return existing_prompt

    pinned = _pinned(folder, start_prompt=racing_start, resume_prompt=resume)
    got = pinned(_state("run-race"))
    assert got == existing_prompt
    assert resumed_calls == [(asdict(existing_prompt.ref), TEMPLATE_VERSION, False)]
    written = json.loads((folder / "run-race.prompt.json").read_text(encoding="utf-8"))
    assert written["ref"] == asdict(existing_prompt.ref)
    assert [p.name for p in folder.iterdir()] == ["run-race.prompt.json"]


def test_write_failure_unlinks_partial_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "fail"
    pinned = _pinned(
        folder,
        start_prompt=lambda: (_prompt(), TEMPLATE_VERSION, False),
        resume_prompt=lambda *_, **__: _prompt(),
    )

    class FailingFile:
        def write(self, _data: bytes) -> int:
            raise OSError("disk full")

        def close(self) -> None:
            return None

    def bad_fdopen(fd: int, _mode: str) -> FailingFile:
        os.close(fd)
        return FailingFile()

    monkeypatch.setattr(os, "fdopen", bad_fdopen)
    with pytest.raises(OSError, match="disk full"):
        pinned(_state("run-fail"))
    assert list(folder.iterdir()) == []


def test_pinned_pilot_prompt_works_as_storyboard_node_load_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    pinned = _pinned(tmp_path / "node-pin")
    node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: cast(Any, None),
        store=cast(Any, None),
        folder=tmp_path / "sb",
        save_body=lambda _: "",
        find_body=lambda _: None,
        load_prompt=pinned,
        llm=cast(Any, None),
        may_send=cast(Any, lambda *_, **__: True),
    )
    loaded = node.load_prompt(_state("run-node"))
    assert loaded.name == "storyboard-pilot"
    assert (tmp_path / "node-pin" / "run-node.prompt.json").exists()


# ---- 유실·이력·영속 원장 단위 시험 ----


def test_missing_pin_with_run_history_fails_closed_without_starting(tmp_path: Path) -> None:
    starts = 0

    def start() -> tuple[Prompt, str, bool]:
        nonlocal starts
        starts += 1
        return _prompt(), TEMPLATE_VERSION, False

    pinned = PinnedPilotPrompt(
        tmp_path / "pinned",
        start_prompt=start,
        has_history=lambda _run_id: True,
    )
    with pytest.raises(ManualRequiredError, match="이력"):
        pinned(_state("run-hist"))
    assert starts == 0


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("phase", "GENERAL"),
        ("expected", ["run-state-doldori@1"]),
        ("candidates", {"run-state-doldori@1": "drv-1"}),
        ("results", {"k1": {"candidate_id": "c", "revision": 1}}),
        ("to_revise", ["k1"]),
        ("revision_counts", {"c": 1}),
        ("master_revision_count", 1),
        ("reselect_count", 1),
        ("selected_id", "k1"),
        ("closed_selections", [{"selected_id": "k1"}]),
    ],
)
def test_missing_pin_with_state_history_fails_closed(tmp_path: Path, key: str, value: Any) -> None:
    starts = 0

    def start() -> tuple[Prompt, str, bool]:
        nonlocal starts
        starts += 1
        return _prompt(), TEMPLATE_VERSION, False

    pinned = _pinned(tmp_path / "pinned", start_prompt=start)
    with pytest.raises(ManualRequiredError, match="이력"):
        pinned(_state("run-state", **{key: value}))
    assert starts == 0


@pytest.mark.parametrize("has_history", [None, lambda _: None, lambda _: 1])
def test_missing_pin_with_unverified_history_fails_closed(tmp_path: Path, has_history: Any) -> None:
    starts = 0

    def start() -> tuple[Prompt, str, bool]:
        nonlocal starts
        starts += 1
        return _prompt(), TEMPLATE_VERSION, False

    pinned = PinnedPilotPrompt(
        tmp_path / "pinned",
        start_prompt=start,
        has_history=has_history,
    )
    with pytest.raises(ManualRequiredError, match="이력"):
        pinned(_state("run-unverified"))
    assert starts == 0


def test_persistent_pin_callbacks_must_be_paired(tmp_path: Path) -> None:
    with pytest.raises(FatalError, match="함께 지정"):
        _pinned(tmp_path / "p1", read_pin=lambda _: None)
    with pytest.raises(FatalError, match="함께 지정"):
        _pinned(tmp_path / "p2", save_pin=lambda _r, _d: None)


def test_persistent_pin_recovers_after_local_loss_and_detects_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSource:
        def __init__(self) -> None:
            self.versions = {
                "3": _prompt("3", "원래 글"),
                "4": _prompt("4", "새 글"),
            }
            self.latest = "3"

        def get(self, name: str, ref: Any = None) -> Prompt:
            assert name == "storyboard-pilot"
            if ref is None:
                return self.versions[self.latest]
            found = self.versions[ref.version]
            if found.ref != ref:
                raise FatalError("프롬프트 내용이 다릅니다.")
            return found

    source = FakeSource()
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "dev")
    monkeypatch.setattr(prompts, "_source_for_label", lambda _label: source)

    ledger: dict[str, dict[str, Any]] = {}
    folder = tmp_path / "pinned"
    first = _pinned(
        folder,
        read_pin=ledger.get,
        save_pin=lambda rid, rec: ledger.setdefault(rid, rec),
    )(_state("run-persist"))
    assert first.version == "3"

    # 로컬 파일이 사라지고 라벨이 4로 옮겨 가도 원장에서 3을 복구하고 파일을 다시 채운다
    shutil.rmtree(folder)
    source.latest = "4"
    resumed = _pinned(
        folder,
        has_history=lambda _: True,
        read_pin=ledger.get,
        save_pin=lambda rid, rec: ledger.setdefault(rid, rec),
    )(_state("run-persist"))
    assert resumed == first
    pin_file = folder / "run-persist.prompt.json"
    assert pin_file.exists()

    # 로컬 파일이 원장과 다르면(불리언 대신 정수 0 포함) 중단한다
    tampered = dict(ledger["run-persist"])
    tampered["started_in_production"] = 0
    pin_file.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ManualRequiredError, match="원장과 다릅니다"):
        _pinned(
            folder,
            read_pin=ledger.get,
            save_pin=lambda rid, rec: ledger.setdefault(rid, rec),
        )(_state("run-persist"))

    # 원장이 비어 있는데 로컬 파일만 남아 있어도 중단한다
    ledger.clear()
    with pytest.raises(ManualRequiredError, match="원장에 프롬프트 고정 정보가 없습니다"):
        _pinned(
            folder,
            read_pin=ledger.get,
            save_pin=lambda rid, rec: ledger.setdefault(rid, rec),
        )(_state("run-persist"))


# ---- PG16 + StoryboardNode 부분 저장 후 유실·재개 회귀 시험 ----


def _fake_persona(speaker_id: str) -> tuple[Persona, str]:
    return Persona(speaker_id=speaker_id, guide=f"{speaker_id} 지침"), f"{speaker_id}@1"


@pytest.fixture
def pg_run(made_runs: list[str]) -> Iterator[str]:
    migrate.run()
    name = "pin-" + os.urandom(4).hex()
    made_runs.append(name)
    run_records.set_status(name, "DRAFT")
    yield name
    with connect() as conn:
        for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
            conn.execute(
                f"delete from storyboard_{table} where candidate_id like %s", (f"{name}%",)
            )


def _setup_partial_run(
    run_id: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    read_pin: Any = None,
    save_pin: Any = None,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str, str]], list[bool], Path, Path, State]:
    monkeypatch.setattr("storyboard.generate.load_persona", _fake_persona)
    monkeypatch.setattr("reelforge.storyboard_node.load_persona", _fake_persona)
    monkeypatch.setattr("storyboard.generate.time.sleep", lambda _: None)

    til_sha = "d" * 64
    til = AdoptedTil(
        TIL,
        til_sha,
        SOURCE.topic,
        SOURCE.answer,
        SOURCE.visual_requirement,
        tuple(SOURCE.sources),
    )
    bodies: dict[str, dict[str, Any]] = {}
    llm_calls: list[tuple[str, str]] = []
    fail_others = [True]

    class PartialLLM:
        def generate(self, prompt_text: str) -> str:
            head, _, raw_json = prompt_text.partition("\n\n## 입력\n\n")
            speaker = json.loads(raw_json)["persona"]["speaker_id"]
            llm_calls.append((speaker, head))
            if fail_others[0] and speaker != "doldori":
                raise RetryableError("일시 오류")
            return json.dumps(json.loads(_OUTPUT) | {"title": f"{speaker} 제목"})

    def save_body(storyboard: dict[str, Any]) -> str:
        fid = f"drv-{storyboard['candidate_id']}@{storyboard['version']}"
        bodies[fid] = storyboard
        return fid

    def find_body(row: StoredStoryboard) -> FoundBody | None:
        fid = f"drv-{row.candidate_id}@{row.version}"
        return FoundBody(fid, bodies[fid]) if fid in bodies else None

    pin_dir = tmp_path / "pins"
    sb_dir = tmp_path / "sb"
    state = _state(run_id, normalized_ref=TIL.key, til_sha256=til_sha)
    node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: til,
        store=storyboards,
        folder=sb_dir,
        save_body=save_body,
        find_body=find_body,
        load_prompt=PinnedPilotPrompt(pin_dir, read_pin=read_pin, save_pin=save_pin),
        llm=PartialLLM(),
        may_send=lambda *_, **__: True,
    )
    with pytest.raises(RetryableError):
        node(state)
    stored = storyboards.read(f"{run_id}-doldori", 1)
    assert stored is not None and stored.status == "STORED"
    assert storyboards.last_version(f"{run_id}-ieum") == 0
    assert storyboards.last_version(f"{run_id}-suseong") == 0
    return bodies, llm_calls, fail_others, pin_dir, sb_dir, state


@needs_db
def test_pg_partial_save_lost_pin_and_label_move_fails_closed_without_ai_call(
    pg_run: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSource:
        def __init__(self) -> None:
            self.versions = {
                "3": _prompt("3", "v3 지침"),
                "4": _prompt("4", "v4 변경 지침"),
            }
            self.latest = "3"

        def get(self, name: str, ref: Any = None) -> Prompt:
            assert name == "storyboard-pilot"
            if ref is None:
                return self.versions[self.latest]
            found = self.versions[ref.version]
            if found.ref != ref:
                raise FatalError("프롬프트 내용이 다릅니다.")
            return found

    source = FakeSource()
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "dev")
    monkeypatch.setattr(prompts, "_source_for_label", lambda _label: source)

    bodies, llm_calls, fail_others, pin_dir, sb_dir, state = _setup_partial_run(
        pg_run, tmp_path, monkeypatch
    )
    calls_before_resume = len(llm_calls)
    assert all(head == "v3 지침" for _, head in llm_calls)

    # 로컬 고정 파일과 콘티 폴더를 모두 잃고 프롬프트 라벨이 v4로 이동(템플릿 버전 동일)
    shutil.rmtree(pin_dir)
    shutil.rmtree(sb_dir)
    source.latest = "4"
    fail_others[0] = False

    til = AdoptedTil(
        TIL,
        state["til_sha256"],
        SOURCE.topic,
        SOURCE.answer,
        SOURCE.visual_requirement,
        tuple(SOURCE.sources),
    )

    class FailIfCalledLLM:
        def generate(self, prompt_text: str) -> str:
            llm_calls.append(("unexpected", prompt_text))
            raise AssertionError("고정 파일 유실 재개 시 AI를 호출하면 안 됩니다")

    resumed_node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: til,
        store=storyboards,
        folder=sb_dir,
        save_body=lambda sb: f"drv-{sb['candidate_id']}@{sb['version']}",
        find_body=lambda row: (
            FoundBody(
                f"drv-{row.candidate_id}@{row.version}",
                bodies[f"drv-{row.candidate_id}@{row.version}"],
            )
            if f"drv-{row.candidate_id}@{row.version}" in bodies
            else None
        ),
        load_prompt=PinnedPilotPrompt(pin_dir),
        llm=FailIfCalledLLM(),
        may_send=lambda *_, **__: True,
    )
    with pytest.raises(ManualRequiredError, match="이력"):
        resumed_node(state)
    assert len(llm_calls) == calls_before_resume
    assert storyboards.last_version(f"{pg_run}-ieum") == 0
    assert storyboards.last_version(f"{pg_run}-suseong") == 0


@needs_db
def test_pg_partial_save_lost_pin_and_label_move_resumes_original_version_with_persistent_pin(
    pg_run: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeSource:
        def __init__(self) -> None:
            self.versions = {
                "3": _prompt("3", "v3 원래 지침"),
                "4": _prompt("4", "v4 바뀐 지침"),
            }
            self.latest = "3"

        def get(self, name: str, ref: Any = None) -> Prompt:
            assert name == "storyboard-pilot"
            if ref is None:
                return self.versions[self.latest]
            found = self.versions[ref.version]
            if found.ref != ref:
                raise FatalError("프롬프트 내용이 다릅니다.")
            return found

    source = FakeSource()
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "dev")
    monkeypatch.setattr(prompts, "_source_for_label", lambda _label: source)

    ledger: dict[str, dict[str, Any]] = {}
    bodies, llm_calls, fail_others, pin_dir, sb_dir, state = _setup_partial_run(
        pg_run,
        tmp_path,
        monkeypatch,
        read_pin=ledger.get,
        save_pin=lambda rid, rec: ledger.setdefault(rid, rec),
    )
    calls_before_resume = len(llm_calls)
    assert all(head == "v3 원래 지침" for _, head in llm_calls)

    shutil.rmtree(pin_dir)
    shutil.rmtree(sb_dir)
    source.latest = "4"
    fail_others[0] = False

    til = AdoptedTil(
        TIL,
        state["til_sha256"],
        SOURCE.topic,
        SOURCE.answer,
        SOURCE.visual_requirement,
        tuple(SOURCE.sources),
    )

    class ResumeLLM:
        def generate(self, prompt_text: str) -> str:
            head, _, raw_json = prompt_text.partition("\n\n## 입력\n\n")
            speaker = json.loads(raw_json)["persona"]["speaker_id"]
            llm_calls.append((speaker, head))
            return json.dumps(json.loads(_OUTPUT) | {"title": f"{speaker} 재개"})

    def save_body(storyboard: dict[str, Any]) -> str:
        fid = f"drv-{storyboard['candidate_id']}@{storyboard['version']}"
        bodies[fid] = storyboard
        return fid

    def save_pin(rid: str, rec: dict[str, Any]) -> None:
        ledger.setdefault(rid, rec)

    resumed_node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: til,
        store=storyboards,
        folder=sb_dir,
        save_body=save_body,
        find_body=lambda row: (
            FoundBody(
                f"drv-{row.candidate_id}@{row.version}",
                bodies[f"drv-{row.candidate_id}@{row.version}"],
            )
            if f"drv-{row.candidate_id}@{row.version}" in bodies
            else None
        ),
        load_prompt=PinnedPilotPrompt(
            pin_dir,
            read_pin=ledger.get,
            save_pin=save_pin,
        ),
        llm=ResumeLLM(),
        may_send=lambda *_, **__: True,
    )
    done = resumed_node(state)
    new_calls = llm_calls[calls_before_resume:]
    assert sorted(speaker for speaker, _ in new_calls) == ["ieum", "suseong"]
    assert all(head == "v3 원래 지침" for _, head in new_calls)
    assert len(done["expected"]) == 3
    assert (pin_dir / f"{pg_run}.prompt.json").exists()


@needs_db
@pytest.mark.parametrize("persistent_pin", [False, True])
def test_pg_partial_save_lost_pin_and_bundled_prompt_change_stops_with_zero_ai_calls(
    pg_run: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent_pin: bool
) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    monkeypatch.setitem(prompts.BUNDLED, prompts.PILOT, "초기 번들 지침")
    ledger: dict[str, dict[str, Any]] = {}
    pin_kwargs: dict[str, Any] = (
        {
            "read_pin": ledger.get,
            "save_pin": lambda rid, rec: ledger.setdefault(rid, rec),
        }
        if persistent_pin
        else {}
    )
    bodies, llm_calls, _fail_others, pin_dir, sb_dir, state = _setup_partial_run(
        pg_run, tmp_path, monkeypatch, **pin_kwargs
    )
    calls_before_resume = len(llm_calls)

    shutil.rmtree(pin_dir)
    shutil.rmtree(sb_dir)
    monkeypatch.setitem(prompts.BUNDLED, prompts.PILOT, "변경된 번들 지침")

    til = AdoptedTil(
        TIL,
        state["til_sha256"],
        SOURCE.topic,
        SOURCE.answer,
        SOURCE.visual_requirement,
        tuple(SOURCE.sources),
    )

    class FailIfCalledLLM:
        def generate(self, prompt_text: str) -> str:
            llm_calls.append(("unexpected", prompt_text))
            raise AssertionError("번들 프롬프트 변경 재개 시 AI를 호출하면 안 됩니다")

    resumed_node = StoryboardNode(
        speakers=("doldori", "ieum", "suseong"),
        load_til=lambda _: til,
        store=storyboards,
        folder=sb_dir,
        save_body=lambda sb: f"drv-{sb['candidate_id']}@{sb['version']}",
        find_body=lambda row: (
            FoundBody(
                f"drv-{row.candidate_id}@{row.version}",
                bodies[f"drv-{row.candidate_id}@{row.version}"],
            )
            if f"drv-{row.candidate_id}@{row.version}" in bodies
            else None
        ),
        load_prompt=PinnedPilotPrompt(pin_dir, **pin_kwargs),
        llm=FailIfCalledLLM(),
        may_send=lambda *_, **__: True,
    )
    expected_exc = FatalError if persistent_pin else ManualRequiredError
    with pytest.raises(expected_exc):
        resumed_node(state)
    assert len(llm_calls) == calls_before_resume

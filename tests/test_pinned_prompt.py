"""PinnedPilotPrompt 단위·동시성·StoryboardNode 연동 시험."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Barrier
from typing import Any, cast

import pytest

from common.exceptions import FatalError, ManualRequiredError
from common.private_folder import others_allowed
from ports.prompt import Prompt
from reelforge import prompts
from reelforge.prompts import PinnedPilotPrompt
from reelforge.state import State
from storyboard.pilot import TEMPLATE_VERSION

windows = pytest.mark.skipif(sys.platform != "win32", reason="Windows ACL 전용")
posix = pytest.mark.skipif(sys.platform == "win32", reason="macOS와 Linux 권한 전용")


def _state(run_id: str = "run-1") -> State:
    return cast(State, {"run_id": run_id})


def _prompt(
    version: str = "3", text: str = "프롬프트 본문", source_id: str = "langfuse-test"
) -> Prompt:
    return Prompt("storyboard-pilot", version, text, source_id)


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

    pinned = PinnedPilotPrompt(folder, start_prompt=start, resume_prompt=resume)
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
    restarted = PinnedPilotPrompt(folder, start_prompt=start, resume_prompt=resume)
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

    pinned = PinnedPilotPrompt(tmp_path / "pinned")
    first = pinned(_state("run-move"))
    assert (first.version, first.text) == ("3", "처음 글")

    # 라벨이 새 버전으로 옮겨 가도 기존 실행은 처음 고정한 버전 3으로 이어 간다
    source.latest = "4"
    resumed = PinnedPilotPrompt(tmp_path / "pinned")(_state("run-move"))
    assert resumed == first

    # 운영 여부(label)가 바뀌면 재개하지 않는다
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "production")
    with pytest.raises(FatalError, match="운영 여부"):
        PinnedPilotPrompt(tmp_path / "pinned")(_state("run-move"))


def test_rejects_template_change_and_server_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    pinned = PinnedPilotPrompt(tmp_path / "pinned")
    first = pinned(_state("run-tpl"))
    assert first.source_id == "bundled"

    # 템플릿 버전이 바뀌면 FatalError
    monkeypatch.setattr(prompts, "TEMPLATE_VERSION", "pilot@9.9.9")
    with pytest.raises(FatalError, match="템플릿"):
        PinnedPilotPrompt(tmp_path / "pinned")(_state("run-tpl"))

    # 저장 파일의 해시를 변조하면 FatalError
    monkeypatch.setattr(prompts, "TEMPLATE_VERSION", TEMPLATE_VERSION)
    pin_file = tmp_path / "pinned" / "run-tpl.prompt.json"
    data = json.loads(pin_file.read_text(encoding="utf-8"))
    data["ref"]["content_sha256"] = "0" * 64
    pin_file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(FatalError):
        PinnedPilotPrompt(tmp_path / "pinned")(_state("run-tpl"))


@pytest.mark.parametrize(
    "raw",
    [
        "비밀 내용이 들어간 깨진 파일",
        "[]",
        json.dumps({"ref": {}}),
        json.dumps({"ref": {}, "template_version": TEMPLATE_VERSION}),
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

    pinned = PinnedPilotPrompt(folder)
    with pytest.raises(ManualRequiredError, match="읽을 수 없습니다") as err:
        pinned(_state("run-corrupt"))
    assert "비밀" not in str(err.value)


@posix
@pytest.mark.parametrize("mode", [0o755, 0o750, 0o711])
def test_open_folder_is_rejected(tmp_path: Path, mode: int) -> None:
    folder = tmp_path / "open-dir"
    folder.mkdir(mode=mode)
    folder.chmod(mode)
    pinned = PinnedPilotPrompt(folder)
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
    pinned = PinnedPilotPrompt(tmp_path / "pinned")
    pinned(_state("run-perm"))
    pin_file = tmp_path / "pinned" / "run-perm.prompt.json"
    share(pin_file)
    with pytest.raises(ManualRequiredError, match="다른 사용자"):
        pinned(_state("run-perm"))


@pytest.mark.parametrize("bad_run_id", ["", "run 1", "../etc", "Run-1", "a/b"])
def test_invalid_run_id_is_rejected(tmp_path: Path, bad_run_id: str) -> None:
    pinned = PinnedPilotPrompt(tmp_path / "pinned")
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

    pinned = PinnedPilotPrompt(folder, start_prompt=start, resume_prompt=resume)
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

    pinned = PinnedPilotPrompt(folder, start_prompt=racing_start, resume_prompt=resume)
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
    pinned = PinnedPilotPrompt(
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
    from reelforge.storyboard_node import StoryboardNode

    monkeypatch.setenv("REELFORGE_PROMPT_LABEL", "")
    pinned = PinnedPilotPrompt(tmp_path / "node-pin")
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

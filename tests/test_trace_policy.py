from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from adapters import adoptions, documents, storyboards, til_evaluations, trace_policy, uploads
from ports.tracing import TraceScope
from reelforge.contracts.documents import SourceRef

REF = SourceRef(source_namespace="upload", source_id="S01", revision="r1", location="전체")
SCOPE = TraceScope(step="refine-til", sources=(REF,))
POLICY = """
project = "pilot"
base_url = "https://example.invalid"
public_key = "fake-public"
environment = "test"
expires_at = 2099-01-01T00:00:00Z
link_runs = true

[[grants]]
step = "refine-til"
fields = ["step", "model", "tokens", "duration", "tier", "environment", "error_type"]
sources = [{source_namespace="upload", source_id="S01", revision="r1", location="전체"}]
"""


@pytest.fixture
def policy_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "approval.toml"
    path.write_text(POLICY, encoding="utf-8")
    monkeypatch.setenv("LANGFUSE_TRACE_POLICY", str(path))
    monkeypatch.setenv("LANGFUSE_TRACING_ENABLED", "true")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "fake-public")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("APP_ENV", "TEST")
    return path


@pytest.mark.parametrize(
    "change",
    [
        "",
        "expires_at = 2000-01-01T00:00:00Z",
        "environment = 'other'",
        "project = 'other'",
        "public_key = 'other'",
        "base_url = 'https://other.invalid'",
        "link_runs = false",
        "unknown = true",
    ],
)
def test_recheck_before_export(
    policy_file: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    monkeypatch.setattr(trace_policy, "_source_ok", lambda ref: ref == REF)
    runtime = trace_policy.runtime_approval()
    assert runtime
    approval = runtime.model
    assert approval is not None
    linked = TraceScope(step="refine-til", sources=(REF,), external_trace_id=uuid4())
    assert approval.allows(linked, "SOL", "test") and approval.allows_link(linked)
    if change:
        key = change.split()[0]
        lines = [line for line in POLICY.splitlines() if not line.startswith(key + " =")]
        policy_file.write_text(change + "\n" + "\n".join(lines), encoding="utf-8")
    else:
        policy_file.unlink()
    assert not (approval.allows(linked, "SOL", "test") and approval.allows_link(linked))


def test_target_and_current_sharing(policy_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trace_policy, "_source_ok", lambda _: True)
    runtime = trace_policy.runtime_approval()
    assert runtime
    approval = runtime.model
    assert approval and approval.allows(SCOPE, "TERA", "test")
    other = REF.model_copy(update={"revision": "r2"})
    for refs in ((other,), (REF, other), (REF, REF)):
        assert not approval.allows(TraceScope(step="refine-til", sources=refs), "SOL", "test")
    monkeypatch.setattr(trace_policy, "_source_ok", lambda _: False)
    assert not approval.allows(SCOPE, "TERA", "test")


@pytest.mark.parametrize("invalid", ["", "bad", POLICY + "unknown = true", POLICY * 2])
def test_invalid_policy_is_optional(policy_file: Path, invalid: str) -> None:
    policy_file.write_text(invalid, encoding="utf-8")
    assert trace_policy.runtime_approval() is None


@pytest.mark.parametrize("change", ["none", "deleted", "revoked", "partial"])
def test_versioned_records_recheck_permissions(
    policy_file: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from adapters.media_tracing import MediaTraceScope

    grants = POLICY.split("[[grants]]")[1]
    policy_file.write_text(
        POLICY
        + "".join(
            f'\n[[grants]]\ntarget_id = "{target}"\nversion = 1\n'
            + grants.replace("refine-til", step)
            for step, target in [
                ("evaluate-til", "TIL-A-001"),
                ("compare-original", "TIL-A-001"),
                ("generate-storyboard", "TIL-A-001"),
                ("evaluate-storyboard", "board"),
                ("remotion", "board"),
            ]
        ),
        encoding="utf-8",
    )
    runtime = trace_policy.runtime_approval()
    assert runtime
    source = uploads.Source(
        source_namespace="upload",
        source_id="S01",
        revision="r1",
        upload_id="u",
        file_number=1,
        sha256="s",
        status="SAVED",
        drive_file_id="f",
        sharing="ALLOWED",
        sharing_decided_at=datetime.now(UTC),
        uploaded_by="a",
        sharing_decided_by="a",
    )
    evaluation = SimpleNamespace(
        decision="READY", release="CLEAR", run_id="r", evaluation_id="e", sha256="a"
    )
    adoption = SimpleNamespace(
        decision="APPROVED", sources=[source], run_id="r", evaluation_id="e", sha256="a"
    )
    board = SimpleNamespace(
        status="STORED", release="CLEAR", til_version="TIL-A-001@1", drive_file_id="f"
    )
    monkeypatch.setattr(trace_policy, "connect", lambda: nullcontext(None))
    monkeypatch.setattr(uploads, "find", lambda *_: source)
    monkeypatch.setattr(
        documents,
        "read",
        lambda *_: SimpleNamespace(status="STORED", drive_file_id="f"),
    )
    monkeypatch.setattr(storyboards, "read", lambda *_: board)
    monkeypatch.setattr(adoptions, "latest", lambda *_: adoption)
    monkeypatch.setattr(til_evaluations, "latest", lambda *_: evaluation)
    monkeypatch.setattr(til_evaluations, "earlier_sharing_clear", lambda *_: True)

    for step in ("evaluate-til", "compare-original"):
        assert runtime.model.allows(
            TraceScope(step=step, target_id="TIL-A-001", version=1, lineage=(REF,)), "SOL", "test"
        )
        assert not runtime.model.allows(
            TraceScope(step=step, target_id="TIL-A-001", version=1), "SOL", "test"
        )
    writer = TraceScope(step="generate-storyboard", target_id="TIL-A-001", version=1)
    evaluator = TraceScope(step="evaluate-storyboard", target_id="board", version=1)
    media = MediaTraceScope(
        step="remotion", target_id="board", version=1, external_trace_id=uuid4()
    )
    assert runtime.model.allows(writer, "TERA", "test")
    assert runtime.model.allows(evaluator, "SOL", "test")
    assert runtime.media.allows(media, "test")
    if change != "none":
        if change == "partial":
            policy_file.write_text(
                policy_file.read_text(encoding="utf-8").replace("전체", "line 1"), encoding="utf-8"
            )
            runtime = trace_policy.runtime_approval()
            assert runtime
        else:
            last = (
                replace(source, deleted_at=datetime.now(UTC))
                if change == "deleted"
                else replace(source, sharing="FORBIDDEN")
            )
            reads = iter([source, last] * 3)
            monkeypatch.setattr(uploads, "find", lambda *_: next(reads))
        assert not runtime.model.allows(writer, "TERA", "test")
        assert not runtime.model.allows(evaluator, "SOL", "test")
        assert not runtime.media.allows(media, "test")
        return
    board.release = "UNKNOWN"
    assert not runtime.media.allows(media, "test")
    assert runtime.model.allows(evaluator, "SOL", "test")
    board.release = "BLOCK"
    assert not runtime.model.allows(evaluator, "SOL", "test")
    board.release = "CLEAR"
    adoption.decision = "REJECTED"
    assert not runtime.model.allows(writer, "TERA", "test")
    assert not runtime.media.allows(media, "test")
    adoption.decision = "APPROVED"
    evaluation.release = "BLOCK"
    assert not runtime.media.allows(media, "test")


def test_linkage_cannot_follow_a_run_to_a_different_project(policy_file: Path) -> None:
    first = trace_policy.runtime_approval()
    assert first is not None
    policy_file.write_text(
        POLICY.replace('project = "pilot"', 'project = "other"'), encoding="utf-8"
    )
    second = trace_policy.runtime_approval()
    assert second is not None
    assert first.receiver_id != second.receiver_id
    assert "fake-public" not in first.receiver_id


def test_unapproved_export_path_disables_recording(
    policy_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANGFUSE_OTEL_TRACES_EXPORT_PATH", "another/receiver")
    assert trace_policy.runtime_approval() is None


def test_expired_link_permission_prevents_new_mapping(policy_file: Path) -> None:
    from reelforge.trace_run import TraceRunFileStore, trace_for_run

    runtime = trace_policy.runtime_approval()
    assert runtime and runtime.link_runs
    store = TraceRunFileStore(policy_file.parent / "runs", allowed=runtime.allow_mapping)
    first = trace_for_run("first", store=store, resume=False)
    assert first is not None
    policy_file.unlink()
    assert trace_for_run("second", store=store, resume=False) is None
    assert trace_for_run("first", store=store, resume=True) is None
    assert len(list(store.folder.iterdir())) == 1

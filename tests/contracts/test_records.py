import json
from typing import Any

import pytest
from pydantic import ValidationError

from reelforge.contracts.documents import SourceRef, StoredTil
from reelforge.contracts.publication import Approval, PublicationRequest, PublicationState, VideoRef
from reelforge.contracts.selection import SelectionRecord
from reelforge.evaluation import EvaluationEvent, StoryboardIdentity, TilIdentity
from reelforge.graph import approval_digest
from reelforge.state import State
from storyboard.pilot import Source

HASH = "a" * 64
WHEN = "2026-12-25T09:00:00+09:00"
DOC = dict(document_id="TIL-DOC-001", version=2, drive_file_id="file", sha256=HASH)
SOURCE = dict(source_namespace="upload", source_id="S01", revision="r2", location="L1")
ROW = dict(
    run_id="run",
    candidate_id="A",
    candidate_version=2,
    evaluation_id="e1",
    rubric_version="2",
    selection_policy_version="3",
    basis="TOP_SCORE",
    status="ACTIVE",
    selected_at=WHEN,
)
VIDEO = dict(
    run_id="run",
    video_id="v",
    version=1,
    candidate_id="A",
    candidate_version=2,
    drive_file_id="file",
    sha256=HASH,
)
REQUEST = dict(
    run_id="run",
    video_id="v",
    video_version=1,
    video_sha256=HASH,
    caption="오늘의 기록",
    channel_id="channel",
    publish_at=WHEN,
)


def test_document_consumers() -> None:
    til = StoredTil.model_validate(DOC)
    assert TilIdentity("run", til.key, "2").til_version == "TIL-DOC-001@2"
    assert Source(ref=til.fact(3), text="사실").ref == "TIL-DOC-001@2#3"
    assert SourceRef.model_validate(SOURCE).revision == "r2"
    with pytest.raises(ValueError):
        til.fact(False)


@pytest.mark.parametrize(
    "change",
    [{"version": v} for v in (0, True, "1")]
    + [
        {"document_id": "TIL-DOC-01"},
        {"sha256": "A" * 64},
        {"drive_file_id": " "},
        {"SECRET-NAME": "SECRET-VALUE"},
    ],
)
def test_invalid_til(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as e:
        StoredTil.model_validate(DOC | change)
    assert "SECRET" not in str(e.value)


@pytest.mark.parametrize("change", [{"revision": 2}, {"source_id": "S1"}, {"location": " "}])
def test_bad_source(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SourceRef.model_validate(SOURCE | change)


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"basis": "SINGLE_PASS"},
        {"basis": "HUMAN_CHOICE", "role": "ADMIN", "selected_by": "lead"},
        {
            "basis": "ADMIN_OVERRIDE",
            "role": "ADMIN",
            "selected_by": "lead",
            "override_reason": "점수 미달",
        },
    ],
)
def test_selected_target(change: dict[str, Any]) -> None:
    row = SelectionRecord.model_validate_json(json.dumps(ROW | change))
    event = EvaluationEvent(
        StoryboardIdentity("run", "A", 2, "TIL-DOC-001@2", "p", "t", "2", "3"), "e1", "judge"
    )
    assert row.matches(event)
    assert not row.matches(EvaluationEvent(event.target, "e2", "judge"))
    for key, value in (
        ("run_id", "other"),
        ("candidate_id", "B"),
        ("candidate_version", 3),
        ("rubric_version", "4"),
        ("selection_policy_version", "4"),
    ):
        assert not SelectionRecord.model_validate(ROW | change | {key: value}).matches(event)


def test_selection_rejects_til_evaluation_with_same_id() -> None:
    row = SelectionRecord.model_validate(ROW)
    til = TilIdentity(row.run_id, "TIL-DOC-001@2", row.rubric_version)
    event = EvaluationEvent(til, row.evaluation_id, "judge")

    assert row.matches(event) is False


@pytest.mark.parametrize(
    "change",
    [
        {"basis": "HUMAN_CHOICE", "role": "USER", "selected_by": "u"},
        {"basis": "HUMAN_CHOICE"},
        {"basis": "ADMIN_OVERRIDE", "role": "ADMIN", "selected_by": "a"},
        {"role": "ADMIN"},
        {"selected_by": "a"},
        {"override_reason": "x"},
        {"status": "NO"},
        {"candidate_version": True},
        {"selected_at": "2026-12-25T09:00:00"},
    ],
)
def test_invalid_selection(change: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SelectionRecord.model_validate(ROW | change)


def test_graph_approval() -> None:
    request = PublicationRequest.model_validate(REQUEST)
    video = VideoRef.model_validate(VIDEO)
    assert request.matches(video)
    assert not request.matches(VideoRef.model_validate(VIDEO | {"sha256": "b" * 64}))
    state: State = {
        "run_id": "run",
        "topic_id": "topic",
        "dedup_key": "d",
        "config_rev": "1",
        "source_refs": [],
        "video_id": "v",
        "video_version": 1,
        "preview_sha256": HASH,
        "caption": "오늘의 기록",
        "channel_id": "channel",
        "publish_at": WHEN,
    }
    approval = Approval(
        approval_digest=approval_digest(state), reviewer_id="person", reviewed_at=WHEN
    )
    assert approval.covers(request)
    for key, value in dict(
        run_id="r",
        video_id="v2",
        video_version=2,
        video_sha256="b" * 64,
        caption="수정",
        channel_id="new",
        publish_at="2026-12-25T00:00:00Z",
    ).items():
        assert not approval.covers(PublicationRequest.model_validate(REQUEST | {key: value}))


def test_invalid_post() -> None:
    with pytest.raises(ValidationError):
        VideoRef.model_validate(VIDEO | {"version": False})
    with pytest.raises(ValidationError):
        Approval.model_validate({"reviewer_id": "a", "reviewed_at": WHEN})
    for time in ("2026-12-25T00:00:00", "1234567890", "not a time"):
        with pytest.raises(ValidationError):
            PublicationRequest.model_validate(REQUEST | {"publish_at": time})
    state = dict(review="APPROVED", storage="APPROVED", sync="FAILED", publish="PUBLISHED")
    assert PublicationState.model_validate(state).publish == "PUBLISHED"
    for status in ("READY_TO_SCHEDULE", "SCHEDULED", "PUBLISHED", "INVALID"):
        with pytest.raises(ValidationError):
            PublicationState.model_validate(state | {"review": "PENDING", "publish": status})

"""BEF-42 offline scenarios through the project graph and run service."""

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, timedelta
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from langgraph.types import StateSnapshot
from pilot_harness import POST_ID, REEL, External, Pilot  # type: ignore[import-not-found]
from psycopg.conninfo import conninfo_to_dict

from adapters import migrate, run_records, storyboards, uploads
from adapters.db import connect
from common.exceptions import FatalError, RetryableError
from common.notifications import Alert
from reelforge.graph import approval_digest, run_status


def pilot_database_url() -> str | None:
    dsn = os.environ.get("PILOT_DATABASE_URL")
    if not dsn and os.environ.get("CI", "").strip().lower() in {"true", "1"}:
        dsn = os.environ.get("DATABASE_URL")
    return dsn


@pytest.fixture
def pilot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Pilot]:
    dsn = pilot_database_url()
    if not dsn:
        pytest.skip("An isolated local PostgreSQL is required (PILOT_DATABASE_URL)")
    connection = conninfo_to_dict(dsn)
    host = connection.get("host", "")
    if not isinstance(host, str) or not (
        (host.startswith("/") and "," not in host) or host in ("localhost", "127.0.0.1", "::1")
    ):
        pytest.fail("The offline pilot requires a local PostgreSQL host or Unix socket")
    if connection.get("hostaddr") or connection.get("service"):
        pytest.fail("The offline pilot requires a direct local PostgreSQL connection")
    monkeypatch.delenv("PGHOSTADDR", raising=False)
    monkeypatch.delenv("PGSERVICE", raising=False)
    monkeypatch.setenv("DATABASE_URL", dsn)
    migrate.run()
    scenario = Pilot(tmp_path, monkeypatch)
    try:
        yield scenario
    finally:
        scenario.clean_records()


@pytest.mark.parametrize("ci_value", [None, "false", "0"])
def test_database_fallback_needs_explicit_ci(
    monkeypatch: pytest.MonkeyPatch, ci_value: str | None
) -> None:
    monkeypatch.delenv("PILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "local-dev-placeholder")
    if ci_value is None:
        monkeypatch.delenv("CI", raising=False)
    else:
        monkeypatch.setenv("CI", ci_value)

    assert pilot_database_url() is None


@pytest.mark.parametrize("ci_value", ["true", "1"])
def test_database_fallback_uses_the_ci_database(
    monkeypatch: pytest.MonkeyPatch, ci_value: str
) -> None:
    monkeypatch.delenv("PILOT_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "ci-database-placeholder")
    monkeypatch.setenv("CI", ci_value)

    assert pilot_database_url() == "ci-database-placeholder"


def test_explicit_pilot_database_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("DATABASE_URL", "ci-database-placeholder")
    monkeypatch.setenv("PILOT_DATABASE_URL", "pilot-database-placeholder")

    assert pilot_database_url() == "pilot-database-placeholder"


def test_buffer_put_requires_the_exact_issued_url(monkeypatch: pytest.MonkeyPatch) -> None:
    external = External(monkeypatch)
    asset = asyncio.run(external.buffer_call(None, "upload_asset", {}))
    wrong_url = f"{asset['upload']['url']}?different=1"

    with pytest.raises(AssertionError, match="issued upload URL"):
        external.put(httpx.Request("PUT", wrong_url, content=b"synthetic preview"))


def test_buffer_create_requires_the_asset_from_the_verified_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    external = External(monkeypatch)
    asset = asyncio.run(external.buffer_call(None, "upload_asset", {}))
    external.put(httpx.Request("PUT", asset["upload"]["url"], content=b"synthetic preview"))

    with pytest.raises(AssertionError, match="uploaded video asset"):
        asyncio.run(
            external.buffer_call(
                None, "create_post", {"assets": [{"video": {"id": "different-asset"}}]}
            )
        )
    assert not external.posts


def test_uploaded_markdown_reaches_video_review(pilot: Pilot) -> None:
    pending = pilot.start()

    assert run_status(pending) == "PENDING_APPROVAL"
    assert pending.values["source_refs"] == [pilot.source_ref]
    assert pending.values["normalized_ref"] == pending.values["draft_ref"]
    assert pending.values["til_adoption"] == "ADOPTED"
    (uploaded,) = uploads.results(pilot.run_id, f"{pilot.run_id}-uploader")
    assert uploaded.status == "SAVED"
    assert not uploads.results(pilot.run_id, f"{pilot.run_id}-reviewer")
    assert not pilot.external.posts


def wait_for(snapshot: StateSnapshot, stage: str) -> dict[str, object]:
    (point,) = snapshot.interrupts
    assert point.value["stage"] == stage
    return dict(point.value)


def persisted_status(pilot: Pilot) -> str:
    with connect() as conn:
        row = conn.execute(
            "select status from workflow_runs where run_id = %s", (pilot.run_id,)
        ).fetchone()
    assert row
    return str(row[0])


@pytest.mark.parametrize(
    ("scores", "winner", "basis", "phase"),
    [
        pytest.param((80, 59, 58), "doldori", "SINGLE_PASS", "GENERAL", id="one-pass-at-80"),
        pytest.param((80, 96, 84), "ieum", "TOP_SCORE", "GENERAL", id="multiple-passes"),
        pytest.param((59, 58, 57), "master", "SINGLE_PASS", "MASTER", id="zero-pass-master"),
    ],
)
def test_first_selection_uses_saved_evidence(
    pilot: Pilot, scores: tuple[int, ...], winner: str, basis: str, phase: str
) -> None:
    pilot.scores = scores
    pending = pilot.start()

    wait_for(pending, "H02")
    state = pending.values
    selected = state["results"][state["selected_id"]]
    assert (state["basis"], state["phase"], state["selected_by"]) == (basis, phase, None)
    assert selected["candidate_id"] == f"{pilot.run_id}-{winner}"
    assert len(state["results"]) == (4 if phase == "MASTER" else 3)
    saved = storyboards.read_evaluation(selected["evaluation_id"])
    assert saved and (saved.til_version, saved.decision) == (state["normalized_ref"], "PASS")
    assert any(
        (event.node, event.status) == ("P05", "SUCCEEDED")
        for event in run_records.read(pilot.run_id)
    ) == (phase == "MASTER")
    assert pilot.noticed(Alert.STORYBOARD_SELECTED) == 1


def test_tie_waits_for_admin_and_offers_only_the_top_scores(pilot: Pilot) -> None:
    pilot.scores = (91, 91, 80)
    pending = pilot.start()
    request = wait_for(pending, "H01")
    tie = {f"{pilot.run_id}-doldori@1", f"{pilot.run_id}-ieum@1"}
    choices = request["choices"]
    assert isinstance(choices, list) and set(choices) == tie
    assert persisted_status(pilot) == "PENDING_SELECT"
    assert not pending.values.get("audio_refs")
    assert pilot.noticed(Alert.SELECT_STORYBOARD) == 1

    chosen = f"{pilot.run_id}-ieum@1"
    refused = pilot.answer(pending, "select", role="USER", selected_id=chosen)
    wait_for(refused, "H01")
    reviewed = pilot.answer(refused, "select", selected_id=chosen)
    wait_for(reviewed, "H02")
    assert (reviewed.values["selected_id"], reviewed.values["basis"]) == (chosen, "HUMAN_CHOICE")
    assert [
        (event.node, event.target) for event in run_records.read(pilot.run_id) if event.answer_no
    ] == [("H01", chosen)]


def test_all_held_stops_before_master_or_video(pilot: Pilot) -> None:
    pilot.scores = (None, None, None)
    held = pilot.start()

    assert persisted_status(pilot) == run_status(held) == "HELD"
    assert held.values["next_action"] == "CHECK_INPUT"
    assert len(held.values["results"]) == 3
    for result in held.values["results"].values():
        saved = storyboards.read_evaluation(result["evaluation_id"])
        assert saved and saved.decision == "HOLD"
    assert not pilot.boards.asked("master") and not pilot.external.posts
    assert not held.values.get("audio_refs")
    assert pilot.noticed(Alert.CHECK_TIL) == 1


@pytest.mark.parametrize("has_actual_time", [True, False], ids=["with-sentAt", "without-sentAt"])
def test_next_morning_approval_resumes_to_publication_once(
    pilot: Pilot, has_actual_time: bool
) -> None:
    seoul = ZoneInfo("Asia/Seoul")
    pilot.now = pilot.now.astimezone(seoul).replace(hour=17, minute=0, second=0)
    pilot.due = pilot.now + timedelta(hours=1)
    pending = pilot.start()
    request = wait_for(pending, "H02")
    assert pilot.resume().interrupts[0].value["request_id"] == request["request_id"]
    assert persisted_status(pilot) == "PENDING_APPROVAL"
    assert not pilot.external.posts and not pilot.external.page

    pilot.now += timedelta(hours=16)
    expired = pilot.answer(pending, "approve", role="USER")
    assert persisted_status(pilot) == "PENDING_APPROVAL"
    assert wait_for(expired, "H02")["publish_at_passed"] is True
    assert not pilot.external.posts
    scheduled = (pilot.now + timedelta(hours=1)).astimezone(UTC)
    booked = pilot.answer(expired, "approve", publish_at=scheduled.isoformat(), role="USER")
    wait_for(booked, "V01")
    assert persisted_status(pilot) == "SCHEDULED"
    assert pilot.external.page["Publish Status"] == "SCHEDULED"

    actual = scheduled + timedelta(minutes=7)
    pilot.external.post = {"status": "sent", "externalLink": REEL}
    if has_actual_time:
        pilot.external.post["sentAt"] = actual.isoformat()
    published = pilot.resume()
    assert run_status(pilot.resume()) == persisted_status(pilot) == "PUBLISHED"
    assert published.values["buffer_post_id"] == POST_ID
    assert published.values["approval_digest"] == approval_digest(published.values)
    assert (published.values["video_id"], published.values["video_version"]) == (
        pending.values["video_id"],
        pending.values["video_version"],
    )
    (request_body,) = pilot.external.posts
    assert request_body["dueAt"] == scheduled.strftime("%Y-%m-%dT%H:%M:%SZ")
    assert request_body["channelId"] == pending.values["channel_id"]
    assert request_body["text"] == pending.values["caption"]
    ((asset_id, written),) = pilot.external.uploads
    assert sha256(written).hexdigest() == pending.values["preview_sha256"]
    assert request_body["assets"] == [{"video": {"id": asset_id}}]
    card = pilot.external.page
    assert (card["Video ID"], card["Video Version"], card["Video Hash"]) == (
        pending.values["video_id"],
        pending.values["video_version"],
        pending.values["preview_sha256"],
    )
    assert card["date:Scheduled At:start"] == scheduled.isoformat()
    assert card.get("date:Published At:start") == (actual.isoformat() if has_actual_time else None)
    assert (card["Publish Status"], card["Sync Status"], card["Instagram URL"]) == (
        "PUBLISHED",
        "SYNCED",
        REEL,
    )
    (accepted,) = [event for event in run_records.read(pilot.run_id) if event.answer_no]
    assert (accepted.node, accepted.target, accepted.decision, accepted.actor) == (
        "H02",
        published.values["approval_digest"],
        "approve",
        f"{pilot.run_id}-reviewer",
    )
    assert accepted.answered_at == pilot.now.astimezone(UTC)
    for alert in (Alert.CHECK_VIDEO, Alert.SCHEDULED, Alert.PUBLISHED):
        assert pilot.noticed(alert) == 1
    assert any(
        (event.notice_key or "").startswith("PUBLISHED:")
        for event in run_records.read(pilot.run_id)
    )
    assert all(REEL not in text and request_body["text"] not in text for text in pilot.messages)


def test_discard_records_reviewer_and_never_writes_a_publication(pilot: Pilot) -> None:
    pending = pilot.start()
    discarded = pilot.answer(pending, "discard", feedback="Synthetic review reason")

    assert run_status(discarded) == persisted_status(pilot) == "DISCARDED"
    assert not discarded.values["approval_digest"]
    assert discarded.values["answers"][-1]["feedback"] == "Synthetic review reason"
    assert not pilot.external.page and not pilot.external.posts and not pilot.drive_video
    (accepted,) = [event for event in run_records.read(pilot.run_id) if event.answer_no]
    assert (accepted.node, accepted.decision, accepted.actor) == (
        "H02",
        "discard",
        f"{pilot.run_id}-reviewer",
    )
    with pytest.raises(FatalError):
        pilot.answer(pending, "approve")
    assert not pilot.external.posts


def test_uncertain_booking_preserves_video_and_never_requests_a_second_post(pilot: Pilot) -> None:
    pilot.external.lost_booking = True
    stopped = pilot.answer(pilot.start(), "approve")

    assert stopped.values["publication"] == "UNKNOWN"
    assert run_status(pilot.resume()) == persisted_status(pilot) == "MANUAL_REQUIRED"
    assert len(pilot.external.posts) == 1 and not pilot.external.lookups
    assert pilot.needs_attention == ["UNKNOWN"]
    assert stopped.values["drive_file_id"] in pilot.drive_video
    assert pilot.external.page["Publish Status"] == "UNKNOWN"
    assert pilot.noticed(Alert.CHECK_POST) == 1
    assert any(
        (event.node, event.status) == ("B01", "UNKNOWN") for event in run_records.read(pilot.run_id)
    )


def test_publisher_failure_preserves_video_without_cleanup_evidence(pilot: Pilot) -> None:
    pilot.external.post = {"status": "error"}
    stopped = pilot.answer(pilot.start(), "approve")

    assert stopped.values["publication"] == "FAILED"
    assert run_status(pilot.resume()) == persisted_status(pilot) == "MANUAL_REQUIRED"
    assert len(pilot.external.posts) == 1 and pilot.external.lookups == [POST_ID]
    assert pilot.needs_attention == ["FAILED"]
    assert stopped.values["drive_file_id"] in pilot.drive_video
    assert pilot.external.page["Publish Status"] == "FAILED"
    assert pilot.noticed(Alert.PUBLISH_FAILED) == 1 and not pilot.noticed(Alert.PUBLISHED)


def test_record_retry_after_post_confirmation_never_requests_another_booking(pilot: Pilot) -> None:
    booked = pilot.answer(pilot.start(), "approve")
    wait_for(booked, "V01")
    pilot.external.post = {"status": "sent", "externalLink": REEL}
    pilot.external.fail_record = True

    with pytest.raises(RetryableError):
        pilot.resume()

    assert persisted_status(pilot) == "FAILED"
    assert pilot.noticed(Alert.RECORD_FAILED) == 1 and not pilot.noticed(Alert.PUBLISHED)
    assert pilot.external.page["Sync Status"] == "PENDING"
    assert any(
        (event.node, event.status, event.error) == ("F01", "FAILED", "RetryableError")
        for event in run_records.read(pilot.run_id)
    )

    pilot.external.fail_record = False
    result = pilot.resume()
    assert result.values["buffer_post_id"] == POST_ID
    assert run_status(result) == "PUBLISHED" and len(pilot.external.posts) == 1
    assert pilot.external.page["Sync Status"] == "SYNCED"
    assert pilot.noticed(Alert.PUBLISHED) == 1

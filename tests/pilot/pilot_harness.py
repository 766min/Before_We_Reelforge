"""Test-only wiring for the production nodes and their isolated boundaries."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import StateSnapshot
from test_adoption_node import assess  # type: ignore[import-not-found]
from test_refine_node import BODY, raw  # type: ignore[import-not-found]
from test_refine_node import World as RefinementDrive
from test_review_node import Review  # type: ignore[import-not-found]
from test_storyboard_node import OUTPUT, SPEAKERS  # type: ignore[import-not-found]
from test_storyboard_node import World as StoryboardDrive
from test_voice_node import sound  # type: ignore[import-not-found]

from adapters import (
    adoptions,
    buffer,
    documents,
    notion,
    resources,
    storyboards,
    til_evaluations,
    uploads,
)
from adapters.checkpoint import open_run
from adapters.db import connect
from common.exceptions import RetryableError
from common.notifications import Alert
from ports.speech import Speech
from reelforge import graph, runs
from reelforge.adoption_node import AdoptionNode, Evidence, SharedSource
from reelforge.contracts.adoption import AdoptionSource, OriginalComparison
from reelforge.contracts.documents import DocumentRef, StoredTil
from reelforge.evaluation.domain import EvaluationFindings, StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, evaluate
from reelforge.evaluation.scoring import Decision
from reelforge.graph import Update
from reelforge.refine_node import read_stored
from reelforge.state import Input, Result, State
from reelforge.storyboard_node import MASTER, AdoptedTil
from reelforge.voice_node import VoiceNode
from storyboard.pilot import PilotInput, Source

POST_ID = "pilot-post"
PAGE_ID = "76193a6ce17f4f6f94c7fc1ad7c93ebe"
PAGE_URL = f"https://www.notion.so/{PAGE_ID}"
SOURCE_ID = "3bb652a17b44422c810d6ca23ee7576e"
REEL = "https://example.invalid/pilot-reel"


@asynccontextmanager
async def local_session() -> AsyncIterator[None]:
    yield None


class External:
    """Record requests at the Buffer and Notion MCP tool boundaries."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.posts: list[dict[str, Any]] = []
        self.lookups: list[str] = []
        self.upload_urls: dict[str, str] = {}
        self.uploads: list[tuple[str, bytes]] = []
        self.page: dict[str, Any] = {}
        self.lost_booking = False
        self.fail_record = False
        self.post: dict[str, Any] = {"status": "scheduled"}
        monkeypatch.setenv("BUFFER_ORGANIZATION_ID", "pilot-organization")
        monkeypatch.setenv("NOTION_PUBLICATIONS_DATA_SOURCE_ID", SOURCE_ID)
        monkeypatch.setattr(buffer, "connect", local_session)
        monkeypatch.setattr(buffer, "call", self.buffer_call)
        monkeypatch.setattr(notion, "connect", local_session)
        monkeypatch.setattr(notion, "call", self.notion_call)
        monkeypatch.setattr(
            buffer,
            "httpx",
            SimpleNamespace(
                AsyncClient=lambda **kwargs: httpx.AsyncClient(
                    transport=httpx.MockTransport(self.put), **kwargs
                ),
                HTTPError=httpx.HTTPError,
            ),
        )

    def put(self, request: httpx.Request) -> httpx.Response:
        asset_id = self.upload_urls.get(str(request.url))
        assert request.method == "PUT" and asset_id, "PUT must use the issued upload URL"
        self.uploads.append((asset_id, request.content))
        return httpx.Response(200, json={"status": "ready"})

    async def buffer_call(self, client: Any, name: str, args: dict[str, Any], **_: Any) -> Any:
        if name == "list_posts":
            return {"edges": [], "pageInfo": {"hasNextPage": bool(self.posts)}}
        if name == "upload_asset":
            asset_id = f"pilot-asset-{len(self.upload_urls) + 1}"
            url = f"https://uploads.buffer.com/pilot/{asset_id}"
            self.upload_urls[url] = asset_id
            return {"id": asset_id, "upload": {"url": url}}
        if name == "create_post":
            assert len(self.uploads) == 1, "Expected one uploaded video asset"
            ((asset_id, _content),) = self.uploads
            assert args.get("assets") == [{"video": {"id": asset_id}}], (
                "Post must reference the uploaded video asset"
            )
            self.posts.append(args)
            return {} if self.lost_booking else {"id": POST_ID}
        assert name == "get_post"
        self.lookups.append(args["postId"])
        return {"id": POST_ID, **self.post}

    async def notion_call(self, client: Any, name: str, args: dict[str, Any], **_: Any) -> Any:
        if name == "notion-query-data-sources":
            query = args["data"]
            assert query["data_source_url"] == f"collection://{SOURCE_ID}"
            matches = self.page and all(
                self.page.get(item["property"]) == item["value"]["value"]
                for item in query["filter"]["filters"]
            )
            return {
                "results": [self.page | {"url": PAGE_URL}] if matches else [],
                "has_more": False,
            }
        if name == "notion-create-pages":
            assert not self.page and args["parent"]["data_source_id"] == SOURCE_ID
            self.page.update(args["pages"][0]["properties"])
            return {"pages": [{"id": PAGE_ID}]}
        if name == "notion-update-page":
            assert args["page_id"] == PAGE_URL
            if self.fail_record and "Buffer Post ID" in args["properties"]:
                raise RetryableError("synthetic publication record failure")
            self.page.update(args["properties"])
            return {}
        assert name == "notion-fetch"
        assert args["id"].replace("-", "").endswith(PAGE_ID)
        body = json.dumps(self.page)
        return {
            "url": PAGE_URL,
            "metadata": {"type": "page"},
            "text": (
                f'<page url="{PAGE_URL}"><ancestor-path>'
                f'<parent-data-source url="collection://{SOURCE_ID}"/>'
                f"</ancestor-path><properties>{body}</properties>"
            ),
        }


class OfflineSpeech:
    model = "synthetic-speech"

    def speak(self, text: str, voice_id: str) -> Speech:
        return Speech(
            sound(1, len(text) / 2),
            len(text) / 2,
            list(text),
            [n / 2 for n in range(len(text))],
            [(n + 1) / 2 for n in range(len(text))],
        )


class Pilot:
    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.run_id = f"pilot-{uuid4().hex}"
        self.uploader_id = f"{self.run_id}-uploader"
        self.reviewer_id = f"{self.run_id}-reviewer"
        self.folder = folder
        self.scores: tuple[int | None, ...] = (80, 59, 58)
        self.external = External(monkeypatch)
        self.messages: list[str] = []
        self.preview = folder / "synthetic-preview.mp4"
        self.preview.write_bytes(b"synthetic bytes: no rendered video")
        self.drive_video: dict[str, bytes] = {}
        self.now = datetime.now(UTC).replace(microsecond=0)
        self.due = self.now + timedelta(hours=1)
        self.refine = RefinementDrive(folder / "refinement")
        self.review = Review(self.refine, {"run_id": self.run_id})
        self.boards = StoryboardDrive()
        self.boards.node = replace(
            self.boards.node, folder=folder / "storyboards", load_til=self.adopted_til
        )
        self.source_ref = ""
        self.raw_ref = ""
        self.source = AdoptionSource(upload_id=self.run_id, file_number=1, sha256="0" * 64)
        self.needs_attention: list[str] = []
        pilot = self

        class PilotClock(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> "PilotClock":
                return cls.fromtimestamp(pilot.now.timestamp(), tz)

        monkeypatch.setattr(graph, "datetime", PilotClock)

    def send(self, text: str) -> None:
        self.messages.append(text)

    def noticed(self, alert: Alert) -> int:
        return sum(text.startswith(alert.value) for text in self.messages)

    def upload(self) -> None:
        path = self.folder / "pilot.md"
        path.write_text(f"{BODY}\n<!-- {self.run_id} -->\n", encoding="utf-8")
        uploaded = uploads.NewFile(path.name, path.read_bytes(), "ALLOWED")
        with connect() as conn:
            for user_id in (self.uploader_id, self.reviewer_id):
                conn.execute(
                    "insert into users (user_id, email, google_sub) values (%s, %s, %s)",
                    (user_id, f"{user_id}@example.invalid", user_id),
                )
        (registered,) = uploads.add(self.run_id, self.uploader_id, [uploaded])
        assert registered and registered.sha256 == uploaded.sha256
        # The upload API and its Drive write have no production graph registration.
        self.raw_ref = f"drive-{self.run_id}"
        self.refine.drive[self.raw_ref] = {"content": uploaded.content}
        uploads.saved(registered, self.raw_ref)
        ref = (registered.source_namespace, registered.source_id, registered.revision)
        saved = uploads.find(*ref)
        assert saved and saved.drive_file_id == self.raw_ref
        self.source_ref = "/".join(ref)
        self.source = AdoptionSource(
            upload_id=saved.upload_id, file_number=saved.file_number, sha256=saved.sha256
        )
        self.refine.sources = [
            raw(
                requested=self.source_ref,
                ref={
                    "source_namespace": ref[0],
                    "source_id": ref[1],
                    "revision": ref[2],
                    "location": "whole document",
                },
                source=self.source,
                body=self.refine.drive[self.raw_ref]["content"].decode(),
                sharing=saved.sharing,
            )
        ]

    def stored_til(self, ref: DocumentRef) -> tuple[StoredTil, bytes]:
        issued = documents.read(ref.document_id, ref.version)
        assert issued and issued.drive_file_id
        claim, content = read_stored(self.refine.node.files, ref, issued)
        resources.done(claim, issued.drive_file_id)
        return StoredTil(
            **ref.model_dump(),
            drive_file_id=issued.drive_file_id,
            sha256=sha256(content).hexdigest(),
        ), content

    def adoption_evidence(self, run_id: str, ref: DocumentRef) -> Evidence:
        # The project accepts an evidence reader. A production reader composing
        # comparison, permissions, the evaluation, and Drive has yet to be connected.
        current, _ = self.stored_til(ref)
        with connect() as conn:
            row = til_evaluations.latest(conn, ref)
        assert row and (row.run_id, row.release, row.decision) == (run_id, "CLEAR", "READY")
        source = self.refine.sources[0]
        return Evidence(
            assessment=assess(ref.key, run_id=run_id, evaluation_id=row.evaluation_id),
            evaluated_sha256=row.sha256,
            current=current,
            written_refs=(ref.key, ref.fact(1), ref.fact(2)),
            first=current,
            sources=(SharedSource(source=self.source, sharing=source.sharing),),
            comparison=OriginalComparison(
                document_id=ref.document_id,
                version=ref.version,
                comparison_id=f"cmp-{run_id}",
                rule_version="pilot-fixture",
                comparison_passed=True,
                sha256=current.sha256,
                sources=(self.source,),
            ),
            previous=None,
            revision=None,
        )

    def adopted_til(self, state: State) -> AdoptedTil:
        document_id, version = state["normalized_ref"].rsplit("@", 1)
        ref = DocumentRef(document_id=document_id, version=int(version))
        with connect() as conn:
            saved = adoptions.latest(conn, ref)
        assert saved and (saved.run_id, saved.decision) == (state["run_id"], "APPROVED")
        current, content = self.stored_til(ref)
        assert current.sha256 == saved.sha256 == state["til_sha256"]
        assert ref.fact(1).encode() in content and ref.fact(2).encode() in content
        facts = tuple(
            Source(ref=ref.fact(i), text=item["text"])
            for i, item in enumerate(self.refine.answer["facts"], 1)
        )
        storyboard = json.loads(OUTPUT)
        for scene in storyboard["scenes"]:
            scene["evidence_refs"] = [fact.ref for fact in facts]
        for speaker in (*SPEAKERS, *MASTER):
            self.boards.replies.setdefault(speaker, [json.dumps(storyboard)])
        return AdoptedTil(
            ref,
            current.sha256,
            self.refine.answer["question"],
            self.refine.answer["answer"],
            self.refine.answer["visual_requirement"],
            facts,
        )

    def score(self, state: State) -> Update:
        scores = dict(zip((*SPEAKERS, *MASTER), (*self.scores, 87), strict=True))
        found: dict[str, Result] = {}
        for key in state["expected"]:
            body = self.boards.bodies[state["candidates"][key]]
            speaker = body["speaker_id"]
            target = StoryboardIdentity(
                self.run_id,
                body["candidate_id"],
                body["version"],
                state["normalized_ref"],
                body["persona_version"],
                body["template_version"],
                "v2",
                "p1",
            )
            source = PilotInput.model_validate(self.boards.asked(speaker)[0])
            packet = IndependentInput(
                target, source, body, author="writer", request_id=f"req-{key}"
            )
            storyboards.request_evaluation(packet)
            event = PersonaEvent(target, f"ev-{key}", "judge", packet.request)
            score = scores[speaker]
            left = score or 40
            areas = []
            for name, limit in (
                ("facts", 35),
                ("flow", 25),
                ("visual", 20),
                ("persona", 10),
                ("common", 10),
            ):
                areas.append((name, min(left, limit)))
                left -= areas[-1][1]
            gates = dict.fromkeys(
                "Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES"
            )
            if score is None:
                gates["evidence"] = "UNKNOWN"
            scored = evaluate(
                packet,
                EvaluationFindings(event, ()),
                areas,
                gates,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=False,
            )
            saved = storyboards.save_evaluation(scored)
            # The baseline has a BLOCK writer, but no production CLEAR writer.
            # Inject the synthetic release approval so the real M01 can verify it.
            if saved.decision == "PASS":
                with connect() as conn:
                    conn.execute(
                        "update storyboard_versions set release = 'CLEAR'"
                        " where candidate_id = %s and version = %s",
                        (saved.candidate_id, saved.version),
                    )
            found[key] = {
                "candidate_id": saved.candidate_id,
                "revision": saved.version,
                "score": None if saved.decision == "HOLD" else saved.total,
                "verdict": "HOLD" if saved.decision == "HOLD" else "SCORED",
                "evaluation_id": saved.evaluation_id,
            }
        return {"results": found}

    def judge(self, state: State, key: str, row: Result) -> Decision:
        found = storyboards.read_evaluation(row["evaluation_id"])
        assert found and (found.run_id, found.candidate_id, found.version, found.total) == (
            state["run_id"],
            row["candidate_id"],
            row["revision"],
            row["score"],
        )
        return found.decision

    def can_produce(self, state: State) -> bool:
        key = state["selected_id"]
        row = state["results"][key]
        assessed = storyboards.latest_evaluation(row["candidate_id"], row["revision"])
        board = storyboards.read(row["candidate_id"], row["revision"])
        return bool(
            assessed
            and board
            and board.release == "CLEAR"
            and assessed.evaluation_id == row["evaluation_id"]
            and assessed.til_version == state["normalized_ref"]
            and assessed.decision == "PASS"
        )

    def make_preview(self, state: State) -> Update:
        # M02/M03 are fixture outputs. Verify the real M01 files before consuming them.
        manifest = Path(state["timings_ref"]).read_bytes()
        assert sha256(manifest).hexdigest() == state["timings_sha256"]
        for path, scene in zip(state["audio_refs"], json.loads(manifest)["scenes"], strict=True):
            assert sha256(Path(path).read_bytes()).hexdigest() == scene["audio_sha256"]
        return {
            "video_id": f"video-{self.run_id}",
            "video_version": 1,
            "preview_ref": str(self.preview),
            "preview_sha256": sha256(self.preview.read_bytes()).hexdigest(),
            "qc": True,
            "caption": "Synthetic pilot caption",
            "channel_id": "pilot-channel",
            "publish_at": self.due.isoformat(),
        }

    def store_preview(self, state: State) -> Update:
        content = Path(state["preview_ref"]).read_bytes()
        assert sha256(content).hexdigest() == state["preview_sha256"]
        self.drive_video[f"approved-{self.run_id}"] = content
        return {"drive_file_id": f"approved-{self.run_id}"}

    def card_key(self, state: State) -> dict[str, str | int]:
        return {"Video ID": state["video_id"], "Video Version": state["video_version"]}

    def store_card(self, state: State) -> Update:
        row = notion.NotionRecords().create(
            "Publications",
            self.card_key(state)
            | {
                "Title": "Synthetic pilot",
                "Run ID": self.run_id,
                "Drive File ID": state["drive_file_id"],
                "Video Hash": state["preview_sha256"],
                "Storyboard": ["60f9496d8bf24a0f9f6425efe064e9b1"],
                "Review Decision": "APPROVED",
                "Storage Status": "APPROVED",
                "Sync Status": "PENDING",
                "Publish Status": "READY_TO_SCHEDULE",
            },
        )
        return {"notion_id": row["url"]}

    def book(self, state: State) -> Update:
        due = datetime.fromisoformat(state["publish_at"])
        key = self.card_key(state)
        card = notion.NotionRecords()
        card.set_publish_info(key, {"Scheduled At": due})
        # Use the bytes from the fake Drive boundary for the actual Buffer hash check.
        path = self.folder / "approved-preview.mp4"
        path.write_bytes(self.drive_video[state["drive_file_id"]])
        post_id = buffer.BufferPublisher().schedule(
            path, state["preview_sha256"], state["caption"], state["channel_id"], due
        )
        card.set_status("Publications", key, "Publish Status", "SCHEDULED")
        return {"buffer_post_id": post_id}

    def check_post(self, state: State) -> Update:
        post = buffer.BufferPublisher().result(state["buffer_post_id"])
        return {
            "publication": "PENDING" if post.status == "SCHEDULED" else post.status,
            "permalink": post.url or "",
            "next_check_at": state["publish_at"],
        }

    def record_post(self, state: State) -> Update:
        card = notion.NotionRecords()
        key = self.card_key(state)
        # The graph state on the base has no actual publication timestamp.
        # This test-only node reads the existing post again when recording it.
        post = buffer.BufferPublisher().result(state["buffer_post_id"])
        assert post.status == "PUBLISHED"
        card.set_publish_info(
            key,
            {
                "Buffer Post ID": state["buffer_post_id"],
                "Instagram URL": state.get("permalink") or None,
                "Published At": post.published_at,
            },
        )
        card.set_status("Publications", key, "Publish Status", "PUBLISHED")
        card.set_status("Publications", key, "Sync Status", "SYNCED")
        return {}

    def flag_post(self, state: State) -> Update:
        self.needs_attention.append(state["publication"])
        notion.NotionRecords().set_status(
            "Publications", self.card_key(state), "Publish Status", state["publication"]
        )
        return {}

    def build(self, saver: BaseCheckpointSaver[Any]) -> runs.Graph:
        adoption = AdoptionNode(self.adoption_evidence)
        speech = VoiceNode(
            storyboards,
            self.boards.find_body,
            dict.fromkeys((*SPEAKERS, *MASTER), "pilot-voice"),
            OfflineSpeech(),
            lambda *args, **kwargs: True,
            self.can_produce,
            lambda state: {},
            self.folder / "voice",
        )

        def retain(state: State) -> Update:
            pytest.fail("Unverified external publication must never reach cleanup")

        return graph.build_graph(
            {
                "A01": lambda state: {
                    "intake": "NEW" if state["source_refs"] == [self.source_ref] else "SKIP"
                },
                "P01": self.refine.node,
                "P02": self.review.node,
                "P04": self.boards.node,
                "P05": replace(self.boards.node, speakers=MASTER),
                "E01": self.score,
                "M01": speech,
                "M02": lambda state: {"visual_refs": ["offline-visual"]},
                "M03": self.make_preview,
                "S01": self.store_preview,
                "S02": self.store_card,
                "B01": self.book,
                "V01": self.check_post,
                "F01": self.record_post,
                "X01": self.flag_post,
                "C01": retain,
            },
            judge=self.judge,
            can_override=lambda state, key: False,
            can_produce=self.can_produce,
            reevaluated=lambda state: {},
            check_adoption=adoption.check,
            save_adoption=adoption.save,
            checkpointer=saver,
        )

    def start(self) -> StateSnapshot:
        self.upload()
        first: Input = {
            "run_id": self.run_id,
            "dedup_key": self.run_id,
            "config_rev": "pilot",
            "topic_id": self.run_id,
            "source_refs": [self.source_ref],
        }
        return runs.start(first, self.build, self)

    def resume(self) -> StateSnapshot:
        return runs.proceed(self.run_id, self.build, self)

    def answer(self, pending: StateSnapshot, decision: str, **values: object) -> StateSnapshot:
        request = pending.interrupts[0].value
        reply = {
            "request_id": request["request_id"],
            "reviewer_id": self.reviewer_id,
            "role": "ADMIN",
            "decision": decision,
            **values,
        }
        return runs.answer(self.run_id, reply, self.build, self)

    def clean_records(self) -> None:
        with open_run(self.run_id) as saver:
            saver.delete_thread(self.run_id)
        with connect() as conn:
            for table in ("review_records", "videos"):
                conn.execute(f"delete from {table} where run_id = %s", (self.run_id,))
            for table in ("evaluations", "evaluation_requests", "versions", "candidates"):
                conn.execute(
                    f"delete from storyboard_{table} where candidate_id like %s",
                    (f"{self.run_id}-%",),
                )
            for table in (
                "execution_events",
                "til_adoptions",
                "til_evaluations",
                "external_resources",
            ):
                conn.execute(f"delete from {table} where run_id = %s", (self.run_id,))
            for table in ("document_version_requests", "document_versions"):
                conn.execute(
                    f"delete from {table} where document_id in"
                    " (select document_id from document_registry where topic_id = %s)",
                    (self.run_id,),
                )
            conn.execute("delete from document_registry where topic_id = %s", (self.run_id,))
            conn.execute("delete from workflow_runs where run_id = %s", (self.run_id,))
            conn.execute("delete from uploaded_files where upload_id = %s", (self.run_id,))
            conn.execute(
                "delete from users where user_id = any(%s)",
                ([self.uploader_id, self.reviewer_id],),
            )

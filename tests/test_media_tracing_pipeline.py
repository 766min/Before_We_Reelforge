"""The production graph gives each media adapter a separate storyboard scope."""

from collections.abc import Callable
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest
from test_production_pipeline import Outside, _build, _services  # type: ignore[import-not-found]
from test_production_pipeline import parts as parts

from adapters.elevenlabs import ElevenLabs
from adapters.media_tracing import MediaTraceApproval
from adapters.video import MediaObserver
from reelforge import pipeline
from reelforge.state import State
from reelforge.til_pipeline import TilNodes
from reelforge.video_node import RenderNode, TimelineNode
from reelforge.voice_node import VoiceNode


@pytest.mark.parametrize("enabled", [True, False])
def test_production_assembles_run_scoped_media_observers(
    enabled: bool,
    parts: tuple[TilNodes, Outside, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TTS_API_KEY", "fake")
    monkeypatch.setenv("TTS_MODEL_ID", "fake-model")
    events: list[tuple[str, int, str]] = []
    existing: list[str] = []
    speech = ElevenLabs(media_observer=lambda step, *_: existing.append(step))
    nodes: dict[str, Callable[[State], Any]] = {}
    monkeypatch.setattr(pipeline, "_build", lambda *args, **_: nodes.update(args[3]))
    approval = MediaTraceApproval(
        project="fake",
        base_url="http://127.0.0.1:1",
        public_key="fake",
        approved_environments=frozenset(),
        check=lambda _: (),
    )
    trace_id = uuid4()

    def make_observer(
        policy: MediaTraceApproval, *, target_id: str, version: int, trace_id: Callable[[], Any]
    ) -> MediaObserver:
        assert policy is approval
        assert trace_id() == run_id
        return lambda step, *_: events.append((target_id, version, step))

    def speak(node: VoiceNode, _: State) -> dict[str, Any]:
        adapter = cast(ElevenLabs, node.speech)
        assert adapter._media_observer is not None
        adapter._media_observer("voice-tts-post", "ok", 15)
        if node.media_observer:
            node.media_observer("voice-reuse", "ok", None)
        return {}

    def timeline(node: TimelineNode, _: State) -> dict[str, Any]:
        if node.media_observer:
            node.media_observer("timeline", "none", 30)
        return {}

    def render(node: RenderNode, _: State) -> dict[str, Any]:
        if node.media_observer:
            node.media_observer("remotion", "none", 40)
        return {}

    monkeypatch.setattr(pipeline, "media_observer", make_observer)
    monkeypatch.setattr(VoiceNode, "__call__", speak)
    monkeypatch.setattr(TimelineNode, "__call__", timeline)
    monkeypatch.setattr(RenderNode, "__call__", render)
    run_id = trace_id
    _build(
        *parts,
        services=_services(parts[1], speech=speech),
        media_trace_approval=approval if enabled else None,
        media_trace_id=lambda: trace_id,
    )
    for stage, target, version in (
        ("M01", "first", 1),
        ("M02", "first", 1),
        ("M03", "first", 1),
        ("M01", "second", 2),
        ("M03", "second", 2),
    ):
        nodes[stage](
            cast(
                State,
                {
                    "selected_id": "chosen",
                    "results": {"chosen": {"candidate_id": target, "revision": version}},
                },
            )
        )
    assert existing == ["voice-tts-post"] * 2
    assert events == (
        [
            ("first", 1, "voice-tts-post"),
            ("first", 1, "voice-reuse"),
            ("first", 1, "timeline"),
            ("first", 1, "remotion"),
            ("second", 2, "voice-tts-post"),
            ("second", 2, "voice-reuse"),
            ("second", 2, "remotion"),
        ]
        if enabled
        else []
    )

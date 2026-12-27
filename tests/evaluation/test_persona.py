import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]

from reelforge.evaluation import (
    EvaluationEvent,
    EvaluationFindings,
    Evidence,
    Finding,
    FindingLocation,
    ImprovementRequest,
    StoryboardIdentity,
    TilIdentity,
    persona,
    til,
    workflow,
)
from reelforge.evaluation.persona import IndependentInput, Observation, PersonaEvent, evaluate
from reelforge.evaluation.revision import RequestCheck, RevisionReview
from storyboard import pilot

V2 = Path(__file__).resolve().parents[2] / "evals/v2"
FULL = (("facts", 35), ("flow", 25), ("visual", 20), ("persona", 10), ("common", 10))
GATES = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")


def example(
    suite: str = "pilot", line: int = 1, *, previous: bool = False
) -> tuple[StoryboardIdentity, pilot.PilotInput, dict[str, Any]]:
    rows = (V2 / f"storyboard/{suite}-input.jsonl").read_text(encoding="utf-8").splitlines()
    row = json.loads(rows[line - 1])
    c = row["context"]
    b = row["revision"]["previous_storyboard"] if previous else row["candidate"]
    source = pilot.PilotInput.model_validate(
        dict(
            topic=c["question"],
            answer=c.get("answer", "hidden answer"),
            visual_requirement=c["visual_requirement"],
            channel=c["channel"],
            persona=dict(speaker_id=b["speaker_id"], guide=c["profile"]),
            sources=[dict(ref=k, text=v) for k, v in c["sources"].items()],
        )
    )
    for scene in b["scenes"]:
        scene["evidence_refs"] = scene.pop("refs")
        scene.pop("id")
    board = pilot.Storyboard.model_validate(
        dict(
            status="OK",
            hook_type="question",
            title=b["title"],
            caption=b["caption"],
            scenes=b["scenes"],
        )
    )
    saved = pilot.to_saved(
        board,
        candidate_id=b["candidate_id"],
        version=b["version"],
        speaker_id=b["speaker_id"],
        persona_version=b["persona_version"],
    )
    target = StoryboardIdentity(
        "run",
        b["candidate_id"],
        b["version"],
        source.sources[0].ref.split("#")[0],
        b["persona_version"],
        saved["template_version"],
        "v2",
        "p1",
    )
    return target, source, saved


@pytest.mark.parametrize("suite", ["pilot", "practice"])
def test_only_current_render_and_context(suite: str) -> None:
    target, source, saved = example(suite)
    packet = IndependentInput(target, source, saved, author="writer")
    payload = packet.payload()
    assert payload["storyboard"] == saved
    assert payload["context"] == source.model_dump(exclude={"answer", "comment", "revision"})
    source.sources.clear()
    payload["storyboard"]["scenes"].clear()
    assert packet.payload()["storyboard"] == saved
    assert packet.payload()["context"]["sources"]


@pytest.mark.parametrize("line", [1, 8, 9])
def test_semantic_reversal_is_an_observation(line: int) -> None:
    target, source, saved = example(line=line)
    packet = IndependentInput(target, source, saved, author="writer")
    report = EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ())
    result = evaluate(
        packet,
        report,
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=line != 1,
    )
    assert result.score.decision == ("PASS" if line == 1 else "EXCLUDE")
    assert result.report == report
    assert result.content_sha256 == saved["content_sha256"]


def test_unknown_reference_and_invalid_highlight() -> None:
    with pytest.raises(ValueError, match="reference"):
        IndependentInput(*example(line=16), author="writer")
    target, source, saved = example()
    saved["scenes"][1]["visual"]["highlight_steps"] = [99]
    with pytest.raises(ValueError, match="highlight_steps"):
        IndependentInput(target, source, saved, author="writer")


@pytest.mark.parametrize(
    "key",
    [
        "title",
        "version",
        "candidate_id",
        "persona_version",
        "speaker_id",
        "template_version",
        "content_sha256",
    ],
)
def test_wrong_snapshot(key: str) -> None:
    target, source, saved = example()
    saved[key] = 2 if key == "version" else "changed"
    if key not in {"title", "content_sha256"}:
        saved["content_sha256"] = pilot._content_sha256(saved)
    with pytest.raises(ValueError):
        IndependentInput(target, source, saved, author="writer")


def test_limits() -> None:
    rows = yaml.safe_load((V2 / "workflow/boundaries.yaml").read_text(encoding="utf-8"))
    for row in rows:
        assert bool(pilot.length_warnings(row["narration_by_scene"])) == (
            row["expected"]["action"] == "WARN"
        ), row["id"]


def test_revision_is_private_and_report_must_match() -> None:
    from dataclasses import replace

    target, source, saved = example()
    source.revision = pilot.Revision(
        candidate_id=target.candidate_id,
        previous_version=1,
        previous_storyboard=saved,
        feedback=[pilot.Feedback(location="title", detail="private", evidence_refs=[])],
    )
    next_board = {**saved, "version": 2}
    next_board["content_sha256"] = pilot._content_sha256(next_board)
    packet = IndependentInput(replace(target, version=2), source, next_board, author="writer")
    assert "private" not in json.dumps(packet.payload())
    with pytest.raises(ValueError, match="target"):
        evaluate(
            packet,
            EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ()),
            FULL,
            GATES,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


@pytest.mark.parametrize("size", [20, 21])
def test_short_board_and_subtitles_only_warn(size: int) -> None:
    target, source, saved = example()
    saved["scenes"] = saved["scenes"][:1]
    saved["scenes"][0]["subtitle"] = "가 " * size
    saved["content_sha256"] = pilot._content_sha256(saved)
    packet = IndependentInput(target, source, saved, author="writer")
    result = evaluate(
        packet,
        EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ()),
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    )
    assert result.score.decision == "PASS"
    assert any("subtitle" in w for w in result.warnings) == (size > 20)
    assert any("200" in w for w in result.warnings)
    assert any("장면" in w for w in result.warnings)


@pytest.mark.parametrize(
    "field,text_changed",
    [("visual.right", False), ("visual.missing", False), ("visual.right", True)],
)
def test_result_evidence_and_location(field: str, text_changed: bool) -> None:
    from reelforge.evaluation import Evidence, Finding, FindingLocation

    target, source, saved = example(line=8)
    ref = source.sources[3]
    evidence = Evidence(target, ref.ref, "wrong" if text_changed else ref.text)
    finding = Finding(
        "F1",
        FindingLocation(field, "s4"),
        "conflict",
        "high",
        "wrong outcome",
        "show retained files",
        (ref.ref,),
    )
    packet = IndependentInput(target, source, saved, author="writer")
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (evidence,), (finding,)
    )
    if text_changed or field.endswith("missing"):
        with pytest.raises(ValueError, match="evidence|location"):
            evaluate(
                packet,
                report,
                FULL,
                GATES,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=True,
            )
    else:
        assert (
            evaluate(
                packet,
                report,
                FULL,
                GATES,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=True,
            ).report
            == report
        )


def test_whole_board_location() -> None:
    from reelforge.evaluation import Finding, FindingLocation

    target, source, saved = example()
    packet = IndependentInput(target, source, saved, author="writer")
    event = PersonaEvent(target, "e", "judge", packet.request)
    issue = Finding("F", FindingLocation("$"), "flow", "low", "two topics", "choose one", (), False)
    report = EvaluationFindings(event, (), (issue,))
    assert (
        evaluate(
            packet,
            report,
            FULL,
            GATES,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        ).report
        == report
    )


def test_duplicate_gate_list_is_not_a_mapping() -> None:
    target, source, saved = example()
    packet = IndependentInput(target, source, saved, author="writer")
    report = EvaluationFindings(PersonaEvent(target, "e", "judge", packet.request), ())
    with pytest.raises(ValueError):
        evaluate(
            packet,
            report,
            FULL,
            [("Q1", "NO"), *GATES.items()],  # type: ignore[arg-type]
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


def test_cannot_replay_pass_on_different_valid_board() -> None:
    target, source, saved = example()
    original = IndependentInput(target, source, saved, author="writer")
    report = EvaluationFindings(PersonaEvent(original.target, "e", "judge", original.request), ())
    saved["title"] = "Different title"
    saved["content_sha256"] = pilot._content_sha256(saved)
    other = IndependentInput(target, source, saved, author="writer", request_id=original.request_id)
    with pytest.raises(ValueError):
        evaluate(
            other,
            report,
            FULL,
            GATES,
            expected=other.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


def test_unregistered_short_reference() -> None:
    from reelforge.evaluation import Evidence

    target, source, saved = example()
    packet = IndependentInput(target, source, saved, author="writer")
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (Evidence(target, "E01", "fake"),)
    )
    with pytest.raises(ValueError):
        evaluate(
            packet,
            report,
            FULL,
            GATES,
            expected=packet.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


@pytest.mark.parametrize(
    "change", ["source", "guide", "visual", "aliases", "request_id", "ledger", "content", "unbound"]
)
def test_input_and_recorded_request_must_both_match(change: str) -> None:
    target, source, saved = example()
    first = IndependentInput(target, source, saved, author="writer")
    from dataclasses import replace

    if change == "source":
        source.sources[0].text = "Different text"
    elif change == "guide":
        source.persona.guide = "Other persona"
    elif change == "visual":
        source.visual_requirement = "Other requirement"
    next_input = IndependentInput(
        target,
        source,
        saved,
        author="writer",
        request_id="another" if change == "request_id" else first.request_id,
        aliases=(("E01", source.sources[0].ref),) if change == "aliases" else (),
    )
    event: EvaluationEvent = PersonaEvent(target, "e", "judge", first.request)
    expected = next_input.request
    if change == "ledger":
        expected = replace(expected, input_sha256="0" * 64)
    elif change == "content":
        expected = replace(expected, content_sha256="0" * 64)
    elif change == "unbound":
        event = EvaluationEvent(target, "e", "judge")
    with pytest.raises(ValueError, match="request"):
        evaluate(
            next_input,
            EvaluationFindings(event, ()),
            FULL,
            GATES,
            expected=expected,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )


@pytest.mark.parametrize(
    "case", ["alias", "unknown", "wrong", "duplicate", "observation", "fake", "spoof"]
)
def test_source_aliases_and_observations(case: str) -> None:
    from reelforge.evaluation import Evidence, Finding, FindingLocation

    target, source, saved = example()
    ref = source.sources[0]
    aliases = (("E01", ref.ref),)
    if case in ("unknown", "duplicate"):
        with pytest.raises(ValueError, match="alias"):
            IndependentInput(
                target,
                source,
                saved,
                author="writer",
                aliases=aliases * 2 if case == "duplicate" else (("E01", "volume@1#999"),),
            )
        return
    packet = IndependentInput(target, source, saved, author="writer", aliases=aliases)
    item = Evidence(target, "E01", ref.text if case != "wrong" else source.sources[1].text)
    if case in ("observation", "fake", "spoof"):
        kind = Evidence if case == "spoof" else Observation
        item = kind(
            target, "board:s1.screen", "fake" if case == "fake" else saved["scenes"][0]["screen"]
        )
    finding = Finding(
        "f", FindingLocation("screen", "s1"), "flow", "low", "detail", "fix", (item.ref,)
    )
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (item,), (finding,)
    )
    if case in ("wrong", "fake", "spoof"):
        with pytest.raises(ValueError):
            evaluate(
                packet,
                report,
                FULL,
                GATES,
                expected=packet.request,
                evidence_points=10,
                fabricated_experience=False,
                fact_reversal=False,
            )
        return
    result = evaluate(
        packet,
        report,
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    )
    canonical = ref.ref if case == "alias" else "board:s1.screen"
    assert result.report.findings[0].evidence_refs == (canonical,)
    assert result.report.evidence[0].ref == canonical
    assert isinstance(result.report.evidence[0], Observation) == (case == "observation")


def _assess(packet: IndependentInput, report: EvaluationFindings) -> EvaluationFindings:
    return evaluate(
        packet,
        report,
        FULL,
        GATES,
        expected=packet.request,
        evidence_points=10,
        fabricated_experience=False,
        fact_reversal=False,
    ).report


@pytest.mark.parametrize("index", [1, 3])
def test_flow_step_observation_and_feedback(index: int) -> None:
    from reelforge.evaluation import Finding, FindingLocation

    target, source, saved = example()
    packet = IndependentInput(target, source, saved, author="writer")
    field = f"visual.steps.{index}"
    text = saved["scenes"][1]["visual"]["steps"][index - 1]
    item = Observation(target, f"board:s2.{field}", text)
    finding = Finding(
        "f", FindingLocation(field, "s2"), "flow", "low", "detail", "fix", (item.ref,)
    )
    report = EvaluationFindings(
        PersonaEvent(target, "e", "judge", packet.request), (item,), (finding,)
    )
    assert _assess(packet, report) == report
    assert pilot.has_place(saved, f"s2.{field}")


def test_self_evaluation_is_rejected_before_scoring() -> None:
    target, source, saved = example()
    packet = IndependentInput(target, source, saved, author="master")
    event = PersonaEvent(target, "e", "master", packet.request)
    with pytest.raises(ValueError, match="author"):
        _assess(packet, EvaluationFindings(event, ()))


@pytest.mark.parametrize("reverse", [False, True])
def test_merge_verified_alias_and_canonical_reference(reverse: bool) -> None:
    from reelforge.evaluation import Evidence, Finding, FindingLocation

    target, source, saved = example()
    ref = source.sources[3]
    packet = IndependentInput(target, source, saved, author="writer", aliases=(("E01", ref.ref),))
    refs = (ref.ref, "E01") if reverse else ("E01", ref.ref)
    items = tuple(Evidence(target, key, ref.text) for key in refs)
    finding = Finding("f", FindingLocation("title"), "flow", "low", "detail", "fix", refs)
    event = PersonaEvent(target, "e", "judge", packet.request)
    result = _assess(packet, EvaluationFindings(event, items, (finding,)))
    assert result.evidence == (Evidence(target, ref.ref, ref.text),)
    assert result.findings[0].evidence_refs == (ref.ref,)
    with pytest.raises(ValueError, match="evidence"):
        _assess(packet, EvaluationFindings(event, (items[0], Evidence(target, refs[1], "wrong"))))


@pytest.mark.parametrize(
    "suffix",
    ["0", "01", "-1", "4", "１", "1.text", "9" * 5000],
    ids=["zero", "padding", "negative", "past", "unicode", "nested", "oversize"],
)
def test_invalid_step_location(suffix: str) -> None:
    target, source, saved = example()
    packet = IndependentInput(target, source, saved, author="writer")
    path = f"s2.visual.steps.{suffix}"
    assert not pilot.has_place(saved, path)
    assert not pilot.has_place(saved, "s2.evidence_refs.1")
    assert not pilot.has_place(saved, "s2.visual.highlight_steps.1")
    event = PersonaEvent(target, "e", "judge", packet.request)
    item = Observation(target, "board:" + path, "text")
    with pytest.raises(ValueError, match="location"):
        _assess(packet, EvaluationFindings(event, (item,)))


def test_author_is_bound_but_private_and_independent_of_speaker() -> None:
    target, source, saved = example()
    with pytest.raises(ValueError, match="author"):
        IndependentInput(target, source, saved, author=" ")
    packet = IndependentInput(target, source, saved, author="private-writer")
    assert "private-writer" not in json.dumps(packet.payload())
    event = PersonaEvent(target, "e", saved["speaker_id"], packet.request)
    report = EvaluationFindings(event, ())
    assert _assess(packet, report) == report
    changed = IndependentInput(target, source, saved, author="other", request_id=packet.request_id)
    with pytest.raises(ValueError, match="request"):
        _assess(changed, report)
    wrong = Observation(target, "board:s2.visual.steps.1", "wrong")
    with pytest.raises(ValueError, match="text"):
        _assess(packet, EvaluationFindings(event, (wrong,)))


def test_storyboard_current_then_revision() -> None:
    observations = [
        (10, False, True, True, False),
        (5, False, False, True, False),
        (0, True, True, False, True),
        (0, True, True, False, True),
        (5, False, True, False, True),
    ]

    def keys(suite: str) -> list[dict[str, Any]]:
        return list(
            yaml.safe_load((V2 / f"storyboard/{suite}-key.yaml").read_text(encoding="utf-8"))
        )

    rows = (V2 / "storyboard/revision-input.jsonl").read_text(encoding="utf-8").splitlines()
    for line, (raw, key, delta, obs) in enumerate(
        zip(rows, keys("current"), keys("revision"), observations, strict=True), 1
    ):
        points, reversal, fixed, preserved, error = obs
        target, source, saved = example("current", line)
        assessed = assess_http_source(source)
        assert assessed.markdown == json.loads(raw)["context"]["answer"]
        restricted = assess_http_source(
            source.model_copy(update={"answer": "[FAKE_ONLY] " + source.answer})
        )
        assert (restricted.decision, restricted.release) == ("READY", "BLOCK")
        assert assessed.decision == "READY" and assessed.release == "CLEAR"
        assert assessed.record.event.target == TilIdentity(
            target.run_id, target.til_version, target.rubric_version
        )
        packet = IndependentInput(target, source, saved, author="writer")
        assert packet.payload()["storyboard"] == example("revision", line)[2]
        assert "revision" not in packet.payload()["context"]
        current = EvaluationFindings(
            PersonaEvent(packet.target, "now", "judge", packet.request), ()
        )
        b = evaluate(
            packet,
            current,
            (("facts", 25 + points), *FULL[1:]),
            GATES | {"evidence": "NO" if points == 5 else "YES"},
            expected=packet.request,
            evidence_points=points,
            fabricated_experience=False,
            fact_reversal=reversal,
        )
        prev = IndependentInput(*example("revision", line, previous=True), author="writer")
        edit = json.loads(raw)["revision"]["feedback"][0]["detail"]
        finding = Finding(
            "f", FindingLocation("narration", "s4"), "gap", "major", "missing", edit, (), False
        )
        report = EvaluationFindings(
            PersonaEvent(prev.target, "old", "judge", prev.request),
            (),
            (finding,),
            (ImprovementRequest("r", "f", edit, True),),
        )
        a = evaluate(
            prev,
            report,
            FULL,
            GATES | {"evidence": "NO"},
            expected=prev.request,
            evidence_points=10,
            fabricated_experience=False,
            fact_reversal=False,
        )
        check = RevisionReview(
            a.report.event, b.report.event, (RequestCheck("r", fixed),), preserved, error
        )
        assert key["id"] == delta["id"] and key["line"] == delta["line"] == line
        assert (check.decide(a, b) == "ACCEPT") == delta["can_accept_if_passed"]
        assert b.score.decision == key["expected"]["result"]
        assert b.evidence_points == key["expected"]["evidence_points"]
        assert (fixed, preserved, error) == (delta["fixed"], delta["preserved"], delta["new_error"])
        rebuilt = IndependentInput(
            target, source, saved, author="writer", request_id=packet.request_id
        )
        assert_revision_handoff(
            assessed, prev, packet.request, rebuilt, a, b, check, delta["can_accept_if_passed"]
        )

        if key["id"] == "REV01":
            assert b.score.decision == "PASS" and check.decide(a, b) == "ACCEPT"
            assert_revision_handoff(
                restricted, prev, packet.request, rebuilt, a, b, check, eligible=False
            )


def assess_http_source(source: pilot.PilotInput) -> til.Assessment:
    target = TilIdentity("run", "http@1", "v2")
    evidence = tuple(Evidence(target, item.ref, item.text) for item in source.sources)
    assessment = til.Assessment(
        EvaluationFindings(EvaluationEvent(target, "til-1", "judge"), evidence),
        source.answer,
        source.topic,
        "Only the email field changed in this fixture.",
        (
            til.Claim(
                "Adding email changed 400 to 201",
                "EXECUTION",
                "SUPPORTED",
                ("http@1#2", "http@1#3"),
            ),
        ),
        answers_one_question=True,
        sharing_allowed=True,
    )
    result = til.evaluate(target, assessment, duplicate=False)
    assert isinstance(result, til.Assessment)
    return result


def assert_revision_handoff(
    assessed: til.Assessment,
    previous: IndependentInput,
    issued: persona.Request,
    current: IndependentInput,
    old: persona.Result,
    latest: persona.Result,
    review: RevisionReview,
    eligible: bool,
) -> None:
    history: tuple[workflow.Event, ...] = (
        workflow.Attempt(old.score, event=old.report.event),
        "edit",
        "error",
        "retry",
    )
    assert workflow.decide(history[:-1] + ("edit",), master=False).action == "BLOCK"
    comparison = review.decide(old, latest)
    attempt = workflow.Attempt(latest.score, comparison, latest.report.event)
    outcome = workflow.decide((*history, attempt), master=False)
    assert (outcome.valid, outcome.edits) == (2, 1)
    assert isinstance(latest.report.event, PersonaEvent)
    ctx = workflow.Context(
        target=current.target,
        state="selected",
        author=current.author,
        selected_id=latest.report.event.evaluation_id,
        saved=issued,
        current=current.request,
        sharing="ALLOWED",
        til_release=assessed.release,
        board_release="CLEAR",
        master=False,
        history=history,
        revision_required=True,
        waiting_reason=None,
        revision_basis=old.report.event,
    )
    message = workflow.record(latest)
    blocked = {"action": "BLOCK", "auto_publish": False}
    assert workflow.handoff(message, latest, ctx, revision=(old, review)) == {
        "action": "PRODUCE" if eligible else "BLOCK",
        "auto_publish": False,
    }
    if eligible:
        assert workflow.handoff(message, latest, ctx) == blocked
        assert (
            workflow.handoff(workflow.record(old), latest, ctx, revision=(old, review)) == blocked
        )
        stale = replace(ctx, current=previous.request)
        assert workflow.handoff(message, latest, stale, revision=(old, review)) == blocked
        reissued = replace(issued, request_id="new-request-for-same-version")
        pending = replace(ctx, saved=reissued, current=reissued)
        assert workflow.handoff(message, latest, pending, revision=(old, review)) == blocked
        regression = replace(review, preserved=False, new_error=True)
        assert workflow.handoff(message, latest, ctx, revision=(old, regression)) == blocked
        assert latest.score.decision == "PASS"

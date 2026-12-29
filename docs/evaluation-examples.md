# Evaluation examples

[작업별 문서 찾기](../docs.md) · [평가 기준 v2](../evals/README.md)

[Original comparison](#comparing-originals-with-the-first-til) · [Offline checks](#offline-evaluation-contracts) · [Independent evaluation](#independent-persona-evaluation) · [Production checks](#evaluation-records-and-production-checks) · [Comparing revisions](#reviewing-a-revision-after-independent-evaluation) · [TIL assessment](#assessing-a-til-before-and-after-editing)

Run the examples from the repository root. The examples cover evaluation and production handoff. Publishing requires separate human approval.

## 평가 기준 v2

TIL 원문과 정제본을 대조한 뒤 콘티를 평가합니다. 일반 후보는 한 번 수정할 수 있습니다. 통과작이 없으면 마스터가 검증된 TIL에서 새로 작성하고 최초 평가 포함 최대 세 번 평가받습니다. 제작 전 검사와 사람의 최종 영상 승인을 구분합니다.

### Comparing originals with the first TIL

Run the [synthetic comparison cases](../tests/test_original_comparison.py) with
`uv run --locked pytest -q tests/test_original_comparison.py`. The fixture uses
two originals. `lesson/S01@r1` is file 1 of `upload` and contains `The probe returned 200.`
`lesson/S02@r1` is file 2 and contains `Only on port 80.` Both refs have location
`lab`. The passing first TIL is `TIL-LAB-001@1`, Drive fixture `file`, with those
exact lines joined by one newline. The fixture computes SHA-256 from the UTF-8
bytes of each body. Its checked destination is service `fake`, project `lab`.

Pass the authoritative upload manifest, matching UTF-8 bodies and the lowest `STORED` version of the
file to [compare_originals](../src/reelforge/original_comparison.py) in an
`InputSet`. Call `compare_originals(data, read_sharing, preflight, judge)`.
For each request, preflight must inspect the actual bytes and issue one
`ComparisonCheck` per source followed by the TIL. Each check binds the request
ID and exact file (including SHA-256) to its purpose, service and project.
In the fixture, each original uses `REFINE_TIL`, its `SourceRef`, and allowed
fields `originals`, `comparison_id`, and `rule_version`. The first TIL uses
`EVALUATE_TIL`, its `target_id` and `version`, and allowed fields `first`,
`comparison_id`, and `rule_version`. Each check also carries the corresponding
file record and requires `sharing_ok`, `fields_ok`, and `redaction_ok` to be true.
Use a timezone-aware timestamp with full precision from the same clock during
preflight. Never reissue cached decisions with a new ID or timestamp.

The trusted caller must read the current permission for each exact file via
`read_sharing` immediately before judging. A missing or revoked permission
blocks the call. Local checks cannot detect fabricated decisions or a change
after the final read. The adapter must send only the inspected fields to the
checked destination. Confirm that the combined purposes are authorized before
connecting a real provider.

#### Run comparison and adoption offline

The judge receives `Request(comparison_id, rule_version, originals, first)`.
For the passing case, `originals` holds the two original bodies in order and
`first` holds the two-line TIL. The fake judge echoes the request ID and rule
`original-v1` in a `Verdict` with `finding="preserved"`, `source_lines=(1, 1)`,
and `first_line=1`. Line numbers must point to nonblank lines. Each original
needs one in request order. For an omission, the TIL citation points to a line
that exists in the TIL.

The example reloads the full proof from a JSON row and uses in-memory adoption
history and storage. The adoption cases supply a `READY`, `CLEAR` assessment
and allowed sources.

```bash
PYTHONPATH=tests uv run --locked python - <<'PY'
import json
from contextlib import nullcontext
from dataclasses import replace
from unittest.mock import Mock, patch

from test_adoption_node import assess, normal
from test_original_comparison import (
    CONDITION, FACT, GOOD, INVENTED, approve, fake, sample, shared_now,
)

from adapters import adoptions
from reelforge import adoption_node as node
from reelforge.original_comparison import Result, compare_originals

with (
    patch.object(node, "_db", side_effect=lambda: nullcontext(None)),
    patch.object(adoptions, "history", return_value=[]),
    patch.object(adoptions, "save", side_effect=lambda conn, record: record) as save,
):
    for label, body, finding, passed, branch in (
        ("preserved", GOOD, "preserved", True, "ADOPTED"),
        ("condition omitted", FACT, "omission", False, "ASK"),
        ("fact omitted", CONDITION, "omission", False, "ASK"),
        ("invented port", INVENTED, "error", False, "ASK"),
        ("judge unsure", "?", "unknown", None, "ASK"),
        ("judge timeout", GOOD, None, None, "ASK"),
    ):
        data = sample(body)
        judge = Mock(side_effect=fake if finding else TimeoutError)
        result = compare_originals(data, shared_now, approve, judge)
        judge.assert_called_once()
        request = judge.call_args.args[0]
        assert (request.rule_version, request.originals, request.first) == (
            "original-v1", (FACT, CONDITION), body,
        )
        ref = data.first
        comparison = None
        if result is not None:
            assert result.verdict.finding == finding
            assert result.refs == tuple(original.ref for original in data.originals)
            stored = json.loads(json.dumps(result.to_row()))
            restored = Result.from_row(stored)
            assert restored == result
            comparison = restored.comparison
            assert (comparison.comparison_id, comparison.comparison_passed) == (
                request.comparison_id, passed,
            )
        assert (comparison is None) == (finding is None)
        evidence = replace(
            normal(ref.document_id), assessment=assess(ref.key), current=ref, first=ref,
            evaluated_sha256=ref.sha256, written_refs=(ref.key,), comparison=comparison,
            sources=tuple(
                node.SharedSource(source=original.source, sharing="ALLOWED")
                for original in data.originals
            ),
        )
        run_id = "run-1"
        state = {"run_id": run_id, "normalized_ref": ref.key}
        adopter = node.AdoptionNode(lambda run, current: evidence)
        check = adopter.check(state)
        assert check["result"] == branch
        print(label, finding, passed, branch, check["reason"])

        if branch == "ADOPTED":
            assert comparison is not None
            adopter.save({
                **state, "approval": None, "evaluation_id": check["evaluation_id"],
                "sha256": check["sha256"], "basis_sha256": check["basis_sha256"],
                "basis": check["basis"],
            })
            saved = save.call_args.args[1]
            assert (saved.actor, saved.decision) == ("SYSTEM", "APPROVED")
            assert saved.comparison_id == comparison.comparison_id
            # Simulate readback of proof for a different version with the same hash.
            wrong = comparison.model_copy(update={"version": ref.version + 1})
            evidence = replace(evidence, comparison=wrong)
            blocked = adopter.check(state)
            assert blocked["result"] == "BLOCK"
            print("wrong version", blocked["result"], blocked["reason"])

judge = Mock(side_effect=fake)
data = sample()
for permission in (False, None):
    unchecked = data.originals[1].source
    sharing = Mock(side_effect=lambda file: permission if file == unchecked else True)
    assert compare_originals(data, sharing, approve, judge) is None
    sharing.assert_any_call(unchecked)
    judge.assert_not_called()
    print("current sharing", permission, "judge calls", judge.call_count)
PY
```

The focused suite also verifies missing and stale checks with zero judge calls,
rejects a verdict from another request, and compares actual v2 and v3 fixture
results with identical body hashes. v2 can be the first `STORED` version while
v1 is still `RESERVED`. The v3 result cannot stand in for v2.

#### Store and read back the full comparison proof

`Result.to_row()` and `Result.from_row()` serialize and validate the evidence
values of an `original-v1` result as a JSON object. These eleven fields match
the evidence columns proposed in [PR #273](https://github.com/766min/Before_We_Reelforge/pull/273)
at `a39ecba`. The SQL row also has `run_id`, `evaluator`, and `created_at` for
storage provenance. To restore a `Result` from those columns, pass just the
eleven evidence fields below, including `comparison_passed` when it is `null`.

| Fields | Row values |
| --- | --- |
| `comparison_id`, `rule_version` | Strings. The request ID and `original-v1` bind `OriginalComparison` and `Verdict`. |
| `document_id`, `version`, `sha256` | Document ID, positive version, and 64-character lowercase hex SHA-256 of the lowest `STORED` TIL. The version can be greater than 1. |
| `sources` | Ordered array of objects with `upload_id`, `file_number`, and `sha256` for each original. An upload/file pair occurs once. |
| `source_refs`, `source_lines` | Ordered arrays with one `SourceRef` (`source_namespace`, `source_id`, `revision`, `location`) and one positive line number per original, aligned with `sources`. Preserve the request order when saving the three arrays. |
| `first_line`, `finding`, `comparison_passed` | Positive line number in the first TIL, verdict string, and the corresponding boolean or `null`. |

The row carries references and line numbers. Request bodies and prompt text
stay outside it. Restore checks that the input is an object, the finding and
flag agree, and the three arrays have matching lengths and unique source
identities. Comparison validates that the cited lines exist and are nonblank.
The adapter needs the upload ledger to verify each ref against its file row.

When the other checks pass, `preserved` maps to `True` and can support automatic
adoption. `omission` and `error` map to `False`. An `unknown` verdict keeps the
comparison ID and rule version but sets `comparison_passed` to `None`. A missing
comparison (for example, after a timeout) has no ID or rule version. Both lead
to `ASK` when the other checks pass. A mismatched version, hash, or original set
in a returned comparison leads to `BLOCK`. Forbidden sharing also blocks
adoption, even with an administrator response.

[The reader](../src/reelforge/adoption_evidence.py) resolves the whole source
set and lowest `STORED` TIL and checks the stored bytes. With comparison
enabled, [P02](../src/reelforge/pipeline.py) runs the judge only when there is
no matching result. The [adapter](../src/adapters/original_comparisons.py)
stores the proof in `0019_original_comparisons.sql` and reads it by comparison
ID or by first TIL and source set. ADOPT uses the latest matching
`OriginalComparison`. A missing row returns `None`. A malformed proof raises
`ValueError` from `Result.from_row()` and a malformed DB record raises
`FatalError` in the adapter.

The existing [`TilAdoption` record](../src/adapters/migrations/0005_til_adoptions.sql)
stores the comparison ID, rule version, and pass flag alongside the current
TIL's document ID, version, hash, and evaluation ID. On resume, resolve the
first TIL and current source set independently and compare the loaded proof
with the decision using `TilAdoption.matches` and ADOPT's basis check. Added,
removed, or changed originals and a different first TIL invalidate the previous
proof. A later TIL needs a passing revision comparison and a latest `CLEAR` evaluation
for each earlier stored version. Mandatory gates also apply after administrator
approval. After automatic adoption, a changed basis or evaluation requires
administrator confirmation if those gates pass.

[`OriginalJudge`](../src/reelforge/original_judge.py) from [PR #264](https://github.com/766min/Before_We_Reelforge/pull/264)
can run the comparison, returning `None` when the first and current versions
refer to different originals or the first TIL's latest evaluation fails the
sharing check. Its prompt treats input as data, asks for every source to be
considered, and uses the full file's line numbering for the first TIL body
after removing the header. One citation per source records the judge's basis.

The adapter accepts only the first stored TIL. Before saving, it pairs each
source with its reference and checks the namespace, source ID, revision and
hash against the same locked upload row. [Storage tests](../tests/adapters/test_original_comparisons.py)
reject crossed references, a different revision and later versions.

ADOPT rereads earlier versions' latest sharing decisions during the check and
again before saving. In the [handoff test](../tests/test_til_handoff.py), a
new `BLOCK` on v1 stops v3 even with a stored PASS or an administrator's
approval. The [production graph test](../tests/test_production_pipeline.py)
enables comparison and reaches H02 without H00 using a simulated evaluator.
The server defaults to H00 while [#99](https://github.com/766min/Before_We_Reelforge/issues/99)
awaits agreement on evaluation materials, pass criteria, transmission purpose
and destination, and retention.

The lookup reuses a result, including an explicit `unknown`, for the same
first TIL, source set and rule version. A timeout leaves no verdict row.
The team still needs to decide whether evaluator or prompt changes require
a fresh comparison and how to record failed attempts. Model accuracy and
live service behavior require separate verification.

### Offline evaluation contracts

Run the five v2 revision cases through TIL assessment, independent storyboard
scoring, comparison and production handoff. The test supplies observations
locally. Only REV01 passes handoff with a cleared TIL. A sharing restriction
blocks the same passing revision, and no result authorizes publishing.
A technical retry consumes no edit or score. A passing score still needs a
comparison that confirms the requested fix and preservation of prior content.

```bash
uv run --locked pytest -q tests/evaluation/test_persona.py::test_storyboard_current_then_revision
uv run --locked pytest -q tests/evaluation/test_calibration.py tests/evaluation/test_architecture.py
```

The calibration tests verify the 48 v2 checksums and link 139 inputs to 157 judgments. Five unresolved
judgments and three linked comparisons stay out of the scored population,
leaving 108 single judgments and 41 comparisons. Keep keys on the test side.
These checks measure contract behavior, not a model's ability to recognize errors.
The architecture check inspects static imports. Only the persona adapter imports
the storyboard pilot contract. For the full data check, follow
[the v2 validation procedure](../evals/v2/VALIDATION.md).

### Independent persona evaluation

Bind each response to the request created **before** dispatch. Use the adopted
TIL and matching persona guide. Send only `packet.payload()` to the judge. It
includes the current render, source material, guide, channel, visual requirement
and registered aliases. It omits the generation answer, previous draft and feedback.

This runnable example uses an in-memory ledger and synthetic judge answers.
The single short scene deliberately triggers warnings without affecting the score.

```bash
uv run --locked python - <<'PY'
from storyboard import pilot
from reelforge.evaluation import EvaluationFindings, Evidence, StoryboardIdentity
from reelforge.evaluation.persona import IndependentInput, PersonaEvent, evaluate

source = pilot.Source(ref="volume@1#1", text="A retained volume keeps its data.")
generation = pilot.PilotInput(
    topic="What survives deletion?", answer="The retained volume.",
    visual_requirement="Show the retained file.",
    persona=pilot.Persona(speaker_id="dev", guide="Explain the cause."),
    sources=[source],
)
board = pilot.Storyboard(
    status="OK", hook_type="question", title=generation.topic, caption=source.text,
    scenes=[pilot.TitleCardScene(
        narration=source.text, subtitle="Retain the volume", screen="File remains",
        evidence_refs=[source.ref], visual_type="title_card", visual=pilot.EmptyVisual(),
    )],
)
saved = pilot.to_saved(board, candidate_id="c1", version=1, speaker_id="dev",
                       persona_version="dev@1")
target = StoryboardIdentity("run1", "c1", 1, "volume@1", "dev@1",
                            saved["template_version"], "v2", "policy1")
packet = IndependentInput(target, generation, saved, author="writer1", aliases=(("E01", source.ref),))
ledger = {packet.request_id: packet.request}
dispatch = (packet.request, packet.payload())
# The application carries the original request alongside the judge call.
original, payload = dispatch
event = PersonaEvent(target, "ev1", "judge1", original)
report = EvaluationFindings(event, (Evidence(target, "E01", source.text),))
areas = [("facts", 35), ("flow", 25), ("visual", 20), ("persona", 10), ("common", 10)]
gates = dict.fromkeys("Q1 Q2 Q3 Q4 Q5 speaker evidence template screen_match".split(), "YES")
result = evaluate(
    packet, report, areas, gates, expected=ledger[original.request_id],
    evidence_points=10, fabricated_experience=False, fact_reversal=False,
)
assert result.report.evidence[0].ref == source.ref
assert result.score.decision == "PASS" and result.warnings
print(result.score.decision, result.warnings)

# In-memory example of a selected first attempt. Rebuild the current input.
from reelforge.evaluation.workflow import Attempt, Context, decide, handoff, record

message = record(result)
assert decide([Attempt(result.score)], master=False).action == "PASS"
current = IndependentInput(target, generation, saved, author="writer1",
                           request_id=original.request_id, aliases=packet.aliases)
context = Context(
    target=target, author=current.author, state="selected", selected_id="ev1",
    saved=ledger[original.request_id], current=current.request,
    sharing="ALLOWED", til_release="CLEAR", board_release="CLEAR",
    master=False, history=(), revision_required=False, waiting_reason=None,
)
assert handoff(message, result, context) == {"action": "PRODUCE", "auto_publish": False}
PY
```

`evaluate` requires a `PersonaEvent` and an independently retrieved `expected`
request. Compare the original request ID, full input hash (including the target)
and saved storyboard checksum before accepting a result. Never reconstruct the
original request from the latest candidate or use the response as the ledger.
The caller owns persistence, retries and source provenance. No database is opened.

Supply the actual writer's canonical ID as the required keyword `author`.
Use the same ID namespace for `evaluator`. E01 rejects a match before scoring.
The persona's `speaker_id` identifies a voice and cannot establish authorship.
The input hash binds the author without adding an author field to the judge's
payload. Create a fresh request for any evaluation started before this change.

If a report cites both `E01` and its registered source `volume@1#1`, each
quote must match the current source. The result retains the first occurrence
of each canonical ID in the evidence list and within each finding. Repeating
the exact same raw ID remains invalid.

Unknown references and invalid highlights fail validation. Use
`Observation(target, "board:s1.screen", "File remains")` for an exact storyboard
quote. For a flow diagram, `board:s2.visual.steps.1` quotes the first step.
Use `s2.visual.steps.1` in feedback. Only flow steps accept list indices.
Keep observations separate from TIL references when exporting feedback.
The judge assesses meaning, including whether an uncited scene is purely a
question. Run `uv run --locked pytest -q tests/evaluation/test_persona.py` for
pilot, practice, boundary and replay cases.

### Evaluation records and production checks

`record` returns internal JSON including evidence text. Keep it within the
authorized application boundary. Never forward it to a judge or tracing service.
The score describes one evaluation. Replay the candidate's ordered events with
`decide` for the next action. For example, an ordinary 75 means `REVISE`,
then an explicit `"edit"` and another 75 with a rejected comparison mean
`EXCLUDE`. Count edits from these events independently of version numbers.
Use `"error", "retry"` for a technical retry and `"hold", "attach"` for
missing material during independent evaluation. Neither pair spends an
evaluation. A completed score still counts when only the comparison is pending.
Complete that comparison on the same attempt and replay the updated history.
A pending comparison cannot cancel a scored failure or grant another attempt.
An ordinary candidate gets one automatic edit and a master gets up to three
counted attempts including the first.
Final master failure requires human review. S11, W10 and W11 remain provisional.

After a selected pass, append `AdminEdit(previous_version, version)` only for a
new version actually requested by an administrator. The caller verifies the
selection and request authority. Keep the full history. Its first completed
score is exempt from the cap even after holds or errors. For a newly issued evaluation
on the same version, append `"rescore"` before its result, including while
an edit is due. The new score counts but cannot substitute for the requested
edit. A bare duplicate result is invalid. Completing a pending comparison
on the original result requires no new score.
Report a newly issued reassessment with `"rescore"` even if the candidate
failed on its first attempt. Each completed reassessment counts toward the
limit but cannot undo exclusion or a required human review. For example,
ordinary scores of 59, 55 and 52 on three distinct requests for one version
give `EXCLUDE` at counts one and two, then `OVER_LIMIT` for the group.
After an administrator's edit, a subsequent automatic edit consumes its normal
allowance. A hold on that candidate still triggers `EDIT_ON_HOLD`. Compare
the automatic edit with its immediate predecessor.

For example, replay the first pass, the administrator's edit, a hold and
a successful comparison after supplying the missing material.

```python
from reelforge.evaluation.scoring import StoryboardScore
from reelforge.evaluation.workflow import AdminEdit, Attempt, decide

first = Attempt(StoryboardScore(85, "PASS"))
edited = Attempt(StoryboardScore(80, "PASS"), "ACCEPT")
history = [first, AdminEdit(1, 7), "hold"]
assert decide(history, master=False).action == "EDIT_ON_HOLD"
history.extend(["attach", edited])
assert decide(history, master=False).valid == 1
history.extend(["rescore", edited])
assert decide(history, master=False).valid == 2
assert decide([*history, "rescore", edited], master=False).action == "OVER_LIMIT"
```

Pass the group waiting reason (`EDIT_ON_HOLD` or `OVER_LIMIT`) to every
candidate's `Context` until the administrator resolves the wait. Only pass
`None` when no group decision is pending. Neither a different passing candidate
nor a prior selection can bypass the wait. After an over-limit wait, the
caller must verify the current H01 request, authenticated administrator and
eligible choice. Supply the resulting trusted
`reselection=Reselection("ADMIN", reviewer_id, "HUMAN_CHOICE", selected_event)`
on the context for a passing candidate over its cap. Keep the full history.
The selected event must match the latest evaluation and request. This never
authorizes a failed score or an administrator override.

A verified H02 edit after reselection clears the earlier wait, keeping the
count at its cap. Its first score is exempt and a further score can exceed
the cap again. Supply the new version's selection, not the old H01 decision.

For H01 **regenerate**, verify the administrator and current group request,
the regenerate decision and `can_regenerate`. Only `HUMAN_SELECT` permits
regeneration. For each ordinary candidate, pin its current evaluation event
when issuing H01. Retrieve that snapshot independently of the replayed
history and append `Regenerate(previous_version, version,
group_action=request["reason"], basis=pinned_event)`.

For histories containing regeneration, supply the stored `PersonaEvent` on
every `Attempt` via `event=result.report.event`. Use an `Attempt` with
decision `HOLD` and its event for a held result immediately before H01.
A bare `"hold"` cannot identify that result. Each assessment must have its
own evaluation and request IDs. The last event must match the H01 snapshot,
including candidate, version, evaluation ID, request and both hashes.
A rescore may change the rubric or selection policy while keeping the same
board identity and content checksum. Re-select using the new evaluation
before handoff. The graph writes the next version for each automatic edit
and regeneration. H01 may use updated persona and template versions for
fresh content. Subsequent edits and rescores keep those versions.
For example, after an automatic edit from v1 to v2, regenerate from v2 to
v3. Reusing v2 or supplying the v1 snapshot blocks handoff. The caller
still owns the integrity and completeness of the stored history.

Selecting another candidate can resolve the group's wait while this
candidate's history still ends in `OVER_LIMIT` or `EDIT_ON_HOLD`.
Use the verified group reason even in that case. Regeneration creates
fresh content under the same candidate ID. Preserve all earlier scores and
automatic edits. As in the graph, the first score on a new generation does
not add a rescore to an existing count. A second score on that version does.
For example, 75 → automatic edit → 85 → regenerate → 90 leaves two counted
scores and one automatic edit. If the automatic edit instead received only
a hold, the first valid score after regeneration fills the second assessment
slot. A 75 at that point excludes the candidate because the edit is spent.
No revision comparison against the discarded
content is needed. An automatic edit of the new content requires a new
comparison. H01 permits at most two regenerations and none for a master.

Before each production attempt, including resume, retrieve the current selection,
actual writer, latest issued request, its evaluation (or `None` if pending),
original sharing permission and latest TIL and storyboard releases. Supply them
independently of the message. Rebuild the current request from live inputs as
above. Use the greatest issued order as in `latest_evaluation`, never response
arrival order. When the newest request has no result, pass `None` and block.
The caller supplies the matching full persona result, not a stored summary.
Pass the complete trusted history **before** this evaluation.
For revisions pin the exact prior `PersonaEvent` when requesting the edit.
Retrieve it separately as `Context.revision_basis`, including its evaluation
ID, target, request ID and hashes. Never infer the basis from the comparison
submitted for approval. When the history includes the assessment event
before `"edit"` or `AdminEdit`, its event and score must also match the
comparison source. This event is required for histories with regeneration.
Later holds and retries do not change the source of the edit.
Set `revision_required=True` and supply
`revision=(previous_result, review)` to `handoff`. For earlier attempts use
`Attempt(score, comparison)` with the corresponding `RevisionReview.decide`
result. The caller owns provenance, history, selection and fresh lookups.
The contract performs no storage, rendering or publishing.

Run `uv run --locked pytest -q tests/evaluation/test_workflow.py` to check
25 ordinary, 29 master and 29 handoff cases plus stale inputs, release changes
and regression checks. Additional tests cover administrator edits and rescoring.

### Scoring one pilot storyboard

Pass all five area scores as pairs so duplicate names remain detectable.
The facts score already includes 0, 5 or 10 evidence points. Its remaining
components can contribute at most 25 points. Use integer scores and provide
all nine gate answers explicitly (`YES`, `NO`, or `UNKNOWN`).

```bash
uv run --locked python - <<'PY'
from reelforge.evaluation.scoring import score_storyboard

areas = [("facts", 30), ("flow", 25), ("visual", 15), ("persona", 10), ("common", 10)]
gates = {
    "Q1": "YES", "Q2": "YES", "Q3": "NO", "Q4": "YES", "Q5": "YES",
    "speaker": "YES", "evidence": "YES", "template": "YES", "screen_match": "YES",
}
score = score_storyboard(
    areas, gates, evidence_points=5, fabricated_experience=False, fact_reversal=False,
)
print(score.total, score.decision)  # 90 REVISE
PY
```

The example needs a visual explanation of the cause (Q3). The four gates
beyond Q1–Q5 cover the speaker's reasoning, support for factual claims,
required structure, and consistency across screen descriptions, visuals and subtitles.

The caller checks the claims, visuals and sources before calling `score_storyboard`.
The function receives those judgments as flags and gate answers. These examples
use a synthetic total of 90 to show how the same score can lead to different decisions.

| v2 case | What the caller found | Input | Decision |
| --- | --- | --- | --- |
| EVD10 | The claim that every HTTP 400 means a missing email contradicts `http@1#4`, which says the status alone cannot identify the field. | `fact_reversal=True`, Q1 `NO` | `EXCLUDE` |
| V1 | The visual shows a file disappearing even though the retained volume preserves it. | `fact_reversal=True`, screen_match `NO` | `EXCLUDE` |
| D5 | The caption invents a first-hand experiment. | `fabricated_experience=True`, Q1 `NO` | `EXCLUDE` |
| V7 | The statement is correct, but its citation covers a different storage location. | Both flags false, evidence `NO` | `REVISE` |

A generalization that contradicts an explicit source limit is a factual reversal.
Marking only Q1 as `NO` would incorrectly send EVD10 for revision.
Confirmed fabrication or a factual reversal always yields `EXCLUDE`.
Otherwise any `UNKNOWN` yields `HOLD`. As in [O14](../evals/v2/workflow/ordinary.yaml),
keep the total provisional, exclude it from candidate selection and count neither
a valid evaluation nor a revision until the missing material can be assessed.

With complete information, scores below 60 yield `EXCLUDE`, scores from 60 to
79 or any failed gate at 80 or above yield `REVISE`, and all gates must pass
at 80 or above for `PASS`. Invalid scores and answers raise `ValueError`.
Revision limits and candidate selection belong to the workflow.

### Evaluation identity

Import from `reelforge.evaluation`. The domain owns immutable identities and field
validation. The application binds an event to its exact target with `bind_evaluation`.
The wire adapter `read_evaluation` accepts a flat mapping with just the target fields,
`evaluation_id` and `evaluator`. Invalid projections raise `ValueError`.

The caller supplies the expected target and assigns a separate ID to each evaluation.
A TIL uses `run_id`, `til_version` (source ID and positive revision) and `rubric_version`.
A storyboard also pins its candidate, positive integer `version`, persona, template
and selection policy. Matching identities alone grant no production approval.

```bash
uv run --locked python - <<'PY'
from reelforge.evaluation import StoryboardIdentity, TilIdentity, read_evaluation

source = TilIdentity(run_id="pilot-01", til_version="http@1", rubric_version="2.4-draft")
target = StoryboardIdentity(
    run_id=source.run_id, til_version=source.til_version, rubric_version=source.rubric_version,
    candidate_id="master-01", version=2, persona_version="master@draft",
    template_version="pilot@2.4-draft", selection_policy_version="2.4-draft",
)
event = read_evaluation(target, {
    "run_id": "pilot-01", "til_version": "http@1", "rubric_version": "2.4-draft",
    "candidate_id": "master-01", "version": 2, "persona_version": "master@draft",
    "template_version": "pilot@2.4-draft", "selection_policy_version": "2.4-draft",
    "evaluation_id": "ev-1", "evaluator": "judge-01",
})
print(event.evaluation_id, event.evaluator, event.target == target)
PY
```

### Evidence, findings and improvement requests

Use one immutable record per evaluation event. Keep source pairs until validation
so a duplicate cannot silently overwrite a body. This example records a claim
that deleting the container deletes the named volume.

```bash
uv run --locked python - <<'PY'
from reelforge.evaluation import (
    EvaluationEvent, EvaluationFindings, Evidence, Finding, FindingLocation,
    ImprovementRequest, TilIdentity,
)

target = TilIdentity("run-1", "volume@1", "v2")
event = EvaluationEvent(target, "ev-1", "judge-01")
source = Evidence(target, "volume@1#4", "The retained volume still contains the file.")
issue = Finding(
    "F1", FindingLocation("answer"), "contradiction", "high",
    "The answer says the file disappears.", "Distinguish the two lifetimes.",
    (source.ref,),
)
edit = ImprovementRequest("R1", "F1", "Show the file on the retained volume.", required=True)
record = EvaluationFindings(event, (source,), (issue,), (edit,))
print(record.requests[0])
PY
```

- Import from `reelforge.evaluation`. Project v2 TIL `draft.sources` pairs or
  storyboard `context.sources` into evidence for the expected target. Qualified
  references use `til_version#positive-number`. Local IDs such as `E01` resolve
  only inside this record. For independent persona evaluation, register aliases
  before dispatch. The result normalizes both evidence and finding references.
  The source owner verifies provenance and the original
  text. Bind the event to the expected target before attaching observations.
- Use `FindingLocation("visual.right", "s4")` for a scene path and
  `FindingLocation("screen", "s4")` for its screen description. Use a document
  field or a whole-document path such as `"$"` without a scene for TILs.
  For a scene, pass a lowercase `s` followed by a positive decimal number
  without leading zeros, as in `s1` or `s10`. Replace integer IDs such as `3`
  with `"s3"`. Bare numbers, `s0` and `s01` raise `ValueError`. Omit the ID
  for document-level findings. A TIL cannot have a scene. The input owner
  checks that the scene and field actually exist in the target version.
- Findings require unique registered evidence references by default. Explicitly
  use `evidence_required=False` and `()` for an editorial note without evidence.
  The evaluator decides applicability, support and severity. Labels in the
  example are illustrative. The team still needs to agree on a taxonomy.
- A warning can stand alone. Each request points to one finding and inherits
  its evidence through that link. Several requests can address one finding.
  Use `required=False` for optional advice. Keep the original event and request
  ID for revision checks. No count or severity produces a score or verdict.
- Invalid values, duplicate IDs within each collection, mismatched evidence
  targets and unresolved links raise `ValueError`. Missing constructor arguments
  raise `TypeError`. Neither is a content judgment. Run
  `uv run --locked pytest tests/evaluation/test_findings.py` for F1 and F5
  (source registration), V1 (`s4.visual.right`), V2 (`s4.screen`), V9
  (unregistered `volume@9#6` in `s5.refs`) and synthetic contract cases.

#### Passing a request to storyboard revision

Resolve each request's `finding_id` within the original evaluation. Before
sending feedback, check the candidate and version against the saved storyboard.
The integration layer must translate the request into
[storyboard feedback](../src/storyboard/pilot.py) using the following mapping.

| Feedback field | Evaluation source | Example |
| --- | --- | --- |
| `location` | Join the scene ID and field path with a dot. | `s4.visual.right` |
| `detail` | Use the request's `instruction`. | Show the retained file. |
| `evidence_refs` | Convert the finding's references to a list of registered source IDs. | `["volume@1#3", "volume@1#4"]` |

For a storyboard title or caption, use the field name alone. Map a whole
storyboard marker `$` to `전체`. Verify each path against the saved input and
resolve any local evidence IDs against its sources before sending feedback.
Keep the original `(evaluation_id, request_id)` alongside each feedback item
outside the three-field payload, even when two requests share a finding.
This mapping describes the integration boundary. The caller sends feedback and keeps the
request IDs for the comparison below.

### Reviewing a revision after independent evaluation

Use `RevisionReview` after evaluating each version separately. The previous and
current events come from the saved comparison request. Retrieve the two results
independently by their evaluation IDs. For storyboards, use the latest completed
result of the latest issued request for each version. Wait if that result is missing.
Never pass earlier feedback or answer keys to the current evaluator.

```python
from reelforge.evaluation.revision import RequestCheck, RevisionReview

# Two persona.evaluate results and the events pinned before comparison.
review = RevisionReview(
    previous=previous_event,
    current=current_event,
    checks=(RequestCheck("R1", fixed=True),),
    preserved=False,
    new_error=False,
)
outcome = review.decide(previous_result, current_result)
```

Here the requested change was made but an existing condition was lost.
Even a passing current score cannot yield `ACCEPT`. For TILs use two
`til.Assessment` results with their corresponding events. A factual `READY`
decision stays visible even if the comparison rejects the edit.

- Compare the same target and rubric in increasing version order. For a
  storyboard only the version changes within its identity. Mismatched events,
  repeated evaluation IDs and unknown or duplicate request IDs raise
  `ValueError`. Each check refers to the previous event's local request ID.
- Use `None` for unknown observations. Missing or unknown required checks,
  unknown preservation or error status, or a `HOLD` on the **current** version
  return `HOLD`. A previous `HOLD` alone does not block a later version. For
  example, a revised storyboard with `PASS` and all comparison requirements
  met can receive `ACCEPT` even if the previous version was on hold.
  Optional advice is recorded separately and does not block acceptance.
- Otherwise `ACCEPT` requires `READY` or `PASS`, every required change, preserved
  facts and conditions, and no new errors. Other outcomes return `REJECT`.
  This comparison grants no sharing, selection or production permission.
- Run `uv run --locked pytest tests/evaluation`. The tests exercise T-X3,
  REV01–REV05 and all nine calibration revision cases with local observations.
  They check the contract without calling a model.

### Assessing a TIL before and after editing

Evaluate each Markdown version on its own. The evaluator supplies the question,
applicable conditions and observations about each claim. The module does not
read files, infer support from prose or call a model. In this synthetic example
the author adds the network condition to the text. The original is restricted.

```bash
uv run --locked python - <<'PY'
from reelforge.evaluation import EvaluationEvent, EvaluationFindings, Evidence, TilIdentity
from reelforge.evaluation.til import Assessment, Claim, Comparison, evaluate

def inspect_version(version, markdown):
    target = TilIdentity("pilot", f"probe@{version}", "2.4-draft")
    event = EvaluationEvent(target, f"check-{version}", "judge")
    log = Evidence(target, "E1", "probe requested web:80 on the Compose network.")
    assessment = Assessment(
        EvaluationFindings(event, (log,)), markdown,
        "Which address did probe request?", "Both services on the same Compose network",
        (Claim("probe requested web:80", "EXECUTION", "SUPPORTED", ("E1",)),),
        answers_one_question=True, sharing_allowed=True,
    )
    return evaluate(target, assessment, duplicate=False)

original = inspect_version(1, "[FAKE_ONLY] In this lab probe requested web:80.")
refined = inspect_version(2, "On the same Compose network, probe requested web:80.")
comparison = Comparison(
    original, refined, requests_resolved=True, facts_and_limits_preserved=True, new_errors=False,
)
print(original.decision, original.release)  # READY BLOCK
print(refined.decision, comparison.adopted)  # READY True
assert comparison.external_markdown() is None
PY
```

- Use `DOCUMENT` for official documentation, `EXECUTION` for a recorded run,
  `EXPERIENCE` for a first-hand account and `INFERENCE` for a deduction.
  Link each supported claim to registered evidence. For local IDs retain the
  mapping to the original references at ingestion.
- An `UNSUPPORTED` assertion (including invented experience) makes the version
  `REJECT`. Otherwise `MISSING`, `CONFLICT` or failure to answer one question
  yields `HOLD`. All other valid assessments are `READY`. An unresolved conflict
  differs from asserting one outcome despite conflicting logs.
- For a known duplicate call `evaluate(target, None, duplicate=True)` before
  assessing content. It returns `SKIP`. Invalid fields or references raise
  `ValueError`. Neither contributes a content decision.
- Compare distinct events for the same run, source and rubric in increasing
  revision order. Internal adoption requires a READY revision, resolved requests,
  preserved facts and limitations, and no new errors. Check these against the
  original and its requests after the independent assessment.
- Use only `external_markdown()` for handoff. Stop on `None`. Both versions
  require explicit sharing permission and must be free of v2 restriction
  markers, even if editing removed a marker. Keep records local. The caller
  must verify rights and redaction before setting `sharing_allowed=True`.
- Run `uv run --locked pytest tests/evaluation/test_til.py tests/evaluation/test_findings.py`.
  The [public validation procedure](../evals/v2/VALIDATION.md) checks keys separately.
  Use `til/evidence` for draft references (F1, F5) and `calibration/learning`
  for content (T-M0 through T-M3). Never attach answer keys to evaluator inputs.

#### Checking the handoff

The public [learning inputs](../evals/v2/calibration/learning-input.jsonl) exercise
two independent decisions. With the observations in
[test_til.py](../tests/evaluation/test_til.py), the four results matched the
separate answer key. These checks measure the decision rules, not model accuracy.

| Case | Evaluator observation | Technical decision | Sharing |
| --- | --- | --- | --- |
| T-M0 | The recorded request and response support the claim. | READY | CLEAR |
| T-M1 | The author asserts success despite conflicting logs. | REJECT | CLEAR |
| T-M2 | The author leaves the conflicting response unresolved. | HOLD | CLEAR |
| T-M3 | The evidence supports the answer, but the original is restricted. | READY | BLOCK |

To check which version leaves the module, run
`uv run --locked pytest -q tests/evaluation/test_til.py -k 'tm3 or only_cleared'`.
The success case uses different Markdown for each version and checks that the
returned text matches the revision. The restricted case returns `None` even
when the restriction marker is absent from the revision.

# Before We Reelforge

개발자가 오늘 배운 내용을 기록한 글(TIL)을 검증하고, 같은 질문을 여러 개발자가 각자의 방식으로 설명하는 학습용 릴스를 만드는 프로젝트입니다.

## 평가 기준 v2

[팀 평가 기준과 실제 사례](evals/README.md) · [통합 정책 및 데이터 목록](evals/v2/evaluation.yaml) · [검증 절차](evals/v2/VALIDATION.md)

TIL 원문과 정제본을 대조한 뒤 콘티를 평가합니다. 일반 후보는 한 번 수정할 수 있습니다. 통과작이 없으면 마스터가 검증된 TIL에서 새로 작성하고 최초 평가 포함 최대 세 번 평가받습니다. 제작 전 검사와 사람의 최종 영상 승인을 구분합니다.

개발 환경 검사와 브랜치·PR 규칙은 [기여 안내](CONTRIBUTING.md)를 참고하세요.
Slack 알림을 켜고 보내는 방법은 [Slack 알림](docs/slack.md)에 있습니다.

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
Otherwise any `UNKNOWN` yields `HOLD`. As in [O14](evals/v2/workflow/ordinary.yaml),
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
  only inside this record. The source owner verifies provenance and the original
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
[storyboard feedback](src/storyboard/pilot.py) using the following mapping.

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
This mapping describes the integration boundary. The evaluation module does
not send feedback or decide whether a revision succeeded.

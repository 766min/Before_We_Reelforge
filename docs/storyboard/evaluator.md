# E01 storyboard evaluator

`StoryboardEvaluator` is the `State -> Update` callable for the `evaluate`
argument of the production pipeline in PR #236. It checks the adopted TIL,
source sharing, exact storyboard and evaluation destination, then stores the
scored response and returns a `results` update for the expected candidate keys.
The graph owns aggregation, selection, release clearance and production.

## Wiring for #236

Apply the additive database migration before enabling the evaluator. In the
pipeline composition, share P04/P05's `TilReader`, which rereads adoption,
current source permissions and normalized contents. Use the saved JSON's file
reader. Pass the destination approved specifically for storyboard evaluation
and the actual evaluator binding. Construct the binding without tracing.

```python
from common.exceptions import ManualRequiredError
from ports.storyboards import StoredStoryboard
from reelforge.evaluation.versions import (
    STORYBOARD_RUBRIC_VERSION,
    STORYBOARD_SELECTION_POLICY_VERSION,
)
from reelforge.state import State
from reelforge.storyboard_evaluator import StoryboardEvaluator
from reelforge.til_pipeline import model_from_env


# Obtain these values from the run's approved, pinned configuration.
# writer is the ModelBinding used by P04/P05. project is the approved E01 project.
def author_for(state: State, board: StoredStoryboard) -> str:
    if state["config_rev"] != config_rev:
        raise ManualRequiredError("콘티 생성에 사용한 설정을 확인하세요.")
    return writer.model_name


evaluate = StoryboardEvaluator(
    model=model_from_env("SOL", project=project, trace=None),
    approved_destinations=approved_evaluation_destinations,
    load_til=load_til,  # the same TilReader as P04/P05
    find_body=bodies.find_body,  # StoryboardBodies, reading the recorded JSON
    author_for=author_for,
)

# Pass to the existing #236 production_build(...) composition.
evaluation_args = dict(
    evaluate=evaluate,
    expected_rubric=STORYBOARD_RUBRIC_VERSION,
    expected_policy=STORYBOARD_SELECTION_POLICY_VERSION,
)
```

Bind `author_for` to the actual writer of the saved candidate. If a run can
use multiple writers or produce candidates under multiple settings, read the
per-candidate provenance instead of using the run's current writer. The writer
and evaluator model names must use the same ID namespace. The evaluator tier
in the example is illustrative. The binding supplies the actual model name,
provider and project. The destination set contains approved `(service, project)`
pairs for `EVALUATE_STORYBOARD`. Use the bundled
[v2 instructions](../../src/reelforge/storyboard_evaluator_prompt.md) or pass
approved instructions explicitly. The payload comprises the authorized context,
the saved storyboard and its registered evidence aliases. The existing input
snapshot omits the writer's answer, feedback and revision history.

After the last file read, E01 checks the latest TIL adoption, evaluation and
original-source sharing records directly in the database before calling the
model. If the integration uses a custom sharing decision policy, bind
`confirm_til_sharing` to `confirm_current_til_sharing` with the same
`allow_decider` as the adoption reader.

## Requests and results

- PostgreSQL records the graph key, real model/service/project and exact
  instructions digest alongside the existing request target and input digest.
  A matching latest request recovers its original ID, even when the response
  is pending. A completed result is reused without sending the model input.
  A new key or a change to the input or settings starts another request. H01
  uses a fresh key for the same stored storyboard. Older completed requests
  remain available by evaluation ID. A newer pending request hides the old
  result from latest lookups.
- Run E01 through the ordinary run-level execution lock. If a model answer
  was lost before result storage, a retry may resend the same request after
  repeating permission and file checks. A provider call and the local commit
  are separate operations. Successful stored results are reusable across a
  checkpoint or process restart.
- Use thread-safe input readers and model bindings. E01 evaluates pending
  candidates in parallel and waits for all tasks. A failed candidate leaves
  other completed results available for retry. Before returning to E02, E01
  confirms that the expected scored and held rows still match the latest
  ledger results, including rows that were already in graph state.
- The reply supplies rubric inputs and evidence, and the application calculates
  the decision. PASS, REVISE and EXCLUDE return `SCORED` with the stored total.
  HOLD returns `HOLD`, `score=None` and the stored evaluation ID. Invalid JSON,
  malformed evidence and transient model failures raise `RetryableError`. A
  preflight failure stops E01 with a local reason. A confirmed unsafe board is
  marked `BLOCK`. Separate graph handling of shared-input `VERIFY_TIL` remains
  with the graph consumer.

The [callable tests](../../tests/test_storyboard_evaluator.py) use a fake model.
The [ledger tests](../../tests/adapters/test_storyboards.py) use isolated
PostgreSQL to check request ordering, reuse and historical results.

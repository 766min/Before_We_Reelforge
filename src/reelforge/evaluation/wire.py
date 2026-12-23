from collections.abc import Mapping
from typing import Any

from .application import bind_evaluation
from .domain import EvaluationEvent, StoryboardIdentity, Target, TilIdentity


def read_evaluation(target: Target, row: Mapping[str, object]) -> EvaluationEvent:
    """Decode only the flat identity projection and check its binding."""
    if not isinstance(target, TilIdentity | StoryboardIdentity) or not isinstance(row, Mapping):
        raise ValueError("Expected a target and an identity mapping")
    fields: dict[str, Any] = dict(row)
    try:
        evaluation_id = fields.pop("evaluation_id")
        evaluator = fields.pop("evaluator")
        actual = type(target)(**fields)
    except (KeyError, TypeError) as exc:
        raise ValueError("Missing or unexpected identity field") from exc
    return bind_evaluation(target, EvaluationEvent(actual, evaluation_id, evaluator))

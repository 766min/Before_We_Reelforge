from .domain import EvaluationEvent, Target


def bind_evaluation(target: Target, event: EvaluationEvent) -> EvaluationEvent:
    if not isinstance(event, EvaluationEvent) or event.target != target:
        raise ValueError("Evaluation does not match the requested target")
    return event

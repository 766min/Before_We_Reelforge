import re
from dataclasses import dataclass


def _identifier(value: object, name: str) -> None:
    if not isinstance(value, str) or not re.fullmatch(r"\S+", value):
        raise ValueError(f"Invalid {name}")


def _source(run_id: str, til_version: str, rubric_version: str) -> None:
    _identifier(run_id, "run_id")
    _identifier(rubric_version, "rubric_version")
    if not isinstance(til_version, str) or not re.fullmatch(r"[^@#\s]+@[1-9][0-9]*", til_version):
        raise ValueError("Invalid til_version")


@dataclass(frozen=True)
class TilIdentity:
    run_id: str
    til_version: str
    rubric_version: str

    def __post_init__(self) -> None:
        _source(self.run_id, self.til_version, self.rubric_version)


@dataclass(frozen=True)
class StoryboardIdentity:
    run_id: str
    candidate_id: str
    version: int
    til_version: str
    persona_version: str
    template_version: str
    rubric_version: str
    selection_policy_version: str

    def __post_init__(self) -> None:
        _source(self.run_id, self.til_version, self.rubric_version)
        _identifier(self.candidate_id, "candidate_id")
        _identifier(self.persona_version, "persona_version")
        _identifier(self.template_version, "template_version")
        _identifier(self.selection_policy_version, "selection_policy_version")
        if type(self.version) is not int or self.version <= 0:
            raise ValueError("Invalid version")


type Target = TilIdentity | StoryboardIdentity


@dataclass(frozen=True)
class EvaluationEvent:
    target: Target
    evaluation_id: str
    evaluator: str

    def __post_init__(self) -> None:
        if not isinstance(self.target, TilIdentity | StoryboardIdentity):
            raise ValueError("Invalid target")
        _identifier(self.evaluation_id, "evaluation_id")
        _identifier(self.evaluator, "evaluator")

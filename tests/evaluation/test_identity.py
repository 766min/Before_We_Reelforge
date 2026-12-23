from dataclasses import FrozenInstanceError, asdict, replace

import pytest

from reelforge.evaluation import (
    EvaluationEvent,
    StoryboardIdentity,
    TilIdentity,
    bind_evaluation,
    read_evaluation,
)

# Identity projection of workflow/handoff.yaml H01. The caller supplies evaluation_id.
STORY = StoryboardIdentity(
    run_id="pilot-01",
    candidate_id="master-01",
    version=2,
    til_version="http@1",
    persona_version="master@draft",
    template_version="pilot@2.4-draft",
    rubric_version="2.4-draft",
    selection_policy_version="2.4-draft",
)
TIL = TilIdentity(run_id="pilot-01", til_version="http@1", rubric_version="2.4-draft")


def record(target: TilIdentity | StoryboardIdentity) -> dict[str, object]:
    return {**asdict(target), "evaluation_id": "ev-1", "evaluator": "judge-01"}


@pytest.mark.parametrize("target", [STORY, TIL])
def test_event_is_separate_and_immutable(target: TilIdentity | StoryboardIdentity) -> None:
    event = read_evaluation(target, record(target))
    assert event == EvaluationEvent(target, "ev-1", "judge-01")
    assert event != read_evaluation(target, {**record(target), "evaluation_id": "ev-2"})
    with pytest.raises(FrozenInstanceError):
        setattr(event, "evaluation_id", "other")  # noqa: B010


@pytest.mark.parametrize(
    ("field", "other"),
    [
        ("run_id", "pilot-00"),
        ("version", 1),
        ("til_version", "http@2"),
        ("persona_version", "master@old"),
        ("template_version", "pilot@0.9"),
        ("rubric_version", "2.3"),
        ("selection_policy_version", "2.3"),
        ("candidate_id", "master-02"),
    ],
)
def test_mismatched_binding(field: str, other: object) -> None:
    with pytest.raises(ValueError):
        read_evaluation(STORY, {**record(STORY), field: other})


def test_wrong_kind_or_til_revision() -> None:
    for target in (STORY, replace(TIL, til_version="http@2")):
        with pytest.raises(ValueError):
            bind_evaluation(target, EvaluationEvent(TIL, "ev-1", "judge-01"))
    with pytest.raises(ValueError):
        read_evaluation(TIL, record(STORY))


@pytest.mark.parametrize("field", list(record(STORY)))
def test_missing_and_invalid_fields(field: str) -> None:
    row = record(STORY)
    del row[field]
    with pytest.raises(ValueError):
        read_evaluation(STORY, row)
    invalid: tuple[object, ...] = (None, "", "　", " a", "a b", True, 1.5, 0, [], {})
    for bad in invalid:
        with pytest.raises(ValueError):
            read_evaluation(STORY, {**row, field: bad})


@pytest.mark.parametrize("version", [True, False, 0, -1, "2", 2.0])
def test_version_is_strict_even_before_comparison(version: object) -> None:
    with pytest.raises(ValueError):
        replace(STORY, version=version)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["@1", "http@0", "http@01", "http@1#3", "x@y@1", "x@１"])
def test_til_reference(value: str) -> None:
    with pytest.raises(ValueError):
        replace(TIL, til_version=value)
    with pytest.raises(ValueError):
        replace(STORY, til_version=value)


def test_event_requires_typed_target() -> None:
    with pytest.raises(ValueError):
        EvaluationEvent(None, "ev-1", "judge-01")  # type: ignore[arg-type]


@pytest.mark.parametrize("target", [TIL, STORY])
@pytest.mark.parametrize("invalid", ["", " ", "a b", 42])
def test_identity_rejects_invalid_text_before_binding(
    target: TilIdentity | StoryboardIdentity, invalid: object
) -> None:
    for name, value in asdict(target).items():
        if isinstance(value, str):
            fields = asdict(target)
            fields[name] = invalid
            with pytest.raises(ValueError, match=name):
                type(target)(**fields)

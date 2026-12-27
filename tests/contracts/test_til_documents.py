"""TIL 템플릿, 예시 문서, JSON Schema, 콘티 입력이 서로 맞는지 본다."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from reelforge.contracts.documents import DocumentRef
from storyboard.pilot import Persona, PilotInput, Source

TIL = Path(__file__).parents[2] / "docs/til"
SAMPLE = TIL / "sample/docker/TIL-DOC-001_docker-volume-lifecycle.md"


def schema(name: str) -> Any:
    found = json.loads((TIL / f"{name}.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(found)
    return found


FRONTMATTER = schema("til-frontmatter")
MANIFEST = schema("manifest")


def split(path: Path) -> tuple[dict[str, Any], str]:
    _, head, body = path.read_text(encoding="utf-8").split("---\n", 2)
    return yaml.safe_load(head), body


def accepts(rules: Any, value: Any) -> bool:
    return bool(Draft202012Validator(rules).is_valid(value))


def item(body: str, name: str) -> str:
    """`- 이름 · 값`으로 적은 줄의 값."""
    (value,) = re.findall(rf"^- {re.escape(name)} · (.+)$", body, re.MULTILINE)
    return str(value)


def test_template_has_exactly_the_fields_of_the_schema() -> None:
    head, _ = split(TIL / "til-template-v2.2.md")
    assert head.keys() == FRONTMATTER["properties"].keys() == set(FRONTMATTER["required"])
    for name in ("source_refs", "evidence_refs", "learning_records"):
        assert head[name][0].keys() == set(FRONTMATTER["properties"][name]["items"]["required"])


def test_sample_follows_the_template() -> None:
    head, body = split(SAMPLE)
    assert accepts(FRONTMATTER, head)
    assert "[" not in body and "<!--" not in body  # 자리표시자와 작성 안내가 남지 않았다
    titles = r"^#{2,3} (?!\[)(?!.*\(선택\)).+$"  # 질문 제목과 선택 항목은 문서마다 다르다
    _, template = split(TIL / "til-template-v2.2.md")
    expected = re.findall(titles, template.split("-->\n", 1)[1], re.MULTILINE)
    question = f"## {head['question']}"
    assert [t for t in re.findall(titles, body, re.MULTILINE) if t != question] == expected
    assert question in body

    # 본문에 옮겨 적은 값과 개수가 머리말과 같다
    for name in ("topic_id", "document_id", "draft_ref", "version"):
        (value,) = re.findall(rf"^- .+\({name}\) · (.+)$", body, re.MULTILINE)
        assert value == str(head[name])
    sources = {(s["source_id"], s["revision"], s["location"]) for s in head["source_refs"]}
    evidence = head["evidence_refs"]
    assert {(e["source_id"], e["revision"], e["location"]) for e in evidence} == sources
    assert head["source_count"] == len({source_id for source_id, _, _ in sources})
    assert set(head["evidence_types"]) == {t for e in evidence for t in e["confirmation_types"]}
    assert set(re.findall(r"EV-\d+", body)) == {e["evidence_id"] for e in evidence}


def test_sample_becomes_storyboard_input() -> None:
    head, body = split(SAMPLE)
    ref = DocumentRef(document_id=head["document_id"], version=head["version"])
    facts = re.findall(r"^\| (\S+@\d+#\d+) \| (.+) \| EV-\d+ \|$", body, re.MULTILINE)
    assert [number for number, _ in facts] == [ref.fact(n) for n in range(1, len(facts) + 1)]
    data = PilotInput(
        topic=item(body, "topic"),
        answer=item(body, "answer"),
        visual_requirement=item(body, "visual_requirement"),
        persona=Persona(speaker_id="doldori", guide="지침"),
        sources=[Source(ref=number, text=text) for number, text in facts],
    )
    assert data.missing() == []
    assert (data.topic, item(body, "til_version")) == (head["question"], ref.key)
    assert item(body, "한 줄 답").startswith(f"{data.answer} (EV-")


def manifest() -> dict[str, Any]:
    head, _ = split(SAMPLE)
    codes = {
        k: v["const"] for k, v in MANIFEST["properties"]["category_codes"]["properties"].items()
    }
    document = head | {
        "path": SAMPLE.relative_to(TIL / "sample").as_posix(),
        "sha256": hashlib.sha256(SAMPLE.read_bytes()).hexdigest(),
    }
    return {
        "schema_version": "1.0",
        "template_version": "2.2",
        "source_namespace": head["source_namespace"],
        "generated_at": head["created_at"],
        "document_count": 1,
        "source_count": 1,
        "category_codes": codes,
        "next_document_sequence": {name: 1 for name in codes} | {"docker": 2},
        "next_source_sequence": 2,
        "sources": [
            {
                "source_id": "S01",
                "revision": "sample-1",
                "contributor": "예시 작성자",
                "filename": "sample.md",
                "learning_record": "미기재",
                "public_url": None,
            }
        ],
        "documents": [document],
    }


def test_sample_fits_in_a_package() -> None:
    value = manifest()
    assert accepts(MANIFEST, value)
    (document,) = value["documents"]
    assert document["document_id"].split("-")[1] == value["category_codes"][document["category"]]
    assert document["path"] == (
        f"{document['category']}/{document['document_id']}_{document['topic_id']}.md"
    )
    # 두 스키마가 같은 문서 항목을 받는다
    rules = MANIFEST["properties"]["documents"]["items"]["properties"]
    assert {k: v for k, v in rules.items() if k not in ("path", "sha256")} == (
        FRONTMATTER["properties"]
    )


@pytest.mark.parametrize(
    "changed",
    [
        {"template_version": "9.9"},
        {"document_id": "TIL-DOC-1"},
        {"version": 0},
        {"integration_type": "multi_source"},
        {"status": "READY"},  # 승인본의 참조가 없다
        {"normalized_ref": "TIL-DOC-001@1"},  # 판정이 없다
        {"score": 90},
    ],
)
def test_wrong_document_is_refused(changed: dict[str, Any]) -> None:
    head, _ = split(SAMPLE)
    assert not accepts(FRONTMATTER, head | changed)
    value = manifest()
    assert not accepts(MANIFEST, value | {"documents": [value["documents"][0] | changed]})

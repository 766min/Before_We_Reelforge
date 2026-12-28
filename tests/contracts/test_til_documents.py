"""TIL 템플릿, 예시 문서, P01이 만든 문서, JSON Schema, 콘티 입력이 서로 맞는지 본다."""

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from reelforge.contracts.adoption import AdoptionSource
from reelforge.contracts.documents import DocumentRef, SourceRef
from reelforge.refine_node import RawSource, RawTopic, _Local, _markdown
from storyboard.pilot import Persona, PilotInput, Source

TIL = Path(__file__).parents[2] / "docs/til"
SAMPLE = TIL / "sample/docker/TIL-DOC-001_docker-volume-lifecycle.md"


def schema(name: str) -> Any:
    found = json.loads((TIL / f"{name}.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(found)
    return found


FRONTMATTER = schema("til-frontmatter")
MANIFEST = schema("manifest")


def split(document: Path | str) -> tuple[dict[str, Any], str]:
    text = document if isinstance(document, str) else document.read_text(encoding="utf-8")
    _, head, body = text.split("---\n", 2)
    return yaml.safe_load(head), body


def refined() -> str:
    """P01이 저장하는 문서. AI가 쓰는 값만 가짜다."""
    text = "볼륨에 쓴 파일은 남는다."
    prose = (
        "title situation synthesis mechanism conditions when_changed exceptions unverified"
        " criterion reason next_action check_question check_answer visual_requirement"
    )
    evidence = {"first_line": 1, "last_line": 1, "observation": text, "supports": text}
    local = {
        "basis": "",
        "created_at": "2026-12-28",
        "written": dict.fromkeys(prose.split(), text)
        | {
            "question": "질문이 나온 상황",  # 고정 제목과 같은 질문
            "answer": text,
            "answer_evidence": ["EV-01", "EV-02"],
            "keywords": ["docker"],
            "steps": [],
            "check_kind": "설명을 위한 가상 조건",
            "evidence": [
                evidence
                | {"evidence_id": f"EV-0{n}", "source": n, "confirmation_types": ["document_study"]}
                for n in (1, 2)
            ],
            "cross_checks": [],
            "facts": [
                {"text": text, "evidence": ["EV-01"]},
                {"text": "컨테이너에 쓴 파일은 없어진다.", "evidence": ["EV-01", "EV-02"]},
            ],
            "changes": [],
        },
    }
    sources = tuple(
        RawSource(
            requested=f"원문-{n}",
            ref=SourceRef(
                source_namespace="team", source_id=f"S0{n}", revision="r1", location="전체"
            ),
            source=AdoptionSource(upload_id="up-1", file_number=n, sha256="0" * 64),
            sharing="ALLOWED",
            contributor="작성자",
            learned="미기재",
            body=text,
        )
        for n in (1, 2)
    )
    return _markdown(
        DocumentRef(document_id="TIL-DOC-002", version=1),
        "docker-volume",
        RawTopic(category="docker", sources=sources),
        _Local.model_validate_json(json.dumps(local)),
    )


@pytest.fixture(params=["sample", "P01"])
def document(request: pytest.FixtureRequest) -> tuple[dict[str, Any], str]:
    return split(SAMPLE if request.param == "sample" else refined())


def accepts(rules: Any, value: Any) -> bool:
    return bool(Draft202012Validator(rules).is_valid(value))


def item(body: str, name: str) -> str:
    """`- 이름 · 값`으로 적은 줄의 값."""
    (value,) = re.findall(rf"^- {re.escape(name)} · (.+)$", body, re.MULTILINE)
    return str(value)


def read_facts(head: dict[str, Any], body: str) -> list[tuple[str, str]]:
    """콘티에 넘길 (ref, text). 표의 모든 행을 읽고 하나라도 양식과 다르면 실패한다."""
    ref = DocumentRef(document_id=head["document_id"], version=head["version"])
    known = {e["evidence_id"] for e in head["evidence_refs"]}
    table = body.split("\n| ref | text | 원문 근거 ID |\n", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in table.splitlines()[1:] if line]  # 첫 줄은 구분선
    facts = []
    for n, line in enumerate(rows, start=1):
        number, text, evidence = line.removeprefix("| ").removesuffix(" |").split(" | ")
        assert number == ref.fact(n)
        assert set(evidence.split(", ")) <= known
        facts.append((number, text))
    return facts


def test_template_has_exactly_the_fields_of_the_schema() -> None:
    head, _ = split(TIL / "til-template-v2.2.md")
    assert head.keys() == FRONTMATTER["properties"].keys() == set(FRONTMATTER["required"])
    for name in ("source_refs", "evidence_refs", "learning_records"):
        assert head[name][0].keys() == set(FRONTMATTER["properties"][name]["items"]["required"])


def test_document_follows_the_template(document: tuple[dict[str, Any], str]) -> None:
    head, body = document
    assert accepts(FRONTMATTER, head)
    # 자리표시자와 작성 안내가 남지 않았다. 대괄호는 근거에만 쓴다
    assert "[" not in re.sub(r"\[EV-\d+(, EV-\d+)*\]", "", body) and "<!--" not in body
    titles = r"^#{2,3} (?!질문 · )(?!.*\(선택\)).+$"  # 질문 제목과 선택 항목은 문서마다 다르다
    _, template = split(TIL / "til-template-v2.2.md")
    expected = re.findall(titles, template.split("-->\n", 1)[1], re.MULTILINE)
    assert re.findall(titles, body, re.MULTILINE) == expected
    # 접두어가 있어 질문이 고정 제목과 같아도 구분된다
    assert "\n## 질문 · [함께 답할 질문 하나]\n" in template
    assert re.findall(r"^## 질문 · (.+)$", body, re.MULTILINE) == [head["question"]]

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


def test_document_becomes_storyboard_input(document: tuple[dict[str, Any], str]) -> None:
    head, body = document
    ref = DocumentRef(document_id=head["document_id"], version=head["version"])
    data = PilotInput(
        topic=item(body, "topic"),
        answer=item(body, "answer"),
        visual_requirement=item(body, "visual_requirement"),
        persona=Persona(speaker_id="doldori", guide="지침"),
        sources=[Source(ref=number, text=text) for number, text in read_facts(head, body)],
    )
    assert data.missing() == []
    assert (data.topic, item(body, "til_version")) == (head["question"], ref.key)
    assert item(body, "한 줄 답").startswith(f"{data.answer} [EV-")


def test_refined_facts_are_all_handed_over() -> None:
    assert read_facts(*split(refined())) == [
        ("TIL-DOC-002@1#1", "볼륨에 쓴 파일은 남는다."),
        ("TIL-DOC-002@1#2", "컨테이너에 쓴 파일은 없어진다."),
    ]


def test_every_fact_row_is_read() -> None:
    head, body = split(SAMPLE)
    facts = read_facts(head, body)
    # 예시의 사실은 5개다. 함수가 돌려준 값으로 기대값을 정하면 빠진 행을 알 수 없다
    assert [number for number, _ in facts] == [f"TIL-DOC-001@1#{n}" for n in range(1, 6)]
    assert all(f"\n| {number} | {text} | EV-" in body for number, text in facts)
    # 마지막 행에 근거가 두 개여도 빠뜨리지 않는다
    two, count = re.subn(r"(\| \S+#5 \| .+ \|) EV-02 \|", r"\1 EV-01, EV-02 |", body)
    assert count == 1
    assert read_facts(head, two) == facts


@pytest.mark.parametrize(
    ("row", "changed"),
    [
        (r"(\| \S+#5 \| .+ \|) EV-02 \|", r"\1 EV-02, EV-99 |"),  # 등록하지 않은 근거
        (r"(\| \S+#5 \| .+ \|) EV-02 \|", r"\1 없음 |"),
        (r"\| \S+#3 \| .+\n", ""),  # 빠진 행
    ],
)
def test_wrong_fact_row_is_refused(row: str, changed: str) -> None:
    head, body = split(SAMPLE)
    body, count = re.subn(row, changed, body)
    assert count == 1
    with pytest.raises(AssertionError):
        read_facts(head, body)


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

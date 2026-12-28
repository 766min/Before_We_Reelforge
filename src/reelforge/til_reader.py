"""P04와 P05의 load_til. 채택한 정제본이 그대로인지 다시 확인하고 콘티에 쓸 값만 읽는다."""

import re
from collections.abc import Callable
from dataclasses import dataclass

from adapters import adoptions
from adapters.db import connect
from common.exceptions import ManualRequiredError
from ports.files import FileStore
from storyboard.pilot import Source

from .adoption_ids import basis_of
from .adoption_node import Evidence, _blocked, basis_sha256
from .contracts.documents import DocumentRef
from .state import State
from .storyboard_node import AdoptedTil

# docs/til/til-template-v2.2.md의 "콘티 인계용 공통 학습 자료"
SECTION = re.compile(r"^## 콘티 인계용 공통 학습 자료\n(.*?)(?=^#{1,2} |\Z)", re.M | re.S)
ROW = re.compile(r"\| (\S+) \| ((?:(?! \| ).)+) \| EV-[0-9]{2,}(?:, EV-[0-9]{2,})* \|")


@dataclass(frozen=True)
class TilReader:
    """StoryboardNode에 load_til로 넣는다.

    read: AdoptionNode에 넣는 것과 같은 함수. 부를 때마다 지금의 근거를 새로 읽는다.
    """

    read: Callable[[str, DocumentRef], Evidence | None]
    files: FileStore

    def __call__(self, s: State) -> AdoptedTil:
        document_id, _, version = s["normalized_ref"].partition("@")
        ref = DocumentRef(document_id=document_id, version=int(version))
        evidence = self.read(s["run_id"], ref)
        with connect() as conn:
            record = adoptions.latest(conn, ref)
        if (
            evidence is None
            or record is None
            or not record.matches(
                evidence.assessment,
                evidence.current,
                evaluated_sha256=evidence.evaluated_sha256,
                first=evidence.first,
                comparison=evidence.comparison,
            )
            or basis_of(record) != basis_sha256(evidence)
            # 이전 판 비교처럼 위 검사에 없는 조건이 있어 채택할 때의 필수 검사를 다시 한다
            or _blocked(s["run_id"], ref, evidence)
        ):
            raise ManualRequiredError(f"채택한 뒤 결정이나 근거가 바뀐 정제본입니다: {ref.key}")
        # 원문이 모두 ALLOWED인 것은 _blocked가 확인했다
        text = self.files.read_til(evidence.current.drive_file_id, record.sha256, "ALLOWED")
        return _parse(ref, record.sha256, text)


def _parse(ref: DocumentRef, sha256: str, text: str) -> AdoptedTil:
    sections = SECTION.findall(text.replace("\r\n", "\n"))
    lines = [line for line in "\n".join(sections).split("\n") if line.strip()]
    listed = [line for line in lines if line.startswith("- ")]
    values = dict(re.findall(r"^- (\w+) · (.+)$", "\n".join(listed), re.M))
    # 목록이 아닌 줄은 모두 표로 본다. 읽지 못한 줄을 건너뛰면 내용이 조용히 빠진다
    # 표의 앞 두 줄은 머리글이다
    rows = [ROW.fullmatch(line) for line in lines if not line.startswith("- ")][2:]
    if (
        len(sections) != 1
        or len(values) != len(listed)  # 같은 항목이 두 번이거나 모양이 다른 줄
        or values.keys() != {"topic", "answer", "visual_requirement", "til_version"}
        or values["til_version"] != ref.key
        or not rows
        or [row and row[1] for row in rows] != [ref.fact(n) for n in range(1, len(rows) + 1)]
    ):
        raise ManualRequiredError(f"정제본에서 콘티에 쓸 자료를 읽을 수 없습니다: {ref.key}")
    facts = tuple(Source(ref=row[1], text=row[2].replace(r"\|", "|")) for row in rows if row)
    return AdoptedTil(
        ref, sha256, values["topic"], values["answer"], values["visual_requirement"], facts
    )

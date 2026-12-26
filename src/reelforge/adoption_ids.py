"""TIL 채택 결정의 ID를 만들고 근거 해시를 꺼낸다. H00과 채택 기록이 함께 쓴다."""

import re

from pydantic import TypeAdapter, ValidationError

from common.exceptions import FatalError

from .contracts.adoption import TilAdoption
from .contracts.base import Sha256


def system_id(
    *,
    run_id: str,
    document_id: str,
    version: int,
    evaluation_id: str,
    sha256: str,
    basis_sha256: str,
) -> str:
    """자동 채택의 adoption_id. 근거 해시까지 넣어 근거만 바뀐 재시도를 다른 기록으로 구분한다."""
    return _join(run_id, document_id, version, evaluation_id, sha256, basis_sha256)


def request_id(
    *,
    run_id: str,
    normalized_ref: str,
    evaluation_id: str,
    sha256: str,
    basis_sha256: str,
    review_round: int,
) -> str:
    """H00의 요청 번호. 관리자 결정의 adoption_id로 그대로 쓴다."""
    return _join(run_id, "H00", normalized_ref, evaluation_id, sha256, basis_sha256, review_round)


def basis_of(record: TilAdoption) -> str:
    """결정할 때 본 근거 해시. ID가 기록의 내용과 맞지 않으면 FatalError를 낸다.

    형식만 본다. 부르는 쪽은 matches()와 함께, 이 값이 새로 계산한 근거 해시와 같은지 확인한다.
    """
    *_, basis, round_ = "", *record.adoption_id.split(":")
    if record.actor == "SYSTEM":
        basis = round_
        expected = system_id(
            run_id=record.run_id,
            document_id=record.document_id,
            version=record.version,
            evaluation_id=record.evaluation_id,
            sha256=record.sha256,
            basis_sha256=basis,
        )
    else:
        expected = request_id(
            run_id=record.run_id,
            normalized_ref=record.key,
            evaluation_id=record.evaluation_id,
            sha256=record.sha256,
            basis_sha256=basis,
            review_round=int(round_) if re.fullmatch(r"[0-9]{1,9}", round_) else 0,
        )
    try:
        TypeAdapter(Sha256).validate_python(basis)
    except ValidationError:
        expected = ""
    if record.adoption_id != expected:
        # ID에는 밖에서 온 값이 섞일 수 있어 문서와 버전만 알린다
        raise FatalError(f"채택 ID가 기록의 내용과 맞지 않습니다: {record.key}")
    return basis


def _join(*parts: str | int) -> str:
    # 값에 든 ':'을 바꿔 두지 않으면 서로 다른 결정의 ID가 같아질 수 있다
    return ":".join(str(part).replace("%", "%25").replace(":", "%3A") for part in parts)

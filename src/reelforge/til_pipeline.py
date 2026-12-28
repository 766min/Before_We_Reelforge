"""P01(RefineNode)·P02(ReviewNode) 조립 팩토리.

LoadTopic, TilPreflight, RefineNode, ReviewNode를 같은 설정과 승인 목적지 아래 묶어
그래프에 넣을 노드를 만든다. 작성 모델과 평가 모델이 같거나 승인되지 않은 전송 대상이면
호출 전에 FatalError로 멈춘다.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from adapters import documents, resources, uploads
from adapters.documents import Issued
from adapters.llm import LangChainGenerator
from adapters.tracing import Step
from adapters.uploads import Source
from common.config import require
from common.exceptions import FatalError
from ports.files import FileStore
from ports.llm import TextGenerator

from .graph import Node
from .preflight import TilPreflight
from .raw_topic import LoadTopic
from .refine_node import RefineModel, RefineNode
from .review_node import ReviewNode

Tier = Literal["LUNA", "SOL", "TERA"]


@dataclass(frozen=True)
class ModelBinding:
    """외부 AI 호출 객체와 전송 검사·독립 평가 확인에 쓸 이름 정보.

    이름이 실제 모델과 맞도록 model_from_env처럼 같은 설정에서 함께 채워야 한다.
    """

    llm: TextGenerator
    model_name: str
    service: str
    project: str


@dataclass(frozen=True)
class TilNodes:
    """같은 원문 로더와 전송·저장 전 검사를 공유하는 P01/P02 조립 결과."""

    load: LoadTopic
    preflight: TilPreflight
    refine: RefineNode
    review: ReviewNode

    def as_graph_nodes(self) -> dict[str, Node]:
        """build_graph에 넣을 P01/P02 노드 매핑."""
        return {"P01": self.refine, "P02": self.review}


def _require_token(value: str, label: str) -> None:
    if not re.fullmatch(r"\S+", value):
        raise FatalError(f"{label} 값을 확인하세요.")


def model_from_env(
    tier: Tier,
    *,
    project: str,
    trace: Step | None = None,
    make_llm: Callable[..., TextGenerator] = LangChainGenerator,
) -> ModelBinding:
    """LangChainGenerator(tier, trace=trace)와 같은 환경변수에서 ModelBinding을 만든다.

    trace 기본값은 None이라 Langfuse 기록을 암묵적으로 켜지 않는다.
    """
    _require_token(project, "AI 프로젝트")
    service = require("LLM_PROVIDER")
    model_name = require(f"LLM_MODEL_{tier}")
    _require_token(service, "AI 제공자")
    _require_token(model_name, "AI 모델 이름")
    llm = make_llm(tier, trace=trace)
    return ModelBinding(llm=llm, model_name=model_name, service=service, project=project)


def build_til_nodes(
    *,
    files: FileStore,
    drafts_folder_id: str,
    runtime_folder: Path,
    category: Callable[[str], str],
    contributor: Callable[[str], str],
    author: ModelBinding,
    evaluator: ModelBinding,
    approved_destinations: frozenset[tuple[str, str]],
    find_source: Callable[[str, str, str], Source | None] = uploads.find,
    read_document: Callable[[str, int], Issued | None] = documents.read,
    read_resource: Callable[[str], resources.Record | None] = resources.read,
    allow_decider: Callable[[Source], bool] | None = None,
) -> TilNodes:
    """LoadTopic + TilPreflight + RefineNode + ReviewNode를 한 번에 조립한다.

    allow_decider를 생략하면 TilPreflight의 기본값(올린 사람과 결정한 사람이 같은 경우만 허용)을
    그대로 쓴다.

    주의: LoadTopic은 주입한 find_source가 아니라 uploads.find를 직접 부른다. 시험이나 대체
    환경에서 custom find_source를 넘길 때는 uploads.find도 같은 원문 저장소를 보도록 맞춰야 한다.
    """
    _require_token(drafts_folder_id, "정제본 Drive 폴더 ID")
    for role, binding in (("작성", author), ("평가", evaluator)):
        _require_token(binding.model_name, f"{role} 모델 이름")
        _require_token(binding.service, f"{role} AI 제공자")
        _require_token(binding.project, f"{role} AI 프로젝트")
    if author.model_name.casefold() == evaluator.model_name.casefold():
        raise FatalError("초안을 쓴 모델로 평가할 수 없습니다.")
    if (author.service, author.project) not in approved_destinations or (
        evaluator.service,
        evaluator.project,
    ) not in approved_destinations:
        raise FatalError("승인되지 않은 외부 AI 전송 대상입니다.")

    loader = LoadTopic(files=files, category=category, contributor=contributor)
    if allow_decider is None:
        preflight = TilPreflight(
            destinations=approved_destinations,
            find_source=find_source,
            read_document=read_document,
            read_resource=read_resource,
        )
    else:
        preflight = TilPreflight(
            destinations=approved_destinations,
            find_source=find_source,
            read_document=read_document,
            read_resource=read_resource,
            allow_decider=allow_decider,
        )
    refine = RefineNode(
        load=loader,
        check=preflight.refine,
        model=RefineModel(author.llm, author.service, author.project),
        may_save=preflight.may_save,
        files=files,
        folder_id=drafts_folder_id,
        folder=runtime_folder,
    )
    review = ReviewNode(
        refine=refine,
        check=preflight.review,
        model=RefineModel(evaluator.llm, evaluator.service, evaluator.project),
        author=author.model_name,
        evaluator=evaluator.model_name,
    )
    return TilNodes(load=loader, preflight=preflight, refine=refine, review=review)


def build_til_nodes_from_env(
    *,
    files: FileStore,
    drafts_folder_id: str,
    runtime_folder: Path,
    category: Callable[[str], str],
    contributor: Callable[[str], str],
    author_project: str,
    evaluator_project: str,
    approved_destinations: frozenset[tuple[str, str]],
    author_tier: Tier = "TERA",
    evaluator_tier: Tier = "SOL",
    author_trace: Step | None = None,
    evaluator_trace: Step | None = None,
    make_llm: Callable[..., TextGenerator] = LangChainGenerator,
    find_source: Callable[[str, str, str], Source | None] = uploads.find,
    read_document: Callable[[str, int], Issued | None] = documents.read,
    read_resource: Callable[[str], resources.Record | None] = resources.read,
    allow_decider: Callable[[Source], bool] | None = None,
) -> TilNodes:
    """아키텍처 기본 배정(P01=TERA, P02=SOL)으로 환경변수에서 모델을 만들어 조립한다."""
    author = model_from_env(
        author_tier, project=author_project, trace=author_trace, make_llm=make_llm
    )
    evaluator = model_from_env(
        evaluator_tier, project=evaluator_project, trace=evaluator_trace, make_llm=make_llm
    )
    return build_til_nodes(
        files=files,
        drafts_folder_id=drafts_folder_id,
        runtime_folder=runtime_folder,
        category=category,
        contributor=contributor,
        author=author,
        evaluator=evaluator,
        approved_destinations=approved_destinations,
        find_source=find_source,
        read_document=read_document,
        read_resource=read_resource,
        allow_decider=allow_decider,
    )

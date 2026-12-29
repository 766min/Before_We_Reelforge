"""실제 단계를 실행 그래프로 조립한다. 지금은 A01부터 TIL 채택(ADOPT·H00)까지 잇는다."""

from typing import Any, NoReturn

from langgraph.checkpoint.base import BaseCheckpointSaver

from adapters import original_comparisons
from adapters.db import connect
from common.exceptions import ManualRequiredError, RetryableError

from .adoption_evidence import AdoptionEvidenceReader, _parse_stored
from .adoption_node import AdoptionNode, _ref
from .contracts.adoption import AdoptionSource, OriginalComparison
from .contracts.documents import StoredTil
from .graph import NODES, Node, Update, build_graph
from .intake_node import IntakeNode
from .original_comparison import Result
from .original_judge import OriginalJudge, _refs
from .runs import Build, Graph
from .state import State
from .til_pipeline import TilNodes


def _read_comparison(
    first: StoredTil, sources: tuple[AdoptionSource, ...]
) -> OriginalComparison | None:
    with connect() as conn:
        return original_comparisons.latest(conn, first, sources)


def _save_comparison(run_id: str, result: Result, evaluator: str) -> None:
    saving = False
    try:
        with connect() as conn:
            original_comparisons.save(conn, run_id=run_id, result=result, evaluator=evaluator)
            saving = True
    except ManualRequiredError:
        # 저장 직전 커밋 결과가 불분명한 경우만 재시도해 이미 저장된 행을 재사용한다
        if saving:
            raise RetryableError("원문 비교 기록이 저장됐는지 알 수 없습니다.") from None
        raise


def til_build(til: TilNodes, *, config_rev: str, compare_originals: bool = True) -> Build:
    """runs의 start, answer, proceed에 넣는 build.

    config_rev: til을 만든 설정의 버전. runs가 다른 설정으로 시작한 실행을 막는다.
    compare_originals: True이면 P02가 READY를 돌려준 뒤 원문 비교를 한 번 실행해 저장한다.
    채택한 뒤의 단계는 아직 잇지 않아 P04에서 멈춘다. 이은 뒤 proceed로 이어 갈 수 있다.
    """
    # 정제할 때와 다른 파일이나 공유 기준으로 채택하지 않게 P01·P02의 것을 그대로 쓴다
    evidence = AdoptionEvidenceReader(
        files=til.load.files,
        allow_decider=til.preflight.allow_decider,
        read_comparison=_read_comparison,
    )
    adoption = AdoptionNode(evidence)
    judge = OriginalJudge(
        reader=evidence,
        destinations=til.preflight.destinations,
        model=til.review.model,
        author=til.review.author,
        evaluator=til.review.evaluator,
    )

    def review(s: State) -> Update:
        update = til.review(s)
        raw_ref = update.get("normalized_ref")
        if compare_originals and update.get("til_status") == "READY" and raw_ref:
            ref = _ref(raw_ref)
            current, content = evidence._read_stored_til(ref)
            _, parsed = _parse_stored(ref, content)
            first, first_content = evidence._read_first(ref, current, content)
            _, first_parsed = _parse_stored(first, first_content)
            if set(_refs(parsed)) == set(_refs(first_parsed)):
                sources = evidence._read_sources(parsed)
                if _read_comparison(first, tuple(row.source for row in sources)) is None:
                    result = judge(ref)
                    if result is not None:
                        _save_comparison(s["run_id"], result, til.review.evaluator)
        return update

    nodes: dict[str, Node] = {
        **dict.fromkeys(NODES, _not_connected),
        "A01": IntakeNode(),
        **til.as_graph_nodes(),
        "P02": review,
    }

    def build(checkpointer: BaseCheckpointSaver[Any]) -> Graph:
        graph = build_graph(
            nodes,
            judge=_not_connected,
            can_override=_not_connected,
            can_produce=_not_connected,
            reevaluated=_not_connected,
            check_adoption=adoption.check,
            save_adoption=adoption.save,
            checkpointer=checkpointer,
        )
        return graph.with_config({"metadata": {"config_rev": config_rev}})

    return build


def _not_connected(*_: object) -> NoReturn:
    raise RetryableError("아직 연결하지 않은 단계입니다.")

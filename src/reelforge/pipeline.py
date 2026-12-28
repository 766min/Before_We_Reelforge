"""실제 단계를 실행 그래프로 조립한다. 지금은 A01부터 TIL 채택(ADOPT·H00)까지 잇는다."""

from typing import Any, NoReturn

from langgraph.checkpoint.base import BaseCheckpointSaver

from common.exceptions import RetryableError

from .adoption_evidence import AdoptionEvidenceReader
from .adoption_node import AdoptionNode
from .graph import NODES, Node, build_graph
from .intake_node import IntakeNode
from .runs import Build, Graph
from .til_pipeline import TilNodes


def til_build(til: TilNodes, *, config_rev: str) -> Build:
    """runs의 start, answer, proceed에 넣는 build.

    config_rev: til을 만든 설정의 버전. runs가 다른 설정으로 시작한 실행을 막는다.
    채택한 뒤의 단계는 아직 잇지 않아 P04에서 멈춘다. 이은 뒤 proceed로 이어 갈 수 있다.
    """
    adoption = AdoptionNode(
        # 정제할 때와 다른 파일이나 공유 기준으로 채택하지 않게 P01·P02의 것을 그대로 쓴다
        AdoptionEvidenceReader(files=til.load.files, allow_decider=til.preflight.allow_decider)
    )
    nodes: dict[str, Node] = {
        **dict.fromkeys(NODES, _not_connected),
        "A01": IntakeNode(),
        **til.as_graph_nodes(),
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

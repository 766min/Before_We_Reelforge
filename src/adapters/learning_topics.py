"""등록된 학습 대주제. 대주제는 공개 메타데이터이고 원문 본문은 담지 않는다."""

from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from common.exceptions import FatalError

from .db import connect

CATEGORY_CODES: dict[str, str] = {
    "docker": "DOC",
    "agent-design": "AGT",
    "langgraph": "LG",
    "rag": "RAG",
    "testing": "TST",
    "n8n": "N8N",
    "cicd": "CICD",
    "streamlit": "STL",
}
CATEGORIES: tuple[str, ...] = tuple(CATEGORY_CODES)
_CATEGORY_ORDER = {category: index for index, category in enumerate(CATEGORIES)}


class TopicNotFound(FatalError):
    """등록된 대주제를 찾지 못했다."""


class InvalidTopic(FatalError):
    """대주제 형식이 규칙에 맞지 않는다."""


@dataclass(frozen=True)
class Topic:
    topic_id: str
    category: str


def validate_category(category: str) -> str:
    """대주제를 검사해 앞뒤 공백을 정리한 값을 돌려준다."""
    if "\x00" in category:
        raise InvalidTopic("등록된 대주제를 확인하세요.")
    cleaned = category.strip()
    if cleaned not in CATEGORY_CODES:
        raise InvalidTopic("등록된 대주제를 확인하세요.")
    return cleaned


def list_topics() -> list[Topic]:
    with connect() as conn:
        rows = conn.execute("select topic_id, category from learning_topics").fetchall()
    return sorted(
        (Topic(*row) for row in rows),
        key=lambda topic: (
            _CATEGORY_ORDER.get(topic.category, len(_CATEGORY_ORDER)),
            topic.topic_id,
        ),
    )


def find(topic_id: str) -> Topic:
    with connect() as conn:
        return get(conn, topic_id)


def get(conn: Connection[tuple[Any, ...]], topic_id: str) -> Topic:
    if "\x00" in topic_id or not topic_id.strip():
        raise InvalidTopic("등록된 대주제를 확인하세요.")
    row = conn.execute(
        "select topic_id, category from learning_topics where topic_id = %s",
        (topic_id,),
    ).fetchone()
    if row is None:
        raise TopicNotFound("등록된 대주제를 찾을 수 없습니다.")
    return Topic(*row)

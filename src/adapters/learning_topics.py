"""등록된 학습 질문. 질문 문구와 대주제는 공개 메타데이터이고 원문 본문은 담지 않는다."""

from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from common.exceptions import FatalError

from .db import connect

CATEGORIES = frozenset(
    ("docker", "agent-design", "langgraph", "rag", "testing", "n8n", "cicd", "streamlit")
)


class TopicNotFound(FatalError):
    """등록된 학습 질문을 찾지 못했다."""


class InvalidTopic(FatalError):
    """질문 문구, 질문 ID, 대주제 형식이 규칙에 맞지 않는다."""


class TopicConflict(FatalError):
    """같은 질문이 이미 다른 대주제로 등록돼 있다."""


@dataclass(frozen=True)
class Topic:
    topic_id: str
    question: str
    category: str


def validate_new(question: str, category: str) -> tuple[str, str]:
    """새 질문과 대주제를 검사해 앞뒤 공백을 정리한 값을 돌려준다."""
    if "\x00" in question or "\x00" in category:
        raise InvalidTopic("질문과 등록된 대주제를 확인하세요.")
    cleaned = question.strip()
    if not cleaned or len(cleaned) > 500 or category not in CATEGORIES:
        raise InvalidTopic("질문과 등록된 대주제를 확인하세요.")
    return cleaned, category


def list_topics() -> list[Topic]:
    with connect() as conn:
        rows = conn.execute(
            "select topic_id, question, category from learning_topics order by question, topic_id"
        ).fetchall()
    return [Topic(*row) for row in rows]


def find(topic_id: str) -> Topic:
    with connect() as conn:
        return get(conn, topic_id)


def get(conn: Connection[tuple[Any, ...]], topic_id: str) -> Topic:
    if "\x00" in topic_id or not topic_id.strip():
        raise InvalidTopic("등록된 질문 번호를 확인하세요.")
    row = conn.execute(
        "select topic_id, question, category from learning_topics where topic_id = %s",
        (topic_id,),
    ).fetchone()
    if row is None:
        raise TopicNotFound("등록된 질문을 찾을 수 없습니다.")
    return Topic(*row)


def create(conn: Connection[tuple[Any, ...]], question: str, category: str) -> Topic:
    cleaned, valid_category = validate_new(question, category)
    row = conn.execute(
        "insert into learning_topics (question, category) values (%s, %s)"
        " on conflict (question) do nothing returning topic_id, question, category",
        (cleaned, valid_category),
    ).fetchone()
    if row is not None:
        return Topic(*row)
    existing = conn.execute(
        "select topic_id, question, category from learning_topics where question = %s",
        (cleaned,),
    ).fetchone()
    if existing is None:
        raise FatalError("등록한 질문을 다시 읽지 못했습니다.")
    if existing[2] != valid_category:
        raise TopicConflict("이미 다른 대주제로 등록된 질문입니다.")
    return Topic(*existing)

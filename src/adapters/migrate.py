"""DB의 표를 만들고 바꾼다. 표를 추가하는 방법은 docs/database.md에 있다."""

from hashlib import sha256
from pathlib import Path

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver

from common.exceptions import FatalError

from .checkpoint import open_locked
from .db import failure
from .settings import LOCK_TIMEOUT

FOLDER = Path(__file__).parent / "migrations"


def run() -> list[str]:
    """아직 적용하지 않은 파일을 번호 순서대로 적용하고 그 이름을 돌려준다. 다시 실행해도 된다.

    파일마다 따로 저장한다. 하나가 실패하면 그 파일만 취소되고 앞의 파일은 남는다.
    """
    files = _files()
    done = []
    with open_locked("schema_migrations", "다른 곳에서 표를 만드는 중입니다.") as conn:
        conn.execute(
            "create table if not exists schema_migrations ("
            " name text primary key,"
            " sha256 text not null,"
            " applied_at timestamptz not null default now())"
        )
        applied = conn.execute(
            "select name, sha256 from schema_migrations order by name"
        ).fetchall()
        for index, row in enumerate(applied):
            if index >= len(files) or (row["name"], row["sha256"]) != files[index][:2]:
                name = row["name"]
                raise FatalError(
                    f"DB에 적용한 파일과 지금 파일이 다릅니다: {name}. docs/database.md를 보세요."
                )
        for name, digest, sql in files[len(applied) :]:
            try:
                with conn.transaction():
                    conn.execute(LOCK_TIMEOUT)
                    # 여러 문장을 한 번에 보내려면 준비된 문장으로 만들지 않아야 한다
                    conn.execute(sql, prepare=False)
                    conn.execute(
                        "insert into schema_migrations (name, sha256) values (%s, %s)",
                        (name, digest),
                    )
            except psycopg.Error as error:
                kind = failure(error)
                raise type(kind)(f"{name}을 적용하지 못했습니다. {kind}") from None
            done.append(name)
        # LangGraph의 표는 라이브러리가 버전을 따로 관리하고, 트랜잭션 안에서는 만들 수 없다
        PostgresSaver(conn).setup()
    return done


def _files() -> list[tuple[str, str, bytes]]:
    """(이름, 해시, SQL). 번호가 0001부터 빠짐없이 하나씩 있어야 한다."""
    files = []
    for number, path in enumerate(sorted(FOLDER.glob("*.sql")), start=1):
        if not path.name.startswith(f"{number:04d}_"):
            raise FatalError(f"파일 번호가 겹치거나 빠졌습니다: {path.name}")
        # read_text가 줄바꿈을 맞춰 줘서 Windows와 컨테이너에서 해시가 같다
        sql = path.read_text(encoding="utf-8").encode()
        files.append((path.name, sha256(sql).hexdigest(), sql))
    return files


if __name__ == "__main__":
    names = run()
    print(f"DB 준비 완료. 새로 적용한 파일: {', '.join(names) or '없음'}")

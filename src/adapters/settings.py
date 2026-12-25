"""앱 전체 설정을 DB에 저장한다. 비밀번호, 키, 토큰은 넣지 않는다."""

from .db import connect


def setup() -> None:
    """표를 만든다. 배포할 때 한 번만 실행한다."""
    with connect() as conn:
        conn.execute(
            "create table if not exists app_settings ("
            " key text primary key,"
            " value text not null,"
            " updated_by text not null,"
            " updated_at timestamptz not null default now())"
        )


def read(key: str) -> str | None:
    with connect() as conn:
        row = conn.execute("select value from app_settings where key = %s", (key,)).fetchone()
    return row[0] if row else None


def write(key: str, value: str, updated_by: str) -> None:
    with connect() as conn:
        conn.execute(
            "insert into app_settings (key, value, updated_by) values (%s, %s, %s)"
            " on conflict (key) do update set value = excluded.value,"
            " updated_by = excluded.updated_by, updated_at = now()",
            (key, value, updated_by),
        )


def advance(key: str, value: str, updated_by: str) -> bool:
    """저장된 값보다 뒤일 때만 바꾼다. 여러 프로세스가 같은 값으로 불러도 하나만 True를 받는다."""
    with connect() as conn:
        changed = conn.execute(
            "insert into app_settings as old (key, value, updated_by) values (%s, %s, %s)"
            " on conflict (key) do update set value = excluded.value,"
            " updated_by = excluded.updated_by, updated_at = now()"
            ' where old.value collate "C" < excluded.value collate "C"',
            (key, value, updated_by),
        )
        return changed.rowcount == 1


if __name__ == "__main__":
    setup()
    print("앱 설정 표 준비 완료")

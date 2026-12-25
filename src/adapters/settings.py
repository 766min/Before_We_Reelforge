"""앱 전체 설정을 DB에 저장한다. 비밀번호, 키, 토큰은 넣지 않는다."""

from .db import connect

# 표 잠금을 끝없이 기다리면 관리자 API와 스케줄러가 멈춘다. 넘으면 저장 없이 RetryableError가 난다
LOCK_TIMEOUT = "set local lock_timeout = '5s'"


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
        conn.execute(LOCK_TIMEOUT)
        conn.execute(
            "insert into app_settings (key, value, updated_by) values (%s, %s, %s)"
            " on conflict (key) do update set value = excluded.value,"
            " updated_by = excluded.updated_by, updated_at = now()",
            (key, value, updated_by),
        )


def advance(key: str, value: str, updated_by: str, *, given: tuple[str, str, str]) -> bool:
    """저장된 값보다 뒤일 때만 바꾼다. 여러 프로세스가 같은 값으로 불러도 하나만 True를 받는다.

    given은 (다른 키, 있어야 할 값, 저장된 값이 없을 때 쓰는 값)이고, 값이 다르면 바꾸지 않는다.
    """
    other, expected, default = given
    with connect() as conn:
        conn.execute(LOCK_TIMEOUT)
        # 먼저 잠가 다른 키의 변경과 순서를 정한다. 아직 없는 행은 행 잠금으로 막을 수 없다
        conn.execute("lock table app_settings in share row exclusive mode")
        changed = conn.execute(
            "insert into app_settings as old (key, value, updated_by) select %s, %s, %s"
            " where coalesce((select nullif(value, '') from app_settings where key = %s), %s) = %s"
            " on conflict (key) do update set value = excluded.value,"
            " updated_by = excluded.updated_by, updated_at = now()"
            ' where old.value collate "C" < excluded.value collate "C"',
            (key, value, updated_by, other, default, expected),
        )
        return changed.rowcount == 1


if __name__ == "__main__":
    setup()
    print("앱 설정 표 준비 완료")

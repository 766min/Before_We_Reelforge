-- 읽고 쓰는 코드는 adapters/users.py에 있다. 비밀번호와 토큰의 원문은 저장하지 않는다
create table users (
    user_id text primary key check (user_id ~ '^[a-z0-9_-]{2,30}$'),
    password_hash text not null,
    role text not null check (role in ('USER', 'ADMIN')),
    created_at timestamptz not null default now()
);

create table login_sessions (
    token_hash text primary key,
    user_id text not null references users,
    expires_at timestamptz not null
);

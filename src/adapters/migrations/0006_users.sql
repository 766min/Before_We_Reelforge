-- 읽고 쓰는 코드는 adapters/users.py에 있다. 비밀번호와 토큰의 원문은 저장하지 않는다
create table users (
    user_id text primary key,
    email text not null unique check (email = lower(email)),
    password_hash text,
    google_sub text unique,
    -- 비어 있으면 관리자의 승인을 기다리는 중이다
    role text check (role in ('USER', 'ADMIN')),
    created_at timestamptz not null default now(),
    check (num_nonnulls(password_hash, google_sub) = 1)
);

create table login_sessions (
    token_hash text primary key,
    user_id text not null references users,
    expires_at timestamptz not null
);

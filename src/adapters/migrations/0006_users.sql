-- 읽고 쓰는 코드는 adapters/users.py에 있다. 비밀번호와 토큰의 원문은 저장하지 않는다
create table users (
    user_id text primary key,
    email text not null unique check (email = lower(email)),
    password_hash text,
    google_sub text unique,
    -- 가입한 사람에게만 보이는 코드. 관리자가 본인에게 받아 넣으면 비운다. 구글 계정은 처음부터 비어 있다
    verify_code text,
    -- 비어 있으면 관리자의 승인을 기다리는 중이다
    role text check (role in ('USER', 'ADMIN')),
    created_at timestamptz not null default now(),
    check (num_nonnulls(password_hash, google_sub) = 1),
    check (role is null or verify_code is null)
);

-- 역할을 바꾼 기록. 고치거나 지우지 않는다
create table role_changes (
    change_id bigint generated always as identity primary key,
    user_id text not null references users,
    old_role text,
    new_role text,
    changed_by text not null,  -- 관리자의 user_id. 명령으로 바꾸면 'command'
    changed_at timestamptz not null default now()
);

create table login_sessions (
    token_hash text primary key,
    user_id text not null references users,
    expires_at timestamptz not null
);

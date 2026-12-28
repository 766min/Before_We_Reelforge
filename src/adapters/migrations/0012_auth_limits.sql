create table auth_limits (
    bucket text primary key,
    attempts integer not null,
    expires_at timestamptz not null
);
create index auth_limits_expiry on auth_limits (expires_at);

create table signup_codes (
    email_hash text primary key,
    code_hash text not null,
    expires_at timestamptz not null
);
create index signup_codes_expiry on signup_codes (expires_at);

-- 기존 비밀번호 계정은 다음 로그인에서 이메일을 확인한다.
alter table users add column email_verified boolean not null default false;
update users set email_verified = true where google_sub is not null;
delete from login_sessions where user_id in (select user_id from users where not email_verified);

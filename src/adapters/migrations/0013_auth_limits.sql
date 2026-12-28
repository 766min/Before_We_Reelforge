-- 메일을 받을 수 없는 형식이 있으면 계정·세션을 변경하지 않고 전환을 중단한다.
lock table users in share row exclusive mode;
do $guard$
begin
    if exists (
        select 1 from users where password_hash is not null and (
            length(email) > 254 or email collate "C" !~
            $mail$^[A-Za-z0-9_!#$%&'*+/=?^{}|~-]+([.][A-Za-z0-9_!#$%&'*+/=?^{}|~-]+)*@[A-Za-z0-9-]+([.][A-Za-z0-9-]+)+$$mail$
        )
    ) then
        raise exception 'Unsupported account email format. See docs/login.md before migration.';
    end if;
end
$guard$;

create table auth_limits (
    bucket text primary key,
    attempts integer not null,
    expires_at timestamptz not null
);
create index auth_limits_expiry on auth_limits (expires_at);

create table signup_codes (
    email_hash text primary key,
    code_hash text not null,
    delivery text not null check (delivery in ('pending', 'accepted', 'unknown')),
    expires_at timestamptz not null
);
create index signup_codes_expiry on signup_codes (expires_at);

-- 기존 비밀번호 계정은 다음 로그인에서 이메일을 확인한다.
alter table users add column email_verified boolean not null default false;
update users set email_verified = true where google_sub is not null;
delete from login_sessions where user_id in (select user_id from users where not email_verified);

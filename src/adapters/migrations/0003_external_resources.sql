-- shortcut: run_id에 외래키가 없다. workflow_runs를 만드는 이슈에서 추가한다
create table external_resources (
    resource_id text primary key,
    run_id text,
    provider text not null,
    resource_type text not null,
    operation_key text not null unique,
    status text not null check (status in ('PENDING', 'SENT', 'DONE', 'UNKNOWN')),
    claimed_by text,
    claim_expires_at timestamptz,
    sent_at timestamptz,
    external_id text,
    parent_id text,
    url text,
    content_hash text,
    version integer check (version >= 1),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    check (status not in ('PENDING', 'SENT')
        or (claimed_by is not null and claim_expires_at is not null)),
    check (status <> 'PENDING' or sent_at is null),
    check (status <> 'SENT' or sent_at is not null),
    check (status <> 'DONE' or external_id is not null),
    check (provider <> 'drive' or sent_at is null or external_id is not null)
);

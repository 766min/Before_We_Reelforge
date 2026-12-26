-- 저장한 기록은 고치거나 지우지 않는다. 읽고 쓰는 코드는 adapters/adoptions.py에 있다
-- shortcut: run_id에 외래키가 없다. workflow_runs를 만드는 이슈에서 추가한다
create table til_adoptions (
    adoption_id text primary key,
    run_id text not null,
    document_id text not null,
    version integer not null check (version >= 1),
    sha256 text not null,
    evaluation_id text not null,
    sources jsonb not null,
    decision text not null check (decision in ('APPROVED', 'REJECTED')),
    reason text,
    actor text not null check (actor in ('SYSTEM', 'ADMIN')),
    comparison_id text,
    rule_version text,
    comparison_passed boolean,
    decided_by text,
    decided_at timestamptz not null,
    check ((decision = 'REJECTED') = (reason is not null)),
    check ((actor = 'ADMIN') = (decided_by is not null)),
    check ((comparison_id is null) = (rule_version is null)),
    check (comparison_id is not null or comparison_passed is null),
    check (actor = 'ADMIN' or (decision = 'APPROVED' and comparison_passed is true))
);

create unique index til_adoptions_system_key
    on til_adoptions (run_id, document_id, version, evaluation_id)
    where actor = 'SYSTEM';

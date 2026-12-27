-- 저장한 기록은 고치거나 지우지 않는다. 읽고 쓰는 코드는 adapters/til_evaluations.py에 있다
create table til_evaluations (
    evaluation_id text primary key,
    run_id text not null references workflow_runs,
    rubric_version text not null,
    evaluator text not null,
    document_id text not null,
    version integer not null check (version >= 1),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    decision text not null check (decision in ('READY', 'REJECT', 'HOLD')),
    release text not null check (release in ('CLEAR', 'BLOCK')),
    -- 아래 다섯은 이전 판과 비교했을 때만 함께 있다
    compared_evaluation_id text references til_evaluations,
    requests_resolved boolean,
    facts_and_limits_preserved boolean,
    new_errors boolean,
    adopted boolean,
    created_at timestamptz not null default clock_timestamp(),
    check (num_nulls(compared_evaluation_id, requests_resolved, facts_and_limits_preserved,
        new_errors, adopted) in (0, 5))
);

create index til_evaluations_latest on til_evaluations (document_id, version, created_at);

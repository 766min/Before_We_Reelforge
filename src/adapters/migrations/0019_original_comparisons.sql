-- 저장한 기록은 고치거나 지우지 않는다. 읽고 쓰는 코드는 adapters/original_comparisons.py에 있다
create table original_comparisons (
    comparison_id text primary key,
    run_id text not null references workflow_runs,
    rule_version text not null,
    document_id text not null,
    version integer not null check (version >= 1),
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    sources jsonb not null,
    source_refs jsonb not null,
    finding text not null check (finding in ('preserved', 'omission', 'error', 'unknown')),
    comparison_passed boolean,
    source_lines jsonb not null,
    first_line integer not null check (first_line >= 1),
    evaluator text not null,
    created_at timestamptz not null default clock_timestamp(),
    check (
        (finding = 'preserved' and comparison_passed is true)
        or (finding in ('omission', 'error') and comparison_passed is false)
        or (finding = 'unknown' and comparison_passed is null)
    ),
    check (case
        when jsonb_typeof(sources) = 'array'
            and jsonb_typeof(source_refs) = 'array'
            and jsonb_typeof(source_lines) = 'array' then
            jsonb_array_length(sources) >= 1
            and jsonb_array_length(sources) = jsonb_array_length(source_refs)
            and jsonb_array_length(sources) = jsonb_array_length(source_lines)
        else false
    end),
    foreign key (document_id, version) references document_versions
);

create index original_comparisons_lookup
    on original_comparisons (document_id, version, sha256, rule_version, created_at);

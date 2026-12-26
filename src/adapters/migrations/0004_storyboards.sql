-- 콘티 본문은 Drive에 있고 여기에는 찾고 대조할 값만 둔다. 컬럼은 docs/schema.md를 따른다
-- shortcut: run_id에 외래키가 없다. workflow_runs를 만드는 이슈에서 추가한다
create table storyboard_candidates (
    candidate_id text primary key,
    run_id text not null,
    speaker_id text not null,
    revision_count integer not null default 0 check (revision_count >= 0),
    technical_retry_count integer not null default 0 check (technical_retry_count >= 0)
);

create table storyboard_versions (
    candidate_id text not null references storyboard_candidates,
    version integer not null check (version >= 1),
    content_sha256 text not null check (content_sha256 ~ '^[0-9a-f]{64}$'),
    status text not null check (status in ('RESERVED', 'STORED')),
    drive_file_id text unique,
    til_version text not null,
    release text not null default 'UNKNOWN' check (release in ('CLEAR', 'BLOCK', 'UNKNOWN')),
    primary key (candidate_id, version),
    check (status <> 'STORED' or drive_file_id is not null)
);

-- 평가를 맡긴 순서와 대상을 남긴다. 늦게 온 예전 평가나 다른 대상의 결과를 가려내기 위해서다
-- target은 평가 코드의 StoryboardIdentity 전체다
create table storyboard_evaluation_requests (
    request_id text primary key,
    issued_order bigint generated always as identity unique,
    candidate_id text not null,
    version integer not null,
    input_sha256 text not null check (input_sha256 ~ '^[0-9a-f]{64}$'),
    target jsonb not null,
    foreign key (candidate_id, version) references storyboard_versions
);

-- 평가 한 번에 한 행이다. 저장한 행은 고치지 않는다
create table storyboard_evaluations (
    evaluation_id text primary key,
    request_id text not null unique references storyboard_evaluation_requests,
    run_id text not null,
    candidate_id text not null,
    version integer not null,
    til_version text not null,
    persona_version text not null,
    template_version text not null,
    rubric_version text not null,
    selection_policy_version text not null,
    evaluator text not null,
    total integer not null check (total between 0 and 100),
    decision text not null check (decision in ('PASS', 'HOLD', 'REVISE', 'EXCLUDE')),
    areas jsonb not null,
    evidence_points integer not null check (evidence_points in (0, 5, 10)),
    gates jsonb not null,
    fabricated_experience boolean not null,
    fact_reversal boolean not null,
    findings jsonb not null,
    requests jsonb not null,
    created_at timestamptz not null default clock_timestamp(),
    foreign key (candidate_id, version) references storyboard_versions
);

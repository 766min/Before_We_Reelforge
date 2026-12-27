-- 실행 하나에 한 행이다. status는 reelforge.graph의 run_status가 구한다. 컬럼은 docs/schema.md를 따른다
create table workflow_runs (
    run_id text primary key,
    thread_id text not null unique,
    status text not null check (status in (
        'DRAFT', 'PENDING_SELECT', 'RENDERING', 'PENDING_APPROVAL', 'SCHEDULED', 'PUBLISHING',
        'PUBLISHED', 'HELD', 'DISCARDED', 'FAILED', 'COMPENSATED', 'MANUAL_REQUIRED')),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

-- 실행에서 있었던 일을 차례로 쌓는다. 고치거나 지우지 않는다. TIL과 콘티 본문, 사람이 쓴 의견은 넣지 않는다
create table execution_events (
    event_log_id bigint generated always as identity primary key,
    run_id text not null references workflow_runs,
    node text not null,
    -- UNKNOWN은 외부에 썼는지 모르는 것, WAITING은 사람이나 예약 시각을 기다리는 것이다
    status text not null check (status in (
        'STARTED', 'SUCCEEDED', 'FAILED', 'UNKNOWN', 'WAITING', 'NOTIFIED')),
    decision text,
    actor text,  -- 답한 사람의 users.user_id
    answered_at timestamptz,  -- 사람이 답한 시각. 빠진 기록을 나중에 채워도 답한 때를 알 수 있다
    error text,
    -- 같은 알림을 두 번 보내지 않게 하는 값. 보내려고 했다는 뜻이고 실제로 갔는지는 모른다
    notice_key text,
    created_at timestamptz not null default clock_timestamp(),
    unique (run_id, notice_key),
    unique (run_id, node, answered_at),
    check ((status = 'NOTIFIED') = (notice_key is not null)),
    check ((decision is null) = (answered_at is null))
);

-- 0003, 0004, 0005에서 미룬 외래키. 앞으로 넣는 행만 검사하고 이미 있는 행은 그대로 둔다
alter table external_resources
    add foreign key (run_id) references workflow_runs not valid;
alter table storyboard_candidates
    add foreign key (run_id) references workflow_runs not valid;
alter table til_adoptions
    add foreign key (run_id) references workflow_runs not valid;

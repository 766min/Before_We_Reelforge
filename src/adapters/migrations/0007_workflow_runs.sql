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
    -- 아래 다섯은 사람의 답 하나다. answer_no는 그 실행에서 받아들인 몇 번째 답인지다
    answer_no int,
    target text,  -- 무엇에 답했는지. H02면 영상과 게시 조건을 묶은 해시다. 고른 것이 없으면 비어 있다
    decision text,
    actor text,  -- 답한 사람의 users.user_id
    answered_at timestamptz,  -- 사람이 답한 시각. 빠진 기록을 나중에 채워도 답한 때를 알 수 있다
    error text,
    -- 같은 알림을 두 번 보내지 않게 하는 값. 보내려고 했다는 뜻이고 실제로 갔는지는 모른다
    notice_key text,
    created_at timestamptz not null default clock_timestamp(),
    unique (run_id, notice_key),
    -- 답을 적고 체크포인트에 저장하기 전에 꺼지면 같은 번호로 다시 답한다. 둘 다 남기려고 답 전체를 본다
    unique (run_id, answer_no, answered_at, decision, target, actor),
    check ((status = 'NOTIFIED') = (notice_key is not null)),
    check (num_nulls(answer_no, target, decision, actor, answered_at) in (0, 5))
);

-- 0003, 0004, 0005에서 미룬 외래키. 앞으로 넣는 행만 검사하고 이미 있는 행은 그대로 둔다
alter table external_resources
    add foreign key (run_id) references workflow_runs not valid;
alter table storyboard_candidates
    add foreign key (run_id) references workflow_runs not valid;
alter table til_adoptions
    add foreign key (run_id) references workflow_runs not valid;

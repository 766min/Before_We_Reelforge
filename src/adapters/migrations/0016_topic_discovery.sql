alter table uploaded_files add column deleted_at timestamptz;
create table learning_topic_discoveries (
    topic_id text primary key references learning_topics(topic_id),
    completed_change_id bigint not null default 0 check (completed_change_id >= 0),
    updated_at timestamptz not null default now()
);
-- 자동 실행이 어느 질문의 어떤 원문 구성인지. 시작하기 전에 적고, 상태는 workflow_runs에 있다
create table learning_topic_runs (
    run_id text primary key,
    topic_id text not null references learning_topics(topic_id),
    dedup_key text not null check (dedup_key ~ '^[0-9a-f]{64}$')
);
create index on learning_topic_runs(topic_id);

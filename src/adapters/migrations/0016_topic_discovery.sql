alter table uploaded_files add column deleted_at timestamptz;
create table learning_topic_discoveries (
    topic_id text primary key references learning_topics(topic_id),
    completed_change_id bigint not null default 0 check (completed_change_id >= 0),
    updated_at timestamptz not null default now()
);

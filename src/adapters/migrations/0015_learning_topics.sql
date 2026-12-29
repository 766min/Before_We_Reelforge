-- Existing uploads stay unlinked (topic_id is null) until their owner or an admin links a topic.
create sequence learning_topic_ids;
create table learning_topics (
    topic_id text primary key default ('topic-' || nextval('learning_topic_ids')::text),
    question text not null unique check (length(btrim(question)) > 0 and length(question) <= 500),
    category text not null check (category in
        ('docker', 'agent-design', 'langgraph', 'rag', 'testing', 'n8n', 'cicd', 'streamlit')),
    created_at timestamptz not null default now()
);
alter table uploaded_files add column topic_id text references learning_topics(topic_id);
create index uploaded_files_topic_id on uploaded_files(topic_id) where source_id is not null;
create table learning_topic_changes (
    change_id bigint generated always as identity primary key,
    topic_id text not null references learning_topics(topic_id),
    changed_at timestamptz not null default now()
);

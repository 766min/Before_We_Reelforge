-- Unify learning_topics to the 8 fixed category rows (topic_id = category).
-- Legacy topic_id values are folded into their category before removing legacy rows.

alter table learning_topics
    drop constraint learning_topics_question_key,
    drop constraint learning_topics_question_check,
    alter column question drop not null;

insert into learning_topics (topic_id, question, category)
values
    ('docker', null, 'docker'),
    ('agent-design', null, 'agent-design'),
    ('langgraph', null, 'langgraph'),
    ('rag', null, 'rag'),
    ('testing', null, 'testing'),
    ('n8n', null, 'n8n'),
    ('cicd', null, 'cicd'),
    ('streamlit', null, 'streamlit')
on conflict (topic_id) do nothing;

update uploaded_files u
set topic_id = t.category
from learning_topics t
where u.topic_id = t.topic_id
  and t.topic_id <> t.category;

update learning_topic_changes c
set topic_id = t.category
from learning_topics t
where c.topic_id = t.topic_id
  and t.topic_id <> t.category;

update learning_topic_runs r
set topic_id = t.category
from learning_topics t
where r.topic_id = t.topic_id
  and t.topic_id <> t.category;

insert into learning_topic_discoveries (topic_id, completed_change_id, updated_at)
select t.category, max(d.completed_change_id), max(d.updated_at)
from learning_topic_discoveries d
join learning_topics t on t.topic_id = d.topic_id
where t.topic_id <> t.category
group by t.category
on conflict (topic_id) do update set
    completed_change_id = greatest(
        learning_topic_discoveries.completed_change_id,
        excluded.completed_change_id
    ),
    updated_at = greatest(
        learning_topic_discoveries.updated_at,
        excluded.updated_at
    );

delete from learning_topic_discoveries d
using learning_topics t
where d.topic_id = t.topic_id
  and t.topic_id <> t.category;

insert into learning_topic_changes (topic_id)
select distinct t.category
from learning_topics t
where t.topic_id <> t.category
  and exists (
      select 1
      from uploaded_files u
      where u.topic_id = t.category
  )
order by t.category;

delete from learning_topics
where topic_id <> category;

alter table learning_topics
    alter column topic_id drop default,
    add constraint learning_topics_topic_id_matches_category check (topic_id = category);

-- Unify learning_topics to the 8 fixed category rows (topic_id = category).
-- Legacy topic_id values are folded into their category before removing legacy rows.

lock table uploaded_files in share row exclusive mode;
lock table learning_topics in share row exclusive mode;
lock table learning_topic_runs in share row exclusive mode;
lock table workflow_runs in share row exclusive mode;

do $guard$
begin
    if exists (
        select 1
        from learning_topics t
        join learning_topic_runs r on r.topic_id = t.topic_id
        left join workflow_runs w on w.run_id = r.run_id
        where t.topic_id <> t.category
          and coalesce(w.status, 'DRAFT') not in ('PUBLISHED', 'DISCARDED', 'COMPENSATED')
    ) or exists (
        select 1
        from learning_topics t
        join document_registry dr on dr.topic_id = t.topic_id
        join til_evaluations e on e.document_id = dr.document_id
        join workflow_runs w on w.run_id = e.run_id
        where t.topic_id <> t.category
          and w.status not in ('PUBLISHED', 'DISCARDED', 'COMPENSATED')
    ) or exists (
        select 1
        from learning_topics t
        join document_registry dr on dr.topic_id = t.topic_id
        join til_adoptions a on a.document_id = dr.document_id
        join workflow_runs w on w.run_id = a.run_id
        where t.topic_id <> t.category
          and w.status not in ('PUBLISHED', 'DISCARDED', 'COMPENSATED')
    ) then
        raise exception 'Unfinished runs exist for legacy learning_topics. Drain them before applying 0021_category_topics.sql.';
    end if;
end
$guard$;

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

-- Requeue only categories whose uploads were merged across multiple topic_ids
-- or that had an uncompleted legacy change, so finished single topics do not rerun.
insert into learning_topic_changes (topic_id)
select category
from (
    select t.category
    from uploaded_files u
    join learning_topics t on t.topic_id = u.topic_id
    group by t.category
    having count(distinct t.topic_id) >= 2
       and bool_or(t.topic_id <> t.category)
    union
    select t.category
    from learning_topics t
    join learning_topic_changes c on c.topic_id = t.topic_id
    left join learning_topic_discoveries d on d.topic_id = t.topic_id
    where t.topic_id <> t.category
      and exists (
          select 1
          from uploaded_files u
          join learning_topics ut on ut.topic_id = u.topic_id
          where ut.category = t.category
      )
    group by t.category, t.topic_id, d.completed_change_id
    having max(c.change_id) > coalesce(d.completed_change_id, 0)
) requeue
order by category;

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

delete from learning_topics
where topic_id <> category;

alter table learning_topics
    alter column topic_id drop default,
    add constraint learning_topics_topic_id_matches_category check (topic_id = category);

create table learning_topic_pending_splits (
    topic_id text primary key references learning_topics(topic_id),
    change_id bigint not null check (change_id >= 0),
    parent_run_id text not null references workflow_runs(run_id),
    source_refs jsonb not null check (
        jsonb_typeof(source_refs) = 'array' and jsonb_array_length(source_refs) > 0
    ),
    updated_at timestamptz not null default now()
);

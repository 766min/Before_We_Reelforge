-- 기존 지정 시각 승인과 해시는 유지한다. 바로 올리기에서 publish_at은 승인 기준 시각이다.
alter table review_records add column publish_asap boolean not null default false;
alter table publications add column scheduled_at timestamptz;

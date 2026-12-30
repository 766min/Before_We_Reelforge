-- 기존 지정 시각 승인과 해시는 유지한다. 바로 올리기에서 publish_at은 승인한 때다.
alter table review_records add column publish_asap boolean not null default false;
-- 바로 올리기를 Buffer에 요청한 시각과, 응답을 잃었을 때 게시물을 다시 찾는 영상 자산 ID
alter table publications add column scheduled_at timestamptz;
alter table publications add column asset_id text;

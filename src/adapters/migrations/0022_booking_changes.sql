-- 팀장이 게시 예약을 취소하거나 시각을 바꾼 기록. Buffer에 보내기 전에 적고, 확인한 뒤 done_at을 채운다.
-- 승인한 시각(review_records.publish_at)은 고치지 않는다.
create table booking_changes (
    change_id bigint generated always as identity primary key,
    run_id text not null references publications on delete cascade,
    action text not null check (action in ('CANCEL', 'MOVE')),
    publish_at timestamptz,  -- 옮길 시각. 취소면 비운다
    actor text not null references users,
    created_at timestamptz not null default clock_timestamp(),
    done_at timestamptz,  -- 비어 있으면 Buffer에 반영됐는지 모른다
    check ((action = 'MOVE') = (publish_at is not null))
);
create index on booking_changes (run_id);

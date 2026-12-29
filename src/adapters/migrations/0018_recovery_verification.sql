-- 게시 확인 재개의 근거는 시작 이벤트와 함께 기록한다. 의견 원문은 보관하지 않는다.
create table recovery_verifications (
    event_log_id bigint primary key references execution_events on delete cascade,
    actor text not null,
    approval_digest text not null,
    booking_key text not null,
    post_id text not null
);

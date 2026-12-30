-- 게시물이 만들어지기 전에 거절된 예약을 다시 승인받을 때, 이전 게시 기록을 여기에 남긴다.
create table publication_retries (
    run_id text not null,
    review_round integer not null,
    approval_digest text not null,
    actor text not null,
    -- 거절된 게시 요청에 적었던 시각과 올린 영상 자산 ID. 원장에서 옮겨 비운다
    scheduled_at timestamptz,
    asset_id text,
    retired_at timestamptz not null default now(),
    primary key (run_id, review_round),
    foreign key (run_id, review_round, approval_digest)
        references review_records (run_id, review_round, approval_digest)
);

-- 다시 예약할 때 노션 카드에서 확인한 예약 시각(비어 있으면 null). 새 시각을 적기 전에
-- 끊기면 그 검수 회차에는 이 값을 품은 카드도 이어 간다.
create table publication_rebook_cards (
    run_id text not null,
    review_round integer not null,
    scheduled_at timestamptz,
    primary key (run_id, review_round)
);

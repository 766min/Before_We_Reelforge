-- 읽고 쓰는 코드는 adapters/videos.py에 있다. 영상 파일은 서버와 Drive에 있고 여기에는 찾고 대조할 값만 둔다
-- 영상이 같은 실행의 콘티만 가리키게 하려고 둔다
alter table storyboard_candidates add unique (candidate_id, run_id);

create table videos (
    video_id text not null,
    version integer not null check (version >= 1),
    run_id text not null references workflow_runs,
    candidate_id text not null,
    candidate_version integer not null,
    sha256 text not null check (sha256 ~ '^[0-9a-f]{64}$'),
    drive_file_id text unique check (drive_file_id ~ '\S'),  -- 승인한 뒤 Drive에 저장하면 채운다
    created_at timestamptz not null default now(),
    primary key (video_id, version),
    unique (run_id, version),
    unique (run_id, video_id, version),
    foreign key (candidate_id, candidate_version) references storyboard_versions,
    foreign key (candidate_id, run_id) references storyboard_candidates (candidate_id, run_id)
);

-- 영상 검수에서 받아들인 답마다 한 행이다. 고치거나 지우지 않는다
create table review_records (
    run_id text not null,
    -- 그 실행의 몇 번째 영상 검수인지. State의 review_round는 다른 답도 세므로 넣지 않는다
    review_round integer not null check (review_round >= 1),
    video_id text not null,
    video_version integer not null,
    decision text not null check (decision in ('approve', 'redo_video', 'edit_conti', 'discard')),
    reason text check (reason ~ '\S'),
    reviewer_id text not null references users,
    reviewed_at timestamptz not null,
    -- 아래 넷은 승인한 게시 조건이다. 반려할 때는 게시 시각이 없을 수 있어 남기지 않는다
    caption text,
    channel_id text,
    publish_at timestamptz,
    approval_digest text check (approval_digest ~ '^[0-9a-f]{64}$'),
    primary key (run_id, review_round),
    unique (run_id, review_round, approval_digest),
    foreign key (run_id, video_id, video_version) references videos (run_id, video_id, version),
    check (num_nonnulls(caption, channel_id, publish_at, approval_digest)
        = case when decision = 'approve' then 4 else 0 end),
    check (decision = 'approve' or reason is not null)
);

-- 예약을 시도한 뒤에만 행이 있다. 실행 하나에 한 행이라 두 번 예약한 기록은 생기지 않는다
create table publications (
    run_id text primary key,
    review_round integer not null,
    -- 반려한 검수에는 해시가 없어 승인한 검수만 가리킬 수 있다
    approval_digest text not null,
    status text not null check (status in ('SCHEDULED', 'PUBLISHED', 'FAILED', 'UNKNOWN')),
    buffer_post_id text unique check (buffer_post_id ~ '\S'),
    published_at timestamptz,  -- 실제 게시 시각. 모르면 비워 두고 예약 시각으로 채우지 않는다
    permalink text check (permalink ~ '^https://\S+$'),
    created_at timestamptz not null default now(),
    foreign key (run_id, review_round, approval_digest)
        references review_records (run_id, review_round, approval_digest),
    check (status not in ('SCHEDULED', 'PUBLISHED') or buffer_post_id is not null),
    check (status = 'PUBLISHED' or num_nonnulls(published_at, permalink) = 0)
);

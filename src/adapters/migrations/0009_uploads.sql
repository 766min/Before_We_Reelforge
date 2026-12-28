-- 읽고 쓰는 코드는 adapters/uploads.py에 있다. 원문은 저장하지 않는다
create table uploaded_files (
    upload_id text not null,
    file_number integer not null check (file_number >= 1),
    file_name text not null,
    status text not null check (status in ('PENDING', 'SAVED', 'FAILED')),
    failure_reason text,
    sharing text not null check (sharing in ('ALLOWED', 'FORBIDDEN', 'UNKNOWN')),
    sharing_decided_by text references users,
    sharing_decided_at timestamptz,
    -- 처음 올린 원문에만 있다
    source_namespace text,
    source_id text,
    revision text,
    -- 이미 등록한 원문을 다시 올렸을 때 처음 행을 가리킨다
    original_upload_id text,
    original_file_number integer,
    sha256 text check (sha256 ~ '^[0-9a-f]{64}$'),
    drive_file_id text,
    uploaded_by text not null references users,
    uploaded_at timestamptz not null default now(),
    primary key (upload_id, file_number),
    foreign key (original_upload_id, original_file_number) references uploaded_files,
    unique (source_namespace, source_id, revision),
    check ((status = 'FAILED') = (failure_reason is not null)),
    check ((status = 'SAVED') = (drive_file_id is not null)),
    check (num_nonnulls(sharing_decided_by, sharing_decided_at)
        = case when sharing = 'UNKNOWN' then 0 else 2 end),
    check (num_nonnulls(source_namespace, source_id, revision) in (0, 3)),
    check (num_nonnulls(original_upload_id, original_file_number) in (0, 2)),
    -- .md면 원문 번호와 처음 행 중 하나만 있고, .md가 아니면 둘 다 없다
    check (num_nonnulls(source_id, original_upload_id) = num_nonnulls(sha256)),
    check (sha256 is not null or status = 'FAILED')
);

-- 다시 올린 행은 처음 행의 해시와 파일 ID를 함께 쓰므로 처음 행끼리만 겹치지 않게 한다
create unique index on uploaded_files (source_namespace, sha256) where source_id is not null;
create unique index on uploaded_files (drive_file_id) where source_id is not null;

create table if not exists document_registry (
    document_id text primary key,
    topic_id text not null unique,
    category_code text not null,
    last_issued_version integer not null check (last_issued_version >= 0),
    created_at timestamptz not null default now(),
    retired_at timestamptz
);

create table if not exists document_versions (
    document_id text not null references document_registry,
    version integer not null check (version >= 1),
    content_sha256 text not null,
    status text not null check (status in ('RESERVED', 'STORED')),
    drive_file_id text,
    created_at timestamptz not null default now(),
    primary key (document_id, version),
    check (status <> 'STORED' or drive_file_id is not null)
);

-- 처음 만든 setup()에는 이 규칙이 없었다. 이미 있는 표에도 붙도록 따로 적는다
alter table document_versions
    drop constraint if exists document_versions_drive_file_id_key,
    add constraint document_versions_drive_file_id_key unique (drive_file_id);

create table if not exists document_version_requests (
    operation_key text primary key,
    document_id text not null,
    version integer not null,
    created_at timestamptz not null default now(),
    foreign key (document_id, version) references document_versions
);

-- 예전 setup()으로 이미 만든 DB도 있어 이 파일과 0002만 if not exists를 쓴다
create table if not exists app_settings (
    key text primary key,
    value text not null,
    updated_by text not null,
    updated_at timestamptz not null default now()
);

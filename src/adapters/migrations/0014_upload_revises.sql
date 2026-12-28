-- 수정 요청으로 올린 파일의 대상 원문 ID. 같은 바이트를 다시 올려도 최초 요청의 revises를 대조한다
alter table uploaded_files
    add column revises_source_id text
    check (revises_source_id is null or revises_source_id <> ''),
    add check (
        source_id is null
        or (revision = 'r1' and revises_source_id is null)
        or (revision <> 'r1' and revises_source_id is not distinct from source_id)
    );

-- publications.status에 CANCELLED를 허용한다. 기존 행과 다른 제약은 그대로 둔다.
do $$
declare
    cname text;
begin
    for cname in
        select conname
        from pg_constraint
        where conrelid = 'publications'::regclass
          and contype = 'c'
          and pg_get_constraintdef(oid) like '%status%'
          and pg_get_constraintdef(oid) like '%SCHEDULED%'
          and pg_get_constraintdef(oid) like '%UNKNOWN%'
    loop
        execute format('alter table publications drop constraint %I', cname);
    end loop;
end
$$;

alter table publications
    add constraint publications_status_check
    check (status in ('SCHEDULED', 'PUBLISHED', 'CANCELLED', 'FAILED', 'UNKNOWN'));

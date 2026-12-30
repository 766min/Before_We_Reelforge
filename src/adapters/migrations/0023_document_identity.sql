-- NULL marks historical documents whose source lineage is unknown.
alter table document_registry
    drop constraint document_registry_topic_id_key,
    add column source_key text,
    add unique (topic_id, source_key);

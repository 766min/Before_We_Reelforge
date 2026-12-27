-- 사람의 답은 체크포인트에 저장된 뒤에만 적으므로 번호 하나에 답도 하나다
alter table execution_events
    drop constraint execution_events_run_id_answer_no_answered_at_decision_targ_key,
    add unique (run_id, answer_no);

-- Older evaluation producers did not record the graph key or model settings.
alter table storyboard_evaluation_requests add column dispatch jsonb;

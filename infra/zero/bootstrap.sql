-- Run as the migrator through the application's Cloud SQL connector after migrations.
-- psql variables zero_user and database_name identify the dedicated IAM runtime role.
\set ON_ERROR_STOP on
BEGIN;
ALTER ROLE :"zero_user" WITH REPLICATION;
GRANT CONNECT, CREATE ON DATABASE :"database_name" TO :"zero_user";
GRANT USAGE ON SCHEMA public TO :"zero_user";
GRANT SELECT (user_id,resource_kind,resource_id,epoch) ON sync_read_grants TO :"zero_user";
GRANT SELECT (id,version,enabled) ON sync_authorization_epoch TO :"zero_user";
GRANT SELECT (user_id,display_scrub_generation) ON users TO :"zero_user";
GRANT SELECT (task_id,org,name,version,digest,state,visibility) ON tasks TO :"zero_user";
GRANT SELECT (trial_id,job_id,task_id,trial_name,task_name,agent_name,model_name,started_at,finished_at,exception_type) ON trials TO :"zero_user";
GRANT SELECT (job_id,task_id,kind,status,submitted_at,started_at,finished_at) ON job_submissions TO :"zero_user";
GRANT SELECT (group_id,selected_task_count,total_task_count,planned_trial_count,cancel_requested_at,created_at) ON run_groups TO :"zero_user";
GRANT SELECT ON task_display_projections,trial_display_projections TO :"zero_user";
GRANT SELECT (analysis_id,path,digest,size_bytes,narrative) ON analysis_files TO :"zero_user";
GRANT SELECT (snapshot_id,user_id,benchmark_id,request_key,source_version,generation,
 published_generation,authorization_epoch,state,document,updated_at)
 ON comparison_reads TO :"zero_user";
CREATE PUBLICATION ge_zero_display FOR TABLE
 sync_read_grants (user_id,resource_kind,resource_id,epoch),
 sync_authorization_epoch (id,version,enabled),
 users (user_id,display_scrub_generation),
 tasks (task_id,org,name,version,digest,state,visibility),
 trials (trial_id,job_id,task_id,trial_name,task_name,agent_name,model_name,started_at,finished_at,exception_type),
 job_submissions (job_id,task_id,kind,status,submitted_at,started_at,finished_at),
 run_groups (group_id,selected_task_count,total_task_count,planned_trial_count,cancel_requested_at,created_at),
 task_display_projections,
 trial_display_projections,
 analysis_files (analysis_id,path,digest,size_bytes,narrative),
 comparison_reads (snapshot_id,user_id,benchmark_id,request_key,source_version,generation,
  published_generation,authorization_epoch,state,document,updated_at);
SELECT set_sync_authorization_enabled(true);
COMMIT;

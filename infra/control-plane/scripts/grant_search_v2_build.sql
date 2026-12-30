\set ON_ERROR_STOP on

BEGIN;
GRANT CONNECT ON DATABASE :"database_name" TO :"builder_user";
GRANT USAGE ON SCHEMA public TO :"builder_user";
GRANT SELECT ON
    public.search_v2_revisions,
    public.datasets,
    public.canonical_dataset_publications,
    public.canonical_dataset_tasks,
    public.tasks,
    public.task_metadata_documents,
    public.task_taxonomy_assignments,
    public.custom_benchmarks,
    public.custom_benchmark_tasks,
    public.benchmark_search_metrics,
    public.task_search_metrics
TO :"builder_user";

-- The shared before_commit listener reads queue entries for this transaction (score_projection.py).
GRANT SELECT (queue_id, task_org, task_name, job_id, queued_by_insert, drain_only, queued_at, xact_id)
    ON public.score_refresh_queue TO :"builder_user";

-- PostgreSQL 18 accepts MAINTAIN for the snapshot's SHARE lock.
GRANT INSERT, MAINTAIN ON public.search_v2_index_versions TO :"builder_user";
COMMIT;

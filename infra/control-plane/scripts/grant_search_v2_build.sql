\set ON_ERROR_STOP on

BEGIN;
GRANT CONNECT ON DATABASE :"database_name" TO :"builder_user";
GRANT USAGE ON SCHEMA public TO :"builder_user";
GRANT SELECT ON
    public.datasets,
    public.canonical_dataset_publications,
    public.canonical_dataset_tasks,
    public.tasks,
    public.task_metadata_documents,
    public.task_taxonomy_assignments,
    public.task_search_mcps,
    public.custom_benchmarks,
    public.custom_benchmark_tasks,
    public.task_public_score_snapshots,
    public.benchmark_public_score_snapshots
TO :"builder_user";

GRANT SELECT (job_id, purged_at, retry_of_job_id, retry_of_trial_id, status)
    ON public.job_submissions TO :"builder_user";
GRANT SELECT (trial_id, job_id, task_id, agent_name, owner_only, model_provider,
    resolved_model_name, model_name, evaluation_config)
    ON public.trials TO :"builder_user";
REVOKE SELECT (harbor_payload, n_output_tokens) ON public.trials FROM :"builder_user";
GRANT SELECT ON public.trial_agent_worked TO :"builder_user";
GRANT SELECT (trial_id, job_id, root_trial_id, task_org, task_name, score_reward,
    authoritative, outcome_class, no_answer, failure_class)
    ON public.trial_outcomes TO :"builder_user";
GRANT SELECT (trial_id, metric_key, complete, value)
    ON public.trial_metric_values TO :"builder_user";
GRANT SELECT (job_id, key) ON public.run_list_keys TO :"builder_user";
GRANT SELECT (fork_task_id, fork_digest, parent_org, parent_name, parent_version)
    ON public.task_run_returns TO :"builder_user";
GRANT SELECT (job_id, attempt_number, predecessor_job_id)
    ON public.run_group_attempt_executions TO :"builder_user";
GRANT SELECT (job_id) ON public.run_group_attempt_current_executions TO :"builder_user";

GRANT SELECT, INSERT, UPDATE, DELETE ON
    public.benchmark_search_words,
    public.benchmark_search_facets,
    public.benchmark_search_digests,
    public.task_search_keyed,
    public.benchmark_search_metrics,
    public.task_search_metrics
TO :"builder_user";

-- Metric triggers append marks, advance revisions and take a ROW EXCLUSIVE lock.
GRANT SELECT, INSERT, DELETE ON public.benchmark_search_stale TO :"builder_user";
GRANT SELECT, INSERT, UPDATE ON public.search_v2_revisions TO :"builder_user";
REVOKE INSERT ON public.search_v2_index_versions FROM :"builder_user";
GRANT MAINTAIN ON public.search_v2_index_versions TO :"builder_user";

-- The shared before_commit listener reads queue entries for this transaction (score_projection.py).
GRANT SELECT (queue_id, task_org, task_name, job_id, queued_by_insert, drain_only, queued_at, xact_id)
    ON public.score_refresh_queue TO :"builder_user";
COMMIT;

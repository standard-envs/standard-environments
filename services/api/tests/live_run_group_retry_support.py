"""Helpers other tests import, kept after STA-107 deleted this file's tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import sqlalchemy as sa

MIGRATIONS = Path(__file__).parents[1] / "migrations/versions"
RETRY_MIGRATION = MIGRATIONS / "20261115_retry_state_missed_wakes.py"
RETRY_WATCH_MIGRATION = MIGRATIONS / "20261122_retry_watch_source_proof.py"
#: The retry triggers as first released, which the current migration replaces.
PREVIOUS_MIGRATION = MIGRATIONS / "20261114_live_run_group_retry.py"
PREVIOUS_REVISION = "f0d2dd002eee"

#: What `read_run_group_operator_retry_state` and its helpers read that a write after
#: insert can change, by table and column; a table with none counts its rows alone.
RETRY_READ: dict[str, dict[str, str]] = {
    "job_submissions": {
        "status": "every count filters on the current execution's run status",
        "finished_at": "a reopened group compares a cancelled run's finish to it",
        "cancel_requested_at": "a cancelled run is neither pending, failed nor kept",
        "terminal_status": "a recoverable result is a failed run whose VM succeeded",
        "failure_stage": "the registry's retryable pair; a Regrade needs `grader`",
        "failure_reason": "the registry's retryable pair",
        "failure_retryable": "a registry failure retries only when flagged",
        "retained_output_ref": "a Regrade's agent output; a remote lane's run tree",
        "purged_at": "a purged run recovers no result and fills no void rerun",
    },
    "jobs": {
        "n_total_trials": "a source's planned trials decide if its calls prove one",
    },  # Harbor's row itself ends a recoverable result
    "job_gateway_routes": {
        "judge_model": "a judge on the agent's gateway withholds the job's calls",
    },  # a route stops a Regrade
    "job_provider_phases": {
        "output_digest": "a local lane's shipped run tree lets a void trial regrade",
    },
    "trials": {
        "job_id": "a job's trials are its void reruns and its Regrade's trial",
        "finished_at": "the order void trials take a job's free slots",
        "exception_type": "a void trial; Harbor's recorded regrade refusal",
        "harbor_payload": "a failed attempt, its agent output and regrade refusal",
        "task_id": "joins a Regrade's task and feeds `recorded_version_refusal`; the "
        "ingest upsert writes it",
    },
    "trial_rewards": {
        "dimension": "a complete grade needs a scored primary `reward`",
        "status": "an errored reward voids its trial",
    },
    "run_groups": {
        "cancel_requested_at": "a cancelled group retries what its cancel stopped",
        "reopened_at": "a reopened group retries what its cancel stopped before",
        "launch_request": "a rerun's `rerun_of`, set after its insert, holds its "
        "tasks; the whole column, as a QA evaluation's `qa_proposal_id` wakes one "
        "group once",
        "campaign_id": "pins a joiner's tile task and offers a newer version; its "
        "key nulls it when a start whose last commit lost its ack deletes the campaign",
    },
    "custom_benchmark_tasks": {
        "ordinal": "newer versions are listed in member order, which a reorder moves",
        "task_id": "a member's version: a newer one is offered as the latest",
        "task_digest": "a member joins its exact task version by digest",
    },
    "campaign_tasks": {
        "task_id": "a tile's task: retried for joiners, offered when newer",
        "state = 'open'": "a newer version is offered only while its tile is open, and "
        "no other tile state is read",
    },
    "campaigns": {
        "status": "a live campaign's tiles are offered and its tasks retry",
    },
    "run_group_attempt_executions": {
        "job_id": "the current execution's job, and a Regrade's one-slot rule",
        "automatic_retry_decision": "undecided is pending, decided is the operator's",
        "replaces_trial_id": "a replaced trial owes no void rerun",
    },
    "run_group_attempt_current_executions": {
        "attempt_number": "which execution a slot counts",
        "job_id": "which execution a slot counts",
    },
}

#: What the read uses that no row watches because no later write can change a returned
#: field: each reason names its only writers, so a new writer moves it to `RETRY_READ`.
RETRY_FIXED: dict[str, dict[str, str]] = {
    "job_submissions": {
        "kind": "enqueue (store.py) and retry clones set it on insert; no later writer",
        "environment": "set at submission; nothing assigns it later",
        "estimated_usd": "set at submission (store.py enqueue, the retry clone)",
        "sandbox_graded_in_place": "set at submission (jobs, retries, harbor_checks)",
        "retry_of_trial_id": "set when a regrade job is created (jobs.py:2221)",
        "source_agent_job_id": "set on regrade creation; its source FK is RESTRICT",
        "source_agent_provenance": "set once when a regrade job is created",
        "grading_purpose": "set when a regrade job is created (jobs.py:2222)",
        "output_dir": "`record_handle` writes it while the job runs and the read keeps "
        "only succeeded runs' trees; CLI imports' jobs join no group",
        "harbor_job_config": "later writes stamp lanes, the runner image, analysis and "
        "CLI keys, or a local regrade's source; the read uses `agents`, `n_attempts` "
        "and a `cas` regrade source",
        "submitted_at": "set at submission (its `created_at` default); nothing "
        "assigns it later",
    },
    "job_model_routes": {"row": "written with its job; nothing updates it"},
    "job_model_targets": {"row": "written with its route; nothing updates it"},
    "tasks": {
        "org": "a task row is one version: no writer changes its identity",
        "name": "a task row is one version: no writer changes its identity",
        "version": "a task row is one version: no writer changes its identity",
        "digest": "a task row is one version: no writer changes its identity",
        "archive_digest": "its one later writer (`bundle_restore`) re-stores the "
        "same verified bytes, so a Regrade refusal reads the same `task.toml`",
        "runtime_has_explicit_steps": "set from the version's `task.toml` when it is "
        "stored; the submit index, `_refresh_indexed` and the runtime backfill derive "
        "it again from the same bytes, so only a new `RUNTIME_INDEX_REVISION` moves it",
    },
    "canonical_dataset_tasks": {
        "row": "a publish inserts a new dataset's members; nothing updates them"
    },
    "run_group_tasks": {"row": "a rerun's tasks commit with its `rerun_of`"},
    "run_group_attempt_slots": {
        "group_id": "set when the slot is planned",
        "target_ordinal": "set when the slot is planned",
        "sample_ordinal": "set when the slot is planned",
    },
    "run_group_attempt_executions": {
        "group_id": "set when the execution is made",
        "task_id": "set when the execution is made",
    },
    "run_groups": {
        "comparison_id": "set at launch (run_groups.py:1231); nothing assigns it later",
        "agent_credential_id": "set at launch (run_groups.py:1248), no foreign key; "
        "nothing assigns it later",
        "judge_credential_id": "set at launch (run_groups.py:1249), no foreign key; "
        "nothing assigns it later",
        "custom_benchmark_id": "set at launch; its RESTRICT key keeps the benchmark",
        "dataset_id": "set at launch; its RESTRICT key keeps the dataset",
    },
    "campaigns": {
        "custom_benchmark_id": "set when the campaign is reserved; a benchmark "
        "delete cascades to the campaign row, which its row trigger hears",
        "dataset_id": "set when the campaign is reserved; a dataset delete cascades "
        "to the campaign row, which its row trigger hears",
    },
}

#: Tables SQLAlchemy loads with each job (`selectin`) on their join column; no other
#: column has a place, so the guard's raising pass fails if the read uses a value.
RETRY_LOADED: dict[str, dict[str, str]] = {
    "job_credentials": {"job_id": "loaded with each job; no value read"},
    "job_env": {"job_id": "loaded with each job; no value read"},
    "job_sandbox_gpus": {"job_id": "loaded with each job; no value read"},
    "job_sandbox_images": {"job_id": "loaded with each job; no value read"},
}

#: The asker's access wakes nothing: each read checks it and so does every action, and
#: an open row can show a stale answer until its next read (on its group's facts).
RETRY_ACCESS: dict[str, dict[str, str]] = {
    "users": {"role": "an admin runs any task; a contributor may edit a grant"},
    "tasks": {
        "visibility": "`runnable_to`: a public, listed or shared task",
        "contributor_id": "`runnable_to`: the asker's own task",
        "state": "`runnable_to`: a listed task runs once accepted",
        "generated_origin": "an unapproved generated task runs for no one else",
    },
    "task_shares": {"row": "`runnable_to`: a task shared with the asker"},
    "task_run_returns": {"row": "`visible_to`: a fork whose runs returned to a parent"},
    "custom_benchmark_shares": {"row": "a benchmark grant: its members and launch"},
    "custom_benchmarks": {
        "owner_id": "Run again needs Edit access, which the owner has",
        "visibility": "a published benchmark's members run for any account",
        "archived_at": "an archived benchmark launches nothing",
        "deletion_started_at": "a benchmark being deleted launches nothing",
    },
    "run_groups": {
        "submitted_by": "only its submitter, or an admin, reads retry state",
        "owner_only": "an owner-only group shuts an admin out",
    },
    "job_submissions": {
        "submitted_by": "a press regrades as the job's owner, under that owner's "
        "`visible_to`, which the read and the press each check",
    },
}
#: Each column written with an already watched column by its production writer.
RETRY_CO_WRITTEN: dict[str, dict[str, str]] = {
    "trials": {"trial_name": "harbor_payload"},
}
_PLACED = (RETRY_READ, RETRY_FIXED, RETRY_ACCESS, RETRY_LOADED, RETRY_CO_WRITTEN)
#: Each table's columns with a place, a fact's leading word (`row` for the whole row).
RETRY_PLACES: dict[str, set[str]] = {
    table: {fact.split()[0] for place in _PLACED for fact in place.get(table, {})}
    for table in set().union(*_PLACED)
}


def _retry_objects(url: str) -> tuple[set[tuple[str, str, str]], set[tuple[str, str]]]:
    """The database's retry triggers (table, name, definition) and notify functions."""
    engine = sa.create_engine(url.replace("+asyncpg", "+psycopg"))
    try:
        with engine.connect() as connection:
            triggers = connection.execute(
                sa.text(
                    "SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid) "
                    "FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                    "WHERE t.tgname LIKE 'live_run_group_retry_%'"
                )
            )
            functions = connection.execute(
                sa.text(
                    "SELECT proname, prosrc FROM pg_proc "
                    "WHERE proname LIKE 'live_run_group_retry_%'"
                )
            )
            return {tuple(r) for r in triggers}, {tuple(r) for r in functions}
    finally:
        engine.dispose()


def _named(
    tables: Any, writes: tuple[str, ...]
) -> tuple[set[tuple[str, str]], set[str]]:
    """The trigger and function names a retry registry creates: its insert and delete
    triggers named by *writes*, and an update trigger where it watches a column."""
    triggers = {
        (table, f"live_run_group_retry_{name}")
        for table, *_, columns in tables
        for name in (*writes, "update")[: len(writes) + bool(columns)]
    }
    return triggers, {f"live_run_group_retry_{table}" for table, *_ in tables}

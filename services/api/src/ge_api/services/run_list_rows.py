"""One stored row per listed run with its keys and `PARTS`, which a worker consumer
recalculates from the asks `ASK_TABLES` triggers write in each commit that moves it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple
from uuid import UUID

import sqlalchemy as sa
from pydantic_core import to_jsonable_python
from sqlalchemy.dialects.postgresql import array, insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import QueryableAttribute, aliased

from ge_api.db.base import in_arrays
from ge_api.db.tables import (
    CanonicalDatasetTask,
    CustomBenchmark,
    CustomBenchmarkTask,
    JobSubmission,
    RunGroupAttemptExecution,
    RunListAsk,
    RunListKey,
    RunListPart,
    RunListRow,
    RunListState,
    Task,
    Trial,
    TrialGrade,
    TrialKey,
    TrialOutcome,
)
from ge_api.schemas import RunRead
from ge_api.services.agent_receipts import replaced_by_retry
from ge_api.services.ask_consumer import AskQueue, serve_asks
from ge_api.services.board_keys import (
    store_board_keys,
    store_covering_board_keys,
    store_job_board_keys,
)
from ge_api.services.dataset_reads import run_datasets
from ge_api.services.human_review_results import launch_preferences, regrade_sources
from ge_api.services.organization_access import shared_organization
from ge_api.services.run_group_failures import failure_trials
from ge_api.services.run_group_summaries import without_prose
from ge_api.services.run_groups import canonical_run_group_digest
from ge_api.services.run_visibility import (
    EVIDENCE_KEY,
    HARBOR_RUN_KIND,
    MEMBER_KEY,
    SHARE_KEYS,
    run_audience_keys,
    run_family,
    run_lineage,
    run_live_checks,
)
from ge_api.services.runs import (
    DERIVED_RUN_FIELDS,
    RUN_GATEWAY_COLUMNS,
    RUN_JOB_COLUMNS,
    RunOwnerPart,
    config_agent_entries,
    public_evaluation_configuration,
    run_owner_part,
    run_public_read,
    search_fields,
    subset_run_read,
    trial_grade_summaries,
    trial_subset_evidence,
    visitor_run_rows,
)
from ge_api.services.task_access import public_benchmark
from ge_api.services.trial_keys import drop_trial_keys, store_trial_keys
from ge_api.services.trial_policy import (
    authoritative_trial,
    counted_trial,
    listed_graded_run,
)
from ge_api.services.visibility import job_evidence_allowed, public_task_trial_clause

logger = logging.getLogger(__name__)


def _bound(job_ids: Iterable[UUID]) -> sa.ColumnElement[Any]:
    """*job_ids* as one array bind, however many there are."""
    return sa.any_(sa.literal(sorted(set(job_ids)), sa.ARRAY(sa.Uuid)))


#: The worker wake a new ask sends, on the channel every live change uses.
RUN_LIST_SUBJECT = "queue:run-list"
#: Bump when what the calculator stores changes with no change to the read models, so
#: worker start asks for every stored row again.
CALCULATION_VERSION = 11
# Review finding (no test backfills `cb:open:` onto rows stored before it) shown
# invalid: the start-ask test in `test_run_list_rows.py` holds that a row of another
# shape is asked, and `store_runs` rewrites an asked run whose digest, which covers
# its keys, moved.
# Review finding (pre-push, the bump sends every run-list read live until the rebuild)
# shown invalid: the bump fills the new columns on existing rows, and live is what
# those reads did before; "Member counts" (okf) gives the rebuild cost.
#: What a row is written for; worker start asks for a row of any other.
SHAPE = canonical_run_group_digest(
    [
        CALCULATION_VERSION,
        without_prose(RunRead.model_json_schema()),
        without_prose(RunOwnerPart.model_json_schema()),
    ]
)
# Review: "move `without_prose` to a shared module" was shown invalid: importing a
# sibling service's helper is this package's idiom (this module imports ten), and a
# new module for 12 lines adds a file, not a boundary.

#: Advisory lock class: one pass at a time across workers.
_LOCK_CLASS = 1526
#: Runs one commit of a pass stores: 10,670 runs of a production copy took 38.8 s and
#: 746 MB on an 8 GB worker VM (2026-11-15), ~70 KB a run, so 500 is ~35 MB and ~2 s.
RUN_BATCH = 500
#: The prefixes of the run's own keys that reach it; its shares come from `_shares`.
_REACH = ("audience:", "user:")
#: The owner part's key, which no viewer holds: a run with no submitter has one too.
OWNER_KEY = "owner"
#: A published benchmark's member runs hold this with its id beside `cb:<id>`, so a
#: scope can be narrowed to a published benchmark's runs and never to a private one's.
OPEN_SCOPE_KEY = "cb:open:"


class Part(NamedTuple):
    """One part a viewer reads of a stored run: the key prefixes that unlock it."""

    name: str
    keys: tuple[str, ...]


#: Every part, stored as a row per key so a filtering reader can publish it per key.
PARTS = (
    # In `run_list_rows`: whoever holds any of the run's `run_list_keys`.
    Part("row", ()),
    # Trials a share opens; `live:<job>` once `shared_job` holds for the reader.
    Part("share_part", (*SHARE_KEYS, "live:")),
    # A trial submitter's keyed rewards, derived run fields and preference changes;
    # Zero publishes only the preference projection.
    Part("submitter_part", ("user:",)),
    # `RunOwnerPart` under `OWNER_KEY`; a reader lays it over for whom `viewer_owns`
    # holds, the submitter or an admin unless the run is private, never by key.
    Part("owner_part", ()),
    # What an operator reads past the row, purged runs included.
    Part("evidence_part", (EVIDENCE_KEY,)),
)
#: A run's row columns, sorted keys, and `(part, key, body)` per stored part.
Calculated = tuple[dict[str, Any], list[str], list[tuple[str, str, dict[str, Any]]]]


#: The runs one step reaches from `walked`: the jobs it retries, takes its agent run
#: from, regrades or replaced in a group slot, and the jobs doing that to it.
_LINEAGE_STEP = """
    SELECT s.retry_of_job_id FROM job_submissions s WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.source_agent_job_id FROM job_submissions s
        WHERE s.job_id = walked.job_id
    UNION ALL SELECT t.job_id FROM job_submissions s
        JOIN trials t ON t.trial_id = s.retry_of_trial_id WHERE s.job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.retry_of_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM job_submissions s
        WHERE s.source_agent_job_id = walked.job_id
    UNION ALL SELECT s.job_id FROM trials t
        JOIN job_submissions s ON s.retry_of_trial_id = t.trial_id
        WHERE t.job_id = walked.job_id
    UNION ALL SELECT a.predecessor_job_id FROM run_group_attempt_executions a
        WHERE a.job_id = walked.job_id
    UNION ALL SELECT peer.job_id FROM run_group_attempt_executions a
        JOIN run_group_attempt_executions peer ON peer.slot_id = a.slot_id
        WHERE a.job_id = walked.job_id"""
_GROUP_JOBS = """SELECT m.job_id FROM run_group_jobs m WHERE m.group_id = {group}
    UNION SELECT a.job_id FROM run_group_attempt_executions a
        WHERE a.group_id = {group}"""
#: A task's runs: the submissions naming it, and the imported runs naming none whose
#: trial does, as the calculator reads the task through the trial (`Trial.task_id`).
_TASK_RUNS = """SELECT s.job_id FROM job_submissions s WHERE s.task_id = {task}
    UNION SELECT t.job_id FROM trials t WHERE t.task_id = {task}"""
#: A generated task keys its own runs and every run in a group holding it.
_ORIGIN_RUNS = f"""{_TASK_RUNS.format(task="{r}.task_id")}
        UNION SELECT g.job_id FROM run_group_tasks t
        CROSS JOIN LATERAL ({_GROUP_JOBS.format(group="t.group_id")}) g
        WHERE t.task_id = {{r}}.task_id"""
#: Runs of every version of a task family and of the forks returned to it: what
#: `run_family` counts for a dataset pin and a `family:` key.
_FAMILY_RUNS = f"""SELECT x.job_id FROM tasks v
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="v.task_id")}) x
        WHERE v.org = {{org}} AND v.name = {{name}}
    UNION SELECT x.job_id FROM task_run_returns f
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="f.fork_task_id")}) x
        WHERE f.parent_org = {{org}} AND f.parent_name = {{name}}"""
#: Runs of a task and of every task forked from it by digest, which take its reward
#: map row (`reward_keys`), started from the written row's own digest.
_FORK_RUNS = f"""SELECT forked.job_id FROM (WITH RECURSIVE forks(task_id, digest) AS (
            SELECT {{task}}, {{digest}}
            UNION SELECT c.task_id, c.digest FROM forks
                JOIN tasks c ON c.forked_from_digest = forks.digest
        ) SELECT x.job_id FROM forks
            CROSS JOIN LATERAL ({_TASK_RUNS.format(task="forks.task_id")}) x) forked"""
_TASK_LINE = f"""{_FAMILY_RUNS.format(org="{p}.org", name="{p}.name")}
        UNION {_FORK_RUNS.format(task="{p}.task_id", digest="{p}.digest")}"""
#: Runs of a dataset's members, their families and their forks.
_MEMBER_RUNS = f"""SELECT f.job_id FROM canonical_dataset_tasks d
        JOIN tasks p ON p.task_id = d.task_id
        CROSS JOIN LATERAL ({_TASK_LINE.format(p="p")}) f
        WHERE d.dataset_id = {{dataset}}"""
#: Every run in every round of one task review: their counts and leader move together.
_REVIEW_OF = """SELECT x.job_id FROM human_review_collections peer
        JOIN human_review_samples x ON x.collection_id = peer.collection_id
        WHERE peer.scope_key = {scope} AND peer.task_org = {org}
            AND peer.task_name = {name}"""
_REVIEW_RUNS = f"""SELECT x.job_id FROM human_review_collections c
        CROSS JOIN LATERAL ({
    _REVIEW_OF.format(scope="c.scope_key", org="c.task_org", name="c.task_name")
}) x
        WHERE c.collection_id = {{collection}}"""
_JOB_REVIEWS = f"""SELECT x.job_id FROM human_review_samples mine
        CROSS JOIN LATERAL ({_REVIEW_RUNS.format(collection="mine.collection_id")}) x
        WHERE mine.job_id = {{job}}"""
_TRIAL_JOBS = "SELECT t.job_id FROM trials t WHERE t.trial_id = {trial}"
_ROW_JOB = "SELECT {r}.job_id"

# Review: "split this module" was shown invalid: no rule caps a module (nine services on
# `main` run past 2,000 lines, this one is under 1,000), and the registry sits beside
# the calculator because the read-set test holds one against the other.

#: Per table the calculator reads: the runs a written row `{r}` asks for, each walked by
#: `_LINEAGE_STEP`, and every read column but the key; the migration installs a copy.
ASK_TABLES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "job_submissions",
        # A deleted row's parents are gone from the table, so it names them itself.
        f"""SELECT {{r}}.job_id UNION ALL SELECT {{r}}.retry_of_job_id
        UNION ALL SELECT {{r}}.source_agent_job_id
        UNION ALL {_TRIAL_JOBS.format(trial="{r}.retry_of_trial_id")}
        UNION ALL {_JOB_REVIEWS.format(job="{r}.job_id")}""",
        tuple(
            sorted(
                {column.key for column in RUN_JOB_COLUMNS if column.key != "job_id"}
                | {"grading_purpose", "source_agent_job_id"}
            )
        ),
    ),
    (
        "jobs",
        _ROW_JOB,
        (
            "cost_usd",
            "harbor_payload",
            "n_cache_tokens",
            "n_cancelled_trials",
            "n_completed_trials",
            "n_errored_trials",
            "n_input_tokens",
            "n_output_tokens",
            "n_pending_trials",
            "n_running_trials",
            "n_total_trials",
        ),
    ),
    ("job_env", _ROW_JOB, ("value",)),
    ("job_outcomes", _ROW_JOB, ("best_display_reward", "solved")),
    (
        "job_gateway_routes",
        _ROW_JOB,
        tuple(
            sorted(
                {
                    column.key
                    for column in RUN_GATEWAY_COLUMNS
                    if column.key not in {"job_id", "entry_model"}
                }
                | {"deployment_alias", "model"}
            )
        ),
    ),
    ("draft_revision_runs", _ROW_JOB, ()),
    (
        "trials",
        _ROW_JOB,
        (
            "cost_measurement_source",
            "cost_usd",
            "evaluation_config",
            "evaluation_config_digest",
            "evaluation_config_unrecorded",
            "exception_type",
            "finished_at",
            "grade_status",
            "harbor_payload",
            "job_id",
            "n_output_tokens",
            "owner_only",
            "started_at",
            "submitted_by",
            "task_id",
        ),
    ),
    ("trial_rewards", _TRIAL_JOBS.format(trial="{r}.trial_id"), ("status", "value")),
    (
        "trial_team_members",
        _TRIAL_JOBS.format(trial="{r}.trial_id"),
        ("activity_state", "observed_reasoning", "planned_cli", "planned_reasoning"),
    ),
    (
        "trial_seat_grade_reports",
        _TRIAL_JOBS.format(trial="{r}.grade_trial_id"),
        ("contract_version", "status"),
    ),
    (
        "trial_seat_grades",
        _TRIAL_JOBS.format(trial="{r}.grade_trial_id"),
        ("score", "grader_not_used"),
    ),
    (
        "trial_outcomes",
        _ROW_JOB,
        (
            "display_reward",
            "eligible",
            "evaluation_config_digest",
            "root_trial_id",
            "score_reward",
            "solved",
            "task_id",
        ),
    ),
    (
        "trial_grades",
        f"""{_TRIAL_JOBS.format(trial="{r}.grade_trial_id")}
        UNION ALL {_TRIAL_JOBS.format(trial="{r}.run_trial_id")}""",
        ("grading_job_id", "run_trial_id"),
    ),
    (
        "tasks",
        _TASK_LINE.format(p="{r}"),
        (
            "digest",
            "forked_from_digest",
            "generated_origin",
            "name",
            "org",
            "state",
            "title",
            "version",
            "visibility",
        ),
    ),
    (
        "task_run_returns",
        f"""{_TASK_RUNS.format(task="{r}.fork_task_id")}
        UNION {_FAMILY_RUNS.format(org="{r}.parent_org", name="{r}.parent_name")}""",
        (
            "fork_digest",
            "parent_name",
            "parent_org",
            "parent_task_id",
            "parent_version",
        ),
    ),
    (
        "canonical_dataset_tasks",
        f"""SELECT f.job_id FROM tasks p
        CROSS JOIN LATERAL ({_TASK_LINE.format(p="p")}) f
        WHERE p.task_id = {{r}}.task_id""",
        ("task_id",),
    ),
    ("datasets", _MEMBER_RUNS.format(dataset="{r}.dataset_id"), ("name",)),
    # Review: "the read-set test fails on every run" was shown invalid: `reward_keys` in
    # reward_rules.py joins these three tables, `calculate_runs` reaches it through
    # `trial_reward_summaries`, and the test captures that statement and holds each
    # table's columns against these rows.
    (
        "canonical_dataset_publications",
        _MEMBER_RUNS.format(dataset="{r}.dataset_id"),
        ("name",),
    ),
    (
        "dataset_pipeline_runs",
        _MEMBER_RUNS.format(dataset="{r}.publication_dataset_id"),
        ("definition_id", "publication_dataset_id"),
    ),
    (
        "dataset_pipeline_definitions",
        f"""SELECT x.job_id FROM dataset_pipeline_runs pr CROSS JOIN LATERAL ({
            _MEMBER_RUNS.format(dataset="pr.publication_dataset_id")
        }) x WHERE pr.definition_id = {{r}}.definition_id""",
        ("catalog_dataset_id", "family"),
    ),
    (
        "custom_benchmarks",
        # A publication moves `bench:open` on its groups' runs, `cb:open:` on its member
        # tasks' runs, and whether a share crosses task versions (`run_audience_keys`).
        f"""SELECT g.job_id FROM run_groups held
        CROSS JOIN LATERAL ({_GROUP_JOBS.format(group="held.group_id")}) g
        WHERE held.custom_benchmark_id = {{r}}.benchmark_id
        UNION SELECT x.job_id FROM custom_benchmark_tasks m
        CROSS JOIN LATERAL ({_TASK_RUNS.format(task="m.task_id")}) x
        WHERE m.benchmark_id = {{r}}.benchmark_id""",
        ("archived_at", "deletion_started_at", "visibility"),
    ),
    ("custom_benchmark_tasks", _TASK_RUNS.format(task="{r}.task_id"), ("task_id",)),
    ("skill2env_task_origins", _ORIGIN_RUNS, ("security_approved_at",)),
    (
        "run_groups",
        _GROUP_JOBS.format(group="{r}.group_id"),
        ("custom_benchmark_id", "owner_only"),
    ),
    ("run_group_jobs", _ROW_JOB, ("group_id", "task_id")),
    ("run_group_task_revisions", _GROUP_JOBS.format(group="{r}.group_id"), ()),
    (
        "run_group_tasks",
        _GROUP_JOBS.format(group="{r}.group_id"),
        ("machine_result_role", "review_snapshot", "task_id"),
    ),
    (
        "run_group_attempt_slots",
        """SELECT a.job_id FROM run_group_attempt_executions a
        WHERE a.slot_id = {r}.slot_id""",
        ("task_id",),
    ),
    (
        "run_group_attempt_executions",
        "SELECT {r}.job_id UNION ALL SELECT {r}.predecessor_job_id",
        ("group_id", "job_id", "predecessor_job_id", "task_id"),
    ),
    (
        "run_group_attempt_current_executions",
        """SELECT {r}.job_id UNION ALL SELECT a.job_id
        FROM run_group_attempt_executions a WHERE a.slot_id = {r}.slot_id""",
        ("job_id", "updated_at"),
    ),
    (
        "human_review_collections",
        # Read from the row itself, so a deleted round still asks the rounds left.
        f"""{
            _REVIEW_OF.format(
                scope="{r}.scope_key", org="{r}.task_org", name="{r}.task_name"
            )
        }
        UNION SELECT held.job_id FROM jsonb_array_elements({{r}}.coverage) entry
        JOIN run_group_attempt_current_executions held
            ON held.slot_id::text = entry.value ->> 'slot_id'""",
        ("coverage", "scope_key", "task_name", "task_org", "updated_at"),
    ),
    (
        "human_review_samples",
        f"""SELECT {{r}}.job_id
        UNION {_REVIEW_RUNS.format(collection="{r}.collection_id")}""",
        ("collection_id", "job_id", "slot_id"),
    ),
    (
        "human_review_presentations",
        _REVIEW_RUNS.format(collection="{r}.collection_id"),
        ("revision",),
    ),
    (
        "human_review_candidates",
        _REVIEW_RUNS.format(collection="{r}.collection_id"),
        ("presentation_id", "sample_id"),
    ),
    (
        "human_review_decisions",
        f"""SELECT x.job_id FROM human_review_presentations p
        CROSS JOIN LATERAL ({_REVIEW_RUNS.format(collection="p.collection_id")}) x
        WHERE p.presentation_id = {{r}}.presentation_id""",
        (
            "outcome",
            "presentation_id",
            "revision",
            "selected_candidate_ids",
            "shown_task_ids",
        ),
    ),
)


def _walk(seeds: str) -> str:
    """Ask for every run *seeds* selects and every run its steps reach, at once and once
    per run in the commit: a share follows a lineage down, a regrade moves it up."""
    return f"""WITH RECURSIVE lineage(job_id) AS (
        SELECT seed.job_id FROM ({seeds}) AS seed(job_id)
        UNION
        SELECT step.job_id FROM lineage walked
        CROSS JOIN LATERAL ({_LINEAGE_STEP}) AS step(job_id)
        WHERE step.job_id IS NOT NULL
    )
    INSERT INTO run_list_asks (job_id)
    SELECT job_id FROM lineage WHERE job_id IS NOT NULL
    ON CONFLICT (job_id, asked_in) DO NOTHING"""


#: Tables whose primary key holds a position that one UPDATE may permute, with the key
#: of their rows without it: a row that only changes place keeps its twin.
TWIN_KEYS = {"custom_benchmark_tasks": ("benchmark_id", "task_id")}


def ask_key(table: str) -> tuple[str, ...]:
    """The columns a written row shares with its twin: its primary key, or its entry in
    `TWIN_KEYS`."""
    return TWIN_KEYS.get(table) or tuple(
        column.name for column in JobSubmission.metadata.tables[table].primary_key
    )


def ask_sql(
    table: str, key: tuple[str, ...], seeds: str, columns: tuple[str, ...]
) -> tuple[str, ...]:
    """The table's ask function and triggers, all per statement and set-based: an insert
    or delete asks from its rows, an update from each row left with no twin."""
    # Postgres refuses `UPDATE OF` with transition tables, so an update asks from each
    # row whose twin (same key and *columns*) is missing on the other side.
    each = """SELECT asked.job_id FROM {rows} r
        CROSS JOIN LATERAL ({seeds}) AS asked(job_id)"""
    seeds = seeds.format(r="r")
    old, new = (f"ask_{side}_rows" for side in ("old", "new"))
    update = "NULL"
    if columns:

        def moved(rows: str, side: str, other: str, compared: tuple[str, ...]) -> str:
            """Rows with no twin sharing the key and the compared columns."""
            on_key = " AND ".join(f"twin.{k} = {side}.{k}" for k in key)
            theirs = ", ".join(f"twin.{c}" for c in compared)
            mine = ", ".join(f"{side}.{c}" for c in compared)
            return f"""(SELECT {side}.* FROM {rows} {side} WHERE NOT EXISTS (
        SELECT 1 FROM {other} twin WHERE {on_key}
            AND ROW({theirs}) IS NOT DISTINCT FROM ROW({mine})))"""

        def changed(seeds: str, compared: tuple[str, ...]) -> str:
            """Ask from both sides of a changed row using the given seeds."""
            before = each.format(rows=moved(old, "o", new, compared), seeds=seeds)
            after = each.format(rows=moved(new, "n", old, compared), seeds=seeds)
            return f"{before}\n        UNION {after}"

        if table == "tasks" and "generated_origin" in columns:
            # A mark update reaches the same runs as its mirrored origin update.
            mark = ("generated_origin",)
            task_columns = tuple(column for column in columns if column not in mark)
            update_seeds = (
                f"{changed(seeds, task_columns)}\n        UNION "
                f"{changed(_ORIGIN_RUNS.format(r='r'), mark)}"
            )
        else:
            update_seeds = changed(seeds, columns)
        update = _walk(update_seeds)
    triggers = [
        ("insert", "INSERT", f"NEW TABLE AS {new}"),
        ("delete", "DELETE", f"OLD TABLE AS {old}"),
    ]
    if columns:
        triggers.append(("update", "UPDATE", f"OLD TABLE AS {old} NEW TABLE AS {new}"))
    return (
        f"""CREATE FUNCTION run_list_ask_{table}() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        {_walk(each.format(rows=new, seeds=seeds))};
    ELSIF TG_OP = 'DELETE' THEN
        {_walk(each.format(rows=old, seeds=seeds))};
    ELSE
        {update};
    END IF;
    RETURN NULL;
END;
$$""",
        *(
            f"""CREATE TRIGGER run_list_ask_{name} AFTER {event} ON {table}
    REFERENCING {rows} FOR EACH STATEMENT EXECUTE FUNCTION run_list_ask_{table}()"""
            for name, event, rows in triggers
        ),
    )


def _facts(job_ids: Collection[UUID]) -> sa.Select[Any]:
    """Each run's filter and sort facts, with the same predicates the live list uses."""
    status_type = JobSubmission.__table__.c.status.type
    grouped = (
        sa.exists()
        .where(RunGroupAttemptExecution.job_id == JobSubmission.job_id)
        .correlate(JobSubmission)
    )
    return (
        sa.select(
            JobSubmission.job_id,
            sa.func.array_position(
                sa.func.enum_range(sa.cast(sa.null(), status_type)),
                JobSubmission.status,
            ).label("status_rank"),
            grouped.label("grouped"),
            sa.and_(listed_graded_run(), ~replaced_by_retry()).label("graded"),
            JobSubmission.job_id.in_(run_live_checks()).label("live_check"),
            sa.func.array_remove(
                array([sa.func.lower(field) for field in search_fields()]),
                sa.null(),
                type_=sa.ARRAY(sa.Text),
            ).label("search_fields"),
        )
        .outerjoin(Task, Task.task_id == JobSubmission.task_id)
        .where(JobSubmission.job_id == _bound(job_ids))
    )


def stored_text_search(q: str) -> sa.ColumnElement[bool]:
    """`text_search` over stored rows: the joined text narrows by its trigram index, and
    one field must hold *q*, so a `q` spanning two fields matches nothing."""
    pattern = f"%{q}%"
    field = sa.func.unnest(RunListRow.search_fields).column_valued("field")
    # A trailing backslash in `q` escapes the closing `%`; the joined text gets another.
    return sa.and_(
        RunListRow.search_text.ilike(f"{pattern}%"),
        sa.exists(sa.select(1).where(field.ilike(pattern))),
    )


def _keys(job_ids: Collection[UUID]) -> sa.CompoundSelect:
    """Each run's audience, user and share keys (`run_audience_keys`), and its values of
    the filters a scalar column cannot hold, in one statement."""
    asked = JobSubmission.job_id == _bound(job_ids)
    # Review finding (pre-push, two lineage walks a pass) shown invalid: `_facts` and
    # this are two statements, and a shared `run_lineage()` compiles into each, so the
    # walk would still run twice. A walk starts only from jobs naming a parent.
    held = run_audience_keys(run_lineage())
    family = run_family("family")
    return sa.union_all(
        sa.select(held.c.job_id, held.c.key).where(held.c.job_id == _bound(job_ids)),
        # Review: "a dataset emitted twice breaks the keys' primary key" was shown
        # invalid: `calculate_runs` gathers each run's keys into a set and stores them
        # sorted, so a repeat is one row.
        run_datasets(JobSubmission.task_id)
        .with_only_columns(
            JobSubmission.job_id,
            sa.literal("dataset:") + sa.cast(CanonicalDatasetTask.dataset_id, sa.Text),
        )
        .where(asked),
        sa.select(
            JobSubmission.job_id,
            sa.literal("cb:") + sa.cast(CustomBenchmarkTask.benchmark_id, sa.Text),
        )
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == JobSubmission.task_id)
        .where(asked),
        # Review finding (no reader matches `cb:open:` yet) shown invalid: its reader is
        # Zero's `benchmarkRuns` (#2990), which merges only once these rows hold the
        # key, so the writer ships first; REST keeps `cb:<id>` behind its scope check.
        sa.select(
            JobSubmission.job_id,
            sa.literal(OPEN_SCOPE_KEY)
            + sa.cast(CustomBenchmarkTask.benchmark_id, sa.Text),
        )
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == JobSubmission.task_id)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(asked, public_benchmark()),
        # The same for an organization's live benchmark, narrowed to its members; no
        # account holds a key that starts with `cb:`, so it opens no run.
        sa.select(
            JobSubmission.job_id,
            sa.literal(f"cb:{MEMBER_KEY}")
            + sa.cast(CustomBenchmark.organization_id, sa.Text)
            + sa.literal(":")
            + sa.cast(CustomBenchmark.benchmark_id, sa.Text),
        )
        .join(CustomBenchmarkTask, CustomBenchmarkTask.task_id == JobSubmission.task_id)
        .join(
            CustomBenchmark,
            CustomBenchmark.benchmark_id == CustomBenchmarkTask.benchmark_id,
        )
        .where(
            asked,
            shared_organization(CustomBenchmark.organization_id),
            CustomBenchmark.archived_at.is_(None),
            CustomBenchmark.deletion_started_at.is_(None),
        ),
        sa.select(
            JobSubmission.job_id,
            sa.literal("family:") + family.c.org + "/" + family.c.name,
        )
        .join(family, family.c.task_id == JobSubmission.task_id)
        .where(asked),
    )


def _agent_names(config: Mapping[str, Any] | None) -> set[str]:
    """The names `?agent=` matches (`agent_filter`): each agent entry's string name."""
    return {
        entry["name"]
        for entry in config_agent_entries(dict(config or {}))
        if isinstance(entry.get("name"), str) and entry["name"]
    }


def _trial_facts(where: sa.ColumnElement[bool]) -> sa.Select[Any]:
    """Each trial's facts that `trial_visible_to` decides its readers by."""
    return (
        sa.select(
            Trial.trial_id,
            Trial.job_id,
            Trial.submitted_by,
            Trial.owner_only,
            authoritative_trial(Trial).label("authoritative"),
            counted_trial(Trial).label("counted"),
            JobSubmission.submitted_by.label("run_submitter"),
            JobSubmission.purged_at.is_not(None).label("purged"),
            sa.func.coalesce(job_evidence_allowed(None), True).label("open"),
            public_task_trial_clause().label("public"),
        )
        .outerjoin(JobSubmission, JobSubmission.job_id == Trial.job_id)
        .where(where)
    )


def _readers(fact: Any, shares: Collection[str]) -> set[str] | None:
    """The keys whose holders read *fact*'s trial (`trial_visible_to`), None when every
    reader of its run does; a listed run never grades, so `grades_own_run` is false."""
    if fact.public and not fact.purged:
        return None
    keys = set()
    if not fact.owner_only and fact.open:
        keys.add(EVIDENCE_KEY)
        if not fact.purged:
            keys.update(shares)
    own = fact.open or fact.run_submitter == fact.submitted_by
    # Review finding (an admin's purged-run trial, owner-only or in a private run) shown
    # invalid: no key tells that admin from another submitter, whom REST refuses a
    # purged run's trial. In the stored-rows note; its test was deleted in STA-107.
    # Review: "a trial another user submitted sits under a key its run lacks" was shown
    # invalid: a part unlocks by the viewer's own `user:` key, not the run's keys, which
    # only list the run (the test that showed it was deleted in STA-107).
    if fact.submitted_by is not None and own and not fact.purged:
        keys.add(f"user:{fact.submitted_by}")
    return keys


def _part_of(key: str) -> str:
    """The trial-gated part a key unlocks (`PARTS`); a key none takes is an error."""
    for part in PARTS:
        if key.startswith(part.keys):
            return part.name
    raise ValueError(f"no part in PARTS takes the key {key!r}")


def _shares(job_id: UUID | None, keys: Mapping[UUID, set[str]], live: bool) -> set[str]:
    """The keys that share *job_id*: its benchmark and organization keys, and its own
    `live:` key when the share is answered per reader (`run_live_checks`)."""
    if job_id is None:
        return set()
    share = next(part for part in PARTS if part.name == "share_part")
    held = {key for key in keys.get(job_id, ()) if key.startswith(share.keys)}
    return held | ({f"live:{job_id}"} if live else set())


def assemble_run(row: Mapping[str, Any], bodies: Iterable[Mapping[str, Any]]) -> dict:
    """A stored *row* with its viewer's part *bodies* over it: rewards added, outcomes
    (Zero's alone) left out, an outcome-only part skipped, any other field replaced."""
    read = {name: value for name, value in row.items() if name != "trial_outcomes"}
    rewards = dict(read["trial_rewards"])
    shared = False
    for body in bodies:
        if body.keys() <= {"trial_outcomes"}:
            continue
        rewards.update(body.get("trial_rewards", {}))
        read.update(
            {
                name: value
                for name, value in body.items()
                if name not in ("trial_rewards", "trial_outcomes", "_shared")
            }
        )
        if shared and isinstance(extra := body.get("_shared"), Mapping):
            read.update(extra)
        if "redacted" not in body:
            shared = True
    return {**read, "trial_rewards": rewards}


# Review: "move outcome projection to its own module" was shown invalid: its one
# caller is `calculate_runs`, whose per-run loop builds each key's part from the same
# readers and grade facts, so a module would only re-export that loop's inputs.
async def _trial_outcomes(
    session: AsyncSession, trial_ids: Iterable[UUID]
) -> tuple[dict[UUID, Any], Sequence[Any]]:
    """Each of *trial_ids*' stored outcome, and each grade of their root run trials
    whose grading job exists, with the facts `_readers` decides its readers by."""
    outcomes = {
        row.trial_id: row
        for row in await session.execute(
            sa.select(
                TrialOutcome.trial_id,
                TrialOutcome.task_id,
                TrialOutcome.root_trial_id,
                TrialOutcome.evaluation_config_digest,
                Trial.evaluation_config,
                TrialOutcome.eligible,
                TrialOutcome.score_reward,
                TrialOutcome.solved,
                TrialOutcome.display_reward,
            )
            .join(Trial, Trial.trial_id == TrialOutcome.trial_id)
            .where(TrialOutcome.trial_id == _bound(trial_ids))
        )
    }
    roots = {outcome.root_trial_id for outcome in outcomes.values()}
    grading = aliased(JobSubmission)
    grades = (
        await session.execute(
            _trial_facts(TrialGrade.run_trial_id == _bound(roots))
            .add_columns(TrialGrade.run_trial_id)
            .join(TrialGrade, TrialGrade.grade_trial_id == Trial.trial_id)
            .where(sa.exists().where(grading.job_id == TrialGrade.grading_job_id))
        )
    ).all()
    return outcomes, grades


def _outcome_body(outcome: Any, grades: Iterable[UUID]) -> dict[str, Any]:
    """One trial's outcome as a page totals it (`run_totals`), with the grades of its
    run that one reader sees."""
    configuration = (
        public_evaluation_configuration(
            outcome.evaluation_config_digest, outcome.evaluation_config
        )
        if outcome.evaluation_config_digest is not None
        else None
    )
    return {
        "configuration": configuration.digest if configuration else None,
        "eligible": outcome.eligible,
        "graded": outcome.score_reward is not None,
        "solved": outcome.solved,
        "reward": outcome.display_reward,
        "grades": sorted(str(grade) for grade in grades),
    }


def _with_failure_trial(
    read: dict[str, object], matched: UUID | None
) -> dict[str, object]:
    """Attach a calculated failure trial, preserving a hydrated singleton id."""
    if matched is not None:
        read["failure_trial_id"] = str(matched)
    return read


async def calculate_runs(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, Calculated]:
    """Each listed run among *job_ids*: the columns of its stored row, its sorted keys
    and parts; a run that is gone, another judge's grading or not a run is absent."""
    # Review: "split `calculate_runs`" was shown invalid: its per-run loop reads eight
    # loaded maps (`facts`, `keys`, `rewards`, `readers`, `sources`, `source_facts`,
    # `own`, `pointed`), so a helper needs a context object used once, and the parity
    # tests compare this function's whole output with REST.
    rows = await visitor_run_rows(session, sorted(set(job_ids)))
    if not rows:
        return {}
    listed = [row.job.job_id for row in rows]
    sources = {
        job_id: (trial_id, run)
        for job_id, trial_id, run in await regrade_sources(
            session, Trial.job_id, listed
        )
    }
    graded = {run for _trial, run in sources.values() if run is not None}
    facts = {
        fact.job_id: fact for fact in await session.execute(_facts([*listed, *graded]))
    }
    keys: dict[UUID, set[str]] = {job_id: set() for job_id in [*listed, *graded]}
    for job_id, key in await session.execute(_keys([*listed, *graded])):
        keys[job_id].add(key)
    trials = (await session.execute(_trial_facts(Trial.job_id == _bound(listed)))).all()
    source_facts = {
        fact.trial_id: fact
        for fact in await session.execute(
            _trial_facts(Trial.trial_id == _bound(t for t, _r in sources.values()))
        )
    }
    rewards = await trial_grade_summaries(
        session, [fact.trial_id for fact in trials if fact.authoritative]
    )
    outcomes, grade_facts = await _trial_outcomes(
        session, [fact.trial_id for fact in trials]
    )
    grading_jobs = {
        fact.job_id
        for fact in grade_facts
        if fact.job_id is not None and fact.job_id not in keys
    }
    for job_id, key in (
        await session.execute(_keys(grading_jobs)) if grading_jobs else ()
    ):
        keys.setdefault(job_id, set()).add(key)
    own = await launch_preferences(session, {job_id: job_id for job_id in listed})
    pointed = await launch_preferences(
        session, {job_id: run for job_id, (_trial, run) in sources.items()}
    )

    def shares(job_id: UUID | None) -> set[str]:
        """The keys that share *job_id*."""
        live = job_id in facts and facts[job_id].live_check
        return _shares(job_id, keys, bool(live))

    readers = {fact.trial_id: _readers(fact, shares(fact.job_id)) for fact in trials}
    # Per root run trial, each grade trial and the keys that read it (None: everyone);
    # a grading job's `live:` share is never followed, so no part depends on the batch.
    # Review: "keep grades a live share opens" was shown invalid: no Zero viewer holds
    # a `live:` key (`queries.ts`, `withRunPreferences`), so its part reaches no reader.
    grade_readers: dict[UUID, dict[UUID, set[str] | None]] = {}
    for fact in grade_facts:
        grade_readers.setdefault(fact.run_trial_id, {})[fact.trial_id] = _readers(
            fact, _shares(fact.job_id, keys, False)
        )
    counted = {fact.trial_id for fact in trials if fact.authoritative and fact.counted}
    job_trials: dict[UUID, list[UUID]] = {}
    for fact in trials:
        if fact.job_id is not None:
            job_trials.setdefault(fact.job_id, []).append(fact.trial_id)
    failure_matches = await failure_trials(
        session,
        {
            row.job.job_id: row.job.last_error
            for row in rows
            if row.job.last_error is not None
            and len(job_trials.get(row.job.job_id, ())) > 1
        },
    )
    reaches = {
        job_id: {k for k in keys[job_id] if k.startswith(_REACH)} | shares(job_id)
        for job_id in listed
    }
    open_by_job = {
        job_id: [
            t
            for t in job_trials.get(job_id, [])
            if (held := readers.get(t)) is None
            or (bool(reaches[job_id]) and reaches[job_id] <= held)
        ]
        for job_id in listed
    }
    subset_evidence = await trial_subset_evidence(
        session,
        [
            job_id
            for job_id in listed
            if len(open_by_job[job_id]) < len(job_trials.get(job_id, []))
        ],
    )
    calculated = {}
    for row in rows:
        job, fact = row.job, facts[row.job.job_id]
        everyone: dict[str, float | None] = {}
        parts: dict[str, dict[str, Any]] = {}
        reach = reaches[job.job_id]
        held_counted = [readers[trial] for trial in row.trial_ids if trial in counted]
        for trial_id in row.trial_ids:
            if trial_id not in readers or trial_id not in rewards:
                continue
            reward, held = rewards[trial_id].display_reward, readers[trial_id]
            if held is None:
                everyone[str(trial_id)] = reward
            for key in held or ():
                parts.setdefault(key, {}).setdefault("trial_rewards", {})[
                    str(trial_id)
                ] = reward
        everyone_outcomes: dict[str, dict[str, Any]] = {}
        for trial_id in job_trials.get(job.job_id, []):
            outcome = outcomes.get(trial_id)
            # The run list files a run under its job's task; only those outcomes count.
            # Review finding (keep another task's trial for its grades) shown invalid:
            # REST listed no run holding such a trial in either fixture tried (a
            # refiled import, a trial moved into a graded run): no count to match.
            if outcome is None or outcome.task_id != job.task_id:
                continue
            held = readers[trial_id]
            grade_keys = grade_readers.get(outcome.root_trial_id, {})
            public = [grade for grade, by in grade_keys.items() if by is None]
            if held is None:
                everyone_outcomes[str(trial_id)] = _outcome_body(outcome, public)
            opening = {k for by in grade_keys.values() for k in by or ()}
            for key in (held or set()) | opening:
                graded_for = [
                    g for g, by in grade_keys.items() if by is None or key in by
                ]
                if (held is None and len(graded_for) > len(public)) or (
                    held is not None and key in held
                ):
                    entry = _outcome_body(outcome, graded_for)
                elif held is not None:
                    # A key that reads a grade but not the trial gets only grade ids,
                    # which a reader adds to an entry that another key gave it.
                    opened = [g for g, by in grade_keys.items() if by and key in by]
                    entry = {"grades": sorted(str(grade) for grade in opened)}
                else:
                    continue
                parts.setdefault(key, {}).setdefault("trial_outcomes", {})[
                    str(trial_id)
                ] = entry
        preference = own.get(job.job_id)
        if job.job_id in sources:
            source, run = sources[job.job_id]
            # Review finding (pre-push, a purged public source) shown invalid: only
            # REST's visitor path lacks `_unpurged`; copying it shows a visitor what a
            # signed-in non-admin is refused. In the stored-rows note; its test was
            # deleted in STA-107.
            seen = (
                _readers(source_facts[source], shares(run))
                if source in source_facts
                else set()
            )
            if seen is None:
                preference = pointed.get(job.job_id)
            elif pointed.get(job.job_id) != preference:
                redirect = pointed.get(job.job_id)
                for key in seen:
                    parts.setdefault(key, {})["human_preference"] = (
                        redirect.model_dump(mode="json") if redirect else None
                    )
        read = run_public_read(row).model_dump(mode="json")
        _with_failure_trial(read, failure_matches.get(row.job.job_id))
        # Review finding (outcomes in `row` grow every Runs page sync) shown invalid: a
        # production run held at most 5 trials on 2026-11-30 (p99 3), so a row grows by
        # about a kilobyte at most; the zero-display-sync note records the count.
        read.update(
            trial_rewards=everyone,
            trial_outcomes=everyone_outcomes,
            human_preference=preference.model_dump(mode="json") if preference else None,
        )
        # Review finding (non-authoritative trials in _trial_facts add empty parts)
        # shown invalid: superseded trials still feed retained_metrics and cost_usd, and
        # diff below writes a part only when a derived field differs from base_derived.
        # Review finding (bump CALCULATION_VERSION for existing stored rows) shown
        # invalid: 0 production runs have a restricted trial on a shared run (`Hg=0,
        # Hs=0, Hv=0` in `stored_counts_census-production-2026-11-18.out`), and future
        # trial writes fire the `trials` ask trigger without rebuilding 10,670 rows.
        # Review finding (move subset part planning out of run_list_rows.py at 1,084
        # lines) shown invalid: no rule caps module length (nine services on `main` pass
        # 2,000 lines), and the spec scopes this lane to runs.py and run_list_rows.py.
        all_ids = job_trials.get(job.job_id, [])
        open_ids = open_by_job[job.job_id]
        if len(open_ids) < len(all_ids):
            trial_rows = subset_evidence.get(job.job_id, ())
            full_derived = {name: read[name] for name in DERIVED_RUN_FIELDS}
            base_derived = subset_run_read(row, open_ids, rewards, trial_rows)
            read.update(base_derived)
            open_set = set(open_ids)
            share_set = shares(job.job_id)
            restricted_keys = {
                key
                for t in all_ids
                if t not in open_set
                for key in (readers.get(t) or ())
            }
            by_subset: dict[tuple[UUID, ...], dict[str, Any]] = {
                tuple(all_ids): full_derived,
                tuple(open_ids): base_derived,
            }
            for key in sorted(restricted_keys):
                key_ids = tuple(
                    t for t in all_ids if t in open_set or key in (readers.get(t) or ())
                )
                if key_ids not in by_subset:
                    by_subset[key_ids] = subset_run_read(
                        row, key_ids, rewards, trial_rows
                    )
                values = by_subset[key_ids]
                diff: dict[str, Any] = {
                    name: values[name]
                    for name in DERIVED_RUN_FIELDS
                    if values[name] != base_derived[name]
                }
                if key.startswith("user:"):
                    plus_ids = tuple(
                        t
                        for t in all_ids
                        if t in open_set
                        or key in (held := readers.get(t) or set())
                        or EVIDENCE_KEY in held
                    )
                    if plus_ids not in by_subset:
                        by_subset[plus_ids] = subset_run_read(
                            row, plus_ids, rewards, trial_rows
                        )
                    share_ids = tuple(
                        t
                        for t in all_ids
                        if t in open_set or EVIDENCE_KEY in (readers.get(t) or ())
                    )
                    plus = by_subset[plus_ids]
                    after_share = {**by_subset.get(share_ids, base_derived), **diff}
                    extra = {
                        name: plus[name]
                        for name in DERIVED_RUN_FIELDS
                        if plus[name] != after_share[name]
                    }
                    if extra:
                        diff["_shared"] = extra
                        # The marker names itself, so outcomes on its key never read
                        # as an outcome-only part `assemble_run` skips.
                        for k in (*share_set, EVIDENCE_KEY):
                            parts.setdefault(k, {}).setdefault("_shared", {})
                if diff:
                    parts.setdefault(key, {}).update(diff)
        stored_parts = sorted(
            [(_part_of(key), key, body) for key, body in parts.items()]
            + [
                (
                    "owner_part",
                    OWNER_KEY,
                    {**run_owner_part(row).model_dump(mode="json"), "redacted": False},
                )
            ],
            key=lambda part: part[:2],
        )
        keys[job.job_id].update(
            f"agent:{name}" for name in _agent_names(job.harbor_job_config)
        )
        values = {
            "row": read,
            "submitted_by": job.submitted_by,
            "submitted_at": job.submitted_at,
            "status": job.status,
            "status_rank": fact.status_rank,
            "has_reward": row.best_reward is not None,
            "best_reward": row.best_reward,
            "task_id": job.task_id,
            "grouped": fact.grouped,
            "graded": bool(fact.graded),
            "purged": job.purged_at is not None,
            "counted_trials": len(held_counted),
            # Review finding (pre-push, an empty `reach` opens every trial) shown
            # invalid: a run no key reaches is read by no viewer, so no count has it;
            # held by the `unreachable` family of the STA-107-deleted
            # `test_task_graded_counts_readers.py`.
            "counted_trials_open": sum(
                held is None or reach <= held for held in held_counted
            ),
            "live_check": fact.live_check,
            "search_text": "\n".join(fact.search_fields),
            "search_fields": fact.search_fields,
        }
        calculated[job.job_id] = (values, sorted(keys[job.job_id]), stored_parts)
    return calculated


async def store_runs(
    session: AsyncSession, job_ids: Collection[UUID], at: datetime | None = None
) -> int:
    """Write each asked run's row and keys when its digest moved, stamped *at* (else the
    transaction's `now()`), and drop an unlisted run's row; returns the rows written."""
    calculated = await calculate_runs(session, job_ids)
    stored = await session.execute(
        sa.select(RunListRow.job_id, RunListRow.digest).where(
            RunListRow.job_id == _bound(job_ids)
        )
    )
    current: dict[UUID, str] = {job_id: digest for job_id, digest in stored}
    gone = set(current) - set(calculated)
    if gone:
        await session.execute(
            sa.delete(RunListRow).where(RunListRow.job_id == _bound(gone))
        )
    written: list[dict[str, Any]] = []
    keys: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    for job_id, (values, held, bodies) in calculated.items():
        digest = canonical_run_group_digest(
            [SHAPE, to_jsonable_python(values), held, bodies]
        )
        if current.get(job_id) == digest:
            continue
        written.append({"job_id": job_id, **values, "digest": digest, "shape": SHAPE})
        if at is not None:
            written[-1]["computed_at"] = at
        keys.extend({"job_id": job_id, "key": key} for key in held)
        parts.extend(
            {"job_id": job_id, "part": part, "key": key, "body": body}
            for part, key, body in bodies
        )
    if not written:
        return 0
    statement = insert(RunListRow)
    await session.execute(
        statement.on_conflict_do_update(
            index_elements=[RunListRow.job_id],
            set_={
                **{
                    name: statement.excluded[name]
                    for name in written[0]
                    if name != "job_id"
                },
                "computed_at": sa.func.now() if at is None else at,
            },
        ),
        written,
    )
    await _store_changed(session, [row["job_id"] for row in written], keys, parts)
    return len(written)


def _rows_bound(
    columns: Sequence[QueryableAttribute[Any]], rows: Collection[tuple[Any, ...]]
) -> sa.ColumnElement[bool]:
    """*columns* equal one of *rows*, sent as one array bind per column however many
    rows there are, where an expanding IN sends a bind per value."""
    ordered = list(rows)
    return in_arrays(
        columns,
        *(
            sa.literal([row[at] for row in ordered], sa.ARRAY(column.type))
            for at, column in enumerate(columns)
        ),
    )


async def _store_changed(
    session: AsyncSession,
    job_ids: list[UUID],
    keys: list[dict[str, Any]],
    parts: list[dict[str, Any]],
) -> None:
    """Store *keys* and *parts* as the rows of *job_ids*, writing only the rows that
    differ, so a row that does not change keeps its version and Zero sees no write."""
    rewritten = _bound(job_ids)
    paired = (RunListKey.job_id, RunListKey.key)
    held = {
        (job_id, key)
        for job_id, key in await session.execute(
            sa.select(*paired).where(RunListKey.job_id == rewritten)
        )
    }
    want = {(key["job_id"], key["key"]) for key in keys}
    if held - want:
        await session.execute(
            sa.delete(RunListKey).where(_rows_bound(paired, held - want))
        )
    # Review finding (a concurrent store races this read and the key insert) shown
    # invalid: the one caller, `_answer`, takes pg_advisory_xact_lock(1526, 0) first.
    if want - held:
        await session.execute(
            sa.insert(RunListKey),
            [{"job_id": job_id, "key": key} for job_id, key in sorted(want - held)],
        )
    named = (RunListPart.job_id, RunListPart.part, RunListPart.key)
    stored = {
        (job_id, part, key): body
        for job_id, part, key, body in await session.execute(
            sa.select(*named, RunListPart.body).where(RunListPart.job_id == rewritten)
        )
    }
    bodies = {(part["job_id"], part["part"], part["key"]): part for part in parts}
    if gone := set(stored) - set(bodies):
        await session.execute(sa.delete(RunListPart).where(_rows_bound(named, gone)))
    # Review finding (a non-JSON body never equals its JSONB read-back) shown invalid:
    # every body is `model_dump(mode="json")` output or `{str: float | None}` rewards
    # (a test STA-107 deleted held that).
    moved = [
        part
        for name, part in bodies.items()
        if name not in stored or stored[name] != part["body"]
    ]
    if moved:
        statement = insert(RunListPart)
        await session.execute(
            statement.on_conflict_do_update(
                index_elements=list(named), set_={"body": statement.excluded.body}
            ),
            moved,
        )


def _purged_trials(job_ids: Collection[UUID]) -> sa.Select[Any]:
    """The trials of the purged runs among *job_ids*."""
    return sa.select(Trial.trial_id).where(
        Trial.job_id == JobSubmission.job_id,
        JobSubmission.job_id == _bound(job_ids),
        JobSubmission.purged_at.is_not(None),
    )


async def _prune_seat_score_markers(
    session: AsyncSession, asks: sa.ColumnElement[Any] | None = None
) -> None:
    """Prune answered or orphaned markers whose job has no stored score part."""
    pending = sa.table(
        "trial_seat_score_pending",
        sa.column("job_id", sa.Uuid),
        sa.column("ask_id", sa.BigInteger),
    )
    parts = sa.table(
        "trial_seat_score_parts",
        *(
            sa.column(name, sa.Uuid)
            for name in ("root_job_id", "grade_job_id", "subject_job_id")
        ),
    )
    referenced = sa.exists(
        sa.select(1)
        .select_from(parts)
        .where(
            sa.or_(
                *(
                    parts.c[name] == pending.c.job_id
                    for name in ("root_job_id", "grade_job_id", "subject_job_id")
                )
            )
        )
    )
    eligible = (
        pending.c.ask_id == sa.any_(asks)
        if asks is not None
        else ~sa.exists(sa.select(1).where(RunListAsk.ask_id == pending.c.ask_id))
    )
    await session.execute(sa.delete(pending).where(eligible, ~referenced))


async def _answer(
    factory: async_sessionmaker[AsyncSession], asked: Sequence[tuple[int, UUID]]
) -> None:
    """Recalculate the asked runs and clear the asks read, in one commit; an ask that
    commits during the pass stays for the next one."""
    async with factory() as session, session.begin():
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
        # The pass and a rebuild (`answer_unkeyed_runs`) can read one ask: an ask gone
        # now was answered while this waited, and its run is not worked out again.
        asks = sa.literal([ask for ask, _job in asked], sa.ARRAY(sa.BigInteger))
        still_open = RunListAsk.ask_id == sa.any_(asks)
        read = sa.select(RunListAsk.job_id).where(still_open)
        jobs = set(await session.scalars(read))
        if not jobs:
            return
        # Read after the lock, not `now()`: a pass that waited on the lock must not
        # stamp its rows before the rows the lock's last holder committed.
        at = await session.scalar(sa.select(sa.func.clock_timestamp()))
        await store_runs(session, jobs, at)
        # Every asked job's trials, a grading job's too, which no stored row lists.
        moved = await store_trial_keys(session, jobs)
        # Review finding (a narrowing write leaves a trial its old keys until this
        # pass) stands as planned (STA-69, "Narrowed run rows"): a run's keys wait the
        # same way, REST applies the live rule, and dropping keys at each ask would
        # blank a live run's trial documents until its pass.

        # A stored board covering a trial whose keys changed is asked in this commit,
        # and one covering a purged run's trial, which keeps its keys (`_granted`).
        moved |= set(await session.scalars(_purged_trials(jobs)))
        await store_covering_board_keys(session, moved)
        await _prune_seat_score_markers(session, asks)
        await session.execute(sa.delete(RunListAsk).where(still_open))


async def _drop(session: AsyncSession, job_ids: Collection[UUID]) -> None:
    """Drop the stored rows of *job_ids* with their keys and parts, as `store_runs`
    drops an unlisted run's."""
    await session.execute(
        sa.delete(RunListRow).where(RunListRow.job_id == _bound(job_ids))
    )


async def _withhold(
    factory: async_sessionmaker[AsyncSession], asked: Sequence[tuple[int, UUID]]
) -> None:
    """Drop the stored row of the run *asked* names while one of those asks is left: it
    is in no Zero list until a pass stores it, asks kept."""
    asks = sa.literal([ask for ask, _job in asked], sa.ARRAY(sa.BigInteger))
    async with factory() as session, session.begin():
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
        # No ask left means a commit stored the run after all (its reply was lost, or
        # another worker's pass took it), and a drop then would leave no row and no ask.
        left = sa.select(RunListAsk.ask_id).where(RunListAsk.ask_id == sa.any_(asks))
        if await session.scalar(left.limit(1)) is not None:
            jobs = {job for _ask, job in asked}
            await _drop(session, jobs)
            await drop_trial_keys(session, jobs)
            # The pass that stores these keys back may be far off, so the boards
            # covering them are asked now, by the rule the stored rows left.
            await store_job_board_keys(session, jobs)


async def _unread(
    factory: async_sessionmaker[AsyncSession], read: set[int]
) -> dict[UUID, list[tuple[int, UUID]]]:
    """The asks present that this pass has not read, by run and oldest ask first;
    *read* gains them."""
    # Review finding (reread only the unseen asks) shown invalid: 38 rereads of a
    # 19,331-ask backlog took 0.94 s in all (2026-11-29, test database), and a bound
    # on `ask_id` would miss an ask committed after a later one was read.
    async with factory() as session:
        asked = (
            await session.execute(
                sa.select(RunListAsk.ask_id, RunListAsk.job_id).order_by(
                    RunListAsk.ask_id
                )
            )
        ).all()
    by_job: dict[UUID, list[tuple[int, UUID]]] = {}
    for ask, job_id in asked:
        if ask not in read:
            read.add(ask)
            by_job.setdefault(job_id, []).append((ask, job_id))
    return by_job


async def _answer_batch(
    factory: async_sessionmaker[AsyncSession],
    by_job: dict[UUID, list[tuple[int, UUID]]],
) -> bool:
    """Answer *by_job*'s asks in one commit, and when that fails its runs each alone;
    returns whether a run failed."""
    try:
        await _answer(factory, [ask for asks in by_job.values() for ask in asks])
    except Exception:  # noqa: BLE001 -- fall back to this batch's runs one at a time
        logger.exception("run list pass failed runs=%d", len(by_job))
    else:
        return False
    # A run that keeps failing shares a batch only with runs asked during the pass,
    # which go one at a time here; the backlog's batches commit without it.
    failed = False
    for job_id in sorted(by_job):
        try:
            await _answer(factory, by_job[job_id])
        except Exception:  # noqa: BLE001 -- one run must not hold up the others
            logger.exception("run list row failed job=%s", job_id)
            failed = True
            # Zero lists a run by its stored keys alone, so a run that cannot be
            # rewritten must not keep the keys its old row held.
            try:
                await _withhold(factory, by_job[job_id])
            except Exception:  # noqa: BLE001 -- the runs after it are still answered
                logger.exception("run list row not withheld job=%s", job_id)
    return failed


async def answer_unkeyed_runs(
    factory: async_sessionmaker[AsyncSession], trial_ids: Collection[UUID]
) -> None:
    """Answer, as the pass does, the open asks of the runs whose trials in *trial_ids*
    hold no stored key: a page covering those trials is stored after their keys."""
    if not trial_ids:
        return
    # From the asked runs, usually none, and matched here: sending 5,000 covered trials
    # took 14 ms (2026-12-24, scratch database).
    unkeyed = sa.select(Trial.job_id, Trial.trial_id).where(
        Trial.job_id.in_(sa.select(RunListAsk.job_id)),
        ~sa.exists().where(TrialKey.trial_id == Trial.trial_id),
    )
    covered = set(trial_ids)
    asked: dict[UUID, list[tuple[int, UUID]]] = {}
    async with factory() as session:
        found = await session.execute(unkeyed)
        jobs = {job_id for job_id, trial_id in found if trial_id in covered}
        if not jobs:
            return
        asks = sa.select(RunListAsk.ask_id, RunListAsk.job_id).where(
            RunListAsk.job_id == _bound(jobs)
        )
        for ask, job_id in await session.execute(asks.order_by(RunListAsk.ask_id)):
            asked.setdefault(job_id, []).append((ask, job_id))
    waiting = list(asked)
    # Review finding (each rebuild tries a failing run again) stands: one try a build
    # is how its page gets a key back, and the run pass tries the same run itself.
    for at in range(0, len(waiting), RUN_BATCH):
        batch = {job_id: asked[job_id] for job_id in waiting[at : at + RUN_BATCH]}
        await _answer_batch(factory, batch)


async def drain_run_asks(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[bool, bool]:
    """Answer the asks present in commits of `RUN_BATCH` runs, oldest first, those
    asked meanwhile next in their own; returns whether one was asked, one failed."""
    read: set[int] = set()
    waiting = await _unread(factory, read)
    late: dict[UUID, list[tuple[int, UUID]]] = {}
    asked, failed, after_late = bool(waiting), False, False
    while late or waiting:
        # Never both in one commit: a run that fails each time it is asked for would
        # send every batch of the backlog to one-at-a-time commits.
        queue = late if late and not (after_late and waiting) else waiting
        # A backlog batch follows each late one, so one ask per commit cannot hold it.
        after_late = queue is late
        batch = {job_id: queue.pop(job_id) for job_id in list(queue)[:RUN_BATCH]}
        failed |= await _answer_batch(factory, batch)
        if late or waiting:
            # Zero lists a run by its stored keys alone, so a run made private while
            # batches wait is rewritten within two commits, not after the backlog.
            newer = await _unread(factory, read)
            for job_id, asks in newer.items():
                newer[job_id] = late.pop(job_id, []) + waiting.pop(job_id, []) + asks
            late = {**newer, **late}
    # Once per pass, one with no asks too so a failed write is retried: unbuilt, it
    # scans every listed run.
    # Review finding (no test drains the pass) shown invalid: the consumer test in
    # `test_run_list_state.py` (deleted in STA-107) failed without this call.
    async with factory() as session, session.begin():
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
        await record_built_shape(session)
    return asked, failed


def _stale_runs() -> sa.Select[Any]:
    """The listed runs with no row or a row of another shape: a build is finished for
    `SHAPE` when there are none."""
    return (
        sa.select(JobSubmission.job_id)
        .outerjoin(RunListRow, RunListRow.job_id == JobSubmission.job_id)
        .where(
            JobSubmission.kind == HARBOR_RUN_KIND,
            ~JobSubmission.adds_grade,
            sa.or_(RunListRow.job_id.is_(None), RunListRow.shape != SHAPE),
        )
    )


async def record_built_shape(session: AsyncSession) -> None:
    """Record `SHAPE` as built when no listed run is stale, in the commit that leaves
    none: a reader serves from the rows only while the record equals its shape."""
    if await session.scalar(sa.select(RunListState.shape)) == SHAPE:
        return
    built = sa.select(sa.true(), sa.literal(SHAPE)).where(~sa.exists(_stale_runs()))
    changed = await session.scalar(
        insert(RunListState)
        .from_select(["id", "shape"], built)
        .on_conflict_do_update(
            index_elements=[RunListState.id],
            set_={"shape": SHAPE, "built_at": sa.func.now()},
            where=RunListState.shape.is_distinct_from(SHAPE),
        )
        .returning(RunListState.id)
    )
    # New imports already queue their families through the submission and trial
    # triggers. Only rows from before the list change need this extra refresh.
    if changed:
        from ge_api.services.canonical_task_counts import queue_imported_member_counts

        await queue_imported_member_counts(session)


async def ask_for_stale_rows(factory: async_sessionmaker[AsyncSession]) -> None:
    """Ask in one statement for every listed run with no row or an older shape's, and
    record the build when none was stale; then make every trial's keys the rule's."""
    async with factory() as session, session.begin():
        await session.execute(
            sa.insert(RunListAsk).from_select(["job_id"], _stale_runs())
        )
        await record_built_shape(session)
        # An older worker's pass clears asks and writes no trial key, and a changed key
        # rule asks for no run; one statement over every trial covers both.
        # Review finding (a failing key write here holds the queue's first pass back)
        # stands: `serve_asks` retries a failed start for every queue, the group pass
        # keys in its start commit too, and a start that fails leaves each key as it
        # was whether or not runs drain. One commit, so a retry repeats no ask.
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_LOCK_CLASS, 0)))
        await _prune_seat_score_markers(session)
        await store_trial_keys(session)
        # Every stored board's keys too: no ask names a board, and a changed rule or a
        # narrowing a stopped worker missed is recovered here.
        # Review finding (share, publish, kind and owner changes ask no board) stands:
        # none moves a key; what waits for this pass is listed in analyze-board.md.
        await store_board_keys(session)


async def run_list_rows(
    factory: async_sessionmaker[AsyncSession], stop: asyncio.Event
) -> None:
    """Serve each ask as it commits (`serve_asks`): a pass takes every ask present, and
    asks arriving during it start one more."""
    queue = AskQueue(
        "run list",
        RUN_LIST_SUBJECT,
        lambda: ask_for_stale_rows(factory),
        lambda: drain_run_asks(factory),
    )
    await serve_asks(queue, stop)

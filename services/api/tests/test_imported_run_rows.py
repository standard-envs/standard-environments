"""An imported run is listed for its owner with its own facts, and for nobody else."""

from __future__ import annotations

import inspect
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import JobSubmission, Task
from ge_api.schemas import RunRead
from ge_api.services import (
    attempt_outcome_backfill,
    dataset_leaderboard,
    owned_run_deletion,
    public_benchmarks,
    publication_ranking,
    run_list_rows,
    run_totals,
    run_visibility,
    runs,
    score_projection,
)
from ge_api.services.imported_runs import imported_run_read
from ge_api.services.trial_policy import completed_graded_run
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
OTHER_ADMIN = Principal(user_id="operator", role=Role.ADMIN)
ADMITS = "job_submissions.imported_history IS NOT NULL"
REFUSES = "job_submissions.imported_history IS NULL"
#: What `job_evidence_allowed` compiles to: an owner-only job needs its submitter.
OWNER_ONLY = "harbor_job_config ->> 'owner_only'"


def _sql(statement: Any) -> str:
    """The Postgres text of *statement* with its values inlined."""
    return str(
        statement.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


def _where(clause: sa.ColumnElement[bool]) -> str:
    """The Postgres text of a job read filtered by *clause*."""
    return _sql(sa.select(JobSubmission.job_id).where(clause))


def _counts(principal: Principal) -> str:
    """The Postgres text of *principal*'s live graded counts for one family."""
    return _sql(
        run_visibility._graded_counts_select(
            [("org", "task")],
            run_visibility.job_visible_to(principal),
            run_visibility.trial_visible_to(principal),
        )
    )


def _meta(**changes: Any) -> dict[str, Any]:
    """The provenance `_project` stores for a comparable team attempt."""
    return {
        "executed": "sha256:" + "a" * 64,
        "grader": "sha256:" + "b" * 64,
        "configuration": "lineup",
        "roster": {"lead": {"model": "opus"}, "member": {"model": "gpt"}},
        "control": False,
        "partial": False,
        "earned": 4,
        "available": 5,
        "usage": {"usd": 11.4, "unpriced": 1},
        "revision": "abc123",
        "version": 2,
        "comparable": True,
        **changes,
    }


def _job(meta: dict[str, Any] | None, **changes: Any) -> JobSubmission:
    """One run as the importer saves it or, with no *meta*, a hosted launch."""
    fields: dict[str, Any] = {
        "job_id": uuid4(),
        "kind": "harbor_run",
        "status": RunStatus.SUCCEEDED,
        "environment": "docker",
        "submitted_by": "owner",
        "harbor_job_config": {
            "agents": [{"name": "team", "model_name": "unknown"}],
            **({"owner_only": True} if meta else {}),
        },
        "attempts": 1,
        "imported_history": meta,
        **changes,
    }
    return JobSubmission(**fields)


def _row(job: JobSubmission, trial_ids: tuple = (), **changes: Any) -> runs.RunRow:
    """The hydrated row of *job*, listing *trial_ids*."""
    row = runs.RunRow(
        job=job,
        stats=None,
        task=None,
        dataset=None,
        best_reward=None,
        trial_ids=trial_ids,
        evaluation_configurations=(),
        evaluation_configuration_unresolved_count=0,
        evaluation_configuration_unrecorded=(),
        reasoning_efforts=(),
        replaced_by_job_id=None,
        replaced_by_job_status=None,
    )
    return replace(row, **changes)


@pytest.mark.parametrize(
    ("meta", "version"),
    [(_meta(version=3), 3), (_meta(version=None), None), (None, 3)],
    ids=["proven", "unknown", "hosted"],
)
def test_a_run_row_names_no_version_for_an_import_that_proved_none(meta, version):
    """An unproven import is only filed under the task it was pushed with."""
    task = Task(task_id=uuid4(), org="team", name="task", version=3)
    read = runs.run_read(_row(_job(meta, task_id=task.task_id), task=task), OWNER)
    assert (read.task_id, read.task_version) == (task.task_id, version)


def test_the_viewer_lists_and_counts_admit_imports():
    """The live list, the by-tasks list, the stored flag and the counts agree."""
    filters = runs.RunFilters(graded_only=True)
    for sql in (
        _where(runs.run_conditions(OWNER, filters)),
        _where(runs.graded_run_conditions(OWNER)),
        _sql(run_list_rows._facts([uuid4()])),
        _counts(OWNER),
    ):
        assert ADMITS in sql
    assert ADMITS not in _where(runs.run_conditions(OWNER, runs.RunFilters()))


def test_public_rules_still_refuse_imports():
    """Rankings, visitors, projection and deletion protection keep the narrow rule."""
    family = sa.select(Task.task_id)
    for sql in (
        _where(completed_graded_run()),
        _where(sa.and_(*publication_ranking.shared_scored_run_conditions())),
        _where(run_visibility._visitor_runs()),
        _sql(sa.select(score_projection._family_jobs(None, family))),
    ):
        assert REFUSES in sql and ADMITS not in sql
    # These build their statement inside a longer read, so the rule they name is held.
    for module in (attempt_outcome_backfill, dataset_leaderboard, owned_run_deletion):
        source = inspect.getsource(module)
        assert "completed_graded_run(" in source and "listed_graded" not in source


@pytest.mark.parametrize("viewer", [public_benchmarks.STRANGER, OTHER_ADMIN])
def test_only_the_submitter_passes_the_owner_only_rule(viewer):
    """A stranger and an admin each need their own user id on an owner-only run."""
    for sql in (_where(runs.graded_run_conditions(viewer)), _counts(viewer)):
        assert OWNER_ONLY in sql
        assert f"job_submissions.submitted_by = '{viewer.user_id}'" in sql


@pytest.mark.parametrize("audience", ["public", "signed_in", "evidence"])
async def test_shared_counts_keep_the_owner_only_rule(audience, monkeypatch):
    """No audience's stored count reads an owner-only job, whichever arm lists it."""
    seen: list[Any] = []

    async def read(_session, families, jobs, trials, *, shared_jobs=None):
        """Keep the statement the audience's clauses build."""
        seen.append(
            run_visibility._graded_counts_select(
                families, jobs, trials, shared_jobs=shared_jobs
            )
        )
        return {}

    monkeypatch.setattr(run_visibility, "_graded_counts_for_clauses", read)
    await run_visibility.audience_graded_counts(
        AsyncMock(), audience, [("org", "task")]
    )
    sql = _sql(seen[0])
    arms = sql.split("graded_jobs AS")[1].split("SELECT")
    assert OWNER_ONLY in sql
    assert "submitted_by = " not in "".join(arms)
    # The shared walk is the slow one; an arm no import can pass is not built there.
    assert (ADMITS in sql) is (audience != "signed_in")


def test_purged_imports_stay_hidden():
    """The wider rule does not reach past the purge filter of any graded read."""
    purge = "job_submissions.purged_at IS NULL"
    filters = runs.RunFilters(graded_only=True)
    assert purge in _where(runs.run_conditions(OWNER, filters))
    assert purge in _where(runs.graded_run_conditions(OWNER))
    counts = _counts(OWNER)
    # Two families of arms (versions, returned forks) under each of the two rules.
    assert counts.count(purge) == 4


@pytest.mark.parametrize(
    ("meta", "changes", "label"),
    [
        ({}, {}, None),
        ({"control": True, "comparable": False}, {}, "control"),
        ({"partial": True, "comparable": False}, {}, "partial"),
        ({}, {"retry_of_trial_id": uuid4()}, "regrade"),
        ({"earned": None, "comparable": False}, {}, "ungraded"),
        ({"earned": None, "comparable": False}, {"status": RunStatus.FAILED}, None),
    ],
)
def test_imported_run_read_labels_models_and_comparison(meta, changes, label):
    """The shared projection maps label, models, source trial and comparison key."""
    job = _job(_meta(**meta), **changes)
    trial_id = uuid4()
    read = imported_run_read(job, trial_id, "model", "config")
    assert read is not None
    assert read.label == label
    assert read.models == ["gpt", "opus"]
    assert read.source_trial_id == job.retry_of_trial_id
    assert (read.comparison is None) is (not _meta(**meta)["comparable"])


def test_an_import_shows_its_points_and_never_bills_them():
    """The recorded spend is shown beside the run, not as the run's cost."""
    job = _job(_meta(version=None, comparable=False))
    trial_id = uuid4()
    imported = imported_run_read(job, trial_id, None, None)
    read = runs.run_public_read(_row(job, (trial_id,), imported=imported))
    assert read.imported is not None
    wire = read.model_dump(mode="json")["imported"]
    assert (wire["earned"], wire["available"]) == (4, 5)
    assert wire["version"] is None and wire["executed"] == "sha256:" + "a" * 64
    assert wire["comparison"] is None
    assert (wire["usage_usd"], wire["unpriced"]) == (11.4, 1)
    assert read.cost_usd is None and "revision" not in wire


async def test_a_superseded_original_still_names_its_trial():
    """Its trial left `trial_ids` with the regrade, so only `imported` can open it."""
    job, hosted = _job(_meta()), _job(None)
    trial_id = uuid4()
    session = AsyncMock()
    session.execute.return_value = [(job.job_id, trial_id, None, "config")]
    seeds = [
        runs.RunRowSeed(job=j, stats=None, task=None, dataset=None, best_reward=None)
        for j in (job, hosted)
    ]
    reads = await runs._imported_by_job(session, seeds)
    assert set(reads) == {job.job_id}
    row = runs.run_public_read(_row(job, (), imported=reads[job.job_id]))
    assert row.trial_ids == [] and row.imported is not None
    assert row.imported.trial_id == trial_id
    # An authority filter here would drop exactly this trial.
    assert "EXISTS" not in _sql(session.execute.call_args.args[0]).upper()


async def test_a_hosted_page_reads_and_says_nothing_new():
    """A hosted run costs no extra statement and its row gains only a null."""
    job = _job(None)
    session = AsyncMock()
    seed = runs.RunRowSeed(
        job=job, stats=None, task=None, dataset=None, best_reward=None
    )
    assert await runs._imported_by_job(session, [seed]) == {}
    session.execute.assert_not_awaited()
    assert runs.run_public_read(_row(job)).imported is None


def _outcome(task_id, *, solved: bool | None, **changes: Any) -> SimpleNamespace:
    """One stored outcome of an import, as `_import_totals` selects it."""
    fields: dict[str, Any] = {
        "trial_id": uuid4(),
        "task_id": task_id,
        "evaluation_config_digest": "config",
        "authoritative": True,
        "outcome_class": "scored",
        "score_reward": float(bool(solved)),
        "solved": solved,
        "display_reward": float(bool(solved)),
        "status": RunStatus.SUCCEEDED,
        "imported_history": _meta(),
        **changes,
    }
    return SimpleNamespace(**fields)


async def test_import_totals_keep_lineups_apart(monkeypatch):
    """Each lineup totals its own scored attempts, no control or superseded one."""
    task_id = uuid4()
    solo = _meta(roster={"lead": {"model": "opus"}})
    outcomes = [
        _outcome(task_id, solved=True),
        _outcome(task_id, solved=False),
        _outcome(task_id, solved=True, imported_history=solo),
        # Comparable imports that each miss one thing a scored sample needs.
        _outcome(task_id, solved=True, authoritative=False),
        _outcome(task_id, solved=True, outcome_class="void"),
        _outcome(task_id, solved=True, score_reward=None),
        _outcome(task_id, solved=True, status=RunStatus.FAILED),
        _outcome(task_id, solved=None, score_reward=1.0),
        _outcome(
            task_id,
            solved=False,
            imported_history=_meta(control=True, comparable=False),
        ),
    ]
    page = []
    for meta in (_meta(), solo):
        job = _job(meta, task_id=task_id)
        imported = imported_run_read(job, uuid4(), None, "config")
        page.append(runs.run_public_read(_row(job, imported=imported)))
    monkeypatch.setattr(run_totals, "family_states", AsyncMock(return_value={}))
    monkeypatch.setattr(run_totals, "_configuration_totals", AsyncMock(return_value={}))
    session = AsyncMock()
    session.execute.return_value = outcomes
    result = await run_totals.task_run_totals(session, OWNER, {task_id: page})
    team, alone = result[task_id].configurations
    keys = [row.imported.comparison for row in page if row.imported]
    assert [team.configuration_digest, alone.configuration_digest] == keys
    assert (team.graded_count, team.success_count) == (2, 1)
    assert team.pass_at_k == {"1": 0.5, "2": 1}
    assert team.best_trial_id == outcomes[0].trial_id
    assert (alone.graded_count, alone.success_count) == (1, 1)
    sql = _sql(session.execute.call_args.args[0])
    assert ADMITS in sql and OWNER_ONLY in sql
    # The row keys itself by the trial's digest; the outcome's copy can lag it.
    assert "trials.evaluation_config_digest" in sql
    assert "trial_outcomes.evaluation_config_digest" not in sql
    assert "job_submissions.purged_at IS NULL" in sql


async def test_historical_rounds_without_platform_credentials(monkeypatch):
    """Only matching complete historical configurations contribute to pass@k."""
    task_id = uuid4()
    meta_one = _meta(roster={}, configuration="one", earned=1, available=1)
    meta_two = _meta(roster={}, configuration="two", earned=0, available=1)
    meta_none = _meta(roster={}, configuration=None, earned=1, available=1)
    outcomes = [
        _outcome(
            task_id,
            solved=solved,
            evaluation_config_digest=None,
            imported_history={**meta, "earned": int(solved)},
        )
        for meta, solved in (
            (meta_one, True),
            (meta_one, False),
            (meta_two, False),
            (meta_none, True),
        )
    ]
    page = []
    for meta in (meta_one, meta_two, meta_none):
        job = _job(meta, task_id=task_id)
        imported = imported_run_read(job, uuid4(), "model", None)
        page.append(runs.run_public_read(_row(job, imported=imported)))
    assert page[0].imported and page[1].imported and page[2].imported
    assert page[0].imported.comparison != page[1].imported.comparison
    assert page[2].imported.comparison is None
    monkeypatch.setattr(run_totals, "family_states", AsyncMock(return_value={}))
    monkeypatch.setattr(run_totals, "_configuration_totals", AsyncMock(return_value={}))
    session = AsyncMock()
    session.execute.return_value = outcomes
    result = await run_totals.task_run_totals(session, OWNER, {task_id: page})
    first, second = result[task_id].configurations
    assert first.configuration_digest == page[0].imported.comparison
    assert first.pass_at_k == {"1": 0.5, "2": 1}
    assert second.configuration_digest == page[1].imported.comparison
    assert second.pass_at_k == {"1": 0}
    sql = _sql(session.execute.call_args.args[0])
    assert "job_submissions.purged_at IS NULL" in sql
    assert "job_submissions.imported_history IS NOT NULL" in sql


async def test_a_hosted_page_totals_without_an_import_read(monkeypatch):
    """Totals of hosted runs send the statements they sent before."""
    task_id = uuid4()
    row = RunRead(job_id=uuid4(), kind="harbor_run", status="succeeded")
    monkeypatch.setattr(run_totals, "family_states", AsyncMock(return_value={}))
    monkeypatch.setattr(run_totals, "_configuration_totals", AsyncMock(return_value={}))
    session = AsyncMock()
    page = row.model_copy(update={"task_id": task_id})
    await run_totals.task_run_totals(session, OWNER, {task_id: [page]})
    session.execute.assert_not_awaited()


def test_a_benchmark_keys_only_runs_of_its_own_versions():
    """A `cb:` key joins on the exact task row, so another version's import has none."""
    sql = _sql(run_list_rows._keys([uuid4()]))
    arm = next(part for part in sql.split("UNION") if "'cb:' ||" in part)
    assert "custom_benchmark_tasks.task_id = job_submissions.task_id" in arm


def test_imported_job_counts_still_require_authoritative_graded_trials():
    """Check the shared trial filter after the hosted and imported jobs are combined."""
    jobs, trials = _counts(OWNER).rsplit("FROM graded_jobs JOIN trials", 1)
    imports = jobs.split(ADMITS)[1:]
    assert len(imports) == 2
    for arm in imports:
        assert (
            "NOT IN (SELECT DISTINCT superseded_agent_jobs.job_id"
            in arm.split("UNION ALL", 1)[0]
        )
    assert "retry_of_trial_id = trials.trial_id" in trials
    assert "grading_purpose = 'replace'" in trials
    assert "trials.finished_at IS NOT NULL AND trials.exception_type IS NULL" in trials
    # TrialReward.outcome_shape requires a non-null value for every scored row.
    reward = trials.split("trials.finished_at IS NOT NULL", 1)[1]
    assert "dimension = 'reward' AND trial_rewards.status = 'scored'" in reward
    assert "AND NOT (EXISTS" in reward.split("trial_rewards.status = 'scored'", 1)[1]
    assert "trial_rewards.status = 'errored'" in reward


async def test_a_trial_summary_carries_its_imports_facts_and_a_hosted_one_none():
    """A summary read by id says what the import's own run row says; a hosted
    trial's says nothing."""
    source = uuid4()
    imported = _job(_meta(), retry_of_trial_id=source)
    hosted = _job(None)
    trials = {uuid4(): imported, uuid4(): hosted}
    rows = [
        SimpleNamespace(
            trial_id=trial_id,
            started_at=None,
            finished_at=None,
            agent_name="team-harness",
            agent_version=None,
            model_name="unknown",
            evaluation_config_digest="sha256:config",
            cost_usd=None,
            n_input_tokens=None,
            n_cache_tokens=None,
            n_output_tokens=None,
            metrics=None,
            efforts=None,
            kwargs=None,
            team_seats=None,
            configured_effort=None,
            imported_history=job.imported_history,
            retry_of_trial_id=job.retry_of_trial_id,
            status=job.status,
        )
        for trial_id, job in trials.items()
    ]
    session = AsyncMock()
    session.execute.return_value = rows
    read = await runs.read_trial_summaries(session, list(trials), OWNER)
    of_import, of_hosted = (read[trial_id].imported for trial_id in trials)
    assert of_import is not None
    assert (of_import.earned, of_import.available, of_import.usage_usd) == (4, 5, 11.4)
    assert (of_import.label, of_import.source_trial_id) == ("regrade", source)
    assert of_hosted is None
    # The visibility rules query `job_submissions` themselves, apart from the join.
    sql = _sql(session.execute.call_args.args[0])
    assert OWNER_ONLY in sql
    assert "FROM job_submissions " in sql

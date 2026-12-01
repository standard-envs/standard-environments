"""A task family's stored run rows, with the parts a viewer's keys unlock, carry the
trial outcomes that total each configuration and count each run's grades like REST."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from custom_benchmark_rounds_api_support import STRANGER, _digest, _trial
from run_totals_support import _project, _public_family
from test_run_audience_keys import VIEWERS
from test_run_list_rows import _migration
from test_score_projection import _regrade

from ge_api.db.tables import (
    ADDITIONAL_GRADING,
    JobSubmission,
    RunListAsk,
    RunListKey,
    RunListPart,
    RunListRow,
    Task,
    TrialOutcome,
)
from ge_api.services import run_list_rows as stored
from ge_api.services.leaderboard_scoring import binary_pass_at_k
from ge_api.services.run_list_reads import graded_runs_by_tasks
from ge_api.services.run_totals import task_run_totals
from ge_api.services.run_visibility import viewer_run_keys
from ge_core.models.task import TaskVisibility
from ge_core.ports.runner import RunStatus

#: The viewers whose pages are compared: the run owner and a stranger.
READERS = ("benchmark owner", "benchmark grantee")
OUTCOME_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261130_run_list_trial_outcomes.py"
)


async def _stored_family(session, principal, task) -> list[tuple[RunListRow, dict]]:
    """Each stored row of *task*'s family the viewer reads, its outcomes merged from the
    row and unlocked parts: grades unioned, a grades-only entry adding to no trial."""
    every = list(await session.scalars(sa.select(JobSubmission.job_id)))
    await stored.store_runs(session, every)
    keys = list(await viewer_run_keys(session, principal))
    family = f"family:{task.org}/{task.name}"
    held = sa.exists().where(RunListKey.job_id == RunListRow.job_id)
    rows = (
        await session.scalars(
            sa.select(RunListRow).where(
                ~RunListRow.purged,
                held.where(RunListKey.key == family),
                held.where(RunListKey.key.in_(keys)),
            )
        )
    ).all()
    parts = (
        await session.scalars(
            sa.select(RunListPart).where(
                RunListPart.job_id.in_([row.job_id for row in rows]),
                RunListPart.key.in_(keys),
                RunListPart.part != "owner_part",
            )
        )
    ).all()
    merged = []
    for row in rows:
        outcomes: dict[str, dict] = {}
        bodies = [row.row.get("trial_outcomes", {})] + [
            part.body.get("trial_outcomes", {})
            for part in parts
            if part.job_id == row.job_id
        ]
        for body in bodies:
            for trial_id, entry in body.items():
                seen = outcomes.get(trial_id, {})
                outcomes[trial_id] = {
                    **seen,
                    **entry,
                    "grades": sorted(
                        set(seen.get("grades", [])) | set(entry["grades"])
                    ),
                }
        # A grades-only entry adds to a trial another key opened, and opens none itself.
        outcomes = {t: entry for t, entry in outcomes.items() if "eligible" in entry}
        merged.append((row, outcomes))
    return merged


def _fold(family: list[tuple[RunListRow, dict]]) -> tuple[list[dict], dict[str, int]]:
    """The configuration totals and grade counts a page of *family*'s graded rows
    shows, folded from every row's outcomes the way the browser folds them."""
    tallies: dict[tuple[str, str], dict[str, Any]] = {}
    for row, outcomes in family:
        for trial_id, entry in outcomes.items():
            if not entry["eligible"] or entry["configuration"] is None:
                continue
            tally = tallies.setdefault(
                (str(row.task_id), entry["configuration"]),
                {"trials": 0, "graded": 0, "successes": 0, "best": None, "id": None},
            )
            tally["trials"] += 1
            tally["graded"] += entry["graded"]
            tally["successes"] += entry["solved"] is True
            reward = entry["reward"]
            if reward is not None and (
                tally["best"] is None
                or reward > tally["best"]
                or (reward == tally["best"] and trial_id < tally["id"])
            ):
                tally["best"], tally["id"] = reward, trial_id
    listed = [(row, outcomes) for row, outcomes in family if row.graded]
    shown = {
        (str(row.task_id), configuration["digest"])
        for row, _outcomes in listed
        for configuration in row.row["evaluation_configurations"]
    }
    totals = [
        {
            "task_id": key[0],
            "configuration_digest": key[1],
            "trial_count": tally["trials"],
            "graded_count": tally["graded"],
            "success_count": tally["successes"],
            "best_reward": tally["best"],
            "best_trial_id": tally["id"],
            "pass_at_k": binary_pass_at_k(
                [
                    [True] * tally["successes"]
                    + [False] * (tally["graded"] - tally["successes"])
                ],
                include_pass_at_1=True,
            )
            if tally["graded"]
            else {},
        }
        for key, tally in sorted(tallies.items())
        if key in shown
    ]
    grades = {
        trial_id: len(outcomes[trial_id]["grades"])
        for row, outcomes in listed
        for trial_id in row.row["trial_ids"]
        if trial_id in outcomes and len(outcomes[trial_id]["grades"]) > 1
    }
    return totals, grades


async def _assert_rest_parity(session, task) -> None:
    """For each reader, the stored family folds to the totals and grade counts that
    REST's batch page (`POST /runs/by-tasks`) answers."""
    for name in READERS:
        principal = VIEWERS[name]
        pages = await graded_runs_by_tasks(
            session, principal, task_ids=[task.task_id], limit=50
        )
        page = (
            await task_run_totals(
                session, principal, {task.task_id: pages[task.task_id][0]}
            )
        )[task.task_id]
        totals, grades = _fold(await _stored_family(session, principal, task))
        expected = sorted(
            (total.model_dump(mode="json") for total in page.configurations),
            key=lambda total: (total["task_id"], total["configuration_digest"]),
        )
        assert totals == expected, name
        assert grades == {str(k): v for k, v in page.grade_counts.items()}, name


async def test_stored_outcomes_total_every_run_of_the_family(session, users):
    """25 graded trials of one configuration total like REST, best reward included."""
    task, group = await _public_family(session)
    for index, reward in enumerate([1.0] * 10 + [0.5] * 15):
        await _trial(
            session,
            group,
            task,
            reward=reward,
            finished_at=datetime(2026, 10, 1, tzinfo=UTC) + timedelta(minutes=index),
        )
    await _project(session, task)

    await _assert_rest_parity(session, task)


async def test_an_owner_only_run_totals_only_for_its_submitter(session, users):
    """A stranger's owner-only run reaches only the stranger's fold, through a part."""
    task, group = await _public_family(session)
    await _trial(session, group, task, reward=1.0)
    hidden, hidden_trial = await _trial(
        session, group, task, reward=0.0, submitted_by=STRANGER
    )
    hidden.harbor_job_config = {"owner_only": True}
    hidden_trial.owner_only = True
    await session.flush()
    await _project(session, task)

    await _assert_rest_parity(session, task)
    rows = {row.job_id: row.row for row in await session.scalars(sa.select(RunListRow))}
    assert rows[hidden.job_id]["trial_outcomes"] == {}


async def test_regrades_and_another_judge_count_as_grades(session, users):
    """A regrade and another judge's grading are grades of one run, and only the
    grades a viewer may read are counted for that viewer."""
    task, group = await _public_family(session)
    _job, original = await _trial(session, group, task, reward=0.2)
    now = datetime.now(UTC)
    hidden_job, hidden = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.5,
        status=RunStatus.SUCCEEDED,
        at=now - timedelta(hours=1),
    )
    hidden_job.submitted_by = STRANGER
    hidden_job.harbor_job_config = {"owner_only": True}
    hidden.submitted_by = STRANGER
    hidden.owner_only = True
    await _regrade(
        session, group, task, original, reward=0.9, status=RunStatus.SUCCEEDED, at=now
    )
    other_job, _other = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.1,
        status=RunStatus.SUCCEEDED,
        at=now + timedelta(minutes=1),
    )
    other_job.grading_purpose = ADDITIONAL_GRADING
    await session.flush()
    await _project(session, task)

    await _assert_rest_parity(session, task)


async def test_a_grade_read_by_a_key_the_trial_lacks_counts_for_its_reader(
    session, users
):
    """On a private task, the benchmark owner reads a stranger's trial by the share and
    their own owner-only regrade of it by their own key: REST counts both grades."""
    task, group = await _public_family(session)
    task.visibility = TaskVisibility.PRIVATE
    _job, original = await _trial(
        session, group, task, reward=0.2, submitted_by=STRANGER
    )
    regrade, grade = await _regrade(
        session,
        group,
        task,
        original,
        reward=0.5,
        status=RunStatus.SUCCEEDED,
        at=datetime.now(UTC),
    )
    regrade.harbor_job_config = {"owner_only": True}
    grade.owner_only = True
    await session.flush()
    await _project(session, task)

    await _assert_rest_parity(session, task)


async def test_a_grade_whose_job_is_gone_is_stored_beside_a_listed_regrade(
    session, users
):
    """A grade trial whose job was deleted (`trials.job_id` is SET NULL) stores beside
    another regrade that the pass does not list, instead of failing the batch."""
    task, group = await _public_family(session)
    job, original = await _trial(session, group, task, reward=0.2)
    now = datetime.now(UTC)
    _gone_job, gone = await _regrade(
        session, group, task, original, reward=0.5, status=RunStatus.SUCCEEDED, at=now
    )
    await _regrade(
        session,
        group,
        task,
        original,
        reward=0.9,
        status=RunStatus.SUCCEEDED,
        at=now + timedelta(minutes=1),
    )
    await _project(session, task)
    gone.job_id = None
    await session.flush()

    await stored.store_runs(session, [job.job_id])

    stored_row = await session.get(RunListRow, job.job_id)
    assert stored_row is not None
    assert str(original.trial_id) in stored_row.row["trial_outcomes"]


async def test_a_grade_whose_grading_job_was_deleted_counts_like_rest(session, users):
    """A regrade whose grading job row was deleted is no grade of the run, as REST's
    grade count (an inner join on `grading_job_id`) leaves it out."""
    task, group = await _public_family(session)
    job, original = await _trial(session, group, task, reward=0.2)
    now = datetime.now(UTC)
    gone_job, _gone = await _regrade(
        session, group, task, original, reward=0.5, status=RunStatus.SUCCEEDED, at=now
    )
    await _regrade(
        session,
        group,
        task,
        original,
        reward=0.9,
        status=RunStatus.SUCCEEDED,
        at=now + timedelta(minutes=1),
    )
    await _project(session, task)
    await session.execute(
        sa.delete(JobSubmission).where(JobSubmission.job_id == gone_job.job_id)
    )
    await session.flush()

    await stored.store_runs(session, [job.job_id])

    await _assert_rest_parity(session, task)


async def test_a_runs_outcome_parts_do_not_depend_on_its_batch(session, users):
    """A run's outcome parts are the same whether its regrade on a newer private task
    version, a share answered live, is stored in the same batch or in another."""
    task, group = await _public_family(session)
    job, original = await _trial(session, group, task, reward=0.2)
    newer = Task(
        org=task.org,
        name=task.name,
        version=2,
        digest=_digest(f"task-{uuid4()}"),
        archive_digest=_digest(f"archive-{uuid4()}"),
        contributor_id=task.contributor_id,
        title=task.title,
        visibility=TaskVisibility.PRIVATE,
    )
    session.add(newer)
    await session.flush()
    regrade, _grade = await _regrade(
        session,
        group,
        newer,
        original,
        reward=0.5,
        status=RunStatus.SUCCEEDED,
        at=datetime.now(UTC),
    )
    await _project(session, task)

    async def outcome_parts(batch) -> dict[str, Any]:
        """The original run's outcome parts by key once *batch* is stored."""
        for table in (RunListPart, RunListKey, RunListRow):
            await session.execute(sa.delete(table))
        await stored.store_runs(session, batch)
        parts = await session.scalars(
            sa.select(RunListPart).where(
                RunListPart.job_id == job.job_id, RunListPart.has_outcomes
            )
        )
        return {part.key: part.outcomes for part in parts}

    alone = await outcome_parts([job.job_id])
    assert alone == await outcome_parts([job.job_id, regrade.job_id])
    await _assert_rest_parity(session, task)


async def test_a_run_with_no_job_task_adds_nothing(session, users):
    """An imported run with no job task is never totalled, stored or live."""
    task, group = await _public_family(session)
    await _trial(session, group, task, reward=1.0)
    imported, _trial_row = await _trial(session, group, task, reward=0.0, member=False)
    imported.task_id = None
    await session.flush()
    await _project(session, task)

    await _assert_rest_parity(session, task)


async def test_rest_reads_of_a_stored_row_carry_no_trial_outcomes(session, users):
    """Trial outcomes feed only Zero's fold: `assemble_run` leaves them out of the
    `RunRead` REST builds, from the row and from every part."""
    row = {"trial_rewards": {}, "trial_outcomes": {"a": {"grades": []}}}
    body = {"trial_rewards": {"b": 1.0}, "trial_outcomes": {"b": {"grades": []}}}

    assembled = stored.assemble_run(row, [body])

    assert "trial_outcomes" not in assembled
    assert assembled["trial_rewards"] == {"b": 1.0}


def test_an_outcome_only_part_opens_no_shared_overlay() -> None:
    """A part that holds only trial outcomes (a grading job's share key) is no share of
    the run: a later part's `_shared` fields stay off the REST read."""
    row = {"trial_rewards": {}, "best_reward": 0.2}
    outcomes_only = {"trial_outcomes": {"t": {"grades": ["g"]}}}
    own = {"redacted": True, "_shared": {"best_reward": 0.9}}

    assembled = stored.assemble_run(row, [outcomes_only, own])

    assert assembled["best_reward"] == 0.2


def test_a_share_marker_holding_outcomes_still_opens_the_shared_overlay() -> None:
    """The marker `calculate_runs` leaves on a share key beside a `_shared` fix opens
    the run even when that key also holds outcomes, so later `_shared` fields apply."""
    row = {"trial_rewards": {}, "best_reward": 0.2}
    marker = {"trial_outcomes": {"t": {"grades": ["g"]}}, "_shared": {}}
    own = {"redacted": True, "_shared": {"best_reward": 0.9}}

    assembled = stored.assemble_run(row, [marker, own])

    assert assembled["best_reward"] == 0.9


#: A new value for each column the outcome ask tracks, from the stored one.
_CHANGED: dict[str, Any] = {
    "display_reward": lambda value: (value or 0.0) / 2 - 0.25,
    "eligible": lambda value: not value,
    "evaluation_config_digest": lambda value: f"{value}-changed",
    "root_trial_id": lambda _value: uuid4(),
    "score_reward": lambda value: (value or 0.0) / 2 - 0.25,
    "solved": lambda value: not value,
    "task_id": lambda _value: uuid4(),
}


@pytest.mark.parametrize("column", sorted(_CHANGED))
async def test_a_changed_outcome_asks_for_its_run(session, users, column) -> None:
    """A projection that changes a stored outcome asks for the run that lists it."""
    task, group = await _public_family(session)
    job, trial = await _trial(session, group, task, reward=1.0)
    await _project(session, task)
    await stored.store_runs(session, [job.job_id])
    await session.execute(sa.delete(RunListAsk))

    current = await session.scalar(
        sa.select(getattr(TrialOutcome, column)).where(
            TrialOutcome.trial_id == trial.trial_id
        )
    )
    await session.execute(
        sa.update(TrialOutcome)
        .where(TrialOutcome.trial_id == trial.trial_id)
        .values({column: _CHANGED[column](current)})
    )

    asked: set[UUID] = set(await session.scalars(sa.select(RunListAsk.job_id)))
    assert job.job_id in asked


@pytest.mark.parametrize("change", ["delete", "insert"])
async def test_a_removed_or_added_outcome_asks_for_its_run(
    session, users, change
) -> None:
    """Deleting a stored outcome, or projecting it again once gone, asks for its run."""
    task, group = await _public_family(session)
    job, trial = await _trial(session, group, task, reward=1.0)
    await _project(session, task)
    await stored.store_runs(session, [job.job_id])
    gone = sa.delete(TrialOutcome).where(TrialOutcome.trial_id == trial.trial_id)
    if change == "insert":
        await session.execute(gone)
    await session.execute(sa.delete(RunListAsk))

    if change == "insert":
        await _project(session, task)
    else:
        await session.execute(gone)

    asked: set[UUID] = set(await session.scalars(sa.select(RunListAsk.job_id)))
    assert job.job_id in asked


def test_the_outcome_migration_installs_the_live_ask(monkeypatch) -> None:
    """The migration, a frozen copy of the registry's `trial_outcomes` row, installs
    that row's live `ask_sql` in order and adds both part columns in one rewrite."""
    installed = _migration(OUTCOME_MIGRATION)
    steps = MagicMock()
    monkeypatch.setattr(installed, "op", steps)
    installed.upgrade()

    [(table, seeds, columns)] = installed.ASK_TABLES
    assert (table, seeds, columns) in stored.ASK_TABLES
    asks = [
        args[0]
        for name, args, _kwargs in steps.mock_calls
        if name == "execute" and args[0].startswith("CREATE")
    ]
    assert asks[:4] == list(
        stored.ask_sql(table, stored.ask_key(table), seeds, columns)
    )
    rewrites = [
        args[0]
        for name, args, _kwargs in steps.mock_calls
        if name == "execute"
        and re.search(r"ALTER TABLE\s+run_list_parts\s+ADD", args[0])
    ]
    assert len(rewrites) == 1


@pytest.mark.parametrize("upgraded", [False, True], ids=["downgrade", "upgrade"])
def test_the_outcome_migration_moves_the_grades_ask_with_the_registry(
    monkeypatch, upgraded
) -> None:
    """The outcome migration replaces the `trial_grades` ask with the live registry's,
    which watches `grading_job_id`, and a downgrade puts back the one before it."""
    installed = _migration(OUTCOME_MIGRATION)
    steps = MagicMock()
    monkeypatch.setattr(installed, "op", steps)
    if upgraded:
        installed.upgrade()
    else:
        installed.downgrade()

    table, seeds, columns = next(
        row for row in stored.ASK_TABLES if row[0] == "trial_grades"
    )
    if not upgraded:
        columns = tuple(column for column in columns if column != "grading_job_id")
    expected = stored.ask_sql(table, stored.ask_key(table), seeds, columns)[0]
    replaced = [
        args[0]
        for name, args, _kwargs in steps.mock_calls
        if name == "execute" and "run_list_ask_trial_grades()" in args[0]
    ]
    assert replaced[0] == expected.replace(
        "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1
    )
    assert "grading_job_id" in columns or not upgraded

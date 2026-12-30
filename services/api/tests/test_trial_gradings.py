"""A run's gradings: the counted one, then the original, then regrades by age."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from row_shape_support import (
    DIGEST,
    is_stored_digest,
    scored_criterion,
    scored_reward,
    unset_required,
)
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobSubmission, Trial, TrialCriterionResult, TrialReward
from ge_api.services import trial_gradings as gradings
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.reward_map import RewardMapRow

VIEWER = Principal(user_id="owner", role=Role.CONTRIBUTOR)


def _at(day: int) -> datetime:
    """A submission time *day* days into December."""
    return datetime(2026, 12, day, tzinfo=UTC)


class _Rows(list[Any]):
    """The result of an `execute`: iterable, with `.all()` as SQLAlchemy's has."""

    def all(self) -> list[Any]:
        """Every row."""
        return list(self)


def _trial(**fields: Any) -> Trial:
    """A transient trial row shaped as ingest writes it."""
    return Trial(
        **{
            "trial_id": uuid4(),
            "job_id": uuid4(),
            "trial_name": "task__abc",
            "task_name": "task",
            "agent_name": "codex",
            "credential_source": CredentialSource.UNKNOWN,
            "task_id": None,
            "harbor_payload": None,
            "n_output_tokens": None,
            **fields,
        }
    )


def test_the_trial_helper_carries_every_column_ingest_writes() -> None:
    """The fixture sets each required `Trial` column, as ingest does."""
    assert unset_required(_trial()) == []


def test_the_reward_helper_is_a_scored_row_the_table_stores() -> None:
    """A scored reward has its status, a value, and no error or failure kind."""
    row = scored_reward(uuid4(), "reward", 0.5)
    assert (row.status, row.value, row.error, row.kind) == ("scored", 0.5, None, None)


def test_the_criterion_helper_is_a_scored_row_the_table_accepts() -> None:
    """A scored row sets each required column, a score and a verdict, and no error."""
    row = scored_criterion(uuid4(), "a")
    assert unset_required(row) == []
    assert (row.status, row.error) == ("scored", None)
    assert None not in (row.score, row.passed)


def _job(
    job_id: UUID | None,
    purpose: str,
    day: int,
    root: Trial | None = None,
    **fields: Any,
) -> JobSubmission:
    """A job of *purpose* on December *day*; a regrade names its *root* trial."""
    if purpose == "additional" and root is None:
        raise ValueError("an additional grading regrades a trial")
    return JobSubmission(
        **{
            "job_id": job_id,
            "grading_purpose": purpose,
            "retry_of_trial_id": None if root is None else root.trial_id,
            "status": RunStatus.SUCCEEDED,
            "submitted_at": _at(day),
            **fields,
        }
    )


def test_a_regrade_job_names_the_trial_it_regrades_as_the_table_requires() -> None:
    """Only the original's job has no root; an additional job needs one."""
    root = _trial()
    assert _job(root.job_id, "replace", 1).retry_of_trial_id is None
    assert _job(uuid4(), "replace", 2, root).retry_of_trial_id == root.trial_id
    assert _job(uuid4(), "additional", 3, root).retry_of_trial_id == root.trial_id
    with pytest.raises(ValueError, match="regrades a trial"):
        _job(uuid4(), "additional", 4)


def test_the_digest_helper_accepts_only_the_shape_the_tables_store() -> None:
    """A full sha256 digest passes; a short one, a bare hash and None do not."""
    assert is_stored_digest(DIGEST)
    assert not any(map(is_stored_digest, ["sha256:aa", "a" * 64, None]))


# The counted-grade and visibility SQL is not asserted here; the rows carry the
# counted flag, and the tests pin how Python orders and projects them.
def _session(
    rows: list[tuple[Trial, JobSubmission | None, bool | None]],
    *,
    trialless: list[JobSubmission] | None = None,
    rewards: list[TrialReward] | None = None,
    criteria: list[TrialCriterionResult] | None = None,
    judge_env: list[tuple[UUID | None, str, str]] | None = None,
) -> AsyncSession:
    """A session answering the grading rows, the judge env rows, then three scalars."""
    return cast(
        AsyncSession,
        SimpleNamespace(
            execute=AsyncMock(side_effect=[_Rows(rows), _Rows(judge_env or [])]),
            scalars=AsyncMock(
                side_effect=[trialless or [], rewards or [], criteria or []]
            ),
        ),
    )


class _Root:
    """Stands in for the lineage walk: answers a fixed root and notes who asked."""

    def __init__(self, root: Trial) -> None:
        """Answer *root* for every trial."""
        self.root = root
        self.asked: list[Trial] = []

    async def __call__(self, session: object, trial: Trial) -> Trial:
        """Note *trial* and answer the root."""
        self.asked.append(trial)
        return self.root


@pytest.fixture
def root_of(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Install a lineage answer: `root_of(root)` makes every trial's root *root*."""

    def install(root: Trial) -> _Root:
        """Replace the lineage walk with one answering *root*."""
        walk = _Root(root)
        monkeypatch.setattr(gradings, "regrade_root_trial", walk)
        return walk

    return install


@pytest.fixture
def judges_asked(monkeypatch: pytest.MonkeyPatch) -> list[set[UUID]]:
    """Record the job ids each judge read asks for; the real read still answers."""
    asked: list[set[UUID]] = []
    real = gradings.judge_selectors_for_jobs

    async def spy(session: AsyncSession, job_ids: Any) -> Any:
        """Note which jobs judges are asked for, then answer as the real read does."""
        ids = list(job_ids)
        asked.append(set(ids))
        return await real(session, ids)

    monkeypatch.setattr(gradings, "judge_selectors_for_jobs", spy)
    return asked


async def test_the_counted_grading_leads_then_the_original_then_regrades_oldest_first(
    root_of: Any,
) -> None:
    """Order is counted, original, then the rest by submission time; purposes follow."""
    original = _trial()
    newest, oldest, middle = _trial(), _trial(), _trial()
    rows: list[tuple[Trial, JobSubmission | None, bool | None]] = [
        (middle, _job(middle.job_id, "additional", 3, original), None),
        (original, _job(original.job_id, "replace", 1), False),
        (newest, _job(newest.job_id, "replace", 5, original), True),
        (oldest, _job(oldest.job_id, "additional", 2, original), False),
    ]
    walk = root_of(original)
    result = await gradings.trial_gradings(_session(rows), VIEWER, newest)
    assert [(g.trial_id, g.purpose, g.counted) for g in result] == [
        (newest.trial_id, "replace", True),
        (original.trial_id, "original", False),
        (oldest.trial_id, "additional", False),
        (middle.trial_id, "additional", False),
    ]
    assert walk.asked == [newest]


async def test_a_trial_with_no_job_is_the_original_and_carries_no_job_fields(
    root_of: Any,
) -> None:
    """A trial with no job shows as the original, with no status, time or judge."""
    original = _trial(job_id=None)
    root_of(original)
    [grading] = await gradings.trial_gradings(
        _session([(original, None, True)]), VIEWER, original
    )
    assert (grading.purpose, grading.counted) == ("original", True)
    assert (
        grading.job_id,
        grading.job_status,
        grading.submitted_at,
        grading.judge,
    ) == (
        None,
        None,
        None,
        None,
    )


async def test_a_grade_whose_counted_flag_is_null_is_not_counted(root_of: Any) -> None:
    """The database may answer NULL for a grade it cannot call complete: not counted."""
    original = _trial()
    root_of(original)
    [grading] = await gradings.trial_gradings(
        _session([(original, _job(original.job_id, "replace", 1), None)]),
        VIEWER,
        original,
    )
    assert grading.counted is False


async def test_a_grading_with_no_trial_yet_is_shown_by_its_job_status_and_judge(
    root_of: Any, judges_asked: list[set[UUID]]
) -> None:
    """A queued regrade shows its job's status and judge, but no grade or criteria."""
    original = _trial()
    queued = _job(uuid4(), "additional", 4, original, status=RunStatus.PENDING)
    root_of(original)
    session = _session(
        [(original, _job(original.job_id, "replace", 1), True)],
        trialless=[queued],
        judge_env=[
            (queued.job_id, "REWARDKIT_JUDGE", "codex"),
            (queued.job_id, "REWARDKIT_MODEL", "gpt-6"),
        ],
    )
    first, waiting = await gradings.trial_gradings(session, VIEWER, original)
    assert first.trial_id == original.trial_id
    assert (waiting.trial_id, waiting.job_id, waiting.purpose) == (
        None,
        queued.job_id,
        "additional",
    )
    assert (waiting.counted, waiting.job_status, waiting.submitted_at) == (
        False,
        "pending",
        _at(4),
    )
    assert (waiting.reward, waiting.reward_dimension) == (None, None)
    assert (waiting.rewards, waiting.criteria) == ([], [])
    assert waiting.judge is not None
    assert (waiting.judge.backend, waiting.judge.model) == ("codex", "gpt-6")
    assert judges_asked == [{original.job_id, queued.job_id}]


async def test_each_grading_carries_the_judge_its_own_job_ran_with(
    root_of: Any, judges_asked: list[set[UUID]]
) -> None:
    """Two jobs, two judges: each grading shows its own and never another's."""
    original, regrade, unjudged = _trial(), _trial(), _trial()
    root_of(original)
    session = _session(
        [
            (original, _job(original.job_id, "replace", 1), False),
            (regrade, _job(regrade.job_id, "replace", 2, original), True),
            (unjudged, _job(unjudged.job_id, "additional", 3, original), False),
        ],
        judge_env=[
            (original.job_id, "REWARDKIT_JUDGE", "claude"),
            (regrade.job_id, "REWARDKIT_JUDGE", "codex"),
        ],
    )
    result = {
        g.trial_id: g for g in await gradings.trial_gradings(session, VIEWER, original)
    }
    judge_of = {t: g.judge.backend if g.judge else None for t, g in result.items()}
    assert judge_of == {
        original.trial_id: "claude",
        regrade.trial_id: "codex",
        unjudged.trial_id: None,
    }
    assert judges_asked == [{original.job_id, regrade.job_id, unjudged.job_id}]


async def test_rewards_and_criteria_group_under_their_own_trial_and_set_the_shown_grade(
    root_of: Any,
) -> None:
    """Each grading lists only its own rows and prefers the `reward` dimension."""
    first, second = _trial(), _trial()
    root_of(first)
    rewards = [
        scored_reward(first.trial_id, "accuracy", 0.4),
        scored_reward(first.trial_id, "reward", 0.9),
        scored_reward(second.trial_id, "reward", 0.0),
    ]
    criteria = [
        scored_criterion(second.trial_id, "a"),
        scored_criterion(first.trial_id, "b"),
        scored_criterion(second.trial_id, "c"),
    ]
    session = _session(
        [
            (first, _job(first.job_id, "replace", 1), True),
            (second, _job(second.job_id, "additional", 2, first), False),
        ],
        rewards=rewards,
        criteria=criteria,
    )
    by_trial = {
        g.trial_id: g for g in await gradings.trial_gradings(session, VIEWER, first)
    }
    one, two = by_trial[first.trial_id], by_trial[second.trial_id]
    assert [r.dimension for r in one.rewards] == ["accuracy", "reward"]
    assert [r.dimension for r in two.rewards] == ["reward"]
    assert [c.criterion_id for c in one.criteria] == ["b"]
    assert [c.criterion_id for c in two.criteria] == ["a", "c"]
    assert (one.reward_dimension, one.reward) == ("reward", 0.9)
    assert (two.reward_dimension, two.reward) == ("reward", 0.0)


async def test_a_task_sentinel_reads_as_zero_after_agent_work_and_as_unscored_without(
    root_of: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The task's sentinel reads as 0 once the agent produced output, else no grade."""
    task_id = uuid4()
    worked = _trial(task_id=task_id, n_output_tokens=40)
    idle = _trial(task_id=task_id)
    asked: list[set[UUID | None]] = []

    async def reward_rows(session: object, task_ids: Any) -> dict[UUID, RewardMapRow]:
        """The registry read, answering the one task's sentinel row."""
        asked.append(set(task_ids))
        return {task_id: RewardMapRow(score="f2p", sentinel=-1.0)}

    monkeypatch.setattr(gradings, "reward_rows", reward_rows)
    root_of(worked)
    sentinel = [
        scored_reward(worked.trial_id, "f2p", -1.0),
        scored_reward(idle.trial_id, "f2p", -1.0),
    ]
    session = _session(
        [
            (worked, _job(worked.job_id, "replace", 1), True),
            (idle, _job(idle.job_id, "additional", 2, worked), False),
        ],
        rewards=sentinel,
    )
    by_trial = {
        g.trial_id: g for g in await gradings.trial_gradings(session, VIEWER, worked)
    }
    assert by_trial[worked.trial_id].reward == 0.0
    assert (
        by_trial[idle.trial_id].reward,
        by_trial[idle.trial_id].reward_dimension,
    ) == (
        None,
        None,
    )
    assert asked == [{task_id}]


async def test_grading_uses_team_reward_under_an_outer_agent(
    root_of: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dataset's preferred quality dimension cannot override the lineup's reward."""
    task = uuid4()
    trial = _trial(
        task_id=task,
        harbor_payload={
            "agent_result": {
                "metadata": {"team": {"seats": {"lead": {"cli": "claude"}}}}
            }
        },
    )
    root_of(trial)
    monkeypatch.setattr(
        gradings,
        "reward_rows",
        AsyncMock(return_value={task: RewardMapRow(score="quality")}),
    )
    session = _session(
        [(trial, _job(trial.job_id, "replace", 1), True)],
        rewards=[
            scored_reward(trial.trial_id, "quality", 1.0),
            scored_reward(trial.trial_id, "reward", 0.25),
        ],
    )
    [grade] = await gradings.trial_gradings(session, VIEWER, trial)
    assert (grade.reward_dimension, grade.reward) == ("reward", 0.25)

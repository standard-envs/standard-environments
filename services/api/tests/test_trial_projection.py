"""What a viewer reads of a trial: the owner's view, the public view, the detail."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from row_shape_support import (
    DIGEST,
    is_stored_digest,
    scored_criterion,
    scored_reward,
    unset_required,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.plan_mode import plan_as
from ge_api.db.tables import (
    JobSubmission,
    RunGroup,
    Task,
    Trial,
    TrialCriterionResult,
    TrialReward,
    TrialTeamMember,
)
from ge_api.db.tables.jobs import HARBOR_RUN_KIND
from ge_api.routers import trials as trial_routes
from ge_api.schemas import (
    HumanPreferenceRead,
    TrialDetail,
    TrialLatestVersionRerunRead,
    TrialRewardRead,
)
from ge_api.services import run_group_visibility
from ge_api.services import trial_projection as projection
from ge_api.services.analyses import (
    MAX_ANALYSIS_JOBS,
    AnalysisTargetMissing,
    readable_history_jobs,
    target_spec,
)
from ge_api.services.evaluation_config import UnrecordedReason
from ge_api.services.trace_metrics import EXTRACTOR_VERSION, source_revision
from ge_api.services.visibility import job_owned, job_readable_to, shared_job
from ge_cli_core.team import TEAM_HARNESS
from ge_core.harbor.attempt_outcome import (
    AGENT_ENVIRONMENT_ERROR,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
    NO_ANSWER,
    REFUSAL,
    SCORE_REASON_KEY,
    AttemptFailure,
)
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus

pytestmark = pytest.mark.usefixtures("unpinned")

OWNER = Principal(user_id="owner", role=Role.CONTRIBUTOR)
STRANGER = Principal(user_id="stranger", role=Role.CONTRIBUTOR)
ADMIN = Principal(user_id="admin", role=Role.ADMIN)
FINISHED = datetime(2026, 12, 1, tzinfo=UTC)
FAILURE = AttemptFailure("agent", AGENT_ENVIRONMENT_ERROR, "sandbox exited", False)
# A recorded configuration as ingest writes it: document, digest, no reason.
RECORDED = {
    "evaluation_config": {"harness": "codex", "model_name": "gpt-6"},
    "evaluation_config_digest": DIGEST,
    "evaluation_config_unrecorded": None,
}


class _Result(list[Any]):
    """An `execute` result: iterable, with `.one_or_none()` as SQLAlchemy has."""

    def one_or_none(self) -> Any:
        """The one row, or None."""
        return self[0] if self else None

    def all(self) -> list[Any]:
        """Every row."""
        return list(self)

    def scalar_one(self) -> Any:
        """The one value."""
        (value,) = self
        return value


def _trial(**fields: Any) -> Trial:
    """A transient trial row shaped as ingest writes it, owned by `OWNER`."""
    return Trial(
        **{
            "trial_id": uuid4(),
            "job_id": uuid4(),
            "trial_name": "task__abc",
            "trial_uri": "file:///Users/op/jobs/task__abc",
            "task_id": None,
            "task_name": "task",
            "agent_name": "codex",
            "model_name": "gpt-6",
            "credential_source": CredentialSource.UNKNOWN,
            "submitted_by": OWNER.user_id,
            "owner_only": False,
            "finished_at": FINISHED,
            "harbor_payload": {"agent_result": {"n_output_tokens": 3}},
            "evaluation_config_digest": None,
            "evaluation_config_unrecorded": UnrecordedReason.NO_MODEL_INFO,
            **fields,
        }
    )


def test_a_recorded_trial_carries_its_config_digest_and_no_unrecorded_reason() -> None:
    """A recorded configuration comes with a valid digest and no reason, never apart."""
    trial = _trial(**RECORDED)
    assert trial.evaluation_config is not None
    assert is_stored_digest(trial.evaluation_config_digest)
    assert trial.evaluation_config_unrecorded is None


def _session(
    *,
    scalar: tuple[Any, ...] = (),
    scalars: tuple[Any, ...] = (),
    execute: tuple[Any, ...] = (),
    get: tuple[Any, ...] = (),
) -> Any:
    """A session answering each kind of read from its own queue, in order."""
    return cast(
        AsyncSession,
        SimpleNamespace(
            scalar=AsyncMock(side_effect=list(scalar)),
            scalars=AsyncMock(side_effect=list(scalars)),
            execute=AsyncMock(side_effect=list(execute)),
            get=AsyncMock(side_effect=list(get)),
        ),
    )


def test_the_owner_reads_their_trial_with_its_path_and_submitter() -> None:
    """The submitter sees every field, and the read is not marked redacted."""
    read = projection.trial_read(_trial(), OWNER, scored=False)
    assert (read.trial_uri, read.submitted_by, read.redacted) == (
        "file:///Users/op/jobs/task__abc",
        "owner",
        False,
    )


@pytest.mark.parametrize("readable", [False, True])
async def test_trial_detail_projects_a_nullable_task_target_separately(
    monkeypatch: pytest.MonkeyPatch, readable: bool
) -> None:
    """Expose navigable task and readable job targets without discarding rewards."""
    task_id = uuid4()
    trial = _trial(task_id=task_id)
    retained = TrialDetail.model_validate(
        projection.trial_read(trial, STRANGER, scored=True).model_dump()
    )
    retained.rewards = [
        TrialRewardRead.model_validate(scored_reward(trial.trial_id, "reward", 0.625))
    ]
    monkeypatch.setattr(
        trial_routes, "load_trial_detail", AsyncMock(return_value=retained)
    )
    rows = [("task", task_id), ("job", trial.job_id)] if readable else []
    session = SimpleNamespace(
        execute=AsyncMock(return_value=SimpleNamespace(all=lambda: rows)),
        close=AsyncMock(),
    )

    response = await trial_routes.get_trial(
        STRANGER, cast(AsyncSession, session), cast(Any, None), trial.trial_id
    )
    session.execute.assert_awaited_once()
    statement, values = session.execute.await_args.args
    bound = statement.params(values).compile().params.values()
    assert task_id in bound
    assert [trial.job_id] in bound
    wire = response.model_dump(mode="json")
    assert wire["task_id"] == str(task_id)
    assert wire["job_id"] == str(trial.job_id)
    assert wire["navigation_task_id"] == (str(task_id) if readable else None)
    assert wire["readable_job_id"] == (str(trial.job_id) if readable else None)
    assert [(reward.dimension, reward.value) for reward in response.rewards] == [
        ("reward", 0.625)
    ]
    assert "navigation_task_id" not in retained.model_dump()
    assert "readable_job_id" not in retained.model_dump()


def test_a_stranger_reads_the_trial_without_its_path_or_its_submitter() -> None:
    """The public read keeps results and drops the operator's path and who ran it."""
    read = projection.trial_read(_trial(), STRANGER, scored=False)
    assert (read.trial_uri, read.submitted_by, read.redacted) == (None, None, True)
    assert (read.trial_name, read.agent_name, read.model_name) == (
        "task__abc",
        "codex",
        "gpt-6",
    )


def test_an_admin_reads_a_shared_trial_in_full_but_not_an_owner_only_one() -> None:
    """Admin access covers shared trials and excludes a private skill's evidence."""
    assert projection.trial_read(_trial(), ADMIN, scored=False).redacted is False
    assert (
        projection.trial_read(_trial(owner_only=True), ADMIN, scored=False).redacted
        is True
    )


def test_a_failed_attempt_keeps_its_code_for_all_its_message_for_the_owner() -> None:
    """A stranger sees the failure's phase and code, never its message."""
    payload = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: FAILURE.projection()}
    owner = projection.trial_read(_trial(harbor_payload=payload), OWNER, scored=False)
    stranger = projection.trial_read(
        _trial(harbor_payload=payload), STRANGER, scored=False
    )
    assert owner.attempt_failure is not None
    assert owner.attempt_failure.message == "sandbox exited"
    assert stranger.attempt_failure is not None
    assert (stranger.attempt_failure.phase, stranger.attempt_failure.code) == (
        "agent",
        AGENT_ENVIRONMENT_ERROR,
    )
    assert stranger.attempt_failure.message is None
    assert (owner.attempt_outcome, stranger.attempt_outcome) == ("failed", "failed")


@pytest.mark.parametrize("failure", [None, "boom", {"phase": "nowhere", "code": 7}])
def test_a_failed_attempt_with_no_usable_failure_record_still_reads_failed(
    failure: object,
) -> None:
    """A missing or malformed failure record leaves the outcome failed and no detail."""
    payload = {ATTEMPT_OUTCOME_KEY: "failed", ATTEMPT_FAILURE_KEY: failure}
    for viewer in (OWNER, STRANGER):
        read = projection.trial_read(
            _trial(harbor_payload=payload), viewer, scored=False
        )
        assert (read.attempt_outcome, read.attempt_failure) == ("failed", None)


def test_a_trial_that_did_not_fail_carries_no_failure_whatever_its_payload_holds() -> (
    None
):
    """Only an outcome of failed reads the failure record."""
    payload = {ATTEMPT_OUTCOME_KEY: "ok", ATTEMPT_FAILURE_KEY: FAILURE.projection()}
    read = projection.trial_read(_trial(harbor_payload=payload), OWNER, scored=False)
    assert (read.attempt_outcome, read.attempt_failure) == (None, None)


def test_a_no_answer_counts_toward_the_score_only_after_the_agent_worked() -> None:
    """A no-answer is labelled, and counts only when output tokens were produced."""
    payload = {SCORE_REASON_KEY: NO_ANSWER}
    worked = projection.trial_read(
        _trial(harbor_payload=payload, n_output_tokens=9), OWNER, scored=False
    )
    idle = projection.trial_read(
        _trial(harbor_payload=payload, n_output_tokens=0), OWNER, scored=False
    )
    assert (worked.score_reason, worked.no_answer_counts) == ("no_answer", True)
    assert (idle.score_reason, idle.no_answer_counts) == ("no_answer", False)


def test_a_refusal_is_labelled_and_never_counts_as_a_no_answer() -> None:
    """A refused attempt reads as a refusal with no no-answer count."""
    read = projection.trial_read(
        _trial(harbor_payload={SCORE_REASON_KEY: REFUSAL}, n_output_tokens=9),
        OWNER,
        scored=False,
    )
    assert (read.score_reason, read.no_answer_counts) == ("refusal", False)


def test_a_scored_trial_off_the_leaderboards_says_why_and_others_say_nothing() -> None:
    """Only a counted trial with no recorded evaluation config names its reason."""
    named = projection.trial_read(_trial(), OWNER, scored=True)
    recorded = projection.trial_read(_trial(**RECORDED), OWNER, scored=True)
    unscored = projection.trial_read(_trial(), OWNER, scored=False)
    assert named.leaderboard_unrecorded is not None
    assert named.leaderboard_unrecorded.reason == "no_model_info"
    assert named.leaderboard_unrecorded.text == "Harbor recorded no model information."
    assert recorded.leaderboard_unrecorded is None
    assert unscored.leaderboard_unrecorded is None


def _effort_payload(kwargs: object, **extra: Any) -> dict[str, Any]:
    """A Harbor payload of a codex run launched with *kwargs*, plus *extra* keys."""
    return {
        "agent_info": {"name": "codex"},
        "config": {"agent": {"kwargs": kwargs}},
        **extra,
    }


@pytest.mark.parametrize(
    ("logged", "shown"),
    [
        (["high"], "high"),
        (["low", "high"], "Mixed (high, low)"),
        ([], "default effort"),
        (None, "default effort"),
        ("high", "default effort"),
    ],
)
def test_a_run_that_left_its_effort_to_the_provider_shows_the_levels_its_logs_state(
    logged: object, shown: str
) -> None:
    """A provider-default request shows what the retained logs ran at, never a guess."""
    extra = {} if logged is None else {"_ge_reasoning_efforts": logged}
    read = projection.trial_read(
        _trial(harbor_payload=_effort_payload(None, **extra)), OWNER, scored=False
    )
    assert (read.reasoning_effort, read.effective_reasoning_effort) == (
        "provider_default",
        shown,
    )


def test_an_explicit_effort_is_shown_as_requested_whatever_the_logs_say() -> None:
    """A named effort is the effective one; retained log levels do not override it."""
    payload = _effort_payload(
        {"reasoning_effort": "high"}, _ge_reasoning_efforts=["low"]
    )
    read = projection.trial_read(_trial(harbor_payload=payload), OWNER, scored=False)
    assert (read.reasoning_effort, read.effective_reasoning_effort) == ("high", "high")


def test_a_payload_that_names_no_agent_shows_no_effort() -> None:
    """Without `agent_info` there is no harness to read an effort for."""
    read = projection.trial_read(_trial(harbor_payload={}), OWNER, scored=False)
    assert (read.reasoning_effort, read.effective_reasoning_effort) == (None, None)


async def test_no_trial_ids_are_looked_up_when_none_are_asked_about() -> None:
    """An empty list of trials reads nothing and counts nothing."""
    session = _session()
    assert await projection.leaderboard_counted_trial_ids(session, []) == set()
    session.scalars.assert_not_awaited()


async def test_a_trial_the_viewer_cannot_see_is_a_404_naming_it() -> None:
    """A missing and an unauthorized trial answer alike; a visible one is returned."""
    trial = _trial()
    with pytest.raises(HTTPException) as refused:
        await projection.visible_trial(_session(scalar=(None,)), OWNER, trial.trial_id)
    assert (refused.value.status_code, refused.value.detail) == (
        404,
        f"no trial {trial.trial_id}",
    )
    found = await projection.visible_trial(
        _session(scalar=(trial,)), OWNER, trial.trial_id
    )
    assert found is trial


def _reasoning(trial: Trial, job: JobSubmission, **fields: Any) -> Any:
    """The metric projection row of *trial*, as the reasoning read selects it."""
    return SimpleNamespace(
        **{
            "source_revision": source_revision(trial, job),
            "extractor_version": EXTRACTOR_VERSION,
            "reasoning": {"covered": 3, "eligible": 3, "value": 120},
            **fields,
        }
    )


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, 120),
        ({"extractor_version": EXTRACTOR_VERSION - 1}, None),
        ({"source_revision": "old"}, None),
        ({"reasoning": {"covered": 2, "eligible": 3, "value": 120}}, None),
        ({"reasoning": {"covered": 3, "eligible": 3, "value": -4}}, None),
        ({"reasoning": {"covered": 3, "eligible": 3, "value": 1.5}}, None),
        ({"reasoning": {"covered": 3, "eligible": 3}}, None),
        ({"reasoning": None}, None),
    ],
)
async def test_reasoning_tokens_are_shown_only_for_a_current_fully_read_projection(
    fields: dict[str, Any], expected: int | None
) -> None:
    """A stale, partial or malformed projection shows no count; a whole one does."""
    trial = _trial()
    job = JobSubmission(job_id=trial.job_id, output_dir="gs://out/job")
    session = _session(execute=(_Result([_reasoning(trial, job, **fields)]),))
    assert await projection._current_reasoning_tokens(session, trial, job) == expected


async def test_a_trial_with_no_metric_projection_shows_no_reasoning_tokens() -> None:
    """No saved projection row means no count."""
    trial = _trial()
    job = JobSubmission(job_id=trial.job_id)
    assert (
        await projection._current_reasoning_tokens(
            _session(execute=(_Result([]),)), trial, job
        )
        is None
    )


class _Eligible:
    """Stands in for the newer-version read and notes who asked."""

    def __init__(self, task_ids: list[UUID]) -> None:
        """Answer *task_ids* every time."""
        self.task_ids = task_ids
        self.asked: list[tuple[RunGroup, Principal]] = []

    async def __call__(
        self, session: object, group: RunGroup, principal: Principal
    ) -> list[UUID]:
        """Note the group and viewer, and answer the newer task ids."""
        self.asked.append((group, principal))
        return self.task_ids


def _group(**fields: Any) -> RunGroup:
    """A one-task, one-target, one-attempt group of a dataset, submitted by `OWNER`."""
    return RunGroup(
        **{
            "group_id": uuid4(),
            "dataset_id": uuid4(),
            "dataset_manifest_digest": "sha256:" + "a" * 64,
            "submitted_by": OWNER.user_id,
            "idempotency_key": "launch-1",
            "request_digest": "sha256:" + "b" * 64,
            "task_set_digest": "sha256:" + "c" * 64,
            "n_attempts": 1,
            "selected_task_count": 1,
            "target_count": 1,
            "retry_max_retries": 0,
            "retry_spend_ceiling_usd": Decimal("0"),
            "planned_trial_count": 1,
            "environment": "docker",
            "owner_only": False,
            **fields,
        }
    )


def _task(version: int, **fields: Any) -> Task:
    """A task row of the given *version* in one org and name, authored by `OWNER`."""
    return Task(
        **{
            "task_id": uuid4(),
            "org": "acme",
            "name": "fix-it",
            "version": version,
            "digest": f"sha256:{version:064x}",
            "contributor_id": OWNER.user_id,
            "title": "Fix it",
            **fields,
        }
    )


@pytest.mark.parametrize("row", [_group, lambda: _task(1)], ids=["group", "task"])
def test_the_rerun_fixtures_carry_every_column_production_writes(
    row: Callable[[], Any],
) -> None:
    """A stored group or task has each required column set, as a launch writes it."""
    assert unset_required(row()) == []


def test_the_group_fixture_names_one_task_source_and_the_exact_trial_count() -> None:
    """The group meets its `one_task_source` and `planned_trials_exact` checks."""
    group = _group()
    assert (group.dataset_id is None) != (group.custom_benchmark_id is None)
    expected = group.selected_task_count * group.target_count * group.n_attempts
    assert group.planned_trial_count == expected


@pytest.mark.parametrize("missing", ["job_id", "task_id"])
async def test_a_trial_with_no_job_or_no_task_is_offered_no_rerun(missing: str) -> None:
    """Without a job or a task there is no group to rerun, and nothing is read."""
    root = _trial(**{"task_id": uuid4(), missing: None})
    session = _session()
    assert await projection._latest_version_rerun(session, OWNER, root) is None
    session.scalar.assert_not_awaited()


async def test_a_trial_that_ran_in_no_group_is_offered_no_rerun() -> None:
    """With no attempt execution naming a group, the group is never read."""
    root = _trial(task_id=uuid4())
    session = _session(scalar=(None,))
    assert await projection._latest_version_rerun(session, OWNER, root) is None
    session.get.assert_not_awaited()


@pytest.mark.parametrize("case", ["no group", "no task", "not the viewer's group"])
async def test_a_rerun_is_offered_only_for_a_group_and_task_the_viewer_may_use(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A missing group or task, or another person's group, is offered nothing."""
    root = _trial(task_id=uuid4())
    eligible = _Eligible([uuid4()])
    monkeypatch.setattr(projection, "newer_version_task_ids", eligible)
    group = None if case == "no group" else _group()
    task = None if case == "no task" else _task(1)
    viewer = STRANGER if case == "not the viewer's group" else OWNER
    session = _session(scalar=(uuid4(),), get=(group, task))
    assert await projection._latest_version_rerun(session, viewer, root) is None
    assert eligible.asked == []


async def test_no_newer_version_means_no_rerun_offer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no newer task version eligible, nothing is offered or searched."""
    root = _trial(task_id=uuid4())
    monkeypatch.setattr(projection, "newer_version_task_ids", _Eligible([]))
    session = _session(scalar=(uuid4(),), get=(_group(), _task(1)))
    assert await projection._latest_version_rerun(session, OWNER, root) is None
    assert session.scalar.await_count == 1


async def test_an_eligible_id_that_is_not_a_newer_version_of_this_task_is_not_offered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When no eligible task is a newer version of this one, nothing is offered."""
    root = _trial(task_id=uuid4())
    monkeypatch.setattr(projection, "newer_version_task_ids", _Eligible([uuid4()]))
    session = _session(scalar=(uuid4(), None), get=(_group(), _task(1)))
    assert await projection._latest_version_rerun(session, OWNER, root) is None


async def test_a_newer_version_in_the_trials_own_group_is_offered_as_a_rerun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The offer names the group and the newer task, with that task's version."""
    root = _trial(task_id=uuid4())
    group, newer = _group(), _task(3)
    eligible = _Eligible([newer.task_id])
    monkeypatch.setattr(projection, "newer_version_task_ids", eligible)
    session = _session(scalar=(group.group_id, newer), get=(group, _task(1)))
    offer = await projection._latest_version_rerun(session, OWNER, root)
    assert offer == TrialLatestVersionRerunRead(
        group_id=group.group_id, task_id=newer.task_id, version=3
    )
    assert eligible.asked == [(group, OWNER)]


def _reward(trial: Trial, dimension: str, value: float) -> TrialReward:
    """A scored reward row of *trial*."""
    return scored_reward(trial.trial_id, dimension, value)


def _criterion(trial: Trial, criterion_id: str) -> TrialCriterionResult:
    """A scored criterion row of *trial*."""
    return scored_criterion(trial.trial_id, criterion_id)


# The queues follow the order `load_trial_detail` reads in. Keying each read on its SQL
# would assert statement text, which no test here does, so a reordered read fails here.
def _detail_session(
    trial: Trial,
    *,
    job: JobSubmission | None,
    counted: bool = False,
    rewards: tuple[TrialReward, ...] = (),
    criteria: tuple[TrialCriterionResult, ...] = (),
    team_members: tuple[Any, ...] = (),
    seat_owner: Trial | None = None,
    solved: bool | None = None,
    judge_env: tuple[tuple[UUID | None, str, str], ...] = (),
    reasoning: Any = None,
) -> Any:
    """A detail-read session with no grading actions, answering reads in call order."""
    execute = (
        (_Result(judge_env), _Result([reasoning] if reasoning else []))
        if job is not None
        else (_Result(judge_env),)
        if trial.job_id is not None
        else ()
    )
    scalars_seq: list[list[Any]] = [
        list(rewards),
        [trial.trial_id] if counted else [],
        list(criteria),
        list(team_members),
    ]
    return _session(
        scalar=(trial, seat_owner, solved)
        if job and (job.retry_of_trial_id or job.source_agent_job_id)
        else (trial, solved),
        scalars=tuple(scalars_seq),
        execute=execute,
        get=(job,) if trial.job_id is not None else (),
    )


async def _detail(session: Any, trial: Trial, viewer: Principal, **options: Any) -> Any:
    """The detail of *trial* for *viewer*: no grading actions, an empty batch."""
    return await projection.load_trial_detail(
        session,
        viewer,
        cast(Any, None),
        trial.trial_id,
        **{"grading_actions": False, "preferences": {}, **options},
    )


class _Preference:
    """Stands in for the per-trial preference read and notes what it was asked."""

    def __init__(self, answer: HumanPreferenceRead) -> None:
        """Answer *answer* every time."""
        self.answer = answer
        self.asked: list[tuple[Principal | None, UUID, UUID | None]] = []

    async def __call__(
        self,
        session: object,
        principal: Principal | None,
        trial_id: UUID,
        job_id: UUID | None,
    ) -> HumanPreferenceRead:
        """Note who asked about which trial and job, and answer."""
        self.asked.append((principal, trial_id, job_id))
        return self.answer


async def test_a_preference_in_the_callers_batch_is_shown_without_a_read_of_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batched page hands over each trial's preference, so none is read again."""
    trial = _trial()
    batched = HumanPreferenceRead(machine_result_role="task_score", decided_count=4)
    read = _Preference(HumanPreferenceRead(machine_result_role="execution_integrity"))
    monkeypatch.setattr(projection, "trial_preference", read)
    job = JobSubmission(job_id=trial.job_id)
    detail = await _detail(
        _detail_session(trial, job=job),
        trial,
        OWNER,
        preferences={trial.trial_id: batched},
    )
    assert detail.human_preference == batched
    assert read.asked == []


async def test_with_no_batch_the_trials_own_preference_is_read_for_its_job(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A single trial page reads its preference for the viewer, trial and job."""
    trial = _trial()
    own = HumanPreferenceRead(machine_result_role="task_score", preferred_count=2)
    read = _Preference(own)
    monkeypatch.setattr(projection, "trial_preference", read)
    job = JobSubmission(job_id=trial.job_id)
    detail = await _detail(
        _detail_session(trial, job=job), trial, OWNER, preferences=None
    )
    assert detail.human_preference == own
    assert read.asked == [(OWNER, trial.trial_id, trial.job_id)]


async def test_the_owners_detail_has_scores_criteria_judge_payload_analysis() -> None:
    """The submitter's detail lists rewards, criteria, grade, judge and payload."""
    trial = _trial()
    job = JobSubmission(job_id=trial.job_id, output_dir="gs://out/job", purged_at=None)
    session = _detail_session(
        trial,
        job=job,
        counted=True,
        rewards=(_reward(trial, "accuracy", 0.4), _reward(trial, "reward", 0.9)),
        criteria=(_criterion(trial, "a"), _criterion(trial, "b")),
        solved=True,
        judge_env=((trial.job_id, "REWARDKIT_JUDGE", "codex"),),
        reasoning=_reasoning(trial, job),
    )
    detail = await _detail(session, trial, OWNER)
    assert [(r.dimension, r.value) for r in detail.rewards] == [
        ("accuracy", 0.4),
        ("reward", 0.9),
    ]
    assert [c.criterion_id for c in detail.criterion_results] == ["a", "b"]
    assert (detail.reward_dimension, detail.reward, detail.solved) == (
        "reward",
        0.9,
        True,
    )
    assert detail.judge is not None and detail.judge.backend == "codex"
    assert detail.n_reasoning_tokens == 120
    assert (detail.can_analyze, detail.agent_phase_folder) == (True, False)
    assert detail.harbor_payload == trial.harbor_payload
    assert detail.leaderboard_unrecorded is not None
    assert detail.leaderboard_unrecorded.reason == "no_model_info"


@pytest.mark.parametrize(
    ("efforts", "requested", "shown"),
    [
        (
            [("claude", "xhigh", "claude", "high"), ("codex", "max", None, None)],
            "provider_default",
            "Mixed (high, max)",
        ),
        (
            [("claude", "high", "claude", "high"), ("codex", "high", None, None)],
            "provider_default",
            "high",
        ),
        (
            [(None, None, "pi", "off"), ("codex", "high", None, None)],
            "provider_default",
            "Mixed (high, off)",
        ),
        ([("pi", None, None, None)], "provider_default", "default effort"),
        ([(None, None, None, None)], None, None),
        ([], None, None),
    ],
    ids=[
        "two levels",
        "one level",
        "its own CLI's level",
        "nobody set one",
        "no plan",
        "no agents",
    ],
)
async def test_a_teams_detail_shows_its_agents_efforts_not_the_harness_default(
    efforts: list[tuple[str | None, str | None, str | None, str | None]],
    requested: str | None,
    shown: str | None,
) -> None:
    """The request stays the harness's own, as on a leaderboard, and the agents give
    what shows; a team with nothing known claims neither."""
    payload = _effort_payload(None) | {"agent_info": {"name": TEAM_HARNESS}}
    trial = _trial(agent_name=TEAM_HARNESS, harbor_payload=payload)
    members = tuple(
        TrialTeamMember(
            trial_id=trial.trial_id,
            seat_name=f"agent{number}",
            planned_cli=cli,
            planned_reasoning=planned,
            observed_cli=ran_cli,
            observed_reasoning=ran,
            lifecycle_status="completed",
        )
        for number, (cli, planned, ran_cli, ran) in enumerate(efforts, 1)
    )
    session = _detail_session(
        trial, job=JobSubmission(job_id=trial.job_id), team_members=members
    )
    detail = await _detail(session, trial, OWNER)
    assert (detail.reasoning_effort, detail.effective_reasoning_effort) == (
        requested,
        shown,
    )
    assert [m.observed_reasoning for m in detail.team_members] == [
        ran for *_, ran in efforts
    ]


@pytest.mark.parametrize(
    ("planned", "logged", "shown"),
    [
        ((None, None), ["high"], "high"),
        (("claude", None), ["medium"], "medium"),
        (("claude", "xhigh"), ["medium"], "xhigh"),
        (("claude", None), None, "default effort"),
    ],
    ids=["no plan", "unset, stored earlier", "planned", "nothing logged"],
)
async def test_a_teams_detail_shows_the_logged_levels_its_lists_show(
    planned: tuple[str | None, str | None], logged: list[str] | None, shown: str
) -> None:
    """The trial's own logs say what an agent with no level on its row ran at."""
    payload = _effort_payload(None, _ge_reasoning_efforts=logged)
    trial = _trial(
        agent_name=TEAM_HARNESS,
        harbor_payload=payload | {"agent_info": {"name": TEAM_HARNESS}},
    )
    member = TrialTeamMember(
        trial_id=trial.trial_id,
        seat_name="lead",
        planned_cli=planned[0],
        planned_reasoning=planned[1],
        lifecycle_status="completed",
    )
    session = _detail_session(
        trial, job=JobSubmission(job_id=trial.job_id), team_members=(member,)
    )
    detail = await _detail(session, trial, OWNER)
    assert detail.effective_reasoning_effort == shown
    assert detail.reasoning_effort == "provider_default"


async def test_trial_projection_exposes_seat_labels() -> None:
    """Expose persisted seat labels on TrialDetail and default unset rows to empty."""
    payload = _effort_payload(None) | {"agent_info": {"name": TEAM_HARNESS}}
    trial = _trial(agent_name=TEAM_HARNESS, harbor_payload=payload)
    labeled = TrialTeamMember(
        trial_id=trial.trial_id,
        seat_name="agent1",
        role="builder",
        labels={"rung": "HIGH", "team_role": "builder"},
        planned_cli="codex",
        lifecycle_status="completed",
    )
    unlabeled = TrialTeamMember(
        trial_id=trial.trial_id,
        seat_name="agent2",
        planned_cli="claude",
        lifecycle_status="completed",
    )
    session = _detail_session(
        trial,
        job=JobSubmission(job_id=trial.job_id),
        team_members=(labeled, unlabeled),
    )
    detail = await _detail(session, trial, OWNER)
    assert [(m.seat_name, m.labels) for m in detail.team_members] == [
        ("agent1", {"rung": "HIGH", "team_role": "builder"}),
        ("agent2", {}),
    ]


@pytest.mark.parametrize("retry", [True, False])
async def test_a_grade_displays_the_runs_seats_and_redacts_its_errors(
    retry: bool,
) -> None:
    """A grade can have a different owner from the trial that holds its seats."""
    from selected_reads_support import selected_rows

    root = _trial(agent_name=TEAM_HARNESS, submitted_by=STRANGER.user_id)
    grade = _trial(agent_name=TEAM_HARNESS)
    job = JobSubmission(
        job_id=grade.job_id,
        retry_of_trial_id=root.trial_id if retry else None,
        source_agent_job_id=root.job_id,
    )
    member = TrialTeamMember(
        trial_id=root.trial_id,
        seat_name="lead",
        planned_cli="codex",
        planned_reasoning="low",
        observed_reasoning="high",
        lifecycle_status="startup_failed",
        startup_error="private error",
    )
    session = _detail_session(grade, job=job, seat_owner=root)

    async def read(statement: Any) -> list[Any]:
        """Look up persisted members by the requested trial ID."""
        if statement.column_descriptions[0]["entity"] is TrialTeamMember:
            return [row for (row,) in selected_rows(statement, [member])]
        return []

    session.scalars.side_effect = read
    detail = await _detail(session, grade, OWNER)
    assert [(m.seat_name, m.drifted, m.startup_error) for m in detail.team_members] == [
        ("lead", True, None)
    ]
    assert detail.effective_reasoning_effort == "high"


def _imported_job(trial: Trial, **history: Any) -> JobSubmission:
    """An imported job of *trial*, stored owner-only as the importer writes it."""
    source = history.pop("source", None)
    return JobSubmission(
        job_id=trial.job_id,
        status="succeeded",
        submitted_by=trial.submitted_by,
        retry_of_trial_id=source,
        harbor_job_config={"owner_only": True},
        imported_history={
            "control": False,
            "partial": False,
            "earned": 3.0,
            "available": 5.0,
            "version": 2,
            "executed": "sha256:" + "a" * 64,
            "grader": "sha256:" + "b" * 64,
            "roster": {},
            "usage": {},
            "comparable": True,
            "revision": "cafebabe",
            **history,
        },
    )


async def test_the_owner_of_an_import_reads_its_points_revision_and_seats() -> None:
    """The submitter's detail carries the import's own points, revision and seats."""
    trial = _trial(owner_only=True, evaluation_config_digest=DIGEST)
    source = uuid4()
    job = _imported_job(
        trial,
        source=source,
        roster={
            "lead": {
                "role": "lead",
                "cli": "codex",
                "model": "gpt-6",
                "effort": "high",
                "reasoning_effort": "xhigh",
                "version": "0.1.0",
            }
        },
    )
    detail = await _detail(_detail_session(trial, job=job), trial, OWNER)
    imported = detail.imported
    assert imported is not None
    assert (imported.earned, imported.available, imported.label) == (
        3.0,
        5.0,
        "regrade",
    )
    assert (imported.revision, imported.source_trial_id) == ("cafebabe", source)
    assert imported.seats["lead"].model == "gpt-6"
    assert imported.seats["lead"].reasoning_effort == "xhigh"


async def test_a_non_owner_and_a_non_submitter_admin_read_no_import() -> None:
    """Import facts stay with the submitter: a stranger and another admin get none."""
    trial = _trial(owner_only=True)
    job = _imported_job(trial)
    for viewer in (STRANGER, ADMIN):
        detail = await _detail(_detail_session(trial, job=job), trial, viewer)
        assert detail.imported is None


async def test_a_hosted_trial_has_no_import() -> None:
    """A trial the platform ran carries no import, and its detail otherwise stays."""
    trial = _trial()
    job = JobSubmission(job_id=trial.job_id, output_dir="gs://out/job", purged_at=None)
    detail = await _detail(
        _detail_session(trial, job=job, rewards=(_reward(trial, "reward", 0.9),)),
        trial,
        OWNER,
    )
    assert detail.imported is None
    assert detail.reward == 0.9


async def test_a_strangers_detail_is_redacted_with_no_payload_and_no_analysis() -> None:
    """The public detail keeps the scores, not the payload or the right to analyze."""
    trial = _trial()
    job = JobSubmission(job_id=trial.job_id, output_dir="gs://out/job", purged_at=None)
    session = _detail_session(
        trial,
        job=job,
        rewards=(_reward(trial, "reward", 0.9),),
        reasoning=_reasoning(trial, job),
    )
    detail = await _detail(session, trial, STRANGER)
    assert (detail.redacted, detail.trial_uri) == (True, None)
    assert (detail.can_analyze, detail.agent_phase_folder, detail.harbor_payload) == (
        False,
        False,
        {},
    )
    assert (detail.reward, detail.n_reasoning_tokens) == (0.9, 120)
    assert detail.leaderboard_unrecorded is None


@pytest.mark.parametrize(
    ("job_fields", "finished_at", "can_analyze", "payload_shown"),
    [
        ({"purged_at": FINISHED}, FINISHED, False, False),
        ({"output_dir": None}, FINISHED, False, True),
        ({}, None, False, True),
    ],
)
async def test_a_purged_run_hides_the_payload_and_analysis_needs_a_live_run(
    job_fields: dict[str, Any],
    finished_at: datetime | None,
    can_analyze: bool,
    payload_shown: bool,
) -> None:
    """A purge hides the payload; no output folder or finish time hides the analysis."""
    trial = _trial(finished_at=finished_at)
    job = JobSubmission(
        **{
            "job_id": trial.job_id,
            "output_dir": "gs://out/job",
            "purged_at": None,
            **job_fields,
        }
    )
    detail = await _detail(_detail_session(trial, job=job), trial, OWNER)
    assert detail.can_analyze is can_analyze
    assert (detail.harbor_payload == trial.harbor_payload) is payload_shown


async def test_a_trial_with_no_job_has_no_judge_reasoning_tokens_or_analysis() -> None:
    """With no job row there is no judge, no projection and nothing to analyze."""
    trial = _trial(job_id=None)
    detail = await _detail(_detail_session(trial, job=None), trial, OWNER)
    assert (detail.judge, detail.n_reasoning_tokens, detail.can_analyze) == (
        None,
        None,
        False,
    )
    assert detail.harbor_payload == trial.harbor_payload


async def test_a_trial_whose_job_row_is_gone_has_no_analysis_but_keeps_its_judge() -> (
    None
):
    """A job row that cannot be loaded gives no projection or analysis, no error."""
    trial = _trial()
    session = _detail_session(
        trial, job=None, judge_env=((trial.job_id, "REWARDKIT_JUDGE", "claude"),)
    )
    detail = await _detail(session, trial, OWNER)
    assert (detail.n_reasoning_tokens, detail.can_analyze) == (None, False)
    assert detail.judge is not None and detail.judge.backend == "claude"
    assert detail.harbor_payload == trial.harbor_payload


@pytest.mark.parametrize("agent", ["team-harness", "codex"])
async def test_team_detail_recomputes_pass_with_current_reward(agent: str) -> None:
    """A stale projected pass must not override the visible aggregate."""
    trial = _trial(agent_name=agent)
    if agent == "codex":
        trial.harbor_payload = {
            "agent_result": {
                "metadata": {"team": {"seats": {"lead": {"cli": "claude"}}}}
            }
        }
    session = _detail_session(
        trial,
        job=JobSubmission(job_id=trial.job_id),
        rewards=(_reward(trial, "reward", 0.0), _reward(trial, "quality", 1.0)),
        solved=True,
    )
    detail = await _detail(session, trial, OWNER)
    assert (detail.reward_dimension, detail.reward, detail.solved) == (
        "reward",
        0.0,
        False,
    )


async def _listed(
    monkeypatch: pytest.MonkeyPatch,
    viewer: Principal,
    trials: list[Trial],
    jobs: list[tuple[Any, ...]],
    running: tuple[UUID, ...] = (),
    history: tuple[UUID, ...] = (),
    versions: dict[UUID, int] | None = None,
) -> tuple[list[Any], Any]:
    """`GET /trials` over *trials*; *jobs* are its job read's rows, an import's record
    last where a row has one."""
    jobs = [(*job, None)[:4] for job in jobs]
    for name, answer in (
        ("trial_reward_summaries", {}),
        ("family_versions", versions or {}),
        ("judge_selectors_for_jobs", {}),
        ("trial_preferences", {}),
        ("leaderboard_counted_trial_ids", set()),
    ):
        monkeypatch.setattr(trial_routes, name, AsyncMock(return_value=answer))
    session = _session(
        scalar=(len(trials),),
        scalars=(trials, list(running)),
        execute=([], _Result(jobs), _Result((job_id,) for job_id in history)),
    )
    settings = cast(Any, SimpleNamespace(max_page_size=50))
    page = await trial_routes.list_trials(viewer, session, settings)
    return page.items, session


async def test_the_list_says_each_rows_job_status_and_whether_an_analysis_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One list read says what each row's two follow-up reads would have."""
    busy, idle = _trial(), _trial()
    jobs = [
        (busy.job_id, True, RunStatus.SUCCEEDED),
        (idle.job_id, True, RunStatus.RUNNING),
    ]
    items, session = await _listed(
        monkeypatch, OWNER, [busy, idle], jobs, running=(busy.trial_id,)
    )
    assert [(read.job_status, read.analysis_running) for read in items] == [
        (RunStatus.SUCCEEDED, True),
        (RunStatus.RUNNING, False),
    ]
    asked = session.scalars.await_args_list[1].args[0].compile()
    assert [RunStatus.PENDING, RunStatus.RUNNING] in asked.params.values()


async def test_the_list_names_no_version_for_an_import_that_proved_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The list agrees with the run's own row: proven, unknown, then hosted here."""
    task_id = uuid4()
    trials = [_trial(task_id=task_id) for _ in range(3)]
    records = [
        _imported_job(trials[0]).imported_history,
        _imported_job(trials[1], version=None).imported_history,
        None,
    ]
    jobs = [
        (trial.job_id, True, RunStatus.SUCCEEDED, record)
        for trial, record in zip(trials, records, strict=True)
    ]
    items, session = await _listed(
        monkeypatch, OWNER, trials, jobs, versions={task_id: 2}
    )
    assert [read.task_version for read in items] == [2, None, 2]
    selected = session.execute.await_args_list[1].args[0].selected_columns
    assert str(selected[3]) == "job_submissions.imported_history"


async def test_the_list_judges_running_by_the_attempt_the_row_would_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older attempt still running behind a newer one does not label the row."""
    trial = _trial()
    jobs = [(trial.job_id, True, RunStatus.SUCCEEDED)]
    _, session = await _listed(monkeypatch, OWNER, [trial], jobs)
    text, _ = _sql(session.scalars.await_args_list[1].args[0])
    asked = " ".join(text.split())
    assert "DISTINCT ON (trial_analyses.source_trial_id)" in asked
    assert (
        "ORDER BY trial_analyses.source_trial_id, trial_analyses.created_at DESC, "
        "trial_analyses.job_id DESC" in asked
    )


async def test_an_admin_reads_neither_row_field_on_a_private_trial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private skill evidence: no job status, and no analysis is asked about."""
    private = _trial(owner_only=True)
    items, session = await _listed(
        monkeypatch, ADMIN, [private], [(private.job_id, True, None)]
    )
    assert (items[0].can_analyze, items[0].job_status, items[0].analysis_running) == (
        False,
        None,
        None,
    )
    # The rows, and no question about a running analysis.
    assert session.scalars.await_count == 1


async def test_a_row_in_an_unreadable_job_says_only_whether_an_analysis_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A viewer's trial in a job they may not read still says its analysis state."""
    trial = _trial()
    items, _ = await _listed(
        monkeypatch,
        OWNER,
        [trial],
        [(trial.job_id, True, None)],
        running=(trial.trial_id,),
    )
    assert (items[0].can_analyze, items[0].job_status, items[0].analysis_running) == (
        True,
        None,
        True,
    )


async def test_the_list_says_whether_each_rows_history_read_would_be_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One call to the history read's own function answers every row of the page."""
    mine, theirs = _trial(), _trial()
    assert mine.job_id is not None
    asked = AsyncMock(wraps=trial_routes.readable_history_jobs)
    monkeypatch.setattr(trial_routes, "readable_history_jobs", asked)
    jobs = [(trial.job_id, True, None) for trial in (mine, theirs)]
    items, _ = await _listed(
        monkeypatch, OWNER, [mine, theirs], jobs, history=(mine.job_id,)
    )
    assert [read.analysis_history_readable for read in items] == [True, False]
    (call,) = asked.await_args_list
    assert set(call.args[1].job_ids) == {mine.job_id, theirs.job_id}
    assert (call.args[2], call.kwargs) == (OWNER, {"refuse": False})


async def test_the_history_read_still_refuses_a_target_with_one_unreadable_job() -> (
    None
):
    """Asking without refusing is the list's alone; the read still names the job."""
    readable, unreadable = uuid4(), uuid4()
    session = _session(execute=(_Result([(readable,)]), _Result([(readable,)])))
    spec = target_spec(round_id=None, group_id=None, job_ids=[readable, unreadable])
    with pytest.raises(AnalysisTargetMissing, match=str(unreadable)):
        await readable_history_jobs(session, spec, OWNER)
    assert await readable_history_jobs(session, spec, OWNER, refuse=False) == [readable]


def _sql(clause: Any) -> tuple[str, dict[str, Any]]:
    """A predicate's Postgres text and the values bound to it."""
    compiled = clause.compile(dialect=postgresql.dialect())
    return str(compiled), compiled.params


def _inlined(clause: Any) -> str:
    """A predicate's Postgres text with every bound value written into it."""
    return str(
        clause.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


@pytest.mark.parametrize("viewer", [OWNER, STRANGER, ADMIN])
async def test_the_list_answers_job_status_by_the_job_routes_own_rule(
    monkeypatch: pytest.MonkeyPatch, viewer: Principal
) -> None:
    """A status is selected exactly where `GET /jobs/{id}` would serve this viewer."""
    trial = _trial()
    _, session = await _listed(
        monkeypatch, viewer, [trial], [(trial.job_id, True, None)]
    )
    statement, values = session.execute.await_args_list[1].args
    ((when, then),) = statement.params(values).selected_columns[2].whens
    assert trial.job_id is not None
    asked = sa.select(sa.func.unnest(uuid_array([trial.job_id])))
    rule = job_readable_to(viewer, asked, board=True)
    assert _inlined(when.element) == _inlined(rule)
    assert str(then) == "job_submissions.status"


async def test_two_readers_of_the_list_send_the_same_job_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job and history reads are built once; each read binds its reader and jobs."""
    sent = []
    for viewer in (OWNER, STRANGER):
        trial = _trial()
        _, session = await _listed(
            monkeypatch, viewer, [trial], [(trial.job_id, True, None)]
        )
        reads = [call.args for call in session.execute.await_args_list[1:3]]
        sent.append([statement for statement, *_ in reads])
        for _, *values in reads:
            assert values == [{"viewer_id": viewer.user_id, "job_ids": [trial.job_id]}]
    for first, second in zip(*sent, strict=True):
        assert first is second


@pytest.mark.parametrize("rows", [1, 3])
async def test_the_list_sends_seventeen_statements_however_long_the_page(
    monkeypatch: pytest.MonkeyPatch, rows: int
) -> None:
    """Every read of `GET /trials` serves the whole page, and a new one shows here."""
    monkeypatch.setattr(run_group_visibility, "plan_as", plan_as)
    trials = [_trial(**RECORDED, task_id=uuid4()) for _ in range(rows)]
    sent: list[str] = []
    modes: list[str] = []

    async def answer(statement: Any, *values: Any) -> _Result:
        """The page's trials and their kept output; every other read finds nothing."""
        sent.append(str(statement))
        modes.extend(value["mode"] for value in values if "mode" in value)
        if "ORDER BY trials.started_at DESC" in sent[-1]:
            return _Result(trials)
        if "job_submissions.output_dir IS NOT NULL" in sent[-1]:
            return _Result([(trial.job_id, True, None, None) for trial in trials])
        return _Result(["auto"] if "current_setting" in sent[-1] else [])

    session = SimpleNamespace(
        execute=answer, scalars=answer, scalar=AsyncMock(return_value=rows)
    )
    settings = cast(Any, SimpleNamespace(max_page_size=50))
    page = await trial_routes.list_trials(OWNER, cast(Any, session), settings)
    assert [read.analysis_running for read in page.items] == [False] * rows
    assert session.scalar.await_count + len(sent) == 17
    # Each access read runs between setting its reusable plan and giving the mode back.
    pins = [i for i, text in enumerate(sent) if "set_config" in text]
    assert [i - pins[0] for i in pins] == [0, 2, 3, 5]
    assert modes == ["force_generic_plan"] * 2
    assert "output_dir IS NOT NULL" in sent[pins[0] + 1]
    assert "job_submissions.kind" in sent[pins[2] + 1]


async def test_a_listed_run_whose_output_is_gone_offers_no_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Purged or never stored output: no control, and no analysis is asked about."""
    trial = _trial()
    items, session = await _listed(
        monkeypatch, OWNER, [trial], [(trial.job_id, False, RunStatus.SUCCEEDED)]
    )
    assert (items[0].can_analyze, items[0].analysis_running) == (False, None)
    kept, _ = _sql(session.execute.await_args_list[1].args[0].selected_columns[1])
    assert "output_dir IS NOT NULL" in kept and "purged_at IS NULL" in kept


async def test_a_listed_row_with_no_job_says_nothing_and_asks_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No job: no status, analysis or history answer, and neither job read is sent."""
    asked, jobs = AsyncMock(), AsyncMock(return_value=[])
    monkeypatch.setattr(trial_routes, "readable_history_jobs", asked)
    monkeypatch.setattr(trial_routes, "viewer_rows", jobs)
    items, _ = await _listed(monkeypatch, OWNER, [_trial(job_id=None)], [])
    read = items[0]
    assert (read.job_status, read.analysis_running) == (None, None)
    assert read.analysis_history_readable is None
    asked.assert_not_awaited()
    jobs.assert_not_awaited()


async def test_a_listed_run_still_running_offers_no_analysis(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unfinished trial has nothing to analyze, though its output is already kept."""
    trial = _trial(finished_at=None)
    jobs = [(trial.job_id, True, RunStatus.RUNNING)]
    items, _ = await _listed(monkeypatch, OWNER, [trial], jobs)
    assert (items[0].can_analyze, items[0].analysis_running) == (False, None)


async def test_a_page_with_more_jobs_than_one_launch_may_name_is_answered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every job of the page is asked about, past the most one launch may name."""
    trials = [_trial() for _ in range(MAX_ANALYSIS_JOBS + 1)]
    assert trials[-1].job_id is not None
    jobs = [(trial.job_id, True, None) for trial in trials]
    items, _ = await _listed(
        monkeypatch, OWNER, trials, jobs, history=(trials[-1].job_id,)
    )
    assert items[-1].analysis_history_readable is True


async def test_the_history_read_admits_a_harbor_run_owned_or_shared() -> None:
    """The one query behind the list's history answer: run kind, then owner or share."""
    job_id = uuid4()
    session = _session(execute=(_Result([(job_id,)]),))
    spec = target_spec(round_id=None, group_id=None, job_ids=[job_id])
    await readable_history_jobs(session, spec, STRANGER, refuse=False)
    ids = uuid_array([job_id])
    shared = shared_job(
        STRANGER,
        JobSubmission.job_id,
        candidate_job_ids=sa.select(sa.func.unnest(ids)),
    )
    admitted = sa.and_(
        JobSubmission.kind == HARBOR_RUN_KIND,
        JobSubmission.job_id == sa.any_(ids),
        sa.or_(job_owned(STRANGER), shared),
    )
    statement, values = session.execute.await_args.args
    assert _inlined(statement.params(values).whereclause) == _inlined(admitted)

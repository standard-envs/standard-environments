"""Review I11: trials ingested before 166 keep their masqueraded zeros unless
the classification is applied to the stored documents."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker

from ge_api.db.tables import Trial, TrialCriterionResult, TrialReward
from ge_api.services.attempt_outcome_backfill import backfill_attempt_outcomes
from ge_core.harbor.attempt_outcome import (
    AGENT_NO_MODEL_CALLS,
    ATTEMPT_FAILURE_KEY,
    ATTEMPT_OUTCOME_KEY,
)
from ge_core.models.market import CredentialSource

FINISHED = {"started_at": "2026-09-03T17:32:58Z", "finished_at": "2026-09-03T17:33:38Z"}


def _trial(
    usage: int, *, trial_id: UUID | None = None, payload_extra: dict | None = None
) -> Trial:
    payload = {
        "agent_result": {
            "n_input_tokens": usage,
            "n_cache_tokens": 0,
            "n_output_tokens": usage,
            "cost_usd": None,
        },
        "agent_execution": FINISHED,
        "verifier_result": {"rewards": {"reward": 0.0}},
        **(payload_extra or {}),
    }
    return Trial(
        trial_id=trial_id or uuid4(),
        trial_name="legacy",
        task_name="apex-agents/world226-bs-01",
        agent_name="goose",
        model_name="openrouter/x:free",
        model_provider="openai",
        submitted_by="dev-admin",
        credential_source=CredentialSource.UNKNOWN,
        n_input_tokens=usage,
        n_output_tokens=usage,
        started_at=datetime(2026, 9, 3, 17, 32, tzinfo=UTC),
        harbor_payload=payload,
    )


async def _reward_rows(session, trial_id):
    rows = await session.execute(
        sa.select(TrialReward.value, TrialReward.status, TrialReward.kind).where(
            TrialReward.trial_id == trial_id
        )
    )
    return [tuple(r) for r in rows]


def _no_demotions(monkeypatch) -> None:
    """Stub the CLI's job demotion, which needs a database the stubbed session lacks."""
    from ge_api import cli

    async def none(*_args, **_kwargs):
        """No job to find and none to demote."""
        return []

    monkeypatch.setattr(cli, "jobs_with_stored_failures", none)
    monkeypatch.setattr(cli, "demote_failed_jobs", none)


async def test_legacy_zero_usage_trials_are_reclassified_and_their_scores_errored(
    session, users
) -> None:
    legacy = _trial(0)
    real = _trial(412)
    already = _trial(0, payload_extra={ATTEMPT_OUTCOME_KEY: "failed"})
    session.add_all([legacy, real, already])
    await session.flush()
    for trial in (legacy, real):
        session.add(
            TrialReward(
                trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
            )
        )
    await session.flush()

    preview = await backfill_attempt_outcomes(session, dry_run=True)
    assert preview.reclassified_trial_ids == [legacy.trial_id]
    assert await _reward_rows(session, legacy.trial_id) == [(0.0, "scored", None)]

    report = await backfill_attempt_outcomes(session)
    assert (report.considered, report.reclassified, report.rewards_errored) == (2, 1, 1)
    await session.refresh(legacy)
    assert legacy.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert legacy.harbor_payload[ATTEMPT_FAILURE_KEY]["code"] == AGENT_NO_MODEL_CALLS
    assert await _reward_rows(session, legacy.trial_id) == [
        (None, "errored", "agent_failed")
    ]
    await session.refresh(real)
    assert ATTEMPT_OUTCOME_KEY not in real.harbor_payload
    assert await _reward_rows(session, real.trial_id) == [(0.0, "scored", None)]

    # Idempotent: a second pass finds nothing left to classify.
    again = await backfill_attempt_outcomes(session)
    assert again.reclassified == 0


async def test_a_stored_multi_step_trial_with_a_crashed_step_is_reclassified(
    session, users
) -> None:
    """Trials 3c1d5ae3 and siblings (2026-10-14): steps 2-8 crashed in agy setup and
    were stored as a scored 0; the backfill fails them, as live ingest now does."""
    step = {
        "agent_execution": FINISHED,
        "agent_result": {"n_input_tokens": 412, "n_output_tokens": 30},
    }
    crashed = _trial(
        412,
        payload_extra={
            "step_results": [
                {**step, "step_name": "security", "exception_info": None},
                {
                    **step,
                    "step_name": "tests",
                    "exception_info": {
                        "exception_type": "NonZeroAgentExitCodeError",
                        "exception_message": "hooks.json: Permission denied",
                    },
                },
            ]
        },
    )
    session.add(crashed)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=crashed.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()

    report = await backfill_attempt_outcomes(session)

    assert report.reclassified_trial_ids == [crashed.trial_id]
    await session.refresh(crashed)
    assert crashed.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    failure = crashed.harbor_payload[ATTEMPT_FAILURE_KEY]
    assert failure["message"].startswith("step tests:")
    assert await _reward_rows(session, crashed.trial_id) == [
        (None, "errored", "agent_failed")
    ]


async def test_a_job_level_gateway_that_saw_requests_keeps_a_legacy_zero_scored(
    session, users
) -> None:
    trial = _trial(
        0, payload_extra={"_ge_gateway_usage": {"requests": 7, "scope": "job"}}
    )
    session.add(trial)
    await session.flush()
    report = await backfill_attempt_outcomes(session, job_id=None)
    assert report.reclassified == 0


async def test_limit_pages_through_scored_trials_to_reach_a_later_failure(
    session, users
) -> None:
    """A `--limit` page of leading scored trials must not hide a later failure."""
    first = _trial(100, trial_id=UUID(int=1))
    second = _trial(200, trial_id=UUID(int=2))
    third = _trial(0, trial_id=UUID(int=3))
    session.add_all([first, second, third])
    await session.flush()

    report = await backfill_attempt_outcomes(session, limit=2)
    assert report.reclassified == 0
    assert report.last_trial_id == second.trial_id
    assert report.page_exhausted is False

    report = await backfill_attempt_outcomes(
        session, limit=2, after=report.last_trial_id
    )
    assert report.reclassified_trial_ids == [third.trial_id]
    assert report.page_exhausted is True


async def test_a_gateway_whose_every_request_failed_reclassifies_a_legacy_zero(
    session, users
) -> None:
    """Codex review: a refused request reached no model, so it is not evidence."""
    trial = _trial(
        0,
        payload_extra={
            "_ge_gateway_usage": {"requests": 3, "failed_requests": 3, "scope": "job"}
        },
    )
    session.add(trial)
    await session.flush()
    report = await backfill_attempt_outcomes(session, job_id=None)
    assert report.reclassified_trial_ids == [trial.trial_id]


async def test_backfilling_a_failed_attempt_clears_its_stale_scored_criteria(
    session, users
) -> None:
    """A legacy zero-call trial with old pass/fail criterion rows must not keep
    them once the backfill marks the attempt failed, matching live ingest (166)."""
    legacy = _trial(0)
    session.add(legacy)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=legacy.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    session.add(
        TrialCriterionResult(
            trial_id=legacy.trial_id,
            dimension="reward",
            criterion_id="c1",
            criterion_name="correct",
            score=1.0,
            weight=1.0,
            passed=True,
            status="scored",
        )
    )
    await session.flush()

    report = await backfill_attempt_outcomes(session)
    assert report.reclassified == 1
    await session.refresh(legacy)
    assert legacy.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    remaining = list(
        await session.scalars(
            sa.select(TrialCriterionResult).where(
                TrialCriterionResult.trial_id == legacy.trial_id
            )
        )
    )
    assert remaining == []


async def test_a_stored_host_attested_trial_reads_its_retained_evidence(
    monkeypatch,
) -> None:
    """A finished host-attested trial whose files now live in the bucket is read
    and classified like a batch one: its stored tree rests on the recorded digest."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services import attempt_outcome_backfill

    closed: list[bool] = []
    validated: list[bool] = []

    async def aclose() -> None:
        """Record the close."""
        closed.append(True)

    async def resolve(trial_id):
        """A trial whose evidence is a stored tree."""
        return SimpleNamespace(tree=object(), aclose=aclose)

    def read(resolved, *, validate):
        """The retained no-answer details, read only once the tree attests."""
        validated.append(validate())
        return {"reward": {"score": 0.0, "reason": "no_answer"}}

    class Session:
        """Returns the trial's job row."""

        async def get(self, _model, _key):
            """Any job or submission: unprojected; the stored branch reads neither."""
            return SimpleNamespace(harbor_job_id="h", harbor_job_config={})

    monkeypatch.setattr(attempt_outcome_backfill, "read_retained_reward_details", read)
    monkeypatch.setattr(
        attempt_outcome_backfill, "classify_score_reason", lambda _d: "no_answer"
    )
    monkeypatch.setattr(attempt_outcome_backfill, "NO_ANSWER", "no_answer")
    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=uuid4(),
        harbor_payload={"_ge_evidence_authority": "host_attested"},
    )

    reasons = await attempt_outcome_backfill._retained_no_answer(
        Session(), trial, resolve
    )

    assert validated == [True]
    assert reasons == {"reward"}
    assert closed == [True]


async def test_the_outcome_backfill_command_names_every_trial(
    monkeypatch, capsys
) -> None:
    """Review (PR 2066): every trial the report lists is printed, with no cap."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )

    ids = [uuid4() for _ in range(51)]

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    async def backfill(session, **_kwargs):
        """A report naming the same 51 trials in every list."""
        return AttemptOutcomeBackfillReport(
            graded_agent_error_trial_ids=list(ids),
            rescored_agent_exit_trial_ids=list(ids),
            repaired_job_ids=list(ids),
            reclassified_trial_ids=list(ids),
            no_answer_trial_ids=list(ids),
            refusal_trial_ids=list(ids),
        )

    async def backfill_verifier_details(session, *_args, **_kwargs):
        """Every rescored trial's criteria fail to restore."""
        return SimpleNamespace(backfilled_trial_ids=[], failed_trial_ids=list(ids))

    _no_demotions(monkeypatch)
    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: "storage")
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: "store")
    monkeypatch.setattr(
        cli, "build_private_evidence_storage", lambda *_args: "original"
    )
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda *_args: "lanes")
    monkeypatch.setattr(
        cli, "_admin_trial_resolver", lambda _user, secrets=None: "resolver"
    )
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    monkeypatch.setattr(cli, "backfill_verifier_details", backfill_verifier_details)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=False,
        after=None,
        include_score_reasons=True,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 1

    out = capsys.readouterr().out
    for label in (
        "graded_agent_error",
        "rescored_agent_exit",
        "repaired_job",
        "no_answer",
        "refusal",
        "criteria_failed",
    ):
        assert all(f"{label}: {trial_id}" in out for trial_id in ids), label
    assert all(f"  {trial_id}\n" in out for trial_id in ids)


async def test_the_outcome_backfill_command_opens_stored_trees(monkeypatch) -> None:
    """Review (#654): the command opens stored trees with every store, in a session of
    its own, and builds no identity services (OIDC cannot without a repository)."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )

    stores: dict = {}
    sessions: list[object] = []
    seen: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database: each scope is a distinct marker object."""
        marker = object()
        sessions.append(marker)
        yield marker

    async def resolve_trial_artifacts(session, principal, trial_id, **kwargs):
        """Record which session and stores the command hands the resolver."""
        seen["resolve"] = session
        stores.update(kwargs)
        return None

    async def backfill(session, *, resolve, **_kwargs):
        """Resolve one trial the way the backfill does."""
        seen["backfill"] = session
        await resolve(uuid4())
        return AttemptOutcomeBackfillReport()

    def no_identity_services():
        """An OIDC deployment cannot build these without a principal repository."""
        raise ValueError("OIDC requires a durable principal repository")

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "build_services", no_identity_services, raising=False)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: "storage")
    monkeypatch.setattr(
        cli, "build_private_evidence_storage", lambda *_args: "original"
    )
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda *_args: "lanes")
    monkeypatch.setattr(cli, "resolve_trial_artifacts", resolve_trial_artifacts)
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=True,
        after=None,
        include_score_reasons=True,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 0

    assert stores == {
        "storage": "storage",
        "original_storage": "original",
        "lane_output_storage": "lanes",
        "secrets": None,
    }
    # Resolving closes its session before object I/O, so it never shares the backfill's.
    assert seen["resolve"] is not seen["backfill"]


async def test_the_outcome_backfill_builds_no_stores_without_score_reasons(
    monkeypatch,
) -> None:
    """Review (#654): the agent-failure pass reads only the database, so a storage
    credential or outage cannot abort it when score reasons are not requested."""
    import contextlib
    from argparse import Namespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )

    seen: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    def no_storage(*_args):
        """GCS loads ADC at construction; here it is unavailable."""
        raise RuntimeError("default credentials were not found")

    async def backfill(_session, *, resolve, **_kwargs):
        """Record the resolver the command handed over."""
        seen["resolve"] = resolve
        return AttemptOutcomeBackfillReport()

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "_admin_trial_resolver", no_storage)
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=True,
        after=None,
        include_score_reasons=False,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 0
    assert seen["resolve"] is None


async def test_the_outcome_backfill_hands_grader_refusals_the_store_resolver(
    monkeypatch, capsys
) -> None:
    """1545: `--include-grader-refusals` reads retained grader files, so it builds the
    resolver and names each trial it fails. Red before: no such flag."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )
    from ge_api.services.verifier_details_backfill import (
        GraderRefusalBackfillReport,
    )
    from ge_core.harbor.attempt_outcome import AttemptFailure

    trial_ids = [uuid4() for _ in range(51)]
    failure = AttemptFailure("verifier", "verifier_not_scored", "crashed", True)
    seen: dict[str, object] = {}
    order: list[str] = []

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    async def backfill(_session, *, resolve, **_kwargs):
        """Record the resolver the agent-failure pass was handed."""
        order.append("outcomes")
        seen["outcomes"] = resolve
        return AttemptOutcomeBackfillReport()

    async def refusals(
        _session, resolve, *, task_bundle_root, job_id, dry_run, task_storage
    ):
        """Record the resolver, flags and task storage the refusal pass was handed."""
        order.append("refusals")
        seen["refusals"] = (resolve, job_id, dry_run, task_storage)
        return GraderRefusalBackfillReport(refused=dict.fromkeys(trial_ids, failure))

    @contextlib.asynccontextmanager
    async def preview(_session, refused):
        """Record the refusals the outcome pass previews on top of."""
        seen["preview"] = dict(refused)
        yield

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(
        cli, "_admin_trial_resolver", lambda _user, secrets=None: ("resolver", secrets)
    )
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: "store")
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: "storage")
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    monkeypatch.setattr(cli, "backfill_grader_refusals", refusals)
    monkeypatch.setattr(cli, "preview_grader_refusals", preview)
    job_id = uuid4()
    args = Namespace(
        limit=None,
        job_id=job_id,
        dry_run=True,
        after=None,
        include_score_reasons=False,
        include_graded_timeouts=False,
        include_grader_refusals=True,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 0
    # Review (1545): task trees held in object storage, as the criteria backfill reads.
    # The refusal pass stores a reason, so its resolver holds the secret store.
    assert seen["refusals"] == (("resolver", "store"), job_id, True, "storage")
    # Review (PR 1846): refusals land before the graded-timeout pass may promote a job,
    # and every refused trial is named, with no display cap.
    assert order == ["refusals", "outcomes"]
    # Review (PR 1846): the dry run previews the outcome pass with the refusals applied.
    assert seen["preview"] == dict.fromkeys(trial_ids, failure)
    out = capsys.readouterr().out
    assert "grader refusals: would reclassify=51" in out
    assert all(f"grader_refusal: {trial_id}" in out for trial_id in trial_ids)


async def test_a_refusal_left_unread_stops_before_the_other_passes(
    monkeypatch, capsys
) -> None:
    """Review (PR 1846): an unread candidate may be a refusal whose job must not be
    promoted, so the command names it and exits 1. Red before: nothing was recorded."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services.verifier_details_backfill import (
        GraderRefusalBackfillReport,
    )

    unread = uuid4()

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    async def untouched(*_args, **_kwargs):
        """The outcome pass may not run."""
        raise AssertionError("ran the outcome pass")

    async def refusals(*_args, **_kwargs):
        """One candidate whose retained tree could not be read."""
        return GraderRefusalBackfillReport(failed_trial_ids=[unread])

    _no_demotions(monkeypatch)
    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "_admin_trial_resolver", lambda _user, **_kw: "resolver")
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: "store")
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: "storage")
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", untouched)
    monkeypatch.setattr(cli, "backfill_grader_refusals", refusals)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=False,
        after=None,
        include_score_reasons=False,
        include_graded_timeouts=True,
        include_grader_refusals=True,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 1
    assert f"  grader_refusal_failed: {unread}" in capsys.readouterr().out


async def test_the_stored_failure_flag_reaches_the_backfill(monkeypatch) -> None:
    """The flag an operator types, `--include-stored-failures`, is parsed and handed to
    the backfill, which the service tests call directly (#2563)."""
    import contextlib
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )

    seen: list[object] = []

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    async def backfill(_session, **kwargs):
        """Record whether the stored-failure walk was asked for."""
        seen.append(kwargs["include_stored_failures"])
        return AttemptOutcomeBackfillReport()

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: "storage")
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: "store")
    monkeypatch.setattr(
        cli, "_admin_trial_resolver", lambda _user, secrets=None: "resolver"
    )
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    parser = cli.build_parser()
    for argv in (["--include-stored-failures"], []):
        args = parser.parse_args(["attempt-outcome-backfill", "--dry-run", *argv])
        assert await cli._run_attempt_outcome_backfill(args) == 0

    assert seen == [True, False]


def test_the_parser_accepts_the_grader_refusal_flag() -> None:
    """Review (PR 1846): the handler tests build Namespaces by hand, so this pins the
    flag operators type. Red with its registration removed: argparse exits 2."""
    from ge_api import cli

    args = cli.build_parser().parse_args(
        ["attempt-outcome-backfill", "--include-grader-refusals", "--dry-run"]
    )
    default = cli.build_parser().parse_args(["attempt-outcome-backfill"])

    assert args.include_grader_refusals is True
    assert default.include_grader_refusals is False


@pytest.mark.parametrize(
    ("limit", "after"), [(10, None), (None, UUID(int=1))], ids=["limit", "after"]
)
async def test_grader_refusals_refuse_a_page_they_would_ignore(
    monkeypatch, capsys, limit, after
) -> None:
    """Review (1545): the refusal pass reads every candidate, so --limit or --after
    beside it is refused, not silently ignored. Red before: exit 0, pages unread."""
    from argparse import Namespace

    from ge_api import cli

    async def untouched(*_args, **_kwargs):
        """Neither pass may run."""
        raise AssertionError("ran a pass")

    monkeypatch.setattr(cli, "backfill_attempt_outcomes", untouched)
    monkeypatch.setattr(cli, "backfill_grader_refusals", untouched)
    monkeypatch.setattr(cli, "_admin_trial_resolver", lambda _user, **_kw: "resolver")
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: "store")
    args = Namespace(
        limit=limit,
        job_id=None,
        dry_run=True,
        after=after,
        include_score_reasons=False,
        include_graded_timeouts=False,
        include_grader_refusals=True,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 2
    assert "scope it with --job-id" in capsys.readouterr().err


async def test_a_protected_projection_gets_no_score_reason(monkeypatch) -> None:
    """Review (#654): a numeric-grading-v1 import resolves to its private original,
    so no score reason is derived from it for the public trial view."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.db.tables import JobSubmission
    from ge_api.services import attempt_outcome_backfill
    from ge_api.services.cli_evidence_policy import PROJECTION_KEY

    resolved: list = []

    async def resolve(trial_id):
        """Would open the private original."""
        resolved.append(trial_id)
        return None

    class Session:
        """The trial's submission carries a protected projection."""

        async def get(self, model, _key):
            """The projected submission, or a job row."""
            if model is JobSubmission:
                config = {PROJECTION_KEY: {"policy": "numeric-grading-v1"}}
                return SimpleNamespace(harbor_job_config=config)
            return SimpleNamespace(harbor_job_id="h")

    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=uuid4(),
        harbor_payload={"_ge_evidence_authority": "host_attested"},
    )

    reasons = await attempt_outcome_backfill._retained_no_answer(
        Session(), trial, resolve
    )

    assert reasons is None
    assert resolved == []


async def test_a_rewardless_timeout_gets_no_score_reason() -> None:
    """Codex (PR 815): a timeout 0 is a scored grade, so the no-answer pass skips it
    before reading any retained details, as it does a graded timeout."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.services import attempt_outcome_backfill

    async def resolve(_trial_id):
        """Would open the retained tree."""
        raise AssertionError("a timeout 0 needs no retained details")

    trial = SimpleNamespace(
        trial_id=uuid4(),
        job_id=uuid4(),
        harbor_payload={
            "finished_at": "2026-10-08T13:30:06Z",
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier": {"started_at": "2026-10-08T13:29:57Z"},
            "verifier_result": None,
            "_ge_evidence_authority": "host_attested",
        },
    )

    assert (
        await attempt_outcome_backfill._retained_no_answer(object(), trial, resolve)
        is None
    )


@pytest.mark.parametrize("dry_run", [True, False])
async def test_graded_timeout_backfill_repairs_job_and_preserves_cancellation(
    session, users, dry_run
):
    """Repair graded timeout status without changing grades or cancellation intent."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_api.services.trial_policy import completed_graded_run
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 10, 7, tzinfo=UTC)
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=finished,
            cancel_requested_at=finished,
            failure_stage="grader",
            failure_reason="grader_transport",
            failure_retryable=False,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
    await session.flush()
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = "AgentTimeoutError"
    session.add(trial)
    await session.flush()
    trial_id = trial.trial_id
    session.add(
        TrialReward(trial_id=trial_id, dimension="reward", value=0.0, status="scored")
    )
    await session.flush()
    report = await backfill_attempt_outcomes(
        session, job_id=job_id, dry_run=dry_run, include_graded_timeouts=True
    )
    assert report.graded_agent_error_trial_ids == [trial_id]
    assert report.repaired_job_ids == [job_id]
    trial = await session.get(Trial, trial_id)
    submission = await session.get(JobSubmission, job_id)
    assert trial.exception_type == ("AgentTimeoutError" if dry_run else None)
    assert submission.status == (RunStatus.FAILED if dry_run else RunStatus.SUCCEEDED)
    assert submission.cancel_requested_at == finished
    stats = await session.get(Job, job_id)
    assert stats.n_total_trials == 1
    assert stats.n_errored_trials == 1
    assert stats.n_completed_trials == 0
    assert (
        trial.harbor_payload["exception_info"]["exception_type"] == "AgentTimeoutError"
    )
    assert await _reward_rows(session, trial_id) == [(0.0, "scored", None)]
    if not dry_run:
        assert (
            await session.scalar(
                sa.select(JobSubmission.job_id).where(
                    JobSubmission.job_id == job_id, completed_graded_run()
                )
            )
            == job_id
        )
        again = await backfill_attempt_outcomes(
            session, job_id=job_id, include_graded_timeouts=True
        )
        assert again.graded_agent_error_trial_ids == []
        assert again.repaired_job_ids == []


_EXIT_MESSAGE = "NonZeroAgentExitCodeError: Command failed (exit 1): codex exec"
#: How ingest stored trial 804d2bd2's refusal (RandomBench group 8720905a), trimmed.
_REFUSAL_MESSAGE = "AgentSafetyRefusalError: Command failed (exit 1): claude --print"


async def _failed_split_agent_job(
    session, *, job_id: UUID, n_trials: int = 1, error: str = _REFUSAL_MESSAGE
) -> None:
    """A split run's job as ingest failed it on its agent's error: both error columns
    repeat the attempt's failure message (production, 2026-11-02 and 2026-11-13)."""
    from ge_api.db.tables import Job, JobSubmission

    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=datetime(2026, 11, 2, 14, 35, tzinfo=UTC),
            failure_stage="agent",
            failure_reason="agent_environment_error",
            failure_retryable=True,
            last_error=error,
            terminal_error=error,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=n_trials, n_errored_trials=0))
    await session.flush()


async def _failed_split_agent_trial(
    session,
    *,
    job_id: UUID,
    output_tokens: int = 1291,
    trial_id: UUID | None = None,
    stored: dict | None = None,
    message: str | None = _REFUSAL_MESSAGE,
) -> UUID:
    """The grader trial of a split run that ingest failed on the agent's error: no
    exception of its own, the grader's rewards retained."""
    finished = datetime(2026, 11, 2, 14, 35, tzinfo=UTC)
    trial = _trial(
        output_tokens,
        trial_id=trial_id,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": None,
            "verifier": {"started_at": "2026-11-02T14:38:35Z"},
            "verifier_result": {"rewards": {"reward": 0.0, "l1_pass_rate": 0.375}},
            "_ge_evidence_authority": "batch_attested",
            ATTEMPT_OUTCOME_KEY: "failed",
            ATTEMPT_FAILURE_KEY: {
                "code": "agent_environment_error",
                "phase": "agent",
                "message": message,
                "retryable": False,
            },
            **(stored or {}),
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    session.add(trial)
    await session.flush()
    for dimension in ("reward", "l1_pass_rate"):
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension=dimension,
                value=None,
                status="errored",
                error="agent_environment_error",
                kind="agent_failed",
            )
        )
    await session.flush()
    return trial.trial_id


@pytest.mark.parametrize(
    ("error", "promoted"),
    [("AgentSafetyRefusalError", True), ("NonZeroAgentExitCodeError", False)],
)
async def test_a_job_error_that_is_a_counted_type_alone_is_promoted_with_its_attempt(
    session, users, error, promoted
) -> None:
    """A job whose error is a replacement's kept type name succeeds when the repair
    scores the attempt whose full message that type opens; another type stays failed."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id, error=error)
    await _failed_split_agent_trial(session, job_id=job_id)

    await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    submission = await session.get(JobSubmission, job_id)
    assert submission.status == (RunStatus.SUCCEEDED if promoted else RunStatus.FAILED)


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("output_tokens", [1291, 0])
async def test_a_stored_failed_split_refusal_is_rescored(
    session, users, dry_run, output_tokens
):
    """Ingest failed a split run whose model refused (trial 804d2bd2); Harbor counts a
    refusal's reward, so the stored attempt takes its grade back (issue 1863)."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    trial_id = await _failed_split_agent_trial(
        session, job_id=job_id, output_tokens=output_tokens
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, dry_run=dry_run, include_graded_timeouts=True
    )

    called = output_tokens > 0
    assert report.rescored_agent_exit_trial_ids == ([trial_id] if called else [])
    assert report.repaired_job_ids == ([job_id] if called else [])
    trial = await session.get(Trial, trial_id)
    submission = await session.get(JobSubmission, job_id)
    if dry_run or not called:
        assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
        assert submission.status == RunStatus.FAILED
        return
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert ATTEMPT_FAILURE_KEY not in trial.harbor_payload
    assert sorted(await _reward_rows(session, trial_id)) == [
        (0.0, "scored", None),
        (0.375, "scored", None),
    ]
    assert submission.status == RunStatus.SUCCEEDED
    assert submission.failure_reason is None
    assert submission.last_error is None and submission.terminal_error is None
    again = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )
    assert again.rescored_agent_exit_trial_ids == []


async def test_a_stored_refusal_billed_with_zero_tokens_is_rescored(session, users):
    """A stored refusal Claude Code metered as zero tokens but billed (trial f8adda3f)
    made a model call, so the backfill gives its grade back."""
    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    billed = {
        "n_input_tokens": 0,
        "n_cache_tokens": 0,
        "n_output_tokens": 0,
        "cost_usd": 0.039318,
        "model_usage": {"<synthetic>": {"cost_usd": None, "n_output_tokens": 0}},
    }
    trial_id = await _failed_split_agent_trial(
        session, job_id=job_id, output_tokens=0, stored={"agent_result": billed}
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == [trial_id]
    assert report.repaired_job_ids == [job_id]
    trial = await session.get(Trial, trial_id)
    assert ATTEMPT_OUTCOME_KEY not in trial.harbor_payload
    assert sorted(await _reward_rows(session, trial_id)) == [
        (0.0, "scored", None),
        (0.375, "scored", None),
    ]


@pytest.mark.parametrize("kind", ["llm", "aggregate"])
async def test_a_stored_failed_refusal_beside_a_judge_error_stays_failed(
    session, users, kind
):
    """Review (PR 1895): ingest stores a judge's or an unscored aggregate's reward error
    as its own errored row; a refusal keeps its grade only without one, so it stays."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    trial_id = await _failed_split_agent_trial(session, job_id=job_id)
    session.add(
        TrialReward(
            trial_id=trial_id,
            dimension="judge:criterion",
            value=None,
            status="errored",
            error="judge unavailable",
            kind=kind,
        )
    )
    await session.flush()

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == []
    trial = await session.get(Trial, trial_id)
    assert trial.harbor_payload[ATTEMPT_OUTCOME_KEY] == "failed"
    assert (await session.get(JobSubmission, job_id)).status == RunStatus.FAILED


@pytest.mark.parametrize(
    ("error", "cleared"),
    [("AgentSafetyRefusalError", True), ("NonZeroAgentExitCodeError", False)],
)
async def test_a_stored_one_machine_agent_error_is_cleared_as_harbor_counts(
    session, users, error, cleared
):
    """A graded refusal in the trial column (aime_2026/12) is cleared like a timeout,
    an exit is left, and the job's stored runner error keeps it failed (issue 1863)."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 8, 30, 4, 33, tzinfo=UTC)
    crashed = {"exception_type": error, "exception_message": "Command failed (exit 1)"}
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=finished,
            last_error=str(crashed),
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
    await session.flush()
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": crashed,
            "verifier_result": {"rewards": {"reward": 0.0, "matched": 0}},
            "_ge_evidence_authority": "legacy_unverified",
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = error
    session.add(trial)
    await session.flush()
    for dimension in ("reward", "matched"):
        session.add(
            TrialReward(
                trial_id=trial.trial_id, dimension=dimension, value=0.0, status="scored"
            )
        )
    await session.flush()

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.graded_agent_error_trial_ids == ([trial.trial_id] if cleared else [])
    assert report.repaired_job_ids == []
    stored = (await session.get(Trial, trial.trial_id)).exception_type
    assert stored == (None if cleared else error)
    assert (await session.get(JobSubmission, job_id)).status == RunStatus.FAILED


#: Stored payload fields of failed non-zero exits (production, 2026-11-02): an install
#: that failed in setup (31 trials), a run with no usage (122), a run that worked.
_STORED_EXITS = {
    "setup": {"agent_execution": None, "agent_result": None},
    "unmetered": {
        "agent_result": {
            "n_input_tokens": None,
            "n_cache_tokens": None,
            "n_output_tokens": None,
            "cost_usd": None,
        }
    },
    "worked": {},
}


@pytest.mark.parametrize("shape", sorted(_STORED_EXITS))
async def test_a_stored_failed_non_zero_exit_stays_failed(session, users, shape):
    """Harbor does not count a non-zero exit's reward, so its stored failure and its
    job stay as ingest left them, whatever work it recorded (issue 1863)."""
    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id, error=_EXIT_MESSAGE)
    await _failed_split_agent_trial(
        session, job_id=job_id, stored=_STORED_EXITS[shape], message=_EXIT_MESSAGE
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == []
    assert report.repaired_job_ids == []


async def test_a_stored_failure_whose_grader_attested_incomplete_stays_failed(
    session, users
):
    """A split grader that never scored (`batch_grader_incomplete`, 9 stored timeouts
    with model calls, 2026-11-02) fails the attempt at ingest; the rescore leaves it."""
    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    await _failed_split_agent_trial(
        session,
        job_id=job_id,
        stored={
            "verifier_result": None,
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "batch_grader_incomplete",
            ATTEMPT_FAILURE_KEY: {
                "code": "agent_environment_error",
                "phase": "agent",
                "message": "AgentTimeoutError: Agent execution timed out",
            },
        },
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == []
    assert report.repaired_job_ids == []


async def test_the_outcome_backfill_command_names_rescored_trials(
    monkeypatch, capsys
) -> None:
    """A rescored attempt whose job stays failed is still named, in the preview too."""
    import contextlib
    from argparse import Namespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )

    rescored = uuid4()

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database: the backfill below never reads it."""
        yield object()

    async def backfill(_session, **_kwargs):
        """One rescored attempt in a job that stayed failed."""
        return AttemptOutcomeBackfillReport(rescored_agent_exit_trial_ids=[rescored])

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=True,
        after=None,
        include_score_reasons=False,
        include_graded_timeouts=True,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 0

    out = capsys.readouterr().out
    assert "rescored_agent_exits=1" in out
    assert f"  rescored_agent_exit: {rescored}" in out


async def test_the_outcome_backfill_command_restores_rescored_trials_criteria(
    monkeypatch, capsys
) -> None:
    """Ingest deleted the criteria of every attempt it failed: an applied run reads
    them back for exactly the attempts it rescored, and only then."""
    import contextlib
    from argparse import Namespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )
    from ge_api.services.verifier_details_backfill import (
        VerifierDetailsBackfillReport,
    )

    rescored, timed_out = uuid4(), uuid4()
    calls: list[dict] = []

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database: both backfills below are stand-ins."""
        yield object()

    async def backfill(_session, **_kwargs):
        """One rescored split refusal and one graded timeout."""
        return AttemptOutcomeBackfillReport(
            rescored_agent_exit_trial_ids=[rescored],
            graded_agent_error_trial_ids=[timed_out],
        )

    async def details(_session, _resolve, **kwargs):
        """Record which trials the criteria pass was asked to read."""
        calls.append(kwargs)
        return VerifierDetailsBackfillReport(
            considered=2, backfilled_trial_ids=[rescored]
        )

    _no_demotions(monkeypatch)
    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    monkeypatch.setattr(cli, "backfill_verifier_details", details)
    monkeypatch.setattr(cli, "_admin_trial_resolver", lambda _name, **_kw: object())
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: None)
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: None)

    for dry_run in (True, False):
        args = Namespace(
            limit=None,
            job_id=None,
            dry_run=dry_run,
            after=None,
            include_score_reasons=False,
            include_graded_timeouts=True,
            include_grader_refusals=False,
            include_soft_refusals=False,
            include_stored_failures=False,
        )
        assert await cli._run_attempt_outcome_backfill(args) == 0

    assert [call["trial_ids"] for call in calls] == [[timed_out, rescored]]
    out = capsys.readouterr().out
    assert "criteria_restored=1" in out
    # A one-machine refusal is repaired here too, so it is not called a timeout.
    assert f"  graded_agent_error: {timed_out}" in out
    assert "graded_timeout" not in out


async def test_a_rescored_agent_exit_promotes_a_job_whose_other_trial_failed(
    session, users
):
    """The job succeeds once any attempt counts, as the demotion rule says: a second
    attempt that made no model call stays failed and the job is promoted."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id, n_trials=2)
    called = await _failed_split_agent_trial(session, job_id=job_id)
    await _failed_split_agent_trial(session, job_id=job_id, output_tokens=0)

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == [called]
    assert report.repaired_job_ids == [job_id]
    submission = await session.get(JobSubmission, job_id, populate_existing=True)
    assert submission.status == RunStatus.SUCCEEDED
    assert submission.terminal_error is None


async def test_a_paged_repair_of_one_trial_promotes_a_job_failed_with_another_s_message(
    session, users
):
    """A job failed with a still-failed attempt's message is promoted once a later
    page repairs a different attempt, as when both are repaired in one run."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(
        session, job_id=job_id, n_trials=2, error="first attempt failed"
    )
    await _failed_split_agent_trial(
        session, job_id=job_id, output_tokens=0, message="first attempt failed"
    )
    called = await _failed_split_agent_trial(session, job_id=job_id)

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == [called]
    assert report.repaired_job_ids == [job_id]
    submission = await session.get(JobSubmission, job_id, populate_existing=True)
    assert submission.status == RunStatus.SUCCEEDED


async def test_a_rescored_agent_exit_keeps_a_job_error_naming_another_failure(
    session, users
):
    """A job error that is not the rescored attempt's own failure names a runner
    failure, so the job stays failed with its error."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    lost = "GCP Batch task lost its VM"
    await _failed_split_agent_job(session, job_id=job_id, error=lost)
    trial_id = await _failed_split_agent_trial(session, job_id=job_id)

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == [trial_id]
    assert report.repaired_job_ids == []
    submission = await session.get(JobSubmission, job_id)
    assert submission.status == RunStatus.FAILED
    assert submission.last_error == lost and submission.terminal_error == lost


async def test_a_paged_backfill_reaches_a_later_failed_agent_exit(session, users):
    """`--limit` pages the outcome cursor; a failed attempt the rescore leaves (no model
    call) must not hide a later one from every page."""
    first, second = uuid4(), uuid4()
    await _failed_split_agent_job(session, job_id=first)
    await _failed_split_agent_job(session, job_id=second)
    await _failed_split_agent_trial(
        session, job_id=first, output_tokens=0, trial_id=UUID(int=1)
    )
    later = await _failed_split_agent_trial(
        session, job_id=second, trial_id=UUID(int=2)
    )

    report = await backfill_attempt_outcomes(
        session, limit=1, include_graded_timeouts=True
    )

    assert report.rescored_agent_exit_trial_ids == [later]
    assert report.repaired_job_ids == [second]


async def test_agent_exit_rescore_locks_submissions_before_trials(
    session, users, monkeypatch: pytest.MonkeyPatch
):
    """Repair takes job locks in UUID order before trial rows, as live ingest does, so
    the two never wait on each other's locks."""
    from ge_api.services.attempt_outcome_backfill import (
        _rescore_failed_graded_agent_errors,
    )

    job_id = uuid4()
    await _failed_split_agent_job(session, job_id=job_id)
    await _failed_split_agent_trial(session, job_id=job_id)
    locks: list[tuple[str, str]] = []
    scalars, scalar, get = session.scalars, session.scalar, session.get

    def record(statement) -> None:
        """Keep the primary table of a locking statement."""
        if getattr(statement, "_for_update_arg", None) is not None:
            locks.append((statement.get_final_froms()[0].name, str(statement)))

    async def recording_scalars(statement, *args, **kwargs):
        """Record, then run the statement."""
        record(statement)
        return await scalars(statement, *args, **kwargs)

    async def recording_scalar(statement, *args, **kwargs):
        """Record, then run the statement."""
        record(statement)
        return await scalar(statement, *args, **kwargs)

    async def recording_get(entity, ident, *args, **kwargs):
        """A locking get is a lock on that entity's table."""
        if kwargs.get("with_for_update"):
            locks.append((entity.__tablename__, "get"))
        return await get(entity, ident, *args, **kwargs)

    monkeypatch.setattr(session, "scalars", recording_scalars)
    monkeypatch.setattr(session, "scalar", recording_scalar)
    monkeypatch.setattr(session, "get", recording_get)

    rescored, _jobs = await _rescore_failed_graded_agent_errors(
        session, job_id=job_id, dry_run=False
    )

    assert len(rescored) == 1
    assert [table for table, _ in locks] == ["job_submissions", "trials"]
    assert "ORDER BY job_submissions.job_id" in locks[0][1]


async def test_an_empty_verifier_result_gets_no_backfilled_zero(session, users):
    """Codex (PR 815): an empty result may sit beside a NOT SCORED judge the backfill
    cannot read, so only a null result gets the 0."""
    trial = _trial(
        412,
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": {"rewards": {}},
            "verifier": {"started_at": "2026-10-08T13:29:57Z"},
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
    )
    trial.exception_type = "AgentTimeoutError"
    trial.finished_at = datetime(2026, 10, 8, 13, 30, tzinfo=UTC)
    session.add(trial)
    await session.flush()

    report = await backfill_attempt_outcomes(session, include_graded_timeouts=True)

    assert report.graded_agent_error_trial_ids == []
    assert trial.exception_type == "AgentTimeoutError"
    assert await _reward_rows(session, trial.trial_id) == []


@pytest.mark.parametrize("dry_run", [True, False])
async def test_an_ungraded_timeout_backfills_to_a_finished_zero(
    session, users, dry_run
):
    """PinchBench's timeouts: no reward was ever written, so the backfill records the
    0 ingestion now scores, and the job flips as a graded timeout's does."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 10, 8, 13, 30, tzinfo=UTC)
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=finished,
            failure_stage="grader",
            failure_reason="grader_transport",
            failure_retryable=False,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
    await session.flush()
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": None,
            "verifier": {
                "started_at": "2026-10-08T13:29:57Z",
                "finished_at": "2026-10-08T13:30:06Z",
            },
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = "AgentTimeoutError"
    session.add(trial)
    await session.flush()
    trial_id = trial.trial_id

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, dry_run=dry_run, include_graded_timeouts=True
    )

    assert report.graded_agent_error_trial_ids == [trial_id]
    assert report.repaired_job_ids == [job_id]
    trial = await session.get(Trial, trial_id)
    submission = await session.get(JobSubmission, job_id)
    if dry_run:
        assert trial.exception_type == "AgentTimeoutError"
        assert submission.status == RunStatus.FAILED
        assert await _reward_rows(session, trial_id) == []
    else:
        assert trial.exception_type is None
        assert trial.harbor_payload[TIMEOUT_ZERO_KEY] is True
        assert submission.status == RunStatus.SUCCEEDED
        assert await _reward_rows(session, trial_id) == [(0.0, "scored", None)]


@pytest.mark.parametrize("verifier_result", [None, {"rewards": {}}])
async def test_a_rerun_flips_the_job_of_an_already_scored_timeout_zero(
    session, users, verifier_result
):
    """Ingestion already wrote the 0 and cleared the error; a job left failed (the
    worker predates the promotion) is still repaired by the backfill."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 10, 8, 13, 30, tzinfo=UTC)
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=finished,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
    await session.flush()
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": verifier_result,
            "verifier": {"started_at": "2026-10-08T13:29:57Z"},
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
            TIMEOUT_ZERO_KEY: True,
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = None
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.repaired_job_ids == [job_id]
    assert (await session.get(JobSubmission, job_id)).status == RunStatus.SUCCEEDED
    assert await _reward_rows(session, trial.trial_id) == [(0.0, "scored", None)]


@pytest.mark.parametrize("error", [True, False])
async def test_timeout_backfill_never_repairs_missing_or_errored_grades(
    session, users, error
):
    """A retained numeric payload cannot replace missing or errored reward rows."""
    trial = _trial(
        412,
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "host_attested",
        },
    )
    trial.exception_type = "AgentTimeoutError"
    trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
    session.add(trial)
    await session.flush()
    if error:
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="reward",
                status="errored",
                error="judge failed",
                kind="judge",
            )
        )
        await session.flush()
    report = await backfill_attempt_outcomes(session, include_graded_timeouts=True)
    assert report.graded_agent_error_trial_ids == []
    assert trial.exception_type == "AgentTimeoutError"


async def test_timeout_repair_pagination_skips_preclassified_attempt_failures(
    session, users
):
    """Preclassified failures cannot consume the timeout repair page and skip grades."""
    eligible = _trial(
        412,
        trial_id=UUID(int=102),
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "host_attested",
        },
    )
    failed = _trial(
        412,
        trial_id=UUID(int=101),
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "host_attested",
            ATTEMPT_OUTCOME_KEY: "failed",
        },
    )
    for trial in (eligible, failed):
        trial.exception_type = "AgentTimeoutError"
        trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
        session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=eligible.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    session.add(
        TrialReward(
            trial_id=failed.trial_id,
            dimension="reward",
            status="errored",
            error="agent_environment_error",
            kind="agent_failed",
        )
    )
    await session.flush()
    report = await backfill_attempt_outcomes(
        session, include_graded_timeouts=True, limit=1
    )
    assert report.graded_agent_error_trial_ids == [eligible.trial_id]
    assert eligible.exception_type is None
    assert failed.exception_type == "AgentTimeoutError"


@pytest.mark.parametrize(
    "guard",
    [
        "last_error",
        "terminal_error",
        "inventory",
        "nonprimary",
        "attempt_failed",
        "zero_usage",
        "absent_evidence",
    ],
)
async def test_timeout_repair_preserves_unrelated_job_failures(session, users, guard):
    """Incomplete inventory or unrelated errors cannot promote a timeout job."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 10, 7, tzinfo=UTC)
    submission = JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        status="failed",
        submitted_by="dev-admin",
        harbor_job_config={},
        finished_at=finished,
    )
    if guard in {"last_error", "terminal_error"}:
        setattr(submission, guard, "unrelated infrastructure failure")
    session.add(submission)
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=2 if guard == "inventory" else 1))
    await session.flush()
    trial = _trial(
        0 if guard == "zero_usage" else 412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "absent"
            if guard == "absent_evidence"
            else "host_attested",
            **({ATTEMPT_OUTCOME_KEY: "failed"} if guard == "attempt_failed" else {}),
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = "AgentTimeoutError"
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id,
            dimension="mean_score" if guard == "nonprimary" else "reward",
            value=0.0,
            status="scored",
        )
    )
    await session.flush()
    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )
    assert report.repaired_job_ids == []
    assert submission.status == RunStatus.FAILED
    assert trial.exception_type == (
        "AgentTimeoutError"
        if guard in {"nonprimary", "attempt_failed", "zero_usage", "absent_evidence"}
        else None
    )


async def test_timeout_repair_does_not_restore_no_answer_label(session, users):
    """Combining repair flags retains the completed timeout's primary zero grade."""
    from ge_core.harbor.attempt_outcome import SCORE_REASON_KEY

    trial = _trial(
        412,
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "host_attested",
        },
    )
    trial.exception_type = "AgentTimeoutError"
    trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()

    async def resolve(identifier):
        """A repaired timeout should skip retained no-answer evidence reads."""
        raise AssertionError("completed timeout must not be relabelled")

    report = await backfill_attempt_outcomes(
        session,
        include_graded_timeouts=True,
        include_score_reasons=True,
        resolve=resolve,
    )
    assert report.graded_agent_error_trial_ids == [trial.trial_id]
    assert report.score_reasons_backfilled == 0
    assert SCORE_REASON_KEY not in trial.harbor_payload


@pytest.mark.parametrize(
    ("primary", "errored", "labelled"),
    [(0.0, False, True), (0.5, False, False), (0.0, True, False)],
)
async def test_a_stored_refusal_at_zero_gets_the_refusal_reason(
    session, users, primary, errored, labelled
):
    """Review (headless, PR 2066): a stored refusal is labelled from the stored result
    alone, as ingest does; one above 0 or beside an errored dimension is not."""
    from ge_core.harbor.attempt_outcome import SCORE_REASON_KEY

    trial = _trial(
        412,
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentSafetyRefusalError"},
            "verifier_result": {"rewards": {"reward": primary}},
            "_ge_evidence_authority": "host_attested",
        },
    )
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=primary, status="scored"
        )
    )
    if errored:
        session.add(
            TrialReward(
                trial_id=trial.trial_id,
                dimension="judge:criterion",
                value=None,
                status="errored",
                error="judge unavailable",
                kind="llm",
            )
        )
    await session.flush()

    async def resolve(identifier):
        """A refusal is read from the stored result, never from retained evidence."""
        raise AssertionError("a refusal needs no retained evidence")

    dry = await backfill_attempt_outcomes(
        session, include_score_reasons=True, dry_run=True, resolve=resolve
    )
    assert SCORE_REASON_KEY not in trial.harbor_payload
    report = await backfill_attempt_outcomes(
        session, include_score_reasons=True, resolve=resolve
    )
    expected = [trial.trial_id] if labelled else []
    assert dry.refusal_trial_ids == report.refusal_trial_ids == expected
    assert report.score_reasons_backfilled == len(expected)
    assert trial.harbor_payload.get(SCORE_REASON_KEY) == (
        "refusal" if labelled else None
    )


async def test_timeout_repair_pages_past_unrepairable_grades(session, users):
    """An ungraded timeout consumes a page but cannot hide a later graded timeout."""
    for identifier in (201, 202):
        trial = _trial(
            412,
            trial_id=UUID(int=identifier),
            payload_extra={
                "finished_at": FINISHED["finished_at"],
                "exception_info": {"exception_type": "AgentTimeoutError"},
                "_ge_evidence_authority": "host_attested",
            },
        )
        trial.exception_type = "AgentTimeoutError"
        trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
        session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=UUID(int=202), dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()
    first = await backfill_attempt_outcomes(
        session, include_graded_timeouts=True, limit=1
    )
    assert first.graded_agent_error_trial_ids == []
    assert first.last_trial_id == UUID(int=201)
    assert not first.page_exhausted
    second = await backfill_attempt_outcomes(
        session, include_graded_timeouts=True, limit=1, after=first.last_trial_id
    )
    assert second.graded_agent_error_trial_ids == [UUID(int=202)]
    assert second.last_trial_id == UUID(int=202)


@pytest.mark.parametrize("dry_run", [False, True])
async def test_timeout_repairs_stay_within_interleaved_outcome_pages(
    session, users, dry_run
):
    """Each timeout repair must belong to the reported page, including dry runs."""
    for identifier in (301, 302, 303, 304):
        timeout = identifier % 2 == 0
        trial = _trial(
            412,
            trial_id=UUID(int=identifier),
            payload_extra={
                "finished_at": FINISHED["finished_at"],
                "_ge_evidence_authority": "host_attested",
                **(
                    {"exception_info": {"exception_type": "AgentTimeoutError"}}
                    if timeout
                    else {}
                ),
            },
        )
        trial.exception_type = "AgentTimeoutError" if timeout else None
        trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
        session.add(trial)
    await session.flush()
    for identifier in (301, 302, 303, 304):
        session.add(
            TrialReward(
                trial_id=UUID(int=identifier),
                dimension="reward",
                value=0.0,
                status="scored",
            )
        )
    await session.flush()

    after = None
    for identifier in (301, 302, 303, 304):
        report = await backfill_attempt_outcomes(
            session,
            include_graded_timeouts=True,
            limit=1,
            after=after,
            dry_run=dry_run,
        )
        assert report.considered == 1
        assert report.last_trial_id == UUID(int=identifier)
        assert report.graded_agent_error_trial_ids == (
            [UUID(int=identifier)] if identifier % 2 == 0 else []
        )
        assert not report.page_exhausted
        remaining_timeouts = list(
            await session.scalars(
                sa.select(Trial.trial_id)
                .where(Trial.exception_type == "AgentTimeoutError")
                .order_by(Trial.trial_id)
            )
        )
        assert remaining_timeouts == [
            UUID(int=value) for value in (302, 304) if dry_run or value > identifier
        ]
        after = report.last_trial_id


@pytest.mark.parametrize(
    ("authority", "reason", "repairable"),
    [
        ("host_attested", None, True),
        ("batch_attested", None, True),
        ("legacy_unverified", None, True),
        ("invalid", "verifier_isolation_unproven", True),
        ("invalid", "artifact_hmac_mismatch", True),
        ("invalid", "typed_model_calls_changed", True),
        ("invalid", "phase_attestation_missing", True),
        ("absent", "retained_evidence_missing", False),
        ("unexpected", None, True),
        (None, None, True),
    ],
)
async def test_timeout_repair_requires_counted_evidence(
    session, users, authority, reason, repairable
):
    """Any evidence but a cancelled trial's may clear a graded timeout error."""
    trial = _trial(
        412,
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": authority,
            "_ge_evidence_reason": reason,
        },
    )
    trial.exception_type = "AgentTimeoutError"
    trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()
    report = await backfill_attempt_outcomes(session, include_graded_timeouts=True)
    assert report.graded_agent_error_trial_ids == (
        [trial.trial_id] if repairable else []
    )
    assert trial.exception_type == (None if repairable else "AgentTimeoutError")
    assert await _reward_rows(session, trial.trial_id) == [(0.0, "scored", None)]


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("guard", ["inventory", "last_error", "terminal_error"])
async def test_timeout_repair_reconsiders_jobs_after_independent_correction(
    session, users, guard, dry_run
):
    """A repaired trial can promote its job once an independent blocker clears."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 10, 7, tzinfo=UTC)
    submission = JobSubmission(
        job_id=job_id,
        kind="harbor_run",
        status="failed",
        terminal_status="failed",
        submitted_by="dev-admin",
        harbor_job_config={},
        finished_at=finished,
    )
    if guard != "inventory":
        setattr(submission, guard, "independent failure")
    session.add(submission)
    await session.flush()
    job = Job(job_id=job_id, n_total_trials=2 if guard == "inventory" else 1)
    session.add(job)
    await session.flush()
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "host_attested",
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = "AgentTimeoutError"
    session.add(trial)
    await session.flush()
    trial_id = trial.trial_id
    session.add(
        TrialReward(trial_id=trial_id, dimension="reward", value=0.0, status="scored")
    )
    await session.flush()

    first = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )
    assert first.graded_agent_error_trial_ids == [trial_id]
    assert first.repaired_job_ids == []
    assert trial.exception_type is None
    assert submission.status == RunStatus.FAILED
    if guard == "inventory":
        job.n_total_trials = 1
    else:
        setattr(submission, guard, None)
    await session.flush()

    again = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True, dry_run=dry_run
    )
    assert again.graded_agent_error_trial_ids == []
    assert again.repaired_job_ids == [job_id]
    submission = await session.get(JobSubmission, job_id)
    assert submission.status == (RunStatus.FAILED if dry_run else RunStatus.SUCCEEDED)
    assert await _reward_rows(session, trial_id) == [(0.0, "scored", None)]

    final = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )
    assert final.graded_agent_error_trial_ids == []
    assert final.repaired_job_ids == ([job_id] if dry_run else [])
    assert submission.status == RunStatus.SUCCEEDED


async def test_timeout_repair_cannot_use_job_gateway_calls_as_trial_evidence(
    session, users
):
    """A job's positive gateway usage cannot prove a zero-usage trial called a model."""
    trial = _trial(
        0,
        payload_extra={
            "finished_at": FINISHED["finished_at"],
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "host_attested",
            "_ge_gateway_usage": {"requests": 2, "failed_requests": 0},
        },
    )
    trial.exception_type = "AgentTimeoutError"
    trial.finished_at = datetime(2026, 10, 7, tzinfo=UTC)
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()
    report = await backfill_attempt_outcomes(session, include_graded_timeouts=True)
    assert report.graded_agent_error_trial_ids == []
    await session.refresh(trial)
    assert trial.exception_type == "AgentTimeoutError"


async def test_timeout_backfill_locks_submissions_before_concurrent_ingest_trials(
    isolated_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent live ingest and timeout repair acquire submission locks first."""
    from ge_api.db.tables import Job, JobSubmission, User
    from ge_api.services.results import (
        _TrialCandidate,
        _TrialEvidence,
        ingest_job_result,
    )

    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    job_ids = [UUID(int=1), UUID(int=2)]
    trial_ids = [UUID(int=101), UUID(int=102)]
    finished = datetime(2026, 10, 7, tzinfo=UTC)
    payloads = {}
    async with factory() as setup:
        setup.add(User(user_id="dev-admin", role="admin", display_name="Repair race"))
        await setup.flush()
        for job_id, trial_id in zip(reversed(job_ids), trial_ids, strict=True):
            setup.add(
                JobSubmission(
                    job_id=job_id,
                    kind="harbor_run",
                    status="failed",
                    terminal_status="failed",
                    submitted_by="dev-admin",
                    harbor_job_config={},
                    finished_at=finished,
                )
            )
            await setup.flush()
            setup.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
            await setup.flush()
            trial = _trial(
                412,
                trial_id=trial_id,
                payload_extra={
                    "finished_at": finished.isoformat(),
                    "exception_info": {"exception_type": "AgentTimeoutError"},
                    "_ge_evidence_authority": "host_attested",
                },
            )
            trial.job_id = job_id
            trial.finished_at = finished
            trial.exception_type = "AgentTimeoutError"
            setup.add(trial)
            await setup.flush()
            setup.add(
                TrialReward(
                    trial_id=trial_id, dimension="reward", value=0.0, status="scored"
                )
            )
            payloads[trial_id] = {
                **trial.harbor_payload,
                "id": str(trial_id),
                "trial_name": trial.trial_name,
                "task_name": trial.task_name,
                "agent_info": {
                    "name": "goose",
                    "model_info": {"name": "openrouter/x:free", "provider": "openai"},
                },
            }
        await setup.commit()

    ingest_job_locked = asyncio.Event()
    repair_lock_attempted = asyncio.Event()
    ingest_trial_attempted = asyncio.Event()
    repair_locks = []

    def lock_target(statement):
        """Identify the primary locked table, excluding tables in subqueries."""
        if getattr(statement, "_for_update_arg", None) is None:
            return None
        return statement.get_final_froms()[0].name

    async with factory() as ingestion, factory() as repair:
        cached_submissions = list(await repair.scalars(sa.select(JobSubmission)))
        cached_trials = list(
            await repair.scalars(sa.select(Trial).order_by(Trial.trial_id))
        )
        ingest_scalar = ingestion.scalar
        repair_scalars = repair.scalars

        async def synchronize_ingest(statement, *args, **kwargs):
            """Hold ingest's submission lock until repair tries its first lock."""
            target = lock_target(statement)
            if target == "trials":
                ingest_trial_attempted.set()
            value = await ingest_scalar(statement, *args, **kwargs)
            if target == "job_submissions" and not ingest_job_locked.is_set():
                ingest_job_locked.set()
                await asyncio.wait_for(repair_lock_attempted.wait(), timeout=5)
            return value

        async def synchronize_repair(statement, *args, **kwargs):
            """Expose the old inversion without preventing submission-first repair."""
            target = lock_target(statement)
            if target is not None:
                repair_locks.append((target, str(statement)))
            if target == "job_submissions":
                repair_lock_attempted.set()
            value = await repair_scalars(statement, *args, **kwargs)
            if target == "trials" and not repair_lock_attempted.is_set():
                repair_lock_attempted.set()
                await asyncio.wait_for(ingest_trial_attempted.wait(), timeout=5)
            return value

        monkeypatch.setattr(ingestion, "scalar", synchronize_ingest)
        monkeypatch.setattr(repair, "scalars", synchronize_repair)

        async def ingest_and_commit():
            """Replay one real graded timeout through the live ingest transaction."""
            summary = await ingest_job_result(
                ingestion,
                job_ids[1],
                {"n_total_trials": 1, "stats": {"n_errored_trials": 1}},
                submitted_by="dev-admin",
                credential_source=CredentialSource.UNKNOWN,
                resolve_task_by_digest=False,
                _trial_candidates=[
                    _TrialCandidate(
                        result=payloads[trial_ids[0]],
                        evidence=_TrialEvidence(authority="host_attested"),
                    )
                ],
                _record_harbor_job_id=False,
            )
            await ingestion.commit()
            return summary

        async def repair_and_commit():
            """Repair exactly the selected page while the live ingest is active."""
            report = await backfill_attempt_outcomes(
                repair, limit=2, include_graded_timeouts=True
            )
            await repair.commit()
            return report

        ingest_task = asyncio.create_task(ingest_and_commit())
        repair_task = None
        try:
            await asyncio.wait_for(ingest_job_locked.wait(), timeout=5)
            repair_task = asyncio.create_task(repair_and_commit())
            summary, report = await asyncio.wait_for(
                asyncio.gather(ingest_task, repair_task), timeout=15
            )
        finally:
            for task in (ingest_task, repair_task):
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    assert summary.n_trials == 1
    assert report.considered == 2
    assert report.last_trial_id == trial_ids[1]
    assert report.graded_agent_error_trial_ids == [trial_ids[1]]
    assert report.repaired_job_ids == job_ids
    assert [submission.status for submission in cached_submissions] == [
        "succeeded",
        "succeeded",
    ]
    assert cached_trials[0].harbor_payload["id"] == str(trial_ids[0])
    assert [target for target, _ in repair_locks] == ["job_submissions", "trials"]
    assert "ORDER BY job_submissions.job_id" in repair_locks[0][1]
    async with factory() as verify:
        for job_id in job_ids:
            submission = await verify.get(JobSubmission, job_id)
            stats = await verify.get(Job, job_id)
            assert submission.status == "succeeded"
            assert stats.n_errored_trials == 1
        for trial_id in trial_ids:
            persisted = await verify.get(Trial, trial_id)
            assert persisted.exception_type is None
            assert (
                persisted.harbor_payload["exception_info"]["exception_type"]
                == "AgentTimeoutError"
            )
            assert await _reward_rows(verify, trial_id) == [(0.0, "scored", None)]


async def test_timeout_repair_leaves_a_trial_whose_step_failed(session, users):
    """A graded timeout with an earlier failed step is a failed attempt, so the timeout
    repair must not promote its job to succeeded."""
    from ge_api.db.tables import Job, JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    finished = datetime(2026, 10, 14, tzinfo=UTC)
    session.add(
        JobSubmission(
            job_id=job_id,
            kind="harbor_run",
            status="failed",
            terminal_status="failed",
            submitted_by="dev-admin",
            harbor_job_config={},
            finished_at=finished,
        )
    )
    await session.flush()
    session.add(Job(job_id=job_id, n_total_trials=1, n_errored_trials=1))
    await session.flush()
    crashed = {"exception_type": "NonZeroAgentExitCodeError", "exception_message": "x"}
    trial = _trial(
        412,
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
            "step_results": [
                {"step_name": "security", "exception_info": crashed},
                {"step_name": "tests", "exception_info": None},
            ],
        },
    )
    trial.job_id = job_id
    trial.finished_at = finished
    trial.exception_type = "AgentTimeoutError"
    session.add(trial)
    await session.flush()
    session.add(
        TrialReward(
            trial_id=trial.trial_id, dimension="reward", value=0.0, status="scored"
        )
    )
    await session.flush()

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.repaired_job_ids == []
    submission = await session.get(JobSubmission, job_id)
    assert submission.status == RunStatus.FAILED


async def test_the_admin_resolver_hands_the_resolve_the_secret_store_it_was_given(
    monkeypatch,
) -> None:
    """A resolve masks by a run's exact credentials only when it is
    given a secret store, so the resolver must pass the one it was built with."""
    import contextlib
    from types import SimpleNamespace

    from ge_api import cli

    seen: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    async def resolve_trial_artifacts(_session, _principal, _trial_id, **kwargs):
        """Record the keyword arguments the resolver hands the resolve."""
        seen.update(kwargs)

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: "storage")
    monkeypatch.setattr(
        cli, "build_private_evidence_storage", lambda *_args: "original"
    )
    monkeypatch.setattr(cli, "lane_output_storage_for", lambda *_args: "lanes")
    monkeypatch.setattr(cli, "resolve_trial_artifacts", resolve_trial_artifacts)
    store = object()

    await cli._admin_trial_resolver("one-off", secrets=store)(uuid4())

    assert seen["secrets"] is store


async def test_the_verifier_details_command_resolves_with_a_secret_store(
    monkeypatch,
) -> None:
    """Its criteria text is stored and served to users, so the
    command builds its resolver with the secret store and not the shape-only default."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services.verifier_details_backfill import (
        VerifierDetailsBackfillReport,
    )

    store = object()
    built: dict[str, object] = {}
    seen: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    def resolver(_user_id, **kwargs):
        """Record how the command builds its resolver."""
        built.update(kwargs)
        return "resolver"

    async def details(_session, resolve, **_kwargs):
        """Record the resolver the command handed the backfill."""
        seen["resolve"] = resolve
        return VerifierDetailsBackfillReport()

    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: None)
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: store)
    monkeypatch.setattr(cli, "_admin_trial_resolver", resolver)
    monkeypatch.setattr(cli, "backfill_verifier_details", details)
    args = Namespace(limit=None, job_id=None, after=None, dry_run=True)

    assert await cli._run_verifier_details_backfill(args) == 0

    assert built == {"secrets": store}
    assert seen["resolve"] == "resolver"


async def test_the_criteria_pass_never_reuses_the_score_reason_resolver(
    monkeypatch,
) -> None:
    """With score reasons asked for, that shape-only resolver must
    not also read the criteria text it stores; the criteria pass builds its own."""
    import contextlib
    from argparse import Namespace
    from types import SimpleNamespace

    from ge_api import cli
    from ge_api.services.attempt_outcome_backfill import (
        AttemptOutcomeBackfillReport,
    )
    from ge_api.services.verifier_details_backfill import (
        VerifierDetailsBackfillReport,
    )

    store = object()
    seen: dict[str, object] = {}

    @contextlib.asynccontextmanager
    async def session_scope():
        """No database."""
        yield object()

    def resolver(_user_id, *, secrets=None):
        """A resolver that names the store it was built with."""
        return ("resolver", secrets)

    async def backfill(_session, *, resolve, **_kwargs):
        """Record the score-reason resolver; one attempt was rescored."""
        seen["score_reasons"] = resolve
        return AttemptOutcomeBackfillReport(rescored_agent_exit_trial_ids=[uuid4()])

    async def details(_session, resolve, **_kwargs):
        """Record the resolver the criteria pass was handed."""
        seen["criteria"] = resolve
        return VerifierDetailsBackfillReport()

    _no_demotions(monkeypatch)
    monkeypatch.setattr(cli, "session_scope", session_scope)
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(bundle_root=None))
    monkeypatch.setattr(cli, "build_object_storage", lambda _settings: None)
    monkeypatch.setattr(cli, "build_secret_store", lambda _settings: store)
    monkeypatch.setattr(cli, "_admin_trial_resolver", resolver)
    monkeypatch.setattr(cli, "backfill_attempt_outcomes", backfill)
    monkeypatch.setattr(cli, "backfill_verifier_details", details)
    args = Namespace(
        limit=None,
        job_id=None,
        dry_run=False,
        after=None,
        include_score_reasons=True,
        include_graded_timeouts=False,
        include_grader_refusals=False,
        include_soft_refusals=False,
        include_stored_failures=False,
    )

    assert await cli._run_attempt_outcome_backfill(args) == 0

    assert seen["score_reasons"] == ("resolver", None)
    assert seen["criteria"] == ("resolver", store)


async def test_a_timeout_repair_promotes_a_job_whose_error_a_stamped_sibling_explains(
    session, users
):
    """The repair's page holds only unstamped trials, so a sibling an earlier page
    stamped is never read by it; the promotion reads that failure from storage."""
    from ge_api.db.tables import JobSubmission
    from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(
        session, job_id=job_id, n_trials=2, error="first attempt failed"
    )
    finished = datetime(2026, 11, 2, 14, 35, tzinfo=UTC)
    timeout = _trial(
        412,
        trial_id=UUID(int=1),
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": None,
            "verifier": {
                "started_at": "2026-11-02T14:34:57Z",
                "finished_at": "2026-11-02T14:35:06Z",
            },
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
    )
    timeout.job_id = job_id
    timeout.finished_at = finished
    timeout.exception_type = "AgentTimeoutError"
    session.add(timeout)
    await session.flush()
    await _failed_split_agent_trial(
        session,
        job_id=job_id,
        output_tokens=0,
        trial_id=UUID(int=2),
        message="first attempt failed",
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.graded_agent_error_trial_ids == [timeout.trial_id]
    assert report.repaired_job_ids == [job_id]
    assert (await session.get(Trial, timeout.trial_id)).harbor_payload[
        TIMEOUT_ZERO_KEY
    ] is True
    submission = await session.get(JobSubmission, job_id, populate_existing=True)
    assert submission.status == RunStatus.SUCCEEDED


async def test_a_timeout_repair_promotes_a_job_whose_error_is_a_stamped_siblings_code(
    session, users
):
    """A stored failure with no message is written into the job's error columns as its
    code, so the promotion accepts the code as that attempt's own text."""
    from ge_api.db.tables import JobSubmission
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    await _failed_split_agent_job(
        session, job_id=job_id, n_trials=2, error="agent_environment_error"
    )
    finished = datetime(2026, 11, 2, 14, 35, tzinfo=UTC)
    timeout = _trial(
        412,
        trial_id=UUID(int=1),
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": None,
            "verifier": {
                "started_at": "2026-11-02T14:34:57Z",
                "finished_at": "2026-11-02T14:35:06Z",
            },
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
    )
    timeout.job_id = job_id
    timeout.finished_at = finished
    timeout.exception_type = "AgentTimeoutError"
    session.add(timeout)
    await session.flush()
    await _failed_split_agent_trial(
        session, job_id=job_id, output_tokens=0, trial_id=UUID(int=2), message=None
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.repaired_job_ids == [job_id]
    submission = await session.get(JobSubmission, job_id, populate_existing=True)
    assert submission.status == RunStatus.SUCCEEDED


async def test_a_stored_sibling_failure_does_not_explain_an_unrelated_job_error(
    session, users
):
    """A still-failed sibling whose message and code differ from the job's stored error
    columns leaves the job failed with that error intact."""
    # Review finding shown invalid: letting any stored sibling explain the job error
    # promotes this job, so the test fails when the guard is widened that way.
    from ge_api.db.tables import JobSubmission
    from ge_core.harbor.attempt_outcome import TIMEOUT_ZERO_KEY
    from ge_core.ports.runner import RunStatus

    job_id = uuid4()
    runner_error = "runner lost its connection"
    await _failed_split_agent_job(
        session, job_id=job_id, n_trials=2, error=runner_error
    )
    finished = datetime(2026, 11, 2, 14, 35, tzinfo=UTC)
    timeout = _trial(
        412,
        trial_id=UUID(int=1),
        payload_extra={
            "finished_at": finished.isoformat(),
            "exception_info": {"exception_type": "AgentTimeoutError"},
            "verifier_result": None,
            "verifier": {
                "started_at": "2026-11-02T14:34:57Z",
                "finished_at": "2026-11-02T14:35:06Z",
            },
            "_ge_evidence_authority": "invalid",
            "_ge_evidence_reason": "verifier_isolation_unproven",
        },
    )
    timeout.job_id = job_id
    timeout.finished_at = finished
    timeout.exception_type = "AgentTimeoutError"
    session.add(timeout)
    await session.flush()
    await _failed_split_agent_trial(
        session,
        job_id=job_id,
        output_tokens=0,
        trial_id=UUID(int=2),
        message="first attempt failed",
    )

    report = await backfill_attempt_outcomes(
        session, job_id=job_id, include_graded_timeouts=True
    )

    assert report.graded_agent_error_trial_ids == [timeout.trial_id]
    assert (await session.get(Trial, timeout.trial_id)).harbor_payload[
        TIMEOUT_ZERO_KEY
    ] is True
    assert report.repaired_job_ids == []
    submission = await session.get(JobSubmission, job_id, populate_existing=True)
    assert submission.status == RunStatus.FAILED
    assert (submission.last_error, submission.terminal_error) == (
        runner_error,
        runner_error,
    )

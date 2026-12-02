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







"""Lineup identity and observed levels for a workflow under any outer agent."""

from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from test_team_ingest_and_rubrics import (
    _direct_ingest_kwargs,
    _job_seats,
    _MockIngestSession,
    _self_hosted_seat,
    _team_payload,
    _team_setup,
)

from ge_api.services import effective_effort, results
from ge_api.services.evaluation_config import (
    UnrecordedReason,
    evaluate_configuration,
)
from ge_core.harbor.team_evidence import PlannedSeatSpec, parse_team_evidence
from ge_core.models.market import CredentialSource


def _codex() -> dict[str, Any]:
    """The outer agent can also run a task on its own."""
    return {
        "agent_info": {
            "name": "codex",
            "version": "0.12.0",
            "model_info": {"name": "gpt-6.3-astra", "provider": "openai"},
        },
        "config": {
            "agent": {"name": "codex", "model_name": "openai/gpt-6.3-astra"},
            "environment": {"type": "docker"},
        },
    }


def test_custom_lineups_do_not_collide_with_each_other_or_a_solo_run() -> None:
    """One outer model runs on its own and as part of two different teams."""
    digests = set()
    for model in (None, "gpt-6.3-astra", "gpt-6-luna"):
        payload = _codex()
        seats = {"lead": {"cli": "codex", "model": model}} if model else None
        if seats:
            payload["agent_result"] = {"metadata": {"team": {"seats": seats}}}
        result = evaluate_configuration(
            payload, credential_source=CredentialSource.BYO_API_KEY, team_seats=seats
        )
        assert not isinstance(result, UnrecordedReason)
        digests.add(result[1])
    assert len(digests) == 3


def test_existing_hosted_team_and_single_agent_digests_unchanged() -> None:
    """The stored keys of a solo run and two frozen teams at c487c284c."""
    solo = evaluate_configuration(
        _codex(), credential_source=CredentialSource.BYO_API_KEY
    )
    assert not isinstance(solo, UnrecordedReason)
    assert (
        solo[1]
        == "sha256:b1ed719986c9be41ff51cd2e34ed454f3bbe2372efece117ea0bb5299cab4560"
    )
    assert _team_setup(*_job_seats(uuid4()))[1] == (
        "sha256:20ff8fb6e84425b60312a2d8fe92f7a3ea9fa61dec95fdbedca6884dae8b1cda"
    )
    assert _team_setup(_self_hosted_seat())[1] == (
        "sha256:05eba84f63c8eeac412e32efe237dade361f04dea27871a0b618d36db9ef5563"
    )


def test_an_explicit_team_cannot_score_as_solo_when_its_seats_are_unusable() -> None:
    """A step's explicit roster prevents falling through to its outer model."""
    payload = _codex()
    payload["step_results"] = [
        {
            "step_name": "build",
            "agent_result": {"metadata": {"team": {"seats": {"lead": {}}}}},
        }
    ]
    assert (
        evaluate_configuration(payload, credential_source=CredentialSource.BYO_API_KEY)
        is UnrecordedReason.NO_MODEL_INFO
    )


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> _MockIngestSession:
    """Keep the trial and seat writes, skipping unrelated catalog and live calls."""
    for name in ("_intern_agent", "_intern_model", "notify_leaderboard_pages"):
        monkeypatch.setattr(results, name, AsyncMock(return_value=None))
    return _MockIngestSession()


async def _ingest(
    stored: _MockIngestSession,
    seats: dict[str, dict[str, str]],
    *,
    plan: dict[str, PlannedSeatSpec] | None = None,
    source: CredentialSource = CredentialSource.BYO_API_KEY,
    logged: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Ingest one parsed custom team and return the persisted trial."""
    payload = {**_team_payload(seats=seats), **_codex(), "lineup_digest": "forged"}
    parsed = parse_team_evidence(None, payload)
    await results.ingest_trial_result(
        cast(AsyncSession, stored),
        payload,
        job_id=uuid4(),
        _job_roster=plan,
        _evidence=results._TrialEvidence(
            team_members=parsed.members, reasoning_efforts=logged
        ),
        **_direct_ingest_kwargs(credential_source=source),
    )
    return stored.trials[UUID(payload["id"])]


async def test_planned_and_observed_seats_share_a_custom_lineup(
    stored: _MockIngestSession,
) -> None:
    """A new seat counts. A changed observation cannot split a plan."""
    plan = {"lead": PlannedSeatSpec(cli="pi", model="deepseek/deepseek-flash")}
    seats = {
        "lead": {"cli": "pi", "model": "deepseek-flash"},
        "helper": {"cli": "cursor-agent", "model": "xai/grok-4"},
    }
    first = await _ingest(stored, seats, plan=plan)
    doc = first["evaluation_config"]
    assert doc["model_provider"] == "team-harness"
    assert doc["agent_options"]["outer_harness"] == "codex"
    assert doc["agent_options"]["seats"] == {
        "lead": {"cli": "pi", "model": "deepseek/deepseek-flash"},
        "helper": {"cli": "grok-build", "model": "xai/grok-4"},
    }
    assert first["harbor_payload"]["lineup_digest"] == doc["model_name"]
    seats["lead"]["model"] = "deepseek-pro"
    changed = await _ingest(stored, seats, plan=plan)
    assert changed["evaluation_config_digest"] == first["evaluation_config_digest"]
    seats["helper"]["model"] = "cursor/composer-2"
    other = await _ingest(stored, seats, plan=plan)
    assert other["evaluation_config_digest"] != first["evaluation_config_digest"]
    assert (
        other["evaluation_config"]["agent_options"]["seats"]["helper"]["cli"]
        == "cursor-cli"
    )


async def test_unranked_import_keeps_its_observed_lineup(
    stored: _MockIngestSession,
) -> None:
    """Credential provenance controls ranking, independently of the retained lineup."""
    seats = {"lead": {"cli": "claude", "model": "claude-opus-5-5"}}
    imported = await _ingest(stored, seats, source=CredentialSource.UNKNOWN)
    assert imported["evaluation_config_unrecorded"] == "credential_source_unknown"
    assert imported["evaluation_config_digest"] is None
    digest = imported["harbor_payload"].get("lineup_digest")
    assert digest and digest.startswith("sha256:")
    seats["lead"]["cli"] = "claude-code"
    ranked = await _ingest(stored, seats)
    assert ranked["evaluation_config"]["model_name"] == digest


async def test_team_observed_efforts_recorded_in_configuration_observed_efforts(
    stored: _MockIngestSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Count logged and observed levels beside an idle planned seat."""
    written: set[str] = set()

    async def grow(_session: Any, _digest: str, efforts: tuple[str, ...]) -> bool:
        """Collect the levels passed to the digest union."""
        written.update(efforts)
        return True

    monkeypatch.setattr(effective_effort, "record_observed_efforts", grow)
    trial = await _ingest(
        stored,
        {"lead": {"cli": "codex", "model": "gpt-6-luna", "reasoning": "high, low"}},
        plan={
            "lead": PlannedSeatSpec(cli="codex", model="gpt-6-luna", reasoning="xhigh"),
            "idle": PlannedSeatSpec(cli="claude", model="claude-opus-5-5"),
        },
        logged=("medium",),
    )
    assert written == {"high", "low", "medium"}
    assert set(trial["harbor_payload"]["_ge_reasoning_efforts"]) == written


@pytest.mark.parametrize(
    ("retained_only", "stamped"), [(True, False), (False, False), (True, True)]
)
async def test_config_backfill_uses_the_run_members_when_no_job_seats_exist(
    retained_only: bool,
    stamped: bool,
) -> None:
    """Rebuilding a custom team keeps its plan over the observation."""
    from types import SimpleNamespace

    from session_reads_support import Rows
    from test_team_ingest_and_rubrics import FINISHED

    from ge_api.db.tables import Trial
    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    trial_id, job_id = uuid4(), uuid4()
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        agent_name="codex",
        task_name="rex/roll-call",
        trial_name="roll-call__t1",
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload={**_team_payload(trial_id=trial_id), **_codex()},
    )
    source_job = uuid4() if retained_only else None
    if retained_only:
        trial.harbor_payload = _codex()
    if stamped:
        old = evaluate_configuration(
            _codex(),
            credential_source=CredentialSource.OWNER_KEYS,
            team_seats={"lead": {"cli": "pi", "model": "deepseek-flash"}},
        )
        assert isinstance(old, tuple)
        trial.evaluation_config, trial.evaluation_config_digest = old
        judge = trial.evaluation_config["judge"]
        assert isinstance(judge, dict)
        judge.pop("team_public")
    member: dict[str, Any] = {
        "seat_name": "lead",
        "planned_cli": "pi",
        "planned_model": "deepseek-flash",
        "planned_reasoning": None,
        "observed_cli": "pi",
        "observed_model": "deepseek-pro",
        "observed_reasoning": "high",
        "observed_version": None,
    }

    if retained_only:
        source = _team_payload(seats={"lead": {"cli": "pi", "model": "deepseek-flash"}})
        member = {"seat_name": None, "source_payload": {**source, **_codex()}}

    async def read(statement: Any) -> Rows:
        """Serve the retained seat and the original job's execution settings."""
        sql = str(statement)
        if "trial_team_members" in sql:
            if retained_only and not statement.get_final_froms()[0].isouter:
                return Rows([])
            return Rows(
                [
                    SimpleNamespace(
                        trial_id=trial_id,
                        _mapping={**member, "logged": None, "agent_name": "codex"},
                    )
                ]
            )
        if "harbor_job_config" in sql and "job_submissions.environment" in sql:
            return Rows([(job_id, None, source_job, "gcpbatch", FINISHED, {}, False)])
        if source_job and "job_submissions.credential_source" in sql:
            return Rows([(source_job, None, None, CredentialSource.BYO_API_KEY)])
        return Rows([])

    session = AsyncMock()
    session.scalars.side_effect = [[trial], []]
    session.execute.side_effect = read
    session.scalar.return_value = trial_id
    report = await backfill_evaluation_configs(session)
    assert report.projected_trial_ids == [trial_id]
    written = session.scalar.await_args.args[0].compile().params
    assert written["evaluation_config"]["credential_source"] == "byo_api_key"
    assert written["evaluation_config"]["agent_options"].get("seats") == {
        "lead": {"cli": "pi", "model": "deepseek-flash"}
    }


async def test_backfill_revisits_solo_setups_with_retained_team_results() -> None:
    """Before #5056 an outer CLI could record its own setup for a team."""
    from sqlalchemy.dialects import postgresql

    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    session = AsyncMock()
    session.scalars.return_value = []
    await backfill_evaluation_configs(session, dry_run=True)
    selection = session.scalars.await_args_list[0].args[0].whereclause
    sql = str(
        selection.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "harbor_job_config ? 'start_sh'" in sql
    assert "job_team_seats.job_id" in sql
    assert "team_public" in sql
    assert "trials.agent_name" in sql and "'team-harness'" in sql
    assert "'lineup_digest'" in sql
    assert "@.agent_result.metadata.team.seats" in sql
    assert "@.step_results[*].agent_result.metadata.team.seats" in sql


@pytest.mark.parametrize("missing_source", [False, True])
async def test_backfill_marks_a_lost_lineup_private(
    missing_source: bool,
) -> None:
    """A retained lineup digest without its seat plan cannot prove an old solo stamp."""
    from session_reads_support import Rows
    from test_team_ingest_and_rubrics import FINISHED

    from ge_api.db.tables import Trial
    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    prior = evaluate_configuration(
        _codex(), credential_source=CredentialSource.BYO_API_KEY
    )
    assert isinstance(prior, tuple)
    config, digest = prior
    trial = Trial(
        trial_id=uuid4(),
        job_id=uuid4(),
        agent_name="codex",
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload={**_codex(), "lineup_digest": "sha256:" + "c" * 64},
        evaluation_config=config,
        evaluation_config_digest=digest,
    )
    session = AsyncMock()
    session.scalars.side_effect = [[trial], []]

    async def read(statement: Any) -> Rows:
        """A regrade can retain the trial reference but lack the original job."""
        if "job_submissions.environment" in str(statement):
            retry = uuid4() if missing_source else None
            return Rows([(trial.job_id, retry, None, "gcpbatch", FINISHED, {}, False)])
        return Rows([])

    session.execute.side_effect = read
    session.scalar.return_value = trial.trial_id
    report = await backfill_evaluation_configs(session)
    assert report.projected_trial_ids == [trial.trial_id]
    written = session.scalar.await_args.args[0].compile().params
    assert written["evaluation_config_digest"] == digest
    assert written["evaluation_config"]["judge"].get("team_public") is False


async def test_backfill_preserves_historical_setup_after_loss_of_seat_rows() -> None:
    """No retained plan can prove the old score public or change its stored lineup."""
    from session_reads_support import Rows

    from ge_api.db.tables import Trial
    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    job_id = uuid4()
    config, digest = _team_setup(*_job_seats(job_id))
    config["judge"].pop("team_public", None)
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        agent_name="team-harness",
        credential_source=CredentialSource.OWNER_KEYS,
        harbor_payload={"agent_info": {"name": "team-harness", "version": "0.1.0"}},
        evaluation_config=config,
        evaluation_config_digest=digest,
    )
    session = AsyncMock()
    session.scalars.side_effect = [[trial], []]
    session.execute.return_value = Rows([])
    session.scalar.return_value = trial.trial_id
    report = await backfill_evaluation_configs(session)
    assert report.projected_trial_ids == [trial.trial_id]
    written = session.scalar.await_args.args[0].compile().params
    assert written["evaluation_config_digest"] == digest
    assert written["evaluation_config"] == {
        **config,
        "judge": {**config["judge"], "team_public": False},
    }


async def test_package_backfill_skips_an_unchanged_private_record() -> None:
    """A selected package that still lacks proof is not written again."""
    from session_reads_support import Rows

    from ge_api.db.tables import Trial
    from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs

    job_id = uuid4()
    config, digest = _team_setup(*_job_seats(job_id))
    config["agent_options"]["launcher"] = "package"
    config["judge"]["team_public"] = False
    trial = Trial(
        trial_id=uuid4(),
        job_id=job_id,
        agent_name="team-harness",
        credential_source=CredentialSource.OWNER_KEYS,
        harbor_payload={"agent_info": {"name": "team-harness", "version": "0.1.0"}},
        evaluation_config=config,
        evaluation_config_digest=digest,
    )
    session = AsyncMock()
    session.scalars.side_effect = [[trial], []]
    session.execute.return_value = Rows([])
    report = await backfill_evaluation_configs(session)
    assert report.projected == 0
    session.scalar.assert_not_awaited()


def test_observed_fallback_and_drift_detection() -> None:
    """Program aliases and a provider prefix alone are not drift."""
    from ge_api.services.evaluation_config_lineage import seat_drifted

    assert not seat_drifted("claude", None, None, "claude-code", None, "high")
    assert not seat_drifted("agy", None, "high", "antigravity-cli", None, "high")
    assert not seat_drifted(
        "cursor-agent", "xai/grok-4", None, "grok-build", "grok-4", None
    )
    assert not seat_drifted(
        "pi", "deepseek/deepseek-flash", None, "pi", "deepseek-flash", None
    )
    assert seat_drifted("codex", None, None, "pi", None, None)
    assert seat_drifted("pi", "deepseek-flash", None, "pi", "deepseek-pro", None)
    assert seat_drifted("codex", None, "high", "codex", None, "high, low")
    assert not seat_drifted("codex", None, "high, low", "codex", None, "low, high")
    assert not seat_drifted("codex", None, "high, low", "codex", None, "low")
    assert seat_drifted("codex", None, "high, low", "codex", None, "medium")


@pytest.mark.parametrize("missing", [None, "agent_result", "metadata"])
async def test_a_metadata_replay_keeps_the_stored_observations(
    stored: _MockIngestSession,
    missing: str | None,
) -> None:
    """A thinner result keeps both the trial's key and its retained log levels."""
    first = await _ingest(
        stored,
        {"lead": {"cli": "codex", "model": "gpt-6-luna", "reasoning": "high"}},
        logged=("medium",),
    )
    key = first["evaluation_config_digest"]
    replay = _team_payload(trial_id=first["trial_id"], seats={"lead": {"cli": "codex"}})
    if missing == "metadata":
        replay["agent_result"].pop("metadata")
    elif missing:
        replay.pop(missing)
    await results.ingest_trial_result(
        cast(AsyncSession, stored),
        {**replay, **_codex()},
        job_id=first["job_id"],
        **_direct_ingest_kwargs(credential_source=CredentialSource.BYO_API_KEY),
    )
    after = stored.trials[first["trial_id"]]
    assert after["evaluation_config_digest"] == key
    assert after["cost_usd"] is None
    assert after["harbor_payload"]["_ge_reasoning_efforts"] == ["high", "medium"]
    assert stored.team_members[first["trial_id"]][0]["observed_model"] == "gpt-6-luna"


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("has_members", [True, False])
@pytest.mark.parametrize("retry", [True, False])
async def test_grades_take_the_original_runs_seats_and_efforts(
    stored: _MockIngestSession,
    monkeypatch: pytest.MonkeyPatch,
    retry: bool,
    has_members: bool,
    marked: bool,
) -> None:
    """Neither a replacement nor a job-level grade can substitute its own roster."""
    from types import SimpleNamespace

    import sqlalchemy as sa
    from session_reads_support import Rows
    from test_team_ingest_and_rubrics import FINISHED

    from ge_api.db.tables import JobSubmission
    from ge_api.services.evaluation_config_lineage import (
        SourceAgentQuantization,
        team_seat_config_map,
    )
    from ge_core.models.trial import CostMeasurementSource
    from ge_core.ports.gateway_route import GatewayUsage

    if has_members or not marked:
        source = await _ingest(
            stored,
            {"lead": {"cli": "codex", "model": "gpt-6-luna", "reasoning": "high"}},
            logged=("medium",),
        )
        if not has_members:
            # A source stored before the seat rows were available.
            stored.team_members.pop(source["trial_id"])
    else:
        job_id = uuid4()
        stored.job_seats = _job_seats(job_id)
        payload = _team_payload()
        setup = evaluate_configuration(
            payload,
            team_seats=team_seat_config_map(stored.job_seats),
            credential_source=CredentialSource.BYO_API_KEY,
        )
        assert not isinstance(setup, UnrecordedReason)
        source = {
            "trial_id": UUID(payload["id"]),
            "job_id": job_id,
            "harbor_payload": {**payload, "_ge_reasoning_efforts": ["medium"]},
            "evaluation_config_digest": setup[1],
        }
    original_read = stored.execute
    original_scalar = stored.scalar
    lineage = SimpleNamespace(
        retry_of_trial_id=source["trial_id"] if retry else None,
        source_agent_job_id=source["job_id"],
        source_agent_provenance=None,
        team_job=bool(stored.job_seats),
        source_payload=source["harbor_payload"] if retry else None,
        source_job_id=source["job_id"] if retry else None,
    )

    job_cost: dict[str, Any] = {}

    async def read(stmt: Any, params: Any = None) -> Any:
        """Return the run's members and project the grade's job from its trial."""
        sql = str(stmt)
        if isinstance(stmt, sa.Update) and cast(sa.Table, stmt.table).name == "jobs":
            _, bound = stored._compile(stmt)
            job_cost.update(next(v for v in bound.values() if isinstance(v, dict)))
            job_cost["cost_usd"] = bound["cost_usd"]
        if "endpoint_models" in sql:
            return Rows([])
        if sql.startswith("SELECT trials.harbor_payload") and "n_input_tokens" in sql:
            trial = stored.trials[UUID(grade["id"])]
            return Rows(
                [
                    (
                        trial["harbor_payload"].get(results.RETAINED_METRICS_KEY),
                        trial["n_input_tokens"],
                        trial["n_cache_tokens"],
                        trial["n_output_tokens"],
                        trial["cost_usd"],
                        trial["cost_measurement_source"],
                    )
                ]
            )
        if sql.startswith("SELECT jobs.cost_usd") and "judge_cost_usd" not in sql:
            return SimpleNamespace(
                one=lambda: SimpleNamespace(
                    cost_usd=0.25,
                    cost_measurement_source=CostMeasurementSource.HARBOR_CONTEXT,
                )
            )
        if sql.startswith("SELECT evaluation_credentials.credential_id"):
            return SimpleNamespace(
                tuples=lambda: SimpleNamespace(one_or_none=lambda: None)
            )
        if "trial_team_members" in sql and "source_agent_job_id" in sql:
            members = stored.team_members.get(source["trial_id"], [])
            if not members and stmt.get_final_froms()[0].isouter:
                members = [{"seat_name": None}]
            return Rows(
                [
                    SimpleNamespace(
                        trial_id=UUID(grade["id"]),
                        _mapping={
                            **row,
                            "agent_name": source["harbor_payload"]["agent_info"][
                                "name"
                            ],
                            "source_payload": None
                            if has_members
                            else source["harbor_payload"],
                            "logged": source["harbor_payload"]["_ge_reasoning_efforts"],
                        },
                    )
                    for row in members
                ]
            )
        if "source_agent_provenance" in sql:
            return SimpleNamespace(one_or_none=lambda: lineage)
        return await original_read(stmt, params)

    async def scalar(stmt: Any) -> Any:
        """The original agent's billing source."""
        if str(stmt).startswith("SELECT job_submissions.credential_source"):
            return CredentialSource.BYO_API_KEY
        return await original_scalar(stmt)

    monkeypatch.setattr(results, "ask_recheck", lambda *_: None)
    monkeypatch.setattr(stored, "execute", read)
    monkeypatch.setattr(stored, "scalar", scalar)
    monkeypatch.setattr(
        results,
        "source_job_trial_counts",
        AsyncMock(return_value={source["job_id"]: 1}),
    )
    monkeypatch.setattr(
        results, "_regrade_source_failure", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        results,
        "source_agent_quantization",
        AsyncMock(return_value=SourceAgentQuantization(True)),
    )
    grade = {
        **_team_payload(seats={"other": {"cli": "pi", "reasoning": "low"}}),
        **_codex(),
    }
    if not has_members and marked:
        grade = _team_payload()
    evidence = results._TrialEvidence(reasoning_efforts=("low",))
    if not marked:
        grade["agent_result"].pop("metadata")
        stored.job_submission = JobSubmission(
            job_id=uuid4(),
            environment="gcpbatch",
            submitted_at=FINISHED,
            source_agent_job_id=source["job_id"],
            retry_of_trial_id=lineage.retry_of_trial_id,
            harbor_job_config={"agents": [{"name": "codex"}]},
        )
        monkeypatch.setattr(results, "record_trial_serving_providers", AsyncMock())
        monkeypatch.setattr(results, "prelock_trial_identities", AsyncMock())
        await results.ingest_job_result(
            cast(AsyncSession, stored),
            stored.job_submission.job_id,
            {"n_total_trials": 1, "stats": {"cost_usd": 0.25}},
            credential_source=CredentialSource.BYO_API_KEY,
            _trial_candidates=[results._TrialCandidate(grade, evidence)],
            gateway_usage=GatewayUsage(5, 10, 10, 5.0),
        )
    else:
        await results.ingest_trial_result(
            cast(AsyncSession, stored),
            grade,
            job_id=uuid4(),
            _evidence=evidence,
            **_direct_ingest_kwargs(credential_source=CredentialSource.BYO_API_KEY),
        )
    graded = stored.trials[UUID(grade["id"])]
    assert graded["evaluation_config_digest"] == source["evaluation_config_digest"]
    if not marked:
        assert graded["cost_usd"] is None
        summary = graded["harbor_payload"][results.RETAINED_METRICS_KEY]
        assert summary["known_cost_usd"] == 0.25
        assert job_cost.get(results.PARTIAL_TRIAL_COST_KEY) is True
        assert job_cost["cost_usd"] == 0.25
    expected = ["high", "medium"] if has_members or not marked else ["medium"]
    assert graded["harbor_payload"].get("_ge_reasoning_efforts") == expected
    assert UUID(grade["id"]) not in stored.team_members


async def test_a_replay_can_fill_in_a_stored_plan_without_the_task_bundle(
    stored: _MockIngestSession,
) -> None:
    """A partial result can report progress without replacing the last known plan."""
    plan = {
        "lead": PlannedSeatSpec(
            "builder", "codex", "gpt-6-luna", "high", {"rung": "HIGH"}
        ),
        "helper": PlannedSeatSpec("reviewer", "pi", "deepseek-flash"),
    }
    first = await _ingest(stored, {"lead": {}}, plan=plan, logged=("medium",))
    trial_id = first["trial_id"]
    key = first["evaluation_config_digest"]
    assert key and all(
        seat["lifecycle_status"] == "unknown" for seat in stored.team_members[trial_id]
    )
    replay = _team_payload(trial_id=trial_id, seats={"lead": {"exit": 0}})
    await results.ingest_trial_result(
        cast(AsyncSession, stored),
        {**replay, **_codex()},
        job_id=first["job_id"],
        **_direct_ingest_kwargs(credential_source=CredentialSource.BYO_API_KEY),
    )
    trial = stored.trials[trial_id]
    assert trial["evaluation_config_digest"] == key
    assert trial["harbor_payload"]["_ge_reasoning_efforts"] == ["medium"]
    members = {m["seat_name"]: m for m in stored.team_members[trial_id]}
    assert members["helper"]["planned_model"] == "deepseek-flash"
    assert members["lead"]["role"] == "builder"
    assert members["lead"]["labels"] == {"rung": "HIGH"}
    assert members["lead"]["lifecycle_status"] == "completed"

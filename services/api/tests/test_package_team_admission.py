"""Package team scoring uses the same stored lineups as other team launches."""

from copy import deepcopy
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from session_reads_support import Rows
from sqlalchemy.ext.asyncio import AsyncSession
from test_run_group_skill_overlay_visibility import (
    NOW,
    SHARE_USER_ID,
    _group,
    _sample_read,
)
from test_start_sh_judge import JUDGE_LOGIN, LOGIN, _regrade, _start_sh_job
from test_team_ingest_and_rubrics import (
    FINISHED,
    _MockIngestSession,
    _stub_ingest,
    _team_payload,
)

from ge_api.db.tables import JobSubmission, RunGroup, RunGroupSummary, Trial
from ge_api.schemas import RunGroupSeatRead, RunGroupTargetRead
from ge_api.services import results
from ge_api.services import run_group_summaries as summaries
from ge_api.services.evaluation_config import (
    UnrecordedReason,
    evaluate_configuration,
    judge_credential_exposed_to_agent,
)
from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs
from ge_api.services.evaluation_config_lineage import (
    SourceAgentQuantization,
    package_credential_sources,
)
from ge_api.services.run_groups import _package_target_rosters
from ge_core.harbor.team_contract import PLAIN_TEAM_CLASS
from ge_core.harbor.team_evidence import PlannedSeatSpec
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.market import CredentialSource
from ge_core.ports.identity import Principal, Role


def _package_payload() -> dict[str, Any]:
    """Use the agent and container settings retained by the historical team trials."""
    return {
        "agent_info": {"name": "team-harness", "version": "0.1.0"},
        "config": {
            "agent": {
                "name": "fixture.team:TeamAgent",
                "import_path": None,
                "kwargs": {},
            },
            "environment": {
                "type": None,
                "import_path": "fixture.team:TeamEnvironment",
                "delete": False,
                "kwargs": {"keep_containers": True},
            },
            "verifier": {"env": {"ANTHROPIC_API_KEY": ""}, "disable": False},
        },
    }


def _evaluate(payload: dict[str, Any], model: str, **launch: Any) -> Any:
    """Evaluate a planned roster like the ones stored by the two reference trials."""
    return evaluate_configuration(
        payload,
        credential_source=CredentialSource.BYO_OAUTH,
        team_seats={
            "agent1": {"cli": "claude", "model": model},
            "agent4": {"cli": "codex", "model": "gpt-6.1-terra", "reasoning": "high"},
        },
        **launch,
    )


def test_start_sh_teams_with_different_rosters_score_separately() -> None:
    """The reference trials have different seat plans under the same classes."""
    payload = _package_payload()
    haiku = _evaluate(payload, "claude-haiku-5-5", is_package_launcher=True)
    sonnet = _evaluate(payload, "claude-sonnet-5-6", is_package_launcher=True)
    assert not isinstance(haiku, UnrecordedReason)
    assert not isinstance(sonnet, UnrecordedReason)
    assert haiku[0]["agent_options"]["launcher"] == "package"
    assert sonnet[0]["agent_options"]["launcher"] == "package"
    assert haiku[1] != sonnet[1]


def test_package_and_platform_team_score_separately() -> None:
    """A shared roster cannot combine independently launched packages and teams."""
    payload = _package_payload()
    alternative = deepcopy(payload)
    alternative["config"]["agent"] = {"import_path": "another_pkg:TeamAgent"}
    platform = {
        "agent_info": payload["agent_info"],
        "config": {
            "agent": {"name": "team-harness", "import_path": PLAIN_TEAM_CLASS},
            "environment": {"type": "docker"},
        },
    }
    package = _evaluate(payload, "claude-haiku-5-5", is_package_launcher=True)
    other = _evaluate(alternative, "claude-haiku-5-5", is_package_launcher=True)
    ordinary = _evaluate(platform, "claude-haiku-5-5")
    assert all(
        not isinstance(record, UnrecordedReason)
        for record in (package, other, ordinary)
    )
    assert "launcher" not in ordinary[0]["agent_options"]
    assert len({package[1], other[1], ordinary[1]}) == 3


@pytest.mark.parametrize("change", ["delete", "keep_containers"])
def test_package_retention_controls_distinguish_configurations(change: str) -> None:
    """Changing either explicit package lifecycle setting changes the round key."""
    original = _package_payload()
    changed = deepcopy(original)
    env = changed["config"]["environment"]
    if change == "delete":
        env["delete"] = True
    else:
        env["kwargs"]["keep_containers"] = False
    first = _evaluate(original, "claude-haiku-5-5", is_package_launcher=True)
    second = _evaluate(changed, "claude-haiku-5-5", is_package_launcher=True)
    assert not isinstance(first, UnrecordedReason)
    assert not isinstance(second, UnrecordedReason)
    assert first[1] != second[1]


def _mixed_launch(login: UUID, key: UUID) -> dict[str, Any]:
    """A package using an OAuth login with a BYOK seat routed by the platform."""
    return {
        "args": [],
        "env": {"CLAUDE_CODE_OAUTH_TOKEN": {"credential": str(login), "part": "key"}},
        "gateway_seats": {
            "agent1": {
                "credential_id": str(key),
                "binding": {
                    "route": "byok",
                    "harness": "codex",
                    "provider": "openai",
                    "kind": "api_key",
                    "model": "openai/gpt-6.1-terra",
                    "effort": "high",
                },
            }
        },
    }


@pytest.mark.parametrize(
    "judge_binding",
    [
        "none",
        "distinct",
        "shared_raw",
        "direct_proxy",
        "scoped_proxy",
        "proxy_address",
        "plain_judge",
        "empty_judge",
    ],
)
async def test_ingest_recovers_package_funding_and_checks_judge_isolation(
    monkeypatch: pytest.MonkeyPatch, judge_binding: str
) -> None:
    """Recover saved OAuth and keep exposed judge authentication out of comparisons."""
    job_id, trial_id, login, gateway_key, key = (uuid4() for _ in range(5))
    launch = _mixed_launch(login, gateway_key)
    judge_id = uuid4() if judge_binding == "distinct" else key
    kind = (
        CredentialKind.API_PROXY if "proxy" in judge_binding else CredentialKind.API_KEY
    )
    if judge_binding in {"plain_judge", "empty_judge"}:
        launch["env"]["JUDGE_ENV_ANTHROPIC_API_KEY"] = {
            "value": "fixture-value" if judge_binding == "plain_judge" else ""
        }
    elif judge_binding != "none":
        name, part = (
            ("AGENT_PROVIDER_ADDRESS", "address")
            if judge_binding == "proxy_address"
            else ("AGENT_PROVIDER_KEY", "key")
        )
        launch["env"][name] = {"credential": str(key), "part": part}
    job = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        submitted_by="package-owner",
        submitted_at=FINISHED,
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_job_config={"start_sh": launch},
    )
    session = _MockIngestSession(job_submission=job)
    _stub_ingest(monkeypatch, session, CredentialSource.BYO_API_KEY)
    real_read = session.execute

    async def read(statement: Any, params: Any = None) -> Any:
        """Supply the saved OAuth kind in the package binding lookup."""
        sql = str(statement)
        if "JOIN user_credentials" in sql and "job_submissions.submitted_by" in sql:
            return Rows(
                [
                    (job_id, login, CredentialKind.OAUTH_SUBSCRIPTION),
                    (job_id, key, kind),
                ]
            )
        if judge_binding not in {
            "none",
            "plain_judge",
            "empty_judge",
        } and sql.startswith("SELECT evaluation_credentials.role"):
            return Rows(
                [
                    (
                        CredentialRole.JUDGE,
                        judge_id,
                        kind,
                        CredentialProvider.ANTHROPIC,
                        judge_binding == "scoped_proxy",
                    )
                ]
            )
        return await real_read(statement, params)

    monkeypatch.setattr(session, "execute", read)
    payload = {**_team_payload(trial_id=trial_id), **_package_payload()}
    await results.ingest_job_result(
        cast(AsyncSession, session),
        job_id,
        {"id": str(uuid4()), "trial_results": [payload]},
        credential_source=CredentialSource.BYO_API_KEY,
        _roster={
            "agent1": PlannedSeatSpec(cli="codex", model="gpt-6.1-terra"),
            "orchestrator": PlannedSeatSpec(cli="claude", model="claude-haiku-5-5"),
        },
    )
    stored = session.trials[trial_id]
    if judge_binding in {"shared_raw", "direct_proxy", "plain_judge"}:
        assert (
            stored["evaluation_config_unrecorded"]
            == UnrecordedReason.JUDGE_EXPOSED_TO_AGENT.value
        )
    else:
        assert stored["evaluation_config"]["agent_options"]["launcher"] == "package"
        assert stored["evaluation_config"]["credential_source"] == "byo_oauth"


def test_payload_cannot_supply_package_launch_proof() -> None:
    """Names in a retained result cannot make the job a verified package launch."""
    result = _evaluate(_package_payload(), "claude-haiku-5-5")
    assert result is UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED


@pytest.mark.parametrize("flag", ["judge_credential_exposed", "judge_model_exposed"])
def test_package_launch_keeps_judge_isolation(flag: str) -> None:
    """The package exception applies to classes and retention settings only."""
    result = _evaluate(
        _package_payload(), "claude-haiku-5-5", is_package_launcher=True, **{flag: True}
    )
    assert result is UnrecordedReason.JUDGE_EXPOSED_TO_AGENT


def test_package_launch_keeps_verifier_environment_checks() -> None:
    """An arbitrary verifier variable still invalidates a package configuration."""
    payload = _package_payload()
    payload["config"]["verifier"]["env"]["UNREVIEWED"] = "different"
    result = _evaluate(payload, "claude-haiku-5-5", is_package_launcher=True)
    assert result is UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED


@pytest.mark.parametrize(
    "prior_source", [CredentialSource.UNKNOWN, CredentialSource.BYO_API_KEY]
)
async def test_backfill_scores_the_retained_package_roster(
    prior_source: CredentialSource,
) -> None:
    """Recover OAuth even when the launcher handoff saved a different tier."""
    trial_id, job_id, login, key = (uuid4() for _ in range(4))
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        agent_name="team-harness",
        task_name="team/task",
        trial_name="team-task__t1",
        credential_source=prior_source,
        harbor_payload=_package_payload(),
    )
    launch = _mixed_launch(login, key)
    member = _member("agent1", "claude-haiku-5-5", "claude-opus-5-6")

    async def read(statement: Any) -> Rows:
        """Serve the retained seat, original launch and the bound key's kind."""
        sql = str(statement)
        if "trial_team_members" in sql:
            return Rows(
                [
                    SimpleNamespace(
                        trial_id=trial_id, _mapping={**member, "logged": None}
                    )
                ]
            )
        if "user_credentials" in sql and "job_credentials" not in sql:
            return Rows([(job_id, login, CredentialKind.OAUTH_SUBSCRIPTION)])
        if "job_submissions.environment" in sql:
            job = (job_id, None, None, "gcpbatch", FINISHED, {"start_sh": launch})
            return Rows(
                [
                    (*job, prior_source)
                    if "job_submissions.credential_source" in sql
                    else job
                ]
            )
        return Rows([])

    session = AsyncMock()
    session.scalars.side_effect = [[trial], []]
    session.execute.side_effect = read
    session.scalar.return_value = trial_id
    report = await backfill_evaluation_configs(session)
    assert report.projected_trial_ids == [trial_id]
    written = session.scalar.await_args.args[0].compile().params["evaluation_config"]
    assert written["credential_source"] == "byo_oauth"
    assert written["agent_options"]["launcher"] == "package"
    assert written["agent_options"]["seats"] == {
        "agent1": {"cli": "claude", "model": "claude-haiku-5-5"}
    }
    assert all(not item.args[0].is_insert for item in session.execute.await_args_list)


@pytest.fixture(params=["explicit", "shared_raw"])
async def package_regrade(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> tuple[JobSubmission, JobSubmission, UUID]:
    """Queue a supported package regrade using its original judge."""
    source = _start_sh_job()
    login = uuid4()
    env = source.harbor_job_config["start_sh"]["env"]
    env["CLAUDE_CODE_OAUTH_TOKEN"] = {"credential": str(login), "part": "key"}
    if request.param == "shared_raw":
        for name in JUDGE_LOGIN:
            env.pop(name)
        env["AGENT_PROVIDER_KEY"] = {"credential": str(LOGIN), "part": "key"}
        source.sandbox_graded_in_place = False
        source.credential_for.return_value = LOGIN
    regrade = _regrade(monkeypatch, source)
    await regrade.press()
    return (
        JobSubmission(
            job_id=source.job_id,
            environment=source.environment,
            submitted_by="alice",
            submitted_at=FINISHED,
            harbor_job_config=source.harbor_job_config,
            credential_source=CredentialSource.BYO_OAUTH,
        ),
        JobSubmission(submitted_at=FINISHED, **regrade.queued.call_args.kwargs),
        login,
    )


async def test_ingest_regrade_keeps_package_judge_exposure(
    monkeypatch: pytest.MonkeyPatch,
    package_regrade: tuple[JobSubmission, JobSubmission, UUID],
) -> None:
    """Live ingest rejects a package whose original launcher got the judge key."""
    source, grade, login = package_regrade
    trial_id = uuid4()
    payload = {**_team_payload(trial_id=trial_id), **_package_payload()}
    session = _MockIngestSession(job_submission=grade)
    _stub_ingest(monkeypatch, session, CredentialSource.BYO_OAUTH)
    real_read = session.execute

    async def read(statement: Any, params: Any = None) -> Any:
        """Supply the source trial and its agent's saved funding."""
        sql = str(statement)
        if sql.startswith("SELECT job_submissions.retry_of_trial_id"):
            return SimpleNamespace(
                one_or_none=lambda: SimpleNamespace(
                    retry_of_trial_id=grade.retry_of_trial_id,
                    source_agent_job_id=source.job_id,
                    source_agent_provenance=None,
                    source_payload=payload,
                    source_job_id=source.job_id,
                )
            )
        if "JOIN user_credentials" in sql and "job_submissions.submitted_by" in sql:
            return Rows(
                [
                    (source.job_id, login, CredentialKind.OAUTH_SUBSCRIPTION),
                    (source.job_id, LOGIN, CredentialKind.API_KEY),
                ]
            )
        if sql.startswith("SELECT evaluation_credentials.role"):
            return Rows(
                [
                    (
                        CredentialRole.JUDGE,
                        LOGIN,
                        CredentialKind.API_KEY,
                        CredentialProvider.ANTHROPIC,
                        False,
                    )
                ]
            )
        if sql.startswith("SELECT evaluation_credentials.credential_id"):
            return SimpleNamespace(
                tuples=lambda: SimpleNamespace(one_or_none=lambda: None)
            )
        if "LEFT OUTER JOIN endpoint_models" in sql:
            return Rows([])
        if "LEFT OUTER JOIN trial_team_members" in sql:
            member = _member("agent1", "claude-haiku-5-5")
            return Rows(
                [
                    SimpleNamespace(
                        trial_id=trial_id, _mapping={**member, "logged": None}
                    )
                ]
            )
        return await real_read(statement, params)

    monkeypatch.setattr(
        session,
        "get",
        AsyncMock(
            side_effect=lambda model, ident, **_: {
                (JobSubmission, source.job_id): source,
                (JobSubmission, grade.job_id): grade,
            }.get((model, ident))
        ),
    )
    monkeypatch.setattr(session, "execute", read)
    monkeypatch.setattr(
        results, "source_job_trial_counts", AsyncMock(return_value={source.job_id: 1})
    )
    monkeypatch.setattr(
        results, "_regrade_source_failure", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(results, "ask_recheck", lambda *_: None)
    monkeypatch.setattr(
        results,
        "source_agent_quantization",
        AsyncMock(return_value=SourceAgentQuantization(True)),
    )
    await results.ingest_job_result(
        cast(AsyncSession, session),
        grade.job_id,
        {"id": str(uuid4()), "trial_results": [payload]},
        credential_source=CredentialSource.BYO_OAUTH,
        _roster={"agent1": PlannedSeatSpec(cli="claude", model="claude-haiku-5-5")},
    )
    assert session.trials[trial_id]["evaluation_config_unrecorded"] == (
        UnrecordedReason.JUDGE_EXPOSED_TO_AGENT.value
    )


async def test_backfill_regrade_keeps_package_judge_exposure(
    package_regrade: tuple[JobSubmission, JobSubmission, UUID],
) -> None:
    """Historical repair preserves the original package's judge-exposure refusal."""
    source, grade, login = package_regrade
    trial_id = uuid4()
    trial = Trial(
        trial_id=trial_id,
        job_id=grade.job_id,
        agent_name="team-harness",
        task_name="team/task",
        trial_name="team-task__t1",
        credential_source=CredentialSource.BYO_OAUTH,
        harbor_payload=_package_payload(),
    )

    async def read(statement: Any) -> Rows:
        """Serve the grading and original agent rows plus the retained seat."""
        sql = str(statement)
        if "trial_team_members" in sql:
            member = _member("agent1", "claude-haiku-5-5")
            return Rows(
                [
                    SimpleNamespace(
                        trial_id=trial_id, _mapping={**member, "logged": None}
                    )
                ]
            )
        if "job_submissions.environment" in sql:
            return Rows(
                [
                    (
                        grade.job_id,
                        grade.retry_of_trial_id,
                        source.job_id,
                        grade.environment,
                        grade.submitted_at,
                        grade.harbor_job_config,
                    )
                ]
            )
        if "job_submissions.credential_source" in sql:
            return Rows(
                [
                    (
                        source.job_id,
                        None,
                        source.harbor_job_config,
                        source.credential_source,
                    )
                ]
            )
        if "JOIN user_credentials" in sql and "job_submissions.submitted_by" in sql:
            return Rows(
                [
                    (source.job_id, login, CredentialKind.OAUTH_SUBSCRIPTION),
                    (source.job_id, LOGIN, CredentialKind.API_KEY),
                ]
            )
        if sql.startswith("SELECT evaluation_credentials.job_id"):
            return Rows(
                [
                    (
                        grade.job_id,
                        CredentialRole.JUDGE,
                        LOGIN,
                        CredentialKind.API_KEY,
                        CredentialProvider.ANTHROPIC,
                        False,
                    )
                ]
            )
        return Rows([])

    session = AsyncMock()
    session.scalars.side_effect = [[trial], []]
    session.execute.side_effect = read
    session.scalar.return_value = trial_id
    report = await backfill_evaluation_configs(session)
    assert report.projected_trial_ids == []
    written = session.scalar.await_args.args[0].compile().params
    assert written["evaluation_config_unrecorded"] == (
        UnrecordedReason.JUDGE_EXPOSED_TO_AGENT.value
    )


def _member(name: str, planned: str, observed: str | None = None) -> dict[str, Any]:
    """Build the member projection shared by backfill and group reads."""
    return {
        "seat_name": name,
        "role": "reviewer",
        "planned_cli": "claude",
        "planned_model": planned,
        "planned_reasoning": None,
        "observed_cli": "claude-code" if observed else None,
        "observed_model": observed,
        "observed_version": None,
        "observed_reasoning": None,
    }


@pytest.mark.parametrize("second_roster", ["same", "different", "missing", "unusable"])
async def test_package_group_target_uses_only_an_agreed_lineup(
    second_roster: str,
) -> None:
    """Every finished execution needs the same usable lineup."""
    group_id, first, second, other = (uuid4() for _ in range(4))
    member = _member("agent1", "claude-haiku-5-5")
    roster = {
        "same": member,
        "different": _member("agent1", "claude-sonnet-5-6"),
        "missing": None,
        "unusable": {**member, "planned_cli": None},
    }[second_roster]

    async def read(statement: Any) -> Rows:
        """Return selected member rows, including empty trials with an outer join."""
        records = [(0, first, member), (1, other, member)]
        if roster is not None or "LEFT OUTER JOIN trial_team_members" in str(statement):
            records.append((0, second, roster or dict.fromkeys(member)))
        return Rows(
            SimpleNamespace(
                group_id=group_id, target_ordinal=ordinal, trial_id=trial, _mapping=row
            )
            for ordinal, trial, row in records
        )

    session = AsyncMock()
    session.execute.side_effect = read
    rosters = await _package_target_rosters(session, {(group_id, 0), (group_id, 1)})
    assert ((group_id, 0) in rosters) == (second_roster == "same")
    digest, seats = rosters[(group_id, 1)]
    assert digest.startswith("sha256:")
    assert [(seat.seat_name, seat.model, seat.role) for seat in seats] == [
        ("agent1", "claude-haiku-5-5", "reviewer")
    ]


async def test_package_funding_precedence_uses_only_agent_bindings() -> None:
    """A judge, address-only pick or deleted agent login cannot prove agent funding."""
    oauth, api, owner, judge_only, missing = (uuid4() for _ in range(5))
    oauth_key, api_key, judge_key, missing_key = (uuid4() for _ in range(4))
    session = AsyncMock()
    session.execute.return_value = Rows(
        [
            (oauth, oauth_key, CredentialKind.OAUTH_SUBSCRIPTION),
            (oauth, api_key, CredentialKind.API_KEY),
            (api, api_key, CredentialKind.API_PROXY),
            (judge_only, judge_key, CredentialKind.OAUTH_SUBSCRIPTION),
        ]
    )
    sources = await package_credential_sources(
        session,
        {
            oauth: {
                "env": {
                    "AGENT_TOKEN": {"credential": str(oauth_key)},
                    "AGENT_KEY": {"credential": str(api_key)},
                }
            },
            api: {"env": {"PROXY_KEY": {"credential": str(api_key)}}},
            owner: {},
            judge_only: {
                "env": {
                    "JUDGE_ENV_ANTHROPIC_API_KEY": {"credential": str(judge_key)},
                    "PROXY_ADDRESS": {"credential": str(judge_key), "part": "address"},
                    "LITERAL": {"value": "setting"},
                }
            },
            missing: {"env": {"AGENT_TOKEN": {"credential": str(missing_key)}}},
        },
        {oauth: CredentialSource.OWNER_KEYS, owner: CredentialSource.OWNER_KEYS},
    )
    assert sources == {
        oauth: CredentialSource.BYO_OAUTH,
        api: CredentialSource.BYO_API_KEY,
        owner: CredentialSource.OWNER_KEYS,
        judge_only: CredentialSource.UNKNOWN,
        missing: CredentialSource.UNKNOWN,
    }


def test_script_with_a_bound_judge_login_exposes_it_to_its_agents() -> None:
    """A judge token stored in the script's environment bypasses separate grading."""
    assert judge_credential_exposed_to_agent(
        "gcpbatch",
        FINISHED,
        {
            "start_sh": {
                "env": {"JUDGE_ENV_ANTHROPIC_API_KEY": {"credential": str(uuid4())}}
            }
        },
        has_distinct_judge_credential=False,
    )


async def test_stored_package_roster_is_hidden_when_trial_access_is_revoked() -> None:
    """Revoking trial access hides the derived roster and keeps the frozen target."""
    group = _group()
    read = await _sample_read(group)
    seat = RunGroupSeatRead(seat_name="lead", cli="codex", model="gpt-6.1-terra")
    frozen = RunGroupTargetRead(
        harness="team-harness",
        model_name=None,
        lineup_digest="sha256:" + "c" * 64,
        seat_summary=[seat],
    )
    package = frozen.model_copy(update={"lineup_digest": "sha256:" + "d" * 64})
    read.targets = [frozen, package]
    read._trial_lineup_targets = frozenset({1})
    summary, detail = summaries._parts(read)
    assert summary["targets"][0] == frozen.model_dump(mode="json")
    assert summary["targets"][1]["lineup_digest"] is None
    assert summary["targets"][1]["seat_summary"] == []
    stored = RunGroupSummary(summary=summary, detail=detail, shape=summaries.SHAPE)
    restored = summaries._stored_read(group.group_id, stored, NOW)
    assert restored is not None
    assert restored.targets == [frozen, package]

    withheld = summaries._viewer_read(
        cast(RunGroup, group),
        restored,
        principal=Principal(user_id=SHARE_USER_ID, role=Role.CONTRIBUTOR),
        can_read_trials=False,
    )
    assert withheld.targets[0] == frozen
    assert withheld.targets[1].lineup_digest is None
    assert withheld.targets[1].seat_summary == []
    assert summaries._parts(withheld)[0]["targets"][1]["seat_summary"] == []

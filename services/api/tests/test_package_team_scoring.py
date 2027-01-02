"""Scoring evidence for package launches, replacement grades and historical trials."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from selected_reads_support import bound
from session_reads_support import Rows
from sqlalchemy.ext.asyncio import AsyncSession
from test_start_sh_grading import TOLD
from test_team_ingest_and_rubrics import (
    FINISHED,
    _MockIngestSession,
    _stub_ingest,
    _team_payload,
)

from ge_api.db.tables import JobSeatCredential, JobSubmission, JobTeamSeat, Trial
from ge_api.schemas import EvaluationConfigurationRead
from ge_api.services import results
from ge_api.services.evaluation_config import (
    TeamScoring,
    UnrecordedReason,
    evaluate_configuration,
)
from ge_api.services.evaluation_config_backfill import backfill_evaluation_configs
from ge_api.services.evaluation_config_lineage import SourceAgentQuantization
from ge_core.harbor.team_evidence import PlannedSeatSpec
from ge_core.models.credential import CredentialKind, CredentialProvider, CredentialRole
from ge_core.models.market import CredentialSource


def _payload(trial_id: UUID, model: str) -> dict[str, Any]:
    """Harbor records the package class as the name on a CLI launch."""
    payload = _team_payload(
        trial_id=trial_id, seats={"lead": {"cli": "claude", "model": model}}
    )
    payload["config"].update(
        agent={"name": "fixture.team:TeamAgent", "import_path": None, "kwargs": {}},
        environment={
            "type": None,
            "import_path": "fixture.team:TeamEnvironment",
            "delete": False,
            "kwargs": {"keep_containers": True},
        },
        verifier={"env": {"ANTHROPIC_API_KEY": ""}},
    )
    return payload


async def _project(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    case: str,
    *,
    model: str = "claude-haiku-5-5",
) -> dict[str, Any]:
    """Exercise the real scoring writes with a retained package job and one seat."""
    job_id, trial_id, agent_key, judge, replacement = (uuid4() for _ in range(5))
    regrade = case.startswith("regrade")
    parent_only = case.startswith("regrade-platform-parent")
    source_id = uuid4() if regrade else job_id
    payload = _payload(trial_id, model)
    if case == "regrade-source-docker":
        payload["config"]["environment"] = {
            "type": "docker",
            "import_path": "ge_core.harbor.source_environment:SourceDockerEnvironment",
            "kwargs": {
                "enable_ssh": False,
                "requested_docker_stream": False,
                "auto_mounting": True,
                "source_build_state": f"/var/lib/ge/.image-builds/{job_id}",
                "source_build_images": {"base": "registry.example/base@sha256:abc"},
                "source_build_registry_hosts": ["registry.example"],
                "source_build_gcp_registry_host": None,
                "source_build_registry_token_path": "/var/lib/ge/token",
            },
        }
        payload.pop("agent_result")
    kind = (
        CredentialKind.API_PROXY
        if case.endswith(("proxy", "-shared")) or case == "address"
        else CredentialKind.API_KEY
    )
    provider = CredentialProvider.ANTHROPIC
    env = {"AGENT_TOKEN": {"credential": str(agent_key), "part": "key"}}
    launcher_proxy = uuid4()
    if case.endswith(("distinct-key", "distinct-address", "missing-key")):
        env["AGENT_PROXY"] = {"credential": str(launcher_proxy)}
        if case.endswith("distinct-address"):
            env["AGENT_PROXY"]["part"] = "address"
        elif not regrade:
            env["AGENT_PROXY"]["part"] = "key"
    if case in ("regrade-original", "regrade-proxy", "proxy", "address"):
        env["LANE_PROXY_KEY"] = {
            "credential": str(judge),
            "part": "address" if case == "address" else "key",
        }
    if case == "regrade-new":
        env["OTHER_KEY"] = {"credential": str(replacement)}
    if case in ("literal", "empty", "regrade-literal"):
        env["JUDGE_ENV_SETTING"] = {"value": "" if case == "empty" else "setting"}
    if case in ("judge-address", "regrade-judge-address"):
        env["JUDGE_ENV_URL"] = {"credential": str(uuid4()), "part": "address"}
    if case in ("unfunded", "regrade-source-docker"):
        env = {}
    launch: dict[str, Any] = {"start_sh": {"args": [], "env": env}}
    in_place = "in-place" in case
    if in_place:
        launch["start_sh"]["literal_args"] = True
    if "gateway" in case:
        provider = CredentialProvider.OPENROUTER
        seat_key = {
            "gateway-clean": agent_key,
            "gateway-task-token": agent_key,
            "gateway-mismatch": agent_key,
            "gateway-in-place": agent_key,
            "gateway-raw": uuid4(),
            "gateway-judge-env": agent_key,
            "gateway-plain": agent_key,
            "gateway-empty": agent_key,
            "gateway-selectors": agent_key,
            "gateway-invalid-selector": agent_key,
            "gateway-missing-route": agent_key,
            "gateway-wrong-route-model": agent_key,
            "gateway-wrong-route-key": agent_key,
            "regrade-gateway-clean": agent_key,
            "gateway-extra-judge": agent_key,
            "regrade-gateway-extra-judge": agent_key,
            "gateway-empty-judge-env": agent_key,
            "gateway-command-prefix": agent_key,
            "gateway-unsaved-prefix": agent_key,
            "gateway-wrong-prefix": agent_key,
            "regrade-gateway-plain": agent_key,
            "regrade-gateway-in-place-source": agent_key,
            "gateway": judge,
            "regrade-gateway-original": judge,
            "regrade-gateway-new": replacement,
        }[case]
        launch["start_sh"] = {
            "args": [],
            "env": env if case == "gateway-raw" else {},
            "literal_args": in_place,
            "gateway_seats": {
                "lead": {
                    "credential_id": str(seat_key),
                    "binding": {
                        "provider": provider.value,
                        "kind": kind.value,
                        "route": "byok",
                        "protocol": "messages",
                        "harness": "claude-code",
                        "version": "2.1.0",
                        "model": {
                            "gateway-mismatch": "other",
                            "gateway-command-prefix": f"maker/{model}",
                            "gateway-unsaved-prefix": f"maker/{model}",
                            "gateway-wrong-prefix": f"maker/{model}",
                        }.get(case, model),
                        "effort": None,
                    },
                }
            },
        }
    if case in ("gateway-command-prefix", "gateway-wrong-prefix"):
        launch["start_sh"]["gateway_seats"]["lead"]["command_prefix"] = (
            "maker/" if case == "gateway-command-prefix" else "other/"
        )
    if case == "gateway-task-token":
        launch["start_sh"]["env"]["HF_TOKEN"] = {"credential": str(launcher_proxy)}
    if case == "gateway-judge-env":
        launch["start_sh"]["env"]["JUDGE_ENV_SETTING"] = {"value": "setting"}
    if case == "gateway-empty-judge-env":
        launch["start_sh"]["env"]["JUDGE_ENV_SETTING"] = {"value": ""}
    if case in ("gateway-selectors", "gateway-invalid-selector", "gateway-plain"):
        launch["start_sh"]["env"].update(TOLD)
        provider = CredentialProvider.ANTHROPIC
    if case == "gateway-invalid-selector":
        launch["start_sh"]["env"]["REWARDKIT_MODEL"] = {"value": "fixture"}
    if case in ("gateway-plain", "gateway-empty", "regrade-gateway-plain"):
        launch["start_sh"]["env"]["MODEL_KEY"] = {
            "value": "" if case == "gateway-empty" else "fixture"
        }
    frozen = []
    if "platform" in case:
        payload = _team_payload(
            trial_id=trial_id, seats={"lead": {"cli": "claude", "model": model}}
        )
        launch = {}
        grant = JobSeatCredential(
            job_id=source_id,
            seat_name="lead",
            credential_id=(
                replacement
                if case.endswith("-replacement-shared")
                else judge
                if case.endswith("-shared")
                else agent_key
            ),
            binding={
                "provider": "anthropic",
                "kind": "api_proxy",
                "route": "proxy",
                "protocol": "messages",
                "harness": "claude-code",
                "version": "2.1.0",
                "model": model,
                "effort": None,
            },
        )
        frozen.append(
            JobTeamSeat(
                job_id=source_id,
                seat_name="lead",
                role="worker",
                cli="claude",
                model=model,
                options={},
                is_scripted=False,
                is_override=False,
                grant=None if case == "platform-missing" else grant,
            )
        )
    solo = case.startswith("solo-")
    if solo:
        payload = _team_payload(trial_id=trial_id)
        payload.pop("agent_result")
        payload.update(
            agent_info={
                "name": "codex",
                "version": "0.40.0",
                "model_info": {"provider": "openai", "name": "gpt-5.4"},
            },
            config={
                "agent": {"name": "codex", "model_name": "openai/gpt-5.4", "kwargs": {}}
            },
        )
        if case == "solo-harbor-in-place":
            launch = {}
    current = {"source_jobs": [str(source_id)]} if regrade else launch
    orchestration = "external" if case == "external" else "temporal"
    job = JobSubmission(
        job_id=job_id,
        environment="gcpbatch",
        orchestration=orchestration,
        submitted_at=FINISHED,
        harbor_job_config=current,
        sandbox_graded_in_place=in_place and not regrade,
        retry_of_trial_id=uuid4() if regrade else None,
        source_agent_job_id=source_id if regrade and not parent_only else None,
    )
    judges = {} if in_place else {source_id: judge}
    if regrade:
        judges[job_id] = replacement
    credentials = [
        (key, CredentialRole.JUDGE, value, kind, provider)
        for key, value in judges.items()
    ]
    trial = Trial(
        trial_id=trial_id,
        job_id=job_id,
        agent_name=payload["agent_info"]["name"],
        task_name=payload["task_name"],
        trial_name=payload["trial_name"],
        credential_source=CredentialSource.BYO_API_KEY,
        harbor_payload=payload,
    )
    if case == "solo-package-historical":
        old = evaluate_configuration(
            payload, credential_source=CredentialSource.BYO_API_KEY
        )
        assert isinstance(old, tuple)
        trial.evaluation_config, trial.evaluation_config_digest = old
    stored = _MockIngestSession(job_submission=job, job_seats=frozen)
    _stub_ingest(monkeypatch, stored, None)
    fallback = stored.execute
    read_scalar = stored.scalar

    async def scalar(stmt: Any) -> Any:
        """Return the old agent job tier, which differs from its saved launch."""
        if str(stmt).startswith("SELECT job_submissions.credential_source"):
            return CredentialSource.BYO_API_KEY
        return await read_scalar(stmt)

    async def read(stmt: Any, params: Any = None) -> Any:
        """Serve one job's rows and both judge bindings for a replacement."""
        sql = str(stmt)
        if "plugin_run_gateway_routes" in sql:
            grant = launch.get("start_sh", {}).get("gateway_seats", {}).get("lead")
            if grant is None or case == "gateway-missing-route":
                return Rows([])
            return Rows(
                [
                    (
                        source_id,
                        "seat/lead",
                        uuid4()
                        if case == "gateway-wrong-route-key"
                        else UUID(grant["credential_id"]),
                        "wrong"
                        if case == "gateway-wrong-route-model"
                        else grant["binding"]["model"],
                    )
                ]
            )
        if "job_submissions.orchestration" in sql and "evaluation_credentials" in sql:
            rows = [
                (
                    key,
                    orchestration,
                    launch if key == source_id else current,
                    judges.get(key),
                    in_place and key == source_id,
                )
                for key in {source_id, job_id}
            ]
            if case.endswith("extra-judge"):
                rows.append((source_id, orchestration, launch, agent_key, in_place))
            return Rows(rows)
        if sql.startswith("SELECT evaluation_credentials.credential_id"):
            return SimpleNamespace(
                tuples=lambda: SimpleNamespace(one_or_none=lambda: None)
            )
        if "evaluation_credentials" in sql:
            if path == "backfill":
                return Rows(credentials)
            return Rows([row[1:] for row in credentials if row[0] == job_id])
        if "user_credentials.kind" in sql:
            logins = [
                (
                    source_id,
                    agent_key,
                    CredentialKind.API_KEY
                    if case == "api"
                    else CredentialKind.OAUTH_SUBSCRIPTION,
                    CredentialProvider.ANTHROPIC,
                ),
                (source_id, judge, kind, provider),
                (source_id, replacement, kind, provider),
            ]
            if case == "gateway-task-token":
                logins.append(
                    (
                        source_id,
                        launcher_proxy,
                        CredentialKind.API_KEY,
                        CredentialProvider.HUGGINGFACE,
                    )
                )
            if case.endswith(("distinct-key", "distinct-address")):
                logins.append(
                    (source_id, launcher_proxy, CredentialKind.API_PROXY, provider)
                )
            [requested] = bound(stmt)
            return Rows(row for row in logins if row[:2] in requested)
        if solo and "source_agent_provenance" in sql:
            return SimpleNamespace(
                one_or_none=lambda: SimpleNamespace(
                    retry_of_trial_id=None,
                    source_agent_job_id=None,
                    source_agent_provenance=None,
                    source_payload=None,
                    source_job_id=None,
                    team_job=bool(launch or frozen),
                )
            )
        if "job_submissions.environment" in sql and "harbor_job_config" in sql:
            if path == "backfill":
                agent_job = job.source_agent_job_id
                if case.startswith("regrade-platform"):
                    query = " ".join(sql.split())
                    assert (
                        "coalesce(job_submissions.source_agent_job_id, "
                        "(SELECT trials.job_id FROM trials WHERE "
                        "trials.trial_id = job_submissions.retry_of_trial_id AND "
                        "trials.job_id != job_submissions.job_id))"
                    ) in query
                    if parent_only and not case.endswith(("-missing", "-self")):
                        agent_job = source_id
                return Rows(
                    [
                        (
                            job_id,
                            job.retry_of_trial_id,
                            agent_job,
                            job.environment,
                            FINISHED,
                            current,
                            *(
                                (bool(launch or frozen),)
                                if "team_job" in stmt.selected_columns
                                else ()
                            ),
                        )
                    ]
                )
            return SimpleNamespace(one_or_none=lambda: job)
        if "source_agent_provenance" in sql and regrade:
            lineage = SimpleNamespace(
                retry_of_trial_id=job.retry_of_trial_id,
                source_agent_job_id=job.source_agent_job_id,
                source_agent_provenance=None,
                source_payload={**payload, "id": str(job.retry_of_trial_id)}
                if parent_only
                else _payload(cast(UUID, job.retry_of_trial_id), model),
                source_job_id=source_id,
                team_job=bool(launch or frozen),
            )
            return SimpleNamespace(one_or_none=lambda: lineage)
        if "endpoint_models" in sql:
            return Rows([])
        if "trial_team_members" in sql and "source_agent_job_id" in sql:
            if solo:
                return Rows([])
            return Rows(
                [
                    SimpleNamespace(
                        trial_id=trial_id,
                        _mapping={
                            "logged": None,
                            "seat_name": "lead",
                            "planned_cli": "claude",
                            "planned_model": model,
                            "planned_reasoning": None,
                            "observed_cli": "claude-code",
                            "observed_model": model,
                            "observed_reasoning": None,
                            "observed_version": None,
                            "agent_name": trial.agent_name,
                            "source_payload": None,
                        },
                    )
                ]
            )
        if path != "backfill":
            return await fallback(stmt, params)
        if "job_submissions.credential_source" in sql:
            return Rows([(source_id, None, None, CredentialSource.BYO_API_KEY)])
        return Rows([])

    if path == "backfill":
        session = AsyncMock()
        session.scalars.side_effect = [[trial], frozen]
        session.execute.side_effect = read
        session.scalar.return_value = trial_id
        await backfill_evaluation_configs(session)
        return dict(session.scalar.await_args.args[0].compile().params)

    if regrade:
        monkeypatch.setattr(results, "ask_recheck", lambda *_: None)
        monkeypatch.setattr(
            results, "source_job_trial_counts", AsyncMock(return_value={source_id: 1})
        )
        monkeypatch.setattr(
            results, "_regrade_source_failure", AsyncMock(return_value=None)
        )
        monkeypatch.setattr(
            results,
            "source_agent_quantization",
            AsyncMock(return_value=SourceAgentQuantization(True)),
        )
    monkeypatch.setattr(stored, "scalar", scalar)
    monkeypatch.setattr(stored, "execute", read)
    roster = {} if solo else {"lead": PlannedSeatSpec(cli="claude", model=model)}
    db = cast(AsyncSession, stored)
    if path == "direct":
        await results.ingest_trial_result(
            db,
            payload,
            job_id=job_id,
            _job_roster=roster,
            credential_source=CredentialSource.BYO_API_KEY,
        )
    else:
        await results.ingest_job_result(
            db,
            job_id,
            {"id": str(uuid4()), "trial_results": [payload]},
            _roster=roster,
            credential_source=CredentialSource.BYO_API_KEY,
        )
    return stored.trials[trial_id]


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
@pytest.mark.parametrize(
    "case",
    [
        "regrade-original",
        "regrade-new",
        "regrade-literal",
        "regrade-proxy",
        "regrade-judge-address",
        "proxy",
        "address",
        "literal",
        "judge-address",
        "in-place",
        "regrade-in-place-source",
        "clean",
        "api",
        "unfunded",
        "distinct-key",
        "distinct-address",
        "missing-key",
        "regrade-distinct-key",
        "regrade-distinct-address",
        "regrade-missing-key",
    ],
)
async def test_unrestricted_launch_keeps_private_team_score(
    monkeypatch: pytest.MonkeyPatch, path: str, case: str
) -> None:
    """Neither an unrestricted login nor a shared judge removes the private setup."""
    row = await _project(monkeypatch, path, case)
    assert row.get("evaluation_config_digest")
    assert row.get("evaluation_config_unrecorded") is None
    config = row["evaluation_config"]
    assert config["agent_options"]["launcher"] == "package"
    assert config["judge"].get("team_public") is False
    if case in ("unfunded", "missing-key", "regrade-missing-key"):
        assert config["credential_source"] == "unknown"
    if case in ("clean", "distinct-address", "regrade-distinct-address"):
        assert config["credential_source"] == "byo_oauth"


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
async def test_gateway_locked_package_is_public_when_separately_graded(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A package with only model-locked seats can earn public admission."""
    row = await _project(
        monkeypatch, path, "gateway-clean", model="anthropic/claude-haiku-5-5"
    )
    assert row["evaluation_config"]["judge"]["team_public"] is True


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
@pytest.mark.parametrize(
    ("case", "public"),
    [
        ("gateway-clean", True),
        ("gateway-task-token", False),
        ("gateway", False),
        ("regrade-gateway-original", False),
        ("regrade-gateway-new", False),
        ("gateway-mismatch", False),
        ("gateway-in-place", False),
        ("regrade-gateway-in-place-source", True),
        ("gateway-raw", False),
        ("gateway-judge-env", False),
        ("gateway-plain", False),
        ("gateway-empty", True),
        ("gateway-selectors", True),
        ("gateway-invalid-selector", False),
        ("regrade-gateway-plain", False),
        ("gateway-missing-route", False),
        ("gateway-wrong-route-model", False),
        ("gateway-wrong-route-key", False),
        ("regrade-gateway-clean", True),
        ("gateway-extra-judge", False),
        ("regrade-gateway-extra-judge", False),
        ("gateway-empty-judge-env", True),
        ("gateway-command-prefix", True),
        ("gateway-unsaved-prefix", False),
        ("gateway-wrong-prefix", False),
        ("platform-proxy", True),
        ("platform-shared", False),
        ("platform-missing", False),
    ],
)
async def test_public_team_requires_exact_grants_and_independent_grade(
    monkeypatch: pytest.MonkeyPatch, path: str, case: str, public: bool
) -> None:
    """Public grades require isolated, model-locked seats."""
    model = (
        "claude-haiku-5-5"
        if case.startswith("platform")
        else "anthropic/claude-haiku-5-5"
    )
    row = await _project(monkeypatch, path, case, model=model)
    digest = row.get("evaluation_config_digest")
    assert digest and row.get("evaluation_config_unrecorded") is None
    config = row["evaluation_config"]
    assert config["judge"].get("team_public") is public
    if case == "gateway-clean":
        assert config["credential_source"] == "byo_api_key"
        native = await _project(monkeypatch, path, "clean", model=model)
        assert digest == native["evaluation_config_digest"]
    view = EvaluationConfigurationRead.model_validate({"digest": digest, **config})
    assert "team_public" not in view.model_dump()["judge"]


@pytest.mark.parametrize(
    ("source", "public"),
    [
        ("explicit", True),
        ("parent", True),
        ("parent-shared", False),
        ("parent-replacement-shared", False),
        ("parent-missing", None),
        ("parent-self", None),
    ],
)
async def test_backfill_checks_the_hosted_retry_source(
    monkeypatch: pytest.MonkeyPatch, source: str, public: bool | None
) -> None:
    """Check the source job and both judges against the original seat grants."""
    row = await _project(monkeypatch, "backfill", f"regrade-platform-{source}")
    if public is None:
        assert (
            row["evaluation_config_unrecorded"]
            == UnrecordedReason.REGRADE_SOURCE_UNPROVEN.value
        )
        assert not row.get("evaluation_config_digest")
    else:
        assert row["evaluation_config_digest"]
        assert row["evaluation_config"]["judge"]["team_public"] is public


@pytest.mark.parametrize("path", ["job", "direct"])
@pytest.mark.parametrize("shared", [False, True])
async def test_retry_without_explicit_agent_checks_parent_judge(
    monkeypatch: pytest.MonkeyPatch, path: str, shared: bool
) -> None:
    """A retry of a hosted trial must check the judge on the original agent job."""
    case = "regrade-platform-parent" + ("-shared" if shared else "")
    row = await _project(monkeypatch, path, case)
    assert row["evaluation_config"]["judge"]["team_public"] is (not shared)


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
async def test_source_build_replacement_uses_original_roster(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The replacement has no seat metadata and the original has no saved key."""
    row = await _project(monkeypatch, path, "regrade-source-docker")
    assert row.get("evaluation_config_digest")
    config = row["evaluation_config"]
    assert config["judge"]["team_public"] is False
    assert config["environment"] == {"type": "docker", "source_build": True}
    assert config["agent_options"]["seats"]["lead"]["model"] == "claude-haiku-5-5"


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
async def test_funded_package_projects_distinct_setups(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Distinct planned models survive the same package and retention settings."""
    first = await _project(monkeypatch, path, "empty")
    other = await _project(monkeypatch, path, "clean", model="claude-sonnet-5-6")
    assert first.get("evaluation_config_digest") and other.get(
        "evaluation_config_digest"
    )
    assert first["evaluation_config_digest"] != other["evaluation_config_digest"]
    config = first["evaluation_config"]
    assert config["credential_source"] == "byo_oauth"
    assert config["agent_options"]["launcher"] == "package"
    assert config["agent_options"]["package_class"] == "fixture.team:TeamAgent"
    assert config["environment"]["package_class"] == "fixture.team:TeamEnvironment"
    assert config["environment"]["delete"] is False
    assert config["environment"]["keep_containers"] is True


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
async def test_import_cannot_prove_package(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """An imported config cannot prove that the platform launched the package."""
    row = await _project(monkeypatch, path, "external")
    assert row.get("evaluation_config_unrecorded") == "agent_option_not_accepted"
    assert row.get("evaluation_config_digest") is None


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
async def test_clean_replacement_keeps_package_identity(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A new grade under the same judge settings keeps the original funded plan."""
    original = await _project(monkeypatch, "job", "clean")
    grade = await _project(monkeypatch, path, "regrade-clean")
    assert grade.get("evaluation_config_digest")
    assert grade["evaluation_config_digest"] == original["evaluation_config_digest"]
    assert grade["evaluation_config"]["credential_source"] == "byo_oauth"


def _evaluate(
    payload: dict[str, Any], *, package: bool = True
) -> tuple[dict[str, object], str] | UnrecordedReason:
    """Score a fixed roster while varying only the launch settings."""
    return evaluate_configuration(
        payload,
        credential_source=CredentialSource.BYO_OAUTH,
        team_seats={"lead": {"cli": "claude", "model": "claude-haiku-5-5"}},
        team_scoring=TeamScoring(CredentialSource.BYO_OAUTH, {}, {})
        if package
        else None,
    )


@pytest.mark.parametrize(
    ("section", "overrides"),
    [
        ("agent", {"name": "invalid"}),
        ("agent", {"import_path": "another:TeamAgent"}),
        ("agent", {"kwargs": {"temperature": 0.5}}),
        ("agent", {"model_name": "claude-opus-5-5"}),
        ("environment", {"import_path": "invalid"}),
        ("environment", {"kwargs": {"extra": True}}),
        ("environment", {"kwargs": {"keep_containers": "false"}}),
        ("environment", {"delete": 0}),
        ("environment", {"override_cpus": 4}),
        ("verifier", {"disable": True}),
    ],
)
def test_package_retention_does_not_relax_other_controls(
    section: str, overrides: dict[str, Any]
) -> None:
    """Custom classes still require safe agent, environment and verifier options."""
    payload = _payload(uuid4(), "claude-haiku-5-5")
    payload["config"][section].update(overrides)
    assert _evaluate(payload) is UnrecordedReason.AGENT_OPTION_NOT_ACCEPTED


def test_class_and_retention_belong_to_package_identity() -> None:
    """Changing the launcher, either class or either retention flag separates setups."""
    payload = _payload(uuid4(), "claude-haiku-5-5")
    config = payload["config"]
    agent = config["agent"]
    environment = config["environment"]
    first = _evaluate(payload)
    assert isinstance(first, tuple)
    agent.update(name=None, import_path="fixture.team:TeamAgent")
    assert _evaluate(payload) == first
    digests = {first[1]}
    for target, key, value in [
        (agent, "import_path", "team_harness.harbor:TeamAgent"),
        (environment, "import_path", "team_harness.harbor:TeamEnvironment"),
        (environment, "delete", True),
        (environment, "kwargs", {}),
    ]:
        target[key] = value
        result = _evaluate(payload)
        assert isinstance(result, tuple)
        assert result[1] not in digests
        digests.add(result[1])
    hosted = _evaluate(payload, package=False)
    assert isinstance(hosted, tuple)
    assert hosted[1] not in digests


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
@pytest.mark.parametrize(
    "case", ["solo-package-in-place", "solo-package", "solo-harbor-in-place"]
)
async def test_solo_result_cannot_override_package_launch(
    monkeypatch: pytest.MonkeyPatch, path: str, case: str
) -> None:
    """A launcher cannot earn a solo digest by omitting the team from its result."""
    row = await _project(monkeypatch, path, case)
    if case == "solo-harbor-in-place":
        assert row["evaluation_config_digest"]
        assert row["evaluation_config"]["harness"] == "codex"
    else:
        assert not row.get("evaluation_config_digest")
        assert (
            row["evaluation_config_unrecorded"] == UnrecordedReason.NO_MODEL_INFO.value
        )


@pytest.mark.parametrize("path", ["job", "direct", "backfill"])
async def test_solo_result_keeps_frozen_seats(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A frozen team cannot swap in the outer CLI's solo setup."""
    row = await _project(monkeypatch, path, "solo-platform-in-place")
    config = row["evaluation_config"]
    assert "seats" in config["agent_options"]
    assert config["agent_options"]["seats"]["lead"]["cli"] == "claude"
    assert config["judge"]["team_public"] is False


async def test_backfill_rejects_historical_solo_package_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old solo stamp cannot establish public proof for a package."""
    row = await _project(monkeypatch, "backfill", "solo-package-historical")
    assert row["evaluation_config"]["judge"].get("team_public") is False


async def test_round_completion_counts_one_judge_across_team_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed admission must not displace the round's most-used replay judge."""
    from ge_api.services import round_completion
    from ge_api.services.dataset_leaderboard import progress_configuration

    result = await _project(monkeypatch, "job", "platform-proxy")
    document = result["evaluation_config"]
    judge = document["judge"]
    other = {**judge, "model": "other-judge"}
    shared = await _project(monkeypatch, "job", "platform-shared")
    assert shared["evaluation_config_digest"] == result["evaluation_config_digest"]
    private = shared["evaluation_config"]["judge"]
    assert private["team_public"] is False
    entries = [other, other, private, judge, private]
    rows = Rows(
        [
            (
                {**document, "judge": entry},
                result["evaluation_config_digest"],
                CredentialSource.BYO_API_KEY,
                FINISHED,
                "owner",
                "Owner",
            )
            for entry in entries
        ]
    )
    session = AsyncMock()
    session.execute.return_value = rows
    stats = await round_completion._round_trials(session, [uuid4() for _ in rows])
    progress = progress_configuration(
        stats.document, stats.digest, stats.judges, stats.credential_sources, levels=[]
    )
    assert [(item.model, item.trial_count) for item in progress.judges] == [
        (judge["model"], 3),
        ("other-judge", 2),
    ]
    assert all("team_public" not in share["judge"] for share in stats.judges)
    assert judge["team_public"] is True

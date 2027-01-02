"""Durable agent-route lineage used by evaluation configuration projection."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from ge_api.db.sampling_columns import sampling_columns, sampling_from
from ge_api.db.tables import (
    EndpointModel,
    JobCredential,
    JobGatewayRoute,
    JobSubmission,
    JobTeamSeat,
    PluginRunGatewayRoute,
    Trial,
    TrialTeamMember,
    UserCredential,
)
from ge_api.services.evaluation_config import (
    RETAINED_REASONING_EFFORTS_KEY,
    TeamClasses,
    TeamScoring,
)
from ge_cli_core.models.model_providers import MODEL_PROVIDERS
from ge_cli_core.models.model_shapes import self_hosted_canonical_model
from ge_cli_core.team import TEAM_HARNESS
from ge_core.gcp_batch.manifest import InstalledTeamOperator
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.compaction import compaction_values
from ge_core.harbor.provider_support import seat_harnesses
from ge_core.harbor.team_evidence import (
    LEVEL_SEPARATOR,
    is_team_trial_payload,
    parse_team_evidence,
)
from ge_core.models.credential import (
    CredentialKind,
    CredentialRole,
    CredentialShapeRejected,
    credential_source_for,
)
from ge_core.models.load_settings import LOAD_SETTINGS, published_load_settings
from ge_core.models.market import CredentialSource
from ge_core.models.sampling import SAMPLING_FIELDS
from ge_core.models.start_env import JUDGE_ENV_PREFIX
from ge_core.run_plugins import seat_role

# Proxy agents bind the credential to their gateway route. Judges and direct
# agents bind it to the job. Use the same evidence on ingestion and backfill.
EVALUATION_CREDENTIALS = sa.union(
    sa.select(
        JobCredential.job_id,
        JobCredential.role,
        JobCredential.credential_id,
        UserCredential.kind,
        UserCredential.provider,
    )
    .join(UserCredential, UserCredential.credential_id == JobCredential.credential_id)
    .where(JobCredential.role.in_((CredentialRole.AGENT, CredentialRole.JUDGE))),
    sa.select(
        JobGatewayRoute.job_id,
        sa.literal(CredentialRole.AGENT, type_=JobCredential.role.type).label("role"),
        JobGatewayRoute.credential_id,
        UserCredential.kind,
        UserCredential.provider,
    )
    .join(UserCredential, UserCredential.credential_id == JobGatewayRoute.credential_id)
    .where(UserCredential.kind == CredentialKind.API_PROXY),
).subquery("evaluation_credentials")


def team_job(job_id: Any) -> sa.Exists:
    """A solo score requires an intact regrade chain without a package or team."""
    job, parent = sa.orm.aliased(JobSubmission), sa.orm.aliased(Trial)
    config = job.harbor_job_config
    team = sa.or_(
        config.has_key(START_SH_KEY),
        config["agents"][0]["name"].astext == TEAM_HARNESS,
        sa.exists().where(JobTeamSeat.job_id == job.job_id),
    )
    jobs = sa.select(
        job.job_id, job.source_agent_job_id, job.retry_of_trial_id, team.label("team")
    )
    seed = jobs.where(job.job_id == job_id).correlate(Trial, JobSubmission)
    walk = seed.cte("scoring_jobs", recursive=True, nesting=True)
    source, retry = walk.c.source_agent_job_id, walk.c.retry_of_trial_id
    # A replacement can own the original trial. Follow its explicit source then.
    replaced = sa.case((source.is_not(None), walk.c.job_id))
    prior = sa.func.nullif(parent.job_id, replaced)
    walk = walk.union_all(
        jobs.select_from(walk)
        .outerjoin(parent, parent.trial_id == retry)
        .outerjoin(job, job.job_id.in_((source, prior)))
        .where(sa.or_(source.is_not(None), retry.is_not(None)))
    ).suffix_with("CYCLE job_id SET cycled USING visited")
    return sa.exists().where(
        sa.or_(walk.c.team, walk.c.job_id.is_(None), sa.literal_column("cycled"))
    )


def package_launch(config: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The package launch recorded by the same job config the runner consumes."""
    launch = config.get(START_SH_KEY)
    return launch if isinstance(launch, Mapping) else None


async def package_credential_sources(
    session: AsyncSession,
    jobs: Mapping[UUID, Mapping[str, Any]],
    gateway: Mapping[UUID, CredentialSource] | None = None,
) -> dict[UUID, CredentialSource]:
    """Classify package funding from saved launch bindings and frozen routes."""
    picks: dict[UUID, set[tuple[UUID, UUID]]] = {}
    routes = dict(gateway or {})
    if jobs and gateway is None:
        # Package submissions omit the legacy LiteLLM key. StartShLaunch bypasses
        # ordinary credential channels, so that field cannot prove package funding.
        rows = await session.execute(
            sa.select(JobGatewayRoute.job_id, JobGatewayRoute.is_byok).where(
                JobGatewayRoute.job_id.in_(jobs)
            )
        )
        routes = {
            job_id: CredentialSource.BYO_API_KEY
            if byok
            else CredentialSource.OWNER_KEYS
            for job_id, byok in rows.all()
        }
    for job_id, launch in jobs.items():
        # Native logins reach the launcher through .env. The tier records launch
        # funding provenance. Usage records account for actual model calls.
        picks[job_id] = {
            (job_id, UUID(entry["credential"]))
            for name, entry in (launch.get("env") or {}).items()
            if not name.startswith(JUDGE_ENV_PREFIX)
            and "credential" in entry
            and entry.get("part", "key") == "key"
        }
        # Owner-funded hosted grants use a different path. start_sh_picks writes
        # gateway_seats only for saved credentials, required by launcher_seat_grants.
        if any(
            seat.get("binding", {}).get("route") == "byok"
            for seat in (launch.get("gateway_seats") or {}).values()
        ):
            routes[job_id] = CredentialSource.BYO_API_KEY
    bindings = set().union(*picks.values())
    kinds = {}
    if bindings:
        model_providers = {row.credential_provider for row in MODEL_PROVIDERS.values()}
        rows = await session.execute(
            sa.select(
                JobSubmission.job_id,
                UserCredential.credential_id,
                UserCredential.kind,
                UserCredential.provider,
            )
            .join(UserCredential, UserCredential.user_id == JobSubmission.submitted_by)
            .where(
                sa.tuple_(JobSubmission.job_id, UserCredential.credential_id).in_(
                    bindings
                )
            )
        )
        kinds = {
            (job_id, key): kind if provider in model_providers else None
            for job_id, key, kind, provider in rows.all()
        }
    sources = {}
    for job_id, keys in picks.items():
        if keys - kinds.keys():
            sources[job_id] = CredentialSource.UNKNOWN
            continue
        tiers = {
            credential_source_for(kind)
            for key in keys
            if (kind := kinds[key]) is not None
        }
        if job_id in routes:
            tiers.add(routes[job_id])
        sources[job_id] = next(
            (
                tier
                for tier in (
                    CredentialSource.BYO_OAUTH,
                    CredentialSource.BYO_API_KEY,
                    CredentialSource.OWNER_KEYS,
                )
                if tier in tiers
            ),
            CredentialSource.UNKNOWN,
        )
    return sources


def _granted_models(seats: Sequence[JobTeamSeat], judges: set[str]) -> dict[str, str]:
    """Check frozen hosted grants against both judges' logins."""
    from ge_api.services.api_proxy import validate_team_proxy_binding

    models = {}
    for seat in seats:
        if not (grant := seat.grant):
            continue
        name, key, binding = seat.seat_name, str(grant.credential_id), grant.binding
        if key in judges or not binding or not binding.get("model"):
            return {}
        if binding.get("route") == "byok":
            models[name] = binding["model"]
        elif binding.get("route") == "proxy":
            try:
                _, _, models[name], _ = validate_team_proxy_binding(binding)
            except CredentialShapeRejected:
                return {}
        else:
            return {}
    return models


def _package_granted_models(
    launch: Mapping[str, Any],
    grading: Mapping[str, Any] | None,
    judges: set[str],
    routes: Mapping[str, tuple[UUID | None, str]],
) -> dict[str, str]:
    """Prove the launcher exposes only reviewed selectors and scoped seat routes."""
    from ge_api.services.jobs import start_sh_judge_env

    for selected in (launch, grading):
        if selected is None:
            continue
        env = selected.get("env") or {}
        if not isinstance(env, Mapping):
            return {}
        if any(
            not isinstance(name, str)
            or not isinstance(entry, Mapping)
            or set(entry) != {"value"}
            or not isinstance(entry["value"], str)
            for name, entry in env.items()
        ):
            return {}
        selectors = start_sh_judge_env(selected, {})
        if any(
            value["value"]
            and (
                name.startswith(JUDGE_ENV_PREFIX)
                or selectors.get(name) != value["value"]
            )
            for name, value in env.items()
        ):
            return {}
    grants = launch.get("gateway_seats") or {}
    if not isinstance(grants, Mapping):
        return {}
    models = {}
    for name, grant in grants.items():
        if not isinstance(name, str) or not isinstance(grant, Mapping):
            return {}
        binding = grant.get("binding")
        if not isinstance(binding, Mapping) or binding.get("route") != "byok":
            return {}
        model, key = binding.get("model"), grant.get("credential_id")
        prefix = grant.get("command_prefix", "")
        if not isinstance(model, str) or not model or not isinstance(key, str):
            return {}
        if not isinstance(prefix, str) or not model.startswith(prefix):
            return {}
        try:
            credential_id = UUID(key)
        except ValueError:
            return {}
        if str(credential_id) in judges or routes.get(seat_role(name)) != (
            credential_id,
            model,
        ):
            return {}
        models[name] = model.removeprefix(prefix)
    return models


async def team_scoring(
    session: AsyncSession,
    agent_jobs: Mapping[UUID, UUID],
    seats: Mapping[UUID, Sequence[JobTeamSeat]],
) -> dict[UUID, TeamScoring]:
    """Resolve the two jobs' isolation evidence once for each team grading."""
    from ge_api.services.jobs import start_sh_judge_env

    if not agent_jobs:
        return {}
    ids = set(agent_jobs) | set(agent_jobs.values())
    credentials = EVALUATION_CREDENTIALS.c
    rows = await session.execute(
        sa.select(
            JobSubmission.job_id,
            JobSubmission.orchestration,
            JobSubmission.harbor_job_config,
            credentials.credential_id,
            JobSubmission.sandbox_graded_in_place,
        )
        .outerjoin(
            EVALUATION_CREDENTIALS,
            sa.and_(
                credentials.job_id == JobSubmission.job_id,
                credentials.job_id.in_(ids),
                credentials.role == CredentialRole.JUDGE,
            ),
        )
        .where(JobSubmission.job_id.in_(ids))
    )
    launches = {}
    judges: dict[UUID, set[str]] = {}
    separate = {}
    for job_id, orchestration, config, judge_id, in_place in rows.all():
        # External imports copy config.json from disk, including any launcher claim.
        if orchestration != "temporal":
            continue
        separate[job_id] = not in_place
        if judge_id is not None:
            judges.setdefault(job_id, set()).add(str(judge_id))
        if (launch := package_launch(config)) is not None:
            launches[job_id] = launch
    funding = await package_credential_sources(session, launches)
    routes: dict[UUID, dict[str, tuple[UUID | None, str]]] = {}
    if package_jobs := set(agent_jobs.values()) & launches.keys():
        route_rows = await session.execute(
            sa.select(
                PluginRunGatewayRoute.run_id,
                PluginRunGatewayRoute.role,
                PluginRunGatewayRoute.credential_id,
                PluginRunGatewayRoute.cli_model,
            ).where(PluginRunGatewayRoute.run_id.in_(package_jobs))
        )
        for job_id, role, credential_id, model in route_rows.all():
            routes.setdefault(job_id, {})[role] = (credential_id, model)
    evidence = {}
    for job, agent in agent_jobs.items():
        if agent not in separate or job not in separate:
            continue
        pair = {job, agent}
        judge_ids = set().union(*(judges.get(key, set()) for key in pair))
        hosted = pair.isdisjoint(launches)
        package = launches.get(agent)
        # Review finding (rank no package until each job has its own identity) declined:
        # only its uploader may launch a package, and the grader is theirs too. Every
        # Batch job shares that account, which STA-325 covers.
        if package is not None and separate[job]:
            models = _package_granted_models(
                package, launches.get(job), judge_ids, routes.get(agent, {})
            )
        elif hosted and separate[job]:
            models = _granted_models(seats.get(agent, ()), judge_ids)
        else:
            models = {}
        evidence[job] = TeamScoring(
            package_source=funding.get(agent),
            selectors=start_sh_judge_env(launches.get(job), {}),
            public_models=models,
        )
    return evidence


#: What a route froze for its model: the context window, the token count its agents
#: were told to compact at, each set sampling field and the round's load settings.
type ModelParameters = dict[str, float | int | str | list[str]]

_ROUND_SETTINGS = tuple(setting for setting in LOAD_SETTINGS if setting.configuration)

#: Each agent's own compaction setting as its job froze it, by agent name.
type FrozenCompaction = dict[str, Any]

#: Where a job's config keeps them; a reader that already selects jobs adds it.
FROZEN_COMPACTION = JobSubmission.harbor_job_config["gateway_compaction"]

#: Where a hosted team's job config keeps the classes its operator runs.
TEAM_OPERATOR_CONFIG_KEY = "team_operator"

_PARAMETER_COLUMNS = (
    JobGatewayRoute.model_context_length,
    JobGatewayRoute.compaction,
    *sampling_columns(JobGatewayRoute, "model_sampling_"),
    *(getattr(JobGatewayRoute, f"model_load_{s.name}") for s in _ROUND_SETTINGS),
)


def _parameters(
    context_length: int | None,
    compaction: bool,
    frozen: tuple[float | int | str | list[str] | None, ...],
) -> ModelParameters | None:
    """The set values as one mapping; None when the route froze none. `compact_at`
    is present only when the route applied compaction."""
    sampling, load = frozen[: len(SAMPLING_FIELDS)], frozen[len(SAMPLING_FIELDS) :]
    values: ModelParameters = dict(sampling_from(sampling) or {})  # type: ignore[arg-type]
    if context_length is not None:
        values["context_length"] = context_length
        if compaction:
            values["compact_at"] = compaction_values(context_length)["compact_at"]
    for setting, value in zip(_ROUND_SETTINGS, load, strict=True):
        if value:
            values[setting.name] = value
    return values or None


def frozen_settings(value: object) -> FrozenCompaction | None:
    """A job config's `gateway_compaction` as a mapping; None when it froze none."""
    return dict(value) if isinstance(value, Mapping) else None


async def route_frozen_compaction(
    session: AsyncSession, job_id: UUID
) -> FrozenCompaction | None:
    """Each agent's own compaction setting as this job froze it; None when none."""
    return frozen_settings(
        await session.scalar(
            sa.select(FROZEN_COMPACTION).where(JobSubmission.job_id == job_id)
        )
    )


async def route_model_parameters(
    session: AsyncSession, job_id: UUID
) -> ModelParameters | None:
    """The sampling and context window a job's route froze for its model."""
    row = (
        await session.execute(
            sa.select(*_PARAMETER_COLUMNS).where(JobGatewayRoute.job_id == job_id)
        )
    ).one_or_none()
    return None if row is None else _parameters(row[0], row[1], tuple(row[2:]))


async def self_hosted_route_facts(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, tuple[str | None, ModelParameters | None]]:
    """Per routed job: the run name of the endpoint model its entry serves (None off
    a self-hosted entry, or once that model is gone) and its frozen parameters."""
    if not job_ids:
        return {}
    rows = await session.execute(
        sa.select(JobGatewayRoute.job_id, EndpointModel.model_id, *_PARAMETER_COLUMNS)
        .outerjoin(
            EndpointModel,
            sa.or_(
                EndpointModel.gateway_alias == JobGatewayRoute.entry_model,
                EndpointModel.legacy_gateway_alias == JobGatewayRoute.entry_model,
            ),
        )
        .where(JobGatewayRoute.job_id.in_(job_ids))
    )
    return {
        job_id: (
            self_hosted_canonical_model(model_id) if model_id is not None else None,
            _parameters(context_length, bool(compaction), tuple(sampling)),
        )
        for job_id, model_id, context_length, compaction, *sampling in rows
    }


@dataclass(frozen=True, slots=True)
class SourceAgentQuantization:
    proven: bool
    value: str | None = None
    #: The source agent route's frozen model parameters, read with its quantization.
    parameters: ModelParameters | None = None
    #: The compaction settings the source agent job froze, by agent name.
    compaction: FrozenCompaction | None = None


async def source_agent_quantization(
    session: AsyncSession,
    *,
    current_job_id: UUID,
    retry_of_trial_id: UUID,
    source_agent_job_id: UUID | None,
) -> SourceAgentQuantization:
    """Resolve the original agent route without trusting Trial.job_id on replay."""
    source_job_id = source_agent_job_id
    if source_job_id is None:
        source_job_id = await session.scalar(
            sa.select(Trial.job_id).where(Trial.trial_id == retry_of_trial_id)
        )
        if source_job_id == current_job_id:
            return SourceAgentQuantization(proven=False)
    if source_job_id is None:
        return SourceAgentQuantization(proven=False)
    row = (
        await session.execute(
            sa.select(
                JobSubmission.job_id,
                JobGatewayRoute.model_quantization,
                FROZEN_COMPACTION,
                *_PARAMETER_COLUMNS,
            )
            .outerjoin(
                JobGatewayRoute,
                JobGatewayRoute.job_id == JobSubmission.job_id,
            )
            .where(JobSubmission.job_id == source_job_id)
        )
    ).one_or_none()
    if row is None:
        return SourceAgentQuantization(proven=False)
    return SourceAgentQuantization(
        proven=True,
        value=row.model_quantization,
        parameters=_parameters(row[3], bool(row[4]), tuple(row[5:])),
        compaction=frozen_settings(row[2]),
    )


def team_operator_record(installed: InstalledTeamOperator) -> dict[str, str]:
    """What a hosted team's job freezes under `TEAM_OPERATOR_CONFIG_KEY`."""
    return installed.model_dump(include=set(TeamClasses._fields))


def team_operator_classes(
    config: Mapping[str, Any], installed: InstalledTeamOperator | None = None
) -> TeamClasses | None:
    """The operator classes a job froze. A hosted job from before jobs froze them takes
    *installed*'s while its contract is that operator's; any other job has none."""
    record = config.get(TEAM_OPERATOR_CONFIG_KEY)
    if record is None and installed is not None:
        execution = config.get("team_execution")
        contract = execution.get("contract_id") if isinstance(execution, dict) else None
        if contract == str(installed.contract_id):
            record = team_operator_record(installed)
    # An import can name its own classes. Only a frozen lineup proves an operator.
    match record:
        case {"agent": str(agent), "environment": str(env), "verifier": str(verifier)}:
            return TeamClasses(agent, env, verifier)
    return None


async def load_job_team_seat_rows(
    session: AsyncSession, job_ids: Collection[UUID]
) -> dict[UUID, tuple[JobTeamSeat, ...]]:
    """Load frozen `JobTeamSeat` rows, each with its grant, keyed by job id and ordered
    by seat name."""
    if not job_ids:
        return {}
    rows = await session.scalars(
        sa.select(JobTeamSeat)
        .where(JobTeamSeat.job_id.in_(job_ids))
        .options(joinedload(JobTeamSeat.grant))
        .order_by(JobTeamSeat.job_id, JobTeamSeat.seat_name)
    )
    grouped: dict[UUID, list[JobTeamSeat]] = {}
    for row in rows:
        grouped.setdefault(row.job_id, []).append(row)
    return {job_id: tuple(items) for job_id, items in grouped.items()}


def self_hosted_setup(binding: Mapping[str, Any] | None) -> dict[str, Any]:
    """The build a seat's *binding* froze of a self-hosted model, under the names an
    ordinary run's record gives it; empty for any other seat."""
    facts = (binding or {}).get("self_hosted")
    if facts is None:
        return {}
    # The window is left out: it splits no ordinary round either.
    setup = {
        "model_quantization": facts["quantization"],
        # Its own reasoning included, apart from an effort picked for the seat.
        "model_parameters": facts["sampling"],
        # A seat's record is public as stored, so an argument list is a fingerprint.
        "model_load_settings": published_load_settings(facts["load_settings"]),
    }
    return {name: value for name, value in setup.items() if value}


def team_seat_config_map(
    rows: Sequence[JobTeamSeat],
) -> dict[str, dict[str, Any]]:
    """Convert frozen `JobTeamSeat` rows into `evaluate_configuration` seat dicts."""
    return {
        row.seat_name: {
            **self_hosted_setup(row.grant.binding if row.grant else None),
            "cli": row.cli,
            "model": row.model,
            "reasoning": row.reasoning,
            "harness_version": row.harness_version,
            "is_scripted": row.is_scripted,
            "options": dict(row.options or {}),
        }
        for row in rows
    }


def seat_harness(cli: str | None, model: str | None) -> str | None:
    """Resolve a program to its model's harness, leaving custom programs as named."""
    matches = seat_harnesses(cli, model) if cli else ()
    return matches[0] if matches else cli


def seat_drifted(
    planned_cli: str | None,
    planned_model: str | None,
    planned_reasoning: str | None,
    observed_cli: str | None,
    observed_model: str | None,
    observed_reasoning: str | None,
) -> bool:
    """Compare known runtime choices, allowing a model reported without its provider."""
    if (
        planned_cli
        and observed_cli
        and seat_harness(planned_cli, planned_model or observed_model)
        != seat_harness(observed_cli, observed_model or planned_model)
    ):
        return True
    if (
        planned_model
        and observed_model
        and planned_model != observed_model
        and planned_model.partition("/")[2] != observed_model
        and observed_model.partition("/")[2] != planned_model
    ):
        return True
    if not planned_reasoning or not observed_reasoning:
        return False
    planned = set(planned_reasoning.split(LEVEL_SEPARATOR))
    return not planned.issuperset(observed_reasoning.split(LEVEL_SEPARATOR))


def member_seat_config_map(
    members: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Use each seat's whole plan when known, else the runtime it reported."""
    seats: dict[str, dict[str, Any]] = {}
    for member in members:
        # ADR-0111 decision 2 keeps the planned identity even when a seat drifts.
        if cli := member["planned_cli"]:
            seat = {
                "cli": cli,
                "model": member["planned_model"],
                "reasoning": member["planned_reasoning"],
            }
        else:
            model = member["observed_model"]
            seat = {
                "cli": seat_harness(member["observed_cli"], model),
                "model": model,
                "reasoning": member["observed_reasoning"],
                "harness_version": member["observed_version"],
            }
        seats[member["seat_name"]] = seat
    return seats


def scoring_seats(
    frozen: dict[str, dict[str, Any]],
    fallback: dict[str, dict[str, Any]],
    operator: TeamClasses | None,
) -> dict[str, dict[str, Any]] | None:
    """Operator classes require frozen rows because an import can supply a class map."""
    return frozen or (None if operator else fallback or None)


MEMBER_FACTS = (
    TrialTeamMember.seat_name,
    TrialTeamMember.planned_cli,
    TrialTeamMember.planned_model,
    TrialTeamMember.planned_reasoning,
    TrialTeamMember.observed_cli,
    TrialTeamMember.observed_model,
    TrialTeamMember.observed_reasoning,
    TrialTeamMember.observed_version,
)


@dataclass(slots=True)
class RunTeam:
    """The run's seats and the levels it logged, even before it stored seats."""

    members: list[Mapping[str, Any]] = field(default_factory=list)
    logged: tuple[str, ...] = ()
    is_team: bool = False


async def load_run_teams(
    session: AsyncSession, owners: sa.Select[Any]
) -> dict[UUID, RunTeam]:
    """Read stored members or the custom seats retained on the run."""
    targets = owners.subquery()
    rows = await session.execute(
        sa.select(
            targets.c.trial_id,
            Trial.agent_name,
            *MEMBER_FACTS,
            Trial.harbor_payload[RETAINED_REASONING_EFFORTS_KEY].label("logged"),
            sa.case((TrialTeamMember.seat_name.is_(None), Trial.harbor_payload)).label(
                "source_payload"
            ),
        )
        .select_from(targets)
        .join(Trial, Trial.trial_id == targets.c.run_id)
        .outerjoin(TrialTeamMember, TrialTeamMember.trial_id == Trial.trial_id)
    )
    teams: dict[UUID, RunTeam] = {}
    for row in rows.all():
        facts = dict(row._mapping)
        team = teams.setdefault(
            row.trial_id, RunTeam(logged=tuple(facts["logged"] or ()))
        )
        if facts["seat_name"] is not None:
            team.is_team = True
            team.members.append(facts)
            continue
        payload = facts["source_payload"]
        team.is_team = is_team_trial_payload(payload, agent_name=facts["agent_name"])
        if not team.is_team or facts["agent_name"] == TEAM_HARNESS:
            continue
        info = payload.get("agent_info")
        if isinstance(info, Mapping) and info.get("name") == TEAM_HARNESS:
            continue
        team.members = [
            {column.key: getattr(member, column.key) for column in MEMBER_FACTS}
            for member in parse_team_evidence(None, payload).members
        ]
    return teams

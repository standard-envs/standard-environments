"""Project comparable evaluation settings from retained trial evidence."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    JobEnv,
    JobGatewayRoute,
    JobSubmission,
    JobTeamSeat,
    Trial,
)
from ge_api.services.dataset_leaderboard import team_evidence
from ge_api.services.evaluation_config import (
    API_PROXY_PROVIDER,
    JUDGE_ENV_NAMES,
    LEGACY_PROXY_NAME_PREFIX,
    UnrecordedReason,
    configuration_columns,
    configuration_credential_source,
    evaluate_configuration,
    judge_credential_exposed_to_agent,
    judge_model_exposed_to_agent,
    predates_gcp_role_isolation,
)
from ge_api.services.evaluation_config_lineage import (
    EVALUATION_CREDENTIALS,
    FROZEN_COMPACTION,
    FrozenCompaction,
    ModelParameters,
    frozen_settings,
    load_job_team_seat_rows,
    load_run_teams,
    member_seat_config_map,
    scoring_seats,
    self_hosted_route_facts,
    team_job,
    team_operator_classes,
    team_scoring,
    team_seat_config_map,
)
from ge_api.services.reasoning_effort_backfill import source_trial_id
from ge_api.services.reward_rules import reward_agent
from ge_cli_core.team import TEAM_HARNESS
from ge_core.config import get_settings
from ge_core.gcp_batch.start_sh import START_SH_KEY
from ge_core.harbor.team_evidence import is_team_trial_payload
from ge_core.models.credential import (
    CredentialKind,
    CredentialProvider,
    CredentialRole,
    credential_source_for,
)
from ge_core.models.market import CredentialSource
from ge_core.runner_images import installed_team_operator


@dataclass(frozen=True, slots=True)
class EvaluationConfigBackfillReport:
    considered: int = 0
    projected: int = 0
    unresolved: int = 0
    raced: int = 0
    projected_trial_ids: list[UUID] = field(default_factory=list)
    unresolved_trial_ids: list[UUID] = field(default_factory=list)
    raced_trial_ids: list[UUID] = field(default_factory=list)
    #: How many unresolved trials each `UnrecordedReason` label stopped.
    unresolved_reasons: dict[str, int] = field(default_factory=dict)
    last_trial_id: UUID | None = None
    page_exhausted: bool = True


async def _run_seats(
    session: AsyncSession, trials: list[Trial]
) -> dict[UUID, list[Mapping[str, Any]]]:
    """Read the page's seat facts from the run even when a grade lacks team metadata."""
    if not trials:
        return {}
    owners = sa.select(
        Trial.trial_id,
        sa.func.coalesce(
            source_trial_id(Trial.job_id, root=True), Trial.trial_id
        ).label("run_id"),
    ).where(Trial.trial_id.in_([t.trial_id for t in trials]))
    runs = await load_run_teams(session, owners)
    return {trial_id: run.members for trial_id, run in runs.items() if run.is_team}


async def backfill_evaluation_configs(
    session: AsyncSession,
    *,
    limit: int | None = None,
    job_id: UUID | None = None,
    dry_run: bool = False,
    after: UUID | None = None,
    trial_id: UUID | None = None,
) -> EvaluationConfigBackfillReport:
    """Fill missing setups and revisit historical teams, misstamped regrades and
    old `proxy-` identities in stable pages."""
    installed = installed_team_operator(get_settings().gcpbatch)
    regrade, source = sa.orm.aliased(JobSubmission), sa.orm.aliased(JobSubmission)
    # Asked to clear a selected regrade that fails re-proof (PR 1441): none can.
    # Ingest now writes a regrade under this same source, so only rows from before
    # the fix match, and a production dry run (2026-11-03) re-proved all 9 of them.
    misstamped = (
        sa.exists()
        .where(
            regrade.job_id == Trial.job_id,
            source.job_id == regrade.source_agent_job_id,
            source.credential_source.is_not(None),
            source.credential_source != CredentialSource.UNKNOWN,
            # Package funding is proven from launch bindings, not a legacy job tier.
            Trial.evaluation_config["agent_options"][
                "launcher"
            ].astext.is_distinct_from("package"),
        )
        .where(
            Trial.evaluation_config["credential_source"].astext
            != sa.cast(source.credential_source, sa.Text)
        )
    )
    # A proxied record from before proxied models kept their own name. Saved group
    # and campaign selectors are not rewritten with it: on 2026-12-21 no leaderboard
    # group, model group, model setting or campaign named a `proxy-` model.
    legacy_proxy_name = sa.and_(
        Trial.evaluation_config["model_provider"].astext == API_PROXY_PROVIDER,
        Trial.evaluation_config["model_name"].astext.startswith(
            LEGACY_PROXY_NAME_PREFIX, autoescape=True
        ),
    )
    grade_job, agent_job, parent_trial = (
        sa.orm.aliased(JobSubmission),
        sa.orm.aliased(JobSubmission),
        sa.orm.aliased(Trial),
    )
    parent_job = (
        sa.select(parent_trial.job_id)
        .where(
            parent_trial.trial_id == grade_job.retry_of_trial_id,
            parent_trial.job_id != grade_job.job_id,
        )
        .correlate(grade_job)
        .scalar_subquery()
    )
    grants = agent_job.harbor_job_config[START_SH_KEY]["gateway_seats"]
    package_reproof = sa.and_(
        Trial.evaluation_config["agent_options"]["launcher"].astext == "package",
        Trial.evaluation_config["judge"]["team_public"].astext == "false",
        sa.select(sa.literal(1))
        .select_from(grade_job)
        .join(
            agent_job,
            agent_job.job_id
            == sa.func.coalesce(
                grade_job.source_agent_job_id, parent_job, grade_job.job_id
            ),
        )
        .where(
            grade_job.job_id == Trial.job_id,
            grade_job.sandbox_graded_in_place.is_(False),
            sa.func.jsonb_typeof(grants) == "object",
            grants.astext != "{}",
        )
        .exists(),
    )
    query = (
        sa.select(Trial)
        .where(
            sa.or_(
                sa.and_(
                    Trial.evaluation_config.is_(None),
                    Trial.evaluation_config_digest.is_(None),
                ),
                misstamped,
                legacy_proxy_name,
                package_reproof,
                sa.and_(
                    sa.or_(team_job(Trial.job_id), *team_evidence()),
                    Trial.evaluation_config["judge"]["team_public"].is_(None),
                ),
            )
        )
        .order_by(Trial.trial_id)
    )
    if job_id is not None:
        query = query.where(Trial.job_id == job_id)
    if trial_id is not None:
        query = query.where(Trial.trial_id == trial_id)
    if after is not None:
        query = query.where(Trial.trial_id > after)
    if limit is not None:
        query = query.limit(limit)
    trials = list(await session.scalars(query))

    job_ids = {trial.job_id for trial in trials if trial.job_id is not None}
    env_by_job: dict[UUID, dict[str, str]] = {}
    quantizations_by_job: dict[UUID, tuple[str | None, str | None]] = {}
    gateway_models_by_job: dict[UUID, tuple[str | None, str | None]] = {}
    lineage_by_job: dict[UUID, tuple[UUID | None, UUID | None]] = {}
    execution_by_job: dict[UUID, tuple[str, datetime, dict[str, object]]] = {}
    source_quantizations_by_job: dict[UUID, str | None] = {}
    source_credential_sources: dict[UUID, CredentialSource | None] = {}
    judge_sources_by_job: dict[UUID, CredentialSource] = {}
    judge_providers_by_job: dict[UUID, CredentialProvider] = {}
    proxy_roles: set[tuple[UUID, CredentialRole]] = set()
    agent_providers_by_job: dict[UUID, CredentialProvider] = {}
    agent_credential_ids_by_job: dict[UUID, UUID] = {}
    judge_credential_ids_by_job: dict[UUID, UUID] = {}
    source_job_ids: set[UUID] = set()
    route_facts: dict[UUID, tuple[str | None, ModelParameters | None]] = {}
    frozen_by_job: dict[UUID, FrozenCompaction | None] = {}
    team_seats_by_job: dict[UUID, dict[str, dict[str, Any]]] = {}
    team_ids: set[UUID] = set()
    if job_ids:
        job_query = (
            sa.select(
                JobSubmission.job_id,
                JobSubmission.retry_of_trial_id,
                sa.func.coalesce(
                    JobSubmission.source_agent_job_id,
                    sa.select(Trial.job_id)
                    .where(
                        Trial.trial_id == JobSubmission.retry_of_trial_id,
                        Trial.job_id != JobSubmission.job_id,
                    )
                    .correlate(JobSubmission)
                    .scalar_subquery(),
                ).label("source_agent_job_id"),
                JobSubmission.environment,
                JobSubmission.submitted_at,
                JobSubmission.harbor_job_config,
                team_job(JobSubmission.job_id).label("team_job"),
            )
            .where(JobSubmission.job_id.in_(job_ids))
            .order_by(JobSubmission.job_id)
        )
        if not dry_run:
            job_query = job_query.with_for_update(key_share=True)
        job_rows = (await session.execute(job_query)).all()
        team_ids = {row[0] for row in job_rows if row[6]}
        lineage_by_job = {
            row_job_id: (retry_of_trial_id, source_agent_job_id)
            for (
                row_job_id,
                retry_of_trial_id,
                source_agent_job_id,
                _,
                _,
                _,
                _,
            ) in job_rows
        }
        execution_by_job = {
            row_job_id: (environment, submitted_at, harbor_job_config)
            for (
                row_job_id,
                _,
                _,
                environment,
                submitted_at,
                harbor_job_config,
                _,
            ) in job_rows
        }
        frozen_by_job = {
            row_job_id: frozen_settings(config.get("gateway_compaction"))
            for row_job_id, (_, _, config) in execution_by_job.items()
        }
        source_job_ids = {
            source_agent_job_id
            for _, source_agent_job_id in lineage_by_job.values()
            if source_agent_job_id is not None
        }
        if source_job_ids:
            source_rows = await session.execute(
                sa.select(
                    JobSubmission.job_id,
                    JobGatewayRoute.model_quantization,
                    FROZEN_COMPACTION,
                    JobSubmission.credential_source,
                )
                .outerjoin(
                    JobGatewayRoute,
                    JobGatewayRoute.job_id == JobSubmission.job_id,
                )
                .where(JobSubmission.job_id.in_(source_job_ids))
            )
            for source_job_id, model_quantization, frozen, source in source_rows:
                source_quantizations_by_job[source_job_id] = model_quantization
                frozen_by_job[source_job_id] = frozen_settings(frozen)
                source_credential_sources[source_job_id] = source
    if job_ids:
        env_rows = await session.execute(
            sa.select(JobEnv.job_id, JobEnv.name, JobEnv.value).where(
                JobEnv.job_id.in_(job_ids),
                JobEnv.name.in_(JUDGE_ENV_NAMES),
            )
        )
        for env_job_id, name, value in env_rows.all():
            env_by_job.setdefault(env_job_id, {})[name] = value
        route_rows = await session.execute(
            sa.select(
                JobGatewayRoute.job_id,
                JobGatewayRoute.model_quantization,
                JobGatewayRoute.judge_model_quantization,
                # The entry, so a judge on the agent's own model equals it.
                JobGatewayRoute.entry_model.label("model"),
                JobGatewayRoute.judge_model,
            ).where(JobGatewayRoute.job_id.in_(job_ids))
        )
        for (
            route_job_id,
            model_quantization,
            judge_model_quantization,
            model,
            judge_model,
        ) in route_rows:
            quantizations_by_job[route_job_id] = (
                model_quantization,
                judge_model_quantization,
            )
            gateway_models_by_job[route_job_id] = (model, judge_model)
        credential_rows = await session.execute(
            sa.select(EVALUATION_CREDENTIALS).where(
                EVALUATION_CREDENTIALS.c.job_id.in_(job_ids | source_job_ids)
            )
        )
        for source_job_id, role, credential_id, kind, provider in credential_rows:
            if kind is CredentialKind.API_PROXY:
                proxy_roles.add((source_job_id, role))
            if role == CredentialRole.AGENT:
                agent_providers_by_job[source_job_id] = provider
                agent_credential_ids_by_job[source_job_id] = credential_id
            else:
                judge_credential_ids_by_job[source_job_id] = credential_id
                judge_sources_by_job[source_job_id] = credential_source_for(kind)
                judge_providers_by_job[source_job_id] = provider

        route_facts = await self_hosted_route_facts(session, job_ids | source_job_ids)
    members = await _run_seats(session, trials)
    for trial in trials:
        if trial.job_id in team_ids:
            members.setdefault(trial.trial_id, [])
    team_jobs: dict[UUID, UUID] = {}
    seat_rows: dict[UUID, tuple[JobTeamSeat, ...]] = {}
    if job_ids:
        team_jobs = {
            trial.job_id: lineage_by_job.get(trial.job_id, (None, None))[1]
            or trial.job_id
            for trial in trials
            if trial.job_id is not None
            and (
                trial.trial_id in members
                or is_team_trial_payload(
                    trial.harbor_payload, agent_name=trial.agent_name
                )
            )
        }
        if team_jobs:
            seat_rows = await load_job_team_seat_rows(session, set(team_jobs.values()))
            team_seats_by_job = {
                seat_job_id: team_seat_config_map(rows)
                for seat_job_id, rows in seat_rows.items()
                if rows
            }

    launches = await team_scoring(session, team_jobs, seat_rows)
    projected: list[UUID] = []
    unresolved: list[UUID] = []
    raced: list[UUID] = []
    reasons: dict[UnrecordedReason, list[Trial]] = {}

    def leave_unresolved(trial: Trial, reason: UnrecordedReason) -> None:
        """Count *trial* as unresolved under the check that stopped it."""
        unresolved.append(trial.trial_id)
        reasons.setdefault(reason, []).append(trial)

    def evaluate(
        trial: Trial,
        retry_of_trial_id: UUID | None,
        source_agent_job_id: UUID | None,
        tier: CredentialSource | None,
    ) -> tuple[dict[str, object], str] | UnrecordedReason:
        """Reconstruct one setup or return the reason its evidence falls short."""
        model_quantization, judge_model_quantization = (
            quantizations_by_job.get(trial.job_id, (None, None))
            if trial.job_id is not None
            else (None, None)
        )
        if retry_of_trial_id is not None:
            if (
                source_agent_job_id is None
                or source_agent_job_id not in source_quantizations_by_job
            ):
                return UnrecordedReason.REGRADE_SOURCE_UNPROVEN
            model_quantization = source_quantizations_by_job[source_agent_job_id]
        agent_credential_job_id = trial.job_id
        if (
            agent_credential_job_id not in agent_providers_by_job
            and source_agent_job_id is not None
        ):
            agent_credential_job_id = source_agent_job_id
        # A regrade's model facts are its source agent job's, as its quantization is.
        agent_job_id = source_agent_job_id or trial.job_id or UUID(int=0)
        agent_route = route_facts.get(agent_job_id, (None, None))
        try:
            judge_credential_source = (
                judge_sources_by_job.get(trial.job_id)
                if trial.job_id is not None
                else None
            )
            execution = (
                execution_by_job.get(trial.job_id) if trial.job_id is not None else None
            )
            operator = (
                team_operator_classes(execution[2], installed) if execution else None
            )
            return evaluate_configuration(
                trial.harbor_payload or {},
                agent_proxy=agent_credential_job_id is not None
                and (agent_credential_job_id, CredentialRole.AGENT) in proxy_roles,
                judge_proxy=trial.job_id is not None
                and (trial.job_id, CredentialRole.JUDGE) in proxy_roles,
                judge_env=(
                    env_by_job.get(trial.job_id, {}) if trial.job_id is not None else {}
                ),
                credential_source=configuration_credential_source(
                    trial.credential_source,
                    tier,
                ),
                resolved_model_name=trial.resolved_model_name,
                model_quantization=model_quantization,
                judge_model_quantization=judge_model_quantization,
                model_parameters=agent_route[1],
                compaction_settings=frozen_by_job.get(agent_job_id),
                self_hosted_model=agent_route[0],
                judge_credential_source=judge_credential_source,
                judge_credential_provider=(
                    judge_providers_by_job.get(trial.job_id)
                    if trial.job_id is not None
                    else None
                ),
                agent_credential_provider=(
                    agent_providers_by_job.get(agent_credential_job_id)
                    if agent_credential_job_id is not None
                    else None
                ),
                uses_gateway_route=(
                    trial.job_id in quantizations_by_job
                    if trial.job_id is not None
                    else False
                ),
                # No job row proves nothing about isolation, as live ingest reads it.
                judge_isolation_unproven=(
                    predates_gcp_role_isolation(*execution)
                    if execution is not None
                    else True
                ),
                judge_credential_exposed=(
                    judge_credential_exposed_to_agent(
                        execution[0],
                        execution[1],
                        execution[2],
                        has_distinct_judge_credential=(
                            trial.job_id in judge_credential_ids_by_job
                            and agent_credential_job_id is not None
                            and judge_credential_ids_by_job[trial.job_id]
                            != agent_credential_ids_by_job.get(agent_credential_job_id)
                        ),
                    )
                    if execution is not None
                    else False
                ),
                judge_model_exposed=(
                    judge_model_exposed_to_agent(
                        execution[2] if execution is not None else {},
                        model=gateway_models_by_job[trial.job_id][0],
                        judge_model=gateway_models_by_job[trial.job_id][1],
                    )
                    if trial.job_id is not None
                    and trial.job_id in gateway_models_by_job
                    else False
                ),
                agent_uses_gateway_route=agent_job_id in route_facts,
                team_seats=scoring_seats(
                    team_seats_by_job.get(agent_job_id, {}),
                    member_seat_config_map(members.get(trial.trial_id, [])),
                    operator,
                )
                or ({} if trial.trial_id in members else None),
                team_operator=operator,
                team_scoring=launches.get(trial.job_id) if trial.job_id else None,
            )
        except (TypeError, ValueError, OverflowError):
            return UnrecordedReason.RECORD_UNREADABLE

    for trial in trials:
        retry_of_trial_id, source_agent_job_id = (
            lineage_by_job.get(trial.job_id, (None, None))
            if trial.job_id is not None
            else (None, None)
        )
        tier = (
            source_credential_sources.get(source_agent_job_id)
            if source_agent_job_id
            else None
        )
        document = evaluate(trial, retry_of_trial_id, source_agent_job_id, tier)
        old = trial.evaluation_config
        read_digest = trial.evaluation_config_digest
        if (
            old
            and read_digest
            and (trial.job_id in team_ids or reward_agent(trial) == TEAM_HARNESS)
            and (
                old["agent_options"].get("seats")
                or not isinstance(document, tuple)
                or not isinstance(options := document[0].get("agent_options"), dict)
                or not options.get("seats")
            )
        ):
            # Preserve the stored lineup when launch evidence is gone. A regrade's
            # corrected source tier does not change its round.
            retained = dict(old)
            if (
                old["agent_options"].get("launcher") != "package"
                and tier is not None
                and tier != CredentialSource.UNKNOWN
            ):
                retained["credential_source"] = tier.value
            proof = (
                isinstance(document, tuple)
                and document[1] == read_digest
                and isinstance(fresh := document[0].get("judge"), dict)
                and fresh.get("team_public") is True
            )
            retained["judge"] = {**old["judge"], "team_public": proof}
            document = retained, read_digest
        if isinstance(document, UnrecordedReason):
            leave_unresolved(trial, document)
            continue
        if (
            old
            and old.get("agent_options", {}).get("launcher") == "package"
            and old.get("judge", {}).get("team_public") is False
            and old == document[0]
            and read_digest == document[1]
            and trial.evaluation_config_unrecorded is None
        ):
            continue
        if dry_run:
            projected.append(trial.trial_id)
            continue
        updated = await session.scalar(
            sa.update(Trial)
            .where(
                Trial.trial_id == trial.trial_id,
                # Unchanged since read: still empty, or still the stamp being re-proven.
                Trial.evaluation_config_digest.is_not_distinct_from(read_digest),
                Trial.evaluation_config.is_not_distinct_from(old),
                Trial.job_id == trial.job_id,
                Trial.harbor_payload == trial.harbor_payload,
                Trial.credential_source == trial.credential_source,
                Trial.resolved_model_name == trial.resolved_model_name,
            )
            .values(**configuration_columns(document))
            .returning(Trial.trial_id)
        )
        if updated is None:
            raced.append(trial.trial_id)
        else:
            projected.append(trial.trial_id)

    if not dry_run:
        for reason, stopped in list(reasons.items()):
            for trial in stopped:
                # A failed re-proof keeps its record, so it takes no reason beside it.
                if trial.evaluation_config_digest is not None:
                    continue
                # Review finding shown invalid: one compare-and-set per trial, as the
                # record write above has always done, names each raced trial by id;
                # batching waits for a measured slow page (none yet), as the repo's
                # performance-evidence rule requires.
                stamped = await session.scalar(
                    sa.update(Trial)
                    .where(
                        Trial.trial_id == trial.trial_id,
                        # Unchanged since read, as the record write above checks.
                        Trial.evaluation_config.is_(None),
                        Trial.job_id.is_not_distinct_from(trial.job_id),
                        Trial.harbor_payload == trial.harbor_payload
                        if trial.harbor_payload is not None
                        else Trial.harbor_payload.is_(None),
                        Trial.credential_source == trial.credential_source,
                        Trial.resolved_model_name.is_not_distinct_from(
                            trial.resolved_model_name
                        ),
                        Trial.evaluation_config_unrecorded.is_not_distinct_from(
                            trial.evaluation_config_unrecorded
                        ),
                    )
                    .values(evaluation_config_unrecorded=reason.value)
                    .returning(Trial.trial_id)
                )
                if stamped is None:
                    unresolved.remove(trial.trial_id)
                    raced.append(trial.trial_id)
            reasons[reason] = [
                trial for trial in stopped if trial.trial_id not in raced
            ]
            if not reasons[reason]:
                del reasons[reason]
        await session.flush()
    return EvaluationConfigBackfillReport(
        considered=len(trials),
        projected=len(projected),
        unresolved=len(unresolved),
        raced=len(raced),
        projected_trial_ids=projected,
        unresolved_trial_ids=unresolved,
        raced_trial_ids=raced,
        unresolved_reasons={
            reason.value: len(stopped) for reason, stopped in reasons.items()
        },
        last_trial_id=trials[-1].trial_id if trials else None,
        page_exhausted=limit is None or len(trials) < limit,
    )

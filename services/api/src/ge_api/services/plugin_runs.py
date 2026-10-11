"""In-app plugin runs: an admin's settings for each plugin, and the launch that queues
an analysis and the `plugin_run` job that writes it."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget, PluginLaunch
from ge_api.db.tables import (
    Analysis,
    AnalysisJob,
    CompletedRound,
    JobSubmission,
    PluginSettings,
    User,
    UserCredential,
)
from ge_api.schemas import SandboxSelection
from ge_api.services.analyses import (
    AnalysisTargetMissing,
    AnalysisTargetSpec,
    place_round,
    resolve_target,
)
from ge_api.services.authoring import store_task_scaffold
from ge_api.services.credentials import (
    CredentialPreflight,
    CredentialUnusable,
    read_credential,
)
from ge_api.services.harness_releases import freeze_launch_versions
from ge_api.services.jobs import (
    JobSubmissionRefused,
    PluginRunSubject,
    request_job_cancellation,
    submit_task_job,
)
from ge_api.services.platform_spend import may_spend_platform
from ge_api.services.sandbox import resolve_sandbox
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import Settings
from ge_core.harbor.harness_registry import HarnessRegistryView
from ge_core.models.task import ReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.meter import SpendRefused
from ge_core.ports.model_gateway import ModelTarget
from ge_core.ports.runner import RunStatus
from ge_core.run_plugins import (
    PLUGIN_RUN_CONFIG_KEY,
    RUN_TASK_ORG,
    Plugin,
    PluginManifestError,
    load_plugins,
    plugin,
    run_task,
)

PLUGIN_RUN_KIND = "plugin_run"
#: A plugin run is a hosted job: the app runs it on GCP Batch, never a laptop lane.
PLUGIN_RUN_LANE = "gcpbatch"


class PluginRunRefused(RuntimeError):
    """The launch cannot run; `code` is what a launch control shows."""

    def __init__(self, message: str, *, code: str) -> None:
        """A refusal saying *message*, with the *code* the control maps to a repair."""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class LaunchOptions:
    """What a launch control may offer the caller for one plugin."""

    plugin: str
    version: str
    targets: tuple[str, ...]
    refusal: str | None


def load(settings: Settings, name: str) -> Plugin:
    """The shipped plugin called *name*."""
    if settings.plugins_root is None:
        raise PluginRunRefused(
            "this deployment ships no plugins", code="unknown_plugin"
        )
    try:
        return plugin(name, settings.plugins_root)
    except PluginManifestError as exc:
        raise PluginRunRefused(str(exc), code="unknown_plugin") from exc


def _refusal(row: PluginSettings | None, principal: Principal) -> str | None:
    """Why *principal* may not launch under *row*; None when they may."""
    launch = row.launch if row is not None else PluginLaunch.EVERYONE
    if launch == PluginLaunch.OFF:
        return "off"
    if launch == PluginLaunch.ADMINS and not principal.is_admin:
        return "admins_only"
    if row is None or not (
        row.agent and row.model and (row.credential_id or row.gateway)
    ):
        return "not_set_up"
    return None


logger = logging.getLogger(__name__)

#: What a launcher hears about an unusable analysis credential they do not own.
_UNUSABLE = "the analysis credential is not usable; an admin must replace it"
#: What a launcher hears when the run itself is refused; admins see the reason.
_NOT_LAUNCHED = "the analysis run could not be launched; ask an admin"

_REFUSALS = {
    "off": "an admin has switched this plugin off",
    "admins_only": "an admin has limited this plugin to admins",
    "not_set_up": "an admin has not chosen this plugin's agent, model and credential",
}


async def launch_options(
    session: AsyncSession, settings: Settings, principal: Principal, name: str
) -> LaunchOptions:
    """The plugin's targets, and why *principal* may not launch it, if they may not."""
    found = load(settings, name)
    row = await session.get(PluginSettings, name)
    return LaunchOptions(
        found.name, found.version, found.targets, _refusal(row, principal)
    )


async def save_settings(
    session: AsyncSession,
    settings: Settings,
    principal: Principal,
    name: str,
    *,
    launch: PluginLaunch,
    pick: PluginPick,
) -> PluginSettings:
    """An admin's settings for *name*; the credential must be their own, since runs
    are submitted as its owner."""
    credential_id = pick.credential_id
    load(settings, name)
    if credential_id is not None:
        await read_credential(
            session, credential_id=credential_id, user_id=principal.user_id
        )
    row = await session.get(PluginSettings, name, with_for_update=True)
    if row is None:
        row = PluginSettings(plugin=name)
        session.add(row)
    row.launch = launch
    row.agent = pick.agent
    row.model = pick.model
    row.credential_id = credential_id
    row.gateway = pick.gateway
    row.agent_options = dict(pick.agent_options)
    row.harness_version = pick.harness_version
    row.compaction = pick.compaction
    row.exact = pick.exact
    row.picked_model = pick.picked_model
    row.updated_by = principal.user_id
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return row


@dataclass(frozen=True)
class PluginPick:
    """The run form's one-target pick an admin saves for a plugin, in `POST /jobs`
    terms: harness, model id, its route, and its launch options."""

    agent: str | None
    model: str | None
    credential_id: UUID | None
    gateway: str | None = None
    agent_options: Mapping[str, Any] = field(default_factory=dict)
    harness_version: str | None = None
    compaction: bool | None = None
    exact: bool = False
    picked_model: str | None = None


@dataclass(frozen=True)
class _RunTask:
    """A plugin run's generated task as lane admission reads it: stored, unpublished."""

    archive_digest: str
    org: str = RUN_TASK_ORG
    task_id: UUID | None = None
    state: ReviewState = ReviewState.DRAFT


def _target_ids(spec: AnalysisTargetSpec) -> list[str]:
    """The ids the plugin's instruction names for *spec*."""
    if spec.kind is AnalysisTarget.ROUND:
        return [str(spec.round_id)]
    if spec.kind is AnalysisTarget.RUN_GROUP:
        return [str(spec.group_id)]
    return [str(job_id) for job_id in spec.job_ids]


async def launch_plugin_run(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    spec: AnalysisTargetSpec,
    principal: Principal,
    name: str,
    *,
    catalogs: ModelCatalogService | None,
    harness_registry: HarnessRegistryView | None,
) -> Analysis:
    """Queue one run of plugin *name* over *spec* on the admin's saved pick, through the
    job builder an ordinary run uses; the same target still running is returned."""
    found = load(services.settings, name)
    if spec.kind.value not in found.targets:
        raise PluginRunRefused(
            f"{name} does not read a {spec.kind.value}", code="unsupported_target"
        )
    row = await session.get(PluginSettings, name)
    refusal = _refusal(row, principal)
    if refusal is not None:
        raise PluginRunRefused(_REFUSALS[refusal], code=refusal)
    assert row is not None and row.agent and row.model
    if spec.kind is AnalysisTarget.ROUND and not (
        principal.is_admin or principal.role is Role.CONTRIBUTOR
    ):
        # The report lands on the round's leaderboard, as a contributor's upload does.
        raise PluginRunRefused(
            "analyzing a round requires the contributor role", code="forbidden"
        )
    try:
        target = await resolve_target(session, spec, principal)
    except AnalysisTargetMissing as exc:
        raise PluginRunRefused(str(exc), code="target_missing") from exc
    payer = await _payer(session, row)
    active = await _active_launch(session, spec, principal, found.name)
    if active is not None:
        return active
    analysis_id = uuid4()
    instruction = found.instruction(spec.kind.value, _target_ids(spec), model=row.model)
    stored, _ = await store_task_scaffold(
        services.storage, run_task(found, f"{found.name}-{analysis_id}", instruction)
    )
    try:
        environment, sandbox = await resolve_sandbox(
            SandboxSelection(provider=PLUGIN_RUN_LANE),
            settings=services.settings,
            storage=services.storage,
            task=_RunTask(archive_digest=stored.digest),
            session=session,
        )
    except JobSubmissionRefused as exc:
        raise PluginRunRefused(str(exc), code="not_configured") from exc
    # Review (Codex security, PR 827), the principal's call: the agent holds the admin's
    # credential while reading launcher-written artifacts; on this internal platform
    # that is accepted with the settings-page warning, launch open to everyone.
    try:
        job = await _submit(
            session,
            services,
            api,
            row,
            payer,
            catalogs,
            harness_registry,
            PluginRunSubject(
                archive_digest=stored.digest,
                kind=PLUGIN_RUN_KIND,
                marker={
                    PLUGIN_RUN_CONFIG_KEY: {
                        "plugin": found.name,
                        "version": found.version,
                    }
                },
            ),
            environment=environment,
            sandbox=sandbox,
        )
    except CredentialUnusable as exc:
        # The launcher does not own the credential: a fixed message, the detail logged.
        logger.warning("plugin run credential preflight refused: %s", exc)
        raise PluginRunRefused(_UNUSABLE, code="credential_unusable") from exc
    except SpendRefused as exc:
        # The figures are the payer's balance, so the launcher sees the refusal only.
        raise PluginRunRefused(
            "the analysis credential's owner is over their spend ceiling",
            code="spend_ceiling",
        ) from exc
    except JobSubmissionRefused as exc:
        # The ordinary run's refusals can name the admin's credential: admins only.
        logger.warning("plugin run submission refused: %s", exc)
        raise PluginRunRefused(
            str(exc) if principal.is_admin else _NOT_LAUNCHED, code="launch_refused"
        ) from exc
    analysis = Analysis(
        analysis_id=analysis_id,
        target_kind=spec.kind,
        group_id=spec.group_id,
        producer=f"{found.name}@{found.version}",
        model=row.model,
        agent=row.agent,
        submitted_by=principal.user_id,
        status=AnalysisStatus.QUEUED,
        job_id=job.job_id,
    )
    if isinstance(target, CompletedRound):
        place_round(analysis, target, None)
    session.add(analysis)
    await session.flush()
    session.add_all(
        AnalysisJob(analysis_id=analysis_id, job_id=job_id) for job_id in spec.job_ids
    )
    await session.flush()
    return analysis


async def _payer(session: AsyncSession, row: PluginSettings) -> str:
    """Who a run is submitted as: the saved credential's owner, or for a gateway
    route the admin who saved it."""
    if row.credential_id is not None:
        credential = await session.get(UserCredential, row.credential_id)
        if credential is not None:
            return credential.user_id
    elif row.gateway is not None and row.updated_by is not None:
        return row.updated_by
    raise PluginRunRefused(_REFUSALS["not_set_up"], code="not_set_up")


async def _submit(
    session: AsyncSession,
    services: Services,
    api: ApiSettings,
    row: PluginSettings,
    payer: str,
    catalogs: ModelCatalogService | None,
    harness_registry: HarnessRegistryView | None,
    subject: PluginRunSubject,
    *,
    environment: str,
    sandbox: dict[str, Any],
) -> JobSubmission:
    """The run of *row*'s pick, made by `submit_task_job` as `POST /jobs` makes one
    exact target, submitted as *payer*."""
    assert row.agent and row.model
    picked = {row.agent: row.harness_version} if row.harness_version else {}
    versions = await freeze_launch_versions(
        session,
        targets=[row.agent] if row.exact or row.gateway else [],
        agents=[] if row.exact or row.gateway else [row.agent],
        requested=picked,
        enabled=services.settings.harness_versions_enabled,
        refusal=JobSubmissionRefused,
    )
    role = await session.scalar(sa.select(User.role).where(User.user_id == payer))
    gateway = row.gateway == "litellm"
    exact = row.exact or gateway
    return await submit_task_job(
        session,
        subject,
        meter=services.meter,
        model_catalogs=api.credential_model_catalogs,
        # As the run form sends it: one exact target (OpenRouter or gateway routes),
        # else the agent and the catalog's Harbor model name (a native sign-in).
        agents=[] if exact else [row.agent],
        models=None if exact else [row.model],
        targets=[ModelTarget(row.agent, row.model)] if exact else None,
        model_gateway=services.model_gateway,
        platform_gateway=services.gateway_route_lifecycle if gateway else None,
        harness_registry=harness_registry,
        catalogs=catalogs,
        credential_id=row.credential_id,
        credential_preflight=CredentialPreflight(
            session,
            services.secrets,
            user_id=payer,
            enabled=services.settings.secrets.live_probe,
        ),
        agent_options=row.agent_options or None,
        compaction=(
            {row.agent: row.compaction} if row.compaction is not None else None
        ),
        harness_versions=versions,
        picked_harnesses=frozenset(picked),
        submitted_by=payer,
        environment=environment,
        environment_kwargs=sandbox,
        max_attempts=1,
        estimated_tokens_per_trial=api.job_estimated_tokens_per_trial,
        blended_usd_per_million_tokens=api.job_blended_usd_per_million_tokens,
        cheaperinference_byok_enabled=services.settings.cheaperinference_byok_enabled,
        may_spend_platform=may_spend_platform(
            Principal(user_id=payer, role=role or Role.CONTRIBUTOR), services.settings
        ),
    )


async def _active_launch(
    session: AsyncSession, spec: AnalysisTargetSpec, principal: Principal, name: str
) -> Analysis | None:
    """The caller's running, uncancelled launch of plugin *name* on exactly *spec*,
    locked so two clicks cannot both start one; a second click returns it."""
    # Review (Sonnet, 2026-10-11), by design: no per-user or global cap on runs. The
    # principal chose uncapped launches (a whole run analyzes the whole run); the admin
    # who pays limits spend with the launch switch (everyone, admins, off) and their
    # ceiling, and each launcher's analysis is their own, so de-dup stays per launcher.
    named = spec.round_id or spec.group_id or ",".join(sorted(map(str, spec.job_ids)))
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"plugin-run:{name}:{principal.user_id}:{spec.kind}:{named}"},
    )
    candidates = await session.scalars(
        sa.select(Analysis)
        .join(JobSubmission, JobSubmission.job_id == Analysis.job_id)
        .where(
            Analysis.producer.startswith(f"{name}@"),
            Analysis.submitted_by == principal.user_id,
            Analysis.target_kind == spec.kind,
            Analysis.round_id.is_not_distinct_from(spec.round_id),
            Analysis.group_id.is_not_distinct_from(spec.group_id),
            JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
            JobSubmission.cancel_requested_at.is_(None),
        )
        .order_by(Analysis.created_at.desc())
    )
    for row in candidates:
        jobs = await session.scalars(
            sa.select(AnalysisJob.job_id).where(
                AnalysisJob.analysis_id == row.analysis_id
            )
        )
        if set(jobs) == set(spec.job_ids):
            return row
    return None


async def plugin_settings(
    session: AsyncSession, settings: Settings
) -> list[tuple[Plugin, PluginSettings | None]]:
    """Every shipped plugin with its admin settings, None for one never saved."""
    if settings.plugins_root is None:
        return []
    found = load_plugins(settings.plugins_root)
    rows = {
        row.plugin: row
        for row in await session.scalars(
            sa.select(PluginSettings).where(
                PluginSettings.plugin.in_([item.name for item in found])
            )
        )
    }
    return [(item, rows.get(item.name)) for item in found]


async def cancel_plugin_run(
    session: AsyncSession, analysis: Analysis, principal: Principal
) -> Analysis:
    """Stop the run writing *analysis*, for its launcher or an admin; the worker
    cancels the lane's machine and files the analysis as cancelled."""
    if not (principal.is_admin or analysis.submitted_by == principal.user_id):
        raise PluginRunRefused("only its launcher may cancel a run", code="forbidden")
    if analysis.job_id is None or analysis.status != AnalysisStatus.QUEUED:
        raise PluginRunRefused("this analysis is not running", code="not_running")
    job = await session.scalar(
        sa.select(JobSubmission)
        .where(JobSubmission.job_id == analysis.job_id)
        .with_for_update()
    )
    if job is None:
        raise PluginRunRefused("this analysis is not running", code="not_running")
    await request_job_cancellation(session, job)
    return analysis

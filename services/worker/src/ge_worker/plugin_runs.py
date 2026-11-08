"""Activities of `PluginRunWorkflow`: stage a queued analysis's inputs, start its Cloud
Run execution with the admin's credential in a per-run secret, follow it, file it."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, TypeGuard
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from google.api_core.exceptions import NotFound
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError, CancelledError
from temporalio.service import RPCError

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    DeletedAnalysisRun,
    PluginRunGatewayRoute,
    UserCredential,
)
from ge_api.plugin_inputs import (
    RunReads,
    bind_recorded_round,
    owner_only_inputs,
    public_inputs,
    stage_plugin_run,
    staging_target,
)
from ge_api.plugin_result_files import read_plugin_result
from ge_api.services.analysis_findings import keep_findings
from ge_api.services.analysis_usage import retain_final_usage
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialUnusable,
    credential_health,
    preflight_lead,
    publish_rotated_sign_in,
    record_credential_use,
    refresh_subscription_credential_if_due,
    resolve_gateway_api_key,
)
from ge_api.services.deleted_analysis_trees import remember_deleted_analysis_trees
from ge_api.services.gateway_login_models import ensure_login_model
from ge_api.services.jobs import JobSubmissionRefused, admit_own_key_price
from ge_api.services.plugin_results import file_plugin_result
from ge_api.services.plugin_runs import (
    parties_active,
    queued_run_refusal,
    route_price,
)
from ge_api.services.skill_refinement import announce_run, collect_run
from ge_core.adapters.cheaperinference_catalog import cheaperinference_price_is_fresh
from ge_core.adapters.cloud_run_jobs import (
    ExecutionListing,
    ExecutionState,
    ExecutionView,
    LaunchRecorder,
)
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.cli_listing import listing_row, rotation_of
from ge_core.config import get_settings
from ge_core.gcp_batch.objects import NamedObjectStore
from ge_core.models.credential import RUNNABLE_HEALTH, CredentialKind, agent_secret
from ge_core.models.model_providers import litellm_byok_provider
from ge_core.models.provider_upstreams import provider_upstream
from ge_core.pinned_clis import pinned_cli
from ge_core.plugin_exec import (
    ORDER_ENV,
    PluginOrder,
    execution_timeout,
    run_files,
)
from ge_core.plugin_exec import (
    CredentialKind as RunCredential,
)
from ge_core.ports.gateway_route import (
    GatewayRoute,
    GatewayRouteLifecycle,
    GatewayRouteRequest,
    GatewayRuntime,
)
from ge_core.ports.secrets import SecretNotFound, SecretStore
from ge_core.ports.storage import ObjectStorage
from ge_core.run_plugins import Plugin, plugin, plugin_run_workflow_id, plugins_root
from ge_core.scrubber import scrub
from ge_core.storage_stream import CorruptObject
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.metering import (
    close_cloud_run,
    cloud_run_recorder,
    plugin_run_attempt_key,
)

logger = logging.getLogger(__name__)

#: Every run's secret is `ge-plugin-<analysis_id>`; the sweep removes leftovers by it.
SECRET_PREFIX = "ge-plugin-"
#: Queued plugin analyses the dispatcher starts per pass.
_PASS_LIMIT = 200
#: Why a run fails on a worker that names no plugin job.
_NO_JOB = "this deployment has no plugin run job (GE_WORKER_PLUGIN_RUN_PROJECT)"
#: A launched plugin analysis no workflow has started yet.
_UNSTARTED = (
    Analysis.status == AnalysisStatus.QUEUED,
    Analysis.agent.is_not(None),
    Analysis.execution.is_(None),
)
STARTED_FAILURE = "PluginRunStarted"
STARTED_CANCELLED = "PluginRunStartedCancelled"

_KINDS = {
    CredentialKind.OAUTH_SUBSCRIPTION: RunCredential.SIGNIN,
    CredentialKind.API_KEY: RunCredential.API_KEY,
}


class _Jobs(ExecutionListing, Protocol):
    """The part of `CloudRunJobs` a run and the reconcile use."""

    async def run(
        self, env: dict[str, str], *, timeout_seconds: int, record: LaunchRecorder
    ) -> str:
        """Record the launch, then start one execution; its name."""
        ...

    async def get(self, name: str) -> ExecutionView | None:
        """One execution as it stands."""
        ...

    async def cancel(self, name: str) -> None:
        """Stop one execution."""
        ...


class _Secrets(Protocol):
    """The part of `GoogleSecretClient` a run uses."""

    async def ensure_secret(
        self,
        secret_id: str,
        payload: bytes,
        *,
        accessor: str,
        labels: dict[str, str],
        allow_version_add: bool = False,
    ) -> str:
        """Create the secret readable by *accessor*; its version's name."""
        ...

    async def read_secret_version(self, name: str) -> bytes:
        """One version's payload."""
        ...

    async def delete_secret(self, secret_id: str) -> None:
        """Remove the secret; gone already is fine."""
        ...


class Launched(BaseModel):
    """What the workflow keeps of a started run: the execution and the secret version
    it was handed, and the credential ref that secret came from."""

    execution: str
    secret_version: str
    secret_ref: str


class Seen(BaseModel):
    """One look at a run: where its execution stands, and why it failed."""

    state: ExecutionState
    message: str | None = None


STAGE_WAIT = "wait:analyses"


@dataclass(frozen=True)
class PluginRunDeps:
    """Everything a plugin run touches, built once per worker."""

    sessions: async_sessionmaker[AsyncSession]
    reads: RunReads
    store: SecretStore
    storage: ObjectStorage
    jobs: _Jobs
    secrets: _Secrets
    named: NamedObjectStore
    job_account: str
    cas_bucket: str
    cas_project: str
    secret_project: str
    #: Mints and revokes a gateway-routed run's key; None where no gateway is set up.
    gateway: GatewayRouteLifecycle | None = None
    #: The operator's switch for user-funded gateway routing, as jobs read it.
    byok_enabled: bool = False
    #: Prices a route again when its frozen price is older than admission allows.
    catalogs: ModelCatalogService | None = None


class PluginRunActivities:
    """`PluginRunWorkflow`'s steps, on the control queue."""

    def __init__(
        self,
        deps: PluginRunDeps | None,
        client: Client | None = None,
        task_queue: str | None = None,
        sessions: async_sessionmaker[AsyncSession] | None = None,
        deployment: str | None = None,
    ) -> None:
        """*deps* is None when this stack names no plugin job, and its queued runs fail
        through *sessions*; only *deployment*'s own analyses are started or failed."""
        self._deps = deps
        self._client = client
        self._task_queue = task_queue
        self._sessions = sessions
        self._deployment = deployment or get_settings().deployment

    def _owns(self, analysis: Analysis | None) -> TypeGuard[Analysis]:
        """Whether *analysis* is queued and this stack's to run; an unclaimed row not
        yet launched becomes this stack's here (the caller holds its row lock)."""
        if analysis is not None and analysis.deployment is None:
            if analysis.execution is not None:
                return False  # launched before the upgrade: its own workflow follows it
            analysis.deployment = self._deployment
        return (
            analysis is not None
            and analysis.status == AnalysisStatus.QUEUED
            and analysis.deployment == self._deployment
        )

    def _unstarted(self) -> tuple[sa.ColumnElement[bool], ...]:
        """Queued plugin analyses this stack launched and has not started yet."""
        return (*_UNSTARTED, Analysis.deployment == self._deployment)

    def _ready(self) -> PluginRunDeps:
        """The deps, or the reason a run cannot start here."""
        if self._deps is None:
            raise PluginRunUnavailable(_NO_JOB)
        return self._deps

    @activity.defn(name="dispatch_start_plugin_runs")
    async def start_workflows(self) -> int:
        """Start a workflow for each queued plugin analysis not yet started; a repeat
        start finds the one already running."""
        if self._deps is None:
            await self._fail_unrunnable()
            return 0
        if self._client is None:
            return 0
        async with self._deps.sessions() as session, session.begin():
            # A row an older API wrote has no owner: the first worker to look claims it.
            await session.execute(
                sa.update(Analysis)
                .where(*_UNSTARTED, Analysis.deployment.is_(None))
                .values(deployment=self._deployment)
            )
        async with self._deps.sessions() as session:
            ids = list(
                await session.scalars(
                    sa.select(Analysis.analysis_id)
                    .where(*self._unstarted())
                    .order_by(Analysis.created_at)
                    .limit(_PASS_LIMIT)
                )
            )
        started = 0
        for analysis_id in ids:
            try:
                await self._client.start_workflow(
                    "PluginRunWorkflow",
                    str(analysis_id),
                    id=plugin_run_workflow_id(analysis_id),
                    task_queue=self._task_queue or "",
                    id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
                )
                started += 1
            except RPCError as exc:
                logger.warning(
                    "start plugin run %s failed: %s", analysis_id, scrub(str(exc))
                )
        return started

    async def _fail_unrunnable(self) -> None:
        """Fail every unstarted plugin analysis: this deployment cannot run one."""
        if self._sessions is None:
            return
        async with self._sessions() as session, session.begin():
            await session.execute(
                sa.update(Analysis)
                .where(*self._unstarted())
                .values(
                    status=AnalysisStatus.FAILED,
                    error=_NO_JOB,
                    ended_at=datetime.now(UTC),
                )
            )

    @activity.defn(name="plugin_run_stage")
    async def stage(self, analysis_id: str, deadline: str | None = None) -> str:
        """`_stage`, with a refusal raised as non-retryable: the run fails on its first
        attempt with the refusal's own message, while a fault retries."""
        try:
            return await self._stage(analysis_id, deadline)
        except Exception as exc:
            if _refusal(exc):
                raise ApplicationError(
                    str(exc), type=type(exc).__name__, non_retryable=True
                ) from exc
            raise

    async def _stage(self, analysis_id: str, deadline: str | None) -> str:
        """Record the target's inputs and publish the skill with them; "" when the
        analysis is no longer queued. A comparison still waiting on its sources
        records *deadline* as its look, unless an earlier one is already set."""
        async with heartbeating():
            deps = self._ready()
            async with deps.sessions() as session, session.begin():
                analysis = await session.get(
                    Analysis, UUID(analysis_id), with_for_update=True
                )
                if not self._owns(analysis):
                    return ""
                found = _plugin(analysis)
                # Staging reads as the launcher, under the same rules as launch.
                refusal = await queued_run_refusal(session, analysis, found.name)
                if refusal is not None:
                    raise PluginRunUnavailable(refusal)
                target = await staging_target(session, analysis)
                if analysis.target_kind == AnalysisTarget.COMPARISON:
                    sources = list(
                        await session.scalars(
                            sa.select(Analysis).where(
                                Analysis.analysis_id.in_(target.spec.analysis_ids)
                            )
                        )
                    )
                    if len(sources) != len(target.spec.analysis_ids) or any(
                        s.status in (AnalysisStatus.FAILED, AnalysisStatus.CANCELLED)
                        for s in sources
                    ):
                        raise PluginRunUnavailable(
                            "a source analysis failed or was cancelled; "
                            "retry that source and create a new comparison"
                        )
                    if any(s.status == AnalysisStatus.QUEUED for s in sources):
                        if deadline is not None:
                            # In this row-locked transaction: a source that ends after
                            # the read above sets its look only once this commits.
                            due = datetime.fromisoformat(deadline)
                            await session.execute(
                                sa.update(Analysis)
                                .where(Analysis.analysis_id == UUID(analysis_id))
                                .values(
                                    look_at=sa.func.least(
                                        sa.func.coalesce(Analysis.look_at, due), due
                                    )
                                )
                            )
                        return STAGE_WAIT
            # No transaction is held while the inputs are read and uploaded.
            skill, recorded = await stage_plugin_run(
                target, found, sessionmaker=deps.sessions, reads=deps.reads
            )
            async with deps.sessions() as session, session.begin():
                analysis = await session.get(Analysis, UUID(analysis_id))
                if not self._owns(analysis):
                    return ""
                bind_recorded_round(analysis, recorded)
                analysis.owner_only = analysis.owner_only or await owner_only_inputs(
                    session, recorded
                )
                if analysis.target_kind == AnalysisTarget.ROUND:
                    analysis.public_inputs = (
                        analysis.public_inputs
                        and await public_inputs(
                            session, recorded, analysis.submitted_by
                        )
                    )
                analysis.producer = f"{found.name}@{found.version}"
            return skill

    @activity.defn(name="plugin_run_launch")
    async def launch(self, analysis_id: str, skill: str) -> Launched:
        """Write the admin's credential to the run's secret and start the execution;
        an empty `Launched` when the analysis was cancelled meanwhile."""
        deps = self._ready()
        async with deps.sessions() as session, session.begin():
            analysis = await session.get(
                Analysis, UUID(analysis_id), with_for_update=True
            )
            if not self._owns(analysis):
                return Launched(execution="", secret_version="", secret_ref="")
            found = _plugin(analysis)
            launcher, feature = analysis.submitted_by, found.name
            if f"{found.name}@{found.version}" != analysis.producer:
                # A deploy between staging and launch: the skill is the older version's.
                raise PluginRunUnavailable(
                    f"{analysis.producer} staged this run; this deployment ships"
                    f" {found.version}, so launch it again"
                )
            # The pick frozen at the click runs if the launch's rules still allow.
            refusal = await queued_run_refusal(session, analysis, found.name)
            if refusal is not None or not analysis.agent:
                raise PluginRunUnavailable(refusal or "the run names no CLI")
            cli = pinned_cli(analysis.agent)
            if cli is None or cli.run is None:
                raise PluginRunUnavailable(f"{analysis.agent} cannot run plugins")
            credential = await session.get(UserCredential, analysis.credential_id)
            if (
                credential is None
                or credential.kind not in _KINDS
                or credential_health(credential) not in RUNNABLE_HEALTH
            ):
                raise PluginRunUnavailable("the plugin's credential is not usable")
            # As principal resolution reads them: suspended or deleted refuses.
            if not await parties_active(
                session, analysis.submitted_by, credential.user_id
            ):
                raise PluginRunUnavailable("the run's launcher or payer is suspended")
            if (credential.provider, credential.kind) in REFRESHABLE:
                await refresh_subscription_credential_if_due(
                    session,
                    deps.store,
                    credential_id=credential.credential_id,
                    user_id=credential.user_id,
                    # Review (PR 1235), shown not to occur: 75 recorded plugin runs
                    # took at most 40 minutes (median 11), so the provider's lead
                    # (grok: 5 of its token's 6 hours) covers a run with room to spare.
                    within=preflight_lead(credential),
                )
            secret_ref = credential.secret_ref
            provider, kind = credential.provider, credential.kind
            credential_id = credential.credential_id
            route = await session.get(
                PluginRunGatewayRoute, analysis.analysis_id, with_for_update=True
            )
            if kind is CredentialKind.API_KEY and route is None:
                raise PluginRunUnavailable(NO_ROUTE)
            # Review (PR 1614), shown not to occur: a launch failing after the mint
            # still reaches `plugin_run_finish` (the workflow's `finally`), which
            # revokes by alias when no token was saved; a failed revoke is retried.
            # Minting under this lock, as jobs' `_gateway_runtime` does, stops a twin.
            runtime = (
                await activate_gateway(deps, session, route, payer=credential.user_id)
                if route is not None
                else None
            )
            order_fields: dict[str, Any] = {
                "analysis_id": analysis.analysis_id,
                "plugin": found.name,
                "version": found.version,
                "target": analysis.target_kind,
                "target_ids": _target_ids(analysis, await _job_ids(session, analysis)),
                "skill": skill,
                "cli": analysis.agent,
                "model": analysis.picked_model or analysis.model or "",
                "effort": analysis.effort,
                "credential": _KINDS[credential.kind],
                "gateway_base_url": runtime.base_url if runtime is not None else None,
            }
            timeout = execution_timeout(found)
        # No transaction is held across the Secret Manager and Cloud Run calls.
        async with deps.sessions() as session, session.begin():
            await record_credential_use(session, credential_id)
        # The CLI gets what a trial gets: grok's session without its refresh token.
        if runtime is not None:
            # The CLI holds the run's gateway key; the stored key stays at the gateway.
            secret = runtime.key
        else:
            stored = await deps.store.get(secret_ref)
            secret = agent_secret(cli.run, provider, kind, stored)
        version = await deps.secrets.ensure_secret(
            f"{SECRET_PREFIX}{analysis_id}",
            secret.encode(),
            accessor=deps.job_account,
            labels={"ge-plugin-run": analysis_id},
            allow_version_add=True,
        )
        order = PluginOrder(
            **order_fields,
            secret_version=version,
            cas_bucket=deps.cas_bucket,
            cas_project=deps.cas_project,
        )
        # Review (PR 827), edge case: a lost `:run` response leaves an execution nothing
        # records. Launch is tried once and the failure path deletes the run's secret,
        # so one that has not read it yet exits with no sign-in; matching executions by
        # label would add a reconcile path for that rare case.
        execution = await deps.jobs.run(
            # A direct run leaves the gateway field out, so an image older than it
            # (which forbids unknown fields) still reads the order during a rollout.
            {ORDER_ENV: order.model_dump_json(exclude=_unset_gateway(order))},
            timeout_seconds=timeout,
            record=cloud_run_recorder(
                deps.sessions,
                attempt_key=plugin_run_attempt_key(analysis_id),
                user_id=launcher,
                feature=feature,
                subject_kind="analysis",
                subject_id=analysis_id,
            ),
        )
        try:
            async with deps.sessions() as session, session.begin():
                analysis = await session.get(
                    Analysis, UUID(analysis_id), with_for_update=True
                )
                if analysis is None:
                    deleted = await session.get(
                        DeletedAnalysisRun, UUID(analysis_id), with_for_update=True
                    )
                    if deleted is not None and deleted.execution is None:
                        deleted.execution = execution
                else:
                    # A cancelled run still needs its handle for polling and cleanup.
                    analysis.execution = execution
                    analysis.started_at = datetime.now(UTC)
            if analysis is None:
                # Persist the recovery handle before cancellation can fail.
                await deps.jobs.cancel(execution)
            else:
                await _announce_launch(deps, analysis_id)
        except BaseException as exc:
            message = str(exc)
            recovery = Launched(
                execution=execution, secret_version=version, secret_ref=secret_ref
            ).model_dump()
            failure_type = (
                STARTED_CANCELLED
                if isinstance(exc, (asyncio.CancelledError, CancelledError))
                else STARTED_FAILURE
            )
            try:
                await deps.jobs.cancel(execution)
            except BaseException as cancel_exc:
                message += f"; cancellation failed: {cancel_exc}"
                if isinstance(cancel_exc, (asyncio.CancelledError, CancelledError)):
                    failure_type = STARTED_CANCELLED
            raise ApplicationError(
                message, recovery, type=failure_type, non_retryable=True
            ) from exc
        return Launched(
            execution=execution, secret_version=version, secret_ref=secret_ref
        )

    @activity.defn(name="plugin_run_poll")
    async def poll(self, analysis_id: str, execution: str) -> Seen:
        """One look at the execution; a run filed or cancelled, or whose launcher
        or payer is suspended or deleted since it started, is stopped here."""
        deps = self._ready()
        async with deps.sessions() as session, session.begin():
            row = (
                await session.execute(
                    sa.select(
                        Analysis.status, Analysis.submitted_by, UserCredential.user_id
                    )
                    .outerjoin(
                        UserCredential,
                        UserCredential.credential_id == Analysis.credential_id,
                    )
                    .where(Analysis.analysis_id == UUID(analysis_id))
                )
            ).first()
            # As launch reads them: a deletion tombstone stops the run it paid for, and
            # the analysis is cancelled as a revoke cancels it, so no late report files.
            gone = row is None or not await parties_active(
                session, row.submitted_by, row.user_id
            )
            if row is not None and gone and row.status == AnalysisStatus.QUEUED:
                await session.execute(
                    sa.update(Analysis)
                    .where(
                        Analysis.analysis_id == UUID(analysis_id),
                        Analysis.status == AnalysisStatus.QUEUED,
                    )
                    .values(status=AnalysisStatus.CANCELLED, ended_at=datetime.now(UTC))
                )
            # A filed analysis has no running execution left spending on it.
            stop = row is None or gone or row.status != AnalysisStatus.QUEUED
        view = await deps.jobs.get(execution)
        if view is None:
            return Seen(state=ExecutionState.FAILED, message="the execution is gone")
        if stop and view.state is ExecutionState.RUNNING:
            # No event reaches a row past `queued`: `finish` waits out the stop.
            await deps.jobs.cancel(execution)
            return Seen(state=ExecutionState.CANCELLED)
        return Seen(state=view.state, message=view.message)

    @activity.defn(name="plugin_run_finish")
    async def finish(
        self,
        analysis_id: str,
        seen: Seen,
        launched: Launched | None = None,
    ) -> None:
        """File the result and publish rotations before deleting the run secret;
        failed attempts retain it for retry."""
        deps = self._ready()
        async with deps.sessions() as session:
            owner = await session.scalar(
                sa.select(Analysis.deployment)
                .where(Analysis.analysis_id == UUID(analysis_id))
                .union_all(
                    sa.select(DeletedAnalysisRun.deployment).where(
                        DeletedAnalysisRun.analysis_id == UUID(analysis_id)
                    )
                )
            )
        if owner is not None and owner != self._deployment:
            # Another stack owns this run: stop only an execution this workflow started.
            # Review note (PR 1048): no usage close here; the attempt key is per
            # analysis, so the owning stack's finish closes it from the run it made.
            if launched is not None and launched.execution:
                await deps.jobs.cancel(launched.execution)
            return
        completed = False
        try:
            execution = launched.execution if launched is not None else ""
            if not execution:
                # A launch that died before returning still recorded its execution.
                async with deps.sessions() as session:
                    execution = (
                        await session.scalar(
                            sa.select(Analysis.execution)
                            .where(Analysis.analysis_id == UUID(analysis_id))
                            .union_all(
                                sa.select(DeletedAnalysisRun.execution).where(
                                    DeletedAnalysisRun.analysis_id == UUID(analysis_id)
                                )
                            )
                        )
                        or ""
                    )
            if execution and seen.state is not ExecutionState.SUCCEEDED:
                # Stop it before its secret goes, with no look first (looking may be
                # what failed); cancelling an execution that already ended is a no-op.
                await deps.jobs.cancel(execution)
                stopped = await deps.jobs.get(execution)
                if stopped is not None and stopped.state is ExecutionState.RUNNING:
                    raise RuntimeError(
                        "plugin execution is still stopping; retry finish"
                    )
            # The execution has stopped, so its gateway key is done: a rotation or
            # filing failure below retries finish but never keeps the key alive.
            await release_gateway(deps, analysis_id)
            # Closed before any delete path below: usage outlives the analysis (R20).
            await close_cloud_run(
                deps.sessions, deps.jobs, plugin_run_attempt_key(analysis_id), execution
            )
            async with deps.sessions() as session:
                kept = await session.scalar(
                    sa.select(Analysis.analysis_id).where(
                        Analysis.analysis_id == UUID(analysis_id)
                    )
                )
            if launched is not None and launched.secret_version:
                await _publish_rotation(deps, analysis_id, launched)
            result = await read_plugin_result(deps.named, UUID(analysis_id))
            if kept is None:
                # Deleted while it ran: drop anything the run uploaded after the delete.
                if result is not None:
                    async with deps.sessions() as session, session.begin():
                        if result.report:
                            await remember_deleted_analysis_trees(
                                session, {result.report}
                            )
                        await retain_final_usage(
                            session, UUID(analysis_id), result.usage
                        )
                await deps.named.delete_prefix(run_files(UUID(analysis_id)))
                completed = True
                return
            async with deps.sessions() as session, session.begin():
                await file_plugin_result(
                    session,
                    deps.storage,
                    UUID(analysis_id),
                    state=seen.state,
                    message=seen.message,
                    result=result,
                )
            completed = True
        finally:
            if completed:
                await deps.secrets.delete_secret(f"{SECRET_PREFIX}{analysis_id}")
        await keep_findings(deps.sessions, deps.storage, UUID(analysis_id))
        await _collect_refinement(deps, analysis_id)

    def all(self) -> list[Any]:
        """The activities the control worker registers."""
        return [self.start_workflows, self.stage, self.launch, self.poll, self.finish]


async def activate_gateway(
    deps: PluginRunDeps,
    session: AsyncSession,
    route: PluginRunGatewayRoute,
    *,
    payer: str,
) -> GatewayRuntime:
    """Write the payer's login entry if its key or price moved, then mint the run's
    key, which serves only the CLI's model and revokes the route's previous key."""
    lifecycle = deps.gateway
    upstream = provider_upstream(route.provider)
    if lifecycle is None:
        raise PluginRunUnavailable("the run's gateway is not reachable from here")
    if route.gateway_id != lifecycle.gateway_id:
        if _key_is_live(route):
            raise PluginRunUnavailable("the run's key is still live on another gateway")
        # No live key holds the route to its old gateway (a cutover since it was
        # frozen, or its last key lapsed), so its next key is minted on this one.
        route.gateway_id = lifecycle.gateway_id
        route.secret_ref = lifecycle.secret_ref(route.run_id)
    if upstream is None:
        raise PluginRunUnavailable("the run's gateway route names no provider")
    if not deps.byok_enabled:
        raise PluginRunUnavailable("user-funded gateway routing is not enabled")
    credential = await session.get(UserCredential, route.credential_id)
    replaced = credential is not None and (
        credential.secret_ref != route.credential_secret_ref
    )
    # A stale price, or a key replaced since it was priced, is admitted again.
    if (
        replaced
        or route.catalog_observed_at is None
        or not cheaperinference_price_is_fresh(route.catalog_observed_at)
    ):
        await _reprice(deps, session, route)
    # Review (PR 1614), edge case: this locks the credential after the run's row, the
    # order jobs' `_gateway_runtime` uses; a revoke racing it is one deadlock Postgres
    # aborts cleanly, failing that launch or that revoke for a retry.
    await ensure_login_model(
        session,
        lifecycle,
        route=route,
        api_base=upstream.api_base,
        api_key=await resolve_gateway_api_key(
            session,
            deps.store,
            credential_id=route.credential_id,
            user_id=payer,
            admitted_secret_ref=route.credential_secret_ref,
        ),
    )
    activated = await lifecycle.prepare(
        GatewayRouteRequest(
            job_id=route.run_id,
            user_id=payer,
            model=route.cli_model,
            deployment_alias=route.deployment_alias,
        )
    )
    try:
        if (activated.key_alias, activated.secret_ref) != (
            route.key_alias,
            route.secret_ref,
        ):
            raise RuntimeError("gateway activation disagreed with the run's route")
        runtime = await lifecycle.runtime(activated)
    except BaseException:
        # The row rolls back to the last generation's release, so nothing else would
        # revoke this key: revoke it here before the failure propagates.
        await lifecycle.release(activated)
        raise
    # Review (PR 1614), shown not to occur: `credentials migrate-store` runs with the
    # API and worker stopped (main-vm.md cutover steps 2-3), so no activation can
    # overlap it; a key written during one would be replaced at the next mint.
    route.token_id, route.released_at, route.ended_at = activated.token_id, None, None
    route.minted_at = datetime.now(UTC)
    return runtime


async def _reprice(
    deps: PluginRunDeps, session: AsyncSession, route: PluginRunGatewayRoute
) -> None:
    """Price a route whose frozen price expired (a queued run, or a conversation
    resumed days later) the way launch admission did, so no key bills a stale price."""
    row = litellm_byok_provider(route.provider)
    credential = await session.get(UserCredential, route.credential_id)
    if deps.catalogs is None or row is None or credential is None:
        raise PluginRunUnavailable("the run's gateway price expired")
    try:
        price = await admit_own_key_price(
            session, deps.catalogs, row, credential, model_id=route.cli_model
        )
    except JobSubmissionRefused as exc:
        raise PluginRunUnavailable(str(exc)) from exc
    for name, value in route_price(price).items():
        setattr(route, name, value)


def plugin_gateway_route(route: PluginRunGatewayRoute) -> GatewayRoute:
    """The gateway's view of a plugin run's or conversation's key."""
    return GatewayRoute(
        job_id=route.run_id,
        gateway_id=route.gateway_id,
        key_alias=route.key_alias,
        secret_ref=route.secret_ref,
        token_id=route.token_id,
    )


def _key_is_live(route: PluginRunGatewayRoute) -> bool:
    """Whether the route's last minted key is unreleased and inside its lifetime."""
    return (
        route.minted_at is not None
        and route.released_at is None
        and route.minted_at > datetime.now(UTC) - timedelta(days=VIRTUAL_KEY_DAYS)
    )


async def release_gateway(deps: PluginRunDeps, run_id: str) -> None:
    """Mark a gateway-routed run ended and revoke its key; a failed revoke is logged
    and retried by the worker's reconcile, which sweeps ended, unreleased routes."""
    async with deps.sessions() as session, session.begin():
        await release_route(deps, session, run_id)


async def release_route(
    deps: PluginRunDeps, session: AsyncSession, run_id: str
) -> None:
    """`release_gateway` inside the caller's transaction, so a caller already holding
    a connection never waits on the pool for a second one."""
    route = await session.get(PluginRunGatewayRoute, UUID(run_id), with_for_update=True)
    if route is None or route.released_at is not None:
        return
    route.ended_at = datetime.now(UTC)
    if deps.gateway is None:
        return
    try:
        await deps.gateway.release(plugin_gateway_route(route))
    except Exception as exc:  # noqa: BLE001 -- a filed run never fails on cleanup
        logger.warning(
            "gateway key for run %s not revoked: %s",
            run_id,
            scrub(f"{type(exc).__name__}: {exc}")[:300],
        )
        return
    route.released_at = datetime.now(UTC)


async def _announce_launch(deps: PluginRunDeps, analysis_id: str) -> None:
    """Tell an open page the run started; a lost notice never fails a launch."""
    try:
        async with deps.sessions() as session, session.begin():
            await announce_run(session, UUID(analysis_id))
    except Exception:  # noqa: BLE001 -- the page catches up on its next read
        logger.exception("refinement launch notice failed for %s", analysis_id)


async def _collect_refinement(deps: PluginRunDeps, analysis_id: str) -> None:
    """Collect the revision behind a filed run; a failure waits for the reconcile."""
    try:
        async with deps.sessions() as session:
            await collect_run(session, deps.storage, UUID(analysis_id))
    except Exception:  # noqa: BLE001 -- the result is filed and the reconcile retries
        logger.exception("refinement collection failed for %s", analysis_id)


def plugin_run_jobs(worker: Any, credentials: Any) -> Any:
    """The plugin-run job, called as *credentials*: the impersonated Batch worker
    account holds the executor role and `run.viewer` there; the VM's holds neither."""
    from google.auth.transport.requests import AuthorizedSession

    from ge_core.adapters.cloud_run_jobs import CloudRunJobs

    return CloudRunJobs(
        project=worker.plugin_run_project,
        region=worker.plugin_run_region,
        job=worker.plugin_run_job,
        session=AuthorizedSession(credentials),
    )


async def build_plugin_run_deps(
    worker: Any,
    services: Any,
    reads: RunReads,
    sessions: async_sessionmaker[AsyncSession],
    catalogs: ModelCatalogService | None = None,
) -> PluginRunDeps | None:
    """The deps from *worker*'s settings; None when no plugin job is configured."""
    settings = services.settings
    project = worker.plugin_run_project
    account = worker.plugin_run_service_account
    bucket, cas_project = settings.storage.bucket, settings.storage.project
    if not (project and account and bucket and cas_project):
        return None

    from ge_core.adapters.factory import gcp_worker_credentials
    from ge_core.gcp_batch.client import GoogleSecretClient
    from ge_core.gcp_batch.objects import GcsNamedObjectStore
    from ge_core.gcs_http import gcs_client

    credentials = await gcp_worker_credentials(settings)
    return PluginRunDeps(
        sessions=sessions,
        reads=reads,
        store=services.secrets,
        storage=services.storage,
        jobs=plugin_run_jobs(worker, credentials),
        secrets=GoogleSecretClient(
            project=project,
            credentials=credentials,
            worker_email=settings.gcpbatch.worker_service_account,
        ),
        named=GcsNamedObjectStore(
            bucket,
            project=cas_project,
            client=gcs_client(
                project=cas_project,
                credentials=credentials,
                http_pool_size=settings.storage.http_pool_size,
            ),
        ),
        job_account=account,
        cas_bucket=bucket,
        cas_project=cas_project,
        secret_project=project,
        gateway=services.gateway_route_lifecycle,
        byok_enabled=settings.cheaperinference_byok_enabled,
        catalogs=catalogs,
    )


# Review (a non-refusal error retries until cancelled, PR 1409): by
# decision; the principal kept staging uncapped as JobWorkflow is. Its example cannot
# occur: `analyses.skill_overlay_id` has no ON DELETE and no overlay delete path
# exists, so `SkillOverlayNotFound` never reaches a queued run.
def _refusal(exc: Exception) -> bool:
    """An error staging repeats on every attempt: a refusal, a bad input or a client
    error from a route; a database, storage (even a short read) or 5xx fault is not."""
    if isinstance(exc, HTTPException):
        return exc.status_code < 500
    if isinstance(exc, CorruptObject):
        return False
    return isinstance(exc, PluginRunUnavailable | ValueError)


def _unset_gateway(order: PluginOrder) -> set[str] | None:
    """The order fields to leave out: the gateway address when the run is direct."""
    return {"gateway_base_url"} if order.gateway_base_url is None else None


#: Why an API key with no gateway route is not launched; a key reaches a CLI only so.
NO_ROUTE = (
    "an API key runs only through the gateway, and this one has no gateway route; "
    "start it again"
)


class PluginRunUnavailable(RuntimeError):
    """A run cannot start here; the workflow files it failed with this reason."""


def _plugin(analysis: Analysis) -> Plugin:
    """The shipped plugin *analysis* names in its producer (`<name>@<version>`)."""
    root = plugins_root()
    if root is None:
        raise PluginRunUnavailable("this deployment ships no plugins")
    return plugin(analysis.producer.split("@", 1)[0], root)


async def _job_ids(session: AsyncSession, analysis: Analysis) -> list[UUID]:
    """The jobs a jobs-target analysis names, in a stable order."""
    from ge_api.db.tables import AnalysisJob

    return list(
        await session.scalars(
            sa.select(AnalysisJob.job_id)
            .where(AnalysisJob.analysis_id == analysis.analysis_id)
            .order_by(AnalysisJob.job_id)
        )
    )


def _target_ids(analysis: Analysis, job_ids: list[UUID]) -> tuple[str, ...]:
    """The ids the plugin's instruction names for *analysis*'s target."""
    if analysis.target_kind in (AnalysisTarget.COMPARISON, AnalysisTarget.REFINEMENT):
        return (str(analysis.analysis_id),)
    if analysis.round_id is not None:
        return (str(analysis.round_id),)
    if analysis.group_id is not None:
        return (str(analysis.group_id),)
    return tuple(str(job_id) for job_id in job_ids)


async def _publish_rotation(
    deps: PluginRunDeps, analysis_id: str, launched: Launched
) -> None:
    """Store a sign-in the CLI refreshed (a newer secret version than the one it was
    handed) back on the credential, as model listing does."""
    latest = launched.secret_version.rsplit("/versions/", 1)[0] + "/versions/latest"
    try:
        current = await deps.secrets.read_secret_version(latest)
        handed = await deps.secrets.read_secret_version(launched.secret_version)
    except (NotFound, SecretNotFound) as exc:
        logger.warning("plugin run %s: no sign-in to check: %s", analysis_id, exc)
        return
    if current == handed:
        return
    async with deps.sessions() as session:
        agent = await session.scalar(
            sa.select(Analysis.agent)
            .where(Analysis.analysis_id == UUID(analysis_id))
            .union_all(
                sa.select(DeletedAnalysisRun.agent).where(
                    DeletedAnalysisRun.analysis_id == UUID(analysis_id)
                )
            )
        )
    row = listing_row(agent or "")
    # The trusted entrypoint checked it; the store checks it again before keeping it.
    blob = rotation_of(row, handed.decode(), current.decode()) if row else None
    if blob is None:
        logger.warning(
            "plugin run %s: a handed-back sign-in is no refresh", analysis_id
        )
        return
    async with deps.sessions() as session, session.begin():
        settings_credential = await session.scalar(
            sa.select(UserCredential).where(
                UserCredential.secret_ref == launched.secret_ref
            )
        )
        if settings_credential is None:
            return
        try:
            await publish_rotated_sign_in(
                session,
                deps.store,
                credential_id=settings_credential.credential_id,
                user_id=settings_credential.user_id,
                source_ref=launched.secret_ref,
                blob=blob,
            )
        except CredentialUnusable as exc:
            # Revoked or replaced meanwhile: the hand-back is optional, the filing not.
            logger.warning("plugin run %s: sign-in not kept: %s", analysis_id, exc)


__all__ = [
    "SECRET_PREFIX",
    "build_plugin_run_deps",
    "Launched",
    "PluginRunActivities",
    "PluginRunDeps",
    "NO_ROUTE",
    "PluginRunUnavailable",
    "Seen",
    "plugin_run_workflow_id",
]

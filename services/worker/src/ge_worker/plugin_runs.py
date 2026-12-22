"""Activities of `PluginRunWorkflow`: stage a queued analysis's inputs, start its Cloud
Run execution with the admin's credential in a per-run secret, follow it, file it."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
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
from temporalio.exceptions import ActivityError, ApplicationError, CancelledError
from temporalio.service import RPCError

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    AnalysisRolePick,
    AnalysisSource,
    DeletedAnalysisRun,
    JobSeatCredential,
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
from ge_api.services.api_proxy import (
    ProxyUse,
    gateway_base,
    gateway_provider,
    proxy_address,
    proxy_key,
    upstream_name,
)
from ge_api.services.credentials import (
    REFRESHABLE,
    CredentialUnusable,
    claim_credential_use,
    claimed_secret,
    credential_health,
    preflight_lead,
    publish_rotated_sign_in,
    refresh_due,
    refresh_due_sign_ins,
    resolve_gateway_api_key,
)
from ge_api.services.deleted_analysis_trees import remember_deleted_analysis_trees
from ge_api.services.gateway_cleanup import discard_secret, request_gateway_cleanup
from ge_api.services.gateway_login_models import ensure_login_model
from ge_api.services.jobs import JobSubmissionRefused, admit_own_key_price
from ge_api.services.plugin_results import file_plugin_result
from ge_api.services.plugin_runs import (
    FrozenPick,
    analysis_picks,
    extra_role_payers,
    parties_active,
    queued_run_refusal,
    route_price,
    seat_gateway_model,
)
from ge_api.services.skill_refinement import announce_run, collect_run
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_cli_core.models.model_shapes import login_deployment_alias
from ge_cli_core.scrubber import scrub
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
from ge_core.models.credential import (
    RUNNABLE_HEALTH,
    CredentialKind,
    CredentialProvider,
    agent_secret,
)
from ge_core.pinned_clis import PluginRun, pinned_cli
from ge_core.plugin_exec import (
    ORDER_ENV,
    PluginOrder,
    RoleRoute,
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
from ge_core.run_plugins import (
    Plugin,
    ResourcesSpec,
    plugin,
    plugin_run_workflow_id,
    plugins_root,
    role_route_id,
    seat_model_alias,
    seat_role,
)
from ge_core.storage_stream import CorruptObject
from ge_worker.activity_heartbeat import heartbeating
from ge_worker.lost_launches import launched_execution
from ge_worker.metering import (
    close_cloud_run,
    cloud_run_recorder,
    plugin_run_attempt_key,
    record_cloud_run_start,
)
from ge_worker.workflows.retry import STEP_RETRY, attempts_to_ceiling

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
_CANCELS = (asyncio.CancelledError, CancelledError)


def drained(exc: BaseException) -> str | None:
    """Why a cancel the workflow did not ask for (a worker drain, say) stopped a launch,
    or None for any other *exc*; a cancel with no details is unrequested (STA-457)."""
    if not isinstance(exc, _CANCELS):
        return None
    details = activity.cancellation_details()
    if details is not None and details.cancel_requested:
        return None
    flags = fields(details) if details is not None else ()
    why = ", ".join(f.name.replace("_", " ") for f in flags if getattr(details, f.name))
    return f"launch cancelled ({why or 'no reason given'})"


def started_failure(exc: BaseException, message: str) -> tuple[str, str]:
    """The error type and message of a launch *exc* stopped after `:run`; only a cancel
    the workflow asked for files as a user cancel."""
    if (reason := drained(exc)) is not None:
        return STARTED_FAILURE, reason
    if isinstance(exc, _CANCELS):
        return STARTED_CANCELLED, message
    return STARTED_FAILURE, message


def started_execution(exc: ActivityError) -> str:
    """The execution handle a launch that failed after `:run` put in its error, or "";
    the trace conversion and Task QA workflows read it here (STA-457 review)."""
    cause = exc.cause
    if (
        isinstance(cause, ApplicationError)
        and cause.type in (STARTED_FAILURE, STARTED_CANCELLED)
        and cause.details
        and isinstance(cause.details[0], str)
    ):
        return cause.details[0]
    return ""


_KINDS = {
    CredentialKind.OAUTH_SUBSCRIPTION: RunCredential.SIGNIN,
    CredentialKind.API_KEY: RunCredential.API_KEY,
    CredentialKind.API_PROXY: RunCredential.API_KEY,
}


class _Jobs(ExecutionListing, Protocol):
    """The part of `LaneJobs` a run and the reconcile use."""

    async def run(
        self,
        env: dict[str, str],
        *,
        timeout_seconds: int,
        record: LaunchRecorder,
        lane: str = "cloud-run",
        resources: ResourcesSpec | None = None,
        user_id: str | None = None,
        organization_id: str | None = None,
    ) -> str:
        """Record the launch, then start one execution on *lane* (a Batch one on the VM
        *resources* need, for *user_id* and *organization_id*); its name."""
        ...

    async def get(self, name: str) -> ExecutionView | None:
        """One execution as it stands."""
        ...

    async def cancel(self, name: str) -> None:
        """Stop one execution."""
        ...

    async def launched(self, attempt_key: str) -> str | None:
        """The execution launched under *attempt_key*, or None."""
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
    #: The ids of the secrets handed to the roles after the first, deleted with its own.
    extra_secrets: list[str] = []


class Seen(BaseModel):
    """One look at a run: where its execution stands, why it failed, and expiry."""

    state: ExecutionState
    message: str | None = None
    #: Task QA's credential expiry. A plugin run's poll never sets it and its workflow
    #: never reads it, so the shared poll result carries it as optional (PR 2391).
    expires_at: datetime | None = None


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
    #: Revalidates a route when its credential has been replaced.
    catalogs: ModelCatalogService | None = None


@dataclass(frozen=True)
class GatewayActivation:
    """What minting a key on a frozen route needs, for a caller that is not a plugin
    run: a job launch whose grader spends a saved API key."""

    gateway: GatewayRouteLifecycle | None
    byok_enabled: bool
    store: SecretStore
    catalogs: ModelCatalogService | None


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
        if not _queued_here(analysis, self._deployment):
            return False
        analysis.deployment = self._deployment
        return True

    def _unstarted(self) -> tuple[sa.ColumnElement[bool], ...]:
        """Queued plugin analyses this stack launched and has not started yet."""
        return (*_UNSTARTED, Analysis.deployment == self._deployment)

    def _ready(self) -> PluginRunDeps:
        """The deps, or the reason a run cannot start here."""
        if self._deps is None:
            raise PluginRunUnavailable(_NO_JOB)
        return self._deps

    async def _owned_elsewhere(self, deps: PluginRunDeps, analysis_id: str) -> bool:
        """Whether another stack owns the run, by its row or its deleted-run record."""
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
        return owner is not None and owner != self._deployment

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
                was_owner_only = analysis.owner_only
                if analysis.target_kind == AnalysisTarget.COMPARISON:
                    analysis.owner_only = analysis.owner_only or bool(
                        await session.scalar(
                            sa.select(
                                sa.select(sa.literal(1))
                                .select_from(AnalysisSource)
                                .join(
                                    Analysis,
                                    Analysis.analysis_id
                                    == AnalysisSource.source_analysis_id,
                                )
                                .where(
                                    AnalysisSource.analysis_id == analysis.analysis_id,
                                    # Matches plugin_history_run_sync's owner-scoped
                                    # predicate; comparisons cannot nest (analyses.py).
                                    sa.or_(
                                        Analysis.owner_only,
                                        Analysis.target_kind
                                        == AnalysisTarget.REFINEMENT,
                                        Analysis.skill_overlay_id.is_not(None),
                                    ),
                                )
                                .exists()
                            )
                        )
                    )
                else:
                    analysis.owner_only = (
                        analysis.owner_only
                        or await owner_only_inputs(session, recorded)
                    )
                    if analysis.owner_only and not was_owner_only:
                        await session.execute(
                            sa.update(Analysis)
                            .where(
                                Analysis.analysis_id.in_(
                                    sa.select(AnalysisSource.analysis_id).where(
                                        AnalysisSource.source_analysis_id
                                        == analysis.analysis_id
                                    )
                                ),
                                Analysis.owner_only.is_(False),
                            )
                            .values(owner_only=True)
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
        # Review finding shown invalid: the batch's provider calls (20 s each at most)
        # age *moment* by seconds, against a lead (codex 1 h, grok 5 h) that the longest
        # recorded run (40 minutes) leaves at least 20 minutes of.
        moment = datetime.now(UTC)
        # Before the row lock below: a revoke holds the registry while it waits on that
        # row, so a batch run inside this transaction would hang unseen by Postgres.
        rotated = await _refresh_sign_ins(
            deps, UUID(analysis_id), moment, self._deployment
        )
        async with deps.sessions() as session, session.begin():
            analysis = await session.get(
                Analysis, UUID(analysis_id), with_for_update=True
            )
            if not self._owns(analysis):
                return Launched(execution="", secret_version="", secret_ref="")
            found = _plugin(analysis)
            launcher, feature = analysis.submitted_by, found.name
            organization_id = (
                str(analysis.organization_id)
                if analysis.organization_id is not None
                else None
            )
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
            frozen = await analysis_picks(session, analysis, found)
            # Every role is checked first, as `_sign_in_owners` does, so a role's own
            # refusal is the one raised rather than a sign-in the batch skipped for it.
            checked = [
                await _checked_role(session, analysis, role, frozen[role])
                for role in found.role_names
            ]
            if any(_unrotated(item.credential, rotated, moment) for item in checked):
                raise PluginRunUnavailable(
                    "the plugin's sign-in is due and could not be refreshed; "
                    "start it again, or log in again if this repeats"
                )
            launches = [
                await _activate_role(deps, session, analysis, item) for item in checked
            ]
            order_fields: dict[str, Any] = {
                "analysis_id": analysis.analysis_id,
                "plugin": found.name,
                "version": found.version,
                "target": analysis.target_kind,
                "target_ids": _target_ids(analysis, await _job_ids(session, analysis)),
                "skill": skill,
                "secret_project": deps.secret_project if found.manifest.step else None,
            }
            timeout = execution_timeout(found)
        # No transaction is held across the Secret Manager and Cloud Run calls.
        async with deps.sessions() as session, session.begin():
            # Review finding shown invalid: roles sharing a credential read one row that
            # the batch before the first transaction refreshed, so they prepare one ref.
            # A refusal fails the launch like a revoke between the two transactions: the
            # workflow's `finally` runs finish, which revokes keys.
            prepared = {item.credential_id: item.secret_ref for item in launches}
            # In id order, as a submission locks the credentials it names.
            refs = {
                credential_id: await claim_credential_use(
                    session, credential_id, prepared_ref=prepared[credential_id]
                )
                for credential_id in sorted(prepared)
            }
        # Each role reads the ref its claim saw, not the one captured before an edit.
        launches = [
            replace(item, secret_ref=refs[item.credential_id]) for item in launches
        ]
        handed = [await _role_secret(deps, item, analysis_id) for item in launches]
        # A refreshed sign-in is handed back to the ref each role's secret came from.
        launches = [item for item, _ in handed]
        versions = [
            await deps.secrets.ensure_secret(
                _role_secret_id(analysis_id, None if index == 0 else item.role),
                secret.encode(),
                accessor=deps.job_account,
                labels={"ge-plugin-run": analysis_id},
                allow_version_add=True,
            )
            for index, (item, secret) in enumerate(handed)
        ]
        first, *later = launches
        extra_secrets = [_role_secret_id(analysis_id, item.role) for item in later]
        version, secret_ref = versions[0], first.secret_ref
        order = PluginOrder(
            **order_fields,
            cli=first.pick.agent or "",
            model=first.model,
            effort=first.pick.effort,
            credential=first.credential,
            gateway_base_url=first.base_url,
            secret_version=version,
            cas_bucket=deps.cas_bucket,
            cas_project=deps.cas_project,
            roles=tuple(
                RoleRoute(
                    role=item.role,
                    cli=item.pick.agent or "",
                    model=item.model,
                    effort=item.pick.effort,
                    credential=item.credential,
                    secret_version=versions[index],
                    gateway_base_url=item.base_url,
                )
                for index, item in enumerate(later, start=1)
            ),
        )
        # A lost launch reply leaves no handle; finish finds and stops the launch by its
        # attempt key, Cloud Run's env marker or Batch's job id (`launched_execution`).
        execution = await deps.jobs.run(
            # A direct run omits the gateway field and a one-role run the roles, so an
            # image older than either (which forbids unknown fields) reads the order.
            {ORDER_ENV: order.model_dump_json(exclude=_unset_fields(order))},
            timeout_seconds=timeout,
            record=cloud_run_recorder(
                deps.sessions,
                attempt_key=plugin_run_attempt_key(analysis_id),
                user_id=launcher,
                organization_id=organization_id,
                feature=feature,
                subject_kind="analysis",
                subject_id=analysis_id,
            ),
            lane=found.manifest.lane,
            resources=found.manifest.resources,
            # Review finding shown invalid: the usage record above charges this compute
            # to the launcher too; the payer pays only the model gateway's tokens.
            user_id=launcher,
            organization_id=organization_id,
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
            failure_type, message = started_failure(exc, str(exc))
            recovery = Launched(
                execution=execution,
                secret_version=version,
                secret_ref=secret_ref,
                extra_secrets=extra_secrets,
            ).model_dump()
            try:
                await deps.jobs.cancel(execution)
            except BaseException as cancel_exc:
                cancel_type, cancelled = started_failure(cancel_exc, str(cancel_exc))
                message += f"; cancellation failed: {cancelled}"
                if cancel_type == STARTED_CANCELLED:
                    failure_type = STARTED_CANCELLED
            raise ApplicationError(
                message, recovery, type=failure_type, non_retryable=True
            ) from exc
        return Launched(
            execution=execution,
            secret_version=version,
            secret_ref=secret_ref,
            extra_secrets=extra_secrets,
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
                session,
                row.submitted_by,
                row.user_id,
                *await extra_role_payers(session, UUID(analysis_id)),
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
        # Review note (PR 3956): terminal/stop views immediately run finish ->
        # close_cloud_run -> record_close(running_at=view.start_time), settling the
        # charge and deleting compute_usage_active; writing compute_usage_starts then
        # adds a dead write with no effect on live in-flight charges.
        if view.state is ExecutionState.RUNNING and view.start_time is not None:
            await record_cloud_run_start(
                deps.sessions,
                plugin_run_attempt_key(analysis_id, execution),
                view.start_time,
            )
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
        if await self._owned_elsewhere(deps, analysis_id):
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
                # A launch that died after the handle write left it on the row.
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
            if not execution:
                # One that died before that write is found by its attempt key.
                execution = await launched_execution(
                    deps.sessions,
                    deps.jobs,
                    subject_kind="analysis",
                    subject_id=analysis_id,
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
                deps.sessions,
                deps.jobs,
                plugin_run_attempt_key(analysis_id, execution),
                execution,
                subject_id=analysis_id,
            )
            async with deps.sessions() as session:
                kept = await session.scalar(
                    sa.select(Analysis.analysis_id).where(
                        Analysis.analysis_id == UUID(analysis_id)
                    )
                )
                # Roles after the first, by the rows a kept run still has and the
                # secrets its launch named; either may be all there is to go on.
                # Review (PR 1640), edge case: a run deleted during its launch, whose
                # launch result is also lost, leaves a later role's secret in our own
                # vault; that takes a delete and a lost result within one launch.
                later = await session.scalars(
                    sa.select(AnalysisRolePick.role)
                    .where(AnalysisRolePick.analysis_id == UUID(analysis_id))
                    .order_by(AnalysisRolePick.role)
                )
                extras = {_role_secret_id(analysis_id, role) for role in later} | set(
                    launched.extra_secrets if launched is not None else ()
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
                for secret_id in (_role_secret_id(analysis_id), *sorted(extras)):
                    await deps.secrets.delete_secret(secret_id)
        await keep_findings(deps.sessions, deps.storage, UUID(analysis_id))
        await _collect_refinement(deps, analysis_id)

    @activity.defn(name="plugin_run_release_gateway")
    async def release_gateway(self, analysis_id: str) -> None:
        """Revoke the run's keys once it is filed; raise while one is live, so the
        workflow retries this step alone."""
        deps = self._ready()
        if await self._owned_elsewhere(deps, analysis_id):
            return
        async with deps.sessions() as session, session.begin():
            live = await release_route(deps, session, analysis_id)
        if live:
            escalate_stuck_release(f"run {analysis_id}", live)
            raise RuntimeError(
                f"gateway key for run {analysis_id} not revoked: {', '.join(live)}"
            )

    def all(self) -> list[Any]:
        """The activities the control worker registers."""
        return [
            self.start_workflows,
            self.stage,
            self.launch,
            self.poll,
            self.finish,
            self.release_gateway,
        ]


def _check_seat_route(
    lifecycle: GatewayRouteLifecycle,
    seat: JobSeatCredential,
    route: PluginRunGatewayRoute,
    credential: UserCredential,
) -> None:
    """Check the immutable seat, model and gateway identities before touching a key."""
    role = seat_role(seat.seat_name)
    route_id = role_route_id(seat.job_id, role)
    binding = seat.binding
    assert binding is not None
    try:
        row, model_id, protocol = seat_gateway_model(binding, credential)
    except ValueError as exc:
        raise PluginRunUnavailable(str(exc)) from exc
    upstream = upstream_name(row, model_id)
    if (
        route.run_id != seat.job_id
        or route.role != role
        or route.route_id != route_id
        or route.key_alias != f"ge-job-{route_id}"
        or route.secret_ref != lifecycle.secret_ref(route_id)
        or route.credential_id != seat.credential_id
        or route.provider != credential.provider
        or route.model != binding["model"]
        or route.cli_model != seat_model_alias(route_id)
        or route.protocol != protocol.value
        or route.upstream_model != upstream
        or route.deployment_alias
        != login_deployment_alias(seat.credential_id, upstream)
        or route.ended_at is not None
        or route.released_at is not None
    ):
        raise PluginRunUnavailable(
            "the seat's gateway route no longer matches its binding"
        )
    if (route.token_id is not None or route.minted_at is not None) and (
        route.token_id is None or not _key_is_live(route)
    ):
        raise PluginRunUnavailable("the seat's recorded gateway key is not live")


@dataclass
class SeatActivation:
    """Keep a seat's new key across ORM rollback, separate from adopted keys."""

    grant: JobSeatCredential
    minted: GatewayRoute | None = None


async def undo_seat_activation(
    session: AsyncSession,
    lifecycle: GatewayRouteLifecycle,
    job_id: UUID,
    seats: dict[str, SeatActivation],
) -> None:
    """Revoke new keys and hand failed revokes to the existing ended-route sweep."""
    refused = {}
    for role, seat in seats.items():
        if seat.minted is None:
            continue
        try:
            await lifecycle.release(seat.minted)
        except Exception:  # noqa: BLE001 -- attempt every remaining revoke
            refused[role] = seat.minted
    if not refused:
        return
    # Discard the failed activation before saving the cleanup request. A retry
    # may mint a different token between rollback and reacquiring these locks.
    await session.rollback()
    routes = await session.scalars(
        sa.select(PluginRunGatewayRoute)
        .where(
            PluginRunGatewayRoute.run_id == job_id,
            PluginRunGatewayRoute.role.in_(tuple(refused)),
        )
        .order_by(PluginRunGatewayRoute.role)
        .with_for_update()
    )
    for route in routes:
        key = refused[route.role]
        if (
            route.route_id == key.job_id
            and route.gateway_id == key.gateway_id
            and route.key_alias == key.key_alias
            and route.secret_ref == key.secret_ref
            and route.token_id in (None, key.token_id)
            and route.released_at is None
            and route.ended_at is None
        ):
            # With no committed token the lifecycle revokes by the frozen alias.
            route.ended_at = datetime.now(UTC)
            request_gateway_cleanup(session)
    await session.commit()


async def activate_gateway(
    deps: PluginRunDeps | GatewayActivation,
    session: AsyncSession,
    route: PluginRunGatewayRoute,
    *,
    payer: str,
    seat: SeatActivation | None = None,
) -> GatewayRuntime:
    """Adopt a live seat key or mint a model-scoped key. A plugin, chat or judge
    activation replaces its previous key."""
    lifecycle = deps.gateway
    if lifecycle is None:
        raise PluginRunUnavailable("the run's gateway is not reachable from here")
    if route.gateway_id != lifecycle.gateway_id:
        if seat is not None:
            raise PluginRunUnavailable("the seat was frozen on another gateway")
        if _key_is_live(route):
            raise PluginRunUnavailable("the run's key is still live on another gateway")
        # No live key holds the route to its old gateway (a cutover since it was
        # frozen, or its last key lapsed), so its next key is minted on this one.
        discard_secret(session, route.secret_ref)
        route.gateway_id = lifecycle.gateway_id
        route.secret_ref = lifecycle.secret_ref(route.route_id)
    if not deps.byok_enabled:
        raise PluginRunUnavailable("user-funded gateway routing is not enabled")
    credential = await session.get(UserCredential, route.credential_id)
    replaced = credential is not None and (
        credential.secret_ref != route.credential_secret_ref
    )
    if credential is None:
        raise PluginRunUnavailable("The saved credential is unavailable")
    if seat is not None:
        _check_seat_route(lifecycle, seat.grant, route, credential)
    elif replaced:
        await _reprice(deps, session, route)
    # Review (PR 1614), edge case: this locks the credential after the run's row, the
    # order jobs' `_gateway_runtime` uses; a revoke racing it is one deadlock Postgres
    # aborts cleanly, failing that launch or that revoke for a retry.
    api_key = await resolve_gateway_api_key(
        session,
        deps.store,
        credential_id=route.credential_id,
        user_id=payer,
        admitted_secret_ref=route.credential_secret_ref,
    )
    if seat is not None and route.token_id is not None:
        return await lifecycle.runtime(plugin_gateway_route(route))
    await ensure_login_model(
        session,
        lifecycle,
        route=route,
        api_base=gateway_base(credential),
        api_key=api_key,
    )
    activated = await lifecycle.prepare(
        GatewayRouteRequest(
            job_id=route.route_id,
            user_id=payer,
            model=route.cli_model,
            deployment_alias=route.deployment_alias,
        )
    )
    if seat is not None:
        seat.minted = activated
    try:
        if (activated.key_alias, activated.secret_ref) != (
            route.key_alias,
            route.secret_ref,
        ):
            raise RuntimeError("gateway activation disagreed with the run's route")
        runtime = await lifecycle.runtime(activated)
    except BaseException:
        # The team caller revokes its new keys together, including this one.
        if seat is None:
            await lifecycle.release(activated)
        raise
    # Review (PR 1614), shown not to occur: `credentials migrate-store` runs with the
    # API and worker stopped (main-vm.md cutover steps 2-3), so no activation can
    # overlap it; a key written during one would be replaced at the next mint.
    route.token_id, route.released_at, route.ended_at = activated.token_id, None, None
    route.minted_at = datetime.now(UTC)
    return runtime


async def _reprice(
    deps: PluginRunDeps | GatewayActivation,
    session: AsyncSession,
    route: PluginRunGatewayRoute,
) -> None:
    """Check a replaced credential against its current model list."""
    credential = await session.get(UserCredential, route.credential_id)
    row = gateway_provider(credential) if credential else None
    if deps.catalogs is None or row is None or credential is None:
        raise PluginRunUnavailable("the run's replacement credential is unavailable")
    try:
        price = await admit_own_key_price(
            session,
            deps.catalogs,
            row,
            credential,
            # `model` is `<harbor prefix>/<provider id>`; `cli_model` is what's served.
            model_id=route.model.partition("/")[2],
        )
    except JobSubmissionRefused as exc:
        raise PluginRunUnavailable(str(exc)) from exc
    for name, value in route_price(price).items():
        setattr(route, name, value)
    route.request_cost_known = True


def plugin_gateway_route(route: PluginRunGatewayRoute) -> GatewayRoute:
    """The gateway's view of a plugin run's or conversation's key."""
    return GatewayRoute(
        job_id=route.route_id,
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


def escalate_stuck_release(subject: str, live: Sequence[str]) -> None:
    """Log one ERROR once a refused release step reaches the try where `STEP_RETRY`'s
    wait stops growing; a heartbeat marks it sent, so a lost try is made up later."""
    if not activity.in_activity():
        return
    info = activity.info()
    if info.attempt < attempts_to_ceiling(STEP_RETRY) or info.heartbeat_details:
        return
    logger.error(
        "gateway release requires operator attention for %s: %s",
        subject,
        ", ".join(live),
    )
    activity.heartbeat("escalated")


async def release_gateway(deps: PluginRunDeps, run_id: str) -> None:
    """Mark a gateway-routed run ended and revoke its key; a refusal is logged, and the
    workflow's release step after finish retries it."""
    async with deps.sessions() as session, session.begin():
        await release_route(deps, session, run_id)


async def release_route(
    deps: PluginRunDeps, session: AsyncSession, run_id: str
) -> list[str]:
    """`release_gateway` inside the caller's transaction, so a caller already holding a
    connection never waits on the pool; revokes each key alone; returns live roles."""
    live: list[str] = []
    routes = list(
        await session.scalars(
            sa.select(PluginRunGatewayRoute)
            .where(PluginRunGatewayRoute.run_id == UUID(run_id))
            .order_by(PluginRunGatewayRoute.role)
            .with_for_update()
        )
    )
    for route in routes:
        if route.released_at is not None:
            continue
        route.ended_at = route.ended_at or datetime.now(UTC)
        if deps.gateway is None:
            # Review: `main` reported nothing live here. A worker with no gateway cannot
            # mint (`activate_gateway` raises), and a mint whose commit failed goes by
            # alias in `plugin_run_finish`, so only a recorded mint is left live: its
            # step retries, with an ERROR from the sixth try, until a gateway returns.
            if route.minted_at is not None:
                live.append(route.role)
            continue
        try:
            await deps.gateway.release(plugin_gateway_route(route))
        except Exception as exc:  # noqa: BLE001 -- a filed run never fails on cleanup
            logger.warning(
                "gateway key for run %s role %s not revoked: %s",
                run_id,
                route.role,
                scrub(f"{type(exc).__name__}: {exc}")[:300],
            )
            live.append(route.role)
            continue
        route.released_at = datetime.now(UTC)
    # The cleanup pass deletes a stale login's entry and retries a refused revoke.
    if routes:
        request_gateway_cleanup(session)
    return live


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


def plugin_run_jobs(worker: Any, credentials: Any, gcpbatch: Any = None) -> Any:
    """The plugin-run jobs, called as *credentials*: the impersonated Batch worker
    account holds the executor role and `run.viewer` there; the VM's holds neither.
    With *gcpbatch* naming a project, a plugin whose `lane` is `gcpbatch` runs there."""
    from google.auth.transport.requests import AuthorizedSession

    from ge_core.adapters.batch_plugin_jobs import (
        BatchPluginJobs,
        BatchPluginShape,
        LaneJobs,
    )
    from ge_core.adapters.cloud_run_jobs import CloudRunJobs

    cloud_run = CloudRunJobs(
        project=worker.plugin_run_project,
        region=worker.plugin_run_region,
        job=worker.plugin_run_job,
        session=AuthorizedSession(credentials),
    )
    if gcpbatch is None or not (gcpbatch.project and worker.plugin_run_service_account):
        return LaneJobs(cloud_run)
    from ge_core.gcp_batch.client import GoogleBatchClient

    region = gcpbatch.region or worker.plugin_run_region
    network, subnetwork = gcpbatch.network, gcpbatch.subnetwork
    shape = BatchPluginShape(
        project=gcpbatch.project,
        region=region,
        service_account=worker.plugin_run_service_account,
        machine_type=gcpbatch.machine_type,
        boot_image=gcpbatch.boot_image,
        boot_disk_gb=gcpbatch.boot_disk_gb,
        network=f"global/networks/{network}"
        if network and "/" not in network
        else network,
        subnetwork=(
            f"regions/{region}/subnetworks/{subnetwork}"
            if subnetwork and "/" not in subnetwork
            else subnetwork
        ),
        external_ip=gcpbatch.external_ip,
        events_topic=worker.plugin_batch_events_topic,
    )
    batch = GoogleBatchClient(
        project=gcpbatch.project, region=region, credentials=credentials
    )
    return LaneJobs(
        cloud_run, BatchPluginJobs(batch=batch, images=cloud_run, shape=shape)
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
        jobs=plugin_run_jobs(worker, credentials, settings.gcpbatch),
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


def _unset_fields(order: PluginOrder) -> set[str] | None:
    """The order fields to leave out: the gateway address of a direct run, the roles of
    a plugin with one, and the project of a plugin with no step."""
    unset = set()
    if order.gateway_base_url is None:
        unset.add("gateway_base_url")
    if not order.roles:
        unset.add("roles")
    if order.secret_project is None:
        unset.add("secret_project")
    return unset or None


def _role_secret_id(analysis_id: str, later_role: str | None = None) -> str:
    """The secret holding a role's credential: the first role's keeps the run's own
    name, and a later role's (*later_role*) adds its name."""
    base = f"{SECRET_PREFIX}{analysis_id}"
    return base if later_role is None else f"{base}-{later_role}"


@dataclass(frozen=True)
class _RoleLaunch:
    """A launching run's role once its transaction ends: the frozen pick, the credential
    it pays with, and the gateway key minted for an API key."""

    role: str
    pick: FrozenPick
    run: PluginRun
    kind: CredentialKind
    provider: CredentialProvider
    credential_id: UUID
    secret_ref: str
    runtime: GatewayRuntime | None
    proxy: UserCredential | None = None

    @property
    def model(self) -> str:
        """The model id the role's CLI is run with."""
        return self.pick.picked_model or self.pick.model or ""

    @property
    def credential(self) -> RunCredential:
        """How the credential reaches the CLI."""
        return _KINDS[self.kind]

    @property
    def base_url(self) -> str | None:
        """The gateway address the role's key is for; None for a sign-in."""
        if self.proxy is not None:
            return proxy_address(self.proxy)
        return self.runtime.base_url if self.runtime is not None else None


def _queued_here(analysis: Analysis | None, deployment: str) -> TypeGuard[Analysis]:
    """Whether *analysis* is queued and *deployment*'s to run, or queued, unclaimed and
    not yet launched (one launched before the upgrade is its own workflow's)."""
    if analysis is None or analysis.status != AnalysisStatus.QUEUED:
        return False
    if analysis.deployment is None:
        return analysis.execution is None
    return analysis.deployment == deployment


async def _refresh_sign_ins(
    deps: PluginRunDeps, analysis_id: UUID, moment: datetime, deployment: str
) -> frozenset[str]:
    """Rotate the run's due sign-ins in one batch, in id order and committed on its own,
    before the launch locks a row; returns the secret refs it published."""
    # Review finding shown invalid: this pass stays beside `launch`, sharing
    # `_queued_here`, `_plugin` and `_checked_role` with `_owns` and the first
    # transaction; a module of its own would split one launch across two files.
    async with deps.sessions() as session:
        async with session.begin():
            owners = await _sign_in_owners(session, analysis_id, deployment)
        if not owners:
            return frozenset()
        rotated = await refresh_due_sign_ins(session, deps.store, owners, now=moment)
        return frozenset(rotated.values())


async def _sign_in_owners(
    session: AsyncSession, analysis_id: UUID, deployment: str
) -> dict[UUID, str]:
    """Each refreshable sign-in the run's roles use, with its owner; none when the
    launch would not start the run here, or would refuse it before any provider call."""
    # Review finding shown invalid: a revoke after this unlocked read is safe. The batch
    # skips a revoked sign-in (`refresh_due` is false, and staging raises
    # `CredentialUnusable`), and the launch's own health check then refuses it.
    analysis = await session.get(Analysis, analysis_id)
    if not _queued_here(analysis, deployment) or not analysis.agent:
        return {}
    try:
        found = _plugin(analysis)
        if f"{found.name}@{found.version}" != analysis.producer:
            return {}
        if await queued_run_refusal(session, analysis, found.name) is not None:
            return {}
        frozen = await analysis_picks(session, analysis, found)
        checked = [
            (await _checked_role(session, analysis, role, frozen[role])).credential
            for role in found.role_names
        ]
    except PluginRunUnavailable:
        return {}
    return {
        credential.credential_id: credential.user_id
        for credential in checked
        if (credential.provider, credential.kind) in REFRESHABLE
    }


@dataclass(frozen=True)
class _CheckedRole:
    """A role that passed `_checked_role`: its frozen pick, its CLI's run spec and the
    credential it pays with."""

    role: str
    pick: FrozenPick
    run: PluginRun
    credential: UserCredential


async def _checked_role(
    session: AsyncSession, analysis: Analysis, role: str, pick: FrozenPick
) -> _CheckedRole:
    """One role's CLI and credential, refusing a CLI that runs no plugins, an unusable
    credential, or a suspended launcher or payer."""
    cli = pinned_cli(pick.agent or "")
    if not pick.agent or cli is None or cli.run is None:
        raise PluginRunUnavailable(f"{pick.agent or 'the run'} cannot run plugins")
    credential = (
        await session.get(UserCredential, pick.credential_id)
        if pick.credential_id
        else None
    )
    if (
        credential is None
        or credential.kind not in _KINDS
        or credential_health(credential) not in RUNNABLE_HEALTH
    ):
        raise PluginRunUnavailable("the plugin's credential is not usable")
    # As principal resolution reads them: suspended or deleted refuses.
    if not await parties_active(session, analysis.submitted_by, credential.user_id):
        raise PluginRunUnavailable("the run's launcher or payer is suspended")
    return _CheckedRole(role, pick, cli.run, credential)


def _unrotated(
    credential: UserCredential, rotated: frozenset[str], moment: datetime
) -> bool:
    """A sign-in still due at *moment* whose secret is not one the batch published: the
    batch logged why it skipped it, or an edit replaced it after the batch."""
    return (
        (credential.provider, credential.kind) in REFRESHABLE
        and credential.secret_ref not in rotated
        # Review (PR 1235), shown not to occur: 75 recorded plugin runs took at most
        # 40 minutes (median 11), so the provider's lead (grok: 5 of its token's 6
        # hours) covers a run with room to spare.
        and refresh_due(credential, within=preflight_lead(credential), now=moment)
    )


async def _activate_role(
    deps: PluginRunDeps,
    session: AsyncSession,
    analysis: Analysis,
    checked: _CheckedRole,
) -> _RoleLaunch:
    """Mint a checked role's gateway key when its credential is an API key, as launch
    needs it."""
    credential = checked.credential
    route = await session.get(
        PluginRunGatewayRoute,
        (analysis.analysis_id, checked.role),
        with_for_update=True,
    )
    if credential.kind in GATEWAY_KINDS and route is None:
        raise PluginRunUnavailable(NO_ROUTE)
    # Review (PR 1614), shown not to occur: a launch failing after the mint still
    # reaches `plugin_run_finish` (the workflow's `finally`), which revokes by alias
    # when no token was saved; a failed revoke is retried. Minting under this lock, as
    # jobs' `_gateway_runtime` does, stops a twin.
    runtime = (
        await activate_gateway(deps, session, route, payer=credential.user_id)
        if route is not None and credential.kind is not CredentialKind.API_PROXY
        else None
    )
    return _RoleLaunch(
        checked.role,
        checked.pick,
        checked.run,
        credential.kind,
        credential.provider,
        credential.credential_id,
        credential.secret_ref,
        runtime,
        credential if credential.kind is CredentialKind.API_PROXY else None,
    )


async def _role_secret(
    deps: PluginRunDeps, item: _RoleLaunch, analysis_id: str
) -> tuple[_RoleLaunch, str]:
    """A role at the ref read, and what its CLI is handed: its run's gateway key, or the
    stored sign-in without the refresh token a trial would not get either."""
    if item.runtime is not None:
        # The CLI holds the run's gateway key; the stored key stays at the gateway.
        return item, item.runtime.key
    ref, stored = await claimed_secret(
        deps.sessions, deps.store, item.credential_id, item.secret_ref
    )
    if item.proxy is not None:
        if ref != item.proxy.secret_ref:
            raise PluginRunUnavailable("The proxy was replaced during launch")
        return item, proxy_key(
            item.proxy, stored, ProxyUse("analysis", analysis_id, (item.model,))
        )
    secret = agent_secret(item.run, item.provider, item.kind, stored)
    return replace(item, secret_ref=ref), secret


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
    if analysis.target_kind in (
        AnalysisTarget.COMPARISON,
        AnalysisTarget.REFINEMENT,
        AnalysisTarget.EVENT,
    ):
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
    "escalate_stuck_release",
    "plugin_run_workflow_id",
]

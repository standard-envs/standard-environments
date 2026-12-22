"""Durable Cloud Run leases for private conversational plugins."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from fastapi import HTTPException
from temporalio import activity
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy
from temporalio.exceptions import ApplicationError

from ge_api.db.background import retry_beside, run_beside
from ge_api.db.tables import PluginRunGatewayRoute, UserCredential
from ge_api.db.tables.task_qa import TaskQaSession, TaskQaTurn
from ge_api.services.api_proxy import ProxyUse, proxy_address, proxy_key
from ge_api.services.credentials import (
    REFRESHABLE,
    claim_credential_use,
    claimed_secret,
    preflight_lead,
    refresh_subscription_credential_if_due,
    refreshable_sign_in,
)
from ge_api.services.gateway_activation import activate_gateway
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.task_qa import (
    ACTIVE_TURNS,
    append_event,
    runtime_allowed,
)
from ge_api.services.task_qa_expiry import mark_expiring_sessions
from ge_cli_core.models.credential import GATEWAY_KINDS
from ge_core.adapters.cloud_run_jobs import ExecutionState
from ge_core.models.credential import CredentialKind, agent_secret
from ge_core.pinned_clis import pinned_cli
from ge_core.plugin_exec import CredentialKind as RuntimeCredential
from ge_core.plugin_session import SESSION_ORDER_ENV, SessionOrder
from ge_core.run_plugins import DEFAULT_ROLE
from ge_core.task_qa import task_qa_workflow_id
from ge_worker.lost_launches import launched_execution
from ge_worker.metering import (
    close_cloud_run,
    cloud_run_recorder,
    conversation_feature,
    record_cloud_run_start,
    task_qa_attempt_key,
)
from ge_worker.plugin_runs import (
    NO_ROUTE,
    STARTED_CANCELLED,
    PluginRunDeps,
    Seen,
    escalate_stuck_release,
    release_route,
    started_failure,
)

logger = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    """Attach UTC when a parsed timestamp carries no zone."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def session_revoked(
    db: Any, row: TaskQaSession, *, now: datetime | None = None
) -> bool:
    """Whether the session's owner, credential or plugin settings no longer allow it."""
    principal = await DatabasePrincipalRepository.read_principal(db, row.owner_id)
    if principal is None:
        return True
    try:
        await runtime_allowed(db, row, principal, now=now)
    except HTTPException:
        return True
    return False


class TaskQaActivities:
    """One fenced generation per warm container, using the existing plugin job."""

    def __init__(
        self,
        deps: PluginRunDeps | None,
        client: Client,
        queue: str,
        deployment: str,
        api_url: str,
        sessions: Any,
    ) -> None:
        """Reuse plugin infrastructure while keeping conversation leases separate."""
        self.deps, self.client, self.queue = deps, client, queue
        self.deployment, self.api_url = deployment, api_url
        self.sessions = sessions

    @activity.defn(name="dispatch_task_qa")
    async def dispatch(self) -> int:
        """Reconcile queued and unlaunched leases into idempotent workflows."""
        async with self.sessions() as db, db.begin():
            rows = list(
                await db.scalars(
                    sa.select(TaskQaSession)
                    .where(
                        TaskQaSession.deployment == self.deployment,
                        sa.or_(
                            TaskQaSession.status == "queued",
                            sa.and_(
                                TaskQaSession.status == "starting",
                                TaskQaSession.execution.is_(None),
                            ),
                        ),
                    )
                    .with_for_update(skip_locked=True)
                    .limit(100)
                )
            )
            pending = []
            for row in rows:
                if self.deps is None or not self.api_url:
                    await self._fail(
                        db,
                        row,
                        "Configure the plugin job and GE_WORKER_TASK_QA_API_URL",
                    )
                    continue
                if row.status == "queued":
                    row.generation += 1
                    row.status, row.execution = "starting", None
                pending.append((str(row.session_id), row.generation))
        for session_id, generation in pending:
            activity.heartbeat()
            await self.client.start_workflow(
                "TaskQaWorkflow",
                args=[session_id, generation],
                id=task_qa_workflow_id(session_id, generation),
                task_queue=self.queue,
                id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
            )
        return len(pending)

    @activity.defn(name="task_qa_launch")
    async def launch(self, session_id: str, generation: int) -> str:
        """Launch once; the generation capability fences any orphaned execution."""
        assert self.deps is not None
        deps = self.deps
        token = secrets.token_urlsafe(48)
        async with deps.sessions() as db, db.begin():
            row = await db.get(TaskQaSession, UUID(session_id), with_for_update=True)
            if (
                row is None
                or row.generation != generation
                or row.status != "starting"
                or row.deployment != self.deployment
            ):
                return ""
            principal = await DatabasePrincipalRepository.read_principal(
                db, row.owner_id
            )
            if principal is None:
                raise ValueError("Conversation owner is inactive")
            await runtime_allowed(db, row, principal)
            credential = await db.get_one(UserCredential, row.credential_id)
            cli = pinned_cli(row.agent)
            if cli is None or cli.run is None:
                raise ValueError(f"{row.agent} cannot run plugins")
            if (credential.provider, credential.kind) in REFRESHABLE:
                await refresh_subscription_credential_if_due(
                    db,
                    deps.store,
                    credential_id=credential.credential_id,
                    user_id=credential.user_id,
                    within=preflight_lead(credential),
                )
            secret_ref = credential.secret_ref
            provider, kind = credential.provider, credential.kind
            credential_id = credential.credential_id
            owner, plugin, organization = row.owner_id, row.plugin, row.organization_id
            route = await db.get(
                PluginRunGatewayRoute,
                (row.session_id, DEFAULT_ROLE),
                with_for_update=True,
            )
            if kind in GATEWAY_KINDS and route is None:
                raise ValueError(NO_ROUTE)
            # Each generation gets its own key; minting it revokes the previous one.
            # Review (PR 1614), edge case: a commit failing after the mint leaves the
            # key live until the next mint revokes its alias or 16 days pass; nothing
            # holds it, as the generation secret is written only after this commit.
            runtime = (
                await activate_gateway(deps, db, route, payer=credential.user_id)
                if route is not None and kind is not CredentialKind.API_PROXY
                else None
            )
            row.token_hash = hashlib.sha256(token.encode()).hexdigest()
            order = SessionOrder(
                session_id=UUID(session_id),
                generation=generation,
                api_url=self.api_url,
                # Review (PR 1328): this PR ships the field before a second chat
                # plugin exists, so no order naming one meets an image without it.
                plugin=plugin,
                model=row.model,
                effort=row.effort,
                cli=row.agent,
                plugin_version=row.plugin_version,
                skill_text=row.skill_text,
                checkpoint_digest=row.checkpoint_digest,
                thread_id=row.thread_id,
                token_totals=row.token_totals,
                credential=RuntimeCredential.SIGNIN
                if credential.kind is CredentialKind.OAUTH_SUBSCRIPTION
                else RuntimeCredential.API_KEY,
                cas_bucket=deps.cas_bucket,
                cas_project=deps.cas_project,
                secret_version="pending",
                gateway_base_url=proxy_address(credential)
                if kind is CredentialKind.API_PROXY
                else runtime.base_url
                if runtime is not None
                else None,
            )
        async with deps.sessions() as db, db.begin():
            # The ref the claim saw: an edit it waited for may have replaced the blob.
            secret_ref = await claim_credential_use(
                db, credential_id, prepared_ref=secret_ref
            )
        if runtime is not None:
            # The CLI holds the generation's gateway key; the stored key stays there.
            secret = runtime.key
        else:
            secret_ref, stored = await claimed_secret(
                deps.sessions, deps.store, credential_id, secret_ref
            )
            if kind is CredentialKind.API_PROXY:
                if secret_ref != credential.secret_ref:
                    raise ValueError("The proxy was replaced during launch")
                secret = proxy_key(
                    credential,
                    stored,
                    ProxyUse("chat", session_id, (order.model,), str(generation)),
                )
            else:
                secret = agent_secret(cli.run, provider, kind, stored)
        version = await deps.secrets.ensure_secret(
            f"ge-task-qa-{session_id}-{generation}",
            json.dumps(
                {"credential": secret, "capability": token, "source_ref": secret_ref}
            ).encode(),
            accessor=deps.job_account,
            labels={"ge-task-qa": session_id},
            allow_version_add=True,
        )
        order.secret_version = version
        execution = await deps.jobs.run(
            # Defaults stay out, so a job still on the previous image takes the order.
            {SESSION_ORDER_ENV: order.model_dump_json(exclude_defaults=True)},
            timeout_seconds=7200,
            record=cloud_run_recorder(
                deps.sessions,
                attempt_key=task_qa_attempt_key(session_id, generation),
                user_id=owner,
                organization_id=str(organization) if organization else None,
                feature=conversation_feature(plugin),
                subject_kind="task_qa_session",
                subject_id=session_id,
            ),
        )
        try:
            async with deps.sessions() as db, db.begin():
                row = await db.get_one(
                    TaskQaSession, UUID(session_id), with_for_update=True
                )
                if row.generation != generation or row.status not in (
                    "starting",
                    "running",
                ):
                    await deps.jobs.cancel(execution)
                    return ""
                row.execution = execution
        except BaseException as exc:
            failure_type, message = started_failure(exc, str(exc) or type(exc).__name__)
            try:
                await deps.jobs.cancel(execution)
            except BaseException as cancel_exc:
                cancel_type, cancelled = started_failure(cancel_exc, str(cancel_exc))
                if cancel_type == STARTED_CANCELLED:
                    raise
                message += f"; cancellation failed: {cancelled}"
            if failure_type == STARTED_CANCELLED:
                raise
            # The error carries the handle, as in trace conversions, so finish can stop
            # the execution without the attempt-key lookup (STA-457 review).
            raise ApplicationError(
                message, execution, type=failure_type, non_retryable=True
            ) from exc
        return execution

    @activity.defn(name="task_qa_poll")
    async def poll(
        self,
        session_id: str,
        generation: int,
        execution: str,
        workflow_now: str | None = None,
    ) -> Seen:
        """Cancel revoked leases and let the container checkpoint on idle exit."""
        assert self.deps is not None
        moment = (
            None
            if workflow_now is None
            else max(datetime.now(UTC), _utc(datetime.fromisoformat(workflow_now)))
        )
        expires_at: datetime | None = None
        async with self.deps.sessions() as db:
            row = await db.get(TaskQaSession, UUID(session_id))
            stop = (
                row is None
                or row.generation != generation
                or row.status not in ("starting", "running")
                or await session_revoked(db, row, now=moment)
            )
            if not stop and row is not None and row.credential_id is not None:
                expires_at = await db.scalar(
                    sa.select(UserCredential.expires_at).where(
                        UserCredential.credential_id == row.credential_id,
                        sa.not_(refreshable_sign_in()),
                    )
                )
        if stop:
            await self.deps.jobs.cancel(execution)
        view = await self.deps.jobs.get(execution)
        if stop and view is not None and view.state is ExecutionState.RUNNING:
            # No event reaches a row past `running`: `finish` waits out the stop.
            return Seen(state=ExecutionState.CANCELLED, message=view.message)
        live = not stop and view is not None and view.state is ExecutionState.RUNNING
        if live and view is not None and view.start_time is not None:
            await record_cloud_run_start(
                self.deps.sessions,
                task_qa_attempt_key(session_id, generation),
                view.start_time,
            )
        return Seen(
            state=view.state if view else ExecutionState.FAILED,
            message=view.message if view else "Conversation runtime is gone",
            expires_at=expires_at if live else None,
        )

    @staticmethod
    async def _fail(db: Any, row: TaskQaSession, message: str) -> None:
        """End outstanding turns explicitly; a later user message can resume."""
        row.status, row.error, row.token_hash = "failed", message, None
        turns = await db.scalars(
            sa.select(TaskQaTurn).where(
                TaskQaTurn.session_id == row.session_id,
                TaskQaTurn.status.in_(ACTIVE_TURNS),
            )
        )
        for turn in turns:
            turn.status = "failed"
            await append_event(
                db, row, "failed", {"error": message}, turn_id=turn.turn_id
            )

    async def publish_rotation(self, session_id: str, generation: int) -> None:
        """Publish only a verified CLI refresh while its source credential
        still exists."""
        from ge_api.services.credentials import publish_rotated_sign_in
        from ge_core.cli_listing import listing_row, rotation_of

        assert self.deps is not None
        base = (
            f"projects/{self.deps.secret_project}/secrets/"
            f"ge-task-qa-{session_id}-{generation}/versions/"
        )
        handed = json.loads(await self.deps.secrets.read_secret_version(base + "1"))
        current = json.loads(
            await self.deps.secrets.read_secret_version(base + "latest")
        )
        if current["credential"] == handed["credential"]:
            return
        async with self.deps.sessions() as db, db.begin():
            row = await db.get(TaskQaSession, UUID(session_id))
            credential = (
                await db.get(UserCredential, row.credential_id)
                if row and row.credential_id
                else None
            )
            listing = listing_row(row.agent) if row else None
            if credential is None or listing is None:
                return
            blob = rotation_of(listing, handed["credential"], current["credential"])
            if blob:
                await publish_rotated_sign_in(
                    db,
                    self.deps.store,
                    credential_id=credential.credential_id,
                    user_id=credential.user_id,
                    source_ref=handed["source_ref"],
                    blob=blob,
                )

    @activity.defn(name="task_qa_finish")
    async def finish(
        self, session_id: str, generation: int, execution: str, error: str
    ) -> None:
        """Fence the finished process and remove only its generation's secret."""
        assert self.deps is not None
        async with self.deps.sessions() as db:
            row = await db.get(TaskQaSession, UUID(session_id))
            if row is not None:
                if row.deployment != self.deployment:
                    return
                if row.generation == generation:
                    execution = execution or row.execution or ""
        if not execution:
            # A launch that died before the handle write is found by its attempt key.
            execution = await launched_execution(
                self.deps.sessions,
                self.deps.jobs,
                subject_kind="task_qa_session",
                subject_id=session_id,
                attempt_key=task_qa_attempt_key(session_id, generation),
            )
        if execution and error:
            await self.deps.jobs.cancel(execution)
            # As plugin-run finish: the secret and usage close wait until it stopped.
            stopped = await self.deps.jobs.get(execution)
            if stopped is not None and stopped.state is ExecutionState.RUNNING:
                raise RuntimeError("Task QA execution is still stopping; retry finish")
        try:
            try:
                await self.publish_rotation(session_id, generation)
            except Exception as exc:
                logger.warning(
                    "Task QA %s: credential refresh not retained (%s)",
                    session_id,
                    type(exc).__name__,
                )
            async with self.deps.sessions() as db, db.begin():
                row = await db.get(
                    TaskQaSession, UUID(session_id), with_for_update=True
                )
                if (
                    row is not None
                    and row.deployment == self.deployment
                    and row.generation == generation
                    and row.status in ("starting", "running")
                ):
                    await self._fail(
                        db,
                        row,
                        error or "Runtime stopped before saving its final checkpoint",
                    )
            # Last, inside the guard: the close fails open, and the secret below is
            # deleted even if a books error escapes it.
            await close_cloud_run(
                self.deps.sessions,
                self.deps.jobs,
                task_qa_attempt_key(session_id, generation),
                execution,
            )
        finally:
            try:
                await self._release_gateway(session_id, generation)
            finally:
                # A route bookkeeping error never keeps the generation's secret.
                await self.deps.secrets.delete_secret(
                    f"ge-task-qa-{session_id}-{generation}"
                )

    async def _release_gateway(self, session_id: str, generation: int) -> list[str]:
        """Revoke the generation's gateway key unless a later generation's launch, which
        holds this lock while it mints, already replaced it; returns live roles."""
        assert self.deps is not None
        async with self.deps.sessions() as db, db.begin():
            row = await db.get(TaskQaSession, UUID(session_id), with_for_update=True)
            # Review (PR 1614), shown not to occur: if the newer generation never mints,
            # its own finish (the workflow's `finally`) is current and revokes this
            # generation's token, which `released_at` still leaves unreleased.
            if row is None or row.generation == generation:
                return await release_route(self.deps, db, session_id)
        return []

    @activity.defn(name="task_qa_release_gateway")
    async def release_gateway(self, session_id: str, generation: int) -> None:
        """Revoke the generation's key once finish retired it; raise while one is live,
        so the workflow retries this step alone."""
        assert self.deps is not None
        # Review: `finish` returns early on the same condition, so both callers release
        # only this stack's keys; the read here is one primary-key lookup.
        async with self.deps.sessions() as db:
            row = await db.get(TaskQaSession, UUID(session_id))
        if row is not None and row.deployment != self.deployment:
            return
        if live := await self._release_gateway(session_id, generation):
            escalate_stuck_release(f"conversation {session_id}", live)
            raise RuntimeError(
                f"gateway key for conversation {session_id} not revoked: "
                f"{', '.join(live)}"
            )

    def all(self) -> list[Any]:
        """Activities registered on the control worker."""
        return [
            self.dispatch,
            self.launch,
            self.poll,
            self.finish,
            self.release_gateway,
        ]


#: Start-pass log label and single-retry key for live expiring conversations.
EXPIRING_SESSIONS_PASS = "expiring Task QA sessions start pass"


async def _wake_expiring_sessions_once(
    sessions: Any, deployment: str, wake: Callable[[list[UUID]], Awaitable[int]]
) -> None:
    """Mark and wake live sessions on expiring credentials so pre-deploy runs arm it."""
    async with sessions() as db, db.begin():
        session_ids = await mark_expiring_sessions(db, deployment=deployment)
    if session_ids:
        await wake(session_ids)


def wake_expiring_sessions_beside(
    service: Any, wake: Callable[[list[UUID]], Awaitable[int]]
) -> None:
    """Wake live sessions on expiring credentials once at start so pre-deploy runs arm
    the deadline; *wake* signals Task QA workflows, and a failed pass retries."""
    once = functools.partial(
        _wake_expiring_sessions_once, service.sessionmaker, service.deployment, wake
    )

    async def start() -> None:
        """Run the start pass once, arming failure-only backoff if it raises."""
        try:
            await once()
        except Exception:
            retry_beside(once, EXPIRING_SESSIONS_PASS, EXPIRING_SESSIONS_PASS)
            raise

    run_beside(start, EXPIRING_SESSIONS_PASS)

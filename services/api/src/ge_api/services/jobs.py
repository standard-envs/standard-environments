"""Submitting a plain Harbor run against a task we already hold (ticket 014).

Every trial in the database arrived by importing a job directory someone ran by
hand, or -- since 010 -- by the gate ladder, which submits its own jobs and
names its own agents. Neither is the thing SPEC 8.7 item 1 actually promises:
*a lab hands us a job, and we run it*. This module is that entrypoint.

**It is deliberately thin, and the thinness is the design.** Everything hard is
already built and this file must not grow a second copy of any of it:

* the queue is `job_submissions` (`ge_worker.store`), leased with
  `FOR UPDATE SKIP LOCKED`;
* the pre-flight refusal is `CostMeter.check_ceiling`, called here for the same
  reason `enqueue_gate_run` calls it -- a refusal has to reach the person who
  asked, and refusing at dequeue time tells them minutes later;
* the bytes are rebuilt on disk by `materialise_bundle`, keyed by content, and
  the *worker* does that rather than this module, because the process that runs
  Harbor is the one that needs Harbor's inputs on a filesystem it can see (D12);
* fan-out across agents and models, concurrency, retries and pass@k are all
  Harbor's. If any of them appears here the seam has slipped (D11).

So what is left is: name the bundle, name the agents, check the ceiling, insert
a row. That is the whole submission path, and it is short because the durable
parts were built first.

**Why there is no `job_submissions.task_id`.** A gate job has
`validity_gate_runs` to look its task up in; a plain job has no such row, and
adding a column would mean a migration plus a backfill for every job already
queued. It is not needed: `bundle_path` promises the materialised path is a pure
function of the archive digest, so `digest_from_bundle_path` recovers the digest
from the config the job already carries. One fact, stored once, in the place
Harbor is going to read it from anyway.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import JobCredential, JobSubmission, Task
from ge_api.services.credentials import select_credentials_for_job
from ge_api.services.gate import (
    bundle_path,
    digest_from_bundle_path,
    materialise_bundle,
)
from ge_api.services.job_env import JobEnvRefused, build_job_env
from ge_core.models.credential import CredentialRole
from ge_core.ports.meter import CostMeter, enforce_ceiling
from ge_core.ports.runner import JobRunner, RunHandle, RunStatus, RuntimeState
from ge_core.ports.storage import ObjectStorage

logger = logging.getLogger(__name__)

#: Routing key for an ordinary Harbor run. The same string `ge_worker.store`
#: uses as its default kind and as the value the column defaults to; named here
#: so `ge_api` does not import the worker (`ge-worker` depends on `ge-api`, so
#: the other direction is a cycle).
HARBOR_RUN_KIND = "harbor_run"
DEFAULT_JOB_ESTIMATED_TOKENS_PER_TRIAL = 100_000
DEFAULT_JOB_BLENDED_USD_PER_MILLION_TOKENS = 15.0


class JobSubmissionRefused(RuntimeError):
    """The job cannot be run against the task it named.

    A task with no `archive_digest` has no bundle in the store, so there is
    nothing to put on disk for Harbor to read. Raised rather than enqueued and
    failed later: a job that can never launch should be refused while the
    caller is still there to be told.
    """


class JobCancellationRefused(RuntimeError):
    """Cancellation cannot yet be aimed at a durable external runtime."""


def estimate_task_job_usd(
    *,
    agents: list[str],
    models: list[str] | None,
    n_attempts: int,
    tokens_per_trial: int,
    usd_per_million_tokens: float,
) -> float:
    """Return a transparent estimate from Harbor's actual fan-out.

    We do not yet have task/model history (ticket 110), so every trial uses one
    blended token count and rate. It is crude, but unlike a caller-chosen zero
    it scales with the work Harbor will create: agents x models x attempts.
    """
    model_count = len(models) if models else 1
    trial_count = len(agents) * model_count * n_attempts
    return round(
        trial_count * tokens_per_trial * usd_per_million_tokens / 1_000_000,
        6,
    )


async def request_job_cancellation(job: JobSubmission, *, runner: JobRunner) -> None:
    """Signal cancellation without stealing terminal cleanup from the worker.

    Pending work has no runtime and can become terminal immediately. A launched
    job stays ``running`` in the durable row until the worker observes the
    cancelled handle, proves runtime shutdown, destroys materialised credential
    files, and acknowledges the lease. Marking it cancelled here would make
    that cleanup unreachable.
    """
    if job.status in (RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED):
        return
    if job.status is RunStatus.PENDING:
        runtime_state = await _cancellable_runtime_state(job, runner=runner)
        if runtime_state is RuntimeState.ACTIVE:
            raise JobCancellationRefused(
                "job runtime is still active; wait for the worker to recover it "
                "before retrying cancellation"
            )
        if runtime_state is RuntimeState.UNKNOWN:
            raise JobCancellationRefused(
                "job runtime identity cannot be verified; cancellation refused"
            )
        discard = getattr(runner, "discard_secrets", None)
        if discard is not None:
            try:
                discard(job.job_id)
            except Exception as exc:  # noqa: BLE001 -- terminal cleanup fails closed
                logger.warning("could not discard run secrets for %s", job.job_id)
                raise JobCancellationRefused(
                    "job credential cleanup could not be completed; "
                    "cancellation refused"
                ) from exc
        job.status = RunStatus.CANCELLED
        job.finished_at = datetime.now(UTC)
        job.lease_token = None
        job.lease_expires_at = None
        return
    if job.external_ref is None:
        # The worker has reserved capacity but has not yet published a handle.
        # Pretending this is cancelled races a launch that cannot be addressed.
        raise JobCancellationRefused(
            "job is being launched and has no external reference yet; "
            "retry cancellation"
        )

    runtime_state = await _cancellable_runtime_state(job, runner=runner)
    if runtime_state is RuntimeState.INACTIVE:
        raise JobCancellationRefused(
            "job runtime is no longer active; wait for the worker to record "
            "its terminal state"
        )
    if runtime_state is RuntimeState.UNKNOWN:
        raise JobCancellationRefused(
            "job runtime identity cannot be verified; cancellation refused"
        )

    cancelled = await runner.cancel(
        RunHandle(
            job_id=job.job_id,
            status=RunStatus.RUNNING,
            external_ref=job.external_ref,
            output_dir=Path(job.output_dir) if job.output_dir else None,
            started_at=job.started_at,
        )
    )
    if cancelled.status is not RunStatus.CANCELLED:
        raise JobCancellationRefused(
            "runner did not confirm cancellation; the job remains active"
        )


async def _cancellable_runtime_state(
    job: JobSubmission, *, runner: JobRunner
) -> RuntimeState | None:
    """Read an adapter's durable runtime proof when it has one.

    Local execution has a kernel-backed start identity, while a future cloud
    adapter may use an opaque provider handle and implement only ``JobRunner``.
    Absence therefore delegates to that adapter's ``cancel`` method; a present
    probe always fails closed when it errors or returns an unknown value.
    """
    probe = getattr(runner, "runtime_state", None)
    if probe is None:
        return None
    try:
        state = await probe(job.job_id)
    except Exception as exc:  # noqa: BLE001 -- an unprovable runtime is unsafe
        logger.warning("could not prove runtime state for %s", job.job_id)
        raise JobCancellationRefused(
            "job runtime identity cannot be verified; cancellation refused"
        ) from exc
    if state not in (RuntimeState.ACTIVE, RuntimeState.INACTIVE, RuntimeState.UNKNOWN):
        raise JobCancellationRefused(
            "job runtime identity cannot be verified; cancellation refused"
        )
    return state


def task_job_config(
    bundle_root: Path,
    task: Task,
    *,
    agents: list[str],
    models: list[str] | None = None,
    n_attempts: int = 1,
) -> dict[str, Any]:
    """The Harbor `JobConfig` for one task, as a plain dict.

    Mirrors `gate_job_config` down to the omissions: `job_name` and `jobs_dir`
    are absent because `LocalHarborRunner` pins both, and setting them here
    would be a second place the output path is decided.

    **The model is a field on the agent, not a fan-out list beside it.**
    `JobConfig` has `agents`, `datasets` and `tasks` and no `models`
    (`harbor/models/job/config.py`), so a top-level `models` key is *ignored* --
    pydantic drops unknown fields rather than rejecting them, which means
    asking for a model this way is a no-op that reports success. Ticket 015
    found it the expensive way: a run submitted with `--model claude-sonnet-5`
    came back with `agent_info.model_info = null`, having quietly used whatever
    the agent's CLI defaults to. The model lives on `AgentConfig.model_name`,
    and agents x models is expanded here into one agent entry per pair --
    exactly what Harbor's own CLI does with `-a` and `-m`
    (`harbor/cli/jobs.py`, `if model_names is not None`). Fanning out is still
    Harbor's: what we hand it is the matrix, not a loop.

    Models are omitted entirely when empty rather than sent as `null` per
    agent. `nop` and `oracle` drive no model at all.

    The path is the materialised one, which does not exist yet. That is
    deliberate: it is a pure function of the archive digest, so the config is
    complete at enqueue time and the worker rebuilds the bytes at claim time.
    """
    entries: list[dict[str, Any]] = (
        [{"name": agent, "model_name": model} for agent in agents for model in models]
        if models
        else [{"name": agent} for agent in agents]
    )
    return {
        "n_attempts": n_attempts,
        "agents": entries,
        "tasks": [{"path": str(bundle_path(bundle_root, task.archive_digest or ""))}],
    }


async def submit_task_job(
    session: AsyncSession,
    task: Task,
    *,
    meter: CostMeter,
    bundle_root: Path,
    agents: list[str],
    models: list[str] | None = None,
    n_attempts: int = 1,
    submitted_by: str | None = None,
    estimated_usd: float | None = None,
    estimated_tokens_per_trial: int = DEFAULT_JOB_ESTIMATED_TOKENS_PER_TRIAL,
    blended_usd_per_million_tokens: float = (
        DEFAULT_JOB_BLENDED_USD_PER_MILLION_TOKENS
    ),
    environment: str = "docker",
    max_attempts: int = 3,
    litellm_key: str | None = None,
    credential_id: UUID | None = None,
    judge_credential_id: UUID | None = None,
    env: dict[str, str] | None = None,
) -> JobSubmission:
    """Queue one Harbor run against one stored task version.

    **The ceiling is checked before the row is written, not before the runner is
    started.** Those are different moments and the earlier one is the one that
    can still be communicated: `SpendRefused` propagates out of here to the
    caller who is still holding the connection, and nothing is enqueued -- so a
    refused job leaves no trace to be reconciled, retried, or wondered about
    later. That property is asserted rather than assumed
    (`test_a_refused_job_leaves_nothing_in_the_queue`).

    `SpendRefused` is not caught and degraded into a smaller run. Silently
    shrinking a lab's job is worse than refusing it: they would not find out
    until the results were wrong.

    **The BYO credential is attached here, not at launch, and not never.** The
    vault is only real if a submission path puts an id on the row -- before
    this, `job_submissions.credential_id` was NULL for every job any production
    caller created, so a contributor could register a credential, submit, and
    watch the run go out platform-metered with nothing anywhere saying why.
    A caller may name one explicitly; otherwise `select_credential_for_agents`
    picks the unambiguous one and returns None when there is no unambiguous
    answer, which leaves the pre-vault behaviour exactly intact.
    """
    if not agents:
        raise JobSubmissionRefused("a job needs at least one agent to run")
    if not task.archive_digest:
        raise JobSubmissionRefused(
            f"task {task.task_id} has no archive_digest; there is no bundle to run"
        )

    server_estimate = estimate_task_job_usd(
        agents=agents,
        models=models,
        n_attempts=n_attempts,
        tokens_per_trial=estimated_tokens_per_trial,
        usd_per_million_tokens=blended_usd_per_million_tokens,
    )
    # A caller may know that a particular task costs more. It may never claim
    # less than the platform can derive from the requested fan-out, whatever
    # API/CLI/service entrypoint reached this function.
    estimated_usd = max(server_estimate, estimated_usd or 0.0)
    await enforce_ceiling(meter, user_id=submitted_by, estimated_usd=estimated_usd)

    bindings: dict[CredentialRole, UUID] = {}
    if submitted_by is None and (credential_id or judge_credential_id):
        # Silently dropping it was the invisible BYO-to-platform downgrade the
        # worker's own guard exists to stop -- and dropping it here meant that
        # guard could never fire, because the binding never reached the row.
        # A credential is scoped to a user, so this is unresolvable rather than
        # unprivileged.
        raise JobSubmissionRefused(
            "a job naming a credential must name a submitter to scope it to"
        )
    try:
        env_rows = build_job_env(env)
    except JobEnvRefused as exc:
        raise JobSubmissionRefused(str(exc)) from exc

    if submitted_by is not None:
        selected = await select_credentials_for_job(
            session,
            user_id=submitted_by,
            agents=agents,
            agent_credential_id=credential_id,
            judge_credential_id=judge_credential_id,
        )
        bindings = {role: c.credential_id for role, c in selected.items()}

    job = JobSubmission(
        # Built before the insert so one flush persists the job and everything
        # hanging off it, and nothing lazy-loads a collection afterwards.
        credentials=[
            JobCredential(role=role, credential_id=bound)
            for role, bound in bindings.items()
        ],
        env=env_rows,
        kind=HARBOR_RUN_KIND,
        submitted_by=submitted_by,
        status=RunStatus.PENDING,
        environment=environment,
        harbor_job_config=task_job_config(
            bundle_root, task, agents=agents, models=models, n_attempts=n_attempts
        ),
        estimated_usd=estimated_usd,
        litellm_key=litellm_key,
        max_attempts=max_attempts,
    )
    session.add(job)
    await session.flush()

    logger.info(
        "queued job %s for task %s agents=%s credentials=%s",
        job.job_id,
        task.task_id,
        agents,
        sorted(role.value for role in bindings),
    )
    return job


async def prepare_task_job(
    job: JobSubmission, *, storage: ObjectStorage, bundle_root: Path
) -> list[Path]:
    """Put every bundle the job names on disk. Returns the roots materialised.

    Called from the worker's claim path, the same place and for the same reason
    as `prepare_gate_run`.

    **Only paths that are ours are touched.** A config entry is materialised
    when it sits directly under the configured `bundle_root` *and* its leaf name
    parses as a digest; anything else -- a path into an on-disk corpus checkout,
    which is how a large apex task will be run before it is ever ingested -- is
    left exactly as the caller wrote it. Both conditions, not either: the name
    check alone would let a config aim a digest-shaped directory anywhere on the
    filesystem and have us unpack into it, and the location check alone would
    have us try to materialise a hand-made directory someone dropped in the
    cache. A path we do not recognise is not an error, it is a path that needs
    no work.

    Idempotent by content address, so a retry, a second worker, or a restart all
    cost at most one extra unpack.
    """
    root = Path(bundle_root).resolve()
    materialised: list[Path] = []
    for entry in job.harbor_job_config.get("tasks") or []:
        raw = entry.get("path") if isinstance(entry, dict) else None
        if not raw:
            continue
        target = Path(raw)
        if target.parent.resolve() != root:
            continue
        digest = digest_from_bundle_path(target)
        if digest is None:
            continue
        materialised.append(await materialise_bundle(storage, digest, root))
    return materialised

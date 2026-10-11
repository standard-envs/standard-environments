"""In-app analysis: a `ge_analyze` job runs the analysis plugin's stored skill on a lane
machine with a key of the user's own, publishes with `launch=<id>`, then loses it."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import sqlalchemy as sa
import tomlkit
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.analysis_targets import AnalysisStatus, AnalysisTarget
from ge_api.db.tables import (
    Analysis,
    AnalysisPlugin,
    JobCredential,
    JobSubmission,
    SkillOverlay,
)
from ge_api.schemas import SandboxSelection
from ge_api.services.analyses import (
    AnalysisRefused,
    AnalysisTargetSpec,
    add_analysis,
    list_analyses,
    named_jobs,
    resolve_target,
    target_row,
)
from ge_api.services.api_keys import issue_job_key, revoke_job_key
from ge_api.services.authoring import store_task_scaffold
from ge_api.services.credentials import read_credential
from ge_api.services.jobs import (
    JobSubmissionRefused,
    sandbox_columns,
    validate_models_for_selected_credential,
)
from ge_api.services.sandbox import resolve_sandbox
from ge_api.services.trial_analysis import (
    TrialAnalysisRefused,
    resolve_agent_credential,
)
from ge_api.settings import CredentialModelCatalog
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.bundle import skill_reference, task_reference
from ge_core.config import RunnerSettings, Settings
from ge_core.harbor.scaffold import ScaffoldFile, build_task_scaffold
from ge_core.models.credential import CredentialRole
from ge_core.models.task import ReviewState
from ge_core.ports.identity import Principal, Role
from ge_core.ports.runner import RunStatus
from ge_core.ports.storage import ObjectStorage

GE_ANALYZE_KIND = "ge_analyze"
#: The registry row the launch reads; another plugin would be another row.
PLUGIN_NAME = "run-analysis"
#: The `analyses.producer` column's length cap (`producer_length`).
PRODUCER_MAX = 200
#: The web bridge path that forwards an API key to the API (`proxy.ts`).
API_BRIDGE_PATH = "/api/ge"
#: Where the agent writes the analysis on its machine.
WORK_DIR = "/app/analysis"
#: A job's key outlives no job: revoked at its end, and expired by then regardless.
KEY_LIFETIME = timedelta(days=1)
#: The agent's time to fetch, read and publish an analysis; under long-horizon.
ANALYSIS_AGENT_TIMEOUT_SEC = 2 * 60 * 60.0
#: The agent's environment, named once for the instruction and the worker.
KEY_ENV, URL_ENV, LAUNCH_ENV = (
    "RUN_ANALYSIS_API_KEY",
    "RUN_ANALYSIS_API_URL",
    "RUN_ANALYSIS_LAUNCH",
)


class AnalysisLaunchRefused(RuntimeError):
    """The launch cannot run; `code` is what a launch control shows."""

    def __init__(self, message: str, *, code: str) -> None:
        """A refusal saying *message*, with the *code* the control maps to a repair."""
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AnalysisLaunchOptions:
    """What a launch control may offer: the harnesses the plugin has passed a live
    run on, or why this deployment cannot launch at all."""

    agents: tuple[str, ...]
    version: str | None
    refusal: str | None


def api_url(settings: Settings) -> str | None:
    """The URL a lane machine calls the API at, or None when no web origin is set."""
    return f"{settings.web_origin}{API_BRIDGE_PATH}" if settings.web_origin else None


async def launch_options(
    session: AsyncSession, settings: Settings
) -> AnalysisLaunchOptions:
    """The registered plugin's harnesses, or the reason no launch can run here."""
    plugin = await session.get(AnalysisPlugin, PLUGIN_NAME)
    if plugin is None:
        return AnalysisLaunchOptions((), None, "no analysis plugin is registered")
    if api_url(settings) is None:
        return AnalysisLaunchOptions(
            tuple(plugin.agents), plugin.version, "GE_WEB_ORIGIN is not set"
        )
    return AnalysisLaunchOptions(tuple(plugin.agents), plugin.version, None)


async def launch_analysis(
    session: AsyncSession,
    storage: ObjectStorage,
    settings: Settings,
    spec: AnalysisTargetSpec,
    principal: Principal,
    *,
    agent: str,
    model: str,
    credential_id: UUID | None,
    environment: str,
    catalogs: ModelCatalogService | None,
    model_catalogs: Sequence[CredentialModelCatalog] = (),
) -> Analysis:
    """Queue one analysis of *spec* on *agent* and *model*, reading earlier
    suggestions from the target's newest ready analysis."""
    options = await launch_options(session, settings)
    if options.refusal is not None:
        raise AnalysisLaunchRefused(options.refusal, code="not_configured")
    if agent not in options.agents:
        raise AnalysisLaunchRefused(
            f"the analysis plugin runs on {', '.join(options.agents)}",
            code="unsupported_route",
        )
    if spec.kind is AnalysisTarget.ROUND and not (
        principal.is_admin or principal.role is Role.CONTRIBUTOR
    ):
        # The report lands on the round's leaderboard, as a contributor's upload does.
        raise AnalysisLaunchRefused(
            "analyzing a round requires the contributor role", code="forbidden"
        )
    try:
        target = await resolve_target(session, spec, principal, finished_only=True)
    except AnalysisRefused as exc:
        raise AnalysisLaunchRefused(str(exc), code="target_unfinished") from exc
    try:
        resolved = await resolve_agent_credential(
            session, agent=agent, credential_id=credential_id, user_id=principal.user_id
        )
    except TrialAnalysisRefused as exc:
        raise AnalysisLaunchRefused(str(exc), code=exc.code or "no_credential") from exc
    credential = await read_credential(
        session, credential_id=resolved, user_id=principal.user_id
    )
    try:
        # The catalog check an ordinary job's model passes, before a machine starts.
        await validate_models_for_selected_credential(
            session,
            models=[model],
            selected={CredentialRole.AGENT: credential},
            catalogs=model_catalogs,
            service=catalogs,
            agents=[agent],
        )
    except JobSubmissionRefused as exc:
        raise AnalysisLaunchRefused(str(exc), code="model_unknown") from exc
    active = await _active_launch(session, spec, principal)
    if active is not None:
        return active
    plugin = await session.get(AnalysisPlugin, PLUGIN_NAME)
    assert plugin is not None
    overlay = await session.get(SkillOverlay, plugin.skill_overlay_id)
    assert overlay is not None
    previous = await _previous(session, spec, principal)
    analysis_id = uuid4()
    task_digest = await _store_task(
        storage, spec, analysis_id=analysis_id, previous=previous
    )
    try:
        # The lane's own admission, as an ordinary job's: a Batch VM needs its images.
        environment, sandbox = await resolve_sandbox(
            SandboxSelection(provider=environment),
            settings=settings,
            storage=storage,
            task=_ScaffoldSubject(archive_digest=task_digest),
            session=session,
        )
    except JobSubmissionRefused as exc:
        raise AnalysisLaunchRefused(str(exc), code="not_configured") from exc
    job = JobSubmission(
        job_id=uuid4(),
        credentials=[JobCredential(role=CredentialRole.AGENT, credential_id=resolved)],
        kind=GE_ANALYZE_KIND,
        submitted_by=principal.user_id,
        status=RunStatus.PENDING,
        environment=environment,
        **sandbox_columns(sandbox),
        harbor_job_config={
            "n_attempts": 1,
            "agents": [
                {
                    "name": agent,
                    "model_name": model,
                    "skills": [skill_reference(overlay.manifest_digest, plugin.folder)],
                }
            ],
            "tasks": [{"path": task_reference(task_digest)}],
        },
        estimated_usd=None,
        max_attempts=1,
    )
    session.add(job)
    await session.flush()
    row = target_row(
        spec, target, principal, producer=f"{PLUGIN_NAME}@{plugin.version}", model=model
    )
    row.analysis_id = analysis_id
    row.status = AnalysisStatus.QUEUED
    row.job_id = job.job_id
    row.agent = agent
    await add_analysis(session, row, spec)
    return row


async def _active_launch(
    session: AsyncSession, spec: AnalysisTargetSpec, principal: Principal
) -> Analysis | None:
    """The caller's launch of exactly *spec* whose job has not ended, locked so two
    clicks cannot both start one; a second click returns it."""
    named = spec.round_id or spec.group_id or ",".join(sorted(map(str, spec.job_ids)))
    key = f"{spec.kind}:{named}"
    # Review (CI, PR 817), shown untestable here: test sessions share one connection,
    # where this lock re-enters; it is the credentials.py lock pattern, and
    # test_a_second_click_returns_the_running_launch covers the lookup it guards.
    await session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtextextended(:scope, 0))"),
        {"scope": f"ge-analyze:{principal.user_id}:{key}"},
    )
    candidates = await session.scalars(
        sa.select(Analysis)
        .join(JobSubmission, JobSubmission.job_id == Analysis.job_id)
        .where(
            Analysis.submitted_by == principal.user_id,
            # A report published early does not free the target while its job runs.
            Analysis.target_kind == spec.kind,
            Analysis.round_id.is_not_distinct_from(spec.round_id),
            Analysis.group_id.is_not_distinct_from(spec.group_id),
            JobSubmission.status.in_((RunStatus.PENDING, RunStatus.RUNNING)),
        )
        .order_by(Analysis.created_at.desc())
    )
    for row in candidates:
        if set(await named_jobs(session, row.analysis_id)) == set(spec.job_ids):
            return row
    return None


#: Ready analyses read when looking for one naming exactly a jobs target's set.
PREVIOUS_SCAN = 50


async def _previous(
    session: AsyncSession, spec: AnalysisTargetSpec, principal: Principal
) -> Analysis | None:
    """The target's newest ready analysis; for jobs, only one naming exactly these
    jobs, since a list by job also returns analyses that read other runs."""
    limit = PREVIOUS_SCAN if spec.kind is AnalysisTarget.JOBS else 1
    ready = await list_analyses(session, spec, principal, limit=limit, ready_only=True)
    for row, _ in ready:
        if spec.kind is not AnalysisTarget.JOBS:
            return row
        if set(await named_jobs(session, row.analysis_id)) == set(spec.job_ids):
            return row
    return None


def instruction(spec: AnalysisTargetSpec, *, previous: Analysis | None) -> str:
    """The agent's task: run the analyze-runs skill on *spec* and publish its report."""
    if spec.kind is AnalysisTarget.ROUND:
        fetch, what = f"--round {spec.round_id}", f"completed round {spec.round_id}"
    elif spec.kind is AnalysisTarget.RUN_GROUP:
        fetch, what = f"--group {spec.group_id}", f"run group {spec.group_id}"
    else:
        fetch = " ".join(f"--job {job_id}" for job_id in spec.job_ids)
        what = f"{len(spec.job_ids)} chosen job(s)"
    earlier = (
        f"2. Read last time's suggestions: `python3 $S/ra_previous.py --analysis "
        f"{previous.analysis_id} --out {WORK_DIR}`, so each one gets a verdict.\n"
        if previous is not None
        else "2. There is no earlier analysis of this target; skip this step.\n"
    )
    return (
        f"# Analyze {what}\n\n"
        "Use the `analyze-runs` skill. In this job the skill folder is the plugin "
        "root, so `S` is that folder's `scripts/` directory.\n"
        f"`{URL_ENV}`, `{KEY_ENV}` and `{LAUNCH_ENV}` are already set; never print "
        "the key or write it to a file.\n\n"
        f"1. Fetch: `python3 $S/ra_fetch.py {fetch} --out {WORK_DIR}`.\n"
        + earlier
        + "3. Follow the skill's steps through `ra_report.py finish`.\n"
        f"4. Publish: `python3 $S/ra_publish.py --out {WORK_DIR}`. It fills this "
        "analysis on the platform.\n"
        f"5. Last: `cp {WORK_DIR}/published.json /app/output.txt`.\n"
    )


@dataclass(frozen=True)
class _ScaffoldSubject:
    """The generated task as the sandbox admission reads it: stored, never published."""

    archive_digest: str
    org: str = "ge-analyze"
    task_id: UUID | None = None
    state: ReviewState = ReviewState.DRAFT


async def _store_task(
    storage: ObjectStorage,
    spec: AnalysisTargetSpec,
    *,
    analysis_id: UUID,
    previous: Analysis | None,
) -> str:
    """Store the generated task in CAS: the standard scaffold, whose verifier passes
    once `/app/output.txt` exists, with this analysis's instruction."""
    scaffold = build_task_scaffold(
        org="ge-analyze", name=f"analysis-{analysis_id}", description="In-app analysis"
    )
    files: list[ScaffoldFile] = []
    for file in scaffold.files:
        if file.path == "instruction.md":
            text = file.data + instruction(spec, previous=previous).encode()
            files.append(ScaffoldFile(file.path, text, file.mode))
        elif file.path == "task.toml":
            files.append(
                ScaffoldFile(file.path, _analysis_timeout(file.data), file.mode)
            )
        else:
            files.append(file)
    stored, _ = await store_task_scaffold(
        storage, replace(scaffold, files=tuple(files))
    )
    return stored.digest


def analysis_lane(runner: RunnerSettings) -> tuple[str, str | None]:
    """The default lane when this deployment allows it, else its first allowed lane
    (the hosted VM allows only gcpbatch), with any refusal of that lane."""
    lane = runner.environment.value
    if runner.lane_refusal(lane) is not None and runner.allowed_lanes:
        lane = sorted(runner.allowed_lanes)[0]
    return lane, runner.lane_refusal(lane)


def _analysis_timeout(task_toml: bytes) -> bytes:
    """The scaffold's task.toml with the agent given an analysis run's time."""
    doc = tomlkit.parse(task_toml.decode())
    doc["agent"]["timeout_sec"] = ANALYSIS_AGENT_TIMEOUT_SEC  # type: ignore[index]
    return tomlkit.dumps(doc).encode()


async def launch_secrets(
    session: AsyncSession, job: JobSubmission, settings: Settings
) -> dict[str, str]:
    """The agent-only environment of one ge_analyze launch: a fresh key of the
    submitter's own (a retry revokes the last one), the API URL and the analysis id."""
    row = await session.scalar(
        sa.select(Analysis).where(Analysis.job_id == job.job_id).with_for_update()
    )
    url = api_url(settings)
    if row is None or url is None or job.submitted_by is None:
        raise AnalysisLaunchRefused(
            "the analysis or GE_WEB_ORIGIN is missing", code="not_configured"
        )
    if row.key_prefix is not None:
        await revoke_job_key(session, row.key_prefix)
    key_row, key = await issue_job_key(
        session,
        job.submitted_by,
        key_prefix=settings.identity.api_key_prefix,
        label=f"ge-analyze {row.analysis_id}",
        expires_at=datetime.now(UTC) + KEY_LIFETIME,
    )
    row.key_prefix = key_row.prefix
    await session.flush()
    return {KEY_ENV: key, URL_ENV: url, LAUNCH_ENV: str(row.analysis_id)}


async def record_launch_end(
    session: AsyncSession, job_id: UUID, *, run_error: str | None
) -> None:
    """Revoke the job's key; an analysis its job never filled is `failed`."""
    row = await session.scalar(
        sa.select(Analysis).where(Analysis.job_id == job_id).with_for_update()
    )
    if row is None:
        return
    if row.key_prefix is not None:
        await revoke_job_key(session, row.key_prefix)
        row.key_prefix = None
    if row.status == AnalysisStatus.QUEUED:
        row.status = AnalysisStatus.FAILED
        row.error = run_error or "the analysis job ended without publishing a report"
    await session.flush()


async def register_analysis_plugin(
    session: AsyncSession,
    *,
    overlay_id: UUID,
    folder: str,
    version: str,
    agents: list[str],
    name: str = PLUGIN_NAME,
) -> AnalysisPlugin:
    """Point the analysis plugin row at an uploaded skill overlay's folder; adding a
    harness after its live run passes is this call with one more agent."""
    overlay = await session.get(SkillOverlay, overlay_id)
    if overlay is None or folder not in overlay.folders:
        raise AnalysisLaunchRefused(
            f"skill overlay {overlay_id} has no folder {folder!r}",
            code="not_configured",
        )
    if not agents:
        raise AnalysisLaunchRefused("name at least one harness", code="not_configured")
    # Every launch writes `<name>@<version>` to the 200-character `producer` column.
    if not version or len(f"{name}@{version}") > PRODUCER_MAX:
        raise AnalysisLaunchRefused(
            f"plugin version must be 1 to {PRODUCER_MAX - len(name) - 1} characters",
            code="not_configured",
        )
    row = await session.get(AnalysisPlugin, name, with_for_update=True)
    if row is None:
        row = AnalysisPlugin(name=name)
        session.add(row)
    row.skill_overlay_id = overlay_id
    row.folder = folder
    row.version = version
    row.agents = sorted(set(agents))
    row.updated_at = datetime.now(UTC)
    await session.flush()
    return row

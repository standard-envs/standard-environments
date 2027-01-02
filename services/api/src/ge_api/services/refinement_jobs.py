"""Admitting the refinement service's jobs, and the GitHub token each may ask for
until its access ends (ADR-0092)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

import anyio
import sqlalchemy as sa
from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    model_validator,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.base import uuid_array
from ge_api.db.tables import (
    ComputeUsageAttempt,
    PluginRunGatewayRoute,
    RefinementJob,
    RefinementJobRole,
    RefinementRound,
    RepoSource,
    TraceFolder,
    TraceRun,
    UserCredential,
    UserPluginCredential,
)
from ge_api.services.credentials import credential_health
from ge_api.services.data_removals import has_blocking_lane_removal
from ge_api.services.gateway_cleanup import end_refinement_routes
from ge_api.services.identity import DatabasePrincipalRepository
from ge_api.services.launch_admission import admit_launch
from ge_api.services.launch_records import Launch, record_launch
from ge_api.services.live_changes import notify_refinement
from ge_api.services.plugin_runs import (
    BALANCE_EXHAUSTED,
    launch_options,
    parties_active,
)
from ge_api.services.refinement_collected import end_collected
from ge_api.services.refinement_credentials import (
    EVAL_PLUGIN,
    REFINEMENT_PLUGIN,
    choose_credentials,
    plugin_of,
)
from ge_api.services.refinement_roles import (
    RefinementRefused,
    RoleName,
    RolePick,
    Text,
    admit_roles,
    role_refused,
)
from ge_api.services.refinement_runs import JobRun, StoredRun, stored_run
from ge_api.services.repo_sources import (
    SourceUnavailable,
    authorize_source_access,
    authorize_source_write,
)
from ge_api.services.workflow_repositories import (
    GithubRepositoryId,
    RepositoryFolder,
    TargetLane,
    repository_target,
    target_lane,
)
from ge_api.settings import ApiSettings
from ge_core.adapters.factory import Services
from ge_core.adapters.litellm_proxy import VIRTUAL_KEY_DAYS
from ge_core.adapters.model_catalogs import ModelCatalogService
from ge_core.config import RunnerEnvironment
from ge_core.gcp_batch.client import BatchMachine
from ge_core.gcp_batch.objects import LendingObjectStore
from ge_core.github_app import (
    GithubApp,
    GithubFileMissing,
    GithubInstallationGone,
    GithubPermissionsNotApproved,
    GithubRepositoryUnavailable,
    OneCallApp,
    Repository,
)
from ge_core.models.credential import RUNNABLE_HEALTH
from ge_core.models.service_providers import SERVICE_PROVIDERS
from ge_core.ports.meter import SpendRefused

logger = logging.getLogger(__name__)


class RefinementJobMissing(LookupError):
    """No admitted job has this id and key; the two cases read the same."""


#: A job's access ends this long after its admission, if finish was never called: the
#: life every job's gateway key already has.
JOB_ACCESS = timedelta(days=VIRTUAL_KEY_DAYS)

#: What a token is minted for: to read, to write, or to read and list pull requests.
TokenAccess = Literal["read", "write", "pulls"]

#: What the owner deleted while a job was being admitted, by the foreign key it broke.
_GONE = {
    "fk_refinement_rounds_source_id": (
        "disconnected",
        "the repository is no longer connected",
    ),
    "fk_refinement_rounds_workflow_id": (
        "workflow_missing",
        "this account has no such workflow",
    ),
    "fk_refinement_rounds_user_id": ("user_inactive", "this account is not active"),
    "fk_refinement_jobs_trace_run_id": (
        "run_missing",
        "this workflow has no such run",
    ),
}

#: A Google Cloud id, part of the Batch job's full name, as Google takes it (jobId in
#: docs.cloud.google.com/batch/docs/reference/rest/v1/projects.locations.jobs/create).
CloudId = Annotated[str, Field(pattern=r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")]


def _not_the_apps_own(batch_job: str) -> str:
    """Refuse the names the app's own launchers give. Anyone can work out that of a
    trial's next phase before its usage line is written, and this job would end it."""
    if batch_job.startswith("ge-"):
        raise ValueError("names that start with ge- are the app's own jobs")
    return batch_job


class NamedRun(BaseModel):
    """One run of a workflow, by the two names its files are kept under."""

    model_config = ConfigDict(extra="forbid")

    lane: Text
    folder: Text


class EvalRunSelector(BaseModel):
    """One ended run selected for a team eval, by exact UUID, lane and folder."""

    model_config = ConfigDict(extra="forbid")

    run_id: UUID
    lane: Text
    folder: Text


class EvalInputsAsk(BaseModel):
    """Distinct ended runs whose verified metadata an eval job asks for."""

    model_config = ConfigDict(extra="forbid")

    runs: Annotated[list[EvalRunSelector], Field(min_length=1)]

    @model_validator(mode="after")
    def distinct_runs(self) -> EvalInputsAsk:
        """Refuse repeated run UUIDs or repeated lane-and-folder selectors."""
        ids = {run.run_id for run in self.runs}
        names = {(run.lane, run.folder) for run in self.runs}
        if len(ids) != len(self.runs) or len(names) != len(self.runs):
            raise ValueError("runs must be distinct")
        return self


class EvalRunInput(BaseModel):
    """Verified identity, UTC run times, and optional historical refs for one run."""

    run_id: UUID
    lane: str
    folder: str
    started_at: datetime
    ended_at: datetime
    work_repository_id: int | None = None
    work_repo: str | None = None
    initial_checkout: str | None = None
    captured_at: datetime | None = None
    board_snapshot_ref: UUID | None = None
    sanitized_state_pack_id: str | None = None
    sanitized_state_pack_revision: str | None = None


class EvalInputs(BaseModel):
    """Verified run metadata scoped to an admitted eval job's owner and workflow."""

    owner_id: str
    workflow_id: UUID
    runs: list[EvalRunInput]


_STATE_PACK_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,95}$")
_REVISION_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")


class RunEvalInputsWrite(BaseModel):
    """Owner request binding or clearing a sanitized State Pack on one ended run."""

    model_config = ConfigDict(extra="forbid")

    state_pack_id: (
        Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]*$", max_length=96)] | None
    )
    board_snapshot_ref: UUID | None = None


@dataclass(frozen=True)
class StatePackBinding:
    """Verified metadata extracted from one owner's sanitized State Pack manifest."""

    state_pack_id: str
    state_pack_revision: str
    work_repo: str
    initial_checkout: str
    captured_at: datetime


class RepositoryExpectation(BaseModel):
    """The repository and folder a hosted custom request already checked."""

    model_config = ConfigDict(extra="forbid")

    repository_id: GithubRepositoryId
    folder: RepositoryFolder


def _check_expected(
    expected: RepositoryExpectation | None, repository_id: int, folder: str
) -> None:
    """Refuse a selected target that differs from the caller's expectation."""
    if expected is not None and (expected.repository_id, expected.folder) != (
        repository_id,
        folder,
    ):
        raise RefinementRefused(
            "repository_changed",
            "the repository or folder changed since this request was made",
        )


class JobAdmission(BaseModel):
    """The job the service asks the app to admit on its authorized target."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    #: The round or eval the job belongs to; its jobs share one commit.
    round_id: UUID
    user_id: Text
    workflow_id: UUID
    #: The lane whose settings the round runs with; empty for one without a lane.
    lane: TargetLane
    #: The target already checked by a custom start, when provided by the service.
    expected_repository: RepositoryExpectation | None = None
    machine_type: Text
    #: The Google Batch job the service will create, by its own id and region.
    batch_job: Annotated[CloudId, AfterValidator(_not_the_apps_own)]
    region: CloudId
    #: What the machine costs besides its type: its disk and a public address.
    disk_gib: Annotated[int, Field(gt=0)]
    external_ip: bool
    #: Whether the job may push to the repository; one that only reads never may.
    may_write: bool
    #: The SHA-256 of a key the service hands to this job alone.
    key_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    #: Every role that may ask for model access, with the CLI and model it runs.
    roles: dict[RoleName, RolePick]
    #: The ended run whose steps the job reads; left out for a job that reads none.
    run: NamedRun | None = None
    #: Presence asserts initial planning. These references grant no Linear access.
    linear_targets: list[Text] | MISSING = Field(default=MISSING, repr=False)  # type: ignore[valid-type]

    @property
    def initial_plan(self) -> bool:
        """Whether this request has the shape of a lane, custom or master plan."""
        if self.may_write or self.roles.keys() != {"planner"}:
            return False
        if self.run is None:
            return self.lane == ""
        return self.run.lane == self.lane

    @model_validator(mode="after")
    def planning_references(self) -> JobAdmission:
        """Keep legacy requests unchanged, including plans that omitted the field."""
        if self.linear_targets is not MISSING and not self.initial_plan:
            raise ValueError("only an initial plan can supply Linear references")
        return self


class AdmittedJob(BaseModel):
    """The repository, folder and commit an admitted job works on."""

    job_id: UUID
    repository_id: int
    repository: str
    folder: str
    commit: str


class RepositoryToken(BaseModel):
    """A GitHub token for one repository, which GitHub ends after an hour."""

    token: str = Field(repr=False)
    repository: str
    default_branch: str


class WorkflowRepositoryToken(RepositoryToken):
    """The read token and GitHub's numeric identity for its selected repository."""

    repository_id: int


class Changes(BaseModel):
    """What changed, in ids only. A field this version does not know is ignored: a job
    keeps the version it started with for hours, and either side may be the newer."""

    #: No maximum on purpose: a setting of the workflow changes every round's page, and
    #: the web relay's body limit bounds the list already.
    rounds: list[Annotated[str, Field(pattern=r"^[a-z0-9-]+$")]] = []
    #: Whether one of the person's evals changed; which one is not said.
    evals: bool = False


class ServiceChanges(Changes):
    """What the service changed, and whose it is."""

    user_id: Text
    workflow_id: UUID | None = None

    @model_validator(mode="after")
    def rounds_have_their_workflow(self) -> ServiceChanges:
        """Refuse rounds with no workflow: a 204 would say they were told."""
        if self.rounds and self.workflow_id is None:
            raise ValueError("rounds are named with their workflow")
        return self


@dataclass(frozen=True)
class KnownJob:
    """An admitted job with the round it belongs to."""

    job: RefinementJob
    round: RefinementRound


@dataclass(frozen=True)
class _Admission:
    """What the app has stored that lets a new job start."""

    organization_id: UUID | None
    #: The round the job joins, or None when it is the round's first.
    started: RefinementRound | None
    #: The repository's connection, which GitHub is asked about.
    connection: _MadeFor
    folder: str
    #: The credential each role runs on, by the role's name.
    credentials: dict[str, UUID]
    #: The run the job is to read, if any.
    run_id: UUID | None


@dataclass(frozen=True)
class _MadeFor:
    """Everything in the app's own rows a token or a round is made from (the table in
    ADR-0092), as plain values: a second look reads *source*, the row itself, again."""

    owner_id: str
    source_id: UUID
    installation_id: int
    github_repo_id: int
    github_user_id: int
    source: RepoSource = field(compare=False)


def _made_for(owner_id: str, source: RepoSource) -> _MadeFor:
    """What a token or a round of *owner_id* over the connection *source* rests on."""
    return _MadeFor(
        owner_id=owner_id,
        source_id=source.source_id,
        installation_id=source.installation_id,
        github_repo_id=source.github_repo_id,
        github_user_id=source.github_user_id,
        source=source,
    )


def _check_unchanged(first: _MadeFor, second: _MadeFor) -> None:
    """Refuse what GitHub answered about anything but the connection stored now."""
    if first != second:
        raise RefinementRefused(
            "disconnected",
            "the repository's connection changed while GitHub answered; ask again",
        )


def _check_admission(first: _Admission, second: _Admission) -> None:
    """Refuse a job when GitHub was asked about another repository than the one it would
    get. A round that another job stored meanwhile keeps its own folder and commit."""
    _check_unchanged(first.connection, second.connection)
    if second.started is None and first.folder != second.folder:
        raise RefinementRefused(
            "disconnected",
            "the workflow's folder changed while GitHub answered; ask again",
        )
    for role, credential_id in second.credentials.items():
        # The role was priced for the credential the first look chose.
        if first.credentials[role] != credential_id:
            raise role_refused("credential_unusable", role)


async def _look_ask_look[Seen, Answer](
    session: AsyncSession,
    github: GithubApp,
    asked_for: str,
    look: Callable[[], Awaitable[Seen]],
    ask: Callable[[GithubApp, Seen], Awaitable[tuple[str | None, Answer]]],
    fit: Callable[[Seen, Seen], None],
) -> tuple[Seen, Answer]:
    """What *look* finds once GitHub answered *ask*, and that answer; *fit* refuses what
    must not differ from the look before. Every token but the one handed out ends."""
    first = await look()
    # No connection is held while GitHub answers, and the second look reads anew. What a
    # caller wrote before this and did not commit is lost.
    await session.close()
    app = OneCallApp(github, asked_for)
    try:
        token, answer = await ask(app, first)
        # Before the look that decides, so that no call to GitHub follows it.
        await app.end(but=token)
        second = await look()
        fit(first, second)
        if token is not None:
            app.keep(token)
        return second, answer
    finally:
        # Also when the server cancels the call, which would cancel this too.
        with anyio.CancelScope(shield=True):
            await app.end()


async def admit_job(
    session: AsyncSession,
    github: GithubApp,
    services: Services,
    api: ApiSettings,
    catalogs: ModelCatalogService,
    asked: JobAdmission,
) -> AdmittedJob:
    """Record *asked* and return what it works on, or raise why it may not start; the
    same ask again gets the same answer."""
    known = await _known_job(session, asked.job_id)
    if known is not None:
        return await _repeated(session, known, asked)

    async def ask(
        app: GithubApp, seen: _Admission
    ) -> tuple[None, tuple[dict[str, Any] | None, Any]]:
        """Every new job asks GitHub, or a machine could start that can get no token; a
        round's first job also asks what it works on. The roles' models come first."""
        roles = await admit_roles(
            session,
            services,
            api,
            catalogs,
            asked.job_id,
            asked.roles,
            seen.credentials,
        )
        # The roles were read from the database again; GitHub is asked without it.
        await session.close()
        token, repository = await _reading(seen.connection.source, app)
        if seen.started is not None:
            return None, (None, roles)
        new_round = await _new_round(app, asked, seen, token, repository)
        return None, (new_round, roles)

    seen, (new_round, roles) = await _look_ask_look(
        session,
        github,
        f"job {asked.job_id}",
        lambda: _admission(session, asked),
        ask,
        _check_admission,
    )
    if new_round is not None and seen.started is None:
        if asked.initial_plan:
            new_round["linear_job_id"] = asked.job_id
            if asked.linear_targets is not MISSING:
                new_round["linear_targets"] = asked.linear_targets
                linear = await _linear_choice(session, asked.user_id)
                if linear is not None:
                    new_round["linear_credential_id"] = linear.credential_id
                    new_round["linear_secret_ref"] = linear.secret_ref
        await _start_round(session, new_round)
    with _naming_what_is_gone():
        stored = await _start_job(session, asked, seen)
    if stored:
        session.add_all(roles)
        await session.flush()
    # Read back, since another request may have stored the round or the job first.
    known = await _known_job(session, asked.job_id)
    if known is None:
        raise RefinementRefused(
            "job_taken", "another job was admitted with this Batch job"
        )
    return await _repeated(session, known, asked)


async def _admission(session: AsyncSession, asked: JobAdmission) -> _Admission:
    """What *asked* rests on as stored now, or raise why the job may not start."""
    owner = await DatabasePrincipalRepository.read_principal(session, asked.user_id)
    if owner is None:
        raise RefinementRefused("user_inactive", "this account is not active")
    await _check_owned(session, asked.workflow_id, asked.user_id)
    lanes = {lane for lane in (asked.lane, asked.run.lane if asked.run else "") if lane}
    if await has_blocking_lane_removal(
        session, asked.workflow_id, lanes, workflow_wide=not lanes
    ):
        raise RefinementRefused("lane_deleting", "this lane is being deleted")
    # A job with no agent only carries out what its owner decided on finished work.
    # Review note: a deployment without the manifest answers 500, so the service asks
    # again. A refusal would blame the owner's switch for it.
    plugin = plugin_of(asked.roles, asked.may_write) if asked.roles else None
    if plugin and (await launch_options(session, owner, plugin)).refusal is not None:
        why = f"the plugin {plugin} is not switched on for this account"
        raise RefinementRefused("plugin_off", why)
    started = await session.get(RefinementRound, asked.round_id)
    if started is not None:
        _check_round(started, asked)
    run_id = await _ended_run(session, asked)
    try:
        organization_id = await admit_launch(session, user_id=asked.user_id)
    except SpendRefused as exc:
        raise RefinementRefused(BALANCE_EXHAUSTED, str(exc)) from exc
    if started is None:
        source, folder = await linked_repository(session, asked.workflow_id, asked.lane)
        repository_id = source.github_repo_id
    else:
        source, folder = await _kept(session, started)
        repository_id = started.github_repo_id
    _check_expected(asked.expected_repository, repository_id, folder)
    connection = _made_for(asked.user_id, source)
    credentials = await choose_credentials(
        session,
        asked.user_id,
        asked.roles,
        workflow_id=asked.workflow_id,
        lane=asked.lane,
        round_id=asked.round_id,
        may_write=asked.may_write,
    )
    return _Admission(organization_id, started, connection, folder, credentials, run_id)


async def _ended_run(session: AsyncSession, asked: JobAdmission) -> UUID | None:
    """The run *asked* names, refused before a machine starts when it is not there or
    still going; None for a job that reads no run."""
    if asked.run is None:
        return None
    run = await named_run(session, asked.workflow_id, asked.run)
    if run is None:
        raise RefinementRefused("run_missing", "this workflow has no such run")
    if run.ended_at is None:
        raise RefinementRefused("run_not_ended", "this run has not ended yet")
    return run.run_id


async def named_run(
    session: AsyncSession, workflow_id: UUID, named: NamedRun
) -> TraceRun | None:
    """The one run of this workflow's own agents kept under these names. A run collected
    of somebody's job is not one, wherever it lies (ADR-0099)."""
    found: TraceRun | None = await session.scalar(
        sa.select(TraceRun).where(
            TraceRun.workflow_id == workflow_id,
            TraceRun.source_workflow_id.is_(None),
            TraceRun.lane == named.lane,
            TraceRun.folder == named.folder,
        )
    )
    return found


async def run_names(
    session: AsyncSession, workflow_id: UUID, folders: list[str]
) -> dict[tuple[str, str], str]:
    """The app's name of each run kept in *folders*, by lane and folder, in one read."""
    found = await session.execute(
        sa.select(TraceRun.lane, TraceRun.folder, TraceRun.name).where(
            TraceRun.workflow_id == workflow_id, TraceRun.folder.in_(folders)
        )
    )
    return {(lane, folder): name for lane, folder, name in found.all()}


async def _check_owned(session: AsyncSession, workflow_id: UUID, user_id: str) -> None:
    """Refuse a workflow that is not this account's own, and keep it so until the
    caller commits: workflow and lane deletions wait, or are seen here."""
    # FOR SHARE conflicts with delete_workflow_lane's FOR NO KEY UPDATE while allowing
    # concurrent admissions and end_run's FK FOR KEY SHARE.
    owned = await session.scalar(
        sa.select(TraceFolder.folder_id)
        .where(TraceFolder.folder_id == workflow_id, TraceFolder.owner_id == user_id)
        .with_for_update(read=True)
    )
    if owned is None:
        raise RefinementRefused("workflow_missing", "this account has no such workflow")


async def _new_round(
    github: GithubApp,
    asked: JobAdmission,
    seen: _Admission,
    token: str,
    repository: Repository,
) -> dict[str, Any]:
    """Start the round on the selected repository's newest default-branch commit."""
    name, folder = repository.full_name, seen.folder
    try:
        commit = await github.head_commit(token, name, repository.default_branch)
        found = not folder or await _holds(github, token, name, commit, folder)
    except GithubFileMissing as exc:
        raise RefinementRefused(
            "no_commit", f"{name} has no commit to work from"
        ) from exc
    if not found:
        raise RefinementRefused(
            "folder_missing", f"{name} has no folder {folder} at {commit[:12]}"
        )
    return {
        "round_id": asked.round_id,
        "workflow_id": asked.workflow_id,
        "user_id": asked.user_id,
        "lane": asked.lane,
        "source_id": seen.connection.source_id,
        "github_repo_id": seen.connection.github_repo_id,
        "full_name": name,
        "folder": folder,
        "commit_sha": commit,
    }


async def _linear_choice(session: AsyncSession, owner: str) -> UserCredential | None:
    """Read the owner's usable Linear selection and its vault version together."""
    service = SERVICE_PROVIDERS["linear"]
    pick = UserPluginCredential
    key = await session.scalar(
        sa.select(UserCredential)
        .join(pick, pick.credential_id == UserCredential.credential_id)
        .where(
            pick.user_id == owner,
            pick.plugin == REFINEMENT_PLUGIN,
            pick.slot == service.id,
            UserCredential.user_id == pick.user_id,
            UserCredential.provider == service.credential_provider,
            UserCredential.kind.in_(service.credential_kinds),
        )
    )
    if key is not None and credential_health(key) in RUNNABLE_HEALTH:
        return key
    return None


async def live_refinement_job(
    session: AsyncSession, job_id: UUID, key: str | None
) -> tuple[RefinementRound, str]:
    """The round and phase of a running planner or builder, while its owner may use
    Workflow refinement. The workflow stays locked until the caller ends *session*."""
    if not key:
        raise RefinementJobMissing(job_id)
    known, source = await connected_job(session, job_id, key)
    job, started = known.job, known.round
    if started.workflow_id is None:
        raise _workflow_deleted()
    await _check_owned(session, started.workflow_id, started.user_id)
    owner = await DatabasePrincipalRepository.read_principal(session, started.user_id)
    roles = await _job_roles(session, job_id)
    phase = "builder" if job.may_write else "planner"
    if (
        owner is None
        or roles.keys() != {phase}
        or plugin_of(roles, job.may_write) != REFINEMENT_PLUGIN
        or (await launch_options(session, owner, REFINEMENT_PLUGIN)).refusal is not None
    ):
        raise RefinementRefused("no-access", "this job cannot use Workflow refinement")
    linked, folder = await linked_repository(session, started.workflow_id, started.lane)
    if (linked.source_id, linked.github_repo_id, folder) != (
        source.source_id,
        started.github_repo_id,
        started.folder,
    ):
        raise RefinementRefused("repository_changed", "the repository link changed")
    return started, phase


async def linear_job(
    session: AsyncSession, job_id: UUID, key: str | None
) -> tuple[RefinementRound, str, str]:
    """Recheck the live job, its phase, workflow link and original Linear key."""
    started, phase = await live_refinement_job(session, job_id, key)
    selected = await _linear_choice(session, started.user_id)
    if (
        started.linear_job_id is None
        or selected is None
        or selected.credential_id != started.linear_credential_id
        or selected.secret_ref != started.linear_secret_ref
    ):
        raise RefinementRefused(
            "no-access", "this round has no usable Linear selection"
        )
    return started, phase, selected.secret_ref


async def _start_round(session: AsyncSession, new_round: dict[str, Any]) -> None:
    """Store the round; of two jobs starting it at once, the first one's stays."""
    with _naming_what_is_gone():
        await session.execute(
            insert(RefinementRound)
            .values(**new_round)
            .on_conflict_do_nothing(index_elements=["round_id"])
        )


@contextmanager
def _naming_what_is_gone() -> Iterator[None]:
    """Refuse a write by what the owner deleted a moment before."""
    try:
        yield
    except IntegrityError as exc:
        for key, (code, message) in _GONE.items():
            if key in str(exc.orig):
                raise RefinementRefused(code, message) from exc
        raise


async def _start_job(
    session: AsyncSession, asked: JobAdmission, seen: _Admission
) -> bool:
    """Store the job; False when its id or its Batch job is stored already. A Batch job
    that is on another launch's usage line is refused: its end would close that line."""
    # No target: of two equal asks at once, one may meet the other on either of the two.
    stored = await session.scalar(
        insert(RefinementJob)
        .values(
            job_id=asked.job_id,
            round_id=asked.round_id,
            organization_id=seen.organization_id,
            machine_type=asked.machine_type,
            batch_job=asked.batch_job,
            region=asked.region,
            disk_gib=asked.disk_gib,
            external_ip=asked.external_ip,
            may_write=asked.may_write,
            key_sha256=asked.key_sha256,
            trace_run_id=seen.run_id,
        )
        .on_conflict_do_nothing()
        .returning(RefinementJob.job_id)
    )
    if stored is None:
        return False
    # Only once the job is new: the same ask sent again may meet its own line.
    if await _usage_line(session, asked.batch_job) is not None:
        raise RefinementRefused(
            "job_taken", "this Batch job's machine is on another launch's usage line"
        )
    return True


async def record_machine(
    session: AsyncSession, known: KnownJob, machine: BatchMachine | None
) -> None:
    """Write the job's usage line for the *machine* Google names, at the rates of its
    admission day, unless it has one. What Google doesn't name is as admitted."""
    job, started = known.job, known.round
    if await _usage_line(session, job.batch_job) is not None:
        return
    admitted = BatchMachine(
        machine_type=job.machine_type,
        region=job.region,
        provisioning_model="STANDARD",
        boot_disk_gib=job.disk_gib,
        external_ip=job.external_ip,
    )
    if machine is None:
        logger.warning(
            "Google names no machine for refinement job %s; booked as admitted: %s",
            job.job_id,
            admitted,
        )
        machine = admitted
    elif machine.boot_disk_gib is None:
        machine = replace(machine, boot_disk_gib=job.disk_gib)
    if machine != admitted:
        logger.warning(
            "refinement job %s ran on another machine than admitted: %s, not %s",
            job.job_id,
            machine,
            admitted,
        )
    await record_launch(
        session,
        Launch(
            attempt_key=job.batch_job,
            user_id=started.user_id,
            organization_id=str(job.organization_id) if job.organization_id else None,
            feature="workflow_refinement",
            lane=RunnerEnvironment.GCPBATCH.value,
            subject_kind="refinement_round",
            subject_id=str(started.round_id),
            machine_type=machine.machine_type,
            region=machine.region,
            provisioning_model=machine.provisioning_model,
            boot_disk_gib=machine.boot_disk_gib,
            external_ip=machine.external_ip,
            started_at=job.admitted_at,
        ),
    )


async def _usage_line(session: AsyncSession, batch_job: str) -> UUID | None:
    """The usage line that Batch job is on, if any."""
    return await session.scalar(
        sa.select(ComputeUsageAttempt.attempt_id).where(
            ComputeUsageAttempt.attempt_key == batch_job
        )
    )


async def _holds(
    github: GithubApp, token: str, full_name: str, commit: str, folder: str
) -> bool:
    """Whether *commit* has *folder*; True when GitHub lists the tree only in part, as
    the job's own checkout then finds out."""
    try:
        entries = await github.tree(token, full_name, commit)
    except ValueError:
        return True
    return any(entry.path == folder and entry.kind == "tree" for entry in entries)


def _check_round(started: RefinementRound, asked: JobAdmission) -> None:
    """Refuse a job that names another workflow's, lane's or account's round."""
    if (started.user_id, started.workflow_id, started.lane) != (
        asked.user_id,
        asked.workflow_id,
        asked.lane,
    ):
        raise RefinementRefused(
            "round_taken", "this round belongs to another workflow or lane"
        )


async def _job_roles(session: AsyncSession, job_id: UUID) -> dict[str, RolePick]:
    """The roles, CLIs and models recorded at job admission."""
    return {
        row.role: RolePick(cli=row.cli, model=row.model)
        for row in await session.scalars(
            sa.select(RefinementJobRole).where(RefinementJobRole.job_id == job_id)
        )
    }


async def _repeated(
    session: AsyncSession, known: KnownJob, asked: JobAdmission
) -> AdmittedJob:
    """The answer the job was first given, unless it ended or *asked* differs; a round
    whose workflow was deleted names none to compare."""
    job, started = known.job, known.round
    targets = started.linear_targets if started.linear_job_id == job.job_id else None
    roles = await _job_roles(session, job.job_id)
    if (
        job.round_id,
        job.machine_type,
        job.batch_job,
        job.region,
        job.disk_gib,
        job.external_ip,
        job.may_write,
        job.key_sha256,
        started.user_id,
        started.lane,
        targets,
        roles,
    ) != (
        asked.round_id,
        asked.machine_type,
        asked.batch_job,
        asked.region,
        asked.disk_gib,
        asked.external_ip,
        asked.may_write,
        asked.key_sha256,
        asked.user_id,
        asked.lane,
        None if asked.linear_targets is MISSING else asked.linear_targets,
        asked.roles,
    ) or not await _same_workflow_and_run(session, known, asked):
        raise RefinementRefused("job_taken", "this job was admitted with other details")
    check_running(job)
    _check_expected(asked.expected_repository, started.github_repo_id, started.folder)
    return AdmittedJob(
        job_id=job.job_id,
        repository_id=started.github_repo_id,
        repository=started.full_name,
        folder=started.folder,
        commit=started.commit_sha,
    )


async def _same_workflow_and_run(
    session: AsyncSession, known: KnownJob, asked: JobAdmission
) -> bool:
    """Whether *asked* names what the job was admitted for; a run that went on again is
    the same run, and a deleted workflow leaves none to compare."""
    if known.round.workflow_id is None:
        return True
    if known.round.workflow_id != asked.workflow_id:
        return False
    if asked.run is None:
        return known.job.trace_run_id is None
    run = await named_run(session, asked.workflow_id, asked.run)
    return run is not None and run.run_id == known.job.trace_run_id


def access_ends(job: RefinementJob) -> datetime:
    """When the job's access ends if nobody finishes it."""
    return job.admitted_at + JOB_ACCESS


def check_in_time(job: RefinementJob) -> None:
    """Refuse a job past the end of its access, finished or not."""
    if access_ends(job) <= datetime.now(UTC):
        raise RefinementRefused("job_ended", "this job's time is over")


def check_running(job: RefinementJob) -> None:
    """Refuse a job that has ended, or was never finished and is out of time."""
    if job.ended_at is not None:
        raise RefinementRefused("job_ended", "this job has ended")
    check_in_time(job)


def _check_may_write(known: KnownJob) -> None:
    """Refuse a push token to a job admitted only to read, or once the workflow its
    pull request is for was deleted."""
    if not known.job.may_write:
        raise RefinementRefused("read_only", "this job was admitted only to read")
    if known.round.workflow_id is None:
        raise RefinementRefused("workflow_deleted", "this job's workflow was deleted")


async def _known_job(session: AsyncSession, job_id: UUID) -> KnownJob | None:
    """The admitted job with its round, as stored now."""
    row = (
        await session.execute(
            sa.select(RefinementJob, RefinementRound)
            .join(RefinementRound, RefinementRound.round_id == RefinementJob.round_id)
            .where(RefinementJob.job_id == job_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    return None if row is None else KnownJob(*row)


async def job_for(session: AsyncSession, job_id: UUID, key: str | None) -> KnownJob:
    """The admitted job *job_id*; *key* is the one its machine sent, or None for the
    service, which may speak for every job it asked for."""
    known = await _known_job(session, job_id)
    if known is None or (
        key is not None
        and not hmac.compare_digest(
            hashlib.sha256(key.encode()).hexdigest(), known.job.key_sha256
        )
    ):
        raise RefinementJobMissing(job_id)
    return known


async def check_owner(session: AsyncSession, known: KnownJob) -> None:
    """Refuse a job whose owner's account is closed or suspended."""
    if not await parties_active(session, known.round.user_id):
        raise RefinementRefused("user_inactive", "this account is not active")


async def connected_job(
    session: AsyncSession, job_id: UUID, key: str | None
) -> tuple[KnownJob, RepoSource]:
    """The admitted job *job_id* and its repository, while it runs, its owner's account
    is active and the repository connected."""
    known = await job_for(session, job_id, key)
    check_running(known.job)
    await check_owner(session, known)
    source, _ = await _kept(session, known.round)
    return known, source


async def job_token(
    session: AsyncSession,
    github: GithubApp,
    job_id: UUID,
    key: str | None,
    access: Literal["read", "write"],
    caller_left: Callable[[], bool],
) -> RepositoryToken:
    """A new token for the repository the job was admitted for, while it runs and its
    owner may still read, or for `write` push to, that repository on GitHub."""

    async def look() -> _MadeFor:
        """The job's repository, while the job and its owner may still use it."""
        known, source = await connected_job(session, job_id, key)
        if access == "write":
            _check_may_write(known)
        return _made_for(known.round.user_id, source)

    _, token = await _fresh_token(
        session, github, f"job {job_id}", look, access, caller_left
    )
    return token


async def workflow_read_token(
    session: AsyncSession,
    github: GithubApp,
    workflow_id: UUID,
    caller_left: Callable[[], bool],
    *,
    lane: str = "",
    expected_repository: RepositoryExpectation | None = None,
) -> WorkflowRepositoryToken:
    """A token to read the selected workflow or lane repository and list its pulls."""

    async def look() -> _MadeFor:
        """The linked repository, while the workflow's owner is active."""
        source, folder = await linked_repository(session, workflow_id, lane)
        owner_id = await session.scalar(
            sa.select(TraceFolder.owner_id).where(TraceFolder.folder_id == workflow_id)
        )
        if owner_id is None or not await parties_active(session, owner_id):
            raise RefinementRefused("user_inactive", "this account is not active")
        _check_expected(expected_repository, source.github_repo_id, folder)
        return _made_for(owner_id, source)

    seen, token = await _fresh_token(
        session, github, f"workflow {workflow_id}", look, "pulls", caller_left
    )
    return WorkflowRepositoryToken(
        **token.model_dump(), repository_id=seen.github_repo_id
    )


async def _fresh_token(
    session: AsyncSession,
    github: GithubApp,
    asked_for: str,
    look: Callable[[], Awaitable[_MadeFor]],
    access: TokenAccess,
    caller_left: Callable[[], bool],
) -> tuple[_MadeFor, RepositoryToken]:
    """A new token made from what *look* finds, given out only when it finds the same
    after GitHub answered and the caller is still there to receive it."""

    async def ask(app: GithubApp, seen: _MadeFor) -> tuple[str, RepositoryToken]:
        """GitHub's token, and the answer that carries it."""
        made = await _token(seen.source, app, access)
        return made.token, made

    def fit(first: _MadeFor, second: _MadeFor) -> None:
        """Refuse a token made from other rows, or one that nobody waits for."""
        _check_unchanged(first, second)
        if caller_left():
            raise RefinementRefused("caller_left", "the caller hung up")

    return await _look_ask_look(session, github, asked_for, look, ask, fit)


async def finish_job(session: AsyncSession, job_id: UUID, key: str | None) -> None:
    """End the job: no more tokens, its model keys are revoked, and the run kept of its
    sessions ends. Ending it again changes nothing."""
    await job_for(session, job_id, key)
    await session.execute(
        sa.update(RefinementJob)
        .where(RefinementJob.job_id == job_id, RefinementJob.ended_at.is_(None))
        .values(ended_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )
    # The update above waits for a key being minted, so this one sees its route.
    await end_refinement_routes(session, PluginRunGatewayRoute.run_id == job_id)
    await end_collected(session, job_id)


async def working_job(session: AsyncSession, job_id: UUID, key: str | None) -> KnownJob:
    """The admitted job *job_id*, while it runs, its owner's account is active and its
    workflow is there."""
    known = await job_for(session, job_id, key)
    check_running(known.job)
    await check_owner(session, known)
    # Review, shown invalid: no job has a run and no workflow. Admission finds the run
    # in the workflow it requires, and a workflow's runs are deleted with it.
    if known.round.workflow_id is None:
        raise _workflow_deleted()
    return known


def _workflow_deleted() -> RefinementRefused:
    """The refusal once the job's workflow is gone."""
    return RefinementRefused("workflow_deleted", "this job's workflow was deleted")


def _utc(moment: datetime) -> datetime:
    """Convert a timezone-aware run instant to UTC; refuse a naive timestamp."""
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("run timestamps must be timezone-aware")
    return moment.astimezone(UTC)


def _parse_utc_iso(raw: Any) -> datetime | None:
    """Parse one timezone-aware ISO 8601 timestamp into UTC, or None when invalid."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _recorded_eval_inputs(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Read explicitly recorded, well-typed historical fields from `eval_inputs`."""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    repo_id = raw.get("work_repository_id")
    if isinstance(repo_id, int) and not isinstance(repo_id, bool) and repo_id > 0:
        out["work_repository_id"] = repo_id
    work_repo = raw.get("work_repo")
    if isinstance(work_repo, str) and work_repo.strip():
        out["work_repo"] = work_repo.strip()
    checkout = raw.get("initial_checkout")
    if isinstance(checkout, str) and _COMMIT_SHA_RE.fullmatch(checkout):
        out["initial_checkout"] = checkout
    captured = _parse_utc_iso(raw.get("captured_at"))
    if captured is not None:
        out["captured_at"] = captured
    board_ref = raw.get("board_snapshot_ref")
    if isinstance(board_ref, str):
        with suppress(ValueError):
            out["board_snapshot_ref"] = UUID(board_ref)
    pack_id = raw.get("sanitized_state_pack_id")
    if isinstance(pack_id, str) and _STATE_PACK_ID_RE.fullmatch(pack_id):
        out["sanitized_state_pack_id"] = pack_id
    pack_rev = raw.get("sanitized_state_pack_revision")
    if isinstance(pack_rev, str) and _REVISION_RE.fullmatch(pack_rev):
        out["sanitized_state_pack_revision"] = pack_rev
    return out


def _eval_run_input(row: TraceRun, ended_at: datetime) -> EvalRunInput:
    """Build one verified run-inputs record from a run row and its recorded metadata."""
    recorded = _recorded_eval_inputs(row.eval_inputs)
    return EvalRunInput(
        run_id=row.run_id,
        lane=row.lane,
        folder=row.folder,
        started_at=_utc(row.started_at),
        ended_at=_utc(ended_at),
        **recorded,
    )


def parse_state_pack_eval_binding(
    pack_id: str, manifest: dict[str, Any]
) -> StatePackBinding:
    """Validate an owner's State Pack manifest and extract verified run binding data."""
    if manifest.get("section") != "state-packs" or manifest.get("id") != pack_id:
        raise RefinementRefused(
            "pack_invalid", "State pack manifest does not match the requested pack."
        )
    privacy = manifest.get("privacy")
    if (
        not isinstance(privacy, dict)
        or privacy.get("sanitized") is not True
        or privacy.get("tier") == "local_only"
    ):
        raise RefinementRefused(
            "pack_not_sanitized",
            "State pack must be sanitized before binding to a run.",
        )
    repo = manifest.get("repo")
    work_repo = repo.get("work_repo") if isinstance(repo, dict) else None
    base_sha = repo.get("base_sha") if isinstance(repo, dict) else None
    if (
        not isinstance(work_repo, str)
        or not work_repo.strip()
        or not isinstance(base_sha, str)
        or not _HEX_SHA_RE.fullmatch(base_sha)
    ):
        raise RefinementRefused(
            "pack_incomplete",
            "State pack is missing work repository or base commit metadata.",
        )
    revision = manifest.get("revision")
    if not isinstance(revision, str) or not _REVISION_RE.fullmatch(revision):
        raise RefinementRefused(
            "pack_incomplete",
            "State pack is missing a valid manifest revision.",
        )
    captured_at = _parse_utc_iso(manifest.get("captured_at"))
    if captured_at is None:
        raise RefinementRefused(
            "pack_incomplete",
            "State pack is missing capture time metadata.",
        )
    return StatePackBinding(
        state_pack_id=pack_id,
        state_pack_revision=revision,
        work_repo=work_repo.strip(),
        initial_checkout=base_sha.lower(),
        captured_at=captured_at,
    )


async def _owned_ended_run(
    session: AsyncSession, owner_id: str, workflow_id: UUID, run_id: UUID
) -> tuple[TraceRun, datetime]:
    """Lock the owner's workflow and return one ended, non-collected run."""
    await _check_owned(session, workflow_id, owner_id)
    row = await session.scalar(
        sa.select(TraceRun).where(
            TraceRun.workflow_id == workflow_id,
            TraceRun.run_id == run_id,
            TraceRun.source_workflow_id.is_(None),
        )
    )
    if row is None:
        raise RefinementRefused("run_missing", "this workflow has no such run")
    if await has_blocking_lane_removal(session, workflow_id, {row.lane}):
        raise RefinementRefused("lane_deleting", "this lane is being deleted")
    if row.ended_at is None:
        raise RefinementRefused("run_not_ended", "this run has not ended yet")
    return row, row.ended_at


async def check_bindable_run(
    session: AsyncSession, owner_id: str, workflow_id: UUID, run_id: UUID
) -> None:
    """Confirm the caller owns *workflow_id* and *run_id* is ended and mutable."""
    await _owned_ended_run(session, owner_id, workflow_id, run_id)


async def bind_run_eval_inputs(
    session: AsyncSession,
    owner_id: str,
    workflow_id: UUID,
    run_id: UUID,
    *,
    binding: StatePackBinding | None,
    board_snapshot_ref: UUID | None,
) -> EvalRunInput:
    """Record or clear verified eval inputs on one owned ended run."""
    row, ended_at = await _owned_ended_run(session, owner_id, workflow_id, run_id)
    if binding is None:
        row.eval_inputs = (
            {"board_snapshot_ref": str(board_snapshot_ref)}
            if board_snapshot_ref is not None
            else None
        )
        return _eval_run_input(row, ended_at)
    sources = list(
        await session.scalars(
            sa.select(RepoSource)
            .where(RepoSource.owner_id == owner_id)
            .order_by(RepoSource.created_at.desc(), RepoSource.source_id.desc())
        )
    )
    wanted = binding.work_repo.casefold()
    matched = [src for src in sources if src.full_name.casefold() == wanted]
    if not matched:
        raise RefinementRefused(
            "repository_not_connected",
            (
                f"Connect {binding.work_repo} in Settings -> Repositories before"
                " binding this state pack."
            ),
        )
    source = max(
        matched,
        key=lambda src: (
            src.created_at or datetime.min.replace(tzinfo=UTC),
            str(src.source_id),
        ),
    )
    recorded: dict[str, Any] = {
        "work_repository_id": source.github_repo_id,
        "work_repo": source.full_name,
        "initial_checkout": binding.initial_checkout,
        "captured_at": binding.captured_at.isoformat().replace("+00:00", "Z"),
        "sanitized_state_pack_id": binding.state_pack_id,
        "sanitized_state_pack_revision": binding.state_pack_revision,
    }
    if board_snapshot_ref is not None:
        recorded["board_snapshot_ref"] = str(board_snapshot_ref)
    row.eval_inputs = recorded
    return _eval_run_input(row, ended_at)


async def job_eval_inputs(
    session: AsyncSession, job_id: UUID, key: str | None, asked: EvalInputsAsk
) -> EvalInputs:
    """Verified identity and UTC run times for the ended runs an eval job selects."""
    if not key:
        raise RefinementJobMissing(job_id)
    known = await working_job(session, job_id, key)
    job, started = known.job, known.round
    assert started.workflow_id is not None  # working_job refuses a deleted workflow.
    workflow_id, owner_id = started.workflow_id, started.user_id
    await _check_owned(session, workflow_id, owner_id)
    roles = await _job_roles(session, job_id)
    if "builder" not in roles or plugin_of(roles, job.may_write) != EVAL_PLUGIN:
        raise RefinementRefused("no-access", "this job cannot read eval run inputs")
    lanes = {selector.lane for selector in asked.runs}
    if started.lane:
        if lanes != {started.lane}:
            raise RefinementRefused(
                "no-access", "selected runs must belong to the admitted lane"
            )
    elif len(lanes) != 1:
        raise RefinementRefused(
            "no-access", "selected runs must share one lane in the workflow"
        )
    (selected_lane,) = lanes
    if await has_blocking_lane_removal(
        session, workflow_id, {selected_lane}, workflow_wide=not started.lane
    ):
        raise RefinementRefused("lane_deleting", "this lane is being deleted")
    run_ids = [selector.run_id for selector in asked.runs]
    rows = await session.scalars(
        sa.select(TraceRun).where(
            TraceRun.workflow_id == workflow_id,
            TraceRun.source_workflow_id.is_(None),
            TraceRun.run_id == sa.any_(uuid_array(run_ids)),
        )
    )
    by_id = {row.run_id: row for row in rows}
    matched: list[TraceRun] = []
    for selector in asked.runs:
        row = by_id.get(selector.run_id)
        if row is None or row.lane != selector.lane or row.folder != selector.folder:
            raise RefinementRefused("run_missing", "this workflow has no such run")
        matched.append(row)
    verified: list[tuple[TraceRun, datetime]] = []
    for row in matched:
        if row.ended_at is None:
            raise RefinementRefused("run_not_ended", "this run has not ended yet")
        verified.append((row, row.ended_at))
    return EvalInputs(
        owner_id=owner_id,
        workflow_id=workflow_id,
        runs=[_eval_run_input(row, ended_at) for row, ended_at in verified],
    )


async def job_run(
    session: AsyncSession, store: LendingObjectStore, job_id: UUID, key: str | None
) -> JobRun:
    """The run the job was admitted for, and a token that reads that run's steps and
    nothing else, while the job runs and its workflow is there."""

    async def look() -> StoredRun:
        """The run as stored now, or raise why the job may not read it."""
        run_id = (await working_job(session, job_id, key)).job.trace_run_id
        if run_id is None:
            raise RefinementRefused("no_run", "this job was admitted without a run")
        run = await stored_run(session, run_id)
        # A run is deleted with its workflow, or with the one it was kept from.
        if run is None:
            raise _workflow_deleted()
        return run

    steps = (await look()).steps
    # No connection is held while Google answers, and nothing read before is kept.
    await session.close()
    lent = await store.lend(steps)
    if lent is None:
        raise RefinementRefused(
            "no_bucket", "this app keeps runs on its own disk, where no job can read"
        )
    # Nothing can end the token, so it leaves the app only if all of that still holds.
    # Both looks give the same steps: the job's run, and that run's owner, workflow,
    # lane and folder, are written once and never changed.
    return (await look()).lent(lent)


async def tell_of_changes(session: AsyncSession, changed: ServiceChanges) -> None:
    """Tell the open pages what the service changed for one person."""
    if changed.workflow_id is not None:
        await _check_owned(session, changed.workflow_id, changed.user_id)
    await notify_refinement(
        session,
        changed.workflow_id,
        rounds=changed.rounds,
        evals_of=changed.user_id if changed.evals else None,
    )


async def tell_of_job_changes(
    session: AsyncSession, job_id: UUID, key: str | None, changed: Changes
) -> None:
    """Tell the open pages what a running job changed; whose they are comes from its
    admission."""
    known = await job_for(session, job_id, key)
    check_running(known.job)
    if known.round.workflow_id is None and not changed.evals:
        raise RefinementRefused("workflow_deleted", "this job's workflow was deleted")
    await notify_refinement(
        session,
        known.round.workflow_id,
        rounds=changed.rounds,
        evals_of=known.round.user_id if changed.evals else None,
    )


async def linked_repository(
    session: AsyncSession, workflow_id: UUID, lane: str = ""
) -> tuple[RepoSource, str]:
    """The lane override or workflow default, required for a new round."""
    cleaned = target_lane(lane)
    row = await repository_target(session, workflow_id, cleaned)
    if row is None:
        subject = "this lane" if cleaned else "this workflow"
        raise RefinementRefused(
            "no_repository", f"{subject} is not linked to a repository"
        )
    return row[0], row[1].folder


async def _kept(
    session: AsyncSession, started: RefinementRound
) -> tuple[RepoSource, str]:
    """The repository and folder a round was started on, while it is connected."""
    source = (
        await session.get(RepoSource, started.source_id)
        if started.source_id is not None
        else None
    )
    if source is None:
        raise RefinementRefused(
            "disconnected", f"{started.full_name} is no longer connected"
        )
    return source, started.folder


async def _reading(source: RepoSource, github: GithubApp) -> tuple[str, Repository]:
    """A read token and the repository as GitHub names it now, while its owner may
    still read it."""
    try:
        return await authorize_source_access(source, github)
    except SourceUnavailable as exc:
        raise RefinementRefused(exc.status, str(exc)) from exc


async def _pulls_token(source: RepoSource, github: GithubApp) -> str:
    """A token that also lists *source*'s pull requests; `disconnected` when GitHub
    no longer gives one for it."""
    try:
        return await github.pulls_token(source.installation_id, source.github_repo_id)
    except (GithubInstallationGone, GithubRepositoryUnavailable) as exc:
        raise RefinementRefused("disconnected", str(exc)) from exc


async def _token(
    source: RepoSource, github: GithubApp, access: TokenAccess
) -> RepositoryToken:
    """A new token for *source*, minted for *access* and nothing more."""
    try:
        if access == "write":
            write, repository = await authorize_source_write(source, github)
            token = write.token
        else:
            token, repository = await _reading(source, github)
            if access == "pulls":
                # The plain token checked the owner's access and ends with this call.
                # Review, shown invalid: the ticket asks for a named refusal without
                # the permission, and ADR-0092 sets this order of the two tokens.
                token = await _pulls_token(source, github)
    except SourceUnavailable as exc:
        raise RefinementRefused(exc.status, str(exc)) from exc
    except GithubPermissionsNotApproved as exc:
        raise RefinementRefused("permissions_not_approved", str(exc)) from exc
    return RepositoryToken(
        token=token,
        repository=repository.full_name,
        default_branch=repository.default_branch,
    )

"""Admitting the refinement service's jobs, and the GitHub token each may ask for
until it ends (ADR-0092)."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from uuid import UUID

import anyio
import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RefinementJob,
    RefinementRound,
    RepoSource,
    TraceFolder,
    WorkflowRepository,
)
from ge_api.services.launch_admission import admit_launch
from ge_api.services.plugin_runs import BALANCE_EXHAUSTED, parties_active
from ge_api.services.repo_sources import (
    SourceUnavailable,
    authorize_source_access,
    authorize_source_write,
)
from ge_core.github_app import (
    GithubApp,
    GithubFileMissing,
    GithubPermissionsNotApproved,
    OneCallApp,
    Repository,
)
from ge_core.ports.meter import SpendRefused


class RefinementRefused(Exception):
    """A job or token the app will not give: a code for the service, and why."""

    def __init__(self, code: str, message: str) -> None:
        """Keep *code* beside the sentence a person can read."""
        super().__init__(message)
        self.code = code


class RefinementJobMissing(LookupError):
    """No admitted job has this id and key; the two cases read the same."""


#: Text Postgres can store: at least one character, and no NUL.
Text = Annotated[str, Field(pattern=r"^[^\x00]+$")]

#: What the owner deleted while a round was being started, by the foreign key it broke.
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
}


class JobAdmission(BaseModel):
    """What the service asks the app to admit. It names no repository: the app takes
    the one the workflow's owner linked."""

    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    #: The round or eval the job belongs to; its jobs share one commit.
    round_id: UUID
    user_id: Text
    workflow_id: UUID
    machine_type: Text
    #: Whether the job may push to the repository; one that only reads never may.
    may_write: bool
    #: The SHA-256 of a key the service hands to this job alone.
    key_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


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


@dataclass(frozen=True)
class _Known:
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


async def _look_ask_look[Seen, Answer](
    session: AsyncSession,
    github: GithubApp,
    asked_for: str,
    look: Callable[[], Awaitable[Seen]],
    ask: Callable[[GithubApp, Seen], Awaitable[tuple[str | None, Answer]]],
    fit: Callable[[Seen, Seen], None],
) -> tuple[Seen, Answer]:
    """What *look* reads and GitHub answers to *ask*, which names the token to hand out,
    if any. Rows change while GitHub answers, so a second look decides, and *fit*
    refuses what must not differ. Every token but the one handed out ends."""
    first = await look()
    app = OneCallApp(github, asked_for)
    try:
        token, answer = await ask(app, first)
        # Before the look that decides, so that no call to GitHub follows it.
        await app.end(but=token)
        # A session gives back a row it read before for as long as anything holds it.
        session.expire_all()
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
    session: AsyncSession, github: GithubApp, asked: JobAdmission
) -> AdmittedJob:
    """Record *asked* and return what it works on, or raise why it may not start; the
    same ask again gets the same answer."""
    known = await _known_job(session, asked.job_id)
    if known is not None:
        return _repeated(known, asked)

    async def ask(
        app: GithubApp, seen: _Admission
    ) -> tuple[None, dict[str, Any] | None]:
        """Every new job asks GitHub, or a machine could start that can get no token;
        a round's first job also asks what the round works on."""
        token, repository = await _reading(seen.connection.source, app)
        if seen.started is not None:
            return None, None
        return None, await _new_round(app, asked, seen, token, repository)

    seen, new_round = await _look_ask_look(
        session,
        github,
        f"job {asked.job_id}",
        lambda: _admission(session, asked),
        ask,
        _check_admission,
    )
    if new_round is not None:
        await _start_round(session, new_round)
    await session.execute(
        insert(RefinementJob)
        .values(
            job_id=asked.job_id,
            round_id=asked.round_id,
            organization_id=seen.organization_id,
            machine_type=asked.machine_type,
            may_write=asked.may_write,
            key_sha256=asked.key_sha256,
        )
        .on_conflict_do_nothing(index_elements=["job_id"])
    )
    # Read back, since another request may have stored the round or the job first.
    known = await _known_job(session, asked.job_id)
    assert known is not None  # written above, or by the ask that got there first
    return _repeated(known, asked)


async def _admission(session: AsyncSession, asked: JobAdmission) -> _Admission:
    """What *asked* rests on as stored now, or raise why the job may not start."""
    if not await parties_active(session, asked.user_id):
        raise RefinementRefused("user_inactive", "this account is not active")
    owned = await session.scalar(
        sa.select(TraceFolder.folder_id).where(
            TraceFolder.folder_id == asked.workflow_id,
            TraceFolder.owner_id == asked.user_id,
        )
    )
    if owned is None:
        raise RefinementRefused("workflow_missing", "this account has no such workflow")
    started = await session.get(RefinementRound, asked.round_id)
    if started is not None:
        _check_round(started, asked)
    try:
        organization_id = await admit_launch(session, user_id=asked.user_id)
    except SpendRefused as exc:
        raise RefinementRefused(BALANCE_EXHAUSTED, str(exc)) from exc
    source, folder = await (
        _linked(session, asked.workflow_id)
        if started is None
        else _kept(session, started)
    )
    connection = _made_for(asked.user_id, source)
    return _Admission(organization_id, started, connection, folder)


async def _new_round(
    github: GithubApp,
    asked: JobAdmission,
    seen: _Admission,
    token: str,
    repository: Repository,
) -> dict[str, Any]:
    """The round *asked* starts: on its workflow's linked repository, at the default
    branch's newest commit."""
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
        "source_id": seen.connection.source_id,
        "github_repo_id": seen.connection.github_repo_id,
        "full_name": name,
        "folder": folder,
        "commit_sha": commit,
    }


async def _start_round(session: AsyncSession, new_round: dict[str, Any]) -> None:
    """Store the round; of two jobs starting it at once, the first one's stays."""
    try:
        await session.execute(
            insert(RefinementRound)
            .values(**new_round)
            .on_conflict_do_nothing(index_elements=["round_id"])
        )
    except IntegrityError as exc:
        for key, (code, message) in _GONE.items():
            if key in str(exc.orig):
                raise RefinementRefused(code, message) from exc
        raise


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
    """Refuse a job that names another workflow's or account's round."""
    if (started.user_id, started.workflow_id) != (asked.user_id, asked.workflow_id):
        raise RefinementRefused("round_taken", "this round belongs to another workflow")


def _repeated(known: _Known, asked: JobAdmission) -> AdmittedJob:
    """The answer the job was first given, unless it ended or *asked* differs; a round
    whose workflow was deleted names none to compare."""
    job, started = known.job, known.round
    if (
        job.round_id,
        job.machine_type,
        job.may_write,
        job.key_sha256,
        started.user_id,
    ) != (
        asked.round_id,
        asked.machine_type,
        asked.may_write,
        asked.key_sha256,
        asked.user_id,
    ) or started.workflow_id not in (asked.workflow_id, None):
        raise RefinementRefused("job_taken", "this job was admitted with other details")
    _check_running(job)
    return AdmittedJob(
        job_id=job.job_id,
        repository_id=started.github_repo_id,
        repository=started.full_name,
        folder=started.folder,
        commit=started.commit_sha,
    )


def _check_running(job: RefinementJob) -> None:
    """Refuse a job that has ended."""
    if job.ended_at is not None:
        raise RefinementRefused("job_ended", "this job has ended")


def _check_may_write(known: _Known) -> None:
    """Refuse a push token to a job admitted only to read, or once the workflow its
    pull request is for was deleted."""
    if not known.job.may_write:
        raise RefinementRefused("read_only", "this job was admitted only to read")
    if known.round.workflow_id is None:
        raise RefinementRefused("workflow_deleted", "this job's workflow was deleted")


async def _known_job(session: AsyncSession, job_id: UUID) -> _Known | None:
    """The admitted job with its round, as stored now."""
    row = (
        await session.execute(
            sa.select(RefinementJob, RefinementRound)
            .join(RefinementRound, RefinementRound.round_id == RefinementJob.round_id)
            .where(RefinementJob.job_id == job_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    return None if row is None else _Known(*row)


async def _job_for(session: AsyncSession, job_id: UUID, key: str | None) -> _Known:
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
        known = await _job_for(session, job_id, key)
        _check_running(known.job)
        if access == "write":
            _check_may_write(known)
        if not await parties_active(session, known.round.user_id):
            raise RefinementRefused("user_inactive", "this account is not active")
        source, _ = await _kept(session, known.round)
        return _made_for(known.round.user_id, source)

    return await _fresh_token(
        session, github, f"job {job_id}", look, access, caller_left
    )


async def workflow_read_token(
    session: AsyncSession,
    github: GithubApp,
    workflow_id: UUID,
    caller_left: Callable[[], bool],
) -> RepositoryToken:
    """A read token for a workflow's linked repository, with no job: the service uses it
    to see the repository's visibility and whether the last round was merged."""

    async def look() -> _MadeFor:
        """The linked repository, while the workflow's owner is active."""
        source, _ = await _linked(session, workflow_id)
        owner_id = await session.scalar(
            sa.select(TraceFolder.owner_id).where(TraceFolder.folder_id == workflow_id)
        )
        if owner_id is None or not await parties_active(session, owner_id):
            raise RefinementRefused("user_inactive", "this account is not active")
        return _made_for(owner_id, source)

    return await _fresh_token(
        session, github, f"workflow {workflow_id}", look, "read", caller_left
    )


async def _fresh_token(
    session: AsyncSession,
    github: GithubApp,
    asked_for: str,
    look: Callable[[], Awaitable[_MadeFor]],
    access: Literal["read", "write"],
    caller_left: Callable[[], bool],
) -> RepositoryToken:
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

    _, made = await _look_ask_look(session, github, asked_for, look, ask, fit)
    return made


async def finish_job(session: AsyncSession, job_id: UUID, key: str | None) -> None:
    """End the job, so it gets no more tokens; ending it again changes nothing."""
    await _job_for(session, job_id, key)
    await session.execute(
        sa.update(RefinementJob)
        .where(RefinementJob.job_id == job_id, RefinementJob.ended_at.is_(None))
        .values(ended_at=sa.func.now())
        .execution_options(synchronize_session=False)
    )


async def _linked(session: AsyncSession, workflow_id: UUID) -> tuple[RepoSource, str]:
    """The repository and folder *workflow_id* is linked to."""
    row = (
        await session.execute(
            sa.select(RepoSource, WorkflowRepository.folder)
            .join(
                WorkflowRepository,
                WorkflowRepository.source_id == RepoSource.source_id,
            )
            .where(WorkflowRepository.workflow_id == workflow_id)
        )
    ).one_or_none()
    if row is None:
        raise RefinementRefused(
            "no_repository", "this workflow is not linked to a repository"
        )
    return row[0], row[1]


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


async def _token(
    source: RepoSource, github: GithubApp, access: Literal["read", "write"]
) -> RepositoryToken:
    """A new token for *source*, minted for *access* and nothing more."""
    if access == "read":
        token, repository = await _reading(source, github)
    else:
        try:
            write, repository = await authorize_source_write(source, github)
        except SourceUnavailable as exc:
            raise RefinementRefused(exc.status, str(exc)) from exc
        except GithubPermissionsNotApproved as exc:
            raise RefinementRefused("permissions_not_approved", str(exc)) from exc
        token = write.token
    return RepositoryToken(
        token=token,
        repository=repository.full_name,
        default_branch=repository.default_branch,
    )

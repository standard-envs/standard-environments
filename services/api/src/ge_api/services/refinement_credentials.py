"""Whose saved credential each role of a refinement job runs on: the one its owner chose
for the eval, the lane or the workflow, else the one a launch takes (ADR-0092)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Literal
from uuid import UUID

import sqlalchemy as sa
from pydantic import AfterValidator, BaseModel, ConfigDict
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RefinementCredentialChoice,
    TraceFolder,
    UserCredential,
)
from ge_api.services.credentials import (
    RUNNABLE_HEALTH,
    CredentialRole,
    credential_health,
    runnable_credentials_for_agent,
    select_credentials_for_job,
)
from ge_api.services.plugin_runs import PluginRunRefused, check_pick_credential
from ge_api.services.refinement_roles import (
    RefinementRefused,
    RolePick,
    Text,
    covered_cli,
    role_refusals,
    role_refused,
)
from ge_api.services.trace_ingest import clean_lane
from ge_api.services.traces import TraceNotFound, require_owned_folder
from ge_core.models.credential import CredentialKind
from ge_core.pinned_clis import pinned_cli, plugin_harnesses_for
from ge_core.ports.identity import Principal


def _lane(value: str) -> str:
    """*value* by the rule for a run's own lane, or empty for the whole workflow."""
    return value and clean_lane(value)


Lane = Annotated[str, AfterValidator(_lane)]
_NOT_OFFERED = "this is not one of your saved sign-ins or keys that can run this CLI"
#: The roles a person chooses for on a workflow's settings.
SettingsRole = Literal["planner", "builder"]
#: Why a saved choice runs nothing, by its code in the refusals.
Problem = Literal["choice_removed", "choice_unusable"]


class CredentialRead(BaseModel):
    """One of the caller's own credentials, by the name they gave it."""

    credential_id: UUID
    label: str
    kind: CredentialKind


class CliCredentialsRead(BaseModel):
    """What one agent CLI can run on, and what it runs on when nothing is chosen."""

    cli: str
    credentials: list[CredentialRead]
    #: The caller's default for this CLI, or their only one.
    default_id: UUID | None
    #: Why there is none, as the refusal's code.
    default_problem: str | None


class CredentialChoiceRead(BaseModel):
    """What the owner chose for one role and CLI."""

    #: Empty for the whole workflow's.
    lane: str
    role: str
    cli: str
    #: Also when it was removed; None once nothing is known of it.
    credential: CredentialRead | None
    problem: Problem | None


class WorkflowCredentialsRead(BaseModel):
    """The choices saved for a workflow and one of its lanes, and what there is to
    choose from."""

    clis: list[CliCredentialsRead]
    choices: list[CredentialChoiceRead]


class CredentialChoiceWrite(BaseModel):
    """What to run one role on, for a lane or, with an empty one, the workflow."""

    model_config = ConfigDict(extra="forbid")

    lane: Lane
    cli: Text
    #: None clears the choice.
    credential_id: UUID | None


async def choose_credentials(
    session: AsyncSession,
    owner: str,
    roles: Mapping[str, RolePick],
    *,
    workflow_id: UUID,
    lane: str,
    round_id: UUID,
) -> dict[str, UUID]:
    """Which of *owner*'s saved credentials each role runs on: the nearest choice they
    saved, or a refusal when that one is gone; with none, the one a launch takes."""
    chosen: dict[str, UUID] = {}
    for role, pick in roles.items():
        choice = await session.scalar(
            _nearest(workflow_id, lane, round_id, role, pick.cli)
        )
        if choice is None:
            chosen[role] = await _credential_for(session, owner, role, pick.cli)
            continue
        credential = await _credential_of(session, choice, owner)
        problem = _problem(credential, pick.cli)
        if credential is None or problem is not None:
            raise role_refused(problem or "choice_removed", role)
        chosen[role] = credential.credential_id
    return chosen


def _nearest(
    workflow_id: UUID, lane: str, round_id: UUID, role: str, cli: str
) -> sa.Select[tuple[RefinementCredentialChoice]]:
    """This eval's choice, else the lane's, else the workflow's."""
    saved = RefinementCredentialChoice
    return (
        sa.select(saved)
        .where(
            saved.workflow_id == workflow_id,
            saved.role == role,
            saved.cli == cli,
            sa.or_(
                saved.eval_id == round_id,
                sa.and_(saved.eval_id.is_(None), saved.lane.in_(("", lane))),
            ),
        )
        # False sorts before true, and an empty lane after a named one.
        .order_by(saved.eval_id.is_(None), saved.lane.desc())
        .limit(1)
    )


async def _credential_of(
    session: AsyncSession, choice: RefinementCredentialChoice, owner: str
) -> UserCredential | None:
    """The credential a choice names, if it is still *owner*'s."""
    if choice.credential_id is None:
        return None
    credential = await session.get(UserCredential, choice.credential_id)
    return credential if credential and credential.user_id == owner else None


def _problem(credential: UserCredential | None, cli: str) -> Problem | None:
    """Why a choice of *credential* cannot run *cli* now; None when it can."""
    if credential is None or credential.revoked_at is not None:
        return "choice_removed"
    if (
        credential.kind is CredentialKind.API_PROXY
        or credential_health(credential) not in RUNNABLE_HEALTH
    ):
        return "choice_unusable"
    try:
        check_pick_credential(cli, credential)
    except PluginRunRefused:
        return "choice_unusable"
    return None


async def _credential_for(
    session: AsyncSession, owner: str, role: str, cli: str
) -> UUID:
    """The saved credential that runs *cli*, or a refusal that says why none does."""
    if covered_cli(cli) is None:
        raise role_refused("cli_not_covered", role)
    with role_refusals(role):
        chosen = await select_credentials_for_job(session, user_id=owner, agents=[cli])
        credential = chosen.get(CredentialRole.AGENT)
        if credential is None:
            raise role_refused("no_credential", role)
        if credential.kind is CredentialKind.API_PROXY:
            raise role_refused("proxy_not_offered", role)
        check_pick_credential(cli, credential)
        return credential.credential_id


async def read_choices(
    session: AsyncSession, principal: Principal, workflow_id: UUID, lane: str
) -> WorkflowCredentialsRead:
    """What the owner of a workflow chose for it and for *lane*, and may choose."""
    # `require_owned_folder` locks the workflow, which a read has no need of.
    owned = await session.scalar(
        sa.select(TraceFolder.folder_id).where(
            TraceFolder.folder_id == workflow_id,
            TraceFolder.owner_id == principal.user_id,
        )
    )
    if owned is None:
        raise TraceNotFound
    saved = await session.scalars(
        sa.select(RefinementCredentialChoice)
        .where(
            RefinementCredentialChoice.workflow_id == workflow_id,
            RefinementCredentialChoice.eval_id.is_(None),
            RefinementCredentialChoice.lane.in_(("", lane)),
        )
        .order_by(
            RefinementCredentialChoice.lane,
            RefinementCredentialChoice.role,
            RefinementCredentialChoice.cli,
        )
    )
    choices = []
    for choice in list(saved):
        credential = await _credential_of(session, choice, principal.user_id)
        choices.append(
            CredentialChoiceRead(
                lane=choice.lane,
                role=choice.role,
                cli=choice.cli,
                credential=None if credential is None else _shown(credential),
                problem=_problem(credential, choice.cli),
            )
        )
    return WorkflowCredentialsRead(
        clis=[
            await _cli_credentials(session, principal.user_id, cli)
            for cli in plugin_harnesses_for(())
        ],
        choices=choices,
    )


def _shown(credential: UserCredential) -> CredentialRead:
    """A credential as its owner's page names it."""
    return CredentialRead(
        credential_id=credential.credential_id,
        label=credential.label,
        kind=credential.kind,
    )


async def _cli_credentials(
    session: AsyncSession, owner: str, cli: str
) -> CliCredentialsRead:
    """What *owner* can run *cli* on, and what a job takes when they chose nothing."""
    offered: list[UserCredential] = []
    default_id = default_problem = None
    try:
        offered = await _offered(session, owner, cli)
        default_id = await _credential_for(session, owner, cli, cli)
    except RefinementRefused as exc:
        default_problem = exc.code
    return CliCredentialsRead(
        cli=cli,
        credentials=[_shown(credential) for credential in offered],
        default_id=default_id,
        default_problem=default_problem,
    )


async def _offered(session: AsyncSession, owner: str, cli: str) -> list[UserCredential]:
    """The credentials of *cli*'s own provider that can run it now."""
    if covered_cli(cli) is None:
        return []
    with role_refusals(cli):
        found = await runnable_credentials_for_agent(session, user_id=owner, agent=cli)
    return [credential for credential in found if _problem(credential, cli) is None]


async def save_choice(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    role: SettingsRole,
    asked: CredentialChoiceWrite,
) -> None:
    """Save or clear what the owner of a workflow chose for one role; one that no job
    could run on is refused, in the same words whether or not it exists."""
    await require_owned_folder(session, principal, workflow_id)
    saved = RefinementCredentialChoice
    scope = {
        "workflow_id": workflow_id,
        "role": role,
        "cli": asked.cli,
        "lane": asked.lane,
    }
    if asked.credential_id is None:
        await session.execute(
            sa.delete(saved)
            .where(saved.eval_id.is_(None))
            .filter_by(**scope)
            .execution_options(synchronize_session=False)
        )
        return
    offered = await _offered(session, principal.user_id, asked.cli)
    if asked.credential_id not in {one.credential_id for one in offered}:
        raise RefinementRefused("choice_not_offered", _NOT_OFFERED)
    await _keep(session, scope, None, asked.credential_id)


async def _keep(
    session: AsyncSession,
    scope: Mapping[str, object],
    eval_id: UUID | None,
    credential_id: UUID,
) -> None:
    """Store the choice of one role at *scope*, over the one stored there."""
    chosen = {"credential_id": credential_id, "chosen_at": sa.func.now()}
    await session.execute(
        insert(RefinementCredentialChoice)
        .values(**scope, eval_id=eval_id, **chosen)
        .on_conflict_do_update(index_elements=[*scope, "eval_id"], set_=chosen)
    )


def _app_cli(name: str, role: str) -> str:
    """The name a job asks by for the CLI the eval form calls *name*, so that the choice
    saved here is the one the job finds."""
    pinned = pinned_cli(name)
    for cli in plugin_harnesses_for(()):
        if pinned is not None and pinned_cli(cli) is pinned:
            return cli
    raise role_refused("cli_not_covered", role)


async def save_eval_choices(
    session: AsyncSession,
    owner: str,
    workflow_id: UUID,
    eval_id: UUID,
    picks: Mapping[str, tuple[str, UUID | None]],
) -> bool:
    """Keep *owner*'s picks for one eval; a role with none uses the workflow's again.
    True when the eval had no pick kept before."""
    checked: list[tuple[dict[str, object], UUID | None]] = []
    for role, (named, credential_id) in picks.items():
        cli = _app_cli(named, role)
        if credential_id is not None:
            offered = await _offered(session, owner, cli)
            if credential_id not in {one.credential_id for one in offered}:
                raise RefinementRefused("choice_not_offered", f"{role}: {_NOT_OFFERED}")
        scope = {"workflow_id": workflow_id, "role": role, "cli": cli, "lane": ""}
        checked.append((scope, credential_id))
    held = await session.scalar(
        sa.select(RefinementCredentialChoice.credential_id)
        .filter_by(workflow_id=workflow_id, eval_id=eval_id)
        .limit(1)
    )
    # Written only once every pick has passed, so a refusal stores none.
    for scope, credential_id in checked:
        if credential_id is not None:
            await _keep(session, scope, eval_id, credential_id)
            continue
        await session.execute(
            sa.delete(RefinementCredentialChoice)
            .filter_by(**scope, eval_id=eval_id)
            .execution_options(synchronize_session=False)
        )
    return held is None


async def forget_eval_choices(
    session: AsyncSession, workflow_id: UUID, eval_id: UUID
) -> None:
    """Drop every choice kept for an eval that was refused."""
    await session.execute(
        sa.delete(RefinementCredentialChoice)
        .filter_by(workflow_id=workflow_id, eval_id=eval_id)
        .execution_options(synchronize_session=False)
    )


__all__ = [
    "CredentialChoiceWrite",
    "Lane",
    "SettingsRole",
    "WorkflowCredentialsRead",
    "choose_credentials",
    "forget_eval_choices",
    "read_choices",
    "save_choice",
    "save_eval_choices",
]

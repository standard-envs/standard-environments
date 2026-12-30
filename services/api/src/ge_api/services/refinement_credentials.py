"""Whose saved credential each role of a refinement job runs on: the nearest its owner
chose, from this one eval's to all their workflows', else a launch's (ADR-0092)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Annotated, Literal, get_args
from uuid import UUID

import sqlalchemy as sa
from pydantic import AfterValidator, BaseModel, ConfigDict
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    RefinementCredentialChoice,
    TraceFolder,
    UserCredential,
    UserPluginPick,
)
from ge_api.services.credentials import (
    RUNNABLE_HEALTH,
    CredentialRole,
    credential_health,
    list_credentials,
    runnable_credentials_for_agent,
    select_credentials_for_job,
)
from ge_api.services.data_removals import LANE_DELETING, has_open_lane_removal
from ge_api.services.plugin_runs import (
    PluginRunRefused,
    _effort,
    check_pick_credential,
    own_plugin_picks,
    picked_model,
    picks_through_gateway,
)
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
from ge_core.models.credential import CredentialKind, CredentialProvider
from ge_core.pinned_clis import pinned_cli, plugin_harnesses_for
from ge_core.ports.identity import Principal


def _lane(value: str) -> str:
    """*value* by the rule for a run's own lane, or empty for the whole workflow."""
    return value and clean_lane(value)


Lane = Annotated[str, AfterValidator(_lane)]
_NOT_OFFERED = "this is not one of your saved sign-ins or keys that can run this CLI"
#: The roles a person chooses for on a workflow's settings.
SettingsRole = Literal["planner", "builder"]
#: The plugins under Settings where a person picks what refines their workflows, by one
#: role for the planner and the builder, and what each role of their evals runs on.
REFINEMENT_PLUGIN, REFINEMENT_ROLE = "workflow-refinement", "agent"
EVAL_PLUGIN = "eval-creator"
_TITLES = {REFINEMENT_PLUGIN: "Workflow refinement", EVAL_PLUGIN: "Eval creator"}
#: The roles of each plugin's jobs, by the names their admission has them under.
_JOB_ROLES = {
    REFINEMENT_PLUGIN: get_args(SettingsRole),
    EVAL_PLUGIN: ("builder", "solver", "judge", "review"),
}
#: Why a saved choice runs nothing, by its code in the refusals.
Problem = Literal["choice_removed", "choice_unusable"]


class CredentialRead(BaseModel):
    """One of the caller's own credentials, by the name they gave it."""

    credential_id: UUID
    label: str
    kind: CredentialKind
    provider: CredentialProvider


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


class PickedAgent(BaseModel):
    """What a person picked under Settings, Plugins."""

    cli: str
    #: By the name its CLI takes.
    model: str
    #: Empty when none is picked.
    effort: str


class PluginPickRead(BaseModel):
    """What the caller picked under Settings, Plugins for one role of a job."""

    #: The plugin the job is for, which need not be the one the pick was made in.
    plugin: str
    role: str
    agent: PickedAgent
    credential: CredentialRead | None
    problem: Problem | None


class WorkflowCredentialsRead(BaseModel):
    """The choices saved for a workflow and one of its lanes, and what there is to
    choose from."""

    clis: list[CliCredentialsRead]
    choices: list[CredentialChoiceRead]
    #: What a role without a choice runs on: its first pick here for its CLI.
    picks: list[PluginPickRead]


class WorkflowAgent(BaseModel):
    """The agent a workflow's owner picked; None leaves it to the service's default."""

    agent: PickedAgent | None


class CredentialChoiceWrite(BaseModel):
    """What to run one role on, for a lane or, with an empty one, the workflow."""

    model_config = ConfigDict(extra="forbid")

    lane: Lane
    cli: Text
    #: None clears the choice.
    credential_id: UUID | None


def plugin_of(roles: Mapping[str, RolePick], may_write: bool) -> str:
    """The plugin a job with these roles is for: an eval neither plans nor pushes."""
    evals = "planner" not in roles and not may_write
    return EVAL_PLUGIN if evals else REFINEMENT_PLUGIN


async def choose_credentials(
    session: AsyncSession,
    owner: str,
    roles: Mapping[str, RolePick],
    *,
    workflow_id: UUID,
    lane: str,
    round_id: UUID,
    may_write: bool,
) -> dict[str, UUID]:
    """The credential each role runs on: *owner*'s nearest choice, else their plugin's
    pick, or a refusal when that one is gone; with neither, the one a launch takes."""
    chosen: dict[str, UUID] = {}
    unchosen: dict[str, str] = {}
    for role, pick in roles.items():
        choice = await session.scalar(
            _nearest(workflow_id, lane, round_id, role, pick.cli)
        )
        if choice is None:
            unchosen[role] = pick.cli
            continue
        credential = await _credential_of(session, choice, owner)
        problem = _problem(credential, pick.cli)
        if credential is None or problem is not None:
            raise role_refused(problem or "choice_removed", role)
        chosen[role] = credential.credential_id
    plugin = plugin_of(roles, may_write)
    picks = await _plugin_picks(session, owner, unchosen, plugin)
    for role, cli in unchosen.items():
        if role not in picks:
            chosen[role] = await _credential_for(session, owner, role, cli)
            continue
        picked_in, credential = picks[role]
        problem = _problem(credential, cli)
        if credential is None or problem is not None:
            why = role_refused(problem or "choice_removed", role)
            raise RefinementRefused(
                why.code, f"{why}: {_TITLES[picked_in]}, under Settings, Plugins"
            )
        chosen[role] = credential.credential_id
    return chosen


async def _plugin_picks(
    session: AsyncSession, owner: str, roles: Mapping[str, str], plugin: str
) -> dict[str, tuple[str, UserCredential | None]]:
    """For each of *roles* in a job for *plugin*: whose pick is for its CLI, and the
    credential picked there. None means it was deleted: no save takes a keyless pick."""
    if not roles:
        return {}
    saved = await own_plugin_picks(session, owner, (REFINEMENT_PLUGIN, EVAL_PLUGIN))
    picks: dict[str, UserPluginPick] = {}
    for role, cli in roles.items():
        for pick in _picks_for(saved, plugin, role):
            if pick.agent == cli:
                picks[role] = pick
                break
    credentials = await _picked_credentials(session, owner, picks.values())
    return {
        role: (pick.plugin, credentials.get(pick.credential_id))
        for role, pick in picks.items()
    }


def _picks_for(
    saved: Mapping[str, Mapping[str, UserPluginPick]], plugin: str, role: str
) -> list[UserPluginPick]:
    """*role*'s picks in a job for *plugin*, the nearest first."""
    # The solver has no pick of its own: the eval form signs it in as the builder.
    of = "builder" if role == "solver" else role
    evals = saved[EVAL_PLUGIN].get(of) if plugin == EVAL_PLUGIN else None
    refines = saved[REFINEMENT_PLUGIN].get(REFINEMENT_ROLE)
    both = (evals, refines if of in get_args(SettingsRole) else None)
    return [pick for pick in both if pick is not None]


async def _picked_credentials(
    session: AsyncSession, owner: str, picks: Iterable[UserPluginPick]
) -> dict[UUID | None, UserCredential]:
    """The credentials *picks* name that are still *owner*'s, by their ids."""
    named = {pick.credential_id for pick in picks if pick.credential_id}
    if not named:
        return {}
    found = await session.scalars(
        sa.select(UserCredential).where(
            UserCredential.credential_id.in_(named), UserCredential.user_id == owner
        )
    )
    return {credential.credential_id: credential for credential in found}


async def _read_picks(
    session: AsyncSession, owner: str, *, gateway: bool
) -> list[PluginPickRead]:
    """Each role's picks in both plugins' jobs, the nearest first."""
    saved = await own_plugin_picks(session, owner, (REFINEMENT_PLUGIN, EVAL_PLUGIN))
    picks = [
        (plugin, role, pick)
        for plugin, roles in _JOB_ROLES.items()
        for role in roles
        for pick in _picks_for(saved, plugin, role)
    ]
    credentials = await _picked_credentials(session, owner, [each[2] for each in picks])
    read = []
    for plugin, role, pick in picks:
        credential = credentials.get(pick.credential_id)
        agent = _agent_of(pick, credential)
        if agent is not None:
            read.append(
                PluginPickRead(
                    plugin=plugin,
                    role=role,
                    agent=agent,
                    credential=None if credential is None else _shown(credential),
                    problem=_problem(credential, agent.cli, gateway=gateway),
                )
            )
    return read


async def workflow_agent(session: AsyncSession, workflow_id: UUID) -> WorkflowAgent:
    """What the owner of a workflow picked for the plugin that refines it."""
    owner = await session.scalar(
        sa.select(TraceFolder.owner_id).where(TraceFolder.folder_id == workflow_id)
    )
    if owner is None:
        raise RefinementRefused("workflow_missing", "the app has no such workflow")
    saved = await own_plugin_picks(session, owner, (REFINEMENT_PLUGIN,))
    pick = saved[REFINEMENT_PLUGIN].get(REFINEMENT_ROLE)
    if pick is None:
        return WorkflowAgent(agent=None)
    credential = await _credential_of(session, pick, owner)
    return WorkflowAgent(agent=_agent_of(pick, credential))


def _agent_of(
    pick: UserPluginPick, credential: UserCredential | None
) -> PickedAgent | None:
    """The agent *pick* names, on the key it is for; None when it names none."""
    if not pick.agent or not pick.model:
        return None
    model = pick.picked_model or pick.model
    if credential is not None:
        model = picked_model(pick.model, pick.picked_model, credential).cli_model
    effort = _effort(pick.agent_options) or ""
    return PickedAgent(cli=pick.agent, model=model, effort=effort)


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
    session: AsyncSession,
    choice: RefinementCredentialChoice | UserPluginPick,
    owner: str,
) -> UserCredential | None:
    """The credential a choice names, if it is still *owner*'s."""
    if choice.credential_id is None:
        return None
    credential = await session.get(UserCredential, choice.credential_id)
    return credential if credential and credential.user_id == owner else None


def _problem(
    credential: UserCredential | None, cli: str, *, gateway: bool = True
) -> Problem | None:
    """Why a choice of *credential* cannot run *cli* now; None when it can."""
    if credential is None or credential.revoked_at is not None:
        return "choice_removed"
    if not gateway and picks_through_gateway(cli, credential):
        return "choice_unusable"
    if credential_health(credential) not in RUNNABLE_HEALTH:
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
        check_pick_credential(cli, credential)
        return credential.credential_id


async def read_choices(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    lane: str,
    *,
    gateway: bool,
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
                problem=_problem(credential, choice.cli, gateway=gateway),
            )
        )
    keys = await list_credentials(session, user_id=principal.user_id) if gateway else []
    return WorkflowCredentialsRead(
        clis=[
            await _cli_credentials(session, principal.user_id, cli, keys)
            for cli in plugin_harnesses_for(())
        ],
        choices=choices,
        picks=await _read_picks(session, principal.user_id, gateway=gateway),
    )


def _shown(credential: UserCredential) -> CredentialRead:
    """A credential as its owner's page names it."""
    return CredentialRead(
        credential_id=credential.credential_id,
        label=credential.label,
        kind=credential.kind,
        provider=credential.provider,
    )


async def _cli_credentials(
    session: AsyncSession, owner: str, cli: str, keys: list[UserCredential]
) -> CliCredentialsRead:
    """What *owner* can run *cli* on, and what a job takes when they chose nothing."""
    offered: list[UserCredential] = []
    default_id = default_problem = None
    try:
        offered = await offered_credentials(session, owner, cli, keys)
        default_id = await _credential_for(session, owner, cli, cli)
    except RefinementRefused as exc:
        default_problem = exc.code
    return CliCredentialsRead(
        cli=cli,
        credentials=[_shown(credential) for credential in offered],
        default_id=default_id,
        default_problem=default_problem,
    )


async def offered_credentials(
    session: AsyncSession,
    owner: str,
    cli: str,
    keys: Sequence[UserCredential],
    *,
    credentials: Sequence[UserCredential] | None = None,
) -> list[UserCredential]:
    """Native choices, compatible proxies and explicit gateway keys."""
    if covered_cli(cli) is None:
        return []
    with role_refusals(cli):
        found = await runnable_credentials_for_agent(
            session, user_id=owner, agent=cli, credentials=credentials
        )
    found.extend(key for key in keys if picks_through_gateway(cli, key))
    return [credential for credential in found if _problem(credential, cli) is None]


async def save_choice(
    session: AsyncSession,
    principal: Principal,
    workflow_id: UUID,
    role: SettingsRole,
    asked: CredentialChoiceWrite,
    *,
    gateway: bool,
) -> None:
    """Save or clear what the owner of a workflow chose for one role; one that no job
    could run on is refused, in the same words whether or not it exists."""
    await require_owned_folder(session, principal, workflow_id)
    if asked.lane and await has_open_lane_removal(session, workflow_id, asked.lane):
        raise RefinementRefused("lane_deleting", LANE_DELETING)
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
    keys = await list_credentials(session, user_id=principal.user_id) if gateway else []
    offered = await offered_credentials(session, principal.user_id, asked.cli, keys)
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


def _eval_choices(
    workflow_id: UUID, eval_id: UUID
) -> sa.Select[tuple[RefinementCredentialChoice]]:
    """The reservation and any explicit picks under this workflow and request ID."""
    return sa.select(RefinementCredentialChoice).filter_by(
        workflow_id=workflow_id, eval_id=eval_id
    )


def _reserved() -> RefinementRefused:
    """A different request needs its own ID."""
    return RefinementRefused(
        "choices_reserved", "These choices are already reserved. Start a new request."
    )


async def check_eval_choices(
    session: AsyncSession,
    workflow_id: UUID,
    eval_id: UUID,
    picks: Mapping[str, tuple[str | None, UUID | None]],
) -> bool:
    """Check a replay without touching withdrawn keys. A refused form no longer
    gives the fixed CLIs, but a receipt can still exist."""
    rows = list(await session.scalars(_eval_choices(workflow_id, eval_id)))
    if not rows:
        return False
    remaining = {role: pair for role, pair in picks.items() if pair[1] is not None}
    for row in rows:
        if not row.role:
            continue
        cli, key = remaining.pop(row.role, (None, None))
        if key is None or (row.credential_id is not None and row.credential_id != key):
            raise _reserved()
        if cli is not None and row.cli != _app_cli(cli, row.role):
            raise _reserved()
    if remaining:
        raise _reserved()
    return True


async def reserve_eval_choices(
    session: AsyncSession,
    owner: str,
    workflow_id: UUID,
    eval_id: UUID,
    picks: Mapping[str, tuple[str, UUID | None]],
    *,
    gateway: bool,
) -> None:
    """Bind the explicit set once under the owner's folder lock, before dispatch."""
    if await check_eval_choices(session, workflow_id, eval_id, picks):
        return
    explicit = {role: pair for role, pair in picks.items() if pair[1] is not None}
    await _write_eval_choices(
        session, owner, workflow_id, eval_id, explicit, gateway=gateway
    )
    # Neither RoleName nor Text can match this marker in admission.
    session.add(
        RefinementCredentialChoice(
            workflow_id=workflow_id,
            lane="",
            eval_id=eval_id,
            role="",
            cli="",
            credential_id=None,
        )
    )


async def save_eval_choices(
    session: AsyncSession,
    owner: str,
    workflow_id: UUID,
    eval_id: UUID,
    picks: Mapping[str, tuple[str, UUID | None]],
    *,
    gateway: bool,
) -> None:
    """Allow Start to edit its choices unless this request has a fixed reservation."""
    marker = _eval_choices(workflow_id, eval_id).filter_by(role="", cli="")
    if await session.scalar(marker) is not None:
        raise _reserved()
    await _write_eval_choices(
        session, owner, workflow_id, eval_id, picks, gateway=gateway
    )


async def _write_eval_choices(
    session: AsyncSession,
    owner: str,
    workflow_id: UUID,
    eval_id: UUID,
    picks: Mapping[str, tuple[str, UUID | None]],
    *,
    gateway: bool,
) -> None:
    """Validate every choice before saving any. Null returns the role to its default."""
    checked: list[tuple[dict[str, object], UUID | None]] = []
    keys: list[UserCredential] | None = None if gateway else []
    for role, (named, credential_id) in picks.items():
        cli = _app_cli(named, role)
        if credential_id is not None:
            if keys is None:
                keys = await list_credentials(session, user_id=owner)
            offered = await offered_credentials(session, owner, cli, keys)
            if credential_id not in {one.credential_id for one in offered}:
                raise RefinementRefused("choice_not_offered", f"{role}: {_NOT_OFFERED}")
        scope = {"workflow_id": workflow_id, "role": role, "cli": cli, "lane": ""}
        checked.append((scope, credential_id))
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


__all__ = [
    "CredentialChoiceWrite",
    "Lane",
    "SettingsRole",
    "WorkflowAgent",
    "WorkflowCredentialsRead",
    "check_eval_choices",
    "choose_credentials",
    "read_choices",
    "reserve_eval_choices",
    "save_choice",
    "save_eval_choices",
    "workflow_agent",
]

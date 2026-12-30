"""Organizations: who may add a task under an `org`, and who manages its members.
A leaf but for `lock_order`: callers raise their identity error from `org_refusal`."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ge_api.db.base import in_arrays, text_array
from ge_api.db.tables import (
    GithubInstallationGrant,
    Org,
    OrgMember,
    Task,
    TaskDraft,
    User,
)
from ge_api.services.identity import can_sign_in
from ge_api.services.lock_order import lock_keys
from ge_core.models.task import TaskProvenance
from ge_core.ports.identity import ADMIN_ROLES

__all__ = [
    "OrgMemberView",
    "OrgNotFound",
    "OrgRefused",
    "OrgView",
    "add_member",
    "create_org",
    "fork_org",
    "org_name_problem",
    "github_organizations",
    "is_member",
    "link_github",
    "list_orgs",
    "lock_orgs",
    "org_refusal",
    "org_refusals",
    "remove_member",
]


#: How long a GitHub grant proves org membership; reconnecting GitHub refreshes it.
GITHUB_MEMBERSHIP_LIFETIME = timedelta(days=30)


class OrgNotFound(LookupError):
    """No org by that name that the caller belongs to."""


class OrgRefused(ValueError):
    """The caller may not make that change to the org; the message says why."""


@dataclass(frozen=True, slots=True)
class OrgMemberView:
    """One member as the Settings page lists them."""

    user_id: str
    display_name: str | None
    email: str | None
    role: str
    via_github: bool


@dataclass(frozen=True, slots=True)
class OrgView:
    """An org the caller belongs to, with the caller's role and every member."""

    name: str
    display_name: str | None
    github_login: str | None
    role: str
    members: list[OrgMemberView]


async def _lock_org(session: AsyncSession, org: str) -> None:
    """Serialize claims and membership decisions about one org until commit."""
    await lock_orgs(session, [org])


async def lock_orgs(session: AsyncSession, orgs: Iterable[str]) -> None:
    """Take several orgs' locks in name order, in one statement."""
    await lock_keys(
        session,
        [f"ge:org:{org}" for org in sorted(set(orgs))],
        extended=True,
        given_order=True,
    )


async def _is_admin(session: AsyncSession, user_id: str) -> bool:
    """Whether the user's role is one `Principal.is_admin` accepts."""
    role = await session.scalar(sa.select(User.role).where(User.user_id == user_id))
    return role in ADMIN_ROLES


def _fresh_github_grant() -> sa.ColumnElement[bool]:
    """A recent grant on the org's linked installation, which is on an Organization."""
    # GitHub lists the installation for outside collaborators too, so they count as
    # members; the principal accepted that (task-orgs.md), and an owner can unlink.
    return sa.and_(
        GithubInstallationGrant.installation_id == Org.github_installation_id,
        GithubInstallationGrant.account_type == "Organization",
        GithubInstallationGrant.verified_at
        > sa.func.now() - GITHUB_MEMBERSHIP_LIFETIME,
    )


def _github_member_clause(user_id: str) -> sa.ColumnElement[bool]:
    """True for an org whose linked installation the user holds a recent grant on."""
    return sa.exists().where(
        GithubInstallationGrant.user_id == user_id, _fresh_github_grant()
    )


async def is_member(session: AsyncSession, user_id: str, org: str) -> bool:
    """Whether the user has a membership row or a recent grant on its GitHub install."""
    return org in await member_orgs(session, user_id, [org])


async def member_orgs(
    session: AsyncSession, user_id: str, orgs: Iterable[str]
) -> set[str]:
    """The orgs among *orgs* `is_member` accepts the user in, in one statement."""
    asked = text_array(orgs)
    named = sa.select(OrgMember.org).where(
        OrgMember.user_id == user_id, OrgMember.org == sa.any_(asked)
    )
    linked = sa.select(Org.name).where(
        Org.name == sa.any_(asked), _github_member_clause(user_id)
    )
    return set(await session.scalars(sa.union(named, linked)))


_ORG_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


def org_name_problem(org: str) -> str | None:
    """Why *org* cannot be claimed, or None: it must be a task identifier without `..`,
    so every claimed org can hold new-task and fork drafts."""
    if _ORG_NAME.fullmatch(org) and ".." not in org:
        return None
    return (
        f"org name {org!r} must be letters, digits, dot, dash and underscore, "
        "starting with a letter or digit, without '..'"
    )


def _missing_org_refusal(org: str) -> str:
    """Why publishing a new task under an org with no `orgs` row is refused."""
    return (
        f"Org {org!r} does not exist. Create it under Settings, Task orgs, "
        "or leave the org out to publish under your own."
    )


async def _claim_refusal(
    session: AsyncSession, user_id: str, org: str, admin: bool
) -> str | None:
    """Why *user_id* may not claim *org*, or None: checks name shape, another user's
    id, and whether another author already holds non-fork tasks or drafts there."""
    if (problem := org_name_problem(org)) is not None:
        return problem
    if org != user_id and await session.get(User, org) is not None:
        # Drafts and forks default to `org = user_id`, so a user's id is theirs alone.
        return f"org {org!r} is another user's id: publish under an org of yours"
    if not admin:
        forks = aliased(Task)
        others = await session.scalar(
            sa.select(sa.literal(True)).where(
                sa.or_(
                    sa.exists().where(
                        Task.org == org,
                        Task.contributor_id != user_id,
                        # Asked by name, so any version of a fork's line counts.
                        ~sa.exists().where(
                            forks.org == Task.org,
                            forks.name == Task.name,
                            forks.forked_from_digest.is_not(None),
                        ),
                    ),
                    # Review note (PR 811): runs only on the first claim of an unused
                    # org, so no org-led draft index is kept for it.
                    sa.exists().where(
                        TaskDraft.org == org,
                        TaskDraft.contributor_id != user_id,
                        TaskDraft.base_task_id.is_(None),
                        TaskDraft.forked_from_digest.is_(None),
                    ),
                )
            )
        )
        if others:
            return (
                f"org {org!r} already holds other authors' tasks: "
                "publish under an org of yours"
            )
    return None


async def _claim(
    session: AsyncSession, user_id: str, org: str, admin: bool
) -> str | None:
    """Create *org* owned by the user unless another author's non-fork task uses it,
    since an owner may version every task in the org and forks never supersede."""
    if (refusal := await _claim_refusal(session, user_id, org, admin)) is not None:
        return refusal
    session.add(Org(name=org, created_by=user_id))
    await session.flush()
    session.add(OrgMember(org=org, user_id=user_id, role="owner", added_by=user_id))
    await session.flush()
    return None


async def org_refusal(
    session: AsyncSession,
    user_id: str,
    org: str,
    name: str,
    *,
    fork: bool = False,
    claim: bool = True,
) -> str | None:
    """Why the user may not add a version of `org/name`, or None; `claim=False` checks
    new names without locking or writing, deferring existing tasks to finalize."""
    (refusal,) = await org_refusals(session, user_id, [(org, name, fork)], claim=claim)
    return refusal


@dataclass(frozen=True, slots=True)
class _Version:
    """The columns of one task version that `org_refusals` decides on."""

    provenance: TaskProvenance
    forked_from_digest: str | None
    contributor_id: str


async def _versions(
    session: AsyncSession, names: Sequence[tuple[str, str]], *, newest: bool
) -> dict[tuple[str, str], _Version]:
    """Each named task's newest or first version row, in one read for all names."""
    if not names:
        return {}
    version = Task.version.desc() if newest else Task.version
    rows = await session.execute(
        sa.select(
            Task.org,
            Task.name,
            Task.provenance,
            Task.forked_from_digest,
            Task.contributor_id,
        )
        .where(
            in_arrays(
                (Task.org, Task.name),
                text_array(org for org, _ in names),
                text_array(name for _, name in names),
            )
        )
        .distinct(Task.org, Task.name)
        .order_by(Task.org, Task.name, version)
    )
    return {
        (org, name): _Version(provenance, forked_from_digest, contributor_id)
        for org, name, provenance, forked_from_digest, contributor_id in rows.tuples()
    }


async def org_refusals(
    session: AsyncSession,
    user_id: str,
    names: Sequence[tuple[str, str, bool]],
    *,
    claim: bool = True,
) -> list[str | None]:
    """`org_refusal` for each `(org, name, fork)` in order, reading each fact once for
    the list; names after the first refusal are not decided and answer None."""
    if not names:
        return []
    admin = await _is_admin(session, user_id)
    if claim:
        await lock_orgs(session, (org for org, _, _ in names))
    newest = await _versions(session, [(o, n) for o, n, _ in names], newest=True)
    first = (
        {}
        if admin or not claim
        else await _versions(session, list(newest), newest=False)
    )
    # One statement reads which asked orgs exist and one which hold the user, for any
    # number of orgs.
    unversioned = sorted({org for org, name, _ in names if (org, name) not in newest})
    claimed = (
        set(
            await session.scalars(
                sa.select(Org.name).where(Org.name == sa.any_(text_array(unversioned)))
            )
        )
        if unversioned
        else set()
    )
    members = (
        set()
        if admin
        else await member_orgs(session, user_id, {o for o, _, _ in names})
    )

    refusals: list[str | None] = [None] * len(names)
    for index, (org, name, fork) in enumerate(names):
        refusal: str | None = None
        latest = newest.get((org, name))
        if latest is not None:
            if admin or not claim:
                continue
            # Provenance is fixed at publication, unlike the publisher's role; forks
            # copy their parent's provenance, so a fork is never canonical.
            if (
                latest.provenance is TaskProvenance.BENCHMARK_REFERENCE
                and latest.forked_from_digest is None
            ):
                refusal = (
                    f"{org}/{name}'s current version is canonical; "
                    "only an admin publishes its next version"
                )
            elif first[(org, name)].contributor_id == user_id or (
                # A fork skipped membership to land here, so membership can't reach it.
                first[(org, name)].forked_from_digest is None and org in members
            ):
                continue
            else:
                refusal = (
                    f"{org}/{name} belongs to another author: publish under an org of "
                    f"yours, or ask an owner of {org!r} to add you"
                )
        else:
            if org not in claimed:
                # A fork kept in its parent's org lands without claiming it.
                if fork:
                    continue
                if org == user_id:
                    refusal = (
                        await _claim(session, user_id, org, admin)
                        if claim
                        else await _claim_refusal(session, user_id, org, admin)
                    )
                    if refusal is None:
                        claimed.add(org)
                        members.add(org)
                else:
                    refusal = _missing_org_refusal(org)
            elif not admin and org not in members:
                refusal = (
                    f"{org!r} is an organization you are not a member of: publish "
                    "under one of yours, or ask an owner to add you"
                )
        if refusal is not None:
            refusals[index] = refusal
            break
    return refusals


async def fork_org(session: AsyncSession, user_id: str, parent_org: str) -> str:
    """The org a fork lands in when none is chosen: its parent's when the user may
    publish there (unclaimed, member or admin), else the user's own id."""
    if (
        await session.get(Org, parent_org) is None
        or await _is_admin(session, user_id)
        or await is_member(session, user_id, parent_org)
    ):
        return parent_org
    return user_id


async def _members_by_org(
    session: AsyncSession, orgs: Sequence[Org]
) -> dict[str, list[OrgMemberView]]:
    """Each org's members, named ones first and GitHub-linked ones after, in one query
    per kind however many orgs are asked."""
    # Keyed by name, the orgs primary key, so no two listed orgs share a key.
    by_org: dict[str, list[OrgMemberView]] = {org.name: [] for org in orgs}
    if not by_org:
        return by_org
    named = (
        await session.execute(
            sa.select(
                OrgMember.org,
                OrgMember.role,
                User.user_id,
                User.display_name,
                User.email,
            )
            .join(User, User.user_id == OrgMember.user_id)
            .where(OrgMember.org == sa.any_(text_array(by_org)))
            .order_by(
                OrgMember.org.collate("C"),
                OrgMember.role.desc(),
                User.user_id.collate("C"),
            )
        )
    ).all()
    for row in named:
        by_org[row.org].append(
            OrgMemberView(row.user_id, row.display_name, row.email, row.role, False)
        )
    linked_orgs = [org.name for org in orgs if org.github_installation_id is not None]
    if linked_orgs:
        seen = {
            name: {member.user_id for member in by_org[name]} for name in linked_orgs
        }
        linked = (
            await session.execute(
                sa.select(
                    Org.name.collate("C").label("org"),
                    User.user_id.collate("C").label("user_id"),
                    User.display_name,
                    User.email,
                )
                .select_from(User)
                .join(
                    GithubInstallationGrant,
                    GithubInstallationGrant.user_id == User.user_id,
                )
                # _fresh_github_grant equates the grant's installation with the
                # org's, so that equality is the join condition Postgres plans on.
                .join(Org, Org.name == sa.any_(text_array(linked_orgs)))
                .where(_fresh_github_grant())
                .distinct()
                .order_by(Org.name.collate("C"), User.user_id.collate("C"))
            )
        ).all()
        for grant in linked:
            if grant.user_id not in seen[grant.org]:
                by_org[grant.org].append(
                    OrgMemberView(
                        grant.user_id, grant.display_name, grant.email, "member", True
                    )
                )
    return by_org


async def _members(session: AsyncSession, org: Org) -> list[OrgMemberView]:
    """One org's members, through the list's queries."""
    return (await _members_by_org(session, [org]))[org.name]


def _present(org: Org, members: list[OrgMemberView], user_id: str) -> OrgView:
    """The org as its member *user_id* sees it; each email reaches only its account."""
    members = [
        member if member.user_id == user_id else replace(member, email=None)
        for member in members
    ]
    role = next((m.role for m in members if m.user_id == user_id), "member")
    return OrgView(org.name, org.display_name, org.github_login, role, members)


async def _view(session: AsyncSession, org: Org, user_id: str) -> OrgView:
    """One org as *user_id* sees it."""
    return _present(org, await _members(session, org), user_id)


async def list_orgs(session: AsyncSession, user_id: str) -> list[OrgView]:
    """Every org the user belongs to, by name."""
    rows = (
        await session.scalars(
            sa.select(Org)
            .where(
                sa.or_(
                    sa.exists().where(
                        OrgMember.org == Org.name, OrgMember.user_id == user_id
                    ),
                    _github_member_clause(user_id),
                )
            )
            .order_by(Org.name.collate("C"))
        )
    ).all()
    members = await _members_by_org(session, rows)
    return [_present(org, members[org.name], user_id) for org in rows]


async def github_organizations(session: AsyncSession, user_id: str) -> list[str]:
    """The GitHub Organization logins the user's recent installation grants name."""
    return list(
        (
            await session.scalars(
                sa.select(
                    GithubInstallationGrant.account_login.collate("C").label(
                        "account_login"
                    )
                )
                .where(
                    GithubInstallationGrant.user_id == user_id,
                    GithubInstallationGrant.account_type == "Organization",
                    GithubInstallationGrant.verified_at
                    > sa.func.now() - GITHUB_MEMBERSHIP_LIFETIME,
                )
                .distinct()
                .order_by(GithubInstallationGrant.account_login.collate("C"))
            )
        ).all()
    )


async def _owned(session: AsyncSession, user_id: str, org: str) -> Org:
    """The org, locked for a change, when the user is one of its owners."""
    await _lock_org(session, org)
    row = await session.get(Org, org)
    if row is None or not await is_member(session, user_id, org):
        raise OrgNotFound(f"no org {org!r}")
    role = await session.scalar(
        sa.select(OrgMember.role).where(
            OrgMember.org == org, OrgMember.user_id == user_id
        )
    )
    if role != "owner":
        raise OrgRefused(f"only an owner of {org!r} may change it")
    return row


async def create_org(
    session: AsyncSession, user_id: str, name: str, display_name: str | None
) -> OrgView:
    """Claim an unused org name for the user under Settings or `POST /orgs`."""
    await _lock_org(session, name)
    if await session.get(Org, name) is not None:
        raise OrgRefused(f"org {name!r} is already taken")
    reason = await _claim(session, user_id, name, await _is_admin(session, user_id))
    if reason is not None:
        raise OrgRefused(reason)
    org = await session.get(Org, name)
    assert org is not None
    org.display_name = display_name
    await session.flush()
    return await _view(session, org, user_id)


async def add_member(
    session: AsyncSession, user_id: str, org: str, email: str
) -> OrgView:
    """Add the user registered with *email* as a member; an owner's act."""
    row = await _owned(session, user_id, org)
    matches = (
        await session.scalars(
            sa.select(User.user_id).where(
                sa.func.lower(User.email) == email.lower(),
                can_sign_in(),
            )
        )
    ).all()
    if not matches:
        closed = (
            await session.scalars(
                sa.select(User.user_id)
                .where(sa.func.lower(User.email) == email.lower())
                .limit(1)
            )
        ).all()
        if closed:
            raise OrgRefused(f"{email} cannot sign in")
        raise OrgRefused(f"nobody has signed in with {email}")
    if len(matches) > 1:
        raise OrgRefused(f"more than one account uses {email}; ask them for another")
    added = matches[0]
    await session.execute(
        pg_insert(OrgMember)
        .values(org=org, user_id=added, role="member", added_by=user_id)
        .on_conflict_do_nothing()
    )
    await session.flush()
    return await _view(session, row, user_id)


async def remove_member(
    session: AsyncSession, user_id: str, org: str, member_id: str
) -> OrgView:
    """Remove a named member; an owner's act, which never leaves the org ownerless."""
    # Review note (PR 811): there is no owner promotion or admin override yet; the
    # principal chose to leave that out. A removed member's open draft still reserves
    # its name, as any abandoned draft always has.
    row = await _owned(session, user_id, org)
    owners = set(
        (
            await session.scalars(
                sa.select(OrgMember.user_id).where(
                    OrgMember.org == org, OrgMember.role == "owner"
                )
            )
        ).all()
    )
    if owners == {member_id}:
        raise OrgRefused(f"{org!r} needs another owner before its last one leaves")
    await session.execute(
        sa.delete(OrgMember).where(OrgMember.org == org, OrgMember.user_id == member_id)
    )
    await session.flush()
    return await _view(session, row, user_id)


async def link_github(
    session: AsyncSession, user_id: str, org: str, github_login: str | None
) -> OrgView:
    """Link the org to a GitHub Organization in the owner's own grants, or unlink it."""
    row = await _owned(session, user_id, org)
    installation_id = None
    if github_login is not None:
        found = (
            await session.execute(
                sa.select(
                    GithubInstallationGrant.account_login,
                    GithubInstallationGrant.installation_id,
                ).where(
                    GithubInstallationGrant.user_id == user_id,
                    GithubInstallationGrant.account_type == "Organization",
                    sa.func.lower(GithubInstallationGrant.account_login)
                    == github_login.lower(),
                    GithubInstallationGrant.verified_at
                    > sa.func.now() - GITHUB_MEMBERSHIP_LIFETIME,
                )
            )
        ).first()
        if found is None:
            raise OrgRefused(
                f"connect GitHub first: none of your installations is on {github_login}"
            )
        github_login, installation_id = found
    row.github_login = github_login
    row.github_installation_id = installation_id
    await session.flush()
    return await _view(session, row, user_id)

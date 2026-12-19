"""Billing organization membership: an owner always remains, and who may change it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import nullcontext, suppress
from datetime import UTC, datetime
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import UUID

import httpx
import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from ge_api.db.tables import OrganizationInvitation, User
from ge_api.deps import require_session
from ge_api.routers import organizations as routes
from ge_api.schemas import OrganizationInvitationCreate
from ge_api.services import organizations
from ge_api.services.identity import (
    DatabasePrincipalRepository,
    join_invited_organizations,
)
from ge_api.services.workos_invitations import WorkOSInvitations
from ge_api.services.workos_users import WorkOSUser
from ge_core.ports.identity import OrganizationKind, OrganizationRole, Principal, Role

ORGANIZATION = UUID(int=1)
INVITATION = UUID(int=2)
OWNER, MEMBER = OrganizationRole.OWNER, OrganizationRole.MEMBER

type Change = Callable[[Any], Awaitable[object]]


@pytest.fixture(autouse=True)
def board_keys() -> Iterator[AsyncMock]:
    """The board-key lock a removal takes, which these sessions cannot hold."""
    with patch.object(organizations, "lock_board_keys", AsyncMock()) as lock:
        yield lock


class _Books:
    """One organization's committed members, and the lock on its row."""

    def __init__(
        self, kind: OrganizationKind = OrganizationKind.SHARED, **members: Any
    ) -> None:
        """Start from *members*, each a user id and role."""
        self.kind = kind
        self.members: dict[str, OrganizationRole] = members
        self.invited: set[str] = set()
        #: Who is accepting their invitation, ahead of the next lock on it.
        self.joining: dict[str, OrganizationRole] = {}
        self.row = asyncio.Lock()


# Review finding (these pass with the lock or `can_sign_in` gone) does not hold: without
# the lock the two-at-once test fails, and another test reads the owner check's SQL.
class _Transaction:
    """A READ COMMITTED session: reads see commits, its own writes land at commit."""

    def __init__(self, books: _Books) -> None:
        """Open on *books* holding no lock."""
        self.books = books
        self.writes: list[tuple[str, OrganizationRole | None]] = []
        self.withdraws = False
        self.holds_row = False

    async def scalar(self, statement: Any) -> Any:
        """Answer one read, waiting for the row lock when the read asks for it."""
        await asyncio.sleep(0)
        if statement._for_update_arg is not None and not self.holds_row:
            await self.books.row.acquire()
            self.holds_row = True
        params = statement.compile(dialect=postgresql.dialect()).params
        match statement.column_descriptions[0]["name"]:
            case "kind":
                return self.books.kind
            case "role":
                return self.books.members.get(params["user_id_1"])
        others = [
            role
            for user, role in self.books.members.items()
            if user != params["user_id_1"]
        ]
        return OWNER in others if "role_1" in params else bool(others)

    async def execute(self, statement: Any) -> None:
        """Hold a write until commit, or lock the invitations once a join is done."""
        await asyncio.sleep(0)
        if isinstance(statement, sa.Select):
            locks = statement._for_update_arg is not None
            (read,) = statement.column_descriptions
            if locks and read["entity"] is OrganizationInvitation:
                self.books.members |= self.books.joining
                self.books.invited -= set(self.books.joining)
            return
        if statement.entity_description["entity"] is OrganizationInvitation:
            self.withdraws = True
            return
        params = statement.compile(dialect=postgresql.dialect()).params
        self.writes.append((params["user_id_1"], params.get("role")))

    def close(self, *, commit: bool) -> None:
        """Apply the writes on commit, then let the next transaction have the row."""
        for user, role in self.writes if commit else ():
            if role is None:
                self.books.members.pop(user, None)
            else:
                self.books.members[user] = role
        if commit and self.withdraws:
            self.books.invited.clear()
        if self.holds_row:
            self.books.row.release()


async def _request(books: _Books, change: Change) -> None:
    """Run one change in its own transaction, as a request does."""
    transaction = _Transaction(books)
    done = False
    try:
        await change(transaction)
        done = True
    finally:
        transaction.close(commit=done)


def _remove(caller: str, member: str) -> Change:
    """*caller* removes *member*, or leaves when they are the same."""
    return lambda session: organizations.remove_member(
        session, caller, ORGANIZATION, member
    )


def _set_role(caller: str, member: str, role: OrganizationRole) -> Change:
    """*caller* gives *member* that role."""
    return lambda session: organizations.set_member_role(
        session, caller, ORGANIZATION, member, role
    )


@pytest.mark.parametrize(
    ("first", "second", "refusal"),
    [
        pytest.param(
            _remove("ann", "ann"),
            _remove("bob", "bob"),
            "OrganizationRefused",
            id="both leave",
        ),
        pytest.param(
            _remove("ann", "bob"),
            _remove("bob", "ann"),
            "OrganizationNotFound",
            id="each removes the other",
        ),
        pytest.param(
            _set_role("ann", "ann", MEMBER),
            _set_role("bob", "bob", MEMBER),
            "OrganizationRefused",
            id="both step down",
        ),
    ],
)
async def test_two_owners_acting_at_once_leave_one_owner(
    first: Change, second: Change, refusal: str
) -> None:
    """The second change waits for the first, then is judged on what it left."""
    books = _Books(ann=OWNER, bob=OWNER, cat=MEMBER)

    done, refused = await asyncio.gather(
        _request(books, first), _request(books, second), return_exceptions=True
    )

    assert done is None
    assert type(refused).__name__ == refusal
    assert list(books.members.values()).count(OWNER) == 1


async def test_an_only_member_leaves_and_their_invitations_are_withdrawn() -> None:
    """Nobody is left to join, since they would have no owner."""
    books = _Books(ann=OWNER)
    books.invited = {"dan", "eve"}

    await _request(books, _remove("ann", "ann"))

    assert (books.members, books.invited) == ({}, set())


async def test_an_only_member_cannot_stop_being_its_owner() -> None:
    """They may leave, but not stay on as a plain member."""
    books = _Books(ann=OWNER)

    with pytest.raises(organizations.OrganizationRefused, match="at least one owner"):
        await _request(books, _set_role("ann", "ann", MEMBER))


@pytest.mark.parametrize("joins_as", [MEMBER, OWNER])
async def test_someone_joining_as_an_only_member_leaves_gets_an_owner(
    joins_as: OrganizationRole,
) -> None:
    """The owner waits for the join, then may leave only if the newcomer is an owner."""
    books = _Books(ann=OWNER)
    books.invited, books.joining = {"dan", "eve"}, {"eve": joins_as}
    refused = pytest.raises(
        organizations.OrganizationRefused, match="at least one owner"
    )

    with refused if joins_as is MEMBER else nullcontext():
        await _request(books, _remove("ann", "ann"))

    assert OWNER in books.members.values()
    assert ("ann" in books.members) is (joins_as is MEMBER)
    assert books.invited == {"dan"}


_CHANGES = {
    "remove": _remove("ann", "bob"),
    "role": _set_role("ann", "bob", OWNER),
    "invite": lambda session: organizations.invite(
        session, "ann", ORGANIZATION, "eve@example.com", MEMBER
    ),
    "revoke": lambda session: organizations.revoke_invitation(
        session, "ann", ORGANIZATION, INVITATION
    ),
}


@pytest.mark.parametrize("change", _CHANGES.values(), ids=_CHANGES)
@pytest.mark.parametrize(
    ("kind", "caller", "refusal"),
    [
        (OrganizationKind.PERSONAL, OWNER, organizations.OrganizationRefused),
        (OrganizationKind.INTERNAL, OWNER, organizations.OrganizationRefused),
        (OrganizationKind.SHARED, MEMBER, organizations.OrganizationRefused),
        (OrganizationKind.SHARED, None, organizations.OrganizationNotFound),
    ],
)
async def test_only_an_owner_changes_a_shared_organization(
    kind: OrganizationKind,
    caller: OrganizationRole | None,
    refusal: type[Exception],
    change: Change,
) -> None:
    """Other kinds and plain members are refused, and an outsider finds nothing."""
    members = {"bob": MEMBER, "cat": OWNER} | ({"ann": caller} if caller else {})
    books = _Books(kind, **members)

    with pytest.raises(refusal):
        await _request(books, change)

    assert books.members == members


async def test_a_member_may_leave_and_an_outsider_reads_nothing() -> None:
    """Leaving needs no owner; the member list needs membership."""
    books = _Books(ann=OWNER, bob=MEMBER)

    await _request(books, _remove("bob", "bob"))

    assert books.members == {"ann": OWNER}
    with pytest.raises(organizations.OrganizationNotFound):
        await _request(
            books, lambda s: organizations.list_members(s, "bob", ORGANIZATION)
        )


def _sql(statement: Any) -> str:
    """A statement as PostgreSQL text with its values inlined, on one line."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


@pytest.mark.parametrize("role", list(Role))
async def test_the_internal_organization_is_listed_by_role(role: Role) -> None:
    """A dev needs no member row, and one left from before a demotion shows nothing."""
    session = AsyncMock()
    session.execute.return_value = []

    await routes.read_organizations(session, _person(role))

    sql = _sql(session.execute.await_args_list[0].args[0])
    joined = "organization_members.user_id = 'ann' WHERE "
    member = (
        "organizations.kind != 'internal' AND organization_members.role IS NOT NULL"
    )
    by_role = " OR organizations.kind = 'internal'"
    assert joined + member in sql
    assert (joined + member + by_role in sql) is (role in (Role.ADMIN, Role.DEV))


async def test_nobody_lists_the_internal_organizations_members() -> None:
    """Its member rows are not kept current, so they do not say who is in it."""
    books = _Books(OrganizationKind.INTERNAL, ann=OWNER)

    with pytest.raises(organizations.OrganizationNotFound):
        await _request(
            books, lambda s: organizations.list_members(s, "ann", ORGANIZATION)
        )


async def test_an_owner_who_cannot_sign_in_does_not_count() -> None:
    """The remaining owner must be active and not deleted at the provider."""
    session = AsyncMock()
    session.scalar.side_effect = [OrganizationKind.SHARED, OWNER, OWNER, True, False]

    with pytest.raises(organizations.OrganizationRefused, match="at least one owner"):
        await organizations.remove_member(session, "ann", ORGANIZATION, "ann")

    sql = _sql(session.scalar.await_args.args[0])
    assert "organization_members.user_id != 'ann'" in sql
    assert "organization_members.role = 'owner'" in sql
    assert "users.is_active IS true" in sql
    assert "NOT (EXISTS (SELECT * FROM identities, identity_deletions" in sql


#: A sign-in that joins holds the account first; any other join must, or they deadlock.
_LOCKS_ANN = (
    "SELECT users.user_id FROM users WHERE users.user_id = 'ann' FOR NO KEY UPDATE"
)


async def test_creating_an_organization_locks_the_account_first() -> None:
    """The account is held before the membership, whose new key is stored on it."""
    session = AsyncMock()

    await organizations.create_organization(session, "ann", "Acme")

    lock, *inserts = (_sql(call.args[0]) for call in session.execute.await_args_list)
    assert lock == _LOCKS_ANN
    assert [sql.split(" (")[0] for sql in inserts] == [
        "INSERT INTO organizations",
        "INSERT INTO organization_members",
    ]


async def test_a_removal_locks_board_keys_before_it_writes(
    board_keys: AsyncMock,
) -> None:
    """A board key write under way commits first, so the removal drops its key too."""
    transaction = _Transaction(_Books(ann=OWNER, bob=MEMBER))
    written: list[list[Any]] = []
    board_keys.side_effect = lambda session: written.append(list(session.writes))

    await _remove("ann", "bob")(transaction)

    assert written == [[]]
    assert transaction.writes == [("bob", None)]


async def test_joining_claims_that_emails_rows() -> None:
    """A join deletes the invitation it uses and keeps a role already held."""
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.all.return_value = [(ORGANIZATION, OWNER)]

    joined = await join_invited_organizations(
        session, "ann", "ann@example.com", invitation_id=INVITATION
    )

    lock, claim, insert = (call.args[0] for call in session.execute.await_args_list)
    assert joined == [ORGANIZATION]
    assert _sql(lock) == _LOCKS_ANN
    assert _sql(claim).startswith(
        "DELETE FROM organization_invitations"
        " WHERE organization_invitations.email = 'ann@example.com'"
    )
    assert f"invitation_id = '{INVITATION}'" in _sql(claim)
    assert f"VALUES ('{ORGANIZATION}', 'ann', 'owner')" in _sql(insert)
    assert _sql(insert).endswith("ON CONFLICT (organization_id, user_id) DO NOTHING")


def _owner_session() -> AsyncMock:
    """Ann's session as an owner of a shared organization; it finds no invitation."""
    session = AsyncMock()
    found = {"kind": OrganizationKind.SHARED, "role": OWNER}

    def scalar(statement: Any) -> Any:
        """Ann's organization and role, or the invitation an insert returns."""
        if isinstance(statement, sa.Select):
            return found.get(statement.column_descriptions[0]["name"])
        return OrganizationInvitation(
            invitation_id=INVITATION,
            email="eve@example.com",
            role=MEMBER,
            created_at=datetime.now(UTC),
        )

    session.scalar.side_effect = scalar
    for read in (session.scalars, session.execute):
        read.return_value = MagicMock(all=lambda: [])
    return session


def _on_invitations(session: AsyncMock) -> list[Any]:
    """The statements a session ran on invitations, in order."""
    ran = (each.args[0] for each in session.method_calls if each.args)
    return [each for each in ran if "organization_invitations" in str(each)]


_SEVEN_DAYS_AGO = "now() - make_interval(secs=>604800.0)"
_USES: dict[str, Change] = {
    "accepting": lambda session: join_invited_organizations(
        session, "ann", "ann@example.com", invitation_id=INVITATION
    ),
    "declining": lambda session: organizations.decline_invitation(
        session, INVITATION, "ann@example.com"
    ),
    "the check before accepting": lambda session: organizations.check_invitation(
        session, "ann", INVITATION
    ),
    "the person's list": lambda session: organizations.list_organizations(
        session, "ann", internal=False
    ),
    "the members' list": lambda session: organizations.list_members(
        session, "ann", ORGANIZATION
    ),
    "the check before inviting": lambda session: organizations.check_invite(
        session, "ann", ORGANIZATION, "eve@example.com"
    ),
}


@pytest.mark.parametrize("use", _USES.values(), ids=_USES)
async def test_an_invitation_counts_for_seven_days(use: Change) -> None:
    """Every read of one, and the claim that joins, leaves out an expired one."""
    session = _owner_session()

    with suppress(organizations.OrganizationNotFound):
        await use(session)

    statements = [_sql(each) for each in _on_invitations(session)]
    assert statements
    for sql in statements:
        assert f"organization_invitations.created_at > {_SEVEN_DAYS_AGO}" in sql


async def test_inviting_again_replaces_only_an_expired_invitation() -> None:
    """The old row would refuse the new invitation, and a live one still has to."""
    session = _owner_session()

    await organizations.invite(session, "ann", ORGANIZATION, "eve@example.com", MEMBER)

    cleared, invited = _on_invitations(session)
    assert _sql(cleared) == (
        "DELETE FROM organization_invitations"
        f" WHERE organization_invitations.organization_id = '{ORGANIZATION}'"
        " AND organization_invitations.email = 'eve@example.com'"
        f" AND organization_invitations.created_at <= {_SEVEN_DAYS_AGO}"
    )
    assert isinstance(invited, sa.Insert)


async def test_inviting_reads_membership_again_after_its_insert() -> None:
    """Someone who joined after `check_invite`, by an accept the insert waited on or
    one already committed, is refused, so no invitation is left for a member."""
    session = _owner_session()
    session.scalars.return_value = MagicMock(all=lambda: [True])

    with pytest.raises(
        organizations.OrganizationRefused, match="that person is already a member"
    ):
        await organizations.invite(
            session, "ann", ORGANIZATION, "eve@example.com", MEMBER
        )

    ran = [each.args[0] for each in session.method_calls if each.args]
    inserted = next(i for i, each in enumerate(ran) if isinstance(each, sa.Insert))
    reads = [i for i, each in enumerate(ran) if "lower(users.email)" in str(each)]
    assert reads and min(reads) > inserted


async def _first_sign_in(
    join: AsyncMock, states: list[str | None], *, email_verified: bool
) -> tuple[object, MagicMock]:
    """Who Ann's sign-in resolves to, and its session; *join* replaces the join."""
    token_email = "token@example.com"
    account = User(
        user_id="ann", role=Role.CONTRIBUTOR, is_active=True, email=token_email
    )
    profile = WorkOSUser(
        id="user_ann", email="Ann@Example.com", email_verified=email_verified
    )
    session, sessions = MagicMock(), MagicMock()
    session.get = AsyncMock(return_value=account)
    sessions.return_value.__aenter__.return_value = session
    sessions.return_value.__aexit__.return_value = False
    session.begin.return_value.__aexit__.return_value = False
    repository = DatabasePrincipalRepository(
        sessions, workos_users=MagicMock(get=AsyncMock(return_value=profile))
    )

    with (
        patch.multiple(
            "ge_api.services.identity",
            identity_lock=AsyncMock(),
            lock_user_identities=AsyncMock(),
            claim_profile_lookup=AsyncMock(return_value=True),
            apply_workos_profile=AsyncMock(),
            join_invited_organizations=join,
            _identity_state=AsyncMock(side_effect=[(each, False) for each in states]),
            _create_identity=AsyncMock(return_value=account),
            _account_with_principal=AsyncMock(return_value=(account, MagicMock())),
        ),
        patch.object(repository, "locked_principal", AsyncMock(return_value="ann")),
    ):
        signed_in = await repository.resolve(
            "oidc:workos", "user_ann", email=token_email
        )
    return signed_in, session


async def test_a_first_sign_in_joins_nothing() -> None:
    """A new account with a verified email and an invitation waiting still joins none.

    They accept it in Settings, so a stranger's invitation never pulls them in."""
    join = AsyncMock()

    signed_in, _ = await _first_sign_in(join, [None, None, "ann"], email_verified=True)

    assert signed_in == "ann"
    join.assert_not_awaited()


def _workos_answer(session: AsyncMock, answer: object) -> AsyncMock:
    """A WorkOS call that fails unless *session* had just released its connection."""

    async def reply(*_: object) -> object:
        """Answer, once the database connection is back in the pool."""
        assert session.mock_calls[-1:] == [call.commit()]
        return answer

    return AsyncMock(side_effect=reply)


def _person(role: Role = Role.CONTRIBUTOR) -> Principal:
    """The signed-in caller, ann."""
    return Principal(user_id="ann", role=role)


@pytest.mark.parametrize("email", ["not-an-email", "bob@", "@example.com", "a b@x.io"])
def test_an_invitation_needs_a_name_an_at_and_a_domain(email: str) -> None:
    """With no account check left, a mistyped address is refused before it is stored."""
    with pytest.raises(ValidationError) as refused:
        OrganizationInvitationCreate(email=email, role=MEMBER)
    # The page shows this message as written, so it carries no "Value error, " prefix.
    assert [each["msg"] for each in refused.value.errors()] == [
        "needs a name, an @ and a domain"
    ]

    kept = OrganizationInvitationCreate(email=" Eve@Example.com ", role=MEMBER)
    assert kept.email == "eve@example.com"


@pytest.mark.parametrize(
    ("role", "account", "pending", "sent"),
    [
        pytest.param(Role.CONTRIBUTOR, True, False, 0, id="has an account"),
        pytest.param(Role.DEV, False, False, 0, id="no account"),
        pytest.param(Role.ADMIN, False, False, 1, id="platform owner"),
        pytest.param(Role.ADMIN, False, True, 0, id="already sent"),
    ],
)
async def test_any_owner_invites_any_email_and_only_the_platform_owner_sends_workos(
    role: Role, account: bool, pending: bool, sent: int
) -> None:
    """Every invite is stored alike, so nobody learns if an email has an account.

    WorkOS emails a sign-up only for the platform owner, and once."""
    session, invited = AsyncMock(), AsyncMock()
    client = MagicMock(send=_workos_answer(session, MagicMock()))
    state = SimpleNamespace(workos_invitations=client)
    body = OrganizationInvitationCreate(email=" Eve@Example.com ", role=MEMBER)

    with (
        patch.object(
            organizations, "check_invite", AsyncMock(return_value=account)
        ) as check,
        patch.object(organizations, "invite", invited),
        patch.object(routes, "invitation_pending", AsyncMock(return_value=pending)),
        patch.object(routes, "store_invitation", AsyncMock()) as stored,
    ):
        await routes.invite_to_organization(
            ORGANIZATION,
            body,
            SimpleNamespace(app=SimpleNamespace(state=state)),  # type: ignore[arg-type]
            session,
            _person(role),
            MagicMock(),
            MagicMock(),
        )

    check.assert_awaited_once_with(session, "ann", ORGANIZATION, "eve@example.com")
    assert client.send.await_count == stored.await_count == sent
    invited.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "refusal", "error"),
    [
        (400, {"message": "User already exists."}, None),
        (400, {"code": "user_already_exists", "message": "Account exists"}, None),
        (
            400,
            {"code": "email_already_invited", "message": "User already exists."},
            400,
        ),
        (
            422,
            {
                "code": "invalid_request_parameters",
                "message": "Validation failed",
                "errors": [
                    {"code": "email_required", "message": "User already exists."}
                ],
            },
            400,
        ),
        (400, {"message": "User already exists elsewhere."}, 400),
        (503, {"code": "user_already_exists"}, 503),
    ],
)
async def test_existing_workos_user_needs_no_signup_to_be_invited(
    status: int, refusal: dict[str, object], error: int | None
) -> None:
    """An existing sign-in skips the People write. Other failures stop both writes."""
    session, invited, stored = AsyncMock(), AsyncMock(), AsyncMock()

    def respond(request: httpx.Request) -> httpx.Response:
        """Refuse the sign-up after the route has released its connection."""
        session.commit.assert_awaited_once()
        assert request.content == b'{"email":"eve@example.com"}'
        return httpx.Response(status, json=refusal)

    client = WorkOSInvitations("test", transport=httpx.MockTransport(respond))
    state = SimpleNamespace(workos_invitations=client)
    with (
        patch.object(organizations, "check_invite", AsyncMock(return_value=False)),
        patch.object(organizations, "invite", invited),
        patch.object(routes, "invitation_pending", AsyncMock(return_value=False)),
        patch.object(routes, "store_invitation", stored),
        pytest.raises(HTTPException) if error else nullcontext() as raised,
    ):
        await routes.invite_to_organization(
            ORGANIZATION,
            OrganizationInvitationCreate(email=" Eve@Example.com ", role=MEMBER),
            SimpleNamespace(app=SimpleNamespace(state=state)),  # type: ignore[arg-type]
            session,
            _person(Role.ADMIN),
            MagicMock(),
            MagicMock(),
        )

    stored.assert_not_awaited()
    session.commit.assert_awaited_once()
    if raised is not None:
        assert raised.value.status_code == error
        invited.assert_not_awaited()
    else:
        invited.assert_awaited_once_with(
            session, "ann", ORGANIZATION, "eve@example.com", MEMBER
        )


@pytest.mark.parametrize(
    ("profile", "joined", "code"),
    [
        pytest.param(None, [], 503, id="WorkOS down"),
        pytest.param({"email_verified": False}, [ORGANIZATION], 403, id="unverified"),
        pytest.param({"email_verified": True}, [], 404, id="not theirs"),
    ],
)
async def test_accepting_needs_an_email_workos_verifies_now(
    profile: dict[str, bool] | None, joined: list[UUID], code: int
) -> None:
    """Nothing is joined unless WorkOS answers that the invited email is verified."""
    user = (
        WorkOSUser(
            id="user_ann",
            email="Ann@Example.com",
            email_verified=profile["email_verified"],
        )
        if profile
        else None
    )
    session = AsyncMock()
    session.scalar.return_value = "user_ann"
    workos = MagicMock(provider="oidc:workos", get=_workos_answer(session, user))
    join = AsyncMock(return_value=joined)

    with (
        patch.object(organizations, "join_invited_organizations", join),
        pytest.raises(HTTPException) as refusal,
    ):
        await routes.accept_organization_invitation(
            INVITATION, session, _person(), workos
        )

    assert refusal.value.status_code == code
    workos.get.assert_awaited_once_with("oidc:workos", "user_ann")
    assert [call.args[1:] for call in join.await_args_list] == (
        [("ann", "ann@example.com")] if code == 404 else []
    )


async def test_an_invitation_that_does_not_exist_never_reaches_workos() -> None:
    """A made-up invitation id is a 404 that costs no WorkOS request."""
    session = AsyncMock()
    session.scalar.side_effect = lambda statement: (
        None if "organization_invitations" in str(statement) else "user_ann"
    )
    workos = MagicMock(provider="oidc:workos", get=AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as refusal:
        await routes.accept_organization_invitation(
            INVITATION, session, _person(), workos
        )

    assert refusal.value.status_code == 404
    workos.get.assert_not_awaited()


async def test_an_invitation_to_someone_else_never_reaches_workos() -> None:
    """A real invitation to another email is a 404 that costs no WorkOS request."""

    def stored(statement: Any) -> Any:
        """The invitation is pending, and its email is not the caller's."""
        query = statement.compile()
        if "organization_invitations" not in str(query):
            return "user_ann"
        mine = "lower(users.email)" in str(query) and "ann" in query.params.values()
        return not mine

    session = AsyncMock()
    session.scalar.side_effect = stored
    workos = MagicMock(provider="oidc:workos", get=AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as refusal:
        await routes.accept_organization_invitation(
            INVITATION, session, _person(), workos
        )

    assert refusal.value.status_code == 404
    workos.get.assert_not_awaited()


@pytest.mark.parametrize(
    ("profile", "gone", "code"),
    [
        pytest.param(None, False, 503, id="WorkOS down"),
        pytest.param({"email_verified": False}, False, 403, id="unverified"),
        pytest.param({"email_verified": True}, True, 404, id="not theirs"),
        pytest.param({"email_verified": True}, False, None, id="declined"),
    ],
)
async def test_declining_needs_an_email_workos_verifies_now(
    profile: dict[str, bool] | None, gone: bool, code: int | None
) -> None:
    """Only the email WorkOS verifies at that moment can turn an invitation down."""
    user = (
        WorkOSUser(
            id="user_ann",
            email="Ann@Example.com",
            email_verified=profile["email_verified"],
        )
        if profile
        else None
    )
    session = AsyncMock()
    session.scalar.return_value = "user_ann"
    workos = MagicMock(provider="oidc:workos", get=_workos_answer(session, user))
    missing = organizations.OrganizationNotFound("no such invitation")
    decline = AsyncMock(side_effect=missing if gone else None)

    with (
        patch.object(organizations, "decline_invitation", decline),
        pytest.raises(HTTPException) if code else nullcontext() as refusal,
    ):
        await routes.decline_organization_invitation(
            INVITATION, session, _person(), workos
        )

    assert (refusal.value.status_code if refusal else None) == code
    assert [call.args[1:] for call in decline.await_args_list] == (
        [(INVITATION, "ann@example.com")]
        if profile and profile["email_verified"]
        else []
    )


async def test_declining_deletes_only_that_open_invitation_to_the_verified_email() -> (
    None
):
    """It joins nothing; a row gone, expired or to another email is a 404."""
    session = AsyncMock()
    session.scalar.return_value = None

    with pytest.raises(organizations.OrganizationNotFound):
        await organizations.decline_invitation(session, INVITATION, "ann@example.com")

    (declined,) = (each.args[0] for each in session.scalar.await_args_list)
    assert _sql(declined).startswith(
        "DELETE FROM organization_invitations"
        " WHERE organization_invitations.email = 'ann@example.com'"
        f" AND organization_invitations.invitation_id = '{INVITATION}'"
    )
    session.execute.assert_not_awaited()


async def test_a_received_invitation_names_who_sent_it() -> None:
    """The person invited sees the sender's name beside the organization's."""
    session = AsyncMock()

    await organizations.list_organizations(session, "ann", internal=False)

    received = _sql(session.execute.await_args.args[0])
    assert "inviter.display_name AS invited_by_name" in received
    assert (
        "JOIN users AS inviter"
        " ON inviter.user_id = organization_invitations.invited_by" in received
    )


async def test_the_list_and_accept_pick_the_same_invitations() -> None:
    """In both, an invitation is the caller's when it is to their stored email."""
    session = AsyncMock()

    await organizations.list_organizations(session, "ann", internal=False)
    await organizations.check_invitation(session, "ann", INVITATION)

    to_ann = "invitations.email = lower(users.email) AND users.user_id = 'ann'"
    for read in (session.execute.await_args, session.scalar.await_args):
        assert to_ann in _sql(read.args[0])


@pytest.mark.parametrize("route", routes.router.routes, ids=lambda each: each.name)
def test_every_route_takes_a_browser_session(route: Any) -> None:
    """An API key cannot read or change who is in an organization."""
    assert require_session in {each.call for each in route.dependant.dependencies}


def test_the_migration_creates_the_mapped_table() -> None:
    """The migration's columns, check and unique index are the model's."""
    path = (
        Path(__file__).resolve().parents[1]
        / "migrations/versions/20261207_organization_invitations.py"
    )
    spec = spec_from_file_location("organization_invitations", path)
    assert spec is not None and spec.loader is not None
    migration = module_from_spec(spec)
    spec.loader.exec_module(migration)
    table: Any = OrganizationInvitation.__table__
    with patch.object(migration, "op", MagicMock(f=lambda name: name)) as op:
        migration.upgrade()

    created = op.create_table.call_args.args[1:]
    columns = [each for each in created if isinstance(each, sa.Column)]
    (check,) = (each for each in created if isinstance(each, sa.CheckConstraint))
    (model_check,) = (
        each for each in table.constraints if isinstance(each, sa.CheckConstraint)
    )
    (index,) = table.indexes
    assert [(c.name, c.nullable, c.primary_key) for c in columns] == [
        (c.name, c.nullable, c.primary_key) for c in table.columns
    ]
    assert (check.name, str(check.sqltext)) == (
        model_check.name,
        str(model_check.sqltext),
    )
    op.create_index.assert_called_once_with(
        index.name, table.name, [each.name for each in index.columns], unique=True
    )

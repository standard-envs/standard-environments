"""Org naming, claiming, membership and owner edits, run against a mocked session."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Org, User
from ge_api.services import orgs
from ge_core.models.task import TaskProvenance

USER = "alice"
FORK = "sha256:" + "ab" * 32
REFERENCE = TaskProvenance.BENCHMARK_REFERENCE
ORDINARY = next(each for each in TaskProvenance if each is not REFERENCE)

type Key = tuple[str, str]
type Names = list[tuple[str, str, bool]]


# Review note (STA-274-C), finding shown invalid: SQLAlchemy is pinned with `==`, so
# the compiled text is stable, and the OR, NOT and 30-day fragments are the rules; a
# constant read back from `orgs` would only compare the code to itself.
def _sql(statement: Any) -> str:
    """A statement as PostgreSQL text with its values inlined, on one line."""
    compiled = statement.compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    return " ".join(str(compiled).split())


def _lists(statement: Any) -> list[list[str]]:
    """The array binds a statement carries."""
    params = statement.compile(dialect=postgresql.dialect()).params
    return [value for value in params.values() if isinstance(value, list)]


def _session(*, get: Any = None, scalar: Any = None, scalars: Any = ()) -> Any:
    """A mocked session answering `get`, `scalar` and `scalars` from the arguments."""
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    session.get.return_value = get
    session.scalar.return_value = scalar
    session.scalars.return_value = list(scalars)
    return session


def _rows(rows: list[Any]) -> Any:
    """A query result whose `.all()` and `.tuples()` both give *rows*."""
    return SimpleNamespace(all=lambda: rows, tuples=lambda: iter(rows))


def _member_rows(*people: tuple[str, str, str]) -> Any:
    """The named-member query result for `(user_id, role, email)` rows of acme."""
    return _rows(
        [
            SimpleNamespace(
                org="acme", role=role, user_id=user, display_name=None, email=email
            )
            for user, role, email in people
        ]
    )


def _version(
    provenance: TaskProvenance = ORDINARY,
    forked: str | None = None,
    contributor: str = "bob",
) -> orgs._Version:
    """One task version row as `org_refusals` reads it."""
    return orgs._Version(provenance, forked, contributor)


@pytest.fixture
def locks(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the advisory-lock statement with a recorder, so a mock session runs."""
    recorder = AsyncMock()
    monkeypatch.setattr(orgs, "lock_keys", recorder)
    return recorder


def _world(
    *,
    role: str = "contributor",
    newest: dict[Key, orgs._Version] | None = None,
    first: dict[Key, orgs._Version] | None = None,
    claimed: tuple[str, ...] = (),
    members: tuple[str, ...] = (),
    busy: bool = False,
) -> Any:
    """A session that answers each read from the facts, picked by the statement."""
    held = {True: newest or {}, False: (newest or {}) if first is None else first}

    def text(statement: Any) -> str:
        """The statement as PostgreSQL text, its binds left as markers."""
        return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())

    async def scalar(statement: Any) -> Any:
        """The user's role for the role read, else whether the org is busy."""
        return role if "users.role" in text(statement) else busy

    async def scalars(statement: Any) -> list[str]:
        """The orgs the user is in for the UNION read, else the orgs already claimed."""
        return list(members if "UNION" in text(statement) else claimed)

    async def execute(statement: Any) -> Any:
        """The newest or the first version of each named task, as table rows."""
        found = held[text(statement).endswith("tasks.version DESC")]
        return _rows(
            [
                (org, name, row.provenance, row.forked_from_digest, row.contributor_id)
                for (org, name), row in found.items()
            ]
        )

    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    session.get.return_value = None
    session.scalar.side_effect = scalar
    session.scalars.side_effect = scalars
    session.execute.side_effect = execute
    return session


async def _decide(
    locks: AsyncMock, names: Names, **facts: Any
) -> tuple[list[str | None], Any]:
    """Run `org_refusals` over a world of *facts*; return its answer and the session."""
    session = _world(**facts)
    return await orgs.org_refusals(session, USER, names), session


def _added(session: Any) -> list[str]:
    """The kinds of row the code under test added to the session, in order."""
    return [type(call.args[0]).__name__ for call in session.add.call_args_list]


@pytest.mark.parametrize(
    "name", ["a", "A1", "9lives", "a.b", "a_b-c", "a.b.c", "a" + "x" * 127]
)
def test_a_name_that_is_a_task_identifier_has_no_problem(name: str) -> None:
    """Letters, digits, dot, dash and underscore, starting alphanumeric, up to 128."""
    assert orgs.org_name_problem(name) is None


@pytest.mark.parametrize(
    "name", ["", ".hidden", "-a", "_a", "a b", "a/b", "a..b", "..", "a" + "x" * 128]
)
def test_a_name_that_is_not_one_says_why(name: str) -> None:
    """Each bad shape gets the one message, naming the offending text."""
    problem = orgs.org_name_problem(name)

    assert problem is not None
    assert problem.startswith(f"org name {name!r} must be letters, digits")
    assert problem.endswith("without '..'")


async def test_locks_are_taken_sorted_and_once_per_org(locks: AsyncMock) -> None:
    """Several orgs lock in name order in one statement, duplicates dropped."""
    session = _session()

    await orgs.lock_orgs(session, iter(["zeta", "acme", "zeta"]))

    locks.assert_awaited_once_with(
        session, ["ge:org:acme", "ge:org:zeta"], extended=True, given_order=True
    )


@pytest.mark.parametrize(
    ("role", "admin"),
    [("admin", True), ("dev", True), ("contributor", False), (None, False)],
)
async def test_the_operator_roles_are_admins_and_no_other(
    role: str | None, admin: bool
) -> None:
    """`_is_admin` reads this user's role: the owner and a dev count, others do not."""
    session = _session(scalar=role)

    assert await orgs._is_admin(session, USER) is admin

    assert "users.user_id = 'alice'" in _sql(session.scalar.await_args.args[0])


async def test_membership_is_a_row_or_a_fresh_grant_on_a_linked_organization() -> None:
    """One UNION asks the rows and the grants, with the Organization and age rules."""
    session = _session(scalars=["acme"])

    members = await orgs.member_orgs(session, USER, ["acme", "beta"])

    assert members == {"acme"}
    statement = session.scalars.await_args.args[0]
    sql = _sql(statement)
    assert "UNION" in sql
    assert "org_members.user_id = 'alice'" in sql
    assert "github_installation_grants.user_id = 'alice'" in sql
    assert "github_installation_grants.account_type = 'Organization'" in sql
    assert "grants.installation_id = orgs.github_installation_id" in sql
    assert "verified_at > now() - make_interval(secs=>2592000.0)" in sql
    assert ["acme", "beta"] in _lists(statement)


@pytest.mark.parametrize(("found", "member"), [(["acme"], True), ([], False)])
async def test_is_member_asks_for_exactly_that_org(
    found: list[str], member: bool
) -> None:
    """Membership of one org is that org's presence in the one-org answer."""
    session = _session(scalars=found)

    assert await orgs.is_member(session, USER, "acme") is member

    assert ["acme"] in _lists(session.scalars.await_args.args[0])


async def test_nothing_asked_reads_nothing(locks: AsyncMock) -> None:
    """An empty list answers an empty list without even reading the user's role."""
    result, session = await _decide(locks, [])

    assert result == []
    session.scalar.assert_not_awaited()


async def test_an_admin_passes_an_existing_name_reading_only_the_newest_version(
    locks: AsyncMock,
) -> None:
    """An admin may version any task, so the first versions are never read."""
    rows = {("acme", "t"): _version()}

    result, session = await _decide(
        locks, [("acme", "t", False)], role="admin", newest=rows
    )

    assert result == [None]
    assert session.execute.await_count == 1


async def test_a_canonical_version_is_refused_even_to_its_own_author(
    locks: AsyncMock,
) -> None:
    """Only an admin publishes the next version of a canonical reference task."""
    canonical = {("acme", "t"): _version(REFERENCE, None, USER)}

    result, _ = await _decide(locks, [("acme", "t", False)], newest=canonical)

    assert result == [
        "acme/t's current version is canonical; "
        "only an admin publishes its next version"
    ]


async def test_a_fork_of_a_canonical_task_is_not_canonical(locks: AsyncMock) -> None:
    """Forks copy their parent's provenance, so a fork's own author may version it."""
    fork = {("acme", "t"): _version(REFERENCE, FORK, USER)}

    result, _ = await _decide(locks, [("acme", "t", False)], newest=fork)

    assert result == [None]


async def test_the_first_versions_author_may_add_a_version_without_membership(
    locks: AsyncMock,
) -> None:
    """Authorship of the first version is enough, with no org membership."""
    newest = {("acme", "t"): _version(contributor="bob")}
    first = {("acme", "t"): _version(contributor=USER)}

    result, _ = await _decide(locks, [("acme", "t", False)], newest=newest, first=first)

    assert result == [None]


async def test_a_member_of_the_org_may_add_a_version_to_a_non_fork_task(
    locks: AsyncMock,
) -> None:
    """A member of the task's org versions another member's task."""
    rows = {("acme", "t"): _version(contributor="bob")}

    result, _ = await _decide(
        locks, [("acme", "t", False)], newest=rows, members=("acme",)
    )

    assert result == [None]


async def test_membership_does_not_reach_a_forks_line(locks: AsyncMock) -> None:
    """A fork's line is versionable only by its own author, never by org members."""
    rows = {("acme", "t"): _version(ORDINARY, FORK, "bob")}

    result, _ = await _decide(
        locks, [("acme", "t", False)], newest=rows, members=("acme",)
    )

    assert result == [
        "acme/t belongs to another author: publish under an org of yours, "
        "or ask an owner of 'acme' to add you"
    ]


async def test_a_stranger_cannot_add_a_version_to_another_authors_task(
    locks: AsyncMock,
) -> None:
    """A user who is neither author nor member is refused, with the owners to ask."""
    rows = {("acme", "t"): _version(contributor="bob")}

    result, _ = await _decide(locks, [("acme", "t", False)], newest=rows)

    assert result[0] is not None
    assert result[0].startswith("acme/t belongs to another author")


@pytest.mark.parametrize("role", ["contributor", "admin", "dev"])
async def test_a_new_name_in_a_missing_org_is_refused_for_contributors_and_admins(
    locks: AsyncMock, role: str
) -> None:
    """An org with no row is refused for everyone and never auto-created."""
    result, session = await _decide(locks, [("mine", "t", False)], role=role)

    assert result == [
        "Org 'mine' does not exist. Create it under Settings, Task orgs, "
        "or leave the org out to publish under your own."
    ]
    assert _added(session) == []


async def test_a_new_name_in_the_users_own_id_org_claims_it(
    locks: AsyncMock,
) -> None:
    """The uploader's own user-id org is claimed on first publish with no setup."""
    result, session = await _decide(locks, [(USER, "t", False)])

    assert result == [None]
    assert _added(session) == ["Org", "OrgMember"]
    org = session.add.call_args_list[0].args[0]
    assert (org.name, org.created_by) == (USER, USER)


async def test_a_busy_own_org_is_not_claimed_by_a_non_admin_but_is_by_an_admin(
    locks: AsyncMock,
) -> None:
    """Other authors' tasks stop a non-admin's own-org claim; an admin claims it."""
    refused, ordinary = await _decide(locks, [(USER, "t", False)], busy=True)
    allowed, admin = await _decide(locks, [(USER, "t", False)], role="admin", busy=True)

    assert refused == [
        f"org {USER!r} already holds other authors' tasks: "
        "publish under an org of yours"
    ]
    assert _added(ordinary) == []
    assert allowed == [None]
    assert _added(admin) == ["Org", "OrgMember"]


async def test_one_claim_covers_every_new_name_in_the_users_own_org(
    locks: AsyncMock,
) -> None:
    """After claiming the user's own org, later names in that batch reuse it."""
    names = [(USER, "one", False), (USER, "two", False)]

    result, session = await _decide(locks, names)

    assert result == [None, None]
    assert _added(session) == ["Org", "OrgMember"]


async def test_an_existing_task_in_an_unclaimed_org_keeps_accepting_new_versions(
    locks: AsyncMock,
) -> None:
    """Existing tasks in older unclaimed orgs still version without creating the org."""
    rows = {("legacy", "t"): _version(contributor=USER)}

    author_result, author_session = await _decide(
        locks, [("legacy", "t", False)], newest=rows
    )
    admin_result, admin_session = await _decide(
        locks, [("legacy", "t", False)], role="admin", newest=rows
    )

    assert author_result == [None]
    assert _added(author_session) == []
    assert admin_result == [None]
    assert _added(admin_session) == []


async def test_the_asked_orgs_are_locked_once_in_name_order_before_any_read(
    locks: AsyncMock,
) -> None:
    """`org_refusals` locks each asked org once, sorted, ahead of its version reads."""
    session = _world()
    reads: list[int] = []

    async def note(*_args: Any, **_kwargs: Any) -> None:
        """Record how many version reads had run when the locks were taken."""
        reads.append(session.execute.await_count)

    locks.side_effect = note
    names: Names = [("zeta", "a", False), ("acme", "b", False), ("zeta", "c", False)]

    await orgs.org_refusals(session, USER, names)

    locks.assert_awaited_once_with(
        session, ["ge:org:acme", "ge:org:zeta"], extended=True, given_order=True
    )
    assert reads == [0]


async def test_a_mixed_batch_reads_each_fact_once_whatever_its_length(
    locks: AsyncMock,
) -> None:
    """Existing, new-in-claimed, fork and own-org names share their reads."""
    names: Names = [
        ("acme", "old", False),
        ("acme", "new", False),
        ("parent", "t", True),
        (USER, "t", False),
    ]

    result, session = await _decide(
        locks,
        names,
        newest={("acme", "old"): _version(contributor=USER)},
        claimed=("acme",),
        members=("acme",),
    )

    assert result == [None] * 4
    assert _added(session) == ["Org", "OrgMember"]
    assert session.execute.await_count == 2
    assert session.scalars.await_count == 2


async def test_a_fork_in_an_unclaimed_org_claims_nothing(locks: AsyncMock) -> None:
    """A fork kept in its parent's org lands without claiming that org."""
    result, session = await _decide(locks, [("parent", "t", True)])

    assert result == [None]
    assert _added(session) == []


async def test_a_new_name_in_a_claimed_org_needs_membership(locks: AsyncMock) -> None:
    """A non-member is refused in a claimed org, and a member passes."""
    names = [("acme", "t", False)]

    refused, _ = await _decide(locks, names, claimed=("acme",))
    member, _ = await _decide(locks, names, claimed=("acme",), members=("acme",))

    assert refused == [
        "'acme' is an organization you are not a member of: publish under one of "
        "yours, or ask an owner to add you"
    ]
    assert member == [None]


async def test_an_admin_adds_a_new_name_to_a_claimed_org_without_membership(
    locks: AsyncMock,
) -> None:
    """An admin is never asked for membership."""
    result, _ = await _decide(
        locks, [("acme", "t", False)], role="admin", claimed=("acme",)
    )

    assert result == [None]


async def test_names_after_the_first_refusal_are_not_decided(locks: AsyncMock) -> None:
    """The first refusal ends the pass: later names answer None and claim nothing."""
    rows = {("acme", "a"): _version(contributor="bob")}
    names = [("acme", "a", False), (USER, "b", False)]

    result, session = await _decide(locks, names, newest=rows)

    assert result[0] is not None and result[1] is None
    assert _added(session) == []


@pytest.mark.parametrize(
    ("org", "fork", "refused", "added"),
    [
        ("parent", True, False, []),
        ("mine", False, True, []),
        (USER, False, False, ["Org", "OrgMember"]),
    ],
)
async def test_the_single_refusal_decides_one_name_with_its_fork_flag(
    locks: AsyncMock, org: str, fork: bool, refused: bool, added: list[str]
) -> None:
    """A fork in an unclaimed org passes, missing other org refuses, own org claims."""
    session = _world()

    refusal = await orgs.org_refusal(session, USER, org, "t", fork=fork)

    assert (refusal is not None) is refused
    assert _added(session) == added


@pytest.mark.parametrize("role", ["contributor", "admin"])
async def test_preflight_claim_false_checks_without_locking_or_inserting_rows(
    locks: AsyncMock, role: str
) -> None:
    """Preflight (`claim=False`) refuses missing orgs and checks own org read-only."""
    missing_session = _world(role=role)
    missing = await orgs.org_refusal(missing_session, USER, "missing", "t", claim=False)
    own_session = _world(role=role)
    own = await orgs.org_refusal(own_session, USER, USER, "t", claim=False)
    existing_session = _world(role=role, claimed=("acme",), members=("acme",))
    existing = await orgs.org_refusal(existing_session, USER, "acme", "t", claim=False)

    assert missing == (
        "Org 'missing' does not exist. Create it under Settings, Task orgs, "
        "or leave the org out to publish under your own."
    )
    assert own is None
    assert existing is None
    assert _added(missing_session) == []
    assert _added(own_session) == []
    locks.assert_not_awaited()


async def test_preflight_claim_false_allows_admin_into_existing_org_without_membership(
    locks: AsyncMock,
) -> None:
    """Preflight keeps admins allowed in existing orgs even without a member row."""
    admin_session = _world(role="admin", claimed=("acme",))
    stranger_session = _world(role="contributor", claimed=("acme",))

    assert await orgs.org_refusal(admin_session, USER, "acme", "t", claim=False) is None
    assert (
        await orgs.org_refusal(stranger_session, USER, "acme", "t", claim=False)
        == "'acme' is an organization you are not a member of: publish under one "
        "of yours, or ask an owner to add you"
    )
    locks.assert_not_awaited()


async def test_preflight_claim_false_defers_existing_task_checks_to_finalize(
    locks: AsyncMock,
) -> None:
    """Preflight (`claim=False`) defers existing-task checks so identical-byte retries
    reach finalize; `claim=True` still refuses."""
    rows = {("acme", "t"): _version(contributor="bob")}
    preflight_session = _world(newest=rows)
    finalize_session = _world(newest=rows)

    assert (
        await orgs.org_refusal(preflight_session, USER, "acme", "t", claim=False)
        is None
    )
    assert preflight_session.execute.await_count == 1
    assert (
        await orgs.org_refusal(finalize_session, USER, "acme", "t", claim=True)
        is not None
    )


async def test_no_name_asked_reads_no_versions() -> None:
    """With no names there is nothing to read, so the query is never sent."""
    session = _session()

    assert await orgs._versions(session, [], newest=True) == {}

    session.execute.assert_not_awaited()


@pytest.mark.parametrize(
    ("newest", "order"), [(True, "version DESC"), (False, "version")]
)
async def test_versions_pick_the_newest_or_the_first_row_per_name(
    newest: bool, order: str
) -> None:
    """One DISTINCT ON read per name, ordered so the first row is the wanted one."""
    session = _session()
    session.execute.return_value = _rows([("acme", "t", ORDINARY, FORK, "bob")])

    found = await orgs._versions(session, [("acme", "t")], newest=newest)

    assert found == {("acme", "t"): orgs._Version(ORDINARY, FORK, "bob")}
    sql = _sql(session.execute.await_args.args[0])
    assert "DISTINCT ON (tasks.org, tasks.name)" in sql
    assert sql.endswith(f"ORDER BY tasks.org, tasks.name, tasks.{order}")


async def test_a_bad_name_is_refused_before_anything_is_read_or_added() -> None:
    """The message is the name problem, with no lookup and no org added."""
    session = _session()

    refusal = await orgs._claim(session, USER, ".hidden", False)

    assert refusal == orgs.org_name_problem(".hidden")
    session.get.assert_not_awaited()
    assert _added(session) == []


async def test_another_users_id_is_not_an_org_to_claim() -> None:
    """A name that is some other user's id is theirs alone."""
    session = _session(get=User(user_id="bob"))

    refusal = await orgs._claim(session, USER, "bob", False)

    assert refusal == "org 'bob' is another user's id: publish under an org of yours"
    assert _added(session) == []


async def test_a_users_own_id_is_claimable_without_the_user_lookup() -> None:
    """The user's own id skips the lookup, which would find their own row."""
    session = _session(get=User(user_id=USER), scalar=None)

    refusal = await orgs._claim(session, USER, USER, False)

    assert refusal is None
    session.get.assert_not_awaited()


async def test_the_others_check_names_each_rule_that_keeps_an_org_unclaimable() -> None:
    """Another author's non-fork task, or a base-less non-fork draft, makes it busy."""
    session = _session(scalar=None)

    await orgs._claim(session, USER, "busy", False)

    sql = _sql(session.scalar.await_args.args[0])
    assert "tasks.org = 'busy' AND tasks.contributor_id != 'alice'" in sql
    assert "NOT (EXISTS" in sql and "forked_from_digest IS NOT NULL" in sql
    assert "task_drafts.org = 'busy' AND task_drafts.contributor_id != 'alice'" in sql
    assert "task_drafts.base_task_id IS NULL" in sql
    assert "task_drafts.forked_from_digest IS NULL" in sql


async def test_a_claim_adds_the_org_then_its_owner_with_a_flush_after_each() -> None:
    """The org row lands before the owner row that points at it."""
    events: list[tuple[str, Any]] = []
    session = _session(scalar=None)
    session.add.side_effect = lambda row: events.append(("add", row))
    session.flush.side_effect = lambda: events.append(("flush", None))

    assert await orgs._claim(session, USER, "fresh", False) is None

    kinds = [(kind, type(row).__name__ if row else None) for kind, row in events]
    assert kinds == [
        ("add", "Org"),
        ("flush", None),
        ("add", "OrgMember"),
        ("flush", None),
    ]
    org, owner = events[0][1], events[2][1]
    assert (org.name, org.created_by) == ("fresh", USER)
    assert (owner.org, owner.user_id, owner.role, owner.added_by) == (
        "fresh",
        USER,
        "owner",
        USER,
    )


@pytest.mark.parametrize(
    ("row", "role", "members", "lands"),
    [
        (None, "contributor", [], "parent"),
        (Org(name="parent"), "admin", [], "parent"),
        (Org(name="parent"), "contributor", ["parent"], "parent"),
        (Org(name="parent"), "contributor", [], USER),
    ],
)
async def test_a_fork_lands_in_its_parents_org_only_where_the_user_may_publish(
    row: Org | None, role: str, members: list[str], lands: str
) -> None:
    """A fork stays in the parent's org if unclaimed or the user is admin or member."""
    session = _session(get=row, scalar=role, scalars=members)

    assert await orgs.fork_org(session, USER, "parent") == lands


async def test_members_are_listed_named_first_then_github_linked_once() -> None:
    """A linked member who is also named is not repeated; the others come last."""
    acme, beta = Org(name="acme", github_installation_id=7), Org(name="beta")
    named = [
        SimpleNamespace(
            org="acme", role="owner", user_id="alice", display_name="Al", email="a@x"
        ),
        SimpleNamespace(
            org="acme", role="member", user_id="bob", display_name="Bo", email="b@x"
        ),
    ]
    linked = [
        SimpleNamespace(org="acme", user_id="bob", display_name="Bo", email="b@x"),
        SimpleNamespace(org="acme", user_id="cy", display_name="Cy", email="c@x"),
    ]
    session = _session()
    session.execute.side_effect = [_rows(named), _rows(linked)]

    by_org = await orgs._members_by_org(session, [acme, beta])

    assert by_org["acme"] == [
        orgs.OrgMemberView("alice", "Al", "a@x", "owner", False),
        orgs.OrgMemberView("bob", "Bo", "b@x", "member", False),
        orgs.OrgMemberView("cy", "Cy", "c@x", "member", True),
    ]
    assert by_org["beta"] == []
    assert ["acme"] in _lists(session.execute.await_args_list[1].args[0])


async def test_only_one_query_runs_when_no_org_is_linked_and_none_when_no_org() -> None:
    """The linked-member query is for linked orgs only, and nothing runs for none."""
    plain = _session()
    plain.execute.side_effect = [_rows([])]
    idle = _session()

    assert await orgs._members_by_org(plain, [Org(name="acme")]) == {"acme": []}
    assert await orgs._members_by_org(idle, []) == {}

    assert plain.execute.await_count == 1
    idle.execute.assert_not_awaited()


async def test_the_named_members_come_owners_first_in_byte_order() -> None:
    """Org, then role descending (owner first), then user id; org and id COLLATE C."""
    session = _session()
    session.execute.side_effect = [_rows([])]

    await orgs._members_by_org(session, [Org(name="acme")])

    sql = _sql(session.execute.await_args.args[0])
    assert 'ORDER BY org_members.org COLLATE "C", org_members.role DESC' in sql
    assert 'users.user_id COLLATE "C"' in sql


def test_each_members_email_reaches_only_that_account() -> None:
    """Other members' emails are removed, the viewer's kept, and their role found."""
    members = [
        orgs.OrgMemberView("alice", "Al", "a@x", "owner", False),
        orgs.OrgMemberView("bob", "Bo", "b@x", "member", False),
    ]

    view = orgs._present(Org(name="acme", display_name="Acme"), members, "bob")

    assert [(m.user_id, m.email) for m in view.members] == [
        ("alice", None),
        ("bob", "b@x"),
    ]
    assert (view.name, view.display_name, view.role) == ("acme", "Acme", "member")


def test_a_viewer_who_is_not_listed_is_a_member() -> None:
    """A GitHub-linked viewer with no row is shown as a plain member."""
    members = [orgs.OrgMemberView("alice", None, "a@x", "owner", False)]

    assert orgs._present(Org(name="acme"), members, "nobody").role == "member"


async def test_the_orgs_listed_are_those_the_user_holds_by_row_or_grant() -> None:
    """Orgs come from a member row or a grant, ordered by name; emails are scrubbed."""
    session = _session()
    session.scalars.return_value = _rows([Org(name="acme")])
    session.execute.side_effect = [
        _member_rows(("alice", "owner", "a@x"), ("bob", "member", "b@x"))
    ]

    views = await orgs.list_orgs(session, USER)

    sql = _sql(session.scalars.await_args.args[0])
    assert "org_members.org = orgs.name AND org_members.user_id = 'alice'" in sql
    assert "github_installation_grants.user_id = 'alice'" in sql
    assert ") OR (EXISTS" in sql
    assert sql.endswith('ORDER BY orgs.name COLLATE "C"')
    assert [(m.user_id, m.email) for m in views[0].members] == [
        ("alice", "a@x"),
        ("bob", None),
    ]
    assert views[0].role == "owner"


async def test_github_organizations_are_the_users_fresh_organization_grants() -> None:
    """Distinct logins of the user's recent Organization grants, in COLLATE C order."""
    session = _session()
    session.scalars.return_value = _rows(["acme", "beta"])

    found = await orgs.github_organizations(session, USER)

    assert found == ["acme", "beta"]
    sql = _sql(session.scalars.await_args.args[0])
    assert "github_installation_grants.user_id = 'alice'" in sql
    assert "github_installation_grants.account_type = 'Organization'" in sql
    assert "verified_at > now() - make_interval(secs=>2592000.0)" in sql
    assert sql.startswith("SELECT DISTINCT")
    assert 'ORDER BY github_installation_grants.account_login COLLATE "C"' in sql


async def _owned(
    locks: AsyncMock,
    *,
    row: Org | None,
    members: list[str] | None = None,
    role: str | None = "owner",
) -> tuple[Any, Org]:
    """Run `_owned` over scripted facts; return the session and the org it answered."""
    held = ["acme"] if members is None else members
    session = _session(get=row, scalar=role, scalars=held)
    return session, await orgs._owned(session, USER, "acme")


async def test_an_owner_gets_the_org_back_with_its_lock_taken(
    locks: AsyncMock,
) -> None:
    """The org is locked for the change and returned to its owner."""
    row = Org(name="acme")

    session, found = await _owned(locks, row=row)

    assert found is row
    locks.assert_awaited_once_with(
        session, ["ge:org:acme"], extended=True, given_order=True
    )


@pytest.mark.parametrize(("row", "members"), [(None, ["acme"]), (Org(name="acme"), [])])
async def test_an_org_that_is_absent_or_not_the_users_is_not_found(
    locks: AsyncMock, row: Org | None, members: list[str]
) -> None:
    """No org by the name, or none the user belongs to, answers the same."""
    with pytest.raises(orgs.OrgNotFound, match="no org 'acme'"):
        await _owned(locks, row=row, members=members)


async def test_a_member_who_is_not_an_owner_may_not_change_the_org(
    locks: AsyncMock,
) -> None:
    """Membership alone is refused with the owner-only message."""
    with pytest.raises(orgs.OrgRefused, match="only an owner of 'acme' may change it"):
        await _owned(locks, row=Org(name="acme"), role="member")


def _create_session(role: str, *, busy: bool, taken: bool = False) -> Any:
    """A session for `create_org`: lookups, the role, the busy check and the view."""
    created = Org(name="acme")
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    session.get.side_effect = [created] if taken else [None, None, created]
    session.scalar.side_effect = [role] if role == "admin" else [role, busy]
    session.execute.side_effect = [_member_rows(("alice", "owner", "a@x"))]
    return session


async def test_a_name_already_taken_cannot_be_created(locks: AsyncMock) -> None:
    """A second create of the same name is refused before any claim."""
    session = _create_session("contributor", busy=False, taken=True)

    with pytest.raises(orgs.OrgRefused, match="org 'acme' is already taken"):
        await orgs.create_org(session, USER, "acme", None)

    assert _added(session) == []


async def test_a_refused_claim_is_the_creates_refusal(locks: AsyncMock) -> None:
    """The claim's reason reaches the caller unchanged."""
    session = _create_session("contributor", busy=True)

    with pytest.raises(orgs.OrgRefused, match="already holds other authors' tasks"):
        await orgs.create_org(session, USER, "acme", None)

    assert _added(session) == []


@pytest.mark.parametrize(("role", "busy"), [("contributor", False), ("admin", True)])
async def test_a_created_org_gets_its_display_name_and_is_viewed_by_its_creator(
    locks: AsyncMock, role: str, busy: bool
) -> None:
    """A free org, or any org for an admin, is claimed, named and viewed as owner."""
    session = _create_session(role, busy=busy)

    view = await orgs.create_org(session, USER, "acme", "Acme Inc")

    locks.assert_awaited_once_with(
        session, ["ge:org:acme"], extended=True, given_order=True
    )
    assert _added(session) == ["Org", "OrgMember"]
    assert (view.name, view.display_name, view.role) == ("acme", "Acme Inc", "owner")
    assert [(m.user_id, m.email) for m in view.members] == [("alice", "a@x")]
    session.flush.assert_awaited()


def _owner_of(monkeypatch: pytest.MonkeyPatch, row: Org) -> None:
    """Stub `_owned` to make the caller an owner of *row*; its own tests cover that."""
    monkeypatch.setattr(orgs, "_owned", AsyncMock(return_value=row))


async def test_two_accounts_on_one_email_are_refused_and_nobody_is_added(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An email that two accounts share cannot say whom to add."""
    _owner_of(monkeypatch, Org(name="acme"))
    session = _session()
    session.scalars.return_value = _rows(["u1", "u2"])

    with pytest.raises(orgs.OrgRefused, match="more than one account uses a@x.com"):
        await orgs.add_member(session, USER, "acme", "a@x.com")

    session.execute.assert_not_awaited()


async def test_an_added_member_is_a_plain_member_added_by_the_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The insert names the org, the account, role member and who added them."""
    _owner_of(monkeypatch, Org(name="acme"))
    session = _session()
    session.scalars.return_value = _rows(["u1"])
    session.execute.side_effect = [
        None,
        _member_rows(("alice", "owner", "a@x"), ("u1", "member", "u1@x.com")),
    ]

    view = await orgs.add_member(session, USER, "acme", "A@X.com")

    sql = _sql(session.execute.await_args_list[0].args[0])
    assert sql.startswith("INSERT INTO org_members")
    assert "VALUES ('acme', 'u1', 'member', 'alice'" in sql
    assert sql.endswith("ON CONFLICT DO NOTHING")
    assert [(m.user_id, m.email) for m in view.members] == [
        ("alice", "a@x"),
        ("u1", None),
    ]


async def test_the_last_owner_cannot_leave(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removing the only owner is refused and deletes nothing."""
    _owner_of(monkeypatch, Org(name="acme"))
    session = _session()
    session.scalars.return_value = _rows([USER])

    with pytest.raises(orgs.OrgRefused, match="needs another owner"):
        await orgs.remove_member(session, USER, "acme", USER)

    session.execute.assert_not_awaited()


# Review note (STA-274-C), finding shown invalid: the session holds no member rows, so
# this pins that the id passes the last-owner guard and the DELETE is scoped to the
# org and id. The Settings page hides Remove on GitHub-linked members, the only ones
# with no row to delete.
@pytest.mark.parametrize(
    ("owners", "leaving"), [([USER, "bob"], USER), ([USER], "carol")]
)
async def test_a_member_leaves_while_an_owner_remains(
    monkeypatch: pytest.MonkeyPatch, owners: list[str], leaving: str
) -> None:
    """With another owner, or a non-owner leaving, the member row is deleted."""
    _owner_of(monkeypatch, Org(name="acme"))
    session = _session()
    session.scalars.return_value = _rows(owners)
    session.execute.side_effect = [None, _member_rows(("alice", "owner", "a@x"))]

    view = await orgs.remove_member(session, USER, "acme", leaving)

    sql = _sql(session.execute.await_args_list[0].args[0])
    assert sql == (
        "DELETE FROM org_members WHERE org_members.org = 'acme' "
        f"AND org_members.user_id = '{leaving}'"
    )
    assert [m.user_id for m in view.members] == ["alice"]
    session.flush.assert_awaited_once()


async def test_unlinking_clears_both_github_columns_without_a_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A None login clears the login and the installation and reads no grant."""
    row = Org(name="acme", github_login="old", github_installation_id=9)
    _owner_of(monkeypatch, row)
    session = _session()
    session.execute.side_effect = [_member_rows(("alice", "owner", "a@x"))]

    view = await orgs.link_github(session, USER, "acme", None)

    assert (row.github_login, row.github_installation_id) == (None, None)
    assert view.github_login is None
    assert session.execute.await_count == 1


async def test_a_linked_login_takes_the_grants_own_casing_and_installation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The login is matched case-insensitively and stored as GitHub spells it."""
    row = Org(name="acme")
    _owner_of(monkeypatch, row)
    session = _session()
    session.execute.side_effect = [
        SimpleNamespace(first=lambda: ("Acme-Corp", 77)),
        _member_rows(("alice", "owner", "a@x")),
        _rows([]),
    ]

    view = await orgs.link_github(session, USER, "acme", "ACME-corp")

    assert (row.github_login, row.github_installation_id) == ("Acme-Corp", 77)
    assert view.github_login == "Acme-Corp"
    sql = _sql(session.execute.await_args_list[0].args[0])
    assert "lower(github_installation_grants.account_login) = 'acme-corp'" in sql
    assert "github_installation_grants.user_id = 'alice'" in sql
    assert "github_installation_grants.account_type = 'Organization'" in sql
    assert "verified_at > now() - make_interval(secs=>2592000.0)" in sql


async def test_a_login_with_no_grant_of_the_users_is_refused_and_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No fresh Organization grant on that login asks the owner to connect GitHub."""
    row = Org(name="acme", github_login="old", github_installation_id=9)
    _owner_of(monkeypatch, row)
    session = _session()
    session.execute.return_value = SimpleNamespace(first=lambda: None)

    with pytest.raises(orgs.OrgRefused, match="connect GitHub first: .* on nope"):
        await orgs.link_github(session, USER, "acme", "nope")

    assert (row.github_login, row.github_installation_id) == ("old", 9)


@pytest.mark.parametrize(
    "edit",
    [
        lambda s: orgs.add_member(s, USER, "acme", "a@x.com"),
        lambda s: orgs.remove_member(s, USER, "acme", "bob"),
        lambda s: orgs.link_github(s, USER, "acme", None),
    ],
    ids=["add_member", "remove_member", "link_github"],
)
async def test_each_owner_edit_refuses_a_member_who_is_not_an_owner(
    locks: AsyncMock, edit: Any
) -> None:
    """A plain member is refused by the real owner check, before any write."""
    session = _session(get=Org(name="acme"), scalar="member", scalars=["acme"])

    with pytest.raises(orgs.OrgRefused, match="only an owner of 'acme' may change it"):
        await edit(session)

    session.execute.assert_not_awaited()

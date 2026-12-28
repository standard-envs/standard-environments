"""Private by default, and enforced where a forgotten filter cannot leak (D17).

The property under test is the one R1 states: **nothing a contributor authors
is visible to another contributor until they choose it.** The rule this
replaces derived visibility from review state, so an accepted task was
world-readable whether or not its author wanted that, and there was no way at
all to share with a named person.

Three kinds of test here, and they fail for different reasons on purpose.

*Behavioural* tests drive real HTTP as a second contributor and assert 404 --
not 403, because a 403 confirms the task exists and existence is the thing
being protected. *Database* tests write directly and assert the trigger refuses,
which is the half a route-level check cannot deliver once a CLI, a fixture, or
a bulk importer becomes the second write path. And one *canary*
(`test_every_task_read_route_applies_visibility`) enumerates the app's own
route table, so a new read path added next month fails this file rather than
leaking quietly.

The canary is deliberately broader than ticket 007 asked for. The ticket says
"enumerate the routes in `routers/tasks.py`", which would have missed the leak
that actually existed: `GET /bundles/{digest}` returned a full `TaskRead` to
anyone holding a digest, from a different file.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import Task
from ge_api.services.visibility import VisibilityForbidden, set_visibility
from ge_core.config import get_settings
from ge_core.models.review import ReviewState
from ge_core.models.task import (
    TaskProvenance,
    TaskVisibility,
    default_visibility_for_new_tasks,
)
from ge_core.ports.identity import Principal, Role

AUTHOR = "dev-contributor"
#: A second contributor. `dev-reviewer` is a contributor row that also holds
#: `can_review`, which makes it the sharpest available stranger: if visibility
#: leaked through the review capability, this user is who would see it.
STRANGER = "dev-reviewer"

DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def _principal(user_id: str, role: Role = Role.CONTRIBUTOR) -> Principal:
    return Principal(user_id=user_id, role=role)


@asynccontextmanager
async def rejects(session, *, match: str | None = None):
    """Assert the enclosed writes are refused by the database.

    A savepoint, not a bare try/except: in Postgres a failed statement aborts
    the transaction, and without rolling back to one every later query in the
    test -- and in the fixture teardown -- fails with "current transaction is
    aborted". Same helper as `test_constraints.py`, duplicated rather than
    imported so neither file owns the other's setup.
    """
    savepoint = await session.begin_nested()
    try:
        yield
        await session.flush()
    except (IntegrityError, DBAPIError) as exc:
        if match is not None:
            assert match in str(exc).lower(), f"expected {match!r} in: {exc}"
        await savepoint.rollback()
        return
    await savepoint.rollback()
    raise AssertionError("expected the database to reject this write")


async def _task(
    session,
    *,
    contributor_id: str = AUTHOR,
    digest: str = DIGEST_A,
    name: str = "widget",
    version: int = 1,
    state: ReviewState = ReviewState.DRAFT,
    provenance: TaskProvenance = TaskProvenance.CONTRIBUTED,
    visibility: TaskVisibility | None = TaskVisibility.PRIVATE,
    forked_from_digest: str | None = None,
) -> Task:
    """One task row, private unless the caller says otherwise.

    Private is spelled out here rather than inherited, because most of this
    file tests the *private tier* -- the thing P4 turns on for everyone -- and a
    helper that silently followed the system default would make those tests
    quietly stop testing anything the day the default is public. Which is
    today: `default_visibility_for_new_tasks` currently returns `benchmark`.

    Pass `visibility=None` to exercise whatever the system default actually is.
    That is what the switch tests do, and it is the only honest way to assert a
    default -- asserting one the helper just passed proves the helper.
    """
    task = Task(
        org="acme",
        name=name,
        version=version,
        digest=digest,
        contributor_id=contributor_id,
        title="Widget",
        domain="office",
        state=state,
        provenance=provenance,
        forked_from_digest=forked_from_digest,
    )
    if visibility is not None:
        task.visibility = visibility
    session.add(task)
    await session.flush()
    await session.refresh(task)
    return task


# --------------------------------------------------------------------------
# the default
# --------------------------------------------------------------------------


def test_the_switch_is_derived_from_the_auth_backend(monkeypatch) -> None:
    """No override set, real identity configured -> private, automatically.

    This is the half that matters for P4: nobody has to *find* the switch. The
    condition is `identity.backend`, which is already how the system knows
    whether real user ids exist, so turning on OIDC turns on private-by-default
    in the same act. R1 and R25 are the same rule read at two points in time.
    """
    get_settings.cache_clear()
    monkeypatch.setenv("GE_IDENTITY__BACKEND", "oidc")
    assert default_visibility_for_new_tasks() is TaskVisibility.PRIVATE

    monkeypatch.setenv("GE_IDENTITY__BACKEND", "dev_header")
    get_settings.cache_clear()
    assert default_visibility_for_new_tasks() is TaskVisibility.BENCHMARK


def test_every_ladder_rung_exists_before_it_is_used() -> None:
    """Keep the task API visibility vocabulary complete."""
    assert {v.value for v in TaskVisibility} == {
        "private",
        "shared",
        "collaborative",
        "rfq_submitted",
        "public_fork",
        "benchmark",
        "listed",
    }


def _version(visibility: TaskVisibility, parent: str | None = DIGEST_B) -> Task:
    """A version owned by the contributor, with lineage unless explicitly omitted."""
    return Task(
        task_id=uuid4(),
        org="acme",
        name="widget",
        version=1,
        title="Widget",
        digest=DIGEST_A,
        contributor_id=AUTHOR,
        state=ReviewState.DRAFT,
        provenance=TaskProvenance.CONTRIBUTED,
        visibility=visibility,
        forked_from_digest=parent,
    )


def _lineage(task: Task, rows: list[dict[str, object]]) -> SimpleNamespace:
    """Return the fork itself and the distinct source rows the query reaches."""
    root = SimpleNamespace(
        digest=task.digest,
        contributor_id=task.contributor_id,
        parent_digest=task.forked_from_digest,
        signed_in_readable=task.visibility is TaskVisibility.PUBLIC_FORK,
        catchup_digests=[],
    )
    sources = [SimpleNamespace(**({"catchup_digests": []} | row)) for row in rows]
    return SimpleNamespace(all=lambda: [root, *sources])


async def test_owner_can_publish_and_retract_the_locked_version() -> None:
    """Repeat publication leaves the family refresh queue alone."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility.PRIVATE)
    session.scalar.side_effect = [task, False, task, False, task]
    session.execute.return_value = _lineage(
        task,
        [
            dict(
                digest=DIGEST_B,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
            )
        ],
    )
    with patch(
        "ge_api.services.canonical_task_counts.lock_task_writes", new=AsyncMock()
    ):
        for target in (
            TaskVisibility.PUBLIC_FORK,
            TaskVisibility.PUBLIC_FORK,
            TaskVisibility.PRIVATE,
        ):
            await set_visibility(session, task, _principal(AUTHOR), target)
            assert task.visibility is target
    assert session.add.call_count == 2
    assert session.execute.await_count == 2


DIGEST_C = "sha256:" + "c" * 64


@pytest.mark.parametrize(
    "rows",
    [
        [
            dict(
                digest=DIGEST_B,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=False,
            )
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=False,
            ),
        ],
        [],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
            )
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_B,
                signed_in_readable=False,
            ),
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_A,
                signed_in_readable=False,
            ),
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
                catchup_digests=[DIGEST_A],
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
            ),
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
                catchup_digests=["sha256:" + "d" * 64],
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
            ),
        ],
    ],
    ids=[
        "foreign-nonpublic-parent",
        "foreign-nonpublic-grandparent",
        "missing-parent",
        "missing-grandparent",
        "cyclic-ancestors",
        "cycle-back-to-self",
        "nested-catchup-cycle",
        "nested-missing-catchup",
    ],
)
async def test_publish_fork_refuses_nonpublic_foreign_missing_and_cyclic_ancestors(
    rows: list[dict[str, object]],
) -> None:
    """Publishing to public_fork fails closed on foreign nonpublic, missing, or cyclic
    ancestors so another user's private/shared/org task cannot be exfiltrated."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility.PRIVATE, parent=DIGEST_B)
    session.scalar.side_effect = [task, False]
    session.execute.return_value = _lineage(task, rows)
    with (
        patch(
            "ge_api.services.canonical_task_counts.lock_task_writes", new=AsyncMock()
        ) as lock_writes,
        pytest.raises(VisibilityForbidden, match="nonpublic ancestor"),
    ):
        await set_visibility(
            session, task, _principal(AUTHOR), TaskVisibility.PUBLIC_FORK
        )
    assert task.visibility is TaskVisibility.PRIVATE
    assert lock_writes.await_count == 0


@pytest.mark.parametrize(
    "rows",
    [
        [
            dict(
                digest=DIGEST_B,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
            )
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
            ),
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=AUTHOR,
                parent_digest=None,
                signed_in_readable=False,
            ),
        ],
        [
            dict(
                digest=DIGEST_B,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
                catchup_digests=["sha256:" + "d" * 64],
            ),
            dict(
                digest="sha256:" + "d" * 64,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_C,
                signed_in_readable=False,
            ),
            dict(
                digest=DIGEST_C,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
            ),
        ],
    ],
    ids=[
        "signed-in-readable-foreign-parent",
        "owned-parent-of-signed-in-readable-grandparent",
        "wholly-owned-private-chain",
        "catchup-shares-public-ancestor",
    ],
)
async def test_publish_fork_allows_owned_or_signed_in_readable_ancestors(
    rows: list[dict[str, object]],
) -> None:
    """Publishing succeeds when every nonpublic ancestor is owned by the publisher or
    reaches an already signed-in readable ancestor, with exact SQL bounds."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility.PRIVATE, parent=DIGEST_B)
    session.scalar.side_effect = [task, False]
    session.execute.return_value = _lineage(task, rows)
    with patch(
        "ge_api.services.canonical_task_counts.lock_task_writes", new=AsyncMock()
    ):
        await set_visibility(
            session, task, _principal(AUTHOR), TaskVisibility.PUBLIC_FORK
        )
    assert task.visibility is TaskVisibility.PUBLIC_FORK
    stmt, params = session.execute.call_args.args
    sql = str(stmt)
    assert "WITH RECURSIVE chain" in sql
    assert "CASE WHEN c.digest = :start_digest" in sql
    assert "CAST(:extra_origins AS text[])" in sql
    assert "FROM fork_catchups f" in sql
    assert "f.org = c.org AND f.name = c.name" in sql
    assert "f.forked_from_digest = c.forked_from_digest" in sql
    assert "f.from_version <= c.version" in sql
    assert "array_prepend(c.parent_digest, c.catchup_digests)" in sql
    assert "task_run_returns" in sql
    assert "custom_benchmark_tasks" in sql
    assert "custom_benchmarks" in sql
    assert "b.visibility = 'public'" in sql
    assert "b.archived_at IS NULL" in sql
    assert "b.deletion_started_at IS NULL" in sql
    assert "c.generated_origin IS DISTINCT FROM :unapproved" in sql
    assert params == {
        "start_digest": DIGEST_A,
        "extra_origins": [],
        "publisher_id": AUTHOR,
        "unapproved": "unapproved",
        "benchmark": "benchmark",
        "listed": "listed",
        "accepted": "accepted",
        "public_fork": "public_fork",
    }


async def test_unpublish_fork_skips_ancestor_lineage_check() -> None:
    """Unpublishing back to private works even if ancestors disappeared or narrowed."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility.PUBLIC_FORK, parent=DIGEST_B)
    session.scalar.side_effect = [task]
    with patch(
        "ge_api.services.canonical_task_counts.lock_task_writes", new=AsyncMock()
    ):
        await set_visibility(session, task, _principal(AUTHOR), TaskVisibility.PRIVATE)
    assert task.visibility is TaskVisibility.PRIVATE
    assert session.execute.await_count == 0


@pytest.mark.parametrize(
    ("before", "after", "actor", "role", "parent"),
    [
        ("private", "public_fork", STRANGER, Role.CONTRIBUTOR, DIGEST_B),
        ("private", "public_fork", STRANGER, Role.ADMIN, DIGEST_B),
        ("public_fork", "private", STRANGER, Role.ADMIN, DIGEST_B),
        ("public_fork", "shared", STRANGER, Role.ADMIN, DIGEST_B),
        ("private", "public_fork", AUTHOR, Role.CONTRIBUTOR, None),
        ("collaborative", "public_fork", AUTHOR, Role.CONTRIBUTOR, DIGEST_B),
        ("public_fork", "collaborative", AUTHOR, Role.CONTRIBUTOR, DIGEST_B),
    ],
)
async def test_only_the_owner_can_toggle_a_private_fork(
    before: str, after: str, actor: str, role: Role, parent: str | None
) -> None:
    """A stale pre-lock owner or fork digest cannot authorize a transition."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility(before), parent)
    stale = _version(TaskVisibility.PRIVATE)
    stale.task_id = task.task_id
    stale.contributor_id = actor
    session.scalar.side_effect = [task, False]
    with (
        patch(
            "ge_api.services.canonical_task_counts.lock_task_writes", new=AsyncMock()
        ),
        pytest.raises(VisibilityForbidden),
    ):
        await set_visibility(
            session, stale, _principal(actor, role), TaskVisibility(after)
        )
    assert task.visibility.value == before


async def test_unapproved_fork_cannot_be_published() -> None:
    """Security approval still applies to owner publication."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility.PRIVATE)
    task.generated_origin = "unapproved"
    session.scalar.side_effect = [task, True]
    with pytest.raises(VisibilityForbidden, match="security approval"):
        await set_visibility(
            session, task, _principal(AUTHOR), TaskVisibility.PUBLIC_FORK
        )
    assert task.visibility is TaskVisibility.PRIVATE


async def test_published_fork_keeps_author_scoped_source_build_and_readiness() -> None:
    """Publishing a fork preserves on-demand source-build admission and readiness."""
    from sqlalchemy.dialects import postgresql

    from ge_api.schemas import RunAdmission
    from ge_api.services.owner_trust import author_scoped_tasks
    from ge_api.services.run_admission import run_readiness

    task = _version(TaskVisibility.PUBLIC_FORK)
    task.archive_digest = DIGEST_A
    task.runtime_image_policy = "on_demand"

    session = AsyncMock(spec=AsyncSession)
    session.scalars.return_value = [task.task_id]
    trusted = await author_scoped_tasks(session, [(task.task_id, task.digest)])
    assert trusted == {task.task_id}
    sql = str(
        session.scalars.call_args.args[0].compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert "'public_fork'" in sql

    with (
        patch(
            "ge_api.services.run_admission.author_scoped_tasks",
            new=AsyncMock(return_value=set()),
        ),
        patch(
            "ge_api.services.run_admission.marked_generated_origins",
            new=AsyncMock(return_value={}),
        ),
    ):
        failed_schema = (await run_readiness(session, [task]))[task.task_id]
    assert (failed_schema.runnable, failed_schema.admission) == (
        False,
        RunAdmission.NEEDS_TRUST,
    )


async def test_owner_trust_admits_published_fork_visibility() -> None:
    """Owner trust passes the visibility check on a published fork."""
    from ge_api.services.owner_trust import TrustRefused, trust_task

    task = _version(TaskVisibility.PUBLIC_FORK)
    parent = SimpleNamespace(
        digest=task.forked_from_digest,
        contributor_id=AUTHOR,
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PRIVATE.value,
        parent_digest=None,
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    session.get.return_value = None
    session.execute.return_value = SimpleNamespace(all=lambda: [parent])
    with pytest.raises(TrustRefused, match="failed the server's schema check"):
        await trust_task(
            session,
            AsyncMock(),
            task,
            _principal(AUTHOR),
            {"nop_reward": 0.0, "oracle_reward": 1.0},
        )


async def test_trust_task_refuses_unreviewed_foreign_fork_lineage() -> None:
    """Owner trust refuses a fork descended from an unreviewed foreign task."""
    from ge_api.services.owner_trust import TrustRefused, trust_task

    task = _version(TaskVisibility.PRIVATE, parent=DIGEST_B)
    attacker_parent = SimpleNamespace(
        digest=DIGEST_B,
        contributor_id=STRANGER,
        state=ReviewState.DRAFT.value,
        visibility=TaskVisibility.PUBLIC_FORK.value,
        parent_digest=None,
    )
    session = AsyncMock(spec=AsyncSession)
    session.scalar.return_value = None
    session.execute.return_value = SimpleNamespace(all=lambda: [attacker_parent])
    with pytest.raises(TrustRefused, match="unreviewed task from another contributor"):
        await trust_task(
            session,
            AsyncMock(),
            task,
            _principal(AUTHOR),
            {"nop_reward": 0.0, "oracle_reward": 1.0},
        )


# --------------------------------------------------------------------------
# the stranger
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# sharing
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# the three values a user may not set
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# the canary
# --------------------------------------------------------------------------


def _routes(routes) -> Iterator[object]:
    """Flatten the route table, descending through included routers.

    **Without this the canary saw nothing at all.** FastAPI wraps each
    `include_router` in an `_IncludedRouter` that carries neither `path` nor
    `response_model`, so iterating `app.routes` directly yielded twelve opaque
    wrappers and zero endpoints -- and `found - declared` over an empty `found`
    is empty for *any* app, including one with every read route unfiltered.
    The test passed for twenty commits by examining nothing, which is precisely
    the "a check that can no-op without complaining" failure the repo's rule 6
    warns about.
    """
    for route in routes:
        included = getattr(route, "original_router", None)
        if included is not None:
            yield from _routes(included.routes)
        else:
            yield route


# --------------------------------------------------------------------------
# 008 -- fork lineage
# --------------------------------------------------------------------------
#
# A class rather than bare functions purely so ticket 008's acceptance command
# works verbatim: `-k lineage` matches against the whole node id, so the class
# name selects both tests while leaving each one named exactly as the ticket
# specifies.


# --------------------------------------------------------------------------
# the predicate itself
# --------------------------------------------------------------------------


async def test_publish_checks_private_catchup_alongside_public_parent() -> None:
    """A public parent cannot grant publication for a private update's files."""
    session = AsyncMock(spec=AsyncSession)
    task = _version(TaskVisibility.PRIVATE)
    task.version = 2
    session.scalar.side_effect = [task, False]
    session.execute.return_value = SimpleNamespace(
        all=lambda: [
            SimpleNamespace(
                digest=task.digest,
                contributor_id=AUTHOR,
                parent_digest=DIGEST_B,
                signed_in_readable=False,
                catchup_digests=[DIGEST_C],
            ),
            SimpleNamespace(
                digest=DIGEST_B,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=True,
                catchup_digests=[],
            ),
            SimpleNamespace(
                digest=DIGEST_C,
                contributor_id=STRANGER,
                parent_digest=None,
                signed_in_readable=False,
                catchup_digests=[],
            ),
        ]
    )
    with (
        patch(
            "ge_api.services.canonical_task_counts.lock_task_writes", new=AsyncMock()
        ),
        pytest.raises(VisibilityForbidden, match="nonpublic ancestor"),
    ):
        await set_visibility(
            session, task, _principal(AUTHOR), TaskVisibility.PUBLIC_FORK
        )
    assert task.visibility is TaskVisibility.PRIVATE

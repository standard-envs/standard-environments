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

from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.db.tables import Task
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
    """The enum is complete now even though only the public path is exercised.

    Adding a value later is a migration; carrying an unused one is free. All of
    D17's ladder is present so P4 turns on behaviour rather than shipping
    schema.
    """
    assert {v.value for v in TaskVisibility} == {
        "private",
        "shared",
        "collaborative",
        "rfq_submitted",
        "benchmark",
        "listed",
    }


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

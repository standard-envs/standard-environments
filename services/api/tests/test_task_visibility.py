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
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError

from ge_api.authoring_schemas import TaskWorkspaceRead
from ge_api.db.tables import Task, TaskShare, ValidityGateResult
from ge_api.schemas import Page, TaskDetail, TaskRead
from ge_api.services.visibility import may_edit
from ge_api.testing import as_user
from ge_core.config import get_settings
from ge_core.models.review import ReviewState
from ge_core.models.task import (
    GateError,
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

#: Every route that hands a caller a task row, and how each is protected.
#:
#: Written down rather than inferred, because "is this route filtered" is not a
#: question a machine can answer -- `get_submission` is correctly *not*
#: filtered by D17 and correctly gated on the submission instead. The value of
#: the mapping is that adding a task-returning route without adding a line here
#: fails the build, so the exemption is always a decision someone made on
#: purpose.
TASK_READ_ROUTES: dict[tuple[str, str], str] = {
    ("GET", "/tasks"): "visible_to in list_tasks, on both the page and the count",
    ("GET", "/tasks/{task_id}"): "visible_to in get_task",
    ("POST", "/forks"): "visible_to on the parents; returns only the caller's forks",
    (
        "POST",
        "/forks/{fork_task_id}/update",
    ): "visible_to in fork_updates._sources on the fork and both origin versions; "
    "owner-only, returns the owner's new fork version",
    (
        "POST",
        "/drafts/{draft_id}/versions",
    ): "owner's own draft over their own private task; returns that new version",
    (
        "GET",
        "/custom-benchmarks/{benchmark_id}/tasks",
    ): "owner-only load_owned, then visible_to in member_rows_query",
    (
        "GET",
        "/tasks/{task_id}/workspace",
    ): "visible_to in read_task_workspace before bundle materialization",
    ("GET", "/tasks/{org}/{name}/versions"): "visible_to in list_versions",
    (
        "GET",
        "/tasks/{task_id}/tree",
    ): "visible_to in read_visible_task_digest, before any storage read",
    (
        "GET",
        "/datasets/{dataset_id}/tasks",
    ): "visible_to in list_publication_tasks, on both the page and the count",
    (
        "PATCH",
        "/tasks/{task_id}/visibility",
    ): "_own_task applies visible_to before set_visibility, which is author-only",
    ("POST", "/bundles"): "ingest; the caller authored what comes back",
    (
        "POST",
        "/uploads/{session_id}/finalize",
    ): "ingest as POST /bundles, on the caller's own upload session",
    ("GET", "/bundles/{digest}"): "visible_to in get_bundle",
    (
        "GET",
        "/review/submissions/{submission_id}",
    ): "gated on submission ownership or can_review, deliberately not on D17",
}

#: Response models that carry a task row out of the service.
_TASK_BEARING = {TaskRead, TaskDetail, TaskWorkspaceRead, Page[TaskRead]}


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


def _carries_task(model: object, seen: frozenset[object] = frozenset()) -> bool:
    """Whether a response model hands a task row out, at any nesting depth.

    Recursive rather than one level deep. `BundleIngestResponse` and
    `SubmissionDetail` embed a `TaskRead` directly, but
    `Page[DatasetTaskRead]` embeds one *inside* its item model -- a one-level
    walk stops at `DatasetTaskRead` and reports no task, which would let a
    dataset-shaped read route skip the ledger entirely.

    `seen` guards the cycle a self-referencing model would otherwise create.
    """
    if model in _TASK_BEARING:
        return True
    if model in seen:
        return False
    seen = seen | {model}
    for field in getattr(model, "model_fields", {}).values():
        annotation = field.annotation
        candidates = (annotation, *getattr(annotation, "__args__", ()))
        if any(_carries_task(candidate, seen) for candidate in candidates):
            return True
    return False


def _task_bearing_routes(app) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for route in _routes(app.routes):
        model = getattr(route, "response_model", None)
        if model is not None and _carries_task(model):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                found.add((method, route.path))
    return found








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















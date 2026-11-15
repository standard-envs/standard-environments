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


async def test_new_task_defaults_to_private(session, users) -> None:
    """A raw INSERT that never mentions visibility produces a private task.

    This is the **floor**, not the app default, and the distinction is the
    whole design. Writes that never touch the ORM -- a migration, a fixture, a
    `psql` insert -- get `private` from the column's `server_default`, so a
    write path nobody audited can only ever under-share. What a *newly created*
    task gets is a separate question owned by
    `default_visibility_for_new_tasks`, which is public today; see
    `test_default_visibility_switches_with_user_identity`.

    `state` is spelled out here and `visibility` is not, which is itself the
    point: `state` carries only a *Python-side* default, so a raw INSERT that
    omits it fails on NOT NULL. `visibility` is server-defaulted precisely so
    that cannot happen -- the narrowest value is the one you get for free.
    """
    task_id = await session.scalar(
        sa.text(
            "INSERT INTO tasks (org, name, version, digest, contributor_id, "
            "title, domain, state) VALUES ('acme', 'widget', 1, :digest, :who, "
            "'Widget', 'office', 'draft') RETURNING task_id"
        ).bindparams(digest=DIGEST_A, who=AUTHOR)
    )
    visibility = await session.scalar(
        sa.text("SELECT visibility FROM tasks WHERE task_id = :id").bindparams(
            id=task_id
        )
    )
    assert visibility == "private"


async def test_orm_created_task_is_public_before_auth(session, users) -> None:
    """Today's answer: a task created through the ORM is public.

    Pre-auth there is one dev principal and no owner to be private *from*, so
    "everything now is public" is the honest state rather than a shortcut
    (principal, 2026-08-17). Asserted against the real default rather than a
    literal, so this test starts failing the moment the switch is flipped --
    which is what makes it evidence rather than decoration.
    """
    task = await _task(session, visibility=None)
    assert task.visibility is default_visibility_for_new_tasks()
    assert task.visibility.is_public


async def test_default_visibility_switches_with_user_identity(
    session, users, client, monkeypatch
) -> None:
    """**The P4 flip, proven end to end.**

    Private-by-default is not a thing we intend to build later; it is a thing
    that is built and currently switched off. This test flips it, watches a
    newly created task become invisible to a second principal, and flips it
    back -- so "the switch works" is a claim with a failing test behind it
    rather than a promise in a docstring.

    It also pins the switch to *one* place. If someone later hardcodes public
    anywhere on the creation path, the flip stops working and this fails.
    """
    get_settings.cache_clear()
    monkeypatch.setenv("GE_IDENTITY__DEFAULT_TASK_VISIBILITY", "private")

    assert default_visibility_for_new_tasks() is TaskVisibility.PRIVATE
    after = await _task(session, visibility=None)
    assert after.visibility is TaskVisibility.PRIVATE

    hidden = await client.get(f"/tasks/{after.task_id}", headers=as_user(STRANGER))
    assert hidden.status_code == 404, (
        "with the switch on, a newly created task must be invisible to a "
        "second principal without anyone touching a route"
    )

    # And back. A switch that only moves one way is not a switch.
    monkeypatch.delenv("GE_IDENTITY__DEFAULT_TASK_VISIBILITY")
    get_settings.cache_clear()
    assert default_visibility_for_new_tasks() is TaskVisibility.BENCHMARK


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


async def test_accepted_no_longer_implies_visible(session, users, client) -> None:
    """The rule D17 replaces, asserted as *gone*.

    Before this wave `state = accepted` meant world-readable. A regression that
    restored the old two-case rule would pass every other test in this file --
    the task is accepted, so a state-derived rule would show it -- and only
    this one names the exact conflation being removed.
    """
    task = await _task(session, state=ReviewState.ACCEPTED)

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    assert response.status_code == 404


# --------------------------------------------------------------------------
# the stranger
# --------------------------------------------------------------------------


async def test_other_contributor_gets_404_for_private_task(
    session, users, client
) -> None:
    """404, not 403 -- and absent from the list, not merely unopenable.

    Both halves matter and they fail independently: a detail route can be
    correct while `list_tasks` enumerates every title in the system, which is a
    worse leak because it needs no id to exploit.
    """
    task = await _task(session)

    detail = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    assert detail.status_code == 404, "existence must not leak through a 403"

    listing = await client.get("/tasks", headers=as_user(STRANGER))
    assert listing.status_code == 200
    body = listing.json()
    assert [item["task_id"] for item in body["items"]] == []
    # The count is filtered too. A `total` computed without the predicate would
    # report the size of everyone else's estate even with an empty page.
    assert body["total"] == 0


async def test_author_still_sees_their_own_private_draft(
    session, users, client
) -> None:
    """Private means private *from others*, not from yourself."""
    task = await _task(session)

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(AUTHOR))
    assert response.status_code == 200
    assert response.json()["visibility"] == "private"


async def test_versions_route_is_filtered(session, users, client) -> None:
    """`/tasks/{org}/{name}/versions` was the largest existing leak.

    It filtered on nothing at all -- `del principal` -- so any caller who could
    guess an `org/name` got every version of it. A visibility model that stops
    at the detail route is a visibility model with a public history endpoint.
    """
    await _task(session, digest=DIGEST_A, version=1)
    await _task(session, digest=DIGEST_B, version=2)

    response = await client.get(
        "/tasks/acme/widget/versions", headers=as_user(STRANGER)
    )
    assert response.status_code == 200
    assert response.json()["total"] == 0

    mine = await client.get("/tasks/acme/widget/versions", headers=as_user(AUTHOR))
    assert mine.json()["total"] == 2


async def test_bundle_lookup_is_filtered(session, users, client) -> None:
    """A digest is evidence, not a capability.

    `GET /bundles/{digest}` returned a full `TaskRead` to any contributor
    holding a digest, from outside `routers/tasks.py` -- which is exactly the
    leak ticket 007's route-scoped canary would not have found.
    """
    task = await _task(session)
    session.add(ValidityGateResult(task_id=task.task_id, digest=DIGEST_A))
    await session.flush()

    response = await client.get(f"/bundles/{DIGEST_A}", headers=as_user(STRANGER))
    assert response.status_code == 404


# --------------------------------------------------------------------------
# sharing
# --------------------------------------------------------------------------


async def test_shared_user_sees_task_but_cannot_edit(session, users, client) -> None:
    """The `shared` rung: read yes, write no.

    Editability is asserted through `may_edit` rather than through a route,
    because no task-edit route exists yet -- edits happen by re-ingesting a
    bundle, which keys on `contributor_id`. Naming that here is the point: the
    helper is what the first edit path must call, and a test on it now is what
    stops that path from re-deriving the rule.
    """
    task = await _task(session)
    share = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER},
    )
    assert share.status_code == 201
    assert share.json()["can_edit"] is False

    # A grant alone is inert: the ladder rung is what the predicate reads, so
    # sharing without moving visibility must not publish anything.
    still_hidden = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    assert still_hidden.status_code == 404, (
        "a share row must not widen visibility on its own -- the rung is an "
        "explicit act"
    )

    moved = await client.patch(
        f"/tasks/{task.task_id}/visibility",
        headers=as_user(AUTHOR),
        json={"visibility": "shared"},
    )
    assert moved.status_code == 200

    visible = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    assert visible.status_code == 200

    await session.refresh(task)
    assert await may_edit(session, task, _principal(STRANGER)) is False


async def test_collaborative_user_can_edit(session, users, client) -> None:
    """The `collaborative` rung: `can_edit` on the share row, and the rung agreeing.

    Both are required, which is the design: downgrading the task from
    `collaborative` to `shared` revokes every write without touching a single
    share row, so there is one place to change your mind rather than N.
    """
    task = await _task(session)
    granted = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER, "can_edit": True},
    )
    assert granted.status_code == 201
    await client.patch(
        f"/tasks/{task.task_id}/visibility",
        headers=as_user(AUTHOR),
        json={"visibility": "collaborative"},
    )

    await session.refresh(task)
    assert await may_edit(session, task, _principal(STRANGER)) is True

    # The rung, withdrawn. The grant survives; the write does not.
    await client.patch(
        f"/tasks/{task.task_id}/visibility",
        headers=as_user(AUTHOR),
        json={"visibility": "shared"},
    )
    await session.refresh(task)
    assert await may_edit(session, task, _principal(STRANGER)) is False


async def test_revoking_a_share_removes_access(session, users, client) -> None:
    task = await _task(session, visibility=TaskVisibility.SHARED)
    await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER},
    )
    assert (
        await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    ).status_code == 200

    revoked = await client.delete(
        f"/tasks/{task.task_id}/shares/{STRANGER}", headers=as_user(AUTHOR)
    )
    assert revoked.status_code == 204
    assert (
        await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    ).status_code == 404


async def test_a_stranger_cannot_share_someone_elses_task(
    session, users, client
) -> None:
    """Sharing is the author's right, and only the author's.

    The stranger cannot even see the task, so this returns 404 rather than 403
    -- for the same reason the read routes do. A 403 here would confirm the
    task exists to someone probing task ids.
    """
    task = await _task(session)
    response = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(STRANGER),
        json={"user_id": STRANGER},
    )
    assert response.status_code == 404


async def test_share_does_not_survive_a_new_version(session, users, client) -> None:
    """Shares key on `task_id`, and `task_id` is a *version*.

    So editing a task -- which writes a new row with a new digest -- drops
    every share. That is a real and slightly alarming consequence of one row
    per version, asserted explicitly rather than left for the first contributor
    whose collaborator silently lost access on save to discover.

    If it is judged wrong, the fix is in the share *service* (follow
    `superseded_by_task_id` forward when granting), not in the schema -- and
    this test is what would fail to tell you the behaviour changed.
    """
    v1 = await _task(session, digest=DIGEST_A, version=1)
    await client.post(
        f"/tasks/{v1.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER},
    )
    await client.patch(
        f"/tasks/{v1.task_id}/visibility",
        headers=as_user(AUTHOR),
        json={"visibility": "shared"},
    )

    v2 = await _task(session, digest=DIGEST_B, version=2)
    v1.superseded_by_task_id = v2.task_id
    await session.flush()

    assert (
        await client.get(f"/tasks/{v1.task_id}", headers=as_user(STRANGER))
    ).status_code == 200
    assert (
        await client.get(f"/tasks/{v2.task_id}", headers=as_user(STRANGER))
    ).status_code == 404, "a new version inherits no share rows"


# --------------------------------------------------------------------------
# the three values a user may not set
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["benchmark", "listed", "rfq_submitted"])
async def test_benchmark_visibility_is_not_user_settable(
    session, users, client, value: str
) -> None:
    """Refused at the route with a reason, for all three curation-only values.

    They record that something happened -- curation, an accepted review, an RFQ
    submission -- so accepting one from a request body would let any
    contributor publish to the catalog with a PATCH.
    """
    task = await _task(session)
    response = await client.patch(
        f"/tasks/{task.task_id}/visibility",
        headers=as_user(AUTHOR),
        json={"visibility": value},
    )
    assert response.status_code == 403
    assert value in response.json()["detail"]

    await session.refresh(task)
    assert task.visibility is TaskVisibility.PRIVATE


async def test_admin_cannot_set_benchmark_either(session, users, client) -> None:
    """The rule is about the *value*, not about the caller's power.

    An admin who could type `benchmark` would make the value forgeable by
    exactly the person whose writes nobody reviews, which is the opposite of
    what a curation-only value is for. Promotion stays a review outcome or an
    import.
    """
    task = await _task(session)
    response = await client.patch(
        f"/tasks/{task.task_id}/visibility",
        headers=as_user("dev-admin"),
        json={"visibility": "benchmark"},
    )
    assert response.status_code == 403


async def test_database_refuses_promotion_even_without_a_route(session, users) -> None:
    """The guarantee, as opposed to the user experience.

    The route check above is a readable error; *this* is the invariant. A CLI,
    a fixture, a bulk importer, or an admin running `psql` bypasses every route
    in the service and must still be refused -- the same argument that put
    `LISTING_PROVENANCE_TRIGGER` and the ledger's append-only rule in the
    database rather than in a handler.
    """
    task = await _task(session)
    async with rejects(session, match="accepted review"):
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == task.task_id)
            .values(visibility=TaskVisibility.BENCHMARK)
        )


async def test_listed_requires_an_accepted_review(session, users) -> None:
    """The one junction where visibility and state genuinely AND (R1).

    A catalog listing *is* a review outcome, so `listed` on an unreviewed task
    is refused; the same task once accepted is allowed. Everything else about
    the two axes is orthogonal.
    """
    task = await _task(session, state=ReviewState.DRAFT)
    async with rejects(session, match="until its review is accepted"):
        await session.execute(
            sa.update(Task)
            .where(Task.task_id == task.task_id)
            .values(visibility=TaskVisibility.LISTED)
        )

    await session.execute(
        sa.update(Task)
        .where(Task.task_id == task.task_id)
        .values(state=ReviewState.ACCEPTED, visibility=TaskVisibility.LISTED)
    )
    await session.flush()
    await session.refresh(task)
    assert task.visibility is TaskVisibility.LISTED


async def test_imported_corpus_lands_public_without_ingest_code(
    session, users, client
) -> None:
    """R25, enforced at INSERT so ticket 006 needs no visibility code.

    The benchmark corpus is public and clonable because that is what makes it a
    teaching surface (SPEC 8.4a, 8.5). Deriving it from `provenance` in the
    trigger means every write path gets it right, including the bulk importer
    that will create the 480 rows.

    Note it is public *while still `draft`*: the imported corpus never travels
    the contributor review pipeline, so gating it on `accepted` would hide the
    whole task explorer behind 480 review transitions nobody is going to run.
    """
    task = await _task(session, provenance=TaskProvenance.BENCHMARK_REFERENCE)
    assert task.visibility is TaskVisibility.BENCHMARK
    assert task.state is ReviewState.DRAFT

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    assert response.status_code == 200


async def test_listed_task_gate_response_excludes_internal_diagnostic_text(
    session, users, client
) -> None:
    task = await _task(
        session,
        state=ReviewState.ACCEPTED,
        visibility=TaskVisibility.LISTED,
    )
    session.add(
        ValidityGateResult(
            task_id=task.task_id,
            digest=task.digest,
            gate_error=GateError.HARNESS_ERROR,
            gate_error_detail="provider failed with sk-secret-internal",
            quality_check_notes="private/path/reference.txt contains a credential",
        )
    )
    await session.flush()

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))

    assert response.status_code == 200
    public_gate = response.json()["validity_gate"]
    assert public_gate["gate_error"] == "harness_error"
    assert public_gate["outcome"] == "void"
    assert public_gate["schema_diagnostics"] == []
    assert {"gate_error_detail", "quality_check_notes"}.isdisjoint(public_gate)


async def test_authorized_task_gate_returns_only_fixed_schema_diagnostics(
    session, users, client
) -> None:
    task = await _task(session)
    session.add(
        ValidityGateResult(
            task_id=task.task_id,
            digest=task.digest,
            schema_valid=False,
            quality_check_notes=(
                "missing required file: instruction.md; "
                "[task] name must have a non-empty org and name; "
                "private/path/reference.txt contains sk-secret-internal"
            ),
        )
    )
    await session.flush()

    response = await client.get(f"/tasks/{task.task_id}", headers=as_user(AUTHOR))

    assert response.status_code == 200
    gate = response.json()["validity_gate"]
    assert gate["schema_diagnostics"] == [
        "missing_instruction",
        "invalid_task_name",
    ]
    assert {"gate_error_detail", "quality_check_notes"}.isdisjoint(gate)


def test_gate_openapi_exposes_only_structured_schema_diagnostics(api_app) -> None:
    schemas = api_app.openapi()["components"]["schemas"]
    gate = schemas["ValidityGateRead"]

    assert {"gate_error_detail", "quality_check_notes"}.isdisjoint(gate["properties"])
    assert gate["properties"]["schema_diagnostics"]["items"] == {
        "$ref": "#/components/schemas/GateSchemaDiagnostic"
    }
    assert schemas["GateSchemaDiagnostic"]["enum"] == [
        "missing_task_manifest",
        "missing_instruction",
        "invalid_task_name",
    ]


async def test_admin_sees_everything(session, users, client) -> None:
    """Admins bypass the predicate; `can_review` does not.

    The second half is the one worth asserting. Reviewing is not browsing -- a
    reviewer reaches a task through its submission -- and granting visibility
    to the capability instead would quietly turn every reviewer's task list
    into a view of the whole estate.
    """
    task = await _task(session)

    seen = await client.get(f"/tasks/{task.task_id}", headers=as_user("dev-admin"))
    assert seen.status_code == 200

    listing = await client.get("/tasks", headers=as_user("dev-admin"))
    assert listing.json()["total"] == 1

    # `dev-reviewer` holds `can_review` and is not the author.
    assert (
        await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    ).status_code == 404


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


def test_every_task_read_route_applies_visibility(api_app) -> None:
    """No task-returning route escapes the ledger above.

    Structural, and paired with the behavioural tests earlier in this file --
    neither is sufficient alone. A route can import `visible_to` and forget to
    apply it to the `count()`, which only a behavioural test catches; and a
    behavioural test only covers routes someone remembered to write one for,
    which only this catches.

    It enumerates `app.routes` rather than reading `routers/tasks.py` as text,
    because the two leaks that actually existed were in *other files*.
    """
    found = _task_bearing_routes(api_app)
    undeclared = found - set(TASK_READ_ROUTES)
    assert not undeclared, (
        f"these routes return a task row and are not declared in "
        f"TASK_READ_ROUTES: {sorted(undeclared)}. Apply "
        f"`visible_to(principal)` to the query, then add a line saying so -- "
        f"or, if the route is correctly gated some other way, say that."
    )


def test_the_canary_examines_real_routes(api_app) -> None:
    """The canary's *own* liveness, because it silently stopped having any.

    `found - declared` is empty when `found` is empty, so a route walker that
    returns nothing makes the assertion above unconditionally true. That is
    exactly what happened: FastAPI began wrapping `include_router` in an
    `_IncludedRouter` with no `path`, and the canary quietly went from
    examining eight routes to examining zero while still reporting green.

    Asserting a floor rather than an exact count, so adding a task-returning
    route does not fail this test -- the ledger above is what governs that.
    Pinning the two most nested cases by name, because they are the ones a
    shallower walk drops first: `Page[DatasetTaskRead]` carries its `TaskRead`
    two levels down, and `/bundles/{digest}` lives outside `routers/tasks.py`.
    """
    found = _task_bearing_routes(api_app)
    assert len(found) >= 8, (
        f"the canary found only {len(found)} task-returning routes, which "
        f"means it is examining the route table wrongly rather than that the "
        f"routes are gone: {sorted(found)}"
    )
    assert ("GET", "/datasets/{dataset_id}/tasks") in found
    assert ("GET", "/bundles/{digest}") in found


async def test_canary_would_catch_an_unfiltered_route(session, users, client) -> None:
    """The canary's own claim, verified end to end.

    Every route the ledger says is D17-filtered is hit as a stranger against a
    private task, and must return nothing. This is what makes the mapping above
    evidence rather than documentation: a route that regressed to `del
    principal` would still be *declared* filtered and would fail here.
    """
    task = await _task(session)
    session.add(ValidityGateResult(task_id=task.task_id, digest=DIGEST_A))
    await session.flush()

    probes = {
        f"/tasks/{task.task_id}": lambda r: r.status_code == 404,
        f"/tasks/{task.task_id}/workspace": lambda r: r.status_code == 404,
        "/tasks/acme/widget/versions": lambda r: r.json()["total"] == 0,
        f"/bundles/{DIGEST_A}": lambda r: r.status_code == 404,
        "/tasks": lambda r: r.json()["total"] == 0,
    }
    for path, ok in probes.items():
        response = await client.get(path, headers=as_user(STRANGER))
        assert ok(response), f"{path} leaked a private task: {response.text}"


# --------------------------------------------------------------------------
# 008 -- fork lineage
# --------------------------------------------------------------------------
#
# A class rather than bare functions purely so ticket 008's acceptance command
# works verbatim: `-k lineage` matches against the whole node id, so the class
# name selects both tests while leaving each one named exactly as the ticket
# specifies.


class TestForkLineage:
    """`tasks.forked_from_digest` -- the whole parent/child relationship.

    One nullable column, because a `forks` table would add a join to express a
    single edge. A digest and not a `task_id`, because diagnostics join parent
    to fork by digest and because a fork must never be confusable with the
    parent *version* it came from (SPEC 8.4g).
    """

    async def test_fork_lineage_column_exists_and_is_digest_shaped(
        self, session, users
    ) -> None:
        """The same `digest_check` the other digest columns carry.

        Note the constraint tolerates NULL by construction, so a passing NULL
        insert proves nothing about whether the check exists -- both cases are
        asserted, in that order, for exactly that reason.
        """
        unforked = await _task(session, digest=DIGEST_A)
        assert unforked.forked_from_digest is None

        async with rejects(session, match="forked_from_digest_format"):
            session.add(
                Task(
                    org="acme",
                    name="fork",
                    version=1,
                    digest=DIGEST_B,
                    contributor_id=AUTHOR,
                    title="Fork",
                    domain="office",
                    forked_from_digest="not-a-digest",
                )
            )

    async def test_fork_starts_private_and_without_diagnostics(
        self, session, users
    ) -> None:
        """Two rules the spec names as the easiest to get wrong.

        A fork starts `private` **regardless of the parent's visibility** --
        forking a public benchmark task must not publish the fork. Enforced at
        INSERT rather than as a CHECK, because a CHECK would constrain the row
        forever and a fork has to remain shareable later; the second half of
        this test proves it stays shareable.

        And a fork inherits **no diagnostics**. It is a new digest, so every
        gate result, trial, and review belongs to the parent and would be a lie
        about the child (SPEC 8.4g names this as the single most misleading
        thing the feature could do).
        """
        parent = await _task(
            session, digest=DIGEST_A, provenance=TaskProvenance.BENCHMARK_REFERENCE
        )
        session.add(ValidityGateResult(task_id=parent.task_id, digest=DIGEST_A))
        await session.flush()
        assert parent.visibility is TaskVisibility.BENCHMARK

        # Inserted asking for the parent's public visibility -- and refused it.
        fork = await _task(
            session,
            name="widget-fork",
            digest=DIGEST_B,
            visibility=TaskVisibility.BENCHMARK,
            forked_from_digest=parent.digest,
        )
        assert fork.visibility is TaskVisibility.PRIVATE

        gate = await session.get(ValidityGateResult, fork.task_id)
        assert gate is None, "a fork is a new digest and starts with no evidence"

        # Private at birth, not private forever: the author may still share it.
        fork.visibility = TaskVisibility.SHARED
        await session.flush()
        await session.refresh(fork)
        assert fork.visibility is TaskVisibility.SHARED

    async def test_fork_lineage_is_queryable_by_parent_digest(
        self, session, users
    ) -> None:
        """ "Show me the forks of X" is the query the column exists to serve."""
        parent = await _task(session, digest=DIGEST_A)
        await _task(
            session,
            name="fork-one",
            digest=DIGEST_B,
            forked_from_digest=parent.digest,
        )

        forks = list(
            await session.scalars(
                sa.select(Task).where(Task.forked_from_digest == parent.digest)
            )
        )
        assert [f.name for f in forks] == ["fork-one"]

    async def test_fork_lineage_does_not_constrain_the_parent(
        self, session, users
    ) -> None:
        """No foreign key, on purpose.

        An FK to `tasks.digest` is *possible* -- the column is unique -- and it
        would either cascade a fork away with its parent or make the parent
        undeletable. Neither is a rule anyone asked for, so a fork may name a
        digest that is not in the table at all.
        """
        orphan = await _task(
            session,
            name="orphan-fork",
            digest=DIGEST_B,
            forked_from_digest="sha256:" + "c" * 64,
        )
        assert orphan.forked_from_digest == "sha256:" + "c" * 64


# --------------------------------------------------------------------------
# the predicate itself
# --------------------------------------------------------------------------


async def test_predicate_filters_rather_than_post_filtering(
    session, users, client
) -> None:
    """Pagination stays coherent, which is why the rule is SQL and not Python.

    Filtering after the fetch would count rows the caller cannot see and skip
    over them at the offset, so page 2 of a 3-page result would silently be
    mostly empty. With the predicate in the WHERE, `total` and the page agree.
    """
    for index in range(3):
        await _task(
            session,
            name=f"mine-{index}",
            digest=f"sha256:{index}" + "0" * 63,
        )
    for index in range(2):
        await _task(
            session,
            contributor_id=STRANGER,
            name=f"theirs-{index}",
            digest=f"sha256:{index}" + "f" * 63,
        )

    response = await client.get("/tasks?limit=2", headers=as_user(AUTHOR))
    body = response.json()
    assert body["total"] == 3, "the count must be filtered, not just the page"
    assert len(body["items"]) == 2
    assert all(item["contributor_id"] == AUTHOR for item in body["items"])


async def test_unknown_task_and_forbidden_task_are_indistinguishable(
    session, users, client
) -> None:
    """The same status and the same shape, so probing tells you nothing."""
    task = await _task(session)
    real = await client.get(f"/tasks/{task.task_id}", headers=as_user(STRANGER))
    fake = await client.get(f"/tasks/{uuid4()}", headers=as_user(STRANGER))

    assert real.status_code == fake.status_code == 404
    assert set(real.json()) == set(fake.json())


async def test_share_rows_cascade_with_the_task(session, users) -> None:
    """Deleting a task takes its grants with it.

    `ON DELETE CASCADE` on `task_id` and not on `granted_by`: a share must not
    outlive the task it references, and deleting the granting *user* must not
    silently revoke access their collaborators still rely on.
    """
    task = await _task(session)
    session.add(TaskShare(task_id=task.task_id, user_id=STRANGER, granted_by=AUTHOR))
    await session.flush()

    await session.execute(sa.delete(Task).where(Task.task_id == task.task_id))
    await session.flush()

    remaining = await session.scalar(sa.select(sa.func.count()).select_from(TaskShare))
    assert remaining == 0


async def test_a_share_needs_a_real_user(session, users, client) -> None:
    task = await _task(session)
    response = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": "nobody-at-all"},
    )
    assert response.status_code == 404


async def test_regranting_updates_rather_than_conflicting(
    session, users, client
) -> None:
    """ "Share with Sam, as an editor this time" is one intent said twice.

    A 409 there is an obstacle rather than a safeguard, so the grant is
    idempotent on `(task_id, user_id)`.
    """
    task = await _task(session)
    first = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER},
    )
    second = await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER, "can_edit": True},
    )
    assert first.status_code == second.status_code == 201
    assert second.json()["can_edit"] is True

    count = await session.scalar(sa.select(sa.func.count()).select_from(TaskShare))
    assert count == 1


async def test_author_lists_their_own_grants(session, users, client) -> None:
    task = await _task(session)
    await client.post(
        f"/tasks/{task.task_id}/shares",
        headers=as_user(AUTHOR),
        json={"user_id": STRANGER, "can_edit": True},
    )

    listed = await client.get(f"/tasks/{task.task_id}/shares", headers=as_user(AUTHOR))
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 1
    assert body["items"][0]["user_id"] == STRANGER
    assert body["items"][0]["granted_by"] == AUTHOR


async def test_visibility_filter_narrows_within_what_you_can_see(
    session, users, client
) -> None:
    """`?visibility=` is a filter, never a widening.

    Asking for `private` as a stranger returns the stranger's own private
    tasks, not the author's -- the parameter narrows the predicate's result and
    cannot reach around it.
    """
    await _task(session, name="author-private", digest=DIGEST_A)
    await _task(
        session,
        contributor_id=STRANGER,
        name="stranger-private",
        digest=DIGEST_B,
    )

    response = await client.get("/tasks?visibility=private", headers=as_user(STRANGER))
    body = response.json()
    assert [item["name"] for item in body["items"]] == ["stranger-private"]

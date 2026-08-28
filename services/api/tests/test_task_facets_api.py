"""Gap 7: `GET /tasks/facets` — distinct values and counts for one task column.

This is the index a sector chip row is built from. Without it the frontend
walks `GET /tasks` page by page to derive the same tally — three requests for
today's 480 tasks, growing with the corpus, for a number one `GROUP BY`
answers.

`tasks.domain` is the sector, and nothing here invented that: the UI lane
traced it from the APEX adapter's `apex_domain` metadata through the loader and
`services/bundles.py`'s promotion to the column that `GET /tasks?domain=` has
always filtered on. The facet endpoint tallies the column that already exists.

Two properties get most of the attention because both are ways the endpoint
could look right and be wrong: the tally is scoped to the *shared* corpus
rather than to what the caller may see, and it agrees with the filter it feeds.
A chip reading "3" that filters to 2 rows is worse than no chip.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from ge_api.db.tables import (
    CanonicalDatasetPublication,
    CanonicalDatasetTask,
    Dataset,
    Task,
)
from ge_api.testing import as_user
from ge_core.models.review import ReviewState
from ge_core.models.task import TaskProvenance, TaskVisibility

READER = "dev-contributor"
OTHER = "dev-reviewer"


async def _task(
    session: AsyncSession,
    *,
    name: str,
    domain: str,
    category: str | None = None,
    difficulty: str | None = "medium",
    visibility: TaskVisibility = TaskVisibility.BENCHMARK,
    provenance: TaskProvenance = TaskProvenance.BENCHMARK_REFERENCE,
    contributor_id: str = READER,
    superseded_by: Task | None = None,
) -> Task:
    task = Task(
        org="acme",
        name=name,
        version=1,
        digest="sha256:" + hashlib.sha256(name.encode()).hexdigest(),
        contributor_id=contributor_id,
        title=name.title(),
        domain=domain,
        category=category,
        difficulty=difficulty,
        state=ReviewState.DRAFT,
        provenance=provenance,
    )
    task.visibility = visibility
    session.add(task)
    await session.flush()
    if superseded_by is not None:
        task.superseded_by_task_id = superseded_by.task_id
        await session.flush()
    await session.refresh(task)
    return task


@pytest.fixture
async def corpus(session: AsyncSession, users) -> None:
    """Three benchmark sectors with deliberately uneven counts.

    Uneven because the chips are *ranked* by count: equal counts everywhere
    would let a wrong `ORDER BY` pass.
    """
    await _task(
        session, name="bank-a", domain="Investment Banking", category="Research"
    )
    await _task(
        session, name="bank-b", domain="Investment Banking", category="Analysis"
    )
    await _task(session, name="bank-c", domain="Investment Banking")
    await _task(
        session,
        name="law-a",
        domain="Legal",
        category="Research",
        difficulty="hard",
    )
    await _task(session, name="law-b", domain="Legal", difficulty="hard")
    await _task(session, name="med-a", domain="Medicine", difficulty=None)


def _values(body: dict) -> list[tuple[str, int]]:
    return [(v["value"], v["count"]) for v in body["values"]]


async def test_domain_facet_tallies_the_corpus(client, corpus) -> None:
    """The default field, ranked by count."""
    response = await client.get("/tasks/facets", headers=as_user(READER))
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["field"] == "domain"
    assert _values(body) == [
        ("Investment Banking", 3),
        ("Legal", 2),
        ("Medicine", 1),
    ]
    assert body["total"] == 6


async def test_domain_and_category_filters_compose_with_and(client, corpus) -> None:
    response = await client.get(
        "/tasks",
        params={
            "domain": "Investment Banking",
            "category": "Research",
            "visibility": "benchmark",
        },
        headers=as_user(READER),
    )

    assert response.status_code == 200, response.text
    assert {(row["domain"], row["category"]) for row in response.json()["items"]} == {
        ("Investment Banking", "Research")
    }


async def test_category_facet_omits_nulls(client, corpus) -> None:
    response = await client.get(
        "/tasks/facets", params={"field": "category"}, headers=as_user(READER)
    )

    assert response.status_code == 200, response.text
    assert _values(response.json()) == [("Research", 2), ("Analysis", 1)]
    assert response.json()["total"] == 6


async def test_facets_route_is_not_swallowed_by_the_task_id_route(
    client, corpus
) -> None:
    """`/tasks/facets` is a literal path, and `/tasks/{task_id}` is a UUID one.

    FastAPI matches in registration order, so this 422s on a path that exists
    if `/facets` is ever registered after `/{task_id}`. The failure is silent
    in review and obvious here.
    """
    response = await client.get("/tasks/facets", headers=as_user(READER))
    assert response.status_code == 200, (
        f"/tasks/facets was matched by another route: {response.status_code} "
        f"{response.text}"
    )


async def test_facet_counts_agree_with_the_filter_they_feed(client, corpus) -> None:
    """**The property that makes a chip trustworthy.**

    Every value the facet reports is handed back as
    `?domain=X&visibility=benchmark` on `GET /tasks`, and the two totals must
    match. A facet that counts on a different scope from the list it links to
    produces chips that lie, and nothing else in the suite would catch it.

    Both parameters, because that is the documented contract on the facets
    route. `test_the_pairing_is_load_bearing` below is what proves the second
    one is doing work rather than decorating the query.
    """
    body = (await client.get("/tasks/facets", headers=as_user(READER))).json()
    assert _values(body), "an empty tally would make this test vacuous"

    for value, count in _values(body):
        # `params=` rather than an f-string: "Investment Banking" has a space,
        # and hand-encoding it is how a test starts asserting against a query
        # nobody sent.
        page = (
            await client.get(
                "/tasks",
                params={"domain": value, "visibility": "benchmark"},
                headers=as_user(READER),
            )
        ).json()
        assert page["total"] == count, (
            f"facet says {count} tasks in {value!r} but the paired query "
            f"returns {page['total']}"
        )


async def test_the_pairing_is_load_bearing(client, session, corpus) -> None:
    """**Why the contract names two parameters, demonstrated.**

    The facets endpoint tallies the shared corpus; `GET /tasks` shows what the
    *caller* may see. With a private task of the caller's own in a tallied
    domain those scopes diverge, and a chip linking to `?domain=` alone reads
    one number and lands on a longer list.

    Asserted as a real divergence rather than described in a docstring: the
    unpaired query must return *more* than the chip count, and the paired one
    must return exactly it. If someone later "fixes" the mismatch by making
    the tally principal-scoped, the first assertion fails and they are forced
    to read why that is the wrong direction.
    """
    await _task(
        session,
        name="private-bank",
        domain="Investment Banking",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        contributor_id=READER,
    )

    chip_count = dict(
        _values((await client.get("/tasks/facets", headers=as_user(READER))).json())
    )["Investment Banking"]
    assert chip_count == 3, "the tally must stay corpus-scoped"

    unpaired = (
        await client.get(
            "/tasks",
            params={"domain": "Investment Banking"},
            headers=as_user(READER),
        )
    ).json()
    paired = (
        await client.get(
            "/tasks",
            params={"domain": "Investment Banking", "visibility": "benchmark"},
            headers=as_user(READER),
        )
    ).json()

    assert unpaired["total"] == chip_count + 1, (
        "the caller's own private task should make the unpaired list longer "
        "than the chip count -- if it does not, this test has stopped "
        "demonstrating why the contract needs both parameters"
    )
    assert paired["total"] == chip_count


async def test_a_stranger_sees_the_pairing_agree_anyway(
    client, session, corpus
) -> None:
    """The divergence is the owner's alone; nobody else can even see it.

    A second principal cannot see READER's private task, so paired and
    unpaired agree for them. Worth pinning because it locates the mismatch
    precisely -- it is a scope difference, not a broken filter, and it affects
    exactly the people who own private work in a tallied domain.
    """
    await _task(
        session,
        name="private-bank-2",
        domain="Investment Banking",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        contributor_id=READER,
    )

    unpaired = (
        await client.get(
            "/tasks",
            params={"domain": "Investment Banking"},
            headers=as_user(OTHER),
        )
    ).json()
    assert unpaired["total"] == 3


async def test_difficulty_is_facetable_and_skips_nulls(client, corpus) -> None:
    """`total` counts the corpus; the values count only tasks that have one.

    The gap between them is exactly the tasks with a null difficulty, which is
    why both numbers are reported rather than just the sum.
    """
    body = (
        await client.get("/tasks/facets?field=difficulty", headers=as_user(READER))
    ).json()
    assert body["field"] == "difficulty"
    assert _values(body) == [("medium", 3), ("hard", 2)]
    assert body["total"] == 6
    assert sum(count for _, count in _values(body)) == 5, (
        "the null-difficulty task must be in `total` and absent from `values`"
    )


async def test_private_tasks_never_reach_the_tally(client, session, corpus) -> None:
    """A sector index is a statement about the shared corpus.

    Two people must not disagree about how many tasks a sector has, so the
    caller's own private drafts are excluded even though `visible_to` would
    admit them. Asserted from the author's own view, which is the only view
    that could see the difference.
    """
    await _task(
        session,
        name="secret-bank",
        domain="Investment Banking",
        visibility=TaskVisibility.PRIVATE,
        provenance=TaskProvenance.CONTRIBUTED,
        contributor_id=READER,
    )

    body = (await client.get("/tasks/facets", headers=as_user(READER))).json()
    assert dict(_values(body))["Investment Banking"] == 3, (
        "the author's own private task inflated the shared sector tally"
    )
    assert body["total"] == 6


async def test_every_principal_sees_the_same_tally(client, corpus) -> None:
    """The corollary: the index is identical for everyone, so it can be cached
    reasoning-wise and quoted between users without qualification."""
    first = (await client.get("/tasks/facets", headers=as_user(READER))).json()
    second = (await client.get("/tasks/facets", headers=as_user(OTHER))).json()
    assert first == second


async def test_superseded_versions_are_excluded(client, session, corpus) -> None:
    """Matching `GET /tasks`'s default, so the chip and the list agree.

    A contributor with six iterations must count once, exactly as they appear
    once in the list this facet links to.
    """
    current = await _task(session, name="med-b", domain="Medicine")
    await _task(session, name="med-a-old", domain="Medicine", superseded_by=current)

    body = (await client.get("/tasks/facets", headers=as_user(READER))).json()
    assert dict(_values(body))["Medicine"] == 2, (
        "a superseded version was counted; the chip now disagrees with ?domain="
    )


async def test_dataset_facets_keep_a_superseded_pinned_version(
    client, session, users
) -> None:
    """A named dataset's facets describe its exact pinned task versions.

    The catalog view hides superseded tasks, but dataset membership pins an
    exact version. Its facet totals and values must therefore use the same
    exception as ``GET /tasks?dataset_id=`` or the facet can disagree with the
    list it filters.
    """
    successor = await _task(
        session,
        name="pinned-successor",
        domain="Current domain",
        category="Current category",
    )
    pinned = await _task(
        session,
        name="pinned-original",
        domain="Archived domain",
        category="Archived category",
        superseded_by=successor,
    )
    dataset = Dataset(
        name="pinned-facets",
        org="harbor",
        version="1.0.0",
        description="Pinned facet regression corpus",
        content_hash="sha256:" + hashlib.sha256(b"pinned-facets-content").hexdigest(),
        task_count=1,
    )
    session.add(dataset)
    await session.flush()
    session.add(
        CanonicalDatasetPublication(
            dataset_id=dataset.dataset_id,
            name=dataset.name,
            version=dataset.version,
            source_revision_kind="git_commit",
            source_revision_value=hashlib.sha256(b"pinned-facets-source").hexdigest()[
                :40
            ],
            manifest_digest="sha256:"
            + hashlib.sha256(b"pinned-facets-manifest").hexdigest(),
            manifest_format="ge.harbor-dataset-manifest/v1",
            converter_name="harbor-convert",
            converter_version="0.4.1",
            converter_source_commit=hashlib.sha256(
                b"pinned-facets-converter"
            ).hexdigest()[:40],
            converter_mapping_digest="sha256:"
            + hashlib.sha256(b"pinned-facets-mapping").hexdigest(),
            harbor_version="1.2.3",
            source_upstream="https://example.invalid/pinned-facets",
            source_digest="sha256:"
            + hashlib.sha256(b"pinned-facets-source-digest").hexdigest(),
            license_expression="Apache-2.0",
            license_source="https://example.invalid/LICENSE",
            notices=[],
            source_published_at=datetime(2026, 6, 18, tzinfo=UTC),
            created_by="dev-admin",
        )
    )
    await session.flush()
    session.add(
        CanonicalDatasetTask(
            dataset_id=dataset.dataset_id,
            ordinal=0,
            source_task_id="pinned-original",
            harbor_name="harbor/pinned-original",
            bundle_path="tasks/pinned-original",
            task_id=pinned.task_id,
            task_digest=pinned.digest,
            bundle_manifest_digest="sha256:"
            + hashlib.sha256(b"pinned-facets-bundle").hexdigest(),
            step_count=1,
            verifier_environment_mode="separate",
            environment_type="docker",
            criterion_count=1,
            dimensions=["correctness"],
            app_identities=["pinned-facets-app"],
        )
    )
    await session.flush()

    facet = (
        await client.get(
            "/tasks/facets",
            params={"dataset_id": str(dataset.dataset_id), "field": "category"},
            headers=as_user(READER),
        )
    ).json()
    filtered = (
        await client.get(
            "/tasks",
            params={
                "dataset_id": str(dataset.dataset_id),
                "category": "Archived category",
                "visibility": "benchmark",
            },
            headers=as_user(READER),
        )
    ).json()

    assert facet["total"] == filtered["total"] == 1
    assert _values(facet) == [("Archived category", 1)]
    assert [item["task_id"] for item in filtered["items"]] == [str(pinned.task_id)]


async def test_an_unfacetable_field_is_refused(client, corpus) -> None:
    """A closed enum, not a column name.

    The value reaches a `GROUP BY`. Accepting free text would be an injection
    surface and an enumeration one -- tallying `contributor_id` would read off
    the shape of everyone's estate from the counts alone.
    """
    for field in ("contributor_id", "digest", "visibility", "; DROP TABLE tasks"):
        response = await client.get(
            f"/tasks/facets?field={field}", headers=as_user(READER)
        )
        assert response.status_code == 422, f"{field!r} was accepted: {response.text}"


async def test_an_empty_corpus_returns_an_empty_tally(client, users) -> None:
    """No tasks is a valid answer, not an error."""
    body = (await client.get("/tasks/facets", headers=as_user(READER))).json()
    assert body["values"] == []
    assert body["total"] == 0


async def test_facets_stay_out_of_shared_caches(client, corpus) -> None:
    """It lives under `/tasks/`, which the private boundary already covers."""
    response = await client.get("/tasks/facets", headers=as_user(READER))
    cache_control = response.headers["cache-control"].casefold()
    assert "private" in cache_control and "no-store" in cache_control
    assert "x-dev-user" in response.headers["vary"].casefold()

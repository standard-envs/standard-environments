"""Custom benchmarks are owner-only, registry-checked, and never join the catalog."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa

from ge_api.db.tables import CustomBenchmark, Task
from ge_api.services import custom_benchmarks
from ge_api.services.custom_benchmarks import append_forks
from ge_api.services.lock_order import forget_for_harness
from ge_api.services.score_projection import project_before_locks
from ge_api.testing import as_user
from ge_core.models.review import ReviewState

#: The taxonomy route's body as the web tests serve it.
WEB_TAXONOMY = (
    Path(__file__).parents[3] / "web/src/data/__fixtures__/benchmark-taxonomy.json"
)

OWNER = "dev-contributor"
STRANGER = "dev-reviewer"
ADMIN = "dev-admin"

BODY = {
    "name": "My agents benchmark",
    "description": "Forks I am tuning",
    "domain_keys": ["software_computing", "business_operations"],
    "capability_keys": ["coding_software_maintenance"],
    "environment_keys": ["terminal_shell"],
    "tags": ["tuning", " tuning ", ""],
}


async def _create(client, body=None, user=OWNER):
    """Create a benchmark over the API and return its body; anything but 201 fails."""
    response = await client.post(
        "/custom-benchmarks", json=body or BODY, headers=as_user(user)
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _forks(session, owner: str, count: int) -> list[Task]:
    """Add `count` forks of one parent under `owner`, as the fork service does; each
    batch is its own request and commit, which this session stands in for."""
    forget_for_harness(session)
    parent = Task(
        org="acme",
        name=f"parent-{uuid4().hex[:8]}",
        version=1,
        digest="sha256:" + uuid4().hex + uuid4().hex,
        contributor_id=owner,
        title="Parent",
    )
    session.add(parent)
    await session.flush()
    forks = [
        Task(
            org=owner,
            name=f"{parent.name}-fork-{index}",
            version=1,
            digest="sha256:" + uuid4().hex + uuid4().hex,
            contributor_id=owner,
            title=f"Fork {index}",
            forked_from_digest=parent.digest,
        )
        for index in range(count)
    ]
    session.add_all(forks)
    await session.flush()
    return forks


async def _appended(session, benchmark, forks) -> None:
    """`append_forks` as the fork batch calls it: the forks' queued scores project, the
    benchmark's owners locked first, then it marks in a savepoint."""
    await session.flush()
    await project_before_locks(session, [benchmark.benchmark_id])
    async with session.begin_nested():
        await append_forks(session, benchmark, forks)


async def _benchmark_with_forks(session, client, count: int):
    """Create a benchmark holding `count` fresh forks; returns its id and the forks."""
    created = await _create(client)
    benchmark = await session.get(CustomBenchmark, created["benchmark_id"])
    forks = await _forks(session, OWNER, count)
    await _appended(session, benchmark, forks)
    return created["benchmark_id"], forks


async def test_create_normalizes_and_stays_private(client, users) -> None:
    """A create trims and dedupes its fields and always lands private."""
    created = await _create(client)
    assert created["visibility"] == "private"
    assert created["domain_keys"] == ["software_computing", "business_operations"]
    assert created["tags"] == ["tuning"]
    assert created["taxonomy_version"] == "v1"
    assert created["task_count"] == 0


def _versions(tasks) -> list[dict]:
    """The exact versions of *tasks* as a create or append body names them."""
    return [{"task_id": str(task.task_id), "digest": task.digest} for task in tasks]


async def test_create_takes_the_callers_own_versions_in_order(
    client, session, users
) -> None:
    """One request creates a benchmark and fills it, in the order asked: either
    order of the same versions is kept, so it is not the order they are stored in."""
    forks = await _forks(session, OWNER, 3)

    for name, picked in (("up", [forks[0], forks[2]]), ("down", [forks[2], forks[0]])):
        created = await _create(
            client, {**BODY, "name": name, "tasks": _versions(picked)}
        )
        listed = await client.get(
            f"/custom-benchmarks/{created['benchmark_id']}/tasks",
            headers=as_user(OWNER),
        )

        assert created["task_count"] == 2
        assert [item["task"]["task_id"] for item in listed.json()["items"]] == [
            str(task.task_id) for task in picked
        ]


@pytest.mark.parametrize(
    "case", ["another digest", "a stranger's task", "a task twice", "past the limit"]
)
async def test_a_create_whose_tasks_are_refused_leaves_no_benchmark(
    client, session, users, monkeypatch, case
) -> None:
    """A fill that fails takes the create with it: nothing is listed, and the name
    is free for the next create, so no empty benchmark is left behind."""
    mine, theirs = await _forks(session, OWNER, 2), await _forks(session, STRANGER, 1)
    tasks = _versions(mine)
    if case == "another digest":
        tasks[0]["digest"] = "sha256:" + "0" * 64
    elif case == "a stranger's task":
        tasks += _versions(theirs)
    elif case == "a task twice":
        tasks.append(tasks[0])
    else:
        # Refused after the benchmark row is written, so the rollback is what clears it.
        monkeypatch.setattr(custom_benchmarks, "CUSTOM_BENCHMARK_MEMBER_LIMIT", 1)

    refused = await client.post(
        "/custom-benchmarks", json={**BODY, "tasks": tasks}, headers=as_user(OWNER)
    )
    listed = await client.get("/custom-benchmarks", headers=as_user(OWNER))
    monkeypatch.undo()
    again = await _create(client, {**BODY, "tasks": _versions(mine)})

    assert refused.status_code == 422, refused.text
    assert listed.json()["items"] == []
    assert again["task_count"] == 2


async def test_create_refuses_values_outside_the_registry(client, users) -> None:
    """Taxonomy keys, primaries and caps are checked against the registry (422)."""
    unknown = await client.post(
        "/custom-benchmarks",
        json={**BODY, "domain_keys": ["astrology"]},
        headers=as_user(OWNER),
    )
    assert unknown.status_code == 422
    assert "astrology" in unknown.json()["detail"]

    too_many = await client.post(
        "/custom-benchmarks",
        json={
            **BODY,
            "domain_keys": [
                "software_computing",
                "mathematics",
                "engineering",
                "cybersecurity",
            ],
        },
        headers=as_user(OWNER),
    )
    assert too_many.status_code == 422
    assert "at most 3 domain" in too_many.json()["detail"]

    public = await client.post(
        "/custom-benchmarks",
        json={**BODY, "visibility": "public"},
        headers=as_user(OWNER),
    )
    assert public.status_code == 422
    assert "with Publish" in public.json()["detail"]


async def test_duplicate_live_name_is_a_conflict(client, users) -> None:
    """Two live benchmarks of one owner cannot share a name (409)."""
    await _create(client)
    again = await client.post("/custom-benchmarks", json=BODY, headers=as_user(OWNER))
    assert again.status_code == 409


async def test_another_user_cannot_see_or_touch_it(client, users) -> None:
    """Another user gets 404 on every read and write of someone's benchmark."""
    created = await _create(client)
    benchmark_id = created["benchmark_id"]
    stranger = as_user(STRANGER)

    listed = await client.get("/custom-benchmarks", headers=stranger)
    assert listed.json()["items"] == []
    for response in (
        await client.get(f"/custom-benchmarks/{benchmark_id}", headers=stranger),
        await client.get(f"/custom-benchmarks/{benchmark_id}/tasks", headers=stranger),
        await client.patch(
            f"/custom-benchmarks/{benchmark_id}", json=BODY, headers=stranger
        ),
        await client.put(
            f"/custom-benchmarks/{benchmark_id}/tasks",
            json={"task_ids": [], "expected_task_ids": []},
            headers=stranger,
        ),
        await client.post(
            f"/custom-benchmarks/{benchmark_id}/archive", headers=stranger
        ),
    ):
        assert response.status_code == 404, response.text

    admin = await client.get(
        f"/custom-benchmarks/{benchmark_id}", headers=as_user(ADMIN)
    )
    assert admin.status_code == 200


async def test_members_list_in_order_and_reorder_and_remove(
    session, client, users
) -> None:
    """Members read in ordinal order; a saved order reorders and drops omitted ones."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 3)
    first, second, third = (str(fork.task_id) for fork in forks)

    listed = await client.get(
        f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(OWNER)
    )
    assert [item["task"]["task_id"] for item in listed.json()["items"]] == [
        first,
        second,
        third,
    ]

    reordered = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": [third, first], "expected_task_ids": [first, second, third]},
        headers=as_user(OWNER),
    )
    assert reordered.status_code == 200, reordered.text
    assert reordered.json()["task_count"] == 2
    page = (
        await client.get(
            f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(OWNER)
        )
    ).json()
    assert [(item["ordinal"], item["task"]["task_id"]) for item in page["items"]] == [
        (0, third),
        (1, first),
    ]


async def test_a_stale_order_cannot_drop_a_member_added_since(
    session, client, users
) -> None:
    """A member set read before a new fork arrived is refused (409), never applied."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 2)
    read = [str(fork.task_id) for fork in forks]
    (added,) = await _forks(session, OWNER, 1)
    benchmark = await session.get(CustomBenchmark, benchmark_id)
    await _appended(session, benchmark, [added])
    await session.commit()

    stale = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={"task_ids": list(reversed(read)), "expected_task_ids": read},
        headers=as_user(OWNER),
    )
    assert stale.status_code == 409, stale.text
    assert "reload" in stale.json()["detail"]
    page = (
        await client.get(
            f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(OWNER)
        )
    ).json()
    assert [item["task"]["task_id"] for item in page["items"]] == [
        *read,
        str(added.task_id),
    ]


async def test_reorder_cannot_add_a_task(session, client, users) -> None:
    """An id that is not already a member is refused; only forking adds."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 1)
    (outsider,) = await _forks(session, OWNER, 1)
    refused = await client.put(
        f"/custom-benchmarks/{benchmark_id}/tasks",
        json={
            "task_ids": [str(forks[0].task_id), str(outsider.task_id)],
            "expected_task_ids": [str(forks[0].task_id)],
        },
        headers=as_user(OWNER),
    )
    assert refused.status_code == 409
    page = (
        await client.get(
            f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(OWNER)
        )
    ).json()
    assert page["total"] == 1


async def test_archive_hides_it_and_makes_it_read_only(client, users) -> None:
    """An archived benchmark leaves the list and refuses edits and forks."""
    created = await _create(client)
    benchmark_id = created["benchmark_id"]
    archived = await client.post(
        f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(OWNER)
    )
    assert archived.status_code == 200
    assert archived.json()["archived_at"] is not None

    assert (await client.get("/custom-benchmarks", headers=as_user(OWNER))).json()[
        "items"
    ] == []
    detail = await client.get(
        f"/custom-benchmarks/{benchmark_id}", headers=as_user(OWNER)
    )
    assert detail.status_code == 200
    edit = await client.patch(
        f"/custom-benchmarks/{benchmark_id}", json=BODY, headers=as_user(OWNER)
    )
    assert edit.status_code == 409
    again = await client.post(
        f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(OWNER)
    )
    assert again.status_code == 409


async def test_taxonomy_route_serves_the_registry(client, users) -> None:
    """The taxonomy route serves the registry's axes, caps and terms."""
    registry = (
        await client.get("/custom-benchmarks/taxonomy", headers=as_user(OWNER))
    ).json()
    axes = {axis["axis"]: axis for axis in registry["axes"]}
    assert registry["version"] == "v1"
    assert axes["domain"]["max_selections"] == 3
    assert axes["domain"]["requires_primary"] is True
    assert "software_computing" in {term["key"] for term in axes["domain"]["terms"]}


async def test_the_web_tests_serve_the_taxonomy_the_route_serves(client, users) -> None:
    """The web tests' taxonomy is the route's body, so it cannot go stale."""
    served = (
        await client.get("/custom-benchmarks/taxonomy", headers=as_user(OWNER))
    ).json()
    assert json.loads(WEB_TAXONOMY.read_text()) == served


async def test_a_benchmark_spanning_every_domain_is_labelled_multiple(
    client, users
) -> None:
    """Multiple is a benchmark domain the form offers, alone or beside real ones, and
    a benchmark may name every capability."""
    registry = (
        await client.get("/custom-benchmarks/taxonomy", headers=as_user(OWNER))
    ).json()
    axes = {axis["axis"]: axis for axis in registry["axes"]}
    labels = {term["key"]: term["label"] for term in axes["domain"]["terms"]}
    assert labels.get("multiple") == "Multiple"
    every_capability = [term["key"] for term in axes["capability"]["terms"]]
    assert axes["capability"]["max_selections"] == len(every_capability) > 5

    alone = await _create(client, {**BODY, "domain_keys": ["multiple"]})
    assert alone["domain_keys"] == ["multiple"]
    beside = await _create(
        client,
        {
            **BODY,
            "name": "Multiple beside two",
            "domain_keys": ["multiple", "finance_accounting", "mathematics"],
            "capability_keys": every_capability,
        },
    )
    assert beside["domain_keys"] == ["multiple", "finance_accounting", "mathematics"]
    assert beside["capability_keys"] == every_capability
    after = await _create(
        client,
        {
            **BODY,
            "name": "Multiple after a real domain",
            "domain_keys": ["finance_accounting", "multiple"],
        },
    )
    assert after["domain_keys"] == ["finance_accounting", "multiple"]


async def test_custom_benchmarks_never_enter_the_catalog(
    session, client, users
) -> None:
    """A custom benchmark never appears in /datasets."""
    await _benchmark_with_forks(session, client, 2)
    catalog = await client.get("/datasets", headers=as_user(OWNER))
    assert catalog.status_code == 200
    names = {item["name"] for item in catalog.json()["items"]}
    assert BODY["name"] not in names
    count = await session.scalar(
        sa.select(sa.func.count()).select_from(CustomBenchmark)
    )
    assert count == 1


async def test_patch_persists_and_refuses_a_taken_name_or_unknown_key(
    client, users
) -> None:
    """A patch saves its fields and refuses a taken name or an unknown key."""
    created = await _create(client)
    other = await _create(client, {**BODY, "name": "Other set"})
    path = f"/custom-benchmarks/{created['benchmark_id']}"

    edited = await client.patch(
        path,
        json={
            **BODY,
            "name": "Renamed",
            "description": "Now with notes",
            "domain_keys": ["business_operations", "software_computing"],
        },
        headers=as_user(OWNER),
    )
    assert edited.status_code == 200, edited.text
    read = (await client.get(path, headers=as_user(OWNER))).json()
    assert read["name"] == "Renamed"
    assert read["description"] == "Now with notes"
    assert read["domain_keys"] == ["business_operations", "software_computing"]

    unknown = await client.patch(
        path, json={**BODY, "domain_keys": ["no_such_domain"]}, headers=as_user(OWNER)
    )
    assert unknown.status_code == 422, unknown.text
    assert "no_such_domain" in unknown.json()["detail"]

    # Last: the suite shares one session, and a refused flush leaves it to rollback.
    taken = await client.patch(
        path, json={**BODY, "name": other["name"]}, headers=as_user(OWNER)
    )
    assert taken.status_code == 409, taken.text


async def test_custom_benchmark_and_fork_responses_stay_out_of_shared_caches(
    client, users
) -> None:
    """Benchmark and fork responses are private, no-store."""
    created = await _create(client)
    responses = [
        await client.get("/custom-benchmarks", headers=as_user(OWNER)),
        await client.get(
            f"/custom-benchmarks/{created['benchmark_id']}", headers=as_user(OWNER)
        ),
        await client.get(
            f"/custom-benchmarks/{created['benchmark_id']}/tasks",
            headers=as_user(OWNER),
        ),
        await client.post(
            "/forks", json={"task_ids": [str(uuid4())]}, headers=as_user(OWNER)
        ),
    ]
    for response in responses:
        assert response.headers["cache-control"] == "private, no-store", (
            response.request.method,
            response.request.url.path,
        )


async def test_my_benchmarks_list_is_a_page(client, users) -> None:
    """The list is a Page with limit and offset."""
    for index in range(3):
        await _create(client, {**BODY, "name": f"paged {index}"})

    first = await client.get("/custom-benchmarks?limit=2", headers=as_user(OWNER))
    assert first.status_code == 200, first.text
    body = first.json()
    assert (body["total"], body["limit"], body["offset"]) == (3, 2, 0)
    assert len(body["items"]) == 2
    rest = await client.get(
        "/custom-benchmarks?limit=2&offset=2", headers=as_user(OWNER)
    )
    assert len(rest.json()["items"]) == 1


async def test_each_tag_is_at_most_128_characters(client, users) -> None:
    """Code review, PR 575: 20 tags of unbounded length let one caller store
    megabytes per benchmark; the principal chose 128 characters a tag."""
    kept = await _create(client, {**BODY, "name": "long tag", "tags": ["a" * 128]})
    assert kept["tags"] == ["a" * 128]
    refused = await client.post(
        "/custom-benchmarks",
        json={**BODY, "name": "longer tag", "tags": ["a" * 129]},
        headers=as_user(OWNER),
    )
    assert refused.status_code == 422, refused.text


async def test_a_reorder_names_at_most_100_000_tasks(client, users) -> None:
    """Code review, PR 575: the order arrays had no bound; 100,000 sits far above
    any real benchmark (the largest import is about 12,000) and refuses abuse."""
    created = await _create(client, {**BODY, "name": "bounded order"})
    ids = [str(uuid4()) for _ in range(100_001)]
    refused = await client.put(
        f"/custom-benchmarks/{created['benchmark_id']}/tasks",
        json={"task_ids": ids, "expected_task_ids": []},
        headers=as_user(OWNER),
    )
    assert refused.status_code == 422, refused.text[:300]


async def test_taxonomy_keys_are_bounded_before_the_registry_reads_them(
    client, users
) -> None:
    """Code review, PR 575: unbounded key lists were parsed whole and an unknown
    key was echoed back; the schema now stops them first, echoing nothing."""
    long_key = "k" * 129
    refused = await client.post(
        "/custom-benchmarks",
        json={**BODY, "name": "long key", "domain_keys": [long_key]},
        headers=as_user(OWNER),
    )
    assert refused.status_code == 422, refused.text
    assert "at most 128 characters" in refused.text
    assert long_key not in refused.text

    many = await client.post(
        "/custom-benchmarks",
        json={**BODY, "name": "many keys", "capability_keys": ["x"] * 33},
        headers=as_user(OWNER),
    )
    assert many.status_code == 422, many.text
    assert "at most 32 items" in many.text


def _runnable(tasks: list[Task]) -> list[Task]:
    """Give *tasks* a stored bundle and an accepted review, so each reads runnable."""
    for task in tasks:
        task.archive_digest = "sha256:" + uuid4().hex + uuid4().hex
        task.state = ReviewState.ACCEPTED
    return tasks


async def _ask_match(client, tasks: list[Task], user: str = OWNER):
    """POST the exact versions of *tasks* to the match route as *user*."""
    return await client.post(
        "/custom-benchmarks/match",
        json={
            "tasks": [
                {"task_id": str(task.task_id), "digest": task.digest} for task in tasks
            ]
        },
        headers=as_user(user),
    )


async def _match(client, tasks: list[Task], user: str = OWNER):
    """The benchmark the match route names for *tasks*; anything but 200 fails."""
    response = await _ask_match(client, tasks, user)
    assert response.status_code == 200, response.text
    return response.json()["benchmark"]


async def test_match_names_only_a_live_benchmark_of_exactly_those_versions(
    client, session, users
) -> None:
    """Every member and no other, in any order: a superset, a subset, an archived or
    another owner's benchmark never matches, and versions unseen read as gone."""
    benchmark_id, forks = await _benchmark_with_forks(session, client, 2)
    archived_id = (await _create(client, {**BODY, "name": "Retired"}))["benchmark_id"]
    archived_forks = _runnable(await _forks(session, OWNER, 2))
    _runnable(forks)
    await _appended(
        session, await session.get(CustomBenchmark, archived_id), archived_forks
    )
    await session.commit()
    await client.post(
        f"/custom-benchmarks/{archived_id}/archive", headers=as_user(OWNER)
    )

    exact = await _match(client, list(reversed(forks)))
    subset = await _match(client, forks[:1])
    superset = await _match(client, [*forks, archived_forks[0]])
    archived = await _match(client, archived_forks)
    another = await _match(client, forks, user=ADMIN)
    stranger = await _ask_match(client, forks, user=STRANGER)

    assert exact is not None and exact["benchmark_id"] == benchmark_id
    assert exact["task_count"] == 2
    assert subset is None and superset is None
    assert archived is None and another is None
    assert stranger.status_code == 422 and "no longer there" in stranger.text


async def test_match_refuses_a_version_named_twice(client, session, users) -> None:
    """A repeated version is no selection, so it is refused like an append."""
    _, forks = await _benchmark_with_forks(session, client, 1)
    await session.commit()

    response = await client.post(
        "/custom-benchmarks/match",
        json={
            "tasks": [{"task_id": str(forks[0].task_id), "digest": forks[0].digest}] * 2
        },
        headers=as_user(OWNER),
    )

    assert response.status_code == 422, response.text


async def test_match_refuses_a_version_that_cannot_run_or_is_gone(
    client, session, users
) -> None:
    """A pick from a page the browser no longer shows may have stopped being runnable:
    the match names it and its reason instead of configuring a run over it."""
    _, forks = await _benchmark_with_forks(session, client, 2)
    _runnable(forks[:1])
    await session.commit()

    blocked = await _ask_match(client, forks)
    gone = await client.post(
        "/custom-benchmarks/match",
        json={
            "tasks": [
                {"task_id": str(forks[0].task_id), "digest": "sha256:" + "0" * 64}
            ]
        },
        headers=as_user(OWNER),
    )

    assert blocked.status_code == 422, blocked.text
    assert f"{forks[1].org}/{forks[1].name} v1: " in blocked.json()["detail"]
    assert "no stored bundle" in blocked.json()["detail"]
    assert forks[0].name not in blocked.json()["detail"]
    assert gone.status_code == 422 and "no longer there" in gone.json()["detail"]


async def test_match_compares_only_the_newest_benchmarks_holding_the_first_version(
    client, session, users, monkeypatch
) -> None:
    """The match reads a bounded number of the caller's benchmarks: past it, an older
    exact match is not found and the selection makes a new benchmark."""
    older_id, forks = await _benchmark_with_forks(session, client, 2)
    newer_id = (await _create(client, {**BODY, "name": "Wider"}))["benchmark_id"]
    extra = await _forks(session, OWNER, 1)
    _runnable([*forks, *extra])
    await _appended(
        session, await session.get(CustomBenchmark, newer_id), [*forks, *extra]
    )
    await session.execute(
        sa.update(CustomBenchmark)
        .where(CustomBenchmark.benchmark_id == older_id)
        .values(updated_at=sa.func.now() - sa.text("interval '1 hour'"))
    )
    await session.commit()

    within = await _match(client, forks)
    monkeypatch.setattr(custom_benchmarks, "MATCH_CANDIDATES", 1)
    past = await _match(client, forks)

    assert within is not None and within["benchmark_id"] == older_id
    assert past is None


async def test_match_refuses_a_task_named_twice_or_a_malformed_digest(
    client, session, users
) -> None:
    """A task id repeated under another digest, or a digest that is no sha256, is
    refused before anything is read with it."""
    _, forks = await _benchmark_with_forks(session, client, 1)
    _runnable(forks)
    await session.commit()
    reference = {"task_id": str(forks[0].task_id), "digest": forks[0].digest}

    twice = await client.post(
        "/custom-benchmarks/match",
        json={"tasks": [reference, {**reference, "digest": "sha256:" + "0" * 64}]},
        headers=as_user(OWNER),
    )
    malformed = await client.post(
        "/custom-benchmarks/match",
        json={"tasks": [{**reference, "digest": "x" * 4096}]},
        headers=as_user(OWNER),
    )

    assert twice.status_code == 422 and "only once" in twice.json()["detail"]
    assert malformed.status_code == 422, malformed.text

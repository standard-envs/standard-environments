"""Repository benchmarks: an import moves the benchmark its repository holds, a link
chooses that benchmark, and archiving frees the repository."""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest
import sqlalchemy as sa
from test_custom_benchmarks_api import BODY as BENCHMARK
from test_repo_imports_api import (
    ADMIN,
    REPO,
    _import,
    _imports,
    _never,
    _source,
)
from test_repo_imports_api import repo as repo_fixture  # noqa: F401 -- a fixture
from test_repo_sources_api import (
    OWNER,
    _add,
)

from ge_api.db.tables import RepoImport
from ge_api.services.repo_imports import (
    finish_import,
)
from ge_api.testing import as_user


@pytest.fixture
def repo(repo_fixture):  # noqa: F811 -- the imported fixture, by name
    """The stand-in repository `test_repo_imports_api` builds, installed on the app."""
    return repo_fixture


async def _benchmark(client, source_id: str) -> str:
    """Create a custom benchmark and keep it on the repository; its id."""
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    assert created.status_code == 201, created.text
    benchmark_id = created.json()["benchmark_id"]
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    assert linked.status_code == 200, linked.text
    return benchmark_id


async def _members(client, benchmark_id: str) -> list[str]:
    """The benchmark's member task ids, in order."""
    listed = await client.get(
        f"/custom-benchmarks/{benchmark_id}/tasks", headers=as_user(OWNER)
    )
    assert listed.status_code == 200, listed.text
    return [item["task"]["task_id"] for item in listed.json()["items"]]


async def test_a_benchmark_linked_after_an_import_takes_its_versions(
    client, session, users, repo
) -> None:
    """Import first, link later: the new benchmark holds the newest finished import."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [done] = await _imports(client, source_id)
    benchmark_id = await _benchmark(client, source_id)
    assert await _members(client, benchmark_id) == [
        task["task_id"] for task in done["tasks"]
    ]
    source = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    assert source.json()["current_import_id"] == done["import_id"]


async def test_the_benchmark_holds_the_newest_import_and_can_back_out(
    client, session, users, repo
) -> None:
    """Each whole import moves the benchmark to it; an old one made current reverts."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    assert await _members(client, benchmark_id) == []

    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in first["tasks"]
    ]
    source = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    assert source.json()["benchmark_id"] == benchmark_id
    assert source.json()["current_import_id"] == first["import_id"]

    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nA changed instruction.\n")
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    assert second["tasks"][0]["task_id"] != first["tasks"][0]["task_id"]
    assert second["tasks"][1]["task_id"] == first["tasks"][1]["task_id"]
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in second["tasks"]
    ]

    back = await client.post(
        f"/repo-sources/{source_id}/imports/{first['import_id']}/current",
        headers=as_user(OWNER),
    )
    assert back.status_code == 200, back.text
    assert back.json()["import_id"] == first["import_id"]
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in first["tasks"]
    ]


async def test_a_failed_import_leaves_the_benchmark_where_it_was(
    client, session, users, repo
) -> None:
    """Only a whole import moves the benchmark; only a finished one is made current."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    assert (await _import(client, source_id)).status_code == 202
    held = await _members(client, benchmark_id)

    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text("changed")
    listing = repo.routes()[
        f"GET {REPO}/git/trees/{repo.tree_sha('evals/tasks/alpha')}"
    ]
    changed = next(e for e in listing[1]["tree"] if e["path"] == "instruction.md")
    repo.install({f"GET {REPO}/git/blobs/{changed['sha']}": (404, {})})
    assert (await _import(client, source_id)).status_code == 202
    failed, _ = await _imports(client, source_id)
    assert failed["state"] == "failed"
    assert await _members(client, benchmark_id) == held

    refused = await client.post(
        f"/repo-sources/{source_id}/imports/{failed['import_id']}/current",
        headers=as_user(OWNER),
    )
    assert refused.status_code == 409


async def test_a_benchmark_follows_one_repository_and_each_repository_one_benchmark(
    client, session, users, repo
) -> None:
    """Linking the same pair again is a no-op; another pairing is refused."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    other = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Another"},
        headers=as_user(OWNER),
    )
    again = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )
    assert again.status_code == 200
    second = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": other.json()["benchmark_id"]},
        headers=as_user(OWNER),
    )
    assert second.status_code == 409
    mine = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Admin's own"},
        headers=as_user(ADMIN),
    )
    crossed = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": mine.json()["benchmark_id"]},
        headers=as_user(ADMIN),
    )
    assert crossed.status_code == 409
    assert (
        crossed.json()["detail"] == "the benchmark and the repository have other owners"
    )


async def test_an_archived_benchmark_frees_its_repository(
    client, session, users, repo
) -> None:
    """Archiving a repository's benchmark lets a new benchmark take the repository."""
    source_id = await _source(client)
    first = await _benchmark(client, source_id)
    archived = await client.post(
        f"/custom-benchmarks/{first}/archive", headers=as_user(OWNER)
    )
    assert archived.status_code == 200, archived.text
    source = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    assert source.json()["benchmark_id"] is None
    created = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Second"},
        headers=as_user(OWNER),
    )
    relinked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": created.json()["benchmark_id"]},
        headers=as_user(OWNER),
    )
    assert relinked.status_code == 200, relinked.text


async def test_a_benchmark_another_repository_holds_is_refused_past_an_archived_link(
    client, session, users, repo
) -> None:
    """The archived link is not the only one checked: the other pair still refuses."""
    from ge_api.db.tables import RepoBenchmark, RepoSource

    source_id = await _source(client)
    first = await _benchmark(client, source_id)
    archived = await client.post(
        f"/custom-benchmarks/{first}/archive", headers=as_user(OWNER)
    )
    assert archived.status_code == 200, archived.text
    created = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Held elsewhere"},
        headers=as_user(OWNER),
    )
    second = UUID(created.json()["benchmark_id"])
    other = RepoSource(
        owner_id=OWNER,
        installation_id=1,
        github_repo_id=2,
        github_user_id=3,
        full_name="davidbzyk/other",
        default_branch="main",
        manifest_path="ge.toml",
    )
    session.add(other)
    await session.flush()
    session.add(RepoBenchmark(benchmark_id=second, source_id=other.source_id))
    await session.commit()
    relinked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": str(second)},
        headers=as_user(OWNER),
    )
    assert relinked.status_code == 409, relinked.text


async def test_an_import_that_cannot_move_its_benchmark_says_so(
    client, session, users, repo, api_app
) -> None:
    """A whole import whose benchmark was archived is done, with the reason."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id)).status_code == 202
    await client.post(
        f"/custom-benchmarks/{benchmark_id}/archive", headers=as_user(OWNER)
    )
    repo.install()
    [running] = await _imports(client, source_id)
    await api_app.state.repo_import_starter(UUID(running["import_id"]))
    [done] = await _imports(client, source_id)
    assert done["state"] == "done"
    assert done["reason"] == (
        "the benchmark was not moved: this custom benchmark is archived"
    )


async def test_re_adding_a_linked_source_reads_its_benchmark(
    client, session, users, repo
) -> None:
    """Every source read names the benchmark that holds it, the add route included."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    again = await _add(client)
    assert again.status_code == 201, again.text
    assert again.json()["source_id"] == source_id
    assert again.json()["benchmark_id"] == benchmark_id


async def test_a_link_racing_an_import_finish_still_holds_that_import(
    isolated_engine,
) -> None:
    """A link committed while an import finishes ends holding it, whichever wins."""
    from datetime import UTC, datetime

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import RepoBenchmark, RepoSource, User
    from ge_api.routers.custom_benchmarks import benchmark_fields
    from ge_api.schemas import CustomBenchmarkWrite
    from ge_api.services.custom_benchmarks import create_custom_benchmark
    from ge_api.services.repo_imports import link_benchmark
    from ge_core.ports.identity import Principal, Role

    owner = Principal(user_id=OWNER, role=Role.CONTRIBUTOR)
    factory = async_sessionmaker(isolated_engine, expire_on_commit=False)
    async with factory() as seed:
        seed.add(User(user_id=OWNER, role=owner.role, display_name="Owner"))
        source = RepoSource(
            owner_id=OWNER,
            installation_id=1,
            github_repo_id=2,
            github_user_id=3,
            full_name="davidbzyk/Ollama",
            default_branch="main",
            manifest_path="ge.toml",
        )
        seed.add(source)
        await seed.flush()
        benchmark = await create_custom_benchmark(
            seed, owner, benchmark_fields(CustomBenchmarkWrite(**BENCHMARK))
        )
        running = RepoImport(
            source_id=source.source_id,
            commit_sha="a" * 40,
            gate_evidence="gate.json",
            created_at=datetime.now(UTC),
        )
        seed.add(running)
        await seed.commit()
    async with factory() as linking, factory() as finishing, factory() as watching:
        for side in (linking, finishing):
            await side.execute(sa.text("SET statement_timeout = '5s'"))
        pid = await finishing.scalar(sa.text("SELECT pg_backend_pid()"))
        await link_benchmark(linking, owner, source.source_id, benchmark.benchmark_id)

        async def finish() -> None:
            """The worker's last activity, in its own transaction."""
            await finish_import(finishing, running.import_id)
            await finishing.commit()

        finished = asyncio.create_task(finish())
        # The link commits only once the finish is seen blocked on the source lock.
        blocked = False
        for _ in range(100):
            blocked = (
                await watching.scalar(
                    sa.text(
                        "SELECT wait_event_type = 'Lock' FROM pg_stat_activity"
                        " WHERE pid = :pid"
                    ),
                    {"pid": pid},
                )
            ) is True
            if blocked or finished.done():
                break
            await asyncio.sleep(0.05)
        assert blocked, "finish_import did not wait on the link's source lock"
        await linking.commit()
        await finished
    async with factory() as observer:
        link = await observer.get(RepoBenchmark, benchmark.benchmark_id)
        assert link is not None and link.import_id == running.import_id

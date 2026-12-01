"""Repository benchmarks: an import moves the benchmark its repository holds, a link
chooses that benchmark, and archiving frees the repository."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from uuid import UUID

import pytest
import sqlalchemy as sa
from custom_benchmarks_api_support import BODY as BENCHMARK
from test_repo_imports_api import (
    ADMIN,
    COMMIT,
    REPO,
    SET_A,
    SET_B,
    _import,
    _imports,
    _manifest_at,
    _never,
    _source,
    two_sets,
)
from test_repo_imports_api import repo as repo_fixture  # noqa: F401 -- a fixture
from test_repo_sources_api import (
    OWNER,
    _add,
    recorded,
)

from ge_api.db.tables import RepoBenchmark, RepoImport, RepoImportTask, Task, User
from ge_api.services.repo_imports import (
    finish_import,
)
from ge_api.testing import as_user

#: The address a share by email resolves to the second dev account.
SHARE_EMAIL = "grantee@example.com"


@pytest.fixture
def repo(repo_fixture):  # noqa: F811 -- the imported fixture, by name
    """The stand-in repository `test_repo_imports_api` builds, installed on the app."""
    return repo_fixture


async def _benchmark(
    client, source_id: str, manifest_path: str | None = None, name: str = "Mine"
) -> str:
    """Create a custom benchmark and keep it on the repository's eval set; its id."""
    created = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": f"{BENCHMARK['name']} {name}"},
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    benchmark_id = created.json()["benchmark_id"]
    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id, "manifest_path": manifest_path},
        headers=as_user(OWNER),
    )
    assert linked.status_code == 200, linked.text
    return benchmark_id


async def test_each_eval_set_keeps_its_own_benchmark(
    client, session, users, repo, api_app
) -> None:
    """Two sets of one repository: each benchmark follows only its set's imports, a set
    takes one benchmark, and a running import of one set does not hold the other."""
    two_sets(repo)
    source_id = await _source(client)
    first = await _benchmark(client, source_id, SET_A, "A")
    second = await _benchmark(client, source_id, SET_B, "B")
    third = await client.post(
        "/custom-benchmarks",
        json={**BENCHMARK, "name": "Third"},
        headers=as_user(OWNER),
    )
    taken = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": third.json()["benchmark_id"], "manifest_path": SET_A},
        headers=as_user(OWNER),
    )

    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 202
    [a] = await _imports(client, source_id)
    assert await _members(client, second) == []
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    b, _ = await _imports(client, source_id)

    assert taken.status_code == 409
    assert await _members(client, first) == [t["task_id"] for t in a["tasks"]]
    assert await _members(client, second) == [t["task_id"] for t in b["tasks"]]
    read = await client.get(f"/repo-sources/{source_id}", headers=as_user(OWNER))
    assert sorted(
        (x["manifest_path"], x["benchmark_id"], x["current_import_id"])
        for x in read.json()["benchmarks"]
    ) == [(SET_A, first, a["import_id"]), (SET_B, second, b["import_id"])]
    api_app.state.repo_import_starter = _never
    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 202
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 409


async def _unname(session, source_id: str) -> None:
    """What the eval-sets migration leaves for a source at the default path."""
    for table in (RepoImport, RepoBenchmark):
        await session.execute(
            sa.update(table)
            .where(table.source_id == UUID(source_id))
            .values(manifest_path=None)
        )
    await session.commit()


async def _link_set(session, benchmark_id: str) -> str | None:
    """The eval set a benchmark's link names now."""
    return await session.scalar(
        sa.select(RepoBenchmark.manifest_path)
        .where(RepoBenchmark.benchmark_id == UUID(benchmark_id))
        .execution_options(populate_existing=True)
    )


async def test_a_link_with_no_import_takes_the_repositorys_only_set(
    client, session, users, repo
) -> None:
    """Review (eval sets): a link made before eval sets and never imported is named
    after the one set its repository has."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    await _unname(session, source_id)

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    assert await _link_set(session, benchmark_id) == "se.toml"


async def test_a_read_at_another_ref_names_no_row(client, session, users, repo) -> None:
    """Review (eval sets): only the default branch's sets name rows from before eval
    sets, so a read of another ref cannot attach them to a set that ref holds."""
    manifests = two_sets(repo)
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id, SET_A)
    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 202
    await _unname(session, source_id)
    feature = (200, recorded("commit_head"))
    repo.install({**manifests, f"GET {REPO}/commits/feature": feature})

    read = await client.get(
        f"/repo-sources/{source_id}/manifest",
        params={"ref": "feature"},
        headers=as_user(OWNER),
    )

    assert read.status_code == 200, read.text
    assert await _link_set(session, benchmark_id) is None


async def test_a_truncated_tree_names_no_row_from_before_eval_sets(
    client, session, users, repo
) -> None:
    """Review (PR 945): a tree GitHub truncates lists only the root manifest, so it
    cannot say which set an older import or link read; both stay unnamed."""
    manifests = two_sets(repo)
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id, SET_A)
    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 202
    await _unname(session, source_id)
    tree = f"GET {REPO}/git/trees/{COMMIT}"
    repo.install(
        {**manifests, tree: (200, {"sha": COMMIT, "tree": [], "truncated": True})}
    )

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    named = await session.scalar(
        sa.select(RepoImport.manifest_path)
        .where(RepoImport.source_id == UUID(source_id))
        .execution_options(populate_existing=True)
    )
    assert (named, await _link_set(session, benchmark_id)) == (None, None)


async def test_linking_without_a_set_in_a_two_set_repository_is_refused(
    client, session, users, repo
) -> None:
    """Review (PR 945): the link route, like imports, refuses to guess among several
    sets and stores no link."""
    two_sets(repo)
    source_id = await _source(client)
    created = await client.post(
        "/custom-benchmarks", json=BENCHMARK, headers=as_user(OWNER)
    )
    benchmark_id = created.json()["benchmark_id"]

    linked = await client.put(
        f"/repo-sources/{source_id}/benchmark",
        json={"benchmark_id": benchmark_id},
        headers=as_user(OWNER),
    )

    assert linked.status_code == 409, linked.text
    assert linked.json()["detail"].endswith(f"name one: {SET_A}, {SET_B}")
    stored = await session.scalar(
        sa.select(sa.func.count())
        .select_from(RepoBenchmark)
        .where(RepoBenchmark.source_id == UUID(source_id))
    )
    assert stored == 0


async def test_a_moved_source_path_takes_its_benchmark_along(
    client, session, users, repo
) -> None:
    """Review (PR 945): re-adding a one-set source with a new path moves the benchmark
    its old path kept, so the benchmark can import the new set."""
    two_sets(repo)
    source_id = await _source(client)
    assert (await _add(client, manifest_path=SET_A)).status_code == 201
    benchmark_id = await _benchmark(client, source_id, SET_A)

    assert (await _add(client, manifest_path=SET_B)).status_code == 201

    assert await _link_set(session, benchmark_id) == SET_B
    started = await _import(client, source_id)
    assert started.status_code == 202, started.text


async def test_an_import_from_before_a_path_change_keeps_no_set(
    client, session, users, repo
) -> None:
    """Review (PR 945): a source's one set names an older import only when the import's
    folders lie under it, so a path the owner moved since does not relabel it."""
    two_sets(repo)
    source_id = await _source(client)
    assert (await _import(client, source_id, manifest_path=SET_B)).status_code == 202
    await _unname(session, source_id)
    assert (await _add(client, manifest_path=SET_A)).status_code == 201

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    named = await session.scalar(
        sa.select(RepoImport.manifest_path)
        .where(RepoImport.source_id == UUID(source_id))
        .execution_options(populate_existing=True)
    )
    assert named is None


async def test_an_import_of_a_task_at_the_sets_own_folder_is_named(
    client, session, users, repo
) -> None:
    """Review (PR 945): a task folder at a set's tasks folder itself, which
    `task_folders` reads, names an older import after that set."""
    two_sets(repo)
    source_id = await _source(client)
    older = RepoImport(
        source_id=UUID(source_id),
        commit_sha="b" * 40,
        gate_evidence="gate.json",
        state="failed",
        created_at=datetime.now(UTC),
    )
    session.add(older)
    await session.flush()
    session.add(
        RepoImportTask(
            import_id=older.import_id,
            path="packages/plugins/alpha/evals",
            tree_sha="t1",
            state="failed",
        )
    )
    await session.commit()

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    named = await session.scalar(
        sa.select(RepoImport.manifest_path)
        .where(RepoImport.import_id == older.import_id)
        .execution_options(populate_existing=True)
    )
    assert named == SET_A


async def test_an_import_under_two_nested_sets_stays_unnamed(
    client, session, users, repo
) -> None:
    """Review (PR 945): when one set's folder sits inside another's, an older import
    under both is left unnamed rather than given the first match."""
    manifests = two_sets(repo)
    source_id = await _source(client)
    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 202
    await _unname(session, source_id)
    outer = (200, _manifest_at("packages/plugins"))
    repo.install({**manifests, f"GET {REPO}/contents/{SET_B}": outer})

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    named = await session.scalar(
        sa.select(RepoImport.manifest_path)
        .where(RepoImport.source_id == UUID(source_id))
        .execution_options(populate_existing=True)
    )
    assert named is None


async def test_rows_from_before_eval_sets_are_named_by_the_folders_they_read(
    client, session, users, repo
) -> None:
    """Rows the migration left unnamed take the set whose folder holds every folder
    imported on the next sets read; one under no set's folder stays unnamed."""
    two_sets(repo)
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id, SET_A)
    assert (await _import(client, source_id, manifest_path=SET_A)).status_code == 202
    [done] = await _imports(client, source_id)
    stray = RepoImport(
        source_id=UUID(source_id),
        commit_sha="b" * 40,
        gate_evidence="gate.json",
        state="failed",
        created_at=datetime.now(UTC),
    )
    session.add(stray)
    await session.flush()
    session.add(
        RepoImportTask(
            import_id=stray.import_id,
            path="elsewhere/tasks/x",
            tree_sha="t1",
            state="failed",
        )
    )
    # What the eval-sets migration leaves for a source at the default path.
    for table in (RepoImport, RepoBenchmark):
        await session.execute(
            sa.update(table)
            .where(table.source_id == UUID(source_id))
            .values(manifest_path=None)
        )
    await session.commit()

    read = await client.get(
        f"/repo-sources/{source_id}/manifest", headers=as_user(OWNER)
    )

    assert read.status_code == 200, read.text
    rows = await session.execute(
        sa.select(RepoImport.import_id, RepoImport.manifest_path)
        .where(RepoImport.source_id == UUID(source_id))
        .execution_options(populate_existing=True)
    )
    named = {import_id: path for import_id, path in rows.all()}
    assert named == {UUID(done["import_id"]): SET_A, stray.import_id: None}
    link = await session.scalar(
        sa.select(RepoBenchmark.manifest_path)
        .where(RepoBenchmark.benchmark_id == UUID(benchmark_id))
        .execution_options(populate_existing=True)
    )
    assert link == SET_A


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


async def test_backing_out_a_shared_benchmark_keeps_the_import_transaction_whole(
    client, session, users, repo
) -> None:
    """Making an earlier import current re-adds its versions to a benchmark shared with
    another account, queueing their families, and the route still answers 200."""
    source_id = await _source(client)
    benchmark_id = await _benchmark(client, source_id)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nA changed instruction.\n")
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)
    await session.execute(
        sa.update(User).where(User.user_id == "dev-reviewer").values(email=SHARE_EMAIL)
    )
    shared = await client.put(
        f"/custom-benchmarks/{benchmark_id}/shares",
        json={"email": SHARE_EMAIL, "can_edit": False},
        headers=as_user(OWNER),
    )
    assert shared.status_code == 204, shared.text
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in second["tasks"]
    ]

    back = await client.post(
        f"/repo-sources/{source_id}/imports/{first['import_id']}/current",
        headers=as_user(OWNER),
    )
    assert back.status_code == 200, back.text
    assert await _members(client, benchmark_id) == [
        row["task_id"] for row in first["tasks"]
    ]


async def test_an_import_moves_the_owners_other_benchmarks_to_its_new_version(
    client, session, users, repo
) -> None:
    """A changed folder's new version moves a benchmark the owner built by hand, not
    only the repository's own, as a push of that version would."""
    source_id = await _source(client)
    assert (await _import(client, source_id)).status_code == 202
    [first] = await _imports(client, source_id)
    alpha = await session.get(Task, UUID(first["tasks"][0]["task_id"]))
    assert alpha is not None
    created = await client.post(
        "/custom-benchmarks",
        json={
            **BENCHMARK,
            "name": "Hand built",
            "tasks": [{"task_id": str(alpha.task_id), "digest": alpha.digest}],
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    hand_built = created.json()["benchmark_id"]

    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nA fixed instruction.\n")
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    second, _ = await _imports(client, source_id)

    assert second["tasks"][0]["task_id"] != str(alpha.task_id)
    assert await _members(client, hand_built) == [second["tasks"][0]["task_id"]]


async def test_a_failed_import_moves_only_the_owners_other_benchmarks(
    client, session, users, repo
) -> None:
    """A folder indexed before another fails moves the owner's hand-built benchmark at
    once; the repository's own waits for a whole import, so it does not move."""
    source_id = await _source(client)
    linked = await _benchmark(client, source_id)
    assert (await _import(client, source_id)).status_code == 202
    held = await _members(client, linked)
    [first] = await _imports(client, source_id)
    alpha = await session.get(Task, UUID(first["tasks"][0]["task_id"]))
    assert alpha is not None
    created = await client.post(
        "/custom-benchmarks",
        json={
            **BENCHMARK,
            "name": "Hand built",
            "tasks": [{"task_id": str(alpha.task_id), "digest": alpha.digest}],
        },
        headers=as_user(OWNER),
    )
    assert created.status_code == 201, created.text
    hand_built = created.json()["benchmark_id"]

    instruction = repo.folders["evals/tasks/alpha"] / "instruction.md"
    instruction.write_text(instruction.read_text() + "\nA fixed instruction.\n")
    (repo.folders["evals/tasks/beta"] / "shortcut").symlink_to("task.toml")
    repo.install()
    assert (await _import(client, source_id)).status_code == 202
    failed, _ = await _imports(client, source_id)

    assert failed["reason"] == "1 of 2 task folders failed"
    [fixed] = [t for t in failed["tasks"] if t["path"] == "evals/tasks/alpha"]
    assert fixed["task_id"] not in (None, str(alpha.task_id))
    assert await _members(client, hand_built) == [fixed["task_id"]]
    assert await _members(client, linked) == held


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
    from ge_api.db.tables import RepoSource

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
        manifest_path="se.toml",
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

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from ge_api.db.tables import RepoSource, User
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
            manifest_path="se.toml",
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
        await link_benchmark(
            linking, owner, source.source_id, benchmark.benchmark_id, None
        )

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

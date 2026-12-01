"""Import defaults and new refinement groups preserve previous evidence."""

import json
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
import test_repo_imports_api as repository_fixtures
from human_reviews_support import DESCRIPTOR

from ge_api.db.tables import (
    CustomBenchmark,
    RepoImport,
    RepoImportTask,
    RunGroupTask,
    Task,
)
from ge_api.db.tables.run_groups import RunGroupAttemptSlot
from ge_api.services.bundles import BundleError, parse_bundle
from ge_api.services.human_review_bindings import (
    executed_review_snapshot,
    launch_review_bindings,
    review_binding,
)
from ge_api.services.repo_imports import link_benchmark, make_current
from ge_api.testing import as_user, write_bundle
from ge_core.ports.identity import Principal, Role

repo = repository_fixtures.repo


def _import(role: str, commit: str) -> RepoImport:
    """Make an immutable import context without requiring repository credentials."""
    return RepoImport(
        import_id=uuid4(),
        source_id=uuid4(),
        commit_sha=commit * 40,
        manifest_path="se.toml",
        manifest_digest="sha256:" + commit * 64,
        review_settings={
            "version": 1,
            "renderer": "html_revision",
            "machine_result_role": role,
            "defaults": DESCRIPTOR,
        },
    )


def test_manifest_only_changes_and_new_iterations_preserve_previous_snapshot() -> None:
    """The same task bytes may have distinct captured contexts without old mutation."""
    digest = "sha256:" + "c" * 64
    first = review_binding({}, digest, _import("execution_integrity", "a"))
    original = deepcopy(first.snapshot)
    second = review_binding({}, digest, _import("task_score", "b"))
    assert first.snapshot is not None and second.snapshot is not None
    assert first.snapshot["digest"] != second.snapshot["digest"]
    assert first.snapshot["source_commit"] != second.snapshot["source_commit"]
    revised = executed_review_snapshot(second.snapshot, "sha256:" + "d" * 64)
    assert revised is not None and revised["executed_task_digest"] != digest
    assert second.snapshot["executed_task_digest"] == digest
    assert first.snapshot == original
    assert first.machine_result_role == "execution_integrity"


def test_task_override_and_optout_preserve_independent_machine_role() -> None:
    """Review presence does not infer integrity, and opt-out keeps the explicit role."""
    owned = review_binding(
        {"metadata": {"human_review": DESCRIPTOR}}, "sha256:" + "c" * 64
    )
    assert owned.snapshot is not None and owned.machine_result_role == "task_score"
    disabled = review_binding(
        {"metadata": {"ge": {"human_review_enabled": False}}},
        "sha256:" + "c" * 64,
        _import("execution_integrity", "a"),
    )
    assert disabled.snapshot is None
    assert disabled.machine_result_role == "execution_integrity"


def test_bundle_ingest_refuses_bad_recognized_review_metadata(tmp_path) -> None:
    """Direct upload cannot bypass the shared declaration validation seam."""
    write_bundle(tmp_path)
    with (tmp_path / "task.toml").open("a") as target:
        target.write("\n[metadata.human_review]\nversion = 88\n")
    with pytest.raises(BundleError, match="invalid human review declaration"):
        parse_bundle(tmp_path)


@pytest.mark.parametrize("enabled", ["true", '"true"', "1"])
def test_standalone_bundle_rejects_descriptorless_enablement(tmp_path, enabled) -> None:
    """Repository defaults cannot relax standalone validation or recognized types."""
    write_bundle(tmp_path)
    with (tmp_path / "task.toml").open("a") as target:
        target.write(f"\n[metadata.ge]\nhuman_review_enabled = {enabled}\n")
    with pytest.raises(BundleError, match="invalid human review declaration"):
        parse_bundle(tmp_path)


async def test_explicit_enablement_outside_its_import_launches_unreviewed(
    tmp_path,
) -> None:
    """A task relying on repository defaults has none to inherit outside its import."""
    write_bundle(tmp_path)
    with (tmp_path / "task.toml").open("a") as target:
        target.write("\n[metadata.ge]\nhuman_review_enabled = true\n")
    metadata = parse_bundle(tmp_path, allow_unresolved_review_defaults=True)
    task = SimpleNamespace(
        task_id=uuid4(),
        digest="sha256:" + "a" * 64,
        review_metadata=metadata.review_metadata,
    )
    bindings = await launch_review_bindings(None, None, [task])
    assert bindings[task.task_id].snapshot is None


@pytest.mark.parametrize("enabled", ["true", '"true"', "1"])
async def test_repository_explicit_enablement_validates_captured_defaults(
    client, session, users, repo, enabled
) -> None:
    """Imports resolve strict enablement without persisting inherited defaults."""
    for folder in repo.folders.values():
        task_toml = folder / "task.toml"
        source = task_toml.read_text()
        assert source.count("[metadata.ge]\n") == 1
        task_toml.write_text(
            source.replace(
                "[metadata.ge]\n",
                f"[metadata.ge]\nhuman_review_enabled = {enabled}\n",
                1,
            )
        )
    lines = [
        "\n[review]",
        "version = 1",
        'renderer = "html_revision"',
        'machine_result_role = "execution_integrity"',
        "[review.defaults]",
        *(f"{key} = {json.dumps(value)}" for key, value in DESCRIPTOR.items()),
    ]
    repo.install(
        {
            f"GET {repository_fixtures.REPO}/contents/se.toml": (
                200,
                repository_fixtures._manifest_at(
                    "evals/tasks", "\n".join(lines).encode()
                ),
            )
        }
    )
    source_id = await repository_fixtures._source(client)
    response = await repository_fixtures._import(client, source_id)
    assert response.status_code == 202, response.text
    [imported] = await repository_fixtures._imports(client, source_id)
    if enabled != "true":
        assert imported["human_review_task_count"] == 0
        assert all(row["state"] == "failed" for row in imported["tasks"])
        assert all(
            "invalid human review declaration" in row["reason"]
            and "human_review_enabled" in row["reason"]
            for row in imported["tasks"]
        ), imported
        return
    assert imported["human_review_task_count"] == 2, imported
    rows = list(
        await session.scalars(
            sa.select(RepoImportTask).where(
                RepoImportTask.import_id == imported["import_id"]
            )
        )
    )
    for row in rows:
        assert row.review_snapshot["contract"]["origin"] == "repository"
        assert row.machine_result_role == "execution_integrity"
        task = await session.get(Task, row.task_id)
        assert task.review_metadata == {
            "metadata": {"ge": {"human_review_enabled": True}}
        }


async def test_dropping_defaults_a_reused_task_needs_fails_only_its_folders(
    client, session, users, repo, monkeypatch
) -> None:
    """An unchanged task whose defaults left the manifest cannot sink the import."""
    for folder in repo.folders.values():
        task_toml = folder / "task.toml"
        task_toml.write_text(
            task_toml.read_text().replace(
                "[metadata.ge]\n", "[metadata.ge]\nhuman_review_enabled = true\n", 1
            )
        )
    lines = [
        "\n[review]",
        "version = 1",
        'renderer = "html_revision"',
        'machine_result_role = "execution_integrity"',
        "[review.defaults]",
        *(f"{key} = {json.dumps(value)}" for key, value in DESCRIPTOR.items()),
    ]
    route = f"GET {repository_fixtures.REPO}/contents/se.toml"
    repo.install(
        {
            route: (
                200,
                repository_fixtures._manifest_at(
                    "evals/tasks", "\n".join(lines).encode()
                ),
            )
        }
    )
    source_id = await repository_fixtures._source(client)
    response = await repository_fixtures._import(client, source_id)
    assert response.status_code == 202, response.text
    new_commit = "b" * 40
    monkeypatch.setattr(repository_fixtures, "COMMIT", new_commit)
    repo.install(
        {
            route: (200, repository_fixtures._manifest_at("evals/tasks")),
            f"GET {repository_fixtures.REPO}/commits/main": (
                200,
                {**repository_fixtures.recorded("commit_head"), "sha": new_commit},
            ),
        }
    )
    response = await repository_fixtures._import(client, source_id)
    assert response.status_code == 202, response.text
    second, _ = await repository_fixtures._imports(client, source_id)
    assert all(row["state"] == "failed" for row in second["tasks"]), second
    assert all(
        "invalid human review declaration" in row["reason"] for row in second["tasks"]
    ), second


async def test_manifest_only_reimport_reuses_tasks_and_freezes_each_contract(
    client, session, users, repo, monkeypatch
) -> None:
    """A new committed declaration changes context without rewriting identical tasks."""

    def manifest(role: str) -> bytes:
        """Keep task trees identical while only the root declaration changes."""
        lines = [
            "\n[review]",
            "version = 1",
            'renderer = "html_revision"',
            f'machine_result_role = "{role}"',
            "[review.defaults]",
        ]
        lines.extend(
            f"{key} = {json.dumps(value)}" for key, value in DESCRIPTOR.items()
        )
        return repository_fixtures._manifest_at(
            "evals/tasks", "\n".join(lines).encode()
        )

    route = f"GET {repository_fixtures.REPO}/contents/se.toml"
    repo.install({route: (200, manifest("execution_integrity"))})
    source_id = await repository_fixtures._source(client)
    response = await repository_fixtures._import(client, source_id)
    assert response.status_code == 202, response.text
    [first] = await repository_fixtures._imports(client, source_id)
    assert first["human_review_task_count"] == 2
    original = [
        deepcopy(row.review_snapshot)
        for row in await session.scalars(
            sa.select(RepoImportTask)
            .where(RepoImportTask.import_id == first["import_id"])
            .order_by(RepoImportTask.path)
        )
    ]
    reads = repo.blob_reads
    new_commit = "b" * 40
    monkeypatch.setattr(repository_fixtures, "COMMIT", new_commit)
    repo.install(
        {
            route: (200, manifest("task_score")),
            f"GET {repository_fixtures.REPO}/commits/main": (
                200,
                {**repository_fixtures.recorded("commit_head"), "sha": new_commit},
            ),
        }
    )
    response = await repository_fixtures._import(client, source_id)
    assert response.status_code == 202, response.text
    second, _ = await repository_fixtures._imports(client, source_id)
    assert second["human_review_task_count"] == 2
    assert [task["task_id"] for task in second["tasks"]] == [
        task["task_id"] for task in first["tasks"]
    ]
    assert repo.blob_reads == reads
    newer = [
        row.review_snapshot
        for row in await session.scalars(
            sa.select(RepoImportTask)
            .where(RepoImportTask.import_id == second["import_id"])
            .order_by(RepoImportTask.path)
        )
    ]
    assert newer[0]["digest"] != original[0]["digest"]
    assert newer[0]["source_commit"] == new_commit
    assert newer[0]["manifest_digest"] != original[0]["manifest_digest"]
    retained = [
        row.review_snapshot
        for row in await session.scalars(
            sa.select(RepoImportTask)
            .where(RepoImportTask.import_id == first["import_id"])
            .order_by(RepoImportTask.path)
        )
    ]
    assert retained == original
    benchmark = CustomBenchmark(
        owner_id="dev-contributor",
        name="Captured contexts",
        domain_keys=["software_computing"],
        capability_keys=["coding_software_maintenance"],
        taxonomy_version="v1",
    )
    session.add(benchmark)
    await session.flush()
    principal = Principal(user_id="dev-contributor", role=Role.CONTRIBUTOR)
    await link_benchmark(
        session, principal, UUID(source_id), benchmark.benchmark_id, "se.toml"
    )
    tasks = list(
        await session.scalars(
            sa.select(Task)
            .where(Task.task_id.in_([UUID(row["task_id"]) for row in second["tasks"]]))
            .order_by(Task.name)
        )
    )

    def changed_parser(*args, **kwargs):
        """A future parser must not reinterpret an already captured import."""
        raise AssertionError("launch must copy the captured contract")

    monkeypatch.setattr(
        "ge_api.services.human_review_bindings.resolve_human_review", changed_parser
    )
    bound = await launch_review_bindings(session, benchmark.benchmark_id, tasks)
    assert bound[tasks[0].task_id].snapshot == newer[0]
    assert bound[tasks[0].task_id].machine_result_role == "task_score"
    await make_current(session, principal, UUID(source_id), UUID(first["import_id"]))
    previous = await launch_review_bindings(session, benchmark.benchmark_id, tasks)
    assert previous[tasks[0].task_id].snapshot == original[0]
    assert previous[tasks[0].task_id].machine_result_role == "execution_integrity"


async def test_preference_iterations_run_each_target_once(
    client, session, users
) -> None:
    """New groups retain intent; repeat sampling cannot enter preference reviews."""
    from benchmark_sharing_custom_run_access_support import _custom

    _, tasks, body = await _custom(session, "dev-reviewer")
    tasks[0].review_metadata = {"metadata": {"human_review": DESCRIPTOR}}
    body["run"] = {
        "agents": ["nop", "oracle"],
        "n_attempts": 1,
        "sandbox": {"provider": "docker"},
    }
    await session.flush()
    first = await client.post(
        "/run-groups", json=body, headers=as_user("dev-contributor")
    )
    assert first.status_code == 202, first.text
    group_id = first.json()["group_id"]
    members = list(
        await session.scalars(
            sa.select(RunGroupTask).where(RunGroupTask.group_id == group_id)
        )
    )
    assert len(members) == 1 and members[0].review_snapshot is not None
    frozen = deepcopy(members[0].review_snapshot)
    slots = list(
        await session.scalars(
            sa.select(RunGroupAttemptSlot).where(
                RunGroupAttemptSlot.group_id == group_id
            )
        )
    )
    assert len(slots) == 2 and {slot.sample_ordinal for slot in slots} == {0}
    body["idempotency_key"] = "repeat-refused"
    body["run"]["n_attempts"] = 2
    refused = await client.post(
        "/run-groups", json=body, headers=as_user("dev-contributor")
    )
    assert refused.status_code == 409 and "new group" in refused.json()["detail"]
    body["idempotency_key"] = "refinement-group-2"
    body["run"]["n_attempts"] = 1
    body["run"]["max_concurrency"] = 2
    second = await client.post(
        "/run-groups", json=body, headers=as_user("dev-contributor")
    )
    assert second.status_code == 202, second.text
    assert second.json()["group_id"] != group_id
    await session.refresh(members[0])
    assert members[0].review_snapshot == frozen

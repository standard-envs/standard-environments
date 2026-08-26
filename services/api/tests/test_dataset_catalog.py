from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import ge_api.services.dataset_catalog as dataset_catalog_module
from ge_api.services.dataset_catalog import (
    CatalogCheckoutRefused,
    clean_git_revision,
    load_catalog_snapshot,
    parse_catalog_snapshot,
)


def _catalog_bytes(*datasets: dict[str, object]) -> bytes:
    return (
        json.dumps(
            {"schema_version": "1.0", "datasets": list(datasets)},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        + b"\n"
    )


def _entry(
    *,
    dataset_id: str,
    manifest_path: str,
    tasks_path: str,
    task_count: int = 4,
    readiness: str = "runnable",
) -> dict[str, object]:
    return {
        "apps": [],
        "family": "compose-gym",
        "id": dataset_id,
        "images": [],
        "manifest_path": manifest_path,
        "path": tasks_path.split("/", 1)[0],
        "readiness": readiness,
        "source": {"id": "ServiceNow/BrowserGym", "revision": "a" * 40},
        "task_count": task_count,
        "task_index": "enterpriseops/task-index.json",
        "tasks_path": tasks_path,
    }


def test_catalog_snapshot_preserves_logical_entries_sharing_a_root() -> None:
    raw = _catalog_bytes(
        _entry(
            dataset_id="enterpriseops/enterpriseops",
            manifest_path="enterpriseops/tasks/dataset.toml",
            tasks_path="enterpriseops/tasks",
        ),
        _entry(
            dataset_id="enterpriseops/enterpriseops-plus_5",
            manifest_path="enterpriseops/tasks-plus_5_tools/dataset.toml",
            tasks_path="enterpriseops/tasks-plus_5_tools",
        ),
    )

    snapshot = parse_catalog_snapshot(
        raw,
        catalog_commit="b" * 40,
        plugin_commit="c" * 40,
    )

    assert len(snapshot.entries) == 2
    assert {entry.definition.logical_key for entry in snapshot.entries} == {
        (
            "enterpriseops/enterpriseops",
            "enterpriseops/tasks/dataset.toml",
        ),
        (
            "enterpriseops/enterpriseops-plus_5",
            "enterpriseops/tasks-plus_5_tools/dataset.toml",
        ),
    }
    assert snapshot.catalog_digest.startswith("sha256:")
    assert {entry.definition.adapter_version for entry in snapshot.entries} == {
        "plugin@" + "c" * 40
    }


def test_mapping_digest_ignores_unrelated_catalog_commits() -> None:
    raw = _catalog_bytes(
        _entry(
            dataset_id="example/stable",
            manifest_path="example/tasks/dataset.toml",
            tasks_path="example/tasks",
        )
    )

    first = parse_catalog_snapshot(
        raw,
        catalog_commit="a" * 40,
        plugin_commit="c" * 40,
    )
    second = parse_catalog_snapshot(
        raw,
        catalog_commit="b" * 40,
        plugin_commit="c" * 40,
    )

    assert (
        first.entries[0].definition.mapping_digest
        == second.entries[0].definition.mapping_digest
    )


def test_catalog_snapshot_keeps_over_limit_dataset_with_typed_blocker() -> None:
    raw = _catalog_bytes(
        _entry(
            dataset_id="abstentionbench/abstentionbench",
            manifest_path="abstentionbench/tasks/dataset.toml",
            tasks_path="abstentionbench/tasks",
            task_count=35_855,
        )
    )

    snapshot = parse_catalog_snapshot(
        raw,
        catalog_commit="b" * 40,
        plugin_commit="c" * 40,
    )

    assert len(snapshot.entries) == 1
    assert snapshot.entries[0].blockers == ("resource_limit:max_tasks:25000",)


def test_catalog_readiness_blocked_is_an_actionable_pipeline_blocker() -> None:
    snapshot = parse_catalog_snapshot(
        _catalog_bytes(
            _entry(
                dataset_id="example/blocked",
                manifest_path="example/tasks/dataset.toml",
                tasks_path="example/tasks",
                readiness="blocked",
            )
        ),
        catalog_commit="b" * 40,
        plugin_commit="c" * 40,
    )

    assert snapshot.entries[0].blockers == ("catalog_readiness:blocked",)


def test_catalog_snapshot_reports_incoherent_paths_as_catalog_invalid() -> None:
    entry = _entry(
        dataset_id="example/invalid",
        manifest_path="example/tasks/dataset.toml",
        tasks_path="example/tasks",
    )
    entry["path"] = "another-root"

    with pytest.raises(CatalogCheckoutRefused, match="catalog_invalid"):
        parse_catalog_snapshot(
            _catalog_bytes(entry),
            catalog_commit="b" * 40,
            plugin_commit="c" * 40,
        )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_clean_git_revision_refuses_tracked_and_untracked_drift(tmp_path: Path) -> None:
    repo = tmp_path / "catalog"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Dataset Test")
    _git(repo, "config", "user.email", "dataset@example.test")
    tracked = repo / "catalog.json"
    tracked.write_text("{}\n")
    _git(repo, "add", "catalog.json")
    _git(repo, "commit", "-qm", "fixture")
    expected = _git(repo, "rev-parse", "HEAD")

    assert clean_git_revision(repo) == expected

    tracked.write_text('{"changed":true}\n')
    with pytest.raises(CatalogCheckoutRefused, match="checkout_dirty"):
        clean_git_revision(repo)

    _git(repo, "checkout", "--", "catalog.json")
    (repo / "untracked.txt").write_text("not pinned\n")
    with pytest.raises(CatalogCheckoutRefused, match="checkout_dirty"):
        clean_git_revision(repo)


def test_catalog_load_names_the_checkout_role_without_leaking_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = tmp_path / "catalog-secret-path"
    converter = tmp_path / "converter-secret-path"

    def revision(checkout: Path) -> str:
        if checkout == catalog:
            return "a" * 40
        raise CatalogCheckoutRefused("checkout_dirty")

    monkeypatch.setattr(dataset_catalog_module, "clean_git_revision", revision)

    with pytest.raises(CatalogCheckoutRefused) as caught:
        load_catalog_snapshot(catalog, converter)

    assert caught.value.code == "checkout_dirty"
    assert caught.value.detail == "converter checkout"
    assert str(converter) not in str(caught.value)

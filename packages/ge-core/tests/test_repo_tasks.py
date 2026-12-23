"""Committed eval tasks and their files found in a git tree, and the pointers that name
stored files, against tree bodies recorded from GitHub on 2026-10-10."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from ge_core import repo_tasks
from ge_core.github_app import GithubApp, GithubAppConfig, GithubFileMissing, TreeEntry
from ge_core.layer_manifest import LayerEntry
from ge_core.repo_tasks import (
    TaskFolder,
    folder_files,
    task_folders,
)

FIXTURES = Path(__file__).parent / "fixtures" / "github-app-2026-10-10"
CONFIG = GithubAppConfig(
    app_id=1, slug="t", private_key="k", client_id="c", client_secret="s"
)


def recorded(name: str) -> dict:
    """One recorded GitHub body."""
    return json.loads((FIXTURES / f"{name}.json").read_text())


def entry(path: str, kind: str = "blob", mode: str = "100644", size: int = 1):
    """A tree entry; only blobs carry a size."""
    return TreeEntry(
        path=path,
        mode=mode,
        kind=kind,
        sha=f"sha-{path}",
        size=size if kind == "blob" else 0,
    )


def github(status: int, body: object) -> GithubApp:
    """An App whose every request gets *status* and *body*."""

    def answer(request: httpx.Request) -> httpx.Response:
        """The one planned answer."""
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    return GithubApp(CONFIG, httpx.AsyncClient(transport=httpx.MockTransport(answer)))


async def test_a_recorded_folder_tree_reads_as_entries() -> None:
    """GitHub's recursive listing of one task folder keeps paths, modes and sizes."""
    entries = await github(200, recorded("git_tree_folder")).tree("t", "o/r", "x")
    blobs = {item.path: item for item in entries if item.kind == "blob"}
    assert blobs["task.toml"].size == 3974
    assert blobs["solution/solve.sh"].mode == "100755"
    assert {item.path for item in entries if item.kind == "tree"} >= {"tests/rubric"}


async def test_an_unknown_tree_is_missing_and_a_truncated_one_is_refused() -> None:
    """GitHub's 422 for an unknown sha is missing; a partial listing is never used."""
    with pytest.raises(GithubFileMissing):
        await github(422, recorded("git_tree_unknown")).tree("t", "o/r", "0" * 40)
    with pytest.raises(ValueError, match="truncated"):
        await github(200, {"sha": "x", "tree": [], "truncated": True}).tree(
            "t", "o/r", "x"
        )


async def test_an_unknown_blob_is_missing() -> None:
    """GitHub answers an unknown blob with 404."""
    with pytest.raises(GithubFileMissing):
        async for _ in github(404, b"").blob("t", "o/r", "0" * 40):
            pass


def test_task_folders_are_found_under_the_root_and_never_nested() -> None:
    """A `task.toml` makes a folder a task; one inside a task belongs to that task."""
    entries = [
        entry("evals", "tree"),
        entry("evals/tasks", "tree"),
        entry("evals/tasks/b", "tree"),
        entry("evals/tasks/b/task.toml"),
        entry("evals/tasks/a", "tree"),
        entry("evals/tasks/a/task.toml"),
        entry("evals/tasks/a/fixtures", "tree"),
        entry("evals/tasks/a/fixtures/task.toml"),
        entry("other", "tree"),
        entry("other/task.toml"),
    ]
    assert task_folders(entries, "evals") == [
        TaskFolder("evals/tasks/a", "sha-evals/tasks/a"),
        TaskFolder("evals/tasks/b", "sha-evals/tasks/b"),
    ]
    assert task_folders(entries, "missing") == []


def test_folder_files_keep_regular_files_and_set_the_gate_result_aside() -> None:
    """Links and submodules are skipped; the gate result is not part of the version."""
    listing = folder_files(
        [
            entry("task.toml"),
            entry("solve.sh", mode="100755"),
            entry("link", mode="120000"),
            entry("vendor", "commit", mode="160000"),
            entry("gate.json"),
            entry("tests", "tree"),
        ],
        "gate.json",
    )
    assert [item.path for item in listing.files] == ["task.toml", "solve.sh"]
    assert listing.evidence is not None and listing.evidence.path == "gate.json"


def test_the_repository_root_is_a_task_root() -> None:
    """`output = "."` reads tasks from the repository's root, as `relative_repo_path`
    allows."""
    entries = [entry("a", "tree"), entry("a/task.toml"), entry("task.toml")]
    assert [folder.path for folder in task_folders(entries, ".")] == ["a"]


def test_links_and_submodules_are_named_for_refusal() -> None:
    """A version cannot hold them, so the folder lists them instead of dropping them."""
    listing = folder_files(
        [
            entry("task.toml"),
            entry("link", mode="120000"),
            entry("vendor", "commit", mode="160000"),
        ],
        "gate.json",
    )
    assert listing.skipped == ("link", "vendor")


def test_a_root_spelled_with_dot_segments_still_matches() -> None:
    """`./evals` and `evals/./tasks` are valid roots; git paths never carry `./`."""
    entries = [entry("evals/tasks/a", "tree"), entry("evals/tasks/a/task.toml")]
    assert [f.path for f in task_folders(entries, "./evals")] == ["evals/tasks/a"]
    assert [f.path for f in task_folders(entries, "evals/./tasks")] == ["evals/tasks/a"]


def test_many_sibling_folders_are_found_in_linear_time() -> None:
    """Ten times the folders costs about ten times the time; the old scan cost 100."""
    import time

    def best(count: int) -> float:
        """The fastest of three scans of *count* sibling tasks."""
        entries = [
            item
            for index in range(count)
            for item in (
                entry(f"evals/t{index}", "tree"),
                entry(f"evals/t{index}/task.toml"),
            )
        ]
        times = []
        for _ in range(3):
            started = time.perf_counter()
            assert len(task_folders(entries, "evals")) == count
            times.append(time.perf_counter() - started)
        return min(times)

    assert best(20_000) / best(2_000) < 40


DIGEST = "sha256:" + "b" * 64


def test_a_pointer_names_a_manifest_by_sha256_and_nothing_else() -> None:
    """A pointer holds a sha256 digest and an optional prefix; anything else fails."""
    pointer = repo_tasks.parse_pointer(
        "p.cas.toml", f'manifest = "{DIGEST}"\n'.encode()
    )
    assert (pointer.manifest, pointer.prefix) == (DIGEST, "")
    for body in (
        'manifest = "sha1:abc"\n',
        f'manifest = "{DIGEST}"\nextra = 1\n',
        "not toml [",
    ):
        with pytest.raises(
            ValueError, match="p.cas.toml is not a content-store pointer"
        ):
            repo_tasks.parse_pointer("p.cas.toml", body.encode())


def test_a_pointer_lists_the_files_under_its_prefix_in_its_own_folder() -> None:
    """Files under the prefix land in the folder the pointer's name gives, keeping the
    executable bit; a sibling folder sharing the prefix's letters stays out."""
    entries = [
        LayerEntry("s/inputs", directory=True),
        LayerEntry("s/inputs/run.json", "sha256:" + "1" * 64, 10, mode=0o644),
        LayerEntry("s/inputs/bin/go", "sha256:" + "2" * 64, 5, mode=0o755),
        LayerEntry("s/inputs2/other.json", "sha256:" + "3" * 64, 3, mode=0o644),
        LayerEntry("s/SKILL.md", "sha256:" + "4" * 64, 7, mode=0o644),
    ]
    pointer = repo_tasks.StorePointer(manifest=DIGEST, prefix="s/inputs")
    found = repo_tasks.pointed_files("environment/inputs.cas.toml", pointer, entries)
    assert [(e.path, e.mode, e.sha, e.size) for e in found] == [
        ("environment/inputs/run.json", "100644", "sha256:" + "1" * 64, 10),
        ("environment/inputs/bin/go", "100755", "sha256:" + "2" * 64, 5),
    ]


def test_a_pointer_whose_prefix_holds_nothing_is_refused() -> None:
    """A prefix naming no file is a mistake, not an empty folder."""
    pointer = repo_tasks.StorePointer(manifest=DIGEST, prefix="missing/")
    with pytest.raises(ValueError, match="holds no file under 'missing/'"):
        repo_tasks.pointed_files("x.cas.toml", pointer, [LayerEntry("a", DIGEST, 1)])


def test_a_pointer_with_no_name_is_refused() -> None:
    """Review (eval cases): a pointer named just `.cas.toml` would put its files at the
    folder's root path with a leading slash, so it names no folder and is refused."""
    pointer = repo_tasks.StorePointer(manifest=DIGEST)
    entries = [LayerEntry("run.json", DIGEST, 1)]
    for path in (".cas.toml", "environment/.cas.toml"):
        with pytest.raises(ValueError, match="names no folder"):
            repo_tasks.pointed_files(path, pointer, entries)


def test_launcher_packages_select_only_direct_committed_children():
    """Use the whole package tree for reuse and separate local files from Harbor."""
    from ge_cli_core.repo_manifest import parse_manifest

    manifest = parse_manifest(
        b'schema=1\n[tasks]\nroot="cases"\nkind="team-package"\nlauncher_files=["tests/docker-compose.yaml"]'
    )
    files = [
        "start.sh",
        "task/task.toml",
        "task/team/plugins/x/se.toml",
        "task/tests/docker-compose.yaml",
        "jobs/a",
        "gate.json",
        "task/.env",
        "runtime/tool",
    ]
    entries = [
        entry("cases/one", "tree"),
        entry("cases/one/task", "tree"),
        entry("cases/two", "tree"),
        entry("cases/two/task/task.toml"),
        entry("other/start.sh"),
        entry("other/task/task.toml"),
    ]
    entries.extend(entry(f"cases/one/{name}") for name in files)
    assert task_folders(entries, "cases", packages=True) == [
        TaskFolder("cases/one", "sha-cases/one")
    ]
    listing = folder_files(
        [entry(name) for name in files], "gate.json", package=manifest.tasks
    )
    assert listing.evidence is not None
    assert listing.evidence.path == "gate.json"
    assert {item.path for item in listing.files} == {
        "task.toml",
        "team/plugins/x/se.toml",
        "team/launcher/start.sh",
        "team/launcher/runtime/tool",
        "team/launcher/task/tests/docker-compose.yaml",
    }


@pytest.mark.parametrize("receipt", [None, "validation.json"])
def test_gate_belongs_to_the_package_root(receipt):
    """A nested file with the receipt name still belongs to the Harbor task."""
    from ge_cli_core.repo_manifest import CommittedTasks

    name = receipt or "gate.json"
    nested = entry(f"task/{name}")
    gate = entry(name) if receipt else None
    listing = folder_files(
        [nested, gate] if gate else [nested],
        name,
        package=CommittedTasks(root="evals", kind="team-package"),
    )
    assert listing.evidence == gate
    assert [(f.path, f.sha) for f in listing.files] == [(name, nested.sha)]


def test_history_is_separate_for_plain_and_launcher_tasks():
    """A jobs-only change cannot change the indexed bundle."""
    from ge_cli_core.repo_manifest import CommittedTasks

    job = [entry("jobs/a/trial/result.json"), entry("jobs/a/trial/agent/session.tar")]
    for package in (None, CommittedTasks(root="evals", kind="team-package")):
        task = entry("task/task.toml" if package else "task.toml")
        before = folder_files([task], "gate.json", package=package)
        after = folder_files(
            [
                task,
                *job,
                entry("jobs/orphan/log"),
                entry("jobs/a/sibling/scratch"),
                entry("jobs/a/trial/link", mode="120000"),
                entry("jobs/a/trial/module", kind="commit", mode="160000"),
            ],
            "gate.json",
            package=package,
        )
        assert after.files == before.files
        assert after.history == tuple(job)
        assert after.skipped == ()


def test_history_folder_requires_a_regular_trial_marker():
    """A directory named jobs above the task cannot hide its own jobs."""
    paths = [
        entry("suite/jobs/task/jobs/a/trial/result.json"),
        entry("suite/empty/jobs/scratch/note"),
        entry("suite/link/jobs/a/trial/lock.json", mode="120000"),
    ]
    assert repo_tasks.history_folders(paths) == {"suite/jobs/task"}

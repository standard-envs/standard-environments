"""A Prompts skill from a plugin repository holds what its task image bakes, read from
this repository's own tree and manifests."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from ge_api.services import prompt_discovery
from ge_api.services import prompt_workspaces as workspace
from ge_api.services.prompt_discovery import (
    WorkspaceRefused,
    _plugin_manifests,
    prompts_from_picks,
)
from ge_api.services.repo_sources import ManifestReport
from ge_api.services.skill_refinement_targets import editable_overlay_path
from ge_core.github_app import GithubFileMissing, TreeEntry
from ge_core.repo_manifest import parse_manifest
from ge_core.run_plugins import copy_skill, load_plugins, parse_skill_manifest

ROOT = Path(__file__).resolve().parents[3]
PLUGINS = ROOT / "packages" / "plugins"
RUN_ANALYSIS = "packages/plugins/run-analysis"


def _tree() -> list[TreeEntry]:
    """The tracked files and their folders, as a recursive tree read lists them."""
    listed = subprocess.run(
        ["git", "ls-files", "-s", "-z", "--", "packages/plugins"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    entries: list[TreeEntry] = []
    folders: set[str] = set()
    for row in filter(None, listed.split("\0")):
        head, path = row.split("\t", 1)
        mode, sha, _ = head.split(" ")
        entries.append(TreeEntry(path, mode, "blob", sha, (ROOT / path).stat().st_size))
        parts = path.split("/")
        folders.update("/".join(parts[:i]) for i in range(1, len(parts)))
    entries += [TreeEntry(f, "040000", "tree", "0" * 40, 0) for f in sorted(folders)]
    return entries


def _repo(plugin: str) -> workspace.RepoPrompts:
    """A plugin's repository as Prompts opens it: `se.toml` and `plugin.toml` text."""
    folder = PLUGINS / plugin
    manifest = parse_manifest((folder / "se.toml").read_bytes())
    plugins = {
        f"packages/plugins/{plugin}/plugin.toml": (folder / "plugin.toml").read_text()
    }
    return workspace.RepoPrompts("token", _tree(), manifest.prompts, plugins=plugins)


def _baked(plugin: str, tmp_path: Path) -> dict[str, bytes]:
    """The files the plugin's task image bakes, by path in the skill folder."""
    found = next(p for p in load_plugins(PLUGINS) if p.name == plugin)
    copy_skill(found, tmp_path / found.skill.name)
    folder = tmp_path / found.skill.name
    return {
        p.relative_to(folder).as_posix(): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }


def test_the_prompts_overlay_equals_the_baked_skill(tmp_path: Path) -> None:
    """Every baked file is a member, from the source the plugin names, and no more."""
    repo = _repo("run-analysis")
    skill = repo.skills()[f"{RUN_ANALYSIS}/src/plugin/skills/analyze-runs"]
    baked = _baked("run-analysis", tmp_path)

    members = {
        overlay.removeprefix("analyze-runs/"): source
        for source, overlay in skill.baked.items()
    }
    assert set(members) | {"VERSION"} == set(baked)
    for relative, source in members.items():
        assert (ROOT / source).read_bytes() == baked[relative], relative
    assert skill.version == baked["VERSION"]


def test_the_brief_templates_are_editable_entries() -> None:
    """The brief templates enter the editable set; `VERSION` and scripts do not."""
    repo = _repo("run-analysis")
    skill = repo.skills()[f"{RUN_ANALYSIS}/src/plugin/skills/analyze-runs"]
    editable = {o for o in skill.baked.values() if editable_overlay_path(o)}
    declared = parse_skill_manifest((PLUGINS / "run-analysis/plugin.toml").read_text())
    assert declared is not None
    assert editable == {f"analyze-runs/{path}" for path in declared[0].editable}
    assert "analyze-runs/VERSION" not in editable
    assert repo.files()[f"{RUN_ANALYSIS}/src/scripts/templates/TASK-BRIEF.md.tmpl"]


def test_an_edit_maps_back_and_to_every_mirror() -> None:
    """An edited template maps to its source and to the copy each task image bakes."""
    repo = _repo("run-analysis")
    tree = {e.path: e for e in repo.tree}
    template = f"{RUN_ANALYSIS}/src/scripts/templates/TASK-BRIEF.md.tmpl"
    paths = workspace.skill_source_paths(repo.skills())
    assert paths["analyze-runs/scripts/templates/TASK-BRIEF.md.tmpl"] == template

    mirrored = workspace._mirror_targets(repo, tree, [template])

    assert mirrored
    assert set(mirrored.values()) == {template}
    assert all(target in tree and tree[target].kind == "blob" for target in mirrored), (
        "a mirror target must be a file the task image already bakes"
    )
    assert any(
        t.endswith(
            "environment/skills/analyze-runs/scripts/templates/TASK-BRIEF.md.tmpl"
        )
        for t in mirrored
    )


@pytest.mark.parametrize(
    "plugin",
    sorted(
        p.name
        for p in load_plugins(PLUGINS)
        # An external plugin ships no skill, so its prompts are plain skills.
        if p.manifest.skill is not None and (p.folder / "se.toml").is_file()
    ),
)
def test_every_plugin_skill_has_one_layout(plugin: str, tmp_path: Path) -> None:
    """For each plugin declaring prompts, a tree listing and a disk listing agree."""
    repo = _repo(plugin)
    baked = _baked(plugin, tmp_path)
    found = [
        s
        for s in repo.skills().values()
        if next(iter(s.baked.values())).startswith(plugin)
    ] or list(repo.skills().values())
    overlay: dict[str, bytes] = {}
    for skill in found:
        for source, path in skill.baked.items():
            overlay[path.partition("/")[2]] = (ROOT / source).read_bytes()
        if skill.version is not None:
            overlay["VERSION"] = skill.version
    assert overlay == baked


def test_a_skill_folder_with_no_plugin_manifest_is_its_own_files() -> None:
    """A repository whose skill folders are whole skills lists each folder's files."""
    manifest = parse_manifest((PLUGINS / "code-review/se.toml").read_bytes())
    repo = workspace.RepoPrompts("token", _tree(), manifest.prompts)
    skills = repo.skills()
    plain = workspace.skill_files(repo.tree, repo.prompts.skills)
    assert skills.keys() == plain.keys() and skills
    for folder, files in plain.items():
        name = folder.rpartition("/")[2]
        assert skills[folder].files == files
        assert skills[folder].version is None
        assert set(skills[folder].baked.values()) == {
            f"{name}/{e.path[len(folder) + 1 :]}" for e in files
        }


def test_an_unreadable_or_foreign_plugin_manifest_leaves_the_folder_plain() -> None:
    """A `plugin.toml` that does not name this folder's `SKILL.md` changes nothing."""
    repo = _repo("run-analysis")
    key = f"{RUN_ANALYSIS}/plugin.toml"
    for text in ("not toml [", '[skill]\nname = "x"\nentry = "src/other/SKILL.md"\n'):
        odd = workspace.RepoPrompts(
            "token", repo.tree, repo.prompts, plugins={key: text}
        )
        skill = odd.skills()[f"{RUN_ANALYSIS}/src/plugin/skills/analyze-runs"]
        assert list(skill.baked.values()) == ["analyze-runs/SKILL.md"]
        assert skill.version is None


class _Blobs:
    """A stand-in for `GithubApp.blob`: this repository's tracked bytes, by blob sha."""

    def __init__(self, tree: list[TreeEntry]) -> None:
        """Index the tree's blob paths by sha."""
        self.paths = {e.sha: e.path for e in tree if e.kind == "blob"}

    async def blob(self, token: str, full_name: str, sha: str):
        """The blob's bytes in one chunk, as GitHub streams them."""
        yield (ROOT / self.paths[sha]).read_bytes()


class _MissingBlobs(_Blobs):
    """A repository GitHub no longer returns blobs for, as after access is revoked."""

    async def blob(self, token: str, full_name: str, sha: str):
        """GitHub's 404 for the blob, as `GithubApp.blob` raises it."""
        raise GithubFileMissing(f"no blob {sha} in {full_name}")
        yield b""


async def test_a_plugin_manifest_github_cannot_return_refuses_the_read() -> None:
    """A `plugin.toml` GitHub no longer has refuses the Prompts read, as the other
    repository blob reads do (`fetch_verified_blob`), instead of a server error."""
    tree = _tree()
    manifest = parse_manifest((PLUGINS / "run-analysis" / "se.toml").read_bytes())
    report = ManifestReport("found", manifest=manifest, tree=tree)

    with pytest.raises(WorkspaceRefused):
        await _plugin_manifests([report], _MissingBlobs(tree), "token", "owner/repo")


def test_an_overlay_refuses_two_skills_of_one_name() -> None:
    """Two skill folders with one name would write the same overlay paths, so the
    overlay is refused, as the listing refuses them."""
    first = TreeEntry("a/review/SKILL.md", "100644", "blob", "1" * 40, 3)
    second = TreeEntry("b/review/SKILL.md", "100644", "blob", "2" * 40, 3)
    skills = {
        "a/review": workspace._plain_skill("a/review", [first]),
        "b/review": workspace._plain_skill("b/review", [second]),
    }

    with pytest.raises(workspace.WorkspaceInvalid):
        workspace._skill_members(
            SimpleNamespace(blob=print),
            SimpleNamespace(token="t"),
            None,
            "owner/repo",
            skills,
            {},
            {},
        )


async def test_picks_changed_since_the_read_refuse_its_plugin_manifests() -> None:
    """Manifests fetched for other picks are refused, so a newly picked plugin skill
    is never laid out as a plain folder; the read for these picks is accepted."""
    tree = _tree()
    manifest = parse_manifest((PLUGINS / "run-analysis" / "se.toml").read_bytes())
    bare = manifest.model_copy(
        update={"prompts": manifest.prompts.model_copy(update={"skills": []})}
    )
    report = ManifestReport("found", manifest=bare, tree=tree)
    picked = [f"{RUN_ANALYSIS}/src/plugin/skills/analyze-runs"]
    refuse = prompt_discovery.refuse_unread_manifests

    with pytest.raises(WorkspaceRefused):
        refuse(tree, picked, {})
    fetched = await _plugin_manifests(
        [report], _Blobs(tree), "token", "owner/repo", picked=picked
    )
    refuse(tree, picked, fetched)


async def test_a_picked_plugin_skill_folder_is_the_plugins_whole_skill() -> None:
    """A picked plugin skill folder reads the `plugin.toml` above it, so the pick holds
    what the image bakes even when `se.toml` declares no skills."""
    tree = _tree()
    manifest = parse_manifest((PLUGINS / "run-analysis" / "se.toml").read_bytes())
    bare = manifest.model_copy(
        update={"prompts": manifest.prompts.model_copy(update={"skills": []})}
    )
    report = ManifestReport("found", manifest=bare, tree=tree)
    picked = (f"{RUN_ANALYSIS}/src/plugin/skills/analyze-runs",)

    plugins = await _plugin_manifests(
        [report], _Blobs(tree), "token", "owner/repo", picked=picked
    )

    repo = workspace.RepoPrompts(
        "token",
        tree,
        prompts_from_picks(list(picked), []),
        picked=True,
        plugins=plugins,
    )
    (skill,) = repo.skills().values()
    assert skill.version is not None
    assert f"{RUN_ANALYSIS}/src/scripts/ra_common.py" in skill.baked

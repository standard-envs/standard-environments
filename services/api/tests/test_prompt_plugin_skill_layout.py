"""A Prompts skill from a plugin repository holds what its task image bakes, read from
this repository's own tree and manifests."""

from __future__ import annotations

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
from ge_cli_core.repo_manifest import parse_manifest
from ge_core.github_app import GithubFileMissing, TreeEntry
from ge_core.run_plugins import copy_skill, load_plugins, parse_skill_manifest
from scripts.repo_scans import scanned_blobs

ROOT = Path(__file__).resolve().parents[3]
PLUGINS = ROOT / "packages" / "plugins"
RUN_ANALYSIS = "packages/plugins/run-analysis"
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = ("packages/plugins/**",)


def _tree() -> list[TreeEntry]:
    """The tracked files and their folders, as a recursive tree read lists them, with
    the mode and blob sha Git's index records, the key `_Blobs` reads it back by."""
    entries: list[TreeEntry] = []
    folders: set[str] = set()
    for file, (mode, sha) in scanned_blobs(ROOT, SCANS).items():
        path = file.relative_to(ROOT).as_posix()
        entries.append(TreeEntry(path, mode, "blob", sha, file.stat().st_size))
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


def test_the_tree_reads_no_file_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tree takes each blob's sha from Git's index, as a tree read does, so no
    plugin file (430 MB of eval data among them) is read to hash it."""

    def refuse(path: Path) -> bytes:
        """Fail the read the tree must not make."""
        raise AssertionError(f"read {path}")

    monkeypatch.setattr(Path, "read_bytes", refuse)
    entries = {entry.path: entry for entry in _tree()}
    manifest = entries[f"{RUN_ANALYSIS}/plugin.toml"]
    assert (manifest.mode, manifest.kind, len(manifest.sha)) == ("100644", "blob", 40)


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


def test_a_shared_file_maps_to_the_mirrors_of_every_skill_that_bakes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task QA and run-analysis both bake the shared method; an edit reaches the
    analyze-runs eval copies even when Task QA, which has none, is listed first."""
    repo = _repo("run-analysis")
    plugins = {
        "packages/plugins/task-qa/plugin.toml": (
            PLUGINS / "task-qa/plugin.toml"
        ).read_text(),
        **repo.plugins,
    }
    task_qa = "packages/plugins/task-qa/src/plugin/skills"
    prompts = repo.prompts.model_copy(
        update={"skills": [*repo.prompts.skills, task_qa]}
    )
    repo = workspace.RepoPrompts("token", repo.tree, prompts, plugins=plugins)
    listed = workspace.RepoPrompts.skills
    monkeypatch.setattr(
        workspace.RepoPrompts,
        "skills",
        lambda self: dict(reversed(listed(self).items())),
    )
    method = "packages/plugins/shared/failure-analysis/METHOD.md"
    tree = {e.path: e for e in repo.tree}
    assert list(repo.skills()) == [
        f"{task_qa}/task-qa",
        f"{RUN_ANALYSIS}/src/plugin/skills/analyze-runs",
    ]

    mirrored = workspace._mirror_targets(repo, tree, [method])

    assert any(
        t.endswith("environment/skills/analyze-runs/failure-analysis/METHOD.md")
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


def test_a_root_plugin_manifest_naming_a_shared_component_refuses_the_read() -> None:
    """A repository-root `plugin.toml` has no folder beside it for `shared`, so its
    component would leave the repository; the read refuses instead of dropping it."""
    folder = "src/plugin/skills/go"
    tree = [TreeEntry(f"{folder}/SKILL.md", "100644", "blob", "1" * 40, 1)]
    text = (
        f'version = "1.0.0"\n[skill]\nname = "go"\nentry = "{folder}/SKILL.md"\n'
        'shared = ["method"]\n'
    )
    repo = workspace.RepoPrompts(
        "token", tree, prompts_from_picks([folder], []), plugins={"plugin.toml": text}
    )
    with pytest.raises(WorkspaceRefused, match="outside the repository"):
        repo.skills()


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


def _blob(path: str, sha: str = "a" * 40, size: int = 1) -> TreeEntry:
    """A regular tracked file at *path*."""
    return TreeEntry(path, "100644", "blob", sha, size)


def test_a_link_inside_a_skill_folder_is_refused_and_one_outside_is_ignored() -> None:
    """Baking a skill would drop or follow a link, so a link or submodule in a skill
    folder is refused by path; the same entry outside every skill changes nothing."""
    plain = _blob("skills/review/SKILL.md", "3" * 40, 3)
    link = TreeEntry("skills/review/link.md", "120000", "blob", "1" * 40, 0)
    module = TreeEntry("skills/review/tool", "160000", "commit", "2" * 40, 0)
    outside = TreeEntry("docs/link.md", "120000", "blob", "4" * 40, 0)

    workspace._refuse_links([plain, outside], ["skills/review"])
    with pytest.raises(workspace.WorkspaceInvalid, match="skills/review/link.md"):
        workspace._refuse_links([plain, link, outside], ["skills/review"])
    with pytest.raises(workspace.WorkspaceInvalid, match="skills/review/tool"):
        workspace._refuse_links([plain, module], ["skills/review"])


def test_a_skills_root_holds_one_skill_or_its_child_folders() -> None:
    """A root holding `SKILL.md` is one skill whose nested files keep their paths; a
    root without one holds each child folder that has `SKILL.md`, links excluded."""
    tree = [
        _blob("plain/SKILL.md", "1" * 40),
        _blob("plain/notes.md", "2" * 40),
        TreeEntry("plain/link.md", "120000", "blob", "3" * 40, 0),
        _blob("plain/deeper/SKILL.md", "4" * 40),
        _blob("plain/deeper/extra.md", "5" * 40),
    ]

    found = workspace.skill_files(tree, ["plain"])
    assert list(found) == ["plain"]
    assert [entry.path for entry in found["plain"]] == [
        "plain/SKILL.md",
        "plain/deeper/SKILL.md",
        "plain/deeper/extra.md",
        "plain/notes.md",
    ]

    children = workspace.skill_files(
        [_blob("skills/review-a/SKILL.md"), _blob("skills/shared/notes.md")],
        ["skills"],
    )
    assert list(children) == ["skills/review-a"]
    assert [entry.path for entry in children["skills/review-a"]] == [
        "skills/review-a/SKILL.md"
    ]


def test_a_template_pattern_skips_files_a_skill_already_holds() -> None:
    """A `[prompts].files` glob that also reaches into a skill takes only the files
    no skill holds, so a template is edited once."""
    from ge_cli_core.repo_manifest import Prompts

    tree = [
        _blob("skills/a/SKILL.md"),
        _blob("skills/a/brief.md.tmpl"),
        _blob("docs/brief.md.tmpl"),
    ]

    found = workspace.template_files(
        tree, Prompts(skills=["skills"], files=["**/*.tmpl"])
    )

    assert [entry.path for entry in found] == ["docs/brief.md.tmpl"]


def test_the_members_digest_follows_only_baked_paths_and_versions() -> None:
    """Two names over the same bytes digest alike, and a new version or blob changes
    it, so a cached committed overlay rebuilds exactly when its members moved."""
    from dataclasses import replace

    first = _blob("a/review/SKILL.md", "1" * 40, 3)
    other = _blob("a/review/notes.md", "2" * 40, 4)
    plain = workspace._plain_skill("a/review", [first, other])
    renamed = workspace._plain_skill("b/review", [first, other])

    digest = workspace._members_digest({"a/review": plain})
    assert workspace._members_digest({"b/review": renamed}) == digest
    assert workspace._members_digest({"a/review": replace(plain, version=b"9\n")}) != (
        digest
    )
    moved = workspace._plain_skill("a/review", [replace(first, sha="9" * 40), other])
    assert workspace._members_digest({"a/review": moved}) != digest


async def test_an_edited_skill_file_is_read_from_its_edit_before_its_kept_blob(
    monkeypatch,
) -> None:
    """Each baked member reads the edit, then the kept blob, then GitHub, with the
    edit's size and the file mode the image bakes."""
    from types import SimpleNamespace
    from uuid import uuid4

    from ge_api.db.tables import PromptWorkspaceFile

    edited = _blob("a/review/SKILL.md", "e" * 40, 9)
    kept = _blob("a/review/notes.md", "c" * 40, 7)
    remote = _blob("a/review/extra.md", "d" * 40, 5)
    skill = workspace._plain_skill("a/review", [edited, kept, remote])
    edits = {
        edited.path: PromptWorkspaceFile(
            workspace_id=uuid4(),
            path=edited.path,
            digest="sha256:" + "1" * 64,
            size_bytes=11,
            base_blob_sha=edited.sha,
        )
    }
    stored = {"sha256:" + "1" * 64: b"edited", "sha256:" + "2" * 64: b"kept"}
    reads: list[tuple[str, str]] = []

    async def stored_chunks(storage, digest: str, size: int):
        """The content store's bytes for *digest*, recorded."""
        reads.append(("store", digest))
        yield stored[digest]

    class Github:
        """GitHub's blob read, by blob sha."""

        async def blob(self, token: str, full_name: str, sha: str):
            """The remote bytes for *sha*, recorded."""
            reads.append(("github", sha))
            yield b"remote"

    monkeypatch.setattr(workspace, "stored_chunks", stored_chunks)
    members = workspace._skill_members(
        Github(),
        SimpleNamespace(token="t"),
        object(),
        "owner/repo",
        {"a/review": skill},
        edits,
        {
            kept.sha: SimpleNamespace(digest="sha256:" + "2" * 64, size_bytes=7),
            edited.sha: SimpleNamespace(digest="sha256:" + "2" * 64, size_bytes=7),
        },
    )
    by_path = {member.path: member for member in members}

    async def read(member) -> bytes:
        """All bytes one member yields."""
        return b"".join([chunk async for chunk in member.source()])

    assert set(by_path) == {"review/SKILL.md", "review/notes.md", "review/extra.md"}
    assert (by_path["review/SKILL.md"].size, by_path["review/SKILL.md"].mode) == (
        11,
        0o644,
    )
    assert await read(by_path["review/SKILL.md"]) == b"edited"
    assert await read(by_path["review/notes.md"]) == b"kept"
    assert await read(by_path["review/extra.md"]) == b"remote"
    assert reads == [
        ("store", "sha256:" + "1" * 64),
        ("store", "sha256:" + "2" * 64),
        ("github", remote.sha),
    ]


def test_a_pick_must_name_a_folder_and_a_file_its_pattern_matches() -> None:
    """A pick is refused unless its skill names a folder of the imported commit and
    its file pattern matches one plain file there."""
    from ge_api.prompt_workspace_schemas import PromptPicks

    tree = [
        TreeEntry("skills", "040000", "tree", "0" * 40, 0),
        TreeEntry("skills/a", "040000", "tree", "0" * 40, 0),
        _blob("skills/a/SKILL.md"),
        _blob("docs/brief.md.tmpl"),
    ]

    chosen = workspace._checked_picks(
        tree, PromptPicks(skills=["skills"], files=["**/*.tmpl"])
    )
    assert (chosen.skills, chosen.files) == (["skills"], ["**/*.tmpl"])
    picked = workspace._checked_picks(
        tree, PromptPicks(files=["skills/a/SKILL.md", "**/*.tmpl"])
    )
    assert (picked.skills, picked.files) == (["skills/a"], ["**/*.tmpl"])
    with pytest.raises(workspace.WorkspaceInvalid, match="not a folder"):
        workspace._checked_picks(tree, PromptPicks(skills=["missing"]))
    with pytest.raises(workspace.WorkspaceInvalid, match="names no file"):
        workspace._checked_picks(tree, PromptPicks(files=["docs/*.md"]))
    with pytest.raises(workspace.WorkspaceInvalid, match="not a repository path"):
        workspace._checked_picks(tree, PromptPicks(files=["../escape.md"]))


async def test_a_baked_skill_carries_its_plugin_version_file() -> None:
    """A plugin-made skill's `VERSION` member holds its version, so the image can tell
    one baked skill from another."""
    from dataclasses import replace
    from types import SimpleNamespace

    skill = replace(
        workspace._plain_skill("a/review", [_blob("a/review/SKILL.md")]),
        version=b"1.2.3\n",
    )

    async def blob(*_args):
        """A skill file GitHub never has to return here."""
        yield b""

    members = workspace._skill_members(
        SimpleNamespace(blob=blob),
        SimpleNamespace(token="t"),
        object(),
        "owner/repo",
        {"a/review": skill},
        {},
        {},
    )
    version = next(member for member in members if member.path == "review/VERSION")
    assert (version.size, version.mode) == (6, 0o644)
    assert b"".join([chunk async for chunk in version.source()]) == b"1.2.3\n"


def test_a_mirror_folder_without_the_skill_file_is_not_a_target() -> None:
    """A mirrored copy is written only into a `[prompts].mirrors` folder that holds
    the skill's `SKILL.md` on main, never into one that merely matches the glob."""
    from ge_cli_core.repo_manifest import Prompts

    source = _blob("skills/a/SKILL.md")
    repo = workspace.RepoPrompts(
        "token",
        [source],
        Prompts(skills=["skills"], mirrors=["env/*/skills"]),
        plugins={},
    )
    tree = {
        "env/one/skills/a/SKILL.md": _blob("env/one/skills/a/SKILL.md"),
        "env/one/skills": TreeEntry("env/one/skills", "040000", "tree", "0" * 40, 0),
        "env/two/skills": TreeEntry("env/two/skills", "040000", "tree", "0" * 40, 0),
    }

    assert workspace._mirror_targets(repo, tree, [source.path]) == {
        "env/one/skills/a/SKILL.md": source.path
    }
    assert (
        workspace._mirror_targets(
            workspace.RepoPrompts("token", [source], Prompts(), plugins={}),
            tree,
            [source.path],
        )
        == {}
    )

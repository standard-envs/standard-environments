"""`scripts/harbor_branches.py` against real git repositories: which `patched/*`
branches the fork has, the upstream commit each stands on, and which is newest."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from harbor_fork_world import (
    SCRIPTS,
    World,
    _commit,
    _git,
    _load_branches,
    _patch,
    build_world,
)


@pytest.fixture
def world(tmp_path: Path) -> World:
    """Upstream at v1.0.0 and v1.1.0 and a fork stack on v1.0.0, as
    `harbor_fork_world.build_world` makes them."""
    return build_world(tmp_path)


def test_a_local_release_tag_that_differs_from_upstream_stops_the_fetch(
    world: World,
) -> None:
    """A branch's base is the tag its name gives, so a local tag of that name moved
    onto a patch stops the upstream fetch instead of moving the base."""
    mod = _load_branches()
    _git(world.clone, "tag", "--force", "v1.0.0", "patched/v1.0.0")

    with pytest.raises(mod.UpdateError, match="would clobber existing tag"):
        mod.ensure_upstream(world.clone, str(world.upstream))


def test_an_at_branch_stands_on_the_upstream_commit_its_name_gives(
    world: World,
) -> None:
    """An `--at` branch has no tag, so the commit in its name marks where our
    patches start."""
    mod = _load_branches()
    untagged = _commit(world.upstream, "upstream after the release", e__txt="e\n")
    mod.ensure_upstream(world.clone, str(world.upstream))
    message = _patch("patch on it", "alpha")
    tip = _git(
        world.clone,
        "commit-tree",
        f"{untagged}^{{tree}}",
        "-p",
        untagged,
        "-m",
        message,
    )

    assert mod.declared_base(world.clone, f"at-{untagged}", tip) == untagged


def test_a_side_branch_holding_an_old_patch_does_not_make_its_stack_newest(
    world: World,
) -> None:
    """An upstream side branch that holds an old stack's commit cannot rank that
    stack past a newer release, because each branch's base comes from its name."""
    mod = _load_branches()
    message = _patch("alpha on the release", "alpha")
    tip = _git(
        world.upstream,
        "commit-tree",
        f"{world.v110}^{{tree}}",
        "-p",
        world.v110,
        "-m",
        message,
    )
    stack = f"{tip}:refs/heads/patched/v1.1.0"
    _git(world.upstream, "push", "--quiet", str(world.origin), stack)
    side = "patched/v1.0.0~1:refs/heads/side"
    _git(world.clone, "push", "--quiet", str(world.upstream), side)
    mod.ensure_upstream(world.clone, str(world.upstream))
    _git(world.clone, "fetch", "--quiet", "origin")

    assert mod.newest_patched(world.clone, "origin")[0] == "v1.1.0"


@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("experiment", "declares no base"),
        ("v1.1.0", "does not stand on v1.1.0"),
        (
            "at-00000000",
            "declares no base: name it after a vX.Y.Z tag or at-<full commit>",
        ),
        (f"at-{'0' * 40}", f"does not stand on {'0' * 40}"),
    ],
)
def test_a_patched_branch_whose_name_gives_no_base_under_it_is_refused(
    world: World, name: str, refused: str
) -> None:
    """Only its name gives a branch its base, so a branch whose name declares none,
    or that does not hold the base its name gives, is refused by name."""
    mod = _load_branches()
    _git(world.clone, "push", "--quiet", "origin", f"patched/v1.0.0:patched/{name}")
    mod.ensure_upstream(world.clone, str(world.upstream))
    _git(world.clone, "fetch", "--quiet", "origin")

    with pytest.raises(mod.UpdateError, match=f"patched/{name} {refused}"):
        mod.newest_patched(world.clone, "origin")


@pytest.mark.parametrize("form", ["release", "at"])
def test_a_patched_branch_whose_base_no_upstream_branch_holds_is_refused(
    world: World, form: str
) -> None:
    """A base must be upstream code: naming one of our commits as the base would keep
    the patches under it out of every replay, so the branch is refused."""
    mod = _load_branches()
    ours = _git(world.clone, "rev-parse", "patched/v1.0.0~1")
    name = "v1.2.0" if form == "release" else f"at-{ours}"
    if form == "release":
        _git(world.clone, "tag", name, ours)
    refspec = f"patched/v1.0.0:refs/heads/patched/{name}"
    _git(world.clone, "push", "--quiet", "origin", refspec)
    mod.ensure_upstream(world.clone, str(world.upstream))
    _git(world.clone, "fetch", "--quiet", "origin")

    with pytest.raises(mod.UpdateError, match="which no upstream branch holds"):
        mod.newest_patched(world.clone, "origin")


def test_a_release_tag_upstream_does_not_publish_is_refused(world: World) -> None:
    """A local release tag on our commit, held only by an upstream side branch, is not
    upstream's release, so the patches under it are not taken as its base."""
    mod = _load_branches()
    ours = _git(world.clone, "rev-parse", "patched/v1.0.0~1")
    _git(world.clone, "push", "--quiet", str(world.upstream), f"{ours}:refs/heads/side")
    _git(world.clone, "tag", "v1.2.0", ours)
    refspec = "patched/v1.0.0:refs/heads/patched/v1.2.0"
    _git(world.clone, "push", "--quiet", "origin", refspec)
    mod.ensure_upstream(world.clone, str(world.upstream))
    _git(world.clone, "fetch", "--quiet", "origin")

    refused = "tag v1.2.0, which upstream does not publish"
    with pytest.raises(mod.UpdateError, match=refused):
        mod.newest_patched(world.clone, "origin")


def test_a_release_upstream_withdrew_with_its_branch_is_refused(world: World) -> None:
    """A fetched tag outlives its withdrawal upstream, so the fetch drops the deleted
    branch that held it and the base is refused as held by no upstream branch."""
    mod = _load_branches()
    rc_tree = f"{world.v110}^{{tree}}"
    rc = _git(world.upstream, "commit-tree", rc_tree, "-p", world.v110, "-m", "rc")
    _git(world.upstream, "update-ref", "refs/heads/rc", rc)
    _git(world.upstream, "tag", "v1.2.0", rc)
    mod.ensure_upstream(world.clone, str(world.upstream))
    message = _patch("alpha on the rc", "alpha")
    tip = _git(world.clone, "commit-tree", f"{rc}^{{tree}}", "-p", rc, "-m", message)
    _git(world.clone, "push", "--quiet", "origin", f"{tip}:refs/heads/patched/v1.2.0")
    _git(world.upstream, "tag", "-d", "v1.2.0")
    _git(world.upstream, "update-ref", "-d", "refs/heads/rc")
    mod.ensure_upstream(world.clone, str(world.upstream))
    _git(world.clone, "fetch", "--quiet", "origin")

    with pytest.raises(mod.UpdateError, match="v1.2.0, which no upstream branch holds"):
        mod.newest_patched(world.clone, "origin")


def test_two_patched_branches_on_diverging_upstream_commits_are_refused(
    world: World,
) -> None:
    """Commit counts cannot rank bases on diverging upstream branches, so two such
    branches are refused by name instead of one being taken as newest."""
    mod = _load_branches()
    _git(world.upstream, "switch", "--quiet", "-c", "side", world.v100)
    _commit(world.upstream, "side one", s__txt="1\n")
    side = _commit(world.upstream, "side two", s__txt="2\n")
    _git(world.upstream, "switch", "--quiet", "main")
    for name, base in (("v1.1.0", world.v110), (f"at-{side}", side)):
        message = _patch(f"alpha on {name}", "alpha")
        tip = _git(
            world.upstream, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", message
        )
        refspec = f"{tip}:refs/heads/patched/{name}"
        _git(world.upstream, "push", "--quiet", str(world.origin), refspec)
    mod.ensure_upstream(world.clone, str(world.upstream))
    _git(world.clone, "fetch", "--quiet", "origin")

    refused = f"patched/v1.1.0 and patched/at-{side} stand on upstream commits"
    with pytest.raises(mod.UpdateError, match=refused):
        mod.newest_patched(world.clone, "origin")


def test_harbor_update_uses_only_public_names_from_harbor_branches() -> None:
    """`harbor_update.py` reaches `harbor_branches` through its public API,
    not private `_`-prefixed helpers."""
    tree = ast.parse((SCRIPTS / "harbor_update.py").read_text())
    imported = [
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "harbor_branches"
        for alias in node.names
    ]
    assert [name for name in imported if name.startswith("_")] == []


def test_public_url_and_release_tag_helpers() -> None:
    """Public URL and tag helpers match GitHub remotes and `vX.Y.Z` release tags."""
    mod = _load_branches()
    assert mod.github_repo("https://github.com/org/repo.git") == "org/repo"
    assert mod.github_repo("git@github.com:org/repo/") == "org/repo"
    assert mod.github_repo("ssh://git@github.com/org/repo") == "org/repo"
    assert mod.is_release_tag("v0.25.0") is True
    assert mod.is_release_tag("v0.25.0-rc1") is False

"""`scripts/harbor_update.py` against real git repositories: a fake upstream with
two release tags, a fork carrying a patch stack, and a working clone of the fork."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"
SCRIPT = SCRIPTS / "harbor_update.py"
#: Two entries in the shape upstream Harbor's CHANGELOG.md writes them.
CHANGELOG_BASE = "# Changelog\n\n## Read only Legacy archive\n\nOld entries.\n"
CHANGELOG_NEXT = (
    "# Changelog\n\n"
    "## Unreleased\n\n"
    "- **Breaking (separate verifiers):** Verifier-specific images now take "
    "precedence over inherited agent images.\n\n"
    "## Unreleased — RewardKit pass-style aggregations require full marks\n\n"
    "**Breaking.** `all-pass`, `any-pass`, and `required-pass` count a score as\n"
    "passing only when it is at least `1.0`.\n\n"
    "## Unreleased — Qwen Code subagent trajectories included in trials\n\n"
    "Subagent trajectories are saved.\n\n"
    "## Read only Legacy archive\n\nOld entries.\n"
)


def _load():
    """Import the script as a module, with `scripts/` importable for its sibling."""
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("harbor_update", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> str:
    """Run git in `repo` and return its trimmed stdout."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init(repo: Path, *, bare: bool = False) -> Path:
    """Create a repository whose commits need no global identity or signing key."""
    repo.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--quiet", "-b", "main", *(["--bare"] if bare else []), "."],
        cwd=repo,
        check=True,
    )
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    return repo


def _commit(repo: Path, message: str, **files: str) -> str:
    """Write `files` (underscores in a name become dots), commit, return the sha."""
    for name, text in files.items():
        (repo / name.replace("__", ".")).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "--quiet", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _patch(subject: str, slug: str) -> str:
    """A patch commit message carrying the three trailers the stack requires."""
    return (
        f"{subject}\n\nPatch: {slug}\nWhy: we need {slug}\n"
        f"Proof: tests/test_{slug}.py\n"
    )


@dataclass(frozen=True)
class World:
    """The three repositories a run touches, plus the tag commits upstream holds."""

    upstream: Path
    origin: Path
    clone: Path
    v100: str
    v110: str


@pytest.fixture
def world(tmp_path: Path) -> World:
    """Upstream at v1.0.0 and v1.1.0; the fork's `patched/v1.0.0` holds four commits
    in three patches: one clean, one that conflicts, one upstream later absorbed."""
    upstream = _init(tmp_path / "upstream")
    v100 = _commit(
        upstream,
        "base",
        a__txt="one\ntwo\nthree\n",
        b__txt="b\n",
        CHANGELOG__md=CHANGELOG_BASE,
    )
    _git(upstream, "tag", "v1.0.0")
    v110 = _commit(
        upstream,
        "upstream moves",
        a__txt="one\nTWO upstream\nthree\n",
        b__txt="b\nabsorbed\n",
        CHANGELOG__md=CHANGELOG_NEXT,
    )
    _git(upstream, "tag", "v1.1.0")

    origin = _init(tmp_path / "origin.git", bare=True)
    clone = _init(tmp_path / "harbor-patches")
    _git(clone, "remote", "add", "origin", str(origin))
    _git(clone, "fetch", "--quiet", str(upstream), "tag", "v1.0.0")
    _git(clone, "switch", "--quiet", "-c", "patched/v1.0.0", "v1.0.0")
    _commit(clone, _patch("add c", "alpha"), c__txt="c\n")
    _commit(clone, _patch("patch a", "beta"), a__txt="one\ntwo patched\nthree\n")
    _commit(clone, _patch("extend b", "gamma"), b__txt="b\nabsorbed\n")
    _commit(clone, _patch("more c", "alpha"), c__txt="c\nmore\n")
    _git(clone, "push", "--quiet", "origin", "patched/v1.0.0", "v1.0.0")
    _git(clone, "switch", "--quiet", "--detach")
    return World(upstream, origin, clone, v100, v110)


def _begin(mod, world: World, **target: str):
    """Start a run in the fixture clone against the fixture fork and upstream."""
    return mod.begin(
        world.clone,
        fork_url=str(world.origin),
        upstream_url=str(world.upstream),
        **target,
    )


def _worktree(mod, world: World) -> Path:
    """The sync worktree the run in progress is replaying into."""
    return Path(mod.load_state(world.clone)["worktree"])


def test_the_stack_is_read_as_patches_in_first_appearance_order(world: World) -> None:
    """Commits sharing a slug are one patch, described by its first commit."""
    mod = _load()

    stack = mod.read_stack(world.clone, "v1.0.0", "patched/v1.0.0")

    assert [(p.slug, len(p.commits)) for p in stack] == [
        ("alpha", 2),
        ("beta", 1),
        ("gamma", 1),
    ]
    assert stack[1].why == "we need beta"
    assert stack[1].proof == "tests/test_beta.py"


def test_a_commit_without_trailers_is_refused_by_name(world: World) -> None:
    """Rule 4: a stack with an undescribed commit cannot be replayed."""
    mod = _load()
    _git(world.clone, "switch", "--quiet", "patched/v1.0.0")
    _commit(world.clone, "drive-by edit", d__txt="d\n")

    with pytest.raises(mod.UpdateError, match="drive-by edit"):
        mod.read_stack(world.clone, "v1.0.0", "patched/v1.0.0")


# Review note: the ancestry and registry cases stay here, beside the `world` fixture
# and the `_git`, `_commit` and `_patch` helpers the script's other tests share;
# splitting them out would move that setup from under the 60 tests already here.
def _squash_merge(world: World, subject: str, **files: str) -> str:
    """Land a commit with no trailers on `patched/v1.0.0`, as a squash merge does."""
    _git(world.clone, "switch", "--quiet", "patched/v1.0.0")
    sha = _commit(world.clone, subject, **files)
    _git(world.clone, "push", "--quiet", "origin", "patched/v1.0.0")
    _git(world.clone, "switch", "--quiet", "--detach")
    return sha


def _registry(mod, tmp_path: Path, **rows: str) -> None:
    """Point the script at a trailer registry holding one row per commit given."""
    path = tmp_path / "trailers.toml"
    path.write_text(
        "".join(
            f'[{sha}]\npr = 9\npatch = "{slug}"\nwhy = "we need {slug}"\n'
            f'proof = "tests/test_{slug}.py"\n\n'
            for slug, sha in rows.items()
        )
    )
    mod.TRAILER_REGISTRY = path


def test_a_trailerless_tip_still_stands_on_its_upstream_base(world: World) -> None:
    """The base comes from the branch name, so a squash-merged tip is not read as
    the upstream base."""
    mod = _load()
    _squash_merge(world, "squash-merged fix (#9)", d__txt="d\n")
    mod.ensure_upstream(world.clone, str(world.upstream))

    assert mod.declared_base(world.clone, "v1.0.0", "patched/v1.0.0") == world.v100


def test_a_local_release_tag_that_differs_from_upstream_stops_the_fetch(
    world: World,
) -> None:
    """A branch's base is the tag its name gives, so a local tag of that name moved
    onto a patch stops the upstream fetch instead of moving the base."""
    mod = _load()
    _git(world.clone, "tag", "--force", "v1.0.0", "patched/v1.0.0")

    with pytest.raises(mod.UpdateError, match="would clobber existing tag"):
        mod.ensure_upstream(world.clone, str(world.upstream))


def test_an_at_branch_stands_on_the_upstream_commit_its_name_gives(
    world: World,
) -> None:
    """An `--at` branch has no tag, so the commit in its name marks where our
    patches start."""
    mod = _load()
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
    mod = _load()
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
    mod = _load()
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
    mod = _load()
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


def test_a_release_upstream_withdrew_with_its_branch_is_refused(world: World) -> None:
    """A fetched tag outlives its withdrawal upstream, so the fetch drops the deleted
    branch that held it and the base is refused as held by no upstream branch."""
    mod = _load()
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


def test_a_run_replays_a_patch_an_upstream_branch_holds_but_the_release_lacks(
    world: World,
) -> None:
    """Only the release a run moves to marks the old base, so a patch commit that an
    upstream side branch holds is still queued for replay."""
    mod = _load()
    alpha = "patched/v1.0.0~3:refs/heads/side"
    _git(world.clone, "push", "--quiet", str(world.upstream), alpha)

    state = _begin(mod, world)

    assert [item["slug"] for item in state["queue"]] == ["alpha", "beta", "gamma"]


def test_a_release_that_holds_the_old_stack_queues_none_of_it(world: World) -> None:
    """Commits the target already holds stay out of the queue, so a stack upstream
    took as-is is not replayed onto itself."""
    mod = _load()
    _git(world.upstream, "fetch", "--quiet", str(world.origin), "patched/v1.0.0")
    _git(world.upstream, "branch", "release-1.2", "FETCH_HEAD")
    _git(world.upstream, "tag", "v1.2.0", "release-1.2")

    state = _begin(mod, world, tag="v1.2.0")

    assert state["queue"] == []


def test_an_update_to_a_tag_that_is_not_a_release_makes_no_branch(
    world: World,
) -> None:
    """`update <tag>` takes only a vX.Y.Z tag, since the branch it makes must name
    its base; another tag is refused before any branch is made."""
    mod = _load()
    _git(world.upstream, "tag", "v1.1.0-rc1", world.v110)

    with pytest.raises(mod.UpdateError, match="v1.1.0-rc1 is not a vX.Y.Z release"):
        _begin(mod, world, tag="v1.1.0-rc1")

    assert _git(world.clone, "branch", "--list", "*v1.1.0-rc1") == ""


def test_an_update_to_a_release_no_upstream_branch_holds_makes_no_branch(
    world: World,
) -> None:
    """A release's commit must be on an upstream branch, as an `--at` commit must,
    or its branch would be refused on every read; it is refused before any is made."""
    mod = _load()
    tree = f"{world.v110}^{{tree}}"
    loose = _git(world.upstream, "commit-tree", tree, "-p", world.v110, "-m", "loose")
    _git(world.upstream, "tag", "v1.2.0", loose)

    with pytest.raises(mod.UpdateError, match="v1.2.0 is not a commit on an upstream"):
        _begin(mod, world, tag="v1.2.0")

    assert _git(world.clone, "branch", "--list", "*v1.2.0") == ""


def test_a_commit_without_trailers_takes_them_from_its_registry_row(
    world: World, tmp_path: Path
) -> None:
    """A squash-merged commit is described by the registry row keyed by its sha."""
    mod = _load()
    sha = _squash_merge(world, "squash-merged fix (#9)", d__txt="d\n")
    _registry(mod, tmp_path, delta=sha)

    stack = mod.read_stack(world.clone, "v1.0.0", "patched/v1.0.0")

    assert (stack[-1].slug, stack[-1].why, stack[-1].proof) == (
        "delta",
        "we need delta",
        "tests/test_delta.py",
    )


def test_a_registry_that_is_not_valid_toml_is_refused_by_name(tmp_path: Path) -> None:
    """A syntax error in the registry is a refusal naming the file, not a traceback."""
    mod = _load()
    path = tmp_path / "trailers.toml"
    path.write_text("[abc\npr = 9\n")

    with pytest.raises(mod.UpdateError, match=r"trailers\.toml is not valid TOML"):
        mod.registry_trailers(path)


def test_a_registry_row_does_not_complete_a_commit_with_some_trailers(
    world: World, tmp_path: Path
) -> None:
    """A row describes only a commit with none of the three trailers, so a partly
    described commit is still refused rather than credited to the row."""
    mod = _load()
    sha = _squash_merge(world, "partly described fix\n\nPatch: delta\n", d__txt="d\n")
    _registry(mod, tmp_path, delta=sha)

    with pytest.raises(mod.UpdateError, match=sha[:12]):
        mod.read_stack(world.clone, "v1.0.0", "patched/v1.0.0")


@pytest.mark.parametrize("pr", ["", 'pr = "nine"\n'])
def test_a_registry_row_without_its_fork_pull_request_number_is_refused(
    world: World, tmp_path: Path, pr: str
) -> None:
    """Every row names the fork PR number it came from, so a reviewer can check it."""
    mod = _load()
    sha = _squash_merge(world, "squash-merged fix (#9)", d__txt="d\n")
    _registry(mod, tmp_path, delta=sha)
    mod.TRAILER_REGISTRY.write_text(
        mod.TRAILER_REGISTRY.read_text().replace("pr = 9\n", pr)
    )

    with pytest.raises(mod.UpdateError, match=sha):
        mod.read_stack(world.clone, "v1.0.0", "patched/v1.0.0")


@pytest.mark.parametrize(
    ("field", "blank"),
    [
        ('why = "we need delta"', 'why = " "'),
        ('proof = "tests/test_delta.py"', "proof = 7"),
        ('why = "we need delta"', 'why = "we need\\ndelta"'),
    ],
)
def test_a_registry_row_that_is_not_one_trailer_value_is_refused(
    world: World, tmp_path: Path, field: str, blank: str
) -> None:
    """A blank or multi-line value would be written as a trailer the next read
    cannot get back, so the row is refused when the registry loads."""
    mod = _load()
    sha = _squash_merge(world, "squash-merged fix (#9)", d__txt="d\n")
    _registry(mod, tmp_path, delta=sha)
    mod.TRAILER_REGISTRY.write_text(
        mod.TRAILER_REGISTRY.read_text().replace(field, blank)
    )

    with pytest.raises(mod.UpdateError, match=sha):
        mod.read_stack(world.clone, "v1.0.0", "patched/v1.0.0")


def test_the_replay_writes_a_registry_row_into_the_replayed_commit(
    world: World, tmp_path: Path
) -> None:
    """Settling a replayed patch writes in the trailers its registry row supplied, so
    the new stack never needs the registry."""
    mod = _load()
    sha = _squash_merge(world, "squash-merged fix (#9)", d__txt="d\n")
    item = {"slug": "delta", "why": "we need delta", "proof": "tests/test_delta.py"}
    item |= {"start": _git(world.clone, "rev-parse", f"{sha}~1"), "conflicted": False}
    state: dict = {"kept": [], "rewritten": [], "dropped": []}

    mod._settle(world.clone, state, world.clone, item)

    _registry(mod, tmp_path)
    stack = mod.read_stack(world.clone, "v1.0.0", "HEAD")
    assert [(p.slug, p.why, p.proof) for p in stack][-1] == (
        "delta",
        "we need delta",
        "tests/test_delta.py",
    )
    assert state["kept"] == ["delta"]


def test_the_upstream_remote_cannot_be_pushed_to(world: World) -> None:
    """Rule 1: nothing reaches upstream Harbor from a fork checkout."""
    mod = _load()

    mod.ensure_upstream(world.clone, str(world.upstream))

    assert _git(world.clone, "remote", "get-url", "--push", "upstream") == "DISABLED"
    assert _git(world.clone, "remote", "get-url", "upstream") == str(world.upstream)


def test_status_names_a_release_the_fork_has_not_reached(world: World) -> None:
    """The newest upstream tag is compared with the newest patched branch and pin."""
    mod = _load()

    report = mod.status(
        world.clone,
        fork_url=str(world.origin),
        upstream_url=str(world.upstream),
        pin_commit="0" * 40,
    )

    assert report["upstream_tag"] == "v1.1.0"
    assert report["patched"] == "v1.0.0"
    assert report["up_to_date"] is False
    assert report["pin_current"] is False


def test_a_run_targets_the_newest_release_and_stops_at_the_first_conflict(
    world: World,
) -> None:
    """The clean patch lands folded into one commit; the conflict report carries
    what is needed to re-patch."""
    mod = _load()
    state = _begin(mod, world)
    assert state["name"] == "v1.1.0"
    assert state["target"] == world.v110

    with pytest.raises(mod.Conflict) as stopped:
        mod.advance(world.clone)

    report = str(stopped.value)
    for expected in (
        "beta",
        "we need beta",
        "tests/test_beta.py",
        "a.txt",
        "upstream moves",
    ):
        assert expected in report
    worktree = _worktree(mod, world)
    assert _git(worktree, "log", "--format=%s", "v1.1.0..HEAD") == "add c"
    assert (worktree / "c.txt").read_text() == "c\nmore\n"


def test_continue_keeps_the_repatched_commit_and_drops_what_upstream_absorbed(
    world: World,
) -> None:
    """A resolved conflict is recorded as rewritten; an empty replay is dropped."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    worktree = _worktree(mod, world)
    (worktree / "a.txt").write_text("one\nTWO upstream patched\nthree\n")
    _git(worktree, "add", "a.txt")

    mod.resume(world.clone)

    state = mod.load_state(world.clone)
    assert state["kept"] == ["alpha"]
    assert state["rewritten"] == ["beta"]
    assert state["dropped"] == [{"slug": "gamma", "reason": mod.ABSORBED}]
    stack = mod.read_stack(worktree, "v1.1.0", "HEAD")
    assert [(p.slug, len(p.commits)) for p in stack] == [("alpha", 1), ("beta", 1)]
    changed = _git(worktree, "diff", "--name-only", "v1.1.0", "HEAD").split()
    assert changed == ["a.txt", "c.txt"]


def test_continue_refuses_a_conflict_that_was_abandoned_without_a_commit(
    world: World,
) -> None:
    """An aborted cherry-pick must not pass for a re-patch and lose the patch."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    _git(_worktree(mod, world), "cherry-pick", "--abort")

    with pytest.raises(mod.UpdateError, match="beta"):
        mod.resume(world.clone)

    assert mod.load_state(world.clone)["queue"][0]["done"] == 0


def test_a_folded_patch_keeps_the_message_it_was_repatched_under(
    world: World,
) -> None:
    """Folding uses the first commit as it now stands, so an amended reason survives."""
    mod = _load()
    _git(world.clone, "switch", "--quiet", "patched/v1.0.0")
    _commit(world.clone, _patch("patch a again", "beta"), e__txt="e\n")
    _git(world.clone, "push", "--quiet", "origin", "patched/v1.0.0")
    _git(world.clone, "switch", "--quiet", "--detach")
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    worktree = _worktree(mod, world)
    (worktree / "a.txt").write_text("one\nTWO upstream patched\nthree\n")
    _git(worktree, "add", "a.txt")
    amended = _patch("patch a for 1.1", "beta").replace("we need beta", "new reason")
    _git(worktree, "-c", "core.editor=true", "cherry-pick", "--continue")
    _git(worktree, "commit", "--quiet", "--amend", "-m", amended)

    mod.resume(world.clone)

    beta = mod.read_stack(worktree, "v1.1.0", "HEAD")[1]
    assert (beta.slug, beta.why, len(beta.commits)) == ("beta", "new reason", 1)
    assert (worktree / "e.txt").read_text() == "e\n"


def test_drop_removes_the_conflicting_patch_with_its_reason(world: World) -> None:
    """A patch upstream now covers leaves the stack and its reason is kept."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)

    mod.drop(world.clone, "beta", "upstream #1 covers it")

    state = mod.load_state(world.clone)
    assert state["kept"] == ["alpha"]
    assert state["dropped"] == [
        {"slug": "beta", "reason": "upstream #1 covers it"},
        {"slug": "gamma", "reason": mod.ABSORBED},
    ]
    worktree = _worktree(mod, world)
    assert (worktree / "a.txt").read_text() == "one\nTWO upstream\nthree\n"
    assert [p.slug for p in mod.read_stack(worktree, "v1.1.0", "HEAD")] == ["alpha"]


def test_finish_gates_then_pushes_the_tag_the_base_and_the_stack(world: World) -> None:
    """The fork receives the tag, `patched/<tag>` at the tag, and the sync branch a
    pull request compares against it."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    tip = _git(_worktree(mod, world), "rev-parse", "HEAD")
    calls: list[tuple[str, object]] = []

    mod.finish(
        world.clone,
        push=True,
        gate=lambda worktree, base: calls.append(("gate", base)),
        open_pr=lambda **pr: calls.append(("pr", pr)),
    )

    assert _git(world.origin, "rev-parse", "refs/tags/v1.1.0^{commit}") == world.v110
    assert _git(world.origin, "rev-parse", "refs/heads/patched/v1.1.0") == world.v110
    assert _git(world.origin, "rev-parse", "refs/heads/sync/v1.1.0") == tip
    assert calls[0] == ("gate", world.v110)
    name, pr = calls[1]
    assert name == "pr"
    assert (pr["base"], pr["head"]) == ("patched/v1.1.0", "sync/v1.1.0")
    assert "upstream #1 covers it" in pr["body"]
    assert "we need alpha" in pr["body"]
    assert mod.load_state(world.clone) is None


def test_a_rehearsal_pushes_nothing_and_abort_removes_what_it_made(
    world: World,
) -> None:
    """`--no-push` leaves the fork untouched and the run abortable."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "rehearsal")
    worktree = _worktree(mod, world)

    mod.finish(world.clone, push=False, gate=lambda worktree, base: None, open_pr=None)

    heads = _git(world.origin, "for-each-ref", "--format=%(refname)").split()
    assert heads == ["refs/heads/patched/v1.0.0", "refs/tags/v1.0.0"]
    assert mod.load_state(world.clone)["phase"] == "unpushed"

    mod.abort(world.clone)

    assert mod.load_state(world.clone) is None
    assert not worktree.exists()
    assert _git(world.clone, "branch", "--list", "sync/*", "patched/v1.1.0") == ""


def test_a_first_run_has_no_stack_to_replay_and_still_requires_trailers(
    tmp_path: Path,
) -> None:
    """With no patched branch yet, the stack is built by hand and checked the same."""
    mod = _load()
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "base", a__txt="one\n")
    _git(upstream, "tag", "v1.0.0")
    origin = _init(tmp_path / "origin.git", bare=True)
    clone = _init(tmp_path / "harbor-patches")
    _git(clone, "remote", "add", "origin", str(origin))

    state = mod.begin(clone, fork_url=str(origin), upstream_url=str(upstream))
    mod.advance(clone)
    assert state["queue"] == []
    worktree = Path(state["worktree"])
    _commit(worktree, "hand-built patch", c__txt="c\n")

    with pytest.raises(mod.UpdateError, match="hand-built patch"):
        mod.finish(clone, push=False, gate=lambda worktree, base: None, open_pr=None)

    _git(worktree, "commit", "--quiet", "--amend", "-m", _patch("add c", "alpha"))
    mod.finish(clone, push=False, gate=lambda worktree, base: None, open_pr=None)
    assert mod.load_state(clone)["kept"] == ["alpha"]


def test_breaking_changes_are_read_from_the_changelog_between_two_bases(
    world: World,
) -> None:
    """Each added breaking entry is returned under the heading it was added to."""
    mod = _load()
    mod.ensure_upstream(world.clone, str(world.upstream))

    found = mod.breaking_changes(world.clone, "v1.0.0", "v1.1.0")

    assert len(found) == 2
    assert found[0].startswith("Unreleased: - **Breaking (separate verifiers):**")
    assert found[1].startswith(
        "Unreleased — RewardKit pass-style aggregations require full marks: "
        "**Breaking.**"
    )


#: The three pin lines, as `ge-core` and `ge-criteria` declare them.
_URL = "https://github.com/davidbzyk/harbor-patches"
_OLD = "056edc7f837e420b7525a5f09a84868f486b5fb2"
_NEW = "1" * 40
_CORE = (
    "dependencies = [\n"
    f'    "harbor[dspy] @ git+{_URL}@{_OLD}",\n'
    f'    "harbor-rewardkit @ git+{_URL}@{_OLD}#subdirectory=packages/rewardkit",\n'
    '    "pydantic==2.11.7",\n'
    "]\n"
)
_CRITERIA = (
    "dependencies = [\n"
    f'    "harbor-rewardkit @ git+{_URL}@{_OLD}#subdirectory=packages/rewardkit",\n'
    "]\n"
)


def _ge_root(tmp_path: Path, *, criteria: str = _CRITERIA) -> Path:
    """A GE checkout reduced to the two files that declare the pin."""
    for package, text in (("ge-core", _CORE), ("ge-criteria", criteria)):
        target = tmp_path / "packages" / package
        target.mkdir(parents=True)
        (target / "pyproject.toml").write_text(text)
    return tmp_path


def test_the_pin_moves_on_all_three_lines_and_nowhere_else(tmp_path: Path) -> None:
    """Both distributions keep naming one commit after a move."""
    mod = _load()
    root = _ge_root(tmp_path)

    mod.rewrite_pin(root, url=_URL, old=_OLD, new=_NEW)

    core = (root / "packages/ge-core/pyproject.toml").read_text()
    criteria = (root / "packages/ge-criteria/pyproject.toml").read_text()
    assert core == _CORE.replace(_OLD, _NEW)
    assert criteria == _CRITERIA.replace(_OLD, _NEW)


def test_a_manifest_on_a_third_commit_stops_the_move_before_any_file_changes(
    tmp_path: Path,
) -> None:
    """A half-moved pin is what `harbor_pin()` refuses, so none is written."""
    mod = _load()
    root = _ge_root(tmp_path, criteria=_CRITERIA.replace(_OLD, "2" * 40))

    with pytest.raises(mod.UpdateError, match="ge-criteria"):
        mod.rewrite_pin(root, url=_URL, old=_OLD, new=_NEW)

    assert (root / "packages/ge-core/pyproject.toml").read_text() == _CORE


def _merged_release(mod, world: World) -> None:
    """Run the fixture update to the end and merge its stack as the fork would."""
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    mod.finish(world.clone, push=True, gate=lambda worktree, base: None, open_pr=None)
    _git(world.clone, "push", "--quiet", "origin", "sync/v1.1.0:patched/v1.1.0")


def _datasets_checkout(world: World, tmp_path: Path) -> Path:
    """An editable checkout that names the fork `priv`, sitting on the old release."""
    checkout = _init(tmp_path / "datasets")
    _git(checkout, "remote", "add", "priv", str(world.origin))
    _git(checkout, "fetch", "--quiet", "priv")
    _git(checkout, "switch", "--quiet", "-c", "patched/v1.0.0", "priv/patched/v1.0.0")
    return checkout


def test_checkout_moves_an_editable_checkout_to_the_newest_patched_branch(
    world: World, tmp_path: Path
) -> None:
    """The fork is found by URL, whatever the checkout calls its remote."""
    mod = _load()
    checkout = _datasets_checkout(world, tmp_path)
    _merged_release(mod, world)
    synced: list[Path] = []

    branch = mod.checkout(
        checkout,
        fork_url=str(world.origin),
        upstream_url=str(world.upstream),
        sync=synced.append,
    )

    assert branch == "patched/v1.1.0"
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "patched/v1.1.0"
    assert (checkout / "b.txt").read_text() == "b\nabsorbed\n"
    assert synced == [checkout]


def test_checkout_orders_two_at_branches_by_their_untagged_upstream_bases(
    world: World, tmp_path: Path
) -> None:
    """A checkout with no `upstream` remote picks the `--at` branch whose name gives
    the newer upstream commit."""
    mod = _load()
    older = _commit(world.upstream, "upstream after the release", e__txt="e\n")
    newer = _commit(world.upstream, "upstream later still", e__txt="e\nmore\n")
    refspecs = []
    for name, base in ((f"at-{newer}", newer), (f"at-{older}", older)):
        message = _patch(f"patch on {name}", "alpha")
        tip = _git(
            world.upstream, "commit-tree", f"{base}^{{tree}}", "-p", base, "-m", message
        )
        refspecs.append(f"{tip}:refs/heads/patched/{name}")
    _git(world.upstream, "push", "--quiet", str(world.origin), *refspecs)
    checkout = _datasets_checkout(world, tmp_path)

    branch = mod.checkout(
        checkout,
        fork_url=str(world.origin),
        upstream_url=str(world.upstream),
        sync=lambda path: None,
    )

    assert branch == f"patched/at-{newer}"


def test_checkout_refuses_a_checkout_whose_upstream_remote_is_the_fork(
    world: World, tmp_path: Path
) -> None:
    """`upstream` is reserved for Harbor's repository, so a checkout that gives the
    fork that name is refused before its branch moves."""
    mod = _load()
    checkout = _datasets_checkout(world, tmp_path)
    _git(checkout, "remote", "rename", "priv", "upstream")

    with pytest.raises(mod.UpdateError, match="`upstream` remote is not"):
        mod.checkout(
            checkout,
            fork_url=str(world.origin),
            upstream_url=str(world.upstream),
            sync=lambda path: None,
        )

    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "patched/v1.0.0"


def test_checkout_refuses_a_checkout_with_uncommitted_tracked_changes(
    world: World, tmp_path: Path
) -> None:
    """Someone's work in progress is reported, never switched away from."""
    mod = _load()
    checkout = _datasets_checkout(world, tmp_path)
    _merged_release(mod, world)
    (checkout / "a.txt").write_text("in progress\n")
    (checkout / "NOTES.md").write_text("untracked notes\n")

    with pytest.raises(mod.UpdateError, match=r"a\.txt"):
        mod.checkout(
            checkout,
            fork_url=str(world.origin),
            upstream_url=str(world.upstream),
            sync=lambda path: None,
        )

    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "patched/v1.0.0"


def test_state_survives_between_invocations_in_the_git_directory(world: World) -> None:
    """`--continue` runs in a new process, so the run is recorded on disk."""
    mod = _load()
    _begin(mod, world)

    recorded = json.loads((world.clone / ".git" / "ge-harbor-update.json").read_text())

    assert recorded["name"] == "v1.1.0"
    assert [item["slug"] for item in recorded["queue"]] == ["alpha", "beta", "gamma"]


def test_a_release_whose_stack_is_still_in_its_pull_request_is_not_current(
    world: World, tmp_path: Path
) -> None:
    """Until `sync/<tag>` merges, `patched/<tag>` is bare upstream: nothing may
    replay from it, pin it, switch to it or call the fork up to date."""
    mod = _load()
    checkout = _datasets_checkout(world, tmp_path)
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    mod.finish(world.clone, push=True, gate=lambda worktree, base: None, open_pr=None)
    _commit(world.upstream, "upstream moves again", f__txt="f\n")
    _git(world.upstream, "tag", "v1.2.0")

    with pytest.raises(mod.UpdateError, match="sync/v1.1.0"):
        _begin(mod, world)
    with pytest.raises(mod.UpdateError, match="sync/v1.1.0"):
        mod.checkout(
            checkout,
            fork_url=str(world.origin),
            upstream_url=str(world.upstream),
            sync=lambda path: None,
        )
    report = mod.status(
        world.clone,
        fork_url=str(world.origin),
        upstream_url=str(world.upstream),
        pin_commit=world.v110,
    )

    assert mod.load_state(world.clone) is None
    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "patched/v1.0.0"
    assert report["up_to_date"] is False
    assert report["pin_current"] is False
    assert "sync/v1.1.0" in report["waiting_on"]


def test_a_fold_that_fails_midway_is_finished_on_the_next_run_not_dropped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed commit leaves the patch staged at its start; it must not then be
    recorded as absorbed by upstream."""
    mod = _load()
    _begin(mod, world)
    real = mod._out
    failed: list[str] = []

    def fail_first_commit(repo: Path, *args: str) -> str:
        """Refuse the first `git commit`, as a missing signing agent would."""
        if args[0] == "commit" and not failed:
            failed.append(args[0])
            raise mod.UpdateError("git commit failed: gpg failed to sign the data")
        return real(repo, *args)

    monkeypatch.setattr(mod, "_out", fail_first_commit)
    with pytest.raises(mod.UpdateError, match="gpg failed"):
        mod.advance(world.clone)

    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)

    state = mod.load_state(world.clone)
    assert state["kept"] == ["alpha"]
    assert state["dropped"] == []
    worktree = _worktree(mod, world)
    assert _git(worktree, "log", "--format=%s", "v1.1.0..HEAD") == "add c"
    assert (worktree / "c.txt").read_text() == "c\nmore\n"


def test_a_lock_that_fails_puts_the_pin_lines_back(tmp_path: Path) -> None:
    """A moved pin with a stale lock would read as done on the next run."""
    mod = _load()
    root = _ge_root(tmp_path)

    def failing_lock(path: Path) -> None:
        """Stand in for a `uv lock` that cannot resolve."""
        raise RuntimeError("resolver could not reach the index")

    with pytest.raises(RuntimeError, match="resolver"):
        mod.move_pin(root, url=_URL, old=_OLD, new=_NEW, lock=failing_lock)

    assert (root / "packages/ge-core/pyproject.toml").read_text() == _CORE
    assert (root / "packages/ge-criteria/pyproject.toml").read_text() == _CRITERIA


def test_a_worktree_that_cannot_be_created_leaves_no_branch_behind(
    world: World,
) -> None:
    """A failed start must be retryable without deleting anything by hand."""
    mod = _load()
    blocked = world.clone.parent / "harbor-patches-worktrees" / "sync-v1.1.0"
    blocked.mkdir(parents=True)
    (blocked / "leftover.txt").write_text("from an earlier run\n")

    with pytest.raises(mod.UpdateError):
        _begin(mod, world)

    assert mod.load_state(world.clone) is None
    assert _git(world.clone, "branch", "--list", "patched/v1.1.0", "sync/v1.1.0") == ""
    (blocked / "leftover.txt").unlink()
    blocked.rmdir()
    assert _begin(mod, world)["name"] == "v1.1.0"


def test_a_first_run_records_a_drop_that_was_never_queued(tmp_path: Path) -> None:
    """The first stack is built by hand, so its drops have no queue entry."""
    mod = _load()
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "base", a__txt="one\n")
    _git(upstream, "tag", "v1.0.0")
    origin = _init(tmp_path / "origin.git", bare=True)
    clone = _init(tmp_path / "harbor-patches")
    _git(clone, "remote", "add", "origin", str(origin))
    mod.begin(clone, fork_url=str(origin), upstream_url=str(upstream))

    mod.drop(clone, "docker-gpu", "upstream #3504 covers it")

    assert mod.load_state(clone)["dropped"] == [
        {"slug": "docker-gpu", "reason": "upstream #3504 covers it"}
    ]


def test_an_upstream_commit_target_names_the_branch_by_sha_and_pushes_no_tag(
    world: World,
) -> None:
    """`--at` reaches a commit that has no release tag."""
    mod = _load()
    state = _begin(mod, world, at=world.v110[:12])
    assert (state["name"], state["tag"]) == (f"at-{world.v110}", None)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")

    mod.finish(world.clone, push=True, gate=lambda worktree, base: None, open_pr=None)

    refs = _git(world.origin, "for-each-ref", "--format=%(refname)").split()
    assert f"refs/heads/patched/at-{world.v110}" in refs
    assert "refs/tags/v1.1.0" not in refs


@pytest.fixture
def cli(world: World, monkeypatch: pytest.MonkeyPatch):
    """`main` wired to the fixture fork and upstream, with no real gate or `gh`."""
    mod = _load()
    pin = mod.harbor_fork_pin().__class__(
        kind="git", version=None, url=str(world.origin), commit="0" * 40
    )
    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: pin)
    monkeypatch.setattr(mod, "UPSTREAM_URL", str(world.upstream))
    monkeypatch.setattr(mod, "run_gate", lambda worktree, base: None)
    monkeypatch.setattr(mod, "open_pull_request", lambda fork_url: None)
    return mod


def test_the_command_line_exits_2_on_a_conflict_and_says_what_to_repatch(
    cli, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 2 is how a caller tells a conflict from a refusal."""
    assert cli.main(["update", "--fork", str(world.clone)]) == 2
    assert "patch `beta` conflicts on v1.1.0" in capsys.readouterr().err


def test_the_command_line_refuses_a_drop_without_a_reason(
    cli, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """A dropped patch with no recorded reason cannot be explained later."""
    assert cli.main(["update", "--fork", str(world.clone)]) == 2
    assert cli.main(["update", "--fork", str(world.clone), "--drop", "beta"]) == 1
    assert "--drop needs --reason" in capsys.readouterr().err
    assert cli.load_state(world.clone)["queue"][0]["slug"] == "beta"


def test_the_command_line_drops_and_rehearses_to_the_end(cli, world: World) -> None:
    """`--drop` with `--no-push` finishes the run locally and pushes nothing."""
    fork = ["--fork", str(world.clone)]
    assert cli.main(["update", *fork]) == 2
    drop = ["update", *fork, "--drop", "beta", "--reason", "x", "--no-push"]
    assert cli.main(drop) == 0
    assert cli.load_state(world.clone)["phase"] == "unpushed"
    assert cli.main(["update", *fork, "--abort"]) == 0
    assert cli.load_state(world.clone) is None


def test_status_on_the_command_line_exits_3_while_behind(
    cli, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """Exit 3 lets a scheduled check start an update without parsing output."""
    assert cli.main(["status", "--fork", str(world.clone)]) == 3
    assert json.loads(capsys.readouterr().out)["upstream_tag"] == "v1.1.0"


def test_a_drop_on_a_first_run_records_it_and_does_not_finish_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first stack is still being built by hand when its drops are recorded,
    so recording one must not gate, push or open the pull request."""
    mod = _load()
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "base", a__txt="one\n")
    _git(upstream, "tag", "v1.0.0")
    origin = _init(tmp_path / "origin.git", bare=True)
    clone = _init(tmp_path / "harbor-patches")
    _git(clone, "remote", "add", "origin", str(origin))
    pin = mod.harbor_fork_pin().__class__(
        kind="git", version=None, url=str(origin), commit="0" * 40
    )
    finished: list[str] = []
    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: pin)
    monkeypatch.setattr(mod, "UPSTREAM_URL", str(upstream))
    monkeypatch.setattr(mod, "run_gate", lambda worktree, base: finished.append("gate"))
    monkeypatch.setattr(mod, "open_pull_request", lambda fork_url: None)
    fork = ["--fork", str(clone)]
    assert mod.main(["update", *fork]) == 0

    drop = ["update", *fork, "--drop", "docker-gpu", "--reason", "upstream has it"]
    assert mod.main(drop) == 0

    assert finished == []
    assert mod.load_state(clone)["phase"] == "replay"
    assert _git(origin, "for-each-ref", "--format=%(refname)") == ""


def _layered_fork(tmp_path: Path, **fix: str) -> tuple[Path, Path, Path]:
    """A fork whose `alpha` patch has a later fix that edits the file `beta` adds;
    `fix` adds files to that later commit."""
    upstream = _init(tmp_path / "upstream")
    _commit(upstream, "base", a__txt="a\n")
    _git(upstream, "tag", "v1.0.0")
    _commit(upstream, "upstream moves", a__txt="a\nmore\n")
    _git(upstream, "tag", "v1.1.0")
    origin = _init(tmp_path / "origin.git", bare=True)
    clone = _init(tmp_path / "harbor-patches")
    _git(clone, "remote", "add", "origin", str(origin))
    _git(clone, "fetch", "--quiet", str(upstream), "tag", "v1.0.0")
    _git(clone, "switch", "--quiet", "-c", "patched/v1.0.0", "v1.0.0")
    _commit(clone, _patch("add c", "alpha"), c__txt="c\n")
    _commit(clone, _patch("add d", "beta"), d__txt="d\n")
    _commit(clone, _patch("alpha uses d", "alpha"), d__txt="d\nfor alpha\n", **fix)
    _commit(clone, _patch("more c", "alpha"), c__txt="c\nmore\n")
    _git(clone, "push", "--quiet", "origin", "patched/v1.0.0", "v1.0.0")
    _git(clone, "switch", "--quiet", "--detach")
    return upstream, origin, clone


def test_a_later_fix_that_builds_on_another_patch_replays_after_it(
    tmp_path: Path,
) -> None:
    """Folding it under its slug's first commit would replay it before the patch it
    edits, and conflict on a stack that applies cleanly in commit order."""
    mod = _load()
    upstream, origin, clone = _layered_fork(tmp_path)

    state = mod.begin(clone, fork_url=str(origin), upstream_url=str(upstream))
    assert [item["slug"] for item in state["queue"]] == ["alpha", "beta", "alpha"]
    state = mod.advance(clone)

    assert state["queue"] == []
    assert state["kept"] == ["alpha", "beta"]
    worktree = Path(state["worktree"])
    subjects = _git(worktree, "log", "--reverse", "--format=%s", "v1.1.0..HEAD")
    assert subjects.splitlines() == ["add c", "add d", "alpha uses d"]
    assert (worktree / "d.txt").read_text() == "d\nfor alpha\n"
    assert (worktree / "c.txt").read_text() == "c\nmore\n"


def test_dropping_a_slug_drops_every_queued_part_of_it(tmp_path: Path) -> None:
    """A slug split around another patch is still one patch to drop."""
    mod = _load()
    upstream, origin, clone = _layered_fork(tmp_path)
    mod.begin(clone, fork_url=str(origin), upstream_url=str(upstream))

    state = mod.drop(clone, "alpha", "upstream #2 covers it")

    assert state["queue"] == []
    assert state["kept"] == ["beta"]
    assert state["dropped"] == [{"slug": "alpha", "reason": "upstream #2 covers it"}]
    worktree = Path(state["worktree"])
    assert _git(worktree, "log", "--format=%s", "v1.1.0..HEAD") == "add d"


def test_a_failed_gate_is_a_refusal_not_a_traceback(
    cli,
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A red fork suite is the ordinary failure; the run stays resumable."""
    fork = ["--fork", str(world.clone)]
    assert cli.main(["update", *fork]) == 2

    def red_gate(worktree: Path, base: str) -> None:
        """Stand in for a fork unit suite that fails."""
        raise subprocess.CalledProcessError(1, ["uv", "run", "pytest", "tests/unit"])

    monkeypatch.setattr(cli, "run_gate", red_gate)
    capsys.readouterr()

    assert cli.main(["update", *fork, "--drop", "beta", "--reason", "x"]) == 1

    assert "refused: uv run pytest tests/unit exited 1" in capsys.readouterr().err
    assert cli.load_state(world.clone)["queue"] == []
    assert _git(world.origin, "branch", "--list", "patched/v1.1.0") == ""


def test_the_pin_command_moves_every_pin_line_to_the_newest_patched_commit(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`pin` with no argument picks the newest `patched/*` tip and relocks once."""
    mod = _load()
    url = str(world.origin)
    old = _git(world.clone, "rev-parse", "patched/v1.0.0~1")
    new = _git(world.clone, "rev-parse", "patched/v1.0.0")
    root = _ge_root(tmp_path / "ge")
    manifests = [
        root / "packages/ge-core/pyproject.toml",
        root / "packages/ge-criteria/pyproject.toml",
    ]
    for path in manifests:
        path.write_text(path.read_text().replace(_URL, url).replace(_OLD, old))
    pin = mod.harbor_fork_pin().__class__(kind="git", version=None, url=url, commit=old)
    locked: list[Path] = []
    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: pin)
    monkeypatch.setattr(mod, "REPO_ROOT", root)
    monkeypatch.setattr(mod, "UPSTREAM_URL", str(world.upstream))
    monkeypatch.setattr(mod, "_uv_lock", locked.append)

    assert mod.main(["pin", "--fork", str(world.clone)]) == 0

    assert locked == [root]
    for path in manifests:
        assert new in path.read_text() and old not in path.read_text()
    out = capsys.readouterr().out
    assert "moved the pin in packages/ge-core/pyproject.toml" in out
    assert "Breaking entries added:\n- (none)" in out


def test_the_pin_refuses_a_commit_with_no_trailers_and_no_registry_row(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A squash merge that dropped its trailers stops the pin before any line moves."""
    mod = _load()
    url = str(world.origin)
    old = _git(world.clone, "rev-parse", "patched/v1.0.0")
    _squash_merge(world, "squash-merged fix (#9)", d__txt="d\n")
    _registry(mod, tmp_path)
    root = _ge_root(tmp_path / "ge")
    manifest = root / "packages/ge-core/pyproject.toml"
    manifest.write_text(manifest.read_text().replace(_URL, url).replace(_OLD, old))
    pin = mod.harbor_fork_pin().__class__(kind="git", version=None, url=url, commit=old)
    locked: list[Path] = []
    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: pin)
    monkeypatch.setattr(mod, "REPO_ROOT", root)
    monkeypatch.setattr(mod, "UPSTREAM_URL", str(world.upstream))
    monkeypatch.setattr(mod, "_uv_lock", locked.append)

    assert mod.main(["pin", "--fork", str(world.clone)]) == 1

    assert "squash-merged fix (#9)" in capsys.readouterr().err
    assert locked == []
    assert old in manifest.read_text()


def _pinned_at(
    mod, world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old: str
) -> tuple[Path, list[Path]]:
    """Point `pin` at a GE root that pins the fixture fork at `old`; returns that
    root's ge-core manifest and the list each relock is recorded in."""
    url = str(world.origin)
    root = _ge_root(tmp_path / "ge")
    manifest = root / "packages/ge-core/pyproject.toml"
    manifest.write_text(manifest.read_text().replace(_URL, url).replace(_OLD, old))
    pin = mod.harbor_fork_pin().__class__(kind="git", version=None, url=url, commit=old)
    locked: list[Path] = []
    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: pin)
    monkeypatch.setattr(mod, "REPO_ROOT", root)
    monkeypatch.setattr(mod, "UPSTREAM_URL", str(world.upstream))
    monkeypatch.setattr(mod, "_uv_lock", locked.append)
    return manifest, locked


def test_the_pin_takes_a_commit_under_a_patched_tip(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit below its branch's tip, as GE's pin often is, pins against the base
    that branch's name gives."""
    mod = _load()
    old = _git(world.clone, "rev-parse", "patched/v1.0.0~3")
    new = _git(world.clone, "rev-parse", "patched/v1.0.0~1")
    manifest, locked = _pinned_at(mod, world, tmp_path, monkeypatch, old)

    assert mod.main(["pin", "--fork", str(world.clone), new]) == 0

    assert locked == [manifest.parents[2]]
    assert new in manifest.read_text() and old not in manifest.read_text()


def test_the_pin_refuses_a_commit_on_no_patched_branch(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A described commit that no `patched/*` branch holds has no declared base, so
    it is refused before any pin line moves."""
    mod = _load()
    old = _git(world.clone, "rev-parse", "patched/v1.0.0")
    _git(world.clone, "switch", "--quiet", "-c", "wip", "patched/v1.0.0")
    stray = _commit(world.clone, _patch("not merged yet", "delta"), d__txt="d\n")
    manifest, locked = _pinned_at(mod, world, tmp_path, monkeypatch, old)

    assert mod.main(["pin", "--fork", str(world.clone), stray]) == 1

    assert f"{stray} is on no patched/ branch" in capsys.readouterr().err
    assert locked == []
    assert old in manifest.read_text()


def test_the_pin_names_the_branches_that_give_a_commit_two_bases(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A commit two `patched/*` branches hold above different bases is refused, and
    the refusal names both branches so the right one can be pinned from."""
    mod = _load()
    old = _git(world.clone, "rev-parse", "patched/v1.0.0")
    shared = _git(
        world.upstream,
        "commit-tree",
        f"{world.v110}^{{tree}}",
        "-p",
        world.v110,
        "-m",
        _patch("patch on the release", "alpha"),
    )
    stacked = _git(
        world.upstream,
        "commit-tree",
        f"{shared}^{{tree}}",
        "-p",
        shared,
        "-m",
        _patch("patch on that patch", "beta"),
    )
    at_old = f"patched/at-{world.v100}"
    refspecs = [f"{shared}:refs/heads/patched/v1.1.0", f"{stacked}:refs/heads/{at_old}"]
    _git(world.upstream, "push", "--quiet", str(world.origin), *refspecs)
    manifest, locked = _pinned_at(mod, world, tmp_path, monkeypatch, old)

    assert mod.main(["pin", "--fork", str(world.clone), shared]) == 1

    err = capsys.readouterr().err
    assert at_old in err and "patched/v1.1.0" in err
    assert locked == []
    assert old in manifest.read_text()


def test_a_rehearsal_stays_a_rehearsal_across_a_conflict(cli, world: World) -> None:
    """`--no-push` is given once; a later `--drop` or `--continue` must not push."""
    fork = ["--fork", str(world.clone)]
    assert cli.main(["update", *fork, "--no-push"]) == 2

    assert cli.main(["update", *fork, "--drop", "beta", "--reason", "x"]) == 0

    assert cli.load_state(world.clone)["phase"] == "unpushed"
    assert _git(world.origin, "branch", "--list", "patched/v1.1.0", "sync/v1.1.0") == ""


def test_a_green_gate_runs_every_step_and_builds_the_wheels(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync is `--locked`: a plain `uv sync` would relock in place and test a
    tree nobody pushes."""
    mod = _load()
    _git(world.clone, "switch", "--quiet", "-c", "work", "patched/v1.0.0")
    _commit(world.clone, _patch("add code", "delta"), tool__py="x = 1\n")
    real = subprocess.run
    ran: list[list[str]] = []
    built: list[tuple[Path, Path]] = []

    def record(command, *args, **kwargs):
        """Record `uv` commands without running them; everything else is real."""
        if command[0] != "uv":
            return real(command, *args, **kwargs)
        ran.append(list(command))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(
        mod,
        "build_harbor_wheels",
        lambda checkout, out: built.append((checkout, out)) or [],
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    mod.run_gate(world.clone, "v1.0.0")

    assert ran == [
        ["uv", "sync", "--locked", "--all-extras", "--dev"],
        ["uv", "run", "pytest", "tests/unit", "packages/rewardkit/tests", "-q"],
        ["uv", "run", "ruff", "check", "tool.py"],
        ["uv", "run", "ruff", "format", "--check", "tool.py"],
    ]
    wheels = tmp_path / ".cache" / "ge-harbor-update" / world.clone.name / "wheels"
    assert built == [(world.clone, wheels)]
    assert wheels.is_dir()


def test_a_rejected_ref_publishes_nothing(world: World) -> None:
    """A half-pushed release has branches on the fork and no pull request."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    _git(world.origin, "tag", "v1.1.0", "v1.0.0")

    with pytest.raises(mod.UpdateError):
        mod.finish(
            world.clone, push=True, gate=lambda worktree, base: None, open_pr=None
        )

    assert _git(world.origin, "branch", "--list", "patched/v1.1.0", "sync/v1.1.0") == ""
    assert mod.load_state(world.clone) is not None


def test_a_start_that_fails_leaves_an_existing_sync_branch_alone(world: World) -> None:
    """Only a branch this run created may be cleaned up."""
    mod = _load()
    stack = _git(world.clone, "rev-parse", "patched/v1.0.0")
    _git(world.clone, "branch", "sync/v1.1.0", stack)

    with pytest.raises(mod.UpdateError, match="sync/v1.1.0"):
        _begin(mod, world)

    assert _git(world.clone, "rev-parse", "sync/v1.1.0") == stack
    assert mod.load_state(world.clone) is None


def test_a_fork_based_past_the_newest_release_is_up_to_date(world: World) -> None:
    """An `--at` branch is named by sha, so its name never equals the release tag."""
    mod = _load()
    name = f"at-{world.v110}"
    _begin(mod, world, at=world.v110[:12])
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    mod.finish(world.clone, push=True, gate=lambda worktree, base: None, open_pr=None)
    merged = _git(world.origin, "rev-parse", f"sync/{name}")
    _git(world.origin, "update-ref", f"refs/heads/patched/{name}", merged)

    report = mod.status(
        world.clone,
        fork_url=str(world.origin),
        upstream_url=str(world.upstream),
        pin_commit=merged,
    )

    assert (report["patched"], report["upstream_tag"]) == (name, "v1.1.0")
    assert report["up_to_date"] is True
    assert report["pin_current"] is True


def test_a_target_that_is_not_an_upstream_commit_is_refused(world: World) -> None:
    """`--at HEAD` on a patched checkout would base the new branch on our commits."""
    mod = _load()
    ours = _git(world.clone, "rev-parse", "patched/v1.0.0")
    _git(world.clone, "tag", "v9.9.9", ours)

    with pytest.raises(mod.UpdateError, match="upstream"):
        _begin(mod, world, at=ours)
    with pytest.raises(mod.UpdateError, match="upstream"):
        _begin(mod, world, tag="v9.9.9")

    assert mod.load_state(world.clone) is None
    assert _git(world.clone, "branch", "--list", "patched/at-*", "sync/*") == ""


def test_a_stack_with_no_patches_left_opens_no_pull_request(world: World) -> None:
    """GitHub refuses a pull request with no commits; the run must still finish."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.drop(world.clone, "alpha", "upstream #2 covers it")
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    opened: list[dict] = []

    mod.finish(
        world.clone,
        push=True,
        gate=lambda worktree, base: None,
        open_pr=lambda **request: opened.append(request),
    )

    assert opened == []
    assert mod.load_state(world.clone) is None
    assert _git(world.origin, "rev-parse", "patched/v1.1.0") == world.v110


def test_dropping_the_later_part_of_a_split_patch_says_the_earlier_part_stays(
    tmp_path: Path,
) -> None:
    """Its first commit is already in the stack under `beta`; the record and the
    pull request body must not claim the whole patch was left out."""
    mod = _load()
    upstream, origin, clone = _layered_fork(tmp_path, a__txt="a\nours\n")
    mod.begin(clone, fork_url=str(origin), upstream_url=str(upstream))
    with pytest.raises(mod.Conflict):
        mod.advance(clone)

    state = mod.drop(clone, "alpha", "upstream #2 covers the fix")

    assert state["queue"] == []
    assert state["kept"] == ["alpha", "beta"]
    assert state["dropped"] == [
        {
            "slug": "alpha",
            "reason": "upstream #2 covers the fix",
            "only": ["alpha uses d", "more c"],
        }
    ]
    worktree = Path(state["worktree"])
    subjects = _git(worktree, "log", "--reverse", "--format=%s", "v1.1.0..HEAD")
    assert subjects.splitlines() == ["add c", "add d"]
    body = mod.report(state, mod.read_stack(worktree, "v1.1.0", "HEAD"))
    assert "| `alpha` | kept |" in body
    assert (
        "- `alpha`, only `alpha uses d`, `more c` (its earlier commits stay): "
        "upstream #2 covers the fix" in body
    )


def test_the_gate_runs_both_suites_ruff_on_our_files_and_the_wheel_build(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every push rests on this gate, so its steps and its failure are pinned."""
    mod = _load()
    _git(world.clone, "switch", "--quiet", "-c", "work", "patched/v1.0.0")
    _commit(world.clone, _patch("add code", "delta"), tool__py="x = 1\n")
    real = subprocess.run
    ran: list[list[str]] = []
    built: list[Path] = []

    def record(command, *args, **kwargs):
        """Record `uv` commands without running them; everything else is real."""
        if command[0] != "uv":
            return real(command, *args, **kwargs)
        ran.append(list(command))
        if "format" in command:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(
        mod, "build_harbor_wheels", lambda checkout, out: built.append(out) or []
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    with pytest.raises(subprocess.CalledProcessError):
        mod.run_gate(world.clone, "v1.0.0")

    assert ran == [
        ["uv", "sync", "--locked", "--all-extras", "--dev"],
        ["uv", "run", "pytest", "tests/unit", "packages/rewardkit/tests", "-q"],
        ["uv", "run", "ruff", "check", "tool.py"],
        ["uv", "run", "ruff", "format", "--check", "tool.py"],
    ]
    assert built == []


def test_a_pushed_run_cannot_be_aborted_out_from_under_its_refs(world: World) -> None:
    """After the push, only `--continue` can open the pull request; an abort would
    leave the fork's branches with no local run to finish them."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")

    def no_gh(**request: str) -> None:
        """Stand in for a `gh pr create` that is not signed in."""
        raise subprocess.CalledProcessError(1, ["gh", "pr", "create"])

    gate = lambda worktree, base: None  # noqa: E731
    with pytest.raises(subprocess.CalledProcessError):
        mod.finish(world.clone, push=True, gate=gate, open_pr=no_gh)

    assert mod.load_state(world.clone)["phase"] == "pushed"
    with pytest.raises(mod.UpdateError, match="--continue"):
        mod.abort(world.clone)
    # `--continue` passes through the replay step again; it must not forget the push.
    assert mod.resume(world.clone)["phase"] == "pushed"
    with pytest.raises(mod.UpdateError, match="--continue"):
        mod.abort(world.clone)
    assert _git(world.clone, "branch", "--list", "sync/v1.1.0") != ""
    opened: list[dict] = []
    mod.finish(world.clone, push=True, gate=gate, open_pr=lambda **r: opened.append(r))
    assert [request["head"] for request in opened] == ["sync/v1.1.0"]
    assert mod.load_state(world.clone) is None


def test_a_rehearsal_asked_for_midway_stays_a_rehearsal(cli, world: World) -> None:
    """`--no-push` on a later `--drop` must bind the rest of the run, not one call."""
    fork = ["--fork", str(world.clone)]
    assert cli.main(["update", *fork]) == 2
    drop = ["update", *fork, "--drop", "beta", "--reason", "x", "--no-push"]
    assert cli.main(drop) == 0

    assert cli.main(["update", *fork, "--continue"]) == 0

    assert cli.load_state(world.clone)["phase"] == "unpushed"
    assert _git(world.origin, "branch", "--list", "patched/v1.1.0", "sync/v1.1.0") == ""


def test_a_pin_that_is_not_a_fork_commit_is_a_refusal_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every subcommand reads the pin first, so its refusal must reach `refused:`."""
    mod = _load()

    def not_a_fork_pin():
        """Stand in for a pin on a released Harbor version."""
        raise mod.PinMismatch("harbor is pinned as harbor==0.24.0, not a fork commit")

    monkeypatch.setattr(mod, "harbor_fork_pin", not_a_fork_pin)

    assert mod.main(["status"]) == 1
    assert "refused: harbor is pinned as harbor==0.24.0" in capsys.readouterr().err


def test_a_rehearsal_asked_for_on_a_step_that_stops_is_still_recorded(
    cli, world: World
) -> None:
    """`--no-push` must be saved before the step runs, since the step can stop."""
    fork = ["--fork", str(world.clone)]
    assert cli.main(["update", *fork]) == 2

    # Nothing was re-patched, so this step stops again before it finishes.
    assert cli.main(["update", *fork, "--continue", "--no-push"]) != 0

    assert cli.load_state(world.clone)["push"] is False


def test_no_push_is_refused_once_the_refs_are_on_the_fork(cli, world: World) -> None:
    """A pushed run can only go on to its pull request."""
    fork = ["--fork", str(world.clone)]
    assert cli.main(["update", *fork]) == 2

    def no_gh(**request: str) -> None:
        """Stand in for a `gh pr create` that fails after the push."""
        raise subprocess.CalledProcessError(1, ["gh", "pr", "create"])

    cli.open_pull_request = lambda fork_url: no_gh
    assert cli.main(["update", *fork, "--drop", "beta", "--reason", "x"]) == 1
    assert cli.load_state(world.clone)["phase"] == "pushed"

    assert cli.main(["update", *fork, "--continue", "--no-push"]) == 1

    assert cli.load_state(world.clone)["phase"] == "pushed"


def test_checkout_refuses_a_branch_that_is_ahead_of_the_fork(
    world: World, tmp_path: Path
) -> None:
    """`merge --ff-only` succeeds on a branch already ahead; that is not the fork."""
    mod = _load()
    checkout = _datasets_checkout(world, tmp_path)
    _git(checkout, "switch", "--quiet", "patched/v1.0.0")
    _commit(checkout, "local only", z__txt="z\n")

    with pytest.raises(mod.UpdateError, match="ahead"):
        mod.checkout(
            checkout,
            fork_url=str(world.origin),
            upstream_url=str(world.upstream),
            sync=lambda path: None,
        )


def test_an_open_pull_request_for_the_stack_is_not_opened_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run interrupted after `gh pr create` must be able to finish."""
    mod = _load()
    ran: list[list[str]] = []

    def gh(command, *args, **kwargs):
        """Answer `gh pr list` with an existing pull request; record everything."""
        ran.append(list(command))
        listed = '[{"url": "https://github.com/o/r/pull/7", "state": "OPEN"}]'
        out = listed if "list" in command else ""
        return subprocess.CompletedProcess(command, 0, stdout=out)

    monkeypatch.setattr(subprocess, "run", gh)
    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")

    mod.open_pull_request("https://github.com/o/r")(
        base="patched/v1", head="sync/v1", title="t", body="b"
    )

    assert not any("create" in command for command in ran)


def test_an_untracked_file_in_the_stack_refuses_the_gate(world: World) -> None:
    """A file the gate would test but the push would leave out stops the run."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")
    (_worktree(mod, world) / "forgotten.py").write_text("x = 1\n")
    gated: list[str] = []

    with pytest.raises(mod.UpdateError, match="forgotten.py"):
        mod.finish(
            world.clone, push=True, gate=lambda w, b: gated.append(b), open_pr=None
        )
    assert gated == []


def test_a_pushed_run_whose_pull_request_merged_finishes_without_repushing(
    world: World,
) -> None:
    """`--continue` after the PR merged must not rewind the fork's patched branch."""
    mod = _load()
    _begin(mod, world)
    with pytest.raises(mod.Conflict):
        mod.advance(world.clone)
    mod.drop(world.clone, "beta", "upstream #1 covers it")

    def no_gh(**request: str) -> None:
        """Stand in for a `gh pr create` that is not signed in."""
        raise subprocess.CalledProcessError(1, ["gh", "pr", "create"])

    gate = lambda worktree, base: None  # noqa: E731
    with pytest.raises(subprocess.CalledProcessError):
        mod.finish(world.clone, push=True, gate=gate, open_pr=no_gh)
    # A rebase merge on GitHub moves patched/v1.1.0 past the base the run pushed.
    merger = world.clone.parent / "merger"
    _git(world.clone.parent, "clone", "--quiet", str(world.origin), str(merger))
    _git(merger, "switch", "--quiet", "patched/v1.1.0")
    _git(merger, "config", "user.email", "m@example.com")
    _git(merger, "config", "user.name", "merger")
    _commit(merger, "rebased alpha", c__txt="c\nmore\n")
    _git(merger, "push", "--quiet", "origin", "patched/v1.1.0")
    merged = _git(merger, "rev-parse", "HEAD")

    mod.finish(world.clone, push=True, gate=gate, open_pr=lambda **r: None)

    assert _git(world.origin, "rev-parse", "refs/heads/patched/v1.1.0") == merged
    assert mod.load_state(world.clone) is None


def test_the_pull_request_lookup_counts_a_merged_one(monkeypatch) -> None:
    """A PR that already merged is found, so a second one is never opened."""
    mod = _load()
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        """Answer `gh pr list` with a merged PR only when it searches every state."""
        commands.append(command)
        merged = '[{"url": "https://x/pull/1", "state": "MERGED"}]'
        found = merged if "all" in command else "[]"
        return subprocess.CompletedProcess(command, 0, stdout=found, stderr="")

    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    create = mod.open_pull_request("https://github.com/o/harbor-patches.git")
    create(base="patched/v1", head="sync/v1", title="t", body="b")

    assert [c[:3] for c in commands] == [["gh", "pr", "list"]]


def test_a_missing_gh_is_refused_before_anything_is_pushed(monkeypatch) -> None:
    """Without `gh` the run stops before the push, not after it as a traceback."""
    mod = _load()
    monkeypatch.setattr(mod.shutil, "which", lambda name: None)

    with pytest.raises(mod.UpdateError, match="gh"):
        mod.open_pull_request("https://github.com/o/harbor-patches.git")


def test_state_is_never_left_half_written(world: World, monkeypatch) -> None:
    """A write cut off midway leaves the previous state readable."""
    mod = _load()
    _begin(mod, world)
    before = mod.load_state(world.clone)
    original = Path.write_text

    def torn(self: Path, data: str, *args, **kwargs) -> int:
        """Write half the text, then fail like a full disk."""
        original(self, data[: len(data) // 2], *args, **kwargs)
        raise OSError("No space left on device")

    monkeypatch.setattr(Path, "write_text", torn)
    with pytest.raises(OSError):
        mod._save(world.clone, {**before, "phase": "ready"})
    monkeypatch.undo()

    assert mod.load_state(world.clone) == before


def test_a_closed_unmerged_pull_request_does_not_count_as_done(monkeypatch) -> None:
    """A PR closed without merging leaves the stack off patched/*, so open a new one."""
    mod = _load()
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        """List one closed, unmerged PR; accept the create that follows."""
        commands.append(command)
        closed = '[{"url": "https://x/pull/1", "state": "CLOSED"}]'
        found = closed if command[:3] == ["gh", "pr", "list"] else ""
        return subprocess.CompletedProcess(command, 0, stdout=found, stderr="")

    monkeypatch.setattr(mod.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    create = mod.open_pull_request("https://github.com/o/harbor-patches.git")
    create(base="patched/v1", head="sync/v1", title="t", body="b")

    assert [c[:3] for c in commands] == [["gh", "pr", "list"], ["gh", "pr", "create"]]


def test_a_pin_on_unrelated_history_is_refused_before_any_file_changes(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fork commit with no common ancestor is refused and leaves every pin line."""
    mod = _load()
    url = str(world.origin)
    old = _git(world.clone, "rev-parse", "patched/v1.0.0")
    _git(world.clone, "switch", "--quiet", "--orphan", "unrelated")
    stranger = _commit(world.clone, "unrelated history", z__txt="z\n")
    root = _ge_root(tmp_path / "ge")
    manifests = [
        root / "packages/ge-core/pyproject.toml",
        root / "packages/ge-criteria/pyproject.toml",
    ]
    for path in manifests:
        path.write_text(path.read_text().replace(_URL, url).replace(_OLD, old))
    before = [path.read_text() for path in manifests]
    pin = mod.harbor_fork_pin().__class__(kind="git", version=None, url=url, commit=old)
    locked: list[Path] = []
    monkeypatch.setattr(mod, "harbor_fork_pin", lambda: pin)
    monkeypatch.setattr(mod, "REPO_ROOT", root)
    monkeypatch.setattr(mod, "UPSTREAM_URL", str(world.upstream))
    monkeypatch.setattr(mod, "_uv_lock", locked.append)

    assert mod.main(["pin", "--fork", str(world.clone), stranger]) == 1

    assert locked == []
    assert [path.read_text() for path in manifests] == before


def test_an_occupied_worktree_path_is_refused_and_left_alone(world: World) -> None:
    """Another worktree at the run's path keeps its files; the run refuses to start."""
    mod = _load()
    occupied = world.clone.parent / f"{world.clone.name}-worktrees" / "sync-v1.1.0"
    _git(
        world.clone,
        "worktree",
        "add",
        "--quiet",
        "-b",
        "other",
        str(occupied),
        "v1.0.0",
    )
    (occupied / "notes.txt").write_text("uncommitted work\n")

    with pytest.raises(mod.UpdateError, match="already exists"):
        _begin(mod, world)

    assert (occupied / "notes.txt").read_text() == "uncommitted work\n"
    assert _git(world.clone, "branch", "--list", "sync/v1.1.0") == ""


def test_a_failed_state_write_leaves_no_worktree_or_branch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that cannot record itself removes what it made, so a rerun can start."""
    mod = _load()

    def full_disk(repo: Path, state: dict) -> None:
        """Fail the first state write like a full disk."""
        raise OSError("No space left on device")

    monkeypatch.setattr(mod, "_save", full_disk)
    with pytest.raises(OSError):
        _begin(mod, world)

    worktree = world.clone.parent / f"{world.clone.name}-worktrees" / "sync-v1.1.0"
    assert not worktree.exists()
    assert _git(world.clone, "branch", "--list", "sync/v1.1.0", "patched/v1.1.0") == ""


def test_a_tag_and_at_together_are_refused(cli, world: World, capsys) -> None:
    """Naming both a release and a commit is contradictory, so neither runs."""
    code = cli.main(
        ["update", "v1.1.0", "--at", world.v110, "--fork", str(world.clone)]
    )

    assert code == 1
    assert "not both" in capsys.readouterr().err
    assert cli.load_state(world.clone) is None

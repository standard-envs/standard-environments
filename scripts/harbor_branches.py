"""The Harbor fork's `patched/*` branches and the upstream commit each stands on,
read with git for `harbor_update.py` (`okf/runbooks/harbor-update.md`)."""

from __future__ import annotations

import re
import subprocess
from itertools import pairwise
from pathlib import Path

UPSTREAM = "upstream"
_RELEASE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
# Review note: the 8-character `at-` form the old `update --at` wrote is refused,
# not read, since a name git later finds ambiguous would stop every command; the
# refusal tells a stray one to use the full commit.
#: How `update --at` names a branch: `at-` and its full commit.
_AT_COMMIT = re.compile(r"^at-([0-9a-f]{40})$")
_GITHUB = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
)


class UpdateError(RuntimeError):
    """The run cannot go on as asked; nothing further was changed."""


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in `repo` without raising, for calls whose failure is an answer."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def git_output(repo: Path, *args: str) -> str:
    """Run git in `repo` and return its trimmed stdout, raising with git's own words."""
    done = run_git(repo, *args)
    if done.returncode != 0:
        raise UpdateError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout.rstrip("\n")


def github_repo(url: str) -> str:
    """The GitHub repository path without its scheme, trailing slash or `.git`."""
    return _GITHUB.sub("", url.strip()).rstrip("/").removesuffix(".git")


def is_release_tag(tag: str) -> bool:
    """Whether `tag` has the `vX.Y.Z` release form a `patched/` name declares."""
    return _RELEASE_TAG.fullmatch(tag) is not None


def _same_repo(left: str, right: str) -> bool:
    """Whether two remote URLs name one repository, whatever scheme each uses."""
    return github_repo(left) == github_repo(right)


def fork_remote(repo: Path, fork_url: str) -> str:
    """The name this checkout gives the fork (`origin` here, `priv` on beast)."""
    for name in git_output(repo, "remote").split():
        if _same_repo(git_output(repo, "remote", "get-url", name), fork_url):
            return name
    raise UpdateError(f"{repo} has no remote for {fork_url}")


def ensure_upstream(repo: Path, upstream_url: str) -> None:
    """Add the fetch-only `upstream` remote and fetch its branches and tags, dropping
    the branches upstream deleted so a base they held is no longer upstream code."""
    if UPSTREAM not in git_output(repo, "remote").split():
        git_output(repo, "remote", "add", UPSTREAM, upstream_url)
    elif not _same_repo(git_output(repo, "remote", "get-url", UPSTREAM), upstream_url):
        raise UpdateError(f"{repo}'s `{UPSTREAM}` remote is not {upstream_url}")
    git_output(repo, "remote", "set-url", "--push", UPSTREAM, "DISABLED")
    # Review note: without --quiet, git names a local tag it refuses for differing
    # from upstream's, and git_output raises that as an UpdateError. run_git captures
    # all output, so a clean fetch still prints nothing.
    git_output(repo, "fetch", "--prune", "--tags", UPSTREAM)


def newest_release(repo: Path) -> str:
    """The highest `vX.Y.Z` tag upstream publishes."""
    tags = []
    for line in git_output(repo, "ls-remote", "--tags", UPSTREAM).splitlines():
        name = line.rpartition("refs/tags/")[2]
        match = _RELEASE_TAG.fullmatch(name)
        if match is not None:
            tags.append((tuple(int(part) for part in match.groups()), name))
    if not tags:
        raise UpdateError("upstream publishes no vX.Y.Z tag")
    return max(tags)[1]


def declared_base(repo: Path, name: str, ref: str) -> str:
    """The commit `patched/<name>` stands on: upstream's tag `vX.Y.Z` or the commit in
    `at-<sha>`, refused unless `ref` and an upstream branch hold it."""
    at = _AT_COMMIT.fullmatch(name)
    if is_release_tag(name):
        declared = f"refs/tags/{name}"
    elif at is not None:
        declared = at.group(1)
    else:
        # Review note: a stray name stops every command on purpose. Skipping it could
        # hide the newest stack, so `pin` or `update` would quietly take an older one.
        raise UpdateError(
            f"patched/{name} declares no base: name it after a vX.Y.Z tag "
            "or at-<full commit>"
        )
    base = run_git(repo, "rev-parse", "-q", "--verify", f"{declared}^{{commit}}")
    found = base.stdout.strip()
    shown = declared.removeprefix("refs/tags/")
    if base.returncode != 0 or (
        run_git(repo, "merge-base", "--is-ancestor", found, ref).returncode != 0
    ):
        raise UpdateError(f"patched/{name} does not stand on {shown}")
    if not upstream_holds(repo, found):
        raise UpdateError(
            f"patched/{name} stands on {shown}, which no upstream branch holds"
        )
    if at is None and not git_output(repo, "ls-remote", "--tags", UPSTREAM, declared):
        raise UpdateError(
            f"patched/{name} stands on tag {name}, which upstream does not publish"
        )
    return found


def upstream_holds(repo: Path, commit: str) -> bool:
    """Whether an `upstream` branch holds `commit`, which makes it upstream code
    that a `patched/` branch may stand on."""
    return bool(
        git_output(
            repo, "for-each-ref", "--contains", commit, f"refs/remotes/{UPSTREAM}"
        )
    )


def pinned_base(repo: Path, remote: str, commit: str) -> str:
    """The declared base of the `patched/<name>` branch holding `commit` above that
    base; a commit on no such branch, or on two with different bases, is refused."""
    # Review note: declared_base runs again here for each branch. The fork holds two
    # patched/ branches and `pin` runs once per release, so the repeated git calls
    # have no measured cost worth a cache.
    holders: dict[str, str] = {}
    for name, ref in patched_branches(repo, remote):
        base = declared_base(repo, name, ref)
        held = run_git(repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0
        above = (
            run_git(repo, "merge-base", "--is-ancestor", base, commit).returncode == 0
        )
        if held and above and commit != base:
            holders[f"patched/{name}"] = base
    if not holders:
        raise UpdateError(
            f"{commit} is on no patched/ branch above its base; "
            "pin a commit from a patched/ branch's patches"
        )
    if len(set(holders.values())) > 1:
        raise UpdateError(
            f"{commit} is on {', '.join(holders)}, which stand on different bases; "
            "pin a commit from one of them"
        )
    return next(iter(holders.values()))


def patched_branches(repo: Path, remote: str) -> list[tuple[str, str]]:
    """Each `patched/<name>` as (name, ref), oldest base first; two branches are
    refused when neither one's base holds the other's."""
    found = patched_bases(repo, remote)
    bases = {name: base for name, (_, base) in found.items()}
    order = ordered_bases(repo, bases, "delete the one not in use")
    return [(name, found[name][0]) for name in order]


def patched_bases(repo: Path, remote: str) -> dict[str, tuple[str, str]]:
    """Each `patched/<name>` as name to (ref, declared base), in no order, the fork's
    copy over a local one."""
    refs: dict[str, str] = {}
    for prefix in ("refs/heads/patched/", f"refs/remotes/{remote}/patched/"):
        listed = git_output(repo, "for-each-ref", "--format=%(refname)", prefix)
        for ref in listed.splitlines():
            refs[ref.removeprefix(prefix)] = ref
    return {name: (ref, declared_base(repo, name, ref)) for name, ref in refs.items()}


def ordered_bases(repo: Path, bases: dict[str, str], remedy: str) -> list[str]:
    """Names in `bases`, oldest base first; refuses two bases neither of which holds
    the other, naming both and ending the refusal with `remedy`."""
    count = {
        name: int(git_output(repo, "rev-list", "--count", bases[name]))
        for name in bases
    }
    order = sorted(bases, key=count.__getitem__)
    for older, newer in pairwise(order):
        ordered = run_git(
            repo, "merge-base", "--is-ancestor", bases[older], bases[newer]
        )
        if ordered.returncode != 0:
            raise UpdateError(
                f"patched/{older} and patched/{newer} stand on upstream commits "
                f"neither of which holds the other, so neither is newer; {remedy}"
            )
    return order


def newest_patched(repo: Path, remote: str) -> tuple[str, str] | None:
    """The newest `patched/<name>` as (name, ref), or `None`; refuses one that is
    still bare upstream while its `sync/<name>` holds the stack."""
    branches = patched_branches(repo, remote)
    if not branches:
        return None
    name, ref = branches[-1]
    if git_output(repo, "rev-parse", ref) == declared_base(repo, name, ref):
        for sync in (f"refs/remotes/{remote}/sync/{name}", f"refs/heads/sync/{name}"):
            known = run_git(repo, "rev-parse", "-q", "--verify", sync).returncode == 0
            if known and int(git_output(repo, "rev-list", "--count", f"{ref}..{sync}")):
                raise UpdateError(
                    f"patched/{name} has no patches yet: merge its pull request "
                    f"from sync/{name} first"
                )
    return name, ref

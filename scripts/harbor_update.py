"""Re-patch the Harbor fork onto a new upstream release and move GE's pin to it
(`okf/runbooks/harbor-update.md`): `status`, `update`, `pin` and `checkout`."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from build_batch_runner_image import PinMismatch, build_harbor_wheels, harbor_fork_pin

REPO_ROOT = Path(__file__).resolve().parents[1]
UPSTREAM_URL = "https://github.com/harbor-framework/harbor.git"
UPSTREAM = "upstream"
#: The fork checkout a run works in; the same relative path on the Mac and beast.
DEFAULT_FORK = Path.home() / "Projects" / "harbor-patches"
#: What every patch commit must say about itself; no other record of a patch exists.
TRAILERS = ("Patch", "Why", "Proof")
#: The three trailers, plus the fork PR, for commits squash-merged without them.
TRAILER_REGISTRY = Path(__file__).with_name("harbor_patch_trailers.toml")
_TEXT_FIELDS = ("patch", "why", "proof")
STATE_FILE = "ge-harbor-update.json"
ABSORBED = "already in upstream: every commit replayed empty"
_RELEASE_TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
#: How `update --at` names a branch: `at-` and the first 8 characters of its commit.
_AT_COMMIT = re.compile(r"^at-([0-9a-f]{8})$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_GITHUB = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
)
_SKIPPED_DIRS = frozenset({"node_modules"})


class UpdateError(RuntimeError):
    """The run cannot go on as asked; nothing further was changed."""


class Conflict(UpdateError):
    """A patch did not replay cleanly; the message says what to re-patch."""


@dataclass(frozen=True)
class Patch:
    """One of our changes to Harbor: the commits sharing a `Patch:` slug."""

    slug: str
    why: str
    proof: str
    commits: tuple[str, ...]


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run git in `repo` without raising, for calls whose failure is an answer."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def _out(repo: Path, *args: str) -> str:
    """Run git in `repo` and return its trimmed stdout, raising with git's own words."""
    done = _run(repo, *args)
    if done.returncode != 0:
        raise UpdateError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout.rstrip("\n")


def _same_repo(left: str, right: str) -> bool:
    """Whether two remote URLs name one repository, whatever scheme each uses."""

    def bare(url: str) -> str:
        """The URL without its GitHub scheme, trailing slash or `.git`."""
        return _GITHUB.sub("", url.strip()).rstrip("/").removesuffix(".git")

    return bare(left) == bare(right)


def fork_remote(repo: Path, fork_url: str) -> str:
    """The name this checkout gives the fork (`origin` here, `priv` on beast)."""
    for name in _out(repo, "remote").split():
        if _same_repo(_out(repo, "remote", "get-url", name), fork_url):
            return name
    raise UpdateError(f"{repo} has no remote for {fork_url}")


def ensure_upstream(repo: Path, upstream_url: str) -> None:
    """Add the fetch-only `upstream` remote and fetch its branches and tags."""
    if UPSTREAM not in _out(repo, "remote").split():
        _out(repo, "remote", "add", UPSTREAM, upstream_url)
    elif not _same_repo(_out(repo, "remote", "get-url", UPSTREAM), upstream_url):
        raise UpdateError(f"{repo}'s `{UPSTREAM}` remote is not {upstream_url}")
    _out(repo, "remote", "set-url", "--push", UPSTREAM, "DISABLED")
    # Review note: without --quiet, git names a local tag it refuses for differing
    # from upstream's, and _out raises that as an UpdateError. _run captures all
    # output, so a clean fetch still prints nothing.
    _out(repo, "fetch", "--tags", UPSTREAM)


def newest_release(repo: Path) -> str:
    """The highest `vX.Y.Z` tag upstream publishes."""
    tags = []
    for line in _out(repo, "ls-remote", "--tags", UPSTREAM).splitlines():
        name = line.rpartition("refs/tags/")[2]
        match = _RELEASE_TAG.fullmatch(name)
        if match is not None:
            tags.append((tuple(int(part) for part in match.groups()), name))
    if not tags:
        raise UpdateError("upstream publishes no vX.Y.Z tag")
    return max(tags)[1]


def declared_base(repo: Path, name: str, ref: str) -> str:
    """The commit `patched/<name>` stands on, as its name gives it: the tag `vX.Y.Z`
    or the commit in `at-<sha>`; refused unless `ref` holds that commit."""
    at = _AT_COMMIT.fullmatch(name)
    if _RELEASE_TAG.fullmatch(name):
        declared = f"refs/tags/{name}"
    elif at is not None:
        declared = at.group(1)
    else:
        # Review note: a stray name stops every command on purpose. Skipping it could
        # hide the newest stack, so `pin` or `update` would quietly take an older one.
        raise UpdateError(
            f"patched/{name} declares no base: name it after a vX.Y.Z tag or at-<sha>"
        )
    # Review note: an at- commit is under its fetched branch, so it is always here. A
    # second object sharing its 8 characters makes git refuse the name, not pick it.
    base = _run(repo, "rev-parse", "-q", "--verify", f"{declared}^{{commit}}")
    found = base.stdout.strip()
    if base.returncode != 0 or (
        _run(repo, "merge-base", "--is-ancestor", found, ref).returncode != 0
    ):
        shown = declared.removeprefix("refs/tags/")
        raise UpdateError(f"patched/{name} does not stand on {shown}")
    return found


def pinned_base(repo: Path, remote: str, commit: str) -> str:
    """The declared base of the `patched/<name>` branch holding `commit` above that
    base; a commit on no such branch, or on two with different bases, is refused."""
    # Review note: declared_base runs again here for each branch. The fork holds two
    # patched/ branches and `pin` runs once per release, so the repeated git calls
    # have no measured cost worth a cache.
    holders: dict[str, str] = {}
    for name, ref in patched_branches(repo, remote):
        base = declared_base(repo, name, ref)
        held = _run(repo, "merge-base", "--is-ancestor", commit, ref).returncode == 0
        above = _run(repo, "merge-base", "--is-ancestor", base, commit).returncode == 0
        if held and above:
            holders[f"patched/{name}"] = base
    if not holders:
        raise UpdateError(
            f"{commit} is on no patched/ branch; pin a commit from a patched/ branch"
        )
    if len(set(holders.values())) > 1:
        raise UpdateError(
            f"{commit} is on {', '.join(holders)}, which stand on different bases; "
            "pin a commit from one of them"
        )
    return next(iter(holders.values()))


def registry_trailers(path: Path) -> dict[str, dict[str, str]]:
    """Each registry row as the trailers its commit was merged without; a row not
    keyed by a full commit, or missing a field or its PR number, is refused by name."""
    rows: dict[str, dict[str, str]] = {}
    try:
        table = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise UpdateError(f"{path.name} is not valid TOML: {error}") from error
    for commit, row in table.items():
        if not (
            _COMMIT.fullmatch(commit)
            and isinstance(row, dict)
            and type(row.get("pr")) is int
            and all(
                isinstance(row.get(name), str)
                and row[name].strip()
                # Review note: one line is git's trailer format, not a cap. A raw line
                # break ends the trailer block, so the replayed commit would lose all
                # three trailers.
                and "\n" not in row[name]
                for name in _TEXT_FIELDS
            )
        ):
            raise UpdateError(
                f"{path.name} row {commit} needs a full commit, a pr number, "
                "and patch, why and proof, each on one line"
            )
        rows[commit] = {key: str(row[key.lower()]) for key in TRAILERS}
    return rows


def patched_branches(repo: Path, remote: str) -> list[tuple[str, str]]:
    """Each `patched/<name>` as (name, ref), oldest upstream base first; the fork's
    copy of a branch is preferred to a local one."""
    refs: dict[str, str] = {}
    for prefix in ("refs/heads/patched/", f"refs/remotes/{remote}/patched/"):
        listed = _out(repo, "for-each-ref", "--format=%(refname)", prefix)
        for ref in listed.splitlines():
            refs[ref.removeprefix(prefix)] = ref
    return sorted(
        refs.items(),
        key=lambda item: int(
            _out(repo, "rev-list", "--count", declared_base(repo, *item))
        ),
    )


def newest_patched(repo: Path, remote: str) -> tuple[str, str] | None:
    """The newest `patched/<name>` as (name, ref), or `None`; refuses one that is
    still bare upstream while its `sync/<name>` holds the stack."""
    branches = patched_branches(repo, remote)
    if not branches:
        return None
    name, ref = branches[-1]
    if _out(repo, "rev-parse", ref) == declared_base(repo, name, ref):
        for sync in (f"refs/remotes/{remote}/sync/{name}", f"refs/heads/sync/{name}"):
            known = _run(repo, "rev-parse", "-q", "--verify", sync).returncode == 0
            if known and int(_out(repo, "rev-list", "--count", f"{ref}..{sync}")):
                raise UpdateError(
                    f"patched/{name} has no patches yet: merge its pull request "
                    f"from sync/{name} first"
                )
    return name, ref


def read_stack(repo: Path, base: str, tip: str, held: str | None = None) -> list[Patch]:
    """Patches `base`..`tip` not in `held`, in order, each with three trailers or a row;
    a slug's later commit joins it unless a patch in between shares a file."""
    raw = _out(
        repo,
        "log",
        "--reverse",
        "--no-merges",
        "--format=%H%x1f%s%x1f%(trailers:only,unfold)%x1e",
        f"{base}..{tip}",
        *(("--not", held) if held else ()),
    )
    described = registry_trailers(TRAILER_REGISTRY)
    patches: list[tuple[str, str, str, list[str], set[str]]] = []
    undescribed = []
    for record in filter(None, (chunk.strip("\n") for chunk in raw.split("\x1e"))):
        commit, subject, trailers = record.split("\x1f")
        found: dict[str, str] = {}
        for line in trailers.splitlines():
            key, separator, value = line.partition(":")
            if separator:
                found.setdefault(key.strip(), value.strip())
        if not any(found.get(key) for key in TRAILERS) and commit in described:
            found = described[commit]
        missing = [key for key in TRAILERS if not found.get(key)]
        if missing:
            undescribed.append(f"{commit[:12]} {subject} (no {', '.join(missing)})")
            continue
        slug = found["Patch"]
        touched = set(
            _out(
                repo, "diff-tree", "--no-commit-id", "--name-only", "-r", commit
            ).splitlines()
        )
        last = max((i for i, row in enumerate(patches) if row[0] == slug), default=-1)
        if last >= 0 and not any(touched & row[4] for row in patches[last + 1 :]):
            patches[last][3].append(commit)
            patches[last][4].update(touched)
        else:
            patches.append((slug, found["Why"], found["Proof"], [commit], touched))
    if undescribed:
        raise UpdateError(
            "every patch commit needs Patch, Why and Proof trailers:\n  "
            + "\n  ".join(undescribed)
        )
    return [
        Patch(slug, why, proof, tuple(commits))
        for slug, why, proof, commits, _ in patches
    ]


def _state_path(repo: Path) -> Path:
    """Where a run is recorded: the fork checkout's own git directory."""
    common = _out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common) / STATE_FILE


def load_state(repo: Path) -> dict | None:
    """The run in progress in this checkout, or `None`."""
    path = _state_path(repo)
    return json.loads(path.read_text()) if path.exists() else None


def _save(repo: Path, state: dict) -> None:
    """Record the run for `--continue`; a torn write leaves the previous record."""
    path = _state_path(repo)
    partial = path.with_name(path.name + ".partial")
    partial.write_text(json.dumps(state, indent=2) + "\n")
    os.replace(partial, path)


def _require_state(repo: Path) -> dict:
    """The run in progress, refusing when there is none."""
    state = load_state(repo)
    if state is None:
        raise UpdateError(f"no update is in progress in {repo}")
    return state


def begin(
    repo: Path,
    *,
    fork_url: str,
    upstream_url: str,
    tag: str | None = None,
    at: str | None = None,
    push: bool = True,
) -> dict:
    """Create `patched/<name>` at the upstream target and a `sync/<name>` worktree,
    and queue the previous stack for replay; `push=False` makes the run a rehearsal."""
    if load_state(repo) is not None:
        raise UpdateError("an update is in progress; --continue, --drop or --abort it")
    ensure_upstream(repo, upstream_url)
    remote = fork_remote(repo, fork_url)
    _out(repo, "fetch", "--quiet", remote)
    if at is not None:
        target = _out(repo, "rev-parse", f"{at}^{{commit}}")
        name, tag = f"at-{target[:8]}", None
        upstream_branches = f"refs/remotes/{UPSTREAM}"
        if not _out(repo, "for-each-ref", "--contains", target, upstream_branches):
            raise UpdateError(f"{at} is not a commit on an upstream branch")
    else:
        if tag and not _RELEASE_TAG.fullmatch(tag):
            raise UpdateError(
                f"{tag} is not a vX.Y.Z release, so patched/{tag} would name no base; "
                f"use --at {tag}"
            )
        if tag and not _out(repo, "ls-remote", "--tags", UPSTREAM, f"refs/tags/{tag}"):
            raise UpdateError(f"upstream has no tag {tag}")
        tag = tag or newest_release(repo)
        target = _out(repo, "rev-parse", f"refs/tags/{tag}^{{commit}}")
        name = tag
    if name in dict(patched_branches(repo, remote)):
        raise UpdateError(f"patched/{name} exists; the fork already stands on {name}")
    queue: list[dict] = []
    previous = None
    newest = newest_patched(repo, remote)
    if newest is not None:
        old_name, old_ref = newest
        # Commits the target holds are not queued; a patch upstream rewrote replays
        # empty and is marked absorbed.
        old_base = declared_base(repo, old_name, old_ref)
        previous = {"name": old_name, "base": old_base}
        queue = [
            {
                "slug": patch.slug,
                "why": patch.why,
                "proof": patch.proof,
                "commits": list(patch.commits),
                "done": 0,
                "start": None,
                "conflicted": False,
                "stopped": False,
            }
            for patch in read_stack(repo, old_base, old_ref, held=target)
        ]
    worktree = repo.parent / f"{repo.name}-worktrees" / f"sync-{name}"
    if (
        _run(repo, "rev-parse", "-q", "--verify", f"refs/heads/sync/{name}").returncode
        == 0
    ):
        raise UpdateError(
            f"sync/{name} already exists here; delete it or finish its run first"
        )
    if worktree.exists():
        # Never remove a path this run did not create; another worktree may live there.
        raise UpdateError(
            f"{worktree} already exists; remove it or finish its run first"
        )
    state = _initial_state(name, tag, target, previous, fork_url, worktree, push, queue)
    made: list[str] = []
    try:
        _out(
            repo,
            "worktree",
            "add",
            "--quiet",
            "-b",
            f"sync/{name}",
            str(worktree),
            target,
        )
        made.append("worktree")
        _out(repo, "branch", f"patched/{name}", target)
        made.append("patched")
        _save(repo, state)
    except (UpdateError, OSError):
        # Undo only what this run made, so a rerun starts clean.
        if "worktree" in made:
            _run(repo, "worktree", "remove", "--force", str(worktree))
        if "patched" in made:
            _run(repo, "branch", "--quiet", "-D", f"patched/{name}")
        _run(repo, "branch", "--quiet", "-D", f"sync/{name}")
        raise
    return state


def _initial_state(
    name: str,
    tag: str | None,
    target: str,
    previous: dict[str, str] | None,
    fork_url: str,
    worktree: Path,
    push: bool,
    queue: list,
) -> dict:
    """The record a new run starts from, in replay with nothing yet decided."""
    return {
        "name": name,
        "tag": tag,
        "target": target,
        "previous": previous,
        "fork_url": fork_url,
        "worktree": str(worktree),
        "phase": "replay",
        "push": push,
        "queue": queue,
        "kept": [],
        "rewritten": [],
        "dropped": [],
    }


def _picking(worktree: Path) -> bool:
    """Whether a cherry-pick is stopped in the worktree."""
    return (
        _run(worktree, "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD").returncode
        == 0
    )


def _unmerged(worktree: Path) -> list[str]:
    """The files a stopped cherry-pick left in conflict."""
    return _out(worktree, "diff", "--name-only", "--diff-filter=U").splitlines()


def _nothing_staged(worktree: Path) -> bool:
    """Whether the index equals HEAD, which is how an absorbed commit replays."""
    return _run(worktree, "diff", "--cached", "--quiet").returncode == 0


def _conflict_report(repo: Path, state: dict, item: dict, files: list[str]) -> str:
    """Everything needed to re-patch or drop the patch that stopped the run."""
    upstream = "(first run)"
    if state["previous"] is not None:
        span = f"{state['previous']['base']}..{state['target']}"
        upstream = _out(repo, "log", "--format=  %h %s", span, "--", *files)
    return (
        f"patch `{item['slug']}` conflicts on {state['name']}\n"
        f"Why: {item['why']}\nProof: {item['proof']}\n"
        f"Conflicted files:\n  " + "\n  ".join(files) + "\n"
        f"Upstream commits that touched them since the last base:\n{upstream}\n"
        f"Worktree: {state['worktree']}\n"
        "Re-patch there and `git add`, then `update --continue`; or "
        f'`update --drop {item["slug"]} --reason "..."` if upstream covers it.'
    )


def _settle(repo: Path, state: dict, worktree: Path, item: dict) -> None:
    """Fold a replayed patch into one commit and record what became of it; a fold
    that an earlier run started and could not commit is finished first."""
    applied = int(_out(worktree, "rev-list", "--count", f"{item['start']}..HEAD"))
    if applied == 0 and not item.get("folding"):
        state["dropped"].append({"slug": item["slug"], "reason": ABSORBED})
        return
    if applied > 1:
        span = f"{item['start']}..HEAD"
        item["folding"] = _out(worktree, "rev-list", "--reverse", span).splitlines()[0]
        _save(repo, state)
        _out(worktree, "reset", "--quiet", "--soft", item["start"])
    if item.get("folding"):
        if not _nothing_staged(worktree):
            _out(worktree, "commit", "--quiet", "-C", item["folding"])
        item["folding"] = None
    head = _out(worktree, "log", "-1", "--format=%H%x09%(trailers:key=Patch,valueonly)")
    commit, _, named = head.partition("\t")
    if commit != item["start"] and not named.strip():
        # A registry-described commit gets its trailers, so the new stack needs no row.
        # Review note: a fold keeps only its first commit's message for every patch, so
        # a later registry commit's why is dropped as any later commit's is; read_stack
        # admits only described commits, so a HEAD with no Patch trailer needs this.
        values = (item["slug"], item["why"], item["proof"])
        _out(
            worktree,
            "commit",
            "--quiet",
            "--amend",
            "--no-edit",
            "--no-verify",
            *(
                f"--trailer={key}: {value}"
                for key, value in zip(TRAILERS, values, strict=True)
            ),
        )
    fate = state["rewritten" if item["conflicted"] else "kept"]
    if item["slug"] not in fate:
        fate.append(item["slug"])


def advance(repo: Path) -> dict:
    """Replay queued patches until the queue is empty or one conflicts."""
    state = _require_state(repo)
    worktree = Path(state["worktree"])
    while state["queue"]:
        item = state["queue"][0]
        if item["start"] is None:
            item["start"] = _out(worktree, "rev-parse", "HEAD")
            _save(repo, state)
        while item["done"] < len(item["commits"]):
            picked = _run(worktree, "cherry-pick", item["commits"][item["done"]])
            if picked.returncode != 0:
                if not _picking(worktree):
                    raise UpdateError(f"cherry-pick failed: {picked.stderr.strip()}")
                files = _unmerged(worktree)
                if files or not _nothing_staged(worktree):
                    item["conflicted"] = item["stopped"] = True
                    item["head"] = _out(worktree, "rev-parse", "HEAD")
                    _save(repo, state)
                    raise Conflict(_conflict_report(repo, state, item, files))
                _out(worktree, "cherry-pick", "--skip")
            item["done"] += 1
            _save(repo, state)
        _settle(repo, state, worktree, item)
        state["queue"].pop(0)
        _save(repo, state)
    if state["phase"] == "replay":
        state["phase"] = "ready"
        _save(repo, state)
    return state


def resume(repo: Path) -> dict:
    """Finish the cherry-pick a conflict stopped, then go on replaying."""
    state = _require_state(repo)
    worktree = Path(state["worktree"])
    if state["queue"] and state["queue"][0]["stopped"]:
        item = state["queue"][0]
        if _picking(worktree):
            files = _unmerged(worktree)
            if files:
                raise UpdateError("still in conflict: " + ", ".join(files))
            if _nothing_staged(worktree):
                _out(worktree, "cherry-pick", "--skip")
            else:
                _out(worktree, "-c", "core.editor=true", "cherry-pick", "--continue")
        elif _out(worktree, "rev-parse", "HEAD") == item["head"]:
            raise UpdateError(
                f"patch `{item['slug']}` was abandoned without a commit; re-patch "
                "and commit it, or --drop it"
            )
        item["done"] += 1
        item["stopped"] = False
        _save(repo, state)
    return advance(repo)


def drop(repo: Path, slug: str, reason: str) -> dict:
    """Leave every queued part of a patch out of the new stack, recording why, and
    go on."""
    state = _require_state(repo)
    worktree = Path(state["worktree"])
    if not any(item["slug"] == slug for item in state["queue"]):
        if state["previous"] is not None:
            raise UpdateError(f"no queued patch is named {slug}")
        state["dropped"].append({"slug": slug, "reason": reason})
        _save(repo, state)
        return state
    current = state["queue"][0]
    if current["slug"] == slug and current["start"] is not None:
        if _picking(worktree):
            _out(worktree, "cherry-pick", "--abort")
        _out(worktree, "reset", "--quiet", "--hard", current["start"])
    record: dict = {"slug": slug, "reason": reason}
    if slug in state["kept"] or slug in state["rewritten"]:
        # A split patch's earlier commits are already in the stack under another patch.
        record["only"] = [
            _out(repo, "log", "-1", "--format=%s", commit)
            for item in state["queue"]
            if item["slug"] == slug
            for commit in item["commits"]
        ]
    state["queue"] = [item for item in state["queue"] if item["slug"] != slug]
    state["dropped"].append(record)
    _save(repo, state)
    return advance(repo)


def report(state: dict, stack: list[Patch]) -> str:
    """The pull request body: each patch's fate, why it exists and what proves it."""
    previous = state["previous"]
    origin = f", replayed from {previous['name']}" if previous else ", first stack"
    lines = [
        f"Our Harbor patches on {state['name']} (`{state['target'][:12]}`){origin}.",
        "",
        "| Patch | Fate | Why | Proof |",
        "| --- | --- | --- | --- |",
    ]
    for patch in stack:
        fate = "rewritten" if patch.slug in state["rewritten"] else "kept"
        lines.append(f"| `{patch.slug}` | {fate} | {patch.why} | `{patch.proof}` |")
    if state["dropped"]:
        lines += ["", "Dropped:", ""]
        for row in state["dropped"]:
            only = ", ".join(f"`{subject}`" for subject in row.get("only", ()))
            part = f", only {only} (its earlier commits stay)" if only else ""
            lines.append(f"- `{row['slug']}`{part}: {row['reason']}")
    return "\n".join(lines) + "\n"


def finish(
    repo: Path,
    *,
    push: bool,
    gate: Callable[[Path, str], None],
    open_pr: Callable[..., None] | None,
) -> dict:
    """Check the stack, run the fork gate, then push the tag, the base branch and
    the sync branch and open the pull request between them."""
    state = _require_state(repo)
    if state["queue"]:
        raise UpdateError("patches are still queued; --continue or --drop them first")
    worktree = Path(state["worktree"])
    # Untracked files count: the gate would test them but the push would leave them out.
    uncommitted = _out(worktree, "status", "--porcelain")
    if uncommitted:
        raise UpdateError(f"{worktree} has uncommitted changes:\n{uncommitted}")
    stack = read_stack(worktree, state["target"], "HEAD")
    slugs = dict.fromkeys(p.slug for p in stack)
    state["kept"] = [slug for slug in slugs if slug not in state["rewritten"]]
    gate(worktree, state["target"])
    name = state["name"]
    if not push:
        state["phase"] = "unpushed"
        _save(repo, state)
        return state
    if state["phase"] != "pushed":
        # Once pushed, the fork may have merged the PR, so a re-push would rewind it.
        remote = fork_remote(repo, state["fork_url"])
        refs = [f"refs/heads/patched/{name}", f"refs/heads/sync/{name}"]
        if state["tag"] is not None:
            refs.append(f"refs/tags/{state['tag']}")
        _out(repo, "push", "--quiet", "--atomic", remote, *refs)
        state["phase"] = "pushed"
        _save(repo, state)
    if open_pr is not None and stack:
        open_pr(
            base=f"patched/{name}",
            head=f"sync/{name}",
            title=f"Harbor {name}: our patch stack",
            body=report(state, stack),
        )
    _state_path(repo).unlink()
    return state


def abort(repo: Path) -> None:
    """Remove the worktree and the two local branches an unpushed run created."""
    state = _require_state(repo)
    if state["phase"] == "pushed":
        raise UpdateError(
            f"{state['name']} is already on the fork; run `update --continue` to "
            "open its pull request"
        )
    worktree = Path(state["worktree"])
    if worktree.exists():
        _out(repo, "worktree", "remove", "--force", str(worktree))
    for branch in (f"sync/{state['name']}", f"patched/{state['name']}"):
        _out(repo, "branch", "--quiet", "-D", branch)
    _state_path(repo).unlink()


def run_gate(worktree: Path, base: str) -> None:
    """The fork's own checks on the new stack: unit suites, ruff on the files we
    changed, and both wheels built the way the images build them."""
    for command in (
        ["uv", "sync", "--locked", "--all-extras", "--dev"],
        ["uv", "run", "pytest", "tests/unit", "packages/rewardkit/tests", "-q"],
    ):
        subprocess.run(command, cwd=worktree, check=True)
    changed = _out(
        worktree, "diff", "--name-only", "--diff-filter=d", base, "HEAD", "--", "*.py"
    ).splitlines()
    if changed:
        for check in (["check"], ["format", "--check"]):
            subprocess.run(
                ["uv", "run", "ruff", *check, *changed], cwd=worktree, check=True
            )
    wheels = Path.home() / ".cache" / "ge-harbor-update" / worktree.name / "wheels"
    shutil.rmtree(wheels, ignore_errors=True)
    wheels.mkdir(parents=True)
    for wheel in build_harbor_wheels(worktree, wheels):
        print(f"built {wheel.name}")


def open_pull_request(fork_url: str) -> Callable[..., None]:
    """A `gh pr create` bound to the fork for `finish`; refused without `gh`."""
    if shutil.which("gh") is None:
        raise UpdateError("gh is not on PATH; install it before a pushing run")
    repository = _GITHUB.sub("", fork_url).removesuffix(".git")

    def create(*, base: str, head: str, title: str, body: str) -> None:
        """Open the pull request whose diff is exactly our patch stack, unless an
        interrupted run already opened one, open or merged."""
        listed = ["gh", "pr", "list", "--repo", repository, "--base", base]
        listed += [
            "--head",
            head,
            "--state",
            "all",
            "--json",
            "url,state",
        ]
        found = subprocess.run(listed, check=True, capture_output=True, text=True)
        # A PR closed without merging never landed the stack, so it does not count.
        states = {pr["state"] for pr in json.loads(found.stdout or "[]")}
        if states & {"OPEN", "MERGED"}:
            return
        command = ["gh", "pr", "create", "--repo", repository, "--base", base]
        command += ["--head", head, "--title", title, "--body", body]
        subprocess.run(command, check=True)

    return create


def status(repo: Path, *, fork_url: str, upstream_url: str, pin_commit: str) -> dict:
    """The newest upstream release beside the fork's newest patched branch and
    GE's pin."""
    ensure_upstream(repo, upstream_url)
    remote = fork_remote(repo, fork_url)
    _out(repo, "fetch", "--quiet", remote)
    tag = newest_release(repo)
    name, tip, waiting_on, current = None, None, None, False
    try:
        newest = newest_patched(repo, remote)
    except UpdateError as unmerged:
        waiting_on = str(unmerged)
    else:
        if newest is not None:
            name, tip = newest[0], _out(repo, "rev-parse", newest[1])
            release = f"refs/tags/{tag}^{{commit}}"
            base = declared_base(repo, *newest)
            behind = _run(repo, "merge-base", "--is-ancestor", release, base)
            current = behind.returncode == 0
    return {
        "upstream_tag": tag,
        "patched": name,
        "patched_tip": tip,
        "pin": pin_commit,
        "waiting_on": waiting_on,
        "up_to_date": current,
        "pin_current": tip is not None and pin_commit == tip,
    }


def _pyprojects(root: Path) -> list[Path]:
    """Every `pyproject.toml` under `root`, outside dot-directories and
    `node_modules`."""
    found = []
    for directory, names, files in os.walk(root):
        names[:] = [
            n for n in names if not n.startswith(".") and n not in _SKIPPED_DIRS
        ]
        if "pyproject.toml" in files:
            found.append(Path(directory) / "pyproject.toml")
    return sorted(found)


def rewrite_pin(root: Path, *, url: str, old: str, new: str) -> list[Path]:
    """Move every line that pins the fork at `old` to `new`; refuses, before any
    write, when a manifest pins the fork at some third commit."""
    if not _COMMIT.fullmatch(new):
        raise UpdateError(f"the pin must be a full 40-character commit, got {new!r}")
    pinned = re.compile(re.escape(f"git+{url}@") + r"([0-9a-f]{40})")
    moved: dict[Path, str] = {}
    for path in _pyprojects(root):
        text = path.read_text()
        commits = set(pinned.findall(text))
        if commits - {old}:
            where = path.relative_to(root)
            raise UpdateError(
                f"{where} pins the fork at {sorted(commits - {old})}, not {old}"
            )
        if commits:
            moved[path] = text.replace(f"git+{url}@{old}", f"git+{url}@{new}")
    if not moved:
        raise UpdateError(f"no pyproject.toml under {root} pins {url}@{old}")
    for path, text in moved.items():
        path.write_text(text)
    return sorted(moved)


def _uv_lock(root: Path) -> None:
    """Relock the workspace after its pin lines moved."""
    subprocess.run(["uv", "lock"], cwd=root, check=True)


def move_pin(
    root: Path,
    *,
    url: str,
    old: str,
    new: str,
    lock: Callable[[Path], None] = _uv_lock,
) -> list[Path]:
    """Move the pin lines and relock; a lock that fails puts the lines back, so a
    half-moved pin never reads as done."""
    before = {path: path.read_text() for path in _pyprojects(root)}
    moved = rewrite_pin(root, url=url, old=old, new=new)
    try:
        lock(root)
    except BaseException:
        for path in moved:
            path.write_text(before[path])
        raise
    return moved


def breaking_changes(repo: Path, old_base: str, new_base: str) -> list[str]:
    """The breaking entries upstream's changelog gained between two bases, each
    under the heading it was added to."""
    diff = _out(
        repo, "diff", "--unified=1000000", old_base, new_base, "--", "CHANGELOG.md"
    )
    found: list[str] = []
    heading = ""
    for line in diff.partition("\n@@")[2].splitlines()[1:]:
        if line.startswith("-"):
            continue
        text = line[1:]
        if text.startswith("## "):
            heading = text[3:].strip()
        elif line.startswith("+") and "**Breaking" in text:
            found.append(f"{heading}: {text.strip()}")
    return found


def _uv_sync(path: Path) -> None:
    """Refresh an editable Harbor checkout's environment after it moves."""
    subprocess.run(["uv", "sync", "--all-extras", "--dev"], cwd=path, check=True)


def checkout(
    path: Path,
    *,
    fork_url: str,
    upstream_url: str,
    sync: Callable[[Path], None] = _uv_sync,
) -> str:
    """Move an editable checkout to the newest `patched/<name>` and refresh its
    environment; refuses when tracked files have uncommitted changes."""
    uncommitted = _out(path, "status", "--porcelain", "--untracked-files=no")
    if uncommitted:
        raise UpdateError(
            f"{path} has uncommitted changes; nothing was switched:\n{uncommitted}"
        )
    remote = fork_remote(path, fork_url)
    _out(path, "fetch", "--quiet", remote)
    # Upstream's tags give each `patched/vX.Y.Z` branch the base it is ordered by.
    ensure_upstream(path, upstream_url)
    newest = newest_patched(path, remote)
    if newest is None:
        raise UpdateError(f"{fork_url} has no patched/* branch yet")
    name = newest[0]
    branch, tracked = f"patched/{name}", f"{remote}/patched/{name}"
    if (
        _run(path, "rev-parse", "-q", "--verify", f"refs/heads/{branch}").returncode
        == 0
    ):
        _out(path, "switch", "--quiet", branch)
        _out(path, "merge", "--quiet", "--ff-only", tracked)
        if _out(path, "rev-parse", "HEAD") != _out(path, "rev-parse", tracked):
            raise UpdateError(
                f"{branch} is ahead of {tracked}; push or drop those commits"
            )
    else:
        # Covered: test_checkout_moves_an_editable_checkout_to_the_newest_patched_branch
        # starts on patched/v1.0.0, so patched/v1.1.0 is created here.
        _out(path, "switch", "--quiet", "-c", branch, "--track", tracked)
    sync(path)
    return branch


def _update(args: argparse.Namespace, fork_url: str) -> int:
    """`update`: start, resume, drop from or abort a run, then finish it."""
    fork = args.fork
    if args.tag and args.at:
        raise UpdateError("name an upstream tag or --at <sha>, not both")
    if args.abort:
        abort(fork)
        return 0
    running = load_state(fork)
    if running is not None and args.no_push:
        if running["phase"] == "pushed":
            raise UpdateError(
                "the refs are already on the fork; run `update --continue` to "
                "open the pull request"
            )
        # Saved before the step runs: the step itself can stop on a conflict.
        running["push"] = False
        _save(fork, running)
    if args.drop:
        if not args.reason:
            raise UpdateError("--drop needs --reason")
        dropped = drop(fork, args.drop, args.reason)
        if dropped["previous"] is None:
            print("Recorded. Finish the first stack, then run `update --continue`.")
            return 0
    elif args.resume:
        resume(fork)
    else:
        state = begin(
            fork,
            fork_url=fork_url,
            upstream_url=UPSTREAM_URL,
            tag=args.tag,
            at=args.at,
            push=not args.no_push,
        )
        if state["previous"] is None:
            print(
                f"No patched branch exists yet. Build the first stack in "
                f"{state['worktree']}, then run `update --continue`."
            )
            return 0
        advance(fork)
    push = _require_state(fork).get("push", True)
    opener = open_pull_request(fork_url) if push else None
    state = finish(fork, push=push, gate=run_gate, open_pr=opener)
    outcome = "pushed" if push else "ready, unpushed"
    print(f"sync/{state['name']} is {outcome}.")
    return 0


def _pin(args: argparse.Namespace) -> int:
    """`pin`: move GE's three pin lines to a fork commit, relock, and print the
    breaking changes upstream added in between."""
    pin = harbor_fork_pin()
    assert pin.url is not None and pin.commit is not None
    remote = fork_remote(args.fork, pin.url)
    # Review note: the fetch is deliberate. A `patched/vX.Y.Z` branch stands on
    # upstream's tag of that name, and the fork fetch below needs the network
    # anyway; a wrong `upstream` URL is named.
    ensure_upstream(args.fork, UPSTREAM_URL)
    _out(args.fork, "fetch", "--quiet", remote)
    if args.commit is None:
        newest = newest_patched(args.fork, remote)
        if newest is None:
            raise UpdateError("the fork has no patched/* branch to pin")
        args.commit = newest[1]
    new = _out(args.fork, "rev-parse", f"{args.commit}^{{commit}}")
    if new == pin.commit:
        check = subprocess.run(["uv", "lock", "--check"], cwd=REPO_ROOT, check=False)
        if check.returncode != 0:
            _uv_lock(REPO_ROOT)
        print(f"GE already pins {new}.")
        return 0
    # Bases first: a commit on no patched/ branch is refused before any file moves.
    new_base = pinned_base(args.fork, remote, new)
    # A commit with neither trailers nor a registry row is refused here, by name.
    read_stack(args.fork, new_base, new)
    old_base = _out(args.fork, "merge-base", pin.commit, new_base)
    moved = move_pin(REPO_ROOT, url=pin.url, old=pin.commit, new=new, lock=_uv_lock)
    for path in moved:
        print(f"moved the pin in {path.relative_to(REPO_ROOT)}")
    print(
        f"\nUpstream moved {old_base[:12]} -> {new_base[:12]}. Breaking entries added:"
    )
    for entry in breaking_changes(args.fork, old_base, new_base) or ["(none)"]:
        print(f"- {entry}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run one subcommand; 2 means a patch conflicts."""
    parser = argparse.ArgumentParser(description=__doc__)
    fork = argparse.ArgumentParser(add_help=False)
    fork.add_argument("--fork", type=Path, default=DEFAULT_FORK)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", parents=[fork], help="is a newer release out?")
    update = commands.add_parser(
        "update", parents=[fork], help="re-patch the fork onto a release"
    )
    update.add_argument("tag", nargs="?", help="upstream tag; default the newest")
    update.add_argument("--at", help="an upstream commit instead of a tag")
    update.add_argument("--no-push", action="store_true", help="rehearse only")
    update.add_argument("--continue", dest="resume", action="store_true")
    update.add_argument("--drop", metavar="SLUG")
    update.add_argument("--reason")
    update.add_argument("--abort", action="store_true")
    pin = commands.add_parser(
        "pin", parents=[fork], help="move GE's pin to a fork commit"
    )
    pin.add_argument(
        "commit", nargs="?", help="a patched/* commit; default the newest tip"
    )
    move = commands.add_parser(
        "checkout", parents=[fork], help="move an editable Harbor checkout"
    )
    move.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    try:
        declared = harbor_fork_pin()
        assert declared.url is not None and declared.commit is not None
        if args.command == "status":
            found = status(
                args.fork,
                fork_url=declared.url,
                upstream_url=UPSTREAM_URL,
                pin_commit=declared.commit,
            )
            print(json.dumps(found, indent=2))
            return 0 if found["up_to_date"] and found["pin_current"] else 3
        if args.command == "update":
            return _update(args, declared.url)
        if args.command == "pin":
            return _pin(args)
        print(checkout(args.path, fork_url=declared.url, upstream_url=UPSTREAM_URL))
        return 0
    except Conflict as stopped:
        print(stopped, file=sys.stderr)
        return 2
    except (UpdateError, PinMismatch) as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as failed:
        command = " ".join(map(str, failed.cmd))
        print(f"refused: {command} exited {failed.returncode}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

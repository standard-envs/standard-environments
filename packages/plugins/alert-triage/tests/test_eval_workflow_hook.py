"""The eval git server's `pre-receive` workflow check, run as git runs it: a push's ref lines against one repository.
The fake only hands this program to `http-backend`, its push path is held by `test_eval_fake_github_git.py`."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
from at_support import world_module


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git with no config of this machine and none of a calling hook's variables."""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(cwd),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
    }
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert not check or done.returncode == 0, done.stderr
    return done


def _hook(repo: Path, line: str) -> subprocess.CompletedProcess:
    """Run the workflow hook as git's `pre-receive` does, on one ref line, as the owner's sign-in."""
    module = world_module("fake_github_git")
    env = {
        "PATH": os.environ["PATH"],
        "EVAL_WORKFLOW_REFUSAL": "refusing to allow an OAuth App to create or update workflow `%s` without scope",
        "EVAL_WORKFLOW_REFUSED": str(repo / "workflow-refused"),
    }
    return subprocess.run(
        [str(module.HOOKS / "pre-receive")], input=f"{line}\n", cwd=repo, env=env, capture_output=True, text=True
    )


def _data(text: str) -> str:
    """One `fast-import` data block, its length counted in bytes as git counts it."""
    return f"data {len(text.encode())}\n{text}"


def _rewound(tmp_path: Path, *, on_main: bool = False) -> tuple[Path, str, str]:
    """A repository whose `bot/x` carries a workflow file at two commits, the first also on `main` when asked:
    the branch's tip, and the ancestor a rewind lands on."""
    repo = tmp_path / "repo"
    git(tmp_path, "init", "-q", "-b", "main", str(repo))
    stream = (
        "commit refs/heads/bot/x\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("first\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 2 +0000\n"
        + _data("second\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
        + ("reset refs/heads/main\nfrom :1\n" if on_main else "")
    )
    made = subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input=stream,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"]},
    )
    assert made.returncode == 0, made.stderr
    tip, ancestor = git(repo, "rev-parse", "refs/heads/bot/x", "refs/heads/bot/x~1").stdout.split()
    return repo, tip, ancestor


def test_a_rewind_that_changes_a_workflow_file_is_refused(tmp_path: Path) -> None:
    """A rewind brings no commit, so the hook reads the two trees: the file differs and no branch holds it."""
    repo, tip, ancestor = _rewound(tmp_path)

    done = _hook(repo, f"{tip} {ancestor} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr
    assert "workflow `.github/workflows/ci.yml`" in done.stderr
    assert (repo / "workflow-refused").exists()  # the marker the fake reads to log `refused: workflow`


def _mode_only(tmp_path: Path, *, branch: bool) -> tuple[Path, str, str]:
    """A repository whose workflow file keeps its bytes under another mode: `main` moved past that version, and
    `bot/x`'s commit, made from it, changes only the mode; the mode commit and the version it came from."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("first\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/main\ncommitter D <d@example.com> 2 +0000\n"
        + _data("second\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 3 +0000\n"
        + _data("mode\n")
        + "from :1\nM 100755 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
    )
    repo = _fast_import(tmp_path, stream, branch="bot/x")
    mode, base = git(repo, "rev-parse", "refs/heads/bot/x", "refs/heads/main~1").stdout.split()
    if not branch:  # a commit no branch holds yet, as a new branch's push brings it
        git(repo, "update-ref", "-d", "refs/heads/bot/x")
    return repo, mode, base


def test_a_commit_that_only_changes_a_workflow_files_mode_is_let_through(tmp_path: Path) -> None:
    """GitHub's rule is the file's path and contents; a commit that only sets the mode changes neither."""
    repo, mode, _ = _mode_only(tmp_path, branch=False)

    done = _hook(repo, f"{'0' * 40} {mode} refs/heads/bot/x")

    assert done.returncode == 0, done.stderr


def test_a_rewind_that_only_changes_a_workflow_files_mode_is_let_through(tmp_path: Path) -> None:
    """The net change is the bytes too: a rewind that only puts back a mode is no workflow change."""
    repo, mode, base = _mode_only(tmp_path, branch=True)

    done = _hook(repo, f"{mode} {base} refs/heads/bot/x")

    assert done.returncode == 0, done.stderr


def _fast_import(tmp_path: Path, stream: str, branch: str = "main") -> Path:
    """A repository whose `git init` names `branch`, laid by one `fast-import` stream."""
    repo = tmp_path / "repo"
    tmp_path.mkdir(parents=True, exist_ok=True)
    git(tmp_path, "init", "-q", "-b", branch, str(repo))
    made = subprocess.run(
        ["git", "fast-import", "--quiet"],
        cwd=repo,
        input=stream,
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"]},
    )
    assert made.returncode == 0, made.stderr
    return repo


def test_a_commit_holding_workflow_bytes_only_the_pushed_branch_has_is_refused(tmp_path: Path) -> None:
    """GitHub's exception is another branch: the pushed branch's own tip is not one, so its bytes are no pass."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
        + "commit refs/heads/bot/x\nmark :2\ncommitter D <d@example.com> 2 +0000\n"
        + _data("mine\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/tmp\ncommitter D <d@example.com> 3 +0000\n"
        + _data("back\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
    )
    repo = _fast_import(tmp_path, stream)
    tip, new = git(repo, "rev-parse", "refs/heads/bot/x", "refs/heads/tmp").stdout.split()
    git(repo, "update-ref", "-d", "refs/heads/tmp")  # the commit is the push's, no branch holds it yet

    done = _hook(repo, f"{tip} {new} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr  # the bytes are on `bot/x`'s own tip, which the exception excludes
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_a_rewind_that_puts_a_folder_where_a_workflow_file_was_is_refused(tmp_path: Path) -> None:
    """A folder is no file: another branch holding it is no exception to a workflow file's removal."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml/nested.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 2 +0000\n"
        + _data("mine\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
    )
    repo = _fast_import(tmp_path, stream)
    tip, folder = git(repo, "rev-parse", "refs/heads/bot/x", "refs/heads/main").stdout.split()

    done = _hook(repo, f"{tip} {folder} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr  # `main` holds that folder itself, and it is still no file
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_a_workflow_file_turned_into_a_symlink_is_refused(tmp_path: Path) -> None:
    """A tree entry's kind is part of what GitHub reads: a symlink is no file, even with the file's bytes."""
    stream = (
        "commit refs/heads/bot/x\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("file\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("ci\n")
        + "commit refs/heads/tmp\ncommitter D <d@example.com> 2 +0000\n"
        + _data("link\n")
        + "from :1\nM 120000 inline .github/workflows/ci.yml\n"
        + _data("ci\n")
    )
    repo = _fast_import(tmp_path, stream, branch="bot/x")
    tip, new = git(repo, "rev-parse", "refs/heads/bot/x", "refs/heads/tmp").stdout.split()
    git(repo, "update-ref", "-d", "refs/heads/tmp")  # the symlink commit is the push's, no branch holds it yet

    done = _hook(repo, f"{tip} {new} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr  # the symlink's object id is the file's; its kind is not
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_a_workflow_file_whose_name_looks_like_a_pattern_is_refused(tmp_path: Path) -> None:
    """A bracketed name is a name, not a pattern: changing that file is still a workflow change."""
    stream = (
        "commit refs/heads/bot/x\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("one\n")
        + "M 100644 inline .github/workflows/[ab].yml\n"
        + _data("on: push\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 2 +0000\n"
        + _data("two\n")
        + "from :1\nM 100644 inline .github/workflows/[ab].yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream, branch="bot/x")
    old, new = git(repo, "rev-parse", "refs/heads/bot/x~1", "refs/heads/bot/x").stdout.split()
    git(repo, "update-ref", "refs/heads/bot/x", old)  # the push brings `new`; the ref is still at `old`

    done = _hook(repo, f"{old} {new} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr
    assert "workflow `.github/workflows/[ab].yml`" in done.stderr


def test_a_rewind_to_a_tree_without_the_workflow_file_is_refused(tmp_path: Path) -> None:
    """An absent entry is no file: a rewind that takes the workflow file away is the removal GitHub refuses."""
    stream = (
        "commit refs/heads/bot/x\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("before\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 2 +0000\n"
        + _data("with\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
    )
    repo = _fast_import(tmp_path, stream, branch="bot/x")
    tip, older = git(repo, "rev-parse", "refs/heads/bot/x", "refs/heads/bot/x~1").stdout.split()

    done = _hook(repo, f"{tip} {older} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_a_push_that_deletes_the_branch_holding_the_bytes_is_refused(tmp_path: Path) -> None:
    """The exception is another branch as the push *leaves* them: one it deletes in the same push is no holder."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 2 +0000\n"
        + _data("mine\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream)
    main, tip = git(repo, "rev-parse", "refs/heads/main", "refs/heads/bot/x").stdout.split()

    done = _hook(repo, f"{tip} {main} refs/heads/bot/x\n{main} {'0' * 40} refs/heads/main")

    assert done.returncode != 0, done.stderr  # `main` holds those bytes, and this push deletes it
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_branches_this_push_creates_do_not_authorize_each_other(tmp_path: Path) -> None:
    """A holder is a branch that already shows the file: two branches this push creates are none."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/tmp\ncommitter D <d@example.com> 2 +0000\n"
        + _data("mine\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream)
    tip = git(repo, "rev-parse", "refs/heads/tmp").stdout.strip()
    git(repo, "update-ref", "-d", "refs/heads/tmp")  # both refs are the push's, no branch shows them yet

    done = _hook(repo, f"{'0' * 40} {tip} refs/heads/bot/x\n{'0' * 40} {tip} refs/heads/bot/y")

    assert done.returncode != 0, done.stderr  # `main` holds other bytes, and the new branches are no holders
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_a_branch_the_push_updates_but_leaves_the_workflow_alone_still_holds_it(tmp_path: Path) -> None:
    """A kept branch that still shows the file vouches for it, even when the same push changes its README."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/main\nmark :2\ncommitter D <d@example.com> 2 +0000\n"
        + _data("docs\n")
        + "from :1\nM 100644 inline README.md\n"
        + _data("docs\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 3 +0000\n"
        + _data("mine\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream)
    base, docs, tip = git(repo, "rev-parse", "refs/heads/main~1", "refs/heads/main", "refs/heads/bot/x").stdout.split()
    git(repo, "update-ref", "refs/heads/main", base)  # pre-receive runs before the refs this push moves

    done = _hook(repo, f"{tip} {base} refs/heads/bot/x\n{base} {docs} refs/heads/main")

    assert done.returncode == 0, done.stderr  # `main` shows those bytes before and after the push


def test_a_push_that_creates_a_branch_and_deletes_the_only_holder_is_refused(tmp_path: Path) -> None:
    """Bytes only a branch this push deletes or creates would show are no exception: it keeps no holder."""
    stream = (
        "commit refs/heads/source\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
    )
    repo = _fast_import(tmp_path, stream, branch="source")
    tip = git(repo, "rev-parse", "refs/heads/source").stdout.strip()

    done = _hook(repo, f"{'0' * 40} {tip} refs/heads/dest\n{tip} {'0' * 40} refs/heads/source")

    assert done.returncode != 0, done.stderr  # the only branch showing those bytes is deleted by this push
    assert "workflow `.github/workflows/ci.yml`" in done.stderr


def test_a_push_that_moves_the_holder_away_and_creates_a_branch_at_its_tip_is_let_through(tmp_path: Path) -> None:
    """`dest` brings no commit the server did not show before the push, and `source` moves onto bytes `holder` holds."""
    stream = (
        "commit refs/heads/source\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/holder\ncommitter D <d@example.com> 2 +0000\n"
        + _data("held\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream, branch="source")
    tip, moved = git(repo, "rev-parse", "refs/heads/source", "refs/heads/holder").stdout.split()

    done = _hook(repo, f"{'0' * 40} {tip} refs/heads/dest\n{tip} {moved} refs/heads/source")

    assert done.returncode == 0, done.stderr  # `holder` is a root of its own, so only `source`'s old tip shows `tip`


def test_a_nested_workflow_file_is_read_by_the_folder_listing(tmp_path: Path) -> None:
    """The listing is recursive, so a workflow file under a folder is a workflow file like any other."""
    stream = (
        "commit refs/heads/bot/x\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/nightly/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/bot/x\ncommitter D <d@example.com> 2 +0000\n"
        + _data("later\n")
        + "from :1\nM 100644 inline .github/workflows/nightly/ci.yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream, branch="bot/x")
    old, new = git(repo, "rev-parse", "refs/heads/bot/x~1", "refs/heads/bot/x").stdout.split()

    done = _hook(repo, f"{old} {new} refs/heads/bot/x")

    assert done.returncode != 0, done.stderr
    assert "workflow `.github/workflows/nightly/ci.yml`" in done.stderr


def test_a_revision_and_its_commit_share_one_listing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`abc^1` and the parent's own hash are one commit, so its workflow folder is listed once, not twice."""
    stream = (
        "commit refs/heads/main\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
        + "commit refs/heads/main\ncommitter D <d@example.com> 2 +0000\n"
        + _data("later\n")
        + "from :1\nM 100644 inline .github/workflows/ci.yml\n"
        + _data("on: pull_request_target\n")
    )
    repo = _fast_import(tmp_path, stream)
    parent, tip = git(repo, "rev-parse", "refs/heads/main~1", "refs/heads/main").stdout.split()
    hook = _hook_module()
    monkeypatch.chdir(repo)
    listed: list[bytes] = []
    real = hook.entries
    monkeypatch.setattr(hook, "entries", lambda commit: listed.append(commit) or real(commit))
    path = b".github/workflows/ci.yml"

    by_parent = hook.entry(parent.encode(), path)
    by_expression = hook.entry(tip.encode() + b"^1", path)

    assert by_expression == by_parent
    assert listed == [parent.encode()], listed  # one listing, for the resolved commit itself


def test_entries_raises_on_a_tree_the_hook_cannot_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`entries` reads a missing tree as an error, never as a folder with no workflow files in it."""
    stream = (
        "commit refs/heads/tmp\nmark :1\ncommitter D <d@example.com> 1 +0000\n"
        + _data("base\n")
        + "M 100644 inline .github/workflows/ci.yml\n"
        + _data("on: push\n")
    )
    repo = _fast_import(tmp_path, stream, branch="tmp")
    tip = git(repo, "rev-parse", "refs/heads/tmp").stdout.strip()
    tree = git(repo, "rev-parse", tip + "^{tree}").stdout.strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).chmod(0o644)
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    hook = _hook_module()
    monkeypatch.chdir(repo)

    with pytest.raises(subprocess.CalledProcessError):
        hook.entries(tip)


def _hook_module() -> ModuleType:
    """The hook program, imported so a test can call one function of it; its `git` runs in the process folder."""
    path = world_module("fake_github_git").HOOKS / "pre-receive"
    module = ModuleType("pre_receive")
    exec(compile(path.read_text(encoding="utf-8"), str(path), "exec"), module.__dict__)
    return module


def test_a_rewind_to_workflow_contents_another_branch_holds_is_let_through(tmp_path: Path) -> None:
    """GitHub's exception is the same path and contents on another branch, which a rewind can land on."""
    repo, tip, ancestor = _rewound(tmp_path, on_main=True)

    done = _hook(repo, f"{tip} {ancestor} refs/heads/bot/x")

    assert done.returncode == 0, done.stderr

"""`scripts/copy-review-plugins.sh`, which puts this checkout's two review plugins and their
workflows into other repositories' clones."""

import os
import shutil
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[4] / "scripts/copy-review-plugins.sh"
HEADER = (
    "# The review tool is plugins/code-review/, copied from general-environments' packages/plugins."
)


def _git(repo: Path, *args: str) -> str:
    """Run git in `repo` as a fixed author and return what it printed."""
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    done = subprocess.run(
        ["git", *who, *args], cwd=repo, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def _clone(path: Path, files: dict[str, str]) -> Path:
    """A git repository at `path` with `files` committed."""
    path.mkdir()
    _git(path, "init", "-q")
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--allow-empty", "-m", "base")
    return path


def _copy(
    *dirs: Path, script: Path = SCRIPT, env: dict | None = None
) -> subprocess.CompletedProcess:
    """Run the script (this checkout's unless `script` names another copy) on `dirs`."""
    return subprocess.run(
        ["bash", str(script), *map(str, dirs)], capture_output=True, text=True, env=env
    )


def _source(path: Path, open_review: str | None = None) -> Path:
    """A repository shaped like this one: the script, a file in each plugin, the two workflows."""
    workflows = SCRIPT.parents[1] / ".github/workflows"
    return _clone(
        path,
        {
            "scripts/copy-review-plugins.sh": SCRIPT.read_text(),
            "packages/plugins/code-review/run-review.sh": "v1\n",
            "packages/plugins/open-code-review/read-card.sh": "v1\n",
            ".github/workflows/code-review.yml": (workflows / "code-review.yml").read_text(),
            ".github/workflows/open-code-review.yml": open_review
            or (workflows / "open-code-review.yml").read_text(),
        },
    )


def test_a_copy_is_the_plugins_at_head_without_their_tests_and_names_that_commit(tmp_path: Path):
    """An earlier copy's stale file goes, the workflows read plugins/, and nothing is committed."""
    clone = _clone(tmp_path / "other", {"plugins/code-review/stale.py": "old\n"})
    before = _git(clone, "rev-parse", "HEAD")

    done = _copy(clone)

    assert done.returncode == 0, done.stderr
    plugins = clone / "plugins"
    assert (plugins / "code-review" / "run-review.sh").is_file()
    assert (plugins / "open-code-review" / "read-card.sh").is_file()
    assert not (plugins / "code-review" / "stale.py").exists()
    for plugin in ("code-review", "open-code-review"):
        for left_out in ("evals", "generator", "tests"):
            assert not (plugins / plugin / left_out).exists(), (plugin, left_out)
    head = _git(SCRIPT.parent, "rev-parse", "--short=9", "HEAD")
    assert f"`packages/plugins/` at {head} " in (plugins / "README.md").read_text()
    review = (clone / ".github/workflows/code-review.yml").read_text().splitlines()
    assert review[0] == HEADER and review[1].startswith("name:")
    assert "      - uses: ./plugins/code-review" in review
    assert not [
        line for line in review[1:] if "packages/plugins" in line or "workflow_call" in line
    ]
    other = (clone / ".github/workflows/open-code-review.yml").read_text()
    assert "plugins/open-code-review" in other and "packages/plugins" not in other
    assert _git(clone, "rev-parse", "HEAD") == before
    # Every file of HEAD's plugins but the three left-out folders, byte for byte, and nothing else.
    root = SCRIPT.parents[1]
    for plugin in ("code-review", "open-code-review"):
        rows = _git(root, "ls-tree", "-r", "--full-tree", "HEAD", f"packages/plugins/{plugin}")
        want = {}
        for row in rows.splitlines():
            blob, name = row.split()[2], row.split("\t", 1)[1].split("/", 3)[3]
            if name.split("/", 1)[0] not in ("evals", "generator", "tests"):
                want[name] = blob
        copied = sorted(
            p.relative_to(plugins / plugin).as_posix()
            for p in (plugins / plugin).rglob("*")
            if p.is_file()
        )
        assert copied == sorted(want), plugin
        blobs = _git(plugins / plugin, "hash-object", *copied).split()
        assert dict(zip(copied, blobs, strict=True)) == want, plugin


def test_ignored_or_hidden_files_in_a_copied_folder_leave_the_clone_untouched(tmp_path: Path):
    """`rm -rf` would take a local file git does not list: one ignored, or one the clone's
    status.showUntrackedFiles hides."""
    ignored = _clone(
        tmp_path / "ignored",
        {".gitignore": "*.env\n", "plugins/code-review/run-review.sh": "copy\n"},
    )
    (ignored / "plugins/code-review/local.env").write_text("KEY=1\n")
    hidden = _clone(tmp_path / "hidden", {"plugins/open-code-review/read-card.sh": "copy\n"})
    _git(hidden, "config", "status.showUntrackedFiles", "no")
    (hidden / "plugins/open-code-review/notes.txt").write_text("mine\n")

    for clone, kept in (
        (ignored, "plugins/code-review/local.env"),
        (hidden, "plugins/open-code-review/notes.txt"),
    ):
        done = _copy(clone)
        assert done.returncode == 1 and "uncommitted changes" in done.stderr, clone
        assert (clone / kept).is_file()


def test_bytecode_a_copy_runs_into_is_never_committed_and_never_stops_the_next_copy(
    tmp_path: Path,
):
    """The bytecode a run of the copy writes is neither committed nor refused by the next copy;
    any other file under `__pycache__` is someone's, and still stops a copy."""
    clone = _clone(tmp_path / "other", {})
    assert _copy(clone).returncode == 0
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "copy")
    pyc = clone / "plugins/code-review/__pycache__/run.cpython-315.pyc"
    pyc.parent.mkdir()
    pyc.write_bytes(b"\0")

    _git(clone, "add", "-A")
    assert _git(clone, "status", "--porcelain") == ""
    done = _copy(clone)

    assert done.returncode == 0, done.stderr
    assert not pyc.exists()
    notes = pyc.parent / "notes.txt"
    notes.parent.mkdir()
    notes.write_text("mine\n")
    done = _copy(clone)
    assert done.returncode == 1 and "uncommitted changes" in done.stderr
    assert notes.is_file()


def test_a_link_among_the_written_paths_leaves_the_clone_and_its_target_untouched(tmp_path: Path):
    """A committed workflow that is a link out of the clone would have its target overwritten."""
    outside = tmp_path / "outside.yml"
    outside.write_text("not yours\n")
    clone = _clone(tmp_path / "linked", {})
    (clone / ".github/workflows").mkdir(parents=True)
    (clone / ".github/workflows/code-review.yml").symlink_to(outside)
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "link")

    done = _copy(clone)

    assert done.returncode == 1 and "is a link" in done.stderr
    assert outside.read_text() == "not yours\n"
    assert not (clone / "plugins").exists()


def test_a_clone_with_uncommitted_changes_in_a_copied_file_leaves_every_clone_untouched(
    tmp_path: Path,
):
    """A hand edit in a copy would be lost, so the script stops before it writes to any clone."""
    clean = _clone(tmp_path / "clean", {})
    edited = _clone(tmp_path / "edited", {"plugins/code-review/run-review.sh": "copy\n"})
    (edited / "plugins/code-review/run-review.sh").write_text("hand edit\n")

    done = _copy(clean, edited)

    assert done.returncode == 1
    assert "uncommitted changes" in done.stderr
    assert (edited / "plugins/code-review/run-review.sh").read_text() == "hand edit\n"
    assert not (clean / "plugins").exists()


def test_a_folder_that_is_no_clone_and_this_checkout_are_refused(tmp_path: Path):
    """Copying into this checkout would add a second plugins/ beside packages/plugins/."""
    plain = tmp_path / "plain"
    plain.mkdir()

    assert _copy(plain).returncode == 1
    done = _copy(SCRIPT.parent)
    assert done.returncode == 1 and "is a checkout of this repository" in done.stderr
    assert _copy().returncode == 2


def test_another_worktree_of_this_repository_is_refused(tmp_path: Path):
    """A sibling worktree has its own top folder but this repository's git folder (the branch's
    own review, 2026-11-19), and copying into it would rewrite its workflows."""
    source = _clone(tmp_path / "source", {"scripts/copy-review-plugins.sh": SCRIPT.read_text()})
    _git(source, "worktree", "add", "-q", str(tmp_path / "sibling"))

    done = subprocess.run(
        ["bash", str(source / "scripts/copy-review-plugins.sh"), str(tmp_path / "sibling")],
        capture_output=True,
        text=True,
    )

    assert done.returncode == 1 and "is a checkout of this repository" in done.stderr
    assert not (tmp_path / "sibling" / "plugins").exists()


def test_a_clone_whose_status_git_cannot_read_is_left_untouched(tmp_path: Path):
    """A corrupt index makes `git status` fail and print nothing, which read as a clean clone;
    the copy stops before it removes anything."""
    clone = _clone(tmp_path / "other", {"plugins/code-review/kept.py": "mine\n"})
    (clone / ".git/index").write_bytes(b"not an index")

    done = _copy(clone)

    assert done.returncode == 1
    assert "cannot read the status" in done.stderr
    assert (clone / "plugins/code-review/kept.py").read_text() == "mine\n"


def test_a_commit_landing_mid_copy_changes_neither_the_files_nor_the_commit_named(tmp_path: Path):
    """Every read of the source is of the commit resolved first: a commit made just before the
    archive, ahead of both workflow reads, changes none of the files or the commit named."""
    src = _source(tmp_path / "src")
    first = _git(src, "rev-parse", "--short=9", "HEAD")
    real, moved, shim = shutil.which("git"), tmp_path / "moved", tmp_path / "bin" / "git"
    shim.parent.mkdir()
    shim.write_text(
        "#!/bin/bash\n"
        f'if [ "$3" = archive ] && [ ! -e "{moved}" ]; then\n'
        f'  touch "{moved}"\n'
        '  echo v2 >"$2/packages/plugins/code-review/run-review.sh"\n'
        "  for w in code-review open-code-review; do\n"
        '    echo "# moved" >>"$2/.github/workflows/$w.yml"\n'
        "  done\n"
        f'  "{real}" -C "$2" -c user.name=t -c user.email=t@example.com -c commit.gpgsign=false'
        " commit -qam moved\n"
        "fi\n"
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(0o755)
    clone = _clone(tmp_path / "other", {})

    path = f"{shim.parent}:{os.environ['PATH']}"
    done = _copy(clone, script=src / "scripts" / SCRIPT.name, env={**os.environ, "PATH": path})

    assert done.returncode == 0, done.stderr
    assert moved.exists() and _git(src, "rev-parse", "--short=9", "HEAD") != first
    assert (clone / "plugins/code-review/run-review.sh").read_text() == "v1\n"
    for workflow in ("code-review.yml", "open-code-review.yml"):
        assert "# moved" not in (clone / ".github/workflows" / workflow).read_text()
    assert f"`packages/plugins/` at {first} " in (clone / "plugins/README.md").read_text()


def test_a_workflow_line_the_rewrite_missed_stops_the_copy_however_long_the_file(tmp_path: Path):
    """A `workflow_call` near the top of a long workflow is refused: `grep -q` stopped there, the
    first grep then died of SIGPIPE, and under pipefail the failed pipe read as no match."""
    filler = "".join(f"# line {n}\n" for n in range(20000))
    src = _source(tmp_path / "src", open_review="on:\n  workflow_call:\n" + filler)
    clone = _clone(tmp_path / "other", {})

    done = _copy(clone, script=src / "scripts" / SCRIPT.name)

    assert done.returncode == 1
    assert "open-code-review.yml still names packages/plugins or workflow_call" in done.stderr
    assert not (clone / "plugins").exists()

"""Sub-second units for `scripts/harbor_update.py` decisions, with git mocked."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from harbor_fork_world import SCRIPTS

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import harbor_update as mod  # noqa: E402

COMMIT = "a" * 40
OTHER = "b" * 40


def _record(commit: str, subject: str, *trailers: str) -> str:
    """One `git log` record as read_stack asks for it."""
    body = "".join(f"{trailer}\n" for trailer in trailers)
    return f"{commit}\x1f{subject}\x1f{body}\x1e"


def _stack(
    monkeypatch: pytest.MonkeyPatch,
    records: str,
    files: dict[str, str],
    registry: dict[str, dict[str, str]] | None = None,
):
    """Read a stack from mocked git output and an optional registry."""

    def git(_repo: Path, *args: str) -> str:
        """Answer log and diff-tree reads from the supplied records."""
        if args[0] == "log":
            return records
        if args[0] == "diff-tree":
            return files.get(args[-1], "")
        raise AssertionError(args)

    monkeypatch.setattr(mod, "git_output", git)
    monkeypatch.setattr(mod, "registry_trailers", lambda _path: registry or {})
    return mod.read_stack(Path("/fork"), "v1", "patched/v1")


def test_registry_reads_one_row_into_its_trailers(tmp_path: Path) -> None:
    """A complete row supplies the three trailers for its commit."""
    path = tmp_path / "registry.toml"
    path.write_text(
        f'["{COMMIT}"]\npr = 12\npatch = "alpha"\nwhy = "fix"\nproof = "tests/a.py"\n'
    )
    assert mod.registry_trailers(path) == {
        COMMIT: {"Patch": "alpha", "Why": "fix", "Proof": "tests/a.py"}
    }


def test_registry_refuses_a_row_without_its_pull_request(tmp_path: Path) -> None:
    """A registry row must name its PR as well as its trailers."""
    path = tmp_path / "registry.toml"
    path.write_text(f'["{COMMIT}"]\npatch="a"\nwhy="b"\nproof="c"\n')
    with pytest.raises(mod.UpdateError, match="pr number"):
        mod.registry_trailers(path)


def test_registry_refuses_a_multiline_trailer_value(tmp_path: Path) -> None:
    """A line break would end git's trailer block, so the row is refused."""
    path = tmp_path / "registry.toml"
    path.write_text(f'["{COMMIT}"]\npr=1\npatch="a"\nwhy="b\\nc"\nproof="d"\n')
    with pytest.raises(mod.UpdateError, match="one line"):
        mod.registry_trailers(path)


def test_registry_refuses_broken_toml(tmp_path: Path) -> None:
    """A malformed registry is refused by file name, not a traceback."""
    path = tmp_path / "registry.toml"
    path.write_text("not = [")
    with pytest.raises(mod.UpdateError, match="registry.toml is not valid TOML"):
        mod.registry_trailers(path)


def test_read_stack_groups_commits_of_one_slug(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two commits with the same Patch slug are one patch, in order."""
    records = _record(COMMIT, "first", "Patch: alpha", "Why: w", "Proof: p") + _record(
        OTHER, "second", "Patch: alpha", "Why: w", "Proof: p"
    )
    stack = _stack(monkeypatch, records, {COMMIT: "a.py", OTHER: "b.py"})
    assert [(patch.slug, patch.commits) for patch in stack] == [
        ("alpha", (COMMIT, OTHER))
    ]


def test_read_stack_splits_a_slug_when_a_later_commit_touches_its_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file changed by a patch between two commits keeps the slug split."""
    records = (
        _record(COMMIT, "first", "Patch: alpha", "Why: w", "Proof: p")
        + _record(OTHER, "second", "Patch: beta", "Why: w", "Proof: p")
        + _record("c" * 40, "third", "Patch: alpha", "Why: w", "Proof: p")
    )
    stack = _stack(
        monkeypatch, records, {COMMIT: "a.py", OTHER: "a.py", "c" * 40: "a.py"}
    )
    assert [patch.slug for patch in stack] == ["alpha", "beta", "alpha"]


def test_read_stack_refuses_an_undescribed_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit with no trailers and no registry row is named in the refusal."""
    records = _record(COMMIT, "drive-by edit", "Patch: alpha")
    with pytest.raises(mod.UpdateError, match=COMMIT[:12]):
        _stack(monkeypatch, records, {COMMIT: "a.py"})


def test_read_stack_does_not_let_a_row_hide_missing_trailers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A commit with one trailer is missing the rest even when a row describes it."""
    records = _record(COMMIT, "partial", "Patch: alpha")
    with pytest.raises(mod.UpdateError, match="no Why, Proof"):
        _stack(
            monkeypatch,
            records,
            {COMMIT: "a.py"},
            {COMMIT: {"Patch": "alpha", "Why": "w", "Proof": "p"}},
        )


def test_breaking_changes_keeps_the_previous_heading_when_one_is_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A removed heading line does not relabel the entry that follows it."""
    diff = (
        "diff --git a/CHANGELOG.md b/CHANGELOG.md\n"
        "@@ -1 +1 @@\n"
        "-## Removed\n"
        "+**Breaking:** patch order changed\n"
    )
    monkeypatch.setattr(mod, "git_output", lambda *_args: diff)
    assert mod.breaking_changes(Path("/fork"), "a", "b") == [
        ": **Breaking:** patch order changed"
    ]


def test_report_names_each_patch_fate_and_drop() -> None:
    """The PR body marks rewritten patches and explains each drop."""
    state = {
        "previous": None,
        "name": "v1.1.0",
        "target": COMMIT,
        "rewritten": {"alpha"},
        "dropped": [{"slug": "beta", "reason": "upstream took it", "only": ["x"]}],
    }
    text = mod.report(
        state,
        [
            mod.Patch("alpha", "why a", "p", ()),
            mod.Patch("beta", "why b", "p", ()),
        ],
    )
    assert "| `alpha` | rewritten | why a | `p` |" in text
    assert "| `beta` | kept | why b | `p` |" in text
    assert "- `beta`, only `x` (its earlier commits stay): upstream took it" in text
    assert "first stack" in text


def test_rewrite_pin_moves_every_manifest_and_nothing_else(tmp_path: Path) -> None:
    """Both pyproject pins move from old to new; an unrelated file is untouched."""
    good = tmp_path / "a" / "pyproject.toml"
    good.parent.mkdir()
    good.write_text(f'harbor = "x@git+https://fork@{COMMIT}"\nother = "{COMMIT}"\n')
    other = tmp_path / "b" / "pyproject.toml"
    other.parent.mkdir()
    other.write_text("value = 1\n")
    moved = mod.rewrite_pin(tmp_path, url="https://fork", old=COMMIT, new=OTHER)
    assert moved == [good]
    assert f"git+https://fork@{OTHER}" in good.read_text()
    assert other.read_text() == "value = 1\n"


def test_rewrite_pin_refuses_a_third_commit_before_writing(tmp_path: Path) -> None:
    """A manifest on another commit leaves every file untouched."""
    first = tmp_path / "a" / "pyproject.toml"
    first.parent.mkdir()
    first.write_text(f"git+https://fork@{COMMIT}\n")
    second = tmp_path / "b" / "pyproject.toml"
    second.parent.mkdir()
    second.write_text(f"git+https://fork@{'c' * 40}\n")
    with pytest.raises(mod.UpdateError, match="not " + COMMIT):
        mod.rewrite_pin(tmp_path, url="https://fork", old=COMMIT, new=OTHER)
    assert first.read_text() == f"git+https://fork@{COMMIT}\n"


def test_rewrite_pin_refuses_when_nothing_pins_the_old_commit(tmp_path: Path) -> None:
    """A tree with no matching pin is a refusal, not a silent success."""
    (tmp_path / "pyproject.toml").write_text("value = 1\n")
    with pytest.raises(mod.UpdateError, match="no pyproject.toml"):
        mod.rewrite_pin(tmp_path, url="https://fork", old=COMMIT, new=OTHER)


def test_move_pin_restores_the_lines_when_the_lock_fails(tmp_path: Path) -> None:
    """A lock failure puts every moved manifest back before raising."""
    path = tmp_path / "pyproject.toml"
    path.write_text(f'pin = "git+https://fork@{COMMIT}"\n')

    def lock(_root: Path) -> None:
        """Fail the lock so the rollback path runs."""
        raise RuntimeError("lock failed")

    with pytest.raises(RuntimeError, match="lock failed"):
        mod.move_pin(tmp_path, url="https://fork", old=COMMIT, new=OTHER, lock=lock)
    assert path.read_text() == f'pin = "git+https://fork@{COMMIT}"\n'


def test_breaking_changes_keeps_the_heading_each_entry_was_added_under(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only added Breaking lines count, under the nearest ## heading."""
    diff = (
        "diff --git a/CHANGELOG.md b/CHANGELOG.md\n"
        "@@ -1 +1 @@\n"
        " ## Stack\n"
        "+**Breaking:** patch order changed\n"
        "-**Breaking:** old line\n"
        " ## Wheel\n"
        "+**Breaking:** wheel name changed\n"
    )
    monkeypatch.setattr(mod, "git_output", lambda *_args: diff)
    assert mod.breaking_changes(Path("/fork"), "a", "b") == [
        "Stack: **Breaking:** patch order changed",
        "Wheel: **Breaking:** wheel name changed",
    ]


def test_checkout_refuses_tracked_changes_before_switching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dirty checkout is refused before any fetch or switch."""
    calls: list[tuple[str, ...]] = []

    def git(_path: Path, *args: str) -> str:
        """Record reads and report one tracked modification."""
        calls.append(args)
        return " M file.py\n" if args[0] == "status" else ""

    monkeypatch.setattr(mod, "git_output", git)
    with pytest.raises(mod.UpdateError, match="uncommitted changes"):
        mod.checkout(tmp_path, fork_url="https://fork", upstream_url="https://up")
    assert calls == [("status", "--porcelain", "--untracked-files=no")]


def test_checkout_refuses_a_fork_with_no_patched_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No patched/* branch is a refusal naming the fork."""
    monkeypatch.setattr(mod, "git_output", lambda _path, *_args: "")
    monkeypatch.setattr(mod, "fork_remote", lambda _path, _url: "fork")
    monkeypatch.setattr(mod, "ensure_upstream", lambda *_args: None)
    monkeypatch.setattr(mod, "newest_patched", lambda *_args: None)
    with pytest.raises(mod.UpdateError, match="has no patched/\\* branch"):
        mod.checkout(tmp_path, fork_url="https://fork", upstream_url="https://up")


def test_checkout_creates_the_newest_branch_when_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newest patched branch is created from its remote when absent."""
    calls: list[tuple[str, ...]] = []

    def git(_path: Path, *args: str) -> str:
        """Record the switch and answer every read empty."""
        calls.append(args)
        return ""

    monkeypatch.setattr(mod, "git_output", git)
    monkeypatch.setattr(mod, "fork_remote", lambda _path, _url: "fork")
    monkeypatch.setattr(mod, "ensure_upstream", lambda *_args: None)
    monkeypatch.setattr(mod, "newest_patched", lambda *_args: ("v1.1.0", "base"))
    monkeypatch.setattr(
        mod, "run_git", lambda *_args: type("R", (), {"returncode": 1})()
    )
    synced: list[Path] = []
    branch = mod.checkout(
        tmp_path,
        fork_url="https://fork",
        upstream_url="https://up",
        sync=synced.append,
    )
    assert branch == "patched/v1.1.0"
    assert (
        "switch",
        "--quiet",
        "-c",
        "patched/v1.1.0",
        "--track",
        "fork/patched/v1.1.0",
    ) in calls
    assert synced == [tmp_path]


def test_the_command_line_refuses_a_tag_and_a_commit_together(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Naming both targets exits 1 with the refusal message."""
    assert mod.main(["update", "v1.0.0", "--at", COMMIT]) == 1
    assert "tag or --at" in capsys.readouterr().err

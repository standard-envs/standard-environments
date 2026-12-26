"""A task's publishable files, chosen as pinned Harbor's `Packager.collect_files` does
without importing Harbor; `tests/test_publishable_files.py` holds the two in parity."""

# Review shown invalid: Harbor moves only with `uv.lock`, and every
# `uv.lock` change runs the parity test through the hook's `HARBOR_READERS`; calling
# Harbor's `Packager` where importable would give a checkout and a wheel two selectors.

from __future__ import annotations

from pathlib import Path

from pathspec import GitIgnoreSpec, PathSpec

from ge_cli_core.task_path import TaskPath

#: Harbor's `DEFAULT_IGNORES`, applied when the task has no `.gitignore`.
_DEFAULT_IGNORES = ("__pycache__/", "*.pyc", ".DS_Store", "*.swp", "*.swo", "*~")
#: The single files Harbor publishes from a task's root.
ROOT_FILES = ("task.toml", "instruction.md", "README.md", "trajectory.json")
_CONTENT_DIRS = ("environment", "tests", "solution", "steps")
_HARBORIGNORE = ".harborignore"
#: The folders whose `.harborignore` rules are read, as Harbor's `_IGNORE_SCOPES`.
_IGNORE_SCOPES = GitIgnoreSpec.from_lines(
    ("/tests/", "/solution/", "/steps/*/tests/", "/steps/*/solution/")
)


class HarborIgnore[P: TaskPath]:
    """Inherited `.harborignore` rules for one task's test and solution folders."""

    def __init__(self, root: P) -> None:
        """Start with no rules read for the resolved task *root*."""
        self.root = root
        self.rules: dict[P, GitIgnoreSpec] = {}

    def _in_scope(self, path: P, suffix: str) -> bool:
        """Whether rules apply at *path*, a folder when *suffix* is `/`."""
        relative = path.relative_to(self.root).as_posix()
        return _IGNORE_SCOPES.match_file(relative + suffix)

    def _rules_at(self, directory: P) -> GitIgnoreSpec:
        """*directory*'s own rules, read once; a rules link out of the task fails."""
        if directory not in self.rules:
            path = directory / _HARBORIGNORE
            if not path.resolve().is_relative_to(self.root):
                raise ValueError(f"Input paths must stay within the task: {path}")
            if (path.exists() or path.is_symlink()) and not path.is_file():
                raise ValueError(f"Ignore rules must be a regular file: {path}")
            lines = path.read_text().splitlines() if path.exists() else []
            self.rules[directory] = GitIgnoreSpec.from_lines(lines)
        return self.rules[directory]

    def _matches(self, path: P) -> bool:
        """Whether a scoped ancestor's rule ignores *path* or a folder above it; a
        nearer folder's rule overrides a farther one's."""
        if path.name == _HARBORIGNORE:
            return True
        try:
            suffix = "/" if path.is_dir() else ""
        except OSError:
            suffix = ""
        if not self._in_scope(path, suffix):
            return False

        rules: list[tuple[P, GitIgnoreSpec]] = []
        parent = self.root
        for part in path.relative_to(self.root).parts:
            if self._in_scope(parent, "/"):
                rules.append((parent, self._rules_at(parent)))
            child = parent / part
            child_suffix = "/" if child != path or path.is_dir() else ""
            if self._in_scope(child, child_suffix):
                ignored = False
                for directory, spec in rules:
                    name = child.relative_to(directory).as_posix() + child_suffix
                    match = spec.check_file(name)
                    if match.include is not None:
                        ignored = match.include
                if ignored:
                    return True
            parent = child
        return False

    def excludes(self, path: P) -> bool:
        """Whether *path*, or the target of a link to inside the task, is ignored."""
        if self._matches(path):
            return True
        target = path.resolve()
        return (
            target != path
            and target.is_relative_to(self.root)
            and self._matches(target)
        )


def _collect(directory: Path, ignores: HarborIgnore[Path], files: list[Path]) -> None:
    """Add *directory*'s kept files and links, never descending through a link."""
    for path in sorted(directory.iterdir()):
        if ignores.excludes(path):
            continue
        if path.is_symlink() or path.is_file():
            files.append(path)
        elif path.is_dir():
            _collect(path, ignores, files)


def collect_publishable_files(
    root: Path, *, extra_dirs: tuple[str, ...] = ()
) -> list[Path]:
    """The files Harbor publishes from task *root*, sorted by relative POSIX path."""
    root = root.resolve()
    ignores = HarborIgnore(root)
    files = [root / name for name in ROOT_FILES if (root / name).exists()]
    for name in (*_CONTENT_DIRS, *extra_dirs):
        directory = root / name
        if not directory.exists():
            continue
        if not directory.is_dir():
            raise FileNotFoundError(f"Source directory {directory} does not exist")
        # Review (OCR) shown invalid: main's Harbor Packager walks a linked root too;
        # tests/solution links out raise, and a refusal would breach Code rule 14.
        if not ignores.excludes(directory):
            _collect(directory, ignores, files)

    gitignore = root / ".gitignore"
    lines = (
        gitignore.read_text().splitlines() if gitignore.exists() else _DEFAULT_IGNORES
    )
    spec = PathSpec.from_lines("gitignore", lines)
    kept = (f for f in files if not spec.match_file(f.relative_to(root).as_posix()))
    return sorted(set(kept), key=lambda f: f.relative_to(root).as_posix())

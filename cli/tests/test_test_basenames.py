"""Check that one pytest run can collect every test module under its own name."""

from collections import defaultdict
from pathlib import Path

from scripts.repo_scans import scanned_files

ROOT = Path(__file__).resolve().parents[2]
#: The files this guard reads (grammar: `scripts/repo_scans.py`).
SCANS = (
    "packages/**/test_*.py",
    "services/**/test_*.py",
    "cli/**/test_*.py",
    "!**/.venv/**",
    "!**/node_modules/**",
)


def test_no_two_package_less_test_modules_share_a_basename() -> None:
    """Pytest imports a package-less test file by its basename, so a second file with
    that name fails collection in a run holding both (three did until STA-107)."""
    found: dict[str, list[str]] = defaultdict(list)
    for path in scanned_files(ROOT, SCANS, untracked=True):
        if not (path.parent / "__init__.py").exists():
            found[path.stem].append(str(path.relative_to(ROOT)))
    assert {stem: paths for stem, paths in found.items() if len(paths) > 1} == {}

"""Check that one pytest run can collect every test module under its own name."""

from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_no_two_package_less_test_modules_share_a_basename() -> None:
    """Pytest imports a package-less test file by its basename, so a second file with
    that name fails collection in a run holding both (three did until STA-107)."""
    found: dict[str, list[str]] = defaultdict(list)
    for top in ("packages", "services", "cli"):
        for path in (ROOT / top).glob("**/test_*.py"):
            skipped = {".venv", "node_modules"} & set(path.parts)
            if not skipped and not (path.parent / "__init__.py").exists():
                found[path.stem].append(str(path.relative_to(ROOT)))
    assert {stem: paths for stem, paths in found.items() if len(paths) > 1} == {}

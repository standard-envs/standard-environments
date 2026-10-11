#!/usr/bin/env python3
"""Pack this plugin as one skill folder, the shape the platform runs in an app job.

`<dest>/analyze-runs/` holds SKILL.md beside `scripts/` and `config/`, and a VERSION file,
so the skill finds its scripts with no plugin root; upload it with `ge skills push <dest>`.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

from ra_common import EXIT_OK, PLUGIN_ROOT, Fatal, cli, emit, plugin_version

SKILL = "analyze-runs"


@cli
def main(argv: list[str] | None = None) -> int:
    """Copy the skill, its scripts and config into one folder, leaving compiled files out."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--dest", required=True, type=Path, help="a new or empty folder")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    folder = args.dest / SKILL
    if folder.exists():
        raise Fatal(f"{folder} already exists: give an empty --dest")
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".*")
    folder.mkdir(parents=True)
    shutil.copy2(PLUGIN_ROOT / "skills" / SKILL / "SKILL.md", folder / "SKILL.md")
    for name in ("scripts", "config"):
        shutil.copytree(PLUGIN_ROOT / name, folder / name, ignore=ignore)
    version = plugin_version()
    (folder / "VERSION").write_text(version + "\n", encoding="utf-8")
    summary = {"folder": str(folder), "version": version}
    emit(summary, args.json, [f"{name}: {value}" for name, value in summary.items()])
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

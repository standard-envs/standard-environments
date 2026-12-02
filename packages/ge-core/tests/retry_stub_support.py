"""Stubs for tests of scripts that retry: a `sleep` that returns at once."""

from __future__ import annotations

import shutil
from pathlib import Path


def link_instant_sleep(bin_dir: Path) -> None:
    """Make `sleep` in *bin_dir* the system `true`; a new stub script costs about 200 ms
    to first run on macOS, a link to an installed program about 3 ms."""
    (bin_dir / "sleep").symlink_to(shutil.which("true") or "/usr/bin/true")


def write_stub_dir(bin_dir: Path, name: str, body: str) -> Path:
    """Write executable stub *name* and an instant `sleep` into *bin_dir*, then return
    *bin_dir*; call it once per module, as a new stub script is slow to first run."""
    (bin_dir / name).write_text(body)
    (bin_dir / name).chmod(0o755)
    link_instant_sleep(bin_dir)
    return bin_dir

"""The schema revision this code expects: the single head of the Alembic scripts it
ships with, read from those scripts so a migration needs no second edit."""

from __future__ import annotations

import sys
from functools import cache
from pathlib import Path

from alembic.script import ScriptDirectory

from ge_core.enclosing import enclosing

#: Where a checkout, and the control-plane image's `/app`, keep the scripts.
MIGRATIONS = Path("services") / "api" / "migrations"


@cache
def alembic_head(migrations: Path | None = None) -> str:
    """The single head of the scripts at `migrations`, by default those beside this
    code (the checkout, else the image's `/app`); several heads, or none, raise."""
    directory = migrations or enclosing(
        MIGRATIONS, Path(__file__).resolve(), Path.cwd()
    )
    if directory is None:
        raise RuntimeError(f"no {MIGRATIONS} beside this code or under {Path.cwd()}")
    head = ScriptDirectory(str(directory)).get_current_head()
    if head is None:
        raise RuntimeError(f"{directory} holds no migrations")
    return head


if __name__ == "__main__":
    print(alembic_head(Path(sys.argv[1]) if len(sys.argv) > 1 else None))

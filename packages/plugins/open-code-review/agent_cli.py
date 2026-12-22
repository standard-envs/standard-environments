"""Print the Open Code Review session command for an order's CLI. Standard library only.

`python agent_cli.py ORDER_JSON [sessions]`, where ORDER_JSON is the facts file the order client
wrote; `sessions` prints how many of them the CLI's row lets run at once instead.
"""

from __future__ import annotations

import json
import shlex
import sys
import tomllib
from pathlib import Path

TABLE = Path(__file__).with_name("agent-cli.toml")


def command(harness: str, effort: str | None, table: Path = TABLE) -> str:
    """The CLI's command on one line, the card's effort filled in as one shell word."""
    rows = tomllib.loads(table.read_text(encoding="utf-8"))
    if harness not in rows:
        raise SystemExit(f"agent-cli: {table.name} has no command for {harness}")
    # The effort a card saved without one is the review tool's own default (run-review.sh).
    return rows[harness]["command"].replace("{effort}", shlex.quote(effort or "high"))


def sessions(harness: str, table: Path = TABLE) -> str:
    """How many sessions the CLI's row lets run at once; empty keeps the review tool's default."""
    return str(tomllib.loads(table.read_text(encoding="utf-8"))[harness].get("sessions", ""))


def main(argv: list[str] | None = None) -> int:
    """Print the command, or the session count, for the order whose facts file is named."""
    facts, *what = sys.argv[1:] if argv is None else argv
    order = json.loads(Path(facts).read_text(encoding="utf-8"))
    harness = order["harness"]
    print(sessions(harness) if what == ["sessions"] else command(harness, order.get("effort")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

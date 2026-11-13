"""Print the Open Code Review session command for an order's CLI. Standard library only.

`python agent_cli.py ORDER_JSON`, where ORDER_JSON is the facts file the order client wrote.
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


def main(argv: list[str] | None = None) -> int:
    """Print the command for the order whose facts file is named."""
    (facts,) = sys.argv[1:] if argv is None else argv
    order = json.loads(Path(facts).read_text(encoding="utf-8"))
    print(command(order["harness"], order.get("effort")))
    return 0


if __name__ == "__main__":
    sys.exit(main())

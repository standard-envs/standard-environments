"""Give a Pome Linear service a trial's first board, or read its state to grade it."""

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "pome_linear_adapter", Path(__file__).resolve().parents[1] / "server.py"
)
assert _SPEC is not None and _SPEC.loader is not None
#: The adapter next door, which owns the host rule and the HTTP call.
ADAPTER = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ADAPTER)


def seed(path: Path) -> None:
    """Replace the service's whole board with the one in *path*."""
    try:
        board = json.loads(path.read_bytes())
    except (OSError, ValueError):
        raise ADAPTER.AdapterError(f"Cannot read JSON from {path}") from None
    # Review, shown invalid: "require the token". A guarded service answers 403 without
    # it, and refusing here would not guard an open one. Also "refuse a seed without
    # strictScopes": the trial's author chooses it, and the README says what it does.
    headers = {}
    if os.environ.get("TWIN_ADMIN_TOKEN"):
        headers["X-Admin-Token"] = ADAPTER.setting("TWIN_ADMIN_TOKEN")
    # Pome clears and loads in one transaction here. /admin/reset first would leave its
    # default board, and that board's public admin token, when it refuses the seed.
    ADAPTER.request("/admin/seed", headers, board)


def main(arguments: list[str] | None = None) -> int:
    """Run `seed FILE` or `state`; a refusal goes to stderr with exit status 1."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("seed", help="replace the board with FILE").add_argument(
        "file", type=Path
    )
    commands.add_parser("state", help="print the state as JSON")
    options = parser.parse_args(arguments)
    try:
        if options.command == "seed":
            seed(options.file)
        else:
            state = ADAPTER.request("/_pome/state", ADAPTER.identity())
            print(json.dumps(state))
    except ADAPTER.AdapterError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

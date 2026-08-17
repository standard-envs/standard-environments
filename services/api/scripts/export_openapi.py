#!/usr/bin/env python
"""Write the OpenAPI document to a file, for frontend type generation.

Ported from rl-studio's `mise openapi` pattern (SPEC 7): the frontend generates
its TypeScript client from this document, so it has to be producible without a
running server -- otherwise type generation needs a database, and CI grows a
Postgres it did not need.

`create_app()` never opens a connection (the engine is lazy and the lifespan
does not run), which is what makes that true.

Usage:
    uv run python services/api/scripts/export_openapi.py
    uv run python services/api/scripts/export_openapi.py --output web/openapi.json
    uv run python services/api/scripts/export_openapi.py --check   # CI drift gate

`--check` exits non-zero when the committed document is stale. Run it in CI and
a backend change that alters the API contract cannot merge without the frontend
types being regenerated -- which is the actual failure this script prevents.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT = REPO_ROOT / "services" / "api" / "openapi.json"


def build_document() -> dict:
    from ge_api.main import create_app

    return create_app().openapi()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"where to write (default: {DEFAULT_OUTPUT.relative_to(REPO_ROOT)})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not write; exit 1 if the file on disk is out of date",
    )
    args = parser.parse_args(argv)

    # sort_keys so the file is diffable: an unsorted document reorders itself
    # between runs and every regeneration looks like a change.
    document = json.dumps(build_document(), indent=2, sort_keys=True) + "\n"

    if args.check:
        if not args.output.exists():
            print(f"{args.output} does not exist; run without --check", file=sys.stderr)
            return 1
        if args.output.read_text() != document:
            print(
                f"{args.output} is out of date; "
                "re-run export_openapi.py and commit the result",
                file=sys.stderr,
            )
            return 1
        print(f"{args.output} is up to date")
        return 0

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(document)
    paths = len(json.loads(document)["paths"])
    print(f"wrote {args.output} ({paths} paths)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

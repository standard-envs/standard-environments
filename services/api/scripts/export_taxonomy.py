#!/usr/bin/env python
"""Write the benchmark taxonomy registry JSON into the web bundle."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ge_core.task_taxonomy import BENCHMARK_TAXONOMY_REGISTRY

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_OUTPUT = REPO_ROOT / "web" / "src" / "data" / "taxonomy-registry.json"


def build_document() -> dict[str, object]:
    """Return the canonical benchmark taxonomy registry payload."""
    return BENCHMARK_TAXONOMY_REGISTRY.to_document()


def main(argv: list[str] | None = None) -> int:
    """Write or check the bundled benchmark taxonomy JSON file."""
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
    document = json.dumps(build_document(), indent=2) + "\n"
    if args.check:
        if not args.output.exists():
            print(f"{args.output} does not exist; run without --check", file=sys.stderr)
            return 1
        if args.output.read_text() != document:
            print(
                f"{args.output} is out of date; "
                "re-run export_taxonomy.py and commit the result",
                file=sys.stderr,
            )
            return 1
        print(f"{args.output} is up to date")
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(document)
    print(f"wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

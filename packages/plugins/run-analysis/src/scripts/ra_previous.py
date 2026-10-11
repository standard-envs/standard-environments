#!/usr/bin/env python3
"""Fetch the previous analysis's suggestions, so this run's agents judge whether they worked.

Reads `recommendations.json` of a published analysis (`--analysis ID`, one GET) or a local
file (`--file PATH`) into `<out>/previous/`. The task briefs then list each task's earlier
suggestions, and every analysis gives each one a verdict.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ra_common import EXIT_OK, PREVIOUS_DIR, RECOMMENDATIONS_NAME, Fatal, cli, emit, write_json
from ra_fetch import Api, NotFound, uid


@cli
def main(argv: list[str] | None = None) -> int:
    """Copy the earlier suggestions into the output folder."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--analysis", help="a published analysis id")
    source.add_argument("--file", type=Path, help="a recommendations.json on this machine")
    parser.add_argument("--out", required=True, type=Path, help="the analysis folder")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.analysis:
        route = f"/analyses/{uid(args.analysis, 'analysis')}/files/content"
        try:
            text = Api.from_env().json(route, path=RECOMMENDATIONS_NAME)["content"]
        except NotFound:
            raise Fatal(f"analysis {args.analysis} has no {RECOMMENDATIONS_NAME} readable with this key") from None
    else:
        text = args.file.read_text(encoding="utf-8")
    try:
        found = json.loads(text)
    except json.JSONDecodeError as exc:
        raise Fatal(f"{RECOMMENDATIONS_NAME} is not valid JSON: {exc.msg}") from None
    if not isinstance(found, dict) or not isinstance(found.get("suggestions"), list):
        raise Fatal(f"{RECOMMENDATIONS_NAME} holds no suggestions list")
    write_json(args.out / PREVIOUS_DIR / RECOMMENDATIONS_NAME, found)
    write_json(args.out / PREVIOUS_DIR / "source.json", {"analysis_id": args.analysis})
    summary = {
        "suggestions": len(found["suggestions"]),
        "tasks": len({s.get("task") for s in found["suggestions"] if isinstance(s, dict)}),
    }
    emit(summary, args.json, [f"{name}: {value}" for name, value in summary.items()])
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

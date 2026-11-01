#!/usr/bin/env python3
"""Fetch an earlier analysis's suggestions (`--analysis ID` or `--file PATH`) into `<out>/previous/`,
so the task briefs list them and each analysis judges whether they worked."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ra_common import EXIT_OK, PREVIOUS_DIR, RECOMMENDATIONS_NAME, Fatal, cli, emit, write_json
from ra_fetch import Api, NotFound, uid


def _without_measured(entry: Any) -> Any:
    """*entry* with no `measured` key: a published file is the analyst's, and only the app's
    staged file, read with `--file`, may carry those numbers."""
    return {key: value for key, value in entry.items() if key != "measured"} if isinstance(entry, dict) else entry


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
    if args.analysis:
        found = _without_measured(found)
        for name in ("suggestions", "known_issues"):
            if isinstance(found.get(name), list):
                found[name] = [_without_measured(entry) for entry in found[name]]
    write_json(args.out / PREVIOUS_DIR / RECOMMENDATIONS_NAME, found)
    write_json(
        args.out / PREVIOUS_DIR / "source.json", {"analysis_id": args.analysis or found.get("source_analysis_id")}
    )
    summary = {
        "suggestions": len(found["suggestions"]),
        "tasks": len({s.get("task") for s in found["suggestions"] if isinstance(s, dict)}),
    }
    emit(summary, args.json, [f"{name}: {value}" for name, value in summary.items()])
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

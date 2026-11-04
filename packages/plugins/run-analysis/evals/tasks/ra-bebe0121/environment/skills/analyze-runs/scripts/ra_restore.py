#!/usr/bin/env python3
"""Rebuild deterministic analysis evidence from trusted, freshly materialized inputs."""

import argparse
import json
from pathlib import Path

import ra_fetch
import ra_plan
import ra_previous


def main() -> int:
    """Restore the original target before the report's final validation."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--order", type=Path, required=True)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    order = json.loads(args.order.read_text())
    (args.out / "run.json").unlink(missing_ok=True)
    flag = {"round": "--round", "jobs": "--job", "run_group": "--group", "comparison": "--comparison"}[order["target"]]
    argv = ["--recorded", str(args.inputs), "--out", str(args.out)]
    for target_id in order["target_ids"]:
        argv.extend((flag, target_id))
    result = ra_fetch.main(argv)
    previous = args.inputs / "previous-recommendations.json"
    if result == 0 and previous.is_file():
        result = ra_previous.main(["--file", str(previous), "--out", str(args.out)])
    if result == 0 and order["target"] != "comparison":
        result = ra_plan.main(["--out", str(args.out)])
    return result


if __name__ == "__main__":
    raise SystemExit(main())

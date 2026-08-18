"""CLI entry point.

    uv run python -m ge_adapter_apex.main --output-dir <path>

Flags follow the Harbor adapter contract (--output-dir, --limit, --overwrite,
--task-ids), plus APEX-specific selection and world-materialization options.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ge_adapter_apex.adapter import (
    DEFAULT_JUDGE,
    AdapterConfig,
    ApexAdapter,
    WorldSource,
)

DEFAULT_SOURCE = Path("/Users/djb/Projects/datasets/data/mercor/apex-agents")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ge-adapter-apex")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--source-dir", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--overwrite", action="store_true")
    parser.add_argument(
        "--task-ids",
        nargs="*",
        default=None,
        help="APEX task_id or task_name values to convert.",
    )
    parser.add_argument(
        "--domains",
        nargs="*",
        default=None,
        choices=["Investment Banking", "Law", "Management Consulting"],
    )
    parser.add_argument(
        "--world-source",
        choices=[s.value for s in WorldSource],
        default=WorldSource.EMBED.value,
        help=(
            "embed: copy world files into each task's build context (subsets only). "
            "image: reference a prebuilt per-world base image (production path)."
        ),
    )
    parser.add_argument("--world-image-prefix", default="ge-apex-world-")
    parser.add_argument("--world-image-tag", default="v1")
    parser.add_argument("--judge", default=DEFAULT_JUDGE)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List what would be converted and exit.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    config = AdapterConfig(
        source_dir=args.source_dir,
        output_dir=args.output_dir,
        world_source=WorldSource(args.world_source),
        world_image_prefix=args.world_image_prefix,
        world_image_tag=args.world_image_tag,
        judge_model=args.judge,
        overwrite=args.overwrite,
    )

    adapter = ApexAdapter(config)
    entries = adapter.select(
        task_ids=args.task_ids, domains=args.domains, limit=args.limit
    )

    if not entries:
        print("no tasks matched the selection", file=sys.stderr)
        return 1

    if args.dry_run:
        for entry in entries:
            print(
                f"{entry['task_name']:<40} {entry['domain']:<22} "
                f"{entry['expected_output']:<24} criteria={len(entry['rubric'])}"
            )
        print(f"\n{len(entries)} task(s)")
        return 0

    args.output_dir.mkdir(parents=True, exist_ok=True)
    for index, entry in enumerate(entries, start=1):
        path = adapter.convert(entry)
        print(f"[{index}/{len(entries)}] {entry['task_name']} -> {path}")

    print(f"\nconverted {len(entries)} task(s) into {args.output_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

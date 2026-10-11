#!/usr/bin/env python3
"""Publish a finished analysis to the platform: the report only, never `raw/`.

The plugin's one write. It packs `SUMMARY.md`, `results.csv`, `ledger.tsv`, `run.json` and
`sections/` into `<out>/report.tar.gz` and streams that file against what `run.json` read:
a round (`POST /rounds/{round_id}/analyses`, naming its revision), one run group or the
jobs it was given (`POST /analyses?group_id=` or `?job_id=...`).
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ra_common import (
    DRAFT_PREFIX,
    EXIT_OK,
    INDEX_NAME,
    RECOMMENDATIONS_NAME,
    Fatal,
    cli,
    emit,
    load_index,
    plugin_version,
    write_json,
)
from ra_fetch import TIMEOUT_SECONDS, credentials

#: What a published report holds; everything else in the folder stays on this machine.
REPORT_FILES = ("SUMMARY.md", "results.csv", "ledger.tsv", INDEX_NAME, RECOMMENDATIONS_NAME)
REPORT_DIRS = ("sections",)
PACK_NAME = "report.tar.gz"
#: Written once the platform accepted the report; an app job's grader checks it.
PUBLISHED_NAME = "published.json"


def version() -> str:
    """This plugin's version (`ra_common.plugin_version`)."""
    return plugin_version()


def pack(out: Path) -> Path:
    """Write the report files into one `.tar.gz` beside them; returns its path."""
    missing = [name for name in REPORT_FILES if not _regular(out / name)]
    if missing:
        raise Fatal(f"{out} has no {', '.join(missing)}: run ra_check.py and ra_report.py finish first")
    target = out / PACK_NAME
    with tarfile.open(target, "w:gz") as archive:
        for name in REPORT_FILES:
            archive.add(out / name, arcname=name)
        for name in REPORT_DIRS:
            for path in _files_under(out / name):
                if not path.name.startswith(DRAFT_PREFIX):
                    archive.add(path, arcname=path.relative_to(out).as_posix(), recursive=False)
    return target


def _regular(path: Path) -> bool:
    """A file written here: not a symlink, and not a hard link that may share a file elsewhere."""
    try:
        status = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(status.st_mode) and status.st_nlink == 1


def _files_under(root: Path) -> list[Path]:
    """Every regular file below *root*, never descending through a linked directory."""
    if root.is_symlink() or not root.is_dir():
        return []
    found = []
    for directory, _, names in os.walk(root, followlinks=False):
        found += [Path(directory) / name for name in names if _regular(Path(directory) / name)]
    return sorted(found)


def target(index: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """The route and query naming what the folder analyzed: a round, one run group, or jobs."""
    mode = index.get("mode")
    if mode == "round" and index.get("round"):
        found = index["round"]
        return f"/rounds/{found['round_id']}/analyses", [("revision", str(found["revision"]))]
    if mode == "groups" and len(index.get("run_groups", [])) == 1:
        return "/analyses", [("group_id", index["run_groups"][0]["group_id"])]
    if mode == "job" and index.get("job_ids"):
        return "/analyses", [("job_id", job_id) for job_id in index["job_ids"]]
    if mode == "groups":
        raise Fatal("a report over several run groups has no one place to publish: fetch one --group")
    raise Fatal("run.json names no round, run group or job: fetch with ra_fetch.py first")


def publish(out: Path, model: str | None) -> dict[str, Any]:
    """Stream the packed report to the platform against the target `run.json` names."""
    route, where = target(load_index(out))
    base, key = credentials()
    # An app job names the queued analysis this report fills; a laptop run names none.
    launch = os.environ.get("RUN_ANALYSIS_LAUNCH")
    params = [
        ("producer", f"run-analysis@{version()}"),
        *where,
        *([("model", model)] if model else []),
        *([("launch", launch)] if launch else []),
    ]
    url = f"{base.rstrip('/')}{route}?{urllib.parse.urlencode(params)}"
    packed = pack(out)
    with packed.open("rb") as body:
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/gzip",
                "Content-Length": str(packed.stat().st_size),
            },
        )
        # Review (CodeRabbit, PR 222), shown edge-case as for ra_fetch's GETs: no platform route
        # redirects, so the key never follows one off the host RUN_ANALYSIS_API_URL names.
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise Fatal(f"the platform refused the analysis ({exc.code}): {detail}") from None


@cli
def main(argv: list[str] | None = None) -> int:
    """Pack the report and publish it."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, type=Path, help="the analysis folder")
    parser.add_argument("--model", help="the model the analysis agents ran on")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    published = publish(args.out, args.model)
    summary = {
        "analysis_id": published["analysis_id"],
        "target": published.get("target_kind", "round"),
        "files": published["file_count"],
        "url": f"/benchmarks/analyses/{published['analysis_id']}",
    }
    write_json(args.out / PUBLISHED_NAME, summary)
    emit(summary, args.json, [f"{name}: {value}" for name, value in summary.items()])
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())

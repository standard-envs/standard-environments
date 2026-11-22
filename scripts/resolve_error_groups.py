"""Resolve the Error Reporting groups a merged fix names, status-only, post-deploy."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path

import httpx

BASE = "https://clouderrorreporting.googleapis.com"
TOKEN_ENV = "GE_ERROR_REPORTING_TOKEN"
#: A full resource name; the plugin appends it from its code-written evidence.
MARKER = re.compile(
    r"^\s*Error-Group:\s*(projects/[^/\s]+/(?:locations/[^/\s]+/)?groups/[^/\s]+)\s*$",
    re.M,
)


def release_commits(previous: str, current: str, repo: Path) -> list[str]:
    """Commits in (previous, current], oldest first; current when none."""
    if not previous or previous == current:
        return [current]
    done = subprocess.run(
        ["git", "-C", str(repo), "rev-list", "--reverse", f"{previous}..{current}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode:
        raise RuntimeError(done.stderr.strip() or "the release range cannot be read")
    return done.stdout.split()


def marker_groups(texts: Iterable[str]) -> list[str]:
    """Every group named by an `Error-Group:` line, once, in first-seen order."""
    seen: dict[str, None] = {}
    for text in texts:
        for name in MARKER.findall(text or ""):
            seen.setdefault(name, None)
    return list(seen)


TRAILING = re.compile(
    r"\n\nError-Group:\s*(projects/[^/\s]+/(?:locations/[^/\s]+/)?groups/[^/\s]+)\s*$"
)


def trailing_marker(body: str) -> list[str]:
    """The last marker `finish publish` appends, not one in quoted alert text."""
    found = TRAILING.search(body or "")
    return [found[1]] if found else []


def pull_is_trusted(pull: dict, author: str) -> bool:
    """Whether the plugin opened this PR and only the plugin edited its body."""
    return pull.get("author") == author and all(
        editor == author for editor in pull.get("editors") or ()
    )


def trusted_markers(pulls: Iterable[dict], author: str) -> list[str]:
    """Markers from PRs the plugin opened and only the plugin edited."""
    return [
        group
        for pull in pulls
        if pull_is_trusted(pull, author)
        for group in trailing_marker(pull.get("body") or "")
    ]


def checkpoint(text: str) -> list[tuple[str, int, bool]]:
    """Read `group<TAB>fixing-epoch<TAB>retry` lines; plain groups are old retries."""
    rows: list[tuple[str, int, bool]] = []
    for line in text.splitlines():
        parts = line.split("\t")
        if not parts or not MARKER.fullmatch(f"Error-Group: {parts[0]}"):
            continue
        fixing = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
        retry = len(parts) == 1 or (len(parts) > 2 and parts[2] == "1")
        rows.append((parts[0], fixing, retry))
    return list(dict.fromkeys(rows))


def encode_checkpoint(groups: Iterable[str], fixing: int, retry: bool) -> str:
    """The one row encoding: group, fixing epoch and retry flag."""
    return "".join(
        f"{group}\t{fixing}\t{1 if retry else 0}\n" for group in groups if group
    )


def mark_retry(text: str) -> str:
    """Rewrite every checkpoint row as a retry, preserving its fixing epoch."""
    return "".join(f"{group}\t{fixing}\t1\n" for group, fixing, _ in checkpoint(text))


def _last_seen(client: httpx.Client, group: str) -> int | None:
    """The group's newest `lastSeenTime` as an epoch from its stats."""
    parent, _, group_id = group.rpartition("/groups/")
    response = client.get(
        f"/v1beta1/{parent}/groupStats",
        params={"groupId": group_id, "timeRange.period": "PERIOD_30_DAYS"},
    )
    if response.is_error:
        return None
    for row in response.json().get("errorGroupStats") or ():
        if value := row.get("lastSeenTime"):
            return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    return None


def _failure(response: httpx.Response) -> str:
    """The API's error message, else the body and status of a non-JSON answer."""
    try:
        error = response.json().get("error") or {}
        return str(error.get("message") or response.text or response.status_code)
    except (ValueError, AttributeError):
        return response.text or str(response.status_code)


def resolve(
    client: httpx.Client, group: str, fixing: int = 0, retry: bool = False
) -> str:
    """Read the group, change only `resolutionStatus`, and put it back."""
    if not MARKER.fullmatch(f"Error-Group: {group}"):
        raise ValueError(f"not an Error Reporting group: {group}")
    if retry:
        seen = _last_seen(client, group)
        if seen is None:
            raise RuntimeError("the group's last seen time cannot be read")
        if fixing and seen > fixing:
            return "skipped: the group was seen after the fixing deploy"
    response = client.get(f"/v1beta1/{group}")
    if response.is_error:
        raise RuntimeError(_failure(response))
    body = response.json()
    if not isinstance(body, dict):
        raise RuntimeError("the group answer is not an object")
    if body.get("resolutionStatus") == "RESOLVED":
        return "already resolved"
    updated = {**body, "resolutionStatus": "RESOLVED"}
    # UpdateGroupRequest has no etag or updateMask; this full object is its replacement.
    response = client.put(f"/v1beta1/{group}", json=updated)
    if response.is_error:
        raise RuntimeError(_failure(response))
    return "resolved"


def main(argv: Sequence[str] | None = None) -> int:
    """Resolve each `--group`; a refusal is a warning and leaves the deploy green."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--markers", action="store_true", help="print the groups in stdin's PR bodies"
    )
    parser.add_argument(
        "--commits",
        nargs=2,
        metavar=("PREVIOUS", "CURRENT"),
        help="print the release's commits",
    )
    parser.add_argument(
        "--trusted-pulls",
        metavar="AUTHOR",
        help="print markers from stdin's PRs authored and only edited by AUTHOR",
    )
    parser.add_argument(
        "--group", action="append", default=[], help="projects/<p>/groups/<id>"
    )
    parser.add_argument(
        "--failed-file",
        help="write the groups whose update was refused, for the next deploy",
    )
    parser.add_argument(
        "--checkpoint", help="read group, fixing epoch and retry flag lines"
    )
    parser.add_argument("--write-checkpoint", metavar="PATH")
    parser.add_argument("--fixing", type=int, default=0)
    parser.add_argument("--retry", action="store_true")
    parser.add_argument("--mark-retry", metavar="PATH")
    parser.add_argument("--base", default=BASE, help="the Error Reporting API host")
    args = parser.parse_args(argv)
    if args.commits:
        print("\n".join(release_commits(args.commits[0], args.commits[1], Path.cwd())))
        return 0
    if args.markers:
        print("\n".join(marker_groups([sys.stdin.read()])))
        return 0
    if args.trusted_pulls:
        pulls = json.load(sys.stdin)
        for pull in pulls:
            if not pull_is_trusted(pull, args.trusted_pulls):
                print(
                    f"::warning title=Error group not resolved::pull request "
                    f"#{pull.get('number')} was not opened and edited only by "
                    f"{args.trusted_pulls}",
                    file=sys.stderr,
                )
        print("\n".join(trusted_markers(pulls, args.trusted_pulls)))
        return 0
    if args.write_checkpoint:
        Path(args.write_checkpoint).write_text(
            encode_checkpoint(sys.stdin.read().splitlines(), args.fixing, args.retry)
        )
        return 0
    if args.mark_retry:
        path = Path(args.mark_retry)
        path.write_text(mark_retry(path.read_text()))
        return 0
    token = os.environ.get(TOKEN_ENV, "")
    if not token:
        print(
            f"::warning title=Error groups not resolved::{TOKEN_ENV} is empty",
            file=sys.stderr,
        )
        return 0
    rows = (
        checkpoint(Path(args.checkpoint).read_text())
        if args.checkpoint
        else [(group, 0, False) for group in dict.fromkeys(args.group)]
    )
    if not rows:
        print("no Error-Group marker in the merged pull requests")
        return 0
    failed: list[str] = []
    with httpx.Client(
        base_url=args.base, headers={"Authorization": f"Bearer {token}"}, timeout=30.0
    ) as client:
        for group, fixing, retry in rows:
            try:
                print(f"{group}: {resolve(client, group, fixing, retry)}")
            except Exception as error:  # a warning line keeps the deploy green
                failed.append(f"{group}\t{fixing}\t1")
                print(
                    f"::warning title=Error group not resolved::{group}: {error}",
                    file=sys.stderr,
                )
    if args.failed_file:
        Path(args.failed_file).write_text("\n".join(failed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Post one review run to a GitHub pull request, in the look of the review bots, with no emoji.

One GitHub review per reviewed head (event COMMENT, never approve or request changes): findings on
a line of the diff go inline, the rest go in the review body with a permalink. One summary issue
comment, found by its marker, is edited in place on every push. Standard library only.

    python3 -m review_core.ci.github --runs DIR --repo-dir DIR --base SHA --head SHA \
        --repo OWNER/NAME --pr N [--summary FILE] [--dry-run DIR]

The token is read from GITHUB_TOKEN. With --dry-run the payloads are written there and nothing is
sent.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from pathlib import Path

from review_core.aggregator.cli import MAX_SUMMARY_BYTES
from review_core.ci.comments import (
    SUMMARY_MARKER,
    TITLE,
    posted_findings,
    render_summary,
    review_payload,
)
from review_core.ci.guard import (
    CredentialInOutput,
    _check,
    _strings,
    credentials,
)

API = "https://api.github.com"
BOT = "github-actions[bot]"  # who posts; only its own markers count as already posted


def _request(method: str, url: str, token: str, body: dict | None = None):
    """One GitHub REST call; returns the parsed JSON response."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-review",
    })  # fmt: skip
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else {}


def _pages(request: Callable, url: str, token: str, limit: int = 50) -> list[dict]:
    """Every item of a paged GitHub list, up to `limit` pages of 100."""
    items: list[dict] = []
    for page in range(1, limit + 1):
        batch = request("GET", f"{url}?per_page=100&page={page}", token)
        items += batch
        if len(batch) < 100:
            break
    return items


def publish(doc: dict, diff: str, *, head: str, repo: str, pr: int, change_summary: str | None,
            token: str, dry_run: Path | None = None, request: Callable = _request,
            api: str = API, secrets: list[str] = (), title: str = TITLE,
            bot: str = BOT, base: str | None = None,
            repo_dir: Path | None = None) -> None:  # fmt: skip
    """Post the review and create or edit the summary comment; with dry_run, write them instead.

    Raises CredentialInOutput, before any call, when the text holds one of `secrets`.
    """
    _check([change_summary or "", *_strings(doc["findings"])], list(secrets))  # before any call
    # None until earlier threads are read: a dry run never reads them, so it cannot claim none.
    posted, still_open = set(), None
    if dry_run is None:
        url = f"{api}/repos/{repo}/pulls/{pr}/comments"
        # Inline comments and review bodies (off-diff findings) both carry markers; only the
        # bot's own count, so a marker pasted by anyone else suppresses nothing.
        comments = _pages(request, url, token)
        reviews = _pages(request, f"{api}/repos/{repo}/pulls/{pr}/reviews", token)
        found = [*comments, *reviews]
        ours = [c for c in found if (c.get("user") or {}).get("login") == bot]
        posted = posted_findings([c.get("body", "") for c in ours])
        from review_core.ci.history import body_threads, changed_since, open_count  # imports us

        # Findings left in a review body have no thread; they count as open until their file
        # changes since the commit they were raised on (see `changed_since`).
        still_open = open_count(request, repo, pr, token, bot, api)
        if still_open is not None:
            changed = changed_since(repo_dir, head) if repo_dir else None
            still_open += sum(t.state == "open" for t in body_threads(reviews, bot, changed))
    payload = review_payload(doc, diff, head=head, repo=repo, title=title, posted=posted,
                             base=base, still_open=still_open)  # fmt: skip
    summary = render_summary(doc, head=head, repo=repo, change_summary=change_summary,
                             title=title, base=base, still_open=still_open)  # fmt: skip
    _check([*_strings(payload), summary, change_summary or "", *_strings(doc["findings"])],
           list(secrets))  # fmt: skip
    if dry_run is not None:
        dry_run.mkdir(parents=True, exist_ok=True)
        (dry_run / "review.json").write_text(json.dumps(payload, indent=2) + "\n")
        (dry_run / "summary.md").write_text(summary)
        return
    request("POST", f"{api}/repos/{repo}/pulls/{pr}/reviews", token, payload)
    comments = _pages(request, f"{api}/repos/{repo}/issues/{pr}/comments", token)
    ours = [c for c in comments if (c.get("user") or {}).get("login") == bot
            and str(c.get("body", "")).startswith(SUMMARY_MARKER)]  # fmt: skip
    if ours:
        request("PATCH", f"{api}/repos/{repo}/issues/comments/{ours[-1]['id']}", token,
                {"body": summary})  # fmt: skip
    else:
        request("POST", f"{api}/repos/{repo}/issues/{pr}/comments", token, {"body": summary})


def pr_diff(repo_dir: Path, base: str, head: str) -> str:
    """The pull request's diff as GitHub shows it: merge base to head, no external diff tools."""
    done = subprocess.run(
        ["git", "-C", str(repo_dir), "diff", "--no-ext-diff", "--no-textconv", "-U3",
         f"{base}...{head}"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return done.stdout


def read_summary(path: Path) -> str | None:
    """The change summary the orchestrator wrote, or None.

    An agent writes that file, so a symbolic link, a second hard link to another file (say, the
    seeded Codex login) or an oversized file is refused rather than read into a public comment.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_SUMMARY_BYTES:
            return None
        with os.fdopen(os.dup(fd), "rb") as handle:
            data = handle.read(MAX_SUMMARY_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return data.decode("utf-8", errors="replace") if len(data) <= MAX_SUMMARY_BYTES else None


def find_run(runs: Path) -> Path:
    """The review.json the launcher wrote at the top of the one run folder."""
    found = sorted(runs.glob("*/review.json"))
    if len(found) != 1:
        raise SystemExit(f"expected one review.json under {runs}, found {len(found)}")
    return found[0]


def main(argv: list[str] | None = None) -> int:
    """Read the run, build the post and send it; 3 when a credential stopped it."""
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--runs", type=Path, required=True, help="runs folder of the review")
    p.add_argument("--repo-dir", type=Path, required=True)
    p.add_argument("--base", required=True)
    p.add_argument("--head", required=True)
    p.add_argument("--repo", required=True, help="OWNER/NAME")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--summary", type=Path, help="the change summary the orchestrator wrote")
    p.add_argument("--dry-run", type=Path, help="write the payloads here; send nothing")
    p.add_argument("--title", default=TITLE, help="heading of the review and the summary")
    p.add_argument("--bot", default=BOT, help="login the reviews are posted as")
    p.add_argument("--secret-file", type=Path, action="append", default=[],
                   help="a login file whose values must never be posted; repeat")  # fmt: skip
    p.add_argument("--secret-env", action="append", default=[],
                   help="a variable whose value must never be posted; repeat")  # fmt: skip
    p.add_argument(
        "--secret-env-file",
        type=Path,
        action="append",
        default=[],
        help="env file whose values must not be posted",
    )
    args = p.parse_args(argv)
    doc = json.loads(find_run(args.runs).read_text(encoding="utf-8"))
    summary = read_summary(args.summary) if args.summary else None
    token = os.environ.get("GITHUB_TOKEN", "")
    if args.dry_run is None and not token:
        raise SystemExit("GITHUB_TOKEN is not set (use --dry-run to post nothing)")
    secrets = credentials(
        args.secret_file, [*args.secret_env, "GITHUB_TOKEN"], args.secret_env_file
    )
    try:
        publish(doc, pr_diff(args.repo_dir, args.base, args.head), head=args.head,
                repo=args.repo, pr=args.pr, change_summary=summary, token=token,
                dry_run=args.dry_run, secrets=secrets, title=args.title,
                bot=args.bot, base=args.base, repo_dir=args.repo_dir)  # fmt: skip
    except CredentialInOutput as exc:
        print(f"code-review: {exc}; nothing was posted", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""The review-round clock the actors' skill ships: it exits when Codex has finished on the head, the pull
request is no longer open, or Codex is out of quota, and never sleeps once one of those is true."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[4]
WATCHER = REPO / "packages/plugins/alert-triage/src/graph/scripts/codex_review_watch.sh"
HEAD = "abcdef1234567890"
DONE = (
    "<!-- codex-pull-request-review-summary -->\n"
    "| **Code Review** | Done | `abcdef1` |\n"
    "| **Security Review** | Done | `abcdef1` |\n"
)


def watch(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the watcher once for PR 7, failing the test rather than waiting a minute."""
    return subprocess.run(["bash", str(WATCHER), "davidbzyk/ge-smoke-target", "7"], env=env, capture_output=True,
                          text=True, timeout=20)  # fmt: skip


def test_both_reviews_finished_on_the_head_end_the_round(tmp_path: Path) -> None:
    """Two summary rows naming the head and neither Running: the round is over."""
    comments = [{"author": {"login": "chatgpt-codex-connector"}, "createdAt": "2026-11-11T11:00:00Z", "body": DONE}]
    done = watch(jq_gh(tmp_path, comments))
    assert done.returncode == 0 and done.stdout.startswith("CODEX_DONE head=abcdef1")


def test_a_pull_request_no_longer_open_stops_the_watch(tmp_path: Path) -> None:
    """A merged or closed pull request has no round to wait for."""
    assert watch(jq_gh(tmp_path, [], state="MERGED")).stdout.strip() == "CODEX_WATCH_STOP pr_state=MERGED"


def test_codex_out_of_quota_after_the_head_ends_the_round(tmp_path: Path) -> None:
    """The usage-limit notice posted after the head commit means the reviews will not run."""
    comments = [
        {"author": {"login": "chatgpt-codex-connector"}, "createdAt": "2026-11-11T11:00:00Z", "body": DONE},
        {
            "author": {"login": "chatgpt-codex-connector"},
            "createdAt": "2026-11-11T11:01:00Z",
            "body": "Codex usage limits have been reached for code reviews.",
        },
    ]
    env = jq_gh(tmp_path, comments)
    assert watch(env).stdout.strip() == "CODEX_QUOTA head=abcdef1 at=2026-11-11T11:01:00Z"


def test_a_review_still_running_keeps_the_round_open(tmp_path: Path) -> None:
    """A Running row on the head is not done: the watcher keeps waiting (cut off here by the timeout)."""
    comments = [
        {
            "author": {"login": "chatgpt-codex-connector"},
            "createdAt": "2026-11-11T11:00:00Z",
            "body": DONE.replace("Done", "Running", 1),
        }
    ]
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(["bash", str(WATCHER), "davidbzyk/ge-smoke-target", "7"],
                       env=jq_gh(tmp_path, comments), timeout=3)  # fmt: skip


def test_a_summary_someone_else_posted_does_not_end_the_round(tmp_path: Path) -> None:
    """Only Codex's own summary counts: a comment carrying the marker and finished rows from any other
    author (an actor, say) leaves the round waiting on Codex (CodeRabbit, PR 1773)."""
    comments = [
        {
            "author": {"login": "chatgpt-codex-connector"},
            "createdAt": "2026-11-11T11:00:00Z",
            "body": DONE.replace("Done", "Running"),
        },
        {"author": {"login": "someone-else"}, "createdAt": "2026-11-11T11:01:00Z", "body": DONE},
    ]
    env = jq_gh(tmp_path, comments)
    with pytest.raises(subprocess.TimeoutExpired):
        watch(env)


def jq_gh(tmp_path: Path, comments: list[dict], head: str = HEAD, state: str = "OPEN") -> dict[str, str]:
    """PATH with a `gh` that answers head and commit reads and evaluates `--jq` against paged comments."""
    import json
    import sys

    fixture = tmp_path / "comments.json"
    fixture.write_text(json.dumps({"comments": comments}))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"fixture = {str(fixture)!r}\n"
        "comments = json.load(open(fixture))['comments']\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['pr', 'view']:\n"
        "    fields = args[args.index('--json') + 1]\n"
        f"    if fields == 'headRefOid,state': print('{head} {state}')\n"
        "    elif fields == 'commits': print('2026-11-11T10:00:00Z')\n"
        "    else: payload = {'comments': comments[:100]}\n"
        "elif args[:2] == ['api', 'graphql']:\n"
        "    before = next((int(arg.split('=', 1)[1]) for arg in args if arg.startswith('before=')), len(comments))\n"
        "    start = max(0, before - 100)\n"
        "    page = comments[start:before]\n"
        "    payload = {'data': {'repository': {'pullRequest': {'comments': {\n"
        "        'nodes': page,\n"
        "        'pageInfo': {'hasPreviousPage': start > 0, 'startCursor': str(start)},\n"
        "    }}}}}\n"
        "else:\n"
        "    sys.exit(2)\n"
        "expr = args[args.index('--jq') + 1]\n"
        "nodes = payload['data']['repository']['pullRequest']['comments']['nodes']\n"
        "page_info = payload['data']['repository']['pullRequest']['comments']['pageInfo']\n"
        "if 'pageInfo' in expr and 'Codex usage limits' in expr:\n"
        "    quota = next(\n"
        "        (c['createdAt'] for c in reversed(nodes)\n"
        "         if c.get('author', {}).get('login') == 'chatgpt-codex-connector'\n"
        "         and 'Codex usage limits' in c.get('body', '')), '')\n"
        "    oldest = min((c.get('createdAt', '') for c in nodes), default='')\n"
        "    result = '|'.join((str(page_info['hasPreviousPage']).lower(), page_info['startCursor'], quota, oldest))\n"
        "elif 'Codex usage limits' in expr:\n"
        "    result = next(\n"
        "        (c['createdAt'] for c in reversed(nodes)\n"
        "         if c.get('author', {}).get('login') == 'chatgpt-codex-connector'\n"
        "         and 'Codex usage limits' in c.get('body', '')), '')\n"
        "elif 'review-summary' in expr:\n"
        "    result = next(\n"
        "        (c['body'] for c in reversed(nodes)\n"
        "         if c.get('author', {}).get('login') == 'chatgpt-codex-connector'\n"
        "         and 'codex-pull-request-review-summary' in c.get('body', '')), '')\n"
        "else:\n"
        "    result = json.dumps(payload['data']['repository']['pullRequest']['comments'])\n"
        "sys.stdout.write(result + '\\n')\n"
    )
    gh.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


@pytest.mark.parametrize(
    "notice",
    [
        "You have reached your Codex usage limits for code reviews.",
        "Codex usage limits have been reached for code reviews.",
        "The account paying for this security review has reached its Codex usage limits.",
    ],
    ids=["reached-your", "have-been-reached", "account-paying"],
)
def test_each_codex_quota_notice_ends_the_round(tmp_path: Path, notice: str) -> None:
    """Every notice wording `scripts/watch_pr.py` recognizes ends the round, posted by
    Codex after the head (PR 1773 review)."""
    comments = [{"author": {"login": "chatgpt-codex-connector"}, "createdAt": "2026-11-11T11:00:00Z", "body": notice}]

    done = watch(jq_gh(tmp_path, comments))

    assert done.stdout.strip() == "CODEX_QUOTA head=abcdef1 at=2026-11-11T11:00:00Z"


def test_a_quota_notice_after_the_first_100_comments_ends_the_round(tmp_path: Path) -> None:
    """The newest comment page keeps a quota notice visible after a busy PR has more than 100 comments."""
    comments = [
        {"author": {"login": "someone-else"}, "createdAt": f"2026-11-11T10:{n:02d}:00Z", "body": f"older-{n}"}
        for n in range(100)
    ]
    notice = "You have reached your Codex usage limits for code reviews."
    comments.append(
        {"author": {"login": "chatgpt-codex-connector"}, "createdAt": "2026-11-11T11:00:00Z", "body": notice}
    )
    assert notice not in [comment["body"] for comment in comments[:100]]
    assert notice in [comment["body"] for comment in comments[-100:]]

    done = watch(jq_gh(tmp_path, comments))

    assert done.stdout.strip() == "CODEX_QUOTA head=abcdef1 at=2026-11-11T11:00:00Z"


def test_a_quota_notice_before_the_latest_page_still_ends_the_round(tmp_path: Path) -> None:
    """The watcher follows an older page when more than 100 comments bury the notice."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f'  *"headRefOid,state"*) echo "{HEAD} OPEN" ;;\n'
        '  *"--json commits"*) echo "2026-11-11T10:00:00Z" ;;\n'
        '  *"before=older-page"*"pageInfo"*"Codex usage limits"*) printf "false|older-page|'
        '2026-11-11T11:00:00Z|2026-11-11T11:00:00Z\\n" ;;\n'
        '  *"pageInfo"*"Codex usage limits"*) printf "true|older-page||2026-11-11T12:00:00Z\\n" ;;\n'
        '  *) printf "\\n" ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    sleep = tmp_path / "bin" / "sleep"
    sleep.write_text('#!/bin/sh\necho slept >&2\nkill -TERM "$PPID"\n')
    sleep.chmod(0o755)

    done = watch(env)

    assert done.stdout.strip() == "CODEX_QUOTA head=abcdef1 at=2026-11-11T11:00:00Z"


@pytest.mark.parametrize("name", ["running", "half", "done"])
def test_codex_s_recorded_cards_end_the_round_only_once_both_reviews_finished(tmp_path: Path, name: str) -> None:
    """On cards Codex wrote on pull request 3210 (`tests/data/gh/codex-summary.json`), only the finished one ends
    the round; a running one sends the watcher to `sleep`, whose stand-in here ends it at once."""
    import json

    card = json.loads((Path(__file__).parent / "data" / "gh" / "codex-summary.json").read_text())["cards"][name]
    comment = {
        "author": {"login": "chatgpt-codex-connector"},
        "createdAt": "2026-12-02T07:43:54Z",
        "body": card["body"],
    }
    env = jq_gh(tmp_path, [comment], head=card["head"])
    sleep = tmp_path / "bin" / "sleep"
    sleep.write_text('#!/bin/sh\necho slept >&2\nkill -TERM "$PPID"\n')
    sleep.chmod(0o755)

    done = watch(env)

    if name == "done":
        assert done.stdout.splitlines()[0] == "CODEX_DONE head=3d19822" and len(done.stdout.splitlines()) == 3
    else:
        assert (done.stdout, done.stderr.strip()) == ("", "slept")

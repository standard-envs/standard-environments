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


def fake_gh(
    tmp_path: Path, *, state: str = "OPEN", summary: str = DONE, quota: str = "", forged: str | None = None
) -> dict[str, str]:
    """PATH with a `gh` that answers each `pr view --json <field>` the way the watcher's --jq would; a
    query that does not filter on Codex's author also sees `forged`, a marker comment anyone posted."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f'  *headRefOid,state*) echo "{HEAD} {state}" ;;\n'
        '  *"--json commits"*) echo "2026-11-11T10:00:00Z" ;;\n'
        f'  *chatgpt-codex-connector*"usage limits"*) printf "%s" "{quota}" ;;\n'
        f"  *chatgpt-codex-connector*review-summary*) cat <<'BODY'\n{summary}BODY\n ;;\n"
        f"  *review-summary*) cat <<'BODY'\n{forged if forged is not None else summary}BODY\n ;;\n"
        f'  *"usage limits"*) printf "%s" "{quota}" ;;\n'
        "esac\n"
    )
    gh.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}


def watch(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the watcher once for PR 7, failing the test rather than waiting a minute."""
    return subprocess.run(["bash", str(WATCHER), "davidbzyk/ge-smoke-target", "7"], env=env, capture_output=True,
                          text=True, timeout=20)  # fmt: skip


def test_both_reviews_finished_on_the_head_end_the_round(tmp_path: Path) -> None:
    """Two summary rows naming the head and neither Running: the round is over."""
    done = watch(fake_gh(tmp_path))
    assert done.returncode == 0 and done.stdout.startswith("CODEX_DONE head=abcdef1")


def test_a_pull_request_no_longer_open_stops_the_watch(tmp_path: Path) -> None:
    """A merged or closed pull request has no round to wait for."""
    assert watch(fake_gh(tmp_path, state="MERGED")).stdout.strip() == "CODEX_WATCH_STOP pr_state=MERGED"


def test_codex_out_of_quota_after_the_head_ends_the_round(tmp_path: Path) -> None:
    """The usage-limit notice posted after the head commit means the reviews will not run."""
    env = fake_gh(tmp_path, summary=DONE.replace("Done", "Running"), quota="2026-11-11T11:00:00Z")
    assert watch(env).stdout.strip() == "CODEX_QUOTA head=abcdef1 at=2026-11-11T11:00:00Z"


def test_a_review_still_running_keeps_the_round_open(tmp_path: Path) -> None:
    """A Running row on the head is not done: the watcher keeps waiting (cut off here by the timeout)."""
    with pytest.raises(subprocess.TimeoutExpired):
        subprocess.run(["bash", str(WATCHER), "davidbzyk/ge-smoke-target", "7"],
                       env=fake_gh(tmp_path, summary=DONE.replace("Done", "Running", 1)), timeout=3)  # fmt: skip


def test_a_summary_someone_else_posted_does_not_end_the_round(tmp_path: Path) -> None:
    """Only Codex's own summary counts: a comment carrying the marker and finished rows from any other
    author (an actor, say) leaves the round waiting on Codex (CodeRabbit, PR 1773)."""
    env = fake_gh(tmp_path, summary=DONE.replace("Done", "Running"), forged=DONE)
    with pytest.raises(subprocess.TimeoutExpired):
        watch(env)


def jq_gh(tmp_path: Path, comments: list[dict], head: str = HEAD) -> dict[str, str]:
    """PATH with a `gh` that answers the head and commit reads, then pages comments like the requested query and
    runs the watcher's `--jq` over that page with the real `jq`."""
    import json
    import sys

    fixture = tmp_path / "comments.json"
    fixture.write_text(json.dumps({"comments": comments}))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        f"fixture = {str(fixture)!r}\n"
        "comments = json.load(open(fixture))['comments']\n"
        "args = sys.argv[1:]\n"
        "if args[:2] == ['pr', 'view']:\n"
        "    fields = args[args.index('--json') + 1]\n"
        f"    if fields == 'headRefOid,state': print('{head} OPEN')\n"
        "    elif fields == 'commits': print('2026-11-11T10:00:00Z')\n"
        "    else: payload = {'comments': comments[:100]}\n"
        "elif args[:2] == ['api', 'graphql']:\n"
        "    query = args[args.index('-f') + 1]\n"
        "    page = comments[-100:] if 'comments(last: 100)' in query else comments[:100]\n"
        "    payload = {'data': {'repository': {'pullRequest': {'comments': {'nodes': page}}}}}\n"
        "else:\n"
        "    sys.exit(2)\n"
        "expr = args[args.index('--jq') + 1]\n"
        "done = subprocess.run(['jq', '-r', expr], input=json.dumps(payload), capture_output=True, text=True)\n"
        "sys.stdout.write(done.stdout)\n"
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
    comments = [f"older-{n}" for n in range(100)]
    notice = "You have reached your Codex usage limits for code reviews."
    comments.append(notice)
    assert notice not in comments[:100] and notice in comments[-100:]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f'  *"headRefOid,state"*) echo "{HEAD} OPEN" ;;\n'
        '  *"--json commits"*) echo "2026-11-11T10:00:00Z" ;;\n'
        '  *"comments(last: 100)"*"Codex usage limits"*) echo "2026-11-11T11:00:00Z" ;;\n'
        '  *) echo "" ;;\n'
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

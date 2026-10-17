---
type: runbook
title: "Pre-push reviews"
description: "Independent Codex and Claude reviews and the receipts checked before a branch's first push."
resource: "scripts/review_receipt.py"
tags: [runbook, review, tooling]
timestamp: "2026-10-15T21:29:42.776989+00:00"
status: stable
sources:
  - "scripts/review_receipt.py"
  - ".githooks/pre-push"
  - "CLAUDE.md"
  - "AGENTS.md"
  - "scripts/watch_pr.py"
  - "cli/tests/test_watch_pr.py"
related: []
depends_on: []
implements: []
supersedes: []
---

# Pre-push reviews

Before the first push containing code, review the committed branch in a separate
headless session using the CLI of the implementing session. Codex sessions run
the command in CLAUDE.md Git rule 6 with Luna `xhigh` and explicit `--instructions`;
Claude Code sessions retain the Sonnet command in CLAUDE.md Git rule 6. Start the
command in the background and watch its output. Reviews already running continue
with their original CLI.

The Codex runner refuses a dirty tree or an empty branch diff. It resolves the
reviewed head and the merge base with origin/main, then invokes
`codex exec review --base` with explicit model and reasoning settings, a read-only
sandbox and no user configuration. The native JSONL stream remains in `.review/`.
After a successful exit, it rechecks the head and clean tree and writes a separate
Codex invocation receipt with the command, model, effort, commit scope, exit code,
transcript path and SHA256 hash. A failed or interrupted run retains its transcript
without issuing a receipt.

Codex's native stream does not report the served model or reviewed commit scope;
the receipt records those values from the actual invocation. The checker validates
the command and scope, the transcript hash, one native thread and a completed turn
containing a review message. It rejects missing, failed, truncated or mismatched
transcripts. Native events remain native events; they are not converted into
Claude result or modelUsage fields. Claude receipts retain their existing successful
result, accepted model and completed-report checks.

The pre-push hook accepts either receipt format for a commit contained in the push
and ahead of the merge base. A review with findings still counts: validate and fix
the findings in subsequent commits without another review pass. A receipt for an
older merge base remains valid after main is merged into the branch. Markdown-only
first pushes and subsequent pushes retain their existing review exemptions.


## Codex review and verification

The orchestrator uses Astra; bounded tasks and review triage use Luna at `xhigh`,
and tasks requiring investigation across components use Sol at `high`.
CLAUDE.md's Codex workflow defines escalation and worker ownership.
These instructions select models for new sessions; they do not switch an existing session.

The independent Luna review reads PR Review Toolkit's installed `code-reviewer`
agent instructions and the additional aspects relevant to the diff in one session.
The plugin's installed path is discovered from the plugin registry, not a version
hard-coded into this repository, and the report names the instructions it read.
Claude plugin Markdown can supply review instructions to Codex without pretending
that Claude's slash-command runner or its model defaults are available in Codex.
The runner passes `--instructions` through Codex's `developer_instructions` setting
and records the text alongside the exact command in the receipt; the checker binds
them together and rejects blank instructions on new runs and receipts while
retaining compatibility with legacy receipts that omit the field.
Check the transcript for the plugin reads before claiming a toolkit review.

The first push runs the hook's changed-surface selector once: owning test suites,
relevant contract targets and the selected language's static checks.
This is broader than running only modified test files; language checks can remain
project-wide, and unmapped code can select the full gate.
Use `GE_PRE_PUSH_FULL=1 git push` only when a full gate is explicitly requested.
Review-round fixes keep the focused checks and `--no-verify` exception in CLAUDE.md.

## Quiet Codex PR watcher

`scripts/watch_pr.py` polls GitHub through `gh api` without model calls and writes
compact JSON events for comment changes, Codex review evidence and PR state changes.
It observes only: it does not reply, resolve threads, push, update branches or merge.

After creating a PR, substitute its number below and start the command with the
host's background-process tool, retaining its process handle and output log:

```sh
python3 scripts/watch_pr.py PR_NUMBER --repo davidbzyk/general-environments \
  --interval 150 --timeout 3600 --stop-on-event
```

The first poll lists existing feedback; restarts report the first API error again,
and malformed saved state fails with a `state_error` event before polling.
Deleted GitHub users and null check applications do not stop observation.

The default state file is `~/.cache/ge-watch-pr/davidbzyk/general-environments/PR_NUMBER.json`.
Run only one watcher per state file, retain the state when resuming, and use
`--once` for a single snapshot rather than starting another polling agent.
Wait for process output through the host's event notification or process-wait tool;
repeated agent turns that merely ask for status defeat the cost saving.
After handling an event, re-run the same command with the same state file.

A submitted Codex review or a completed Codex check must name the current head;
structured Codex summaries retain their lane-specific status and commit scope.
Unscoped reactions, including a thumbs-up, cannot prove current-head completion.
Missing evidence, quota exhaustion and review failure remain separate from success.
Quota text classification recognizes standalone Codex exhaustion notices, not
findings or quoted examples that discuss usage limits.
The orchestrator reads the linked feedback before deciding whether to fix anything.

Exit status 0 means an event, a single snapshot or PR closure; 1 means an error;
2 means the configured time limit expired, not that review completed.
Report any pending review and whether monitoring stopped when handing control back.
The local process does not promise notifications after the host session exits.

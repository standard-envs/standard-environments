---
type: adr
title: "ADR-0131: Import resumable-evals as a workspace package whose waits are events"
description: "resumable-evals joins the uv workspace with its history, and every timed re-check in it becomes an event wait or a one-shot deadline."
tags: [adr, resumable-evals, polling, workspace]
timestamp: "2026-12-31"
status: stable
sources:
  - "packages/resumable-evals/src/resumable_evals/orchestrator.py"
  - "packages/resumable-evals/src/resumable_evals/model_proxy.py"
  - "packages/resumable-evals/src/resumable_evals/waiter.py"
related:
  - "okf/architectures/resumable-evals.md"
links: []
---

# ADR-0131: Import resumable-evals as a workspace package whose waits are events

## Decision

Import `Froredion/resumable-eval-envs` into `packages/resumable-evals` with `git subtree`, keeping
its history, as a uv workspace member under the root ruff, mypy and pin rules. The principal chose
the import over a rewrite on 2026-12-31, in the session that did it; no Linear issue records it.

The package had five timed re-checks, and two more hidden in the standard library, which Code
rule 10 forbids. Each one is replaced by an event wait or a one-shot deadline:

- **The model proxy's HTTP server:** stdlib `serve_forever` wakes every 0.5 s; `EventServer` blocks
  in `select` until a connection, and `shutdown` makes one. An MCP server left running is reaped
  by a blocking wait in a thread instead of `Popen.wait(timeout=...)`.
- **Attempt loop:** wakes on the harness exiting, a proxy saving a divergence or live time starting,
  and otherwise sleeps until the nearer of the attempt and time-limit deadlines.
- **Container start:** checked once, since `docker start` returns when the container's process runs.
- **Settling on background jobs:** blocks on the jobs' exit events (pidfds) through a waiter copied into
  the environment, and lists processes again only after an exit.
- **`--ready`:** now a single command that blocks until the services are up (principal's choice).
- **Idle settling:** `--idle` stays the per-step check, and a new `--idle-wait` is the blocking wait a
  rebuild runs once (principal's choice). Without it the rebuild notes `not_idle` and does not wait.

The waiter's `file` mode waits for a file to match a pattern through inotify, so an environment can
build both blocking commands from events.

## Consequences

`--ready` changes meaning: a check like `pg_isready` that returns at once now fails the attempt
unless the services are already up. The waiter needs Linux (pidfd, inotify) inside the environment,
as process listing already did.

`tests/test_docker.py` stays, though it averages over 5 s a test, against Tests rule 9: it is the only
proof record and rebuild work in a real container (principal's choice, 2026-12-31).

---
type: architecture
title: "resumable-evals: Resume a Failed Eval Episode from Its Recording"
description: "The workspace package that records every model and tool call of an episode and, after a failure, rebuilds a fresh environment by replaying them, waiting only on events."
resource: "packages/resumable-evals/src/resumable_evals/orchestrator.py"
tags:
  - architecture
  - resumable-evals
  - record-replay
  - polling
timestamp: "2027-01-02T00:00:00Z"
status: draft
sources:
  - "packages/resumable-evals/pyproject.toml"
  - "packages/resumable-evals/README.md"
  - "packages/resumable-evals/docs/DESIGN.md"
  - "packages/resumable-evals/src/resumable_evals/__init__.py"
  - "packages/resumable-evals/src/resumable_evals/__main__.py"
  - "packages/resumable-evals/src/resumable_evals/clock.py"
  - "packages/resumable-evals/src/resumable_evals/compare.py"
  - "packages/resumable-evals/src/resumable_evals/environments.py"
  - "packages/resumable-evals/src/resumable_evals/mcp_proxy.py"
  - "packages/resumable-evals/src/resumable_evals/model_proxy.py"
  - "packages/resumable-evals/src/resumable_evals/orchestrator.py"
  - "packages/resumable-evals/src/resumable_evals/rebuild.py"
  - "packages/resumable-evals/src/resumable_evals/recording.py"
  - "packages/resumable-evals/src/resumable_evals/relay.py"
  - "packages/resumable-evals/src/resumable_evals/waiter.py"
  - "packages/resumable-evals/src/resumable_evals/shim/randpin.c"
  - "packages/resumable-evals/examples/claude-code/Dockerfile"
  - "packages/resumable-evals/examples/claude-code/counter_mcp_server.py"
related:
  - "okf/adrs/adr-0131-resumable-evals-package.md"
depends_on: []
implements:
  - "okf/adrs/adr-0131-resumable-evals-package.md"
supersedes: []
stale_after: "2027-06-30"
---

# resumable-evals: Resume a Failed Eval Episode from Its Recording

`packages/resumable-evals` is a uv workspace member, imported with its history from
`Froredion/resumable-eval-envs` ([ADR-0131](../adrs/adr-0131-resumable-evals-package.md)). Nothing
in the app, the worker or the lanes calls it yet: it runs from its own CLI, `resumable-evals`.
Its design doc, `packages/resumable-evals/docs/DESIGN.md`, is the source of truth for record and
rebuild semantics. This note covers how it sits in this repository and how it waits.

## What it does

Two proxies on the host record every model call (Anthropic Messages API) and every stdio MCP tool
call of an episode, appending and fsyncing each one before the call returns. After a failure, the
orchestrator starts a fresh environment (a container from the image, or a directory copy), and the
unmodified harness fast-forwards on recorded model replies. Tool calls are re-executed and each result is
checked against the recording. A mismatch is a divergence, saved as `<recording>.diverged.json`.
`episode.json` tags resumed episodes so they can be reported apart.

When an attempt ends, the model proxy is closed after its server stops, so a model request still
in flight gets a 503 and writes nothing to the recording, the clock or a divergence report that the
next attempt reads, and one still queued behind it gets the 503 without reaching the model API. An MCP connection is shut down, not only closed, when its server exits, so the
harness sees EOF. Harness, probe and MCP commands expand only `{workdir}` and `{mcp_config}`; other
braces pass through as written.

## How it waits

No part of the package re-checks state on a timer (Code rule 10):

- **An attempt** waits on one event, set when the harness exits, when either proxy saves a divergence
  (`on_diverge`) and when live time starts counting (`on_live`). Between events it sleeps until the
  nearer one-shot deadline: `--attempt-timeout`, or the time limit's remaining live time. Both clocks
  start before the harness process does, so its first request is timed.
- **A container's start** is checked once after `docker start`. A start that fails, or setup after
  it that fails before the harness runs, is a failed attempt, retried while attempts remain; setup
  tears down the proxies and listeners it made first.
- **The model proxy's HTTP server** (`EventServer`) blocks in `select` with no timeout, where the
  stdlib's `serve_forever` wakes every 0.5 s; `shutdown` wakes it with one connection of its own.
- **An MCP server** still running after its stdout closes is reaped by `wait()` in a thread, with a
  one-shot 10 s deadline, not `Popen.wait(timeout=...)`, which sleeps and re-checks.
- **Settling** on background jobs (Docker, `--settle-timeout`) lists the processes, then runs the waiter
  in the environment, which blocks on the extra processes' pidfds until they exit or the settle time
  runs out. It lists again only after that wait returns.
- **`--ready`** runs once before the harness and must block until the services are up.
- **`--idle`** is run once as each reply is recorded. On rebuild, where the original run was idle and
  the check now fails, **`--idle-wait`** runs once and must block until idle; without it the rebuild
  notes `not_idle` in `settle_timeouts` and goes on.

`--ready` and `--idle-wait` get `RESUMABLE_EVALS_TIMEOUT` and `RESUMABLE_EVALS_WAITER`, the waiter's
path inside the environment. Its `file` mode blocks until a file matches a pattern, re-reading it
only on inotify events, and watches the nearest existing ancestor of a directory not yet there. When the kernel drops a watch (`IN_IGNORED`, its directory removed or renamed over) or the directory or any ancestor is moved away (`IN_MOVE_SELF`, watched on every ancestor for that alone, and on each symlink on the path itself), the next pass watches the path again. A waited file that is a symlink also has its resolved directory watched, recomputed each pass, so a retargeted link is followed.
The `pids` mode needs Python 3.9 in the image. The Docker tests use the `file` mode to wait for
Postgres's `postmaster.pid` and for the queue fixture's pending count. The harness never sees the waiter's variable.

## Tests

`uv run pytest packages/resumable-evals` runs 129 tests. The 32 in `tests/test_docker.py` carry the
`docker` marker, so they run only with `-m docker` or `make test-docker`; they build two images and
skip without Docker. The suite is in CI's `tools` shard and its `src` in `make type-py`. That file averages over 5 s a test and is kept against Tests
rule 9, as the only test of record and rebuild in a real container (ADR-0131).

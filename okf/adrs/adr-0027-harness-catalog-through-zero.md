---
type: adr
title: "ADR-0027: The Harness Catalog Reaches the Web as Stored Rows, Rewritten on Release Apply Only Where They Changed"
description: "The harness catalog, built from installed code, is stored in harness_catalog once per successful main-VM release apply after health checks with Zero enabled, rewriting only rows whose digest moved; each row says why each source view cannot be browsed here, and the harness pages read it through Zero with REST as the fallback."
tags:
  - adr
  - harnesses
  - zero
  - display
timestamp: "2026-12-12"
status: stable
related:
  - "okf/architectures/harness-library.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/runbooks/main-vm.md"
  - "okf/runbooks/isolated-worktree-dev-stack.md"
depends_on:
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-470"
  - "https://linear.app/standard-environments/issue/STA-463"
---

# ADR-0027: The Harness Catalog Reaches the Web as Stored Rows, Rewritten on Release Apply Only Where They Changed

## Status

Accepted on 2026-12-09 (STA-470); amended on 2026-12-12 to enforce the 2026-12-06 single-release-writer ruling (Option A): catalog publication moved out of API startup and into `infra/main-vm/ge-release.sh` after health checks.

## Date

2026-12-09 (amended 2026-12-12)

## Context

`/harnesses` and `/harnesses/<name>` read `GET /agents/catalog` on every visit, and the catalog is
built from installed code (Harbor's factory and `okf/agents/catalog.json`), so it changes only with a
release. The source page opened every harness on its original view, and 20 originals cannot be browsed
here: 18 Harbor built-ins such as `claude-code` opened on a 404 shown as a warning, and the two Hugging Face
originals (`pathology-json-agent`, `digital-hospital-role-agent`) on the muted outside-GitHub notice. Those
two have no Harbor adapter either, and 12 benchmark harnesses have an original but no adapter.

On the main VM, `infra/main-vm/ge-release.sh` starts the new `api` container beside the old one on
`:8001` (`SO_REUSEPORT`) during swaps. When each API container wrote `harness_catalog` at startup (with
`retry_beside`), an older container restarting or retrying during the overlap could acquire
`LOCK TABLE harness_catalog IN EXCLUSIVE MODE` after the new container and leave older rows stored
until the next successful publication while deployment reported `healthy`. An automatic restart of an
old container is not a requested rollback.

## Decision

1. **Release-owned stored rows.** `harness_catalog` holds one row per catalog entry: the item, its list
   position, and a digest over both plus the reasons below. API startup does not write `harness_catalog`
   and arms no background retry (`retry_beside`). Instead, `infra/main-vm/ge-release.sh` runs one
   non-gating step in the selected API image once `healthy_within` passes and before reporting `healthy`,
   wrapping the publisher process in one in-container deadline using the existing `HEALTH_TIMEOUT` budget:
   `compose run --rm --no-deps -T api timeout --foreground --signal=KILL "${HEALTH_TIMEOUT}s" python -m ge_api.services.harness_catalog`.
   If `HEALTH_TIMEOUT` is zero or otherwise not a positive integer, the step skips with a warning rather
   than launching `timeout 0s` (which would disable the deadline) or failing deployment. Using `SIGKILL`
   around the whole Python process bounds lock waits, stalled queries, and stuck `to_thread` worker
   threads under one budget (no arbitrary new duration, second cleanup budget, polling, detached writer,
   or deployment gate); it bounds the publisher inside the container, not Docker container startup or a
   Docker daemon stall. With Zero enabled, that command builds the catalog and, under
   `LOCK TABLE harness_catalog IN EXCLUSIVE MODE`, upserts only rows whose digest moved and deletes
   entries no longer built, so an unchanged catalog writes nothing. It logs actual `entries`, `written`,
   and `removed` counts through `ge_core.process_logging.info_line`, keeping the line visible under the
   API's `WARNING` root. On degraded Harbor discovery it logs a warning and returns without opening a
   database transaction or touching `harness_catalog`; on a runtime/database failure its transaction rolls
   back (leaving the previous committed rows intact) and the CLI logs only the exception class (and guards
   `dispose_engine()` the same way) without failing deployment. If `SIGKILL` terminates the process before
   commit, PostgreSQL rolls back uncommitted work when the connection closes; if `SIGKILL` arrives after
   commit, the committed rows stand and the outcome is unknown to the watcher. With Zero disabled it skips
   cleanly.
2. **Two reasons, not one flag.** Each row records why its original and its adapter view cannot be
   browsed here (`original_unavailable`, `adapter_unavailable`): the tree route's own refusal, or the
   import failure of a Harbor agent whose module does not load. `GET /agents/catalog` returns them too.
3. **Zero first.** `useAgentCatalog` answers from `harnesses.catalog` and asks REST only when Zero is off,
   its read is withdrawn, the table has no rows, or a row fails the wire schema; the launch selectors share the hook.
4. **Default view.** With no view in the address, the source page opens on the adapter only when the
   original cannot be browsed and the adapter can, else on the original. A view with a reason shows it
   as muted status, requests no tree, and counts as the page's settled content for `page_load`.

## Alternatives considered

- **Publish at each API start with `run_beside` / `retry_beside` (2026-12-09 implementation, retired).**
  Overlapping `SO_REUSEPORT` swaps allow a crashing/restarting or retrying old API container to overwrite
  newer rows after the new container commits, without failing deploy health checks. It also ran Harbor
  class imports on every API crash restart.
- **One digest for the whole catalog.** A single changed entry would rewrite all 74 rows and send Zero
  74 changes; a digest per row rewrites only what moved and still writes nothing when nothing did.
- **One "original can be browsed" flag.** It would send the two Hugging Face harnesses to an adapter
  that does not exist and leave the 14 adapter-less views on a warning 404.
- **REST with a longer browser cache.** Still a REST read where a stored row and its event exist.

## Consequences

- Because updated API processes cannot publish `harness_catalog` at startup and arm no background retry,
  only the single `ge-release.sh` step invoked in the selected release image after `swap` and
  `healthy_within` writes the table. That closes overlapping-container and off-VM startup stale-writer
  races without relying on `healthy_within` to prove every old container is gone, and without adding a
  schema migration, version column, timer, or deployment gate.
- Intentional rollbacks remain supported: rolling back re-applies the target release through
  `ge-release.sh`, which runs the target image's catalog publisher and restores that release's rows.
- Transition and older-image compatibility: when `ge-release.sh` applies an older image that carries the
  prior startup writer without the CLI entrypoint, `python -m ge_api.services.harness_catalog` exits 0 as
  a no-op while that image's own startup writer runs; an image predating the module logs a non-gating
  warning and still reports `healthy`. If a release applies the new API image before `ge-release.sh` is
  updated, prior stored rows stay intact until the updated release script runs.
- A failure or degraded Harbor discovery during the release step leaves the last good rows in place until
  the next release or reapply (no retry timer and no gate); an empty table falls back to REST.
- Isolated local Zero stacks do not run `ge-release.sh`, so developers populate `harness_catalog`
  explicitly with `GE_API_ZERO_ENABLED=true uv run python -m ge_api.services.harness_catalog` (otherwise
  local pages fall back to `GET /agents/catalog`). Non-Zero local stacks need no seed and write nothing.
- With Zero off, REST answers as before, with the same two reasons.

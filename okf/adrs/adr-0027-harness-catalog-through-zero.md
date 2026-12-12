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
   non-gating step once `healthy_within` passes and before reporting `healthy`, targeting the running
   `api` container ID of the selected `control_plane` image (`docker ps -q` filtered by
   `status=running`, `label=com.docker.compose.project=ge`, `label=com.docker.compose.service=api`,
   `label=com.docker.compose.oneoff=False`, and `ancestor=<selected image>` — never bare `compose exec`
   or a guessed slot, creating no extra container, adding no privilege, and using the existing runtime
   user `65532:65532` and shared `/run/ge` tmpfs). If zero or multiple running containers match, it logs
   a warning and skips without invoking a wrong image or failing deployment. If `HEALTH_TIMEOUT` is zero
   or otherwise not a positive integer, the step skips with a warning rather than running unbounded.
   Selection and `docker exec` share one host-side process-group deadline (`timeout --signal=KILL
   "${HEALTH_TIMEOUT}s"` without `--foreground`, killing any Docker plugin or child holding stdout/stderr)
   and pass one shared integer-second expiry (`date +%s` + `HEALTH_TIMEOUT`, 1-second granularity) into
   the target container's `sh -c`: zero or negative remaining time exits `124` before Python launches (so
   a late-starting exec cannot write), remaining seconds are capped at `HEALTH_TIMEOUT` against backward
   clock steps, and `exec timeout --foreground --signal=KILL "${left}s" python -m
   ge_api.services.harness_catalog` bounds lock waits, stalled queries, and stuck `to_thread` workers
   under that same expiry (no arbitrary new duration, second cleanup budget, polling, detached writer, or
   deploy gate). This host deadline bounds the publication step and cannot guarantee recovery of the
   entire watcher from a globally dead Docker daemon. Because `docker exec` writes to the client rather
   than Docker's `gcplogs` driver, its output reaches `ge-release.service` (systemd journal / stderr)
   rather than `gcplogs`. With Zero enabled, the publisher builds the catalog and, under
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
   Amended 2026-12-12 (STA-463): a page whose address names no view, revision or file and that opens
   while the reader's replica is still starting (a full load, or a click made before startup finishes)
   asks `GET /harnesses/<name>/tree?view=default` once, beside the catalog. The API picks the view by the
   same rule (`default_view`, held to the page's `defaultHarnessView` by one shared table) and answers that
   view's tree, or, for a harness with nothing to browse, that view's reason with HTTP 200, reading no tree
   and contacting no upstream; an address with no `view` still means the original. While no catalog, tab or
   Refresh has ruled it out, the page also reads the selected file of that tree. It shows nothing from
   either until the catalog has a row for this harness that opens the same view as browsable; the page's
   first tree read then takes the early tree once, and its first file read the early file, instead of
   asking again. The first catalog answer decides for good: one that names another view, an unbrowsable
   one, no row or an error drops them, a later live change never brings them back, and the page reads as
   above. `page_load` still waits for the catalog.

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
- **Only the catalog sooner, for the default view.** Registering the catalog query before the replica
  connects, within the default header budget, improved complete content by a paired median of 25 ms cold
  and -0.5 ms warm, missing the 100 ms target. Sending it in the connection upgrade with a larger header
  budget delivered the catalog about 260 ms sooner in a local fixture, and is not verified through the
  production ingress. It shortens the wait for the catalog; the early default read overlaps the separate
  wait for the tree and file with it, so neither replaces the other.
- **A catalog snapshot in the server render, so the page knows the view at once.** A second catalog read
  path that Zero would deliver again, and the browser replica cannot be seeded from it.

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
- On a load decision 4's amendment applies to, the two harnesses with nothing to browse send one tree
  request, answered 200 with the reason, where they sent none; and a tab click made while the early tree
  read is in flight waits for it, because source admission takes one tree read per reader at a time.
- `default_view` reads the API's installed code and the page decides from the stored row, so while the
  rows lag a release (between its swap and its publication step, or after that step skipped or failed)
  they can name different views; the page then discards the early reads and opens the row's view as
  before.

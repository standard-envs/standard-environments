---
type: adr
title: "ADR-0060: Freeze API startup heap in _GracefulServer.startup"
description: "Call gc.collect() and gc.freeze() in ge_api.serve._GracefulServer.startup after uvicorn finishes lifespan initialization so generation-2 GC passes skip the ~1.9M-block startup graph, and build the routes and agent classes before the port is taken."
resource: "services/api/src/ge_api/serve.py"
tags: [adr, api, gc, performance, uvicorn]
status: stable
timestamp: "2026-12-26"
sources:
  - "services/api/src/ge_api/serve.py"
  - "services/api/src/ge_api/main.py"
  - "services/api/src/ge_api/performance.py"
  - "services/api/tests/test_serve.py"
related:
  - "okf/architectures/gcp-control-plane.md"
  - "okf/runbooks/main-vm.md"
  - "okf/architectures/live-events.md"
---

# ADR-0060: Freeze API startup heap in _GracefulServer.startup

## Context

Importing `ge_api.main` and running stubbed API lifespan startup leaves ~1.86M–1.96M allocated
blocks (~686k–687k GC-tracked objects) in generation 2 (`1,961,449` blocks / `687,122` tracked
objects locally on Python `3.13.12`, where `gc.collect(2)` takes a median `257.803 ms`).
Over a 24 h production window (`2026-12-16T00:52:00Z`–`2026-12-17T00:52:00Z`), Cloud Logging
recorded `357` `gc_full_pass` events across API containers:

- `loop: true` (`n=251`): `wall_ms` median `1,336.03`, p95 `2,493.11`, max `5,796.14`
  (`allocated_blocks` `2,673,294`–`6,151,672`, median `4,045,993`).
- `loop: false` (`n=106`): `wall_ms` median `595.78`, p95 `1,143.30`, max `1,626.34`
  (`allocated_blocks` `1,963,937`–`3,741,845`, median `2,660,540`).

## Decision

1. **Freeze after `uvicorn.Server.startup` in `services/api/src/ge_api/serve.py`.**
   `_GracefulServer.startup` awaits `super().startup(sockets=sockets)`, then calls `gc.collect()`
   (to collect transient startup cycles) and `gc.freeze()` (moving remaining startup objects to the
   permanent generation) without calling `gc.unfreeze()` on shutdown.
   In `uvicorn==0.52.3` (`uvicorn/server.py`, `Server.startup` lines `106–196` called by
   `Server._serve` lines `83–104`), `await self.lifespan.startup()` completes before `Server.startup`
   creates listeners and returns, and before `Server.main_loop()` serves requests.
   Since 2026-12-22 (PR 4210), between `super().startup()` and the collect, it also writes uvicorn's
   `Uvicorn running on` line (`_log_started_message`), which uvicorn skips for sockets passed in and
   which `ge-release.sh` waits for before it swaps the api (`okf/runbooks/main-vm.md`).
2. **Why `_GracefulServer.startup` instead of `_ports_lifespan`.**
   Pytest's root `conftest.py` (`pytest_collection_finish`) already calls `gc.freeze()` on
   ~1.03M collected objects so `forget_fastapi_callables` scans only per-test allocations.
   Freezing inside `_ports_lifespan` would either undo `conftest.py`'s freeze on `gc.unfreeze()`
   in `finally:` or freeze each test's app graph permanently across hundreds of `lifespan()` runs.
   Putting `gc.freeze()` in `_GracefulServer.startup` limits freezing to the production server
   entrypoint (`ge_api.serve`).
3. **Build before the port what the first requests would wait for (2026-12-24, STA-1573).**
   `ge_api.serve.main` calls `_build_early` between `config.load()` and `bind_shared`. It builds
   the routes of every included router (`fastapi.routing.iter_route_contexts`), which FastAPI
   otherwise builds on the event loop when a request first walks past them, and Harbor's agent
   classes (`native_agent_definitions()`). Both depend on the code alone, no stored row, and both
   end up in the frozen heap. Each build logs `early build step=<routes|agents> built=<n>
   seconds=<s>`. One that raises logs `early build failed step=<name>` and is left to the first
   request; the start goes on. A thread was not chosen: `site_counts` already imports the classes
   in one after the start, and `/agents` still waited for its import lock.
4. **API-only scope (Code rule 8 parity).**
   Workers (`ge_worker`, `ge_orchestrator`) and `ge_gateway_runtime` are excluded from this change:
   none of them installs `time_loop_steps`, logs `gc_full_pass`/`loop_slow_step`, or serves the
   API's live HTTP/SSE event loop (`ge_gateway_runtime` also omits `ge_core`, `sqlalchemy`, and
   `scipy`), and worker GC pause time has no measured baseline (Evidence rules 4–5).

## Consequences

- Locally on a stubbed lifespan (Python `3.13.12`), freezing startup objects cuts `gc.collect(2)`
  median duration from `257.803 ms` to `0.141 ms`. Production post-release speedup is **not yet
  measured**: post-deploy `gc_full_pass` `wall_ms` (median, p95, max split by `loop`) must be
  compared against the 24 h production baseline above (`loop: true` median `1,336.03 ms`,
  `loop: false` median `595.78 ms`).
- **Permanent-generation cyclic retention:** any cyclic object structure alive at `gc.freeze()`
  that is later replaced at runtime (for example, a replaced cache, settings object, or pool)
  stays immune to cyclic GC until process exit. Container RSS should be checked alongside
  `gc_full_pass` after release.
- **First requests (2026-12-24, scratch database, invented data).** First `/agents` of a process
  2.0-6.1 s before and 0.16-0.33 s after (eight starts each); first `/github/review-runners`
  0.40-0.57 s before and 6-12 ms after (four each). The routes took 0.6-1.5 s there and the agent
  classes 1.9-4.5 s, and the process was ready 2.5 and 3.3 s later (two runs, medians of ten
  starts each). Production's figure is not measured yet: the `early build` lines show it after
  the release, and the runbook says when the agent build comes out again.
- **A start with no old copy beside it is away longer by the builds.** `ge-release.sh` keeps the
  old copy serving until the new one listens, which held for all 389 API starts from 2026-12-11
  to 2026-12-24; a crash restart or a VM boot has no old copy.
- **One-time post-listen startup stall:** `uvicorn.Server.startup` creates the `SO_REUSEPORT`
  listening socket before returning, so the synchronous `gc.collect()` right after
  `super().startup()` runs once before `Server.main_loop()` starts serving and can delay early
  connections or probes queued on that new listener (~`258 ms` locally).
- No timers, caps, or polling are introduced.
- Post-startup heap growth (`~1.2M–2.9M`+ `allocated_blocks` above startup in production logs) is
  tracked separately (`EXP-API-RUNTIME-HEAP`).

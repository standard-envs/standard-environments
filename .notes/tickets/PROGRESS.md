# Progress — 0 to 1

The loop's state file. One row per ticket, updated as rounds land. `make check`
must be green and a review must have run before any row moves to DONE.

## Definition of a round

1. Pick the lowest-numbered ticket whose `depends_on` are all DONE.
2. Implement it. Tests first where the ticket's acceptance names a test.
3. `make check` green (lint + 540+ tests). A red gate does not land.
4. `/code-review xhigh` on the round's diff; findings appended to the ticket
   under `## Review`, including the ones not fixed.
5. Commit with the ticket id in the subject. Update this file.

## Wave 0 — must land before any ticket dispatches

| item | status | evidence |
|---|---|---|
| Repo initialized on `main`, `.notes/` tracked | DONE | `1b94441` |
| Manifest refreshed (`harbor sync`, 480 digests) | DONE | 12/12 spot-check vs our packer |
| Alembic single-head assertion | DONE | `test_exactly_one_alembic_head` |
| `make check` as one gate | DONE | lint + 540 tests, ~17s |
| CI on push/PR, Postgres 18, docker suites deselected loudly | DONE | `.github/workflows/ci.yml` |
| Reserved revision ids written into the schema tickets | TODO | |

## P0 — the wave

Order is dependency order. `003` is closed by the manifest refresh above.

| id | title | status |
|---|---|---|
| 001 | packer determinism harness | DONE |
| 002 | pin Harbor 0.21.0, digest conformance | DONE |
| 003 | reconcile drifted corpus | DONE (Wave 0) |
| 004 | trust manifest, spot-check sample | DONE |
| 005 | **layers** — per-file CAS, shared bytes once | IN PROGRESS (store built: 480 tasks -> 11.32 GB, 15.0x) |
| 006 | full corpus ingest (480 rows) | TODO |
| 007 | task visibility | TODO |
| 008 | fork lineage | TODO |
| 009 | void is not zero | TODO |
| 010 | server-side validity gate | TODO |
| 011 | CLI against real Harbor | TODO (R30 rename `ng`→`ge` landed on `t011-rename`; loop-vs-Harbor work outstanding) |
| 012 | base image contract check | TODO |
| 013 | job/trial ingest backfill | TODO |
| 014 | one task through our queue | TODO |
| 015 | **P0 exit** — apex task end to end | TODO |
| 016 | judge failure hardening | TODO |
| 017 | image origin | TODO |
| 018 | composed image builder | TODO |
| 019 | test suite + CI | PARTIAL (CI + gate done; web tests outstanding) |

## Standing rule (principal, 2026-08-17)

**Never stop progress until complete.** Resolve blockers rather than reporting them; execute
with extreme precision. Where something is genuinely unknown, do everything that does not
depend on it, state the assumption in the ticket, and keep going. Approval is not required
between rounds.

## Known risks accepted by ruling

- **R31, shared database.** No per-worktree databases. The suite drops and
  recreates schema, so two worktrees testing at the same moment can interfere.
  Revisit only if it actually bites.
- **D3 resolved.** Archive format v2 adopted; existing `archive_digest` values
  are re-derivable. R26 deletes those rows anyway.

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
| Reserved revision ids written into the schema tickets | DONE | 007/008 use `007a1b2c3d4e` |

## P0 — the wave

Order is dependency order. `003` is closed by the manifest refresh above.

| id | title | status |
|---|---|---|
| 001 | packer determinism harness | DONE |
| 002 | pin Harbor 0.21.0, digest conformance | DONE |
| 003 | reconcile drifted corpus | DONE (Wave 0) |
| 004 | trust manifest, spot-check sample | DONE |
| 005 | **layers** — per-file CAS, shared bytes once | DONE (480 -> 11.32 GB, 15.0x; 100 tasks hit the 5.31 GB floor exactly) |
| 006 | full corpus ingest (480 rows) + complete package | DONE (480 rows, 0 failed, 158.7s; package 11.33 GB / 181.47 GB logical, 16.0x; `world/` cost **0 bytes**) |
| 007 | task visibility | DONE (private by default; predicate + trigger; 33 tests) |
| 008 | fork lineage | DONE (folded into 007's migration `007a1b2c3d4e`) |
| 009 | void is not zero | DONE (exceptions + `gate_error` taxonomy, 6-value read model; 591 tests) |
| 010 | server-side validity gate | DONE (a **ladder** — nop free first, oracle queued only behind a clean nop; `ge/gate-probe` climbs to 0.0/1.0, `ge/nop-positive` stops on the free rung; 19 gate tests, 687 python) |
| 011 | CLI against real Harbor | TODO (R30 rename `ng`→`ge` landed; loop-vs-Harbor work outstanding) |
| 012 | base image contract check | DONE (`ge-minimal` certifies; apex fails on a silent `collect`) |
| 013 | job/trial ingest backfill | DONE (30 corpus trials over 21 job dirs -> 37 trials / 61 rewards / 20 cost rows; join 18/37 with an exact cut at the re-pack; `credential_source` enum, default `unknown`; **16 of 46 trial `result.json` on disk are damaged upstream** — every literal `1` rewritten as `[REDACTED]`, reversible, verified two ways, repair command in the ticket, not run — and are now reported `unreadable` rather than pending; 705 python) |
| 014 | one task through our queue | DONE (`POST /jobs` + `ge-ingest job-submit`; a real `ge/gate-probe` run submit->materialise->`harbor run`->ingest in 14s; restart proved by `kill -9` on a live worker — same harbor pid, `attempts` unchanged, one output dir; 402/exit-2 refusal with nothing enqueued; **no migration**; runbook at `.notes/runbooks/worker-loop.md`; 14 new tests, and the restart test verified by three mutations rather than by passing) |
| 015 | **P0 exit** — apex task end to end | DONE (real apex task `cw134-aditi-01`, **forked** to `cw134-aditi-01-t015` — 117 of 118 blobs shared, one new `task.toml`; gate **nop 0.0 / oracle 1.0**, 0 exceptions, oracle judged by a **codex OAuth** judge, 8/8 criteria; one real trial **claude-code on claude-sonnet-5, reward 0.0 / mean_score 0.667**, 5 of 8 criteria, 1m38s, 0 exceptions, no USD billed. Two defects found and fixed on the way: `harbor run` needed `--yes` or every task that interpolates a host variable in `[verifier.env]` dies on an unanswerable prompt, and `task_job_config` was writing a top-level `models` key Harbor silently drops — **every model selection had been a no-op**. Open: an OAuth-paid trial still records `credential_source = unknown` (103's column, safe direction)) |
| 016 | judge failure hardening | TODO |
| 017 | image origin | DONE (`image_origin` NOT NULL no default + corpus FK; backfill 4 imported / 1 platform; 668 tests) |
| 018 | composed image builder | DONE (build spec content-addressed; `image compose` builds+certifies; cache hit proven, same image digest; composed 45 MB vs apex 5.42 GB; E2E `harbor run` reward 1.0; 746 tests + 8 docker) |
| 019 | test suite + CI | PARTIAL (CI + gate done; web tests outstanding) |

## Standing rule (principal, 2026-08-17)

**Never stop progress until complete.** Resolve blockers rather than reporting them; execute
with extreme precision. Where something is genuinely unknown, do everything that does not
depend on it, state the assumption in the ticket, and keep going. Approval is not required
between rounds.

## Pulled forward — the demo wave

Not P0. Pulled ahead of the P1 wave because the principal is judging the product by looking at
it, and these are what make there be something to look at. Tracked here rather than in `p1/`
so the frontier check sees them.

| id | title | status |
|----|-------|--------|
| 101 | credential vault + the user section (main user, no auth; consumed as env vars) | IN PROGRESS |
| 015 | real run: clone a task, nop + oracle, one claude-code Sonnet 5 trial, codex judge, all on OAuth | DONE (fork `cw134-aditi-01-t015`; nop **0.0** free, oracle **1.0** on a codex OAuth judge 8/8, claude-code on **claude-sonnet-5** reward **0.0** / mean_score **0.667** 5/8, 1m38s, 0 exceptions, no USD billed. Real trajectory (ATIF-v1.7) at `.ge-data/runs/e43bef36-…/…/agent/trajectory.json`; trial row `000b47d3-08d6-4288-9c28-232065a5758c`. Re-verified against 101's vault on HEAD: the vault cannot complete an apex ladder yet — one credential per job when a trial needs two, and the Codex mapping sets `CODEX_ACCESS_TOKEN`, which makes rewardkit attempt an access-token login a ChatGPT subscription rejects. Both raised with 101, neither worked around) |
| ui  | trajectory viewer, verifier/gate ladder, failure modes, hinting rungs | DONE (411 web tests, build exit 0 under pipefail; all 7 review findings fixed — incl. the gate that read `passing` on an unmeasured nop rung; provenance strip names the missing **input**, not the missing feature; badge reads "credential in artifact" because masking is render-only — see 020) |

The ordering logic, so it is not re-litigated: the vault is what turns "we read a token off
disk" into "a user has credentials", 015 is what produces a real trajectory rather than a
fixture, and the UI is what makes it legible. Each is useless without the other two.

Downstream once these land: 102 (which models a user may run, derived from what they stored),
103 (`credential_source` eligibility now that a run can record something better than
`unknown`), 104 (launch a run from the platform), 105 (live trajectory stream), 106 (verifier
phase and criterion results).

## Known risks accepted by ruling

- **R31, shared database.** No per-worktree databases. The suite drops and
  recreates schema, so two worktrees testing at the same moment can interfere.
  Revisit only if it actually bites.
- **R31's shared tree also broke the alembic convention.** The convention
  assumed each ticket sits in its own worktree, so every migration could keep
  `down_revision = e7a2c8b41f36` and be rebased at merge. With one shared tree
  there is no merge step: each new migration file adds a head immediately and
  `test_exactly_one_alembic_head` goes red for every agent at once. Current
  chain is `e7a2c8b41f36 -> 009 -> 007 -> 012 -> 017 -> 010a -> 010b -> 013`,
  rebased in place as each landed. Whoever adds the next migration chains onto
  the current head rather than the pre-wave one. It bit again in 013: 013 and
  018 both declared `010b1c2d3e4f`, two heads, and every database-backed test
  errored at fixture setup rather than failing with anything that named the
  cause. 018 was rebased onto 013.

- **Harbor conformance does not run on CI (found in 006, owner: 002).**
  `pytest.importorskip("harbor")` cannot detect the real Harbor's absence:
  `harbor-rewardkit` contributes `harbor.cli` and `harbor.leaderboard` to the
  same namespace package, so the import succeeds and the skip never fires. The
  four conformance tests then fail on `from harbor.publisher...`. Harbor is an
  optional extra (`ge-core[harbor]`) and CI runs `uv sync --all-packages`,
  which does not install it — confirmed by `uv sync --all-packages --dry-run`
  reporting `Would uninstall ... harbor==0.21.0`, not by inference. 006 changed the guard to
  `importorskip("harbor.publisher.packager")` so absence skips as designed, and
  reinstalled `harbor==0.21.0` locally so they run (28 passed). Skipping is the
  honest failure mode, not a fix -- whether CI installs the extra is 002's call.

- **D3 resolved.** Archive format v2 adopted; existing `archive_digest` values
  are re-derivable. R26 deletes those rows anyway.

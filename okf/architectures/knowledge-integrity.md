---
type: architecture
title: "OKF Integrity and Maintenance"
description: "Internal evidence vocabulary, critical source coverage, and merge-base freshness enforcement."
resource: "packages/ge-okf/src/ge_okf/impact.py"
covers:
  - "packages/ge-okf/src/ge_okf/**/*.py"
  - "okf/coverage-policy.json"
  - ".github/workflows/ci.yml"
  - ".github/workflows/tests.yml"
  - "scripts/run_touched_tests.py"
tags: [okf, documentation, integrity]
timestamp: "2026-09-25T19:00:00Z"
status: stable
verified:
  by: "controller"
  at: "2026-09-25T19:00:00Z"
  method: "PR 500 round 2 (2026-09-25): the pre-push gate (scripts/run_touched_tests.py okf_gate) now runs ge-okf validate --strict, impact with okf/coverage-policy.json, and freshness --no-strict against the merge base the hook records per pushed revision, and okf/ paths are no longer dropped as metadata, so a notes-only push is checked; the section above and README were read against the script; test_repo_tooling pins both (fail before, pass after); cli ci-gate, repo-tooling and migration-workflow suites green (115). Earlier: PR 500 round 1 (2026-09-25): the Tests workflow resolves OKF_BASE as the ref's merge base with origin/main instead of falling back to github.sha, so a dispatched run no longer compares HEAD with itself; the section above says so; test_repo_tooling pins it. Earlier: CI trim (2026-09-25): ci.yml now runs one step on main pushes only (the run Migrate database waits for, by name and file); the test, lint and OKF jobs moved unchanged to tests.yml (workflow_dispatch only); the new section and the audit wording were read against both workflow files and migrate-database.yml; the pre-push hook message for unmapped paths now says they get no behavioral tests and names GE_PRE_PUSH_FULL=1 instead of pointing at CI; cli ci-gate and repo-tooling suites and the migration-workflow test green (113). Earlier: PR 484 round 1 (2026-09-23): shard weights now come from pytest collection (parametrized and class tests), partition count corrected to seven, test-suite audit counts corrected; cli ci-gate suite green. Earlier: ticket 483 (2026-09-23): the API suite is split into three shards balanced by test count (ci_test_paths.py, ci_test_plan.py api-3 row and derived shard_count, ci.yml reads the count from the matrix); CI test audit paragraph updated; cli ci-gate suite green. Earlier: source inspection, focused policy checks, and mocked Terraform tests"
  status: pass
---

# OKF Integrity and Maintenance

## Authority and evidence

OKF is an internal navigation and architecture layer. `.notes` is the owner's
private Obsidian companion, not a public documentation dependency to relocate.
Accepted decisions remain in ADRs; current architecture must say when their
implementation is partial or different. Prefer links over duplicated policy.

Use these evidence descriptions in maintained pages:

- **Implemented:** inspected source and its revision or dated reconciliation.
- **Deployed:** dated deployment record identifying environment and revision.
- **Runtime-proven:** retained acceptance artifacts for the exact tested route.
- **Planned:** an accepted design or linked work item without implementation proof.

`verified.method` describes the actual check. Schema/graph validation establishes
format and links, not semantic correctness or successful deployment. Never reset
timestamps merely to silence a warning. Leave historical observations dated.

## Critical-flow impact policy

`coverage-policy.json` declares required path patterns and exclusions with reasons.
The initial required flows are outcomes, submission/run groups, worker execution,
credentials, and harness/model routing, including their frontend consumers.
`resource`, local `sources`, and `covers` establish document mappings.

`ge-okf impact okf/ --base origin/main --policy okf/coverage-policy.json` requires
changed critical sources to have a mapping and governed changes to update a
covering concept. Removing mappings or narrowing policy in the same diff cannot
silently erase the merge-base requirement. Each revision applies its own exclusions;
a new or broader exclusion cannot waive a merge-base requirement in the same diff.
Explicit exclusions apply only to
unmapped paths; they cannot waive an existing document obligation. Tests and
generated contracts are excluded from mandatory mapping, not from their own gates.

Outside the required paths, unmapped files are reported as advisory. Policy changes
and exclusions are reviewable decisions, never automatically added by the checker.
Without `--policy`, the impact command preserves its earlier behavior.

A changed covering document satisfies the structural check; the command does not
read prose for meaning. Review the affected claim, and record why a behavior-neutral
change leaves the documented contract valid when that is the conclusion.

## Freshness comparison

`ge-okf freshness okf/ --no-strict --external-root .notes --base origin/main`
evaluates the working tree and merge-base files with the same clock and current
checker. The baseline uses committed source timestamps at that revision; it does
not execute code from the old tree or read the private notebook through its symlink.

The comparison fails on new warning/error identities (concept, rule, reason,
resource/target/upstream dependency, and relation). Existing errors still fail.
Existing warnings remain in the report; resolved findings are identified. Changes
to elapsed-day counts or human-readable messages do not create new identities.
An already-drifted concept's later source edits are still the impact gate's concern;
the freshness comparison is not a second source-change detector.

Strictness applies with or without `--base`: `--strict` (the CLI default) also
fails on existing drift and impending expiration warnings. The `Tests` workflow uses `--no-strict`
to retain the warning baseline while rejecting new findings. `--json` includes
both reports, introduced/resolved findings, and `is_current`. Optional
`--summary-file` appends a readable CI summary and requires `--base`.

That workflow publishes the JSON even when the comparison fails. Warnings becoming due solely
through time appear on both sides at the shared clock, so the ratchet is not an
operational reminder scheduler. Triage and review dates still need attention.

## Maintenance workflow

1. Read the relevant concepts before changing a critical behavior.
2. Update the implementation description or record a bounded unresolved claim.
3. Run package tests, strict graph validation, impact, and freshness comparison.
4. Regenerate committed graph exports after concept/link changes.
5. Keep unresolved findings in [freshness triage](../research/okf-freshness-triage.md).

The policy, checker, and CI have source coverage here. This document makes no claim
that public documentation or a hosted service rollout is complete.

## Tests run locally; CI records main (2026-09-25)

Tests, lint and the OKF checks run locally through the pre-push gate
(`.githooks/pre-push`), not on GitHub Actions. `.github/workflows/ci.yml` (still
named `CI`) runs one step on each push to `main` and nothing on pull requests; that
passing run is what `Migrate database` waits for, by workflow name and file. The
jobs described below moved unchanged to `.github/workflows/tests.yml` (`Tests`),
which runs only when dispatched by hand; its OKF freshness and impact steps compare
against the ref's merge base with `origin/main`, since a dispatch has no PR base.
`cli/tests/test_ci_gate.py` pins both workflows.

The pre-push gate (`scripts/run_touched_tests.py`) runs the three OKF checks the
static job ran: `validate --strict`, `impact` with the coverage policy, and
`freshness --no-strict`, the last two against the merge base the hook records for
each pushed revision. Paths under `okf/` count as a test surface, so a push that
only edits notes still runs them.

## CI test audit (2026-09-10)

The `Tests` workflow, when dispatched, runs the owner suites the diff touches using
the complete diff; shared Python
config selects all Python suites, while unmapped source paths select everything.
A full run keeps seven complete, disjoint Python partitions and Vitest.
The API suite is three of them (483): each shard job first runs `pytest --collect-only
-q` under the same marker filter, and `scripts/ci_test_paths.py` weighs each test file
by the cases pytest collected (parametrized and class tests counted as they run, with
a `def test_` scan as the fallback) and places the heaviest file on the lightest shard, so a
new file lands where there is room instead of reshuffling every file after it the way
the earlier positional split did (2026-09-23: three new files moved 78 of 133 and left
one shard at 2,114 tests against 1,609). The shard count is derived from the api rows
in `scripts/ci_test_plan.py`; the workflow reads it from the matrix.
The `full-tests` aggregate requires planning and static checks to pass and refuses
failure, cancellation or an unexpected skip in selected test jobs. Python test
jobs allow twelve minutes, with a ten-minute test step and a bounded 510-second
pytest command. This retains at least sixty seconds for shard preparation plus
the ten-second termination grace, and two minutes of job-level setup and cleanup
headroom. Individual tests retain their 60-second hang limit. Web tests retain
their nine-minute job, seven-minute step, and 390-second command limits. Logs and
JUnit reports are retained for fourteen days; timeouts remain failures, never
successful truncation.

Playwright and its launch/build tooling are retired. `make check-full` aliases
`make check`; touched-test dispatch supports Python and Vitest. The existing OKF
validation, merge-base freshness and impact policy remain in the static job.
See `docs/testing/test-suite-audit.md` for the disposition inventory, measured
validation and hosted acceptance evidence. Local pre-push checks use the complete
PR diff and run the union of touched surfaces. A full dispatched `Tests` run owns
downstream compatibility.
The full local contracts/check gate remains opt-in with `GE_PRE_PUSH_FULL=1`.

The static `Tests` job also pins Terraform 1.16.0 and runs the mocked LiteLLM GCP
module tests after a backend-free initialization. Those tests enforce the
CheaperInference catalog scheduler's OAuth identity, Cloud Run invoker grant,
runtime service account, exact secret set, and secret-access grant principals;
they do not read credentials or mutate live infrastructure.

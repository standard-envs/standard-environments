---
type: architecture
title: "OKF Integrity and Maintenance"
description: "Internal evidence vocabulary, critical source coverage, and merge-base freshness enforcement."
resource: "packages/ge-okf/src/ge_okf/impact.py"
covers:
  - "packages/ge-okf/src/ge_okf/**/*.py"
  - "okf/coverage-policy.json"
  - ".github/workflows/ci.yml"
tags: [okf, documentation, integrity]
timestamp: "2026-09-30T23:36:33Z"
status: stable
verified:
  by: "claude/terraform-pin"
  at: "2026-10-01T21:14:57Z"
  details: "Terraform 1.16.4 pin (claude/terraform-pin, 2026-10-01): the CI test audit names the mise-sourced pin, the TERRAFORM override and the required_version policy check. Earlier: Review on Sonnet 5.5 (principal, 2026-09-29): review_receipt.py REVIEW_MODELS accepts claude-sonnet-5-5 or claude-opus-5-5; CLAUDE.md Git rule 6 and the README name Sonnet 5.5; receipt paragraph updated. Re-read against review_receipt.py; test_review_receipt_accepts_a_sonnet_or_opus_5_5_review failed for Sonnet before, passes after; cli repo-tooling 111 passed. Earlier: Graph line numbers (PR 526 review): step 4 now states that an edge line_number is its paragraph first line, as parser.parse_markdown_ast computes it; a comment says the same at that code; behaviour unchanged. Re-read against parser.py and a regenerated graph.jsonl. Earlier: Annotated review base (PR 520): review_receipt.py compares the first word of scope.base with the merge base, so a review that writes '<sha> (merge-base of HEAD and origin/main)' is accepted and another SHA is still refused. Re-read against review_receipt.py; test_review_receipt_reads_the_sha_of_an_annotated_base failed before, passes after; cli repo-tooling 108 passed. Earlier: Dispatch OKF base (2026-09-27): a Resolve the OKF merge base step in the ci.yml lint job sets OKF_BASE to the PR base, else the push before, else git merge-base origin/main HEAD (assigned before use so a failing merge-base fails the step), and both freshness and impact read it, so a branch dispatch no longer falls back to github.sha; a dispatch on main still compares HEAD with itself, since nothing there is unmerged. README drops its PR-CI claims. Re-read against ci.yml, README and run_touched_tests.py; test_repo_tooling pins the base and runs the step without origin/main (each failed before, passes after). Earlier: PR 501 Devin shell round: CODE_SUFFIXES adds .js, .mjs, .cjs and .sh, so an unmapped script selects the full gate like unmapped Python; re-read against run_touched_tests.py. Earlier: PR 501 Codex round 5: _suites_naming derives owner suites for Makefile, .githooks, .github, scripts, okf and images paths from test files that name them; unmapped paths elsewhere keep the full-coverage fallback. Re-read against run_touched_tests.py and ci_test_plan.py. Earlier: PR 501 Devin web round: production_gate adds contracts to web-only pushes, since okf/coverage-policy.json requires notes for web files; test-only pushes stay without it because impact excludes tests. Re-read against run_touched_tests.py and the coverage policy. Earlier: PR 501 CodeRabbit/Devin round: make contracts runs ge-okf freshness --no-strict against origin/main and guards the LiteLLM Terraform commands on infra/litellm/gcp existing, since the shared hook runs this recipe on older trees; re-read against the Makefile and the paused lint job. Earlier: PR 501 Codex round 4: review_receipt.py also requires the reviewed head to descend from the merge base; run_touched_tests.py adds the suites whose tests name a changed scripts/ file and runs the shared hook Makefile contracts when the pushed tree Makefile differs; re-read against both scripts. Earlier: PR 501 Devin round: make contracts runs the LiteLLM GCP terraform init and test the paused lint job ran; the CI audit no longer credits main pushes with complete runs; re-read against the ci.yml lint job and the Makefile. Earlier: PR 501 Codex round 3: run_touched_tests.py maps infra/ to packages/ge-core/tests and cli/tests, the suites that read infra files (run bucket, LiteLLM proxy, dependency policy); re-read against those tests. Earlier: PR 501 one-pass review (principal, 2026-09-27: repeated Opus reviews exhausted usage limits): the hook passes .review to review_receipt.py, which accepts any completed Opus 5.5 receipt whose head is an ancestor of the pushed SHA (git merge-base --is-ancestor) and not the merge base, against the push merge base; verdict, severity and findings checks removed. Re-read against the hook, review_receipt.py and CLAUDE.md Git rules 6-7; cli repo-tooling and ci-gate tests green; the branch's real receipts pass. Earlier (main): Graph line numbers (PR 526 review): step 4 now states that an edge line_number is its paragraph first line, as parser.parse_markdown_ast computes it; a comment says the same at that code; behaviour unchanged. Re-read against parser.py and a regenerated graph.jsonl. Earlier: Annotated review base (PR 520): review_receipt.py compares the first word of scope.base with the merge base, so a review that writes '<sha> (merge-base of HEAD and origin/main)' is accepted and another SHA is still refused. Re-read against review_receipt.py; test_review_receipt_reads_the_sha_of_an_annotated_base failed before, passes after; cli repo-tooling 108 passed. Earlier: Dispatch OKF base (2026-09-27): a Resolve the OKF merge base step in the ci.yml lint job sets OKF_BASE to the PR base, else the push before, else git merge-base origin/main HEAD (assigned before use so a failing merge-base fails the step), and both freshness and impact read it, so a branch dispatch no longer falls back to github.sha; a dispatch on main still compares HEAD with itself, since nothing there is unmerged. README drops its PR-CI claims. Re-read against ci.yml, README and run_touched_tests.py; test_repo_tooling pins the base and runs the step without origin/main (each failed before, passes after). Earlier: PR 501 Devin shell round: CODE_SUFFIXES adds .js, .mjs, .cjs and .sh, so an unmapped script selects the full gate like unmapped Python; re-read against run_touched_tests.py. Earlier: PR 501 Codex round 5: _suites_naming derives owner suites for Makefile, .githooks, .github, scripts, okf and images paths from test files that name them; unmapped paths elsewhere keep the full-coverage fallback. Re-read against run_touched_tests.py and ci_test_plan.py. Earlier: PR 501 Devin web round: production_gate adds contracts to web-only pushes, since okf/coverage-policy.json requires notes for web files; test-only pushes stay without it because impact excludes tests. Re-read against run_touched_tests.py and the coverage policy. Earlier: PR 501 CodeRabbit/Devin round: make contracts runs ge-okf freshness --no-strict against origin/main and guards the LiteLLM Terraform commands on infra/litellm/gcp existing, since the shared hook runs this recipe on older trees; re-read against the Makefile and the paused lint job. Earlier: PR 501 Codex round 4: review_receipt.py also requires the reviewed head to descend from the merge base; run_touched_tests.py adds the suites whose tests name a changed scripts/ file and runs the shared hook Makefile contracts when the pushed tree Makefile differs; re-read against both scripts. Earlier: PR 501 Devin round: make contracts runs the LiteLLM GCP terraform init and test the paused lint job ran; the CI audit no longer credits main pushes with complete runs; re-read against the ci.yml lint job and the Makefile. Earlier: PR 501 Codex round 3: run_touched_tests.py maps infra/ to packages/ge-core/tests and cli/tests, the suites that read infra files (run bucket, LiteLLM proxy, dependency policy); re-read against those tests. Earlier: PR 501 one-pass review (principal, 2026-09-27: repeated Opus reviews exhausted usage limits): the hook passes .review to review_receipt.py, which accepts any completed Opus 5.5 receipt whose head is an ancestor of the pushed SHA (git merge-base --is-ancestor) and not the merge base, against the push merge base; verdict, severity and findings checks removed. Re-read against the hook, review_receipt.py and CLAUDE.md Git rules 6-7; cli repo-tooling and ci-gate tests green; the branch's real receipts pass."
  method: "Terraform 1.16.4 pin (2026-10-01): one paragraph read against ci.yml's lint job, the Makefile TERRAFORM variable and check_dependency_policy._check_terraform. Earlier: Fenced prose-scope receipts (2026-09-30): review_receipt.py parses a report inside a ```json fence (the last one setting a status, with prose before or after), binds a report without scope.head_sha to the commit its file is named for (still in the push and not on main), and takes status ok only with no findings; re-read against review_receipt.py and ce-code-review 3.22.4 finish-review.md; test_review_receipt_binds_a_prose_scope_report_to_the_commit_it_is_named_for, test_review_receipt_finds_the_fenced_report_among_prose, test_review_receipt_takes_the_last_fenced_block_that_sets_a_status, test_review_receipt_named_commit_must_be_in_the_push_and_ahead_of_main and test_review_receipt_takes_complete_or_a_clean_ok_as_a_finished_review red then green. Earlier: PR 568 review round 2 (2026-09-30): step 4 also names post-applypatch (git am invokes it, not post-commit), and export_all refuses an output directory that is itself a symlink, closing the gap between the hooks' check and the background write; re-read against .githooks/post-applypatch, graph.py export_all and cli.py graph_cmd. test_a_pull_checkout_or_rebase_rebuilds_the_ignored_okf_graph[post-applypatch-args5] and test_cli_graph_refuses_a_symlinked_output_dir red then green. Earlier: PR 568 Codex (2026-09-30): the refresh runs the hooks checkout's ge-okf (uv run --project), serializes per worktree with a pending flag, also runs on post-commit and file checkouts, and install-hooks sets an absolute core.hooksPath; test_overlapping_graph_refreshes_run_one_at_a_time_and_the_last_runs and test_install_hooks_points_every_worktree_at_this_checkout red then green. Earlier: Graph auto-refresh (2026-09-30): step 4 names the post-merge, post-checkout and post-rewrite hooks that rebuild the ignored exports; read against .githooks/okf-graph-refresh; test_a_pull_checkout_or_rebase_rebuilds_the_ignored_okf_graph red then green. Earlier: Graph exports ignored: step 4 rewritten; re-read against graph.py, parser.py GENERATED_REPORT_NAMES and .gitignore; validate, impact and freshness run with fresh ignored exports present. Earlier: PR 556 Codex (2026-09-30): the prose fallback takes the latest top-level JSON message even without status, so an older complete report cannot clear the push; test_review_receipt_refuses_a_later_fallback_report_without_status red then green; graph regenerated after this edit. Earlier: Merged-main receipts (2026-09-30): a review whose base is an exact commit behind the current merge base still counts when its head is in the push and not on main; the four branches that merged main were refused before; test_review_receipt_survives_merging_main_into_the_branch red then green, test_review_receipt_refuses_a_review_behind_the_merge_base still refuses. Earlier: PR 556 CodeRabbit (2026-09-30): a final JSON report without status is judged as is, never traded for an earlier message; test_review_receipt_never_trades_a_final_json_report_for_an_earlier_one red then green. Earlier: Prose-ending review (2026-09-30): review_receipt.py _report falls back to the session's last top-level JSON report message when the result is prose, as PR 551's and 546's reviews ended; the two refused receipts (8a58e950c, d27425376) replayed as accepted; test_review_receipt_reads_the_report_a_prose_summary_follows red then green, test_review_receipt_ignores_a_report_only_a_subagent_wrote. Earlier: Review on Sonnet 5.5: one phrase in the receipt paragraph. Earlier: Main VM layer 3 review receipt (2026-09-28): review_receipt.py expands a head_sha prefix that names exactly one commit, since layer 3's review wrote a 9-character one; an unresolvable prefix is still refused. test_review_receipt_expands_a_short_head_that_names_one_commit failed before, passes after; cli repo-tooling 109 passed. Earlier: Main VM layer 3 (2026-09-28): the tests-paused paragraph now says CI's merged run chains build-images.yml, and migrate-database.yml follows release-window.yml; re-read against ci.yml, migrate-database.yml, release-window.yml and build-images.yml. Earlier: Graph line numbers: one sentence added to Maintenance workflow step 4. Earlier: Annotated review base: one parenthetical in the receipt paragraph. Earlier: Dispatch OKF base: one sentence added after the tests-paused paragraph. Earlier: PR 501 one-pass review: receipt paragraph rewritten. Earlier: PR 501 Codex round 2: receipt paragraph extended with severity, beside-hook classifier and OKF-note routing. Earlier: PR 501 Codex round: receipt paragraph extended. Earlier: Tests paused: ci.yml drops pull_request, gates plan and full-tests on workflow_dispatch, and adds a merged job on push to main so migrate-database.yml's workflow_run still sees CI succeed (its infra trust policy accepts only workflow_dispatch and workflow_run). .githooks/pre-push refuses a branch's first push unless scripts/review_receipt.py accepts its .review receipt (successful final result on claude-opus-5-5, scope.head_sha is the pushed commit, verdict not Not ready, no non-pre-existing P0-P2). Re-read against ci.yml, migrate-database.yml, infra/control-plane/dev/github_migrations.tf, the hook and scripts/review_receipt.py; cli repo-tooling and ci-gate tests 121 passed. Earlier: tests-paused: one paragraph at the top of the CI test audit section. Earlier: PR 484 round 1 (2026-09-23): shard weights now come from pytest collection (parametrized and class tests), partition count corrected to seven, test-suite audit counts corrected; cli ci-gate suite green. Earlier: ticket 483 (2026-09-23): the API suite is split into three shards balanced by test count (ci_test_paths.py, ci_test_plan.py api-3 row and derived shard_count, ci.yml reads the count from the matrix); CI test audit paragraph updated; cli ci-gate suite green. Earlier: source inspection, focused policy checks, and mocked Terraform tests Earlier (main): #532 review (2026-09-29): only the leading SHA or the SHA of an exact <ref> (merge-base <sha>) matches the merge base; test_review_receipt_ignores_a_base_sha_outside_the_annotation red then green. Earlier: Receipt base (2026-09-29): a scope.base of the form origin/main (merge-base <sha>) is matched by the SHA inside it; test_review_receipt_reads_the_sha_after_a_ref_named_base red then green. Earlier: Deploy every merge (2026-09-29): the tests-paused paragraph now says migrate-database.yml then deploy.yml follow Build images for every merge; re-read against ci.yml, build-images.yml, migrate-database.yml and deploy.yml. Earlier: Main VM layer 3 review receipt (2026-09-28): review_receipt.py expands a head_sha prefix that names exactly one commit, since layer 3's review wrote a 9-character one; an unresolvable prefix is still refused. test_review_receipt_expands_a_short_head_that_names_one_commit failed before, passes after; cli repo-tooling 109 passed. Earlier: Main VM layer 3 (2026-09-28): the tests-paused paragraph now says CI's merged run chains build-images.yml, and migrate-database.yml follows release-window.yml; re-read against ci.yml, migrate-database.yml, release-window.yml and build-images.yml. Earlier: Graph line numbers: one sentence added to Maintenance workflow step 4. Earlier: Annotated review base: one parenthetical in the receipt paragraph. Earlier: Dispatch OKF base: one sentence added after the tests-paused paragraph. Earlier: PR 501 one-pass review: receipt paragraph rewritten. Earlier: PR 501 Codex round 2: receipt paragraph extended with severity, beside-hook classifier and OKF-note routing. Earlier: PR 501 Codex round: receipt paragraph extended. Earlier: Tests paused: ci.yml drops pull_request, gates plan and full-tests on workflow_dispatch, and adds a merged job on push to main so migrate-database.yml's workflow_run still sees CI succeed (its infra trust policy accepts only workflow_dispatch and workflow_run). .githooks/pre-push refuses a branch's first push unless scripts/review_receipt.py accepts its .review receipt (successful final result on claude-opus-5-5, scope.head_sha is the pushed commit, verdict not Not ready, no non-pre-existing P0-P2). Re-read against ci.yml, migrate-database.yml, infra/control-plane/dev/github_migrations.tf, the hook and scripts/review_receipt.py; cli repo-tooling and ci-gate tests 121 passed. Earlier: tests-paused: one paragraph at the top of the CI test audit section. Earlier: PR 484 round 1 (2026-09-23): shard weights now come from pytest collection (parametrized and class tests), partition count corrected to seven, test-suite audit counts corrected; cli ci-gate suite green. Earlier: ticket 483 (2026-09-23): the API suite is split into three shards balanced by test count (ci_test_paths.py, ci_test_plan.py api-3 row and derived shard_count, ci.yml reads the count from the matrix); CI test audit paragraph updated; cli ci-gate suite green. Earlier: source inspection, focused policy checks, and mocked Terraform tests"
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
fails on existing drift and impending expiration warnings. CI uses `--no-strict`
to retain the warning baseline while rejecting new findings. `--json` includes
both reports, introduced/resolved findings, and `is_current`. Optional
`--summary-file` appends a readable CI summary and requires `--base`.

CI publishes the JSON even when the comparison fails. Warnings becoming due solely
through time appear on both sides at the shared clock, so the ratchet is not an
operational reminder scheduler. Triage and review dates still need attention.

## Maintenance workflow

1. Read the relevant concepts before changing a critical behavior.
2. Update the implementation description or record a bounded unresolved claim.
3. Run package tests, strict graph validation, impact, and freshness comparison.
4. Graph exports (`okf/graph.json`, `graph.jsonl`, `graph.graphml`,
   `GRAPH_REPORT.md`) are git-ignored and never committed. The shared post-merge,
   post-checkout, post-commit, post-applypatch and post-rewrite hooks rebuild them
   in the background (`.githooks/okf-graph-refresh`) with the hooks' own checkout's
   `ge-okf`, never the checked-out branch's code, one run at a time per worktree
   with the last request always run; the export itself refuses an output directory
   that is a symlink, closing the gap between the hooks' own check and the write.
   `make install-hooks` sets an absolute `core.hooksPath` so every
   worktree and older branch uses them. `uv run ge-okf graph okf/ -o okf/ --format all`
   rebuilds them by hand. An edge's `line_number` is the first line of
   the paragraph holding the link (`parser.parse_markdown_ast`), so exports are
   regenerated, never hand-edited.
5. Keep unresolved findings in [freshness triage](../research/okf-freshness-triage.md).

The policy, checker, and CI have source coverage here. This document makes no claim
that public documentation or a hosted service rollout is complete.

## CI test audit (2026-09-10)

Paused (2026-09-25): to save Actions minutes, `ci.yml` has no `pull_request`
trigger and its test jobs (`plan`, the suites, `lint`, `full-tests`) run only on
`workflow_dispatch`. A push to `main` runs only `merged`, so CI still concludes
success for the `workflow_run` that `build-images.yml` follows, and `migrate-database.yml`
then `deploy.yml` follow Build images for every merge ([main VM runbook](../runbooks/main-vm.md)). The local
pre-push gate is the test record meanwhile. It also refuses a branch's first
push unless some `.review/*.json` passes `scripts/review_receipt.py`: the last
result event succeeded on Sonnet 5.5 (an earlier Opus 5.5 receipt still counts), and its report (the result's JSON, bare or in a ```json fence that prose may surround (the last fence that sets a `status` wins; the LifeOS output format leaks such prose into `claude -p`), or, only when the result is a prose summary, the session's own latest top-level JSON message; either is judged as it stands, and a subagent's message does not count) says `complete` (or `ok` with no findings) and names a commit (`scope.head_sha`, else the commit the receipt file is named for, `.review/<short sha>.json`; a full SHA, or a
prefix that `git rev-parse` resolves to exactly one commit) that the
push contains and that `origin/main` does not already hold, reviewed against that
merge base or an older commit of main (merging main into the branch moves the merge
base past the one review) (the first word of its `scope.base`, or the SHA of an exact
`<ref> (merge-base <sha>)`; a SHA mentioned anywhere else does not count; a report with a prose `scope` and no `scope.base` is judged on its head alone, which must be in the push and not on main). The review runs once per branch, and its findings are fixed after it
without another pass, so neither the verdict nor the findings gate the push
(CLAUDE.md Git rule 6). Tags are not checked. The hook runs the checker and
`run_touched_tests.py` from its own `scripts/`, since `core.hooksPath` shares it
across worktrees. OKF validation and the impact policy moved into `make contracts`,
which every application gate runs, web-only pushes included since the coverage
policy governs web files; a push touching only `okf/*.md` notes runs
`make contracts` alone, `infra/` runs the ge-core and cli suites that read those files,
a tooling, workflow, `scripts/` or `images/` file also runs every suite whose tests
name it (by path, pathlib parts, a root file's quoted name, or a script's stem), a pushed tree whose
Makefile differs from the shared hook's also runs that Makefile's `contracts`, and unmapped code files (Python, TypeScript, JavaScript, shell) select the full gate. What follows
describes CI as it runs on dispatch. A dispatch has no PR base or push `before`, so
the OKF freshness and impact steps then compare against the ref's merge base with
`origin/main`; on `main` that base is `HEAD` itself (2026-09-27).

Before the pause, PR CI ran only touched owner suites using the complete PR diff;
shared Python config selected all Python suites, and unmapped source paths selected
everything. Manual CI runs seven complete, disjoint Python partitions and Vitest
(main pushes also did before the pause).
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
PR diff and run the union of touched surfaces. While tests are paused, downstream
compatibility rests on that gate and on dispatching the complete manual CI.
The full local contracts/check gate remains opt-in with `GE_PRE_PUSH_FULL=1`.

The static CI job also installs `mise.toml`'s Terraform pin (1.16.4, with
`TERRAFORM=terraform` since its runner has no mise) and runs the mocked LiteLLM GCP
module tests after a backend-free initialization; with tests paused, `make contracts`
runs the same two commands through `mise.lock`'s Terraform (never PATH's) when the
tree has that module, plus the merge-base freshness comparison. The dependency
policy fails any `required_version` that differs from that pin. Those tests enforce the
CheaperInference catalog scheduler's OAuth identity, Cloud Run invoker grant,
runtime service account, exact secret set, and secret-access grant principals;
they do not read credentials or mutate live infrastructure.

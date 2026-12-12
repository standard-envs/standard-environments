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
timestamp: "2026-10-12T11:55:26Z"
status: stable
verified:
  by: "claude/okf-dependency-only"
  at: "2026-10-12T11:04:33Z"
  details: "Dependency-only entries as list items (2026-10-12): the evidence paragraph says a dependency-only entry is its own verified list item with status unknown, that the graph's trust tier counts only pass and warning entries, and what a mapping-form note becomes. Earlier: Dependency-only status (2026-10-12): a new paragraph in the evidence section says a dependency-only entry uses status unknown and a Dependency-only: method, and that older Attestation only entries stay as written. Earlier: PR 852 round 10: step 6 is split into bullets by list, mapping, changeover, timestamp and refusals, and now names schema defaults and the refusal of an edited or removed shared entry. Earlier: PR 852 Gitar: step 6 refuses a `timestamp:` only one side deleted, either side. Earlier: PR 852 round 8: step 6 lists the refusal of a timestamp one side deleted. Earlier: PR 852 Graphite: step 6 says a single mapping that only one side changed keeps that side's whole record. Earlier: Mapping-to-list changeover: step 6 says how the resolver merges a note one side turned from a mapping into a list. Earlier: PR 852 round 3: step 6 says a single mapping attestation's extra fields merge three ways. Earlier: PR 852 review: step 6 now says the resolver compares timestamps as instants, reads diff3 and zdiff3 hunks, and refuses differing single-mapping statuses and offsetless timestamps. Earlier: OKF attestation resolver (2026-10-12): Maintenance workflow step 6 says scripts/resolve_okf_attestations.py resolves frontmatter-only attestation conflicts after a merge, how it merges list and single-mapping attestations three ways, and what it refuses. Earlier: Snapshot exclusions (2026-10-12): the critical-flow paragraph adds the generator's exclude.txt. Earlier: Code-review plugin required (2026-10-12): the critical-flow paragraph names the plugin code the policy now requires and the prompts and evals it leaves out. Earlier: Base snapshots off the OS temp folder (2026-10-05): the freshness comparison section says where both checks unpack the merge-base notes. Earlier: Expiry warns (2026-10-04): the freshness comparison section says a passed stale_after date is a HARD_EXPIRED warning that, on a note the push did not add, fails only a strict run, while a note added already expired still fails, and the strictness paragraph lists passed dates among what --strict fails on. Earlier: HTML graph export (2026-10-03): Maintenance workflow step 4 says the HTML viewer page is outside --format all and the hooks, okf/graph.html is ignored, and the committed okf/diagrams/graph.html is refreshed by hand. Earlier: Docs folded into okf (2026-10-03): removed the sentence pointing at docs/testing/test-suite-audit.md, deleted with the docs/ tree. Earlier: OKF sweep (2026-10-02): the freshness comparison and CI test audit sections now say the ge-okf checks run in make contracts and in the dispatch-only lint job (not a static job or PR CI), and the okf-freshness artifact is published only by that job."
  method: "Read the rewritten paragraph against graph.py (_claims_a_check and the trust-tier branch) and freshness.py FRS-004, both changed in this PR, and against the new graph and freshness tests, which fail with the filter removed. Only that paragraph was re-read. Earlier: Read the new paragraph against models.py VerificationRecord.status, which allows unknown, and against impact.py check_impact, freshness.py and graph.py, where no code reads a verification status; only the new paragraph was re-read. Earlier: Read each bullet against _merged_block, _norm, _changeover, _timestamp, resolve and _check; the four round-10 tests (shared entry removed and edited, missing status, null method) pass, three of them failing before; 220 repo-tooling tests pass. Earlier: Read the refusal against resolve's three-stage check; test_okf_resolver_refuses_a_timestamp_theirs_deleted red then green, the ours-deleted test still passing; 216 repo-tooling tests pass. Earlier: Read the refusal list against resolve and _check; test_okf_resolver_refuses_a_timestamp_one_side_deleted red then green; 214 repo-tooling tests pass. Earlier: Read the sentence against _merged_block and _check; test_okf_resolver_keeps_their_whole_record_when_ours_left_it_alone red then green; 210 repo-tooling tests pass. Earlier: Read the added sentence against _changeover, _merged_block and _check; test_okf_resolver_merges_a_record_one_side_turned_into_a_list and its swapped twin red then green, the edited-old-record refusal passing; 205 repo-tooling tests pass. Earlier: Read the step 6 sentence against _merged_block and _check; test_okf_resolver_merges_a_mapping_field_only_theirs_changed red then green, all seventeen test_okf_resolver_* pass. Earlier: Read step 6 against scripts/resolve_okf_attestations.py (_ours_in_hunks, _merged_block, _instant, _timestamp, _check, main); the twelve test_okf_resolver_* tests pass, four of them failing before these fixes. Earlier: Read step 6 against scripts/resolve_okf_attestations.py (_ours_in_hunks, _merged_block, _chained, _timestamp, _check, main); the eight test_okf_resolver_* tests in cli/tests/test_repo_tooling.py pass; trial merges of origin/main into PR 836 resolved its five conflicted notes before and after the review fixes, ge-okf validate passing; it resolved PR 848's three notes for real. Earlier: Snapshot exclusions (2026-10-12): read the changed sentence against okf/coverage-policy.json; test_okf_requires_the_code_review_plugins_code_but_not_its_prompts now pins every plugin pattern and failed on main's policy without exclude.txt. Earlier: Code-review plugin required (2026-10-12): read the added sentences against okf/coverage-policy.json; ge_okf.impact._matches was run on nine plugin paths (review_core .py/.toml required, review_core and rubric prompt.md, a SKILL.md, a case.toml and a generated task.toml not required, both workflows required). No other passage re-verified. Earlier: Canonical note transfer (2026-10-09): re-read only Critical-flow impact policy against the restored origin/main check_impact; its existing newly covering, changed concept rule accepts skill2env-authoring.md. The checker is unchanged and no other passage is re-verified. Earlier: Base snapshots off the OS temp folder (2026-10-05): read the added sentence against impact.snapshot_scratch and its two callers, _coverage_rules_at_revision and freshness_diff.compare_freshness; ran both checks and saw the folder empty afterwards. Earlier: Expiry warns (2026-10-04): read the freshness comparison and strictness paragraphs against freshness.py (FRS-001 severity WARN), models.py (FreshnessReport.is_fresh, exit_code, overall_status) and freshness_diff.py (is_current); ran ge-okf freshness on this repository as of 2026-10-06 with --no-strict --base origin/main: exit 1 on main, exit 0 on this branch with the note still listed as HARD_EXPIRED. test_a_note_added_already_expired_still_fails passes for the added-note case. Scope is those two paragraphs. Earlier: HTML graph export (2026-10-03): read Maintenance workflow step 4 against graph.py (GRAPH_EXPORTS, export_all), cli.py graph_cmd, .gitignore and .githooks/okf-graph-refresh (unchanged, still --format all); test_export_all_writes_html_only_when_asked and test_okf_graph_exports_are_ignored_not_committed red then green, test_a_pull_checkout_or_rebase_rebuilds_the_ignored_okf_graph still green. Earlier: Docs folded into okf (2026-10-03): attestation only: the statement the pointer followed was not re-read against code. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). Earlier: OKF sweep (2026-10-02): read the Freshness comparison and CI test audit passages against .github/workflows/ci.yml (triggers, job names, freshness and impact steps) and the Makefile contracts target. Earlier: Terraform 1.16.4 pin (2026-10-01): one paragraph read against ci.yml's lint job, the Makefile TERRAFORM variable and check_dependency_policy._check_terraform. Earlier: Fenced prose-scope receipts (2026-09-30): review_receipt.py parses a report inside a ```json fence (the last one setting a status, with prose before or after), binds a report without scope.head_sha to the commit its file is named for (still in the push and not on main), and takes status ok only with no findings; re-read against review_receipt.py and ce-code-review 3.22.4 finish-review.md; test_review_receipt_binds_a_prose_scope_report_to_the_commit_it_is_named_for, test_review_receipt_finds_the_fenced_report_among_prose, test_review_receipt_takes_the_last_fenced_block_that_sets_a_status, test_review_receipt_named_commit_must_be_in_the_push_and_ahead_of_main and test_review_receipt_takes_complete_or_a_clean_ok_as_a_finished_review red then green. Earlier: PR 568 review round 2 (2026-09-30): step 4 also names post-applypatch (git am invokes it, not post-commit), and export_all refuses an output directory that is itself a symlink, closing the gap between the hooks' check and the background write; re-read against .githooks/post-applypatch, graph.py export_all and cli.py graph_cmd. test_a_pull_checkout_or_rebase_rebuilds_the_ignored_okf_graph[post-applypatch-args5] and test_cli_graph_refuses_a_symlinked_output_dir red then green. Earlier: PR 568 Codex (2026-09-30): the refresh runs the hooks checkout's ge-okf (uv run --project), serializes per worktree with a pending flag, also runs on post-commit and file checkouts, and install-hooks sets an absolute core.hooksPath; test_overlapping_graph_refreshes_run_one_at_a_time_and_the_last_runs and test_install_hooks_points_every_worktree_at_this_checkout red then green. Earlier: Graph auto-refresh (2026-09-30): step 4 names the post-merge, post-checkout and post-rewrite hooks that rebuild the ignored exports; read against .githooks/okf-graph-refresh; test_a_pull_checkout_or_rebase_rebuilds_the_ignored_okf_graph red then green. Earlier: Graph exports ignored: step 4 rewritten; re-read against graph.py, parser.py GENERATED_REPORT_NAMES and .gitignore; validate, impact and freshness run with fresh ignored exports present. Earlier: PR 556 Codex (2026-09-30): the prose fallback takes the latest top-level JSON message even without status, so an older complete report cannot clear the push; test_review_receipt_refuses_a_later_fallback_report_without_status red then green; graph regenerated after this edit. Earlier: Merged-main receipts (2026-09-30): a review whose base is an exact commit behind the current merge base still counts when its head is in the push and not on main; the four branches that merged main were refused before; test_review_receipt_survives_merging_main_into_the_branch red then green, test_review_receipt_refuses_a_review_behind_the_merge_base still refuses. Earlier: PR 556 CodeRabbit (2026-09-30): a final JSON report without status is judged as is, never traded for an earlier message; test_review_receipt_never_trades_a_final_json_report_for_an_earlier_one red then green. Earlier: Prose-ending review (2026-09-30): review_receipt.py _report falls back to the session's last top-level JSON report message when the result is prose, as PR 551's and 546's reviews ended; the two refused receipts (8a58e950c, d27425376) replayed as accepted; test_review_receipt_reads_the_report_a_prose_summary_follows red then green, test_review_receipt_ignores_a_report_only_a_subagent_wrote. Earlier: Review on Sonnet 5.5: one phrase in the receipt paragraph. Earlier: Main VM layer 3 review receipt (2026-09-28): review_receipt.py expands a head_sha prefix that names exactly one commit, since layer 3's review wrote a 9-character one; an unresolvable prefix is still refused. test_review_receipt_expands_a_short_head_that_names_one_commit failed before, passes after; cli repo-tooling 109 passed. Earlier: Main VM layer 3 (2026-09-28): the tests-paused paragraph now says CI's merged run chains build-images.yml, and migrate-database.yml follows release-window.yml; re-read against ci.yml, migrate-database.yml, release-window.yml and build-images.yml. Earlier: Graph line numbers: one sentence added to Maintenance workflow step 4. Earlier: Annotated review base: one parenthetical in the receipt paragraph. Earlier: Dispatch OKF base: one sentence added after the tests-paused paragraph. Earlier: PR 501 one-pass review: receipt paragraph rewritten. Earlier: PR 501 Codex round 2: receipt paragraph extended with severity, beside-hook classifier and OKF-note routing. Earlier: PR 501 Codex round: receipt paragraph extended. Earlier: Tests paused: ci.yml drops pull_request, gates plan and full-tests on workflow_dispatch, and adds a merged job on push to main so migrate-database.yml's workflow_run still sees CI succeed (its infra trust policy accepts only workflow_dispatch and workflow_run). .githooks/pre-push refuses a branch's first push unless scripts/review_receipt.py accepts its .review receipt (successful final result on claude-opus-5-5, scope.head_sha is the pushed commit, verdict not Not ready, no non-pre-existing P0-P2). Re-read against ci.yml, migrate-database.yml, infra/control-plane/dev/github_migrations.tf, the hook and scripts/review_receipt.py; cli repo-tooling and ci-gate tests 121 passed. Earlier: tests-paused: one paragraph at the top of the CI test audit section. Earlier: PR 484 round 1 (2026-09-23): shard weights now come from pytest collection (parametrized and class tests), partition count corrected to seven, test-suite audit counts corrected; cli ci-gate suite green. Earlier: ticket 483 (2026-09-23): the API suite is split into three shards balanced by test count (ci_test_paths.py, ci_test_plan.py api-3 row and derived shard_count, ci.yml reads the count from the matrix); CI test audit paragraph updated; cli ci-gate suite green. Earlier: source inspection, focused policy checks, and mocked Terraform tests Earlier (main): #532 review (2026-09-29): only the leading SHA or the SHA of an exact <ref> (merge-base <sha>) matches the merge base; test_review_receipt_ignores_a_base_sha_outside_the_annotation red then green. Earlier: Receipt base (2026-09-29): a scope.base of the form origin/main (merge-base <sha>) is matched by the SHA inside it; test_review_receipt_reads_the_sha_after_a_ref_named_base red then green. Earlier: Deploy every merge (2026-09-29): the tests-paused paragraph now says migrate-database.yml then deploy.yml follow Build images for every merge; re-read against ci.yml, build-images.yml, migrate-database.yml and deploy.yml. Earlier: Main VM layer 3 review receipt (2026-09-28): review_receipt.py expands a head_sha prefix that names exactly one commit, since layer 3's review wrote a 9-character one; an unresolvable prefix is still refused. test_review_receipt_expands_a_short_head_that_names_one_commit failed before, passes after; cli repo-tooling 109 passed. Earlier: Main VM layer 3 (2026-09-28): the tests-paused paragraph now says CI's merged run chains build-images.yml, and migrate-database.yml follows release-window.yml; re-read against ci.yml, migrate-database.yml, release-window.yml and build-images.yml. Earlier: Graph line numbers: one sentence added to Maintenance workflow step 4. Earlier: Annotated review base: one parenthetical in the receipt paragraph. Earlier: Dispatch OKF base: one sentence added after the tests-paused paragraph. Earlier: PR 501 one-pass review: receipt paragraph rewritten. Earlier: PR 501 Codex round 2: receipt paragraph extended with severity, beside-hook classifier and OKF-note routing. Earlier: PR 501 Codex round: receipt paragraph extended. Earlier: Tests paused: ci.yml drops pull_request, gates plan and full-tests on workflow_dispatch, and adds a merged job on push to main so migrate-database.yml's workflow_run still sees CI succeed (its infra trust policy accepts only workflow_dispatch and workflow_run). .githooks/pre-push refuses a branch's first push unless scripts/review_receipt.py accepts its .review receipt (successful final result on claude-opus-5-5, scope.head_sha is the pushed commit, verdict not Not ready, no non-pre-existing P0-P2). Re-read against ci.yml, migrate-database.yml, infra/control-plane/dev/github_migrations.tf, the hook and scripts/review_receipt.py; cli repo-tooling and ci-gate tests 121 passed. Earlier: tests-paused: one paragraph at the top of the CI test audit section. Earlier: PR 484 round 1 (2026-09-23): shard weights now come from pytest collection (parametrized and class tests), partition count corrected to seven, test-suite audit counts corrected; cli ci-gate suite green. Earlier: ticket 483 (2026-09-23): the API suite is split into three shards balanced by test count (ci_test_paths.py, ci_test_plan.py api-3 row and derived shard_count, ci.yml reads the count from the matrix); CI test audit paragraph updated; cli ci-gate suite green. Earlier: source inspection, focused policy checks, and mocked Terraform tests"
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

## Attestation files

A PR records its stamps in one file of its own, `okf/attestations/<date>-<branch>-<hash>.yaml` (the hash of the branch name keeps
branches whose names slug alike in files of their own),
written with `uv run ge-okf attest` and never in a note's `verified:` block, so two PRs
never edit the same lines. Each record names a note (`note`), `by`, `at`, a `kind` and a
`method`. A `reread` record says the note was read against the code and has `status:
pass` or `warning`; `unknown` retracts one prior reread that did not verify its claim.
Run `ge-okf attest <note> --by <author> --method "<reason>" --status unknown
--retract-at <timestamp>` with the exact ISO date or time from the PR's attestation
file; a value without a zone means UTC.
The CLI updates the unique matching note,
author and timestamp, preserving its method and time and appending the reason to
`details`. `ge-okf attest` writes one record per canonical note path, in
first-argument order; repeated paths add no record. All records from one command
share a timestamp, so one retraction can target the batch. Unknown rereads remain
visible but do not confirm the note or satisfy impact coverage. A reread `method` never starts `Dependency-only:`. A symlinked
attestations folder or file is reported
(ATT-001) and not read. A `dependency-only` record is for a note the impact check names only
because something it depends on changed: `status: unknown`, and a `method` starting
`Dependency-only:` that says what was searched and what was not read. It claims no
re-verification.

`ge-okf validate` checks each file (ATT-001); `ge-okf attest` refuses a blank `--by`, a path that is not one of the bundle's parsed notes, and a symlinked file or folder. A retraction requires `--status unknown --retract-at` to select one confirming reread in the PR's own file; missing, ambiguous or non-confirming targets are refused. It also refuses comments, extra fields, and non-CLI formatting before writing, so retraction cannot discard content the renderer does not model. A record for a note since renamed or deleted is harmless history and is not an error. Every value the `ge-okf` CLI prints through Rich, including the `validate` findings table, the `freshness` table, the `impact`, `attest`, `graph` and `report` messages, and the validator's own findings table, passes through `markup_free` in `validator.py`, so a path or message containing brackets such as `[bold red]` shows as written and is not styled, and ESC and the other terminal control characters Rich leaves in (all but tab and newline) are dropped, so a hostile path cannot move the cursor or retitle the window (2026-12-02). Three prints pass `markup=False` instead and call `strip_terminal_controls` alone: the `impact` unmapped-path line, the `impact` dependency-only line and the `freshness --base` error line, so Rich never parses their text as markup.
`ge-okf impact` counts a new confirming reread or dependency-only record in the PR's
attestation file as a note update; an unknown reread used to retract a stamp does not.
It fails a dependency-only record the PR adds for a note the PR also edits, naming the
note: the edit already counts, and the record would move the note's drift clock without a
read, so the record is removed, and a reread stamped too if the note was read; a reread
added beside the record does not clear it (2026-11-26, #2809).
That rule leaves out the records of another branch, which a branch stacked on another PR
carries: records in a file whose name is `ge-okf attest`'s default for an existing local
or remote branch, which that branch's ref holds in its copy of the file. Those records are
that branch's claim, so the stacked branch may edit their notes, and they still count as
note updates (2026-12-04, STA-369). The work's own branches are the one checked out, or on
a detached HEAD (as in the pre-push gate's tree) the local branches at HEAD, together with
each one's upstream, so a renamed branch or a branch still tracking the one it was cut from
keeps that file judged. The result depends on which refs are present locally: a parent ref
the clone lacks, a record its copy does not hold, or no branch to name the work fails
closed, judging the record as the PR's own, and the failure message says to fetch the
parent branch and stop tracking it as upstream rather than remove its record.
A record any attestation file already held at the merge base does not count, under any file name.
Impact reads those files through one `git cat-file --batch`, and the merge-base notes it
checks coverage against through another. Both ask for the object ids `git ls-tree` lists
instead of starting one `git show` per file (STA-444, 2026-12-05: with 2313 attestation files
the per-file reads took 550 s of each push). A blob `cat-file` reports missing holds no
records, and a missing note still fails the check, as a failed `git show` did. A `ls-tree` or
`cat-file` process that exits non-zero, such as a partial clone that cannot reach its remote,
stops the check with git's error; it no longer reads as a merge base with no stamps.
The graph's trust tier counts a note's own `verified` entries and its
attestation records together, only those with `pass` or `warning`, so a stable note whose
every record is `unknown` is `unverified` and draws FRS-004. A note's drift clock is its
own timestamp or its latest attestation, whichever is later, a dependency-only record
included; a stricter rule, where only a re-read moves it, is a possible later change.
Existing `verified:` entries stay as they are and are read with the files; a mapping that
gets a list entry becomes a list, the mapping its older item unchanged (2026-10-12).

## Critical-flow impact policy

`coverage-policy.json` declares required path patterns and exclusions with reasons.
The initial required flows are outcomes, submission/run groups, worker execution,
credentials, and harness/model routing, including their frontend consumers.
The code-review plugin's code is required too: its action and CI script, `review_core`
(Python, TOML and JSON), the eval generator's scripts, its `exclude.txt` and `se.toml`, and the two
`code-review*.yml` workflows (`okf/architectures/code-review-plugin.md`). Its prompts
(skills and `.md` templates) and generated evals are left out on purpose, so a prompt edit
needs no OKF update.
`resource`, local `sources`, and `covers` establish document mappings, except in a retired
note (`status` deprecated, superseded or archived; `RETIRED_STATUSES` in `models.py`, since
2026-11-30): a tombstone records removed code, so the live files it still names owe it no
update (`test_a_retired_tombstone_governs_no_source`); its paths and patterns are still
validated. A diff that retires a note owes the update its merge-base version governed,
which the retiring edit gives (`test_retiring_a_note_with_its_source_edit_passes`).
Freshness likewise reports no source drift or broken source reference for a retired
note, and FRS-006 warns on a dependency on any of the three statuses.

`ge-okf impact okf/ --base origin/main --policy okf/coverage-policy.json` requires
changed critical sources to have a mapping and governed changes to update a
covering concept. Removing mappings or narrowing policy in the same diff cannot
silently erase the merge-base requirement, except for a source the diff deletes: its
mapping may go when every note that covered it changes in the same diff, and it is then
neither a missing update nor an unmapped required path (`check_impact`,
`test_deleted_source_may_leave_covers_with_its_note_edit`,
`test_deleted_required_source_may_leave_covers_with_its_note_edit`); a note that still covers
it must change too (`test_deleted_source_still_needs_every_covering_note_changed`). A symlink whose target
is missing still exists, so it keeps its mapping
(`test_retargeted_dangling_symlink_keeps_its_coverage`). Each revision applies its own exclusions;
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
Both this comparison and the impact check unpack the merge-base notes into a
throwaway folder under `~/.cache/ge-okf/` (`impact.snapshot_scratch`), removed when
the check returns; neither uses the operating system's temp folder (2026-10-05).

The comparison fails on new warning/error identities (concept, rule, reason,
resource/target/upstream dependency, and relation). Existing errors still fail.
A passed `stale_after` date is a warning (`HARD_EXPIRED`), not an error, and the
report's `overall_status` stays `STALE`. When the date passes on a note the push did
not add, the finding is existing and fails only a `--strict` run, so time passing
cannot block an unrelated push. A note added or renamed while already past its date
is a new finding and still fails the comparison (2026-10-04).
Existing warnings remain in the report; resolved findings are identified. Changes
to elapsed-day counts or human-readable messages do not create new identities.
An already-drifted concept's later source edits are still the impact gate's concern;
the freshness comparison is not a second source-change detector.

Strictness applies with or without `--base`: `--strict` (the CLI default) also
fails on existing drift, passed `stale_after` dates and impending expiration
warnings. `make contracts` and
the `lint` job on dispatch use `--no-strict` to retain the warning baseline while
rejecting new findings. `--json` includes both reports, introduced/resolved
findings, and `is_current`. Optional `--summary-file` appends a readable summary
and requires `--base`.

The `lint` job publishes the JSON as an `okf-freshness` artifact even when the
comparison fails; it runs only on dispatch. Warnings becoming due solely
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
   rebuilds them by hand. The HTML viewer page (`--format html`, `graph.html`) is not
   part of `all`, and the hooks never write it. `okf/graph.html` is ignored too. The
   dated copy committed at `okf/diagrams/graph.html` is refreshed by hand with
   `uv run ge-okf graph okf/ -o okf/diagrams --format html`. `ge-okf graph` also adds a code
   layer linking each test to the files it is aimed at, and `ge-okf surface <base>` draws one
   change from the same map (`scripts/surface_map.py`). An edge's `line_number` is the first line of
   the paragraph holding the link (`parser.parse_markdown_ast`), so exports are
   regenerated, never hand-edited.
5. Keep unresolved findings in [freshness triage](../research/okf-freshness-triage.md).
6. Stamps go in attestation files, which never conflict. Two branches that still edit the
   same note's `verified:` block conflict in its frontmatter, since each prepends an
   entry and bumps `timestamp:`. After `git merge origin/main` stops,
   `uv run python scripts/resolve_okf_attestations.py` resolves and stages each such note
   from git's three merge stages, taking our side of every frontmatter hunk (in the default,
   diff3 and zdiff3 conflict styles):
   - A `verified:` list becomes our new entries, their new entries, then the shared ones; a
     note first attested as one mapping keeps that mapping as its oldest entry.
   - A single `verified:` mapping keeps the record of the only side that changed it. When
     both changed it, it keeps ours, merges any extra field three ways, and chains each
     side's new "Earlier:" segments ahead of the chain both started from. A missing `status`
     reads as pass and a `null` field as a missing one, as `VerificationRecord` reads them.
   - When one side put list entries above the note's old mapping and the other chained onto
     that mapping, it keeps the new entries and puts the other side's record in the old one's
     place.
   - `timestamp:` takes the later of the two, compared as instants across UTC offsets.
   - It refuses, leaves untouched and names (exit 1): a conflict in a note's text, a file
     outside `okf/`, a deleted note, a shape change, a side that edited, removed or rewrote an
     attestation both started from, two single-mapping attestations whose `status` differs, a
     timestamp with no UTC offset, a `timestamp:` only one side deleted, and any other field
     both sides changed.

The policy, checker, and gate have source coverage here. This document makes no claim
that public documentation or a hosted service rollout is complete.

## CI test audit (2026-09-10)

Paused (2026-09-25): to save Actions minutes, `ci.yml` has no `pull_request`
trigger and its test jobs (`plan`, the suites, `lint`, `full-tests`) run only on
`workflow_dispatch`. A push to `main` runs only `merged`, so CI still concludes
success for the `workflow_run` that `build-images.yml` follows; a published release's `release.yml`
then starts `migrate-database.yml` and `deploy.yml` (ADR-0028, [main VM runbook](../runbooks/main-vm.md)). The local
pre-push gate is the test record meanwhile. It also refuses a branch's first
push unless some `.review/*.json` passes `scripts/review_receipt.py`: the last
result event succeeded on Sonnet 5.5 (an earlier Opus 5.5 receipt still counts), and its report (the built-in `/review` findings array, bare or fenced, which counts as complete and binds through the receipt's file name, or the result's JSON, bare or in a ```json fence that prose may surround (the last fence that sets a `status` wins; the LifeOS output format leaks such prose into `claude -p`), or, only when the result is a prose summary, the session's own latest top-level JSON message, else the `review.json` in a run folder the session's own tool calls name when its `scope.head_sha` is the commit the receipt file is named for (a report leaf run in the background returns off the stream); each is judged as it stands, and a subagent's message does not count) says `complete` (or `ok` with no findings) and names a commit (`scope.head_sha`, else the commit the receipt file is named for, `.review/<short sha>.json`; a full SHA, or a
prefix that `git rev-parse` resolves to exactly one commit) that the
push contains and that `origin/main` does not already hold, reviewed against that
merge base or an older commit of main (merging main into the branch moves the merge
base past the one review) (the first word of its `scope.base`, or the SHA of an exact
`<ref> (merge-base <sha>)`; a SHA mentioned anywhere else does not count; a report with a prose `scope` and no `scope.base` is judged on its head alone, which must be in the push and not on main). The review runs once per branch, and its findings are fixed after it
without another pass, so neither the verdict nor the findings gate the push
(CLAUDE.md Git rule 6). A Codex review's `codex-exec-review-v1` receipt, or an alert-triage actor's `agent-review-v1` receipt, also satisfies the check. Tags are not checked. The hook runs the checker and
`run_touched_tests.py` from its own `scripts/`, since `core.hooksPath` shares it
across worktrees. Pre-push selects the `contracts-*` targets whose inputs changed; `make contracts` remains the complete aggregate. Knowledge validation and the temp-folder guard run for production and documentation changes, including OKF attestations. Attestations do not select the OKF implementation suite or either language's static checks. Dependency manifests and pins select dependency policy; Python manifests, locks, and interpreter pins select resolver checks; the LiteLLM GCP module and mise pins select Terraform; API and package inputs select OpenAPI and schema checks. The Makefile and selector themselves retain all contracts and both language checks.

Application source changes retain owning-package suites. Tooling, workflow, `scripts/` and `images/` files select individual tests that name them by path, pathlib parts, a root file's quoted name, or a script's stem. A reader in a support module selects its suite; no named reader falls back to CLI tests. Web tooling retains its named readers, including dependency security-floor tests. Documentation retains its guard, and nested documents retain named readers; files under retired `docs/` retain the directory guard, and a plugin's non-Python file — its manifest, prompts and assets — retains that plugin's suite unless an owned tree names the one test that owns it, while its Python source keeps the map's selection. A document inside a test root is test data: it runs the tests that read it, else that root when it can run, and a nested `tests` folder no registered root holds is never selected. A plugin's tests select only that plugin's suite on the `plugins` partition, whose roots are the `packages/plugins/*/tests` folders `scripts/surface_map.py` `test_roots` lists. Before STA-329 no partition held them, so a changed plugin test selected everything, and so did a shared input such as `pyproject.toml` that a plugin test names. Python tool configurations retain lint/type checks, and shared Python runtime inputs (`pyproject.toml`, `uv.lock`, `.python-version`) select the tests that name them, in the pre-push gate and the dispatch plan alike, never every Python suite. Python and web static checks remain project-wide within the selected language, but shared data no longer selects both by default. Older Makefiles without scoped targets use full contracts; a differing shared-hook Makefile also runs its complete contracts. Unmapped code retains the full gate. What follows
describes CI as it runs on dispatch. A dispatch has no PR base or push `before`, so
the OKF freshness and impact steps then compare against the ref's merge base with
`origin/main`; on `main` that base is `HEAD` itself (2026-09-27).
The dispatched tools partition installs the `.nvmrc` Node, the pinned pnpm the other
roots still use, and `.bun-version`'s Bun through `images/web/fetch_bun.py` for CLI parser
tests; the parser fixture installs its own frozen, scripts-disabled packages.

Before the pause, PR CI ran only touched owner suites using the complete PR diff;
shared Python config selected all Python suites, and unmapped source paths selected
everything. Manual CI runs eight complete, disjoint Python partitions (the eighth,
`plugins`, since STA-329) and Vitest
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
failure, cancellation or an unexpected skip in selected test jobs. No job, step
or shell command in `ci.yml` sets a timeout: the caps carried no dated incident,
so Code rule 12 removed them (2026-11-24). Individual Python tests keep pytest's
60-second hang limit, which bounds a stuck test rather than a run; a job hung
outside a test ends at GitHub's 360-minute default. The
Vitest job links the packages Zero's sources need to web's copies after installing
them, as `make lint-web` does, since the web imports Zero's sources. Logs and
JUnit reports are retained for fourteen days; timeouts remain failures, never
successful truncation.

Playwright and its launch/build tooling are retired. `make check-full` aliases
`make check`; touched-test dispatch supports Python and Vitest. The existing OKF
validation, merge-base freshness and impact policy remain in the `lint` job, which
runs only on dispatch; the pre-push gate runs them through `make contracts`.
Local pre-push checks use the complete
PR diff and run the union of touched surfaces. While tests are paused, downstream
compatibility rests on that gate and on dispatching the complete manual CI.
The hook runs no repository-wide suite: it refuses the push with exit 2 when `GE_PRE_PUSH_FULL` is set to anything but `0`.

The `lint` job also installs `mise.toml`'s Terraform pin (1.16.4, with
`TERRAFORM=terraform` since its runner has no mise) and runs the mocked LiteLLM GCP
module tests after a backend-free, `-lockfile=readonly` initialization (`init -backend=false -input=false -lockfile=readonly`, never writing lock files); with tests paused, the `contracts-terraform` target
runs the same two commands through `mise.lock`'s Terraform (never PATH's) when the
tree has that module, plus the merge-base freshness comparison. The dependency
policy fails any `required_version` that differs from that pin. Those tests enforce the
CheaperInference catalog scheduler's OAuth identity, Cloud Run invoker grant,
runtime service account, exact secret set, and secret-access grant principals;
they do not read credentials or mutate live infrastructure.

Shell scripts, workflow YAML and JavaScript outside `web/` have no dedicated static linter in the existing gate; Python/web linters do not inspect those files. Mapped tooling retains its reader tests and affected contracts, while unmapped code retains the full gate.
Scoped-contract fallback recognizes actual Makefile rule heads, so comments mentioning a target do not suppress compatibility with an older tree. The pushed tree still needs its own Makefile: shared contracts supplement successful local checks rather than replace a missing build file.

Generic repository guards are selected by declared input patterns alongside literal reader tests. The storage-removal guard covers Dockerfile, compose, environment and project/lock filenames plus retired AWS-script names, including newly added files; an older pushed tree selects only guards it contains.

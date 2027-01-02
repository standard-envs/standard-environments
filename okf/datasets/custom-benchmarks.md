---
type: dataset
title: "Custom Benchmarks and One-Step Forks"
description: "User-owned benchmarks of exact owned task versions, private until an admin publishes one to Community: the fork path, image inheritance, private saves, membership, publishing, and runs over them."
resource: "services/api/src/ge_api/services/custom_benchmarks.py"
tags:
  - dataset
  - custom-benchmark
  - fork
  - privacy
timestamp: "2026-10-12T12:58:57.927315+00:00"
status: stable
sources:
  - "services/api/migrations/versions/20261127_score_cost_authority.py"
  - "services/api/migrations/versions/20261128_user_permissions.py"
  - "services/api/src/ge_api/services/user_permissions.py"
  - "services/api/src/ge_api/services/key_triggers.py"
  - "services/api/src/ge_api/services/task_keys.py"
  - "services/api/migrations/versions/20261129_task_keys.py"
  - "services/api/src/ge_api/services/controlled_taxonomy.py"
  - "services/api/src/ge_api/services/review.py"
  - "services/api/src/ge_api/services/benchmark_access.py"
  - "services/api/src/ge_api/services/organization_access.py"
  - "services/api/src/ge_api/services/task_access.py"
  - "services/api/src/ge_api/services/task_capabilities.py"
  - "services/api/src/ge_api/services/benchmark_sharing.py"
  - "services/api/src/ge_api/services/benchmark_publishing.py"
  - "services/api/tests/test_benchmark_publication_sharing.py"
  - "services/api/migrations/versions/20261105_custom_benchmark_publication.py"
  - "web/src/app/(app)/benchmarks/custom/community-index.tsx"
  - "web/src/components/benchmark-sections.tsx"
  - "services/api/src/ge_api/leaderboard_budget.py"
  - "services/api/src/ge_api/services/custom_benchmark_leaderboard.py"
  - "services/api/src/ge_api/routers/leaderboard_filters.py"
  - "services/api/src/ge_api/services/leaderboard_facets.py"
  - "services/api/tests/test_leaderboard_filters.py"
  - "services/api/src/ge_api/services/leaderboard_sources.py"
  - "services/api/src/ge_api/services/leaderboard_settings.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/leaderboard_model_groups.py"
  - "services/api/tests/test_leaderboard_scoring_decisions.py"
  - "services/api/tests/test_leaderboard_sources_decisions.py"
  - "services/api/tests/test_leaderboard_usage_decisions.py"
  - "services/api/tests/test_leaderboard_settings_decisions.py"
  - "services/api/tests/test_leaderboard_group_decisions.py"
  - "services/api/tests/test_leaderboard_group_config.py"
  - "services/api/tests/test_leaderboard_model_group_decisions.py"
  - "services/api/tests/test_leaderboard_model_group_settings.py"
  - "services/api/tests/test_public_benchmark_decisions.py"
  - "services/api/tests/test_public_listing_refresh.py"
  - "services/api/src/ge_api/services/round_completion.py"
  - "services/api/src/ge_api/routers/round_completion_http.py"
  - "web/src/components/round-completion.tsx"
  - "services/api/src/ge_api/services/leaderboard_model_refresh.py"
  - "services/api/src/ge_api/leaderboard_model_schemas.py"
  - "services/api/src/ge_api/routers/leaderboard_model_groups.py"
  - "services/api/src/ge_api/services/ordinary_reader.py"
  - "services/api/src/ge_api/db/tables/leaderboard_model_groups.py"
  - "services/api/migrations/versions/20261031_leaderboard_model_groups.py"
  - "web/src/components/leaderboard-model-groups.tsx"
  - "web/src/components/leaderboard-model-group-editor.tsx"
  - "web/src/components/leaderboard-table.tsx"
  - "web/src/data/leaderboard-model-groups.ts"
  - "web/src/lib/leaderboard-grouping.ts"
  - "web/src/lib/zero-leaderboard-page.ts"
  - "services/api/src/ge_api/services/leaderboard_scoring.py"
  - "services/api/src/ge_api/services/leaderboard_usage.py"
  - "services/api/src/ge_api/services/leaderboard_sort.py"
  - "services/api/src/ge_api/services/agent_receipts.py"
  - "web/src/lib/leaderboard-usage.ts"
  - "web/src/lib/leaderboard-sort.ts"
  - "services/api/src/ge_api/leaderboard_serialization.py"
  - "services/api/migrations/versions/20261015_leaderboard_comparison_groups.py"
  - "web/src/components/leaderboard-groups.tsx"
  - "web/src/components/custom-benchmark-leaderboard.tsx"
  - "web/src/lib/leaderboard-group-selection.ts"
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "services/api/src/ge_api/services/custom_benchmark_reads.py"
  - "services/api/src/ge_api/custom_benchmark_limits.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/fork_run_returns.py"
  - "services/api/src/ge_api/services/task_reads.py"
  - "web/src/components/fork-origin-chip.tsx"
  - "services/api/src/ge_api/services/fork_updates.py"
  - "services/api/src/ge_api/services/follow_origin.py"
  - "services/api/src/ge_api/routers/follow_origin_http.py"
  - "services/api/migrations/versions/20261119_follow_origin_setting.py"
  - "web/src/components/fork-update.tsx"
  - "services/api/src/ge_api/db/tables/task_run_returns.py"
  - "services/api/migrations/versions/20261108_task_run_returns.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/migrations/versions/20261117_draft_source_harbor_content.py"
  - "services/api/src/ge_api/services/custom_benchmark_run_scores.py"
  - "services/api/src/ge_api/services/run_group_membership.py"
  - "services/api/src/ge_api/services/run_groups.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
verified:
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "GE analyze (2026-10-12): the benchmark card no longer launches an analysis of its newest run group."
    method: "Read the sentence against custom-benchmark-cards.tsx (no AnalyzeBenchmark) and run-groups-table.tsx. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:13:34Z"
    details: "Create with tasks (2026-10-12): the My tasks bullet and the owned-version paragraph say POST /custom-benchmarks takes optional tasks and creates the benchmark holding them in one transaction, refusing the whole create when a task is refused."
    method: "Read against routers/custom_benchmarks.create_benchmark and services/custom_benchmarks (create_custom_benchmark, _owned_versions, _append_members); test_create_takes_the_callers_own_versions_in_order and test_a_create_whose_tasks_are_refused_leaves_no_benchmark cover it. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T21:45:15Z"
    details: "Upload sessions review (2026-10-11): the push sentence names both routes ge push uses, the upload finalize and POST /bundles, as the two that follow the pushed version."
    method: "Read against services/upload_sessions._finalize and routers/bundles, both calling follow_pushed_version; test_a_session_repush_moves_the_pushers_benchmark_to_the_new_version covers the session route. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T23:14:12Z"
    details: "Run again review (2026-10-11): the rerun paragraph says a first launch under a rerun's key is a 409 also when it repeats the rerun's launch exactly."
    method: "Read against services/run_group_reruns.require_rerun_of and its two calls in routers/run_group_reruns; test_a_first_launch_with_a_reruns_key_and_launch_is_not_the_rerun_either covers it. The rest of the note was not re-read."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T11:23:39Z"
    details: "Selection runs (2026-10-11): My tasks' selected versions run as a reused or newly created custom benchmark. The rest of the note was not re-read."
    method: "Read the My tasks bullet against tasks/selection-run.tsx and data/custom-benchmarks-client.ts (findExactBenchmark, appendOwnedTasks)."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T05:47:05Z"
    details: "Task delete review (PR 844, 2026-10-12): the Delete bullet says Keep closes a failed delete while its fresh preview counts."
    method: "Read the clause against confirmDelete in custom-benchmark-detail.tsx; the page test 'lets Keep close a failed delete while its fresh preview is still counting' fails before the change and passes after. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T05:17:37Z"
    details: "Task delete review (PR 844, 2026-10-12): the Delete bullet says a failed delete previews again and a 404 there drops the row, since the delete committed and its answer was lost."
    method: "Read the sentence against confirmDelete and dropDeleted in custom-benchmark-detail.tsx; the page test 'drops the row when a delete's response was lost but the version is gone' fails before the change and passes after. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T04:55:51Z"
    details: "Task delete review (PR 844, 2026-10-12): the Delete bullet says the page rereads the task list, the repository import views and every run and run-group read after a delete."
    method: "Read the sentence against refreshAfterDelete in custom-benchmark-detail.tsx; the page test 'deletes a task version only after a preview' fails before the change and passes after. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T22:16:03Z"
    details: "Run again review (2026-10-11): the rerun paragraph says a rerun's stored launch carries rerun_of and only such a group replays, so a first launch under a rerun's key is a 409."
    method: "Read against services/run_group_reruns.rerun_request (the replay query), run_groups.launch_record and routers/run_groups submit_group and submit_comparison; test_a_first_launch_under_a_reruns_key_is_never_answered_as_the_rerun covers it. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T21:23:41Z"
    details: "Run again review (2026-10-11): the rerun paragraph says a task that left is left out even beside a version the run also ran, and that a run of its submitter's task drafts is the submitter's alone to rerun."
    method: "Read the sentences against services/run_group_reruns._rerun_selection and rerun_request; test_run_group_reruns covers both. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T20:02:20Z"
    details: "Run again (2026-10-11): a paragraph before Run scores says how a rerun replays a group over the benchmark's members now: one member per task it ran, the bound key, who may rerun, when it is refused, and that a stored launch names its task drafts again."
    method: "Read the paragraph against services/run_group_reruns.py and services/run_groups.launch_record; test_run_group_reruns covers each rule. The Run scores section and the rest of the note were not re-read."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T19:14:48Z"
    details: "Selection runs review round 4 (2026-10-11): the match paragraph says a task id repeats nowhere and a digest must be a sha256, both refused before any read."
    method: "Read the sentence against routers/custom_benchmarks.OwnedTaskReference and services/custom_benchmarks.require_runnable; test_match_refuses_a_task_named_twice_or_a_malformed_digest covers it. The rest of the note was not re-read."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T18:15:00Z"
    details: "Selection runs review round 2 (2026-10-11): the match paragraph rewritten for the runnable check, the 100-candidate bound and the per-candidate probes."
    method: "Read the paragraph against services/custom_benchmarks.require_runnable and find_exact and routers/custom_benchmarks.match_benchmark; test_custom_benchmarks_api covers the unrunnable and missing refusals and the candidate bound. The rest of the note was not re-read."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T17:32:51Z"
    details: "Exact match on the server (2026-10-11): POST /custom-benchmarks/match and the three-way create lock."
    method: "Read the paragraph against services/custom_benchmarks.find_exact (_live_owned, grouped count) and routers/custom_benchmarks.match_benchmark; test_match_names_only_a_live_benchmark_of_exactly_those_versions covers exact, subset, superset, archived and another owner."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T11:23:39Z"
    details: "Selection runs (2026-10-11): My tasks' selected versions run as a reused or newly created custom benchmark. The rest of the note was not re-read."
    method: "Read the My tasks bullet against tasks/selection-run.tsx and data/custom-benchmarks-client.ts (findExactBenchmark, appendOwnedTasks)."
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "In-app plugins (2026-10-11): the Runs paragraph says the card's Analyze latest run launches over the newest run group, finished or not."
    method: "Read the sentence against AnalyzeBenchmark in analyze-control.tsx and its test; the rest of the body was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T07:11:58Z"
    details: "Round 16: the private save's assurance for unchanged inherited files is qualified. The rest of the note was not re-read."
    method: "Read the sentence against private_versions._changed_files, which compares digests with the base and records no scan result."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:24:40Z"
    details: "Credential check (2026-10-11): a private save checks the files its revision changed. The rest of the note was not re-read."
    method: "Read the added sentence against private_versions.save_private_version and _changed_files; test_a_save_checks_every_file_its_revision_changed and test_an_inherited_archive_does_not_block_editing_or_saving."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T04:02:25Z"
    details: "Push follow moved (2026-10-11): the Private saves paragraph names follow_pushed_version, run by the push route after indexing, and says another org member's push moves nobody else's benchmark."
    method: "Read the paragraph against private_versions.follow_pushed_version and _follow, routers/bundles.py, repoint_members' owner filter, and test_another_org_members_push_moves_no_one_elses_benchmark."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T03:09:17Z"
    details: "Push image bindings (2026-10-11): the Private saves paragraph says a push carries the image bindings its new version still names before repointing."
    method: "Read the sentence against index_prepared_bundle's repoint block (inherit_image_bindings with the new runtime references) and test_a_push_carries_the_images_its_new_version_still_names."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T02:37:10Z"
    details: "Push-only repoint (2026-10-11): the Private saves sentence says only POST /bundles repoints, at any visibility, and imports and publication do not."
    method: "Read the sentence against index_prepared_bundle's repoint_benchmarks flag, its callers in routers/bundles.py, repo_imports.py, forks.py and harbor_dataset_publish.py, and test_only_a_push_moves_the_owners_benchmarks."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-10T22:17:21Z"
    details: "Run readiness (2026-10-10): the Private saves section says a push of the owner's next version repoints their live benchmarks as a save does."
    method: "Read that sentence against index_prepared_bundle's supersede block in services/bundles.py and repoint_members; test_a_re_push_moves_the_owners_live_benchmarks_to_the_new_version fails without the bundles change and passes with it. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T11:56:22Z"
    details: "Result key (2026-10-11): the launch sentence says the result stays under the launched selection and the next launch submits only runnable picks."
    method: "Read that sentence against custom-benchmark-detail.tsx, lib/held-launch.ts and benchmark-run-launcher.tsx resultKey. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T11:44:13Z"
    details: "Held launch (2026-10-11): the launch sentence says the launcher keeps the launched selection until the live one moves after the launch."
    method: "Read that sentence against custom-benchmark-detail.tsx and lib/held-launch.ts and its test. The rest of the note was not re-read."
  - by: "claude/benchmark-prompts-workspace"
    at: "2026-10-11T16:00:00Z"
    details: "Drafts in run groups (2026-10-11): launches take task_drafts, slots record run_group_task_revisions, retries keep the draft, ingest stamps the slot task id, and Run scores count a slot's recorded draft digest."
    method: "Wrote the task_drafts paragraph and the Run scores sentence from with_task_drafts and finalize_run_group in services/run_groups.py, the router's comparison check, run_group_retries.py, results.py and the worker call site, and private_group_scope; ran test_run_groups_drafts.py, test_custom_benchmark_rounds_api.py and the worker's test_draft_slot_ingest.py. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-all-runs"
    at: "2026-10-11T12:00:00Z"
    details: "Graded runs and the Runs tab (2026-10-11): a member row's Runs cell is the graded-run toggle that expands the dataset page's completed-runs table, and the Runs tab lists every individual run of the members through GET /runs?custom_benchmark=."
    method: "Read the /benchmarks/custom/{id} bullet against custom-benchmark-detail.tsx, components/task-graded-runs.tsx and runs/benchmark-runs.tsx, and the filter against list_runs and _require_custom_benchmark_scope in services/runs.py and routers/runs.py. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-run-scores"
    at: "2026-10-11T12:00:00Z"
    method: "Wrote the Run scores section from services/custom_benchmark_run_scores.py, the RoundScope refactor in dataset_leaderboard.py and the rounds route, and ran the new rounds tests; the rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T02:00:00Z"
    details: "Shared task table (2026-10-10): the Benchmark tasks and /benchmarks/custom/{id} bullets say both pages render rows through TaskSetTable and show the run_readiness chip."
    method: "Read the Where it shows bullets for Benchmark tasks and /benchmarks/custom/{id} against benchmark-detail.tsx, custom-benchmark-detail.tsx and components/task-set-table.tsx. The rest of the note was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    details: "ge-analyze (2026-10-10): the Runs section says a custom-benchmark run's analyses are owner-only; schemas.py renames the analysis reads."
    method: "ge-analyze (2026-10-10): read the new Runs sentence against analysis_facts in services/analyses.py and test_a_run_group_analysis_is_its_owners_alone; the rest of the body was not re-read."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Task orgs: the fork paragraph now says a fork into the caller's own org claims it, read against fork_for_user passing org=user_id and index_prepared_bundle exempting only forks kept in their parent's org; no other passage changes."
    status: pass
  - by: "claude/repo-evals-import"
    at: "2026-10-10T17:40:00Z"
    details: "Repo imports (2026-10-10): custom_benchmarks.py adds replace_owned_tasks, which repository imports use; schemas.py adds the import and repository-benchmark models; the detail page gains the repository panel and My tasks' create form a Repository choice. The Membership and Where it shows sections now say so. Earlier: Attestation only (repo sources, 2026-10-10): schemas.py adds the repo-source request and read models; nothing this note describes changed."
    method: "Repo imports (2026-10-10): read Membership and Where it shows against the diff and added the repository benchmark lines; the rest of the body was not re-read. Earlier: searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists."
    status: pass
stale_after: "2027-09-30"
related:
  - "okf/architectures/run-submission.md"
  - "okf/datasets/dataset-taxonomy-publication.md"
  - "okf/architectures/ui-lab-consoles.md"
covers:
  - "services/api/src/ge_api/services/custom_benchmark_leaderboard.py"
  - "services/api/src/ge_api/routers/leaderboard_filters.py"
  - "services/api/src/ge_api/services/leaderboard_facets.py"
  - "services/api/tests/test_leaderboard_filters.py"
  - "services/api/src/ge_api/services/leaderboard_sources.py"
  - "services/api/src/ge_api/services/leaderboard_settings.py"
  - "services/api/src/ge_api/services/leaderboard_groups.py"
  - "services/api/src/ge_api/services/leaderboard_scoring.py"
  - "services/api/src/ge_api/leaderboard_serialization.py"
  - "services/api/migrations/versions/20261015_leaderboard_comparison_groups.py"
  - "web/src/components/leaderboard-groups.tsx"
  - "services/api/migrations/versions/20261014_310_benchmark_snapshot.py"
  - "web/src/components/custom-benchmark-leaderboard.tsx"
  - "web/src/data/custom-benchmark-leaderboard.ts"
  - "services/api/src/ge_api/custom_benchmark_limits.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/src/ge_api/services/custom_benchmarks.py"
  - "packages/ge-core/src/ge_core/task_taxonomy.py"
  - "services/api/src/ge_api/services/forks.py"
  - "services/api/src/ge_api/services/fork_run_returns.py"
  - "services/api/src/ge_api/db/tables/task_run_returns.py"
  - "services/api/migrations/versions/20261108_task_run_returns.py"
  - "services/api/src/ge_api/services/private_versions.py"
  - "services/api/src/ge_api/routers/custom_benchmarks.py"
  - "services/api/src/ge_api/routers/forks.py"
  - "services/api/src/ge_api/db/tables/custom_benchmarks.py"
  - "services/api/migrations/versions/20260930_custom_benchmarks.py"
  - "web/src/components/fork-dialog.tsx"
  - "web/src/components/custom-benchmark-form.tsx"
  - "web/src/data/behind-forks-hooks.ts"
  - "web/src/data/custom-benchmarks-client.ts"
  - "web/src/data/custom-benchmarks-hooks.ts"
  - "web/src/components/custom-benchmark-cards.tsx"
  - "web/src/components/benchmark-card-parts.tsx"
  - "web/src/components/ui/tile-grid.tsx"
  - "web/src/app/(app)/benchmarks/custom/[[]id]/page.tsx"
  - "web/src/app/(app)/benchmarks/custom/[[]id]/custom-benchmark-detail.tsx"
  - "web/src/components/lazy-tabs.tsx"
  - "web/src/lib/custom-benchmark-edit-reset.ts"
---

# Custom Benchmarks and One-Step Forks

A custom benchmark is a user's own ordered list of owned tasks, with a name,
a description, taxonomy and up to 20 tags of at most 128 characters each. Each taxonomy
key list holds at most 32 keys of at most 128 characters, bounds above every
registry cap, so oversized input is refused before the registry reads it. Owners, operators,
named recipients and the members of its shared organization can read it, and every signed-in
account once an admin publishes it (Publishing); it never enters `/datasets`, the catalog
filters or their facets. The benchmark builder does search a published one, as `<name> (Community)` (`okf/architectures/benchmark-builder.md`).
The benchmark has no converter, licence or upstream source; individual member
tasks retain their own provenance and licensing.

A new benchmark records the billing organization its owner launches under
(`organization_id`), and keeps it when the owner joins or leaves one. A benchmark created
for a fork batch, including the builder's new target, records the organization the
fork-creation policy checked (`admit_fork`), not the caller's default. If that is a shared
organization, its current members read and launch the benchmark as they would a published
one, until it is archived or its deletion starts. Each task in it still goes by the task's own
organization (`okf/architectures/organizations.md`, What members can use).

## Training data downloads

On a custom benchmark only its owner with edit access can export their own graded trials. Archived or locked benchmarks, shared readers and other submitters are excluded. The drawer accepts reviewed travel planning and CSV line count versions only. It lists missing evidence, unsupported versions and excluded attempts by reason. Users must leave out held-out tasks and confirm training rights. Downloads recheck access and grades before saving SFT or DPO JSONL. [ADR-0069](../adrs/adr-0069-benchmark-training-export.md) covers pairing, masking and validation families.

## Sharing

`test_benchmark_publication_sharing.py` checks sharing and publication decisions with
mocked sessions and lock calls; it does not execute SQL or prove PostgreSQL locking.

An open benchmark detail updates when the owner removes its viewer's share or reduces
it to View. The page hides the benchmark content and actions if access ends. A viewer
with public read access can keep reading under their current permissions.
The same notice refreshes the open saved member list when membership changes.
A confirmed refusal clears any open field draft or archive confirmation. If a Retry
later restores access, the page opens the saved detail.
When Edit becomes View, a warning explains that unsaved benchmark edits were
discarded. The member table restores saved order, field and comparison forms close,
and open prompt files show their saved text in read-only mode. If the Prompts tab is
recovering a retained instruction, it closes recovery and loads the committed prompt tree.
Archiving masks edit access without changing the share and does not trigger this
draft reset or its warning. Open field and Standard comparison forms keep their drafts
visible and disable Save from the archived detail.

The benchmark header's Share action grants View or Edit access by an existing, active GE account's complete email address, matched case-insensitively after trimming input whitespace. The owner and existing operators manage recipients; an editor cannot re-share the benchmark. A grant or a removal checks that the caller is the owner or an operator from an unlocked read, then takes the benchmark's review key before its row lock and checks again, so a review open, save or preparation that waited on the key is refused with 403 if its Edit share was lowered or removed ([repository human review](../architectures/repository-human-review.md), STA-900). Recipient listing uses the typed `BenchmarkShareRead` response (`user_id`, nullable email and display name, and `can_edit`). A listed recipient without an email keeps its existing grant and can be removed by account ID; changing its permission is disabled and the callback refuses a missing email. A recipient must sign in before receiving a grant. Missing or duplicate email matches are refused rather than selecting an arbitrary account. Each My benchmarks card's ⋯ menu offers the same Share action, above Delete. A grant also refuses an account whose WorkOS identity was deleted, since it can no longer sign in (`can_sign_in` in `services/identity.py`, the same rule sign-in applies). The dialog's email field suggests the accounts such a grant would accept from the caller's own shared organization, read from `GET /custom-benchmarks/{id}/share-candidates` (`share_candidates` in `benchmark_sharing.py`): a member of a shared organization the caller is in (`own_organizations` in `organization_access.py`), able to sign in, with an email no other such account shares, not the owner, and not already a recipient; a benchmark with an unapproved generated member returns the grant's 422 instead. The caller is whoever opens Share, so an operator sharing another account's benchmark sees its own organization's members, and a caller in no shared organization gets an empty list. Until 2026-12-12 the list held every such account on the platform, names and emails, for any owner or operator ([ADR-0038](../adrs/adr-0038-share-suggestions-from-organization.md)). Editors and other recipients get 404. Anyone else is shared with by typing their exact email. The grant still answers an email no single active account holds with the 422 above and grants one that matches, so a share manager can test one typed email at a time; each email that matches creates a real grant its recipient sees.

Hub keeps My benchmarks owner-scoped and adds Shared with me. Someone in a shared organization also gets My organization, with the private benchmarks and tasks their teammates made there. The generated API documents `shared=true` as the recipient view and email matching as whitespace-trimmed and case-insensitive. List and detail task counts include only members the caller can read. Every benchmark response, including lists, forks and mutations, reports the caller’s benchmark edit and sharing capabilities. Archived or deleting benchmarks report no edit capability; sharing management remains owner/operator-only. Account-level write capability remains a separate requirement: a read-only lab account cannot use a benchmark Edit grant for task authoring, and benchmark edit capabilities remain false for that role. Sharing management for an owner remains separate. View includes current member task versions, ordinary evaluation groups, retries, scores, trial evidence and reports. Ordinary evaluations launched by editors appear in scores, leaderboards, comparison-group run choices and task-source choices alongside the owner's runs. Editors can save only benchmark-wide-readable leaderboard source groups; their private draft executions cannot become the shared source. Owners and operators retain their existing private-draft source settings, which may intentionally appear unavailable to recipients. Shared settings and comparison choices apply the same task/evidence visibility rules as member reads, including approval of generated tasks added after a grant. Edit also permits benchmark changes and saving a member task's next private version, preserving its owner. An editor save updates only live benchmarks the editor may edit; other benchmarks keep their pinned version. Archived or deleting benchmarks retain member read access but no longer supply task-edit permission. Members added later inherit the benchmark grant; removing a member removes that route to task access. Existing independent task grants and operator permissions remain effective.

A View or Edit share opens the benchmark's Prompts tab: View reads the committed prompts, and Edit works the owner's drafts and runs them from overlays of its own; neither reaches repository files outside its prompts ([prompt workspaces](../architectures/prompt-workspaces.md)). Sharing does not publish tasks, expose provider credentials, or permit cancellation or retry of another person's jobs. Owner-only groups, jobs, trials and reports remain restricted to their submitter on every lane. Groups that execute unpublished draft revisions do not inherit benchmark sharing. Both kinds stay out of the benchmark's shared human review and are compared only with their owner's own such groups ([repository human review](../architectures/repository-human-review.md)). Shared lineage preserves retries of the same pinned task version; a descendant that selects another task version requires independent read access to that version. The same holds on every lane for a job a shared run's slot holds: since 2026-11-27 a group Regrade may register a job on another version than the slot's, and it is shared only with a reader who can read that version (`test_a_slot_regrade_on_a_version_the_reader_cannot_see_stays_private`). `_in_shared_run` counts a slot's job only on the slot's own version, so `shared_job` reaches this one through the job or trial it regraded, a step it takes only for a reader of the newer version. Such a job also gets no benchmark key from its slot, so the Runs list and sync ask `shared_job` about it for each reader. `benchmark_access.shared_job` decides this from the job outward. It works out the caller's shared runs once per statement, tests the job's own run, and follows parents only from a job that names one (456 of production's 14,531 jobs on 2026-11-13). A read's cost follows the jobs it asks about; before 2026-11-13 every read rebuilt every shared run's history first, 130 ms each on production. `test_shared_job_walk_up.py` held the check to the answers that earlier form gave, until STA-107 deleted its tests. Since STA-895, `shared_job` also accepts a same-statement `Select` or `CompoundSelect` `candidate_job_ids` anchor. Since STA-1351 it limits the lineage seed, the direct shared runs and the runs the walk is checked against, so it must name every job the caller tests; recursive parent steps, the STA-946 `job_submissions` bound, and public `IN` semantics are unchanged. `shared_job_exists`, whose callers may read a direct run their candidates leave out, still limits only the lineage seed and provides an explicit positive `EXISTS` form for enclosing-`EXISTS` callers (`visibility.trial_visible_to_candidates`), which also builds the reader's whole organization set: STA-1351 left that trial-set check's SQL as it was. Repository credentials, repository connections and Task QA sessions are not shared by a benchmark grant. Comparison reports remain private to their launcher and operators even when the recipient can read every source report. Generated tasks still require security approval before sharing. Evaluation reads recheck their pinned task origins, including tasks added after a grant.

Shared editors refresh both owned and shared benchmark lists after field or archive changes. Shared run-group mutation controls require target ownership or operator authority. Expanded shared rows load readable execution history and evidence, but request operator retry state only for the submitter or an operator. New-agent retries also require current task execution access, and Run again requires current live benchmark Edit access. Downgrades preserve owned cancellation, result recovery and retained-output regrade; readable results remain available. An owner without contributor write capability retains Share but cannot use Delete. Analyze keeps shared reports readable, but launch controls require authority over the selected run targets: a recipient may analyze their own runs, and operators retain their existing access. For mixed selections, the launch action names how many selected targets are eligible and runs only those; all selected reports remain available for reading.

[Stored run-group rows](../architectures/run-submission.md#stored-run-group-rows-2026-11-06) check surviving source trials, authoritative replacement grades even when the source was purged, and surviving jobs without trials. A superseded source still supplies cost and retained usage until purged. Owner-only groups skip that check. Dataset groups use an operator's access and custom benchmarks use the benchmark's public access or read share. If any trial fails the check, the shared summary withholds every trial-derived value, including child status, stage and phase, progress counts and elapsed time, even when an individual recipient can open each trial through an extra grant. Zero supplies this shared row to every Run Groups list reader: an account whose stored permission list holds one of the group's keys (`run_group_keys`, 2026-11-29; [zero display sync](../architectures/zero-display-sync.md) § Run group lists). REST answers the list from the stored summaries at once when its read was revoked, when no replica will answer, when the summary list is incomplete (`idsForSource` naming a group missing from `forSource`, or an empty `idsForSource` while `forSource` still holds rows) or becomes empty after rows were shown (an initial empty `idsForSource` answers 0 groups with 0 REST only after `forSource` is complete and empty too), or when a row will not parse. While its rows are still syncing, a page with nothing shown waits up to the 3-second pending deadline before REST answers, and a page already showing rows keeps them until the stored rows arrive and replace them. A submitter's missing or withheld stored row is recalculated with the submitter's trial access, while other readers get the shared projection. Direct REST group-detail reads use the requesting reader's access and still withhold the whole result if any contributing trial or trial-less job is unreadable. For a reader who reaches the group through a benchmark share, the statement that looks up the grant also answers that check (`group_trial_data_readable_to`), so a single or batched detail read looks up grants once before calculating the group's values and once after (`test_benchmark_sharing_batch_reads.py`, deleted in STA-107). A group either lookup leaves out gets the 404, and the first lookup refuses it before any value is calculated; a trial-data answer of False at either lookup withholds the read. A hidden regrade committed during the calculation is judged by the second lookup. A hidden regrade the values used is judged by the first lookup, even when a readable regrade replaces it before the second (`test_run_group_visibility.py`, deleted in STA-107). The stored-summary calculation and recalculated list rows (`_run_group_reads`), and direct detail reads (`_granted_reads`) when the grant lookup answers None (such as for an admin), check trial access (`_trial_data_visibility`) before and after the values in the same way. One case stays open: a hidden trial committed after the first lookup and removed before the second, inside one read, is judged by neither; one database snapshot for the whole read would close it. Share-list changes do not rebuild this summary.

Who may read a run is also written as keys (2026-11-14), and `store_runs` (`services/run_list_rows.py`) stores each listed run's keys in `run_list_keys`. `AUDIENCES` in `services/run_visibility.py` names three audiences, narrowest first. `public` is what a visitor sees. `signed_in` adds every run of a public task that is not owner-only, a draft, or an unapproved generated task. `evidence` adds every other run without owner-only evidence. `job_visible_to` is built from the clauses those audiences use, its submitter rule, `shared_job` and, since 2026-12-08 (STA-598), `organization_run`. `run_audience_keys` gives each job `audience:<first audience it reaches>` and `user:<submitter>`. Each benchmark run holding the job also adds `bench:<benchmark id>`, or `bench_owner:<benchmark id>` for a group holding an unapproved generated task, except through a slot execution whose job ran another task than its slot's. A run of an approved group of a published benchmark adds `bench:open` beside its `bench:` key (2026-11-29). A run a shared organization opens to its members adds `org_member:<organization id>` (`organization_runs`, 2026-12-08, STA-598; [Billing organizations](../architectures/organizations.md), Runs members see). A run held through a retry, regrade or agent-run parent counts while each step keeps the task (`benchmark_access.same_task_step`, which `shared_job` also uses) or leaves a task every account reads (`visible_to(None, benchmark_id=NULL)` in `task_access.py`: a benchmark-visibility or listed and accepted task, a member of a published benchmark that is no unapproved generated task, or a returned fork). A member of a private benchmark does not count: its owner holds the benchmark's keys with no grant row, and `shared_task` reads a member by grant alone, so the owner may not read a member someone else wrote (0 of production's 188 private-benchmark member rows on 2026-11-28). `run_lineage` records the task of each job such a step leaves as `crossed`. As in `shared_job`, only a job naming a parent starts that walk (`run_lineage`), and a keyed read builds it once. The signed-in graded counts build that set once for the family set they read (STA-408), and STA-418 joins it into the count once and includes returned forks through their parent family, so a bulk count neither rebuilds the walk per job nor misses a fork. `shared_job` reads the walk's jobs back through `job_submissions` (STA-946, 2026-12-13), so Postgres sizes the set from that table and hashes it: sized from the walk, it was estimated at 2,354,455 jobs for 13,258 and rescanned for each trial a check read. Owner-only jobs and owner-only or draft groups get no share key. An account's keys are stored on its row as `users.permissions` (2026-11-28): its audience and each narrower one, `user:<id>`, and unless it is an operator `bench:open` (migration `c8e4a17b93d6`, 2026-11-29), `bench:` for each benchmark it owns or is granted and `bench_owner:` for each it owns, as `shared_group` decides, and since 2026-12-04 (STA-374) `bench_edit:` for each benchmark a contributor holds an Edit grant on (`edits_through_shares` in `task_access.py`), which a `can_edit` change rewrites. Each member who can sign in also holds `org_member:<organization id>` for their own shared organization. This includes admin and dev accounts. The database writes that list. `services/user_permissions.py` states the SQL (`key_triggers.trigger_sql` builds its trigger text, which the task keys share), and statement triggers on `users`, `custom_benchmarks`, `custom_benchmark_shares`, `identities`, `identity_deletions` and `organization_members` rewrite the named accounts' keys in the writer's own transaction and add one to `users.permissions_generation` for each list that changed. Each rewrite first locks its accounts' rows in id order, and a benchmark's delete locks its owner and grantees in that order before it cascades to its grants (`user_permissions_accounts`), so two deletes whose owners hold each other's grant run one after the other. An account that is inactive or has a tombstoned identity holds no key. `viewer_run_keys` returns the stored list as it is and gives a visitor `audience:public` (2026-11-29, STA-71); an account holding no key gets none, and a reader with no account (the public listing's `STRANGER`) holds its audiences, `user:<id>` and `bench:open`. A non-operator account therefore matches a published benchmark's run by `bench:open` on REST and on Zero, whose query server reads the same list itself ([Zero display sync](../architectures/zero-display-sync.md)). On Zero an unpublish closes such a run to other accounts when its pass rewrites the run's row and keys and the replica receives them, and until then the replica lists the row stored before the unpublish (`test_an_unpublish_closes_a_run_to_other_accounts_once_its_row_is_rewritten`, deleted in STA-107). `GET /runs` leaves the run out from the unpublish's own commit, since the waiting ask withholds it from an account the live rule refuses (`withheld_runs`), on every lane. `keyed_runs_visible` admits a job holding any of those keys. A job whose lineage crosses to another task, or steps to a task-less legacy parent without a source trial naming the version (`run_live_checks`), keeps the live `shared_job` test beside its keys: the keys cover a step to a task every account reads, and `shared_job` also follows such a step for a reader who holds the job's task some other way (their own task, a task share, or a grant of a private benchmark holding it). On 2026-11-28 every task such a step left in production was private, so the keys reached none of the 77 run and benchmark pairs. A stored list alone never names those runs for that reader (79 of production's 19,197 stored rows had a live check on 2026-11-29); the REST run lists reach them through the live check. REST's run lists read the keys (`services/run_list_reads.py`, `run-submission.md` "REST reads"), and so do Zero's runs queries (`visibleRuns` in `services/zero/src/queries.ts`). A stored key must be rebuilt when any fact it reads changes: a group's approval (`unapproved_group`), privacy (`private_group`: owner-only or a draft revision) or membership, a job's lineage pointers or submitter, and the task, grading, purge, draft-run and owner-only evidence facts `AUDIENCES` reads. Grants and benchmark ownership are viewer keys (`viewer_run_keys`) and rebuild no run. A publication, its end, an archive or a delete start does: the `custom_benchmarks` row of `ASK_TABLES` asks for the runs of the benchmark's groups, which gain or lose `bench:open`, and for the runs of its member tasks, whose versions a share may now cross to or no longer cross to, and which gain or lose the scope key `cb:open:<benchmark id>` or, at an archive or a delete start, `cb:org_member:<organization id>:<benchmark id>` (`run-submission.md` § Stored run rows). `job_visible_to` sent the same SQL as before the keys, the statement the count and list reads were tuned on (2026-11-13), until `organization_run` joined it on 2026-12-08; the tuned reads have not been timed with it. `test_run_audience_keys.py` checks that the rewritten rule and the key match each admit exactly what the earlier predicate did, which it keeps verbatim, for a visitor, a grant-less account, the owner, a grantee, a published-benchmark reader and an operator, with the grant in place, withdrawn, published, or with the changed task version readable to one reader, a member of the benchmark, or a member another account wrote. It checks that an account's stored list alone, with no read-time step and no live check, names those same runs less the ones only the live check lends, never a run the earlier predicate refused, and that a share crosses to a later version only once that version is a published benchmark's member. It also checks that `job_visible_to` compiles to the earlier predicate's text, that each audience holds the narrower ones, and that the key walk starts only from jobs naming a parent.

Benchmark loaders remain owner/operator-only unless a caller explicitly requests shared reads or edits. Benchmark fields, archive, member ordering, leaderboard settings and launch selection opt in; Task QA, refinement, repository imports and owner-task append or replacement do not. A View grant permits reads, not task execution or successor-draft writes; Edit enables those operations while independent task permissions retain their existing behavior. Task detail and workspace responses share the `task_capabilities.py` projection for `can_run`, `can_run_gate` (`may_run_task`) and `can_save_private`; workspace edit checks remain separate. The task page disables launch when `can_run` is false. Each member row of `GET /custom-benchmarks/{id}/tasks` carries the same `can_run` for the caller (false when it is not stated), and the benchmark page offers Fork to writers when the member is runnable or has `public_fork` visibility. View alone lets a reader open a member at `/tasks/{id}`. Custom-group submission checks execution rights for every selected member after benchmark access, including comparisons and reruns. The full source membership snapshot includes hidden members even when a visible subset is selected. An all-members launch refuses if any member lacks execution authority. An account may launch a benchmark it can edit, a published one, or a live one of its shared organization (`launch_access`). In the last case some tasks may be closed to it, so its page sends the ticked ids instead of an all-members launch, up to `MAX_SUBSET_TASKS` of them.

Grants live in `custom_benchmark_shares`; `task_access.py` owns the task and benchmark-grant predicates (and refuses combining a signed-in `principal` with an identity-free `benchmark_id` audience); `benchmark_access.py` composes evaluation access from those predicates. Zero reads a task's prepared document through the task's stored keys instead (`task_keys`, 2026-11-29), which state the same rule with one wider case, a benchmark's owner reading a member the owner did not author ([zero display sync](../architectures/zero-display-sync.md), Task documents). `visibility.py` keeps the existing task-predicate imports available to callers without a reverse dependency. Read paths check grants in the database. `campaign_job` is the one job grant outside benchmark sharing: a job a campaign board links to opens to every signed-in user on the job read and the live stream, never its logs, and only while the board is readable ("Campaign contributions" in `okf/architectures/run-submission.md`). Run-group detail, slot, batch and cohort-anchor reads share one authorization helper; a batch checks foreign groups in one grant query while preserving requested order and duplicate IDs. Authoring writes hold task-family, task/draft and granting-benchmark locks through their final authorization check and commit, serializing downgrade, revocation, archive and member removal. Job polling, retained logs and trial streams apply the same shared-evidence boundary while preserving owner/operator access. Open ordinary trial streams recheck their grant and immutable job/trial privacy at connect, when a committed grant change reaches them as an authorization hint (the `custom_benchmark_shares`, `custom_benchmarks` and `task_shares` triggers), and before anything they send; no cache sits between the grant and the stream. If a replica's listener is down, an open stream closes after one more check and a new one is refused (`live-events.md`). A grant also queues each member's family for the score-refresh drain, so the stored boards that count what the grant makes readable are marked, and since STA-316 a revocation queues them the same way, so those boards drop what it closes ("A benchmark share is granted or revoked" in `okf/architectures/analyze-board.md`). Adding, dropping or repointing a member of a benchmark that has a share or is published queues its family by trigger (`20261202_benchmark_access_marks_boards`); a private benchmark with no share queues none ("A member of a published or shared benchmark is added, dropped or repointed" in the same note). Revocation removes this benchmark's grant without deleting tasks, runs or separate task shares.

## Publishing

An admin (`Admin`: role admin or dev) publishes a live benchmark with `POST /custom-benchmarks/{id}/publish`
and makes it private again with `POST .../unpublish`. Both are idempotent and run `set_published` in
`services/benchmark_publishing.py`, which an owner's approved request will call later. Publishing sets
`visibility = 'public'`, `published_at` and `published_by` together (the check
`ck_custom_benchmarks_published_when_public` pairs them), and its `visibility` change reaches every open trial stream as a `benchmark:<id>` authorization hint (migration
`7b2e9c41a5d8`). It is refused for an archived or deleting benchmark (409), and,
with the share dialog's message, while a member is a generated task awaiting security approval (422).
The publish and share checks read the pinned member version's `tasks.generated_origin` mark.
While a benchmark is live and published (`public_benchmark()`, `is_live_public` in `task_access.py`), every principal's evaluation and board scope -- owner, admin, submitter, sharee and ordinary reader -- uses the signed-in stranger's scope (`shared_group(None)` and `shared_group_scope`, STA-1036..1039). Owner-only groups, draft-revision groups, groups still holding an unapproved generated-task slot, and non-direct trials whose lineage fails `public_task_trial_clause() OR shared_job_exists(None, ...)` (such as private cross-version regrades and multi-hop regrades crossing a private intermediate version) are excluded from its leaderboards, Analyze boards, Run scores, folded totals, legacy snapshots and source pickers, while remaining intact in Run Groups and returning on unpublish or archive. Unpinned legacy snapshots (`independent_comparison` or unreferenced with `comparison_source_group_ids IS NULL`) are admitted on a live published benchmark only when `members` is non-empty and every member task satisfies `public_task()`, and public-scope member reads, legacy/saved/model coverage `task_ids` and snapshot filtering share `benchmark_member_tasks_query`, `normalize_public_task_ids` (aliasing via `public_benchmark_family_aliases` and dropping unaliased non-public ids) and `public_snapshot_members` in `task_access.py`, agreeing with `score_projection._nonpublic_published_benchmarks`. Direct-slot trials on a superseded older version stay counted (`ran_in_slot`, matching `carried_trial_clause`). Stored rounds `slot_ids` filter to `public_task()`, and saved comparison groups and model setups alias superseded private task UUIDs to the current public member UUID. `page_keys._benchmark_keys` skips its `~_owner_sees()` check when `public_benchmark()` holds so another user's private or draft run does not withhold `bench:open`. `set_published` (via `project_then_mark` on publish so campaign/comparison follows wait for marks, and via `end_benchmark_campaigns(..., mark_boards=True)` / `follow_closed` on unpublish) and `archive_custom_benchmark` (when published, via `end_benchmark_campaigns(..., mark_boards=True)`) call `mark_publication_scope_boards` between `lock_owners` and campaign locks, marking every board and model setup `DEFINITION` (dropping Zero page keys in-commit, keeping `bench:open` closed in `page_keys._granted`, and forcing live REST reads until rebuild) and deleting `StoredBenchmarkRounds`; `queue_published_nonpublic_benchmarks` performs one idempotent startup pass in `score_projection._project_queued`, queueing families and calling `mark_publication_scope_boards` in separate commits and logging `queued published non-public benchmarks benchmarks=<n>` (including `0`).
The startup recovery commits its drain-only family rows without projecting them inline,
then attempts the queued family drain before marking that benchmark for a publication-scope rebuild.
Failed families stay queued; a later successful projection marks their boards again.

A publish, an unpublish, an archive, a delete start or a rename of a published benchmark, and any
change to its members, asks for a new catalog search index, so the benchmark builder finds the
members shortly after a publish and stops once it ends (migration `e1c7a4b92d53`, STA-91,
`okf/architectures/catalog-search-index.md`). The Benchmarks page never counts them.

Publishing gives every signed-in account a View grant on the benchmark, plus launch rights, on every lane,
for as long as it is live: `public_benchmark()` in `task_access.py` also requires `archived_at` and
`deletion_started_at` to be null. An admin's archive, or a delete that ends archived, closes it to everyone
but its owner, editors and admins while it stays published; Unpublish still reaches it. The archive and the
start of a delete reach every open trial stream as a `benchmark:<id>` authorization hint, as publish and
unpublish do: the `custom_benchmarks` trigger watches `archived_at` and `deletion_started_at`.
Zero reads the benchmark's stored leaderboard pages through stored keys (2026-11-30, STA-74;
`okf/architectures/zero-display-sync.md`, Stored page keys), on every lane. Members of a shared organization
can read the owner's stored Standard and Model pages through the organization key when the
benchmark is live and the whole page passes the checks in Stored page keys (STA-881).
On a private archive with an organization id, `close_benchmark_pages` drops that organization's
key and leaves the owner, sharee and operator keys in place. On unpublish or published archive,
it drops `bench:open` and the definition mark then withdraws the marked pages from every reader
until rebuild. Both drops skip locked rows. Each close stores one ask naming the benchmark
(`analyze_page_key_asks`), and the control worker answers it under the board key lock
(`drain_page_key_asks`): it lists the benchmark's stored pages once it holds the lock, so it takes
a row the drop skipped, any stale key a concurrent write landed after it, and the keys of a
page a build stored after the close read the pages. A member task that stops being approved or
public tries, in its own commit, to drop each page key that rested on it and stores an ask naming
the task (`analyze_page_keys_narrow`). That drop skips a key row another transaction holds, and a
key write in flight can land a stale key after it, so the worker's pass under the lock finishes the
removal for every page listing that task. A page that covers an older version of a member keeps
`bench:open` while `public_history` holds for this benchmark (STA-881, 2026-12-30), as REST does. A
revoked share narrows the
sharee's stored list, and that change deletes the sharee's own `user:` key from every page and
board of theirs in the revoke's commit and stores an ask naming the account
(`analyze_page_keys_account`, revisions `f4b8d2e6a371` and `a5c9e1f3b7d2`). The revoke takes the
board key lock before it deletes the grant (`remove_benchmark_share`), so a key write that read the
grant has committed by then and the key it stored goes with the rest. The same pass then
writes back each key that still holds, so a personal group's or model setup's page that covered a
task they read only through the share stays without it. A publish writes no
page key itself: the run group pass it asks for gives the pages `bench:open` with the runs, and a
published benchmark's page that covers no run gets it at its next build or worker start, read over
REST until then.

- **Read**: `benchmark_access(edit=False)` admits it, so its detail, members, leaderboard, Run scores,
  Analyze and Zero leaderboard pages open; `shared_group` opens its ordinary groups, jobs, trials and
  reports; `public_member` in `task_access.py` makes each member readable, which also lists it in `/tasks`.
  For a repository-kept benchmark, Prompts lists and reads the repository's declared prompt files and the
  tasks' instructions, never another repository path, through the owner's GitHub App installation.
  Owner-only (private skill overlay) and draft-revision groups stay their submitter's.
- **Run and fork**: `public_member` is part of `runnable_to`, so a member runs for anyone signed in, lab
  accounts included, as a Library task does; forking needs a writing role (`POST /forks` takes
  `Contributor`), so a lab account reads and runs only. `launch_access` admits the benchmark-wide launch,
  Run again and round completion. A fork lands private under the forker's org. Both fork routes (`POST /forks` and a fork draft) take
  `FOR SHARE` on a source benchmark they reach only through publication (`lock_in_id_order`, in one id
  order with any exclusive lock): launches and other forks go on, and any write that locks the benchmark
  row waits for it: a member change, or an admin's field edit, archive, delete or unpublish.
- **Not granted**: Edit. Leaderboard settings, comparison and model groups, group watches, Prompts drafts,
  sharing and Task QA keep their owner, editor and operator rules.

While the benchmark is published, the API refuses its owner's and editors' changes to its fields or
members with 409 ("this benchmark is published; only an admin changes it now"). The refused changes are
rename, reorder, remove, append, archive, linking a repository, a repository import or Make
current into its linked benchmark, and deleting a member task (the task delete names the published
benchmark). A private save of a member task leaves the published benchmark pinned to the version it held.
Admins can make every one of these changes, deleting a member task included, except that an append of a
generated version awaiting security approval gets the publish's 422 and an admin's save, push or fork
update whose new version is an unapproved generated task leaves published benchmarks pinned on the old
version (`moves_on_save` checks `~unapproved_origin(new_task_id)` in SQL), so a published
benchmark never holds a member its readers cannot see or run. Deleting the benchmark stays admin-only (`can_delete`); its
owner's delete preview answers the same 409, and anyone else's a 404. An admin's delete removes only the runs
of the owner, admins and Edit-grant holders: a Community reader's runs are held back, and the benchmark ends
archived. A signed-out visitor still reaches none of it.

`GET /custom-benchmarks?public=true` lists published live benchmarks, newest published first, with `q`
(name or description), `domain` and `capability` (one key each); `shared=true` keeps matching explicit
grants only, `organization=true` lists the private live benchmarks teammates made in the caller's
shared organization, and more than one of the three is a 422. Reads carry `owner_name`,
`published_at`, `can_launch`, `can_publish` and `locked` (published, and the caller is not an admin). `can_edit` and `can_share` keep
meaning Edit and Share access while published; `locked` says the fields and members are frozen, and a
client reads it before offering a change.

In Hub, Zero updates My benchmarks and Shared with me on writes. Shared with me requires an explicit grant, including for admins, and a revoked share leaves the list. Both lists keep a benchmark during deletion until it is archived or removed. The browser reads the same list over REST during a Zero fallback. The organization list and the Task QA refinement launch picker still read from REST.

Forking into a published benchmark is a separate 409 for every writer, including admins.
The fork dialog uses `visibility` because admins can edit a published benchmark while
`locked` is false. See [Forking](#forking).

The Community page (`/benchmarks/custom`) lists them as cards naming their owner, with a search box and
one domain and one capability select. The count (`N benchmarks`, `N found` under a filter) sits on a line above the cards, not in the page header (`ResultLine`, 2026-12-02, STA-291). Community and My benchmarks use the same `TileGrid` as the Library.
In My benchmarks, Shared with me and My organization, each tile has a frame and the grid has none.
Cards wrap to fit their container and stay within 28rem each. A card, here and under My benchmarks, shows its task count, a
description clamped to two lines, and its primary domain and capabilities as two chips and a `+N` chip whose title names
the rest (2026-12-02, STA-290). A chip wider than its row truncates its label and keeps the whole label in its `title`. React keys each chip by its axis and term key, since the registry may list one label on two axes. The detail header lists every domain and capability.
The Library and Community pages link to Library, Community and [Task Search](../architectures/catalog-search-index.md#task-search) beside Start A Campaign.
Links to Library and Tasks disable route prefetch when they carry query parameters. Community links omit those parameters.
Start A Campaign still offers Library and Community. Each Community card the viewer can launch that holds a task offers Start A Campaign too.
A campaign on a published benchmark pins its members at start, and every member edit that can add then appends
the members whose task the campaign has no tile of to each live campaign (`_mark_member_boards`
has `follow_queued_jobs` call `follow_added_members` before it recounts, 2026-11-25). Unpublishing, archiving or
deleting the benchmark ends it ([campaigns](../architectures/campaigns.md)). Removing a member
(`set_member_order`) reopens, in that commit, every live campaign's carried tile whose trial
counted only through this benchmark's publication of it, this benchmark's own campaign included
(2026-11-24), in the same campaign step as the queued scores its member mark projected. A repository import's sync (`replace_owned_tasks`) runs as a contributor, which a
published benchmark refuses, so it never drops such a member. Unpublishing, archiving or deleting
the benchmark does the same for every member, in that write's commit (`follow_closed`, run by
`end_benchmark_campaigns`). Simultaneous withdrawals lock affected campaigns in id order and
recheck each carry under its tile lock, so the last withdrawal reopens it in its commit.
The detail page shows a
`community` chip and the owner; an admin's
menu holds Publish to Community or Unpublish from Community. Neither the card nor the detail menu offers
Share on a published benchmark, because every signed-in account already reads it; grants made before
publishing stay, and Unpublish brings Share back. A locked owner sees a band saying only an admin changes
its fields or tasks now, loses Edit, Archive and the member table's reorder and remove, and the fork and
Add to benchmark pickers leave a locked benchmark out. A reader without Edit can
still select members and launch runs, because `can_launch` is true; it counts an Edit grant only where the
grant takes effect (a writing role), so a lab account's Edit grant offers no launcher, as before publishing. An open Community list reads published, live benchmarks through the shared Zero list and updates when their rows change. Domain, Capability and case-insensitive name or description search filter the rows locally. Search treats `%`, `_` and backslash literally; the REST fallback escapes them in `ILIKE`. JavaScript and PostgreSQL locale case folding can differ for some Unicode characters. A search over 200 characters asks the user to shorten it; other failed fallback searches show their error and Retry instead of cached matches. When Zero cannot answer, the existing REST list and `community` live subject provide the fallback. Migration `cbcb6d8445ff` sends that subject when a row is or was public, and a member write stamps `updated_at`, so card counts follow too. Community benchmarks count nowhere in the Library or the
landing site's benchmark number.

### The public site's listing

`test_public_benchmark_decisions.py` checks run grouping, best-trial selection,
stable task chunks and incremental document writes with database-free inputs.
`test_public_listing_refresh.py` runs `refresh_listing` over fakes that answer by the
listing, benchmark, setup, owner and board they are asked for: which parts a pass
builds, holds, keeps and drops, which source digests it records, and that a failed
stranger read leaves the listing untouched. It does not establish the upsert's conflict
handling, the status trigger's write, the row lock in `refresh_listed` or that any query
is valid SQL.

An admin puts a published, live benchmark on the public site with `POST /custom-benchmarks/{id}/list` (the
detail page's "List on public site") and takes it off with `POST .../unlist`. Any number can be listed. `set_listed`
answers 409 for a benchmark that is not published, not live, or has no saved model setup. The route refuses a non-admin with 403, and `set_listed` itself answers a
non-admin 404 as `set_published` does. Pressing List on the benchmark already listed changes nothing but asks for
another refresh; on a listed benchmark the detail page's menu offers that as "Refresh public page", beside
"Remove from public site". Renaming a listed benchmark, or its owner saving a new profile name, asks for one too
(`refresh_listings`), since the card copies both names and no score change rewrites them; a classifier run that
changes a member's domain, capability, or taxonomy assignments (`persist_controlled_taxonomy`, `backfill_fork_taxonomy`)
asks for the same and marks affected app Analyze boards (`mark_taxonomy_boards`), and a dataset publication asks every
listing for one, since it can become a listed fork's nearest source. Publishing or unpublishing a benchmark, and archiving or deleting a
published one, asks every listing too (`publication_changed`): a published benchmark's groups lend their runs to every account
(`shared_group`), so they reach any listing holding the same tasks and leave it when the benchmark closes. Member edits already ask through
`mark_member_boards`, and so does a saved version that moves a benchmark onto it (`repoint_members`). Each of these asks the listing's own refresh (owner kind `listing`), which runs in its own workflow and never in a board's pass. So a pass over the benchmark's private group boards that hangs or fails does not delay the public page's refresh (issue #2008, 2026-11-17). A commit that asks a listed benchmark's pass asks its refresh too, as does the start of each of that benchmark's passes, whatever started it, and so does the stamp that stores the listed setup's board, which a benchmark's pass now builds before its group boards. A stamp that leaves no mark skips the listing's 30 s gap, so the page refreshes as soon as its board is stored ("Marks and the rebuild" in `okf/architectures/analyze-board.md`). A `ge-ingest` command starts no workflow, so it runs the passes its commits asked for itself, before
it exits (`_run_asked_passes`), as the worker does: it rebuilds the benchmark's marked boards,
which the listing's leaderboard reads, then runs the listing's refresh last. The controlled-taxonomy backfill needs this. Unpublish, archive and the start of a delete close the listing, and its stored documents go with
it. The detail read fills `listed_at` and `listing_refreshed_at` for an admin, and every other read leaves them null.

`/benchmarks/` shows one card per listing, with the benchmark's name, its owner's display name and its task count,
and no domain or capability. A card opens `/benchmarks/?listing=<id>`, the benchmark's results. The site is a static
build, so one page serves both, and a listing's id in the query string is what names it. The built page's `<main>` is
empty. On a request without `?listing=`, the landing Worker writes the cards into it (`landing/worker/benchmarks.ts`)
from the `site-benchmarks` KV key, so the list is in the HTML before Zero connects. The API rewrites that key from the
`card` parts after each listing change, and a part that is not a whole `PublicCard` never reaches it. The Worker serves
the page as built for an empty, missing or malformed value.

`public_benchmarks` holds each listing and its saved setup. `public_benchmark_parts` holds the documents the pages
read: `card`, `leaderboard`, `status`, `analysis`, `measures`, `bytask:<key>:<n>`, `tasks:<n>` and `runs:<n>`; tasks and runs split on `ordinal // 50`, so removing a member
shifts no other such part. `services/public_benchmarks.py` builds them as `STRANGER`, a contributor with no grant, through
the reads any other signed-in account gets, and writes them through closed models in
`public_benchmark_schemas.py`, so a new field on an app read cannot reach the page by accident.

The `analysis` part (2026-11-13) holds what the landing's two charts draw. It lists each domain with its task count,
the count of tasks with no domain, and every domain and capability pair of five or more tasks, largest first and equal
pairs by key. Each pair gives each model's mean reward over it (rounded as the figures below are) with `scored`, or null where the model
has none, in the order of `models`. `scored` means what the leaderboard's `covered_tasks` means, over the pair: scored
coverage, the tasks with an attempt that has a reward. A failed attempt is ungraded and not counted, so a page words the
count as tasks scored, never tasks run or attempted (the app's "Scored tasks 4 of 6" on hover). Since 2026-11-15 each
entry of `domains`, and of the new `capabilities` (each capability with its task count, from the app's capability axis),
also gives `means` in the same `{mean, scored}` form: a domain bar counts each model's mean reward over every task whose
primary domain it is and on which the model has a rewarded attempt, and a capability bar the same over its primary
capability. They are the stranger's `_axis` reward cells, so they count what the pairs count. A domain or capability
under five tasks keeps its means and carries `thin: true` (owner, 2026-11-15), and the page draws none of them, as the app does not
(`analyze_sectors.THIN`; STA-1235, 2026-12-22); a mean is null only where that row has no reward cell. Since 2026-11-16 each entry also gives
`task_keys`, the `org/name` of every task its count covers, copied from the same `_axis` term (`members`). The pair floor still leaves a thin pair
unlisted. An axis mean minus the listed pairs can give an unlisted thin pair's mean, which the `tasks:*` labels and
per-task figures already publish, so the floor decides what is drawn and hides nothing. The landing's Domain / Capability switch reads these
entries; `pairs` is still written and no page reads it. `terms.domain` and
`terms.capability` hold each listed key's label and definition from `TAXONOMY_REGISTRY` (`terms.capability` every key of
`capabilities` and of `pairs`), the registry
`GET /custom-benchmarks/taxonomy` reads; that route needs a session, which a signed-out visitor lacks. There is one map
per axis because the registry keeps a key unique only within its axis. A key the code's registry lacks (a stored label
row its wording no longer carries) is its own label with an empty definition, as `term_label` gives it, so the pass
still writes the `leaderboard` part. `models` gives each leaderboard row's model, harness, reasoning and `unfinished`,
built by the same `_public_row` when the part was built. It is the part's own list: a held part (below) can name other
rows than the live `leaderboard` part, so a page reads each mean against `models` and never against leaderboard rows by
position.

The figures are the stranger's own. `analyze_stats.public_sectors` runs `board_sectors` over the trials of the
stranger's leaderboard rows and their reward cells, and never reads the stored Analyze board, which is the owner's and
counts owner-only and draft-revision runs a stranger cannot see. A task is grouped by the labels of its pinned member
version, the ones the task list shows: `_member_labels` reads them from the same `task_reads` the `tasks` parts come
from, taking the newest member version when a family has two, while the means come from whichever versions ran. Since
STA-1409 (2026-12-22), the app's Analyze board uses the same newest visible listed-version rule (`analyze_sectors.labels_query`),
so the two differ only where the owner has runs a stranger cannot see or runs on a version a stranger cannot read.

The charts hold during a run, as the app's Analyze statistics do ("Stored inputs, and a trial scored in a run still
going" in `okf/architectures/analyze-board.md`), while the `leaderboard` part follows every pass. Since 2026-11-17 a
going run's scores ask no pass, so the `leaderboard` part also waits for the run's end, unless a pass another event
asks (another run's end, a removal, a save) refreshes the listing meanwhile. When the part's
source has moved and `run_going_on` finds a run on one of the members' task families still going (a job running, or a
failed one awaiting its automatic retry, not counting a paused group's queued jobs), the pass keeps the stored part and its remembered source. It counts only runs
with a trial the stranger counts (`counted_trials(STRANGER)`), as each board counts only its builder's (#1830), so an
owner-only run, which moves no public figure, holds nothing. The run's end
marks every board holding a family it ran, and the pass that mark asks for builds the part once. A pause does the same
(2026-11-17). A paused group's queued jobs wait with no deadline, so only a job it launched keeps it going. When a job
was still open and nothing it launched is still going, its pause asks the refresh of each listed benchmark holding one of
its families, after the listing's gap as a rename does, or at once when a score mark held a board, since that board's
pass asks the listing too. Otherwise one later event asks once, as a run's end does: the last launched job's end or return
to the queue, or the automatic retry decision on a failed one. A resume holds the parts
again until the run ends ("A pause ends a run for its boards" in `okf/architectures/analyze-board.md`). A listing's first
build is never held: a listing with no part yet builds once from the scores so far, then holds; nor is the `none:`
marker, which stores no part and which the same source builds again. Existing listings
get a new part on the first deployment that writes it, without waiting for a run: the control worker's start asks one
pass, marking no board, of each listing missing the digest of a part `SOURCED` names (`leaderboard`, `analysis`, `measures`), and
every pass that commits keeps each one's digest or `none:` marker (`ask_unsourced_listings`, started in
`ge_worker.main`). The ask runs there, not in the score worker's start-up pass, because a release stops the old control
worker before it starts the new one (`infra/main-vm/ge-release.sh`), so no older release's control worker can take the
pass and store the parts without the new fields; the score and control workers restart in no fixed order. An ask that
fails is logged (`unsourced listing ask failed`) and the worker serves on while it asks again after a failure-only
backoff of 5, 10, 20, then every 30 seconds, until an ask succeeds or the worker stops. The same ask covers
each listing whose `shape` digest is missing or differs from `_SHAPE_DIGEST`, the hash of the `PublicLeaderboard`,
`PublicAnalysis`, `PublicMeasures` and `PublicByTask` JSON schemas with their titles and descriptions removed, plus the By task chunk format, size and `MEASURED` keys and the run cells' `LABELS_VERSION` (`public_run_labels`), so a field, type, chunk format, measure or cell wording change moves it and a
docstring edit does not. Changing `LABELS_VERSION` also moves every run chunk's fingerprint.
Version 3 rebuilds the groups under the public team rule even when the scores have stayed the same. That pass rebuilds the three parts whatever their source digests say, and a run going does not hold it (2026-11-16): a stored `analysis` or `measures` part under an older shape is built again at once from the scores so far, as a listing with no part yet is, and the pass records the current shape, so a deployed field reaches a listing whose run is long. Both are read from the trials (`public_sectors`, and `public_measures`, which reads the stored board only while it carries no mark), not from the held board's statistics, so the rebuild has every new field. The rebuilt part then holds again for the run's end as above, and a part already on the current shape is held exactly as before. Until 2026-11-16 a part under an older shape was held with the rest and the shape was recorded only after the run's end, so a field added by #1947 (`means`, `thin`) was missing from the stored `analysis` of a listing with a run going. The start-up ask (`ask_unsourced_listings`) is the only reader of the unrecorded shape; it asks one pass per control worker start, as before, and no other pass is added. The `tasks` and `runs` parts are not covered: a field added to `PublicTaskChunk` asks no pass at
start-up and lands on a listing's next pass for any reason, since every pass rebuilds the `tasks` parts, and one added
to `PublicRunChunk` lands only when that chunk's fingerprint moves. With no run going, the pass that rewrites the `leaderboard` part rewrites this one too. This
delays a result a signed-out visitor expects, on every lane alike: while any such run on a member's family is going, the
public Benchmarks page's Analysis charts keep their figures from before it (models, means, counts and wording), and the
`measures` part its figures, and the Leaderboard above them keeps its own (until 2026-11-17 it moved with each scored
job's pass), moving only with a pass another event asks, and a gate-failed listing stays absent until the run ends. The `status` part does not say
a run is going: its `updating` says scores are still being stored (the score queue holds a change or the board carries
a mark), which can be false through most of a run.

A pair under five tasks is not listed. A model's mean covers only the
pair's tasks it scored, given as its `scored`, so it can rest on fewer than five. The stranger's pool counts a run in
the benchmark's groups whatever its task version's visibility, as the leaderboard does, so a round run on a member's
private newer version moves the means as it moves the leaderboard, but that version's labels are never read: the task
stays in its member's domain and pairs. A pinned version never classified under the registry shows its legacy label
(written by `task_taxonomy.resolve_taxonomies`, which `resolve_taxonomy` calls for one task) in the task list and counts in `unlabelled` in the charts, which group by
registry keys alone; a family run in the groups that is no longer a member counts in `unlabelled` too. The app's `_trim_hidden_sectors` is not applied, so a term of fewer than three tasks keeps its means here; the part
reads no hidden version's label and lists no pair under five. The part is absent while the app's
sector gate fails (fewer than 30 tasks with a domain, or fewer than 3 domains of 5 or more) or the domain axis is not
offered. A pass that finds this stores `none:<digest>` in `source_digests`, so the next pass over the same source does
no sector work. These rules hold on every lane alike.

The `measures` part (2026-11-15) holds, per leaderboard row, the figures behind the app's Ranked, Per round, Reward
against cost and wall time cards, and the signed-out page query (`publicBenchmark.page`, every part but `runs:*` and
`bytask:*`) syncs it with the page. It uses the board already computed and recomputes only when that board
holds what a stranger may not see (the owner's rule). `analyze_stats.public_measures` first tries `_stored_measures`, the
one place a public part reads a stored Analyze board: it copies the `configs` and `cells` rows of `MEASURED` from
the setup's stored board (`analyze_model_stats` for the listing's `settings_id`, built as the owner), renamed to the
stranger's config keys, when that board carries no mark and, for every row of the stranger selection `public_sectors` takes
(`page_selection`, taken once per pass for both parts), the board's configuration with the same row id counts exactly the same trials, failed attempts
included. The same trials under the same row give the same cells, task versions and task counts, and a row only the owner
sees has no stranger row and is left out, so the copy holds no owner-only or draft-revision trial. A mark means a score the
board has not taken yet, such as a regrade that changes values without changing trials. Any other board, an owner-only trial in a public
group, or a board lagging the pass, takes the keyed read: the board's own cells and `CONFIGS` aggregate in one
statement (`KEYED_MEASURES`), keyed to read only the keys in `MEASURED`. Both paths then sum `rounds` with
`usage_totals` over those cells, so a round never depends on the path; neither reads `RETRIED`, since the part carries
no retried spend. The listing pass runs right after the owner's rebuild
(`analyze_rebuild_pass`), so a settled board is the usual case. The keyed read is opt-in: each `RAW` branch and `SPANS`' `mixed`
holds a slot that an unkeyed fill leaves empty, so every query the board runs is byte for byte what it was, and a
judge branch runs only when a `judge:` key is bound. Each of `rows` names its leaderboard row as `models` does, with
`group`, its public key from `analyze_cells.public_keys` (`config_keys`' shortest unique prefix, eight or more
characters, over a sha256 of the same saved model group id or configuration digest, so it is no prefix of either),
which a page joins on instead of position, and `scored` (the row's `covered_tasks`). `measures` lists every key in `MEASURED`: mean
reward, cost and wall time per trial, plus input, output, cached and reasoning tokens. Each entry
gives the registry's aggregate over task means as `value` (a median for the token kinds and wall time) and the tasks it was recorded
on as `tasks` (the app's "recorded on N of M"), and the task means' `median`, which wall time draws. It carries no
interval or quartile (owner, 2026-11-15: the page draws bars only, no whiskers or box). A key no task recorded for that row has every figure null and
`tasks` 0, never a 0 figure. `rounds` gives `usage_totals`' one-round sum of each usage key and of total tokens, with the tasks summed. Figures are rounded to four decimals, a nonzero one under 0.0001 keeps six significant digits, digits past 12 decimals are dropped as float noise and a zero is never -0.0
(`public_benchmarks._figure`, 2026-11-15), so a trial that cost $0.0000123 is never published as 0 and a token count is
never trimmed; `_SHAPE_DIGEST` hashes that rule too, so a change of it asks every listing one pass at deployment. It counts what the
leaderboard counts: owner-only and draft-revision runs move no figure, and a run on a member's private newer version
counts as it does on the leaderboard. The part is gated on the leaderboard's digest plus the stored board's
`computed_at`, so a board rebuild for a correction the page never shows (a backfilled usage value) rebuilds it, and held
while a run is going, as `analysis` is; with no row a stranger counts, a pass stores `none:<digest>` and no part. These rules hold on every lane
alike.

The `bytask:<key>:<n>` parts hold the figures behind the By task card: for each
member task with a cell, the mean of that key per row over its counted trials and the trial count `n`. They come from the
same read as `measures`, the stored board's `cells` on the copy path and the keyed cells otherwise, so they count the
same trials. `groups` lists the rows' public keys in the `measures` order, and each task's `means` and `n` index it inside
the same part. A task is named by the `org` and `name` its Tasks row shows, never by ordinal, because each part is
written only when its own digest moves and a visitor can hold a newer `tasks` part beside an older `bytask` one. A row
that never ran a task is null on 0, a cell of a family that is no longer a member is dropped, and tasks are sorted by
org and name, then split into chunks of at most the existing 50-task `CHUNK` size; an empty measure still has chunk 0.
The parts are written, kept, held mid-run and dropped with `measures`. Their names and digests in the listing's source
digests identify the complete set, so a missing or extra chunk rebuilds `measures` even mid-run. The shape change asks
each existing listing to rebuild, and the same transaction deletes legacy single parts and stale chunks as it writes
the new chunks. They carry no version, trial or account. The page asks for one measure at a time with
`publicBenchmark.bytask`, which reads the unchunked `bytask:<key>` name and chunked `bytask:<key>:<n>` names alike,
since the owner's design loads See more's figures only when it opens. It reads every chunk for the measure, so this
limits each row rather than total egress; each chunk repeats the groups and adds its own envelope.

The page hides the same results on every lane. Owner-only runs and draft-revision runs are neither counted nor
listed, as for any other account. The page never shows a saved model group's name or a Group column, and a row names
its model, harness and reasoning instead. On every lane, **Show all graded runs** includes visible grades from other accounts.
A team trial without [public scoring proof](../architectures/run-outcome-classification.md#team-scoring)
gets its own row without pass@k. It has no effect on the group's trial count, best grade or
pass@k. When a run splits, the page checks the configurations of the remaining visible trials
to decide whether they belong with other runs. Each split row uses its own configurations
for model, harness and reasoning. Without one, those cells show dashes.
Even when the group lacks a stored total,
its best grade comes from the remaining trials. Details, trial links, votes, selection, task contents, files, the Queued line and a run's token breakdown stay
in the app. Each `leaderboard` row carries its tokens per round split into input, cached and output (2026-11-14), which
the page does not draw yet, and no reasoning tokens, since a leaderboard row's usage (`LeaderboardRoundUsage`) records none. Tokens and cost on a run are finished text, because their wording carries how much was recorded. A run
row of several rounds shows "N rounds" under Run elapsed, as the app does.

On every lane, `render.ts` lays out the leaderboard part's values differently from the app's table
(`web/src/components/leaderboard-table.tsx`, which keeps its layout). It shows the header and five rows and scrolls the rest inside the frame;
every row stays reachable and print shows them all. One cell holds the model with its harness, version and reasoning
beneath, and that heading offers the three stored sorts. Tokens per round read compact at four significant digits
(454.7M, 1.477B), with the exact count in the cell's title and in screen-reader text. A row with no complete round shows its summed tokens, time and cost
with no coverage note, shown, spoken or in a title, on every lane, as the app's tables do; its Tasks cell (184/330) states the coverage. A part's `cost_estimated` changes nothing a visitor sees, on every lane and harness: the cost shows no "estimated" label, as the app's leaderboards do (`leaderboard_usage.aggregate_usage` sets the flag for a whole row when any one counted receipt's cost was estimated). Sort headings carry no border, only a tint on hover and keyboard focus. The task list names each task by its name and
version, on every lane, while the app shows `org/name`. Only a name that two orgs in the listing share shows each
task's org before it, in the cell and in its graded runs' table name (`sharedNames` in `render.ts`). The shared names
come from the last complete read; a partial read during a reconnect only adds to them, so a name keeps its org until a
complete read shows no other org using it. The `tasks` part
always carries `org`. It prints a
task's stored title under its name only when the two differ, where the app always shows both. Each task's graded runs
scroll sideways in a frame of their own.

On every lane, the page draws the listing's `analysis` part (written by the worker, PR #1849) as an Analysis section
between the leaderboard and the task list, through `landing/src/lib/public-benchmark/analysis.ts`. With no `analysis` part
the section is absent, and so it is for a part whose `domains` is empty because no task has a domain label: that part has
no slice to draw and reports nothing. The part is read as the writer stored it, like every other part, with no validator. The tables draw
first, and a part the section cannot draw hides only the section and reports with `console.error`. The section is one tile:
a Domain / Capability switch (Domain pressed on load, shown only when the part's `domains` and `capabilities` both list
terms, a switch returning the chips to All), an All chip, picked on load, then a chip for every term of the switched axis
(its task count, biggest first; a term the part marks `thin` has its chip text in `muted`, pressed or not, and since 2026-12-22 (STA-1235) no bars or table: "Games &
Simulation has 4 tasks, too few to compare models on."),
then that axis's ring beside the picked chip's bars, or switch, chips, ring, bars stacked on a phone. All (added
2026-11-15, `allShown`) draws each leaderboard row's `mean_score`, the figure the leaderboard prints, coloured by
`slotsBeside` as See more colours it, its chip counting the rows' `task_count` and each hover card giving `covered_tasks`;
it outlines no slice, a row with no `mean_score` has no bar, and with none scored the tile says "No model has a score yet.".
A pick a rebuild drops from its axis falls back to All, a picked term left with no means keeps its pick and says "No model
has a score yet.", and a leaderboard change alone redraws the tile. The part's `pairs` is still written but no longer read. `analysisLayout` in
`landing/src/lib/public-benchmark/analysis.ts` sizes that row from its width and bar count: the bars frame against the right edge
as wide as its bars need, each slot the widest from 64px down to 38px at which the bars fit (a bar three-quarters of it) beside a ring chart 28% of the row tall
(`RING_SHARE`, held to 320 to 460px, at any bar count); the bars also thin to leave the ring's box 120px more than that height (`RING_NAMES`), never into
scrolling, and the ring and its names sit in the box left of them. Bars past the 38px floor scroll inside their frame. `fadeFrame` puts that frame in the leaderboard's
`tableFade` host, so its right edge fades while bars sit past it. `markEdges` marks the edges on each scroll. `markFrame` marks
them on each layout and also gives the host `--bar`, the frame's scrollbar height, so the fade stops above a classic
scrollbar as the leaderboard's does. See more's tiles use the same frame. Bars with no ring in their row (`alone`) take the stacked form, their slots
growing up to 96px (`SLOT.alone`) to fill the width. The names lean 20 degrees off upright (`NAME_LEAN`), so the bars block keeps
sin(20°) of the longest name on its left, taken from the bars' room and never from the ring, and the names band under the
plot is cos(20°) of it. The bars column is as tall as the ring, its plot never under 240px,
with a shorter ring centred against it. The switch and chips are the tile's only controls. A picked term, never All, lights its tasks in the task list below (2026-11-16). A row is lit when its
`org/name` is in the term's `task_keys`, so the lit rows are the tasks the chip counts (both rows of a doubled family), and it
wears the pressed term chip's pink tint and edge on every page and page size (pink since 2026-11-16; a term chip, marked
`term`, presses in pink, while All, the axis switch and See more press in lime); the order and paging do not change. The keys
come from the same part as the ring, so a held part lights what it counts. A part stored before `task_keys` lights no row.
The light goes when the pick returns to All (a click, a switch of axis, or a rebuild that drops the term) or the part goes,
and a rebuild that moves a task in or out of the picked term moves its light. The heading's (i) card gives
the app's reward text (`ABOUT` in `about.ts`, which a test holds equal to `metric_registry.py` and `board-model.ts`'s
INFO, "run group" read as "model group").
The ring counts each term's tasks in the app's sixteen sector colours (`SECTOR_HUES` and their second steps, a copy that a test holds equal), taken by place
with a border between slices, so no two of up to sixteen slices match; the bar rows take the same sixteen. A slice whose name has every word fitting beside the ring is named there with its share while its side's names, at 12 px a
line, stay within the ring's height less 2 px, as in the app (a shrunk ring stands them at the box's edges); any other prints its share on
itself where it has room, in whichever of the theme's darkest and lightest tokens reads better there; labels that would collide are dropped. Its centre counts
only the labelled tasks. It takes no click; a hover or tap, or a chip reached by keyboard, shows the term's name,
definition, tasks and share (a keyboard focus first scrolls an off-screen ring into view), and the picked term's slice
is outlined; the slice under the pointer keeps its colour and grows, as in the app. Tasks with no label on the axis stay out of the ring
with no line printed about them (`unlabelled` stays in the part). A screen reader reads the ring's figures from a hidden
domain table and the bars' from a hidden scores table. A bar
chart shows each model's mean on the picked term, `means[i]` belonging to `models[i]`: one
upright bar per model, best first from the left, its mean above it and its model, harness and reasoning leaning up beneath, ending under it,
each row in its own colour, slotted by its model, harness and reasoning sorted so a rank or a pick never moves it
(sixteen solid colours, then they start over, with no stripe on either chart; two rows with the same three, as one
model through two providers, take neighbouring slots),
and a row narrower than the bars need scrolls them sideways inside their frame. A model
with no entry has no bar, and a partial one's bar carries no note: its hover card gives "3 of 10 tasks scored", never "ran". A term
that no model has a score on says so in the bars' room instead of bars. One model with a score is a figure there, not a bar
(`oneFigure`, STA-1235, 2026-12-22): the score in large type, the model beside its colour, its harness and reasoning, and its
scored tasks. The figure is hidden from a screen reader, which reads the scores table. The section has no caption and its
tile no note. While a run on a member's family is going, the writer keeps the part's figures from
before it while the leaderboard above moves, and the page says nothing of that hold. A live update
keeps the term on screen, whether the reader picked it or it was the default, while its axis lists it, and
redraws the charts in place, so a term that grows past the shown one does not take its place. The ECharts code loads only
when the section comes within 300px of the screen (`landing/DESIGN.md` § Charts). If that code cannot load or start, the
section stays: the domains and scores show as visible tables in place of the ring and bars, and code that never
loaded is fetched again when the part next changes.

Under the tile, one See more button, closed on load and placed after the tiles it opens (under the last chart while open; closing
scrolls the page by the distance it moved), opens five more tiles of the tile's own upright bars: Per round,
Ranked, Median wall time per trial, Score per $100 and By task. Their code (`landing/src/lib/public-benchmark/analysis-more.ts`) loads
only on that first opening. Every tile is one `barTile(doc, title, measures, pen, { picker, about })`: a title carrying an (i) card, 20rem wide as the app's own and never wider than its tile, for its measure (`aboutInfo`; Per round's reads
`round_total`, the others the picked measure's key, and Score per $100, which the app lacks, has its own sentence), a switch over its rows of the measure registry (shown
only with more than one), and a data source; each draws through the tile's `barOption` and `analysisLayout`, each bar in
the group's tile colour (`slotsBeside`: the slot `rowSlots` gives the same identity among the tile's `analysis.models`,
and a group the tile lacks takes the next slot past them whose fill no group on the chart wears, wrapping only once all
sixteen fills are worn), its value printed above it on a linear axis from 0, the exact value in its hover card and table.
Bars run fewest first, and Score per $100 best first. `fitted` prints the first of three, two and one figures, then
"<1¢" for a cost under a cent, no wider than the bar's slot (`analysisLayout`'s `slot`), measured at the value's 600 12px
font or estimated at `NAME_CHAR` a character, so no value outruns its slot. Groups are matched to tile slots by model,
harness and reasoning, in leaderboard order when two share all three, until the API publishes a stable group key; a
measures row is matched the same way, never by its position. `costText` (`leaderboard.ts`, shared by the page renderer
and See more) prints a cost in cents, four places under a cent, and two significant figures under a hundredth of a cent.
Per round's switch is Cost, Total tokens, Input tokens, Cached tokens, Output tokens and Reasoning tokens, Cost picked
first: the first five read the `leaderboard` part's `cost_per_round`, `tokens_per_round`, `input_tokens_per_round`,
`cached_tokens_per_round` and `output_tokens_per_round`, and Reasoning tokens reads the `measures` part's
`reasoning_tokens` round total. Every tile but By task follows the half rule (2026-12-22, STA-1218,
"Rules that hide" in `okf/architectures/analyze-board.md`). Ranked's five buttons, in the app card's order (Input, Output, Cached and Reasoning tokens, and Cost), and Median wall time per trial each draw the `measures`
part's stored `median` for that key (the median of the group's task means, not of its trials), and wall time as the app prints a duration. The cache-write, uncached-input, thinking-share and cache-hit-rate measures are not offered in Ranked or By task.
Score per $100 is a group's `mean_score` over its `cost_per_round`, times 100. Under a term picked in the Analysis tile every
tile reads that term's tasks instead (STA-334): `mountAnalysis` hands `mountMore` `{ tasks: task_keys, means }` for the pick,
and none for All or for an `analysis` part stored before `task_keys` (every tile then keeps the stored figures above, on every
lane and both axes). The tiles take each group's task means on the term's tasks from the `bytask` part of the measures they
show, asked when the pick or a switch needs them, and repeat the worker's arithmetic: Per round's Cost, Input, Cached, Output and
Reasoning tokens sum the means, as `usage_totals` sums them over all tasks; Total tokens sums input plus output on each task
the group has both; Ranked and Wall time take their median (`percentile_cont(0.5)`, the two middle ones averaged for an even
count), as the stored `median` does; Score per $100 divides the tile's mean on the term, which the Analysis bars draw, by
the summed cost, times 100. Under a thin term these four tiles draw nothing, ask for no part and give the tile's reason (`few`,
STA-1235), and By task still draws the term's tasks one at a time. A group counts only the term's tasks it has a mean on, as `covered_tasks` does, and one with
none has no bar. The task means are the parts' (rounded to four decimals), so a term's figure can differ from a stored one
by that rounding. A tile whose parts have not arrived keeps the bars it drew, and shows the term's figures once they do; a
switch to another measure whose part is pending empties the tile, so no bar sits under the wrong button. A listing with no
`bytask` parts (one written before they existed) hides Per round, Ranked, Median wall time per trial and Score per $100 under a
picked term, since there is nothing to read the term from, and All shows them again; a tile hides once each of its own measures has arrived with no figure; when the
shown measure's part arrives empty, the tile asks for its other measures' parts, so an empty part never hides a tile that has a measure with figures. By task lists only the term's tasks. No caption on the page says so; the in-app guide does. By task has Ranked's five buttons and
reads one measure's `bytask:<key>` part or its `bytask:<key>:<n>` chunks, joined into one part, through the `publicBenchmark.bytask` query (`client.ts` keeps one view per measure asked and never asks twice for the same
measure; the `page` query skips `bytask:%`). It asks when the tile first draws or its switch moves, and every tile asks for
the measures it reads under a picked term (below). Where it reads from follows the `page` result, so the page, Zero and the API
need no release order: a page holding any `bytask:` row (an old Zero's `page` query returns them) hands the measure's part or chunks, joined,
or none once complete; a complete page with no `bytask:` row but a `measures` part asks the `bytask` query; a partial
page, or one with no `measures` part (an old API), decides nothing, and each page result asks again for the measure wanted. Its `taskPicker` lists the tasks with a mean on some group (n above 0),
widest spread between groups first, opening on the typical one as the app's does (`typicalTask`, STA-1235, 2026-12-22: of the listed
term's tasks the most groups have a mean on, the one whose means lie closest to each group's own median over those tasks, relative to size) or, when a search hides the task shown, on its first match, named by `taskLabel` (org shown only for a name two orgs share), filtered by the
search box, keeping the pick while it is listed; each bar is the group's mean on that task, joined to its `measures` row
by the part's `groups` key, never by position, and a group with n 0 has no bar. A 0 draws a zero-height bar printing "0";
a null or a missing figure (a leaderboard part stored before #1925, a group with no reasoning round, a measure no task
recorded) leaves the group out, and a group with no cost or a $0 cost has no Score per $100. One group with a figure
shows it in large type in place of its bar, as the tile does. A measure no group has says
so in one line, and a tile none of whose measures has a figure hides, on every lane: a listing with no `measures` part
yet shows Per round and Score per $100 only, with Reasoning tokens saying no model has it. By task stays hidden until
its measure's part arrives, and on every lane a listing with no `bytask` part for the measure (one built before the
part existed) keeps it hidden; once a part has arrived it stays, so a measure no group has says so with its switch still there, and
after a switch it shows no bars and no notice until the new part arrives. A search matching no task picks none and draws
no bars. A tile whose bars include a negative value (Score per $100 under a negative mean) leaves the axis's low end to
the chart, as the tile does; every other tile's axis starts at 0. No tile carries a caption or
note beyond its title and switch. These rules hold for every lane's rows alike. See more hides with the Analysis section,
so a listing with no drawable `analysis` part shows no See more tile, on every lane, though its leaderboard has the
figures. While open, a live update of either part redraws every tile in place; while closed or under a hidden section
(`draw` returns on `host.closest("[hidden]")`), they draw nothing and show the latest rows when shown again. A failed
load of their code closes See more and the next opening loads it again; an opening made while that load was pending
loads again when it fails, if See more is still open. A hidden table gives each chart's figures to a screen reader, and
when `paint` throws, that tile hides its chart box and shows its table in its place until a draw works.

The worker refreshes a listing in its own pass (`refresh_listed`, kind `listing`), which each benchmark pass asks for
before it rebuilds a board, so a board that keeps breaking cannot hold the page back. A refresh failure raises for the pass's retry and keeps `refreshed_at`, so an admin sees the stale time and presses "Refresh public page"; a `ge-ingest` command that fails its refresh logs that step. A pass locks its listing row (`FOR NO KEY UPDATE`) before it reads, so the worker's pass and a command's run in turn and the later one builds on what the first committed; the weaker lock leaves the row's key check free, so the status trigger can insert a listing's first `status` part while a pass holds it. A pass rewrites only the parts whose content changed. A leaderboard rebuild is gated on a digest
of the stored page and orders, and a `runs` part on a fingerprint of its members' places and runs and of which benchmarks running those tasks are
published. The fingerprint includes narrow job columns and each trial's cost authority, so a pass notices a changed run date or cost authority. Trial payload and cost-authority backfills queue scores; the drain advances an affected job's maximum outcome timestamp when needed and asks for a pass, while the fingerprint does not read payloads. A clock-behind witness checks that a source-only evidence change still reaches the public run when a backward database-clock step leaves two outcome timestamps tied ahead of the clock. An authority-only correction, including an explicit zero, asks that pass without a separate refresh. The `analysis` part is gated on the leaderboard's digest, the model page's evidence-part digests,
and the labels of each member version and the
registry's wording of its terms, and held while a run is going; the `measures` part, with its `bytask:*` parts, is gated on the
leaderboard's digest plus the stored board's `computed_at` and held the same way; the `shape` key holds the models' shape the last pass built under. All of these hashes live in `public_benchmarks.source_digests`,
which Zero does not replicate. The `public_benchmark_status` triggers copy the setup's `scores_updating` and `scores_stale` flags into the
`status` part in the transaction that changes either, and when the setup's stored page row is inserted or deleted (no row
reads as neither), so "Updating", or the app's "Scores may be stale: their last update failed." after a failed score
update, reaches the page with nobody viewing the app. Once the part exists the trigger is
its only writer: a pass only creates it, so a pass's older read never lands over a flip committed while it ran, and the
trigger's upsert waits for a first pass creating the part at the same moment.

## Forking

`POST /forks` takes up to `FORK_BATCH_LIMIT` (50) task ids and, optionally, a target: an
existing live private benchmark the caller owns (`benchmark_id`) or the fields to create
one (`new_benchmark`). Both `POST /forks` and `POST /tasks/{task_id}/fork` use `forkable_to`.
A signed-in writer can copy a runnable task or a `public_fork`. View alone does
not authorize copying a private member. One request is one transaction. For each parent,
`fork_for_user` runs the one-step `fork_task` under the caller's own org
(`org = user_id`), which its first fork claims for the caller, since a fork outside
its parent's org follows the org rules (`task-orgs.md`), naming it `<parent>-fork`, then `-fork-2` and so on while a
task or an open new-task draft holds the name, with no ceiling; one query reads
every name under the stem. The stem is the parent's name with each run of characters outside
`[A-Za-z0-9._-]` turned into one dash, since ingest accepts any name after the
slash. A batch reserves distinct destination names (`fork_names`), then locks the sorted union of source and destination identities before source task rows. It locks the sorted union of granting source benchmarks and the requested target before rechecking fork access. Revocation, downgrade, archive and member removal therefore finish before that check or wait for the fork transaction; direct task-share revocation remains serialized by the source task lock. Draft-fork creation and resume use the same identities-first order, a source task share lock and granting benchmark locks before the final source check. A destination name occupied while the request waits produces the existing fork refusal. A caller that locked the parents' identities and their `fork_names` before a benchmark passes them as `within` (the builder locks one chunk of at most `FORK_BATCH_LIMIT` picks), and a parent or fork name outside them fails the whole call with `ForkSetChanged` (a `ValueError`) before any lock; only a builder build does (`benchmark-builder.md`), and the page fork passes none. Parents are forked in their new-name order (stem, then id);
the response and the benchmark keep the request's order. The fork is `private`, keeps the
parent's `provenance` (a fork of a benchmark task is still benchmark-derived),
records `forked_from_digest` (a fork stores one new object, its renamed `task.toml`,
plus a manifest derived from the parent's entries; `forks.rewrite_task_name` edits the
in-memory `task.toml` of the parent's manifest tree, so no bundle is copied:
`test_a_fork_stores_one_file_and_a_manifest`, deleted in STA-107), and inherits `accepted` from an
accepted parent only when the fork has no
Skill2Env origin, so ordinary accepted forks retain their approved-source access.
Generated-lineage forks remain private drafts with fresh unapproved origins, even
after parent security approval. Any other parent state starts the fork as `draft`:
a mid-review state has no submission or gate row behind it on the fork. A parent whose Compose the runtime
refuses (published before admission checked it, 2026-10-02) is refused with
`ForkRefused` naming the file and reason before any object is stored
(`test_forking_a_task_published_before_admission_is_a_refusal`, deleted in STA-107).
`inherit_image_bindings` copies the parent's `TaskEnvironmentImage` rows, so the
fork resolves the same registry images without a rebuild. `inherit_task_taxonomy`
copies the parent's taxonomy labels the same way, with no classifier call, so a
benchmark's rows show the fork's domain and capability; a parent with no labels,
such as a contributed draft, leaves the fork with what its bundle declares
(`okf/datasets/dataset-taxonomy-publication.md`). A missing or invisible
parent refuses the whole request with 404 and nothing is written; an archived or
foreign benchmark is refused before any fork. A parent whose stored bundle cannot
be forked (a legacy tarball or a corrupt object) refuses the request with 409
naming that task, and the savepoint undoes the request's other forks.

When a fork-creation policy is bound, `fork_for_user` asks it once for the batch after
source authorization and before any copy: `SpendRefused` refuses the whole request with
402 and no fork, while the policy's checked organization is carried into each fork and a
new target benchmark. A builder build asks once for a new target benchmark only after
`_missing` and `catalog_tasks` show a catalog-eligible missing pick, and passes that
decision into its first fork batch; an all-stale list returns `nothing_left` without asking
or creating the benchmark, and a stale-only chunk before later picks stays `building`
without asking. A per-parent `ForkRefused` retry asks again for the retry. An unbound policy
asks nothing and keeps the caller's org. A named fork draft
derives its bundle before locking and checks identity collisions and an org refusal before
asking, so those stay 409, and an exact resume returns 200 without asking; it stores the
checked organization, its owner's first private save asks the policy again as author, and
the reviewer's seal carries a stored value without re-asking; a legacy fork draft with no
stored organization re-admits at seal before the task insert. When that seal is refused with
`SpendRefused`, the REST review decision route answers an amount-free 402 naming the
contributor's refused fork rather than the reviewer. See
`adr-0031-cli-task-fork-roundtrip.md`.

After checking source access, the service reloads an existing target under its row lock.
A publish that won the lock makes this request fail with 409 before any copies or
members are written. This protects the fork at creation on every lane. Private benchmark
shares still apply to new members, subject to generated-task approval. See
[ADR-0065](../adrs/adr-0065-private-forks.md).

The web sends 25 ids per request, in order. Within a run, the first request may
carry `new_benchmark` and later ones use the returned id. A failure shows how many
were forked and names the task if the error identifies it. After a 4xx refusal,
"Retry remaining" resumes from the failed request if there is no benchmark or
the destination is still in the private list. When earlier requests filled a
benchmark, "Choose another destination" opens the form for the remaining tasks.
Earlier copies stay in place even if the benchmark has since been published.
With no answer or a 5xx the chunk may
have committed, so the dialog sends the user to Hub instead of re-sending
it. A refusal before anything was forked (a taken name, invalid fields) returns
to the form with the choice and fields kept and the server's reason shown. A 402 from
the fork-creation policy takes these same paths. On the first request its reason is
shown as sent. On a later request, earlier copies and the benchmark stay and
"Retry remaining" resumes from the refused request. Fork to edit shows it beside
the button as `Fork failed: <reason>` and opens no draft.
The form requires a primary only on the axes the API stores (domain, capability,
environment), matching the server, so a new registry axis cannot block it.
When the owner's benchmark list fails to load, the dialog says so with a Retry
instead of reading as "none yet". The finished dialog links to the benchmark it
filled, else to the one fork, or to Hub for several. Tags are compared with
the tags last shown, and a comma inside a tag is shown as `\,` (a backslash as
`\\`; any other backslash is kept as typed), so a stored comma-bearing tag survives
an edit; Cancel waits for a create.
Tags past the API's 20 are kept and shown with a message that holds the save,
rather than dropped, and so is a tag past 128 characters. The name stops at the
API's 200 characters and the description at its 4,000. Every length is counted in
code points, as the API's `max_length` counts them, not UTF-16 units. The UI reads the bundled taxonomy registry (`web/src/data/taxonomy-registry.json` via `BUNDLED_TAXONOMY_REGISTRY` in `web/src/data/taxonomy-registry.ts`, exported by `services/api/scripts/export_taxonomy.py --check` from `ge-core`'s `BENCHMARK_TAXONOMY_REGISTRY`) with no REST call on load, so deploy bundles keep terms current (`GET /custom-benchmarks/taxonomy` remains for API/agent callers). The client keeps each
term's `definition` (2026-11-06), which the Analyze board's Sector card shows beside sector names.

## Returning a fork's runs

When an admin's `PUT /custom-benchmarks/{id}/tasks` drops a fork from a published benchmark, that save returns the fork's runs too (`return_removed_forks` in `services/fork_run_returns.py`, called by `order_benchmark_tasks` in `routers/custom_benchmarks.py`, 2026-11-27). The route reads the response, commits the member edit, then calls `return_runs` once per dropped fork in task-id order. Each return commits on its own, so a refusal or error rolls back only that fork and is logged, and a state read that then fails is logged as unknown (`_returned_after_failure`). A refused fork whose row survives, because an earlier return counted it and its images now differ, logs that it stays returned, not that it kept its runs; `return_runs` refuses before it touches that row, so the row is left as it was. The gate query (`public_benchmark()`: visibility public, not archived, not deleting) and the fork list sit in one guard that rolls back and logs, including when that rollback fails. So a failed check leaves every fork's runs where they are, and the edit still answers 200. The log names every dropped task id, sorted, and says the forks among them are unknown, so each can be checked and returned through `POST /forks/{id}/return-runs`. Only an admin can save a member edit on a published benchmark (`require_unpublished`, `custom_benchmarks.py:265`, called by `set_member_order` at :669). `return_removed_forks` also returns at once unless the principal is an admin, because a publish can commit between a contributor's save and the gate, so only an admin's save returns runs. A private, archived or deleting benchmark returns nothing. A request cut off after the member save commits returns only the forks it reached and logs none of the rest; `POST /forks/{id}/return-runs` returns each. Not returned, each with its reason: a chat build's member save (`benchmark_builder_tools.py:867`, `set_member_order` in `_finish`, which has no return step and commits with the request, `deps.py:94`; a build call on a benchmark that is published, archived or being deleted is refused before it writes anything, in `BuilderTools._editable`, so this save drops members only from a private one); repository replace (`replace_owned_tasks` through `_append_owned`, `custom_benchmarks.py:1073`, which calls `require_unpublished`, so an import drops members only from an unpublished benchmark; the note at :1123 says its one caller imports as a contributor); fork update and private-version moves (`repoint_members`, which move a member to a new version and do not drop it); and task deletion (`task_deletion.py`, an explicit delete whose `undo_return` already runs). None of these is the admin's `PUT /tasks`, the path this rule was scoped to.

Removing a fork from a benchmark keeps its runs, but they then count nowhere: a Library benchmark admits only runs of its own task family, and a fork is a private task of another name. An admin can send them back with `POST /forks/{id}/return-runs` (`services/fork_run_returns.py`, 2026-11-08) and undo that with `DELETE` on the same path (`deps.FreshAdmin`, requiring OIDC `auth_time` within `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS`, 900 s default, else 403 `reauthentication_required`); each writes or removes one `task_run_returns` row, and a repeat changes nothing. The return is refused (422) unless the task is an unedited fork whose parent has `benchmark` visibility and which is bound to the same image rows as the parent, because any other fork ran different files, or has no Library task to return to, or uses images that a later publication moves for one task and not the other. An Update keeps a fork's own `task_environment_images` row for a reference the newer Library version leaves unbound, and the Library task then follows the newest published digest, so `bound_images` compares the rows each task version is bound to, not the digests they resolve today (`test_an_updated_fork_is_returned_only_when_it_binds_images_as_its_parent`). A version's bindings are written only as it is created (`forks.py:312`, `private_versions.py:55,216`, `fork_updates.py:657,670`, `ingest.py:864`), except by the corpus re-import of an already indexed task (`ingest._ingest_one_task`, `ingest.py:825-827`), which can add a link to either task. That re-import and a return can interleave, so each commits its own write and then calls `revalidate_returns`: `return_runs` for its fork, and `ingest_dataset`, when it commits its own batches (`commit_every`, which the CLI sets), once for every task the run repaired: after its last commit, or, when an error such as a digest mismatch stops the run, after rolling back the batch it was building (also when no batch had committed, so the CLI's exit commits nothing of it) and revalidating the tasks its committed batches repaired, so an abort neither saves a half-built batch nor leaves a stale return; a fork and parent that gain the same link in different batches of one import end equal, so the return stays. That is one `DELETE` of the returns naming those tasks whose fork and parent are bound to different image rows, and it queues their family for a rebuild. Revalidation takes no score-family lock. Whichever of the two commits second reads the other's committed write and removes the stale return. The route refuses the return (422) if its final read finds the row gone. An import that owns no commit (no `commit_every`, and every dry run, which links nothing) commits and revalidates nothing: `DatasetIngestReport.repaired_task_ids` names only the already-indexed tasks whose images the import checked with images enabled, even when it linked nothing (`ingest.py:825-827`); a task the import newly indexes is not named, and its caller runs `revalidate_returns` on the named tasks after its own commit. Its callers are the CLI (`cli._run_dataset`), which sets `commit_every` for a write run except `--commit-every 0`, a single transaction that the CLI commits itself before running `revalidate_returns` on `repaired_task_ids` and rolls back whole when a digest mismatch stops it, and STA-107 deleted `test_fork_run_return_race.py`, which ran both orders, an aborted run, the dry run, the rolled-back import, the hand-back and the single-transaction CLI run on real sessions. A process that is killed or cancelled between a commit and its revalidate leaves the return until the next image repair of that task runs it: the dataset re-import that calls `revalidate_returns` (`cli.py:1926-1929`). The check reads no lane, because a return also counts the fork's later runs on any lane the deployment allows: a fork with pins of its own is refused on `docker`, `gke` and `gcpbatch` alike, even when every run it has ran on `gcpbatch`, which maps images globally (`sandbox.resolve_run_group_sandboxes`) and never read the pins. Runs from before an image is republished still count, since no board groups by the image a run used (`dataset_leaderboard.py` keys on task and evaluation-config digests); the benchmark builder asks whether a member is the task a pick names, not what image ran. Unedited is the rule the benchmark builder applies to its members (`fork_lineage.unedited_forks`, described in `okf/architectures/benchmark-builder.md`): a fork at version 1 saved from no draft, or a later version of a line that is a first fork and then only Updates (each version has its own lineage, none came from a draft), so a version 2 written by an Update with no kept edit returns against the newer Library version its lineage names (`test_a_fork_updated_to_its_origins_files_is_returned_to_that_version`). A line with a deleted version is judged by its files against the origin version its lineage names, which the route reads from storage, and a fork whose origin the admin cannot open, or whose files are missing or damaged, is refused (`test_a_member_whose_files_cannot_be_read_counts_as_edited`). An unknown id is a 404.

A returned fork also counts as its parent, at the parent's version (`run_family` in `services/run_visibility.py`), in every read that asks which runs belong to a benchmark, on every lane: rounds, Library leaderboards and model groups (`community_scope`), the catalog's run counts, the benchmark's Runs list and a run's benchmark column. The parent's graded-run count adds them, the run lists behind it (`POST /runs/by-tasks` and `GET /runs?task_id=&all_versions=true`) show them, and the fork's count keeps them. Its runs read as a public task's do (`returned_fork` in `services/visibility.py`), so any signed-in account sees them and a visitor sees a graded one, except an owner-only run. That holds only while the parent keeps `benchmark` visibility: an author who makes the parent private takes the fork's page and runs out of public view and out of the parent's benchmarks, though the return row stays. Each return, undo and deletion of a returned fork queues the parent's family in `score_refresh_queue`, which marks the boards holding it. A new return takes the parent and fork score-family locks together before queuing the parent, so a replacement grade and the return's first [campaign carry](../architectures/campaigns.md) use the same lock. A repeated return queues nothing. A later score change on a returned fork marks the parent's boards too (`mark_family_boards`). `run_family` is a union of `tasks` and `task_run_returns`, and each return row copies the parent's org, name and version and the fork's digest so the join can use an index on both tables. The fork keeps its private visibility, but while it is returned any signed-in account can open its task page, and it stays listed in `/tasks` as a published member is, so a returned run's "Open task" link works (`returned_fork` in `_task_access`, `services/task_access.py`). That grant is for reading only: `runnable_to` does not include it. No trial row is rewritten.

## Membership

A repository benchmark (`repo_benchmarks`) is moved by its eval set's imports (each `se.toml` of a repository is a set): `replace_owned_tasks` appends the import's versions through the owned-version append, then keeps exactly those, in folder-path order, with the same in-place rewrite the reorder uses, all under the benchmark lock. Anything else in it, a fork included, is dropped; an archived one keeps what it held, and archiving frees its set for a new benchmark. The append runs first and the rewrite then keeps exactly the import's versions; member count does not refuse the move. The `has_prompts` field on a benchmark read is true when a repository keeps the benchmark and the caller is its owner or an admin, the same callers `load_owned` lets into Prompts. It holds whoever owns the repository source, so clients read this field instead of inferring it from `/repo-sources`, which lists only the caller's own sources.

Fork and owned-version appends and full-list edits set no member-count cap. Duplicate owned-version references already present are not added again.

The Tasks-counts request requires at least one `task_id` (`CustomBenchmarkTaskCountsRequest`), so empty ids are an internal service case: `member_counts` returns benchmark-wide unrunnable ids with empty page facts when `include_unrunnable` is true, and avoids reading members when it is false.

`custom_benchmark_tasks` pins each member to an exact `(task_id, task_digest)`
pair by foreign key, in `ordinal` order. Fork admission requires the benchmark owner and `forked_from_digest`. A separate
owned-version append accepts exact task IDs and digests without requiring a fork.
It checks the benchmark owner's task ownership even when an administrator acts,
and locks sorted tasks before the benchmark to agree with private saves.
It refreshes the benchmark under its final lock before checking archived state.
`PUT /custom-benchmarks/{id}/tasks` takes the full list in
its new order with `expected_task_ids`, the members the client read (`require_members`,
which `fork_for_user` also applies under the benchmark lock when a builder chat forks); a member
left out is removed, an id that is not a member is refused, so reordering never
adds, and a member set that changed since the read is refused with 409 so a stale
tab cannot drop a fork added elsewhere. The
reorder deletes dropped members and renumbers the ones whose place moved with one `UPDATE` over
`unnest(ids) WITH ORDINALITY`, the ids bound as one array (one bind each would
pass Postgres's 32,767 limit), never re-inserting a row, so it takes no lock on a member task; the `(benchmark_id,
ordinal)` key is `DEFERRABLE INITIALLY IMMEDIATE` so one statement can permute
it. Taxonomy keys are validated against
`BENCHMARK_TAXONOMY_REGISTRY` (domain and capability need a primary, the registry's caps
apply) and stored with its version. That registry is the task registry `TAXONOMY_REGISTRY` with
two changes (#1793, 2026-11-13). It adds the benchmark-only domain `multiple` ("Multiple"), for a
benchmark spanning more domains than its 3 domain slots. Its capability cap equals the number of
capability terms, so an owner can name every capability. The task classifier, catalog facets and
Analyze sectors read the task registry only, and the seeded `task_taxonomy_registry_terms` table
holds its terms only, so no classified task carries Multiple, and a task still takes at most 5 capabilities.
`GET /custom-benchmarks/taxonomy` and the builder's `taxonomy` tool serve the benchmark registry. `visibility: public` is refused with 422 on create
and update; an admin publishes with `POST /custom-benchmarks/{id}/publish` (Publishing). Names are unique per owner among live benchmarks;
archiving frees the name and refuses further edits, forks and launches (409).
`GET /custom-benchmarks` is a `Page` (`limit`, `offset`) of the caller's live
benchmarks, most recently changed first. Every response under
`/custom-benchmarks` and `/forks` is `private, no-store`.

## Private saves

Editing a fork opens a successor draft (`POST /tasks/{id}/drafts`).
`POST /drafts/{id}/versions` saves it as the task's next version with no gate,
no submission and no review, because nothing private is published. A new-task draft
and a fork draft (no base task) save the same way as version 1, private and the
author's (#908); a fork draft keeps its parent's lineage, and since that lineage is
immutable on the draft, its next edit starts from the saved task. It is refused for a
stale revision, an unedited draft ("nothing changed"), and a base the caller does not
own or hold an explicit benchmark Edit grant for, or that is not private. Other shared or collaborative tasks are edited through a fork.
The review API refuses the same work: a `review_only` submission of a private, shared
or collaborative task, or of a draft with no public base, answers 409.
A refused new-task save names its cause: a taken name, the org's refusal, or a
`task.toml` that no longer describes the draft's task.
It is also refused (422) when a
file whose bytes differ from the base version's at that path holds what looks like a
credential, by the upload credential check with no `allow` globs. Files inherited unchanged
from the base, or for a fork draft from its parent, are not checked again, which rests on
that version having passed the check; a new task inherits nothing, so all of its files are
checked. A base indexed
before the check existed, or by a path that runs none, carries its files as they were. The
new version lands
as `draft`: docker and gcpbatch run it with no review, while source-image builds,
which run accepted tasks only, stay closed to edited bytes
until they are reviewed. One lock order governs every writer here: the
task-identity lock, then the task, then the draft, then benchmark rows in id
order. Ingest, authoring's edits, the save and approval all take it (approval
takes the identity lock before its base task, and a fork draft's parent before
the identity, as resuming that fork draft does), and the save's repoint locks the
owner's benchmarks sorted by id whatever the query plan, after projecting the transaction's
queued scores so no score-family lock is asked once a board is marked (stage order in
analyze-board.md). Every member write that marks (a create, an append of owned tasks or
forks, a reorder, a replace) projects them the same way first (`_mark_member_boards`,
2026-11-24), and follows their campaigns and comparisons after its marks. Since
2026-12-05 (STA-413) each of them, a repoint, an archive, a publish and both of a
delete's transactions first lock the member rows and task keys their triggers rewrite
(`lock_benchmark_writes`, or `lock_task_writes` for a repoint), in the order
analyze-board.md gives; a delete's last transaction locks the benchmark's run groups
before those member rows, as a task removal does. The save locks the task
`FOR NO KEY UPDATE`, since it changes only `superseded_by_task_id`, so the
key-share check a launch's job row or a membership row makes never waits on it. A revision under review is sealed from a private save, since its
approval mints it. The reverse holds too: a revision already saved as a version is
refused for review (409), since its approval could not mint it again. A version saved
from a draft names its revision in `source_draft_revision_id`, and
`fk_tasks_source_draft_revision_digest` (2026-11-17) ties it to that revision's Harbor content
(`harbor_digest`), not its stored manifest: a fork Update may re-point the version's stored
bundle (`archive_digest`) to the origin's entries where only modes or files outside Harbor's
digest differ (below). Before that, the link also covered the manifest, and Update refused such
a version; the migration's downgrade refuses while any re-pointed one exists. Its upgrade drops
the old link only when present and adds the new one only when missing, so a rerun after a failed
validation resumes. The mint resolves the bundle's declared domain and category
through the taxonomy registry, as ingest does, so the version stores labels. The mint then copies the controlled taxonomy of its base over them, or of the parent on a fork draft's first save, so a saved or approved edit keeps its row's labels even though its bytes changed. It inherits the base's image bindings for the references
it still uses; a fork draft's save inherits its parent's the same way, as a one-step fork does. The draft's base moves to the new version, so the
same draft saves again as the one after. A fork draft's lineage cannot change, so its next
save answers 409 and the next version is edited from the saved task's own draft. Each benchmark holding the old version that `moves_on_save` selects
moves to the new one and gets a fresh `updated_at`: the old version's owner's live benchmarks the
saver may edit, and published ones only when an admin saves a version that is not an unapproved
generated task (`~unapproved_origin(new_task_id)` checked in SQL). Archived ones, ones being
deleted, ones the saver may not edit, and published ones (for a non-admin, or when the new
version is an unapproved generated task) keep the version they held.
A push of the owner's next version (`se push`: an upload session's
`POST /uploads/{id}/finalize`, or `POST /bundles` for a packed bundle) is followed
the same way (`private_versions.follow_pushed_version`, which the save shares): after
indexing, in the same transaction and so under ingest's identity lock, once the old version
is superseded, whatever that version's visibility. The pushed version copies the old version's taxonomy labels whoever pushed it, even when no benchmark moves. Those two push routes and a repository import's folder read call it (the import since 2026-11-10, as the
owner in the contributor role, so a published benchmark keeps the old version until an admin saves);
dataset publication indexes without following, and a whole import still replaces its own
benchmark's members when it finishes. `repoint_members` also moves the old version's open tiles in each
starting, filling or open campaign on a moved benchmark, after taking those campaigns `FOR UPDATE` (`follow_new_versions`); claimed, running and finished tiles keep theirs. The comparison step (`follow_comparisons`) runs after that lock, since it is the one step that locks an issue. A version superseded by another org member's push moves nothing: only the
pusher's benchmarks are repointed, and they hold only the pusher's own tasks. Like a save,
the push first binds the new version to the superseded one's images it still names
(`inherit_image_bindings`), so a repointed benchmark runs the digests it ran before.

## Runs

In My Benchmarks a version whose `task.toml` names a team launches from the same form as any
other task (`BenchmarkRunLauncher`, [ADR-0098](../adrs/adr-0098-launch-from-a-packages-start-sh.md#one-launcher-2026-12-28-sta-1766)). The
form reads the selected teams through `POST /tasks/team-plans`, up to 500 versions per
request; it resumes after the last complete task on a short roster page. A read saves no
run group and starts no trial. Select every task includes team versions across pages, and
ordinary and team versions can be selected together. One lineup and one judge apply to the
whole selection, and one task can be given a lineup of its own.
A launch makes one run group for the ordinary versions and one for each set of teams that share
a roster, picks and grading. Each keeps its own key, a retry sends only those that did not
start, and all of them share the concurrency cap.
A lane runs teams the site starts when the release carries the team package
([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)), and a version that starts its own agents when its row says
`supports_start_sh`.

Runs using private Task QA skill revisions retain owner-only groups and execution
evidence. The ordinary admin override does not expose those revisions through
benchmark run details, trial artifacts or derived reports.

A run group names exactly one task source: `dataset_id` or `custom_benchmark_id`
(`ck_run_groups_one_task_source`, added `NOT VALID` then validated after a
commit so the scan of existing rows blocks no writes, and a validator on the
request). The migration's downgrade refuses while any custom benchmark, or any
run group over one, exists, so a rollback never drops user data. Over a custom
benchmark, "all" means every member in order and a subset must be members. The
group's manifest digest is `custom_benchmark_digest` over the whole
`[ordinal, task_id, digest]` membership, so the comparison fingerprint moves when
a member's version does. The request digest pops an unset source key, so a
dataset request hashes exactly as it did before this source existed. Owners, operators
and named editors can launch, using their own spending authority, and not over an archived benchmark. Selecting the members
share-locks the benchmark row until the submission commits; every membership
writer locks it `FOR UPDATE`, so comparison siblings see one membership.
A run over a custom benchmark can carry analyses (`POST /analyses?group_id=`, 2026-10-10):
only its submitter or an operator publishes them; named benchmark recipients can also
list and read reports whose execution inputs are shared with them. A run group's report reaches a recipient only while they can open the source evidence, including purged inputs (the group arm of `shared_analysis_grants`). One hidden trial removes the report from their list, detail, file, comparison-source and Zero reads, on Docker, GKE and GCP Batch groups alike; a purge alone hides no report. Owner-only reports remain restricted. Reports with private prior-analysis inputs and creator-private comparison reports remain restricted to their launcher and operators across all execution lanes. Since 2026-10-12 the
benchmark card launches no analysis: GE analyze runs from an opened run group on the benchmark's Runs
view or selected groups in the shared Analyze tab, so an analysis reads a run someone
picked (`okf/architectures/run-submission.md`). The Runs view omits its GE Analyze button for a fully cancelled group with no completed trial or retried slot (`hasAnalyzableSlots`), while retaining earlier reports and queued-analysis cancellation. Partial groups remain inspectable there. On a public dataset the Analyze picker admits only fully graded groups with no queued, running, failed or cancelled current tasks, on every lane, shows recorded task names and versions and collapses matching completed rounds. On a custom benchmark (2026-10-17) the picker is the selected leaderboard group's own rows, with the same group selector and editor as the Leaderboard tab: one row per model provider, model and reasoning setting, pooling every graded attempt the group admits (no complete round required, so rows still short of a round are listed). Evidence the group excludes (task family, task-version range, harness version) is not shown in Analyze, on every lane. In Metrics a row expands to the runs it pools, and a run there can be compared alone. In GE Analyze (2026-10-18) each row carries its own analysis status, a picker of its ready reports (newest by default), View analysis, which shows the picked report below the table, scrolls it into view and marks its row, and GE analyze, with no row selection or baseline: a row that is a whole run (one run, feeding no other row) analyzes that run, so reports made on it before rows existed still show, and any other row, pooled from several runs or sharing a multi-target run, analyzes only its own graded trials (a `jobs` target narrowed by `trial_ids`), since a multi-model run keeps every model's trials in each task's job; the analyst gets those trials' logs and grader output, and the row lists only reports of exactly that trial set. Viewing a row's report leaves the Task QA handoff on the Metrics selection. The Metrics row table's hint points to the GE Analyze tab for a row's reports. Only the submitter of every run in a row, or an admin, may launch it. The bulk Run GE Analyze and Compare GE Analyze reports buttons are not offered on a custom benchmark; a public dataset keeps them. The row table shows four rows and scrolls the rest under a pinned header; in Metrics its Select header counts ticked rows and runs (including those on pages not loaded yet) against the eight-item cap, and a box the cap disables says, on hover and to screen readers, how many to clear. Launches from Prompts open Runs to show progress without replacing completed comparisons. Analyze keeps its selection (and, on a public dataset, the baseline Compare needs) in per-user, per-benchmark browser storage and
the URL, displays frozen per-configuration metrics, and can queue individual master
reports followed by a comparison of their saved outputs. Reports without structured
metrics remain readable; their dashboards can use current authorized group, job and trial records without another analysis. Automatic primary trace enrichment adds turn-level token charts with explicit coverage.

SE Analyze checks launch ownership against the complete Zero run group source list
when it covers the row's evidence. Otherwise GET /custom-benchmarks/{id}/analyze/owned-run-groups
checks benchmark read access and returns only this caller's submitted group IDs.
A contributor must own every pooled run on a Standard or Model row. Operators can
launch without this read, and Metrics makes no ownership request.
The [shared analysis reads](../strategy/ge-analyze-implementation.md#shared-analysis-reads)
keep report controls, in-page results and standalone reports on the same per-user cache.

A launch may name `task_drafts`, a map from member task id to the caller's draft of
that task and its expected current revision (`with_task_drafts` in
`services/run_groups.py`). The child job in that slot runs the revision's bundle
under the member's `task_id`, writes a `draft_revision_runs` row, and the group
records the slot in `run_group_task_revisions`. That row keeps the job and its trials
the submitter's even when the member is public: `ran_a_draft` in `services/visibility.py`
takes them out of `public_task_trial_clause` and `job_visible_to`. A draft runs in a slot only when
nothing that decides its images changed, judged by file names so no parser can read
a build file differently from Docker (`_admission_changes`): never `task.toml`,
`environment/`, any Dockerfile or Compose file, or a folder holding one; and when
either bundle has a Compose file or a top-level build file, nothing but
`instruction.md` and `steps/*/instruction.md`. Paths compare after NFC and case
folding, as the Mac docker lane's filesystem places them, so `Environment/` or
`TASK.TOML` counts too. A grader edit under a `tests/` with no build file runs. Any
other draft, a stale revision, a draft of another task, or a draft in a task the
caller does not own (its trials would be stamped with that task) is refused with 409
before a job exists. The draft's Harbor digest replaces the
member's in the task-set digest and the comparison fingerprint, and the comparison
route's sameness check includes the map, so a committed arm and an edited arm are
distinct siblings. A group retry copies the source's `draft_revision_runs` row, and
the worker's ingest stamps such a job's trials with the slot's task id
(`slot_task_id`), because the draft's digest names no task row.

Deleting a draft keeps the entire group out of shared rankings and Analyze
on every lane, including results for committed tasks in that group.
[Draft deletion](../architectures/run-submission.md#deleting-a-draft-with-everything-it-alone-holds-2026-10-12)
records who can still read the group and its runs.

A counted regrade grades on the task's newest version (`latest_regrade_choice`), so benchmark
scoring (`private_group_scope` in `custom_benchmark_run_scores.py`, read by the leaderboard,
model groups, Run scores and Analyze) keys each trial to the slot its lineage root launched in,
and fills it with a trial of the slot's committed version, its recorded draft, or a newer indexed
version of the slot's task (`pinned_version_of`): the last grade of a lineage is the one that
counts, and a model group's version range decides which versions it admits. A newer version counts
only for a reader who may read it (`visible_to`), as every retry-lineage read of a changed task
requires; a View-grant reader without that access sees the slot uncounted. Both rules read stored
trials, so they apply alike to every execution lane (Docker, GCP Batch, AWS Batch, Hugging Face
Jobs). Before 2026-11-03 the slot was matched on the trial's own task, so such a regrade counted
nowhere and two RandomBench groups each read one task short (Gemini 3.8 Flash at 253/254).

`POST /run-groups/{id}/rerun` (submitter or admin) replays a group: every group
stores its launch (`run_groups.launch_request`: the selection mode and the request's
`run` part), and the rerun submits it again as a new group through the same steps
as `POST /run-groups` (`services/run_group_reruns.py`). The caller's
`idempotency_key` (not blank, 422) is bound to the run or comparison it reruns
before it is stored (`rerun-<sha256 of the source id and key>`), so a retry under it
answers with that rerun before anything else is read, the same key on another run
reruns that run, and a key a first launch used never answers with that launch. A rerun's
stored launch carries `rerun_of` (the run or comparison it reran), which only the server
writes, and only a group carrying it replays: a first launch that happens to sit under a
rerun's stored key is a key conflict (409), never passed off as the rerun, also when it
repeats the rerun's launch exactly (the rerun route checks the mark on what its submit
answered with). A launch
that selected all of its source runs all of it again, members added since included;
a dataset subset runs the same task ids; a custom benchmark subset, even one that
named every member, runs one member per task it ran: that version while it is still
a member, else the newest member of its `org/name`, so an edited task runs at its new
version and a second version of the name never widens the run. A task that left is
left out, also when the name's newest member is one the run ran too (it stands for
itself only), and the rerun is refused only when none is left. A run that stored
credentials, was given one it did not name (`agent_credential_id`,
`judge_credential_id` on the group), or ran its submitter's task drafts is rerun by
its submitter only (403 for anyone else). A stored key that no longer runs (revoked,
expired or no longer supported) is replaced by the owner's default or only key of its
provider and kind (a run of only spendless agents, such as nop, then takes one of any
provider, or none; an agent whose keys tie takes a replaced judge's new key that fits
it), or the rerun is refused (409) naming the role and the Settings fix
(run-submission.md's Run again section, #2819). None is rerun while a task of it, or of a comparison sibling, has no final
status yet (the runner's terminal status lands before results are ingested) or awaits
the automatic retry decision (409). A trial's standalone regrade is not awaited: it
runs no agent. A stored launch that named `task_drafts` names them again, so it is
refused once a draft has moved past the revision it ran. A comparison sibling reruns
the whole comparison, linked again (run-submission.md). A group launched before the
column existed, or whose stored launch the launch form no longer accepts, is refused
(409). The per-task grid of rounds is not built: Run scores below is the scores read.
Use latest version (`scope: "newer_versions"` on the same route) runs only the run's
failed tasks whose `org/name` the benchmark now holds at a higher version, picked by the
same newest-member rule (`newest_by_name` in `services/custom_benchmarks.py`, read with
`member_rows_query` visibility), each newer version once per run; a failed task the group
Regrade grades on that newer version on its own slot instead, or whose trial a regrade
already grades, is left out (2026-11-27), unless Regrade's task.toml check could refuse
it. Package groups pin their launcher settings to the original versions. A
newer package version needs a new package launch. See the Run again section
of run-submission.md for the full rerun rules.

## Deleting a benchmark

Deletion refuses linked queued Task QA refinements before issuing a preview token
or purging artifacts; cancel the induction or wait for completion first.
Validated deletion admission persists `deletion_started_at` before artifact purging.
Ordinary launch and membership-write admission reject this fence through
`require_live`; locking reads refresh cached benchmark rows before checking it.
Task QA activation checks this fence under the source benchmark lock, so a partial
purge, cancellation or database disconnect cannot activate a revision from ambiguous
evidence. A fresh deletion preview and confirmation retry cleanup; failed attempts
retain the fence. Invalid confirmations roll back without fencing the benchmark.
Downgrade refuses a retained fence rather than silently reopening activation.
The confirmation body retains the `BenchmarkDeletionConfirm` OpenAPI component
name and its required preview token of 1–100 characters.

`POST /custom-benchmarks/{id}/delete/preview` then `POST /custom-benchmarks/{id}/delete` (`services/benchmark_deletion.py`) delete a benchmark and every run launched from it, graded runs included; task versions, drafts, forks and the connected repository stay. The principal set these rules on 2026-10-12 (plan `2026-10-12-delete-custom-benchmark-plan.md`):

- Who may delete (`can_delete`): the owner deletes a private benchmark; an admin deletes someone else's private one only after 30 days with no edit and no run group (`ABANDONED_AFTER`, `last_activity`); a public benchmark only an admin deletes. Anyone else gets 404, as on archive.
- What goes: the benchmark's jobs (its run groups' `run_group_jobs` and attempt executions, plus every regrade of one of them, found by a recursive query) are deleted through the owner run deletion (`owned_run_deletion.delete_owned_runs`) in rounds of up to 200, with that path's guards and audit rows; job rows stay as `purged_at` tombstones. Runs anyone launched on the benchmark go, an admin's included, and the audit names who confirmed.
- Locks: before the benchmark row, the confirm reads its preview's runs without spending the token (`run_purge.preview_job_ids`) and locks their task identities in (org, name) order (`owned_run_deletion.lock_job_identities`, through `bundles.lock_task_identities`, which every caller locking more than one identity uses; since 2026-11-26 it takes them in one statement, `lock_order.lock_keys`, which PostgreSQL still grants one at a time in that order), the identity-then-benchmark order a version push and `task_deletion.lock_versions` keep; then it checks the delete rule from an unlocked read (`_deletable(..., lock=False)`), so a caller it refuses takes no review key, and, still before the row, takes the benchmark's review key exclusively (`human_review_access.lock_benchmark_reviews`, STA-900) and holds it until purge admission commits `deletion_started_at`, so a review writer in the benchmark's scopes commits first or, after waiting, is refused read-only (`okf/architectures/repository-human-review.md`), and the final transaction takes the key again, after the same unlocked check, before it re-locks the row; a preview whose runs later need an identity not locked then is refused as changed (409), first where the run delete reads the identities again under the benchmark row (`held_identities`), then at its eligibility check. Canonical dataset publication takes its tasks' identities in the same (org, name) order (`harbor_dataset_publish._lock_publication_identities`), and so does the legacy directory import (`ge-api dataset` without `--expected-digest`, `ingest.ingest_dataset`, 2026-11-26): at the start of each `commit_every` batch (the whole run without one) it locks that batch's identities, read from the manifest names, through `bundles.lock_task_identities`, then the batch's orgs by name (`orgs.lock_orgs`), the order a canonical publish takes them in, before any of its tasks takes its org's lock again (`orgs.org_refusal`); before 2026-11-27 each task took its org's lock as it indexed, so a batch listing org B before org A could hold B while a canonical publish holding A waited on it (`test_a_batch_takes_its_org_locks_in_name_order_before_any_task`), and the first batch does so before the run records its build context's component row and the `--extra-image` images no task declares, which a rerun of those tasks records too, while a run that selects no task (`--limit 0`) takes no lock and, unless `--no-images` or `--dry-run` skips them, records them without one; the build-context archive (`environment/`) uploads before any lock, since it writes no row, so a same-org publish never waits on that upload (`test_a_same_org_lock_is_free_while_the_build_context_uploads`, 2026-11-27); a batch that only repairs image links holds its org locks as well, so a same-org publish waits at most one batch; it then indexes in manifest order, and `--commit-every` refuses a negative count; a dry run (`--dry-run`) takes no identity lock (`test_a_dry_run_verifies_while_another_transaction_holds_a_task`) and `ingest_dataset` commits nothing; a manifest name that disagrees with its `task.toml` only takes that task's own lock out of order. Before that it took each identity as it indexed and held it, with the org's lock, until the batch committed, so it could wait for an identity that a confirm or a same-org bundle upload held while that side waited for it, and PostgreSQL then aborted one of them (untested since STA-107 deleted `test_ingest_lock_order.py`). The same preview spent on `POST /runs/delete` meanwhile takes the identities before the token too, so the second confirm waits and gets 409.
  The same-org upload test pauses the import at the upload's identity in the first or a later batch. A single PostgreSQL check confirms the upload still holds the identity and the org lock is free before either request resumes.
- Order: after those identity locks and the benchmark row's lock (`_deletable`), the confirm spends and checks its preview token, so a stale or spent token, or one naming any run outside this benchmark's lineage, is refused (409) before any run goes. If the benchmark still passes the deletion check after the purge, `run_groups.request_groups_cancel` cancels the locked groups together. It stamps groups even when the job lock finds no current jobs. It preserves existing requests. For a nonterminal Batch job that appears unstarted, a durable grader handle rules out cancellation on that ground. See [run cancellation](../architectures/run-submission.md) for the grading rules.
- The outcome: `deleted` when nothing is left (the run groups and the benchmark row go; members, its prompt workspace and its repository link cascade); `archived` while any run remains, naming how many, until a later delete, archived benchmarks included; `kept` when the benchmark, re-read under its lock after the runs went, may no longer be deleted by the caller (it went public, say), with the deleted runs still reported.

When deletion removes the benchmark, its Task QA sessions go too, deleted and read in one
statement so that a generation the dispatcher commits during the deletion is read; the API
signals each `starting` or `running` generation after commit so its next activity sees the
missing row and stops. If the signal fails, the next `remote-lane-reconcile` pass (interval:
`okf/architectures/temporal-orchestration.md`, Schedules) finds its open workflow with no
session row and signals it.

The detail page's header keeps Edit, Archive… and Delete… in one `⋯` menu ("Benchmark actions"; Edit and Archive… only while it is not archived), and each card under My benchmarks on `/tasks` has its own `⋯` holding Delete…, both through `components/benchmark-delete.tsx`, for anyone who can write when the benchmark is private, and for an admin whatever its visibility (`canDeleteBenchmark`, the server's `can_delete` rule for its owner); a card delete that leaves the benchmark archived keeps its note under My benchmarks with a link to the benchmark's page, since the list holds unarchived benchmarks only. The preview names how many runs go now, how many more past the 200 cap a later delete takes, how many are still running and how many are held back; Delete confirms. A refused confirm clears its spent preview, so the next Delete… previews again.

Archive (`custom_benchmarks.archive_custom_benchmark`) checks Edit access from an
unlocked read first, so a caller without it takes no lock, then takes the same review key
before it locks the benchmark row and holds it until `archived_at` commits, with the same
effect on review writers (STA-900).

The mocked `test_benchmark_deletion_decisions.py` covers activity, deletion eligibility,
reference refusals, preview counts, purge admission, publication closure and archive,
kept or deleted outcomes, and where both deletion transactions take the review key,
after an unlocked check that a refused caller never passes.
`test_benchmark_access_decisions.py` records the ordered benchmark ID and lock-mode
requests and the exact membership and grant scope, plus read and private-save decisions. These tests verify the service's inputs, outcomes and
operation order, not PostgreSQL lock acquisition, cascade execution or concurrent
transactions.

## Run scores

Run scores on `/benchmarks/custom/{id}` follows the
[Zero grant](../architectures/zero-display-sync.md#custom-benchmark-run-scores),
including a page with zero rounds: the public one for a published benchmark, else the
one stored for the viewer as owner, operator, sharee or organization member.
On a visible cold open, the first fallback GET waits up to
one second for stored scores and the viewer's runs together ([ADR-0049](../adrs/adr-0049-leaderboard-first-read.md)).
If a change arrives during that request, the tab reads again after it finishes.

`GET /custom-benchmarks/{id}/rounds`
scores the owner's run groups per target configuration. A round is one run group, one
evaluation-config digest and one attempt number. After a pass, a covered reader
(`viewer_may_read_stored_page`) is served the rows stored at the end of
`rebuild_benchmark`; with no header (`rounds_missing`), when that coverage excludes the
reader (`rounds_viewer`), or when the authorized header generation or timestamp
no longer matches or the stored payload fails validation (`rounds_raced`), the read is still
the live build, logged as `leaderboard_live_read reason=` (STA-765); a stored hit logs
nothing. The internal public answer uses this same checked read with no group
filter or page limit ([ADR-0126](../adrs/adr-0126-public-custom-benchmark-rounds.md)).
The GET uses one read-only repeatable snapshot from benchmark authorization
through the flags. On a live published benchmark, `HeldRounds.tasks_for_access`
looks up the task versions of the header's graded and ungraded trials in one
query. The reader must be able to read every such trial, see every covered and
named run and have no extra run outside the owner's scope. The separate task
check covers the remaining header tasks, so a superseded private version on a
readable trial can still count. On private, archived or deleting benchmarks,
the separate check covers a trial's task version if it differs from its
launched slot or the root job has no matching slot. Whole-page freshness
uses the full task list.

A task with no organization grants no membership access, even to a reader
who belongs to another shared organization. This also closes a SQL NULL
bypass in checks for hidden tasks on every lane. Leaderboard and Model groups
can refuse a stored page, and Analyze can replace hidden task and case names
with aliases when no other access rule applies.

After access is checked, an unchanged group revision with no
omissions proves that the page includes every qualifying trial in that group. The reader
rechecks changed groups and visible omissions under current access and settlement
rules, using the full check for legacy or invalid coverage
([ADR-0058](../adrs/adr-0058-custom-benchmark-rounds-freshness.md)).
The trial access check and that recheck are each built once per process and shape, and every
read binds its own reader, benchmark, run and trial ids (STA-868, 2026-12-23): rebuilding them
on every read left garbage whose collection stops every request.
The graded trial ids stored with those rows are the ones the score statement
aggregated, and the page names only the runs those rows show. A stored read keeps
`scores_updating` on while a mark is held on the boards this read passes (every group
board and the judge board, or, for a named run, the comparison groups whose definition
covers that run (a task filter that names no runs covers one only when its tasks
overlap)), the score queue holds one of the tasks this read covers, or a finished
eligible trial this read covers is missing from the stored page; `scores_stale` stays
a failed projection, and a definition mark still serves the stored rows. A named run the viewer cannot see does
not light `scores_updating` or `scores_stale`. The read writes no `completed_rounds`
or `round_analyses` rows. A dataset's rounds are not this route. It reuses the public
leaderboard's
`eligible_round_trials` through a `RoundScope`: `private_group_scope` replaces the
dataset-member join and the public-task clause with the owner's groups of this
benchmark, pools rounds by group id, and finds a trial's group through its lineage root
job, because an agent retry job is not a member. The trials, their roots and the
errored ones come from stored outcomes (`eligible` and `ungraded`). Like the leaderboards, the
page returns `scores_updating` and `scores_stale` for its run groups' tasks and shows them above
the table. The root is looked up in
`group_job_membership` (`services/run_group_membership.py`): each task's initial job in
`run_group_jobs` plus every slot execution in `run_group_attempt_executions`. Its
`credited_membership` adds, for jobs a caller names, each regrade whose trial outcome roots
in a member; only Task QA uses it (`okf/architectures/task-qa.md`). A slot
replacement (a group Retry, automatic or by an operator, of a failed attempt) has no
`retry_of_job_id` and no `run_group_jobs` row, so it counts through its execution row on
every lane, in the Leaderboard, saved comparison groups, Run scores and Analyze rows
alike. The retry lineage (`agent_receipts._parent_job`) follows a replacement's
`predecessor_job_id` where an agent retry follows `retry_of_job_id`, but only while no
slot still runs that predecessor: a succeeded batch job whose void trials were rerun
keeps its counted trials, and the reruns (one-slot jobs) take the next rounds of the
same group. The shared retry query selects job IDs in its existence checks
so the ranked search job can use it with column grants. A slot's failed
attempts are therefore superseded once a later attempt succeeds: they count as attempts
but neither as error trials nor as retained usage, on private rounds and the public dataset
leaderboard alike. Completed-round members name a
replacement's group the same way. Only the owner's (or an admin's view of the owner's) groups count.
Owner-only groups, trials and marked execution jobs remain visible only to their
submitter, including for peer admins. The viewer predicate runs before lineage
selection and round numbering, so scores, totals, pagination and unattributed
failures use the same authorized evidence across execution lanes. A
trial counts in a slot when its digest is the member's pinned one or the draft revision
that same group recorded for the slot, so a draft trial never joins another group. This
scope stays exact on purpose, unlike the public leaderboard's version-based match
(2026-10-12): a private group pins one revision per slot, so an older version's run is
not part of its attempt.
The denominator is the group's `selected_task_count`; a round with tasks still unscored
is returned with `complete = false` and shown "in progress".

Each row carries mean score, best grade, and a "full marks" count (trials the task's pass dimension marks solved: `reward` of 1.0 or more unless its dataset's reward map row names another).
There is no pass rate: the platform defines no passing threshold and rubric scores are
fractional, so a rate would invent one. Cost per full-marks task is all cost over the
round divided by that count. Retained multi-step usage also carries known input/output subtotals and trajectory
coverage. Cost estimates prefer frozen job rates, then explicitly current advertised
catalog rates, and remain separate from
recorded cost and reward-per-dollar metrics; missing steps or prices stay partial.
The public dataset round reader shares this aggregation with private rounds.
Retained usage is each selected task's counted attempt (2026-11-03): earlier agent jobs
in its retry lineage, superseded executions included, add nothing (`lineage_metrics` keeps
the root's own receipt). Regrades do not add another agent execution, and
other tasks in an ancestor job do not contribute to this task's round. Grade and
scalar metric authority remain attached to the selected trial.
When a historical sibling has no trajectory inventory, the known estimate remains
visible with an additional unreported-usage marker; it is never labeled complete.

Tokens (input includes cache, as Harbor reports it), cost
and runtime are sums over the trials that reported them, shown with a covered count; a
null stays a dash. Reward per dollar and the cache ratio use only trials reporting both
terms. Retry rate is `(attempts - tasks) / tasks`; timeout rate counts scored timeouts
(`_ge_timeout_zero`), the only agent error SE itself scores 0 (issue 1863), and not the 0 Harbor writes for a refusal (harbor-patches#99); error rate counts a target's failed or ungraded trials against its
graded ones. A failed trial that never resolved an evaluation config belongs to no
target, so the page reports those per run group as unattributed failures, shown even
when no round has graded yet and limited to the requested group under `group_id`.
The REST fallback requests 500 rounds at a time. Judge cost,
phase timings and ATIF step counts are not stored today, so they are not shown.

Each saved leaderboard group also has a stored Analyze board
(`okf/architectures/analyze-board.md`). Scoring a run recalculates the boards of the groups
holding its task families, and saving groups recalculates the ones the save changed before
it commits. The legacy group, saved or untouched, compares the member list, so a member
add, reorder or removal, deleting a member's task version and a leaderboard settings save
recalculate its board too; a removal, deletion or owner-version append also
recalculates each saved group naming that version or comparing its task family (a group
saved with version 1 compares the family whichever version is the member), which drops
the board of a group the leaderboard now refuses and stores one for a group it serves
again.
`GET /custom-benchmarks/{id}/analyze?group_id=&partition_id=` returns the stored board
(`AnalyzeBoardRead`) to the owner and anyone the benchmark is shared with, refusing a
viewer who cannot read every trial it covers and a group the benchmark no longer saves.
Since 2026-11-02 the routes also take `settings_id=` for a saved model setup's board, read
under the setup's leaderboard rule; a read names exactly one of `group_id` and
`settings_id` (422 otherwise). Since 2026-12-09 the body is the board's stored part texts
spliced, parsed only where this viewer's read changes them, so the API's event loop no longer
decodes, copies and re-encodes a large board's whole document (`okf/architectures/analyze-board.md`).
`GET .../analyze/status?settings_id=&include_refusal=true` returns the
[setup refusal result](../architectures/analyze-board.md#reading-a-board) when a
readable stored setup covers a trial or run the viewer cannot read.
Since STA-1034-P2 both reads first answer a published, live benchmark's selection from
its shared answer under `audience:signed_in`, with no per-viewer check, and the status
read also takes `include_pending=true`
([ADR-0061](../adrs/adr-0061-public-analyze-boards.md), Delivery). The rule is listed
once in `analyze-board.md` (Stored public benchmark status). Without a grant, the
reads keep the rule above. Since STA-1034-P2Z a public, unarchived benchmark's Analyze
tab reads the shared answer through Zero first, and the same section of
`analyze-board.md` states when it asks these reads instead.
`GET .../analyze/new-trials` (2026-11-01), under the same rule, lists the trials no report
this viewer may read has read (`analyze-board.md`, "New trials").
The board's lineup is the URL's `compare` field under Standard and `model_lineup` under Model groups, and Task QA's handoff reads whichever the viewer's grouping shows. What both hold before a viewer chooses is stated in [`analyze-board.md`](../architectures/analyze-board.md#reading-a-board) (STA-1233). Export
writes the lineup's run groups from the trials the stored board lists for each, under the
run and job it names (`trial_runs`), so it exports what the board counts. Public datasets
draw the same board over their community pool (2026-10-27), with the lineup in its own
`lineup` field.

## Where it shows

The private benchmark detail header shows its name and privacy badge without a subtitle.
The detail header's back arrow returns to Community for a published benchmark the viewer does not own, and to Hub otherwise.
The breadcrumb beside the arrow is plain text.
Its tab strip (`role="tablist"`, "Benchmark views") carries `data-docs-target="custom-benchmark-tabs"`, the anchor
for the Custom benchmarks guide's Tabs section; the public benchmark page's strip carries
`data-docs-target="benchmark-tabs"`, the anchor for the Benchmarks guide's Tabs section.
A draggable divider above the tabs resizes the metadata and repository details while
keeping that header visible. Arrow keys resize it; Expand workspace hides the details,
Show details restores them, and Reset layout clears the height saved for this user and
benchmark. Task QA fills the remaining height, with room reserved for its composer.

Both fork lists, a custom benchmark's members and the Forks table on `/tasks`, have a Benchmark
column: the published benchmark a fork's lineage leads to. The column shows the part of its
`org/name` after the slash, since one org can publish many benchmarks, and `benchmarkColumn` is the
only place that cuts it. `task_reads` derives the full name on each read as `source_benchmark`,
and `GET /tasks/{id}` attaches the same. `attach_source_benchmark`
sends one recursive query per page, and none for a page with no fork. The query walks `forked_from_digest` past forks of forks to the
nearest publication, and takes the newest when a task sits in several. REST continues to derive it;
STA-409 / STA-374 A2 also stores the shared member-fork fact for Zero, seeded at worker start. A non-fork member, a fork with no published ancestor,
a fork of a benchmark since removed, and a fork whose chain lost a deleted middle fork show a dash.
A fork keeps the name when a newer version of its benchmark drops the task, since that is still
where it came from. A custom benchmark is never named, because it is private and one task can sit
in many. The public benchmark page has no such column, since its rows are the originals.

A fork's task read also says when its origin has a newer accepted version (#1841, first slice,
2026-11-14). `task_reads` and `GET /tasks/{id}` attach `fork_origin`: `version` is the origin
version the fork follows (`task_reads.followed_origin`): the newest `fork_catchups` row for its
line and `forked_from_digest` at or below its version, else the version its `forked_from_digest`
names (a private save or push copies its base version's digest; an Update, below, writes the newer
origin version's or records a catch-up, which is how the chip clears), and
`latest_version` is the highest `accepted` version above it on the origin's line (same `org` and
`name`), or null when there is none. A version in review, a private save (it lands as `draft`) and
a rejected one do not count. The origin version itself is named in any review state the reader
may open, so a fork of a draft, in-review or rejected version still names it to its forker
(untested since STA-107 deleted `test_fork_origin.py`). Both versions are
read through `visible_to` for the caller, the rule the task pages use. A newer version the reader
cannot open is never named, so the fork reads as current. An origin version the reader cannot
open makes `fork_origin` null. An admin sees every
version. The rule does not depend on the lane a fork runs on. `task_reads` takes the reader as a
required `principal`, so every route that returns task reads fills the field with the signed-in
caller. The public benchmark snapshot passes `None`, a page with no viewer, so it sends no origin
query and its rows carry no origin. `attach_fork_origin` sends one
query per page (CTEs named `followed_origin` and `fork_origin`) and none for a page with no fork.
The read writes nothing. The value is fixed at each read, so a page learns of an origin's newly accepted version on
its next read, with no event or poll for it. `ForkOriginChip` (`components/fork-origin-chip.tsx`) draws
"behind origin vN → vM" in the warn tone beside the state chip, in the task page header and in every
`TaskSetTable` row (a custom benchmark's Tasks tab, and My tasks and Forks on `/tasks`), and
nothing for a current fork. No other surface shows the chip. Run tables, the fork dialog, the run
launcher's task list and the Task QA task list show runs or tasks to pick, not a fork's own status.
A draft card and the draft workbench show a draft, which is not a task read. The public benchmark
page has no Update action for a visitor. `fork_origin.can_update` is true only for the fork's owner
(`contributor_id`), on a version nobody has superseded, when the newest accepted version is also
`runnable_to` the reader; the same query takes `max(version)` under both rules. That query is
`task_reads.fork_origins`, which `attach_fork_origin` and Update all's list (third slice, below)
both call. The web reads a missing `can_update` as false, so a task read from an API one release
behind still parses. The `manual`/`auto` follow-origin setting's storage, single-chain SQL
resolution and `PUT` routes are in the fifth slice, below; the worker drain and page toggles are a
later slice of #1841.

A fork's owner can update it to the origin's newer version (#1841, second slice,
2026-11-15). `GET /forks/{id}/update` previews and
`POST /forks/{id}/update` (body `to_version`, `keep_fork`) saves; both live in
`services/fork_updates.py` and refuse anyone but the owner with 403 (an admin included) and a reader
who cannot open the fork with 404. The newer version must be `runnable_to` the owner.
Publication or benchmark View alone gives a 409 on Update. The preview is a three-way compare of manifest entries (base = the origin
version the fork names, fork, target = newest accepted visible version): a path only the origin
changed is `origin`, one only the fork changed is `fork`, and one both changed differently is
`conflict`. `task.toml` is compared after renaming the origin's copies to the fork's name. A path
that is a file on one side and a folder on the other, where both sides changed something at or
under it (`_clashes`), is one `conflict` at its outermost path. The paths under it are left out of
the preview and take that conflict's side whole (`PathMerge.under`), since a manifest cannot hold a
file with entries below it. A conflict takes the origin's copy unless `keep_fork` names it. The
merge builds one iterative component tree, propagating folder and edit flags once per node and
inheriting each subtree's outermost conflict. Saving fills each missing parent directory once.
This keeps deeply nested manifests from repeatedly rebuilding the same ancestors during preview
or parent completion (2026-11-15). Each
`keep_fork` path is checked, in the order sent, against the preview's conflicts, which the manifest
bounds; the first that is no conflict is refused with 422, naming that path alone. No count cap
applies (Code rule 12). There is no text merge. The save reads and prepares the merged manifest,
including the catch-up entry comparison, before taking its write locks. It then rereads the sources,
access and draft under those locks; a changed source is prepared again after its savepoint releases
the attempt's locks, while a newer accepted target is refused for a fresh preview. `prepare_update`
and `apply_prepared_update` expose those steps; Update marks moved boards in its transaction. The save locks both identities (sorted), reads the
origin the fork follows again once they are held (an Update that held them first may have recorded a
catch-up, below), then locks the fork and target rows, then, in one `lock_in_id_order` pass before its `runnable_to` check, every
benchmark it touches: those opening the target to the caller (Edit grants exclusively, publications
shared; none for an admin or the target's owner) and the owner's benchmarks that hold the fork,
which `repoint_members` later moves. That is `fork_for_user`'s single sorted source-and-destination
lock, so a grant downgrade either waits for the update or refuses it, and two owners updating forks
of each other's origins through reciprocal Edit grants run one after the other instead of
deadlocking (untested since STA-107 deleted `test_fork_update_locks.py`).
Then it locks the draft and writes the fork line's next version with
`index_prepared_bundle(..., extend_line=True)`. The new parent is the target unless the
merge keeps edits and the old fork fails `contributor_authored_lineage` or
`fork_lineage_publishable`. In that case the parent stays fixed and a `fork_catchups`
row records the target from the new version onward. [Publication](../adrs/adr-0065-private-forks.md)
checks both sources. `extend_line` lets a
row with a lineage digest take an identity that already has versions, which forking refuses.
`_prepare` writes the target's entry, mode included, at every path whose chosen entry has the
target's bytes there (all but the mode equal; task.toml compared under the fork's name, as `_merge`
compares it), so a `fork` path that differs from
the target only in its mode takes the target's mode. A path the owner kept (in `keep_fork`, or under a
kept file/folder clash) keeps the fork's entry, mode included, and so counts as the owner's edit. The preview's sources and conflicts and the
shared unedited check do not change. State is `draft` when the new version holds any file the owner
edited (a `fork` path or a kept conflict) that is not the target's entry; otherwise `fork_state` gives what a fresh fork of the target would get (`accepted` from an accepted
target unless the trigger copied a Skill2Env origin). Image bindings come from the target where it
binds a reference and from the old version otherwise. Labels come through `inherit_task_taxonomy`
from the target, as a fork takes its parent's, and from the old version when the target has none.
Benchmark memberships move through `repoint_members`, and runs stay on the old version. A clean
draft of the old version (its current revision's `manifest_digest` is the fork's `archive_digest`)
follows the update as after a save: it gets a revision holding the new version's manifest and its
`base_task_id` moves to the new version. The manifest is compared, not Harbor's digest, because that
digest ignores file modes, so a draft that only changed a mode would have been dropped. When the merged digest is the fork's own (the fork already made every change the origin made, or
every conflict kept the fork's copy), the save writes no version.
Before changing the manifest, following a draft or recording a catch-up,
`_check_in_place_update` checks the locked version's current audience.
After `_sources` locks the relevant benchmarks, Update locks the fork's evidence
key with `lock_task_writes` before reading that audience. Membership changes,
benchmark publication and run returns take the same key.
For a `public_fork` or a version covered by `public_task()` (a Library task,
an accepted listed task, a returned fork or an approved member of a live published
benchmark), Update returns 409 if any file or directory entry would change, even for an admin.
With unchanged entries, `fork_lineage_publishable` checks the proposed target
alongside the original parent and stored catch-ups, including on a first update.
A failed check returns 409. The proposed target joins the graph at the updated
version, so each branch follows its own sources.

For other versions the save checks for an existing catch-up keyed by this fork's
org, name, parent digest and exact version. If it names a different target and the
current fork fails `fork_lineage_publishable`, Update returns 409. This preserves
the source of private files inside a folder the owner kept.
Harbor's digest ignores file modes and files outside its hashed folders, so when the stored
manifests differ, `_differs_from_fork` compares the decoded entries (content, size, mode) path by path, stopping at the first difference.
A fork stored in the older version-2 format decodes every file as 0644 and holds the same entries
as its version-3 merge, so it catches up unchanged. When an entry differs and the audience check allows the change, no new version could
hold the merge, since `tasks.digest` is unique, so the fork's own row takes it, a version saved
from a draft included, as its link to that revision covers only the Harbor digest (Private
saves, above): its `archive_digest`
moves to the merged manifest under the row lock `_sources` already holds (the column is in no unique
index, so the update needs no stronger lock than FOR NO KEY UPDATE), and a clean draft follows it
through `_follow_draft` as after a save. While a benchmark that a save would leave on that version holds it (not `moves_on_save`,
the predicate `repoint_members` uses: an archived one, one being deleted, or a published one unless
the caller is an admin and the version is not an unapproved generated task), `_refuse_kept` refuses this with 409, admins included where a save would
leave the benchmark too. Members are versions their benchmark's owner contributed (`_owned_versions`,
`append_forks`, and a save keeps the draft's contributor) and Update is owner-only, so each holder is
the caller's own and the reason names it. The `benchmark_access` check, ordered by its label since an
admin's is a bare `true` that ORDER BY refuses, still keeps a name from a caller who could not open it
("a benchmark keeps this version"). The lookup takes no lock. Runs already launched keep the manifest their run group
pinned, and a grading retry that named the earlier manifest still binds its grader to this
version on Batch ingest (`okf/architectures/two-vm-gcp-batch.md`;
`test_a_regrade_keeps_its_version_after_an_update_moves_its_manifest`, deleted in STA-107). A gate queued before
the update materialises the manifest its job config pins (`gate.prepare_gate_run`), and its
quality check the one its oracle rung pinned (`draft_quality._quality_subject`). In both cases it then records a `fork_catchups` row
`(org, name, forked_from_digest, from_version, origin_digest)` keyed by its lookup (a CHECK keeps `from_version` at 1 or above, as `tasks.version` is), returns the fork
with 200 (version, state, images, labels and memberships untouched; a new version answers 201, and both carry the task read, which `openapi.json` declares for each) and logs
"now follows origin vN". Lineage stays fixed: trigger
`trg_tasks_source_fork_lineage` refuses any change to it. A concurrent Update waits on the identity
lock, reads the origin the first recorded and is refused as "current with its origin", as a repeat after it is
(untested since STA-107). A later save or push copies the lineage, so
it stays caught up, and a version older than `from_version` stays behind. Deleting a version
(`task_deletion.remove_version`, which draft deletion also runs) deletes the line's catch-ups whose
`from_version` exceeds its highest surviving version, all of them when the line empties: only a new
version reusing that number could reach one, and it never caught up. A catch-up at or below that
version still covers the surviving versions after it. The preview, the chip,
`can_update`, the behind list and its summary, the next Update's merge base and the benchmark
builder's match of a kept member to a pick read the followed origin. Readers of the fixed lineage
keep it, since they ask where a version came from, not whether it is current: the reward map
(`reward_rules`), run attribution (`run_list_rows`), org claims (`orgs`), Skill2Env origins, the
parent's forks list (`fork_lineage`), run returns (`fork_run_returns`) and the unedited check they
share with the benchmark builder (`fork_lineage.unedited_forks`; a fork that never edited cannot
catch up).
Refusals
(409): a draft of the fork whose current revision's manifest differs from the fork's has unsaved
edits ("save or discard your draft first"; provisional, pending the principal's answer).
The preview refuses it too, so the dialog shows that reason instead of a plan that would 409. Other
refusals: the target moved past `to_version` since the preview; an earlier version of the fork
already holds the merged digest exactly ("already has exactly this content"), since `tasks.digest`
is unique (so the chip stays when the origin's copy wins and returns the fork to bytes an earlier
version holds); an in-place update of a version a benchmark keeps through a save (above;
`test_a_benchmark_a_save_leaves_on_a_version_keeps_it_through_an_update`); the fork is
superseded; the fork is current or not a fork. STA-107 deleted `test_fork_update.py` and `test_fork_updates_edge_cases.py`, which covered these rules.
A current fork's preview answers 409 with its existing `detail` and the code `fork_up_to_date`. The dialog
shows that the fork is up to date and offers Close. The "Update fork" button
(`components/fork-update.tsx`) appears on every version with a `forked_from_digest`, including a fork with an inaccessible origin,
and is enabled for the fork's owner with write access. It sits in the task page header and in every
`TaskSetTable` row except where the row menu offers the update (the Tasks tab of a custom benchmark
the caller owns and may edit, `updateInRowMenu`, the item's own condition); there the menu's item
opens the same dialog instead (third slice, below), so a row never shows both, and a shared editor
keeps the inline button. It fetches the preview when its dialog opens, fetches it
again after a refused save (keeping only kept conflicts the new preview still offers, and refreshing
the page's chip and the benchmark rows, as a save does), and closes and opens the new version's task page
after the save. A save sends the kept conflicts the clicked button's render shows, as the mutation's
arguments, because `useMutation` applies each render's options only in an effect after it commits. A
click after a reread but before that effect sends the reread's pruned set, which that render shows,
not the set the earlier render's options held (`fork-update.test.tsx`, 2026-11-26). When the save returns the fork's own id, the dialog stays open and says "This version
now follows origin vN without a new version." Close and Escape cannot dismiss it while the save is pending, so success still
opens the new version; both work again after a refusal. Each Keep my copy checkbox names its file
path for assistive technology. A refusal stays shown above the list, even when the reread plan
fails to load. The dialog renders on
`document.body`: inside the task page header, whose backdrop blur contained fixed children, its
overlay took the header's size and covered "Keep my copy". The header has had no blur since
2027-01-01 (ADR-0131), and the dialog stays on `document.body`.

A benchmark's owner can update every behind fork in it at once (#1841, third slice, 2026-11-15).
`GET /custom-benchmarks/{id}/behind-forks` (`fork_updates.behind_forks`) lists, in member order,
each member whose chip would say `can_update`, as `{items, next_cursor, revision}`; each item holds
`{task_id, org, name, from_version, to_version}`. The page query gives 404 for a benchmark
the caller cannot see. A page projects only the caller's unsuperseded fork identifiers, names and followed origin digests,
then asks `fork_origins` for that page's origin digests. `limit` follows the shared list maximum
(500 by default), and `cursor` continues after the last scanned member ordinal. An empty items
list can still have a next cursor when those origins are current or cannot be run. The client
follows cursors until null, including empty pages, and restarts from the beginning if the benchmark
revision changes. Each page reads its revision and candidate rows in one SQL snapshot, including an empty
last page; the revision is the benchmark update timestamp, which membership writes advance under their
existing lock. Stable-revision duplicate task IDs are refused before opening the dialog. Cancelling the
list read stops further pages. This bounds each request before
origin enrichment and avoids full task/membership objects. The header's menu
(`RowMenu label="Benchmark actions"`) shows "Update all to latest version" only when the benchmark is
the caller's, `editable` (live, and unpublished unless the caller is an admin), and the behind-forks
summary reports `has_updates: true`. Since 2026-12-01 (STA-139), `useBehindForksSummary` reads the
owner's stored `custom_benchmark_behind_forks` row over Zero (`customBenchmarks.get`, scoped to
`owner_id = ctx.userId` matching `fork_updates._fork_candidates`'s `Task.contributor_id == principal.user_id`
guard). While the header can show a partial row, the summary waits for its first complete answer
under the existing deadline (STA-857). A matching true or false then answers without REST.
If Zero is unavailable, revoked, times out or delivers a complete answer without a matching
owner flag, the summary falls back to `GET /custom-benchmarks/{id}/behind-forks/summary`.
The detail page remounts its view on a benchmark ID change. Even if the hook stays
mounted, the summary waits again after a benchmark switch or a loss of editability.
It cannot reuse the earlier flag or treat an earlier missing flag as a new answer.
REST also applies when a complete answer loses a previously visible flag. The menu then
withholds the old action while the fresh read is pending. The stored row is kept current by
statement-trigger asks (`behind_fork_asks`, `queue:behind-forks`) and the control worker's
`behind_fork_asks` drain (`services/behind_fork_state.py`), with an `AFTER DELETE` prune trigger
instead of a foreign key on `custom_benchmarks`. Custom benchmark members are projected into
`custom_benchmark_task_members` (`CustomBenchmarkTaskMember`, keyed by `(benchmark_id, ordinal)`
with no foreign key to `custom_benchmarks`), kept current by statement triggers on
`custom_benchmark_tasks`, `tasks`, and `task_taxonomy_assignments` (serialized through `task_keys`,
with a taxonomy write's `a_` trigger locking `tasks` first and its `z_` trigger refreshing these rows after the canonical member trigger, since 2026-12-05), and published to Zero for `customBenchmarks.members` (`forkFacts` defaulting to `true` for older tabs and omitted when `false`),
`customBenchmarks.memberCount`, `customBenchmarks.memberForkFacts`, and `customBenchmarks.memberDocuments` (each gated by both
`custom_benchmark_keys` and `task_keys`). The Tasks tab (`useCustomBenchmarkMembers` and
`MemberTable`) reads the complete member list with `forkFacts: false` in a 100-row first window followed by 200-row windows (`FOLLOW_ON_MEMBER_PAGE_SIZE`; server maximum stays 500) along with its stored counts, run keys,
and readiness from Zero, and subscribes to `customBenchmarks.memberForkFacts` only for the shown page's fork task IDs (showing `…` while pending so a pending or absent fact is never displayed as no origin, and falling back to REST on missing/unready/absent-viewer facts or revocation). It uses user-specific count
overrides before evidence overrides before the signed-in baseline and selects only
runnable members, including off-page rows. The table shows its first page (100 rows) as soon as
Zero's first window arrives, before the rest of the list. When that first page lands within the first wait's 3 seconds, the rest
gets 3 seconds from the page before the table reads the whole list from the server instead (STA-873). Only the first wait
for a viewer and benchmark restarts: Tasks reopened after that wait timed out counts its 3 seconds from the reopening. While the list is partial, selection, launch, reorder,
remove, delete and Save order are all off, and the pager names the rows shown with no total
("1–100"). The Task QA start picker counts the list as still loading whenever selection waits (while partial, and while a kept whole list awaits a fresh read), and shows that read's error if it fails. Once the whole list is in, all of
these come back and the pager shows the true total. A reconnect keeps the whole list on screen with edits still on, so the table never shrinks back
to its first page, and when a partial reconnect kept prior whole REST rows and hands back to REST, selection, launch and Task QA stay pending until a fresh whole authorized REST response or whole Zero settles. `useMembersRefreshOnSettle` reads run groups only once the benchmark header shows, on every tab, because their summaries would arrive in the same sync message and hold it back (STA-1149), and on the Tasks tab only once member rows show too; a refused header reads none. Until then `useRunGroups` returns no page, not even one REST filled before. An unavailable, revoked or incomplete
replica falls back to `GET /custom-benchmarks/{id}/tasks`; the revocation gate masks
cached REST rows until a fresh read confirms access. The page no longer opens
`customBenchmarks.memberDocuments` or calls the counts POST; that query stays published for tabs still running an earlier bundle. The API route stays for older open clients. `useMembersRefreshOnSettle`
invalidates the REST member fallback when run groups settle. The Task QA picker
(`web/src/components/task-qa/refinement.tsx`) pages custom members from `useZeroCustomMemberPage`
with REST fallback. Since 2026-12-04 (STA-374 A1) each member row also stores its family's run and
graded-trial counts and its task's readiness, filled by the shared counts refresh (with startup
recovery reading only `run_readiness IS NULL` rows through `ix_custom_benchmark_task_members_pending_readiness`
since 2026-12-05, STA-441 PR 1, and private custom benchmark membership/lifecycle/delete changes
queueing `score_refresh_queue` plus member-delete orphan viewer-count pruning since STA-441 PR 2) and kept through a
reorder or repin, and `task_run_keys` stores each member's `runnable_to` keys (a View grant gives
none, an Edit grant `bench_edit:<benchmark>` while the benchmark is live), which `customBenchmarks.members`
relates for the viewer ([zero display sync](../architectures/zero-display-sync.md), Custom member
counts); A2 stores exact source and viewer-specific fork-origin facts for both membership types through
the same behind-fork drain; `canonicalBenchmarks.tasks` keeps inline fork facts (50-row page, no canonical forks), while custom Tasks loads visible-page fork facts via `customBenchmarks.memberForkFacts`, opening only ready facts and each viewer's
origin/current latest task through their live task keys. An absent viewer origin causes
an authorized REST fallback; an explicit null is a complete answer. The REST summary route uses
the same member and origin eligibility rules and returns one SQL existence result, without collecting
the complete member list. It is read on every tab under those conditions only; a failed summary shows
an error with Retry while keeping the benchmark available. Opening the action fetches a fresh complete
list before previewing members, with Close to cancel and Retry after a failed collection. An empty
summary leaves out the action. `UpdateAllDialog` (`components/fork-update.tsx`, on `document.body`)
keeps the list it opened with. It displays up to 500 members per page in a scrollable list, with
Previous and Next for longer lists. It previews every member and saves every ready member in the
opened list, including offscreen rows. Progress is indexed by member with stable row snapshots and incremental
checking/ready totals; each change notifies only its row and any changed action totals, without
copying or scanning the accumulated state. The dialog previews each member in turn through `GET /forks/{id}/update`; a
row shows its conflict count, with the paths on hover, or the preview's refusal, and from then
on its arrow names the preview's `to_version`, the one the save sends, even if the origin moved past
the listed one. "Update all" then
posts each previewed member in turn with `keep_fork` empty, so the origin's copy wins every
conflict, and each row shows its new version and state, "follows vN, no new version" for a fork
kept current, or its refusal; one refusal does not stop
the rest. Each request starts when the previous one answers, with no timer or concurrency setting,
and closing during preview aborts the current read and stops the remaining previews. Closing during
a save stops after the save in flight. A refused preview invalidates that member's
stored task workspace immediately, even if no member can be saved, so returning to the task rereads
its update status. One refresh after the save loop (`refreshAfterUpdate`, which the single dialog's
save also calls) rereads each attempted member's task page, the task lists, the benchmark's queries
(members and the behind list), the run groups, and each group's
retry state (`run-group-retry-state`), whose Use latest version
(`run_group_retries.newer_version_task_ids`) then offers the moved members' new versions on
a run that failed them. A fork row's "Update fork" item on the Tasks tab of a benchmark the caller
owns and may edit opens the single-fork dialog with `onSaved`, which closes it and stays on the benchmark
instead of opening the new version. While the Tasks tab holds an unsaved order both items are
disabled with "(save or discard the order first)", as Archive is: a new version would leave the
order holding the old id, which Save order would post back.

Follow-origin setting storage, single-chain SQL resolution and `PUT` routes live in
`services/follow_origin.py` and `routers/follow_origin_http.py` (#1841, fifth slice, 2026-11-19;
the worker drain and UI toggles arrive in the sixth slice). `users`, `custom_benchmarks` and `tasks`
carry a nullable `follow_origin` text column (`migrations/versions/20261119_follow_origin_setting.py`)
checked to `'manual'` or `'auto'` (`NULL` inherits; `tasks` also checks `forked_from_digest IS NOT
NULL`, and there is no `off` value, so the behind-origin chip, Update and Update all stay unchanged).
Saving a fork's next version through `bundles.index_prepared_bundle` (including `apply_update` and
`se push`) or `review.mint_task_from_revision` copies `follow_origin` from the supersede `UPDATE ...
RETURNING` on the previous version (serializing with any concurrent fork `PUT` on that row's lock)
onto the new version while leaving runs and trials on the prior version. `resolved_follow_origin(benchmark_id=None)` evaluates
`coalesce(Task.follow_origin, benchmark.follow_origin, owner.follow_origin, 'manual')` when
`benchmark_id` names a live (`archived_at IS NULL` and `deletion_started_at IS NULL`) custom
benchmark holding the fork, or `coalesce(Task.follow_origin, owner.follow_origin, 'manual')` when no
`benchmark_id` is supplied; `resolved_benchmark_follow_origin()` evaluates
`coalesce(CustomBenchmark.follow_origin, owner.follow_origin, 'manual')`. `GET` and `PUT
/settings/follow-origin`, `PUT /custom-benchmarks/{benchmark_id}/follow-origin` and `PUT
/forks/{fork_task_id}/follow-origin` (`CurrentUser`) accept `'manual' | 'auto' | null` and return
`{follow_origin, effective_follow_origin}`. Each `PUT` runs one conditional `UPDATE ... RETURNING`
with no `lock_task_identity`, `FOR UPDATE` or `FOR NO KEY UPDATE`; on a miss, one read separates
`404` (invisible fork or benchmark under `visible_to` / `benchmark_access`, or missing `users` row),
`403` (any visible non-owner, admins, shared editors and published-benchmark viewers included), and
`409` (non-fork, superseded fork, archived or deleting benchmark, or a published benchmark when the
owner is not an admin). STA-107 deleted `test_follow_origin.py`, which covered each rule.

- **Benchmark tasks**: the rows come from the shared `TaskSetTable` (see
  `okf/architectures/ui-lab-consoles.md`); every row has Fork, and "Fork selected (n)" sits with the
  selection controls; a whole-benchmark selection pages its ids in 500 at a time
  from `GET /datasets/{id}/tasks`, in the publication's corpus order, forking a
  task held at two ordinals once, and closing the dialog aborts that walk. The dialog's
  result link and failed-fork list, like each row of the table, show a task whose org is an
  account's user id under the person's saved name, with the raw `org/name` on hover
  (`TaskLabel`, ui-lab-consoles.md); the dialog reads the names for its own forks in one
  `usePersonNames` read, and the page reads them for its rows in another. Close
  stays available while forking and aborts the request in flight; forks that
  already landed show in Hub (`/tasks`). A chosen benchmark must still be in the live
  list, so one archived meanwhile is not resent. The dialog's heading counts the resolved tasks;
  Tab stays inside it (`trapTab` in `lib/modal-focus.ts`, shared with the command
  palette), and closing returns focus to the control that opened it.
- **Hub (`/tasks`)** opens My benchmarks. Once the caller's contributed task
  total loads, the header shows it with any nonzero fork total ("0 tasks · 1 fork"). The Forks
  tab under Tasks lists the caller's forks by lineage (`benchmark_reference`,
  `forked=true`), including ones the author shared.
  Selected versions from the Evaluations table and Forks run as a custom benchmark: one
  holding exactly them is reused (`POST /custom-benchmarks/match`), or a new one, "Selection <date> (n tasks)", is created holding them
  by one `POST /custom-benchmarks` that carries `tasks` (ui-lab-consoles.md). A create
  updates the live list or invalidates its REST fallback, and a list that fails to load says so with a Retry. Leaving
  the page aborts a pending create, so it never navigates. A pending custom benchmark creation locks
  the selection launcher. A busy selection locks Create custom benchmark.
  The create form's Repository choice lists each eval set (each `se.toml`) of the
  caller's connected repositories with no benchmark yet; creating with one links that
  set (`PUT /repo-sources/{id}/benchmark`) and starts its first import. A link or start that fails keeps the form, says which
  of the two failed, and links to the created benchmark (`okf/architectures/repo-imports.md`).
- **Benchmarks**: the public catalog only; private collections are neither fetched
  nor displayed here. They remain available under Hub.
- **`/benchmarks/custom/{id}`**: fields and edit, members (rendered by the same
  `TaskSetTable`, so a member whose task read says `run_readiness.runnable` is false shows
  the reason and cannot be ticked; a member whose org is an account's user id shows the person's
  saved name with the raw `org/name` on hover, `TaskLabel` in ui-lab-consoles.md) with move (`↑ ↓`), a `⠿` grip in the "#" cell, and a `⋯` menu
  (`components/ui/row-menu.tsx`, its actions given as a list) holding "Move to top", "Move to bottom",
  "Remove from benchmark" and "Delete task…". The grip (2026-10-23) is a native HTML5 drag
  (`components/use-row-drag.ts`, no library): a row takes the drop above or below itself by its
  midpoint, an expansion row takes it below its parent, and a drag that did not start at a grip
  (a desktop file) is refused. A drag reaches only the current page's rows; the arrows and the
  menu cross pages. Every move goes through `moveTo` (`lib/reorder.ts`), shows the page that now
  holds the row and announces "Moved {name} to position {n} of {total}." in a screen-reader-only
  status line. Moves and removals stay local until "Save order". `TaskSetTable` takes `rowProps`
  for the drag, which `/tasks` and the catalog benchmark page do not pass, so they have no drag.
  Since STA-1293 (2026-12-22) the member table, here and on the catalog benchmark page, sits in a
  keyboard-reachable frame that scrolls sideways so the page does not, and a long tag wraps.
  The page also holds the launcher over the selection, the Runs tab and Archive.
  Submission confirms that the group was saved, before any execution lane starts
  its trials; the launcher caches the returned group so its Runs link can show
  the group immediately while live progress refreshes.
  "Delete task…" (2026-10-12) shows a preview counting the
  version's runs, trials, benchmarks and run groups, then "Delete task" deletes the
  version and its runs at once, then rereads the task list, the repository import views
  and every run and run-group read; a failed delete previews again (Keep closes it while that counts), and a 404 there means the
  delete committed with its answer lost, so the row goes (`okf/architectures/run-submission.md`). The same confirm (`components/task-delete.tsx`) serves a `⋯` menu holding
  "Delete task…" on every Evaluations and Forks row of `/tasks` for anyone who can write, with the
  same re-preview after a failed delete and the same 404 rule (one `useTaskDeletion` hook serves
  both tables). Both offer it on private versions only, since the delete API refuses any other
  visibility; a delete that empties a later Evaluations or Forks page steps back a page. A member's Runs cell labels its explicit `graded_trial_count` as graded trials and expands, as on a dataset
  page, into that task's completed graded runs (the same `TaskRunExpansion`, with
  "Show all graded runs" for the page). Since 2026-12-21 (STA-1128), bulk
  expansions from Show all load on demand as they enter within 200px of the
  viewport or receive keyboard focus, while individually opened tasks and
  browsers without `IntersectionObserver` load immediately. The Trials column and Show all use the
  same counts: a task opens when it has a graded trial or a listed run (`opensGradedRuns`, since 2026-12-22, STA-1077), so an owner's import with no complete grade opens a task that shows 0 graded trials or a dash for an unknown count. On every lane, both counts and the member's graded-runs list leave out a run that a later succeeded run replaced, and any regrade of it, as the rounds do (`agent_receipts.replaced_by_retry`, which hashes the superseded ids once however many there are; `okf/architectures/run-outcome-classification.md`, 2026-11-19); a task with neither stays collapsed, and its count is plain text. Once a run-list build has finished, both counts come from the stored run rows and equal the live statement's figures for every reader; the live statement answers a family with a run that holds a trial some reader of the run cannot read (`okf/architectures/run-submission.md`, "Member counts", 2026-11-18). Initial and continuation pages use the bounded
  task-run batch endpoint, with an offset for older rows. Individually opened
  tasks share the same first-page batch and refresh as Show all. Each expansion fits its header and four measured rows, scrolls independently and
  appends older runs automatically, retaining loaded rows without pagination buttons.
  Hidden Tasks stops listening for history changes and pauses continuation reads; returning resumes them
  with the expanded rows and loaded pages retained.
  Matching task versions and resolved evaluation configurations aggregate in the task history.
  The Trials count and chevron expand sibling trial rows under the same header,
  using the existing four-row viewport. Each child carries its own readable score,
  usage, timing and identity. Details load only for expanded groups in serial
  batches of at most 100 trial IDs, with progress and retry distinct from unavailable
  evidence. A checked missing summary says "Trial details unavailable" and offers
  no trial link or individual grade. Collapse cancels pending detail reads;
  reopening reuses the viewer's cached details.
  Summaries retain aggregate tokens and costs with partial coverage; only actual
  jobs offer deletion, on their first child row for grouped histories and on the
  summary for a single job. Since 2026-11-30 (STA-300) a group's round count, best grade and
  pass@k fold from the outcome parts `runs.byFamily` publishes for the task family,
  or come from `POST /runs/by-tasks` where no replica answers. On every execution
  lane, a public team trial without [public scoring proof](../architectures/run-outcome-classification.md#team-scoring)
  appears individually for readers other than its submitter. It contributes to
  none of those totals for them, even when it shares a job with a qualifying trial.
  The private benchmark's own leaderboard keeps its separate rules. Opening a
  trial expansion still loads remaining pages serially so every child row can be listed. The
  pass@k columns are Harbor's ladder (pass@1, powers of two, pass@n), the same as
  the leaderboards. A run with several configurations, or an unresolved one, has no
  total and shows no pass@k. A regraded trial shows its grade count ("· 2 grades"),
  which includes every judge's grading the viewer may read (Add a judge, 2026-10-23); an
  added judge's grading never lists a run of its own.
  "Scores are still updating" or "may be stale" appears on the REST fallback when the
  family's stored outcomes are queued or their last update failed; a Zero-fed expansion
  shows no such banner, because its rows arrive live. A group is one task version and one
  public configuration digest, the same key the totals use; the digest carries frozen
  sampling and whether the run continued, so neither splits a group on its own. Mixed or unresolved
  configurations stay separate; speed-only load settings and lane counts do not split rounds.
  Skill content identity comes from the public configuration digest; owner-only upload
  metadata does not split groups, and upload labels remain on individual rounds.
  Without IntersectionObserver, a measured short list fills until it can scroll or reaches the end. The Runs tab lists the groups, the in-flight strip
  and every individual run of the members, group children included (unlike a dataset's tab,
  which lists runs outside groups), through `GET /runs?custom_benchmark=`. The strip and
  the individual runs open on the reader's own runs until they clear Only mine
  ([run outcome classification](../architectures/run-outcome-classification.md#result-presentation),
  2026-11-14). A member's
  Runs cell and its expansion count and list the runs of every version of its task, each
  row naming its version (2026-10-12); the Runs tab still lists only the member versions' runs,
  so a member repointed to a newer version takes its older runs out of that tab. An empty benchmark says to fork into it, unless the reader cannot edit it
  (archived or read-only), when it says only "No tasks."; an archived one is
  read-only; an archive that finishes after the reader left does not navigate.
  A repository benchmark also shows its repository and eval set, Import newest commit,
  and each import of that set with Make current, four rows at a time with the rest
  a scroll away; a finished import rereads the members.
  The launcher mounts on first use and is hidden, not unmounted,
  while the order is unsaved or the selection empty, so its settings survive. A
  subset holds at most `MAX_SUBSET_TASKS` (500), the API's cap. The Runs view
  reads no members until Task QA opens, and a same-page `?view=runs&group=` link switches to Runs in
  place (`useUrlView`), remounting only `BenchmarkRuns`, which is keyed by group. Since 2026-12-11
  (STA-792) `BenchmarkRuns` mounts with the view, so a `?view=runs` load starts `runs.list` without
  waiting for the benchmark detail read. A detail read that fails with no cached answer (a refusal
  through `accessFailure`, or a server error) still shows the error and no Runs view.
  Since 2026-11-11 each view tab on this page and the catalog benchmark page is a link to its
  `?view=` (`components/view-tab.tsx`). Each page's views are listed once, in `lib/benchmark-views.ts`,
  which the server route and the client both read. A plain click switches in place and only rewrites the URL,
  with no router navigation, since Next reloads the page when the server answers from another build.
  On a history return, the mounted page takes its tab, run group and Task QA issue from the current URL.
  An absent or unsupported view opens Tasks.
  Since 2027-01-02 (STA-2146) a strip's Left, Right, Home and End keys move focus along its tabs
  (`lib/tabs.ts`), and Enter or Space opens the focused one. Tab reaches the open view's tab, or Tasks when
  that view has no tab, as `?view=prompts` on a benchmark without prompts. After one of those keys the focused
  tab holds the Tab stop, so one Tab or Shift+Tab leaves the strip, and the stop then returns to the selected tab.
  A middle, modified or right click opens the view in a new browser tab. Each tab carries `data-docs-view`, which
  the docs reader clicks to open the view that shows a section it reveals (`okf/architectures/docs-rendering.md`). When a Zero reconnect or a
  withdrawn stored row moves Leaderboard's or Analyze's access boundary, the page shows "Checking
  access…" and keeps Tasks, Prompts and Task QA mounted but hidden until the benchmark re-read
  answers; the actions, fields, notes and repository panel wait too, and a refused re-read removes them. The benchmark launcher keeps its picks (targets, rounds,
  cap, skills, retries, lane and judge) in session storage per user, benchmark and
  launcher (`lib/launch-draft.ts`), so a reload in the same browser tab reopens the form as left; a
  campaign join keeps the setup it joins and stores nothing.
  Member rows offer the same 50, 100, 200 and 500 per-page choices as public benchmarks,
  defaulting to 100 while public pages default to 50. The task count, per-page selector
  and Previous/Next buttons sit above the member table for every reader.
  Changing size returns to the first
  page and keeps the order and selection; Previous, Next and moves use the chosen size.
  The order, the selection (Select every task included) and moves span every page.
  While an archive or a field save is in flight the table and the launcher are held
  with the header. While a launch is in flight the selection and the table are held (the launcher's
  `onLaunchingChange`; the catalog benchmark page holds its selection the same way). The launcher keeps its
  result under the launched selection until the reader's picks next change after the
  launch settles, so a member turning unrunnable mid-launch keeps the result and its link,
  while the next launch submits only the runnable picks.
  While an order save or a launch is pending in the table, it tells the page
  (`onPendingChange`) and the header's `⋯` menu is held with the move, drag and remove
  controls (the grip refuses a drag while the order saves, a launch is pending or an archive
  or delete holds the table); an archive in flight also holds Keep, so nothing a request did not
  carry is shown as kept. Only the save's own outcome ends it; a members refetch
  landing meanwhile does not. A field save or an archive refetches the benchmark
  and the list alone (`refreshFields`), never every member page. Archive is held
  while the order has unsaved edits (`onDirtyChange`), since archiving freezes the
  membership; Edit is not. Run counts move when a run group over the benchmark
  settles, so the page watches its run groups (`useMembersRefreshOnSettle` over
  `useRunGroups`, shared with the Runs tab) and rereads the members once per group
  that settles: one seen going inactive after the page's first answer, or one
  pushed off the first page by newer groups, which is followed on its own query
  until it settles. Groups already settled in that first answer change nothing, since
  the page's own reads hold them; a group settling between those reads and that answer
  leaves its run counts behind until the next settle or reload. A settle also invalidates
  the Run scores GET. During fallback the tab reads again on the
  viewer's runs appearing, finishing or going (`user_runs:`) and when stored scores commit
  (`scores`), so the first score shows from an empty page. Never on a timer, since a reread walks every member page. While a launch is pending,
  member changes wait (no reseed, no empty state) until it settles.
  A saved order re-seeds the table's local order in place, so the launcher and
  the selection survive the save. A membership change under an unsaved order
  keeps the order and says so, unless it holds members and none is left, when it is
  dropped and the table reseeds (an order emptied on purpose is kept). The Tasks
  view stays mounted, hidden, while Runs shows, and the page is keyed by benchmark
  alone (`useUrlView` adopts a `?view=` change in place, as the catalog page does),
  so an unsaved order survives the tab switch and its URL update. Save is checked against the order the edits began
  from, so it is refused (409) rather than dropping a member added since; the
  refusal reads the members again, so the notice shows and Discard adopts them.
  A failed member or benchmark read shows the error with a Retry (`LoadError`):
  in place of the page on a first load, above the cached page on a refetch.
- **Task workbench**: Edit shows on the owner's private task when the workspace's
  `can_edit` is true (the current version), in place of Submit; opening it
  invalidates the cached draft list and the draft's cached workspace, so Hub
  shows a new draft and a resumed one opens at its current revision, and leaving
  the page aborts a pending Edit so it never navigates. A save invalidates the superseded
  version's cached preview, so its Edit does not linger. Its draft shows "Save version" in
  place of Submit, and neither until the base task has loaded (a failed refetch
  keeps the base already read and offers a Retry); while it saves,
  every draft editor is locked, so no edit lands on a revision it did not save,
  and Save version waits while any draft write (instruction, compile; the
  `draftMutationKeys.write` key) is still in flight, checked again at click time
  because the blur that flushes typed text starts its write in the same gesture,
  and while the Harbor editor holds staged operations or a file edit not yet
  compiled (`onStagedChange`), since the redirect after a save would discard
  them. Leaving
  the page mid-save drops the redirect; the saved version still lands in Hub.

## Owned generated tasks

`POST /custom-benchmarks/match` takes exact task versions (`task_id` and a sha256
`digest`, each task id once; a repeat or a malformed digest is a 422 before any read) and names the caller's most recently changed live benchmark whose members are exactly
those versions, in any order, or null. It first refuses (422) a version the caller cannot
see, or one that cannot run now, naming it with its readiness reason (`require_runnable`), so
a pick the browser no longer lists is checked before a run is configured over it. The match
(`find_exact`, sharing `list_owned`'s filter) compares only the newest 100 of the caller's
unarchived benchmarks holding the first asked version (`MATCH_CANDIDATES`); past that an
older exact match is not found and the selection makes a new benchmark. A candidate matches
when it holds every asked version and no other member, read by index probes and a scan that
stops at the first other member, so a superset, a subset, an archived benchmark or another
owner's never does and no benchmark's whole membership is read. The CLI has no selection
run, so it has no caller.

`POST /custom-benchmarks` takes optional `tasks`, up to 1,000 exact versions the caller owns, and creates the benchmark holding them in request order in one transaction: a repeated task, another owner's, or another digest refuses the create (422) and leaves no benchmark. `POST /custom-benchmarks/{benchmark_id}/tasks/append` appends exact owned task IDs in request order under sorted task and benchmark locks. It rejects foreign tasks and archived benchmarks and keeps duplicates once. Skill2Env tasks therefore join an owned benchmark without being forked first. Runtime receipt eligibility remains separate from benchmark membership and publication approval. See [Skill2Env private records](../architectures/skill2env-authoring.md).

## Task QA

The benchmark's owner, or an admin, can discuss selected tasks, terminal runs and ready analyses in the private
benchmark's Task QA tab, after Prompts, when Task QA's launch switch lets them in (Admins only until an admin sets it to Everyone, 2026-11-12). Opening it loads member choices and shows
the chat inline with their loading or retry state; task-based conversation creation waits for that read
instead of freezing an unresolved empty member list. Oversized run evidence stays
staged in a pre-create picker until an explicit selection fits the published limits.
The workspace stays mounted when switching tabs, preserving the
conversation; `?view=qa` opens it directly for them, falls back to Tasks for a user the switch keeps out, and shows a note that Task QA opens for the owner to someone the benchmark is only shared with, and `&issue=<id>` opens it on [a refinement of that issue](../architectures/task-qa.md), which the page drops from the URL once the conversation exists or the caller cancels. On this tab the page masthead shrinks to one line
and the collapsed details band shares the tab strip's right end, so the conversation keeps
the page's height. Selected prompt proposals require
exact-diff approval; comparisons use the existing launcher with fixed model and
judge settings. Public benchmark pages are unchanged. See
[Task QA](../architectures/task-qa.md) for authorization and refusal rules.

The page's first content is drawn without the Analyze or Task QA code. Once that content is on
screen the page asks for both once, in idle time (a tab the address names, at once), so a release
made later does not take a tab from a page left open. A tab whose code cannot be fetched says
"This tab could not be loaded. Reload the page to open it." with Reload
(`web/src/components/lazy-tabs.tsx`). A public benchmark page does the same for Analyze.

## Overall leaderboard

Database-free decision tests cover competition rank ties, pass@k eligibility, per-task
usage means, a judge's counts summed across its trials, and first-version selection for an
any-version task family. Usage decisions add a run with no stored usage, a job-scoped recorded
cost kept whole, a known cost without full trajectory coverage kept partial, and a page with
no root trials reading nothing.
`test_leaderboard_model_group_settings.py` covers a model setup's owner context and edit
authority, its saved families and version token, the editor read's task versions and model
identities, a save's insert, group reuse and delete, and the stored page's reader rule and
Building answer.

Private list/detail reads, leaderboard pages and saved group summaries use the
[shared browser benchmark read client](../architectures/run-outcome-classification.md#browser-benchmark-reads).
Revision, group, partition, sort and offset remain part of each query key. Settings
choices, concurrency tokens and editor drafts are not persisted. Background
score refresh errors retain the last result with its timestamp and a retry action.
When the Standard group summary refuses access, Leaderboard and Analyze retry that
summary before reading scores again.
The leaderboard's Next keeps keyboard focus while the next page loads, because a disabled
button drops focus. It is disabled only once the shown page is the last, and a click made
while a page loads does nothing, so a second press cannot skip a page (STA-140,
`custom-benchmark-leaderboard.tsx`). Where Zero withdraws the stored page or replaces its
client, `pageReadResult` withholds the placeholder rows so no pre-revocation REST result
shows; the loading section then replaces the table, Next unmounts and focus still drops.
STA-140 leaves that route unfixed.
A saved comparison wakes every account that may read the benchmark, on
`benchmark_groups:<benchmark id>` ([ADR-0081](../adrs/adr-0081-benchmark-group-notice-readers.md)).
The owner and current explicit recipients also hear their own notice. Removing a share
wakes its old recipient so a denied read clears the comparison. An Edit-to-View change
wakes the same reader. Standard reloads the benchmark detail to disable its editing
controls, and Model reloads its editable settings. A View grant keeps the reads.
Adding or dropping members or updating their pinned versions wakes all of these, and so
does a reorder that writes any member's ordinal, including closing a gap a task deletion left.
An empty Model setup can then refresh its task count and enable Create model group.
The public and operator views whose explicit grant the detail cannot identify retain
their focus refresh.
A ranked configuration's Details shows its task grades by round with the header and
first four rows visible and scrolls the rest (`FourRowScroll`, 2026-10-19). The shared
`Evidence` component mounts the task-grade status and table only while Details is open,
across a custom benchmark's Standard ranked and incomplete rows, Model groups on custom
benchmarks and datasets, and the model-group editor Preview (Library Standard uses its
separate snapshot table); closing Details removes the task-grade table and its task, trial and
run links again (STA-1303, 2026-12-22). Browser Find therefore does not match closed task
grades, and the page keeps no hidden search index of them; opening Details puts the rows and
links in the page for Find to match. An unavailable task-grade read is announced as an alert;
loading remains a status.

The effort column shows the level that ran (2026-11-09). A configuration stored with
`provider_default` reads the level its run group's own session logs state
(`effective_reasoning_effort`, decided by `effective_effort`; see
[run outcome classification](../architectures/run-outcome-classification.md)), `Mixed (a, b)` when
the digests one row pools differ, and `default effort` when none is known; an explicit request shows
as sent. The Reasoning column sorts by that label, and no published configuration digest includes it
(`public_evaluation_configuration_digest` drops it), so a level landing moves no digest. Rows still
match on `reasoning_effort`, never on the label: a model group saved with
`provider_default` pools the same trials, its editor option reads `medium (not requested)`, its line
in the rules list reads the level its row shows, and saving writes only the three identity fields.
The rounds table, round completion, the public listing's Reasoning column and the judge lines
(`default effort` for a judge that sent none) follow. This relabels Claude Code and Grok Build runs
(level from the log) and Antigravity runs (level from the slug); Codex, OpenCode and Pi default
runs read `default effort`. A page stored before the field parses and shows `default effort` until
the effort backfill rebuilds it.

When Zero is enabled, Leaderboard reads a saved group's stored page through
`leaderboards.readerPage` or `leaderboards.page`. The browser applies one sort
key and an offset. For a split
Zero page, row evidence arrives while its Details panel is open, under the same
coverage-versioned page authorization. When Details opens while the replica is disconnected,
it reads the authorized REST page once. Reconnect returns it to the live part.
Analyze requests the selected evidence through `leaderboards.evidenceParts`
and can use REST when those parts are unavailable. Older pages retain their
inline evidence. Standard Metrics can use
the group and partition on the matching split page to open the board while
that read runs. Access to the board does not authorize the page.
A visible cold Standard or Model group first page that Zero confirms is absent
can wait up to one second for live coverage before reading scores over REST. The
comparison summary's cold first read waits the same way, on the viewer's definition
subject. See [ADR-0049](../adrs/adr-0049-leaderboard-first-read.md).
The page has the order of every sortable column and shows "Calculated <local time>"
from its `computed_at` (hidden for a page scored at read time). The groups summary is read over REST
beside it; the REST page waits on the
summary only when no group is named. A named revision, a sort of two or more keys, a
removed row, a viewer who does not see everything the page covers, or a page while no
replica will answer read over REST; that read answers from the stored page, else scores the
owner's folded totals behind admission: a retained older revision, or a stored page with
damaged evidence parts or an older page schema (STA-125, 2026-11-30; live until STA-156,
2026-12-03). A reader other than the owner, whose scope may be narrower, computes live
(STA-363), and so does an owner with no totals rows yet; a disconnect keeps
the page on screen until Zero reconnects (2026-11-06). A saved group with no stored page yet,
or one whose definition just changed, answers Building and computes nothing until its build
lands (2026-11-07, `okf/architectures/analyze-board.md`). Since STA-125 a page a build replaced between the read's two looks answers Building, and a
named partition the group's last build dropped answers its 404 from the store without computing, even while another run's held score mark is on the group (STA-148, 2026-12-01); a group with no stored page and no build coming, unavailable or never built, scores the folded totals (STA-156). A two-key or unstored-column sort re-reads
it each time the stored row changes; revocation and identity changes drop the
replica result and require a fresh authorized REST read. Background detail reads still
authorize editing. Off-page Metrics, CSV exports, analysis history, public catalogs and
other lists retain their REST reads. The client replica is memory-only; this does not
guarantee instant cold navigation or offline reloads. The
[Zero contract](../architectures/zero-display-sync.md) records the stored-key rule, the
measured cost of one page row and the separate publication/image rollout required before
live use.

<!-- Review finding declined (PR 3077): dated notes are this note's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->


### Leaderboard filters

Custom benchmark and dataset leaderboard GETs accept filters on Standard and Model groups,
including the dataset rounds and snapshot reads. `competitor_kind` selects `all`, `single`,
`team` or `unresolved`. `seat_filters` takes a JSON array of predicates. Each predicate
requires one seat to match every nonempty list it specifies. The lists select seat names
(`seat`), roles (`role`), models (`model`), effective reasoning levels (`reasoning`),
CLIs (`harness`) and values under each `labels` key. Any value in a list matches.
Predicates may match the same seat or different seats.
An empty array applies no seat filter. Within a predicate, empty lists, repeated values
and the order of choices make no difference. Equivalent predicates count once.
REST checks the URL-decoded JSON before parsing it. The limit is 4,096 UTF-8 bytes,
including whitespace and duplicates. Each predicate needs a nonempty list. Across at
most 16 distinct predicates, the limits are 64 nonempty label lists and 128 choices.
A key counts once per predicate and a choice once per field or label list.
Step names, seat choices, label keys and label choices must encode as UTF-8 without NUL.
REST returns 422 on violations. Zero checks the JSON it would send and leaves
these requests to REST.

`min_score` and `max_score` are inclusive. A named `step` uses its own score in place of the
mean, round score or score so far. Bounds drop unscored rows unless `include_unscored=true`.
Malformed predicates, unknown kinds and nonfinite or inverted bounds return 422.
Pages keep the original ranks and count matches before pagination. Standard group totals
exclude incomplete rows. Model group totals include them.
For both group types, a specific kind, a nonempty seat filter or a score bound on
a named step needs a page marked `workflow_enriched: true`. On older owner and
ordinary-reader pages, [Zero shows Building](../architectures/zero-display-sync.md#leaderboard-filters)
until the rebuilt page arrives. REST skips older pages,
including ordinary reader copies, and uses the existing fallback for that viewer.
An overall score bound or a step without bounds can still use an older page.
On the [dataset rounds and snapshot routes](dataset-taxonomy-publication.md), a specific
kind, a nonempty seat filter or a score bound on a named step returns Building while
the header lacks its workflows part or any stored round for the dataset lacks
`workflow_enriched`, even with `include_unscored=true`.

The Leaderboard puts the fields in each Seat filter into one predicate. Add seat filter appends
another predicate up to the REST limit. Remove drops that draft predicate. The controls suggest
values from the workflow descriptor and loaded rows and accept typed values for seats elsewhere on
the board. Group by acts on the loaded page and shows distinct lineup counts. Step selects a named
score without replacing the overall rank. See [Leaderboard filters](../architectures/zero-display-sync.md#leaderboard-filters)
for how the browser handles a late REST response after a step disappears.

### Sorting and group reads

Sorting (2026-10-25): every leaderboard column but Details is a button. A click cycles
it descending, ascending, then off, and each further column joins the order as the
next tie-breaker, with no limit on how many. The order travels as
`leaderboard_sort=column:dir,...` in the URL, as `sort` on the leaderboard read, and in
the stored page's `page_orders` (every column and both directions, built by
`sort_rows`; Zero applies one such order and reads a second key over REST). `leaderboard_sort.order_page` sorts the
matching ranked rows before paging, for legacy and saved groups alike. Values not recorded
sort last either way, and rows equal on every key keep rank order. A tokens,
completion-time or cost sort sums usage for every matching row first. With other
sorts, a live read that requests usage sums it for the page and any separate matching
incomplete rows. An unknown column, a repeated one or a direction other than `asc`/`desc` is refused
(422). Rank stays the mean-score rank. A sort bar above the table lists each key with
its own remove button and Clear sort, and a sort change returns to page 1. Text columns
compare case-blind with digit runs as numbers. Model compares the text its cell shows,
frozen parameters and load settings included, so one model run with different settings
sorts apart. Reasoning has no effort-level order in the data, so it sorts alphabetically. Analyze's rows ignore the sort.

`GET /custom-benchmarks/{id}/leaderboard/groups/summary` reads visible saved group
metadata without scanning eligible trials or computing editor choices and save tokens.
It uses the full settings read's task-family and source-run visibility masking.
Its `opens_group_id` names the group Analyze opens when none is chosen (2026-12-22, STA-1240;
rule in [Analyze board](../architectures/analyze-board.md)). The stored summary answers it from
the rows it already read, and asks the board read's trial and run rules again only of a board that
counts a trial its newer page dropped. For a viewer the live summary answers,
`benchmark_opening_group` reads the listed groups' default boards once, then asks those two rules
(`boards_viewer_reads`) of the first ranked group alone and, only when that one is refused, of all
the others together. A benchmark with one group skips that read and answers null, and so does the
full settings read.
No leaderboard read (settings, groups, groups summary, preview) locks the benchmark row
(2026-11-16), so none waits behind a fork update or save holding it `FOR UPDATE`. A groups or
settings save still takes the row `FOR UPDATE`, so two saves take turns.
`GET` and `PUT /custom-benchmarks/{id}/leaderboard/groups` read and replace saved
groups; `POST /custom-benchmarks/{id}/leaderboard/groups/preview` previews filters.
`GET` and `PUT .../leaderboard/groups/{group_id}/watch` read and turn on or off the analysis of a
saved group's new trials when its runs finish (`okf/architectures/analyze-board.md`, "Watched
groups"); anyone who may edit the benchmark may change it.
A validated legacy group preview uses the same legacy scorer as an ordinary
leaderboard read, preserving its source, task selection and version matching.
Both preview modes score the owner's folded totals (STA-156,
`okf/architectures/analyze-board.md`).
`GET /custom-benchmarks/{id}/leaderboard` accepts `group_id`, `partition_id` and `sort`.
Each saved group is a `leaderboard_groups` row: `kind` is `benchmark`,
`custom_benchmark_id` names the benchmark, `position` is its place in the list, and the
JSONB `definition` holds the validated group with its `task_families`. A benchmark with no
rows projects the unchanged legacy Group 1; a save names at least one group.
Migration `5e1b7c2d9a40` moved the former `custom_benchmarks.leaderboard_groups` lists into
rows and dropped that column. Deleting a benchmark deletes its rows. Services reach the
rows through `group_owners.GroupOwner`. The `PUT` still replaces the whole list under the
benchmark lock: it updates kept rows, adds new ones and deletes the rest. SQL never queries
a definition's fields: it is a validated document stored whole, like the existing
configuration documents.

The database-free settings and group decision tests cover omitted versus empty task
selections, stale saves, visible evidence choices and following current members, a source
group the benchmark does not show refused on save, who may read private source groups, and
group summaries listed without loading their tasks.

The Leaderboard tab has `Grouping: Standard | Model groups`. Choosing a button remembers
it for that viewer and benchmark in the browser's storage, along with the opening audience
and setup ID (`ge.leaderboard-grouping:<user>:<owner kind>:<owner id>`,
`web/src/lib/leaderboard-grouping.ts`). A later visit or reload keeps the choice when that
opening identity is unchanged. A different opening audience or setup ID uses the new default.
An older unscoped choice yields to a successful opening read. The URL neither carries nor overrides the
choice: an old link's `leaderboard_grouping` is ignored, and Back and Forward no longer switch
it. The trade-off of browser storage over a database row: the choice does not follow the
viewer to another browser or device, where the leaderboard opens on the saved setup's default.
With no applicable remembered choice it opens on Model groups once the
benchmark's setup holds a saved group, and on
Standard otherwise. `GET /custom-benchmarks/{id}/leaderboard/model-groups/default` answers
which (`audience` `custom`, or null for Standard) and names the saved setup (`settings_ids`,
empty with no setup, so the panel subscribes to its stored page at once) with indexed reads under the benchmark's
read access, skipping the settings read's task, harness and model scans (on production
2026-11-01: 14–31 ms against 0.51–0.79 s on a 258-task benchmark).
`useOpeningAudience` keeps the initial answer for that mounted view, viewer and owner.
Another mount can request it again. A failed read uses the remembered choice, or
Standard when there is none. A switch during the read takes effect immediately and
is saved with the opening identity if the read succeeds while the view stays open.
After a failure or an early exit the choice remains unscoped. Standard's
comparison groups, URLs, ranks, sorts and evidence keep their existing behavior.

Both Standard's saved groups and Model groups compare only current members' task families
(`visible_benchmark_group_tasks` and `without_removed_members` in
`services/leaderboard_groups.py`, `_families` in `services/leaderboard_model_groups.py`;
2026-11-05). The task picker offers a member, or another version of a member's family that
ran in one of the benchmark's run groups, in the benchmark's member order, never a task
removed from the benchmark. A saved
group or setup that still names a removed member's family drops it when read, on every
lane, so its runs stop counting and its rows show nothing for it; a member change marks
those pages, and the worker rebuilds them. A save made while a member is out stores what the
editor shows, so re-adding that member later does not select it in that group or setup. A
group whose every task left reads as
unavailable, as one naming a member the viewer cannot see does. Before this, a removed
member that had run stayed selectable through its runs: RandomBench's setup kept four after
they left, and one, `algotune-lyapunov-stability-fork`, whose grader wrote speedups up to
905 as `reward`, lifted three rows' means to 4.01, 1.87 and 1.01.

A pass over many saved groups (`read_groups`, a member change's marks through
`_groups_compared`) reads each group's stored definition by its `group_id` (`saved_definitions`) and hands each
group only the task rows it lists (`group_rows`), so its work grows with groups plus rows.
Before this (2026-11-26), each group scanned every stored definition and every row.

Model groups saves a separate shared task-family list and ordered named groups. On a custom
benchmark, a save that selects every task the editor is offered stores `follows_members` in the definition
(`validate_model_settings`, 2026-11-08), and each member added later joins every group, so its
rows show as unfinished until that task is run. A reader who cannot see a new member does not
get it and reads the setup live, because a stored page is served only to a reader who sees
everything it covers. A saved task the reader cannot see still refuses the setup. A narrower
selection, and any Library dataset's setup, stays the fixed list the editor saved. A member that
later leaves drops out either way. A custom benchmark's save token moves with the tasks on offer
(`_version`), so an editor opened before a member change gets a conflict on save instead of
quietly changing whether the setup follows. Standard groups are unchanged.
Each group names one exact provider/model/reasoning identity, an inclusive task-version
range and allowed harness versions. Matching runs contribute across days and allowed
versions; new versions outside the saved boundaries remain excluded. Each group appears
once, including groups with no eligible attempts, whose row names the whole allowed
harness and version set, marked `Mixed (...)` when it holds more than one. Only a row with a
complete balanced round receives a rank. A row with attempts but no complete round is
unfinished (`unfinished: true`): it takes no rank (the Rank cell shows "—"), follows the ranked
rows, and shows its mean, tokens, completion time and cost over the attempts so far in a
lighter font with no other label. This holds on Standard (its `In progress · unranked` list,
kept in coverage order) and Model groups alike; in the Model groups table a column sort
places it by its value. Its pass@1 shows where the
row carries one: Model groups and a saved comparison; Standard's overall and revision pages ask
no pass@1 (below), so their unfinished rows show none. Details retains each
attempt's executed version, original configuration and retry/regrade evidence.
On Standard, the group bar of a custom benchmark's Leaderboard and of Analyze offers `Create
model group` beside `Create group` (2026-12-22); ADR-0063 states who is offered it and when a
draft opens. Standard view reads neither the setup summary nor the editor's choices for it. A
dataset's Leaderboard and its SE Analyze have no group bar.
Leaderboard and Analyze share `ModelGroupControls`. Each tab supplies its own summary and
score rows. Opening an editor loads the current model choices and save token. Once they arrive, the editor's section scrolls into view once (`scroll-mt-24` sets its margin); typing, a list refresh and newer settings do not scroll it again, while opening, replacing an open draft and Reload each remount it and scroll once. Saving
refreshes the setup, its existing Analyze board and the custom benchmark's Task QA choices.
In the Model groups view, setup sits behind one `Manage model groups` button that shows the
group count. Its panel holds the explanation, the shared-task count, `Create model group`,
`Edit shared tasks` and each group's rules with Edit and Duplicate. It starts closed when the
setup has groups, and open when it has none or its saved tasks are unavailable (so the alert's
`Edit shared tasks` is in view); it stays open, with the button disabled, while an editor is open. The unavailable-tasks alert, the no-visible-task-families status
and the settings load error stay outside it. Custom benchmarks and dataset cards (`Yours`
and `Public`) share this component, and a viewer who cannot edit sees the same panel with
its actions disabled.
Model-group task-version bounds range from 1 through 2,147,483,647, matching the
database version type; larger bounds return 422 before scoring or persistence.
The dedicated response decoder requires each group's UUID and name in both ranked
and incomplete rows; Standard's row schema carries no model-group identity fields.
Saved model-group, settings and task ids also validate as UUIDs when settings load
or save; the first unsaved setup may have a null settings id.
Empty groups carry no judge history; the Model groups decoder accepts that empty
history while Standard and community score rows keep their required-judge validation.

`GET /custom-benchmarks/{id}/leaderboard/model-groups` returns the groups in one globally
ranked and sorted page. The Leaderboard tab asks for 50 groups at a time. Analyze, and Task
QA when it finishes a hand-over, read every group: they ask for 500, the API's largest page,
and follow `total` through the later pages (2026-12-23, STA-1034). Before STA-1605 (2026-12-25),
browsers without `URLSearchParams.size` (Safari 16.4, Chrome 111) sent none of these `limit`,
`offset` or `kind` parameters: `route()` in `web/src/data/leaderboard-model-groups.ts` tested
`.size` and dropped the whole query. It tests the built string now.
`GET` and `PUT` below `/settings` read and replace their shared
setup with an optimistic save token; `POST /preview` scores an unsaved setup. The separate
`leaderboard_model_settings` and `leaderboard_model_groups` tables keep these writes out
of Standard's group catalog. Existing benchmark edit permissions and archive rules apply.
Settings and ordered group definitions are read in one statement, so concurrent
replacements cannot combine two saved revisions.
First saves serialize on the database owner/audience lock; a request whose initial
definition token became outdated after the winner committed returns 409.
A revoked reader's next REST request returns 404. Reading a dirty saved page requests its
owner rebuild, so a failed preparation recovers through the REST fallback. Each reader's
scores use their own visibility rules: the setup's stored page is served only to a reader
who may see every trial, run and task it covers, including public history as described below. A narrower reader is scored live
(`okf/architectures/analyze-board.md`), so a share or run-privacy change is right on the
next read.
**Model groups for ordinary readers (STA-880, 2026-12-17).** On a custom benchmark's
`GET .../leaderboard/model-groups`, a signed-in reader who is not the owner or an admin, is
outside the benchmark's organization, has the benchmark published and live or shared with them,
and, unless the benchmark is published and live, holds on it no private or unapproved run group,
owner-only trial, private-configuration job or task version the ordinary audience lacks, is
served the page stored for ordinary readers while it is current (`reader_stored_page` in
`ordinary_reader.py`, called by `_stored_model_page`). A live published benchmark scores
every account on the shared scope, so the check on a reader's own rows is skipped
(`reader_stored_page`). Every other reader keeps the owner's stored page, the live read
or Building, and so does a reader whose stored page is absent or not current (this read never
answers Building itself); each miss logs
`leaderboard_reader_miss reason=<operator|no_grant|organization|extra|stored>` with no account
or benchmark id, and each read then logs which stored page answered it, or why none did
(`leaderboard_store_read answer=`, [Analyze boards](../architectures/analyze-board.md)).
The Standard reader path is described under its saved-group GET below.
**Public history (STA-1292, 2026-12-22).** The REST check for the owner’s stored Model
and Standard pages and the Standard summary accepts earlier versions under the
[Analyze history rule](../architectures/analyze-board.md#reading-a-board). It still checks
the trials, named runs and any extra runs. Zero still requires task keys for its page grant.
**Complete this round (2026-11-03).** A private leaderboard offers the public card's
"Closest incomplete round" panel (`web/src/components/round-completion.tsx`), for the rounds
of the view it shows. Standard puts it under `In progress · unranked`, on the current revision
only (a historical revision shows none), and Model groups puts it under the table, on this
benchmark and on dataset cards (`Yours` and `Public`) alike. A row's round is offered while
some but not all of its tasks cover it: round 1 for a row with no complete round, else the
round after its last complete one. Rounds are ordered by coverage, most first. Since 2026-11-27
a round whose confirm is open, or whose launch is running or has a result, keeps its place until
Cancel or Done when a re-read reorders the rounds (`useHeldRound` in `RowRoundProgress`, as on
the public card); a refused or failed launch keeps its reason, with Done beside it. A row round is
found by its target (`incompleteRowRounds` keys it by `JSON.stringify(target)`) and its missing
tasks are read by that target, so a reorder does not change which round they read. The pager releases the round, and so
does a switch of the Model groups audience or the Standard group or partition, which remounts
the panel (keyed by audience, or by the page's `group_id` and `partition_id`). The panel is
built from the page already loaded. Its missing-task list (with contributors and routes) is
read from `GET .../round-gap` only when the list opens, so a panel at rest makes no read.
Standard and Model group round gaps and successful completion previews carry the matched
row's public `competitor_kind` and `team` when present, preserving its lineup label.
`Complete this round` calls
`GET /custom-benchmarks/{id}/leaderboard/completion?configuration_id=&round_number=`
(with the page's `group_id`/`partition_id`), or
`GET /{custom-benchmarks|datasets}/{id}/leaderboard/model-groups/completion?model_group_id=&round_number=`
(`kind` names a dataset audience). Each completion GET that reaches
`completion_preview` logs `completion_outcome` and its stored-page, fold/live gap,
`_source_job` and `_agent_credential` stage times on `api_request` (2026-12-16;
`okf/architectures/gcp-control-plane.md`). The Standard route finds the row and its round in the
saved group's stored page when that page is built and settled for the caller (2026-11-27,
`private_round_gap`; "Round completion on a Standard saved group" in
`okf/architectures/analyze-board.md`), and otherwise scores the view anew: the owner from
the folded totals while the board and its scores are settled, else live (STA-156b). The model-group
routes (`model_group_round_gap`, on a benchmark and a dataset alike) read the setup's stored
model page (`_model_gap_page` through `_stored_model_page`, with `task_keys` from
`setup_families`) while it is settled for the caller (2026-11-28), and score the setup anew
when it is unbuilt, building, updating, stale, refused to the caller, or scored over
a different task count or evidence key set than the caller's current families: the benchmark's
owner or a dataset reader from the folded totals while nothing is updating, stale, queued or
failed, else live, and a benchmark's other readers live (STA-156b,
`services/round_completion.py`). A Codex or Grok sign-in remains selectable after its access token
expires; submission refreshes it and refuses an expired token that cannot be renewed.
On every lane, a round missing a task the caller cannot read, as a member of the benchmark's
organization may be, is a default 409 on these routes and `round-gap` that does not name the task (`_row_gap`).
It then plans the way the public completion does: it replays the
newest replayable run among the row's stored config digests on the caller's own credentials,
preferring one graded by a judge the round shows when the caller keeps its judge, and run on
the credential route the round shows (the digest leaves both out; the preference stays inside
the best funding tier the caller has), passing over a run whose skill overlay the caller has no copy of (so a pooled row can
replay a plain run it also pools; with none left it refuses as an overlay to upload) and over another user's owner-only job, including an owner-only skill overlay (`job_evidence_allowed`).
Another user's owner-only trials are also left out of source choice, the replay document and the retired-lane message (`trial_evidence_allowed`), on `GET /custom-benchmarks/{id}/leaderboard/completion` and `GET /{custom-benchmarks|datasets}/{id}/leaderboard/model-groups/completion`, for Docker, GKE, GCP Batch and a retired lane alike. It
handles the judge and regrades alike (a private round regrades only a trial one of this
benchmark's run groups ran, since only those count on its leaderboard), and answers within 30 seconds
(`routers/round_completion_http.py`). It leaves out a task the caller's own
completion is still running when that completion fills this row (`_launches_round_model`).
On Docker, GKE and GCP Batch, when a retained trial records an agent-phase failure,
round completion plans a new agent run instead of regrading that output, even if the
agent recorded a result. It also reruns when a source-only replacement's original
agent outcome is missing, ambiguous or failed, as retry-grading would refuse it.
For an exact row its stored launch names the round's CLI, `provider/model`, CLI version and
options, and its job's skill overlay digest is the row's (continuation is each task's own, so it is not compared). A pooled
row merges every option but reasoning effort, so there the launch needs the round's
`provider/model` and effort on a CLI and version the group admits, and a comparison group's
model list for that version must include the model (a launch naming no effort holds); a
pooled row also holds a family whose other member a running completion is on when that
member is inside the group's task-version range, since the row counts only those. Another model's row, or an exact row at another CLI version,
still plans those tasks; this holds for public dataset rounds too. No plan names
continuation, on any row kind, so each missing task keeps its own setting
(`_replayed_launch`, 2026-11-12). Every row kind plans every missing task: one setup
is one row whether a task continued and however its image was made
(`ROUND_EXCLUDED_PATHS`, 2026-11-12), so no task's trial can land in another row of the
same setup, on every lane. The plan opens no task bundle. The plan launches over this
benchmark (`custom_benchmark_id`) or the dataset, for each missing task's current member: the
scored task itself, else its family's newest member, preferring one the group's task-version
range admits when a benchmark holds several versions of one family. That lookup reads only
members visible to the caller (`visible_to`), so a share reader's missing-task list and plan
never name a member hidden from them, such as an unapproved skill2env task. When the round
misses such a member, another version stands in for it only on a board that counts any
version. A board of exact versions would never count that run, so it refuses the round with a
409, whichever lane the run would take (`_row_gap`, 2026-12-08).
The model, reasoning, harness and options stay locked; the judge may change, and since
2026-11-11 so may the agent's credential (`agent_credential_id`, on both routes, as on the
public completion). A saved CLI API proxy for that provider can fill a round
on its CLI. The judge has its own credential. A round recorded at the CLI's default replays with no level. A replay
pins the round's stored CLI version when it is a bare version (`_replay_version`); a round
stored with captured warning text, or with no version, is refused with a reason that quotes
the stored text's last line and names the repair (since 2026-11-13, issue 1569), on every row
kind, harness and execution lane, because a replay is ingested under the bare version and
would fill another round. The same refusal covers a regrade-only plan. One production round
(OpenHands, measured 2026-11-13) is stored that way and stays refused until its rows are
repaired. An exact
Standard row keeps its CLI version. A pooled row (a model group, or a saved comparison
that pools across runs) lists the versions its group admits for the source run's harness,
newest release first (`harness_versions`), pre-set to the source run's (`harness_version`),
and the confirm's `CLI version` select re-plans on another one. A comparison group's version
whose model list (`harness_models`) leaves out the round's model is not offered, since its
run would be "Model not allowed"; a version with no list admits every model. A refused pick,
Cancel, and each new `Complete this round` click return the plan to the default version (so a
version the group stopped admitting cannot stick); a refusal that only asks for another judge
keeps the pick. Since 2026-11-28 a failed plan read is the one exception: the same action's
retry keeps the version and credential it was sent with, so a 503 costs no pick, and Done,
Cancel or the other action still returns the plan to the defaults. The cap follows each re-plan's default until the caller
types one, so a new judge's subscription cap is not posted as none, and only the newest
re-plan's answer shows. These are refused with 409 by default (or a normal refusal result
when the completion GET opts in, as described in [Complete this round](dataset-taxonomy-publication.md))
and the reason, never planned:
- a caller `POST /run-groups` would refuse on this benchmark: a view-only share, or an
  archived or deleting benchmark (`require_launchable`); the page hides `Complete this round`
  from such a reader (`canEdit`) and still shows the round's progress and missing tasks;
- a comparison that counts only chosen runs (`run_group_ids`), or that keeps task versions
  separate, where a new run forms its own partition;
- a missing task whose current version is outside the group's `task_version_from..to`,
  named with its version;
- a task no longer in the benchmark;
- a round that moved, or a CLI version the group does not admit.
The campaign hold check runs on both sources: a private benchmark has no campaign, and a live campaign on a published one holds the tasks it claimed out of that benchmark's round completion (`TaskSource.campaigns`). On a published benchmark a Standard row's round and, since #1585 (2026-11-06), a model group's round also offer Convert to Campaign (`canConvert`: published and launchable, passed to both leaderboards), which carries over only trials of the benchmark's run groups every reader sees (not private, and holding no generated task awaiting review) ([campaigns](../architectures/campaigns.md)).
The idempotency key adds the owner and row, so equal task sets on two benchmarks never
share a group. A historical revision's rows and Standard ranked rows past the first page are
not offered.

Preview and save requests reject unknown fields in the setup and each group, and group
names must be unique within a setup, compared trimmed and case-insensitively. Duplicate
group opens its draft on an unused name within the 200-character limit.
An empty group list and future identity and version allowlists remain valid.
Settings version lookups and model comparisons reuse one bound task-family relation.
The editor accepts exact future identities and harness versions before any runs exist.
Missing-reasoning identities remain unranked under the existing nonempty-string
trial admission contract; this mode does not broaden Standard's admission rules.
Shared setups and ordered groups survive deletion of their preparer. Only personal
dataset setups follow their creator's lifetime; deleting a parent still removes its setup.
Public preparation uses community evidence without an account; benchmark preparation
always uses the benchmark's current owner, whoever saved the setup. Each setup's page and
board are stored in `analyze_model_stats` and read through Zero like Standard's group pages
(`okf/architectures/analyze-board.md`, "Model-group leaderboard refresh").
Migration `f34c1d9e7a62` follows the repository-import migration `e41c7d2a9b03`, keeping one head.
Model-group navigation, sorting and caches are separate from Standard and Analyze.
An unavailable saved model-group task scope returns 409 while its benchmark still
exists; the editor can select visible tasks without purging Standard's cached results.
Saved-scope unavailability or a model-page 409 clears dedicated page snapshots and
old preview generations, including cached sort/history views; a newly authorized
repair preview remains available.
Finishing a save from a closed editor refreshes its saved owner's data without closing
a newer draft, on custom benchmarks and either dataset audience.
A successful saved-page evidence refresh clears displayed previews and rejects older
in-flight preview responses even when task choices and settings are unchanged. Unsaved
rules remain editable; ordinary failed refreshes retain the last known preview.
Standard and Model groups use the shared named evidence, task-visibility and
configuration-projection APIs in `leaderboard_groups` without separate scoring rules.

Saved comparison groups are named, owner-scoped settings on the benchmark, selected
from a dropdown and carried in `leaderboard_group` and `leaderboard_partition` URL
parameters and query-cache identities. Create, rename, edit and duplicate operate
on a settings snapshot; saving detects concurrent edits, and archived benchmarks
are read-only. Group names share the benchmark name limit of 200 characters and
are unique ignoring case so the dropdown is unambiguous. Settings responses, like
leaderboard responses, have no size limit and a write is never refused on size (L3
removed the 8 MiB check). The initial Group 1 preserves the legacy task-source settings and
scores until customized; the existing settings and revision endpoints still work.
Leaderboard, Analyze Metrics, GE Analyze and Task QA use this same saved-group
catalog. Active group and partition preferences persist per user and benchmark;
explicit links override them, and mounted screens observe navigation and storage
changes. A Task QA group change stages a new selection for Apply without rewriting
the chat's retained evidence, and group saves invalidate its cached inventory.
Back restores the previous group even when that history entry omitted its group
parameter, and Forward restores an explicit clear to the default. Workflow and
sort changes carry the current implicit group and partition into the new entry
and save them on the entry being left. A later shared
choice or fresh mount uses the latest preference rather than that entry marker. History
restoration never rewrites the shared preference; unrelated storage keys and Analyze
URL cleanup preserve the entry snapshot. Each shared group
transition resets historical revision and page, including returning to a previous group.
Task QA refetches missing externally created groups before staging; changed inventory
labels an existing draft retained evidence until Update from group is chosen.
Both Analyze workspaces hand their selected rows/runs to private Task QA, with no baseline (2026-11-03: nothing read it, and the first ticked row became one silently). Under Model groups the rows are the saved model groups (`group:<id>`) and the handoff names the grouping instead of a Standard group; GE Analyze on a private benchmark lists the same rows and shows the same Grouping switch as Metrics. A public dataset keeps its baseline for Compare GE Analyze reports.
New chats use exact eligible graded attempts, including attempts outside complete rounds;
retained chats expose Update from Analyze without replacing evidence automatically.
The server resolves canonical row membership and refuses revision or attempt drift.
Off-page unresolved selections remain selected and block handoff until resolved.
Initial links and browser history restore both the selected group and partition.
The REST fallback's first score read and display wait for initial URL restoration and for group
metadata to settle, including when default-group scores are cached. A metadata
failure still permits the restored group/partition request, or the legacy view
when no group is selected.
A failed partition lookup offers Show available partitions, clearing the partition
from state and the URL while keeping the selected group. If a saved group was
removed, or a link names one the viewer cannot see, the group bar says the linked group
is not available and offers Show available groups, which clears both group and partition
URL parameters and loads the first remaining group; public benchmarks' bars do the same.
The group selector reads the summary; create, edit and duplicate fetch full choices
and a fresh save token on demand. Their query caches remain scoped to user and benchmark.
Saving refreshes the group list and its concurrency token through their shared
leaderboard query prefix, so a second edit uses the newly saved version.
`test_leaderboard_group_config.py` covers saved-group reads, writes, choices and
revision vectors with mocked sessions; it compiles exclusion SQL without executing it.
The group editor's Hide group settings / Show group settings toggle keeps the
whole draft mounted, including task and harness selections, version ranges,
search and preview. Hiding neither saves nor discards edits; the leaderboard
continues to show the saved comparison until Save group and recalculate succeeds.
Cancel discards the draft, and a new edit starts from saved settings.
The web client passes revision, page offset, cancellation signal, group and
partition together as named request options.

Saved groups retain a server-derived org/name identity beside each selected UUID
in their JSONB settings. Removing an unlaunched representative task version leaves
the comparison readable and editable when another authorized version remains.
Only visible task choices supply that identity on save; client family metadata is
ignored, and a family with no visible version still makes the group unavailable.
Current membership and historical slot choices both apply the shared task visibility
predicate; revoking a share cannot keep a family selectable solely through old slots.
The API declares fixed response models for task-family choices and legacy run choices.
Run eligible-attempt totals and empty-run exclusions summarize evidence in one pass,
then use per-run count or membership lookups rather than rescan it for each run.

The editor defines groups by task families, a fixed inclusive numeric version
range for every task, and allowed harness/version pairs. All matching runs
contribute automatically, including future eligible runs. Editing an older group
clears its explicit run filter on save; the existing API run fields remain for
compatibility. Duplication can retain harness versions already persisted in visible,
available groups after their graded evidence is removed; arbitrary new values
remain refused. New runs contribute only when their values
match those selections; new task versions outside the saved range stay excluded.
Task-version Separate creates independent leaderboard partitions; Combine pools
allowed task versions. Allowed harnesses and harness versions always contribute to
the same comparison. Old saved or submitted harness split flags normalize to
Combine when read, previewed or saved, without changing retained evidence. An old
harness partition link returns 404 and the page offers Show available partitions
while retaining the group. A single partition shows task/run coverage as text; only
multiple task-version partitions show a selector. Task-version partitions preserve
each run's full selected version/digest
set, using retained membership proof for partial launches and execution overrides
for drafts. Each family retains every selected version/digest pair in canonical
order; an executed slot replaces only its matching task ID's snapshot digest.
Thus a run containing v1 and v2 stays separate from a v2-only revision set.
Each explicit group's rows aggregate by model provider, model name and reasoning
setting. Sampling, quantization, load settings, harness options, credentials and
execution environment do not split those rows. The group's selected task and
harness values define which evidence can contribute. The editor has no harness
separation controls. Untouched legacy comparisons retain their existing scoring.

A group may also list, per allowed harness version, the `[model_provider,
model_name]` pairs it counts (`harness_models`). A version with no list counts every
model, including models first run there later. A listed model counts at every
reasoning effort. The editor offers All models or the pairs that ran on that version
(`harness_models` in the groups read, built by `observed_harness_choices` for custom
benchmarks and public datasets alike). A save refuses an empty list, or a pair neither
observed on that version nor named by a saved group (422). It drops a list for a
version the group no longer allows and stores a repeated pair once. An empty
`harness_models` is left out of every dump, so groups saved before it keep their
definition, settings-token and board-revision digests. An unavailable group reads
back with its model lists blanked, as its harness versions are.

Preview reports resulting partitions, contributing runs, task coverage and exclusion
counts before saving. Every lane uses the existing graded-evidence eligibility and
retry-root deduplication; each partition ranks only balanced complete rounds with
the existing fractional mean and Harbor pass@k estimator, shared with legacy
comparisons through `leaderboard_scoring.py`. Explicit groups and Model groups also show
pass@1 once a task has an attempt, using Harbor's estimator at k=1 over every kept attempt:
the mean over tasks of each task's solved fraction (the pass dimension, `reward >= 1` by default). Higher k values keep Harbor's eligibility
rule plus k equal to the fewest attempts any selected task has, in groups and legacy comparisons alike.
Public leaderboard, Run scores and
both private scorers share the unchanged public configuration/judge mapper in
`leaderboard_serialization.py`; shared scoring does not import a dataset mapper.
Snapshot reconstruction and row
partition projection remain separate from that scoring. Details retain public
original configuration variants and each executed task ID, version, digest and
trial. Mixed harness and quantization fields say Mixed; differing agent-option
values also say Mixed. Varying sampling or load maps are omitted from the summary,
and the page directs readers to each original configuration.
The public configuration digest covers the displayed public settings, including
Mixed labels; the separate configuration ID retains the full projected identity.
Private execution differences retain original configuration IDs without splitting
the model and reasoning row or exposing private fields.
Unavailable saved task families or private source runs are masked and the comparison
is refused instead of shrinking its required task set or disclosing private IDs.
Group edits never change task membership, launches, grades, trials or retained files.


The Leaderboard tab, second after Tasks since 2026-10-20 (then Runs, Analyze, Run scores,
Prompts and Task QA), uses the stored Zero page when ready, otherwise
`GET /custom-benchmarks/{id}/leaderboard`.
It pools the owner's eligible task attempts across launches, including subsets,
for the selected tasks under an identical evaluation configuration. Exact-version
matching is the default; Any version combines published versions with the same
namespace and task name, including their executed draft revisions. Each evidence
row retains the actual task ID and digest. Changing unrelated membership does not discard reusable attempts.
The snapshot ignores task display order but includes each task id and exact content
digest. New launches store full membership once per benchmark and digest in
`benchmark_membership_snapshots`; `run_groups.benchmark_snapshot_digest` references it,
with executed revision overrides applied before hashing. `TaskSelection` names
the frozen source digest, selected tasks, total membership and snapshot. Repeated launches and
changes to display order reuse the same document. New revisions share an atomic
per-owner retention quota of 256 MiB of uncompressed JSON and 10,000 snapshots
across all owned benchmarks. Existing revisions remain reusable at the quota;
new revisions are refused explicitly before submission commits, on every execution
lane. Deleting a benchmark releases its snapshots. Stored computed byte counts
avoid decoding retained documents for quota accounting. The writer and reader share
`snapshot_digest` for this identity. Historical membership is reconstructed
only when the stored source digest matches current membership or a retained full
launch, using typed run-group task slots collected by `_snapshot_evidence`; visible
unresolved groups remain available in Run scores. Owner-only groups are excluded
before snapshot reconstruction, so their historical membership and unresolved IDs
are not disclosed to peer admins. Scoring applies the same trial/job privacy predicate
as Run scores before cross-launch ranking or evidence serialization.

Leaderboard settings use `GET`/`PUT /custom-benchmarks/{id}/leaderboard/settings`.
The task source is current benchmark membership or one visible run group. Group
choices use its launched slots and executed draft revision overrides, including
tasks no longer in current benchmark membership. Choosing a group sets the required
tasks, not the contributing runs: matching attempts across launches remain eligible.
Null `custom_benchmarks.leaderboard_task_ids` includes all tasks in that source; an
explicit selection includes only its remaining members. Current-membership settings
omit removed IDs while the version token covers the stored selection. Removing members recalculates scores;
adding members expands only all-current mode. An empty intersection stays empty.
The owner or an admin can edit live benchmarks; archived settings are read-only.
The save token covers current membership, saved-source task versions, source,
matching mode and saved selection. A separate source token protects the chosen
group between preview and save. Saves lock both previous and selected visible
source groups and their existing draft-override rows before validation until commit.
This serializes task removal and unpublished-draft deletion without locking draft
rows; a deletion that wins first causes the old settings or source token to fail.
Unrelated new launches do not invalidate edits;
changed source versions or saved settings return
409. Invalid, empty or duplicate explicit selections return 422; the write schema places no
item cap on `task_ids`, relying on `write_settings` subset validation instead. Saving retains the
previous and new nonempty task sets under existing snapshot quotas, without creating
runs or changing benchmark membership. Saving updates the benchmark modification
timestamp. All task reads share one cumulative budget. Historical selections retain
the matching mode: Any version stores `*` followed by a canonical JSON array of
namespace and name, so deleting a selected version does not erase its family.
Legacy `*` entries resolve through their task row; execution snapshots retain exact digests. Duplicate published
versions of one namespace/name count as one task in Any version mode. A selected
group, explicit subset or retained comparison can use proven task-slot attempts
even when a legacy group has no full benchmark snapshot. It does not infer a full
historical membership from that group. Historical selections remain available.
Historical lists load only digests and task counts; full member documents are read
only for run evidence or the requested revision. On a private benchmark, history and
direct historical reads list a snapshot that a run group references or that names
comparison sources only through a group the viewer's leaderboard counts, apart from the
owner exception below (`counted_private_group`, the run scope's rule, since 2026-12-17):
a run group launched on it, or one of its comparison sources. A save from current
membership (`independent_comparison`), and a launch snapshot whose run groups were all
deleted, stay listed for every reader (`unpinned`). On the legacy Leaderboard, live
and stored, a sharee or organization member gets no revision from another account's draft,
unapproved or owner-only group, an organization member none from a closed group, and the
owner none from another account's draft. An admin still loses only other accounts'
owner-only groups. The ordinary readers' stored page, built with no account, uses
`shared_group(None, benchmark_id=...)`, the scope of its own runs.
Comparison snapshots also retain their source group IDs, so saving a subset or
Any version selection cannot expose a hidden group through revision metadata.
An explicit `independent_comparison` flag records current-membership saves, even
when they reuse a full-launch snapshot; new launches default it to false.
An identical comparison independently saved from current membership remains
readable when reused by a private group, in either save order; its content digest
identifies task rules, not a run. Group IDs and private evidence remain filtered.
The benchmark owner retains access to comparison snapshots after source deletion;
peer admins still need a visible source reference. That owner exception (every
comparison snapshot, `owner_comparison`) reaches other readers on one lane: REST serves
the owner's stored legacy Leaderboard page to a reader whose run scope equals the owner's
(`viewer_may_read_stored_page`), so the reader sees the digest and task count of a
comparison none of whose sources is in that scope, a deleted source for one, which the
reader's live page hides. Settings hide an unreadable saved
source ID and require choosing a replacement. All-current mode may save an empty task set.
Settings reads/writes have no deadline (since 2026-10-27);
task choices use the same SQL reads. Settings list group headers and counts,
loading tasks only for the saved source and the group requested with
`source_group_id`. PUT rechecks that group against `source_version`. A deleted or
unreadable saved source returns an explicit unavailable-source flag, empty current
scores and readable historical revision choices. Archived benchmarks can navigate
history without editing their settings.
The checklist supports search and bounded keyboard scrolling. Save cancels stale
score requests, returns to Current and recalculates; failed saves keep edits visible.
Background score or settings errors retain the open editor, its edits and its version token.
An explicit settings reload replaces edits only after a successful read, while
the requesting editor remains open; closing or replacing it discards pending reloads.

The current selected revision opens by default; historical revisions remain selectable.
Choosing Current uses the saved source and version mode, and an out-of-range page keeps
its Previous action. A run group seen settling after the page's first answer cancels
in-flight member and score reads before refreshing them.
An empty or unknown revision maps to 404; other aggregation errors remain failures.
Leaderboard reads have no deadline (until 2026-10-27 a ten-second one returned 503 with
Retry-After: 1). Round completion keeps its 30-second deadline, which answers 503 with
Retry-After: 1 also when the read's clean-up fails after it fired (a rollback in the
pool's ping, 2026-12-24); the API then logs that error's type.
A saved group's read (`group_id` named, no `revision`) answers from the page its last
board refresh stored (`analyze_group_stats.page`, see `analyze-board.md`): one row read
plus the viewer check, sorted and cut in Python with `sort_rows`, so it no longer waits
on the six evidence scans of the live read (2026-10-27: on production 3 of 36 live reads
returned 503 and the median was 2.1 s, all inside `UPDATE job_submissions` stalls). The
owner gets the stored page, with `computed_at` set. So does a viewer who reads every
trial and task it covers and sees exactly the runs the owner's page was built from
(every run it names in any partition, and none the owner does not see). A named `revision`, the unsaved-group preview, a
partition or group with no stored page yet, and the legacy read with `group_id` omitted score
the owner's folded totals (STA-156), with no `computed_at`; anyone else gets the live
computation (STA-363); nobody is refused. `scores_updating` and `scores_stale` are read when the
page is read, and `scores_updating` stays on until the rebuild has stored the new scores
(a queued change or a stale mark on the board, held in the stored row by triggers, so a Zero-served page shows it too). A stored page is not recalculated per viewer, so a viewer who sees a run the owner does
not (their own owner-only or draft run), or cannot see a run the page names in another
partition, reads live instead. A group edit marks its board `definition`: the leaderboard reads live
(`computed_at` absent) until the rebuild stores the new page, so the old selection is never
served, and the board keeps its old document for Analyze labelled updating. A read that sees
any mark starts the owner's rebuild (`okf/architectures/analyze-board.md`). Since 2026-10-21 (stored scores L3) private leaderboard,
comparison-group and settings reads have no row, byte, membership-cell or response-size
cap and never return the capacity 503. Eligibility, lineage and usage come from stored
outcomes (`okf/architectures/run-outcome-classification.md`, Stored outcomes).
`score_samples` in `leaderboard_scoring.py` counts rounds, means, coverage and per-task
full marks in SQL; only Harbor's pass@k estimator runs in Python. Since STA-1290
(2026-12-22) one statement also counts each configuration's kept samples per judge:
windows over `(config_key, judge)` sit in an outer select over the scoring select, so
the mean's own sort is unchanged, and a group of equal JSON judges is named by its
earliest sample by `(sample_rank, match_order)`. The second read that grouped the
same evidence by judge is gone. Task QA keeps its own
read budget (`leaderboard_budget.py`). The comparison-group metadata reader accepts
previously loaded legacy settings, which Task QA shares across its inventory request.
Exact task/version and namespace/name matching use separate keyed joins over JSON
membership parameters, avoiding a task-by-trial Cartesian match or per-task SQL binds.
Legacy wildcard family resolution also uses one bounded JSON parameter.

Standard and Model Group summaries expose `workflows` before a trial scores (STA-1841).
Stored and live Standard summaries include readable saved versions of a family
when a member or authorized run makes that family visible in the editor.
Building and older group pages without a saved descriptor omit it until rebuilt.
Task tags and the explicit-step flag supply modes for visible tasks.
Live and rebuilt pages label teams after merging configurations and before pagination.
They compare the plans on counted roots and fall back to the frozen `agent_options.seats`
when no member rows exist.
For a roster without a recorded launcher, the leaderboard shows `team` for the
`team-harness` harness and `package` for other harnesses.
Mixed seat maps or launchers give an `unresolved` competitor without a roster.
Each Model Group counts once, including groups with the same model and effort.
The roster builder drops seat text that the artifact scrubber would redact.
Evaluation strips roles and labels before computing the lineup digest. The
[leaderboard](../architectures/analyze-board.md) shows a seat's role and individual labels
when the counted roots agree, combines effort levels and reports drift on any root.
A step score averages the counted grades that scored that verifier step.

<!-- Review finding declined (PR 3304): dated notes are this note's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->

Since STA-155 (2026-12-03) a board build gives the legacy matcher and the comparison scorer
the benchmark's stored totals folded back into attempts (`leaderboard_totals.
folded_evidence`, in `okf/architectures/analyze-board.md`) in place of the live evidence;
the matcher then reads each attempt's task digest, job and task name from that evidence
instead of joining `trials`. Since STA-156 a GET read the store does not answer scores
those folded totals too, apart from a reader other than the owner, who reads live
(STA-363); since STA-156b the round-gap GETs score them too once nothing is queued.

STA-879a also builds the current Standard pages for ordinary readers in a separate table,
`analyze_reader_group_stats`. The legacy matcher and comparison scorer use
`reader_folded_evidence` with no account. The builder selects runs and legacy task sources
through the benchmark's share or publication. A private source leaves the legacy page marked
`source_unavailable`. A saved comparison that requires a hidden run gets no page. The builder
stores the readers' partitions separately from the owner's. Since STA-881 R6, a current
saved group's Standard GET can read that audience's named or default partition and
restore its evidence if the signed-in reader passes the grant, membership, extra-evidence
and freshness checks. Zero delivers Standard and Model reader pages to
[eligible direct sharees](../adrs/adr-0129-reader-page-grants.md#delivery-through-zero).
Owners, operators and members of the benchmark's shared organization skip
that grant even with a direct share. An open page that loses its grant drops
the reader results and can request a fresh answer
([Analyze board](../architectures/analyze-board.md#the-readers-standard-group-pages-sta-879a)).

Saved comparisons filter, partition and count
their evidence in SQL too, with the exclusion reasons in this precedence: run group,
task family, version range, harness, harness version, model ("Model not allowed",
only on a version the group lists models for). A missing run, harness, version or
listed model fails its boundary, and Task QA matches its choices with the same
`classify_executions`, passing each choice's leaderboard model identity.
These rules apply to every private execution lane.
Cross-launch sample ranking is opt-in; public leaderboard
and Run scores queries do not compute that extra ordering window.
Private scores, previews and comparison-group choices keep score-only eligible-trial
reads. After scoring, one query reads the stored `usage` of the displayed page's included
roots; the projector wrote it from the root's agent receipts, using the same shared retry
traversal and unambiguous same-task receipt matching as public leaderboards and Run scores. Shared predecessor
receipts count once within a row; each attempt's complete lineage still controls its
coverage. Known one-sided token counts remain in partial totals.
Model, harness/version, reasoning, sampling, quantization, load settings and other
retained evaluation identity fields stay distinct. Judges are disclosed separately,
as in Run scores. Retry replacements and regrades retain their root sample identity.
A team contributes one net `reward` per qualifying trial. On a private benchmark the owner
and readers with access can compare teams across CLI, API, OAuth and proxy logins, including
a shared judge login or an in-place grade. Publishing applies the
[public team checks](../architectures/run-outcome-classification.md#team-scoring) before
round numbering, including for the owner, while the benchmark is live.

A configuration qualifies when each selected task has one eligible grade. Its nth eligible
sample per task forms round n, in the shared eligible-trial ordering; a re-run from a later
or subset run group is simply a further sample. The mean counts complete rounds only (an
unfinished row, each covered task's first attempt). Pass@k counts every kept attempt at each
task with Harbor's own estimator and k ladder, as `_compute_pass_at_k_for_trials` does:
each task's own attempts n and solved c, k from the fewest attempts any selected task has (a
task with none holds k >= 2 back), plus pass@1 and pass@n. So a one-round row shows pass@1
only, the mean over tasks of each task's success rate. The Standard revision page asks for no
pass@1 (`custom_benchmark_leaderboard.py` calls `leaderboard_row` without it), so it shows k >= 2 only. The table shows no "Next: N/M" marker
for attempts beyond the complete rounds, and Details shows those attempts with their round
number only (`next_round_covered_tasks` stays in the API). Incomplete configurations appear
unranked. This applies to every execution lane.

Saved comparisons and the legacy overall leaderboard expose `usage` for exactly the
balanced, deduplicated scored attempts. In a row with a complete round, attempts beyond the
complete rounds and excluded evidence add no tokens or cost; a row with no complete round
instead sums each covered task's mean over all of its attempts (below). Input, output and cached-input subtotals preserve unknown values;
total tokens sums input and output, with cached input already included in input.
Usage is each scored run's counted attempt only (2026-11-03): the receipt whose trial is
the run's root trial (`agent_receipts.split_receipts`, `counted_receipt_sql`); earlier
retried attempts add no tokens or cost and are counted in `usage.retried_attempts`. It
uses the existing recorded and estimated costs and pricing basis. A predecessor job (agent retry source or replaced
slot execution) that left no trial and never started, or failed at the agent stage with a
reason the retry registry classes as `capacity_unavailable` (never placed, such as
`placement_no_capacity`; a grader-stage one already ran its agent), ran no agent, so it adds no usage. Since 2026-11-03 no predecessor changes a row's usage
coverage at all (a started job without a trial once kept its attempt partial, 2026-10-25). A predecessor whose trial records no agent start (no
`agent_execution.started_at` on the trial or a step), no tokens, no cost and no observed
trajectory failed before its agent ran (environment or image) and adds no receipt either
(`agent_receipts.agent_spent_sql`, 2026-11-02); the root's own receipt always stays. The score
worker's start re-projects, once, each family whose stored usage still lists such a receipt
(`score_projection.queue_unstarted_receipts`).
Each category reports complete-attempt coverage;
cost also reports attempts with any known subtotal. The table, the in-progress usage line and
Details print tokens, times and costs with no "partial" or "estimated" suffix (`leaderboardCostLabel`,
2026-11-18): `cost_is_estimated` (and the public listing's `cost_estimated`) is true when any one
counted receipt's cost was estimated (`aggregate_usage` ORs it), so about 1 run in 100 without its
own figure marked every Claude Code row of RandomBench as estimated. In the app, each usage cell's
hover title and Details keep the coverage counts and pricing basis; the public site's leaderboard
carries no `estimated` label or title ("The public site's listing").
The API sums each scored attempt's measured trial completion duration, including
parallel attempts independently, and computes average agent and trial durations
from observed original-execution timestamps, retaining separate coverage counts.
Agent time uses its parent phase or every multistep agent phase, leaving out steps Harbor recorded as `agent_skipped`; a missing or invalid
step leaves that attempt unknown. Regrades use the original trial's timestamps.
Trial completion includes setup and grading; both durations exclude queue time and
earlier retries. `usage.per_round` divides each sample total (tokens, cost, completion
time) by `usage.rounds`, the row's complete rounds, so a three-round row reads like a
one-round row; the table shows these per-round means, Details also shows the sample
totals, and evidence shows each attempt's duration and Details its average. In a row
with a complete round, an attempt outside it still shows its stored duration in evidence but adds
to no total (`order_page` times ranked and in-progress rows alike). A row with no complete round
(2026-11-02) instead sums each covered task's mean over its attempts, for tokens, completion time
and cost, shown in the lighter font an unfinished row takes with no coverage label (the row's task count states it); a task is the selected task `covered_tasks` counts
(evidence `task_key`), so versions a group combines give one mean. This holds on every lane: Model groups shows it in the
table cells, and Standard's `In progress · unranked` list on a line under the row
(`leaderboardCoveredUsageLine`). Its title is the usage title alone, naming no uncovered tasks, and, with no round to divide by, says completion
time includes setup and grading instead of the per-round sentence: a run can finish with one task's attempts
excluded, for example ungraded, so no round completes. A row with nothing counted still shows
`—`, and `Not recorded` stays for usage an attempt did not record. Pages stored before this
change are marked once at the score worker's start (`mark_roundless_pages`, 9 of 14 Standard
pages and 0 of 1 model page on production) and rebuilt with the sum.
Pages stored before earlier retried attempts were left out (2026-11-03) lack `usage.retried_attempts`
(`analyze_stats.PAGE_ROW_FIELDS`), so `mark_pages_missing_row_fields` marks them once at the
score worker's start (11 pages on production) and their owners rebuild them. The same start
runs `score_projection.queue_lineage_retained`, which queues each family whose stored
`trial_outcomes.retained_*` still sums a run's earlier attempts (70 families on production);
re-projected, a family no longer matches, so an older worker draining it mid-deploy cannot
leave it stale. Public round rows and Run scores read those columns.
These accounting rules apply to every private execution lane and do not change ranking.

Rank is descending mean of unchanged fractional scores over all complete rounds;
means equal to twelve decimal places share a rank. The UI shows twelve decimals
when four-decimal labels on a page would conceal distinct ranks; every mean also
exposes twelve decimals in its title. Pass@k is secondary: the solved flag (the pass dimension at 1, `reward >= 1` by default) supplies a
separate binary indicator to Harbor's pass@k estimator and supported k selection,
plus k equal to the fewest attempts any selected task has (Harbor's ladder skips values such as 3).
No fractional reward is overwritten and no pass/fail task status is introduced.
Unavailable k values remain absent. The shared Standard and Model groups table offers Columns to hide or show each column,
initially all visible on each mount without saving the choice. Rows expose configuration details and per-task
round grades linked to their trials and groups. The API paginates ranked rows and
returns incomplete coverage and unresolved group references separately. The view
reads once per comparison and never on a timer (2026-11-03): Zero's stored page is its
live path, and it refreshes when runs settle or membership changes. Pagination uses the API
response limit, including when the server clamps the requested page size.

Public leaderboard, Run scores and overall leaderboard share pure configuration
formatters in `web/src/lib/leaderboard-format.ts`, without page component imports.

Task QA reuses the saved comparison task-family, version, harness and run predicate
for its evidence picker. It includes retained failed and cancelled executions without
changing leaderboard scoring or writing comparison settings. Chat selections freeze
matching jobs and trials; model and harness drill-down affect only that chat.

## Private job history

Since 2026-12-22 (STA-1077) an owner's imports are ordinary rows of the task expansion and
of the Runs tab, read with the other runs from Zero, or from `POST /runs/by-tasks` and
`GET /runs` where no replica answers. The separate imported table, its read of
`GET /runs/imported/{task_id}` and the History button are gone. The standard and custom
benchmark pages both open a task that has a graded trial or a listed run, from its count or from
Show all. On the derived corpus, when the membership lookup is truncated and the user has selected
tasks, Show all also opens rows whose counts are missing.

`Run.imported` (`web/src/data/runs-client.ts`) turns on everything below, so a hosted,
sequential or Code Review row renders as it did.

- **Version:** the one whose files the run's own hashes match
  ([ADR-0076](../adrs/adr-0076-private-job-history.md)), or the first eight characters of the
  execution digest in the task expansion when no version matches, or Version unknown when the import
  recorded no digest. A run whose files are not proven to be that version's shows it on a row of its
  own and counts toward no `pass@k`; a team task's run needs Harbor's checksum for that proof.
- **Grade:** earned over available points, `—` without a complete grade, and `error` for a
  failed attempt, with a chip for a control, partial, regrade or ungraded attempt.
  A regrade's chip opens its original trial. In the Runs tab it takes the place of "grading retry".
- **Cost:** the spend the import recorded when the run has no cost of its own, marked
  partial when some requests had no price. It is never added to `costUsd`.
- **Original of a regrade:** it lists no trial of its own any more, and both tables open it
  through `imported.trial_id`.

Imports of one task version and comparison share a row and its pass@k. Only an attempt the
server counts joins it (`importedComparison`: it still lists its trial, succeeded, and has a reward and a
pass verdict), so the row's trials match its total. Every other import keeps its own row.
`familyTotals` folds the same totals from Zero that `task_run_totals` answers over REST. On REST
alone, a group's best attempt can be on a page not loaded yet. Its points and spend then come from
its trial summary (`RunTrialSummaryRead.imported`), and until that read answers the row shows the
server's best reward as a decimal.

For private imports with no platform credential
record, the reader matches the recorded agent version, model or seat lineup,
launch settings and grader lock. Only authoritative scored outcomes count.
A regrade links back to its source. Controls and partial evidence stay
available even when no score qualifies. SE keeps imported scores private
even when the underlying task is public.

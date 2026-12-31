---
type: dataset
title: "Dataset Taxonomy and Publication Pipeline"
description: "Classification taxonomy, publication lifecycle, and Beast-native ingestion pipeline for benchmark datasets."
resource: "services/api/src/ge_api/routers/datasets.py"
tags:
  - dataset
  - taxonomy
  - publication
  - beast-native
  - catalog
timestamp: "2026-10-12T12:58:57.724413+00:00"
status: stable
sources:
  - "services/api/src/ge_api/leaderboard_serialization.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_backfill.py"
  - "services/api/src/ge_api/services/application_taxonomy_budget.py"
  - "services/api/src/ge_api/services/application_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "services/api/src/ge_api/services/dataset_facets.py"
  - "services/api/src/ge_api/db/tables/benchmark_facets.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "services/api/src/ge_api/services/publication_ranking.py"
  - "services/api/src/ge_api/db/tables/dataset_pipelines.py"
  - "services/api/src/ge_api/routers/dataset_pipelines.py"
  - "services/api/src/ge_api/services/dataset_pipelines.py"
  - "services/zero/src/schema.ts"
  - "services/zero/src/queries.ts"
  - "services/zero/publication.json"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/data/dataset-pipeline-hooks.ts"
  - "web/src/data/dataset-pipeline-client.ts"
  - "web/src/app/(app)/settings/dataset-imports.tsx"
  - "services/api/src/ge_api/services/leaderboard_model_groups.py"
  - "services/api/src/ge_api/routers/leaderboard_model_groups.py"
  - "web/src/components/leaderboard-model-groups.tsx"
  - "web/src/app/(app)/benchmarks/benchmarks-index.tsx"
  - "web/src/components/benchmark-leaderboard.tsx"
  - "web/src/components/round-completion.tsx"
  - "services/api/src/ge_api/services/round_completion.py"
  - "services/api/src/ge_api/routers/round_completion_http.py"
  - "packages/ge-core/src/ge_core/task_taxonomy.py"
  - "packages/ge-core/src/ge_core/adapters/openrouter_taxonomy.py"
  - "packages/ge-core/src/ge_core/adapters/subscription_taxonomy.py"
  - "packages/ge-core/src/ge_core/structured_taxonomy.py"
  - "packages/ge-core/src/ge_core/taxonomy_evidence.py"
  - "packages/ge-core/src/ge_core/taxonomy_report.py"
  - "services/orchestrator/src/ge_orchestrator/taxonomy_classification.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
  - "services/api/src/ge_api/services/controlled_taxonomy.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_reports.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_status.py"
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/settings.py"
  - "services/api/migrations/versions/20260924_0100_taxonomy_rollout_operation.py"
  - "web/src/app/(app)/benchmarks/benchmark-filters.tsx"
verified:
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "GE analyze (2026-10-12): the round button's label is GE analyze."
    method: "Read the sentence against benchmarks-index.tsx (AnalyzeButton, default label). The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:14:41Z"
    details: "Attestation only (create with tasks, 2026-10-12): services/api/openapi.json gives POST /custom-benchmarks an optional tasks list; nothing this note describes changed."
    method: "Searched the body for custom-benchmarks, custom benchmark, tasks/append and benchmark creation, and read each hit: every one still holds, and none describes the create body. Not re-read otherwise."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T09:31:16Z"
    details: "Task storage unreachable (2026-10-12): the evidence-read sentence says the batch aborts on OSError, TimeoutError or what the store's ObjectStorage.is_transient calls transient."
    method: "Read that sentence against controlled_taxonomy_backfill's except clause at this head (OSError, TimeoutError, storage.is_transient) and test_task_taxonomy_backfill.py's evidence-storage case. The rest of the note was not re-read."
    status: pass
  - by: "claude/repo-import-owner-trust"
    at: "2026-10-11T22:00:00Z"
    details: "Attestation only (trust removal, 2026-10-11): web/src/data/dataset-client.ts drops canTrust from RunReadiness; the body's sentence mapping run_readiness into CorpusTask.runReadiness still holds."
    method: "web/src/data/dataset-client.ts drops canTrust from RunReadiness; the body's sentence mapping run_readiness into CorpusTask.runReadiness still holds."
    status: pass
  - by: "claude/selection-runs"
    at: "2026-10-11T16:46:01Z"
    details: "Attestation only (selection runs, 2026-10-11): web/src/data/dataset-client.ts adds fetchOwnTaskPage and hooks.ts adds useOwnTaskRows, the paged My tasks reads; nothing this note describes changed."
    method: "Read the dataset-client.ts and hooks.ts diff against origin/main; both add one read for the caller's own task versions and change no existing function."
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "In-app plugins (2026-10-11): new section on the benchmark card's round Analyze."
    method: "Read it against CompleteSnapshotLeaderboard in benchmarks-index.tsx (canWrite gate, AnalyzeButton hidden by the launch switch) and benchmarks-index.test.tsx; the rest of the body was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-10T21:49:50Z"
    details: "Attestation only (server credential check, 2026-10-10): services/api/openapi.json adds an optional repeatable allow query parameter to POST /bundles and POST /skill-overlays; nothing this note describes changed."
    method: "Server credential check (2026-10-10): searched the body for /bundles, skill-overlays, skill overlay, --allow, credential and ge push, and read each hit: none describes those routes' parameters or a credential check. Not re-read otherwise."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T02:00:00Z"
    details: "Shared task table (2026-10-10): the web task wire paragraph says it also reads run_readiness into CorpusTask.runReadiness."
    method: "Read the web task wire paragraph against taskReadWireSchema in data/client.ts and corpusTaskFromWire in dataset-client.ts; benchmark-detail.tsx now renders its rows through TaskSetTable, which no claim in this note names. The rest of the note was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:00:00Z"
    details: "Attestation only (ge-analyze, 2026-10-10): schemas.py renames RoundAnalysisRead to AnalysisRead with optional round fields; nothing this note describes changed."
    method: "ge-analyze (2026-10-10): searched the body for analyses and round reads; its round text covers completion, not analyses."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: schemas.py and openapi.json gained the org models and /orgs routes; taxonomy publication schemas are unchanged, and admin publication is exempt from the org guard."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Regrade route, symlinks, messages (2026-10-10): the Complete-this-round paragraph says the launched line counts re-runs and accepted regrades. Earlier: Attestation only (repo sources, 2026-10-10): services/api/openapi.json adds the /repo-sources routes and their schemas; schemas.py adds the repo-source request and read models; settings.py adds the GE_API_GITHUB_APP_* fields and their PEM unescape; nothing this note describes changed. Earlier: Merge of main (#784) into round analyses (2026-10-08): both sides' stamps kept; the merge changed no note text except the schema-head sentence where named. Main: Rounds keyed by the model (2026-10-08): review fix: a regrade needs the current task revision and evidence retry-grading accepts; the leaderboard paragraph says rows are separated by identity without the judge and list judges; the Complete this round paragraph adds the judge selectors, judge_credential_id, regrades and the confirm's judge picker. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: Attestation only (completed round ids, 2026-10-08): this branch exports a new CompletedRound table, adds two round read schemas and round_id on leaderboard rows, and registers a rounds router; nothing this note describes changed. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: PR 773 review round 2 (2026-10-07): the published digest also covers the run's environment, so rounds on two lanes stay distinct. Earlier: User profiles (2026-10-07): Attestation only: no note text changes; schemas.py changed only PersonRead, and display_name is now written by the profile save. Earlier: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Compaction switch (2026-10-07): attested only, no text changed. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): no note text changes; schemas.py and hooks.ts changed only in the types of a self-hosted model's settings, and the leaderboard's reasoning_effort stays a string. Earlier: Attestation only (viewer time zone, 2026-10-06): no note text changes; benchmarks-index.tsx renders the published and round-completed dates in the viewer's zone. Earlier: Round completion spend limit (2026-10-06): a gateway round's plan names its target as the launcher does, so the server accepts it (it refused its own plan before); the plan carries the caller's own launch limit and the confirm shows the spend box. Earlier: Attestation only (launch spend limit, 2026-10-06): one optional launch field and its stored column; no claim in this note moves. Earlier: Docs folded into okf (2026-10-03): the rollout runbook is now the OKF note okf/runbooks/controlled-taxonomy-rollout.md: it leaves this note's sources and covers, joins related, and the inline link follows it. Earlier: Jev decides, adapter (2026-10-03): the OpenRouter classifiers refuse an answer another model served or one that names no model, read against _OpenRouterTaxonomyClassifier._classify_once; test_jev_refuses_an_answer_another_model_served failed before and passes. Jev decides, provenance (2026-10-03): the worker records the served Jev revision and retries an answer another model served, read against classify_evidence/_jev_revision and taxonomy_report.model_revision_matches; a Jev-only ledger asks again after a schema failure, read against ApplicationTaxonomyBudget.cache; the four new tests failed before and pass. Jev decides, ledger (2026-10-03): an application ledger opened under a fallback route reopens with fallback_routes none, keeps its charges and records fallback_dropped so it never reopens with a route, read against ApplicationTaxonomyBudget.__init__ and dataset_workflow._RETRY_POLICY; test_dropping_the_fallback_keeps_the_ledger_and_its_spend failed before and passes. Jev decides (2026-10-02): the transport paragraph names the `none` default and its best-guess and retry behaviour, read against classify_evidence/_jev_best_guess, controlled_taxonomy_backfill.classify_one, taxonomy_fallback/taxonomy_fallback_route, application mode and DatasetActivities._taxonomy_fallback_route. Earlier: OKF sweep (2026-10-02): the publication diagram now ends in the dataset_publish activity instead of a datasets/import route and an unsigned manifest; the lifecycle states section is replaced by the import_attempts outcomes; the taxonomy cache path names the 32-character digest prefixes. Review fix (2026-10-03, round 5): Publication Outcomes says only accepted and duplicate attempts carry dataset_id, while a refused or unsupported attempt keeps the parsed dataset identity. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form. Earlier: Merge with main (2026-10-07): main's user profiles change (#768) and this branch's Studio load settings both changed this note; both texts are kept. From main: User profiles (2026-10-07): Attestation only: no note text changes; schemas.py changed only PersonRead, and display_name is now written by the profile save. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compaction switch (2026-10-07): attested only, no text changed. Earlier: PR 762 review round 3 (2026-10-07): both leaderboard views show a round's frozen parameters and published load settings after its model."
    method: "Regrade route, symlinks, messages (2026-10-10): read that sentence against launchedText in benchmarks-index.tsx. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise. Earlier: Merge of main (#784) into round analyses (2026-10-08): checked the merged note holds both sides' sentences unchanged. Main: Rounds keyed by the model (2026-10-08): read the regrade sentence against round_completion._regradable; read both paragraphs against routers/datasets.get_round_completion, round_completion.py, schemas.RoundCompletionRead and RoundRegradeRead, and dataset-client.fetchRoundCompletion. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: Completed round ids (2026-10-08): read the benchmark-card paragraph on the inline completed-rounds table; it describes paging and labels, which this change keeps; rows now also carry round_id, described in run-outcome-classification.md. Not re-read otherwise. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: PR 773 review round 2 (2026-10-07): read the sentence against dataset_leaderboard._progress_configuration and test_rounds_differing_only_in_environment_publish_distinct_digests. Earlier: User profiles (2026-10-07): Attestation only: read the Contributors sentence (contributor_label: display name, else Contributor, never email or id) against dataset_leaderboard.contributor_label, which is unchanged. The body was not otherwise re-read. Earlier: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (client.ts, hooks.ts, test_jobs_api.py) and for compaction and launch-request wording; it states nothing the change alters; the body was not re-read. Earlier: Attestation only (self-hosted reasoning, 2026-10-06): searched the note for sampling and reasoning and read the hits on the leaderboard's projected configuration; unchanged. The body was not otherwise re-read. Earlier: Attestation only (viewer time zone, 2026-10-06): searched the body for UTC, time zone, publication date and completed date; no statement describes how a date is rendered. The body was not otherwise re-read. Earlier: Round completion spend limit (2026-10-06): read the Complete this round paragraph against round_completion.py (_replayed_launch, _gateway_targets, _own_launch_spend_limit), gateway_selection_id and benchmarks-index.tsx's CompleteRoundAction; a gateway round was replayed end to end in tests and in a browser. The rest of the note was not re-read. Earlier: Attestation only (launch spend limit, 2026-10-06): RunGroupLaunchRequest gains the optional max_spend_per_run_usd, run_groups stores it, and a launch's child and replacement jobs take it as their gateway budget; searched the body for budget, cap, limit, spend, per-run and launch request and read each hit against the diff: none describes a run's gateway budget or lists the launch request's fields. Earlier: Docs folded into okf (2026-10-03): attestation only for the body. Checked that ge-okf validate under the ge-graph strict profile passes with docs/ deleted (82 files, 0 errors, 0 warnings). ge-okf impact was run on the diff after this change. Earlier: Jev decides (2026-10-02): best-guess, retry, unresolved-backfill, no-route, application-mode and default-transport tests failed on origin/main and pass; 365 focused core, API and orchestrator taxonomy tests passed. Earlier: OKF sweep (2026-10-02): read the taxonomy-cache path, publication diagram and lifecycle section against services/orchestrator/src/ge_orchestrator/taxonomy_classification.py, services/orchestrator/src/ge_orchestrator/dataset_activities.py (dataset_publish import) and services/api/src/ge_api/db/tables/canonical_datasets.py (import_attempts); no dataset status column exists. Review fix (2026-10-03, round 5): read it against _record_attempt and record_terminal in ge_api/services/harbor_dataset_publish.py. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; taxonomy's beast CLIs keep their pinned rows. Earlier: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: User profiles (2026-10-07): Attestation only: read the Contributors sentence (contributor_label: display name, else Contributor, never email or id) against dataset_leaderboard.contributor_label, which is unchanged. The body was not otherwise re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compaction switch (2026-10-07): searched this note for the mapped files this change touched (client.ts, hooks.ts, test_jobs_api.py) and for compaction and launch-request wording; it states nothing the change alters; the body was not re-read. Earlier: PR 762 review round 3 (2026-10-07): read the sentence against benchmarks-index.tsx (frozenSuffix at the completed row and the incomplete-round line), completed-runs-table.frozenValuesLabel and dataset_leaderboard.py's two projections; saw the row in a browser on servers from the worktree."
    status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/architectures/zero-display-sync.md"
  - "okf/datasets/benchmark-suites.md"
  - "okf/runbooks/controlled-taxonomy-rollout.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
covers:
  - "services/api/src/ge_api/leaderboard_serialization.py"
  - "services/api/src/ge_api/services/application_taxonomy_budget.py"
  - "services/api/src/ge_api/services/application_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
  - "services/api/src/ge_api/services/controlled_taxonomy.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_backfill.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_reports.py"
  - "services/api/src/ge_api/services/controlled_taxonomy_status.py"
  - "services/api/src/ge_api/cli.py"
  - "services/api/src/ge_api/settings.py"
  - "services/api/migrations/versions/20260922_456_controlled_task_taxonomy.py"
  - "services/api/migrations/versions/20260924_0100_taxonomy_rollout_operation.py"
  - "services/api/src/ge_api/routers/datasets.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/openapi.json"
  - "packages/ge-core/src/ge_core/task_taxonomy.py"
  - "packages/ge-core/src/ge_core/taxonomy_evidence.py"
  - "packages/ge-core/src/ge_core/taxonomy_report.py"
  - "packages/ge-core/src/ge_core/adapters/openrouter_taxonomy.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_workflow.py"
  - "services/orchestrator/src/ge_orchestrator/dataset_activities.py"
  - "services/orchestrator/src/ge_orchestrator/taxonomy_classification.py"
  - "web/src/data/dataset-client.ts"
  - "web/src/lib/zero-dataset-rounds.ts"
  - "web/src/data/hooks.ts"
  - "web/src/app/(app)/benchmarks/benchmark-filters.tsx"
  - "web/src/app/(app)/benchmarks/benchmarks-index.tsx"
  - "web/src/components/benchmark-card-parts.tsx"
  - "web/src/components/ui/tile-grid.tsx"
  - "web/src/components/benchmark-leaderboard.tsx"
  - "web/src/app/(app)/benchmarks/[id]/benchmark-detail.tsx"
  # Deleted with docs/ (2026-10-03); kept so a change at this path still maps here.
  - "docs/runbooks/controlled-taxonomy-rollout.md"
  - "services/api/src/ge_api/services/dataset_leaderboard.py"
  - "services/api/src/ge_api/services/stored_dataset_rounds.py"
  - "services/api/src/ge_api/db/tables/stored_rounds.py"
  - "services/api/src/ge_api/db/tables/dataset_pipelines.py"
  - "services/api/src/ge_api/routers/dataset_pipelines.py"
  - "services/api/src/ge_api/services/dataset_pipelines.py"
  - "services/zero/src/schema.ts"
  - "services/zero/src/queries.ts"
  - "services/zero/publication.json"
  - "web/src/data/dataset-pipeline-hooks.ts"
  - "web/src/data/dataset-pipeline-client.ts"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/app/(app)/settings/dataset-imports.tsx"
  - "services/zero/tests/dataset-pipelines.test.ts"
  - "services/api/tests/test_dataset_pipeline_ordering.py"
  - "web/src/lib/zero-dataset-pipelines.test.tsx"
  - "web/src/data/dataset-pipeline-zero.test.tsx"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
---

# Dataset Taxonomy and Publication Pipeline

The benchmark index keeps “Benchmark Library” as a visually hidden heading. Its count (`N benchmarks`, `N benchmarks found` under a filter) is the first item on the result line above the cards, not in the page header (`ResultLine`, 2026-12-02, STA-291); in Browse mode (unfiltered or single-select taxonomy) the update time and Refresh now follow it only when the cards are read over the API, while live Zero reads and ranked Search v2 reads show the count alone. Its cards wrap in the same `TileGrid` as Community cards.
Each `Tile` stays within 28rem even when a filter leaves one result. A card
keeps its name, license and derived chips, source line, task and scored-run counts, publication date and Start A
Campaign. The name and description clamp to two lines and the source line to one; each keeps its full text in its
`title`. A license or derived chip wider than its share truncates, keeping its whole label in its `title`; the chips
sit beside the name and take at most half the row, so the name keeps the rest. The leaderboard is not on the card: it is the Leaderboard tab of the benchmark's own page (`?view=leaderboard`,
between Tasks and Runs), as on the Community page (2026-12-02, STA-290). The derived `benchmark` corpus has no
leaderboard read, so `catalogViews` (`benchmarks/[id]/catalog-views.ts`) leaves the tab off its page and opens
`?view=leaderboard` there on Tasks.

## Controlled benchmark taxonomy

Version `v1` separates subject matter, evaluated capability, and interaction
environment. The registry contains 13 domains, 16 capabilities, and nine
environments with stable keys, definitions, display order, selection caps, and
required primary assignments for domain and capability.
The registry also defines each axis's meaning. The classifier supplies those
definitions to every Jev question and structured fallback: domain follows the
substantive subject, capability follows the evaluated behavior, and environment
follows the interface and external state. Incidental tool use, arithmetic and
answer formatting do not replace the subject.

The thirteenth domain, `robotics`, joined `v1` on 2026-12-22 (STA-1079,
`okf/adrs/adr-0084-robotics-domain.md`): robot manipulation, locomotion, navigation, control and
embodied agents, real or simulated, while designing the machine itself stays `engineering`. Tasks
labelled before it keep their labels until they are published again or an operator runs the
correction command with their `--task-id` (`okf/runbooks/controlled-taxonomy-rollout.md`).

A user's custom benchmark takes its labels from `BENCHMARK_TAXONOMY_REGISTRY`:
`TAXONOMY_REGISTRY` plus the benchmark-only domain `multiple`, with a capability cap of all 16
capability terms (#1793, 2026-11-13). Neither change reaches tasks. The classifier,
facets and Analyze sectors read `TAXONOMY_REGISTRY` only, and the seeded
`task_taxonomy_registry_terms` table holds its terms only (`okf/datasets/custom-benchmarks.md`).
No classified task carries `multiple`, so a task filter or search on it finds nothing, apart from
an unclassified task whose free-form legacy `Task.domain` is literally `multiple`; that matches like
any legacy value, in the catalog search, the builder's `search_tasks`, `GET /datasets` and its facets.
The community list of custom benchmarks filters on a benchmark's own labels and still offers Multiple.

New dataset publications classify a shared, bounded task record after curation
and before publication. The record is the exact model-visible input and its
canonical JSON bytes define the evidence digest. Its source labels name the dataset
but not its version, so an unchanged task keeps its digest across published versions
while the dataset's description stays the same (STA-437, 2026-12-05). The summary curation
writes for a dataset without a description uses its name without the task count. The instruction text is the first sorted declared step's `steps/<name>/instruction.md` for a task that declares `[[steps]]`, else the root
`instruction.md`.
Evidence extraction tolerates
non-UTF-8 prose by using a deterministic replacement character, and
classification memory is bounded by the concurrency window. OpenRouter's Jev
decisions endpoint (`typesafe/jev-1.13`) is
the primary classifier. The hidden setting
`taxonomy_fallback_transport` (`GE_API_TAXONOMY_FALLBACK_TRANSPORT`) picks what happens
when Jev is not confident. `none`, the default since 2026-10-02 ("Jev decides"), calls
no other model: a parseable low-confidence Jev answer is committed as its
`low_confidence_best_guess` (resolved model Jev), and an outright Jev failure, after the
adapter's backoff retries, raises `taxonomy_provider_unavailable` or
`taxonomy_primary_unusable` so the next activity attempt asks Jev again; after the
workflow's five attempts the publish fails with that code, and a re-run keeps the tasks
already classified. The controlled backfill leaves it unresolved for
`--retry-unresolved`. Without a fallback the application ledger does not replay a paid
Jev schema failure, so that retry asks Jev again. The OpenRouter adapter keeps an answer only when the provider names the model asked
for or its dated revision; any other model, or no model named, is a schema failure with
the cost kept, so the backfill
leaves it unresolved.

The paid classifier calls go to one of two places (`taxonomy_openrouter_route`, 2026-12-22,
[ADR-0087](../adrs/adr-0087-classification-through-the-gateway.md)):

- **OpenRouter itself,** on `GE_API_TAXONOMY_OPENROUTER_API_KEY`. This is the default.
- **Our gateway,** when both `GE_API_TAXONOMY_GATEWAY_URL`
  (`https://<gateway>/k/<saved key name>`) and `GE_API_TAXONOMY_GATEWAY_KEY` (an SE key of
  that saved key's owner) are set. The saved key pays, and each call is kept in its owner's
  call records while recording is on. Jev goes to the address's `/v1/systemone` and the chat
  fallback to its `/v1/chat/completions`. The request body is the same. The address may
  have `/v1` after the key's name, as Settings shows it for an OpenRouter key; a saved key
  that is itself named `v1` keeps its name.

With only one of the two set, no call is made and the error names the missing one. The
dataset worker and the backfill's `application` mode follow these settings. The backfill's
`provider` mode always uses the OpenRouter key, whose own balance is its budget.

The worker names the Jev revision the provider reports serving and
raises the retryable `taxonomy_primary_model_mismatch` for any other. Otherwise the fallback runs only
for transport, schema, confidence, ambiguity, or capacity failures. With `subscription`
selected, Jev is the only paid call and fallbacks use subscriptions;
`openrouter` makes the paid fallback call, the structured `openai/gpt-5.4-mini` chat
call, and `subscription` runs the logged-in CLIs in order (default `agy`
`gemini-3.8-flash`, then `codex` `gpt-6-sol`, effort low) moving on when one fails, times out or returns anything but
strict schema-valid JSON in its `structured_output` field. Codex takes its prompt on stdin, so evidence past the per-argument limit that AGY cannot receive still reaches it. Under `subscription`
the activity and the controlled backfill (`cli._taxonomy_fallback`) build no
OpenRouter fallback at all, so Jev is the only OpenRouter call; the backfill
accounts a subscription answer at zero cost. `SubscriptionTaxonomyClassifier` shares the OpenRouter fallback's
instruction, schema and validation (`structured_taxonomy.py`), runs at most
`taxonomy_subscription_max_concurrency` (default 2) CLIs at once, each bounded by
`taxonomy_subscription_timeout_seconds` (default 180). When both CLIs fail at the process level
(missing binary, non-zero exit, timeout, unparseable envelope) the answer is a
transport failure, so the activity is retried and no row is written or cached;
when a CLI answered but its output broke the schema, the task takes the flagged
best-guess path from Jev's answer. The report row records
the answering route, `<cli>/<model>[:<effort>]`, in `resolved_model`. The hidden
`taxonomy_subscription_fallback_routes` (`GE_API_TAXONOMY_SUBSCRIPTION_FALLBACK_ROUTES`)
sets the failover order, default `agy/gemini-3.8-flash:low,codex/gpt-6-sol:low`; the
validator accepts any well-formed route as a `resolved_model`. The durable cache key
covers only what changes the answer (registry, classifier version, Jev, bars), so a
run under either transport reuses every valid row any earlier route wrote and the row
keeps the fallback that produced it. The primary
confidence bar is `TAXONOMY_CONFIDENCE_BAR` (0.75, lowered from 0.90 on
2026-09-29 by the owner); it floors every persisted primary except a
`low_confidence_best_guess` primary. Secondaries keep their 0.90 floor
(`TAXONOMY_SECONDARY_CONFIDENCE_BAR`), and a secondary within 0.05 below it still
forces the fallback. The dataset worker can raise the primary bar with
`taxonomy_primary_confidence_bar` (hidden, never below 0.75).
The 2026-09-29 confidence change kept reports written under 0.90 valid without
changing the classifier version. The 2026-10-01 axis-instruction change advances
the classifier to v2, and the robotics domain on 2026-12-22 to v3, so earlier
classifier decisions are not reused.
The controlled backfill CLI uses the constant. When both
routes leave a task unresolved on confidence, publication proceeds on a best
guess: the response whose weakest primary is strongest supplies every primary
plus its secondaries at or above 0.90, and the report row carries
`fallback_reason: low_confidence_best_guess` (from either model). The validator
accepts a primary under the bar only under that marker, and the classify activity
counts the marked rows in `classification_unresolved_total`, which no longer
fails the workflow. A task with no structurally valid response still stops
publication, and the refusal names the task. Authentication rejections stop without
fallback or outage retries; route-specific request failures can use the fallback.
In dataset publication each OpenRouter request makes up to four attempts
(`TAXONOMY_REQUEST_ATTEMPTS`) with jittered exponential
backoff for timeouts, 5xx, 429 (honouring `Retry-After` up to 30 seconds), and
402 `in_flight_budget_exhausted` while another request of ours is in flight. Through the
gateway, LiteLLM itself sends a call answered 429 or 500 three times and drops
`Retry-After`, so four attempts can reach OpenRouter 12 times; a 402 reaches it once
(local check with a fake OpenRouter, 2026-12-22). Any
other 402 means credits are exhausted and refuses at once as
`taxonomy_provider_credits_exhausted`, with a message telling the operator to add
credit and re-run. OpenRouter also answers a nearly spent balance with
`in_flight_budget_exhausted` (`Retry-After: 120`), so that marker counts as
exhaustion when none of the activity's own requests was in flight at send or at
reply (the worker's one shared `InFlightLimiter` counts them across activities; when every task of a batch meets that 402 (not a 429), `_classify_batch` retries one task alone so an idle account can answer; another process using the key is indistinguishable, so the message says credit or in-flight budget). A semaphore shared by
both routes (`taxonomy_openrouter_max_in_flight`, default 4) bounds in-flight
requests across the classify activities of one worker. The adapters default to one attempt, so the
controlled backfill still counts every provider call in its cost accounting, and
it aborts the whole batch as retryable when either route reports exhausted credits.
The envelope retains the canonical report.
Publication reconstructs the same evidence from private task snapshots or authenticated task views. A sparse task view keeps taxonomy prefixes bounded while its carried CAS reader verifies the full object. Publication
requires each report row's task identity and evidence digest to match before any
object upload. The filesystem scan runs off the async worker loop. Publication
then writes the classifier run and assignments atomically.

Both the Temporal workflow and direct canonical CLI require that report for a
new write. They use the same strict parser and reject unknown fields, malformed
assignments, and invalid task rows before storage or database work. The parser
accepts each configured OpenRouter model alias and its dated provider revisions
(`-YYYYMMDD` or `-YYYY-MM-DD`), while retaining the exact returned identifier.
Primary and fallback markers obey the same rules for aliases and revisions.
This validation also runs when the controlled backfill persists cached decisions. The CLI
accepts only canonical JSON via `--taxonomy-report`. A report
is installed through a same-directory temporary file and exclusive link, so a
worker crash cannot leave a partial document at the authoritative path. When
both OpenRouter routes fail in transport, Temporal retries the classify activity.
Rate limits do not invoke the fallback; the activity preserves `Retry-After`
seconds or HTTP dates as the next retry delay. Schema and unusable decisions
remain terminal. Each completed batch is stored as an
immutable progress record, keeping checkpoint writes linear and preventing a
concurrent shorter attempt from replacing a longer prefix. A retry re-extracts
and validates its task prefix and evidence digests before resuming, so only the
current batch can be replayed. A finished report found on retry is checked the same way:
when a row's evidence digest no longer matches its task, as for a report written before
STA-437, the report is deleted and the tasks are classified again (a stale report an
overlapping attempt wrote first fails the attempt as retryable `taxonomy_report_stale`), so publication does not
refuse it as `taxonomy_report_invalid`. A saved report from before STA-437 passed to
`--taxonomy-report` is still refused; classify the dataset again. Each classified task is
stored the moment it completes as a per-digest row in a durable cache beside the
envelopes, `<dataset_envelope_root>/.taxonomy-cache/<first 32 hex characters of the sha256 of the dataset name>/<first 32 hex characters of the sha256 of
classifier identity>/.cache-<evidence digest>.json`. The identity is the taxonomy
version, classifier version, provider, both model ids and both confidence bars, so
a run that changes any of them starts a fresh directory. A retry, or a new run of the
same dataset after a failed one, or a later version of the dataset, reuses every row whose
evidence digest matches and calls the provider only for new or changed tasks. Rows stored
before this change also hashed the dataset version, so each dataset's first publish after
it classifies its tasks once more. Each batch reads only the rows for its own digests, so history does not cost memory, and it also reads per-digest rows a run stored in its own envelope before the durable cache existed. A reused row is read through the
strict report validator and must also clear the run's primary bar (a
`low_confidence_best_guess` row is exempt), else it is classified again. A record
that no longer reads, such as one from an older classifier version, is replaced.
The classify activity logs how many tasks it classified and how many it reused.
Rows are never pruned, so a run over a different task set of the same dataset
keeps the rows another run paid for.
Stale prefix progress in the run's own envelope is discarded and rebuilt, and the
final report removes that progress directory.

Task reads expose canonical assignment arrays while preserving scalar `domain`
and `category` as primary-label compatibility projections. Dataset filters accept
repeated `domain` and `capability` keys, with OR inside an axis and AND across
axes. `category` remains a deprecated capability alias. Environment assignments
are stored and displayed by task reads but are not a benchmark filter in v1.
Filters accept stable keys and exact controlled labels so the compatibility
`value` returned by facets round-trips for existing clients.
During rollout, dataset filters also match the legacy scalar values so existing
benchmarks remain discoverable before the controlled backfill reaches them.
Facet aggregation maps recognized legacy keys and labels onto the controlled
term and counts each benchmark once, while preserving unmatched legacy strings.
The backfill records unresolved attempts and orders never-attempted tasks first,
then the oldest unresolved attempt. A dry run freezes at most `--max-tasks` IDs;
an apply stage freezes its full eligible scope so unresolved tasks cannot
underfill the successful-task cap. The CLI retries unresolved tasks before
fresh tasks on resume and honors frozen IDs if publication scope changes.
It consumes the frozen worklist in bounded
pages, so model batches do not repeatedly scan and sort a large catalog. A task
in several canonical publications uses its newest
publication, with dataset id as the stable tie-breaker, as the authoritative
evidence context. Classifier
evidence is reconstructed from the retained immutable task bundle through the
same bounded extractor used by new publications. Since SN-U3 (2026-10-01) that
extractor takes a `TaskPath`: for a stored task it reads the manifest tree's files,
each fetched under its cap and held in memory, with the same leading-bytes limit
(`taxonomy_evidence._regular_prefix`), instead of a materialised copy. A missing or deterministically
corrupt bundle is recorded as unresolved and is never classified from database
metadata alone; transient storage and filesystem failures (`OSError`, `TimeoutError`, or
whatever the store's `ObjectStorage.is_transient` calls transient) abort the batch so the operator can retry. A rate limit from either classifier route aborts the batch
without recording a task-level unresolved result and returns temporary-failure
exit status 75. A transport failure with unknown provider cost records an
accounting error and blocks new scheduling until the named batch is reconciled.
Classifier calls run before task-identity locks are taken. Apply then takes the locks,
rechecks assignments, and persists only still-unassigned tasks in a short
database phase, which first locks the accepted tasks' rows and the member rows and task
keys their label triggers rewrite (`lock_task_writes`, 2026-12-05, STA-413). Since
2026-12-06 (STA-485) every label write (`persist_controlled_taxonomy`, as here and in a
publication, and `inherit_task_taxonomy`) first reloads the task rows it writes
(`populate_existing`), so `domain` and `category` are compared with and set over the
stored row, not values read before the lock that another writer may have replaced.
Composite database constraints require every assignment to
reference a classification run for the same task and taxonomy version.
Accepted task versions sharing a Harbor name are persisted in separate report
groups within the batch transaction.
Classification runs reject direct updates and deletes. Deleting the owning task
cascades its assignments and classification history so existing task cleanup
paths remain usable without weakening append-only behavior for live tasks.

The existing-corpus CLI also supports `--budget-mode application` with
`--budget-ledger` and `--total-cost-usd`. This mode uses an existing shared
OpenRouter key without requiring a provider-side cap; it requires subscription
fallback. A durable intent precedes each request; its durable response precedes
its exact cost record. Sampling, canary and apply stages share one
budget ledger and response cache. Unrelated key usage is never charged to it.
A classifier revision retains the ledger's original limit and all request costs;
only answers from the active classifier version are cached. Legacy intents
inherit the header's classifier version. Other budget identity fields remain
immutable, and each stage remains pinned to its classifier version and commit.
An interrupted paid request without a durable response blocks further calls;
the operator must supply the request id, actual cost and receipt reference to
append a reconciliation before resuming. A completed
response repairs a missing completion record without calling the provider again.
`--concurrency` controls simultaneous classification even with a cost threshold.
Ledger locks cover accounting writes while provider calls overlap. Identical
in-flight evidence on the same route shares one call. Once recorded spend reaches
the stage or cumulative threshold, new paid calls stop and in-flight decisions
finish; all completed charges, including overshoot, remain in the ledger.
Cached answers and free fallback calls can still finish at the threshold.
Each stage freezes its worklist and records
operation ids before database writes so a committed batch can recover without
repeating calls or exceeding its task limit. Unresolved attempts do not consume
the committed-task quota. Fresh tasks precede unresolved retries, which require
`--retry-unresolved`; concurrency is immutable when resuming a stage.
Cached decisions can commit at an exhausted budget without starting a new paid
request. Retryable batch records retain the original task request IDs and costs.
Cached responses record zero new calls or tokens; a fully cached decision is
marked reused. The default provider mode retains
its dedicated capped-key contract.

Backfill and publication share the flagged best-guess rule when both models have
usable low-confidence decisions. Backfill reports retain the actual subscription
route, and replay accepts a below-bar primary only under that marker.

Operators run the finite existing-corpus rollout explicitly. OpenRouter
responses retain exact decimal cost, token counts, resolved model,
and request identity at the adapter boundary. The rollout CLI requires a
dedicated key with a provider-side hard cap. Its reported remaining allowance
must not exceed the positive application budget; a lagging provider usage
checkpoint cannot relax this guard. Dry runs select deterministic, bounded
pages across current benchmarks and leave runs,
assignments, and compatibility projections unchanged. Apply opens and commits
one bounded batch per session and persists accepted decisions in one database
transaction. It prioritizes current publications, then historical reachable tasks,
and resumes from missing v1 assignments.

Before calls, an atomic JSONL journal records the frozen worklist, batch intent,
and provider usage checkpoint. It records classified task results before
provider postflight.
A restart restores cumulative spend and reconciles an open batch against the
checkpoint or immutable database state and dedicated-key usage. Each applied
batch records a unique operation ID on its classification runs, so recovery and
rollback cannot claim a concurrent publisher's assignment. Unknown spend or
backwards usage blocks new scheduling. When no batch is open, observed provider
usage advances the journal checkpoint. The CLI does not attribute that usage to
the journal unless a completed batch still has unresolved accounting. The CLI
charges later provider settlement to that batch before accepting the accounting
acknowledgement. One taxonomy-version session advisory lock on a pinned
connection prevents concurrent model-backed operations without holding a
database transaction open. A heartbeat cancels the batch if that connection is
lost. Reported and provider-observed costs remain separate until
the journal takes their conservative maximum. Explicit correction always
appends a new run and repoints assignments only after acceptance. Strict status
requires zero reachable pending tasks and zero unresolved latest attempts, so a
failed correction remains visible even while its prior accepted assignment is
still serving reads. The exact commands and acceptance evidence are defined in
the [controlled taxonomy rollout runbook](../runbooks/controlled-taxonomy-rollout.md).

Every pipeline activity reloads the requesting user's current database role
before reading curated task data or using the platform taxonomy credential. A
requester demoted after enqueue is refused as a terminal pipeline failure before
a cached report can be reused or a classifier can be called.

Dispatch freezes the admitted definition's task count into Temporal history as
the classification task budget; no platform ceiling bounds that count.
Classification then validates the curated manifest against the frozen budget
before reusing a cached report or calling either model route. A dataset worker
without a classifier credential fails the run as the non-retryable
`taxonomy_classifier_not_configured`. The failure message names the missing setting:
`GE_API_TAXONOMY_OPENROUTER_API_KEY`, or the unset one of the two gateway settings.
Publication persists classifications for every task with one array-bound id
list per statement, so a dataset over asyncpg's 32,767-argument limit publishes.
Reading the classification report is bounded at 128 MiB or 4 KiB per task,
whichever is larger, in both classify and publish.

### Evidence reads (2026-09-29)

The controlled backfill builds evidence from `TAXONOMY_FILES` (`task.toml`,
`instruction.md`, `README.md`, `steps/*/instruction.md`) read through the task's
layer manifest (`bundle_view`), not from a whole bundle copied into
`bundle_root`.

## Benchmark discovery

The Benchmarks screen filters current publications (one newest publication per
name) with searchable multi-select Domain and Capability selectors populated from
the controlled registry. URLs store stable keys, and the controls display labels.

The public landing shows the same benchmark total from one stored row,
`site_counts`. Its `benchmarks` is the
number of current publications (what `GET /datasets` returns as `total` to anyone)
and its `tasks` the distinct member tasks of current publications whose visibility
is `benchmark` (the signed-out rule, `visible_to(None)`). `refresh_site_counts()`
restates those two predicates in SQL (migration `20261102_site_counts_notify`).
Statement triggers on `canonical_dataset_publications` and `canonical_dataset_tasks`,
and a row trigger when a task's `visibility` moves into or out of `benchmark`, only
send a `site_counts` notification at commit; no recount or lock runs in the writer's
transaction. The API recounts after the notification, at most twice per burst, and
pushes the row to the landing's KV key when a count moved (`services/site_counts.py`),
so the landing can lag a burst of writes by a few seconds. A statement trigger on
`public_benchmark_parts` sends the same notification, and every pass also writes the
`site-benchmarks` key from the `card` parts (STA-169). `tests/test_site_counts.py` (deleted in STA-107)
checks the row against `list_publications` and `matching_members` after each kind of
write. Its `harnesses` is the length of `GET /agents/catalog`, the list the Harnesses page
shows, stored at each API start by `harness_library_count`: the roster and the maintained
catalog only change with a deploy, so no notification feeds it, and the same test checks
it against that route.

The same pass rebuilds the stored facet pairs (2026-11-14), single-select task
counts (2026-12-03, STA-226), and per-key viewer-only counts (2026-12-06, STA-465). `benchmark_facet_pairs` holds, for every publication with
members, each distinct domain and capability pair its `benchmark`-visible member tasks
carry (`services/dataset_facets.py`), `benchmark_facet_counts` (migration
`20261203_benchmark_facet_counts`, stamped by `site_counts.facet_counts_taxonomy_version`)
holds distinct member ordinal counts per publication for each single domain, single
capability, and `(domain, capability)` pair, and `benchmark_facet_viewer_only_counts`
(migration `20261206_benchmark_facet_viewer_only_counts`, revision `b4e9c1a7f206`,
stamped by `site_counts.viewer_only_facet_counts_ready`) holds per-`task_keys.key` counts
of non-benchmark members on current publications, rebuilt in the same transaction under
`REBUILD_LOCK` whenever stale marks appear or a stamp lags (event-driven only, with no
timer). Statement triggers
on `canonical_dataset_tasks` and `task_taxonomy_assignments`, and a row trigger when a
task's `domain` or `category` changes or its `visibility` moves into or out of
`benchmark`, add the affected publication ids to `benchmark_facet_stale`,
`benchmark_facet_count_stale`, and `benchmark_facet_viewer_only_stale` (so an older API
process draining earlier marks during a rolling deploy never clears newer staleness) in
the writer's transaction and send `site_counts` when they name one; statement triggers on
`canonical_dataset_publications` (`is_current` changes) and `task_keys` (filtered to
non-benchmark current canonical members) mark `benchmark_facet_viewer_only_stale` alone. A task in no publication marks
nothing; a TRUNCATE of either table marks every publication with stored pairs. Since
2026-11-15 until STA-107 deleted them, `tests/test_benchmark_facets.py` held one post-build
case per trigger, each checking the write marks its publication and the counts move. The index plans of the
rebuild and the read are no longer tested (STA-107 deleted `test_benchmark_facet_plans.py`). A writer
adds no mark for a publication that already has an unlocked one: it takes a key-share
lock on that mark instead, so marks stay at about one per publication even when no pass
drains them; two writers whose first writes to a publication are both uncommitted each
add a mark, and a pass deletes both, as `tests/test_benchmark_facets.py` held. After
its recount, each pass takes an advisory lock, deletes the committed
marks no open writer holds and rebuilds only those publications' pairs in the same
transaction. A held mark stays for the pass that the writer's commit sends. Neither the
writer nor the pass waits on the other. The first pass after migration `20261114_benchmark_facet_pairs`
builds every publication and then sets `site_counts.facets_taxonomy_version`; a pass
that finds another version rebuilds all again, unless that version's registry terms
were stored after its own. That keeps the older process in a release overlap from
rebuilding the newer one's pairs; the older process reads facets live until it stops. A failed rebuild
leaves its marks, and so does a notification lost while LISTEN reconnects, though the
reconnect itself now runs a pass. The read takes each marked publication's pairs live
from its `benchmark` members, looked up by the marked ids it reads with the taxonomy
stamp, so facets stay exact until the next pass drains the marks. The count statement
also returns the marks its own snapshot holds; when a writer committed a mark after the
first read, such as a newer version of a benchmark, the count runs again with that
publication read live, so the response never mixes the old catalog with the new one.
It also returns the taxonomy stamp its snapshot holds; when a newer release's process
rebuilt the pairs for its own version after the first read, the count runs once more
live, under the reading process's version.

The benchmark detail task view labels its second facet and table column
Capability. It still sends `category` to the task-facet and task-list endpoints;
that compatibility scalar receives the primary controlled capability label when
classification is applied.

`GET /datasets` accepts `q`, repeated `domain`, repeated `capability`, the
deprecated `category` alias, and `search_tasks` (false by default for API callers).
`q` is split by `split_words` and is not trimmed first. A `q` with no words, such as only
spaces, NUL or U+0085, adds no keyword filter and starts no task search (STA-938).
Without task search, each word of a keyword search must be a literal substring of the
benchmark's name, organization and description as `datasets.search_text` stores them,
lowercased by the same Python 3.13 rule (ADR-0026 decision 5), or lie inside a token of
the benchmark's stored word set (`okf/architectures/catalog-search-index.md`, Library word
sets): its benchmark members' names, titles, summaries, domains, categories, tags,
taxonomy labels and generated metadata, MCP server names included (2026-12-09, STA-469).
A task's text is found after the next catalog-index build, so right after the migration that
adds the word sets, until the first build commits, a keyword finds benchmarks only by name,
organization and description, over Zero and REST alike, for every signed-in viewer.
Different words may come from different tasks, and with no taxonomy filter a card has no
`matching_task_count`, so the page drops its "N matching tasks" line for a plain search.
With task search, it also examines member-task name, title, summary, domain, category,
tags, and taxonomy labels through the index, on one task. The Benchmarks page sends no
`search_tasks` and ignores it in legacy page URLs. Keywords use
[ranked search](../architectures/catalog-search-index.md#ranked-http-search).
Open More filters for App, Named MCP, declared and empirical difficulty and runtime bounds.
Ranked cards with matching tasks link to [Task Search](../architectures/catalog-search-index.md#task-search).
Search never fetches bundle contents or instructions. Domain and category are exact matches and must
hold on the same visible, publication-pinned task. A task keyword match must
hold on that same task; a benchmark metadata match qualifies its taxonomy-matching
tasks without requiring them to repeat the keyword. A keyword search reads the catalog search
index (`okf/architectures/catalog-search-index.md`) when task search is enabled; each word must
appear, and different words may match different fields. Without task search, API requests match
benchmark metadata only. The builder's benchmark search also sets `search_metadata`, which adds a
match in a generated metadata value (`okf/architectures/benchmark-builder.md`). `GET /datasets` never
sets it, so listing results do not include those matches.

Published task inspection uses the same immutable bundle identity pinned by the
catalog. The tree request reads the layer manifest; a file click then retrieves
only the selected content-addressed UTF-8 blob after applying task visibility.
It does not scan the dataset, mutate a draft, or materialize the full bundle.

Filters apply before pagination and ordering-digest calculation. Scored-run
counts retain their existing visibility and grade eligibility rules. The response
adds nullable `matching_task_count`: populated for taxonomy or task
search, otherwise null. `task_count` remains the full publication inventory.

`GET /datasets/facets` takes the same filters and returns `domains`,
`capabilities`, and a compatibility `categories` alias. Each contains stable
keys, labels, values, and distinct benchmark counts. Counts represent distinct
current benchmarks with matching visible members, not task totals. Each facet
applies the other filters while omitting its own selection. Blank labels are
omitted; options sort by count descending, then label. During the controlled
backfill, members without a v1 assignment contribute their legacy scalar as a
temporary key, label, and value so existing filters remain discoverable.

Current-publication selection uses PostgreSQL `DISTINCT ON (name)`, ordered by
creation time and dataset ID descending. Facets count distinct current publications
per term over pairs. Once the stored pairs are built for the current taxonomy
version, the pairs are the stored rows of unmarked publications, the live pairs of
marked publications' `benchmark` members, and those of members this viewer may see
whose visibility is not `benchmark`, found through the `tasks` visibility index. A
`q` with `search_tasks=true` and any request before that build read the pairs live
from the members the viewer sees. Since 2026-12-02 (STA-261) that text path reads them
from the task ids the catalog index returned, ordered by task id, instead of scanning
every member of every publication the words reached; in the plan measured below each
of those lookups is an index probe. On 2026-12-02 the shared catalog (17,792 tasks
matched `health`, 348,052 memberships, 883,807 assignments) measured 691 ms of
statement time before and 338 ms after, median of nine interleaved warm runs. Its
counts were compared read-only on the same catalog against the previous statement for
`health`, a domain filter, a capability filter and `database`, and are equal. One rule
in `facet_pairs` makes the stored rows, the viewer's addition and the live pairs: an
axis's assignments override the task's legacy label, and a non-blank legacy label maps
to its registry key. Each axis applies the other axis's selection to the pair's other
key, so domain and capability still match on the same task. Counts and visibility rules
are unchanged.
`tests/test_benchmark_facets.py` checked every viewer against the previous statement until
STA-107 deleted it.

Pending keywords survive changes to domain, category, or task-search scope.
Clear filters and browser navigation discard pending keyword edits.
The screen persists controls in URL parameters, debounces keywords by 300 ms,
and cancels obsolete requests. Query keys include identity and filters. The URL, the
query keys and REST's `q` drop only the word separators at the keyword's ends (NUL,
U+0085, U+001C-U+001F and Python whitespace), so U+FEFF and letter case stay as typed (STA-938-B). The
frontend does not walk the task corpus to derive filters. Every datasets page
advertises `filtering_supported: true`; filtered reads require that capability
on every page, so an older server that ignores query parameters produces a
filtering error. The web tests the built filter string with `toString()`, not
`URLSearchParams.size`, which Safari 16.4 and Chrome 111 lack (STA-1605); before that,
a filter on those browsers returned the unfiltered list instead of the filtering error.
Unfiltered reads retain compatibility with older servers,
including the corpus fallback when the datasets endpoint is unavailable.

A read-only inspection on 2026-09-08 found 157 current benchmarks, all with
descriptions, 84,623 task memberships, 230 domains, and 189 categories. These
are a dated development-database snapshot, not fixed acceptance totals.

Each benchmark card can open a read-only community leaderboard for that exact
publication. Its table scrolls after four measured rows, with sticky column headings
and keyboard-accessible vertical and horizontal scrolling. The endpoint keeps the publication's pinned task set and visibility
rules, and counts a run of any public version of a pinned task up to the pinned one
(2026-10-12), so republishing a task with changed bytes never drops earlier scores: a
round row says how many of its tasks ran on an older version, the incomplete-round panel
shows the version each missing task needs, and a rerun on the newer version replaces the
older run in that round. A run attached by name whose bytes no task row names stays off. The rules: only public, complete rounds spanning every required task are ranked,
and each score is the mean of one primary score per task. Since 2026-10-21 the rounds
are numbered from stored outcomes, and the page says "Scores are still updating." or
"Scores may be stale" when a public pinned task's family waits in the score queue or its
last projection failed (`scores_updating`, `scores_stale`). A member its author made
private is left out, so the flags never reveal a hidden family's projection (PR 1140). Rounds are communal:
anyone's comparable runs fill the same round, and each round lists its
contributors with their task counts. For every viewer, visitors included, the
response also counts the rounds that remain completable by fresh launches and
returns the requested `incomplete_offset` entry, ordered by highest coverage and
then earliest reachable round. Since 2026-11-27 a read that also sends a round key
(`config_digest`, `round_pool` and `round_number`; sending only part of it, a lone `config_digest`
included, is a 422) returns that round at its current `incomplete_round_offset` while it is still
incomplete, else the `incomplete_offset` entry. The key carries the published digest. A first
statement finds the stored digests that publish as it (`_held_round_digests`), and no later score
changes them. The page statement then picks that round and its place among the incomplete rounds
in its own snapshot (`_nearest_incomplete`), so a score committed between the two statements
cannot answer another round. A read with no key skips the digest lookup for a held
round. Kind and seat filters have a separate [lookup for older rounds](../architectures/analyze-board.md#a-public-datasets-group-boards).
Completion planning still takes `config_digest` alone as the configuration at the panel's
position. Neither route limits the digest's length. A digest naming no round reads as no key
here, and completion refuses it as a round that moved. A non-public missing task, or one this viewer
cannot open, excludes the candidate for that viewer, while a failed or invalid
attempt leaves that task missing and does not consume a scored-round ordinal.
The progress projection includes the coarse agent and judge credential routes and
persisted digest a contributor needs to add runs to the round, but no credential
id or secret. Its agent route is null on every lane when the round's trials ran on more
than one route, and the panel then names no agent route. A round whose document holds Studio load settings publishes instead a
digest over the identity fields it shows (extra arguments as their fingerprint, no route) and its run's
environment, a lane identity that keeps rounds on two lanes apart, since the
persisted digest is over their text and a guessed list could be checked against it;
the persisted one stays on the server (`stored_digest`) for completion's source lookup.
Opening the table
or a missing-task link does not create a run, alter membership, or publish data.
Rows are separated by the persisted evaluation-configuration identity, including
reasoning effort but not the judge (since 2026-10-08 a round is its model's, and each
row lists its `judges` with a trial count) or the agent's credential route (since
2026-10-30 an API key and a sign-in of one setup fill one round, and a private
benchmark's rounds follow the same digest), so catalog metadata is not used to guess
whether two historical evaluations are comparable. Snapshot sequencing counts
only eligible completed grades, so failed or invalid trials cannot shift anyone's
scored rounds; jobs with no submitter pool like any other run and are credited
"Imported". A successful agent retry, or a run group's slot replacement, retains its
retry chain's root ordering and can fill the position its failed predecessor never scored. The public
response projects only display-safe model, quantization, harness, reasoning,
option, and judge selectors; it does not expose credential or funding-route
fields from that persisted identity. The shared mapper in
`leaderboard_serialization.py` supplies those public fields and merged judge counts
for public and private leaderboards; moving it does not change serialized values
or public digests.
Attempt totals include both agent-job retries and grader regrades, while imported
evidence remains classified as imported after a regrade replaces its root trial.
Another judge's grading of a run (`grading_purpose = "additional"`, 2026-10-23) is not an
attempt: `attempt_count` joins `replace` regrades only, and such a grading never changes
which trial a leaderboard counts.

The stored leaderboard API reads the [workflow summary](../architectures/analyze-board.md)
and current public task flags in the same snapshot as the rounds (STA-1841). Its `workflows`
counts cover the offered rounds across pages. The builder combines seat facts
from counted roots and step scores from counted grades. A withdrawn header returns Building
without the summary.

The benchmark's Leaderboard tab walks enough bounded response pages to render the top 1,000
completed rounds in one table without completed-round navigation, and
labels the total when more exist. A first read that fails shows its message with a Try again button, and the tab sends
its `page_load` mark only once a read has answered and the board is not `building` (2026-12-02, STA-290). It
accepts the aggregation only after two consecutive passes return the same ordered
public row payloads, and restarts when a concurrent completion or regrade changes
them. No row identifier is exposed; the stateless table uses a position-scoped
render key. Its Contributors column and the incomplete-round section credit people
by `contributor_label` (display name, else "Contributor"), never by email or id; its Cost cell prints
recorded and estimated round costs without an `estimated` label (`leaderboardRetainedCostLabel` in
`benchmark-leaderboard.tsx`, 2026-11-18), keeping `cost_covered_tasks/task_count` beside the amount and
`pricing_basis` when present (else `<covered>/<total> tasks reported cost`) in the hover title.
Since 2026-12-19 a run's recorded or retained cost carries no `estimated` word on any view:
completed-runs, Run scores, trial, task and live transcript views and the public site's run cells
show an estimate bare like a recorded total (`retainedCostLabel`, `retainedRunCostsLabel`,
`public_run_labels.cost_label`), keeping only `· partial`, on every lane and harness. Pre-launch
spend forecasts (launch, retry and add-judge panels) still say "estimated $X".
The Standard and Model groups tables offer Columns to hide or show individual columns; all are
visible on a fresh mount and the choice is not saved. Standard lists judge model names with full
judge details on hover or focus, and contributor names without task counts in the completed table;
the incomplete-round panel retains its counts.
The "Closest incomplete round" section shows judge selectors and agent options,
reports the exact incomplete-round position and missing total, navigates between
reachable configurations, and pages visible task links independently so a contributor
can launch only the work needed to complete that configuration. An open panel
re-reads when the dataset's rounds header is built or a writer sends
`leaderboard:<dataset id>` ([live-events.md](../architectures/live-events.md)), or while
scores are updating (`scores`), not when its browser window regains focus (2026-11-27),
and clamps a selection whose round completed between refreshes so remaining incomplete
rounds stay reachable.
A completion leaves out tasks a starting or open campaign of the same round holds as claimed or
running, matched on the campaign's digest once a task scored and on its locked harness,
version, effort, provider and model before that (the provider since 2026-11-03), and for a
pooled row on a version its group admits whose model list, if any, names the model, so nobody pays for one task twice (since
2026-10-31, on every lane). When those tasks are all that is missing, the plan answers 409
`{reason, campaign_id}` saying a campaign is running them, and the panel links to it. A plan
that skips only some held tasks names that campaign as `campaign_id`, and its confirm links to it
too. A returned task or an ended campaign's task is planned. Convert to Campaign beside Complete this round
turns the round into a campaign with its scored tasks finished ([campaigns](../architectures/campaigns.md)).
Both views show a round's frozen model values after its model and variant
(`frozenSuffix`): the recorded parameters, then the load settings as the
leaderboard publishes them, extra arguments as their fingerprint. Two rounds on one
model that differ only in those values would otherwise read alike.

**Complete this round (2026-10-01).** `GET /datasets/{id}/leaderboard/completion?config_digest=&incomplete_offset=`
(signed-in only) returns the run-group requests that run every task the round at that
panel position still misses with its exact configuration
(`services/round_completion.py`). A source trial with a recorded agent failure is rerun,
not regraded, even if it retained an output. `config_digest` is the digest the panel showed; when an incomplete round sits at that position, a
mismatch (including a digest that names no round) is refused as a moved round with 409 and "the
incomplete rounds changed since this page loaded; refresh and retry", and when none sits there
it is refused with 409 and "this round is complete or no longer offered; refresh the leaderboard". The Library panel sends the public configuration
digest, pool and round number it received. The server resolves the stored digest without
publishing it for Studio load settings. Completion and campaign conversion ask for a
refresh if the displayed key changed. Pool and number narrow the match when rounds
share a public configuration digest. Completion replays `execution_snapshot` of the newest job that
produced the round's persisted digest (targets or the persisted model route, agent kwargs, judge
env, gateway, lane); it prefers a job graded by a judge the round shows (when the caller keeps
its judge) and run on the credential route the round shows (when all its trials used one),
since the digest leaves both out (since 2026-11-03; only among jobs of the first funding tier
below, so it never outranks a job the caller's key can fund, and otherwise the closest match,
newest first). It pins `harness_versions` to the round's observed CLI version (a round whose
stored version is not a bare version is refused with a reason that quotes it and names the
repair, not a 500, for every harness and lane, regrade-only plans included), and
binds the caller's own usable judge credential with the source's provider and kind. A
refreshable Codex or Grok sign-in remains selectable after its access token expires;
submission refreshes it and refuses an expired token that cannot be renewed. A
round can hold several agent routes, so the source is the newest job whose agent route the
caller holds a credential for (a job credential, or the key on an own-key gateway route; since
2026-11-11 any kind that job's own CLI takes counts, read from its trials' `harness`, as a pooled
row can mix CLIs, while a gateway route's key counts only for its own kind, as the gateway the
replay keeps takes nothing else; `_usable`), then the newest job naming no credential; with neither, the newest job's refusal names the route
to add, on every lane. Since 2026-11-11 the agent runs on any of the caller's live
credentials of the source's provider in a kind the CLI's registry row takes
(`_agent_credential`; an own-key gateway key keeps its own kind), the source's kind first, so a
sign-in can complete an API-key round and the reverse. A proxy round offers only
saved CLI API proxies for that provider. Native rounds exclude proxies because
the result would count toward a different round.
`agent_credential_id` picks one of them; another user's or another provider's is refused with
409. A round that ran on no credential takes none, so a pick is refused with 409 naming what it
ran on: "the owner's keys", or "a self-hosted model" (read as the owner's keys until
2026-11-14, #1581), and the confirm names no payer for a self-hosted plan. The response's `agent_credentials` lists them, and the pre-filled cap follows the pick.
The confirm shows an "agent credential" select when there are two or more and re-plans on a
change. Convert to Campaign starts on the same plan, so it runs on the pick too. Since
2026-11-13 (#1784) the confirm's roster read names the planned credential (`credential=`),
because the roster loads only the preferred choice's model list and the ones a read names.
A round recorded at the CLI's default (`reasoning_effort` `provider_default`, from a launch
before every launch had to name a level) is planned with `keeps_default_effort`, so the
replay sends no level, as the round's runs did, and its trials land in that round
(`okf/architectures/run-submission.md`).
A gateway run's target is rebuilt from its `job_gateway_routes` model through
`gateway_selection_id`, the id the launcher sends: its Harbor model name is the gateway's
wrapped one (`openai/openrouter/...`), which `POST /run-groups` refuses, so until
2026-10-06 the server refused its own plan for every gateway round.
It refuses with a named reason (409) rather than guessing: a moved round, no replayable
platform run (CLI imports only), a deployment that cannot pin versions, a version
`freeze_launch_versions` no longer admits, or a missing credential route. Tasks the
caller's earlier completions still run (initial attempt or a retry, read from each
slot's current execution) are left out of the plan; when none remain it refuses and
names the running group. Since 2026-11-12 the plan names no continue-until-budget, since
each task's task.toml decides it. A round holds a setup's tasks whether they continued and
however their image was made (`ROUND_EXCLUDED_PATHS` in `evaluation_config.py`, on every
lane; [run submission](../architectures/run-submission.md)), so the plan offers every
missing task and opens no task bundle. Gaps over
`RUN_GROUP_SUBSET_LIMIT` tasks split into several requests; each idempotency key hashes
caller, round, task set and the whole launch plus an attempt count, so a double click
replays one group and a finished attempt that left tasks missing gets a fresh key. The
web panel's "Complete this round" button, the round's primary (accent) action directly
under its progress line, confirms the plan's own task count with an "At most N at a
time" cap (pre-filled from the plan, which carries the subscription default when the
agent or judge route is a subscription, else blank for every task at once), re-plans
at launch (asking again if the round changed), and posts each request unchanged, or
with the edited cap, to
`POST /run-groups`, so admission, spend and the platform-funding rule apply as usual.
Since 2026-11-03 each field the caller has not typed in refreshes from every new plan (a
judge or version re-plan, or a launch that finds the round changed), and a refusal another
judge cannot fix drops the judge and version picks, so the next "Complete this round" asks
with the round's own.
Since 2026-10-08 the judge is not the round's identity: optional `judge=NAME=value`
selectors and `judge_credential_id` replace the source's judge env and credential in the
plan (and its idempotency key), and the response's `regrades` names each missing task
whose caller-owned trial in this configuration recorded an agent result but no complete grade (`complete_grade`),
ran the current task revision and keeps evidence `retry-grading` accepts; on Docker,
GKE and GCP Batch, a source-only replacement whose original agent outcome is missing,
ambiguous or failed is planned as a new run instead of an unaccepted regrade;
those tasks leave the run-group requests, and the confirm posts each to
`POST /trials/{trial_id}/retry-grading` with the same judge; the launched line counts
the re-runs and accepted regrades, not the plan's task count, and a task whose regrade
is already queued or running is left out of both lists (2026-10-10). The confirm shows the
model locked, each task as a re-run or a regrade, and the round's judge (with several,
the one that graded most of the round, since 2026-11-12) or the
launcher's judge picker; a judge change re-plans inside the open confirm. A refusal only
the round's judge route causes (the caller holds no credential of its provider and kind)
answers 409 by default with `{"reason", "judge_replaceable": true}` instead of a string, and the
confirm opens with the model locked, that reason shown and "Choose another judge" picked. Since 2026-11-03 the route's admission, deadline, judge parsing and 409/503 shapes live
in `routers/round_completion_http.py`, which the private and model-group completions share
and whose `ROUND_COMPLETION_ERRORS` every completion and round-gap route publishes in OpenAPI.
All four completion GETs accept `include_refusal=true`, which returns mapped refusals as
HTTP 200 `{kind: "refused", detail}` with the same string or object detail the default
409 carries. The web opts in and accepts the legacy 409 from older servers. Other
errors, round-gap reads and campaign writes keep their status and body on every lane.
Each completion GET that reaches `completion_preview` logs `completion_outcome` and its
stored-page, fold/live gap, `_source_job` and `_agent_credential` stage times on
`api_request` (2026-12-16; `okf/architectures/gcp-control-plane.md`).
The successful response adds `harness_versions` and `harness_version`: an exact round (this route's
Standard rows) lists its one source version, while a pooled model-group round lists every CLI
version the group admits for the model, newest first, and `harness_version` is the planned one.
The panel moved to `web/src/components/round-completion.tsx` unchanged; since 2026-11-06 its
confirm has no spend-limit field (the per-run spend limit was removed).
Since 2026-11-27 Complete this round holds its round from opening the confirm until Cancel, or
Done beside a launch's result, whether it launched, was refused or failed. While it is held,
the card's progress reads send the round's key, so a `leaderboard:<dataset>` re-read that puts
another round first answers the held round at its new place: its launch plans at that offset
and its missing-task pager pages it. The action is keyed by the round's digest and key
(`progressActionKey`), so a move does not remount it; once the round is no longer incomplete the
card shows the copy held at opening (`heldRound`). The card skips its offset reconcile while the
round is held, and after release until the unheld page's own read answers, because the held page
shown in its place (`progressPlaceholder`) carries the held round's offset.
Paging to another incomplete round releases it. The unheld card's missing-task pager returns to its first page when the shown round's `progressActionKey` changes, so another pool's round with the same digest and number resets it (2026-12-02, STA-290).
A dataset card's Model groups view (`Yours` and `Public`) offers its groups' rounds the same
way (`okf/datasets/custom-benchmarks.md`, "Complete this round"). A task the caller's own completion
is still running is left out only of a round that completion fills (an exact row's CLI, version,
options and skill overlay, or a pooled row's model, effort and an admitted CLI version); before 2026-11-03 it
was left out of every round on the dataset. A self-hosted completion targets its endpoint's
`sh-` alias, so its model is read from the running job's gateway route (`self-hosted/...`,
the name the round's identity carries). The replayed source also prefers, among its first
funding tier, a run whose judge key the caller holds a usable key of the same kind for.

The dataset Tasks view alone enables its task page, taxonomy facets and membership
count queries. Leaderboard, Runs and Analyze keep the dataset header read without those task reads.
Hidden task histories pause polling and continuation reads, then resume when Tasks opens.

Inside a benchmark, expanding all results sends only the task ids on the current
visible membership page to the bounded task-run batch read. Individually opened
rows join the same batch and refresh as the other visible expanded rows. The response groups
completed graded runs of every version of each task (same `org/name`, each run
marked with its version) back under those tasks. Membership adds an explicit
`graded_trial_count` beside the job `run_count`; the task toggle labels graded trials.
The Graded trials column shows that count. A row and Show all open a task with a graded
trial or a listed run, such as the owner's ungraded import (2026-12-22, STA-1077); a task with neither stays
collapsed, and missing counts are checked only when the membership read is truncated.
Trial counts apply completed-job eligibility plus authoritative-trial visibility, and
both counts and the catalog `scored_run_count` leave out a run that a later succeeded
run replaced and any regrade of it, on every lane. They take the rule rounds use
(`agent_receipts.replaces_its_ancestors`): a grade-only slot replacement counts as its own run.
Individual trial details are deferred until a group expands, then loaded in serial
batches of at most 100 IDs without changing the retained trial count or outer viewport.
The response exposes whether an individual
task has more runs. Each task expansion scrolls independently and loads those
older runs automatically as the user approaches the bottom, using an offset on
the same bounded task-run batch endpoint. Without IntersectionObserver,
a measured short list fills until it can scroll or reaches the end. It does not widen task visibility, change publication
membership, or treat the displayed page as the benchmark's full task set.

## Beast-Native Publication Pipeline

The publication pipeline transforms raw local benchmark directories into published catalog entries on the central platform:

```
[ Beast Build Server ]
        |
        v  (1. Run Dataset Adapter)
[ Local Harbor Tasks ] ---> (2. Validate task.toml & Schemas)
        |
        v  (3. Upload Blobs to CAS)
[ GCS Content-Addressed Storage ]
        |
        v  (4. Emit harbor-dataset-manifest.v1.json)
[ Dataset Manifest ]
        |
        v  (5. dataset_publish activity: HarborDatasetImporter)
[ Standard Environments API ] ---> (6. Atomic Transaction) ---> [ PostgreSQL Database ]
```

## Publication Outcomes

A dataset row carries no lifecycle status column, so `draft`, `published`, `deprecated` and `archived` are not stored states. An import records one `import_attempts` row per attempt with status `accepted`, `duplicate`, `refused` or `unsupported`; only `accepted` and `duplicate` rows carry a `dataset_id`. A `refused` or `unsupported` row still keeps the dataset name, version and source revision the manifest declared when it parsed that far (`_record_attempt`), and nulls otherwise.

## Shared API readiness contract (2026-09-10)

The shared API schemas exposed `rebuild_required` on execution-lane readiness
from 2026-09-10 until 2026-09-23, when runner code began shipping per job and the
field was removed with the rebuild queue. Dataset publication and taxonomy fields
retain their existing meaning; see
[run submission](../architectures/run-submission.md#runner-image-readiness-2026-10-01).

The same shared schema now exposes server-authoritative credential options and
credential-bound agent model routes for CheaperInference. These fields affect
run setup only; dataset identities, filters, manifests, and publication states
remain unchanged.

## Anonymous dataset reads (2026-09-25, 2026-09-30)

`GET /datasets`, `/datasets/facets`, `/datasets/{id}` and `/datasets/{id}/leaderboard` accept no credential and answer from benchmark tasks only; `/datasets/{id}/tasks` stays 401. The web no longer uses them: since 2026-09-30 every page needs a session and the web bridge answers a signed-out caller 401, so the visitor benchmark index and leaderboard are gone.

`GET /datasets/{id}/analyze?group_id=` (2026-10-27; per group since 2026-10-28) needs a session and a saved group. It returns that group's stored Analyze board ([analyze board](../architectures/analyze-board.md)), and answers 404 for an unknown dataset, a group the viewer cannot read, or one with no board stored yet. `GET /datasets/{id}/analyze/status` answers the same viewers with the board's ids, score flags, regrade counts, per-viewer `judging` and `invented_claims` summaries, whether Zero serves the viewer the board and, since 2026-10-30, `building`: a saved or newly published group whose board is only a placeholder with its mark. Since 2026-11-13 it also says `run_in_progress` for a board held for a run still going (a score mark), whose statistics are built once at the run's end. A read that sees any other mark starts the dataset's board rebuild, and a held board's read starts none; publish and group saves mark instead of rebuilding in their commit. `GET /datasets/{id}/analyze/new-trials` (2026-11-01) answers the same viewers with the trials no report they may read has read, and which of them they may send to an analysis ([analyze board](../architectures/analyze-board.md), "New trials"). Since 2026-11-02 the three routes also take `settings_id=` for a model setup's board in place of `group_id`: a public setup's for any signed-in viewer, a personal one's for its creator alone; a read names exactly one of the two (422 otherwise). Since 2026-12-09 `/analyze` builds its body as the custom benchmark read does: the board's stored part texts spliced, parsed only where this viewer's read changes them ([analyze board](../architectures/analyze-board.md)).

`GET /datasets/{id}/analyze/status?settings_id=&include_refusal=true` returns the
[setup refusal result](../architectures/analyze-board.md#reading-a-board) when a
readable stored setup covers a trial the viewer cannot read. Since STA-1034-G4
([ADR-0125](../adrs/adr-0125-authorized-analyze-board-grants.md)), `/datasets/{id}/analyze`
and `/datasets/{id}/analyze/status` also read `analyze_board_grants` / `analyze_board_states`
(`owner_kind = 'dataset'`, priority order `(priority ASC, key ASC)`) before falling back to
`_checked_dataset_board`, and `/datasets/{id}/analyze/status` accepts `include_pending=true`
to return `{"kind": "pending"}` while an authorized dataset grant is owed.

## Leaderboard groups on a public dataset (2026-10-28)

`/datasets/{id}/leaderboard/groups` (`services/dataset_groups.py`) keeps a dataset's saved groups, each a `leaderboard_groups` row of one of two kinds. A group has no watch: Analyze runs only when someone starts it (`okf/architectures/analyze-board.md`, "Run ends"). Every route needs a session. These rules decide what a user sees:

- **A public group is an admin's.** Every signed-in user reads it; only an admin creates, changes or removes one (403 otherwise). The exception is `Community`, which a finished campaign creates or extends (`publish_campaign_group`, since 2026-10-31): the sweep writes it, and an admin can still rename or change it.
- **A custom group is its creator's alone.** Any signed-in user may create one; another user's list omits it, and their page, board, update or delete of it is a 404.
- **A public group scores the community pool; a custom group scores that pool plus its creator's own runs on the dataset**, each attempt once.
- **A group's kind is fixed at creation.** An update keeps the stored kind whatever the request sends; a non-admin copying a public group saves a custom one.
- **A dataset group combines task versions** (422 for `separate`) and has no legacy group. Its name is unique among the viewer's groups of its kind (422), so a custom group may share a public group's name; the bar labels each public or yours.
- **An update names the version it read**; a stale one is a 409. A group comparing a task its viewer cannot see is unavailable, and saving it back as read keeps its stored definition.

`GET` lists the public groups, then the viewer's own, with the member families, the harness versions seen in the viewer's pool and the `[provider, model]` pairs run on each version (`harness_models`) as editor choices. Its `opens_group_id` names the group Analyze opens when none is chosen (2026-12-22, STA-1240, `okf/architectures/analyze-board.md`): the first listed group with a ranked row whose counted trials this viewer may read, else null; with one group listed there is nothing to choose, so it reads no board and answers null. `read_dataset_groups_to_open` adds it for this route alone, so no save reads boards for it. A group's per-version model lists, refusals and "Model not allowed" exclusion follow the custom benchmark rule (`okf/datasets/custom-benchmarks.md`), on public and custom groups alike. `POST` creates one (`kind` public or custom), `PUT /{group_id}` replaces one, `DELETE /{group_id}` removes one, `POST /preview` scores an unsaved group without saving it, and `GET /{group_id}/leaderboard` is a saved group's ranked page with one partition. A save or delete recalculates that group's board before it commits.

The public benchmark leaderboard also has the optional `Grouping: Model groups` view.
Each dataset card remembers its viewer's Standard or Model groups choice in browser storage.
The [Leaderboard grouping rule](custom-benchmarks.md) matches the opening audience and setup ID
for that card. If the opening read fails, the card uses the remembered choice or, without
one, Standard. The URL can select an audience but does not set the grouping.
With no applicable remembered choice a dataset card opens on Model groups when the
viewer's own setup holds a group (audience Yours), else when the public setup does (Public),
else on Standard; `GET /datasets/{id}/leaderboard/model-groups/default` answers which, and
names each audience's saved setup (`settings_ids`).
A visible cold Model groups first page or a named Standard group page can wait
up to one second for live coverage after Zero confirms it has no stored row.
The Library Standard completed-round table has its own stored REST read.
Its Model groups rows follow the custom benchmark round rules: pass@k over every attempt, no "Next"
marker or "partial" usage label, and an unfinished group unranked ("—") in a lighter font with
its figures so far. The Standard view's closest-incomplete-round panel adds `score_so_far`,
the mean reward of the tasks the round covers so far, shown as "Mean so far" in the same
lighter font (the panel's `section=progress` read computes no cost or runtime).
Model groups without `leaderboard_models_audience` opens on that audience too, and choosing
an audience writes it to the URL.
Its `/datasets/{id}/leaderboard/model-groups` page, `/settings` reads and writes, and
`/preview` use the same shared task selection, exact model/reasoning identities,
version boundaries and complete-round scoring as custom benchmarks. `kind=custom`
selects the viewer's own setup and community-plus-own evidence; `kind=public` selects
the public setup and community evidence. Lab users can edit their own custom setup;
every signed-in user reads the public setup, and only admins change it.
Public task and version choices include benchmark tasks and listed accepted tasks,
using the community scorer's visibility rule. Standard's groups and Community remain separate.
Both preview and save reject unknown fields. Empty setups and future identity and
version allowlists remain valid.
Public setups survive preparer deletion and rebuild from community evidence without
that account; personal setups and their model groups are removed with their creator.
A score change marks every setup of the dataset, and a publish marks them by definition.
The owner workflow stores each in `analyze_dataset_model_stats` (2026-11-02): the public
setup from community evidence, a personal one as its creator. A read is served the stored
page when the reader may read every trial it covers, answers Building while the page's
definition is being rebuilt, and otherwise scores the setup's folded totals, the community's
rows or its creator's (STA-156, `okf/architectures/analyze-board.md`). Zero serves a public setup's page and board to
every reader who may read all its trials and see all its tasks (`reads_stored_setup`),
and a personal one's to its creator alone
(`okf/architectures/analyze-board.md`, "Model-group leaderboard refresh").
A late save from a closed audience editor cannot close a newer draft; its completed
write still refreshes the original audience's data.
Successful evidence refreshes clear retained or pending previews in both audiences,
including evidence outside the saved filters, while preserving the unsaved rules.
Pooled dataset evidence links to its Trial page; its pool id is not a run-group id,
so the view omits the Run link. Unavailable saved task scopes return 409.

For Dataset Standard, the Leaderboard joins the header's `task_modes`, the workflow modes its public
tasks declare, with the modes of its rounds when Zero supplies them. A declared team can open with no rounds. Standard and Model groups
share the [roster and facet controls](../architectures/ui-lab-consoles.md). A link that names a
step keeps the Step selector visible even when the comparison lists no steps.

Outside `local`, only the owner starts a dataset pipeline. Classification spends the owner's taxonomy OpenRouter key, or the owner's saved key behind the gateway settings. `POST /dataset-pipelines/{id}/runs` returns 202 when accepted, 403 without owner-key spend, 404 for an unknown definition, 409 when blocked or a run is unfinished (naming the run), and 503 when workflow dispatch fails. The orchestrator also refuses a queued run whose requester is not the owner (`dataset_requester_not_owner`).

A failed pipeline run records `error_code` and, when the failing activity's message says more than its code, `error_detail`; both appear in the run response and on the settings page (a full-admission refusal names the offending task there).

Since 2026-12-02 (STA-219), Dataset imports reads the existing pipeline
definitions and runs from Zero's published display fields; it adds no table or
migration. The ordered pages retain the existing 50-definition and 25-run page
sizes and exact totals. Definitions sort by `catalog_dataset_id`, `manifest_path`
and `definition_id` ascending; runs sort by `created_at` descending then `run_id`
ascending, matching REST including each unique-id tie-break. Signed-in reads keep
the REST audience; the Settings page and mutations remain admin-only. Writes
continue through REST, and REST supplies the existing page when Zero cannot
answer. Committed writes reach open lists through replication. Mixed-case and
Unicode name collation may differ between PostgreSQL and SQLite, and millisecond
timestamps may collapse sub-millisecond ties; both differences are accepted. See
[Zero Display Sync](../architectures/zero-display-sync.md#zero-display-sync-pilot).

## Custom benchmarks stay out of discovery (2026-09-30)

Custom benchmarks (`okf/datasets/custom-benchmarks.md`) are never
`CanonicalDatasetPublication` rows, so they never reach `/datasets`, the catalog
filters or their facets. Their taxonomy is user-entered keys validated against
`TAXONOMY_REGISTRY`; `GET /custom-benchmarks/taxonomy` serves its axes, caps and
terms (`TaxonomyRegistryRead` in `schemas.py`), so a new term or cap on the
domain, capability or environment axis needs no client change. A new axis does:
the API stores only those three key lists, and the form maps only those axes.

A custom benchmark an admin publishes (2026-11-05) still stays out of `/datasets`, the Library and
`site_counts`: it is listed on its own Community page from `GET /custom-benchmarks?public=true`, which
filters on the benchmark's own `domain_keys` and `capability_keys`, one key each
(`okf/datasets/custom-benchmarks.md`, Publishing).

The web task wire now reads the `domains` and `capabilities` assignments, and
`CorpusTask` exposes the primary keys that prefill a new benchmark. It also reads an
optional `run_readiness` into `CorpusTask.runReadiness`, left off when the API sends none.

## Derived tasks inherit labels

The classifier runs only on tasks a publication holds, so a task derived from one
copies its labels. `inherit_task_taxonomy` (`services/controlled_taxonomy.py`) runs on
a one-step fork, a private save or approval of a draft (from its base, or from the
parent on a fork draft's first save), and a pushed next version, whichever org member
pushed it.

It reads the labels in force through the source's assignments, because the source's
newest run may be a failed correction. It writes one accepted run for the new task
keeping the source's evidence digest, classifier version, provider, model, decision
and `fallback_reason`, with `cost_usd` 0 and no rollout operation, then copies the
assignments and sets the `domain` and `category` scalars the task tables render. That
run's evidence is the source's, so an edited version keeps labels its new text never
earned. It is a snapshot: a later correction of the source does not reach it.

A source with no labels, or with labels that fail today's validation, leaves the new
task as indexed, and a fork is never refused over labels. Contributed tasks have no
source, so they stay unlabelled, and the scalars keep what the bundle declares.

These tasks are not canonical dataset members, so the labels stay out of
`controlled-taxonomy-status`, backfill selection and dataset facets. `GET /tasks/facets`
counts `benchmark` visibility, so publishing a fork as `public_fork` leaves those
counts unchanged. `GET /tasks?domain=` returns matching labelled forks the caller
can read, including owner-published versions for any signed-in caller.

`ge-ingest fork-taxonomy-backfill` labels forks made before inheritance, and versions
pushed over them (`okf/runbooks/controlled-taxonomy-rollout.md`).

`ge-ingest dataset-taxonomy-backfill --report-json PATH [--apply]` fills a blank
`domain` or `category` on a canonical member of a catalog dataset from the local
catalog's evidence. With `--apply` (STA-514), it reads the local evidence for both
labels before taking `lock_task_writes` once for all pending tasks, then reloads blank
members and members of locked tasks in the same transaction before resolving or writing
labels. The dataset audit and count of already labelled members come from the first read;
a late member that is fully labelled is not counted. It keeps existing labels, including
ones another writer filled during the evidence read. A pending membership whose exact publication, source and task version were not
in the evidence-read set is left for the next run. The report counts those memberships
in `skipped` (also printed as `skipped=`), not in `errors`; unreadable evidence still
uses the existing error codes. `changed` and `unchanged`
count label values (a domain or a category). Preview takes no writer locks and rolls
back its term resolution.

The Benchmarks index lists only the published catalog and does not fetch
`GET /custom-benchmarks`. Private collections remain under My tasks and are
excluded from the catalog count and filters.

Owners can add [exact owned versions](custom-benchmarks.md#owned-generated-tasks) to these private benchmarks through the generated append route.

Scored run counts exclude purged jobs explicitly; grade completeness alone does not establish retention. Owner audit history can include purged graded rows when requested.

## Analyze reads task labels by sector (2026-11-04)

The Analyze board's Sector section, its last, reads `task_taxonomy_assignments` on the registry's
current version via `analyze_sectors.labels_query` (STA-1409, 2026-12-22): for each counted
task family, it takes the newest visible version listed by the benchmark
(`custom_benchmark_tasks`) or canonical dataset (`canonical_dataset_tasks`), falling back to
the newest version among counted trials when the family is absent from the visible listed set.
It uses a task's primary term per axis and reads no label confidence. The web dropped the
"Unsure labels" and "Also tagged here" columns on 2026-11-13, and since 2026-11-14 the build
no longer stores a term's secondary count (`also`) or its count of primaries below
`TAXONOMY_CONFIDENCE_BAR` (`low_confidence`). Editing controlled taxonomy labels
(`persist_controlled_taxonomy` when scalars or `(axis, term_key, is_primary)` assignments
change, batched after the loop in `backfill_controlled_taxonomy` and `backfill_fork_taxonomy`,
or merged into `project_then_mark` in `harbor_dataset_publish._publish_locked`) refreshes
affected public listings and marks affected app Analyze boards (`mark_taxonomy_boards`, cause
`taxonomy`) in `lock_order.STAGES` order. `okf/architectures/analyze-board.md`
has the section and its rules.

## Catalog query work (2026-10-11; stored shared ranking 2026-12-02)

Since 2026-12-02 (STA-208), `canonical_dataset_publications` stores two shared
scored-run counts (`signed_in_scored_run_count` for `AUDIENCES["signed_in"]` and
`public_scored_run_count` for `AUDIENCES["public"]`, migration `4f8d2b7c9e11`).
`list_publications` and `get_publication` read and order directly by
`signed_in_scored_run_count` for all signed-in callers (so two eligible signed-in
viewers and admins see identical counts and order) and by `public_scored_run_count`
for signed-out visitors, with zero `job_submissions` or `run_list_rows` reads on
`GET /datasets` and `GET /datasets/{id}`. Which publications a viewer may list under
task filters stays filtered by `publication_conditions(principal, filters)`.
`publication_ranking.refresh_publication_run_counts` keeps both columns exact by
locking only the affected publication rows in `dataset_id` order (`FOR NO KEY UPDATE`) and
recomputing both distinct counts in one statement from `score_projection`
(`_project_and_mark`, `_mark_skipped`, `skip_unscored` — covering scoring, regrade,
purge, retry, returned forks, and `ScoreRefreshQueue` entries queued by
`visibility.set_visibility` and `review.transition`), `harbor_dataset_publish`,
`cli_run_import` (via `project_then_mark`), and, since STA-1533 (2026-12-24),
`task_deletion.mark_removed` for the runs that deleting an unapproved version unhides.
A drain of several families first takes all their publications' locks in one statement
(`lock_publications`), since it then recounts family by family, and the delete's drain
takes those of the tasks the delete recounts afterwards too;
`refresh_all_publication_run_counts`
reconciles every publication once at process startup alongside
`mark_every_round_registry`. Since 2026-12-05 (STA-443), its drift scan recounts every
publication from the scored jobs. `publication_shared_counts_select()` with no target
reads the eligible jobs once into a materialized `scored_runs` set, with each job's run
family and public flag. It then finds the members pinned at or above each job's task
version through `uq_tasks_org_name_version` and `ix_canonical_dataset_tasks_task_dataset`.
A refresh of named publications still starts from their members. Before, the
member-first whole-table form compared 461,590 member pairs to the jobs one at a time
and ran past 18 minutes at full database CPU. On ge-dev-pg the jobs-first scan found
0 of 565 publications drifted in 1.7 to 2.7 s warm (18.6 s cold), and 64 sampled
publications had the same counts in both forms. Narrowing `trg_canonical_dataset_membership_publication`
(`INSERT` plus `UPDATE WHEN (OLD.dataset_id IS DISTINCT FROM NEW.dataset_id)`) and
`catalog_search_changed` (`UPDATE OF dataset_id, name, created_at`) keeps validation
and search index notifications intact without rescanning membership or rebuilding
search on count updates. Ordering digests and filtered totals retain their existing
meaning. `canonical_dataset_publications` also stores `is_current` (enforced by the
partial unique index `uq_canonical_dataset_publications_current_name` on `name` where
`is_current` is true, maintained in `harbor_dataset_publish` under the
`ge:dataset-name:<name>` advisory lock and unified member/prior-current family locks
using the `created_at DESC, dataset_id DESC` rule, and reconciled once at process
startup by `reconcile_publication_current_flags`). Signed-in unfiltered and metadata-search (`q` with `search_tasks=false`) Benchmark Library
cards (`useDatasets`), single-select taxonomy Library cards (at most one domain and/or one
capability, with optional metadata `q`, backed by `benchmark_facet_counts`,
`benchmark_facet_count_stale`, and `site_counts.facet_counts_taxonomy_version` via
parameterized `datasets.facetCounts`), non-task-search Library facets
(`useDatasetFacets`, reading one compact JSONB row per publication from
`benchmark_facet_summaries`, `benchmark_facet_summary_stale`, and
`site_counts.facet_summaries_taxonomy_version` alongside `benchmark_facet_stale`,
`site_counts.facets_taxonomy_version`, `benchmark_facet_viewer_only_counts`,
`benchmark_facet_viewer_only_stale`, and `site_counts.viewer_only_facet_counts_ready` via
`datasets.facetSummaries` and `viewerOnlyFacetMemberCount`), and canonical detail headers
(`useDataset`) read `datasets.list` (`is_current = true`),
`datasets.facetSummaries`/`facetCounts`/`facetState`/`viewerOnlyFacetMemberCount`,
and `datasets.get` over Zero with REST fallback. Multi-select taxonomy card filters
(`domains.length > 1 || capabilities.length > 1`), non-benchmark viewer-visible canonical
members (`viewerOnlyMemberCount > 0`), task-text searches (a `q` holding a word, with
`search_tasks=true`, served by Tantivy REST), stale/unbuilt/version-skewed facet snapshots, and signed-out
visitors read REST directly.

The Benchmarks page sends no `search_tasks` (2026-12-09, STA-469). Unfiltered views
and single-select Domain or Capability browsing stay on Zero (`useDatasets` and
`useDatasetFacets`, with REST fallback). Nonempty keyword searches, multi-select
Domain or Capability filters, and advanced URL filters query ranked Search v2
(`GET /search/benchmarks` via `useRankedBenchmarkSearch`) and refresh via the
`search_v2` SSE subject; on `503 search_unavailable`, queries without advanced
filters fall back to `useDatasets` and `useDatasetFacets` (Zero word sets for
signed-in readers and REST `document_match` for visitors or fallbacks) while
queries with advanced filters show an alert with Retry and Clear advanced filters.

The browser reads completed rounds from `GET /datasets/{id}/leaderboard/snapshot`,
which returns at most 1,000 rows and a generation timestamp. Progress is a separate
`section=progress` read; changing its offset does not refetch completed scores.
For a usable non-Building progress answer, the browser combines each score status
flag with the completed snapshot, so either section can show the matching notice.
The original endpoint defaults to the combined response for existing API callers.
Both reads accept the [leaderboard filters](custom-benchmarks.md#leaderboard-filters).
Filtered completed rounds carry their one-based position in the full order, including
tie breakers. Progress offsets count matching incomplete rounds with public gaps.
Both public and private browser reads use the [shared query client](../architectures/run-outcome-classification.md#browser-benchmark-reads).

Community leaderboards materialize retry ancestry, root ordering and attempt
counts once per query. These intermediate results live only for the statement;
they are not a persistent cache. Retry authority, exact task versions, communal
round numbering, complete-grade eligibility and visibility remain unchanged.

**Stored dataset rounds (2026-11-23).** On every lane, dataset boards apply the
[public team scoring rule](../architectures/run-outcome-classification.md#team-scoring)
before numbering rounds, including for the creator's own runs.
`build_dataset_rounds`
(`services/stored_dataset_rounds.py`) scores a dataset's rounds in one statement,
reads seat and step facts in two batches when offered rounds have counted trials, then writes
them to `stored_dataset_rounds`, one header per dataset (its member task ids, a stable
`board_id` and `trial_ids`, every trial a stored round's numbering depends on, older
versions and regrade roots included), and `stored_dataset_round_rows`, one row per offered
round, complete or not, under dataset, configuration digest, round pool and round number.
The header's `trial_ids` is what the generic stored-trial lookup reads, and deleting a
header drops its board parts. A row stores the round's scores and shares and, for an
incomplete one, the ordinals of the public tasks it lacks; contributor names, observed
effort, round ids and latest analysis ids are read when a row is read. `create_dataset_headers` (for a named set of datasets) and `with_names` (contributor names) bind their ids as one array, so no count of datasets or contributors reaches asyncpg's 32,767-argument limit. Hidden pinned members still count toward
the member count, and the build uses the signed-in view of which gaps block a round.
`build_dataset_rounds` takes the header's row lock before it scores, so two builds of one
dataset on a session run in turn and the later one scores what the earlier committed. The
rebuild scores with no transaction open (`dataset_rounds_for_store`) and `write_dataset_rounds`
takes the lock only to write, where a mark check refuses a score older than a stored one. The
header is a board: events that change what the rounds read mark it, and `rebuild_dataset`
writes the rows again (`okf/architectures/analyze-board.md`). Since 2026-12-01 (STA-135),
both `GET /datasets/{id}/leaderboard` and `GET /datasets/{id}/leaderboard/snapshot` read
exclusively from `stored_dataset_rounds` and `stored_dataset_round_rows` via
`stored_dataset_leaderboard` (never calling `dataset_leaderboard` or scoring trials),
serving the same shared board to every viewer and answering `building: true` when the
header is missing, unbuilt (`stored_at` null), carries a `definition` mark, or has
`published = false` (with `published`, `withdrawal_seq`, `scores_updating`, and `scores_stale`
maintained in-commit by `settle_stored_dataset_rounds()`, while `gap_task_ids` and
`complete_round_count` are calculated by rebuild and migration backfill writes, STA-1018 /
ADR-0053; affects both REST routes and the Benchmarks Library Standard view on every lane); a
`data` or held
`score` mark serves the stored rows with `scores_updating: true` until the run-end rebuild
lands. On both routes, a specific competitor kind, a nonempty seat filter or a score bound
on a named step also requires the header's [workflows part](../architectures/analyze-board.md).
If it is missing or any stored round for this dataset lacks `workflow_enriched`,
those requests return `building: true` with no rows, even with a data or score mark.
Since 2026-12-12 (STA-862), public dataset completion and Library campaign conversion
(`round_completion._round_gap`) also read the settled stored board in one snapshot via
`stored_dataset_leaderboard(..., missing_limit=ALL_ROWS, section="progress",
require_settled_public=True)` while `_has_hidden_pinned_member`, `_dataset_queued` (direct and
returned-fork families), and `_has_board_mark` are all false in the same SQL snapshot;
`dataset_leaderboard` remains as the logged live fallback
(`leaderboard_live_read reason=round_gap`) when the stored board cannot answer, and for build
parity tests.
The shared round statement still carries the representative rule, and a score drain reads it
through `family_round_rows`.
Since 2026-12-16 (STA-1019), the writer also stores each row's `public_row` (REST's own
serialization at build time, less contributor names, latest analysis id and the missing-task
list and its paging), its completed round's `round_id`, a `tie_rank` that orders tied rows as
REST's `complete_round_order` and `incomplete_round_order` do, and a random `row_id`, and sets
the header's `public_rows`; it upserts rows by round key, so an unchanged row keeps its
`row_id`. Signed-in Zero reads them through `datasets.rounds`
([Zero Display Sync](../architectures/zero-display-sync.md#stored-dataset-rounds), ADR-0053).
A registration that numbers a new round sets its stored row's `round_id` in its transaction,
and the follow ask a newly logged level leaves serializes its configuration's stored rows again.
For filters that need workflow data, `zero-dataset-rounds.ts` shows Building while
a published round lacks `workflow_enriched: true`.
The pure `zero-dataset-rounds.ts` mapper converts the published rows, current names and requested
missing-task window through the REST decoder; `useDatasetLeaderboard` reads it for signed-in
BenchmarkLeaderboard views and `useDatasetLeaderboardSnapshot` renders completed rows only for
`BenchmarkAnalyze` SE Analyze, sharing the scoped REST cache reset on withdrawal or disconnect
while Analyze keeps run groups under `analyze-candidates`. Signed-in UUID datasets other than the
derived corpus use Zero; signed-out readers, the derived corpus, a disconnect, a withdrawn or
unpublished header, a pre-STA-1019 header (`public_rows = false`) and missing or incomplete member
rows read the REST board. The header's `scores_updating` and `scores_stale` flags pass through to
the page (stale before updating), absence or an unpublished header gives Building from REST until
a republish, and a complete absence or disconnect after Zero answered clears cached snapshots and
offsets and masks them until a fresh REST answer. With `allCompleted`, Zero lists every completed
round while the REST snapshot keeps its 1,000-row cap and reports the total; the Standard board
never reuses a prior missing-task window across rows, and Analyze's snapshot filters the shared
`datasets.rounds` header to its completed rows (the subscription still carries the header's
incomplete rows) and opens no member, name or progress read.
Wakes and browser resets are detailed in
[Zero Display Sync](../architectures/zero-display-sync.md#stored-dataset-rounds) and
[Browser Live Events](../architectures/live-events.md).

## Round analyses on the benchmark page (2026-10-11)

A benchmark card's community round links its newest analysis and, for a contributor or
admin, offers GE analyze, which launches an in-app analysis of that round unless an admin has
switched the plugin off or limited it to admins (`okf/architectures/run-submission.md`).

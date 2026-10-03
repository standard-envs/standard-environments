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
timestamp: "2026-10-03T08:20:00Z"
status: stable
sources:
  - "services/api/src/ge_api/services/controlled_taxonomy_backfill.py"
  - "services/api/src/ge_api/services/application_taxonomy_budget.py"
  - "services/api/src/ge_api/services/application_taxonomy_rollout.py"
  - "services/api/src/ge_api/services/dataset_filters.py"
  - "services/api/src/ge_api/services/dataset_reads.py"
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
  - "docs/runbooks/controlled-taxonomy-rollout.md"
  - ".notes/plans/2026-09-23-1405-fix-controlled-taxonomy-rollout-plan.md"
verified:
  by: "claude/taxonomy-jev-decides"
  at: "2026-10-03T08:20:00Z"
  method: "Jev decides (2026-10-02): best-guess, retry, unresolved-backfill, no-route, application-mode and default-transport tests failed on origin/main and pass; 365 focused core, API and orchestrator taxonomy tests passed. Earlier: Attestation only (stored CLI lists, cleanup, 2026-10-02): this layer removes the in-process CLI catalogs, the darwin CLI rows, mise clis and the cli:* capabilities, and bakes each listing CLI's newest release into the control-plane image; cli.py stops passing cli_home_root; taxonomy's beast CLIs keep their pinned rows."
  details: "Jev decides, adapter (2026-10-03): the OpenRouter classifiers refuse an answer another model served or one that names no model, read against _OpenRouterTaxonomyClassifier._classify_once; test_jev_refuses_an_answer_another_model_served failed before and passes. Jev decides, provenance (2026-10-03): the worker records the served Jev revision and retries an answer another model served, read against classify_evidence/_jev_revision and taxonomy_report.model_revision_matches; a Jev-only ledger asks again after a schema failure, read against ApplicationTaxonomyBudget.cache; the four new tests failed before and pass. Jev decides, ledger (2026-10-03): an application ledger opened under a fallback route reopens with fallback_routes none, keeps its charges and records fallback_dropped so it never reopens with a route, read against ApplicationTaxonomyBudget.__init__ and dataset_workflow._RETRY_POLICY; test_dropping_the_fallback_keeps_the_ledger_and_its_spend failed before and passes. Jev decides (2026-10-02): the transport paragraph names the `none` default and its best-guess and retry behaviour, read against classify_evidence/_jev_best_guess, controlled_taxonomy_backfill.classify_one, taxonomy_fallback/taxonomy_fallback_route, application mode and DatasetActivities._taxonomy_fallback_route. Earlier: Attestation only (stored CLI lists, launcher, 2026-10-02): this layer adds ModelCatalog.listed_release and AgentModelCatalogRead.listed_release (openapi), and the launcher's per-release card reads, listing poll and refresh; schemas.py, openapi.json and hooks.ts add roster fields only; no taxonomy claim moves. Earlier: Attestation only (stored CLI lists, readers, 2026-10-02): this layer makes the codex, claude-code and agy catalog rows USER_LISTED (read from user_cli_models), adds the roster version query, the per-sign-in models refresh route and the listing reasons, and moves GE_HARNESS_VERSION_WINDOW's default to 10; openapi.json and schemas.py add roster and refresh fields only; no taxonomy claim moves. Earlier: Concurrency cap (2026-10-01): one clause on the confirm's cap and its default, read against round_completion._subscription_cap and CompleteRoundAction. Earlier: Provider revision persistence: report round trips and cached dry-run-to-apply regressions failed before and passed after accepting configured aliases with dated revisions. The exact resolved model survives persistence, unrelated models and inconsistent fallback markers remain invalid, and classifier v2 is unchanged. Focused core, API backfill and orchestrator suites: 157 passed. Earlier: Axis interpretation: Jev primary and secondary questions and structured fallback receive the registry axis definitions; classifier v2 requests do not reuse v1 cached answers, and both versions retain cumulative ledger spend. Earlier: Complete this round visibility (2026-10-01): one clause on the button's primary style and position, read against benchmarks-index.tsx. Earlier: Shared-key backfill (2026-10-01): read the application budget ledger, stage runner, CLI dispatch, backfill decisions and replay validator; application mode records per-request costs and reuses responses across stages, and the backfill now matches publication best guesses and keeps the subscription route. Live rollout has not run yet. Earlier: Complete this round (2026-10-01): added the completion route and panel button paragraph, then the in-flight exclusion read against _tasks_in_flight and its retry test, read against round_completion.py, routers/datasets.py and benchmarks-index.tsx. Earlier: Communal rounds (2026-09-30): rewrote the leaderboard paragraphs (pooled rounds, Contributors column, communal Closest incomplete round, imported credit), read against the query and the web panel. Earlier: Run error detail (2026-09-30): new paragraph on error_code/error_detail read against DatasetPipelineRun in schemas.py, DatasetWorkflow failure handling and DatasetActivities.mark_failed; no taxonomy or publication claim changed. Earlier: In-process Cloud SQL (2026-09-30): settings.py gained two Cloud SQL connection fields; no taxonomy or publication setting changed. Earlier: In-process Cloud SQL (2026-09-30): settings.py gained two Cloud SQL connection fields; no taxonomy or publication setting changed. Earlier: Parity switches (2026-09-30): openapi.json and schemas.py gain the admin-only GET /health/capabilities (CapabilityReportRead, DeploymentCapabilityRead); read this note for any health or capability-report claim and found none; nothing changed. Earlier: Run-group cancel drains (2026-09-30): mapped through the run-group services; read the two cancel hits (a heartbeat cancelling a batch, obsolete requests), which concern taxonomy calls, not run groups; nothing changed. Earlier: Self-hosted alias quant (2026-09-30): schemas.py and openapi.json gain SelfHostedReasoningRead plus RunRead and EndpointModelRead reasoning/quant fields; re-read the dataset pipeline and publication contracts this note documents, none of which changed. Attestation only. Earlier: Subscription fallback (2026-09-30): read against the code; test_subscription_taxonomy.py, test_subscription_transport_makes_no_paid_fallback_call, test_a_subscription_run_reuses_rows_the_openrouter_route_wrote, the transport-outage retry test, and real 5-task aspi smokes through agy, codex failover and codex/gpt-6-luna:medium. Earlier: Roster verdict split (2026-09-30): mapped through hooks.ts; searched the body for roster, picker and harness and read the one hit (the display-safe harness projection), which the change does not touch; nothing this note documents changed. Earlier: Sign-in required (2026-09-30): renamed and rewrote the visitor section, read against routers/datasets.py (OptionalUser unchanged) and the removed web visitor paths in benchmark-detail.tsx and api-transport.ts. Earlier: CLI subscription models (2026-09-30): mapped through a touched file; searched the body for refresh windows, catalog_refresh, enumeration_credential and the OAuth-borrows-the-key rule and read each hit against the change (one refresh constant, borrowed_catalog); nothing this note documents changed. Earlier: Lazy picker reads (2026-09-29): mapped through schemas.py and hooks.ts; read the headings and every paragraph naming them against the change, which adds AgentRosterPage.models_deferred and usePickerRoster; nothing this note documents changed. Earlier: Exhausted credit and reuse (2026-09-29): read against the code; test_a_402_with_none_of_our_requests_in_flight_is_exhausted_credit and the cross-run reuse tests red before, green after. Earlier: Multi-step instruction (2026-09-28): taxonomy_evidence_from_bundle reads the shared ge_core.harbor.task_instruction resolver (root, else first sorted step); re-read against the code; test_multi_step_task_resolves_the_first_sorted_step red before, green after. Earlier: Leaderboard progress fix: exact regression failed before and passed after; dataset-read suite 94 passed; read-only live APEX projection reports Sonnet 5.5 at 149/240 with 91 missing. Earlier: Best-guess review: test_activity_reads_a_report_larger_than_the_fixed_bound_for_its_tasks red before, green after; orchestrator 107 passed. Earlier: Codex review on PR 529: four new tests red before, green after; ge-core taxonomy 57 passed, orchestrator 102 passed, backfill suite 54 passed. Earlier: Classifier resilience: ge-core taxonomy tests 56 passed, orchestrator suite 99 passed, API suite 4108 passed with the 7 failures that also fail on origin/main. Earlier: Taxonomy task ceiling: orchestrator suite 97 passed; new API and orchestrator tests fail on origin/main and pass on the branch. Earlier: Exact-run stage: Attestation only, no body change. Earlier: Leaderboard diagnosis (2026-09-27): dataset-read suite 87 passed; benchmark UI suites 79 passed; client parsing test, ruff, mypy, TypeScript, eslint, production build, and isolated browser acceptance passed. Live APEX data showed 239/240 Sonnet xhigh tasks and linked the sole missing task. Judge catalog fix: attestation only, no body change. Earlier: Invite friends (2026-09-25): read against dataset_activities._context. Earlier: Invite friends (2026-09-25): read against routers/datasets.py, dataset_reads.py, dataset_filters.py, benchmarks-index.tsx and benchmark-detail.tsx; test_dataset_reads_api visitor tests and web benchmarks suites green. Earlier: Runner code per job (2026-09-23): the shared readiness paragraph now records that rebuild_required existed from 2026-09-10 to 2026-09-23 and was removed; link retargeted; checked against schemas.py and the regenerated openapi.json. ge-core runner, contract, code, registry, AWS lifecycle/provenance and build-script suites green; worker suite 837 passed; API suite 3737 passed; no live Batch run claimed. Earlier: harness versions layer 3b (2026-09-24): schemas.py and openapi.json gained two nullable TrialRead fields (reported_agent_version, agent_version_check); re-read against the taxonomy publication contract here, no taxonomy schema or route changed. Earlier: harness versions layer 2 (2026-09-23): schemas.py gained harness_versions on the job and run-group launch requests, comparison_id on the run-group submit request and its read, harness_version on the target read, and HarnessVersionsRead on the agent roster; re-read, no taxonomy publication model changed. Earlier: At the pre-merge verification snapshot, focused adapter, API service, CLI, migration, dataset-read, and complete web suites passed. Deployment, migration apply, live model-backed backfill, strict completion status, and browser acceptance had not run at that time. Concurrency cap (claude/completion-concurrency-cap, 2026-10-01): the completion paragraph names the confirm's cap and the plan's subscription default; read against round_completion.py and benchmarks-index.tsx. Earlier: Provider revision persistence: read the shared report parser and backfill persistence against the dated Jev response. The corrected 200-task live sample passed manual QA on 154 required rows (148 correct domains, 153 correct capabilities); 184 rows were reviewed in total. The first canary rejected the returned typesafe/jev-1.13-20260917 model before its batch committed; the transaction rolled back, and a corrected canary is pending. Earlier: Axis interpretation: read the registry, both provider prompts and request ledger against their regressions. The live v1 sample exposed repeated subject/tool confusion; no assignments were applied and corrected-prompt live QA is pending. Earlier: Complete this round visibility (claude/complete-round-visible, 2026-10-01): the paragraph places the button as the primary action under the progress line; read against IncompleteRoundProgress in benchmarks-index.tsx. Earlier: Shared-key rollout: verified the request ledger, stage recovery, fresh-first unresolved retries, idempotent reconciliation, immutable concurrency, cached-call metrics, CLI exit mapping and shared scope/fallback helpers against their regression tests; no live classification has run yet. Earlier: Complete this round (claude/complete-round-button, 2026-10-01): Leaderboard section gained the Complete this round paragraph; read against round_completion.py, the datasets completion route and the benchmarks panel. Earlier: Custom benchmarks, layer 3 benchmark pages (2026-09-30): re-read Benchmark discovery against benchmarks-index.tsx (Mine from GET /custom-benchmarks, outside filters, facets and the count). Earlier: Custom benchmarks, layer 2 fork UI (2026-09-30): the web task wire reads the domains and capabilities assignments; CorpusTask exposes their primary keys. Earlier: PR 576 review round (2026-09-30): corrected the custom-benchmark taxonomy claim; a new axis needs API fields and the form's AXIS_FIELDS mapping, a new term does not. Earlier: Custom benchmarks, layer 1 API (2026-09-30): re-read against schemas.py TaxonomyRegistryRead and routers/custom_benchmarks.py read_taxonomy; custom benchmarks are separate rows from publications. Earlier: Benchmark leaderboard section rewritten for communal rounds and contributor credit; re-read against dataset_leaderboard.py, benchmarks-index.tsx and dataset-client.ts."
  status: pass
stale_after: "2027-08-29"
related:
  - "okf/architectures/conversion-import-boundary.md"
  - "okf/datasets/benchmark-suites.md"
depends_on:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
  - "okf/schemas/harbor-dataset-manifest-v1.md"
covers:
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
  - "web/src/data/hooks.ts"
  - "web/src/app/(app)/benchmarks/benchmark-filters.tsx"
  - "web/src/app/(app)/benchmarks/benchmarks-index.tsx"
  - "web/src/app/(app)/benchmarks/[id]/benchmark-detail.tsx"
  - "docs/runbooks/controlled-taxonomy-rollout.md"
implements:
  - "okf/adrs/adr-0001-conversion-import-boundary.md"
---

# Dataset Taxonomy and Publication Pipeline

The benchmark index is titled “Benchmark Library” and omits the internal SPEC badge.

## Controlled benchmark taxonomy

Version `v1` separates subject matter, evaluated capability, and interaction
environment. The registry contains 12 domains, 16 capabilities, and nine
environments with stable keys, definitions, display order, selection caps, and
required primary assignments for domain and capability.
The registry also defines each axis's meaning. Classifier v2 supplies those
definitions to every Jev question and structured fallback: domain follows the
substantive subject, capability follows the evaluated behavior, and environment
follows the interface and external state. Incidental tool use, arithmetic and
answer formatting do not replace the subject.

New dataset publications classify a shared, bounded task record after curation
and before publication. The record is the exact model-visible input and its
canonical JSON bytes define the evidence digest. The instruction text is the first sorted declared step's `steps/<name>/instruction.md` for a task that declares `[[steps]]`, else the root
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
leaves it unresolved. The worker names the Jev revision the provider reports serving and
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
the classifier to v2, so earlier classifier decisions are not reused.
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
402 `in_flight_budget_exhausted` while another request of ours is in flight. Any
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
Publication reconstructs the same evidence from the validated task snapshots and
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
current batch can be replayed. Each classified task is
stored the moment it completes as a per-digest row in a durable cache beside the
envelopes, `<dataset_envelope_root>/.taxonomy-cache/<sha256 of dataset name>/<sha256 of
classifier identity>/.cache-<evidence digest>.json`. The identity is the taxonomy
version, classifier version, provider, both model ids and both confidence bars, so
a run that changes any of them starts a fresh directory. A retry, or a new run of the
same dataset after a failed one, reuses every row whose evidence digest matches and
calls the provider only for new or changed tasks. Each batch reads only the rows for its own digests, so history does not cost memory, and it also reads per-digest rows a run stored in its own envelope before the durable cache existed. A reused row is read through the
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
metadata alone; transient storage and filesystem failures abort the batch so the
operator can retry. A rate limit from either classifier route aborts the batch
without recording a task-level unresolved result and returns temporary-failure
exit status 75. A transport failure with unknown provider cost records an
accounting error and blocks new scheduling until the named batch is reconciled.
Classifier calls run before task-identity locks are taken. Apply then takes the locks,
rechecks assignments, and persists only still-unassigned tasks in a short
database phase. Composite database constraints require every assignment to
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
[`controlled-taxonomy-rollout.md`](../../docs/runbooks/controlled-taxonomy-rollout.md).

Every pipeline activity reloads the requesting user's current database role
before reading curated task data or using the platform taxonomy credential. A
requester demoted after enqueue is refused as a terminal pipeline failure before
a cached report can be reused or a classifier can be called.

Dispatch freezes the admitted definition's task count into Temporal history as
the classification task budget; no platform ceiling bounds that count.
Classification then validates the curated manifest against the frozen budget
before reusing a cached report or calling either model route. A dataset worker
without `GE_API_TAXONOMY_OPENROUTER_API_KEY` fails the run as the non-retryable
`taxonomy_classifier_not_configured`, and the failure message names that key.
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

The benchmark detail task view labels its second facet and table column
Capability. It still sends `category` to the task-facet and task-list endpoints;
that compatibility scalar receives the primary controlled capability label when
classification is applied.

`GET /datasets` accepts `q`, repeated `domain`, repeated `capability`, the
deprecated `category` alias, and `search_tasks=false`.
Keyword search is a case-insensitive literal substring of benchmark name,
organization, or description. Opting into task search additionally examines
member-task name, title, summary, domain, category, and tags. It never fetches
bundle contents or instructions. Domain and category are exact matches and must
hold on the same visible, publication-pinned task. A task keyword match must
hold on that same task; a benchmark metadata match qualifies its taxonomy-matching
tasks without requiring them to repeat the keyword.

Published task inspection uses the same immutable bundle identity pinned by the
catalog. The tree request reads the layer manifest; a file click then retrieves
only the selected content-addressed UTF-8 blob after applying task visibility.
It does not scan the dataset, mutate a draft, or materialize the full bundle.

Filters apply before pagination and ordering-digest calculation. Scored-run
counts retain their existing visibility and grade eligibility rules. The response
adds nullable `matching_task_count`: populated for taxonomy or opted-in task
search, otherwise null. `task_count` remains the full publication inventory.

`GET /datasets/facets` takes the same filters and returns `domains`,
`capabilities`, and a compatibility `categories` alias. Each contains stable
keys, labels, values, and distinct benchmark counts. Counts represent distinct
current benchmarks with matching visible members, not task totals. Each facet
applies the other filters while omitting its own selection. Blank labels are
omitted; options sort by count descending, then label. During the controlled
backfill, members without a v1 assignment contribute their legacy scalar as a
temporary key, label, and value so existing filters remain discoverable.

Pending keywords survive changes to domain, category, or task-search scope.
Clear filters and browser navigation discard pending keyword edits.
The screen persists controls in URL parameters, debounces keywords by 300 ms,
and cancels obsolete requests. Query keys include identity and filters. The
frontend does not walk the task corpus to derive filters. Every datasets page
advertises `filtering_supported: true`; filtered reads require that capability
on every page, so an older server that ignores query parameters produces a
filtering error. Unfiltered reads retain compatibility with older servers,
including the corpus fallback when the datasets endpoint is unavailable.

A read-only inspection on 2026-09-08 found 157 current benchmarks, all with
descriptions, 84,623 task memberships, 230 domains, and 189 categories. These
are a dated development-database snapshot, not fixed acceptance totals.

Each benchmark card can open a read-only community leaderboard for that exact
publication. The endpoint keeps the publication's pinned task set and visibility
rules: only public, complete rounds spanning every required task are ranked,
and each score is the mean of one primary score per task. Rounds are communal:
anyone's comparable runs fill the same round, and each round lists its
contributors with their task counts. For every viewer, visitors included, the
response also counts the rounds that remain completable by fresh launches and
returns the requested `incomplete_offset` entry, ordered by highest coverage and
then earliest reachable round. A non-public missing task, or one this viewer
cannot open, excludes the candidate for that viewer, while a failed or invalid
attempt leaves that task missing and does not consume a scored-round ordinal.
The progress projection includes the coarse agent and judge credential routes and
persisted digest a contributor needs to add runs to the round, but no credential
id or secret.
Opening the table
or a missing-task link does not create a run, alter membership, or publish data.
Rows are separated by the persisted evaluation-configuration identity, including
reasoning effort and judge selectors, so catalog metadata is not used to guess
whether two historical evaluations are comparable. Snapshot sequencing counts
only eligible completed grades, so failed or invalid trials cannot shift anyone's
scored rounds; jobs with no submitter pool like any other run and are credited
"Imported". A successful agent retry retains its retry chain's root ordering and can
fill the position its failed predecessor never scored. The public
response projects only display-safe model, quantization, harness, reasoning,
option, and judge selectors; it does not expose credential or funding-route
fields from that persisted identity.
Attempt totals include both agent-job retries and grader regrades, while imported
evidence remains classified as imported after a regrade replaces its root trial.
The benchmark card walks enough bounded response pages to render the top 1,000
completed rounds in one inline table without completed-round navigation, and
labels the total when more exist. It
accepts the aggregation only after two consecutive passes return the same ordered
public row payloads, and restarts when a concurrent completion or regrade changes
them. No row identifier is exposed; the stateless table uses a position-scoped
render key. Its Contributors column and the incomplete-round section credit people
by `contributor_label` (display name, else "Contributor"), never by email or id.
The "Closest incomplete round" section shows judge selectors and agent options,
reports the exact incomplete-round position and missing total, navigates between
reachable configurations, and pages visible task links independently so a contributor
can launch only the work needed to complete that configuration. An open panel
refreshes when its browser window regains focus, and clamps a selection whose
round completed between refreshes so remaining incomplete rounds stay reachable.

**Complete this round (2026-10-01).** `GET /datasets/{id}/leaderboard/completion?config_digest=&incomplete_offset=`
(signed-in only) returns the run-group requests that run every task the round at that
panel position still misses with its exact configuration
(`services/round_completion.py`). It replays `execution_snapshot` of the newest job that
produced the round's digest (targets or the persisted model route, agent kwargs, judge
env, gateway, lane), pins `harness_versions` to the round's observed CLI version, and
binds the caller's own usable credential with the source's provider and kind per role.
It refuses with a named reason (409) rather than guessing: a moved round, no replayable
platform run (CLI imports only), a deployment that cannot pin versions, a version
`freeze_launch_versions` no longer admits, or a missing credential route. Tasks the
caller's earlier completions still run (initial attempt or a retry, read from each
slot's current execution) are left out of the plan; when none remain it refuses and
names the running group. Gaps over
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

Inside a benchmark, expanding all results sends only the task ids on the current
visible membership page to the bounded task-run batch read. The response groups
completed graded runs back under those tasks and exposes whether an individual
task has another page. It does not widen task visibility, change publication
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
[ Signed Dataset Manifest ]
        |
        v  (5. HTTP POST /api/v1/datasets/import)
[ General Environments API ] ---> (6. Atomic Transaction) ---> [ PostgreSQL Database ]
```

## Lifecycle States of a Dataset

- **`draft`**: In conversion or undergoing initial test solving on Beast.
- **`published`**: Verified, imported into Postgres, and available for execution across all worker pools.
- **`deprecated`**: Retained for historical trial re-evaluation; hidden from the primary catalog.
- **`archived`**: Storage tier demoted to cold archive.


## Shared API readiness contract (2026-09-10)

The shared API schemas exposed `rebuild_required` on execution-lane readiness
from 2026-09-10 until 2026-09-23, when runner code began shipping per job and the
field was removed with the rebuild queue. Dataset publication and taxonomy fields
retain their existing meaning; see
[run submission](../architectures/run-submission.md#runner-image-readiness-2026-09-23).

The same shared schema now exposes server-authoritative credential options and
credential-bound agent model routes for CheaperInference. These fields affect
run setup only; dataset identities, filters, manifests, and publication states
remain unchanged.

## Anonymous dataset reads (2026-09-25, 2026-09-30)

`GET /datasets`, `/datasets/facets`, `/datasets/{id}` and `/datasets/{id}/leaderboard` accept no credential and answer from benchmark tasks only; `/datasets/{id}/tasks` stays 401. The web no longer uses them: since 2026-09-30 every page needs a session and the web bridge answers a signed-out caller 401, so the visitor benchmark index and leaderboard are gone.

Outside `local`, only the owner starts a dataset pipeline: classification spends the owner's taxonomy OpenRouter key. `POST /dataset-pipelines/{id}/runs` answers 403 for anyone else, and the orchestrator's activity context refuses a queued run whose requester is not the owner (`dataset_requester_not_owner`).

A failed pipeline run records `error_code` and, when the failing activity's message says more than its code, `error_detail`; both appear in the run response and on the settings page (a full-admission refusal names the offending task there).

## Custom benchmarks stay out of discovery (2026-09-30)

Custom benchmarks (`okf/datasets/custom-benchmarks.md`) are never
`CanonicalDatasetPublication` rows, so they never reach `/datasets`, the catalog
filters or their facets. Their taxonomy is user-entered keys validated against
`TAXONOMY_REGISTRY`; `GET /custom-benchmarks/taxonomy` serves its axes, caps and
terms (`TaxonomyRegistryRead` in `schemas.py`), so a new term or cap on the
domain, capability or environment axis needs no client change. A new axis does:
the API stores only those three key lists, and the form maps only those axes.

The web task wire now reads the `domains` and `capabilities` assignments, and
`CorpusTask` exposes the primary keys that prefill a new benchmark.

The Benchmarks index shows the caller's own in a separate "Mine" section from
`GET /custom-benchmarks`, never from the filtered query, and the benchmark count
excludes them.

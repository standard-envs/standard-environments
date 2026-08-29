---
okf_summary_path: okf/research/milestone-ticket-history.md
---

> **OKF summary:** [`okf/research/milestone-ticket-history.md`](../../../okf/research/milestone-ticket-history.md)
> This legacy document remains the complete reference until migration is verified.

# Historical CLI Run and Analysis Ingestion

Status: approved in conversation on 2026-08-28

## Problem

Finished benchmark conversions were validated by running Harbor from the CLI against the local
dataset catalog. A typical validation launched one Harbor job containing three trials for three
different tasks, then launched one analyzer job for each trial. These are real task executions,
but they are not in the application database because they did not originate in the web queue.

The existing historical job importer can preserve a Harbor job and its trials, but its public
run model is job-shaped. Importing a three-task CLI job unchanged would therefore produce one
unscoped run instead of three task-specific runs. Importing the analyzer jobs through the same
path would incorrectly count generated analysis tasks as benchmark executions.

Historical trial locks also carry the task digest used at execution time. Some of those digests
predate later catalog metadata enrichment and do not equal the currently published task digest.
The import must preserve that evidence while attaching each genuine execution to the specific
canonical task it validated.

## Goals

1. Turn every accepted historical CLI trial into one ordinary completed task run.
2. Attach each run to the specific canonical task it executed.
3. Attach the corresponding analyzer result to that trial/run without counting analysis as a
   separate run.
4. Preserve the original Harbor job, trial, task digest, timestamps, model, rewards, costs, and
   artifacts as provenance.
5. Make imports idempotent, dry-runnable, auditable, and fail-closed on ambiguous evidence.
6. Select import candidates from the finished progress list and accepted verification evidence,
   without running Git commands or treating arbitrary job directories as authoritative.
7. Make imported runs participate in the existing task, benchmark, reward, and run-count read
   paths exactly like runs launched through the application.

## Non-goals

- Counting analyzer jobs as benchmark runs.
- Re-running Harbor or the analyzer.
- Rewriting local result artifacts.
- Treating every directory under the jobs root as production evidence.
- Replacing or mutating immutable canonical task bundles.
- Globally changing all live-job run semantics in this work.
- Moving `.notes` into or out of Git; that is an independent repository bookkeeping change.

## Vocabulary and cardinality

- **Source job**: the original multi-task Harbor CLI job.
- **Source trial**: one real task execution inside the source job.
- **Imported run**: the normal application run projected from one source trial.
- **Analyzer job**: the generated Harbor job that evaluates one source trial.
- **Trial analysis**: the accepted analyzer result attached to its source trial.

The required cardinality is:

```text
one source Harbor job
  -> source trial A -> imported run A -> canonical task A -> analysis A
  -> source trial B -> imported run B -> canonical task B -> analysis B
  -> source trial C -> imported run C -> canonical task C -> analysis C
```

For this example the product gains three runs, not one and not six.

## Source authority

The local progress list remains the portfolio source of truth. A dataset is eligible only when
the progress list marks it finished/runnable under the same rules used by the dataset pipeline.
Within that dataset, `verification.json` identifies the accepted real-run and analyzer evidence.
The importer resolves only logical paths beneath the configured dataset and jobs roots.

The importer must not:

- run `git status`, `git log`, or any other Git command;
- discover production candidates by recursively importing every job directory;
- follow paths outside the configured roots;
- accept a missing, unreadable, or ambiguous evidence reference;
- silently substitute a nearby analyzer output.

Artifact documents are hashed during inventory. Apply mode revalidates the selected files and
digests before committing so a dry-run report cannot authorize different bytes later.

## Run projection

Each accepted source trial becomes its own `harbor_run` `JobSubmission`, `Job`, and `Trial`
projection. It has one trial and uses the task-specific values from the source result:

- submitted and terminal status;
- start and finish timestamps;
- agent and model identity;
- token and cost totals;
- reward dimensions and criterion results;
- exception state;
- artifact references and original Harbor payload.

The projected run ID is deterministic from the source Harbor job ID and source trial ID. The
same evidence therefore resolves to the same run on every import. A different payload presented
for an existing source identity is an import conflict, not an update.

The original source job identity is retained as provenance shared by all projected runs. It is
not exposed as an additional `harbor_run`, so it cannot add a fourth run. Per-run statistics are
derived from the one source trial rather than copied from the three-trial source-job aggregate.

Imported runs are completed executions, not synthetic test placeholders. Their CLI origin is
recorded for audit, conflict diagnosis, and retry safety; it does not make them a different run
type in product reads.

## Canonical task attachment

`JobSubmission.task_id` is populated with the canonical task so the imported run participates in
the same task and benchmark filters as a web-launched run. Resolution uses all of the following:

1. the finished dataset selected by the progress list;
2. accepted evidence from that dataset's `verification.json`;
3. the source trial's full Harbor task name;
4. exact membership in the current canonical publication for that dataset.

Resolution succeeds only when those inputs identify one canonical task. Missing membership,
duplicate logical task names, cross-dataset disagreement, or an analyzer pointing at another
trial quarantines the item.

The source trial's lock digest remains on the trial as the executed digest. When it differs from
the currently published digest, the importer records the logical attribution and both digests.
This is expected when catalog-only metadata was enriched after validation. It does not erase or
replace the execution evidence, and it does not prevent the genuine execution from appearing as
a normal run of that canonical task.

## Import provenance

A one-to-one provenance record for each projected run stores at least:

- projected run ID;
- source Harbor job ID;
- source trial ID;
- source job and trial document digests;
- executed task digest;
- attributed canonical task ID and digest;
- dataset publication identity;
- logical artifact reference;
- importer version and import timestamp.

The source Harbor job ID may be shared by multiple provenance rows; the source trial ID may map
to only one projected run. Absolute machine paths remain operator-only and are not returned by
public APIs.

## Trial analysis

Analyzer jobs are parsed through an analysis-specific path. Their generated analyzer trial is
never inserted as a benchmark `Trial` or `harbor_run`.

One `TrialAnalysis` record is attached to the source benchmark trial. Its stable identity comes
from the analyzer Harbor job/trial identity, and the accepted target is resolved from the
analysis document's original trial reference plus the verification evidence. Pairing must be
one-to-one and unambiguous.

The record retains the raw validated analysis payload and promotes fields that the product needs
to read or filter, including:

- summary and completion/error state;
- reward-hacking outcome and explanation;
- task-specification outcome and explanation;
- analyzer model, cost, and timestamps where available;
- source analyzer job/trial IDs and payload digest.

The exact database shape may allow future analyzer versions, but this backfill accepts at most
one designated analysis per imported trial. Re-importing the same analyzer is a no-op; presenting
different bytes under the same analyzer identity is a conflict.

Full raw analysis follows existing trial-detail ownership and redaction rules. Public read paths
must never expose absolute artifact paths, credentials, or private runner configuration.

## Import workflow

The operator command supports an inventory-only dry run and an explicit apply mode:

1. Load and validate the progress list once.
2. Select eligible finished datasets, optionally narrowed by dataset name.
3. Read each selected `verification.json` and resolve accepted evidence paths.
4. Parse the source Harbor job and its trial results.
5. Resolve every source trial to exactly one canonical task.
6. Resolve every accepted analyzer result to exactly one source trial.
7. Produce a machine-readable report of creates, existing matches, conflicts, quarantines, and
   missing evidence.
8. In apply mode, revalidate artifact digests and commit atomically per dataset.
9. Query the resulting task and benchmark run projections and include their observed counts in
   the final report.

Dry run performs no database writes. Apply mode may continue to the next dataset after a dataset
transaction is quarantined, but it must return a non-success summary when any selected dataset
did not reach its expected net result.

The first production use is deliberately incremental: dry-run the complete finished set, apply
one representative dataset, verify its three task runs and analyses, and then apply the remaining
clean inventory.

## Idempotency and conflict behavior

Idempotency is based on source identities and content digests, not paths alone.

- Same source IDs and same content: already imported; no writes.
- Same source trial under another directory with the same content: already imported.
- Same source ID with different content: conflict and no mutation.
- Same trial attributed to another canonical task: conflict and no mutation.
- Missing or ambiguous canonical task: quarantine and no counted run.
- Missing or ambiguous analyzer: quarantine that analysis; do not invent a pairing.
- A dataset transaction failing validation: no partial runs or analyses from that dataset.

The report distinguishes a run that already existed from one created by this invocation so its
net totals remain meaningful across retries.

## API and product behavior

Imported runs use the existing run and trial schemas wherever possible. They appear in:

- the canonical task's run list;
- the containing benchmark's filtered run list and counts;
- ordinary model, reward, status, and date filters;
- the run/trial detail view.

The attached analysis is available from the owning trial detail. An analyzer result never
appears as a separate run and never changes task or benchmark run totals.

No special “historical” or “synthetic” badge is required. If origin is displayed later, the
accurate label is “CLI import,” not a weaker execution status.

## Verification

The implementation must prove:

1. one three-task source job produces exactly three normal task runs;
2. each run is attached to its correct canonical task and benchmark;
3. three analyzer jobs produce exactly three attached analyses and zero extra runs;
4. rewards, costs, timestamps, models, and terminal states agree with the source trials;
5. the source job/trial identities and executed task digests remain auditable;
6. a second import produces zero new rows;
7. conflicting content or attribution fails without mutation;
8. ambiguous task or analysis pairing is quarantined;
9. dry run changes no database state;
10. the importer executes zero Git commands;
11. public APIs do not leak local absolute paths or private raw payload fields;
12. a representative real dataset is verified through task, benchmark, run, and trial reads
    before the portfolio backfill proceeds.


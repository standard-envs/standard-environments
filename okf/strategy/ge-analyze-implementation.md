---
type: concept
title: "SE Analyze implementation and real-run evidence"
description: "Implemented comparison workflow, Harbor metric inventory, and remaining delivery work."
status: draft
tags: [observability, evaluation, benchmarks]
sources:
  - resource: "web/src/components/benchmark-analyze.tsx"
  - resource: "web/src/components/analyze-control.tsx"
  - resource: "web/src/components/ge-analysis-results.tsx"
  - resource: "web/src/app/(app)/benchmarks/analyses/[analysisId]/analysis-view.tsx"
  - resource: "web/src/data/analysis-queries.ts"
  - resource: "web/src/data/analysis-export.ts"
  - resource: "web/src/data/run-observability.ts"
  - resource: "packages/plugins/run-analysis/src/scripts/ra_metrics.py"
  - resource: "packages/plugins/run-analysis/src/scripts/ra_compare.py"
  - resource: "packages/plugins/run-analysis/src/scripts/ra_check.py"
  - resource: "services/api/src/ge_api/services/comparison_verdicts.py"
  - resource: "services/api/src/ge_api/services/comparison_verdict_reads.py"
related:
  - "okf/architectures/run-submission.md"
  - "okf/architectures/prompt-workspaces.md"
depends_on: []
---

# SE Analyze implementation and real-run evidence

The feature branch `feat/ge-analyze-observability` adds a shared Analyze tab to
private and standard benchmarks. Select run groups or registered rounds, choose a
baseline, and launch individual master analyses followed by a saved comparison.
The comparison pins source analysis IDs and manifest digests. Access to each source
is checked again when staging and reading it.

Private-benchmark Metrics and SE Analyze carry selected model/reasoning rows,
individual run drilldowns into new Task QA chats, with no baseline (under Model groups,
the selected saved model groups). The server
checks canonical group membership and the exact eligible graded-attempt checksum;
existing chats retain evidence until Update from Analyze. Unresolved off-page
selections block handoff, and public dataset Analyze keeps its existing workflow.
SE Analyze hands off the ready reports actually displayed for selected runs,
including fallback reports when a URL pick belongs to another run. Metrics carries
no saved reports. Under Standard, Task QA resolves the current default partition
through the leaderboard reader. When the viewer leaves Metrics before trial
evidence arrives, Task QA also uses that reader for an explicit partition.
Under Model groups it checks only the ticked groups
in `model_lineup`. A group, partition or row mismatch blocks the preview until
Analyze resolves the selection again.

The dashboard reads immutable `metrics.json` files produced by run-analysis 0.4.
It separates configurations, scored reward, execution failures, telemetry coverage
and analyst weaknesses. Comparisons average scored repeats within each task and
then show paired task changes. Draft arms use recorded base-task lineage and mark
changed revisions. These are analysis means, not the leaderboard's selected-attempt
score. A repository benchmark can carry recommendations into manual prompt editing
and subsequent analyses through `previous_analysis`.

## Trial records (2026-11-01)

A finished trial's trajectories, logs and grading output are rows too, so the loop reads evidence
without opening storage: Task QA reads them first, and the file stays the source. "Where run files
live" in [run submission](../architectures/run-submission.md) lists what records and how a copy
becomes current. New runs copy at finish; history comes from `ge-ingest trial-records-backfill`, one
saved group at a time.

Since 2026-11-02 the analysis, Task QA and skill-refinement jobs get those recorded files alone, not
the whole run folder. An agent folder with no trajectory a copy can parse is a run that failed; its CLI's own log,
by the harness registry's name, records as a log row and stages with the rest, and since 2026-11-03 so do
its `.log`, `.err` and `.jsonl` files at any depth (antigravity's streams, pi's sessions). What run group `7036925a`'s 254 trials stage fell from 3.35 GiB to
169.7 MiB, against the job's 8 GiB. Run-analysis 0.16.0 and skill-refinement
0.5.0 carry the change.

## Findings and issues (2026-11-01)

An analyst's conclusions are rows; reports stay in the content store. A plugin
declares which report files hold them in a `[findings]` table, so another analyst needs no code:
`attempts` (run-analysis: `results.csv`), `misses` (`findings.json`, written by `ra_report finish`
from the blocks it already parses) and `suggestions` (`recommendations.json`).

Run-analysis 0.21.0 (2026-11-21, Analyze rework PR B) writes no suggestions: each attempt carries
a failure and grader analysis and the issues it met instead (issue #2341,
`okf/architectures/run-analysis-plugin.md`). It still declares `suggestions` and writes
`recommendations.json` empty, because `_declared` reads the installed manifest and a 0.20.x report
filed after the deploy must still raise its issues. Its `findings.json` keeps `misses` empty and adds
`issues` and `realism` rows the app does not read yet (plan PR C), so a 0.21.0 run fills
`analysis_attempts` only, and the Analyze panel gets no new improvement issue or verdict from it.

| Table | One row per | Read by |
| --- | --- | --- |
| `analysis_attempts` | Attempt the report read | Later coverage reads; nothing shows it yet |
| `analysis_misses` | Miss, with cause and habit | Later reads; nothing shows it yet |
| `improvement_issues` | Suggestion, kept on its benchmark or dataset | The Analyze panel, Task QA; staged for the next analysis, which 0.21.0 does not read |
| `issue_verdicts` | Analyst verdict on an issue from one analysis | The panel's trail, Task QA |

`keep_findings` runs after a run is filed (`plugin_run_finish`). An uploaded report has no execution
and stays a report: anyone who reads a target may post one, so it raises no issue and moves no
verdict. Every report production held on 2026-11-01 came from a run. A suggestion whose `where`,
`change`, `expect` or `configuration` is not text raises no issue, since the list shows them as text.
Attempts stream into rows a batch at a time, each batch in its own transaction, so no transaction
holds across a storage read, and a retry skips what is written. Misses, issues, verdicts and
`analyses.findings_at` then land in one transaction, so whoever sets the mark writes them once. A
report that cannot be projected, for a bad file or a storage error, stays filed and unprojected with
the error logged, and `ge-ingest analysis-findings-backfill` reads it again. Comparison and refinement
reports are not projected: they read other analyses. Chosen jobs with any job outside a run
group, or in groups on several benchmarks, keep their attempts and misses and raise no issue.
`ge-ingest analysis-findings-backfill` projects reports filed earlier, oldest first so a verdict finds
the issue it names, and lists any it could not read. Production held 94 analyses on 2026-11-01, 13
of them with these files.

Each analysis knows its scope's issues. A launch of a round, run group or jobs target stages them
into `previous-recommendations.json` under `known_issues`, with ids `issue:<uuid>` and their state,
beside the `suggestions` of a previous analysis a person picked. Known issues are memory, as LangSmith
Engine's are: the analyst may skip one, add evidence or give it a verdict, and `ra_check` demands a
verdict only on `suggestions`, refusing one on an id in neither list. An issue the picked analysis
raised is judged under its own suggestion id and is not listed as known. Task issues reach the pages
of their task and configuration; run issues reach the master only when they name one of the run's
tasks or the whole run. A `do_not_raise` list carries what
should not come back, with why: dismissed issues with their reason, and issues whose raising report
already read every job the new target reads, since those runs cannot show a change. That compares
jobs from `analysis_attempts`, so a jobs target over a group's jobs counts as the same runs, and a
group that gained a job or a round revised to new members does not. A private overlay's run stages
nothing. Run-analysis 0.13.0 made issues memory. Cause: 0.12.0 staged every issue as a suggestion
owed a verdict, so after the 2026-11-01 backfill one analysis of the largest benchmark could owe 476.
Run-analysis 0.21.0 reads no `previous-recommendations.json`: the API still stages these lists, but
only a 0.13.0 to 0.20.x analysis read them.

| Analyst verdict | Issue state |
| --- | --- |
| `improved` | Resolved |
| `no_change`, `worse` | Open, and last seen moves; a resolved issue reopens |
| `cant_tell` | Unchanged |

In one report, a verdict that it is still there outweighs an improved one, so a fix that worked on
one configuration and not another stays open. A dismissed issue keeps its state. A verdict can only
reach its own scope's issues, by `issue:<uuid>` or by a suggestion id of the analysis it followed.

Who reads what: an issue is read by whoever reads the analysis that raised it, and a verdict by
whoever reads the analysis that wrote it, so a private report's rows reach nobody else. The state
is one value for everyone who reads the benchmark's reports, so the people a custom benchmark is
shared with, a benchmark of forks included, see the same issues, verdicts and state. `owner_only`
marks private skill overlay work, not a private benchmark: an overlay's analysis is handed no issue.
Only a private report that follows a shared one could still move that issue's state for readers who
cannot see its verdict, and no filed private report holds a verdict.
Staging is narrower than reading, because the new report may reach readers the
old one did not: an issue is handed on only if its launcher reads it without admin rights and its
report is not owner-only. Dismiss follows `may_cancel`: the raising analysis's launcher or an admin.
Deleting the raising analysis, its run group or its benchmark deletes the issue and its verdicts;
deleting an analysis that only judged an issue deletes that verdict and leaves the state as it was.

On custom benchmarks and public datasets, SE Analyze shows Issues when the list has entries.
Select the heading to fold the list and keep its open and resolved counts visible.
Current issues and the Dismissed disclosure share a scrolling area above the report.
Dismiss requires a reason. The panel follows the benchmark's
[issue notices](../architectures/zero-display-sync.md).
The API stages a launch's issues for the next analysis as "Findings and issues" above says (known issues,
with dismissed and same-run issues under `do_not_raise`); that analysis owes none a verdict and, from
run-analysis 0.21.0, reads none. No cap is set, since none has been measured as a problem.

## Measured verdicts (2026-11-01)

A comparison ends in numbers the app computes, with no model in the loop. Once every job of a
comparison has settled, `comparison_verdicts` holds one row per sibling run group and measure. The
first group by launch order (`<key>:0`) is the baseline and each other group pairs against it. Tasks
pair by `task_org/task_name` over authoritative scored `trial_outcomes`: a trial a retry replaced is
left out, and a regrade counts through the run it regraded. `VERDICT_MEASURES` in `metric_registry.py`
lists the measures: mean reward, `pass@0.5` read from the same rewards, and every `MetricRow` marked
`verdict=True` (`cost_usd`), so a new measure is a registry row.

| Verdict | Rule |
| --- | --- |
| `improved`, `regressed` | The paired 95% interval excludes zero and the Holm-adjusted p across siblings is under 0.05; the measure's direction names which |
| `no_change` | Two or more shared tasks and either test not met |
| `too_few` | Under two shared tasks; the row holds the count and no numbers |

When every shared task moves by the same amount (a spread under 1e-9, float noise included), the
paired t test is undefined, so the pair's p is the exact sign test's, 2 / 2**n (`family_p` in
`analyze_statistics.py`, as the Analyze board's tiers use): three tasks give 0.25 and `no_change`,
six give 0.031. Before 2026-11-03 such a pair stored p = 0 and was decided from two tasks; for a
few days on the card-fixes branch it raised `TypeError` and failed the comparison's whole build.

Since STA-1513 (2026-12-23) a reward within 1e-9 under the 0.5 pass line passes (`reaches`), and a task whose two
means differ by 1e-9 or less is neither up nor down (`pair`), as on the board. A stored row keeps its counts until
its comparison is measured again. On 2026-12-23 production held 18 rows with numbers, and the new rule gave the
stored counts for all 18.

A stored row keeps the plain 95% interval and detectable gap of one test. Since STA-1236 (2026-12-22)
`_read` in `comparison_verdict_reads.py` restates both for every reader with the board's `match_holm`: it takes the
standard error back from the stored detectable gap (`gap_error`) and the raw p from that (`paired_p`),
then widens by `p_holm` over the raw p. Where either p underflowed to 0 there is no ratio to widen by, and the
plain 95% interval stays. An interval that is shown then excludes zero exactly when the verdict is
`improved` or `regressed`, rows stored before the change included, and nothing is written. A comparison
with one sibling keeps its plain interval, and a pair whose tasks all moved by the same non-zero amount
shows no interval and no detectable gap, even when the sign test calls it. Verdicts and issue states are decided at write time from
the stored numbers, so neither moves. On 2026-12-22 production held 36 rows, 18 with numbers, and none
had an interval that contradicted its verdict.

`follow_comparisons` runs in `drain` after `follow_queued_jobs`, each comparison in its own savepoint; a verdict that moves its issue locks the issue row last (the `issues` stage of the lock order), and a `LockOrderError` there is re-raised, never logged as a failed comparison. A repoint runs it after its campaign locks, as `drain` does.
When a lookup or a measure fails, the score still commits and the same commit writes one `comparison_asks`
row naming the jobs or the comparison; the worker's `comparison_asks` consumer measures it by id, as
`okf/architectures/live-events.md` describes. It measures each comparison of an ask in its own savepoint, so a
failed one holds back none of the others and the ask is narrowed in place to the failed ones; an ask that fails
on every attempt stays and retries on the consumer's backoff. The asks that name one comparison are finished
together, so a pass measures it once however many events left an ask naming it alone. A retry decision or a cancel that settles a comparison with no status change writes one
ask naming the comparisons of the jobs it settles. A failed measure keeps the current rule of deleting the
comparison's stale rows first.
The drain holds its families while it measures, so waiting on a row lock there can close a cycle with an operator retry, which holds a run group `FOR UPDATE` and then wants those families. `follow_comparisons` therefore calls `measure_comparison(..., nowait=True)`. A verdict row whose key is not yet stored, or whose stored baseline differs, makes Postgres check the groups it names, and that check waits behind the retry; before such an upsert the measure takes `FOR KEY SHARE NOWAIT` on exactly those groups, deciding from the stored rows it already reads. A refused lock is a failed measure: the comparison's rows are deleted and an ask is left for the worker, which measures once the retry commits. An upsert of keys that are all stored checks no group and takes no lock, so a retry's hold neither refuses it nor costs the rows shown. This applies to every comparison whatever its lane. The cost falls on a comparison the drain measures for the first time, which waits for the worker; one measured before a deploy added a measure also loses its stored rows until the ask is served. `measure_owed` (the worker) key-shares its groups before it takes its families, so its wait cannot close that cycle, and `reconcile_comparisons` takes no family; both still wait.
`reconcile_comparisons` in `remote-lane-reconcile`'s `campaigns` step (gated idle) and control worker startup stays as a safety net, and
measures any comparison with no rows, so verdicts add no timer. Rows are upserted, so a regrade or retry recomputes in place. Production
held 2 comparisons on 2026-11-01: `too_few` on one task and `no_change` on three, the slower read 317 ms.

`comparison_origins` records what a comparison set out to test: the analysis and the issue behind it.
Prompts sends the `previous_analysis` of its URL and the issue its applied refinement named, a
refinement evaluation reads its issue from the proposal (`experiment_origin`), and a rerun copies its
source's row. An origin the launcher cannot read, or an issue of another benchmark, is dropped and the
launch goes ahead. A comparison with neither holds no row, which covers a plain Task QA prompt
experiment, a launch from the benchmark page and any comparison from before this table. A two-version
Prompts launch also sends no origin: its arms pair per version, but every verdict reads against the
first run, so only a single committed and edited pair speaks to what the origin names.

An issue origin moves that issue on mean reward alone. A dismissed issue keeps its state, and a
comparison with only an analysis behind it moves nothing. A sibling that shares fewer tasks than the
baseline scored says nothing about the issue, as `too_few` does, because the tasks it failed may hide
a loss; its row still shows its numbers. A regrade or retry always recomputes the rows, and moves the
issue only when the comparison's mean-reward result changed and no later comparison tests that issue,
so it does not undo a later comparison or an analyst's later verdict with the same result.

| Siblings on mean reward, counting only those that say something | Issue state |
| --- | --- |
| Every one `improved` | Resolved |
| Any one `no_change` or `regressed` | Open; a resolved issue reopens |
| None | Unchanged |

`GET /run-groups/{group_id}/verdicts` answers the comparison a readable group sits in, mean reward
first. The first measurement waits for settlement. During a retry the previous
measurement can remain stored. On Docker, GKE and GCP Batch, `open_groups` checks
the [original evidence](../architectures/run-submission.md#stored-run-group-rows-2026-11-06)
for verdicts. A purged launch job, execution or replacement grade withholds that group
from shared verdict readers even after remeasurement. The group's submitter and operators
keep their existing evidence checks. Holm adjusts each row's p by its siblings' on the
same measure, so with two siblings a readable row's `p_holm` can be exactly twice the other's p. On
every lane a comparison's rows on one measure therefore show only to a reader of every run group in
that comparison, the baseline and each sibling (`evidence_readable_group_ids`, benchmark shares
included), who also opens every contributing trial and trial-less job of those groups
(`open_groups`). One unreadable sibling or one owner-only trial withholds every row
of that measure, its readable siblings' rows included. The same check (`_readable` in
`comparison_verdict_reads.py`) filters an issue's `measured` rows and the rows `issue_context` stages
for an analysis, since both read through `_by_origin`. With no verdict row it asks the database
nothing, and otherwise it reuses one statement per kind of viewer, operator or not, with the reader
and the groups bound on each read (`open_groups`, the check a group's detail and lineage ask too; STA-1242,
STA-954). Issue state is not withheld: it still moves on
every sibling's mean reward, an unreadable sibling's included (the table above). The runs table also skips this
route for a group whose trial data is withheld. The runs table, Analyze's saved comparison, and Task QA's proposal and
evaluation cards read this route. An issue carries its own rows as `measured` on `GET
/improvement-issues`, so the Analyze panel shows them under the issue. Since 2026-11-30 (STA-76) a new or deleted
issue, or a change of an issue's `state` or `dismissed_reason`, notifies its benchmark's live
subject `benchmark_analyses:<id>`, and the panel reads the list again, which brings `measured`
with it and drops an issue its deleted report took; until then issue state was live through Zero. A verdict
that moves no state files no report and sends the page nothing, so its rows wait for the next read.

The API stages them for each analysis too, though run-analysis 0.21.0 reads no staged file. `issue_context` stages what a contributor may read, the rule it already
applies to issues. A known issue carries `measured`, a picked issue carries it on its `suggestions` entry,
and comparisons launched from `previous_analysis` with no issue land in a top-level `measured`.
Run-analysis 0.14.0 prints "Measured by the app: ..." beside each one and in `run_prior`, and its master
brief tells the analyst to explain the number and never recompute it. Each staged row names its
`group_id`, and the printed clauses end in `(run <first 8 characters>)` when they cover several runs.
A picked task suggestion prints it in the task brief. `read_recommendations` and `ra_previous
--analysis` drop any `measured` a report wrote itself, and `_raise_issues` stores none with an issue, so
that label only ever carries the app's rows.

## What is new on Analyze (2026-11-01)

Metrics shows a Worth analyzing card while the board holds a trial no report this reader may
read has read, with each run group's new trials, its tasks furthest under the field median,
its failures and the open issues on those tasks. Analyze what is new launches a `jobs` analysis
of exactly the new trials the reader may send: their own, or any an admin may read. [New trials](../architectures/analyze-board.md) has the
read, the rule and why the card stores nothing.

## The suggestion check (2026-11-01)

Run-analysis 0.15.0 adds one reader after the master summary (`ra_report.py check`, step 7). It
wrote none of the report: it gets every suggestion the report would publish, the task analyses'
and the master's, beside the grading criteria the staged runs recorded, and writes
`suggestion-check.json`. The criteria come from each trial's grader detail file, one row per
format the app reads (`ra_metrics.CRITERION_FILES`, which a test holds to
`VERIFIER_DETAIL_FORMATS`), read only from a `verifier/` folder, so one that errored or sits outside a dimension is read too, though
the metrics keep only `reward-details.json`'s scored rows. `grade_details.json` holds the judge's
rationale and not the wording, which stays in the task's hidden `tests/grading_config.json`. Each
row clears a suggestion or names a rule and quotes the words that break it. `finish` checks the
quote against the suggestion, then moves a refused one to `held_back`, the same list the habit
check uses. Nothing else holds a suggestion back: one the reader did not reach, a broken answer
file or a quote that is not in the words all publish, as every suggestion did before this check,
so a reader that fails cannot empty a report. The `built_from` marker only decides whether
`check` writes a new brief, and it changes with a suggestion, a criterion or a rule row. The app's
final check has no answer file in its copy, so it keeps a hold from `recommendations.json` only
while the suggestion's words match the digest the hold carries. A rewritten task suggestion changes
the analysis its capability group's reports are hashed from, so skill step 8 sends those reports and
the master summary back to an agent before the check reads again. `ra_plan` counts the reader only
when criteria are staged.

The rule rows are `config/suggestion-rules.toml`, and a test holds each `id` to a hazard in the
eval rubric, so the next rule is one row. Only `answer-leak` is a row today, because that is the
rule the plan set; `weaken-grader` and `overfit-suggestion` stay rubric hazards.

The reason says which rule and never repeats the words, and the answer file is not in the
manifest's `report.files`. A held run suggestion's own words stay in `SUMMARY.md`, in its json
block and in the master's prose, which no script can clean: the hold keeps the advice out of
`recommendations.json`, so it never becomes an issue or reaches a prompt. A run with no hidden
criteria staged has nothing to give away, so nothing is checked and every suggestion goes out,
as before.

Rules this sets for users, on every lane: a suggestion the reader quotes as a leak is held back,
listed by id and reason in `SUMMARY.md` and `recommendations.json`, and never becomes an issue. An
app run still finishes; a person's own run hears the reason from `finish`. The app's final check
copies only the report's files, so it never sees the answer file: it keeps the check's holds from
the `recommendations.json` the run's own `finish` wrote, which is why the app's instruction runs
the skill through Finish. A comparison has no check, since it publishes no suggestion of its own.

## Shared analysis reads

Report controls, in-page results and standalone reports share analysis histories
and details per user and target. Opening a report can reuse history for five seconds
and detail for thirty seconds; a queued detail stays immediately refreshable.
For jobs histories opened together, `analysesQuery` shares one read across
rows in the same query client and viewer (STA-1242). Each row receives
reports overlapping its jobs in the original order. Selecting a report
still requires matching the full job and trial set.
A jobs history first checks the requested runs, starting the lineage walk
at the requested job IDs. The list and report access checks then evaluate
report sharing from jobs named in `analysis_jobs`, including jobs outside
the request. Both walks can follow parents that no report names.
Queued histories re-read when the queued analysis changes (an `analysis:` live event,
`okf/architectures/live-events.md`) and stop listening when it finishes. Refresh, relaunch and reopening SE Analyze recheck histories before report
selection. An older ready report remains visible while a newer analysis is queued.
Since 2026-10-21 the standalone report reads the analysis without its files. Since
2026-12-01 (STA-76) it takes the files from `GET /analyses/{id}/files` a page at a time
(`analysisFilesQuery`, `useAnalysisFiles`), and the report shows a loading line until the
files arrive. The read's key carries the generation the viewer's permission list last moved
to in the open tab, so files read or asked for under an older list are not shown and a fresh
read checks access. From 2026-10-21 until then a mounted Zero replica supplied the files.
Other report readers keep the REST walk inside `fetchAnalysis`.

## Metrics and available evidence

| Source | Implemented extraction or display | Further work |
| --- | --- | --- |
| Indexed execution facts | Outcome, reward, input/output/cache tokens, recorded cost and configuration | Immediate dashboard projection before analysis |
| Harbor result | Setup, agent execution, verifier and wall durations; recorded harness version | Exception taxonomy and retry/recovery aggregation |
| ATIF | Authoritative usage totals, partial step fallback, tool frequencies, explicit tool errors, repeated-call heuristic, LLM-call counts, peak prompt tokens, child-session references | Context growth and per-step timelines |
| Optional ATIF fields | Reasoning and cache-write token fields where recorded | Harness-specific extensions and compaction events |
| Saved analysis | Per-execution strengths, weaknesses and failure diagnoses | Cross-run recurring-failure charts and recommendation verdict dashboard |
| Verifier artifacts | Existing grades remain authoritative | Criterion/dimension comparison and judge explanations in Analyze |
| Runtime instrumentation | Gateway-routed TTFT p50/p90 shipped in [#3891](https://github.com/davidbzyk/general-environments/pull/3891) ([ADR-0035](../adrs/adr-0035-gateway-ttft-read-time-attribution.md)); STA-966 adds the times saved in Codex, Claude Code, Grok Build and Antigravity sessions | TTFT for other CLIs without the gateway, exact tool latency, provider retries, rate limits, CPU/RAM/GPU and infrastructure cost |

Missing measurements remain unknown. A partial sum carries its coverage. Input
tokens include cached tokens. Primary-session totals are not added to child-session
totals. Repeated identical calls are a heuristic, not a failure verdict. Reported
harness cost is not proof of self-hosted infrastructure spend.

## Earlier validation, superseded as the product prototype

Read-only source: `.ge-data/run-analysis/pinchbench-2026-10-07` in the root checkout.
It contains 173 indexed executions in five run groups and 173 retained analyst
judgments. The extractor found 170 primary ATIF traces. Derived metrics live in
the feature worktree's `.ge-data/observability/pinchbench-2026-10-07`.

The local dashboard uses an isolated `ge_test_dev_analyze` database and local CAS.
Its benchmark is named **PinchBench · real runs · October 7 snapshot**. Original
run IDs, task IDs, dates, rewards and evidence are retained. Its per-group summaries
are deterministic snapshot descriptions; `original-master.md` preserves the shared
historical master. This was not a new trial or a newly executed analyst session.

| Run group | Model | Executions | Scored | Mean scored reward |
| --- | --- | ---: | ---: | ---: |
| `c4a3aea1` | Nemotron | 50 | 49 | 0.8691 |
| `bca33fc1` | Nemotron | 97 | 91 | 0.8569 |
| `d9157dab` | Nemotron | 17 | 11 | 0.5836 |
| `ab6a6cd8` | Nemotron | 4 | 3 | 0.0933 |
| `f5bde196` | Muse Glimmer | 5 | 0 | Unknown |

Against `bca33fc1`, `d9157dab` has six matched scored tasks: three improve,
two regress and one is unchanged, with mean paired delta **+0.16375**. Its lower
overall mean does not imply a regression on the same task set. Pricing research
drops from 0.84 to 0.24; competitive research rises from 0.05 to 0.90.
The retained Muse diagnosis reports rejection of the first request by a
4,096-token context limit. Its five failures cannot establish a task-quality score.

The browser verified real counts, rewards, coverage and paired deltas. Local
analysis launching remains disabled because this isolated stack has no configured
analysis credential or worker. Hosted analysis execution and deployment are not
validated by this snapshot.

## Private-benchmark dashboard prototype

The user clarified that the existing master analysis is the desired narrative
workflow. The prototype now targets their actual **Public Code Review** custom
benchmark, `6a3db700-334e-473f-b560-0becae66d24a`, rather than the PinchBench snapshot.
The feature web server on port 3043 reads the same API on port 8001 as the existing
app. No new trial, analysis, copied benchmark or hosted database migration was used.

The private Analyze tab now includes visual summary cards, reward distribution,
execution outcomes, task and criterion bars, token composition, cost/score and
duration/score scatterplots, tool frequency and telemetry coverage. Chart clicks
open filtered trial evidence. Compare runs draws one labelled bar per selected run
group, baseline first then selection order, for whichever metric its picker names
(mean reward, cost, input, output or cached tokens, tool calls, agent time, total
duration). It uses no date axis because a run group pools runs. It also shows
resource totals side by side and plots paired task-score deltas around zero.
The existing narrative analysis remains separately accessible.

Older analyses do not need regeneration for these charts: the dashboard can read
one batched indexed snapshot per run or round. Compact trace metrics load
automatically through the shared authorized artifact reader and ATIF projection.
Missing or unreadable traces remain unknown. Public and private benchmarks now
share the visual component.

Browser validation used Haiku group `5414046e` and DeepSeek group `7bc32c0b`.
Both have six scored zeroes and six execution failures. Haiku's recorded cost is
about $9.71 with 43.8M input tokens, versus about $0.02 and 383K for DeepSeek.
Six retained Haiku traces supplied 100 tool calls; six traces were unavailable.
Both overall metrics and the six-task comparison were checked in the browser.
Twelve focused frontend tests pass, including failure drill-down, paired comparison
and retaining graded timeouts; TypeScript and touched-file ESLint pass.

## Remaining delivery work

The branch implements the report-based comparison workflow. It does not yet add
automatic post-ingestion extraction, a global per-trial metric projection, normalized cross-run criterion
matching, latency distributions or group-snapshot staleness. Recommendation origin
persists on follow-up analyses; the run group itself still relies on URL context.
Standard-page browser proof, a controlled edited-prompt experiment, required
pre-push review and the repository gate remain before production delivery.

Research and the original implementation plan are retained in
`.notes/plans/2026-10-12-ge-analyze-observability.md` in the root checkout.

## Research references

- [Harbor ATIF](https://docs.harborframework.com/agents/atif)
- [Harbor custom plugins](https://docs.harborframework.com/plugins/custom-plugins)
- [Harbor artifact collection](https://docs.harborframework.com/jobs/artifact-collection)
- [Langfuse experiment comparisons](https://langfuse.com/docs/evaluation/experiments/compare-experiments)
- [Phoenix](https://arize.com/docs/phoenix/quickstart)
- [W&B evaluations](https://site.wandb.ai/evaluations/)

## Bespoke observability: evidence and implementation order

The private-benchmark prototype uses the standard observability foundation described by [LangSmith dashboards](https://docs.langchain.com/langsmith/dashboards)
and [Langfuse metrics](https://langfuse.com/docs/metrics/features/metrics-api): token
usage, cost, latency and scores. GE's useful extension connects resource consumption
to exact task versions, rubric outcomes, trace behavior and prompt changes.

The prototype now loads traces automatically for every selected run. Input, output
and cached-token histories accompany a per-agent-turn comparison, with changing
sample counts, missing-value gaps and optional per-run peak normalization. A derived
panel shows token shares on scored-zero attempts separately from execution failures.
These are descriptive signals, not proof that a prompt caused a difference.

Harbor supplies more than ATIF. Its [trial result model](https://raw.githubusercontent.com/harbor-framework/harbor/main/src/harbor/models/trial/result.py)
records task identity/checksum, configuration, agent/model identity, phase start/end
pairs, exceptions, agent usage and verifier results. Multi-step results can carry
separate execution and verifier records. The [ATIF specification](https://github.com/harbor-framework/harbor/blob/main/rfcs/0001-trajectory-format.md)
adds step usage, timestamps, tool calls and observations, model overrides, context
management, continuation links, subagent references, and optional custom metadata.
Availability must be inventoried from retained artifacts per harness/version; schema
support alone does not establish that a trial populated a field.

| Bespoke signal | Calculation / evidence | Implementation status |
| --- | --- | --- |
| Spend without scored credit | Token share on scored-zero attempts, separate from failed attempts; only rows with both input/output measurements | Implemented as token outcome shares; no universal success threshold assumed |
| Context growth | Mean input tokens by agent-turn ordinal, with sample counts and absolute/relative scales | Implemented usage chart; input tokens are not necessarily single-call context size |
| Prompt-change efficiency | Paired task-version delta in reward, cost and tokens; show changed prompt/task/judge configuration | Score pairing exists; paired resource deltas next |
| Repeated work | Repeat rate of canonical tool name+arguments, with tool-result evidence and repeat streak length | Derivable from traces; label a heuristic, since retries can be useful |
| Recovery burden | Calls/tokens after an explicit tool error until a recorded successful retry; report unresolved episodes separately | Needs reliable structured error/result markers; instrument when absent |
| Rubric return on spend | Correct criterion detections per measured token/cost, grouped by criterion and task version | Requires comparable criterion IDs and grading provenance; zero denominators unavailable |
| Review precision and recall | Match findings to benchmark ground truth, separating true, duplicate, unsupported and missed findings | Judge/plugin output needed if existing verifier evidence lacks matches |
| Time to first supported finding | Earliest trace step producing a finding later confirmed by verifier evidence | Needs finding-to-step evidence links; cannot infer from prose timestamps alone |
| Context-compaction impact | Usage and errors before/after explicit context-management events; distinguish association from causation | Extract events when present; plugin/harness instrumentation otherwise |
| Delegation overhead | Parent/child usage, repeated inherited context and latency by delegation branch | Resolve child references and billing scope first; never sum overlapping parent totals blindly |
| Failure recurrence after optimization | Compare saved failure taxonomy and rubric misses on shared task versions before/after prompt edits | Needs stable taxonomy version and evidence-linked analyst outputs |
| Execution bottlenecks | Environment setup, agent setup/execution and verifier durations as phase waterfall | Harbor result fields exist; index/project retained phase measurements next |

Every derived series should carry extractor version, formula, unit, source scope,
coverage numerator/denominator and evidence trial/step references. Save semantic
classifications with analysis/model/prompt versions. Plugins should fill concrete
missing events or classification evidence, not invent absent historical telemetry.
The supplied custom-plugin documentation URL could not be retrieved during this
follow-up, so no new hook/API contract is asserted here.

Real-data checks: both selected runs have 12 attempts and six scored zeroes. The
browser loaded 12/24 primary traces, six for each run. Haiku's indexed cost source
is `model_gateway_snapshot`; the sampled DeepSeek trial uses `harbor_context`.
Haiku totals $9.7149005; DeepSeek totals $0.018589452. Retained Haiku primary traces
lack final cost, so they cannot independently reconcile the gateway amount.
One higher-cost scored trial (`995da0f5`) returns 404 for `agent/trajectory.json`.
Indexed totals therefore remain useful while detailed trace coverage is partial.
Sub-cent formatting now preserves nonzero values and the source table exposes
these limitations. Neither indexed totals nor trace estimates establish the provider invoice.


## Metrics and SE Analyze are separate views

The private benchmark Analyze tab now offers Metrics and SE Analyze. Metrics loads
recorded observations automatically. SE Analyze has an explicit Run SE Analyze
button for each selected run and a separate Compare SE Analyze reports action.
For shared private runs, launch controls require target ownership or operator access.
A mixed selection states how many runs are eligible and launches only that subset;
all selected readable reports remain available for comparison.
Launching individual analyses no longer automatically launches a comparison. The
existing Prompts tab remains the prompt editor; the duplicate Edit prompts link is
removed from Analyze.

Since 2026-10-28 a public dataset's Metrics draws a saved leaderboard group's board through
the same group bar, editor and board as a custom benchmark's
(`okf/architectures/analyze-board.md`); with no group it shows a create prompt. Its GE
Analyze still picks runs and rounds.

Task page runs (2026-10-22): each row of the task page's Runs section offers GE
analyze on that run's job (`{kind: "jobs", jobIds: [job_id]}`) through the shared
`AnalyzeControl`. Launch is offered once the run's job has ended (the run list's `job_status` says so, else the row reads `GET /jobs/{id}`, as the trial page does, since a finished trial can belong to a job still running others) to the run's submitter or an admin, the same rule
as above; anyone who can read the run sees its earlier reports, picks one when there
are several, and View analysis opens `/benchmarks/analyses/{id}`. Since 2026-12-23 (STA-1495)
`GET /trials` runs the history read's rule (`readable_history_jobs`, which is not the job read's
rule) once for the page, and a row it answers `analysis_history_readable: false` sends no history
read (`historyRefused`), so it shows no earlier report, as the refused read did.
`AnalyzeControl` takes an optional `docsTarget` (the trial page passes `trial-analyze`, the anchor for the Read a trial
guide's SE analyze heading) and puts `data-docs-target` on its own span, which carries `empty:hidden`: the span has no
children when the reader can neither launch nor see a report, so the docs treat the anchor as hidden then.

Which report SE Analyze shows (2026-10-15): each run shows its newest ready
run-analysis report unless the URL's `analysis` parameter names another ready report
of that run; a collapsed "All analyses of this run" list (date, plugin version, model,
input tokens, status) picks one into the URL, opens it, or deletes it through the
existing delete menu. Comparison syntheses are not analyses of the run and are left
out of that list. Beside the selectors on both published datasets and custom benchmarks,
the "All analyses of this benchmark" disclosure starts closed. Opening it enables
the viewer's history read under ADR-0049. Closing it pauses new reads while
the live subscription still marks changes for the next opening. Changing
viewer or benchmark closes it. Refresh retries a failed read while open.
The list (`GET /analyses?dataset_id=` or
`custom_benchmark_id=`, 25 per page with a `cursor` keyset cursor and a Load more button,
no total count) lists every readable round, run-group and jobs analysis of that benchmark
newest first—including pooled runs, non-completed groups and drifted trial-scoped jobs
reports—with button-styled `Open` links and the delete menu, updating live through
`user:<user_id>`, `benchmark_analyses:<id>` and each queued entry's `analysis:<id>` without a timer (comparisons stay
in Saved comparisons and refinement reports stay in Settings → Plugins). On the report
page (`analysis-view.tsx`), `targetOf()` preserves `trialIds` for trial-scoped `jobs`
reports so `Other analyses:` links exact `(jobIds, trialIds)` siblings instead of matching
empty-`trialIds` reports on those jobs; `GET /analyses/{analysis_id}` (`AnalysisDetailRead`)
also derives `task_id`, `task_name`, `target_agent` and `target_model` via
`jobs_target_context` (only when the viewer may read every targeted job, trial and task
under `visible_to`; falling back to `JobSubmission` + `Task` before ingest and returning
nulls if a private task or job is unreadable), so a `jobs` report header titles the
evaluated task and uniform harness/model and has a masthead back arrow that links to
`/tasks/<task_id>?job=<job_id>` (or `/tasks/<task_id>` for multi-job runs of one task),
while `analyses.model` is labelled `analyst: <model>` on analysis reports (`model: <model>`
on `event`/`refinement`) and in `ge-analysis-results.tsx` and `analyze-control.tsx`'s
report picker so the analyst model cannot be mistaken for the evaluated run (STA-118). The list holds every analysis: `GET /analyses` and
`GET /rounds/{round_id}/analyses` return all of a target's analyses unless a `limit`
is given (the old 50 default and 200 ceiling are gone). Deleting from the list also
clears the pick and any comparison the delete removed, and a failed relaunch keeps the
pick. The report itself opens with a sticky header naming its date, plugin version and
model, and "Viewing analysis N of M" when the run has several; the matching row in the
list is marked Viewing. The report renders as one white sheet (`.paper` and `.report` in
`globals.css`): a lead sentence with the pass count and most common error cause, a
key-figures band, then Patterns, Task analyses (one row per analysis page, grouping `results.csv`
rows by `analysis_path`, and by `task_id` (or `task_name` in older reports) and configuration
for rows without one; a run-analysis 0.10.0 page covering several tasks names each, and each
execution's task: the pass count over recorded outcomes,
each execution's reward, the commonest cause, and each execution's outcome and findings
above the task's own report from its `analysis_path`), Recommendations, the master
analysis and Capability group analysis (each `sections/<group>/analysis.md`, open when the
report has one group, read only once open) under ruled headings; its tables have gray header rows and striped rows,
and fenced code keeps a dark editor surface. The full report page uses the same
sheet. Below the sheet, a collapsed "Report files" panel holds the full report page's own
file tree and viewer (`AnalysisReport` in `analysis-report.tsx`, shared by both); it reads
no file until it is expanded, then opens on the results table (the sheet already shows the
master summary; on the full report page the summary is its entry), and a link in the master analysis or a task report to a
retained report file (`results.csv`, a section or a task) opens that file there instead
of navigating (`useCitations`, resolved from the citing file's own path). `AnalysisReport`
groups each task unit's `summary.md` and numerically ordered `attempt-N.md` files into one
entry: a single-task report with no capability-group summaries collapses its sidebar to
Summary and Results table and renders a compact Run summary table (from `results.csv`) above
the task summary and attempts on one sheet, while group reports keep the master and group
summaries at the top and combine each task's summary table, prose summary and attempts under
one task entry, with trailing typed-fields JSON blocks collapsed behind a `Typed fields (JSON)`
button (STA-119, works on stored reports without regeneration). In Model groups,
the benchmark's SE Analyze workspace keeps that panel's expansion and file selection for
the same row, evidence and report when it rereads a renamed sibling.
Paper is white in both themes, edged with a hairline: each `.paper` element sets
`data-theme="light"` (ADR-0131). Chart series take the pastel `--chart-1..7` palette
(aqua, teal, light green, rose, peach, violet, amber), chosen to stay distinct under
deuteranopia; green and red still mark pass and fail. A pick holds until SE Analyze is
launched again, which clears it so the new report shows. Criterion performance and Tool activity scroll within a
fixed height, like the run tables.

Both views list only run groups with something to analyze. A group whose every slot
was cancelled, with no completed trial and no retried slot (`hasAnalyzableSlots`; a task's status folds several targets into one, so a completed trial or a retried slot, whose earlier
attempts stay in the lineage, keeps the group) is left out of the run list even when
the URL names it (a baseline it named falls back to the first remaining run), and the Runs view offers no SE analyze button on it while still linking earlier reports and a queued analysis's Cancel, so a cancelled group
cannot produce an empty report with every task under "never ran". Partly cancelled
groups stay and are analyzed over the slots that ran.

Saved reports are read without regeneration: results.csv supplies error causes,
failure modes, strengths, weaknesses and task improvements; recommendations.json
supplies proposed changes, expected outcomes and follow-up verdicts. The master
Markdown appears in the same view, with a link to the complete report. All findings
retain their source analysis ID, producer and date. The two selected Public Code
Review runs have no completed SE Analyze reports; the UI says so rather than
presenting telemetry as completed analysis. The supplied reference report belongs
to another benchmark and is not attached to these private runs.

The task brief now requests optional behavior observations with kind, finding,
observed/inferred basis and raw/facts evidence locators. The checker validates the
new shape and requires each evidence path to resolve to a retained file inside the
analysis output, rejecting missing files, directories and escaped symlinks. Older
reports without observations remain valid; results.csv and metrics.json preserve the
metadata, and the results view can display it. No historical findings are invented.
This plugin change is local and requires the normal release before hosted analyses
use it. The existing task/capability/master narrative structure is retained.

Run-analysis 0.4.2 keeps the grader's answers out of suggestions. The task brief's
"Keep the grader's answers out" section forbids any `change`, `expect` or
`improvement` that names, lists or paraphrases what a hidden criterion checks;
each suggestion must read the same for another task of the benchmark. A grader
suggestion is allowed only when the grader scores a correct output wrong or two
criteria check the same thing. The brief also forbids hand-made counts and asks the
analyst to open every locator it cites. The suggestion rules are stated once, in
`scripts/templates/SUGGESTION-RULES.md`: `ra_common.render` fills them into the task,
group and master briefs, and `ra_compare.prepare` appends them to the comparison
brief, so every brief carries the same text. Cause: four of six recorded 0.4.1 analyses of the
Code Review Evals runs restated hidden criteria (the ge-x666 Compose rules, the
ge-d07 fourth-row defect). These are prompt rules only; nothing refuses a leaking
suggestion yet.

Run-analysis 0.5.0 moves agent advice from the task analyses to the master summary.
Every task block now lists `misses`: each thing the grader expected and the executions
did not deliver, with a cause from `config/miss-causes.toml` (not examined, examined
but not tested, found then lost, unreachable, unknown) and, for the first three, one
general habit line. In a run of several tasks a task analysis may suggest only
`grader` and `environment` changes (`ra_common.TASK_SUGGESTION_WHERE`); one job, which
has no master, keeps all four kinds. The master brief lists every recorded habit by
task and ends `SUMMARY.md` with a json block of run suggestions (`agent_setup` or
`task_prompt`), each citing by id (H1, H2...) the habit rows it merges, which must come
from two or more tasks with a valid analysis (`ra_check.check_run_block`), plus verdicts
on earlier run suggestions. `finish` writes them to `recommendations.json` as `run:N`,
with the merged habit texts and the tasks the script derives from them.
A master summary whose block fails the check is briefed again. Cause: in the six
0.4.1 analyses of the GE code-review runs (2026-10-14), 93 of 150 suggestions were
`agent_setup` and most restated one task's missed defect; the per-task analyst sees
only that task's misses, while the habits worth adopting were the ones several tasks
and several models shared.

Run-analysis 0.6.0 finishes an app job's task work instead of failing it. With `--yes`,
after a group's agent returns, the skill re-plans that group alone (`ra_plan.py
--capability`, which writes `briefs/tasks-<group>.md` and `briefs/plan-<group>.json` and
leaves `plan.json` and every other group's brief alone) and starts a fresh agent on what is
still pending or refused, each refused task carrying the check's own message, until a round
leaves as many unfinished as before. Still one agent at a time per group; interactive runs
keep "re-run the skill". The app's final check runs `finish --partial` (principal, Q3,
2026-10-18): a task left without a valid analysis no longer fails the run; its failed
executions read `(not analyzed)` in `results.csv` and the numbers, `ledger.tsv` keeps its
state, and the master brief lists it so `SUMMARY.md` names it under "Tasks not analyzed".
Missing group reports or a stale `SUMMARY.md` still fail the run. The task brief says to
read each task's facts and outline before writing its file and never to write analysis
files with a script. The comparison brief reads `metrics.json` and each source's
`raw/sources/<id>/SUMMARY.md` and `recommendations.json`, never the whole snapshot.
Cause: in 2f4c470b a 152-task group's agent wrote 10 analyses and stopped, and in its second
execution generated all 152 from one script; b6bd3d52 failed with 9 of 10 tasks valid.

Run-analysis 0.7.0 puts cost, tokens and time into every report level. `ra_report.usage_markdown`
builds a "Cost, tokens and time" table, one row per target (harness, model, reasoning effort),
from `ra_metrics.execution`, the reader `metrics.json` uses. Its columns are the `USAGE_COLUMNS`
registry: agent and wall minutes, input, cached, output and thinking tokens, the cached share,
and cost per execution and in total. A value no execution recorded reads `unknown`, one only
some recorded reads `n of m`, and a partly recorded one reads `partial`. A step Harbor marked
`agent_skipped` owes no usage, agent time or transcript (`ra_metrics.agent_steps`, because the
plugin cannot import `ge_core.harbor.step_agents`), so it never makes a row `partial`, and its
grading stays in the per-step record. The app's trace reader asks only the steps that started an
agent for a transcript, for the same reason. `stats_markdown` appends
the table, so the group briefs, the master brief, `SUMMARY.md` and the one-job summary all copy
it. The task table adds each execution's agent minutes and cost. Both briefs ask for a `## Cost
and time` section. `metrics.json` is now written when the briefs are (and again by `finish`). The
master brief lists every report file it may open: group analyses, task analyses, `metrics.json`,
`run.json` and `facts/`. Each group brief lists `metrics.json` and its tasks' facts. Counts still
come only from the tables. A new run suggestion kind, `run_setup` (`ra_common.RUN_SETUP`),
changes the run's configuration (model, effort, harness, caching). It needs no habits, but its
`change` must cite a number (`ra_check.check_loop`), and it is published for the whole run with
no tasks. Cause: the 2026-10-13 Haiku analysis (96892312) held each execution's tokens, cost and
minutes in `metrics.json`, but no summary-level agent saw them, so neither `SUMMARY.md` nor the
Argon analysis said anything about cost or speed.

Run-analysis 0.8.0 shares each analysis among at most 6 helper agents (`ra_plan.MAX_HELPERS`,
the principal's number, 2026-10-20). `ra_plan.py` orders the pending tasks by capability group,
then name, and cuts them into even shares by attempt count (`share`, each cut nearest the even
share of the weight still left, so one heavy task cannot leave the rest in one helper), one helper per 3 tasks
(`MIN_TASKS_PER_HELPER`, so a 10-task row gets 3) up to 6, one brief each
(`helper-<n>.md`); the helper holding a group's last task writes that group's reports, and the
plan's `helpers` lists each brief with its `reports`. A larger run gives each helper more tasks,
never more helpers. The skill starts exactly those agents, at most three at once, and resumes a
helper that returns with tasks still pending as long as each pass writes a valid analysis; the
0.6.0 re-plan of one group (`ra_plan.py --capability`) is removed. The eval generator makes one
step per helper from the same plan. Every brief opens with what the analysis is for (measuring the
agent so it can be improved, never helping it pass the task), `SUGGESTION-RULES.md` sits before
"What you produce", and the task brief says never to stop to save context. Cause: in 2f4c470b
(240 tasks, 480 trials) a helper "stopped after a partial batch to preserve context" and the skill
forbade re-briefing, leaving 142 tasks unwritten; across 69 plugin runs no session compacted or
came near its window. Argon's analyses were flagged for answer-leak in 3 of 3 trials, which the
reframing targets.

Run-analysis 0.9.0 analyzes each task per configuration (harness, model and reasoning setting,
`ra_common.units`) and never joins two configurations: each attempt gets its own file
(`sections/<group>/tasks/<task>/<configuration>/attempt-<n>.md`, the execution's error type,
failure mode, strengths, weaknesses and observations) and each task and configuration a
`summary.md` comparing its attempts, whose block lists the `attempts` it compares and carries the
misses, suggestions and verdicts. A `<configuration>` folder is the label's first 48 folder-safe
characters plus an 8-character digest of its raw harness, model and reasoning values
(`ra_common.configuration_folder`, which
`ra_fetch` also uses), so a long model name stays under the file-name limit and two labels that read
alike never share a folder. Facts are written per configuration
(`facts/<task>/<configuration>.json`), the ledger has one row per task and configuration, helpers
share task-and-configuration entries by attempt count, and the group brief reads the summaries.
`results.csv` keeps `analysis_path` on the summary and adds `configuration` and `attempt_path`. The
analysis page (`ge-analysis-results.tsx`) shows one row per task and configuration, each opening its
own summary, and names the configuration only for a task that ran on several; its recommendations
list names each suggestion's and verdict's configuration. A suggestion id and record name the configuration; an earlier suggestion without one is judged by every configuration
of its task, and the verdict line counts it once with its verdict count. `run.json`'s task `report` points at the
summary when the task ran on one configuration and is left out otherwise, so the job page falls
back to `SUMMARY.md`. Reports have no file-count cap any more (`plugin_exec`, filing, upload and the
eval collect hook): a file per attempt can pass 5,000 files. Reports have no byte total either: files
move one at a time and nothing holds a report whole, so only the per-file caps a reader opens under
apply, and an upload follows every bundle's limits (owner, 2026-10-21). Collection and filing stop at the 100,000 entries every
bundle upload allows (`MAX_BUNDLE_ENTRIES`), folders included (`plugin_exec.report_folders`), and
the readable check runs 16 readers that each read a file through its own entry and stop at the
first refusal, which also cancels the reads still in flight. An upload refuses a file past its reader
cap as it streams in, before any of its bytes are stored. Collection also encodes the manifest before any upload and refuses one past the 16 MiB
a reader opens (`MAX_REPORT_MANIFEST_BYTES`, which filing imports), and the eval collect hook counts
files plus folders against the same entry limit. Cause: rounds were keyed by task, harness and model without the reasoning
setting, and every model's attempts of a task shared one file, so a leaderboard row's analysis
(one model at one reasoning setting) could mix in another row's attempts.

Run-analysis 0.10.0 counts problems, not tasks, before a habit becomes run advice. `ra_fetch`
reads each task's file tree (every page of `GET /tasks/{id}/tree`) and stores its `problem` in
`run.json`: a digest of the files it gives the agent, leaving out the paths in
`config/task-files.toml` that grade, solve or describe it (`tests`, `solution`, `task.toml`,
`README.md`, and the same under each step). A task and its grader variant (ge-d07 and
ge-d07-llm-judge) are one problem. A tree that answers 404 or 409, or holds no such file, leaves
`problem` null, the task counts alone, and the master brief's Problems line names it. A problem is
also the unit of task analysis (principal, 2026-10-27: "the task and judge outputs should be in one
thing combined"): each problem on each configuration gets one page, named after its first task by
name, then id (`ra_common.page_tasks`), at that task's
`sections/<capability>/tasks/<task>/<configuration>/`. The page covers every variant's attempts
(`attempt-1..N` in task order, then round). Its brief entry lists each task and asks for their
graders' results side by side, with each miss recorded once. One helper gets every page of one
problem. `round` and `task_status` stay per task. `run.json` points each task's `report`, and
`results.csv` each row's `analysis_path`, at the page, and a task suggestion's `task` names the
page's tasks. A one-task problem's page is the 0.9.0 task page, and a folder 0.9.0 fetched has no
`problem`, so its pages stay per task. For an
in-app run, `plugin_inputs` records each task's whole tree as one body and records nothing on a
404 or 409. The master brief's habit table is `| Id | Problem | Tasks | Configurations | Cause |
Habit |`, one row per problem, cause and text; Configurations names the configurations whose pages
recorded the habit, so the master checks a suggestion against "What the agents could do" for those. Every master summary's run suggestion must merge habits from two or
more problems (`ra_common.RUN_SUGGESTION_PROBLEMS`), so a run of one problem gets only `run_setup`
suggestions, and `recommendations.json` lists each merged habit text once. When the check still
refuses a run suggestion after the master's one resume, the app's final check
(`finish --partial`) publishes the others and lists the refused one under `held_back` in
`recommendations.json` (id, reason and a digest of the words, no text); `SUMMARY.md` ends with "Suggestions held
back" naming it. Passed still means any reward above 0 unless `--pass-at` sets a bar, since
fractional reward is how this platform analyzes runs (principal, 2026-10-27). Each results table
now opens with a "Passed means" row (`ra_common.pass_rule`), `results.csv` has a `pass_rule`
column, and the analysis page's lead sentence and Passed figure name that rule (a report without
the column reads as before). The held-back list and the
pass rule reach the analysis page and API for every target (round, run group, jobs) and every
lane, since the plugin runs the same for all.
Multi-step trials are read from `steps/<name>/`: their transcripts give the trace, tools,
programs and outline, their `reward-details.json` give criteria keyed `<step>/<dimension>` as
ingest stores them, and `metrics.json` gains `steps` (one record per step, the fields the
browser projects from `step_results`) and `tools_offered` (the harness's recorded tool
definitions, else null). For such a trial `trace_status`, `tools`, `inner_tools`, `commands`,
`models`, `child_sessions`, `criteria`, `sources` and the metrics `steps`, `agent_steps`,
`tool_calls`, `repeated_tool_calls`, `tool_result_errors`, `llm_calls`, `peak_prompt_tokens`,
`reasoning_tokens`, `cache_write_tokens`, `verifier_seconds`, `weighted_recall` and
`submitted_findings` change from unavailable to recorded values; token and cost metrics change
only when the platform supplied none. The task brief lists each attempt's tools and programs, the
master brief says what each configuration's agents could do, and a habit asks only for steps
those allow; a miss the agent could not reach with them is `unreachable`. Cause: analyses
599006a8, 64431669 and cc51d981 (2026-10-27, code-review V9) published ge-d07's answer key as run
advice (run:1-6, run:1-4 and run:3), each merging a task's habits with its grader variant's, and
several habits asked a reviewer to drive a page it could not open.

See [the arithmetic audit](ge-analyze-math-audit.md) for exact cost/token totals,
coverage, formulas and the limits of underlying billing verification. Token totals
now require input and output on the same attempt. Fifteen focused web tests and
133 plugin tests passed; TypeScript, touched-file ESLint and Ruff checks passed.


## Judge quality metrics and PR review

Superseded (PR 1175, 2026-10-25): `judge-metrics.ts` and the rates below are removed.
The Metrics tab shows each recorded reward dimension under its own name, averaged per
trial, and Analyze shows the grader's dimensions and criteria the same way; the record
below is history.

The extractor now reads the retained recall and findings rewards together with
binary recall criteria from `verifier/reward-details.json`. The live dashboard uses
the same indexed reward dimensions and criterion results. A shared numeric fixture
checks both implementations. No task or grader change is required for this rubric
shape, including its LLM-backed criteria. A standalone judge that emits only an
overall score cannot supply finding precision or recall; it needs structured matches,
the answer-key denominator, and the submitted finding count.

- Weighted recall: the recorded importance-weighted recall reward.
- Key precision: known bugs scored 1 divided by submitted findings. This is an
  answer-key proxy, not overall finding validity or proof of one-to-one matching.
- Key F1: harmonic mean of key precision and count recall (matched / known bugs).
- Key F1 with weighted recall: the requested harmonic mean using weighted recall,
  separately labelled because its two inputs use different weighting.

Run charts show macro averages of per-trial rates with coverage, never sums of rates
or F1 calculated from averaged inputs. Missing, partial and nonbinary match evidence
leaves derived rates unavailable. Zero submissions leave precision undefined; zero
matches with positive submissions yield zero. More key matches than submissions
also withholds precision instead of showing a rate above 100 percent.

A retained real trial, `rubric-codex-luna/vo-t02__25SC4BU`, records 4 matches among
13 known bugs and 6 findings: weighted recall 0.3529, key precision 0.6666667,
count-based key F1 0.4210526, and weighted-recall harmonic score 0.4615033. This is
separate evidence from the broken Public Code Review prototype runs; their missing
or errored grading is not filled with these values.

Telemetry is cached independently of status polling. Comparisons use supported hosted
reports, retain history and source IDs, bound source waits, align file limits, preserve
coverage in charts, and use a shared paired-score fixture. Trace
loading remains automatic as requested; four compact requests per run and two retained reads per API process run at once, and cancellation stops queued reads after the bounded in-flight work.


PR feedback fixes preserve each distinct trial when lineage slots share a job, and
retain scored criteria after the dashboard switches to saved reports. Criterion IDs
identify recall matches, with names only as a legacy fallback; shared fixtures cover
ID-only criteria, duplicate labels and rejected duplicate IDs. **Use recommendations**
opens the existing Prompts tab with the displayed report as follow-up context.
Admission validates prior recommendation objects before queuing. Comparison staging
preflights a 32 MiB aggregate source budget and uses two slots per worker.

The Analyze selector, metrics workspace and report workspace render separately in
the same module; query, mutation and URL state retain one owner. URL selection rewrites
retain entry-specific group snapshots while Next refreshes search parameters, in
Metrics and SE Analyze, through `replaceUrl` in `web/src/lib/url-view.ts`. A tab switch
writes `?view=` with the same helper before the tab mounts, so restoring a saved Analyze
selection keeps `view=analyze` instead of the tab it left. Since 2026-11-11 no URL write on a
benchmark page is a router navigation, because Next reloads the whole page when a navigation's
server answer comes from another build or fails. Analyze's report picks, its Recommendations
handoff to Prompts and the issue list's Task QA handoff use `replaceUrl` too, and the page follows
`view`, `group` and `issue` from the URL (`useUrlView`, `useUrlParam`). The large-metrics
publication regression checks the saved manifest entry, byte count and stored bytes,
so omitting `metrics.json` from the published report fails the test.

Public round summaries remain shared, while the metrics file's execution costs,
usage and rubric details require launcher/admin access. File listings, direct reads
and comparison source access enforce the same rule. Existing private group access
is unchanged. API comparison admission now applies the 32 MiB source budget and
two validation slots before decoding; authorized queued duplicates skip rereads.

Metrics decoding runs off the API event loop within the admission bounds. Numeric
artifact fields beyond the finite float range are unavailable measurements, so one
corrupt value cannot abort report generation. Shared judge metric fixtures assert
12 decimal places in the browser. Previous recommendations remain untrusted input;
the credential exposure risk is covered by the existing TM-30 acceptance, not by
text filtering or report ownership.

Indexed configurations retain provider and resolved-model identity alongside the
requested model, matching saved reports. RewardKit recall component arrays combine
criteria before the existing identity and binary-score checks; malformed components
remain unavailable. Saved comparison CSVs render their source, configuration, task,
score and delta columns with matched-pair counts.

Dashboard cancellation propagates through active trajectory detail, artifact,
projection and download requests; cancelled reads do not trigger fallback downloads.
Staging concurrency tests wait for materialization events rather than fixed sleeps.
Prior recommendation JSON decoding also runs off the API event loop.

Execution counts now share the extractor's no-trial policy: recorded trials and
failed launch slots count; other jobs without trials, including never-started
cancellations, do not. The outcome-chart calculation tooltip names this denominator;
generic run history still shows those jobs. Comparisons based on selected jobs link
back to Tasks when neither benchmark identifier exists.

Comparison launch refuses failed or cancelled source reports immediately. Queued
sources still wait in the existing workflow. The API's two comparison request slots
are acquired before authentication and request-session SQL and held through cleanup,
so waiting comparisons do not occupy database connections or advisory locks. Ordinary
analysis launches do not take a comparison slot. Authentication itself can open SQL,
so it remains inside the bound; a 401 releases its slot without entering launch.

Criterion charts group recorded dimension/criterion IDs and keep display names
separate. Since Harbor 0.24, `ra_metrics.criterion_scores` walks RewardKit 0.2's
`kind: group` components and keeps each criterion under its dimension. Both indexed and saved projections carry those identities; old scores
without them remain readable but are excluded from aggregation with an availability
count. SE Analyze chooses hosted run-analysis reports before newest/ready selection,
so uploaded reports cannot replace its master or enable unsupported comparisons.
Public rounds and private run groups now share the dashboard and automatic compact
trace enrichment. A staging
regression materializes the published skill and verifies predecessor recommendations
and the authoritative source report ID; removing that bundle entry fails the test.

## Generic metrics, tool programs and execution resources

The shared public/private Metrics dashboard uses recorded task names and configuration
labels. Missing task names appear as unavailable rather than UUID chart labels.

Review accuracy, its comparison trends, Known bugs found and Failure patterns are
removed from Metrics. Reward names such as `recall` and `findings` do not establish
that an evaluation measures code review. Saved extraction fields remain compatible,
and raw grading evidence remains accessible from each trial. SE Analyze owns
qualitative failure interpretation.

Criterion performance includes every recorded criterion under its task, dimension
and criterion ID, including signed scores. Task-local criterion IDs are never pooled
across tasks. Missing criterion identities have an explicit unavailable count; a run
without any criterion evidence has no empty criterion panel. The redundant Task
performance panel is removed. Observability remains collapsed at the bottom and
reports telemetry completeness with explicit counts and percentages; it does not
measure agent performance.

Tool counts follow `web/src/data/tool-activity.ts` and
`packages/plugins/run-analysis/src/scripts/ra_tool_usage.py`, checked by the shared
`tests/fixtures/tool_usage.json`. Codex code-mode `exec` calls count as the tools they
invoke (`tools.exec_command(...)`) in `inner_tools`, which Tool activity reads. Shell
tools (`Bash`, `bash`, `bash_command`, `shell`, `exec_command`, `run_shell_command`)
also count the program each call runs, skipping `cd`, environment assignments, shell
control words and launch wrappers. The `WRAPPERS` table lists each wrapper (`sudo`,
`timeout`, `env`, `nice`, …) with the options that take a value and its positional
words, so `sudo -u postgres psql` counts `psql`. A new harness's shell tool, or a new
wrapper, is one table row in each file. `tool_calls` and `tools` keep the version-1
unit, recorded call objects, so reports saved before run-analysis 0.4.1 stay
comparable without an extractor version bump.

This paragraph describes the per-run Metrics view, removed on 2026-10-27 when the stored
board replaced it on both kinds. Summary cards and the new tabbed panels follow Artificial Analysis's coding-agent
layout: Cost (cost to run, distribution, total), Time (execution time, turns) and
Tokens (usage split into not-cached input, cached input and output; distribution;
cache hit rate; input vs output). Overview groups them per task, Compare per run and
configuration. Headline and summary resource means are labeled per execution, and
means use complete measurements with n/N coverage. Recorded cost totals may include
partial step subtotals, which do not count as complete executions. Agent time is Harbor's `agent_execution` phase, summed over
the `step_results` that started an agent for multi-step tasks in both projections; it excludes setup and
grading. Turns count model steps in readable primary traces. Durations read as milliseconds
under a second, seconds under a minute, then `m:ss`, then `h:mm:ss` past an hour (`formatDuration` in
`web/src/lib/utils.ts`); a bar's tooltip keeps the exact seconds beside the clock value.

## Deleting an analysis

An analysis's launcher or an admin deletes a finished one (ready, failed or
cancelled; a queued one must be cancelled first) from the ⋯ menu on its page header or
on a Saved comparisons row (`AnalysisDeleteMenu`). `POST /analyses/{id}/delete/preview`
lists what goes and returns a token that digests that exact set. Deleting a saved
comparison clears the selected `comparison` URL parameter when the API reports
that ID removed, including dependent comparisons; unrelated selections remain.
Deleting from the detail page returns without that comparison parameter; its normal
breadcrumb still selects the report while it exists. After a failed confirmation,
the menu re-previews: a 404 reconciles the full confirmed deletion set and refreshes
analysis lists; other errors preserve the failure without removing rows. `POST
/analyses/{id}/delete` re-reads the set under row locks and refuses (409 `stale`) when
it changed. Confirmation admits at most two requests per API process before
authentication or database access, reserving at least one configured pool slot
for other traffic; excess requests receive 429 and may retry. Preview is unchanged.
Deletion planning caps analyses plus follow-ups at 1,000 rows and dependency links at
1,000, limiting database result expansion before materialization. Larger graphs refuse
with 409; delete smaller groups first. Cycles refuse without deleting a partial graph.
Topological depth calculation visits each edge once, then sorts by depth and UUID.
Observed result roots are read in batches of at most eight downloads before deletion;
a failed or cancelled batch drains its reads before propagating the error.
Deletion rules:

- Every comparison built on it, as a source or baseline, directly or through another
  comparison, goes with it.
- The delete is refused (403) when one of those comparisons is another user's,
  unless the viewer is an admin. Preview and confirmation use a generic refusal
  message so private comparison ownership and dependency metadata are not disclosed.
- A follow-up that named it as `previous_analysis_id` keeps its report; only that
  link is cleared, including across authors. Confirmation states that link loss;
  follow-up ownership and report content remain unchanged. A queued follow-up refuses the delete (409 `running`) until it
  finishes, since it reads its predecessor's recommendations when it starts
  (`plugin_inputs`). Benchmark and task deletion still refuse a surviving follow-up
  instead (see "Follow-up references survive source deletion" below).
- Deletion retains `deleted_analysis_runs`: the deleting actor, launcher, credential
  UUID, agent, status and known token counts at deletion, plus deployment and
  execution for shutdown recovery. The agent also identifies the sign-in format
  when finish publishes a credential rotation before removing the run secret. These fields contain no credential values or report
  content; unknown usage remains null, not a claim of zero spend. Audit fields are
  immutable; a late launch may fill a previously absent execution handle once.
  `analysis_usage_finalizations` separately retains the first nonempty observed final
  input, cached-input and output token counts before result files are removed. Missing
  counts stay null; retries cannot overwrite the snapshot. This adds no cost estimate
  or historical backfill.
- Files go too: each run's `plugin-runs/<id>/` result and analyst traces are deleted
  immediately. Shared CAS report files remain until an operator runs
  `ge-ingest content-store-sweep --delete --writers-stopped` after stopping all CAS
  writers across deployments, as described in run-submission. Deleting an analysis
  does not start a sweep. Each recorded root is expanded even when another tree
  already names its digest as a leaf. A
  cancelled run whose container is still stopping may upload traces after the delete; the
  worker's `plugin_run_finish` verifies the execution has ended before removing
  `plugin-runs/<id>/` when no row names it. A cancellation acknowledgment alone is
  insufficient: the activity retries while the execution is running or its state
  cannot be read. Retryable finish failures retain the secret until rotation hand-back
  and filing/cleanup succeed. The benchmark run's
  trajectories and trials are never part of an analysis (`ra_publish` leaves out `raw/`).

## Indexed and saved measurement parity

Both projections classify explicit attempt failures and errored rewards as failed,
then accept valid grades (including graded timeouts), then classify remaining
exceptions or failed jobs as failed. A trial without a grade or failure is ungraded
and is counted separately in saved reports. A shared fixture checks these cases.
The trial API exposes only the public-safe retained reasoning effort, allowing
multi-target jobs to preserve separate low/high configurations without extra queries.
Reward histograms retain values below zero and above one. Missing capability metadata
is unavailable and omitted from capability aggregates until a report supplies it.

Comparison numerical integrity is checked against the original staged bytes: the
trusted runner captures their SHA-256 before the analyst starts, keeps it in host
memory, and supplies it only to the fresh final check. Writable snapshot/checksum
files and matching summary markers cannot authorize different numbers. Serialized
snapshots are capped at 32 MiB, including JSON escaping. This does not remove the
separately accepted TM-30 credentialed-agent prompt-injection risk.

Main integration retains deployment-scoped plugin launch reuse alongside comparison
source, baseline and predecessor identity. A no-op merge migration joins the
comparison and deployment migrations without rewriting either migration history.
The migration-history check records the new join; the control-plane path audit
records main’s benchmark deletion delegate alongside the existing owner-bound
local-run deletion paths. Neither check permits a general control-plane writer.


Recommendation follow-ups are supported between distinct run groups only, at both
launch and staging. Round, jobs and comparison source/target aliases are refused;
they cannot evaluate recommendations against their own original executions. Ordinary
analyses and comparisons remain available without prior-recommendation context.

Public round reports retain SUMMARY.md, recommendations.json, sections/*.md and the
existing results.csv/ledger.tsv views. Enriched execution artifacts, including run.json
and metrics.json, require
the launcher or an admin through both listings and direct downloads. Private-target
permissions are unchanged. Comparison admission and staging use the same off-thread
bounded encoder for the complete UTF-8 JSON snapshot, including escaping and metadata;
ready oversize sources are refused before queueing.

Run-analysis also rebuilds ordinary round, group and jobs evidence during trusted
final validation. A separate temporary HOME receives bounded regular report copies,
original CAS inputs, trusted target IDs and fresh scripts. The preparation command
recreates run.json, raw inputs and planner facts/outline citations; final validation recomputes metrics there before
publication. Analyst edits to the working index, artifacts or staged responses cannot
change deterministic observations. The optional preparation hook leaves other plugins
unchanged, and its temporary workspace is removed on exit.

Saved configurations retain the API-projected reasoning effort even when original
trial artifacts are unavailable. Reward scatter plots, trends and reward bars include
negative values; other metric bars keep their nonnegative scales.
Custom benchmark deletion refuses while its groups have saved analyses, in preview,
confirmation and the final cascade; analyses must go through explicit cleanup first.
Comparison synthesis refuses more than 1,024 configuration pairs or 10,000 matched
task rows before constructing the matrix, and bounds metrics/CSV output at the existing
16 MiB/2 MiB publication limits. These are explicit failures, not truncated comparisons.

The plugin manifest declares the comparison input integrity handoff: target, relative
input path, byte limit and SHA-256 environment variable. The executor applies that
declaration without run-analysis-specific names. Browser grouping uses ordinary Map
operations, so the dashboard does not require Map.groupBy support. Trusted-finalization
and comparison-launch tests live in focused modules with shared setup reused.

Indexed configurations preserve the available trial identity fields, including verifier
environment mode, with trial values taking precedence over job and target metadata.
The group runner setting is not substituted for an unavailable Harbor environment type.
Paired dashboard changes require one explicit configuration from each mixed run.
Recommendation admission requires a suggestions list, matching the plugin reader.
Benchmark and task deletion refuse when their cascade would remove any analysis,
including internal follow-up chains, before purging runs and again before final deletion.
Task deletion preserves analyses on groups that survive removal of the task.
Generic analysis deletion refuses executions retained by Task QA refinements before
issuing a preview token or deleting files; analysis reads omit their delete control.

Saved and indexed configuration identity now also retains the job API's frozen
execution lane, agent/judge quantization and sampling, model load settings, and
parallel slots, including failed launches with no trial. `execution_lane` is
separate from the observed Harbor `environment`; nested object key order is ignored
while array order is retained. This projection is not the complete internal
run-group fingerprint: unexposed credential or infrastructure identity is not
inferred (since 2026-12-20 the fingerprint holds no context window or
compaction). The shared frozen-configuration fixture checks each exposed field on
both projections, plus order-only equivalence.

Execution status follows the projected trial exception, not raw Harbor exception
metadata. Ingestion clears that field for admitted graded timeouts, including
zero grades; an uncleared API exception means failed even if a reward is retained.
Both projections keep the reward visible without counting that failed execution
in scored aggregates. Shared cases cover admitted timeouts, legacy exceptions and
raw retained artifacts that do not override the projected outcome.

## CSV export and requested-target configuration

Every benchmark's Metrics workspace has an Export CSV action in the board's lineup bar
(public datasets since 2026-10-27). It exports the lineup's run groups as one store-only zip (`web/src/data/zip.ts`, no dependency) holding
`executions.csv`, `steps.csv`, `criteria.csv`, the four summary files below and
`manifest.json` (export time, run group ids, picker filter, `column_version`, the
`statistics` pass line and method text, and each file's columns and row count).
`column_version` is 2 since STA-1228 (2026-12-22), when `failure_class`, `agent_failures`
and `system_failures` moved from the billing class to the boards' failure rule, 3 since
STA-1284 (2026-12-22), when the summary files began to count a regrade by its own outcome, and 4
since STA-1299 (2026-12-22), when the means and differences began to cover every scored task and the
figures over rounds moved to `_round_` columns. The filter is empty, since the board applies
none. Each run group's rows are the trials the stored board lists for it (`trial_ids`), under the
run and job a custom board's `trial_runs` names. A public export names no run, since the community
pool has none.
A run an older Metrics picker saved (`row:<id>/run:<group>`) exports as its whole model
row, as the board's lineup shows it, and the next lineup change saves that row in its place.
A restored or shared selection of more than twenty rows exports its first twenty, the
same rows the board's lineup shows, and the Task QA handoff takes the same twenty.
A run group's trial read is keyed by its trial list and the board's `computed_at`, so a
regrade that recalculates the board makes the next export read the trials again.
It reads the live indexed data (`fetchTrialSetObservability` plus `loadRunTraces`), apart
from the stored Analyze board the page draws, never a saved `metrics.json` (blind to multi-step trials before run-analysis 0.10.0). A trace read that fails is asked once more except after a 401, and the
page says how many traces could not be read ([UI lab consoles](../architectures/ui-lab-consoles.md)). Columns are data rows in
`web/src/data/analysis-export.ts`; the requested-target columns come from
`REQUESTED_FIELDS` in `requested-target.ts`, the list the configuration key reads
(a module with no data reads, so the export does not depend on the live reader);
`verifier_environment_mode` is the trial's recorded value, since the task sets it.
`round` is one-based, as the run history shows it; a criterion's `step` is its
dimension's prefix only when that step was recorded.
A row with no requested target (a job spanning several targets) fills every
requested-target column from what its job and trial recorded instead: `harness` and
`model` from the trial, the frozen job settings under their own names, and
`harness_version`, `provider` and the judge columns from `agent_version`,
`model_provider` and `judge`. A target without a model leaves `model` empty. Another judge's
grading (`grading_purpose` `additional`) keeps its slot's requested target but takes its
`judge_*` columns from the judge it recorded. A run-group snapshot reports
`gradings_active`, and Analyze polls it every 10 s while one is queued or running.
`reward.<key>` columns are the sorted union of reward keys found; `executions.csv`
leaves out a `<step>/<key>` dimension only when that recorded step's own rewards hold
`<key>`, since it is on that step's `steps.csv` row; any other name with a slash
(`judge/quality`, or a root `security/quality` beside a step that recorded no `quality`)
is the trial's own, because Harbor keeps root dimensions verbatim. Rules that hide or relabel results (all lanes):

- An unknown measurement is an empty cell, never 0, `null` or `undefined`.
- `reward_dimension` beside `reward` names the dimension the trial read took the primary
  reward from (`pick_reward`): `reward` when the verifier wrote one, otherwise the dimension
  chosen in its place. It is empty only when the trial has no reward.
- A text cell starting with `=`, `+`, `-` or `@` (after any leading whitespace), or with a
  tab or carriage return, gets a leading single quote so spreadsheets do not run it as a
  formula; numbers are written as is.
- A failed job with no trial is one `executions.csv` row with status `failed` and its
  `failure_reason`, with no `steps.csv` rows; a queued, running or cancelled job with
  no trial has no row yet. Its `task_name` and `task_digest` come from the task read
  (`GET /tasks/{id}`), since the job read carries neither; its `started_at`,
  `finished_at` and `wall_seconds` come from the job read's own timestamps.
- `verifier_seconds` is Harbor's whole-run verifier interval when it recorded one;
  otherwise it is the sum of the step intervals, and empty unless every step recorded
  one. `turns` is empty unless every step trace was read; a sum over some steps is not
  the trial's. A multi-step trial with any step trace unread fills only
  the steps that read; its trace stays unavailable, so no dashboard total counts it.
- A job whose slots differ (several targets) leaves the slot fields its slots do not
  share empty, since no trial says which slot it ran; `failure_reason` is only on
  failed rows.
- `cost_usd` is only a recorded cost. A catalog-rate estimate is `estimated_cost_usd`
  with `estimate_coverage` and `pricing_basis`; the two are never merged.
- Criterion text (private answer-key descriptions) is omitted unless the
  "Include criterion text" box is ticked.
- A grading failure with no attempt failure takes the first errored reward's cause as
  `error_message` (`<dimension>: <error>`), and each criterion row carries its own `error`.
- A criterion's `step` is set only when that recorded step's rewards hold the criterion's
  key, the same proof a reward column uses; an errored criterion has no such key, so the
  recorded step its prefix names is used. The trial read carries no scope for rewards or
  errors, so a root dimension spelled `<step>/...` in a multi-step task cannot be told apart.
- A step's status is `errored` when Harbor recorded an exception for it or the trial read
  has an errored `<step>/<dimension>` reward for it (a step's `reward-errors.json`), else `scored`
  when its verifier recorded at least one reward, else `ungraded` (`rewards: {}` too).
- A trial with no recorded steps is one `steps.csv` row with an empty `step_name`, carrying
  its top-level reward dimensions; its `step_count` is 1. If the trial failed, that row is
  `errored` with the trial's recorded error as its `exception_type`.
- `import_commit` and `http_403/429/5xx` have no recorded source and no
  column; `gateway_requests` and `gateway_failed_requests` come from
  `harbor_payload._ge_gateway_usage`. Ingest writes a job's whole usage into each trial
  (`scope: "job"`), so the counts are empty on trials of a job that ran more than one.
- Additive ATIF v2.0 analytics columns are appended after `step_count` in `executions.csv`
  (`cache_write_tokens`, `reasoning_tokens`, `ttft_p50_ms`, `ttft_p90_ms`, `tool_errors`,
  `tool_error_rate`, `tool_duration_ms`, `compaction_count`, `action_types`, `action_counts`,
  `exit_codes`, `repo`, `branch`, `commit`, `sandbox_mode`) and after `tool_calls` in
  `steps.csv` (`cache_write_tokens`, `reasoning_tokens`) without bumping `column_version`
  (STA-2224). Each stays empty when unrecorded on ATIF v1 or older trials. `ttft_p50_ms` and
  `ttft_p90_ms` export whenever a non-null percentile has `covered > 0`; `tool_error_rate`
  reads a complete `tool_error_rate` metric or divides complete `tool_errors` by its positive
  `covered` count; `action_types`, `action_counts` and `exit_codes` export only when
  `trace_status` is `available` and non-empty (key-sorted JSON for maps, sorted comma-joined
  names for `action_types`). `repo`, `branch`, `commit` and `sandbox_mode` read from `detail`
  first, then `trace_metadata`.

### Evaluation statistics in the export

`web/src/data/analysis-stats.ts` computes the statistics from the exported executions,
grouped by `configurationKey`, with no dependency; it computes Student's t quantiles
itself. The export writes four summary files:

- `summary_tasks.csv`, one row per configuration and task: runs, passes, mean and SD
  reward, pass@k, pass^k, failures by class and per-key reward means.
- `summary_configurations.csv`, one row per configuration: `pass_rate_mean` and `reward_mean`
  over its `scored_tasks`; `pass_rate_round_*` and `reward_round_*`, the mean, SD, SE and 95% t
  interval over `rounds` on its `round_tasks`; pass@1 (always equal to `pass_rate_mean`), pass@k,
  pass^k, `retry_gain` and `consistency_gap`.
- `comparisons.csv`, one row per pair of configurations that share a scored task: `pass_rate_delta`
  and `reward_delta` over their `shared_tasks`; `pass_rate_round_*` and `reward_round_*`, Welch's
  delta, SE, degrees of freedom, 95% interval and whether it excludes 0, on the pair's `round_tasks`.
- `judge_consistency.csv`, one row per configuration: over agent outputs judged two or more
  times (a trial and its regrades, grouped by `graded_trial_of`), verdict flip rate, mean
  pairwise disagreement and mean pairwise delta for the reward, and flip rate and
  disagreement per answer-key criterion. Reruns judge a new output each time, so these stay
  empty until a trial is regraded or another judge grades it; the reliability panel then
  shows the flip rate.
- `judge_means.csv`, one row per configuration and judge: the mean reward of that judge's
  grades of the configuration's runs, the launch judge's and every judge added with Add a
  judge (`judgeMeans`).

### Other judges' gradings (2026-10-23)

A run group's snapshot (`GET /observability/run_group/{id}`) also carries every job that
grades one of its current slot trials with `grading_purpose = "additional"`
(`_with_additional_gradings` in `services/api/src/ge_api/services/observability.py`), each
job read naming its `graded_trial_of` and `grading_purpose`. The web's run-group reader
went with the per-run Metrics view on 2026-10-27. `snapshotReport`
(`web/src/data/run-observability.ts`) projects those jobs into `report.gradings`, each in the
slot of the trial it grades so it keys the same configuration, and never into
`report.executions`: no rate, count, comparison, pass@k, reward mean or the execution
denominator reads them. `summarize(executions, passLine, labels, gradings)` adds them only to
judge consistency, as repeat judgings of the same output. The export writes them as
`executions.csv` rows after the slot executions, with `grading_kind = regrade` and the new
`grading_purpose` column `additional` (`replace` on a regrade that took the counted grade),
and feeds them to `judge_consistency.csv` and `judge_means.csv` only.

Until 2026-10-27 the per-run Metrics view's Compare runs showed a "By judge" panel with the
`judgeMeans` table and a self-preference table (`selfPreference`). Both panels went with that
view; `judgeMeans` still feeds Export's `judge_means.csv`, and `selfPreference` was deleted.

No page draws these numbers since the per-run Metrics view and its Compare runs went on
2026-10-27. The export form takes a pass line, default 1 (full marks, matching Measurements). At the
default line a run passes on its task's pass verdict (`solved`, carried on each snapshot trial
from the reward map), as the leaderboard counts it; a moved line thresholds the mean `reward`.

`executions.csv` gains `failure_kind`, `failure_class`, `grading_kind` and
`graded_trial_of`. `failure_kind` (ge-core `retry_policy`) classifies the job's own
`failure_reason`, and `graded_trial_of` is a regrade's root trial (`regrade_root_trial`);
both come from the snapshot's job projection (`_project_jobs`). `failure_class` is the
trial's own: `_project_trial` calls `board_inputs.class_of_failure`, the function the boards
store a failed trial's class from, whose rules [Analyze board](../architectures/analyze-board.md)
lists (STA-1228). A failed job with no trial takes the job projection's class, which
reads the job's reason alone by the payer rule (`metering.payer`) and is `system` or `agent`.
The summary files count each row by the first of these rules it matches (`roleOf`), on every
lane. Only rules 5 and 6 enter a rate or a mean.

1. `retried`: an attempt a later retry replaced (the board names it in `replaced`, or its
   run-group lineage row is no longer current), so a retried slot counts once, by its current
   attempt; and a failed attempt launched again as a new run (`relaunched`, STA-1518).
2. `ungraded`: a row that reads `failed` in `status` with an empty `failure_class`, which is a
   trial with no recorded attempt failure that raised, has an errored reward (void), or is
   unscored in a failed job. The boards count it in no rate either.
3. `system_failures`: `failure_class=system`.
4. `grading_failures`: `failure_class=grader`, an attempt that failed while being graded or a
   failed regrade. Each such regrade the board lists adds one; since STA-1518 its Trial outcomes count none.
5. `runs` and `agent_failures`: `failure_class=agent`, as reward 0. The page leaves failed attempts
   out and the export counts an agent failure as 0, so the two mean rewards can differ;
   `agent_failures` gives the count. RandomBench's Fable 5.2 high read 0.688 on the page and 0.681 by the
   export's rule on 2026-12-22, with 12 agent failures.
6. `runs`: a scored row, by its reward.
7. `ungraded`: any other row, which has no grade.

A regrade (`grading_kind=regrade`) is counted by the same rules, by its own outcome, and
`regrades` counts it as well (STA-1284). The export adds no check for two scored grades of one
run. Rule 1 leaves out the attempts a retry replaced, which `trial_ids` also names since
STA-1226. The rest of the list is authoritative: `authoritative_trial` (`trial_policy.py`)
leaves out each grade a complete regrade replaced when the board picks its trials. A grading
replacement that rewrote its original trial row in place is the slot's only record, so
`graded_trial_of` stays empty for it and `regrades` does not count it.

Other rules that hide or relabel results in these statistics (all lanes):

- A round is one run group's repeat ordinal, so exported run groups of one configuration
  are separate rounds; an attempt with no recorded ordinal, as in every board's Export, takes
  its order among the task's attempts, where a replaced attempt takes no place, a run and its
  regrades take one place together, and a left-out system failure, grading failure or ungraded
  attempt keeps its place. That order is the board's: `sample_order` in the trial-set read lists
  the ids by the key stored in `trial_outcomes` (`stored_sample_order`), so a regrade and a retry
  keep the place of the run they stand for, and a trial with no stored key goes by its own
  finish. A custom benchmark's board numbers rounds inside each run group, while the export keeps
  one sequence per task across a board row's run groups. Two rows of an untouched benchmark's
  "Group 1", which gives every settings digest a row, share a configuration when they differ only
  in a setting it leaves out, such as an agent option: the rounds of one row then follow the
  other's, in the order of the rows' ids. With no `sample_order` (an older API) a row's attempts go
  by their own start. Each round is one observation, so an interval needs two rounds
  and is empty below that (the dashboard says "needs 2+ rounds"). Intervals are not clamped to
  [0, 1].
- `pass_rate_mean` and `reward_mean` cover every task with a counted run (`scored_tasks`): each
  task's own mean, then the mean over tasks, as the board averages (STA-1299). Until then they covered
  only the tasks counted in every round: on 2026-12-22 RandomBench's Fable 5.2 high had 1 such task of
  364, so the file gave it a mean reward of 0.111.
- The `_round_` columns use only the tasks counted in every round (`round_tasks`); a task missing from
  one round (a system or grading failure or an ungraded attempt) is left out of them, and stays in the
  means, the task rows and pass@k. They carry their own mean or delta, the one their interval sits
  around, so no interval stands beside a mean of other tasks. A single repeated task adds a round that
  every other task lacks: on 2026-12-22 RandomBench's Fable had 1 of 364 tasks in every round and its
  Argon 0 of 362, so neither has an interval.
- The `_round_` columns follow the half rule of [Analyze board](../architectures/analyze-board.md): they
  are empty when `round_tasks` is under half of `scored_tasks`, or of `shared_tasks` for a pair. `rounds`
  and `round_tasks` are still written; both are 0 when no task was counted in every round.
- When every task ran once in every round, as in a run group with several complete rounds and no failed
  attempt on a custom or a dataset board, the round mean equals the mean over tasks.
- pass@k and pass^k use one k per configuration: its fewest counted runs on any task, so one task run
  once makes k 1, which makes both equal pass@1 and leaves `retry_gain` and `consistency_gap` at 0.
- A comparison's `pass_rate_delta` and `reward_delta` average the difference on each task both sides
  have a counted run on. They have no half rule, as the board's pairwise figures have none, and
  `shared_tasks` beside them tells how many tasks they rest on. The round figures use only the tasks
  counted in every round on both sides, the same set for each. Neither can set one side's easy task
  against the other's hard one.

`configurationKey` keys an indexed execution on its requested target
(`requestedTarget`, `run-observability.ts`): the launch target's harness, version,
model, provider, reasoning effort and judge, plus the job's frozen settings (lane,
quantization, sampling, load settings). Verifier mode is not keyed: the task sets it, and
it is read from the trial. What the agent reports back
(`agent_name`, `reported_agent_version`, `resolved_model_name`) stays in
`configuration` and in the export, but never splits a configuration, so a failed
launch slot groups with the scored trials of the same target and the paired picker
preselects the only configuration. A job whose slots span several targets cannot say
which trial ran which, so it keeps the trial's own fields and no requested target.
Saved `metrics.json` rows have no requested target and keep keying on recorded fields.

A trial of a task that declares steps, even one, keeps its trajectories at
`steps/<step>/agent/trajectory.json` and has no root one (Harbor runs any such task as
`MultiStepTrial`). The compact metrics reader reads each recorded step in order, so turns and
tool calls fill for them in the dashboard and `steps.csv`. The indexed snapshot supplies
step records; a saved metrics fallback retains only the step records it contains.
A failed slot's `auth_route` is
its launch target's credential route when one target is unambiguous. A harness that folds a
whole run into one agent step (goose) is re-folded from its raw transcript only for a root
trajectory through the shared native projector; a step trajectory is read as recorded.


## Batched comparison reads

The Metrics workspace is a stored board on both kinds (`okf/architectures/analyze-board.md`).
A custom benchmark has drawn its group's board since 2026-10-23, read once per group,
partition and score source. A public dataset has drawn its community pool's board since
2026-10-27, read once per dataset.
Its lineup holds up to 20 run groups picked from the board, with no per-run metrics reads
and no row checkboxes. The public per-run Metrics view and its eight-run cap were removed
on 2026-10-27; a public dataset's runs and rounds are picked on SE Analyze, which has no
cap, and on a custom benchmark SE Analyze rows have no selection at all.
The public round picker and the custom SE Analyze rows show four rows and scroll the rest under a pinned header.
`/observability/{kind}/{id}`, with kind `run_group` or `round`, returns authorized indexed trials, task names, job settings,
lineage and compatible compact trace projections together. Public round readers receive
the same public-safe quantization, sampling and parallelism as the run surface;
private load arguments become fingerprints for nonowners. Both observability routes use
private, no-store responses with principal variation headers. Metrics no longer reads it.
A custom benchmark's model rows (2026-10-17) use `POST /observability/trials` with the
row's leaderboard evidence trial ids for Task QA, and Export sends the trial ids the stored board lists for each lineup run group (2026-10-27), read through the round path: any invisible id
refuses the whole set with 404, and a list over the snapshot's entry limit (repeated
ids counted) is refused with 413 before any query. Only this read answers with `sample_order`: the asked
ids in the boards' order of a task's repeats, without other judges' gradings. Executions carry the row's `comparison` identity, which keys
their configuration ahead of `requested`, so pooled harness versions stay one series.
A row's snapshot is cached in the browser until its trial list changes (an Export snapshot also until the board's `computed_at` changes).
Standard follows Zero's stored row. Analyze reads the active Model rows over REST on a matching definition notice
or the owner's leaderboard completion event. Model groups Metrics draws from Zero's stored page until those rows arrive (2026-12-23).
On the SE Analyze tab (2026-10-18) each model row launches and shows its own analyses with no
selection: a row that is a whole run targets that `run_group`, any other row the `jobs` its evidence names narrowed to its evidence `trial_ids`.
The narrowed set is stored in `analysis_trials`, staged with only those trials (job bodies unredacted), and matched exactly.
Snapshots and the direct trace endpoint can return a
[compatible saved reading](../adrs/adr-0035-gateway-ttft-read-time-attribution.md#extractor-upgrades)
while the worker rereads the trace (STA-1538). Both still check trace visibility and exclude purged jobs.
Cold traces use `/observability/trials/{id}/trace-metrics`; charts and CSV no longer
fetch full trajectory bodies. Both responses share a typed compact projection contract,
preserve null measurements, and reject malformed cached rows before serialization. Cold reads cache finished complete traces after rechecking source revision and access.
Cold reads of the same trial serialize through a fixed-size lock pool per API process
and recheck the cache; successful cache writes commit before waiters proceed. No
process-wide limit on concurrent cold extractions remains (the 2-slot `METRIC_SLOTS`
had no recorded reason). The worker saves each finished harbor-run trial's projection
at the end of `finish`, the job workflow's last step, reading the shipped output through the same `save_trial_metrics` core
with no viewer; a failure is logged and leaves the first view to extract it.
`ge-ingest trace-metrics-backfill` saves finished trials whose projection is absent, from an
older extractor, or bound to a source revision the trial no longer has
(measured 2026-10-17: a cold extraction took 2.5 to 2.8 s, a saved read 0.21 s).
Completed traces with deterministic reader or projection refusals cache a small refusal
tied to source revision and extractor version; changed evidence can be retried.
When readable siblings survive permanent parse refusals, their partial projection is
cached with coverage unchanged. Missing or transient siblings prevent that admission.
For a finished trial whose stored tree establishes
[an empty result](../architectures/run-submission.md#where-run-files-live-2026-10-05-710),
the next authorized CSV read can return `unavailable` without reopening that tree.
Running traces remain uncached. Retained coverage counters are normalized to bounded
nonnegative integers before projection.
A stale projection marked `files_not_on_host` after a confirmed local absence is
skipped by worker startup and backfill until its revision or extractor version changes
or a shipped phase tree is recorded. Direct reads can still recover it when the files
become readable. Temporarily unreadable sources remain eligible for background refresh.
Public-round trials without jobs retain indexed measurements and unavailable trace
coverage; the client skips their cold trace requests instead of showing retry errors.
The browser coalesces trace progress over 100 ms before rebuilding chart reports;
completion publishes the full result immediately, and cancellation clears queued updates.
Public rounds and private run groups omit copied job-wide gateway counters unless the
full job has one trial; per-trial counters remain, and sibling trial IDs are not exposed.

SE Analyze status reads report metadata without live snapshots or metric-file downloads;
the Metrics fallback alone reads saved metric files after ordinary live-read failures.
Charts derive differing configuration fields across the whole selected run set.
Charts show model, harness/version, effort and submission time. Configuration rows
name the recorded fields that differ rather than assigning config ordinals. Task
names come from the batched task map when the trial has none. Full labels are
available on hover or keyboard focus; raw identifiers remain in evidence controls.

Owner deletion and admin run purge also remove `trial_metric_projections` rows;
keeping a trial audit row does not retain its derived metrics.

Compact chart projections are limited to 1 MiB of encoded JSON, 256 UTF-8 bytes per
map key, and 1,024 entries per tool, command, metric, or step map. Both public and
private reads reject oversized projections without caching their oversized payload or
publishing partial counts; the UI explains the limit and raw evidence remains available.

A typed metrics-source result carries the trajectory and original per-source final
metrics; the general artifact reader still returns only the trajectory document.
The metrics layer extracts `final_metrics.total_cost_usd` from those source records,
never from artifact-supplied extras or synthesized playback totals.
Readable source names retain measured zero turns and tool calls for empty or copied-only
steps; missing sources stay uncovered. Aggregate cost or call-count overflow is missing,
not an infinite measurement. An indexed trial's token count past `Number.MAX_SAFE_INTEGER`
is missing too: `trialWireSchema` (`client.ts`) and `trialSchema` (`run-observability.ts`)
pass integer token counts (`n_input_tokens`, `n_cache_tokens`, `n_output_tokens`,
`n_cache_write_tokens`, `n_reasoning_tokens`) through `tokenCount`, and `trialSchema` maps
negative or non-finite `ttft_p50_ms`/`ttft_p90_ms` to null, so `run-observability.ts` leaves
them uncovered rather than rounded. During trace enrichment (`enrichTrace`), covered indexed
measurements (`value != null` and `covered === eligible`) are never overwritten by
`trace-metrics`, while uncovered indexed fields are filled from the projection and missing
`detail` environment fields (`repo`, `branch`, `commit`, `sandbox_mode`) backfill from
`projection.detail` or `projection.trace_metadata`. Extractor version 4 invalidates older
projections.

## Analysis model labels (T66)

The analysis report page, in-place report header and Analyze history picker display the
API's analysis model through `displayModelName`. If that field contains
`openai/byok/<provider>/<model>`, the label omits only the BYOK routing prefix.
The API value and stored analysis metadata retain the full route.

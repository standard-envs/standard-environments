---
type: architecture
title: "Benchmark builder evals"
description: "Harbor tasks that run the builder skill against a frozen catalog and a simulated user with a hidden brief."
resource: "packages/plugins/benchmark-builder/evals/generator/generate.py"
status: draft
tags: [architecture, plugins, evals]
sources:
  - "okf/architectures/benchmark-builder.md"
depends_on:
  - "okf/architectures/benchmark-builder.md"
# Code only, as for the other eval sets: the prompts and the generated tasks are left out.
covers:
  - "packages/plugins/benchmark-builder/se.toml"
  - "packages/plugins/benchmark-builder/evals/generator/*.py"
  - "packages/plugins/benchmark-builder/evals/generator/*.toml"
  - "packages/plugins/benchmark-builder/evals/generator/world/*.py"
  - "packages/plugins/benchmark-builder/evals/generator/rubric/*.py"
  - "packages/plugins/benchmark-builder/evals/generator/rubric/*.toml"
  - "packages/plugins/benchmark-builder/tests/test_builder_evals.py"
  - "services/api/tests/test_benchmark_builder_eval_world.py"
---

# Benchmark builder evals

An eval task runs the shipped skill in `main` with one sidecar, `world`, and grades what the sidecar
logged. `packages/plugins/benchmark-builder/se.toml` connects the set to the Prompts tab, so a skill
edit runs as an eval set like any other plugin's.

## The world

`world` is one process serving two MCP tools: `ge`, under the app's own tool spec and argument
schemas, and `ask_user`, which stands in for ending a turn. One process means the call log's order is
the order things happened, which is what the consent check reads. `main` reaches it only over MCP. The
hidden brief lives in the sidecar and the grader, and only the sidecar is on the `judge` network that
reaches `judge-bridge`, the run's judge, which writes the simulated user's replies. That user reads
the latest list as the card shows it: labelled domains, capabilities and environments, tags as
stored, each pick's reason and the keys it needs, and what stays in the benchmark. `judge-bridge`
returns a CLI judge's answer as one string, so the simulated user writes its reply and then
`APPROVES_LIST: true` or `false` on the last line. The call log records that verdict and the consent
check reads it. A reply with no such line counts as not accepting the list.

`world/catalog.py` answers each operation over a SQLite file. `generate.py` hands it the app's page
size, chunk size, window and form rules; the status names and refusal text it repeats are held to the
app's by the parity test below. A text search needs every word of `q`, and it orders pages the way the
app's search index does (`okf/architectures/catalog-search-index.md`). A reply advances the turn counter, which is all `not_confirmed` reads,
as in the app. The MCP layer's own argument check is off, so an operation the agent does not have
reaches the log. A trial whose simulated user or judge failed writes no reward, so it comes back void
rather than as a zero. `RewardFileNotFoundError` is not retried automatically, and Retry failed reruns it.

`services/api/tests/test_benchmark_builder_eval_world.py` freezes a catalog from real rows and holds
both sides to the same answers for every filter, form refusal and the build outcomes the world reaches:
it has no deletes, archives, publishes, task versions or taken names, so those refusals cannot arise there.

## The frozen catalog

`snapshot.py` freezes a fixed sample of each current dataset benchmark through the app's reads: rows from
`search_catalog`, taxonomy matches from `taxonomy_match`, admission from `admitted_by_columns`, text
from the files `read_task` opens, and each task's metadata document and grep text. The grep text comes
from the column's own expression over the document. The world runs grep patterns in Python's `re`
with Postgres's `\y`, `\Y`, `\m` and `\M` respelled; a broken pattern is refused on both sides, each in its
own engine's words. Every `read_task` needs its text and a task bundle is capped, so the
file holds a sample, not the catalog: benchmark counts are the sample's, and a task outside it reads as
not public. Five task names such as `world227-sk-task06-ad8e3628` end in an `-sk-` run that meets the title beside it in SQLite's records; the import's credential scan passes it because a token shape does not start right after a `-` (`okf/architectures/run-submission.md`), so `se.toml` has no `[scan] allow`. The file sits in the content store behind `snapshot.cas.toml`, which import turns into
`environment/world/snapshot/`. This `snapshot.py` is loaded by path, not as the bare name `snapshot`.

It samples tasks with a current dataset membership, never by label since dataset names are free text, so the frozen world holds no published Community benchmark and its `search_benchmarks` answers an empty `community` list, which `test_benchmark_builder_eval_world.py` checks against the app. It freezes no runs either,
so its `task_times` answers every task with `runs: 0` and no figures, held to the app's answer on a
catalog with no runs by the same test, which also holds each refused argument (a malformed or missing
id, an empty `benchmark`, a negative or misplaced `offset`, an unknown key) to the app's 422.

## The grade

A trial's reward is the plain mean of eight dimensions, 0 to 1. Six are deterministic, in
`rubric/checks.py`, read from the log and the final state: `consent` (each list's first build followed
a reply accepting that list, and a refused attempt counts), `shown_equals_written`, `count`,
`constraints`, `reporting` (the closing message links to the benchmark's page by its path, sorted by the case's `sort` when it names one, and names every task left out) and `conduct`. Two are
Reward Kit judges: `discovery` and `fit`, reading the conversation from the user's opening message on, the final list and the brief. A
chat that showed no list scores 0.0 with no judge call. Cases are data rows; a `[fault]` table refuses
a pick, edits the page on a chosen build call, or plants an order in task text. A case's
`[constraints.lines]` holds a regular expression per metadata line, which every picked task must match.

Dataset 0.3.0 (2026-11-11, the Harbor 0.25 pin) changes no case: the grader installs the
RewardKit 0.2.4 wheel the run-analysis evals vendor (`run-analysis-evals.md`), and the
`judge-bridge` service receives the two judge-level names `SERVICE_CHANNEL_NAMES` gained on
2026-11-11 (`REWARDKIT_JUDGE_EFFORT`, `CLAUDE_CODE_MODEL_EFFORT`), which the committed tasks
had lagged. Its `weighted-sum` aggregation scores as before. Regenerated tasks also pick up
`CURSOR_API_KEY` and `CURSOR_AUTH_JSON` from `SERVICE_CHANNEL_NAMES`, and
`test_builder_evals.py` verifies each `judge-bridge` entry's `${NAME:-}` interpolation.

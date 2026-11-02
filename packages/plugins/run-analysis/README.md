# run-analysis

Explains a finished benchmark run from its files. Given one or more run groups of one
benchmark, one job, or one completed leaderboard round, it downloads each run's files (never a compressed archive), lines the
attempts of every task up as rounds across the run groups, and produces:

- one analysis per attempt: what the agent did, strengths, weaknesses, its error and failure
  mode;
- one summary per problem and configuration (harness, model and reasoning setting), comparing its
  attempts: what the task asks, what differed, common failure modes, how it could improve. A problem
  is one task, or the tasks that give the agent the same files and are graded differently (a task and
  its grader variant), so their graders' results are read side by side on one page. Two
  configurations are never joined;
- one analysis and one short summary per capability group;
- `SUMMARY.md` across everything;
- `results.csv`, one line per attempt that ran, with pass or fail and a typed failure cause.

It is separate from `harbor analyze`, which runs two fixed integrity checks on one trial.
Fetching only reads the platform (every request is a GET); `ra_publish.py` is the one write,
and it sends only the finished report of a round.

## Setup

| Variable | Meaning |
|---|---|
| `RUN_ANALYSIS_API_URL` | Base URL of the platform API, for example `http://127.0.0.1:8001` |
| `RUN_ANALYSIS_API_KEY_FILE` | Path of a file that holds the API key and nothing else |

The key is read from the file, so it never appears in a command line, a log or `run.json`.
It must belong to the user who submitted the runs, or to an admin: the platform answers 404
for run files of anyone else.

- **Hosted API:** an operator issues a key with `ge-ingest users api-key issue <user_id>`.
- **Local API with the dev identity:** the key is the platform's key prefix followed by a dev user id. Write that one line to a file outside any repository.

Python 3.12 or later, standard library only.

## Use

`/run-analysis:analyze-runs <run-group-id>... --benchmark <id> --out <folder> --model <model>`

`/run-analysis:analyze-runs --round <round-id> --out <folder> --model <model> [--yes]`

The skill runs the scripts below in order, shows how much was downloaded and how many agents
it would start, and waits for a yes before starting any.
The plan shares the pending tasks among helper agents, one per 3 tasks and at most 6, evenly by
attempt count and in capability-group order; each helper analyzes its tasks one at a time, the
helper holding a group's last task writes that group's reports, and, except for one job, one
more agent writes the master summary. One last agent, which wrote none of it, sets each suggestion
beside the grading criteria (`config/suggestion-rules.toml`) and stops at once when no suggestion or
criterion is staged. Only a suggestion it quotes under a rule is held back; any it did not reach
publishes. A helper that stops early is resumed on its remaining tasks, so the plan's
agent count is final.

| Script | What it does | Exit codes |
|---|---|---|
| `scripts/ra_fetch.py --group ID... [--benchmark ID] --out DIR`, `--job ID... --out DIR` (repeat `--job` for a set of tasks) or `--round ID --out DIR` | Writes `run.json` and `raw/`; a round's members whose files the key cannot read are marked `unreadable` | 0 done, 1 a download failed (run again), 2 usage or access |
| `scripts/ra_previous.py --analysis ID\|--file PATH --out DIR` | Reads an earlier analysis's `recommendations.json` into `previous/`, so the task briefs list each task's earlier suggestions to judge | 0 done, 2 not found or not readable |
| `scripts/ra_plan.py --out DIR` | Rounds, `facts/`, one task brief per helper (`briefs/helper-<n>.md`), the agent count | 0 |
| `scripts/ra_check.py --out DIR` | Validates task analyses, writes `ledger.tsv` | 0 all valid, 1 problems listed |
| `scripts/ra_report.py groups [--capability KEY]\|master\|check\|finish --out DIR` | Numbers, group, master and suggestion-check briefs, `results.csv`, final check | 0 done, 1 something missing |
| `scripts/ra_publish.py --out DIR [--model NAME]` | Packs the report (never `raw/`, `facts/` or `briefs/`) into `report.tar.gz` and posts it against what `run.json` read: a round (`POST /rounds/{id}/analyses`, with its revision), one run group (`POST /analyses?group_id=`) or the jobs (`POST /analyses?job_id=...`) | 0 published, 2 several run groups, nothing fetched, or refused |

Every script takes `--json`. `ra_fetch.py --pass-at R` sets the reward an attempt must reach
to pass; by default any reward above 0 passes. Every pass count names its rule: a "Passed means"
row in the results table and a `pass_rule` column in `results.csv`.

## What a run writes

```text
<out>/
  run.json        index: run groups, tasks (each with its `problem`, a digest of the files it gives
                  the agent), executions, outcome and pass per execution, the pass bar, omitted files
  raw/<run-group>/<task>/<execution>/   the trial's files, no archive files
  facts/<task>/<configuration>.json   facts digest per task and configuration; a transcript outline per
                  execution, with a section per step for a multi-step trial
  briefs/         generated agent briefs and plan.json
  ledger.tsv      one row per page (problem and configuration): pending, valid or invalid
  sections/<capability>/tasks/<task>/<configuration>/attempt-<n>.md
  sections/<capability>/tasks/<task>/<configuration>/summary.md
                  a page is named after its problem's first task by name; attempts number across it
  sections/<capability>/analysis.md
  sections/<capability>/summary.md
  SUMMARY.md
  results.csv
  recommendations.json   each task's suggestions, the master summary's run suggestions (`run:N`,
                         with the habits they merge and those habits' tasks), and verdicts on the previous analysis's;
                         `held_back` lists what a check refused, by id and reason, with no suggestion text
  findings.json   one row per miss of a valid page, with its task, configuration, cause and habit,
                  which the app keeps as rows, with the attempts in results.csv, after an
                  in-app run; an uploaded report stays a report
  metrics.json    each execution's measures; a multi-step trial's come from every step under
                  `steps/<name>/`, with one record per step in `steps`
  previous/       the earlier recommendations.json ra_previous.py fetched, when one was given; in
                  an app run it also holds the benchmark's `known_issues` (ids `issue:<uuid>`),
                  which the analyst may add to and owes no verdict, and a `do_not_raise` list of
                  those dismissed or raised from these same runs. An entry's `measured` list,
                  and a top-level one for a launch from the earlier report, hold the app's
                  paired verdicts on whole runs, which the analyst explains and never recomputes
  report.tar.gz   the packed report ra_publish.py sends
```

## Rules the scripts enforce

- **Outcome** is `scored` or `failed`. A trial with an exception, an errored reward or no scored reward is `failed`, and so is a failed job that never produced a trial. A cancelled job with no trial is ignored.
- **Rounds** order a task's attempts for one harness and model by run-group creation time, then attempt number. Task status is one of: passed in the first round, passed after a rerun, never passed, never ran.
- **Error types** come from `config/error-types.toml`. An attempt that did not pass must carry one of its keys; `unknown` needs a written reason. Adding a cause is one table in that file.
- **Misses** come from `config/miss-causes.toml`: every task analysis lists what its executions missed, each with a cause and, where the cause carries one, the habit that would have caught it. In a run of several tasks a task analysis suggests only `grader` and `environment` changes; `agent_setup` and `task_prompt` changes come from the master summary's json block, and each cites by id (H1, H2...) the recorded habits it merges, from two or more problems with a valid analysis. A problem is the set of tasks that give the agent the same files. The paths that grade, solve or describe a task do not count (`config/task-files.toml`), so a task and its grader variant are one problem. A master summary whose block fails that check is briefed again. If a suggestion is still refused after that, an app run publishes the rest and lists it under `held_back` in `recommendations.json`.
- **Left on the platform:** names ending in a suffix from `config/fetch-rules.toml`, the system folders of a container state record it names, and files the platform marks not downloadable. Each is listed in `run.json` with its path and size.
- **Reuse:** a task analysis is kept only while it names exactly the executions the index holds. A capability-group report or `SUMMARY.md` is kept only while its first line carries the fingerprint of its current inputs.
- Agents write judgment only. Every count, rate and fact column comes from a script.

## Worked example

On 2026-10-07 the plugin analyzed five pinchbench run groups (c4a3aea1, bca33fc1, d9157dab,
ab6a6cd8, f5bde196): 147 tasks and 173 executions, 10,270 files (380 MB) downloaded, one file
the platform would not serve. It ran in two rounds of agents, six and then five group agents
plus one for the master summary, 12 Sonnet agents in all. Every task analysis passed
`ra_check.py` and the final check passed with 173 CSV lines.

## Tests

```
uv run pytest -q packages/plugins/run-analysis/tests
```

The tests replay real platform responses recorded on 2026-10-07 (`tests/fixtures/world.json`)
from a local HTTP server. The file holds four pinchbench tasks across three run groups, trimmed:
listings keep a few small files and trial bodies drop `harbor_payload`. A key is the request
path plus its sorted query string; a value is a JSON body, `{"__text__": ...}` for a file,
`{"__status__": 404}` for an error, or `{"__drop__": true}` for a download whose connection
closes early.

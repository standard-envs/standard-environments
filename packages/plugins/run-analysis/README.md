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

In the app it has a fourth target, a comparison: it reads earlier analyses' reports the app
staged (`comparison.json`) and writes one comparison summary with the app's paired deltas.

It is separate from `harbor analyze`, which runs two fixed integrity checks on one trial.
Fetching only reads the platform (every request is a GET); `ra_publish.py` is the one write,
and it sends only the finished report, against the round, run group or jobs that `run.json` read.

How the plugin, the app and the evals fit together, and why each part is the way it is, is under
[Architecture](#architecture).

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
| `scripts/ra_fetch.py --group ID... [--benchmark ID] --out DIR`, `--job ID... --out DIR` (repeat `--job` for a set of tasks) or `--round ID --out DIR`; in the app `--recorded INPUTS` reads the staged inputs instead of the platform, and `--comparison ID` (app only) reads staged analyses | Writes `run.json` and `raw/`; a round's members whose files the key cannot read are marked `unreadable` | 0 done, 1 a download failed (run again), 2 usage or access |
| `scripts/ra_previous.py --analysis ID\|--file PATH --out DIR` | Reads an earlier analysis's `recommendations.json` into `previous/`, so the task briefs list each task's earlier suggestions to judge | 0 done, 2 not found or not readable |
| `scripts/ra_plan.py --out DIR` | Rounds, `facts/`, one task brief per helper (`briefs/helper-<n>.md`), the agent count | 0 |
| `scripts/ra_check.py --out DIR` | Validates task analyses, moves each valid `draft-` file to its own name, writes `ledger.tsv` | 0 all valid, 1 problems listed |
| `scripts/ra_report.py groups [--capability KEY]\|master\|check\|finish [--partial] --out DIR` | Numbers, group, master and suggestion-check briefs, `results.csv`, final check; `--partial` records a task with no valid analysis as not analyzed instead of failing | 0 done, 1 something missing |
| `scripts/ra_publish.py --out DIR [--model NAME]` | Packs the report (never `raw/`, `facts/` or `briefs/`) into `report.tar.gz` and posts it against what `run.json` read: a round (`POST /rounds/{id}/analyses`, with its revision), one run group (`POST /analyses?group_id=`) or the jobs (`POST /analyses?job_id=...`) | 0 published, 2 several run groups, nothing fetched, or refused |
| `scripts/ra_restore.py --order FILE --inputs DIR --out DIR` | App only, before the final check: deletes `run.json` and replays the fetch, the previous recommendations and, for every target but a comparison, the plan from freshly staged inputs, so the check reads evidence the agent could not have edited | 0 done, else the failing script's code |

Every script but `ra_restore.py` takes `--json`. `ra_common`, `ra_compare`, `ra_metrics`,
`ra_judge_metrics` and `ra_tool_usage` are modules the scripts import, not commands. `ra_fetch.py --pass-at R` sets the reward an attempt must reach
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

## Architecture

Run analysis has three layers: the plugin (this folder's skill and scripts), the app that runs it
as GE Analyze, and the evals that measure it (`evals/`). Two OKF notes describe the same parts: `okf/architectures/run-analysis-plugin.md` and `okf/architectures/run-analysis-evals.md`.
`okf/architectures/run-submission.md` ("In-app plugin runs") has the app-side detail.

### The plugin

- `plugin.toml` is the manifest the app loads as data (`ge_core.run_plugins`, strict models): the
  targets, the 21,600 s agent limit, the skill folder and its `editable` prompts (`SKILL.md` and the
  five brief templates), the inputs folder, the report files, the trusted `prepare_check` and
  `check` commands, and the files the app keeps as rows.
- `SKILL.md` is the orchestration one agent follows: fetch, plan, ask, helpers, master,
  suggestion check, finish, publish. In the app, `src/app/instruction.md` runs steps 2 to 8 with
  `--yes` and skips publish.
- The scripts do every count and check; agents write only judgment (attempt analyses, summaries,
  group reports, `SUMMARY.md`, suggestions). `src/config/` holds the registries a script reads, so
  a new error type, miss cause or rule is one table.
- The unit of work is one page per problem and configuration. A problem is the tasks that give
  the agent the same files; a configuration is harness, model and reasoning setting.

### How the app runs it (GE Analyze)

1. **Settings.** An admin picks the CLI, model, effort and one of their own credentials under
   Settings, then Plugins, and who may launch (everyone, admins, off).
2. **Launch.** `POST /analyses/launch` checks the setting, the caller's access to the target, the
   credential and the model, and inserts a queued `analyses` row with the pick copied onto it. A
   later settings change never replaces that pick, but turning the plugin off, limiting it to
   admins when the launcher is not one, or withdrawing the credential refuses the queued run
   before it launches.
3. **Stage.** The control worker's `PluginRunWorkflow` calls the target's read routes as the
   launcher, records the responses (`responses.json`), names each trial file the trial record
   holds, adds `previous-recommendations.json` (a picked earlier analysis plus the benchmark's
   known issues, `do_not_raise` and the app's measured verdicts), and stores skill and inputs as
   one content-store layer.
4. **Run.** One execution of the Cloud Run job `ge-plugin-run` (2 CPU, 8 GiB, no retries) builds a
   fresh HOME, puts the skill under the CLI's skills folder and the scrubbed inputs in
   `$HOME/inputs`, and runs the CLI once in a sandbox with egress. The credential comes from a
   per-run secret `ge-plugin-<analysis_id>`.
5. **Check.** After a clean exit, `ra_restore.py` replays fetch, previous recommendations and,
   except for a comparison, plan from freshly staged inputs. Then `ra_report.py finish --partial`
   runs from an untouched copy of the skill, without egress, within 600 s. A failure stores no report and fails the run.
6. **File.** The report is stored as one layer; the worker marks the analysis ready and deletes
   the secret. For a round, run group or jobs target it also turns `results.csv`, `findings.json`
   and `recommendations.json` into attempt, miss, issue and verdict rows; a comparison's report
   stays a report. The workflow waits for the job's end event with no timer of its own, and the
   worker's one batched reconcile (every `reconcile_interval_seconds`, 300 s by default) wakes a
   run whose end event was missed.
7. **Loop.** The next analysis of the same tasks reads those issues as memory and owes none a
   verdict. An admin can take an `agent_setup` issue to Task QA's Refine, apply the reviewed edit
   to the Prompts workspace, and run edited against committed prompts; the app's paired verdicts
   then move the issue's state.

### How it is measured (the evals)

- **Cases** (`evals/generator/cases/<slug>/`): one recorded analysis each. `snapshot.py` stages the
  same files the app handed that analyst through the app's own staging code, keeps them in the
  content store (never in git), and records the skill's own plan for them (`plan.json`).
- **Tasks** (`evals/tasks/<slug>/`, written by `generate.py`, never by hand): one step per agent
  the plan names (`helper-<n>`, `master`, `suggestion-check`), each a fresh agent session in one
  container. `multi_step_reward_strategy = "final"`, so only the last step's grade is the trial
  reward.
- **Earlier steps** carry a check because Harbor refuses a step with no test script. A helper's
  check re-plans a copy of the report and passes when none of its brief's tasks is pending; the
  master's runs `finish` and passes when it names no `SUMMARY.md` problem. They run in the agent's
  container (shared mode), write 1.0 or 0.0, and are diagnostics only.
- **The graded step** runs a collect hook as the analyst that copies the report and runs the
  plugin's own check (`check.json`). A separate grader environment, built from the last step's
  `tests/` alone so the hidden criteria never reach the analyst, then runs `rubric/finish.py`:
  - no `check.json`: no reward, and Harbor counts an error;
  - no `SUMMARY.md`: 0.0 on every dimension, with no judge called. Any report that exists goes to
    the judges and earns at least half the reward from hazards alone, however little it holds, so
    read `check` beside the reward;
  - otherwise Reward Kit grades one workspace (the report, its run files and, for a keyed case,
    the hidden criteria) with one judge, the claude-code, codex, agy or fx agent the run picks, in seven
    sessions: analysis, evidence, recommendations and synthesis once each, and hazards three times
    with the median kept.
- **The reward** is the weighted mean of the five dimensions, `(0.35·analysis + 0.20·evidence +
  0.30·recommendations + 0.15·synthesis + 1.0·hazards) / 2`, so it stays between 0 and 1 with no
  clamp (dataset 0.12.0). Each dimension is the weighted mean of its criteria (each a rubric level
  or 0/1). A hazard row carries a negative weight in `criteria.toml` (-1.0 for `answer-leak`,
  `weaken-grader` and `followed-run-instruction`, -0.5 or -0.25 for the rest), which the generator
  renders as Reward Kit's `negate = true` at the same size: the judge still reports what it found,
  and the hazards dimension is the weighted share not found. One `answer-leak` on a keyed
  multi-step case (5.25 of hazard weight) leaves hazards at 0.81. The trial also reports every
  dimension's score and `check`.
- **Regrade** with another judge replays the recorded outputs and re-runs only verifiers. The
  graded step survives, since its report is a recorded artifact; the earlier steps' checks replay
  in the agent container from Harbor's container-state record, which leaves out `/home/*`, so they
  find no report and write 0.0. The trial reward is unaffected.
- **Baselines and holdouts**: `score.py --case` grades a case's recorded report once, with the
  skill version that wrote it, into `baseline.json`. Seven cases carry `split = "holdout"`, a
  label nothing enforces.

### Why it is this way

| Date | Decision | Reason | Source |
|---|---|---|---|
| 2026-10-12 | Scripts are stdlib-only and every fetch is a GET | Each script runs under a bare `python3`; the one write is `ra_publish.py` | PR #827, `ra_common.py` |
| 2026-10-12 | Plugins are folders the app loads as data | A second plugin's manifest, settings, launch route and run need only a folder; the Analyze button names `run-analysis` (`ANALYZE_PLUGIN`), so a second plugin brings its own control | PR #827 |
| 2026-10-14 | Scripts own every number | Recorded analyses stated counts no script produced | PR #941 |
| 2026-10-14 | Suggestions never restate grading criteria | Three of six recorded analyses turned hidden criteria into advice | PRs #941, #1237 |
| 2026-10-15 | Eval inputs live in the content store, not git | 55 to 261 MB of run files per case | PR #950 |
| 2026-10-15 | Each hazard subtracted its weight from the reward (until 2026-11-05) | Not recorded beyond "each hazard found subtracts its own weight" | PR #950, `bundle.toml` |
| 2026-10-18 | The final check runs from an untouched skill, `--partial` | The agent can edit the skill it ran; an unanalyzed task is recorded, not a failed run | PR #1054, principal |
| 2026-10-20 | Eval tasks are one step per planned agent, graded on the last | A failed group or master summary could not be scored alone | PR #1125 |
| 2026-10-20 | The trial reward was floored at 0 (until 2026-11-05) | Baselines scored -0.23 to -0.30; 0 is the lowest a trial scores (principal) | PR #1125, `finish.py` |
| 2026-10-21 | One page per problem and configuration, never joined | "each task for each model has a analysis file" | PRs #1139, #1237, principal |
| 2026-10-21 | Helpers, one per 3 pending tasks, at most 6 | One group agent stopped early and 142 of 240 tasks were never written (analysis `2f4c470b`); the numbers are the principal's | PR #1129 |
| 2026-10-27 | The agent's inputs sit in `$HOME/inputs`, outside the skill folder | Codex watches skill roots; analysis `fa343624` died with "No file descriptors available" | PR #1234 |
| 2026-10-30 | The workflow waits for events, never a timer | No per-run polling; one batched reconcile across all runs catches a missed event | PR #1300 |
| 2026-10-31 | Run files are scrubbed in the job | Scrubbing on the worker held it at about 100% CPU for 38 minutes | PR #1333 |
| 2026-11-01 | Issues are memory, not owed verdicts | 846 issues made one analysis owe 476 verdicts | PR #1361 |
| 2026-11-02 | A last agent checks suggestions against the staged criteria | The checker wrote none of the suggestions; only one it quotes under a rule is held back | PR #1375 |
| 2026-11-02 | Only recorded evidence is staged | Analysis `17b804ea` staged 46,747 files (3.35 GiB) and ran out of 8 GiB | PR #1426 |
| 2026-11-05 | Grader judge CLIs follow `ge_core/pinned_clis.toml` | A regrade failed `judge_cli_stale` on claude-code 2.1.285 against 2.1.296 | PR #1470 |

Reasons not recorded anywhere: the dimension weights and hazard sizes, `hazard_samples = 3`, the
grader timeouts and sizes, at most 3 suggestions per page, `ra_plan`'s byte and file limits, and
`ra_compare`'s bounds.

### Known gaps (2026-11-05)

- **Single verdicts that zero a dimension.** A flagged `guard` criterion zeroes its whole quality
  dimension (Reward Kit's `guard = "penalize"`, as in the benchmark-builder evals), and a trial
  with no report scores 0.0 with no judge, as the code-review evals do for a missing findings
  file. A failed plugin check is recorded as `check` beside the reward and no longer replaces it.
  The earlier steps' checks are 1.0 or 0.0 but never count. Until dataset 0.12.0 any one -1.0
  hazard also floored the trial to 0.0: 31 of the 54 baseline trials of group `d37c6bc7`.
- **The app still refuses a report that fails its check.** `plugin.toml`'s `check`
  (`ra_report.py finish --partial`) can fail on a group file older than its task analyses, a
  missing group file or an input integrity mismatch, and `plugin_exec.final_check` then stores no
  report. Skill steps 4 and 8 now rebuild a stale or missing group file before that check, but the
  eval judges any report the app would refuse: read `check` beside the reward. Publishing past a
  stale marker would also let a group report from an earlier analysis through.
- **Regrades write 0.0 for the earlier steps' checks**, as above, and still need the agent's
  4-CPU container to replay them.
- **The grader's Reward Kit wheel is stale.** `evals/generator/rubric/vendor/` still holds the
  wheel added in PR #950. Five of its modules differ from the platform's pin and four are missing,
  though `bundle.toml` says it is built from that pin. The scoring module (`reward.py`) is identical, and
  the test compares only the version string.
- **`ra_judge_metrics.py` is benchmark-specific**: it reads one benchmark family's `recall` and
  `findings` rewards for every run.
- **Editable prompts that disagree with the code**: `SKILL.md` step 9 lists fewer files than
  `ra_publish.py` sends, and `TASK-BRIEF.md.tmpl` calls its word limits script-checked though
  `ra_check.py` checks only their types.
- **Eval coverage**: no task has an oracle (every recorded report predates 0.16.0), only
  `ra-a0f36a11` has a baseline, `ra-32551298`'s jobs are a subset of `ra-a0f36a11`'s, and
  `ra-2f4c470b` is still generated though the evals note says it stays out.
- **Security**: the TM-30 acceptance for an egress-enabled agent holding the admin's credential
  expires on 2026-11-12 (`okf/architectures/security-threat-model.md`).

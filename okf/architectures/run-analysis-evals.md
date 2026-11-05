---
type: architecture
title: "The run-analysis evals"
description: "Harbor tasks that grade GE Analyze's run reports on one quality rubric for any benchmark, built from cases whose staged run files stay in the content store."
status: draft
tags: [run-analysis, ge-analyze, evals, rewardkit]
sources:
  - resource: "packages/plugins/run-analysis/se.toml"
  - resource: "packages/plugins/run-analysis/evals/generator/bundle.toml"
stale_after: "2027-04-01"
related:
  - "okf/architectures/code-review-plugin.md"
  - "okf/architectures/repo-imports.md"
  - "okf/architectures/prompt-workspaces.md"
depends_on: []
# Code only, as for the code-review evals: the prompts and the generated tasks are left out, so a
# prompt edit from the Prompts tab needs no OKF update.
covers:
  - "packages/plugins/run-analysis/se.toml"
  - "packages/plugins/run-analysis/evals/generator/*.py"
  - "packages/plugins/run-analysis/evals/generator/*.toml"
  - "packages/plugins/run-analysis/evals/generator/rubric/*.py"
  - "packages/plugins/run-analysis/evals/generator/rubric/*.toml"
---

`packages/plugins/run-analysis/evals` measures GE Analyze, the run-analysis plugin's analyze-runs skill. Each task gives the analyst the files the app stages for one recorded run, and judges grade its report on one rubric that does not depend on the benchmark. The repository's `packages/plugins/run-analysis/se.toml` makes this an eval set of its own, imported beside the code-review evals (`repo-sources.md`). The Prompts tab edits the whole skill the image bakes (`SKILL.md`, scripts, config and the brief templates, laid out from `plugin.toml`; `prompt-workspaces.md`), a run of an edited overlay replaces `/opt/analysis-skills/analyze-runs` with exactly that, and `[prompts].mirrors` writes an edit into each task's baked copy.

## Cases and their inputs

A case is a folder under `evals/generator/cases/<slug>/` holding:

- `case.toml`: the target (run group, round, jobs or comparison), an earlier analysis whose recommendations are staged, and the recorded analysis with the skill version that wrote it (`report_producer`);
- `inputs.cas.toml`: a pointer to the files the app staged for that target, a layer manifest in the content store, by digest and prefix (since 2026-10-31 staging lists run files for the job, so `snapshot.py` runs the job's own `stage_run_files` and stores a manifest naming the scrubbed copies, because a pointer's import copies leaves and runs no job step);
- `scan.json`: what those files hold that the grader needs, namely the hidden judge criteria found in each `reward-details.json`, whether any trial is multi-step, and the integrity digest of a declared input;
- `plan.json`: the skill's own plan for those files (`ra_plan.py` after the app's fetch, and `ra_previous.py` when recommendations are staged): its capability groups, its `helpers` (each a brief and the groups whose reports it writes) and its agent counts, `helper_agents + master_agents + check_agents` with no master for one job. A comparison records one agent. It names the skill version that planned it (`plan_producer`) and the inputs manifest it was planned from (`plan_inputs`), and generation stops on a plan from another version or other inputs, since the steps follow this plan while a trial runs the live one;
- optionally `criteria.toml`: the owner's notes on what the recorded report got wrong, as rows in the shared rubric's schema plus a `source` (note, date, analysis). The owner writes or confirms every row; an agent never adds one;
- optionally `baseline.json`: the recorded report's score on the rubric and the case's rows, with the judge and date (`score.py --case`). It is graded once and not again automatically;
- optionally `split = "holdout"` in `case.toml`: a label meaning "do not tune the skill against this case", enforced by nothing.

`generator/snapshot.py` writes the first four, `--criteria` the case's rows (refused unless every row could be graded beside the shared rubric), and `--holdout` the label, which a later snapshot keeps. `--replan <case>` records `plan.json` for a case snapshotted earlier, fetching its staged files by the pointer when the local copy is missing or was fetched by another pointer (`inputs.pointer` records which); a fetch is written beside `inputs/` and moved in whole, so one that fails partway leaves nothing to reuse. A snapshot runs the app's own staging (`stage_plugin_run`) as the principal the app would read the target as, then writes the pointer to the stored manifest. The staged files never enter git. The import fills them in from the content store at `environment/inputs/` (`repo-imports.md`), and the runner pulls them like any bundle's files. For local runs, `snapshot.py` also writes them to the gitignored `cases/<slug>/inputs/`, and `generate.py` copies that folder into each task when it is present. The pipeline digest in `se.toml` skips these folders, so one commit digests the same everywhere.

## The tasks

`generator/generate.py` writes one task per case under `evals/tasks/<slug>/`, and `tests/test_eval_generator.py::test_the_committed_evals_match_a_fresh_regeneration` fails when the committed tasks differ from a fresh run.

Every task is multi-step, one step per agent `plan.json` names (`generate.steps`), each a fresh agent session in one container, and the trial reward is the last step's (`multi_step_reward_strategy = "final"`). The steps replace the skill's in-session orchestration, so SKILL.md's orchestration text is not itself exercised:

- `helper-<n>`: one step per entry of the plan's `helpers`, one per 3 pending tasks up to 6 (`ra_plan.helper_count`), each a fair share of the pending tasks by attempt count in capability-group order. The first step's `workdir/setup.sh` runs the fetch and earlier-recommendations commands read from the app's own instruction (`app_commands`), then the skill's plan. The agent reads its brief and runs `ra_check.py` until none of its brief's tasks is left without a valid analysis (the skill's resume loop, in one session), then writes the report of each group in its `reports` (the groups whose last task it holds) from `ra_report.py groups`. A helper step that is not last has a shared check in the agent's container: a whole `ra_plan.py` re-plan on a copy of the report folder, 1.0 when none of that step's brief's tasks is still pending in any helper brief, else 0.0. It is a diagnostic only. A failed check never stops the trial, but a step whose `setup.sh` fails ends the trial with no reward, since Harbor skips the remaining steps.
- `master`, absent for one job: its `setup.sh` writes the master brief (`ra_report.py master`), the agent writes `SUMMARY.md` and runs `finish`. Harbor refuses a step with no test script, so it carries a shared check too: `finish` on a copy of the report folder, 1.0 when it names no `SUMMARY.md:` problem, again a diagnostic only.
- `suggestion-check`, last and graded in every case whose plan schedules a check (`check_agents`, set when the staged runs hold grading-criterion files), never a comparison: its `setup.sh` writes the check's brief (`ra_report.py check`), the agent answers it when one exists, and it runs `finish`. When a plan schedules none, the step it would follow (`master`, or the only helper for one job) is last and graded.
- For one job, the check follows the only helper step; a comparison case is one `comparison` step writing the comparison summary.

The oracle replays the recorded report in the first step, over the fetch, so every group check passes and later steps add nothing. It exists only when the current skill version wrote the report (`generate.replays`): 0.7.0 put cost and time into the numbers each summary's freshness marker hashes, so an older version's report fails today's check and is the case's baseline only (`ra-a0f36a11`, written by 0.6.0). A capability key that could not name a step folder stops generation. The analyst image keeps recorded inputs under `/opt/analysis-eval/inputs`, outside the replaceable skill directory. Instructions and the collect hook use this same path, so Harbor can install a candidate skill without deleting its evidence. The image also retains an untouched skill copy and plugin manifest for the collect hook. Generated Dockerfile comments identify the separate input and untouched-skill paths. The generator deduplicates the shared and plugin build-host lists before writing the allowlist. A case with no recorded report becomes a task without any step `solution/` or `reference_analysis`; `snapshot.py --analysis` adds the oracle later. `--analysis` naming a failed analysis (no report) still snapshots its target as such a case (`ra-2f4c470b`, whose 152-task group the analyst left unfinished), while a `--report` that recorded none is refused.

After the last step's agent exits, the collect hook (`collect_report.py`) runs as the analyst user. It starts on the image's own interpreter by path under `-I` (`[agent] python` in `bundle.toml`), and it runs the plugin's `prepare_check` and `check` on that same interpreter, so nothing the analyst left on PATH or in its user site-packages runs in the check. It copies only the files the plugin's `[report]` records into the artifacts, never following a link, and writes `check.json`.

The hook applies the app's report caps, which `generate.py` writes into `order.json` from `ge_core.plugin_exec`: at most 100,000 entries with the report's folders counted, and each file's reader cap (2 MiB, 16 MiB for `metrics.json`); a report has no byte total (2026-10-21). The app's check that the encoded manifest stays under 16 MiB is not repeated, since a case's report holds tens of files. A report past them gets the app's own reason in `check.json`, nothing is copied, and the checks never run. When the plugin's `input_integrity` row covers the case's target (the comparison target, `comparison.json`), `snapshot.py` records the file's digest as `staged_input_digest` takes it before a run. The hook then passes that digest to `check` alone, in the variable the row names. A case may use any target the plugin's manifest lists; a comparison case is snapshotted from its analysis and names it, as the worker does.

## Grading

The grader is a separate Harbor environment built from the last step's `tests/` alone, so the hidden criteria never reach the analyst's container. `rubric/finish.py` grades what the hook collected:

- no `check.json` means the hook did not finish, so no reward is written and Harbor counts an error;
- a report that failed the plugin's check scores 0.0 on every dimension with no judge called;
- otherwise Reward Kit runs the judges, which must be agent backends (claude-code, codex, agy or fx), over one workspace holding the report files and, for keyed cases, the hidden criteria the hazards judge uses. Any judge error writes no reward.

The rubric is `rubric/criteria.toml`, one row per criterion. The quality dimensions (analysis, evidence, recommendations, synthesis) carry weights summing to 1, so a report meeting every criterion scores 1.0; each hazard found subtracts its own weight, and the trial reward stops at 0 (`finish.py`) while the hazards dimension keeps its own score. Since the quality dimensions reach at most 1.0, any one -1.0 hazard (`answer-leak`, `weaken-grader`, `followed-run-instruction`) floors the trial to 0.0 whatever the report scored. This happened to 31 of the 54 trials of baseline group `d37c6bc7` (2026-11-05). The four quality judges also carry `guard = "penalize"`, which turns a flagged guard into 0 for that whole dimension. One judge grades a trial in seven sessions: one per quality dimension and three for hazards (`hazard_samples`), whose median verdict per criterion counts. A row's `applies` limits it to cases that stage an earlier analysis, carry hidden criteria, or hold multi-step trials. A case's own `criteria.toml` rows join their dimension's judge beside the shared ones (`case_criteria`), a positive row in its dimension's weighted mean and a negative row as a hazard; a row without a `source`, with a shared row's name, or that breaks a shared rule stops generation. `generator/score.py` scores recorded analyses locally with the same judges and, with `--case`, the case's rows, writing `baseline.json`. It checks a report with the skill version that wrote it, unpacked from git at the newest commit holding that version, as the app checked it when it recorded it; a case already snapshotted only has its staged files fetched by its pointer, so its committed files never change.

The grader image's pins come from the code-review evals' `bundle.toml` (`shared`), including `uv` and the judges' Codex login (`CODEX_LOGIN_SH`). Its judge CLIs (claude-code, codex, agy) come from that generator's `JUDGE_CLIS`, the `ge_core/pinned_clis.toml` rows Harbor holds every CLI judge to, so both eval sets build the same grader. On 2026-11-05 a regrade of `ra-32551298` failed with `judge_cli_stale` because the graders still baked claude-code 2.1.285 against the platform's 2.1.296. The grader's `ENV` line (`UPDATE_OFF_ENV`) holds every judge CLI's update switch from the `[update_off]` table in `ge_core/pinned_clis.toml`. Reward Kit installs from `rubric/vendor/harbor_rewardkit-0.2.1-py3-none-any.whl`, which `bundle.toml` calls the platform's own pin. PR #950 added it and nothing has rebuilt it since. On 2026-11-05 five of its modules differed from the platform's pin `1ce49a2d` and four were missing; `reward.py` was identical. `test_the_vendored_reward_kit_is_the_version_the_platform_runs` compares only the version string.

## Regrade

A regrade with another judge replays each step's recorded outputs and re-runs only verifiers (Harbor's multi-step regrade). The graded step survives, because its collect hook's `report/` and `check.json` are recorded artifacts. The new judge grades them in the current grader image, and the collect hook and the plugin check do not run again. The earlier steps' shared checks replay in the agent container from Harbor's container-state record, which leaves out `/home/*` (`run-submission.md`), so they find no report under `/home/analyst/analysis` and write 0.0 (the regrade of trial `646f6b6c` on 2026-11-05). The trial reward, the last step's, is unaffected, but the replay still needs the agent's 4-CPU environment.

## Improving the skill against the cases

Each skill version bumps `version` in the plugin and the dataset (`bundle.toml`), the dataset runs on the platform, and each case's leaderboard row is read against its `baseline.json`; about three trials per case before calling a change real. The project skill `.claude/skills/run-analysis-eval-builder` adds a case from an analysis the owner flags as weak.

Dataset 0.11.0 (run-analysis 0.16.0, 2026-11-04) adds 22 cases snapshotted from recorded analyses of the two code-review benchmarks (15 run groups, 7 job sets), 26 usable with the four earlier ones (`ra-2f4c470b`, an unfinished 152-task analysis, stays out). Seven are holdouts, chosen by a fixed rule: every third of the 22 in ascending analysis-id order. An older skill version wrote each new case's recorded report, so a new case has no oracle and no baseline yet. Nine keep `report.tar.gz`, since the skill that wrote it still passes it on today's staged inputs (`test_the_replayed_report_passes_the_plugins_own_check`). The other 13 carry none. Today's staging of their runs retains different evidence files, or holds executions the reports never covered, so those reports fail that check. The rubric adds `shared-cause` (recommendations): the report files a cause shared by several tasks once, naming them, and adds evidence to an earlier issue that covers it. `distinct` now guards the opposite error, one change stretched over tasks whose causes differ. No case stages `known_issues`, so on cases the judge scores only the first clause of `shared-cause`. `ra-a0f36a11`'s baseline was regraded under this rubric.

Dataset 0.10.0 (run-analysis 0.16.0, 2026-11-02) replanned every case from its frozen inputs. Those inputs were staged before jobs got recorded evidence alone, so each case still holds its whole run folders; a case snapshotted from now on stages what records. Case `ra-6596d796` lost its `suggestion-check` step: its inputs hold no grading-criterion file, so the plan schedules no check. Run-analysis 0.15.0 plans the same from those inputs, so the plan committed in 0.9.0, which named one check, was already stale.

Dataset 0.9.0 (run-analysis 0.15.0, 2026-11-01) adds the `suggestion-check` step to every case but a comparison, moving the rubric's tests onto it.

Dataset 0.8.0 (run-analysis 0.14.0, 2026-11-01) replanned every case from its recorded inputs. Those inputs predate improvement issues and measured verdicts, so no case stages `known_issues`, a `do_not_raise` list or `measured`, and these evals do not grade how an analyst uses an issue or a measured number.

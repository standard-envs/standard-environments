---
type: architecture
title: "The run-analysis plugin (GE Analyze)"
description: "How the analyze-runs skill and its scripts explain a finished run, how the app stages, runs, checks and files one, and the recorded reason for each part."
status: draft
tags: [run-analysis, ge-analyze, plugins]
sources:
  - resource: "packages/plugins/run-analysis/plugin.toml"
  - resource: "packages/plugins/run-analysis/src/plugin/skills/analyze-runs/SKILL.md"
  - resource: "packages/plugins/run-analysis/src/app/instruction.md"
  - resource: "packages/ge-core/src/ge_core/run_plugins.py"
  - resource: "packages/ge-core/src/ge_core/plugin_exec.py"
  - resource: "services/api/src/ge_api/services/plugin_runs.py"
  - resource: "services/api/src/ge_api/plugin_inputs.py"
  - resource: "services/worker/src/ge_worker/plugin_runs.py"
  - resource: "services/worker/src/ge_worker/workflows/plugin_run.py"
  - resource: "infra/control-plane/dev/plugin_run.tf"
stale_after: "2027-05-01"
related:
  - "okf/architectures/run-analysis-evals.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/prompt-workspaces.md"
  - "okf/architectures/temporal-orchestration.md"
  - "okf/strategy/ge-analyze-implementation.md"
depends_on: []
# Code only: SKILL.md and the brief templates are the plugin's `editable` prompts, so an edit from
# the Prompts tab needs no OKF update.
covers:
  - "packages/plugins/run-analysis/plugin.toml"
  - "packages/plugins/run-analysis/src/app/instruction.md"
  - "packages/plugins/run-analysis/src/scripts/*.py"
  - "packages/plugins/run-analysis/src/config/*.toml"
---

GE Analyze is the in-app name of the `run-analysis` plugin: the `analyze-runs` agent skill plus stdlib-only Python scripts that explain why the attempts of a finished run passed or failed. Scripts fetch, count, plan, check and assemble; agents read the trial files and write only judgment. The plugin README (`packages/plugins/run-analysis/README.md`, "Architecture") is the long-form description with the decision log; this note is the short version. `run-submission.md` ("In-app plugin runs") holds the app-side detail, and `run-analysis-evals.md` the evals that measure the skill.

## The pieces

- **Manifest** (`plugin.toml`, 0.19.0): targets `round`, `run_group`, `jobs` and `comparison`, a 21,600 s agent limit, the skill folder and its `editable` prompts (SKILL.md and five brief templates), the inputs folder, the report files, the trusted `prepare_check` and `check` commands, and the findings files. The app loads it as data with strict models (`ge_core.run_plugins`), so a second plugin's manifest, settings, launch route and run need only a folder (PR #827), and a manifest may add `[[roles]]` (see Roles); the Analyze button names `run-analysis` (`analysis_targets.ANALYZE_PLUGIN`), so a second plugin brings its own control.
- **Skill** (`SKILL.md`): fetch, plan, ask, helpers, folded groups, master, suggestion check, finish, publish. In the app, `src/app/instruction.md` runs steps 2 to 8 with `--yes` and skips publish, since the platform records the report itself. A task analysis edited after its group brief leaves the group report's fingerprint stale: step 4 reruns `groups` until it returns no brief, two briefs at most, and step 8 rebuilds any report `finish` calls built from older task analyses. A stale fingerprint left unrepaired fails the app's final check, which stores no report.
- **Scripts** (commands): `ra_fetch`, `ra_previous`, `ra_plan`, `ra_check`, `ra_report`, `ra_publish` (standalone only) and `ra_restore` (app only, the final check's preparation). **Modules**: `ra_common` (the unit model, drafts, fingerprints), `ra_compare` (the comparison target), `ra_metrics`, `ra_judge_metrics` and `ra_tool_usage` (`metrics.json`).
- **Registries** (`src/config/`): error types, miss causes, fetch rules (archive suffixes, system-state paths), task files that do not make two tasks differ, and suggestion rules. A new cause or rule is one table.

The unit of analysis is one problem by one configuration: a problem is the tasks that give the agent the same files (a task and its grader variant), and a configuration is harness, model and reasoning setting. Two configurations are never joined (principal, 2026-10-20; PRs #1139, #1237).

## An in-app run

1. **Launch.** `POST /analyses/launch` (`plugin_runs.launch_plugin_run`) applies the admin's launch setting, resolves the target as the caller, checks the saved credential and model, and inserts a queued `analyses` row with the pick copied onto it. No job, trial or lane is created.
2. **Workflow.** The control worker's dispatcher starts `PluginRunWorkflow` (`plugin-run/<analysis_id>`) for rows its own deployment launched. Its waits hold no timer: the job's end reaches `ge-run-events`, sets `analyses.look_at`, and a `wake` signal moves the workflow (PR #1300). The worker's one batched reconcile (`mark_cloud_run_looks`, every `reconcile_interval_seconds`, 300 s by default) sets the look for a run whose end event was missed or whose execution vanished.
3. **Stage.** `stage_plugin_run` calls the target's real read routes as the launcher, records the responses, names each trial file the trial record holds, adds `previous-recommendations.json` (a picked analysis's suggestions plus `known_issues`, `do_not_raise` and `measured`), and publishes skill and inputs as one content-store layer.
4. **Launch the job.** The run's credential goes to a per-run secret `ge-plugin-<analysis_id>`, and one execution of the Cloud Run job `ge-plugin-run` starts (1 task, no retries, 2 CPU, 8 GiB). An API key, of any provider with an own-key gateway row (Anthropic, OpenAI, OpenRouter, CheaperInference, DeepSeek) and for any CLI whose row takes a key (Claude Code, Codex), reaches the CLI only through the gateway (2026-11-07): the CLI speaks its own protocol to the gateway and the key's provider is the upstream it calls, so Claude Code on an OpenAI key and Codex on an Anthropic key are valid picks. Launch freezes a `plugin_run_gateway_routes` row priced as a job's own-key route is, the worker writes the login's entry and mints a key serving only the CLI's model, and the secret holds that key while the order carries the gateway's address. A price past its freshness limit is fetched again at launch. Finish revokes the key, and the worker's gateway reconcile retries a revoke that failed. A deployment with no gateway, or with user-funded routing off, refuses the launch (409 `gateway_required`) and queues nothing, and the worker refuses a queued API-key run that has no route (queued before this rule) with "start it again"; no path hands the stored key to the CLI, and `routed_env` refuses an order that pairs an API key with no gateway address. A sign-in still reaches its own CLI directly, and still only the CLI's own provider's. A key whose provider has no upstream row (xAI, Google), or a CLI whose row takes no key (Antigravity, Grok Build), is refused when the plugin's settings are saved. A pick across providers is saved by the roster's gateway selection id and read as a job reads it (`plugin_runs.picked_model`): the launch checks and stores `<prefix>/<id>`, and the run and its key use `<id>`, priced by `admit_own_key_price` against the key's own listing. Codex's row also writes a named-provider `.codex/config.toml` (`gateway_files`), since its built-in provider sends a compaction item gateways reject.
5. **Run.** `ge_core.plugin_exec` builds a fresh HOME, puts the skill under the CLI's skills folder and the scrubbed inputs in `$HOME/inputs`, and runs the admin's CLI once inside `sandbox do --allow-egress`. A runner row (`langgraph`, 2026-11-07) has no CLI: the image's `python` runs Harbor's graph runner over the skill folder as a LangGraph project, from a prompt file in HOME, and the runner's three result files are the traces (`okf/architectures/run-submission.md`, "In-app plugin runs"). The `langgraph` runner is offered only to a plugin one of whose `[skill] include` folders holds `langgraph.json`, so the settings card and launch refuse it for `run-analysis` and every other plugin without a graph.
6. **Final check.** After a clean exit, `ra_restore` replays fetch, previous recommendations and, except for a comparison, plan from freshly staged inputs, and `ra_report finish --partial` runs from an untouched copy of the skill, sandboxed without egress, with a 600 s cap. A failure stores no report and fails the run.
7. **File.** The report's files are stored as one layer and `result.json` is written; the worker files the result (`file_plugin_result`), deletes the secret, and for a round, run group or jobs target (`JUDGING_TARGETS`) `keep_findings` turns `results.csv`, `findings.json` and `recommendations.json` into attempts, misses, improvement issues and verdicts; a comparison's report is not projected. The next analysis of the same scope reads those issues as memory and owes none a verdict.

## Roles (2026-11-08)

A one-shot plugin may declare `[[roles]]` in `plugin.toml`: a name and the harnesses it allows, where none listed means any harness that runs plugins. A conversational plugin may not, since a Task QA session freezes one pick. Each role is picked on its own in Settings → Plugins. `plugin_role_settings` keeps the pick (harness, model, options, credential) keyed (plugin, role), and a plugin with no roles keeps its one pick in `plugin_settings` as the implicit role `default`. Until every role is picked the plugin reads `not_set_up` and a launch is refused.

A launch freezes every role's pick. The first declared role's is the `analyses` row's own columns, as before; each later role's is an `analysis_role_picks` row; and each role has its own `plugin_run_gateway_routes` row, keyed (run, role). A route's `route_id` is what the gateway knows it by (`role_route_id`): the run's own id for `default`, so a one-role run keeps its key alias and secret, and an id derived from the run and the role otherwise, so two roles never share a key, a secret or a revoke. The worker mints each role's key. The first role's goes to `ge-plugin-<id>` and each later role's to `ge-plugin-<id>-<role>`, and the order carries the later roles' routes in `roles`, a field left out when empty so a one-role order is written exactly as before. Finish revokes each key on its own, deletes each secret, and a revoke that fails leaves only that route ended and unreleased for the reconcile.

`queued_run_refusal` checks each role's saved credential against the one the run was queued with. Revoking a role's credential, or suspending its payer, stops the run as the first role's does. Not built here: the container still runs only the first role's CLI, and nothing in `plugin_exec.run_plugin` reads a later role's route, so a plugin that declares a second role cannot use it until that reader exists.

## Why it is this way

- **Scripts own every number** (PR #941): recorded analyses stated counts no script produced, so agents write judgment only and `ra_check` refuses a script fact in an agent's block. Since run-analysis 0.18.0 (2026-11-06) a task analysis may state a count whose every item it lists with its file, so the count stays checkable; `SKILL.md` and the evals' `invented-number` hazard allow the same count. A task analysis counts which grader checks passed across attempts this way, since every grader records its checks differently and no script can count them generically.
- **A reward spread is explained from the grader's own files** (contrast-rubric plan, 2026-11-06): five tasks with wide reward spreads were analyzed by hand, and each came down to one difference with one owner. Two of those differences showed only in the grader's output: a crashed grade stored as a score of zero, and a test whose prompt match was case-sensitive. So a task summary sets its lower attempts beside its higher ones and says where each miss happened and who owns it. For any attempt below full reward the analyst opens every `verifier/` folder, since one attempt per configuration has no spread inside its entry, and treats a stored score, status or error code as a lead to check. A crash, an error status or a failure in the grader's machinery makes a zero the grader's fault; a missing rationale alone does not, because a working grader can score zero without one (13 staged grader outputs do, for agents that wrote no findings; review of PR 1571). The group brief compares one task across configurations without merging their numbers, and the master summary names each task or grader fault by task. Run-analysis 0.19.0 (2026-11-06) names an owner other than the agent whenever the files show one, and otherwise leaves the cause unknown: a wrong value several attempts or models share is the task's or its key's when the report can quote the wording that admits it, a check that fails on a form the task never asked for is the grader's (one the task asked for is the agent's), and a run mode that kept an attempt from acting is the harness's. A dropped part of a multi-part request notes whether the task's wording hid it, a failing test is named only when the grader's output names it (otherwise the report says the output does not name one), and with a few attempts per configuration a setting's effect is never called settled, even when their rewards do not overlap, since three attempts against three separate by chance one time in ten (review of PR 1594). QA of 0.18.0 on the contrast cases, on Gemini 4 Argon and Opus 5.5, found reports that blamed the agent for task- and grader-owned misses on three cases and stated effects past the evidence on two.
- **Helpers, one per 3 pending tasks, at most 6** (PR #1129): in analysis `2f4c470b` a single group agent stopped after a partial batch and 142 of 240 tasks were never written. The numbers are the principal's (2026-10-20), not a measurement.
- **Drafts named `draft-`**: Claude Code refuses subagent writes to names like `summary.md`, so agents write drafts and `ra_check` promotes valid ones.
- **Suggestions never restate grading criteria** (PRs #941, #1237, #1375): analyses restated hidden criteria as advice, so every brief carries `SUGGESTION-RULES.md`, the master's run suggestions must cite habits from two or more problems, and a last agent that wrote none of them checks each against the staged criteria; only a suggestion it quotes under a rule is held back.
- **Inputs in `$HOME/inputs`, outside the skill folder** (PR #1234): Codex walks and watches skill roots, and analysis `fa343624` died with "No file descriptors available".
- **Recorded evidence only, scrubbed in the job** (PRs #1426, #1333): analysis `17b804ea` staged 46,747 files (3.35 GiB) and ran out of the job's 8 GiB memory-backed disk, and scrubbing on the worker held it at about 100% CPU for 38 minutes.
- **Final check from fresh inputs and an untouched skill** (PR #1054 and the `ra_restore` review): the agent could edit its own working copy and the skill it ran. `--partial` records a task without a valid analysis as not analyzed instead of failing the run (principal, 2026-10-18).
- **Pick copied onto the row at launch** (PR #827): a later settings change never replaces the stored pick, though `queued_run_refusal` re-reads the settings and refuses a queued run once the plugin is off, limited to admins and the launcher is not one, or its credential is withdrawn. Saving a credential is the owner's consent to sponsor runs; the accepted risk is TM-30 in `security-threat-model.md`.
- **Issues as memory, not owed verdicts** (PR #1361): 846 issues made one analysis owe 476 verdicts.

## Known gaps (2026-11-05)

- `ra_judge_metrics.py` derives `key_recall`, `key_f1` and matched bugs from one benchmark family's `recall` and `findings` rewards and runs for every benchmark, against the 2026-10-25 rule that nothing benchmark-specific is hard-coded. It predates the rule (PR #887).
- `MAX_SUGGESTIONS = 3`, `ra_plan`'s `MAX_JSON_BYTES`, `TAIL_BYTES` and `MAX_LISTED_FILES`, and `ra_compare`'s bounds carry no recorded measurement.
- SKILL.md step 9 lists fewer files than `ra_publish.REPORT_FILES` requires, and `TASK-BRIEF.md.tmpl` calls its word limits script-checked though `ra_check` checks only their types. Both are editable prompts, so the fix goes through the Prompts tab and the evals' mirrors.
- The TM-30 acceptance for an egress-enabled agent holding the admin's credential expires on 2026-11-12.

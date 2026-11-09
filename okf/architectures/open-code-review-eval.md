---
type: architecture
title: "The Open Code Review evals"
description: "How a Harbor trial runs Alibaba's Open Code Review on a real General Environments change: the private task repository, the adapter fork, one Harbor step and one fresh agent per OCR model call, the collect hook and the grader, and what each kind of 0 means."
resource: ".github/workflows/open-code-review.yml"
status: draft
tags: [code-review, open-code-review, evals, multi-step, rewardkit]
sources:
  - resource: ".github/workflows/open-code-review.yml"
  - resource: "cli/src/ge_cli/_push.py"
  - resource: "services/api/src/ge_api/services/repo_sources.py"
  - resource: "packages/ge-core/src/ge_core/repo_manifest.py"
  - resource: "packages/plugins/code-review/evals/team-tasks/ge-d04/task.toml"
  - resource: "https://github.com/davidbzyk/open-code-review-evals"
  - resource: "https://github.com/davidbzyk/open-code-review"
related:
  - "okf/architectures/code-review-plugin.md"
  - "okf/architectures/repo-imports.md"
  - "okf/architectures/lane-contract.md"
  - "okf/datasets/harbor-task-shape.md"
depends_on: []
covers: []
---

# The Open Code Review evals

These evals grade Alibaba's Open Code Review (OCR) on the same pull requests the [code-review team](code-review-plugin.md) is graded on. Each trial runs OCR's real review loop inside a Harbor task. Like the team's reviewers, every agent is its own Harbor step: one step per OCR model call. Harbor starts each agent, so any agent and model can be compared on one grader.

The tasks live in the private repository `davidbzyk/open-code-review-evals`, because they carry this repository's code and accepted findings, and they never go in a public repository or benchmark. The public fork `davidbzyk/open-code-review` holds only OCR and its two adapters.

![Open Code Review eval architecture](../diagrams/open-code-review-eval.png)

The drawing's source is [`open-code-review-eval.excalidraw`](../diagrams/open-code-review-eval.excalidraw). Open it at excalidraw.com to edit it. The drawing and this note were checked against `open-code-review-evals` at `407d157` and the fork at `6b070c1` on 2026-11-09.

## Who starts whom

1. Harbor starts a fresh agent for each step, as it does for the team's reviewers.
2. Before each `call_NN` agent starts, the step's `setup.sh` runs `ocr review` under the fork's `agent-step` protocol. OCR replays the answers already on disk, stops at the first model call nobody has answered, and leaves that call's job in `/workspace/ocr-job.md`.
3. The agent's instruction says to read the job and do what it says. It reads the repository with its own tools and writes the one answer file the job names.
4. When OCR needs no more calls, `setup.sh` exits 78 and no agent starts for that step. The last step, `report`, finishes the review. A collect hook converts OCR's report to the format the code-review grader reads, and a separate container grades it.

The agent under test does the reading and the judging. OCR decides which files get reviewed, how they are grouped, and what each agent is told.

## Where each part lives

| Part | Where | Notes |
|---|---|---|
| Task repository | `davidbzyk/open-code-review-evals`, private | Generator, inputs, step script, collect hook, generated tasks |
| OCR with the adapters | `davidbzyk/open-code-review` at `6b070c1`, labelled `v1.13.6+agent-step` | `agent-step` in `internal/llm/agent_step_client.go` for these tasks, `agent-cli` in `agent_cli_client.go` for CI |
| Harbor patch | `step-setup-no-agent-work` in `davidbzyk/harbor-patches` | A step's `setup.sh` exiting 78 starts no agent for that step |
| Case inputs | `packages/plugins/code-review/evals/team-tasks/<case>{,-llm-judge}` in this repository | Copied by `import_cases.py`, never from the public `code_review` repository |
| Platform benchmarks | "Open Code Review" `860fd497`, from `se push`; "Alibab OCR Evals" `e567a349`, imported | Each holds the four tasks, at the versions pushed or imported |
| Second CI reviewer | `.github/workflows/open-code-review.yml` | Uses the fork's action; see [the plugin note](code-review-plugin.md) |

## The task repository

| Path | What it holds |
|---|---|
| `bundle.toml` | Cases (`ge-d04`, `ge-d07`), the `-llm-judge` suffix, the OCR release and fork commit, `timeout_minutes` 30, `effort` medium, `review_rounds` 2, and the source commit |
| `se.toml` | What the platform reads: `generate.output` (`evals`), `pipeline.digest_command`, and `scan.allow`, the paths whose credential findings do not refuse an import |
| `inputs/<case>/` | `repo.tar.gz` with the base and head commits, `grader/recall` and `grader/llm-judge`, `oracle.json`, `review-plan.json`, `intent.md`, and the team task's `task.toml` files and Dockerfile |
| `generator/import_cases.py` | Copies the inputs from a General Environments checkout and records OCR's plan with `ocr delegate`, which calls no model |
| `generator/generate.py` | Writes every folder under `evals/`; `--digest` prints the digest that says the output moved |
| `generator/ocr_step.py` | Runs `ocr review` for one step (`prepare`, `finish`), the call steps' check (`answered`) and the oracle (`oracle`), standard library only |
| `generator/collect_ocr.py` | The collect hook, standard library only |
| `tests/` | `test_generator`, `test_ocr_step`, `test_conversion` |
| `evals/<case>[-llm-judge]/` | The generated tasks, committed |

Each generated task has these files:

| File | Purpose |
|---|---|
| `task.toml` | `[[steps]]` tables `call_01` up to the most calls the case's files could need, then `report`; `multi_step_reward_strategy = "final"`, the agent user `reviewer`, the separate verifier on `report` and the collect hook |
| `instruction.md` | The overview a person reads. No agent is handed this text |
| `environment/` | `Dockerfile`, `repo.tar.gz`, and `review-eval/` with the step script and collect hook |
| `steps/call_NN/instruction.md` | Tells the agent to read `/workspace/ocr-job.md` and do what it says, from `/workspace/repo` |
| `steps/call_NN/workdir/` | `setup.sh` (`ocr_step.py prepare`), and `background.md` in `call_01` |
| `steps/report/workdir/setup.sh` | `ocr_step.py finish` |
| `tests/test.sh` | The call steps' shared check: did the latest job get an answer |
| `solution/` | `solve.sh` and a `report.json` holding every golden issue. The oracle answers each job from it, through OCR's real pipeline |
| `steps/report/tests/` | The grader, copied unchanged from the team task |

The next case costs one word in `cases`, then `import_cases.py` and `generate.py`. The next agent or model is one launch target and no code.

## Getting tasks onto a machine

| Route | How | Result |
|---|---|---|
| `se push <folder>` | `cli/src/ge_cli/_push.py`: `unsafe_reasons` scans, `pack` builds the bundle, `upload` opens a session at `/uploads`, or `_upload_packed` posts to `/bundles` when the file list is too large for a session | Private draft tasks tied to no repository; [#1690](https://github.com/davidbzyk/general-environments/issues/1690) asks for the repository connection or a prompt. The scan opens each `repo.tar.gz`, so `--allow` clears the test fixtures it flags inside one |
| Import evals | Settings > Repositories, `repo_sources.py` and `repo_manifest.py` | One task per folder holding a `task.toml` under `generate.output`, and a benchmark ([repository imports](repo-imports.md)). The scan does not open archives, so `scan.allow` applies only to the task folder's own files |
| `harbor run` on beast | `/home/dave/HDD14TB/my-tasks/open-code-review-evals/evals`, jobs under `/mnt/HDD14TB/datasets/jobs/open-code-review/` | Local job folders only: the nop and oracle gates and one-off Haiku trials |

## The image

`environment/Dockerfile` has three stages:

| Stage | Base | Result |
|---|---|---|
| `codex` | `node:24.22.1-trixie-slim` | `@openai/codex@0.160.0` |
| `ocr` | `golang:1.26.10-trixie` | `/ocr`, built from the fork at the pinned commit |
| final | `python:3.13-slim` | git, ripgrep, ca-certificates, curl, Node, Codex, `ocr`; user `reviewer` (uid 1000); `/workspace/repo`, `/workspace/review`, `/opt/review-eval` |

Codex is baked in so Harbor's Codex agent fetches nothing behind the allowlist. Every other agent installs itself at trial start.

Per-case values (the commits in each `setup.sh`, and `background.md`) are in the steps' workdirs and stay out of the image. BuildKit reuses a context file whose size and mtime match, so a commit SHA baked into the image could arrive from another case's earlier build.

## One trial, in Harbor's order

| Harbor step | What happens here |
|---|---|
| `_setup_agent_environment` | The agent container starts from the image |
| `_setup_agent` | The agent's install runs; Codex finds itself already present |
| `_upload_step_workdir`, per step | `setup.sh` reaches `/workspace`, and `background.md` in `call_01` |
| `_run_step_setup` | `setup.sh` deletes itself and runs `ocr_step.py prepare`, or `finish` on `report`. Exit 78 means no agent work |
| `_run_step_agent` | Harbor starts a fresh agent with the step's instruction. Skipped after exit 78 |
| `_upload_agent_logs` | `/logs/agent` comes back for this step |
| `resolve_step_verifier_mode` | Call steps are `shared`, `report` is `separate` |
| `_collect_step_artifacts` | On `report`, `collect_ocr.py` runs as `reviewer`; `/logs/artifacts` is copied out |
| `_record_container_state` | The state a later regrade starts from |
| `_stop_agent_environment` | On `report`, the agent container stops before grading starts |
| `_run_step_verifier` | Call steps run `tests/test.sh`. `report` builds `steps/report/tests/` and runs its `test.sh` |
| `_archive_step_outputs` | Each step's files move under `steps/<name>/` |
| `_select_multi_step_reward` | Strategy `final`: the trial's reward is `report`'s |

Every declared step is recorded, even one whose agent was skipped, because Harbor's regrade needs the exact declared steps on record.

## One OCR call, one Harbor step

Each step's `ocr_step.py prepare` runs this from `/workspace/repo`:

```sh
OCR_LLM_PROTOCOL=agent-step OCR_STEP_DIR=/workspace/ocr-steps OCR_LLM_MODEL=harbor-step \
ocr review --from <base> --to <head> --audience agent --format json --timeout 30 \
  --effort medium --background-file /workspace/background.md
```

`AgentStepClient.CompletionsWithCtx` numbers each model call in order, `call-001` onward, and looks in that call's folder:

| The call's folder holds | What happens |
|---|---|
| `result.json` | OCR gets that answer, so earlier steps replay at no model cost |
| `prompt.md` and no answer | OCR gets an error, its normal failure path for that call |
| Nothing | OCR writes `prompt.md` and `meta.json`, and the process exits 75 |

The client exits the process because plan and fact-check failures are logged and skipped, so an error would not stop the run. `reviewConcurrency` forces one call at a time under this protocol, which keeps the order of calls fixed.

| `ocr` ends with | `ocr_step.py prepare` does |
|---|---|
| Exit 75 | Copies the job to `/workspace/ocr-job.md` and exits 0, so Harbor starts the agent |
| Exit 0 | Writes `report.json` and exits 78 |
| Exit 1 with a JSON report on stdout | The same: a review OCR itself reports as failed is over, and it scores no findings |
| Anything else | Fails the step and prints OCR's log, which stops the trial with no reward |

`finish` runs on `report`. It runs `ocr` until the review ends, so a call no agent answered takes OCR's failure path. Stderr goes to `/workspace/review/ocr.log`, which the collect hook copies to the artifacts.

A task declares enough `call_NN` steps for the most calls its files could need, because OCR's first call on a larger change groups the files and the rest depends on that answer. The model, flags and login all stay Harbor's, so the task never needs to know which agent runs or how it signs in.

## Inside `ocr review`

**Selection.** `selectFiles` calls `whyExcluded` on each changed file: binary files, built-in secret paths, user excludes, the extension allowlist and default-path patterns. It also drops deleted files and files too large for the token limit. On these cases the default filter skips Markdown and test files, as each task's `README.md` lists. One of ge-d04's six golden issues is in `infra/beast/runner-publications.md`, so OCR cannot find it.

**Grouping.** `groupDiffs` partitions the remaining files, and `GroupingPlan` picks how in two separate decisions. At `GroupingMinFiles` changed files or more, `callGroupingLLM` spends one model call on the grouping, whatever the churn. Below that count no model call is made, and `GroupingBundleLineThreshold` picks the shape: `groupWithoutLLM` makes one group labelled `small change set` when total churn is under the threshold, and one group per file when it is not.

**Sessions.** Every model call is one Harbor step and one fresh agent, so no session remembers another. They run one at a time under this protocol; the CI's `agent-cli` path runs up to eight groups at once (`MaxConcurrency` defaults to 8).

| Phase | Function | When it runs | The prompt opens with |
|---|---|---|---|
| Grouping | `callGroupingLLM` | Once, at `GroupingMinFiles` changed files or more | "You are a file grouping assistant for code review." |
| Plan | `executeGroupPlanPhase` | Per group, skipped below the plan line thresholds | "You are an expert in code review task planning." |
| Review | Main task loop | Per group, once per round (`ReviewRounds()`, 1 to 3 by effort) | "You are a code review assistant." |
| Fact-check | `executeGroupReviewFilter` | After a review round that left comments to check | "You are a fact-checker for code review comments." |

The real ge-d07 trial made seven calls: one grouping, two plans, three reviews and one fact-check.

**One call.** The job is `/workspace/ocr-steps/call-NNN/prompt.md`, copied to `/workspace/ocr-job.md`: OCR's own prompt, this group's material, and a "How to answer" section that names the answer file. OCR's review prompt says "Favor precision over recall: only raise an issue when you are confident it is a real defect, and stay silent when the surrounding context is unclear". The answer must look like this:

```json
{"tool_calls": [
  {"name": "code_comment", "arguments": {"comments": [
    {"path": "infra/control-plane/dev/main_vm.tf", "existing_code": "<lines from the diff>",
     "severity": "high", "category": "bug", "content": "Title\n\nBody"}
  ]}},
  {"name": "task_done", "arguments": {"state": "DONE"}}
]}
```

`agentCLIResponse` adds `task_done` when the agent left it out, because a session answers only once. `code_comment` places each comment by the `existing_code` the agent quotes from the diff.

OCR merges the comments and prints `{"status": "complete", "comments": [...]}`.

## From the report to findings

`[[steps.verifier.collect]]` runs `collect_ocr.py --out /workspace/review --artifacts /logs/artifacts --max-bytes 5000000` as `reviewer`. It writes `/logs/artifacts/findings.json`, a copy of the report and OCR's log.

| OCR field | Finding field | Rule |
|---|---|---|
| `path` | `file` | |
| `start_line` | `line_start` | |
| `end_line` | `line_end` | Falls back to `start_line` |
| `severity` | `severity` | `critical` and `high` become `high`; `medium`, `low` stay; anything else is `low` |
| `content`, first line | `title` | Leading `#`, `*` and spaces removed |
| `content`, the rest | `body` | The whole content when there is no second line; `suggestion_code` is appended under "Suggested code:" |

A report that is missing, a symlink, over 5 MB or unreadable writes no findings file.

## The grader

The grader is built from `steps/report/tests/`, so the rubric and known issues never exist in the agent's container. It has Node, `claude-code@2.1.296`, `codex@0.159.2`, agy and Reward Kit 0.1.8. The run picks the judge through `REWARDKIT_JUDGE`, `REWARDKIT_MODEL` and that judge's login.

| Form | Rubric | Criteria |
|---|---|---|
| Recall (`<case>`) | `rubric/recall/` | One binary criterion per golden issue, weighted |
| LLM judge (`<case>-llm-judge`) | `rubric/review/` | Likert: `known_issues` 0.3, `finding_validity` 0.25, `severity_and_fixes` 0.15, `economic_value` 0.3 |

`test.sh` runs `judge_prelude.sh` only when there are findings to grade, then `finish.py`. `finish.py` writes `/logs/verifier/reward.json`, for example `{"reward": 0.3125, "review": 0.3125, "format": 1.0, "findings": 3.0}`, and `reward-details.json`.

## What a 0 means

| Outcome | What happened | Where to look |
|---|---|---|
| Reward 0.0, `format` 0.0, `findings` 0 | No usable report: no agent answered, so OCR reported the review as failed, or OCR wrote nothing valid | `steps/call_NN/agent/`, `ocr.log` in the artifacts |
| Reward 0.0, `format` 1.0, `findings` 0 | The report was valid and held no comments, so no judge was called | The agent's sessions: its own reasoning for finding nothing |
| A nonzero reward below 1 | The judge graded the findings | `reward-details.json` |
| `NonZeroAgentExitCodeError` | The agent in one step failed, and Harbor stops the remaining steps | That step's `agent/` folder, `harbor.log` |
| `Step 'call_NN' setup.sh exited` | OCR crashed. The message carries OCR's log | `harbor.log` |
| `ApiRateLimitError` | The agent's provider refused for quota | `harbor.log` |
| `RewardFileNotFoundError` | The judge failed, so no reward was written. An exception, never a 0.0 | `steps/report/verifier/` |

## The CI path

The CI review has no Harbor to start agents, so it uses the fork's other protocol, `agent-cli`, where OCR starts the CLI for each model call.

| | Eval | CI |
|---|---|---|
| Protocol | `agent-step`, `agent_step_client.go` | `agent-cli`, `agent_cli_client.go` |
| Who starts the agents | Harbor, one step per call | OCR, one process per call, with a command written in `open-code-review.yml` |
| Login | The run's | `CODEX_AUTH_JSON_B64` |
| Model and effort | The run's | `vars.OPEN_CODE_REVIEW_MODEL`, default `gpt-6-luna`; `vars.OPEN_CODE_REVIEW_EFFORT`, default `high` |
| Output | `report.json`, graded | OCR's own poster, commenting as `github-actions[bot]` |

## What is proven

As of 2026-11-09, on the multi-step task versions:

- The fork's protocol, the Harbor patch and the generator have unit tests that pass.
- A scripted answerer on `ge-d07`, local and with no model: five calls, and all four golden issues came through OCR's real pipeline.
- `nop` on `ge-d07` under patched Harbor scores 0.0 with no errors, and unused steps start no agent.
- `oracle` on `ge-d07` under patched Harbor ran five agent steps and collected the findings. Its grader did not run, because it needs a judge.
- One real trial on beast, Claude Code on Haiku medium with API credits: `ge-d07-llm-judge` scored 0.3125 from seven agent steps and three findings, in under four minutes. The judge found none of the known issues among them.
- The CI job comments on real pull requests.

Not yet proven: a real run by any other agent, and any platform run, which needs this Harbor pin released.

Earlier versions were not comparable. The platform runs of 2026-11-08 used a first version where an agent followed OCR's delegate skill: of 163 trials planned, 38 were graded, all 0.0 with no findings, 105 failed and 20 were cancelled. The next version wrapped known CLIs and let OCR start them, and Grok got a stop note and scored 0. That design is why the tasks now run one Harbor step per call.

## Known gaps

- **One agent has run this for real.** Every agent gets the same instruction and no generated step names a CLI, but only Claude Code on Haiku has been run.
- **A case can outrun its steps.** Call steps are declared up front. If OCR makes more calls than declared, the calls past the last step take OCR's failure path.
- **Skipped steps still take a few seconds each.** Harbor runs their setup, verifier and record, so regrade finds every step.
- **`se push` connects no repository** ([#1690](https://github.com/davidbzyk/general-environments/issues/1690)).
- **OCR's default filter is part of the test.** It stays as shipped, so a golden issue in a file it skips counts against OCR.

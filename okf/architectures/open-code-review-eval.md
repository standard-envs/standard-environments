---
type: architecture
title: "The Open Code Review evals"
description: "How a Harbor trial runs Alibaba's Open Code Review on a real General Environments change: the private task repository, the adapter fork, the wrapper that turns an agent's launch into `ocr review`, the per-group CLI sessions, the collect hook and the grader, and what each kind of 0 means."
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

These evals grade Alibaba's Open Code Review (OCR) on the same pull requests the [code-review team](code-review-plugin.md) is graded on. Each trial runs OCR's real review loop inside a Harbor task, and a stock Harbor agent's CLI makes every model call, so any agent and model can be compared on one grader.

The tasks live in the private repository `davidbzyk/open-code-review-evals`, because they carry this repository's code and accepted findings, and they never go in a public repository or benchmark. The public fork `davidbzyk/open-code-review` holds only OCR and the adapter.

![Open Code Review eval architecture](../diagrams/open-code-review-eval.png)

The drawing's source is [`open-code-review-eval.excalidraw`](../diagrams/open-code-review-eval.excalidraw). Open it at excalidraw.com to edit it. The drawing and this note were checked against `open-code-review-evals` at `131d020` and the fork at `bc7b189` on 2026-11-09.

## Who starts whom

1. Harbor launches the agent's CLI with the step's instruction, a stub that begins with the marker `OCR-EVAL-LAUNCH`.
2. A wrapper standing where the CLI used to be finds the marker and runs `ocr review` instead, giving OCR the launch as the command for each model call.
3. OCR picks the changed files, groups them, and starts a fresh CLI session for every model call it makes: planning, reviewing and fact-checking each group. Each session reads a prompt file, reads the repository with the CLI's own tools, and writes a result file.
4. OCR prints its report. A collect hook converts it to the format the code-review grader reads, and a separate container grades it.

The agent under test does the reading and the judging. OCR decides which files get reviewed, how they are grouped, and what each session is told.

## Where each part lives

| Part | Where | Notes |
|---|---|---|
| Task repository | `davidbzyk/open-code-review-evals`, private | Generator, inputs, wrapper, collect hook, generated tasks |
| OCR with the adapter | `davidbzyk/open-code-review` at `bc7b189`, labelled `v1.13.6+agent-cli` | Adds the `agent-cli` protocol in `internal/llm/agent_cli_client.go` |
| Case inputs | `packages/plugins/code-review/evals/team-tasks/<case>{,-llm-judge}` in this repository | Copied by `import_cases.py`, never from the public `code_review` repository |
| Platform benchmarks | "Open Code Review" `860fd497`, from `se push`; "Alibab OCR Evals" `e567a349`, imported | Each holds the four tasks, at the versions pushed or imported |
| Second CI reviewer | `.github/workflows/open-code-review.yml` | Uses the fork's action; see [the plugin note](code-review-plugin.md) |

## The task repository

| Path | What it holds |
|---|---|
| `bundle.toml` | Cases (`ge-d04`, `ge-d07`), the `-llm-judge` suffix, the OCR release and fork commit, `timeout_minutes` 30, `session_seconds` 1500, the wrapped CLIs as `[clis.*]` rows, and the source commit |
| `se.toml` | What the platform reads: `generate.output` (`evals`), `pipeline.digest_command`, and `scan.allow`, the paths whose credential findings do not refuse an import |
| `inputs/<case>/` | `repo.tar.gz` with the base and head commits, `grader/recall` and `grader/llm-judge`, `oracle.json`, `review-plan.json`, `intent.md`, and the team task's `task.toml` files and Dockerfile |
| `generator/import_cases.py` | Copies the inputs from a General Environments checkout and records OCR's plan with `ocr delegate`, which calls no model |
| `generator/generate.py` | Writes every folder under `evals/`; `--digest` prints the digest that says the output moved |
| `generator/ocr_launch.py` | The wrapper, standard library only |
| `generator/collect_ocr.py` | The collect hook, standard library only |
| `tests/` | `test_generator`, `test_launch`, `test_conversion` |
| `evals/<case>[-llm-judge]/` | The generated tasks, committed |

Each generated task has these files:

| File | Purpose |
|---|---|
| `task.toml` | One `[[steps]]` table named `report`, `multi_step_reward_strategy = "final"`, the agent user `reviewer`, the separate verifier and the collect hook |
| `instruction.md` | The overview a person reads. The CLI never gets this text |
| `environment/` | `Dockerfile`, `repo.tar.gz`, and `review-eval/` with the wrapper and collect hook |
| `steps/report/instruction.md` | The stub Harbor launches the CLI with |
| `steps/report/workdir/` | `setup.sh`, `launch.json`, `background.md` |
| `steps/report/solution/` | `solve.sh` and a `report.json` holding every golden issue in OCR's format, so the oracle exercises the conversion |
| `steps/report/tests/` | The grader, copied unchanged from the team task |

The next case costs one word in `cases`, then `import_cases.py` and `generate.py`. The next CLI costs one `[clis.<name>]` row when its launch carries the message in one argument or on stdin: `model_flag` or `model_env` says where the launch names its model, and `stdin_flag` marks a launch whose message arrives on stdin.

## Getting tasks onto a machine

| Route | How | Result |
|---|---|---|
| `se push <folder>` | `cli/src/ge_cli/_push.py`: `unsafe_reasons` scans, `pack` builds the bundle, `upload` opens a session at `/uploads`, or `_upload_packed` posts to `/bundles` when the file list is too large for a session | Private draft tasks tied to no repository; [#1690](https://github.com/davidbzyk/general-environments/issues/1690) asks for the repository connection or a prompt. The scan opens each `repo.tar.gz`, so `--allow` clears the test fixtures it flags inside one |
| Import evals | Settings > Repositories, `repo_sources.py` and `repo_manifest.py` | One task per folder holding a `task.toml` under `generate.output`, and a benchmark ([repository imports](repo-imports.md)). The scan does not open archives, so `scan.allow` applies only to the task folder's own files |
| `harbor run` on beast | `/home/dave/HDD14TB/my-tasks/open-code-review-evals/evals`, jobs under `/mnt/HDD14TB/datasets/jobs/open-code-review/` | Local job folders only: the nop and oracle gates and the Haiku debug runs |

## The image

`environment/Dockerfile` has three stages:

| Stage | Base | Result |
|---|---|---|
| `codex` | `node:24.22.1-trixie-slim` | `@openai/codex@0.160.0` |
| `ocr` | `golang:1.26.10-trixie` | `/ocr`, built from the fork at the pinned commit |
| final | `python:3.13-slim` | git, ripgrep, ca-certificates, curl, Node, Codex, `ocr`; user `reviewer` (uid 1000); `/workspace/repo`, `/workspace/review`, `/opt/review-eval` |

Codex is baked in so Harbor's Codex agent fetches nothing behind the allowlist. Every other agent installs itself at trial start.

Per-case values (`launch.json`, `background.md`) are written to `steps/report/workdir/` and stay out of the image. BuildKit reuses a context file whose size and mtime match, so a commit SHA baked into the image could arrive from another case's earlier build.

## One trial, in Harbor's order

| Harbor step | What happens here |
|---|---|
| `_setup_agent_environment` | The agent container starts from the image |
| `_setup_agent` | The agent's install runs; Codex finds itself already present |
| `_upload_step_workdir` | `setup.sh`, `launch.json` and `background.md` reach `/workspace` |
| `_run_step_setup` | `setup.sh` deletes itself and runs `ocr_launch.py install` |
| `_run_step_agent` | Harbor launches the CLI with the stub; the wrapper turns that into `ocr review` |
| `_upload_agent_logs` | `/logs/agent` comes back, including `ocr-stderr.log` |
| `resolve_step_verifier_mode` | The step's verifier is `separate` |
| `_collect_step_artifacts` | `collect_ocr.py` runs as `reviewer`, and `/logs/artifacts` is copied out |
| `_record_container_state` | The state a later regrade starts from |
| `_stop_agent_environment` | The agent container stops before grading starts |
| `_run_step_verifier` | Harbor builds `steps/report/tests/` and runs `test.sh` |
| `_archive_step_outputs` | The step's files move under `steps/report/` |
| `_select_multi_step_reward` | Strategy `final`: the trial's reward is this step's |

## The launch swap

`ocr_launch.py install` looks on `PATH`, in `/usr/local/bin`, in each home's nvm folders and in `~/.local/bin` for every CLI named in `launch.json`. It renames each one to `<name>.real` and writes this in its place:

```sh
#!/bin/sh
# ocr-launch-wrapper
exec /usr/local/bin/python3 -I /opt/review-eval/ocr_launch.py run /usr/local/bin/codex.real "$@"
```

When a wrapper runs, `main()` looks for the marker in the arguments. If it is not there and the launch carries the row's `stdin_flag`, it reads stdin and looks there. A launch with no marker, such as a version check, runs the real CLI unchanged.

With the marker found, `review()` keeps everything Harbor put on the command line and replaces only the message:

| Variable | Value |
|---|---|
| `OCR_LLM_PROTOCOL` | `agent-cli` |
| `OCR_AGENT_CLI_COMMAND` | The launch with `{prompt}` where the message was and `</dev/null` after it, or `printf %s {prompt} \| <launch>` when the message arrived on stdin |
| `OCR_LLM_MODEL` | The value after `model_flag`, or the `model_env` variable, else `agent-cli` |
| `OCR_LLM_TIMEOUT` | `session_seconds`, 1500 |

It then runs this from `/workspace/repo`:

```sh
ocr review --from <base> --to <head> --audience agent --format json --timeout 30 \
  --background-file /workspace/background.md
```

Stdout goes to `/workspace/review/report.json` and stderr to `/logs/agent/ocr-stderr.log`. The wrapper returns OCR's exit code, so Harbor sees a failed review as a failed agent.

The model, flags and login all stay Harbor's, so the task never needs to know whether the agent is on a subscription or an API key.

## Inside `ocr review`

**Selection.** `selectFiles` calls `whyExcluded` on each changed file: binary files, built-in secret paths, user excludes, the extension allowlist and default-path patterns. It also drops deleted files and files too large for the token limit. On these cases the default filter skips Markdown and test files, as each task's `README.md` lists. One of ge-d04's six golden issues is in `infra/beast/runner-publications.md`, so OCR cannot find it.

**Grouping.** `groupDiffs` partitions the remaining files. Below `GroupingMinFiles` and `GroupingBundleLineThreshold`, `groupWithoutLLM` makes one group labelled `small change set`. Above them, `callGroupingLLM` spends one CLI session on the grouping.

**Sessions.** Every model call is a new process of the launch, so no session remembers another. Up to eight groups run at a time (`MaxConcurrency` defaults to 8).

| Phase | Function | When it runs | The prompt opens with |
|---|---|---|---|
| Grouping | `callGroupingLLM` | Once, above the grouping thresholds | "You are a file grouping assistant for code review." |
| Plan | `executeGroupPlanPhase` | Per group, skipped below the plan line thresholds | "You are an expert in code review task planning." |
| Review | Main task loop | Per group, once per round (`ReviewRounds()`, 1 to 3 by effort) | "You are a code review assistant." |
| Fact-check | `executeGroupReviewFilter` | After a review round that left comments to check | "You are a fact-checker for code review comments." |

The real ge-d07 run made eight sessions: one grouping, two plans, three reviews and two fact-checks. The real ge-d04 run made one review session and nothing else.

**One session.** `CompletionsWithCtx` in `agent_cli_client.go`:

1. Makes `.ocr-agent/<id>/` under the repository and writes `prompt.md`: OCR's own prompt, this group's material, and a "How to answer" section that names the result file. The ge-d04 prompt was 16,941 characters. Its line 178 reads "Favor precision over recall: only raise an issue when you are confident it is a real defect, and stay silent when the surrounding context is unclear".
2. Runs `bash -c <command>` with `{prompt}` set to `Read the file <prompt.md> and do exactly what it says.` and `{model}` shell-quoted.
3. Reads `result.json`, which must look like this:

```json
{"tool_calls": [
  {"name": "code_comment", "arguments": {"comments": [
    {"path": "infra/control-plane/dev/main_vm.tf", "start_line": 64, "end_line": 64,
     "severity": "high", "category": "bug", "content": "Title\n\nBody"}
  ]}},
  {"name": "task_done", "arguments": {"state": "DONE"}}
]}
```

`agentCLIResponse` adds `task_done` when the CLI left it out, because a session is one shot. No file means an error for that call, and the session's folder is removed either way.

OCR merges the comments and prints `{"status": "complete", "comments": [...]}`.

## From the report to findings

`[[steps.verifier.collect]]` runs `collect_ocr.py --out /workspace/review --artifacts /logs/artifacts --max-bytes 5000000` as `reviewer`. It writes `/logs/artifacts/findings.json` and a copy of the report.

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

`test.sh` runs `judge_prelude.sh` only when there are findings to grade, then `finish.py`. `finish.py` writes `/logs/verifier/reward.json`, for example `{"reward": 0.4625, "review": 0.4625, "format": 1.0, "findings": 5.0}`, and `reward-details.json`.

## What a 0 means

| Outcome | What happened | Where to look |
|---|---|---|
| Reward 0.0, `format` 0.0, `findings` 0 | No usable report: the CLI has no row and read the stub, or OCR wrote nothing valid | `steps/report/agent/`, `ocr-stderr.log` |
| Reward 0.0, `format` 1.0, `findings` 0 | The report was valid and held no comments, so no judge was called | The agent's sessions: its own reasoning for finding nothing |
| A nonzero reward below 1 | The judge graded the findings | `reward-details.json` |
| `NonZeroAgentExitCodeError` | The agent stage failed; the wrapper passes OCR's exit code to Harbor | `ocr-stderr.log`, `harbor.log` |
| `ApiRateLimitError` | The agent's provider refused for quota | `harbor.log` |
| `RewardFileNotFoundError` | The judge failed, so no reward was written. An exception, never a 0.0 | `steps/report/verifier/` |

## The CI path

Both callers use the same `agent_cli_client.go`, and it cannot tell them apart.

| | Eval | CI |
|---|---|---|
| Command | Taken from Harbor's launch | Written by hand in `open-code-review.yml` |
| Login | The run's | `CODEX_AUTH_JSON_B64` |
| Model and effort | The run's | `vars.OPEN_CODE_REVIEW_MODEL`, default `gpt-6-luna`; `vars.OPEN_CODE_REVIEW_EFFORT`, default `high` |
| Output | `report.json`, graded | OCR's own poster, commenting as `github-actions[bot]` |

## What is proven

As of 2026-11-09, on the current task versions:

- `nop` scores 0.0 on all four tasks. The oracle scores 1.0 on `ge-d04` and `ge-d07`, 0.925 on `ge-d04-llm-judge` and 0.85 on `ge-d07-llm-judge`.
- A real Haiku run through Harbor on beast, on API credits: `ge-d07-llm-judge` scored 0.4625 with 5 findings from 8 sessions. `ge-d04-llm-judge` scored 0.0 with no findings from 1 session of 26 seconds, and the agent reported "no defects that meet the precision bar".
- The CI job comments on real pull requests.

Not yet proven: a platform run of these versions, a subscription login through the wrapper, and a real Codex run through Harbor, whose wrapper path is tested only against a fake CLI.

The platform runs of 2026-11-08 used the first task version, where an agent followed OCR's delegate skill; `ocr_launch.py` did not exist yet. Of 163 trials planned, 38 were graded, all 0.0 with no findings, 105 failed and 20 were cancelled. They say nothing about any model.

## Known gaps

- **Only `codex` and `claude` have rows.** Antigravity, Grok and every other agent run their real CLI, read the stub and stop, so they score 0.0 with `format` 0.0. Each needs a `[clis.*]` row before it can run these tasks.
- **`se push` connects no repository** ([#1690](https://github.com/davidbzyk/general-environments/issues/1690)).
- **OCR's default filter is part of the test.** It stays as shipped, so a golden issue in a file it skips counts against OCR.

---
type: architecture
title: "The Open Code Review evals"
description: "How a Harbor trial runs Alibaba's Open Code Review on a real General Environments change: the private task repository, OCR's own `ocr review` driven call by call through the fork's agent-step protocol, one Harbor step per model call OCR's agents make, OCR's own report, the collect hook and the grader, and what each kind of 0 means."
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
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/datasets/harbor-task-shape.md"
depends_on: []
covers: []
---

# The Open Code Review evals

These evals grade Alibaba's Open Code Review (OCR) on the same pull requests the [code-review team](code-review-plugin.md) is graded on. Each trial runs OCR's own `ocr review` on the change. Every model call OCR's agents make is a Harbor step, answered by a fresh agent that Harbor starts, so any agent and model can be compared on one grader. OCR then writes its own report, which the team task's grader scores.

The tasks live in the private repository `davidbzyk/open-code-review-evals`, because they carry this repository's code and accepted findings, and they never go in a public repository or benchmark. The public fork `davidbzyk/open-code-review` holds only OCR and its additions.

![Open Code Review eval architecture](../diagrams/open-code-review-eval.png)

The drawing's source is [`open-code-review-eval.excalidraw`](../diagrams/open-code-review-eval.excalidraw). Open it at excalidraw.com to edit it. The drawing and this note were checked against `open-code-review-evals` at `2310f45` and the fork at `77f7005` on 2026-11-11.

## OCR's agents and their calls

OCR's `architecture.md` says "For every group, OCR fires a sub-agent", and `internal/agent/agent.go` starts one goroutine per file group, each running `executeGroupSubtask`. The groups come from one `GROUPING_TASK` model call once a change has 4 or more files; its prompt groups files that "belong to the same module/feature", never by kind of issue. Each group's agent then makes a fixed series of calls:

| Call | When | OCR's system prompt opens with |
|---|---|---|
| `plan_task` | A file has 50 or more changed lines, or 2 or more files have 100 or more | "You are an expert in code review task planning" |
| `main_task`, round 1 | Always | "## Role / You are a code review assistant" |
| `review_filter_task`, round 1 | The round left comments | "You are a fact-checker for code review comments." |
| `main_task` and `review_filter_task`, round 2 | Round 1 confirmed something; 2 rounds at `--effort medium` | As above, with the confirmed comments injected |

Per case:

| Case | Changed files | OCR's groups (agents) | Calls a task declares | Calls a perfect review makes |
|---|---|---|---|---|
| ge-d04 | 6 | 1 | 5 | 4 |
| ge-x599 | 55 | 11: 10 from the grouping call, the 13-file API group split by OCR's 10-file cap | 50 | 29 |

OCR reviews every changed file here, because every `ocr` call gets the evals' `generator/ocr-rule.json`, `{"include": ["**/*"]}`, OCR's documented `include` option. Out of the box OCR skips tests and Markdown. One ge-d04 golden issue is in `infra/beast/runner-publications.md`, so with the defaults no OCR run could find it and the oracle stopped at 0.9. The team's reviewers see every changed file, so OCR does too.

## Who starts whom

1. Harbor starts a fresh agent for each step, as it does for the team's reviewers.
2. Before the agent starts, the step's `setup.sh` runs `ocr_step.py prepare`, which runs the real `ocr review` under the fork's agent-step protocol (`OCR_LLM_PROTOCOL=agent-step`). OCR replays every call answered so far from `ocr-steps/call-NNN/result.json` and stops at the first call nobody answered, writing its messages to `prompt.md` and exiting 75.
3. If that call is this step's, `prepare` copies it to `/workspace/ocr-job.md` and the agent answers it in the file the job names. If it is a later step's call, OCR skipped this step's call: `prepare` deletes the call folder and exits 78, so Harbor starts no agent and the owning step asks the call again. An earlier step's call is an error.
4. The `report` step's setup runs `ocr_step.py finish`, which lets `ocr review` run to its end and keeps its JSON report. A collect hook converts it to the format the code-review grader reads, and a separate container grades it.

The agents do the reading and the judging, one call at a time. OCR decides which files are reviewed, how they are grouped, which calls happen, the prompts, and the final report. Where OCR's messages mention its context tools, the agent uses its own tools on `/workspace/repo`. The fork's agent-step client adds `task_done` to every answer, so one review call is one agent turn.

Two calls happen inside OCR's own bookkeeping rather than as an agent's turn: re-anchoring a comment whose quoted code no longer matches (`re_location_task`) and compressing a long conversation (`memory_compression_task`). `ocr_step.py` answers both empty, which is OCR's own fallback for a failed call: such a comment keeps line 0, OCR's mark for "location unknown".

## Where each part lives

| Part | Where | Notes |
|---|---|---|
| Task repository | `davidbzyk/open-code-review-evals`, private | Generator, inputs, the step driver and collect scripts, generated tasks |
| OCR | `davidbzyk/open-code-review` at `77f7005`, labelled `v1.13.6+agent-steps` | Upstream OCR plus the fork's `agent-step` and `agent-cli` protocols and `ocr delegate prompts` (fork PR 3) |
| Case inputs | `packages/plugins/code-review/evals/team-tasks/<case>{,-llm-judge}` in this repository | Copied by `import_cases.py`, never from the public `code_review` repository |
| Platform benchmark | "Alibab OCR Evals" `e567a349` | Holds the per-rule-section versions pushed on 2026-11-10 (ge-d04 v5, ge-d04-llm-judge v6, ge-x599 v2, ge-x599-llm-judge v2); this version is not pushed yet |
| Second CI reviewer | `.github/workflows/open-code-review.yml` | Uses the fork's action; see [the plugin note](code-review-plugin.md) |

## The fork's prompts command

`ocr delegate prompts [--effort E]` prints, as JSON, the system prompt `ocr review` sends with each kind of call, with effort and language applied the way `ocr review` applies them, and the number of review rounds. It calls no model. `internal/agent/system_prompts.go` builds the prompts and `TestSystemPromptsAreWhatEachAgentIsSent` compares each one with the system message OCR's code sends. The step instructions take OCR's prompts from this command, word for word. A copy of the template files would miss "Always respond in English.", which `ocr review` appends to the review and plan prompts at run time.

## The task repository

| Path | What it holds |
|---|---|
| `bundle.toml` | Cases (`ge-d04`, `ge-x599`), the `-llm-judge` suffix, the OCR fork, commit, label and effort, the Go image pin, and the source commit |
| `se.toml` | What the platform reads: `generate.output` (`evals`), `pipeline.digest_command`, and `scan.allow`, the paths whose credential findings do not refuse an import |
| `inputs/<case>/` | `repo.tar.gz` with the base and head commits, `grader/recall` and `grader/llm-judge`, `oracle.json`, `intent.md`, and the team task's `task.toml` files and Dockerfile; `review-plan.json` (the files OCR reviews), `ocr-agents.json` (the plan and review calls OCR's agents make, by group) and `ocr-grouping.json` (the recorded grouping answer) |
| `inputs/ocr-prompts.json` | `ocr delegate prompts` at the bundle's effort |
| `generator/import_cases.py` | Copies the inputs from a General Environments checkout and lists OCR's calls with a run of `ocr review` in which every call is answered "nothing", which calls no model. A case OCR groups with a model call stops the import and writes the request |
| `generator/answer_grouping.py` | Sends that request once to an Anthropic Messages endpoint and records the answer with the request's sha256; the import refuses a recorded answer whose request changed and drops one OCR no longer asks for |
| `generator/generate.py` | Writes every folder under `evals/`; `--digest` prints a digest of every input and every file baked into the tasks |
| `generator/ocr_step.py` | Every step's setup (`prepare`, `finish`), the call steps' check (`answered`) and the oracle (`oracle`); standard library only |
| `generator/collect_ocr.py` | The collect hook, standard library only |
| `generator/ocr-rule.json` | `{"include": ["**/*"]}`, passed to every `ocr` call |
| `tests/` | `test_generator`, `test_ocr_step` (against a stand-in `ocr`), `test_import_cases`, `test_conversion` |
| `evals/<case>[-llm-judge]/` | The generated tasks, committed |

The recorded groupings were answered by `claude-sonnet-5-5` through the SE gateway on 2026-11-11. Every trial replays them, because the groups decide which steps exist.

Each generated task has these files:

| File | Purpose |
|---|---|
| `task.toml` | One `[[steps]]` table per call (`g1-plan`, `g1-review-1`, `g1-filter-1`, `g1-review-2`, `g1-filter-2`, then the next group), then `report`; `multi_step_reward_strategy = "final"`, the agent user `reviewer`, the separate verifier on `report`, the collect hook, and `[metadata.harbor.lint]` naming the three lint rules it ignores and why |
| `instruction.md` | The overview a person reads. No agent is handed this text |
| `environment/` | `Dockerfile`, `repo.tar.gz`, and `review-eval/` with `ocr_step.py`, `collect_ocr.py` and `ocr-rule.json` |
| `steps/<call>/instruction.md` | OCR's system prompt for that kind of call, word for word, then where OCR wrote the call and the one file to change |
| `steps/<call>/workdir/setup.sh` | `ocr_step.py prepare --step <call>`; the first step's workdir also brings `background.md` (the intent), `ocr-agents.json` and, when OCR groups with a model, the recorded grouping as `ocr-steps/call-001/result.json` |
| `tests/test.sh` | The call steps' shared check: did this step's agent answer its call (1.0 also when OCR made none). It never reads the answer key |
| `solution/` | The oracle: `solve.sh` runs `ocr_step.py oracle`, and `report.json` holds the golden issues in OCR's comment format at the answer key's own severity |
| `steps/report/workdir/setup.sh` | `ocr_step.py finish` |
| `steps/report/tests/` | The grader, copied unchanged from the team task |

The next case costs one word in `cases`, then `import_cases.py`, a grouping answer when OCR asks for one, and `generate.py`; its steps come from OCR's own grouping and planning. The next agent or model is one launch target and no code.

## Getting tasks onto a machine

| Route | How | Result |
|---|---|---|
| `se push <folder>` | `cli/src/ge_cli/_push.py`: `unsafe_reasons` scans, `pack` builds the bundle, `upload` opens a session at `/uploads`, or `_upload_packed` posts to `/bundles` when the file list is too large for a session | Private draft tasks tied to no repository; [#1690](https://github.com/davidbzyk/general-environments/issues/1690) asks for the repository connection or a prompt. The scan opens each `repo.tar.gz`, so `--allow` with `se.toml`'s globs clears the test fixtures it flags inside one |
| Import evals | Settings > Repositories, `repo_sources.py` and `repo_manifest.py` | One task per folder holding a `task.toml` under `generate.output`, and a benchmark ([repository imports](repo-imports.md)). The scan does not open archives, so `scan.allow` applies only to the task folder's own files |
| `harbor run` on beast | `/home/dave/HDD14TB/my-tasks/open-code-review-evals/evals`, jobs under `/mnt/HDD14TB/datasets/jobs/open-code-review/` | Local job folders: the lint, nop and oracle gates. beast's Docker client is signed in to Docker Hub, and when that account's quota is spent by other builds the base-image lookups fail with 429; a `DOCKER_CONFIG` holding only the Artifact Registry helper makes these lookups anonymous |

## The image

`environment/Dockerfile` has three stages:

| Stage | Base | Result |
|---|---|---|
| `codex` | `node:24.22.1-trixie-slim` | `@openai/codex@0.160.0` |
| `ocr` | `golang:1.26.10-trixie` | `/ocr`, built from the fork at the pinned commit |
| final | `python:3.13-slim` | git, ripgrep, ca-certificates, curl, Node, Codex, `ocr`; user `reviewer` (uid 1000); `/workspace/repo`, `/workspace/review`, `/opt/review-eval` |

Codex is baked in so Harbor's Codex agent downloads nothing through the network allowlist. Every other agent installs itself at trial start. No skill is installed: the steps carry OCR's prompts themselves.

Per-case values (the commits, the intent, the step list and the grouping answer) are in the step folders and stay out of the image. BuildKit reuses a context file whose size and mtime match, so a commit SHA baked into the image could arrive from another case's earlier build.

## One trial, in Harbor's order

| Harbor step | What happens here |
|---|---|
| `_setup_agent_environment` | The agent container starts from the image |
| `_setup_agent` | The agent's install runs; Codex's install finds it already in the image |
| `_upload_step_workdir`, per step | The step's `setup.sh` reaches `/workspace`; the first step also brings the case's inputs |
| `_run_step_setup` | `setup.sh` deletes itself and runs `ocr_step.py`: exit 0 with this step's call in `ocr-job.md`, or 78 when OCR makes no such call (`StepResult.agent_skipped`, no agent). Any other failure stops the trial with no reward |
| `_run_step_agent` | Harbor starts a fresh agent with the step's instruction |
| `_upload_agent_logs` | `/logs/agent` comes back for this step |
| `resolve_step_verifier_mode` | Call steps are `shared`, `report` is `separate` |
| `_collect_step_artifacts` | On `report`, `collect_ocr.py` runs as `reviewer`; `/logs/artifacts` is copied out |
| `_record_container_state` | The state a later regrade starts from |
| `_stop_agent_environment` | On `report`, the agent container stops before grading starts |
| `_run_step_verifier` | Call steps run `tests/test.sh`, skipped ones included. `report` builds `steps/report/tests/` and runs its `test.sh` |
| `_archive_step_outputs` | Each step's files move under `steps/<name>/` |
| `_select_multi_step_reward` | Strategy `final`: the trial's reward is `report`'s |

## One call, one Harbor step

A review step's instruction for ge-d04, shortened where `...` appears:

```text
## Role
You are a code review assistant ...
... OCR's system prompt for a review call, word for word, ending with:
Always respond in English.

---

This step is Open Code Review's reviewer (review round 1) for file group 1 of 1: `infra/beast/runner-publications.md`, ...
`ocr review` started you for this one model call and wrote the call to /workspace/ocr-job.md: its messages to you,
then how to answer and the one file your answer goes to. Read that whole file and do what it says.

The repository is /workspace/repo, checked out at the change's head `53b9b816...` (base `9a2717bb...`).
Where OCR's messages mention its context tools, use your own tools to read and search the code
there. Change no file except the answer file.
```

The job file holds OCR's messages for that call (`## system`, `## user`) and how to answer: `{"content": ...}` or `{"tool_calls": [...]}` with OCR's tools (`code_comment`, `task_done`, `approve_all_comments`), written to the `RESULT_FILE` it names. The next step's setup replays the answer when it runs `ocr review` again.

## The report step

No agent runs in `report`. `ocr_step.py finish` deletes any `report.json` already on disk, answers the bookkeeping calls, lets `ocr review` run to its end, and keeps its `--format json` output in `/workspace/review/report.json`. A call no agent answered takes OCR's own failed-call path, and the report still comes out. If `ocr` crashes there is no report at all, so a file an agent wrote can never reach the grader.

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

`test.sh` runs `judge_prelude.sh` only when there are findings to grade, then `finish.py`. `finish.py` writes `/logs/verifier/reward.json`, for example `{"reward": 1.0, "recall": 1.0, "format": 1.0, "findings": 6.0}`, and `reward-details.json`.

## What a 0 means

| Outcome | What happened | Where to look |
|---|---|---|
| Reward 0.0, `format` 0.0, `findings` 0 | No usable report: `ocr` crashed in the report step | `harbor.log`, `steps/report/` |
| Reward 0.0, `format` 1.0, `findings` 0 | OCR's report held no comments, so no judge was called: its reviews found nothing, or their calls went unanswered and OCR took its failed-call path | The review steps' `agent/` folders, the `report.json` artifact |
| A call step's reward 0.0 | That step's agent wrote no readable answer; OCR treats the call as failed and the run goes on | That step's `agent/` folder |
| A nonzero reward below 1 | The judge graded the findings | `reward-details.json` |
| `NonZeroAgentExitCodeError` | The agent in one step failed, and Harbor stops the remaining steps | That step's `agent/` folder, `harbor.log` |
| A step's `setup.sh` exited 1 | `ocr` crashed, or OCR made a call the task has no step for (the grouping or OCR's pin changed without a new import) | `harbor.log` |
| `ApiRateLimitError` | The agent's provider refused for quota | `harbor.log` |
| `RewardFileNotFoundError` | The judge failed, so no reward was written. An exception, never a 0.0 | `steps/report/verifier/` |

## The CI path

The CI review has no Harbor to start agents, so it runs `ocr review` under the fork's `agent-cli` protocol, where OCR starts the CLI for each model call.

| | Eval | CI |
|---|---|---|
| What reviews | `ocr review`, `agent-step`, `agent_step_client.go`: each call is a Harbor step | `ocr review`, `agent-cli`, `agent_cli_client.go` |
| Who starts the agents | Harbor, one step per call | OCR, one process per call, with a command written in `open-code-review.yml` |
| Login | The run's | `CODEX_AUTH_JSON_B64` |
| Model and effort | The run's | `vars.OPEN_CODE_REVIEW_MODEL`, default `gpt-6-luna`; `vars.OPEN_CODE_REVIEW_EFFORT`, default `high` |
| Output | `report.json`, graded | OCR's own poster, commenting as `github-actions[bot]` |

## What is proven

As of 2026-11-11, on this version, run on beast with the LLM-judge forms graded by `claude-code` on `claude-haiku-5-5` through the SE gateway, as the app grades:

- `harbor lint` (Harbor 0.25.0) exits 0 on all four tasks, and `--select ALL` reports only the three rules each `task.toml` ignores; `agent-image-test-leak` is clean.
- `nop` scores 0.0 on all four.
- `oracle` scores 1.0 on ge-d04 (6 of 6 golden issues) and ge-x599 (9 of 9), and 0.9625 on both LLM-judge forms. The judge loses one point on `severity_and_fixes` where it disagrees with severities the answer key gives, such as a missing docstring at P2; the review team's own oracle scored 0.85 on ge-d04-llm-judge.
- The oracle makes only the calls OCR asks for: 4 of 5 on ge-d04 and 29 of 50 on ge-x599.
- 66 unit tests pass in the evals repository, and the fork's `go test` passes.
- The CI job comments on real pull requests.

Not yet proven: any real agent on this version. Real trials run one at a time, and `harbor analyze` then reads the first one's trajectory.

Earlier versions, none of which measured OCR itself: the first followed OCR's delegate skill with one step per file group and no role (of 163 trials planned, 38 graded, all 0.0, 105 failed, 20 cancelled); the second wrapped known CLIs and let OCR start them; the third made each model call a step whose instruction gave no role (146 platform trials, all 0); the fourth gave the review team's seven-role structure one reviewer per section of OCR's rules (2026-11-10).

## Known gaps

- **No real agent has run this version.**
- **A large change is many steps.** ge-x599 declares 50 call steps for its 11 OCR agents; each step that runs starts a fresh agent.
- **The grouping is one model's answer.** Another model answering OCR's grouping call could group the files differently, which would change the steps; each case replays the recorded answer.
- **Bookkeeping calls are answered empty.** A comment whose quoted code no longer matches keeps line 0 instead of being re-anchored by a model.
- **`se push` connects no repository** ([#1690](https://github.com/davidbzyk/general-environments/issues/1690)).

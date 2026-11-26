---
type: architecture
title: "The Open Code Review evals"
description: "How a Harbor trial runs Alibaba's Open Code Review on a real General Environments change: a grouping agent, one reviewer agent per file group it makes, then a report step, each agent a fresh session; the generator in the public fork, the tasks for this repository's changes in a private copy of it, the collect hook, the grader, and what a 0 means."
resource: "packages/plugins/code-review/evals/team-tasks/ge-d04/task.toml"
status: draft
tags: [code-review, open-code-review, evals, multi-step, rewardkit]
sources:
  - resource: "https://github.com/davidbzyk/open-code-review-private"
  - resource: "packages/plugins/code-review/evals/team-tasks/ge-d04/task.toml"
  - resource: "packages/ge-core/src/ge_core/repo_manifest.py"
  - resource: ".github/workflows/open-code-review.yml"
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

These evals grade Alibaba's Open Code Review (OCR) on the same pull requests the [code-review team](code-review-plugin.md) is graded on, so one benchmark compares models on reviews with known answers. OCR reviews a change in three stages: it groups the changed files, a sub-agent reviews each group, and the comments are checked and reported. A trial runs those stages as Harbor steps. Each step that starts an agent gives it a fresh session with its own trajectory, a step with no work for an agent starts none, and only the last step is scored.

None of it is in this repository. The generator, OCR's skills and a small public set built from the public `code_review` cases live in the public fork `davidbzyk/open-code-review`. The tasks for this repository's changes live in `davidbzyk/open-code-review-private`, a private copy of that fork, because each one carries a snapshot of this repository; they never go to the public fork. This repository supplies the cases: the generator reads the code-review team tasks here at a pinned commit.

![Open Code Review eval architecture](../diagrams/open-code-review-eval.png)

The drawing's source is [`open-code-review-eval.excalidraw`](../diagrams/open-code-review-eval.excalidraw). Open it at excalidraw.com to edit it. The drawing and this note were checked against the fork at `2e3e7e4` on 2026-11-11, and again on 2026-11-26 against the public fork at `6d30fbb785` and the private copy at `83d58ed2c7`. The trial figures below are from 2026-11-11 and were not re-run.

## The steps

| Step | Who | Its `setup.sh` runs first | The agent then |
|---|---|---|---|
| `grouping` | The grouping agent | `ocr delegate group`, which writes `grouping-request.md`: the request `ocr review` sends its grouping model | Answers the request in `grouping.json` |
| `group-01` | A reviewer | `ocr delegate group --apply grouping.json`, which writes `groups.json` and one slice per reviewer under `groups/` | Reviews the files of group 01 with OCR's `open-code-review-delegate` skill and writes `comments.01.json` |
| `group-02` … `group-NN` | A reviewer each | A check that its group exists | The same, for its own group |
| `report` | The report step | `ocr delegate merge`, which writes `merged.json` and removes any `report.json` already there | Checks each merged comment against the code, drops the ones that do not hold, and writes `report.json` |

Each instruction is the message the fork's `open-code-review-orchestrator` skill sends that sub-agent, and each setup command is the command that skill runs between them. The generator lifts both from the skill, and a test in the fork holds every committed instruction equal to the skill's text. The generator turns each sub-agent that skill starts into one Harbor step, as the team evals' generator does with the `review-orchestrator` skill.

## Who decides the number of groups

The grouping agent decides, during the trial. Harbor fixes a task's steps before the trial starts, so a task declares one reviewer step per changed file, which is the most groups any grouping can make. A reviewer step whose group does not exist exits its `setup.sh` with 78, and Harbor records the step without starting an agent (`StepResult.agent_skipped`, the fork patch `step-setup-no-agent-work` in the [Harbor fork chain](harbor-fork-chain.md)).

| Situation | What happens |
|---|---|
| The grouping agent answers with K groups | `ocr delegate group --apply` applies OCR's own guards (a group over 10 files is split, a repeated or unknown file index is dropped, an unassigned file gets its own group), K or more reviewer steps start an agent, and the rest start none |
| The answer is missing or is not the JSON the request asks for | Every file gets its own group and `groups.json` records why in `fallback`. This is what `ocr review` does when its grouping call fails |
| The change has under 4 reviewable files | OCR groups it without a model, so the `grouping` step itself starts no agent |
| A setup script fails for any other reason | The trial stops as an error. A failure is never reported as a skipped step |

`ocr delegate group` calls the same `groupDiffs` function `ocr review` calls, with a stand-in where the model sits, so the request, the thresholds and the guards are OCR's own and cannot drift from it (`internal/agent/delegate_grouping.go` in the fork).

OCR reviews every changed file here, because the two `ocr delegate group` calls, which choose the files, and each reviewer's `ocr delegate rule` call get `ocr-rule.json`, `{"include": ["**/*"]}`. `ocr delegate merge` takes no rule. Out of the box OCR skips tests and Markdown, and one ge-d04 known issue is in a Markdown file.

## Where each part lives

| Part | Where | Notes |
|---|---|---|
| OCR's commands and skills | `davidbzyk/open-code-review` (public): `cmd/opencodereview/delegate_group_cmd.go`, `internal/delegate/groups.go`, `skills/open-code-review-orchestrator`, `skills/open-code-review-delegate` | Fork PR 4. Nothing is ever pushed or proposed to `alibaba/open-code-review` |
| The generator | The fork's `evals/generator/` (`generate.py`, `collect_ocr.py`, `bundle.toml`) | Fork PR 5. Standard library only, plus git and Go |
| The cases | `evals/cases.toml` in each repository | One row per case. A `ge-*` row names a team task under `packages/plugins/code-review/evals/team-tasks/` in this repository at the commit `[sources.general_environments]` pins |
| The tasks for this repository's changes | `davidbzyk/open-code-review-private` (private): `evals/tasks/ge-*{,-llm-judge}/` | Generated, committed, never edited by hand |
| The public tasks | The fork's `evals/tasks/vo-*{,-llm-judge}/` | Built from the public `code_review` cases |
| The manifest | `evals/se.toml` in each repository | What the app reads when that repository is connected; an import reads only the task folders under `evals/tasks` ([repository imports](repo-imports.md)) |
| Second CI reviewer | `.github/workflows/open-code-review.yml` | A separate use of OCR; see "The CI path" below |

## A case

A case is a published team task, and the generator reads everything from its folder:

| Taken from the team task | Used as |
|---|---|
| `environment/repo.tar.gz` (a repository of two commits, base and head) | The task's snapshot, byte for byte |
| `steps/validator/tests/` | The `report` step's grader, byte for byte |
| `steps/*/solution/findings.*.json` | The oracle's comments, in OCR's comment format |
| The line "What the change is meant to do: …" in a reviewer instruction | The same line in every reviewer and report instruction |
| The Dockerfile's own stages, the agent user, network lists, timeouts and resources | The same values in the task |

So OCR and the review team are scored by the same judge on the same criteria. A case whose team task has an `-llm-judge` twin gets one too.

| Case | Changed files | Steps declared | Known issues |
|---|---|---|---|
| ge-d04 | 6 | 8 | 6 |
| ge-d07 | 8 | 10 | 4 |
| ge-x599 | 55 | 57 | 9 |

The next case is a row in the private copy's `evals/cases.toml` and a run of `python3 evals/generator/generate.py` there; a team task that changed here reaches the evals only when that pinned commit is moved, so the evals grade against the team task as it was at the pin. The next agent or model is a launch target and no code.

## A task's files

| File | Purpose |
|---|---|
| `task.toml` | The steps in order, `multi_step_reward_strategy = "final"`, the agent user `reviewer`, the separate verifier and collect hook on `report`, and `metadata.ocr_commit`, the fork commit `ocr` is built from |
| `instruction.md` | The overview a person reads. No agent is handed this text |
| `environment/` | `Dockerfile`, `repo.tar.gz`, OCR's two skills, `collect_ocr.py` and `ocr-rule.json` |
| `steps/<step>/instruction.md` | The orchestrator skill's message for that sub-agent, with the refs, paths and intent filled in |
| `steps/<step>/workdir/setup.sh` | The orchestrator's command for that point, then the step's own check |
| `steps/<step>/tests/test.sh` | The shared check of a grouping or reviewer step: did it write its file. It never reads the answer key |
| `steps/<step>/solution/` | The oracle: one group of every file, each reviewer writes the known issues in its own files, and the report keeps them all |
| `steps/report/tests/` | The grader, copied unchanged from the team task |

## The image

`environment/Dockerfile` is the team task's image with one stage added in front:

| Stage | Base | Result |
|---|---|---|
| `ocr` | `golang:1.27.3-trixie`, pinned by digest | `ocr`, built from the fork at `metadata.ocr_commit`: the newest fork commit that touched `cmd/`, `internal/`, `go.mod` or `go.sum` |
| `codex` and final | The team task's own stages | git, ripgrep, Node, Codex, user `reviewer`, `/workspace/repo`, `/workspace/review`, the skills at `/opt/review-skills`, the collect script and rule file at `/opt/review-eval` |

The build reaches `github.com` for the fork commit, and `proxy.golang.org` and `sum.golang.org` for Go modules, whose zips the proxy serves from `storage.googleapis.com`; `metadata.ge.build_network` lists all four, from `build_hosts` in the fork's `evals/generator/bundle.toml`.

## One trial, in Harbor's order

| Harbor step | What happens here |
|---|---|
| `_run_step_setup` | `setup.sh` deletes itself and runs its command as `reviewer`: exit 0, or 78 when the step has no agent work. Any other exit stops the trial with no reward |
| `_run_step_agent` | Harbor starts a fresh agent with the step's instruction, unless the step was skipped |
| `resolve_step_verifier_mode` | `grouping` and the reviewer steps are `shared`, `report` is `separate` |
| `_collect_step_artifacts` | On `report`, `collect_ocr.py` runs as `reviewer` and `/logs/artifacts` is copied out |
| `_run_step_verifier` | Grouping and reviewer steps run `tests/test.sh`, skipped ones included. `report` builds `steps/report/tests/` and runs its `test.sh` |
| `_select_multi_step_reward` | Strategy `final`: the trial's reward is `report`'s |

## From the report to findings

`[[steps.verifier.collect]]` runs `collect_ocr.py --out /workspace/review --artifacts /logs/artifacts --max-bytes 5000000`. It writes `findings.json`, a copy of the report as `ocr-report.json`, and copies of `grouping.json`, `groups.json` and `merged.json` so a trial can be read without its container.

| OCR field | Finding field | Rule |
|---|---|---|
| `path` | `file` | |
| `start_line` | `line_start` | |
| `end_line` | `line_end` | Falls back to `start_line` |
| `severity` | `severity` | `critical` and `high` become `high`; `medium` and `low` stay; anything else is `low` |
| `content`, first non-empty line | `title` | Cut at 120 characters |
| `content` | `body` | Whole |

The grader is the team task's, described in [the plugin note](code-review-plugin.md): the recall form scores one weighted criterion per known issue, and the LLM-judge form rates the review on four scales.

## Rules that change what a result shows

Harbor and the task enforce these, so they hold on every lane.

| Rule | Effect on what a user sees |
|---|---|
| Only `report` is scored | A reviewer step's own reward (1.0 when it wrote its file) never enters the trial's reward |
| A reviewer step with no group starts no agent | The step shows reward 1.0 with `skipped` 1.0, no trajectory and no cost |
| A missing, linked, oversized or unreadable `report.json` writes no findings file | The trial scores 0.0 with the grader's note `no findings file`, not an error |
| `report`'s setup removes any `report.json` already in the folder | A report an earlier step wrote is never graded |
| A report with no comments | Scores 0.0 with `findings` 0 and no judge call |

## What a 0 means

| Outcome | What happened | Where to look |
|---|---|---|
| Reward 0.0, `format` 0.0, `findings` 0 | The report step wrote no usable `report.json` | `steps/report/agent/` |
| Reward 0.0, `format` 1.0, `findings` 0 | The report held no comments: the reviewers found nothing, or the report step dropped everything | `merged.json` and `ocr-report.json` in the report step's artifacts |
| A grouping or reviewer step's reward 0.0 | That step's agent wrote no readable file. A missing grouping answer becomes one group per file; a missing comments file is listed under `unfinished` in `merged.json`, and the run goes on | That step's `agent/` folder |
| A nonzero reward below 1 | The judge graded the findings | `reward-details.json` |
| A step's `setup.sh` exited 1 | `ocr` failed, or an earlier step's file is missing | `trial.log` |
| `RewardFileNotFoundError` | The judge failed, so no reward was written. An exception, never a 0.0 | `steps/report/verifier/` |

## The CI path

`.github/workflows/open-code-review.yml` is a separate use of OCR: it runs `ocr review` on this repository's pull requests under the fork's `agent-cli` protocol, pinned to the fork's `agent-cli-protocol` branch, and `packages/plugins/open-code-review/action.yml` runs the same steps for other repositories (2026-11-18). The evals do not use that protocol, that branch, the workflow or the action. [The plugin note](code-review-plugin.md) describes them.

## What is proven

Run on beast on 2026-11-11 with Harbor at `44da4a2e` (harbor-patches#89, the oracle fix these gates found, inside the repository's pin since #1766), in Docker, the judge being `claude-code` on `claude-haiku-5-5` through the SE gateway:

| Task | Do-nothing agent | Oracle | Agents the oracle run started |
|---|---|---|---|
| ge-d04 | 0.0 | 1.0 (6 of 6 known issues) | 3 of 8 steps |
| ge-d04-llm-judge | 0.0 | 0.9625 | 3 of 8 |
| ge-d07 | 0.0 | 1.0 (4 of 4) | 3 of 10 |
| ge-d07-llm-judge | 0.0 | 0.8875 | 3 of 10 |
| ge-x599 | 0.0 | 1.0 (9 of 9) | 8 of 57 |
| ge-x599-llm-judge | 0.0 | 0.9625 | 8 of 57 |

- The do-nothing agent writes no grouping answer, so every file gets its own group and every declared step starts an agent: 8, 10 and 57.
- The oracle answers with one group of every file. OCR's 10-file guard splits ge-x599's 55 files into groups of 10, 10, 10, 10, 10 and 5, so six reviewers run and 49 reviewer steps start no agent.
- An LLM-judge twin rates the review on four scales, so the oracle's score there is a rating and stays under 1.0.
- One real trial: ge-d04 with `claude-code` on `claude-haiku-5-5` at medium effort finished in 8 minutes with no error. The grouping agent put all six files in one group, so three steps left a trajectory (`grouping` 5 steps, `group-01` 13, `report` 7) and five reviewer steps started no agent. The reviewer raised 4 comments, the report step kept 4, and the judge scored recall 0.5: 3 of 6 known issues, weight 5 of 10.
- A second real trial: ge-x599 with `claude-code` on `claude-haiku-5-5` finished in 39 minutes with no error. The grouping agent split the 55 files into 12 groups of 3 to 6 files, so 14 steps left a trajectory and 43 reviewer steps started no agent. The reviewers raised 16 comments, the report step kept 16, and the judge scored recall 0.3: 3 of 9 known issues, weight 3 of 10.
- The fork's tests pass: `go test ./...` and 17 generator tests, which include a simulated trial with an oracle, a do-nothing agent, a three-group answer and a planted report. The private copy's six `ge-*` tasks were compared byte for byte with the ones gated and trialed above before those left this repository.

Not yet proven: a trial on the platform. The local runs built the image with Docker's own network; the platform builds it under `metadata.ge.build_network`, which the first platform trial tests.

## Known gaps

- **The public fork's tasks need this platform's Harbor.** Exit 78 is read only by the Harbor fork. On stock Harbor that exit is a failed setup, so a trial stops at the first reviewer step with no group.
- **A large change declares many steps.** ge-x599 declares 57. Only the steps with a group start an agent, and each skipped step still records its artifacts and runs its check.
- **The group count is the grouping model's answer.** Two models can split one change differently, so their trials can have different numbers of reviewer trajectories. The score still comes from one report against one answer key.
- **Two real trials so far**, both with one model.

## Earlier versions

Four earlier versions ran `ocr review` itself inside the trial and shaped the Harbor steps around its calls; the last made every model call OCR makes a Harbor step and replayed a recorded grouping. None had one step per sub-agent, as the team evals do, and this version replaces them all. Their tasks live in the private repository `davidbzyk/open-code-review-evals` and the platform benchmark "Alibab OCR Evals" (`e567a349`), which are no longer generated from anything here.

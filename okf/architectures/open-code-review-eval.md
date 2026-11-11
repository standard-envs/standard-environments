---
type: architecture
title: "The Open Code Review evals"
description: "How a Harbor trial runs Alibaba's Open Code Review on a real General Environments change: the private task repository, the fork that splits OCR's rules by section, one Harbor step and one fresh agent per rule section, the report step, the collect hook and the grader, and what each kind of 0 means."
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

These evals grade Alibaba's Open Code Review (OCR) on the same pull requests the [code-review team](code-review-plugin.md) is graded on. Each trial runs OCR's delegate skill and `ocr` CLI inside a Harbor task with one reviewer per section of OCR's own rules for the change's files, then a report step. Like the team's reviewers, every agent is its own Harbor step started by Harbor, so any agent and model can be compared on one grader.

The tasks live in the private repository `davidbzyk/open-code-review-evals`, because they carry this repository's code and accepted findings, and they never go in a public repository or benchmark. The public fork `davidbzyk/open-code-review` holds only OCR and its additions.

![Open Code Review eval architecture](../diagrams/open-code-review-eval.png)

The drawing's source is [`open-code-review-eval.excalidraw`](../diagrams/open-code-review-eval.excalidraw). Open it at excalidraw.com to edit it. The drawing and this note were checked against `open-code-review-evals` at `4aab0ba` and the fork at `38c3a06` on 2026-11-10.

## Why one step per rule section

Until 2026-11-10 every OCR model call was its own Harbor step, and all 146 platform trials of those tasks scored 0. OCR's first call hands one "code review assistant" the whole change and every rule at once. An Antigravity and a Luna trial both reported no issues on ge-d04 at that call, Luna after reading the code behind the top known issue. The team tasks score because each reviewer is told what it is ("You are the `security` reviewer") and given one checklist. The tasks now give OCR that shape with OCR's own checklists.

## Who starts whom

1. `import_cases.py` asks the pinned fork which rule sections each case's files have. There is no default list: ge-d04's three files hold 11 sections (six from the Terraform rule, five from `default.md` for `startup.sh`), ge-x599's 36 files hold 23.
2. Harbor starts a fresh agent for each section's step, as it does for the team's reviewers. The step's instruction is the team's launch message with OCR's skill and role: "Use the open-code-review-delegate skill. You are the `Hardcoded Secrets and Credentials` reviewer."
3. The agent runs `ocr delegate rule --section '<section>' <files>` for its rules, reviews those files against them only, and writes `comments.<step>.json`.
4. The `report` step's `setup.sh` runs `ocr delegate preview` and merges every reviewer's file. Its agent does the skill's Step 6 and writes `report.json`. A collect hook converts it to the format the code-review grader reads, and a separate container grades it.

The agents do the reading and the judging. OCR decides which files get reviewed, which rule sections each file has, and the rule text each reviewer gets.

## Where each part lives

| Part | Where | Notes |
|---|---|---|
| Task repository | `davidbzyk/open-code-review-evals`, private | Generator, inputs, the merge and collect scripts, generated tasks |
| OCR with the section filter | `davidbzyk/open-code-review` at `38c3a06`, labelled `v1.13.6+role-sections` | `internal/delegate/sections.go`; the delegate skill's "Multi-step Runs". The commit builds on the fork's `agent-step` and `agent-cli` protocols, which the CI uses |
| Case inputs | `packages/plugins/code-review/evals/team-tasks/<case>{,-llm-judge}` in this repository | Copied by `import_cases.py`, never from the public `code_review` repository |
| Platform benchmark | "Alibab OCR Evals" `e567a349` | Holds the four tasks at their latest pushed versions: ge-d04 v5, ge-d04-llm-judge v6, ge-x599 v2, ge-x599-llm-judge v2 (2026-11-10) |
| Second CI reviewer | `.github/workflows/open-code-review.yml` | Uses the fork's action; see [the plugin note](code-review-plugin.md) |

## The fork's sections

OCR's rules are 63 Markdown files in `internal/config/rules/rule_docs/`. Most split into `####` sections, Kotlin's into `###`, Nushell's into `##`, and seven have no heading. `sections.go` makes each heading at the shallowest level that occurs at least twice into a section holding the text under it, or uses a rule's only heading. A title or preamble above them is shared text, a heading inside a code fence is code, and a rule with no heading is one section named `General`.

| Command | Result |
|---|---|
| `ocr delegate rule --format json <files>` | Each rule group now lists its `sections` |
| `ocr delegate rule --section '<heading>' <files>` | Each group's shared text and that section; groups without it are left out. A section no file has is an error naming the sections there are |

## The task repository

| Path | What it holds |
|---|---|
| `bundle.toml` | Cases (`ge-d04`, `ge-x599`), the `-llm-judge` suffix, the OCR release, fork commit and label, the Go image pin, and the source commit |
| `se.toml` | What the platform reads: `generate.output` (`evals`), `pipeline.digest_command`, and `scan.allow`, the paths whose credential findings do not refuse an import |
| `inputs/<case>/` | `repo.tar.gz` with the base and head commits, `grader/recall` and `grader/llm-judge`, `oracle.json`, `review-plan.json` (files, rule groups and each group's sections), `intent.md`, and the team task's `task.toml` files and Dockerfile |
| `generator/import_cases.py` | Copies the inputs from a General Environments checkout and records OCR's plan with a build of the pinned fork's `ocr delegate`, which calls no model |
| `generator/generate.py` | Writes every folder under `evals/`; `--digest` prints a digest that changes whenever the generated output changes |
| `generator/merge_comments.py` | The report step's setup: merges the reviewers' files, standard library only |
| `generator/collect_ocr.py` | The collect hook, standard library only |
| `tests/` | `test_generator`, `test_merge_comments`, `test_conversion` |
| `evals/<case>[-llm-judge]/` | The generated tasks, committed |

Each generated task has these files:

| File | Purpose |
|---|---|
| `task.toml` | One `[[steps]]` table per rule section (the heading as a slug, such as `hardcoded-secrets-and-credentials`), then `report`; `multi_step_reward_strategy = "final"`, the agent user `reviewer`, `skills_dir = "/opt/review-skills"`, the separate verifier on `report`, the collect hook, and `[metadata.harbor.lint]` naming the three lint rules it ignores and why |
| `instruction.md` | The overview a person reads, listing each reviewer step. No agent is handed this text |
| `environment/` | `Dockerfile`, `repo.tar.gz`, and `review-eval/` with the merge and collect scripts |
| `steps/<section>/instruction.md` | The launch message: skill, role, refs, the `ocr delegate rule --section` command, the output file, the reading rules, the intent |
| `steps/<section>/tests/test.sh` | Checks that this reviewer wrote a comments document; it never reads the answer key |
| `steps/<section>/solution/` | The oracle: the first reviewer holds every golden issue in OCR's comment format, the others an empty document |
| `steps/report/instruction.md` | Step 6 over `merged.json`, written to `report.json` |
| `steps/report/workdir/setup.sh` | `ocr delegate preview`, then `merge_comments.py` |
| `steps/report/solution/solve.sh` | Keeps every merged comment |
| `steps/report/tests/` | The grader, copied unchanged from the team task |

The next case costs one word in `cases`, then `import_cases.py` and `generate.py`; its steps come from its files' rules. The next agent or model is one launch target and no code.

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
| `ocr` | `golang:1.26.10-trixie` | `/ocr`, built from the fork at the pinned commit, and the fork checkout at `/src` |
| final | `python:3.13-slim` | git, ripgrep, ca-certificates, curl, Node, Codex, `ocr`; the delegate skill from the same checkout at `/opt/review-skills/open-code-review-delegate`; user `reviewer` (uid 1000); `/workspace/repo`, `/workspace/review`, `/opt/review-eval` |

Codex is baked in so Harbor's Codex agent downloads nothing through the network allowlist. Every other agent installs itself at trial start, and Harbor copies `skills_dir` into its skills folder.

Per-case values (the commits and files in each instruction and `setup.sh`) are in the step folders and stay out of the image. BuildKit reuses a context file whose size and mtime match, so a commit SHA baked into the image could arrive from another case's earlier build.

## One trial, in Harbor's order

| Harbor step | What happens here |
|---|---|
| `_setup_agent_environment` | The agent container starts from the image |
| `_setup_agent` | The agent's install runs; Codex's install finds it already in the image |
| `_upload_step_workdir`, per step | Only `report` has a workdir: its `setup.sh` reaches `/workspace` |
| `_run_step_setup` | On `report`: `setup.sh` deletes itself, runs `ocr delegate preview` and `merge_comments.py`. A failure stops the trial with no reward |
| `_run_step_agent` | Harbor starts a fresh agent with the step's instruction |
| `_upload_agent_logs` | `/logs/agent` comes back for this step |
| `resolve_step_verifier_mode` | Reviewer steps are `shared`, `report` is `separate` |
| `_collect_step_artifacts` | On `report`, `collect_ocr.py` runs as `reviewer`; `/logs/artifacts` is copied out |
| `_record_container_state` | The state a later regrade starts from |
| `_stop_agent_environment` | On `report`, the agent container stops before grading starts |
| `_run_step_verifier` | Reviewer steps run their `tests/test.sh`. `report` builds `steps/report/tests/` and runs its `test.sh` |
| `_archive_step_outputs` | Each step's files move under `steps/<name>/` |
| `_select_multi_step_reward` | Strategy `final`: the trial's reward is `report`'s |

## One rule section, one Harbor step

A reviewer step's instruction for ge-d04, without its canary line and shortened where `...` appears:

```text
The skills are installed in: /opt/review-skills
Use the open-code-review-delegate skill. You are the `Hardcoded Secrets and Credentials` reviewer.
Review the change between git refs 9a2717bbe... and 53b9b816... in the repository in /workspace/repo.
Your rules come from this command, run in /workspace/repo: `ocr delegate rule --format json --from 9a2717bbe... --to 53b9b816... --section 'Hardcoded Secrets and Credentials' infra/control-plane/dev/main_vm.tf infra/control-plane/dev/tests/main_vm.tftest.hcl`. Review the files it returns against those rules only.
Write your findings to /workspace/review/comments.hardcoded-secrets-and-credentials.json. Write no other file and do not edit the repository.
Before anything else, print your skill file on its own, ... and read it to its last line.
It is long. If the output says it was truncated ..., print the missing lines by line range ...
Then read the change one file at a time, each in a command of its own. ...
What the change is meant to do: Install runner trust from Secret Manager before VM activation.
```

The skill's "Multi-step Runs" part tells the section reviewer to skip OCR's Step 1, review only against its section, and write `{"comments": [...], "files": [...]}` in OCR's comment format (`path`, `content`, `start_line`, `end_line`, `category`, `severity`). Each reviewer gets OCR's rule text unchanged, preamble included; the Terraform rule's preamble says "Favor precision over recall".

`merge_comments.py` tags each comment with its `reviewer` step and writes `merged.json`: the comments, the files each reviewer marked, OCR's `reviewable_files` from the preview, and the reviewers that wrote nothing readable (`unfinished`). The report agent checks each comment against the code, merges duplicates, drops false positives, and writes `report.json`.

## From the report to findings

`[[steps.verifier.collect]]` runs `collect_ocr.py --out /workspace/review --artifacts /logs/artifacts --max-bytes 5000000` as `reviewer`. It writes `/logs/artifacts/findings.json`, a copy of the report and a copy of `merged.json`, so a run shows what the reviewers found before Step 6.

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
| Reward 0.0, `format` 0.0, `findings` 0 | No usable report: the report agent wrote nothing valid | `steps/report/agent/`, `merged.json` in the artifacts |
| Reward 0.0, `format` 1.0, `findings` 0 | The report was valid and held no comments, so no judge was called | `merged.json`: did any reviewer comment, and which did the report drop? |
| A reviewer step's reward 0.0 | That reviewer wrote no comments document; it is listed under `unfinished` and the run goes on | That step's `agent/` folder |
| A nonzero reward below 1 | The judge graded the findings | `reward-details.json` |
| `NonZeroAgentExitCodeError` | The agent in one step failed, and Harbor stops the remaining steps | That step's `agent/` folder, `harbor.log` |
| `Step 'report' setup.sh exited` | `ocr delegate preview` or the merge failed | `harbor.log` |
| `ApiRateLimitError` | The agent's provider refused for quota | `harbor.log` |
| `RewardFileNotFoundError` | The judge failed, so no reward was written. An exception, never a 0.0 | `steps/report/verifier/` |

## The CI path

The CI review has no Harbor to start agents, so it runs `ocr review` under the fork's `agent-cli` protocol, where OCR starts the CLI for each model call.

| | Eval | CI |
|---|---|---|
| What reviews | One agent per rule section with the delegate skill, then a report step | `ocr review`'s own loop, `agent-cli`, `agent_cli_client.go` |
| Who starts the agents | Harbor, one step per section | OCR, one process per call, with a command written in `open-code-review.yml` |
| Login | The run's | `CODEX_AUTH_JSON_B64` |
| Model and effort | The run's | `vars.OPEN_CODE_REVIEW_MODEL`, default `gpt-6-luna`; `vars.OPEN_CODE_REVIEW_EFFORT`, default `high` |
| Output | `report.json`, graded | OCR's own poster, commenting as `github-actions[bot]` |

## What is proven

As of 2026-11-10, on the per-section task versions:

- The fork's section parser, filter and CLI flag, the generator, the merge and the conversion have unit tests that pass.
- `harbor lint` (Harbor 0.25.0) exits 0 on all four tasks, with the three ignored rules named in each `task.toml`.
- `nop` scores 0.0 on every step of all four tasks: 12 steps on ge-d04, 24 on ge-x599.
- `oracle` on ge-d04 scores 1.0 (recall 1.0, six findings) under a Codex Luna judge. On ge-d04-llm-judge it scores 0.7875 with `known_issues` 5 of 5; the same golden scored 0.7875 and 0.925 on earlier days and the team task's own oracle 0.85, so the spread comes from the judge, not the task.
- `oracle` on ge-x599 scores 1.0 (nine findings), and 0.925 on ge-x599-llm-judge.
- The CI job comments on real pull requests.

Not yet proven: any real agent on these versions. Real trials run one at a time, and `harbor analyze` then reads the first one's trajectory.

Earlier versions: the first followed OCR's delegate skill with one step per file group and no role (of 163 trials planned, 38 graded, all 0.0, 105 failed, 20 cancelled); the second wrapped known CLIs and let OCR start them; the third made each model call a step (146 platform trials, all 0).

## Known gaps

- **No real agent has run these versions.**
- **Many steps on a large change.** ge-x599 has 23 reviewer steps; each starts a fresh agent and reads its skill.
- **`se push` connects no repository** ([#1690](https://github.com/davidbzyk/general-environments/issues/1690)).
- **OCR's default filter is part of the test.** It stays as shipped, so a golden issue in a file it skips (ge-d04's `runner-publications.md`) counts against OCR.

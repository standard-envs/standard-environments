---
type: architecture
title: "The code-review plugin and its evals"
description: "The review team general-environments runs on its own pull requests (a GitHub Action over seven Codex reviewers and a validator), and the multi-step Harbor evals that measure it."
status: draft
tags: [code-review, ci, evals, multi-step, rewardkit]
sources:
  - resource: "packages/plugins/code-review/README.md"
  - resource: "packages/plugins/code-review/ACTION.md"
  - resource: ".github/workflows/code-review.yml"
  - resource: ".github/workflows/code-review-base-change.yml"
  - resource: ".github/workflows/open-code-review.yml"
verified:
  by: "claude/code-review-eval-builder"
  at: "2026-10-12T12:17:00Z"
  method: "Team tasks only (2026-10-12): read against add_case.publish, which copies evals/team-tasks/<slug> alone; test_a_public_repositorys_case_is_copied_as_its_team_task_only leaves a stale evals/tasks folder uncopied. Add-case (2026-10-12): the adding-a-case bullet read against generator/add_case.py (mine, write, publish), sources.toml and the skill; test_add_case.py writes pull request 720 again and reproduces cases/ge-d02 byte for byte, and publish refuses a GE or private source. Snapshot exclusions (2026-10-12): generator/exclude.txt is covered and required; read against snapshot.build_case_repo, which drops its globs from every new case. Covers narrowed to code (2026-10-12, PR 851): the covers list now matches the coverage policy's required code paths, so a .md prompt template maps to no note; test_okf_requires_the_code_review_plugins_code_but_not_its_prompts failed with the wider covers and passes. New note (2026-10-12). Each section was read against the files it names. The CI section was checked against code-review.yml, code-review-base-change.yml, action.yml and run-review.sh, and the live behaviour of PRs 837 and 842 (a body edit during a review leaves the review running and the `review` check showing its real result). The team section was checked against src/plugin/skills and review_core/aggregator (validate.VALIDATED_SEVERITIES, pipeline.finalize and unvalidated); review rounds on PR 847 corrected the validator and reviewer-independence sentences, the reviewer-step check (read against the generator's reviewer check script) and dropped the case count. The evals section was checked against generator/generate.py, generator/rubric/finish.py, evals/team-tasks/ge-d02/task.toml, se.toml and tests/test_generator.py. The GCP Batch sentence was checked against PR 840's graded-in-place path. .gitattributes line 15 was read for the linguist-generated mark."
  status: pass
stale_after: "2027-04-01"
related:
  - "okf/architectures/prompt-workspaces.md"
  - "okf/architectures/repo-sources.md"
  - "okf/architectures/two-vm-gcp-batch.md"
  - "okf/schemas/ctrf-test-results.md"
depends_on: []
# Code only, the same paths okf/coverage-policy.json requires. The prompts (skills and .md templates)
# and the generated evals are left out on purpose: a prompt edit (often from the Prompts tab) changes
# no architecture, and covering them would make every prompt edit need an OKF update.
covers:
  - "packages/plugins/code-review/action.yml"
  - "packages/plugins/code-review/run-review.sh"
  - "packages/plugins/code-review/se.toml"
  - "packages/plugins/code-review/src/review_core/**/*.py"
  - "packages/plugins/code-review/src/review_core/**/*.toml"
  - "packages/plugins/code-review/src/review_core/**/*.json"
  - "packages/plugins/code-review/generator/*.py"
  - "packages/plugins/code-review/generator/*.toml"
  - "packages/plugins/code-review/generator/exclude.txt"
  - "packages/plugins/code-review/generator/rubric/*.py"
  - "packages/plugins/code-review/generator/rubric/*.sh"
  - "packages/plugins/code-review/generator/team/*.py"
  - ".github/workflows/code-review.yml"
  - ".github/workflows/code-review-base-change.yml"
  - ".github/workflows/open-code-review.yml"
---

`packages/plugins/code-review` is the pull-request review general-environments runs on itself, and the evals that measure that review. The workflow runs this folder as its action, so a pull request that edits a prompt here is reviewed by the edited prompt. General-environments maintains this copy. `davidbzyk/code_review` (public) and `code_review_private` are where it started, and changes there are ported here by hand.

## The review team

Nine skills in `src/plugin/skills/` make up the team:

- An orchestrator starts seven reviewers in parallel: security, tests, correctness, architecture, code quality, compliance and language. Each reviewer writes `findings.<reviewer>.json`.
- The orchestrator gives every reviewer the same fixed message and adds nothing else, so the message never passes on what another reviewer found. That is a prompt rule, not isolation: the reviewers share the checkout and the findings folder, so one could read a file a peer already wrote. Guidance meant for the reviewers belongs in their skills or in that message, not in the orchestrator's own text.
- `review_core/aggregator` (`aggregate.py first-pass` and `finalize`) gates the findings (path, quote, confidence floor) and keeps every one that passes. Findings on overlapping lines are grouped, never merged. Each lists the other reviewers there in `also_raised_by`, and `dropped.duplicate` is always 0. A verdict id is the finding's fingerprint, lines and reviewer, so the validator judges two reviewers' findings on one quote separately. Until 2026-10-27 only one finding per place was kept; on the V9 round, 18 of the 59 findings that rule dropped described a different problem, and 5 trials lost credit for a known issue.
- The validator skill checks only P0 and P1 findings (`VALIDATED_SEVERITIES` in `aggregator/validate.py`). `finalize` drops the ones it declines and keeps every other finding. A P0 or P1 left without an upheld verdict (no `validation.json`, a broken one, or a skipped finding) stays in and marks the run partial.

## How a pull request is reviewed (CI)

- **Triggers.** `.github/workflows/code-review.yml` runs on `opened`, `synchronize`, `reopened` and `ready_for_review`.
- **What is skipped.** Drafts, forks and Dependabot are skipped by the job's `if:`. Forks and Dependabot get no secrets anyway. Alert triage's `bot/` branches are skipped too (2026-11-08): the reviewer holds secrets while reading the PR's text, and that text can come from an alert.
- **Concurrency.** The `review` job has a job-level concurrency group, `code-review-<pr>`, so a newer push cancels the older review.
- **Base-branch changes.** `.github/workflows/code-review-base-change.yml` is the only workflow that listens for `edited`. Its `rereview` job calls `code-review.yml` (`workflow_call`, `secrets: inherit`) only when `github.event.changes.base` is set, for example when Graphite moves a stacked PR onto main. A title or body edit therefore skips only `rereview`. It can't cancel a running review (PR 837) or post a skipped `review` check over the real one (PR 842).
- **Running the review.** The job checks out the PR head without persisting the token. `action.yml` installs the pinned Codex CLI and runs `run-review.sh`, which:
  - copies the tool outside the checkout;
  - reviews the files changed since the merge base, skipping files `.gitattributes` marks `linguist-generated` or `linguist-vendored` (read from the base), so the generated evals are never reviewed;
  - runs the team with the GitHub token removed from its environment. When the agent exits non-zero, the log adds `agent said:` lines: the `error` and `turn.failed` messages from the run's `events.jsonl`, or else the last five lines of its `stderr.txt`. Every form of the run's credentials that the poster's guard knows (the login files and `OPENAI_API_KEY`, as is, reversed, hex and base64) is blanked first, then any 40-character token-shaped run, and each line is cut to 300 characters; a line the guard still flags (a credential split by spaces or backslashes) is withheld whole;
  - posts one review with inline comments, plus a summary comment that is updated on every push, through `review_core.ci.github`. That step refuses to post text containing the Codex login, the API key or the token.
- **Findings at one place.** Findings on overlapping lines share one inline comment, a section each, anchored at the most severe one's lines. Each section's hidden marker names the finding's fingerprint and reviewer. A later push leaves out a finding whose reviewer already posted on that quote; a marker from before 2026-10-27, which names no reviewer, leaves out every finding on that quote. `review_core.ci.history` reads each section back as its own finding for the next review.
- **Signing in.** `CODE_REVIEW_AUTH` (a repository variable) picks how Codex signs in: the ChatGPT subscription (the `CODEX_AUTH_JSON_B64` secret) or an API key (`OPENAI_API_KEY`).
- **Model and effort.** This repository reviews with `gpt-6-luna` at `xhigh`, chosen by the principal on 2026-10-19 from the code-review benchmark runs on this repository's own PRs. `code-review.yml` passes them to the action, and the repository variables `CODE_REVIEW_MODEL` and `CODE_REVIEW_EFFORT` override them without a code change. The action's own defaults (`gpt-6-luna`, `high`) stay as they are for other repositories.

## A second reviewer: Open Code Review

`.github/workflows/open-code-review.yml` runs Alibaba's Open Code Review (OCR) beside this team so the two can be compared. It is separate from this plugin and shares none of its code.

- **When it runs.** Only when the repository variable `OPEN_CODE_REVIEW_ENABLED` is `true`, on `opened`, `synchronize`, `reopened` and `ready_for_review`, with the same skips as `code-review.yml`. Unlike that reviewer, it does not rerun when a PR changes its base branch.
- **What it runs.** OCR's own GitHub Action from the `davidbzyk/open-code-review` fork, pinned by commit. The fork adds an `agent-cli` protocol: each model call is one headless session of the CLI named in `OCR_AGENT_CLI_COMMAND`, and that session reads the code with its own tools. Today that CLI is Codex at the version this workflow pins, on this plugin's own `CODEX_AUTH_JSON_B64` login, so both reviewers draw on one account's limits. The model comes from `OPEN_CODE_REVIEW_MODEL` (default `gpt-6-luna`) and its reasoning effort from `OPEN_CODE_REVIEW_EFFORT` (default `high`).
- **Posting.** OCR posts through its own poster, with its own summary comment, so neither reviewer edits the other's comments. `review_core.ci.github` is not involved.
- **What a session can reach.** A session runs with the `codex-ci` row's flags: it writes only inside the checkout and the runner's temp directories (`/tmp` and `$TMPDIR`, which `-s workspace-write` includes), gets no account apps, and its commands have no network. Upstream's action keeps PR files out of the working tree. On `agent-cli` the action removes the job token the checkout persisted, then checks out the PR head, because the session reads files from there. The job's `if:` admits only branches in this repository, whose authors already have write access.

## The evals

`evals/team-tasks/<case>/` holds one multi-step Harbor task per case under `generator/cases/`. Each case is a general-environments PR with accepted review comments (`generator/cases/<slug>/golden.json`).

- **Steps.** Each task has seven reviewer steps (each a fresh agent session given the orchestrator's message) and then a validator step. `multi_step_reward_strategy = "final"`, so the trial's reward is the validator step's.
- **Reviewer steps.** Each step's check runs in the agent's container (task-level `[verifier]` is `shared`) and reads `findings.<reviewer>.json` where the reviewer wrote it, so no container starts per step. Harbor regrades these shared steps from the container state it records before each verifier; a trial from before that record existed (9936ea3f) keeps their recorded verdicts and regrades only the validator (harbor-patches #37, 2026-10-18). From 2026-10-15 (#958) until this was reverted the same day, every reviewer check ran in its own separate container fed by a collect hook; that started seven extra containers per trial and is no longer needed for regrade. The checks only confirm that the reviewer wrote a JSON object with a `findings` list. The entries are not validated there, so a step can score 1.0 on output the aggregator later rejects. The step rewards don't count toward the trial's reward, which is the validator step's.
- **Validator step.** It has a separate verifier, built from `steps/validator/tests/`, so the rubric never exists in the agent's container. Its `finish.py` runs Reward Kit with one binary judge criterion per golden issue, and the weighted mean is the recall reward.
- **What is graded.** `generate.case_rows` builds the case repository (the published `repo.tar.gz`, else a fresh snapshot) and grades a golden comment only when its file is in the base or head commit, since the snapshot strips `generator/exclude.txt` paths and no reviewer can see those (2026-10-15: ge-d02 g04 and g06, ge-x632 g02 and g06, ge-x766 g07). Reading the frozen repository rather than today's `exclude.txt` keeps a later exclusion edit from moving a published case's criteria. A comment with `same_as` (one id or a list) folds into each issue it repeats and the higher severity weight is kept; with one target its text is added to that criterion, with several none is, so each criterion still names one defect (ge-d04, ge-d07, ge-d11, ge-x540, ge-x766). A `same_as` that names no graded issue is refused. The ten cases went from 62 criteria to 48. `REWARDKIT_JUDGE` and `REWARDKIT_MODEL` pick the judge, which should come from a different model family than the reviewers.
- **Rules file.** `generator/snapshot.py` strips the repository's own `CLAUDE.md` and `AGENTS.md` (`exclude.txt`) and commits `generator/project-rules.md` into both commits as `CODING_STANDARDS.md`, the file the compliance skill reads as its criteria. Until 2026-10-19 it was `PROJECT_RULES.md`, which no reviewer looks for, so the compliance reviewer audited every GE case against no rules. The ten archives were rebuilt from history with the new name; the rebuild otherwise reproduces each frozen commit exactly (ge-d04 rebuilt with the old name gave the same base and head ids). `test_the_compliance_reviewer_looks_for_the_rules_file_every_case_ships` keeps the two names together.
- **Grader image judge CLIs and architectures.** The grader image bakes each judge CLI (claude-code, codex, agy) at its row in `ge_core/pinned_clis.toml` (`JUDGE_CLIS` in `generate.py`), the version Harbor's verifier holds every CLI judge to. The grader's network reaches only the judge endpoints, so the grader cannot download a newer CLI itself. Since the Harbor pin moved to `a60b4927` (2026-11-09), a grader whose baked CLI is older gets the pinned one from the runner: Harbor fetches the digest-checked artifact on the runner, copies it into the grader and runs the check again. The trial still fails with `judge_cli_stale` when the runner cannot fetch or copy that artifact. From the 2026-11-04 Harbor pin move until 2026-11-05, `generator/bundle.toml` pinned claude-code 2.1.285 and agy 1.2.14 against the platform's 2.1.296 and 1.4.2. `bundle.toml` keeps only the agent image's Codex. `test_every_committed_grader_bakes_its_judge_clis_at_the_platform_pin` reads every committed grader of the three eval sets, so a pin move that leaves them unregenerated fails there. `generate.py` writes `vendor/install_agy.py` from agy's `linux-*` artifacts, one build per architecture (`x86_64`, `arm64`) with its sha256, and the script picks the build for the machine it runs on, so the image builds on an x86 Batch VM and on an arm64 local Docker. Until 2026-10-14 it always installed the x64 build, and on arm64 `agy --version` failed the build, so the validator step was never graded. `build_hosts` includes GitHub's release download hosts for this reason. The grader image's `ENV` line (`UPDATE_OFF_ENV`) holds every judge CLI's update switch from the `[update_off]` table in `ge_core/pinned_clis.toml`, so no judge replaces its own binary mid-grade. Until 2026-10-25 it set `AGY_CLI_DISABLE_AUTO_UPDATE=1`, which agy ignores.
- **Base images.** `[images]` in `generator/bundle.toml` pins `python:3.13-slim` and `node:24.22.1-trixie-slim` by digest, and the agent and grader images copy Node from the node stage, so both run Node 24.22.1. The node pin follows `.nvmrc` (`CLAUDE.md` Dependencies rule 4, held by `test_every_node_pin_follows_nvmrc`); until 2026-10-25 it was `node:22-slim`, Node 22.23.3, which the Brotli RCE (CVE-2026-111497) affects. The grader installs uv with pip at the `uv` row of the same file, 0.13.5 since 2026-10-26 (was 0.12.18, which still trusted the compromised eMudhra keys); `test_every_uv_pin_is_one_version_at_the_floor` holds it with every other uv pin.
- **Grader output.** `finish.py` writes Reward Kit's `reward-details.json` unwrapped, in the shape `okf/schemas/ctrf-test-results.md` documents, so the platform lists each criterion. When no judge ran (no findings file, or an empty list), it writes `{"recall": {"score": 0, "criteria": [], "note": …}}` (PR 841).
- **Where they run.** On GCP Batch these tasks run as one phase, graded on the agent VM, as every multi-step task does there (PR 840, `okf/architectures/two-vm-gcp-batch.md`); a recorded trial is regraded afterwards as a grader phase.
- **Adding a case.** The `code-review-eval-builder` skill (`.claude/skills/code-review-eval-builder/`) runs `generator/add_case.py`. That script calls code_review_private's miner (`targets.pr_cases`, the one copy of the mining code) to keep a reviewed PR's accepted findings. After the owner confirms the list, it writes the case to every repository that should hold it: here (`generator/cases/<slug>/`, byte for byte as the committed cases), the private registry and rubric bundle, and the public repository only for a public source, where `add_case.publish` copies the case's team task (the evals are team tasks only; no single-agent task is generated or published). It refuses general-environments and any repository GitHub reports as private. `generator/sources.toml` lists the source repositories, one row each.
- **LLM-judge copies.** Each case listed in `[llm_judge]` of `generator/bundle.toml` also gets `evals/team-tasks/<case>-llm-judge/`: the same steps, with a grader that rates the whole review on four weighted 1-5 scales (known_issues 0.30, finding_validity 0.25, severity_and_fixes 0.15, economic_value 0.30; the weights must sum to 1). Its rubric folder is `review/`, so the score is `review`, not `recall`. `finish.py` copies `tests/workspace/` (`known_issues.json` and `repo.tar.gz`, unpacked as `repo/`) beside the findings, so the judge reads the known issues and the code. The prompt is `generator/rubric/llm_judge_prompt.md`. An oracle trial of `ge-x632-llm-judge` with a Luna judge scored 0.925 (2026-10-15).
- **Oracle.** `generate.oracle_lane` places each golden issue on its own first non-blank line, or the change's first line when those lines are blank. Two issues on one line (ge-d11 pr-703-g02 and g05, ge-x666 pr-666-g03 and g04) are both kept and both reach the grader; until 2026-10-27 the second was moved to a free line.
- **Regenerating.** The tasks are generated and never edited by hand. `python3 packages/plugins/code-review/generator/generate.py` rewrites all of them from the skills and the case folders, and a second run changes nothing. `tests/test_generator.py::test_the_committed_evals_match_a_fresh_regeneration` fails when the committed tasks differ from a fresh run, so a prompt edit that skipped regeneration is red before it is pushed.
- **What the platform reads.** `se.toml` names three things:
  - the generate command and its output folder;
  - the pipeline digest, which moves when the plugin, `review_core` or the generator changes;
  - the prompt folders. `[prompts].mirrors` makes the Prompts tab write an edited skill into every task's baked copy too (`okf/architectures/prompt-workspaces.md`).

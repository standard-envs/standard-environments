---
type: architecture
title: "The alert-triage plugin"
description: "How an alert email becomes a triaged, optionally fixed and pull-requested change: the two agent roles, the trusted steps that hold every credential, and what each part may touch."
resource: "packages/plugins/alert-triage/plugin.toml"
status: draft
tags: [alert-triage, plugins, security, langgraph]
sources:
  - resource: "packages/plugins/alert-triage/plugin.toml"
  - resource: "packages/plugins/alert-triage/src/step/opening.py"
  - resource: "packages/plugins/alert-triage/src/step/closing.py"
  - resource: "packages/plugins/alert-triage/src/step/ending.py"
  - resource: "packages/plugins/alert-triage/src/step/patch.py"
  - resource: "packages/plugins/alert-triage/src/step/git.py"
  - resource: "packages/plugins/alert-triage/src/step/slack.py"
  - resource: "packages/plugins/alert-triage/src/graph/alert_triage/triage_run.py"
  - resource: "packages/plugins/alert-triage/src/graph/policy/complexity.toml"
  - resource: "infra/control-plane/dev/alert_triage.tf"
  - resource: "images/plugin-run/Dockerfile"
related:
  - "okf/architectures/run-analysis-plugin.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/runbooks/worker-loop.md"
depends_on: []
covers:
  - "packages/plugins/alert-triage/plugin.toml"
  - "packages/plugins/alert-triage/src/step/*.py"
  - "packages/plugins/alert-triage/src/graph/*.py"
  - "packages/plugins/alert-triage/src/graph/alert_triage/**/*.py"
  - "packages/plugins/alert-triage/src/graph/policy/complexity.toml"
  - "packages/plugins/alert-triage/src/graph/targets/*.toml"
  - "packages/plugins/alert-triage/src/config/settings.toml"
  - "infra/control-plane/dev/alert_triage.tf"
  - "images/plugin-run/Dockerfile"
---

# The alert-triage plugin

Alert triage reads an alert email (Aikido, Google Cloud), decides whether it is real, and for a real one proposes a change as a pull request that a person approves. It moved here from the standalone deep-alert-triage bot, which ran the same graph on Cloud Run with its own listener, store and Postgres checkpointer. In the app it is an ordinary one-shot plugin (`run-analysis-plugin.md`): the intake starts a run per email, two roles do the agent work, and two trusted steps do everything that needs a credential. The plugin stays Off until an admin sets it up. The repository it works on is the `target` in `src/config/settings.toml`, a row under `src/graph/targets/`: `general-environments` since 2026-11-10, after the first runs went to the `ge-smoke-target` copy.

![One alert from email to pull request, across the trust boundary](../diagrams/alert-triage.png)

The drawing's source is [`alert-triage.excalidraw`](../diagrams/alert-triage.excalidraw). Open it at excalidraw.com to edit it.

## The parts

- **Intake** (`src/intake/`): Gmail notice to verified `event.json`, at most one run per issue ("One issue, one run" below; `run-analysis-plugin.md`, "Runs a trigger starts").
- **`before`** (trusted, in the job, outside every sandbox): reads the GitHub App key from Secret Manager, clones the target read-only into the step's work folder, posts the opening Slack message, and returns files per role.
- **`triage`** (role, LangGraph, no write token): a deep agent reads the alert, the clone and, with short-lived read tokens, GitHub, Cloud Monitoring and Cloud Logging. It writes `SUMMARY.md` and `decision.json`. For a level the policy gives to the fixer it also edits its clone and writes `patch.diff` and `outcome.json`; for a level the policy gives to the executor it writes `executor-prompt.md`.
- **`executor`** (role, Claude Code, no tokens): runs only if triage wrote `executor-prompt.md` (the `prompt_file` rule in `run-analysis-plugin.md`, "Roles"). It carries out the plan in its own copy of the clone and writes `validation.json`, `outcome.json` and `patch.diff`.
- **`after`** (trusted): re-derives the route from `decision.json`, applies the patch to its own clone, pushes it, opens the pull request, labels the email and updates Slack.

A clone in `before` and the push in `after` each use a token minted moments earlier, and GitHub once answered such a clone "Repository not found" while runs either side cloned (2026-11-09). So `step/git.py` tries a command that gets that answer again after 2 and then 5 seconds; any other git error, or a third not-found, fails the step as before.

The graph is the `src/graph` include folder (`langgraph.json` names `make_graph`), so the `langgraph` harness is offered for `triage` only. `executor` allows `claude-code` only. The library under `src/graph/alert_triage/` uses relative imports so the same files load in the sandbox and, through `ge_core.plugin_trigger.load_plugin_function`, in the job.

## Who holds what

| Part | GitHub | Google | Slack and Gmail | Write access |
| --- | --- | --- | --- | --- |
| `before`, `after` | App key in Secret Manager; a read token minted in `before`, a write token minted in `after` | The job's own account | Bot token and Gmail secrets, read by the job's account | `after` only |
| `triage` | a one-hour read token, in a run file the graph reads and deletes | a one-hour token of `alert-triage-reader` (monitoring and logging read) | none | none |
| `executor` | none | none | none | none |

The write token is minted in `after` and never enters a HOME, an environment or a file a role can read. `before` keeps its own tokens the same way (`run-analysis-plugin.md`, "A trusted step").

## What `after` trusts

Nothing an agent wrote is run, and nothing from the target repository is run.

- **Reports** are read only through `RoleOutcome.report_file`, which returns a plain file inside the role's report folder.
- **The route** is derived again from `decision.json` and `policy/complexity.toml`, not taken from what a role says it did. A verdict other than `real` changes nothing; level 5 routes to the executor (`needs_you` was removed from it in this PR).
- **The patch** is untrusted bytes. `apply_patch` checks out a fresh branch of the clone, applies the patch with `git apply --index` and reads the paths git staged: it refuses `.git/`, a path outside the repository, and the target's `protected_paths`: `.github/workflows/` and `packages/plugins/code-review/`, the code a same-repository pull request's secret-bearing workflows run from its own head before anyone approves it. The repository's `code-review.yml` also skips `bot/` branches, because that reviewer holds secrets while reading the PR's text; the PR-side review apps still read a bot PR. An alert about one of those files ends as `triage/needs-you`. It commits with the target's identity and `--no-verify`.
- **No hook runs.** Every git call in `after` sets `core.hooksPath=/dev/null` and `core.fsmonitor=false`, reads no system or user config, and works in the clone `before` made, which no role ever held (each role gets a copy). The push goes from a clean bare repository, with the token only in that one command's environment.
- **The grader advises and never stops a run** (principal, 2026-11-09). It can send the agent back up to three times, but whatever it says, or if it errors, a `real` decision goes on to its actor, and every verdict is kept in `grades.json`. Every alert is `real` unless a pull request or merged change already covers it (`duplicate`, `already_fixed`), and code holds that claim to proof (`triage/proof.py`): `duplicate` needs an open pull request naming this alert, `already_fixed` a merged one naming this alert or a scan with no vulnerable copy of every package it names, each named in the email itself, and without that proof `decision.json` is rewritten as `real` and the plan is told to fix the alert, and a `real` alert placed at L0 is raised to the first level that acts. Google's `[RESOLVED` emails start no run (`ignored_subjects` in `senders.toml`). The triage agent cannot write the files that make something act (`executor-prompt.md`, `grades.json`, `outcome.json`, `patch.diff`); only code does.
- **The gate result** (the target's pre-push hook, run by the actor in its sandbox) is the actor's own report, when a target names a hook. The pull request body says so; `after` does not rerun it. Both targets name none today (`pre_push_hook = ""`, 2026-11-08): the repository's gate needs Postgres, Node and pnpm, which the plugin image lacks, so a bot pull request says no gate ran and is checked by its review bots and the person who approves it.

## How a run ends

| Label on the email | When | Pull request |
| --- | --- | --- |
| `triage/pr` | a verdict `real` (one placed at the no-action level is raised to the first level that acts), a routed actor finished, the patch applied and pushed | opened ready (not a draft) |
| `triage/no-action` | a proven verdict other than `real`, an alert that already has an open pull request, or an email that starts no run ("One issue, one run") | none |
| `triage/needs-you` | a run that could not finish: triage or the routed actor did not run or wrote no report, no decision, no outcome, no change or no patch, the gate failed, the executor rejected the plan or recorded no verdict on it, the patch was refused, or the push failed | none |

A crash in `after` still labels the email and updates Slack, then fails the run.

Slack is notifications only. `before` posts one message per run to the channel in `src/config/settings.toml`; `after` updates it with the verdict, level, summary, the pull request or reason, and a link to the run. Text is masked and escaped so an alert's words cannot mention or link. A Slack failure is logged masked and never fails the run or loses the pull request (`src/step/slack.py`, with the bot token read from `alert-triage-slack-bot-token`).

## One issue, one run

Alerts repeat: Google gives each firing a new incident id, and Aikido sends an open issue again. So a run belongs to an issue, `aikido:<issue id>` from the email's link or `gcp:` plus the subject after its `[ALERT - ...]` tag, which names the policy and where it fired (`issue_pattern` in `senders.toml`). The intake gets the log, the latest run of each issue (`plugin_events.load_issue_records`), and `record.no_run_reason` decides each email in code:

| The log says | The email |
| --- | --- |
| nothing yet | starts a run |
| a run is in progress, or another email in this batch names the issue | is labeled `triage/no-action` |
| the last run ended `triage/no-action` with no pull request (a clean scan) | Aikido: is labeled `triage/no-action`. Google Cloud: starts a run once a day, since a policy can fire again |
| its pull request, opened or found as covering the alert, is open | is labeled `triage/no-action` |
| its pull request merged | Aikido: is labeled `triage/no-action`. Google Cloud: starts a run, since a policy firing after its fix merged is a new problem (`merged_is_handled`) |
| its pull request closed unmerged | starts a run |
| the last run failed or recorded no outcome, or GitHub cannot say what its pull request is | starts a run once a day (`RETRY_AFTER`, chosen 2026-11-09 after two policies started 62 failing runs), and is labeled until then |

A recorded pull request is looked up on the repository its URL names, so records kept from an earlier target are still read correctly after `target` changes. An email that started the issue's latest run is skipped and not labeled when it is read again. A refused launch can leave the cursor behind it, and launching it would only return its old run, so a fresh email about the issue starts the retry instead.

A retry's `event.json` carries `history`, how the last attempt ended, and the agent reads it as part of the alert. `after` returns the label, pull request, reason and verdict, stored as `analysis_events.outcome`. Runs from before the log have an issue (the migration fills it) and no outcome, so they count as failed.

## Infrastructure

`infra/control-plane/dev/alert_triage.tf` grants the plugin job's account `secretAccessor` on four secrets, by name: `alert-triage-github-app`, `alert-triage-gmail-oauth-client`, `alert-triage-gmail-refresh-token` and `alert-triage-slack-bot-token`. The secrets are created outside Terraform. It also creates `alert-triage-reader` with `roles/monitoring.viewer` and `roles/logging.viewer` and lets only the job's account mint its tokens. This is the first Terraform grant of a Secret Manager role to the job's account; `test_plugin_run_access.py` allows a secret grant to the job's account only as a per-secret accessor binding in this file, for names starting `alert-triage-`, and fails on any other. `test_infra_names.py` ties the names the code reads to the names Terraform grants.

`infra/control-plane/dev/plugin_trigger.tf` also lets the worker's account read `alert-triage-github-app`, which the intake uses to mint a read token and look up a recorded pull request's state. It is the App's whole key, so the worker can mint a write token too; the intake asks only for read.

`images/plugin-run/Dockerfile` adds `git` and `github-mcp-server` v2.0.3 (SHA-256 pinned; the digest was checked against the release archive on 2026-11-08). The image was not built in this change. Every merge rebuilds this layer, so the download uses `curl --retry 8`, which keeps retrying for about four minutes when GitHub's release host fails.

## Known gaps

- The executor has no GitHub token, so a dependency on a private repository (`harbor-patches`) is unreachable for it.
- The deep-alert-triage bot ran a review command on each fix; it is dropped here (the target rows lost `review_command`, `review_output` and `dependency_repos`), and the pull request goes to its normal review instead.
- `before` clones the whole repository, with history. A large target costs job disk.
- The Slack channel id, run link template and reader account name are settings, not constants; a new channel is a settings edit.

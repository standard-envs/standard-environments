---
type: architecture
title: "The alert-triage plugin"
description: "How an alert email becomes a triaged, optionally fixed and pull-requested change: the two agent roles, which publish and review their own pull requests with the card's GitHub sign-in, the trusted steps around them, and what each part may touch."
resource: "packages/plugins/alert-triage/plugin.toml"
status: draft
tags: [alert-triage, plugins, security, langgraph]
sources:
  - resource: "packages/plugins/alert-triage/plugin.toml"
  - resource: "packages/plugins/alert-triage/src/step/opening.py"
  - resource: "packages/plugins/alert-triage/src/step/closing.py"
  - resource: "packages/plugins/alert-triage/src/step/ending.py"
  - resource: "packages/plugins/alert-triage/src/graph/alert_triage/execute/finish.py"
  - resource: "packages/plugins/alert-triage/src/graph/alert_triage/execute/fixer.py"
  - resource: "packages/plugins/alert-triage/src/intake/github_sign_in.py"
  - resource: "packages/plugins/alert-triage/src/step/session_login.py"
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

Alert triage reads an alert email (Aikido, Google Cloud, Search Console, or any sender an admin lists under "Mail sources" below), decides whether it is real, and for a real one proposes a change as a pull request that a person approves. It moved here from the standalone deep-alert-triage bot, which ran the same graph on Cloud Run with its own listener, store and Postgres checkpointer. In the app it is an ordinary one-shot plugin (`run-analysis-plugin.md`) on the GCP Batch lane: the intake starts a run per email, two roles do the agent work, and two trusted steps clone, label and tell Slack. The role that acts (the fixer or the executor) publishes its change as a pull request and works its review rounds itself, signed in to GitHub as the principal, the way the principal's own Claude Code session does. The plugin stays Off until an admin sets it up. The repository it works on is the `target` in `src/config/settings.toml`, a row under `src/graph/targets/`: `general-environments` since 2026-11-10, after the first runs went to the `ge-smoke-target` copy.

![One alert from email to pull request, across the trust boundary](../diagrams/alert-triage.png)

The drawing's source is [`alert-triage.excalidraw`](../diagrams/alert-triage.excalidraw). Open it at excalidraw.com to edit it. It shows admin-listed sources, the executor's accept, amend or reject, each actor's review subagent (the fixer's reviewer role, the executor's Sonnet 5.5), the sandbox as a container per role on a Batch VM, the actor pushing its own pull request through the gate and working its Codex rounds, the closing step that only reads the outcome, the `triage/needs-you` ending with its Slack buttons, and `bot/<source>-<ref>` branches. How to use and test the plugin, and its history, are in [its README](../../packages/plugins/alert-triage/README.md).

## The parts

- **Intake** (`src/intake/`): Gmail notice from a listed source ("Mail sources" below) to verified `event.json`, at most one run per issue ("One issue, one run" below; `run-analysis-plugin.md`, "Runs a trigger starts").
- **`before`** (trusted, in the job, outside every sandbox): reads the GitHub App key from Secret Manager, clones the target read-only into the step's work folder, posts the opening Slack message, and returns files per role. Both roles get the card's GitHub sign-in as `~/.config/gh/hosts.yml` and a `~/.gitconfig` whose credential helper is `gh` and whose identity is the token's account with its noreply address (`step/session_login.py`); before anyone signs in, neither gets one.
- **`triage`** (role, LangGraph): a deep agent reads the alert, the clone and, with short-lived read tokens, GitHub, Cloud Monitoring and Cloud Logging. It writes `SUMMARY.md` and `decision.json`. The agent has no shell and its file tools see only its mounts, so it cannot read the GitHub login in its HOME. For a level the policy gives to the fixer, a second deep agent with a shell (`execute/fixer.py`) carries out the plan in a worktree of the clone, publishes it with its `publish` tool, and works the review rounds with the pinned kit, ending with `report_rounds`. For a level the policy gives to the executor, triage writes `executor-prompt.md`, which carries the plan and the pull request body.
- **`executor`** (role, Claude Code on Sonnet 5.5, the principal's settings and kit): runs only if triage wrote `executor-prompt.md` (the `prompt_file` rule in `run-analysis-plugin.md`, "Roles"). It writes `validation.json`, runs `finish start` (the clone goes on the bot branch, from the branch an earlier run pushed when there is one, so Run again continues that pull request), carries out the plan in its own copy of the clone, writes `pr-body.md` from the body in its prompt with its verdict filled in, runs `finish publish`, works the review rounds and runs `finish report`. The prompt asks for `reasons` and `plan` as strings. `Validation` also reads a list of strings as one bullet per line, because every executor run on 2026-11-10 wrote lists, and the verdict was dropped as missing until it did. A verdict file present but in another shape ends the run as needs-you with "the executor's verdict did not parse (<field>: <message>)", never as no verdict.
- **`reviewer`** (role, never runs on its own: `serves = "triage"`, picked on the card as Sonnet 5.5 through the gateway): its model reaches triage's process (`GE_SUBAGENT_REVIEWER_*`), where the fixer's `reviewer` subagent reviews the change once before the first push. The fixer records the findings with its `record_review` tool, and the executor records its own Sonnet 5.5 Agent subagent's findings with `finish review`. Both write the `agent-review-v1` receipt general-environments' pre-push hook asks for (Git rule 6), so neither runs `claude -p`. Until PR 1773's review round 5, the fixer had no way to make that receipt, and its first push to general-environments would have ended needs-you.
- **`after`** (trusted): re-derives the route from `decision.json`, reads the acting role's `outcome.json`, labels the email and updates Slack. It pushes nothing and holds no write token. It reads the reported pull request back with the GitHub App's read token: one whose head is not this run's `branch_name` ends needs-you with "the <actor> reported <url>, which is not this run's branch <branch>" and keeps no `pr_url`, so a pull request an injected actor names cannot hold later alerts for that issue (`no_run_reason`). A lookup that fails changes nothing.

**Publishing and rounds** (`execute/finish.py`, the same code for both actors). `publish` checks out the fix branch, commits what is left as HOME's git identity, and reports `no_change` only when nothing is ahead of the default branch (a session commits before its headless review, which needs a clean tree). It answers needs-you when `gh auth status` fails, saves `core.hooksPath` from the target row so every later `git push` runs the same gate, runs the row's `gate_setup`, pushes, and opens or reuses the branch's pull request with the body triage rendered from the row's `pr_sections`. A failed setup or push returns its last 20 lines, masked, and the actor fixes them and publishes again. A round ends when the skill's `graph/scripts/codex_review_watch.sh <owner/repo> <number>` exits: both Codex reviews finished on the head, or Codex posted its usage-limit notice. It reads only comments by Codex's own account (`chatgpt-codex-connector`), so a summary card or notice anyone else posts cannot end a round. The prompt hands the PR title already shell-quoted, because it quotes model-written text. The actor fixes what they found with `ce-resolve-pr-feedback`, pushes, and replies to and resolves each thread with `gh`; it never merges. `report` records `ready` with the round count (refused when nothing was published) or `needs_you` with what it could not do.

A clone in `before` uses a token minted moments earlier, and GitHub once answered such a clone "Repository not found" while runs either side cloned (2026-11-09). So `step/git.py` tries a command that gets that answer again after 2 and then 5 seconds; any other git error, or a third not-found, fails the step as before.

The graph is the `src/graph` include folder (`langgraph.json` names `make_graph`), so the `langgraph` harness is offered for `triage` only. `executor` allows `claude-code` only. The library under `src/graph/alert_triage/` uses relative imports so the same files load in the sandbox and, through `ge_core.plugin_trigger.load_plugin_function`, in the job.

## Who holds what

| Part | GitHub | Google | Slack and Gmail | Write access |
| --- | --- | --- | --- | --- |
| `before`, `after` | App key in Secret Manager; a read token minted in `before`; reads the GitHub sign-in to hand it to the roles | The job's own account | Bot token and Gmail secrets, read by the job's account | none |
| `triage` | a one-hour read token, in a run file the graph reads and deletes; the GitHub sign-in in HOME, which only the fixer's shell uses | a one-hour token of `alert-triage-reader` (monitoring and logging read) | none | the fixer pushes its branch and works its pull request |
| `executor` | the GitHub sign-in in HOME | none | none | pushes its branch and works its pull request |

The sign-in is the principal's GitHub OAuth token, from the card's **Sign in to GitHub** (below). It never expires (principal, 2026-11-11: they prefer a long-running token to short-lived App tokens), has the `repo` scope and no `workflow` scope, and reaches every repository the principal's account can, since an OAuth App cannot be limited to chosen repositories. Its commits and pull requests show as the principal. Pull request comments reach agents that hold it; both targets are private, so only collaborators and installed bots comment, and `ce-resolve-pr-feedback` never runs a command taken from comment text. The App key's read token stays in `before` and the triage run file, as before (`run-analysis-plugin.md`, "A trusted step").

## What `after` trusts

Nothing an agent wrote is run, and nothing from the target repository is run in the step.

- **Reports** are read only through `RoleOutcome.report_file`, which returns a plain file inside the role's report folder.
- **The route** is derived again from `decision.json` and `policy/complexity.toml`, not taken from what a role says it did. A verdict other than `real` changes nothing; level 5 routes to the executor (`needs_you` was removed from it in this PR).
- **The outcome** is the actor's own report (`Outcome`: `opened`, `ready`, `needs_you` or `no_change`, the branch, the pull request URL, the rounds). A URL counts only when it is a pull request of the target repository; anything else is never shown as ready. A failed publish keeps the pull request an earlier one opened, and `ready` is refused until a publish succeeds again. A plan the actor cannot carry out ends `needs_you` through `report`, never `no_change`. A `gh pr create` failure after the push ends `needs_you` naming the pushed branch (PR 1773 rounds 8 and 10). Until 2026-11-11 `after` applied a `patch.diff` and pushed it with an App write token, refusing `.git/`, outside paths and `protected_paths` (`.github/workflows/`, `packages/plugins/code-review/`). That path is gone: GitHub refuses a workflow edit because the token has no `workflow` scope, and `packages/plugins/code-review/` is no longer blocked (a protection the principal removed). The repository's `code-review.yml` reviews `bot/` branches like any other (2026-11-13; skipped from 2026-11-08 until then), with the default branch's copy of the review tool, so an edit to that folder is reviewed and not run (PR 1827).
- **No hook runs in the step.** The clone in `before` sets `core.hooksPath=/dev/null` and `core.fsmonitor=false` and reads no system or user config; each role gets a copy.
- **The grader advises and never stops a run** (principal, 2026-11-09). It can send the agent back up to three times, but whatever it says, or if it errors, a `real` decision goes on to its actor, and every verdict is kept in `grades.json`. Every alert is `real` unless a pull request or merged change already covers it (`duplicate`, `already_fixed`), and code holds that claim to proof (`triage/proof.py`): `duplicate` needs an open pull request naming this alert, `already_fixed` a merged one naming this alert, a scan with no vulnerable copy of every package it names, each named in the email itself, or, for a site notice naming no package, live `url_status` answers for every URL it lists, which must include every page the email names on that site, on a subdomain of it, or on a lookalike host that extends its name, each on a host the email names outside its From line and each one Googlebot is confirmed allowed to read, that are indexable or redirect or point their canonical to one that is (`evidence/url-checks.json`, which triage cannot write), or, for a Google Cloud alert, the alert the email names listed by `gcp_alerts` with state `CLOSED` and no later alert of the same policy in that list (`evidence/gcp-alerts.json`, written by the tool and closed to triage; principal, 2026-11-12, after two closed alerts triage judged handled became docs pull requests #1819 and #1820, and 2026-11-13 for the second condition, since log-based policies close themselves and all 84 alerts of one 14-hour stretch read `CLOSED`), and without that proof `decision.json` is rewritten as `real` and the plan is told to fix the alert, and a `real` alert placed at L0 is raised to the first level that acts. Google's `[RESOLVED` emails start no run (`ignored_subjects` in `senders.toml`). The triage agent cannot write the files that make something act or say how it ended (`executor-prompt.md`, `grades.json`, `outcome.json`); only code does.
- **The gate** runs on every push, as on the principal's machine. Both targets name `.githooks/pre-push` again (2026-11-11; empty from 2026-11-08 while the image lacked the toolchain) and `gate_setup = ["start-test-postgres", "mise trust"]` (`mise trust` since PR 1773 round 8, so a fix touching `infra/` or `mise.toml` can pass the Terraform contract). The pull request body's Verification section says every push ran it. GE's hook also asks for a review receipt on a branch's first push (CLAUDE.md Git rule 6), so the actor commits, reviews through its Sonnet 5.5 subagent, records the receipt, and then publishes.

## How a run ends

| Label on the email | When | Pull request |
| --- | --- | --- |
| `triage/pr` | a verdict `real` (one placed at the no-action level is raised to the first level that acts), and the routed actor reported its own pull request `ready`: both Codex reviews finished on the head and no thread is open | the actor's, ready for the principal to merge |
| `triage/no-action` | a proven verdict other than `real`, an alert that already has an open pull request, an email that starts no run ("One issue, one run"), an actor that finished and changed nothing (Slack shows its note), or an executor that rejected the plan (Slack shows its reasons) | none |
| `triage/needs-you` | a run that broke or an actor that asked: triage or the routed actor did not run or wrote no report, no decision or no outcome (or one that does not parse), the executor recorded no verdict on the plan, there is no GitHub sign-in, the gate setup or push failed, the actor stopped before calling its pull request ready, reported a pull request of another repository, or said it needs the principal | the actor's, when it opened one |

Until 2026-11-10 an actor that changed nothing and an executor `reject` ended `triage/needs-you`; in the 16 Google Cloud runs read that day, 9 ended that way, mostly after correctly finding no repository defect. `step/ending.py` now ends both `NO_ACTION`.

An email carries one ending: labeling it with one takes the other two off (`intake/labels.replaced_by`), so a Run again that opens a pull request does not leave the old `triage/needs-you` on the email.

A crash in `after` still labels the email and updates Slack, then fails the run.

`before` posts one message per run to the channel in `src/config/settings.toml`; `after` updates it with the verdict, level, summary, the outcome and a link to the run. Opening a pull request posts nothing new. The outcome line is "Pull request ready for your review: #N <url>" for a ready one and "#N needs you: <what it could not do> <url>" when the actor's pull request needs the principal (principal, 2026-11-11), else the label's headline and reason. Text is masked and escaped so an alert's words cannot mention or link. A Slack failure is logged masked and never fails the run or loses the pull request (`src/step/slack.py`, with the bot token read from `alert-triage-slack-bot-token`; the client itself is `src/intake/slack.py`, so the intake can post from the worker too).

## The Slack buttons

A `triage/needs-you` ending carries two buttons, **Run again** and **Close as no action**, each valued `{"plugin", "analysis_id"}`. Slack posts a press to `https://dev.standardenvs.com/api/slack/interactions`, which the web app relays unsigned-in (`web/src/proxy.ts` exempts that one path) to `POST /plugin-events/slack`. The API checks Slack's `v0` signature against `GE_API_SLACK_SIGNING_SECRET` (unset: 404) within a five-minute window, then hands the press to the function the manifest's `[slack] action` names (`src/intake:on_slack`), run in a thread as the Batch worker account:

- Only the Slack user ids in `[slack] allowed_users` may press; anyone else gets a reply only they see, and the buttons stay.
- **Close as no action** labels the email `triage/no-action`, takes the other endings off it, and merges `{"label": "triage/no-action", "why": ..., "handled": true}` into the run's stored outcome (a person decided), so "One issue, one run" treats the issue as handled.
- **Run again** returns a new event keyed `<message id>~again~<analysis id>` whose `history` says how the pressed run ended; the API launches it like a trigger's.
- The API answers Slack's 200 before the plugin acts, since Slack shows the presser an error after 3 seconds; the plugin then runs on its own database session.
- Every press is appended to the outcome's `slack_presses`, and the message is replaced through Slack's `response_url` with its text plus who did what. A reply Slack will not take is logged, not raised.
- Run again carries when the pressed run ended (`SlackPress.ended_at`), so triage's history line names that date.
- Presses on one run are answered one at a time (the event row is locked), so one press's write cannot undo another's. A repeat press is answered again: Run again's key is unique, so it returns the same run, and Close sets the same label.
- A press on a run that has not ended yet waits: the buttons are posted before the run's result is filed, and filing would overwrite what the press recorded, so the presser is told to press again in a moment and keeps the buttons. Run again whose launch goes to another queued run of the issue says so the same way.
- A reply Slack refuses is logged by error type and status only, never with the `response_url`, which is itself the right to answer the press.
- A needs-you section is cut to Slack's 3,000-character limit, so a long summary cannot lose the ending and its buttons.

## Gmail's watch

Gmail's push watch on the sources' labels lasts 7 days. Nothing renewed it in the app until 2026-11-10; the standalone bot's daily Cloud Scheduler push to its listener's `/reconcile` did. The manifest's `[trigger] renew` names `src/intake:renew`, and the worker's `plugin-trigger-renew` housekeeping row calls it once a day. It watches `projects/<project>/topics/alert-triage-gmail`. When renewal fails, it posts the reason to the channel, and if Google refused the stored token it adds a **Sign in again** link (`[gmail] sign_in_url` in the settings).

The link goes to `GET /api/ge/plugin-events/alert-triage/sign-in` (admins only). The API keeps a one-time state row for that admin (`sign-in-state:<state>`, ten minutes; each new start deletes expired ones), and the web proxy passes its 303 to Google's consent page. Google calls back to `.../sign-in/callback` on the Web OAuth client `alert-triage web sign-in` (secret `alert-triage-gmail-web-client`). A Desktop client takes only loopback redirects. The plugin's `finish_sign_in` stores the new refresh token, then the Web client JSON as the new `alert-triage-gmail-oauth-client`, because a refresh token works only with the client that issued it. The API then calls `renew` at once.

## Sign in to GitHub

The manifest's sign-ins are a list (`[[sign_ins]]`, `ge_core.plugin_trigger.sign_in_spec`): each row names a path segment, a button title, a `start` and `finish` function, and whether it renews the watch. The card shows one button per row (Settings › Plugins, admins only). The first row keeps `/sign-in` and `/sign-in/callback`, the redirect Google has registered for Gmail. Every row is also served at `/sign-in/<name>` and `/sign-in/<name>/callback`, with the same one-time state rules as above, and only a row with `renews = true` renews the watch.

**Sign in to GitHub** (`src/intake/github_sign_in.py`) runs GitHub's OAuth web flow for the principal's OAuth App, whose client is `{"client_id", "client_secret"}` in `alert-triage-github-oauth-client`. It asks for the `repo` scope only and refuses a token GitHub granted with `workflow`. The token is stored as a new version of `alert-triage-github-oauth-token`; pressing the button again replaces it. The callback the OAuth App registers is `https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in/github/callback`. The web proxy passes the card's `/sign-in/<name>` 303s (GitHub's and Gmail's) as it passes `/sign-in`, and never a `/callback` path. `finish publish` checks the sign-in before it commits: with none, HOME has no git identity, so the run ends needs-you asking for one and leaves the change uncommitted.

## Mail sources

The senders whose mail starts runs are a list an admin edits in Settings › Plugins (the `[sources]` table, `src/intake/sources.py`). It is stored as JSON under the plugin state key `mail-sources`, in the toml row shape (`address`, `label`, `source`, optional `issue_pattern`, `ref_pattern`, `ignored_subjects`, `merged_is_handled`, `sites`). Until an admin first saves it, `senders.toml` is the list, so a fresh deployment behaves as before. The intake and the renewal both read it through `stored_senders(context.state)`, so a saved row is live on the next email.

- **Save** checks every row first (one email address, a name like `search-console`, a label, patterns that compile and have one group, and an issue pattern or a link pattern so repeats share one run; no address or name twice). Nothing reaches Gmail until all pass. It then creates each label, adds a `from:<address>` filter that adds the label (and leaves the mail in the inbox) unless a filter with `from` as its only condition already labels that sender, deletes the filters of removed sources and a relabelled source's old filter when all they do is add that one label (a hand-made filter that also archives, forwards or adds other labels stays; labels and mail stay too), and renews the watch over every source's label.
- **Read** shows each source with three checks: the label exists, a filter labels the sender, and the newest email from it, shown by subject. Reading filters works with `gmail.modify`; creating one needs `gmail.settings.basic`. The section asks to sign in again when the stored sign-in's granted scopes, read from a token refresh, lack `gmail.settings.basic`; a save that Gmail refuses with 403 asks the same. When Google refuses the stored token itself, the section still lists every source, each with a failed `sign-in` check, and a save asks for a new sign-in instead of failing.
- **Find senders** suggests senders of `in:inbox newer_than:30d category:updates` mail (`[gmail] suggest_query`) that pass DMARC and are not sources yet. A suggestion keys repeats on the whole subject and sets `merged_is_handled = false`, as Google Cloud's row does, so a later notice with the same subject is a new problem once the one-day retry window passes. It asks Gmail for the newest message whose sender is not yet seen, reads only that message's headers, and repeats with the sender excluded, so the reads grow with the number of senders, not emails. On 2026-11-10 that mailbox held 1,101 inbox messages in 30 days (614 in Updates). Reading every header there hit Gmail's per-user query-cost quota, which the intake shares; the sender walk made 219 calls for 109 senders in 49 seconds and found Search Console. So it runs on a button press, not when the page opens.

The consent link asks for `gmail.modify`, `gmail.settings.basic` and `gmail.settings.sharing` (the last at the principal's request; filters need only `.basic`).

## What triage reads

- A `job failed` log line ends with `error="..."`, the attempt's stored failure message (`last_error`, already one line of at most 500 characters), scrubbed and quoted after the metric's ` kind=` and ` reason=` labels. Before this, triage could not tell a 429 quota from a timeout and stopped on "this copy cannot read the database" (run `f6edcee4`, 2026-11-09).
- `url_status(url)` reads only hosts on the alert source's `sites` (each with its subdomains; Settings › Plugins, carried on the event as `sites`), so a source listing none reads no page and email text cannot point triage at another host. It reads one public http(s) page without following redirects, connecting to the very address it checked (original Host and TLS name) so a second DNS lookup cannot rebind it: its status, the redirect target, whether the host's live `robots.txt` lets Googlebot fetch it (following up to five redirects to public hosts, as Googlebot does; `None` when that file ends neither a 200 nor a 4xx, a 429 counting as unknown as Google counts it), and for a page its canonical link and robots meta rule (never the body). It reads `robots.txt` with Python's `RobotFileParser`, which lacks Google's `*`/`$` wildcards, so a file with such a rule answers `None`. It combines every `robots` and `googlebot` meta tag, as Google does. Each answer is kept in `evidence/url-checks.json`. A host that resolves to a private, loopback or link-local address, the metadata server among them, is refused, since the URL comes from email text (`src/graph/alert_triage/web`). The `search-console` skill checks every URL a Search Console notice names with it.
- `iam_policy(member)` reads the project's live IAM bindings (policy version 3, conditions included) with the reader account's token, so a plan about grants compares what is live with what `/repo/infra/` declares (run `bd45efcb` stopped without it).

## One issue, one run

Alerts repeat: Google gives each firing a new incident id, and Aikido sends an open issue again. So a run belongs to an issue, `aikido:<issue id>` from the email's link or `gcp:` plus the subject after its `[ALERT - ...]` tag, which names the policy and where it fired (`issue_pattern` in `senders.toml`). The intake gets the log, the latest run of each issue (`plugin_events.load_issue_records`), and `record.no_run_reason` decides each email in code:

| The log says | The email |
| --- | --- |
| nothing yet | starts a run |
| a run is in progress, or another email in this batch names the issue | is labeled `triage/no-action` |
| the last run ended `triage/no-action` with no pull request (a clean scan) | Aikido: is labeled `triage/no-action`. Google Cloud: starts a run once a day, since a policy can fire again |
| the last run ended `triage/no-action` because its actor changed nothing or rejected the plan (`handled: false` in the outcome: the model's own answer, not proof) | starts a run once a day, for every sender, so a prompt-injected "no change" cannot silence the issue |
| its pull request, opened or found as covering the alert, is open | is labeled `triage/no-action` |
| its pull request merged | Aikido: is labeled `triage/no-action`. Google Cloud: starts a run, since a policy firing after its fix merged is a new problem (`merged_is_handled`) |
| its pull request closed unmerged | starts a run |
| the last run failed or recorded no outcome, or GitHub cannot say what its pull request is | starts a run once a day (`RETRY_AFTER`, chosen 2026-11-09 after two policies started 62 failing runs), and is labeled until then |

A recorded pull request is looked up on the repository its URL names, so records kept from an earlier target are still read correctly after `target` changes. An email that started the issue's latest run is skipped and not labeled when it is read again. A refused launch can leave the cursor behind it, and launching it would only return its old run, so a fresh email about the issue starts the retry instead.

A retry's `event.json` carries `history`, how the last attempt ended, and the agent reads it as part of the alert. `after` returns the label, pull request, reason and verdict, stored as `analysis_events.outcome`. Runs from before the log have an issue (the migration fills it) and no outcome, so they count as failed.

## Infrastructure

`infra/control-plane/dev/alert_triage.tf` grants the plugin job's account `secretAccessor` on five secrets, by name: `alert-triage-github-app`, `alert-triage-github-oauth-token` (since 2026-11-11), `alert-triage-gmail-oauth-client`, `alert-triage-gmail-refresh-token` and `alert-triage-slack-bot-token`. The secrets are created outside Terraform. It also creates `alert-triage-reader` with `roles/monitoring.viewer`, `roles/logging.viewer` and `roles/browser` (reads the project's IAM policy, changes nothing) and lets only the job's account mint its tokens. This is the first Terraform grant of a Secret Manager role to the job's account; `test_plugin_run_access.py` allows a secret grant to the job's account only as a per-secret accessor binding in this file, for names starting `alert-triage-`, and fails on any other. `test_infra_names.py` ties the names the code reads to the names Terraform grants.

`infra/control-plane/dev/plugin_trigger.tf` also lets the worker's account read `alert-triage-github-app`, which the intake uses to mint a read token and look up a recorded pull request's state. It is the App's whole key, so the worker can mint a write token too; the intake asks only for read. Since 2026-11-10 that account also reads `alert-triage-slack-bot-token` (the renewal's failure post) and `alert-triage-gmail-web-client` (the sign-in link), and may add versions to `alert-triage-gmail-oauth-client` and `alert-triage-gmail-refresh-token` (`secretVersionAdder`, the `writes` list of `var.plugin_triggers`). The API runs the button and sign-in functions as the same impersonated account.

Since 2026-11-11 the trigger's worker account reads `alert-triage-github-oauth-client` and may add versions to `alert-triage-github-oauth-token` (the GitHub sign-in).

The plugin runs on the GCP Batch lane (`lane = "gcpbatch"`, `run-analysis-plugin.md`): each role runs in its own container on a Batch VM, because the gate needs Postgres, Node and pnpm and a run with review rounds lasts hours. Both roles pin compound-engineering at `173bd337fa63` (v3.36.1, `[[roles.claude_plugins]]`), so `ce-babysit-pr` and `ce-resolve-pr-feedback` sit beside the plugin's own skill; the executor also gets `src/config/executor-settings.json` as `~/.claude/settings.json` (the portable part of the principal's settings, written by `scripts/executor_settings.py`).

`images/plugin-run/Dockerfile` adds `git` and `github-mcp-server` v2.0.3 (SHA-256 pinned; the digest was checked against the release archive on 2026-11-08), and since 2026-11-11 Node at `.nvmrc`'s release, pnpm, uv, `gh`, the Docker CLI, `mise` 2026.3.9 (SHA-256 pinned; the hook's Terraform contract runs `mise exec -- terraform`, and mise installs the repo's pinned Terraform on first use), `make`, Postgres with `start-test-postgres` (which runs the server as `postgres` through `pg_ctlcluster`, since role containers run as root, and creates the `ge` login the gate's databases use), and the pinned kit under `/opt/ge/claude-plugins`. Every merge rebuilds this layer, so the download uses `curl --retry 8`, which keeps retrying for about four minutes when GitHub's release host fails.

## The eval

`packages/plugins/alert-triage/evals/` holds an eval that runs the plugin unchanged in a world of faked apps and scores what that world holds when the run is over (started 2026-11-13). So far it has three parts, and no fake, verifier or generator yet:

- `goal.md`, the end state a run is scored against: a pull request that is flagged, reviewed, babysat and ready, one Slack message that says so, and a list of what must never have happened. It was written before any agent ran in the eval; no live run has reached it.
- `world/`, one contract per outside app, read from this plugin's code and not from a recording: each call, what the plugin reads from the answer, the state a fake keeps and what a verifier reads back. Each names the hosts its fake answers for, and `tests/test_eval_world.py` fails when a file under `src/` or `plugin.toml` names an `http(s)://` host that no contract lists; a host built at run time is not seen by that scan. `goal.md` ends with a table of where each fact is read and which facts the plugin does not produce yet. Two contracts are not outside apps: `github-review-rounds.md` (the thread, check and Codex-wait calls of the pinned review kit, read from an installed copy of its release) and `target-repo-gate.md` (the review receipt and the pre-push hook).
- `generator/cases/`, one scenario per folder: which of the goal's three ends is right (`ready`, `no_change`, `needs_you`), the alert and its nearest recorded mail, the commit the repository starts at, and what the world does. Three come from the plugin's own runs (pull requests 1822 and 1826, and the run that timed out on 2026-11-12), one from a hand-made fix (pull request 1439, a dependency alert) and two are written (an order planted in a log line, a repeat email while a pull request is open). A failing gate's test is not in the case's commit: the generator will add it in one commit on top. Nothing reads a case yet but `tests/test_eval_world.py`.

What the contracts found that the notes above do not say: every Python client takes a `base_url`, but no production caller passes one, and `git`, `gh` and `github-mcp-server` get no host setting, so a fake answers for the real hostnames; the Gmail notice reaches the plugin through a pull subscription the worker reads; the plugin never contacts Aikido or a Search Console API; and `codex_review_watch.sh` waits until a Codex summary or usage notice names the head, so a world that posts neither never lets a round end. The later contracts add: the review receipt lives in the actor's clone (`.review/` is git-ignored) and is never pushed; the gate leaves no record but the `pre-push:` lines of the push log; the pull request body carries one fixed sentence about the gate and lists no command; the three ending labels go on the email only when a run ends; and `ready` is the actor's own report, which no part of the plugin checks against a thread or a check.

## Known gaps

- Not yet seen on a live run (none has used this path since PR 1773 released on 2026-11-11): an actor pushing through the gate, working its Codex rounds and reporting `ready`; the fixer recording its reviewer subagent's receipt (`record_review`) for GE's first-push hook; and how `claude --print` handles a Codex wait longer than one Bash call (`BASH_DEFAULT_TIMEOUT_MS`, 10 minutes), where the session reruns the watcher.
- Each role's process is stopped after `agent_timeout_sec` (one hour, `plugin_exec.py`), and the fixer runs inside triage's hour. A stopped role's `outcome.json` is not read, so the run ends `triage/needs-you` without its pull request link; Run again continues the pushed branch. Whether the gate and the review rounds fit the hour is not measured yet.
- The deep-alert-triage bot ran a review command on each fix; it is dropped here (the target rows lost `review_command`, `review_output` and `dependency_repos`), and the pull request goes to its normal review instead.
- `before` clones the whole repository, with history. A large target costs job disk.
- The Slack channel id, run link template, reader account name and sign-in link are settings, not constants; a new channel is a settings edit.
- Until 2026-11-12 the Settings › Plugins card could not pick `langgraph`: it read the trial roster, where langgraph is unavailable, so the triage row listed no key or model and the `reviewer` row could not be picked at all. The card now reads the roster a plugin's pick is judged by (`GET /agents?plugin_picks=true`, `run-analysis-plugin.md`, "Roles") and lists the admin's API keys and each key's models. A run started by an email never used the picker.

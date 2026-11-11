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

Alert triage reads an alert email (Aikido, Google Cloud, Search Console, or any sender an admin lists under "Mail sources" below), decides whether it is real, and for a real one proposes a change as a pull request that a person approves. It moved here from the standalone deep-alert-triage bot, which ran the same graph on Cloud Run with its own listener, store and Postgres checkpointer. In the app it is an ordinary one-shot plugin (`run-analysis-plugin.md`): the intake starts a run per email, two roles do the agent work, and two trusted steps do everything that needs a credential. The plugin stays Off until an admin sets it up. The repository it works on is the `target` in `src/config/settings.toml`, a row under `src/graph/targets/`: `general-environments` since 2026-11-10, after the first runs went to the `ge-smoke-target` copy.

![One alert from email to pull request, across the trust boundary](../diagrams/alert-triage.png)

The drawing's source is [`alert-triage.excalidraw`](../diagrams/alert-triage.excalidraw). Open it at excalidraw.com to edit it. Since 2026-11-11 it shows admin-listed sources, the executor's accept, amend or reject, the `triage/needs-you` ending with its Slack buttons, and `bot/<source>-<ref>` branches. How to use and test the plugin, and its history, are in [its README](../../packages/plugins/alert-triage/README.md).

## The parts

- **Intake** (`src/intake/`): Gmail notice from a listed source ("Mail sources" below) to verified `event.json`, at most one run per issue ("One issue, one run" below; `run-analysis-plugin.md`, "Runs a trigger starts").
- **`before`** (trusted, in the job, outside every sandbox): reads the GitHub App key from Secret Manager, clones the target read-only into the step's work folder, posts the opening Slack message, and returns files per role.
- **`triage`** (role, LangGraph, no write token): a deep agent reads the alert, the clone and, with short-lived read tokens, GitHub, Cloud Monitoring and Cloud Logging. It writes `SUMMARY.md` and `decision.json`. For a level the policy gives to the fixer it also edits its clone and writes `patch.diff` and `outcome.json`; for a level the policy gives to the executor it writes `executor-prompt.md`.
- **`executor`** (role, Claude Code, no tokens): runs only if triage wrote `executor-prompt.md` (the `prompt_file` rule in `run-analysis-plugin.md`, "Roles"). It carries out the plan in its own copy of the clone and writes `validation.json`, `outcome.json` and `patch.diff`. The prompt asks for `reasons` and `plan` as strings. `Validation` also reads a list of strings as one bullet per line, because every executor run on 2026-11-10 wrote lists, and the verdict was dropped as missing until it did. A verdict file present but in another shape ends the run as needs-you with "the executor's verdict did not parse (<field>: <message>)", never as no verdict.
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
- **The grader advises and never stops a run** (principal, 2026-11-09). It can send the agent back up to three times, but whatever it says, or if it errors, a `real` decision goes on to its actor, and every verdict is kept in `grades.json`. Every alert is `real` unless a pull request or merged change already covers it (`duplicate`, `already_fixed`), and code holds that claim to proof (`triage/proof.py`): `duplicate` needs an open pull request naming this alert, `already_fixed` a merged one naming this alert, a scan with no vulnerable copy of every package it names, each named in the email itself, or, for a site notice naming no package, live `url_status` answers for every URL it lists, which must include every page the email names on that site, on a subdomain of it, or on a lookalike host that extends its name, each on a host the email names outside its From line and each one Googlebot is confirmed allowed to read, that are indexable or redirect or point their canonical to one that is (`evidence/url-checks.json`, which triage cannot write), and without that proof `decision.json` is rewritten as `real` and the plan is told to fix the alert, and a `real` alert placed at L0 is raised to the first level that acts. Google's `[RESOLVED` emails start no run (`ignored_subjects` in `senders.toml`). The triage agent cannot write the files that make something act (`executor-prompt.md`, `grades.json`, `outcome.json`, `patch.diff`); only code does.
- **The gate result** (the target's pre-push hook, run by the actor in its sandbox) is the actor's own report, when a target names a hook. The pull request body says so; `after` does not rerun it. Both targets name none today (`pre_push_hook = ""`, 2026-11-08): the repository's gate needs Postgres, Node and pnpm, which the plugin image lacks, so a bot pull request says no gate ran and is checked by its review bots and the person who approves it.

## How a run ends

| Label on the email | When | Pull request |
| --- | --- | --- |
| `triage/pr` | a verdict `real` (one placed at the no-action level is raised to the first level that acts), a routed actor finished, the patch applied and pushed | opened ready (not a draft) |
| `triage/no-action` | a proven verdict other than `real`, an alert that already has an open pull request, an email that starts no run ("One issue, one run"), an actor that finished and changed nothing (Slack shows its note), or an executor that rejected the plan (Slack shows its reasons) | none |
| `triage/needs-you` | a run that broke: triage or the routed actor did not run or wrote no report, no decision or no outcome, the executor recorded no verdict on the plan, the gate failed, there was no patch, the patch was refused, or the push failed | none |

Until 2026-11-10 an actor that changed nothing and an executor `reject` ended `triage/needs-you`; in the 16 Google Cloud runs read that day, 9 ended that way, mostly after correctly finding no repository defect. `step/ending.py` now ends both `NO_ACTION`.

An email carries one ending: labeling it with one takes the other two off (`intake/labels.replaced_by`), so a Run again that opens a pull request does not leave the old `triage/needs-you` on the email.

A crash in `after` still labels the email and updates Slack, then fails the run.

`before` posts one message per run to the channel in `src/config/settings.toml`; `after` updates it with the verdict, level, summary, the pull request or reason, and a link to the run. Text is masked and escaped so an alert's words cannot mention or link. A Slack failure is logged masked and never fails the run or loses the pull request (`src/step/slack.py`, with the bot token read from `alert-triage-slack-bot-token`; the client itself is `src/intake/slack.py`, so the intake can post from the worker too).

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

`infra/control-plane/dev/alert_triage.tf` grants the plugin job's account `secretAccessor` on four secrets, by name: `alert-triage-github-app`, `alert-triage-gmail-oauth-client`, `alert-triage-gmail-refresh-token` and `alert-triage-slack-bot-token`. The secrets are created outside Terraform. It also creates `alert-triage-reader` with `roles/monitoring.viewer`, `roles/logging.viewer` and `roles/browser` (reads the project's IAM policy, changes nothing) and lets only the job's account mint its tokens. This is the first Terraform grant of a Secret Manager role to the job's account; `test_plugin_run_access.py` allows a secret grant to the job's account only as a per-secret accessor binding in this file, for names starting `alert-triage-`, and fails on any other. `test_infra_names.py` ties the names the code reads to the names Terraform grants.

`infra/control-plane/dev/plugin_trigger.tf` also lets the worker's account read `alert-triage-github-app`, which the intake uses to mint a read token and look up a recorded pull request's state. It is the App's whole key, so the worker can mint a write token too; the intake asks only for read. Since 2026-11-10 that account also reads `alert-triage-slack-bot-token` (the renewal's failure post) and `alert-triage-gmail-web-client` (the sign-in link), and may add versions to `alert-triage-gmail-oauth-client` and `alert-triage-gmail-refresh-token` (`secretVersionAdder`, the `writes` list of `var.plugin_triggers`). The API runs the button and sign-in functions as the same impersonated account.

`images/plugin-run/Dockerfile` adds `git` and `github-mcp-server` v2.0.3 (SHA-256 pinned; the digest was checked against the release archive on 2026-11-08). The image was not built in this change. Every merge rebuilds this layer, so the download uses `curl --retry 8`, which keeps retrying for about four minutes when GitHub's release host fails.

## Known gaps

- The executor has no GitHub token, so a dependency on a private repository (`harbor-patches`) is unreachable for it.
- The deep-alert-triage bot ran a review command on each fix; it is dropped here (the target rows lost `review_command`, `review_output` and `dependency_repos`), and the pull request goes to its normal review instead.
- `before` clones the whole repository, with history. A large target costs job disk.
- The Slack channel id, run link template, reader account name and sign-in link are settings, not constants; a new channel is a settings edit.
- The Settings › Plugins picker shows "loading langgraph models…" for the triage role and never finishes. No model-provider row names `langgraph`, so the read never settles. A run started by an email does not use the picker and is not affected.

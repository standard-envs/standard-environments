# Alert triage

Alert triage turns an alert email into a decision and, when a fix is needed, into a ready pull
request that a person approves. It reads mail from Aikido, Google Cloud Monitoring, Search
Console, or any sender an admin adds. It checks whether the alert is real, fixes it, opens the
pull request and works its review rounds the way the principal's own Claude Code session does,
signed in to GitHub as the principal, and reports every run to Slack. It never merges.

The design reference is the OKF note [`okf/architectures/alert-triage.md`](../../../okf/architectures/alert-triage.md).
It covers who holds which credential, what the trusted steps check, every way a run ends, and
the known gaps. This README covers how to use the plugin, how to test it, where it stands, and
how it got here.

![One alert from email to pull request, across the trust boundary](../../../okf/diagrams/alert-triage.png)

## What happens to one email

1. **Intake.** A Gmail filter puts the sender's mail under its label, and Gmail's push watch
   tells the worker. The intake keeps only DMARC-passing mail from a listed sender, and starts at
   most one run per issue: an Aikido issue id, or a Google Cloud policy and resource.
2. **Triage** (LangGraph deep agent, read-only tokens). It reads the alert as untrusted text,
   checks the facts (lockfiles, OSV, Cloud Monitoring and Logging, GitHub, live page checks for
   Search Console), and writes `SUMMARY.md` and `decision.json` with a verdict and a level.
3. **Route** (code, `src/graph/policy/complexity.toml`):

   | Level | Who acts |
   | --- | --- |
   | L0: already fixed, closed, informational | nobody; the email is labelled no-action |
   | L1–L2: one or several dependency bumps | the fixer, a DeepAgents agent inside triage's own sandbox |
   | L3–L5: code change, infrastructure, security concern | the executor (Claude Code on Sonnet 5.5), which first accepts, amends or rejects the plan |

4. **Publish and review** (the actor, through `finish publish` and `finish report`). The actor
   commits on `bot/<source>-<ref>`, runs the repository's first-push review, and pushes through
   the target's pre-push gate. It opens a ready pull request, then works review rounds: each round
   ends when both Codex reviews finish on the head; it fixes, pushes, replies and resolves. It
   stops at ready, or says it needs you.
5. **Closing step** (trusted code). It reads how the actor's rounds ended, labels the email and
   updates Slack. It pushes nothing.

Every run ends one of three ways, `triage/pr`, `triage/no-action` or `triage/needs-you`. The run
record keeps it. The Slack message and a label on the email show it too, but the closing step
only logs a Slack or Gmail failure and the run still finishes, so a missing label or Slack update
is not proof that no run happened: check the run record.

## Where to see what it did

- **Slack `#alert-triage`.** One message per run, posted when it starts and edited when it ends:
  "Pull request ready for your review: #N", "No change" with the reason, or "#N needs you:
  <what it could not do>" (or "Needs you" when no pull request was opened) with the
  **Run again** and **Close as no action** buttons.
- **The email.** Its label says how the run ended.
- **Settings › Plugins › Alert triage › Recent runs.** Each run has "open the report" (the
  analysis page with Summary, Confirmed Facts, Decision and Plan), "download all (.zip)", and a
  link to every kept file. The agent traces are among them:
  - triage: `traces/roles/triage/home/harness-run/result.json.trajectory.json`
  - executor: `traces/roles/executor/home/.claude/projects/<dir>/<session>.jsonl.trajectory.json`

  Both are Harbor trajectory JSON with secrets masked. They are stored in the CAS bucket under
  `plugin-runs/<analysis id>/`.
- **The database.** `analysis_events` (plugin `alert-triage`) holds each run's event, its issue
  and its outcome: label, reason, verdict and pull request.

## Settings

| What | Where |
| --- | --- |
| Senders that start runs, their labels and filters | Settings › Plugins › Alert triage › Mail sources (seeded by `src/intake/senders.toml`) |
| Model and credential for each role | Settings › Plugins › Alert triage, "How it runs" |
| Target repository | `target` in `src/config/settings.toml`, a row under `src/graph/targets/`; changing it takes a release |
| Slack channel, run link, sign-in link | `src/config/settings.toml` |
| Who may press the Slack buttons | `[slack] allowed_users` in `plugin.toml` |
| The GitHub account the actors push and review as | Settings › Plugins › Alert triage › **Sign in to GitHub** (an OAuth token that never expires; press again to replace it) |
| The gate each push runs, and what starts it | `pre_push_hook` and `gate_setup` in the target row |
| Levels and who acts at each | `src/graph/policy/complexity.toml` |

## Testing it end to end

Do not write a made-up alert email: the intake refuses mail that fails DMARC or comes from an
unlisted sender, by design. Replay a real alert through the same front doors instead.

- **Run again.** Press **Run again** on a "Needs you" message in `#alert-triage`. It starts a
  new run of the same alert, with the last attempt as history.
- **A copy of a real email.** Insert a copy of a past alert email into the mailbox under its
  source's label, with the plugin's own Gmail sign-in (`gmail.modify`) and Gmail's
  `messages.insert`. The copy keeps Google's original DMARC result and gets a new message id, so
  the intake treats it as a new arrival. The script used on 2026-11-11 is in the logbook below.

Either way, the intake still applies "One issue, one run" (OKF note) to the alert's issue, so
not every alert can be replayed (`intake/record.py`, `no_run_reason`). A copy starts no run
while a run of the issue is in progress or its pull request is open, within a day of the issue's
last run ending, or, for a sender whose merged fix counts as handled (Aikido), once a pull
request merged or a run ended no-action on proof. Otherwise, after that day, it starts a run:
pick an issue whose last run failed, recorded no outcome, ended "Needs you", or ended no-action
because the actor changed nothing. Confirm a run started: a new opening message in
`#alert-triage`, and a new row in
`analysis_events` whose `verdict->>'gmail_message_id'` is the copy's id. A copy that only gets
the no-action label started nothing.

## Where it stands (2026-11-11)

| Path | Proven on the released code |
| --- | --- |
| Executor (L3–L5) to a pull request | yes: Run again on a Google Cloud alert opened #1739 |
| Already fixed (L0) to no-action | yes: a copy of an Aikido undici email ended "already_fixed at L0", citing #1439 |
| Fixer (L1–L2) to a pull request | not yet: needs an alert whose fix is not merged. `ge-smoke-target` (general-environments before #1439) exists for this, but the target is fixed per release |
| Evaluation | not built. The plans exist (below); `deep-alert-triage/cases/` holds only the live probe captures from 2026-11-05 |
| A trace viewer in the app | the traces are kept and downloadable; live tracing is being built in another feature |

## How it got here

The bot started as the standalone repository `davidbzyk/deep-alert-triage`: a Cloud Run listener
and job on OpenRouter models, with no kept traces. It passed a live smoke on 2026-11-06 and ran
43 real alerts overnight. Then it moved into the app as this plugin:

| Date | PR | What changed |
| --- | --- | --- |
| 2026-11-08 | #1643 | A plugin's runs can start from an email: the `[trigger]` table and a worker pull consumer |
| 2026-11-08 | #1660 | This plugin: email-started triage, trusted steps and Slack |
| 2026-11-08 | #1670 | Triage writes `SUMMARY.md`; a report without one is refused |
| 2026-11-09 | #1675 | The grader advises and never stops a run, so nothing waits for a person |
| 2026-11-09 | #1688 | A record of past alerts, so one issue is worked once |
| 2026-11-10 | #1696 | Retries on transient Secret Manager and GitHub errors |
| 2026-11-10 | #1697 | Target moved from `ge-smoke-target` to general-environments |
| 2026-11-10 | #1706 | No-change endings, daily Gmail renewal, Slack buttons, the sign-in link, triage read access |
| 2026-11-10 | #1715 | Admins edit mail sources in Settings; the Search Console skill and live page checks |
| 2026-11-11 | #1734 | An executor verdict written with lists still reaches a pull request |

What went wrong along the way, and what fixed it:

- **Runs that found nothing ended "Needs you".** Of 16 Google Cloud runs read on 2026-11-10, 9
  ended that way, mostly after correctly finding no defect. #1706 made "changed nothing" and an
  executor "reject" end as no-action.
- **No executor run had ever opened a pull request.** The executor wrote `reasons` and `plan`
  as JSON lists, the verdict model expected strings, and the parse failure read as "no verdict".
  Four runs on 2026-11-10 ended "Needs you", one with a finished fix on its branch. #1734 reads
  both shapes, and names the field when a verdict does not parse.
- **Gmail's watch expired.** Nothing in the app renewed it until #1706 added a daily renewal and
  a "Sign in again" link for a lapsed sign-in.
- **GitHub briefly answered "Repository not found"** to a freshly minted token. `step/git.py`
  retries that answer twice (#1696).

The full step-by-step record, commands included, is in the logbooks. These and the plans below
are the owner's private notes: the Claude docs need the owner's sharing, and `.notes/` is a
separate private repository linked into the owner's checkout, absent from a fresh clone. The OKF
note is the maintained reference everyone can read.

- Plugin build: https://claude.ai/artifact/FCHBv9N9adKU4ZJDwiXPtN
- Mail sources and the verdict fix, steps 1–13: https://claude.ai/artifact/CZ6b6q3NALcVcM5auvjAe4
- Steps 14 onward (release, the two end-to-end tests, traces): `.notes/logbooks/alert-mail-sources.md`

Plans are in `.notes/plans/`: the app plan (`2026-11-03-deep-alert-triage-app-plan.md`), the
plugin plan (`2026-11-07-alert-triage-se-plugin-plan.md`), the wrap-up
(`2026-11-10-alert-triage-wrap-up-plan.md`), and the evaluation plans
(`2026-11-03-deep-alert-triage-eval-plan.md`, `2026-11-09-alert-triage-evaluation-plan.md`).

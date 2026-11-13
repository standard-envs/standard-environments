# Standard Environments platform

**Fake answers for:** none
**Hosts:** dev.standardenvs.com (`src/config/settings.toml:10,14`). The plugin never sends a request to it. Both URLs are text the plugin puts in a Slack message or hands to Google and GitHub as a redirect.
**Plugin code:** `packages/plugins/alert-triage/plugin.toml` (every entry point), `src/config/settings.toml`, `src/intake/ingest.py`, `renewal.py`, `slack_actions.py`, `sign_in.py`, `github_sign_in.py`, `sources.py`, `record.py`, `src/step/opening.py`, `closing.py`, `src/graph/alert_triage/triage_run.py:176-181`, `src/graph/alert_triage/execute/fixer.py:51-67`, `src/app/instruction.md`. Paths below drop the leading `packages/plugins/alert-triage/`.

I searched the plugin for `standardenvs`, `api_url`, `SE_API`, `GE_API`, `gateway`, `plugin_runs`, `plugin-events` and `os.environ`. The only matches are the two URLs above, `HOME` and `PATH`-type variables, the reviewer variables below, and `SSL_CERT_FILE` (`src/graph/alert_triage/github/mcp.py:38`). There is no HTTP client for the platform. The platform and the plugin meet through function calls, files and return values.

## Calls the plugin makes
Rows are contact points, not HTTP calls. "Platform calls plugin" means the platform imports the function named in `plugin.toml` and passes the objects of `ge_core` (outside the plugin).

| Contact point | What the plugin sends or receives | What it reads or returns (exact fields) | Call site |
| --- | --- | --- | --- |
| Run link in Slack text (no request) | `https://dev.standardenvs.com/benchmarks/analyses/{analysis_id}` as `Run: <url>` | n/a | `src/config/settings.toml:10`; `src/step/closing.py:43-44` |
| Sign-in base link (no request) | `https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in`; plugin adds `/callback` (Google) or `/github/callback` (GitHub) as `redirect_uri`, and posts the base in Slack when a renewal fails | n/a | `settings.toml:14`; `src/intake/sign_in.py:15-17`; `github_sign_in.py:23-25`; `renewal.py:30-31,43` |
| Platform calls `ingest(context, messages)` | `TriggerContext(plugin, project, state, token, issues)`; `TriggerMessage(attributes, data)` | Returns `TriggerBatch(events, state, retry_after)`. Each `TriggerEvent(key=<gmail message id>, verdict, issue)`. `verdict` is the field's own name (`packages/ge-core/src/ge_core/plugin_trigger.py:65`) and holds the run's input, which is the alert and no decision: `gmail_message_id`, `mailbox`, `sender`, `auth_result`, `source`, `source_ref`, `history` when there were earlier attempts, `subject`, `received_at`, `text`, `links`, `sites` (`src/intake/ingest.py:128-147`). | `plugin.toml:51`; `src/intake/ingest.py:63-71` |
| Platform calls `renew(context)` | `TriggerContext` | Returns the watch history id (int); raises on failure so the sweep shows it | `plugin.toml:53`; `renewal.py:34-44` |
| Platform calls `on_slack(context, press)` | `SlackPress(action, user, analysis_id, event_key, verdict, issue, outcome, ended_at)`; actions `run_again`, `close` | Returns `SlackAnswer(reply, event=None or TriggerEvent(f"{id}~again~{analysis_id}"), outcome={...})` | `plugin.toml:58`; `src/intake/slack_actions.py:17-32` |
| Platform calls sign-in `start` and `finish` | `start(context, state)`, `finish(context, code)` for `gmail` and `github` | `start` returns the provider's consent URL; `finish` stores secrets (see secret-manager.md) | `plugin.toml:66-74`; `sign_in.py:20,27`; `github_sign_in.py:34,68` |
| Platform calls sources `read`, `save`, `suggest` | `TriggerContext`; `save` also gets the list of rows | `SourcesView`, `SourcesSaved(state, view)`, `list[SourceSuggestion]`; raises `SourceError(field, message)` | `plugin.toml:81-83`; `src/intake/sources.py:144,181,203` |
| Platform calls step `before(ctx)` | `StepContext(plugin, analysis_id, target_ids, project, token, inputs, work)`; reads `inputs/event.json` | Returns `{"triage": {...files}, "executor": {...files}}` | `plugin.toml:133`; `src/step/opening.py:32-55` |
| Platform calls step `after(ctx, outcome)` | `StepOutcome(roles, error)`; each role has `ran`, `report`, `error`, `report_file(name)` | Returns `{"label", "pr_url", "why", "verdict", "handled"}`, kept on the run's event. Raising fails the run after Slack and the label are done. | `plugin.toml:134`; `src/step/closing.py:60-89` |
| Model for the agent | `config["configurable"]["model"]` and `["model_kwargs"]` handed to `init_chat_model` | The chat model. Endpoint and key are the platform's. | `src/graph/alert_triage/triage_run.py:176-181` |
| Reviewer model | Environment `GE_SUBAGENT_REVIEWER_MODEL`, `_PROVIDER`, `_BASE_URL`, `_API_KEY_FILE` | Model name and a chat model on that base URL; none if any is unset | `src/graph/alert_triage/execute/fixer.py:51,59-67` |
| Staged event | File `event.json` in the run's inputs | Keys `gmail_message_id, mailbox, sender, auth_result, source, source_ref, history?, subject, received_at, text, links, sites` | `src/intake/ingest.py:131-145`; `src/step/opening.py:37`; `closing.py:65` |
| Run instruction | Template with `{inputs}`, `{out}`, `{skill}`, `{skill_dir}`, `{model}`, `{target}` | n/a | `src/app/instruction.md`; `plugin.toml:151-155` |

## State the fake must keep
- Plugin state: key to `StateEntry(value, updated_at)`. Keys the plugin uses: `mail-sources` (JSON list of source rows, `sources.py:31,198`) and `gmail-history:<mailbox>` (history id as text, `ingest.py:80`). Its `updated_at` sets the re-list window (`ingest.py:21-23`). A returned `state` is stored only after every event is launched.
- Issue records: issue key `<source>:<ref>` to `IssueRecord(running, ended_at, outcome, event_key)` for the latest run (`record.py:73-92`). `outcome` is what `after` returned.
- Event keys are unique per plugin. A repeat key starts nothing and returns the old run (`ingest.py:113-119` comment; `ge_core/plugin_trigger.py:59-66` docstring).
- One run per event: `analysis_id`, inputs staged with `event.json`, two role homes, a shared `work` folder, a report folder per role holding the files named in `plugin.toml:146-149`.
- A Slack press payload shaped as above, only from the user in `plugin.toml:57`.
- Sign-in `state` that the platform checks before calling `finish`. That code is platform code (`services/api/src/ge_api/routers/plugin_sign_in.py:120-171`).

## What a verifier can read back
- The run's `after` result: `label` is one of `triage/pr`, `triage/no-action`, `triage/needs-you`; `pr_url` is `https://github.com/<repo>/pull/<n>` or null; `why`, `verdict`, `handled` (`closing.py:83-89`, `ending.py:25-28`).
- Whether the run failed: it fails only when `before` or `after` raises, or a role fails (`closing.py:81-82`).
- The stored cursor and `mail-sources`.
- The event row's key (the Gmail message id) and its verdict, and a second event for the same issue only after the retry rules in `record.py:73-92`.
- Run link text in the Slack message, as `Run: <url>`.

## Recorded bodies we hold
None. Tests build the objects inline: `tests/step_world.py:21-30` (an `event.json`), `tests/step_world.py:144` (a `StepContext`), `tests/test_intake.py:33,162,815` (`TriggerMessage`, `TriggerContext`, `SlackPress`). No file under `tests/data/` comes from the platform.

## Not known yet
- Whether the eval world needs a fake platform API at all. The plugin makes no request to it, so a fake would stand in for the worker and job runner that call the functions above. That is platform code.
- What the model endpoint behind `model_kwargs` and the reviewer `BASE_URL` accepts. The plugin only passes them to `init_chat_model`.
- The executor role (Claude Code) and its gateway. The manifest names it (`plugin.toml:29-38`); its calls are not in plugin code.
- Run status values and the card's "How it runs" settings. Not visible to the plugin.

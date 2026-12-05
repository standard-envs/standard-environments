# Slack

**Fake answers for:** slack.com, hooks.slack.com
**Hosts:** `slack.com/api` (outbound Web API), `hooks.slack.com` (reply URL, host side), and an inbound route that Slack calls.
**Plugin code:**
- `src/intake/slack.py:14-63` (the one client, `Slack.post`, `Slack.update`, `_call`, `escape`)
- `src/step/slack.py:25-75` (`announce`, `buttons`, `conclude`)
- `src/step/opening.py:26-42` (opening text, `announce` call)
- `src/step/closing.py:37-45,76` (closing text, `conclude` call)
- `src/intake/renewal.py:47-54` (Gmail watch failure notice)
- `src/intake/slack_actions.py:17-32` (what a button press does)
- Host side, outside the plugin: `web/src/app/api/slack/interactions/route.ts:10-28`, `services/api/src/ge_api/routers/plugin_slack.py:38-129`, `services/api/src/ge_api/services/plugin_slack.py:38-211`.

Config: channel `C0CFMNLB1PF` in `src/config/settings.toml:8`. Allowed presser `U0CFBL2LMLP` in `plugin.toml:57`. Bot token is the Secret Manager secret `alert-triage-slack-bot-token` (`src/intake/secret_store.py:15`), read fresh by `step/credentials.py:13-18`. All messages are top-level (no `thread_ts` anywhere).

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| POST `https://slack.com/api/chat.postMessage`, plain | Header `Authorization: Bearer <bot token>`. JSON `{"channel": "C0CFMNLB1PF", "text": "<text>"}`, no `blocks`. Text is `*Alert triage* · <source> <ref> · looking at: <masked, escaped subject>` for the opening, and `*Alert triage* · the Gmail watch could not be renewed, so new alerts will stop arriving.` plus an error line (plus `Sign in again: <url>` for a consent failure) for renewal. | HTTP 2xx and `ok == true`, else the call counts as refused. Reads `ts` (string) and keeps it. | `slack.py:58`; `step/slack.py:33`; `renewal.py:52` |
| POST `https://slack.com/api/chat.update` | Same header. JSON `{"channel", "ts": <kept ts>, "text": <closing text>}`, no `blocks` unless the ending needs you. | `ok == true` only. A refused update (non-2xx, or `ok` not true) means "post fresh" (the fourth row). An update whose answer is not JSON raises, `conclude` logs it, and nothing more is posted. | `slack.py:63`; `step/slack.py:71` |
| POST `chat.update` with blocks | As above plus `"blocks": [section, actions]` (see "Blocks" below). Sent only when the run ends needs-you. | Same. | `step/slack.py:67,71` |
| POST `chat.postMessage`, the closing text posted fresh | As the first row, with the closing text. It carries `blocks` only when the run ends needs-you; a ready or no-change ending is posted plain. Sent when there is no kept `ts` (opening post failed) or the update was refused. | Same. | `step/slack.py:67,73` |
| POST (Slack to us) `/api/slack/interactions`, relayed to API `POST /plugin-events/slack` | Form body `payload=<url-encoded JSON>`. Headers `X-Slack-Signature`, `X-Slack-Request-Timestamp`. See "Button press" below. | Host answers 200 with empty body, then works after the 200. | `route.ts:10`; `routers/plugin_slack.py:94` |
| POST `<response_url>` (must start `https://hooks.slack.com/`) | JSON `{"replace_original": true, "text": "<original text>\n<reply>"}` after an answered press, or `{"replace_original": false, "response_type": "ephemeral", "text": "<reply>"}` for a refused or empty press. No auth header. | `raise_for_status`; a failure is logged and dropped. | `routers/plugin_slack.py:38-58,91`; `services/plugin_slack.py:108-116` |

Error handling: `_call` (`slack.py:47-54`) calls `response.json()`, so a non-JSON body raises. A non-2xx status or `ok != true` logs `slack <method> refused: <status> <scrubbed error>` and returns None. `announce` and `conclude` catch every exception, log it masked, and never fail the run (`step/slack.py:36-37,74-75`). There is no retry and no `Retry-After` handling. Recorded error names in tests: `not_in_channel`, `invalid_auth`.

## Blocks
Needs-you only (`step/slack.py:49-61`). `text` carries the closing text too.
- Block 1: `{"type": "section", "text": {"type": "mrkdwn", "text": <closing text, cut to 3000 chars with "…">}}`.
- Block 2: `{"type": "actions", "block_id": "needs-you", "elements": [b1, b2]}`.
- b1: `{"type": "button", "action_id": "run_again", "text": {"type": "plain_text", "text": "Run again"}, "value": <json>, "style": "primary"}`.
- b2: same with `action_id: "close"`, text `Close as no action`, no `style`.
- `value` is the string `{"plugin": "alert-triage", "analysis_id": "<uuid>"}` on both.

## Closing text
Joined with newlines, then redacted and escaped (`& < >` only), empty lines dropped (`closing.py:44-45`):
1. `*Alert triage* · <ref>` plus ` · <verdict> at <level>` when a verdict exists.
2. The `## Summary` section of the triage report.
3. The outcome line: `Pull request ready for your review: #<n> <pr url>`, or `#<n> needs you: <why> <pr url>`, or `No change: <pr url or why>`, or `Needs you: <pr url or why>`.
4. `Run: https://dev.standardenvs.com/benchmarks/analyses/<analysis_id>`.

## Button press (host side)
- Signature: `v0=` plus hex HMAC-SHA256 of `v0:<timestamp>:<raw body>` with the API's `slack_signing_secret` (`services/plugin_slack.py:38-56`, `settings.py:201`). Older than 300 s is refused (401). With no secret set the route answers 404.
- Payload fields read (`services/plugin_slack.py:71-86`): `actions` (exactly one element), `actions[0].value` (JSON string with `plugin`, `analysis_id`), `actions[0].action_id`, `user.id`, `response_url`, and `message.text` (optional, defaults to empty). A bad shape or a non-Slack `response_url` makes the press silently ignored (still 200).
- `user.id` must be in `[slack] allowed_users`, else the reply is "Only the admins this plugin names may use these buttons."
- The run's `analysis_events` row must exist and have ended, else "That run is gone." or "still being filed".
- `close` labels the Gmail message and answers `Closed as no action by <@user>.`. `run_again` launches event key `<gmail id>~again~<analysis_id>` and answers `Running again, started by <@user>.`. Any other id answers `Nothing is done for '<id>'.`.

## State the fake must keep
- A message store per channel: on `chat.postMessage` assign a unique `ts` string shaped `<seconds>.<6 digits>` (recorded: `1794175346.192179`) and keep `text` and `blocks`.
- `chat.update` finds the message by `channel` plus `ts`, replaces `text`, and replaces `blocks` when sent. Text sent without `blocks` removes the old blocks: Slack's `chat.update` page says "If the `text` argument is provided and `blocks` are not provided, the `blocks` will be removed" (read 2026-11-13, docs.slack.dev/reference/methods/chat.update). So a needs-you message updated to a plain ending loses its buttons.
- Refusals, each HTTP 200 with `ok` false, named as Slack's method pages name them: `not_authed` (no token), `invalid_auth` (not the bot's token), `channel_not_found`, `message_not_found` (an update naming a `ts` the channel never issued), and `no_text` ("No message text provided", in both methods' error lists). The pages do not say when `no_text` is answered; the fake answers it for a call with neither `text` nor `blocks`. A chat call that is not a POST is logged and answered 405 without being carried out; what Slack answers there was not read, so that answer is the fake's own.
- Body encodings and the token (read 2026-12-04, docs.slack.dev/reference/methods/chat.postMessage and docs.slack.dev/apis/web-api/). Both methods list `application/x-www-form-urlencoded` and `application/json` as content types, so the fake reads a body as form fields when its `Content-Type` is the form one and as a JSON object otherwise (a JSON body with no `Content-Type` is read as JSON, which the fake allows and Slack's page says it does not). In a form, `blocks` and `attachments` are "a JSON-based array ..., presented as a URL-encoded string", so the fake decodes them and stores what a JSON post of the same message stores. The token: chat.postMessage says "Tokens should be passed as an HTTP Authorization header or alternatively, as a POST parameter", and the Web API page says "You cannot send your token as part of the query string or as an attribute in your posted JSON". So the fake takes a form body's `token` field as the credential, and a JSON body's `token` is not read (a JSON call with no header is `not_authed`). With both, the header is the credential (an empty `Authorization` header counts as sent) and the body's `token` is ignored; Slack's pages do not say which wins, so that choice is the fake's own. A query-string argument is not read.
- A request log that is only ever added to: each `chat.postMessage`, `chat.update` and `response_url` call with its body and time. An update overwrites the message, so the opening text survives only here. The logged body is the call's parsed arguments less any `token` field, whichever encoding carried it, and `{}` when the body was not an object; the raw body is never logged, so a credential sent in it never reaches `calls.jsonl`.
- The fake must serve `https://slack.com/api` (hard-coded default, `slack.py:14`) and `https://hooks.slack.com/` over TLS the plugin trusts. A `response_url` on any other host is dropped.
- To test presses, the fake must sign requests with the secret the API holds and send form-encoded `payload=`.

## What a verifier can read back
- Exactly one opening message per run in channel `C0CFMNLB1PF`, posted when the step starts, with `looking at:` in its text. Read from the request log, since the update replaces that text in the store.
- After a ready pull request: the same `ts` now reads `Pull request ready for your review: #<n> https://github.com/davidbzyk/general-environments/pull/<n>` and a `Run:` line. No blocks.
- After needs-you: same `ts`, text holding an outcome line that starts `#<n> needs you:` or `Needs you:` (the alert heading and the summary come before it), and two buttons `run_again` and `close`.
- If the update was refused, a second message holds the closing text and the first keeps its opening text.
- Updated in place: one carried-out `chat.postMessage` to the channel, one held message, and a carried-out `chat.update` whose `ts` is the one the post's logged answer gave. A ready text posted alone, with no update, was not updated in place.
- Which end the message claims: its lines shaped like an outcome line, each starting `Pull request ready for your review:`, `No change:`, `Needs you:` or `#<n> needs you:`. The free summary sits above the closing step's outcome line and may hold any line, so a message says ready only when it has such a line and every one is the ready headline: a summary line shaped like the ready one above a needs-you outcome claims nothing, and a ready message whose summary has a line starting another end's headline reads as not ready.
- After a press the host answered: the original message text plus one reply line naming `<@U...>`, without buttons. After a press it refused (a user not allowed, an empty press): the message and its buttons are unchanged, and the log holds one `response_url` call with `replace_original: false`.

## Recorded bodies we hold
- `tests/data/slack/post-message.json`: the answer to `chat.postMessage` (`ok`, `channel`, `ts`, `message` with `bot_id`, `app_id`, `team`, `bot_profile`, a `rich_text` block). Used by `tests/test_slack.py:13`.
- `tests/data/slack/update.json`: the answer to `chat.update` (`ok`, `channel`, `ts`, `text`, `message` with `edited`). Used by `tests/test_slack.py:14`.
- No recorded interaction payload and no recorded `response_url` exchange.

## Not known yet
- A real interaction payload: only the fields the host reads are known. Slack's Request URL setting is not in the repo; the web route is `/api/slack/interactions`.
- Whether `replace_original` with text only drops the buttons (the code comment says it does; not confirmed).
- The real `message.text` Slack sends for a block message.
- Rate-limit answers (`ratelimited`) are not handled, so their shape does not matter to the plugin.
- How the bot token is verified: the plugin only sends it; any scope check is Slack's.

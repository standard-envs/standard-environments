# Secret Manager

**Fake answers for:** secretmanager.googleapis.com
**Hosts:** secretmanager.googleapis.com (`src/intake/secret_store.py:10`).
**Plugin code:** `packages/plugins/alert-triage/src/intake/secret_store.py:54-71` (the only HTTP code), `src/step/credentials.py:13-18`. Callers are listed per secret below. Paths drop the leading `packages/plugins/alert-triage/`.

Every request sends `Authorization: Bearer <token()>` where `token` is `context.token` in the worker and the API (intake, renewal, Slack press, sign-ins) or `ctx.token` in the job (`before`, `after`). Both are Google access tokens handed in by the platform. The fake takes tokens the Google sign-in fake issued to the job's or the worker's account (google-sign-in.md). The project in the path is `context.project` or `ctx.project`, passed through unchanged (the tests use `proj`). No caller passes `base_url`. There is no retry in the file. Timeout is 30 s.

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| GET `/v1/projects/{project}/secrets/{name}/versions/latest:access` | `Authorization` header only | Status must be exactly 200, else `SecretError("reading secret <name> returned <status>")` (no body read). Then `payload.data`, decoded with standard `base64.b64decode`, then UTF-8. | `src/intake/secret_store.py:56-61` |
| POST `/v1/projects/{project}/secrets/{name}:addVersion` | json `{"payload": {"data": <standard base64 of the value>}}` | Status must be exactly 200, else `SecretError("adding a version of secret <name> returned <status>")`. The body is not read. | `secret_store.py:63-71` |

Both calls are made through `SecretStore`, which a caller opens fresh and closes (`secret_store.py:42-52`). Each read hits the network. Nothing is cached.

## Secrets by name (names only)
| Secret name | Constant | Read at | Written at |
| --- | --- | --- | --- |
| `alert-triage-gmail-oauth-client` | `GMAIL_CLIENT_SECRET` (`secret_store.py:11`) | `src/intake/gmail/mailbox.py:14,27` (every Gmail client and scope check) | `src/intake/sign_in.py:38` |
| `alert-triage-gmail-refresh-token` | `GMAIL_TOKEN_SECRET` (`:12`) | `mailbox.py:15,29` | `sign_in.py:37` |
| `alert-triage-gmail-web-client` | `GMAIL_WEB_CLIENT_SECRET` (`:14`) | `sign_in.py:23,31` | never |
| `alert-triage-slack-bot-token` | `SLACK_TOKEN_SECRET` (`:15`) | `src/intake/renewal.py:51`; `src/step/slack.py:27` via `credentials.py:17` | never |
| `alert-triage-github-oauth-client` | `GITHUB_CLIENT_SECRET` (`:17`) | `src/intake/github_sign_in.py:31` | never |
| `alert-triage-github-oauth-token` | `GITHUB_TOKEN_SECRET` (`:19`) | `src/step/opening.py:65` | `github_sign_in.py:74` |
| `alert-triage-github-app` | `GITHUB_APP_SECRET` (`src/step/credentials.py:8`, `src/intake/record.py:21`) | `src/step/opening.py:39`; `src/intake/record.py:56` (only when a recorded pull request is asked about) | never |

Who opens the store: `ingest.py:77`, `renewal.py:38`, `slack_actions.py:21`, `sign_in.py:22,30`, `github_sign_in.py:30,73`, `sources.py:147,190,207`, `step/closing.py:50,56`, `step/credentials.py:16`.

Field names inside the JSON secrets, from the code (no values):
- `gmail-oauth-client` and `gmail-web-client`: a `web` or `installed` object with `client_id` and `client_secret` (`consent.py:39-40`).
- `github-oauth-client`: `client_id`, `client_secret` (`secret_store.py:16`).
- `github-app`: `app_id`, `installation_id`, `private_key` (`src/intake/github_app.py:34-37`).
- `gmail-refresh-token`, `slack-bot-token`, `github-oauth-token`: plain text.

## State the fake must keep
- A project of secrets with versions. `latest` is the most recent version added; numbered versions `1..N` are also served at `GET /v1/projects/{project}/secrets/{name}/versions/{version}:access` (missing version number is 404, non-positive or non-numeric version is 400). A GET returns that version's bytes as standard base64 in `payload.data`. A version is any bytes, as the real `payload.data` is. One added as bytes that are not UTF-8 reads back as sent, and `state()` shows it as its base64, the form `payload.data` carries, because the verifier's credential search would find a run of U+FFFD in unrelated texts. The plugin itself sends only UTF-8 (`secret_store.py:63-71`).
- `addVersion` appends a new latest version and answers 200. The next GET must return it. Sign-in relies on this: two adds, then the next intake reads the new pair.
- An intake or a run reads `gmail-oauth-client`, `gmail-refresh-token`, `slack-bot-token` and `github-app`, so those four must exist. `gmail-web-client` and `github-oauth-client` matter only if a sign-in is exercised. `alert-triage-github-oauth-token` may be absent. The plugin copes with its absence: a non-200 makes `before` run with no GitHub login (`opening.py:64-67`). The test stub says 404 (`tests/test_opening.py:86`), but that is the stub's text, not a recording.
- The token is not checked by the plugin. The fake checks it: the world gives it a function that says which account holds a token (the sign-in fake's `holder`), and a scenario gives it the secret names each account may read and add versions to, as the infra split below does. A token no account holds (never issued, or expired), or one sent without the `Bearer` scheme, gets 401, an `addVersion` whose `payload.data` is empty or not base64 400, a host other than the one above 404, a name outside the account's list 403 (an account the scenario lists no names for has an empty list), and a secret or version the project lacks or a project the fake does not serve 404. Accepted scopes per method (`SCOPES`, verified 2026-12-04):
  - `access` (`https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets.versions/access`): `cloud-platform`.
  - `addVersion` (`https://docs.cloud.google.com/secret-manager/docs/reference/rest/v1/projects.secrets/addVersion`): `cloud-platform`.
  A live token without an accepted scope gets 403 `PERMISSION_DENIED` (`ACCESS_TOKEN_SCOPE_INSUFFICIENT`), before the secret is looked for. Each refusal's body is the `{"error": {"code", "message", "status"}}` envelope Google's APIs use, not a recording of Secret Manager.
- A 200 to `:access` also carries the version's `name`, and a 200 to `:addVersion` a version resource (`name`, `createTime`, `state`). Neither is read by the plugin and neither is checked against the real service.
- The request log names the method (`access` or `addVersion`), the secret, the account and, on a 200, the version number. It never holds a token or a value.
- Access split in infra (outside the plugin): the job's account reads the five names in `infra/control-plane/dev/alert_triage.tf:6-16`; the worker's account reads six and adds versions to three (`infra/control-plane/dev/plugin_trigger.tf:17-36`). `tests/test_infra_names.py:19-35` ties the five to the code.

## What a verifier can read back
- After a Gmail sign-in finishes: `alert-triage-gmail-refresh-token` has a new latest version equal to the refresh token the Google fake issued, and `alert-triage-gmail-oauth-client` has a new latest version equal to the web client JSON, written in that order.
- After a GitHub sign-in finishes: `alert-triage-github-oauth-token` has a new latest version equal to the access token the code was traded for.
- No other secret is ever written. A run that changes a version of any other name is a defect.
- The request log: which names were read, and by which token. `alert-triage-github-app` is read by `before` on every run.

## Recorded bodies we hold
None. No file under `tests/data/` is a Secret Manager answer. Every test replaces `SecretStore` with a stub (`tests/test_intake.py:741,800,872,916`, `tests/test_opening.py:86`, `tests/test_closing.py:350`). The request and answer shapes above come from `secret_store.py` alone and have not been checked against the real service.

## Not known yet
- The real error bodies and statuses for a missing secret, a disabled version, or a caller without access. The plugin reads only the status code.
- Whether the real service answers `addVersion` with 200 and a version resource. The plugin checks only the status.
- Whether a real answer to `:access` carries other fields the plugin would trip on. It reads only `payload.data`.
- How the plugin reaches a fake host. `DEFAULT_BASE_URL` is a constant and no caller overrides it (`ingest.py:77` and the others). The README's mention of retries on Secret Manager errors does not match this file, which has none.
- The project id a run carries. It comes from the platform (`context.project`, `ctx.project`), so the fake must serve whatever the eval's platform gives.

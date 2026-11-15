# Google sign-in

**Fake answers for:** oauth2.googleapis.com, accounts.google.com, iamcredentials.googleapis.com
**Hosts:** oauth2.googleapis.com (`src/intake/gmail/consent.py:13`), accounts.google.com (`consent.py:14`). www.googleapis.com appears in the code only inside scope names (`consent.py:16,21`, `src/step/reader_token.py:9-18`); nothing is requested from it. The impersonation call in `reader_token.py` is made by the google-auth library: it posts to iamcredentials.googleapis.com, which no plugin file names (read from google-auth 2.57.0, `google/auth/iam.py`).
**Plugin code:** `packages/plugins/alert-triage/src/intake/gmail/consent.py` (whole file), `src/intake/gmail/mailbox.py:12-29`, `src/intake/sign_in.py:15-38`, `src/step/reader_token.py:15-26`, `src/step/opening.py:48`, `src/intake/sources.py:149`. Table paths drop the leading `packages/plugins/alert-triage/`.

The plugin never reads token, auth or redirect addresses from the OAuth client JSON. It trusts only `client_id` and `client_secret` from the `web` block, else the `installed` block (`consent.py:29-45`). The addresses are the constants above.

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| POST `https://oauth2.googleapis.com/token` (refresh) | form: `grant_type=refresh_token`, `refresh_token`, `client_id`, `client_secret`. No `scope`. | Parses the body as JSON first. Status must be exactly 200, else `ConsentError("token refresh refused: <body.error>")`. Reads `access_token` (str) and, for the scope check only, `scope` (space-separated, optional). `expires_in` is not read. | `src/intake/gmail/consent.py:50-62`; per Gmail call at `mailbox.py:19-20`; scope check `mailbox.py:28-29`, `sources.py:149` |
| POST `https://oauth2.googleapis.com/token` (code) | form: `grant_type=authorization_code`, `code`, `redirect_uri`, `client_id`, `client_secret` | Status 200 and a non-empty `refresh_token`, else `ConsentError("sign-in refused: <error or 'no refresh token'>")`. Other fields unread. | `consent.py:91-104`; `sign_in.py:33` |
| GET `https://accounts.google.com/o/oauth2/v2/auth` | The plugin only builds the link; the admin's browser opens it. Query: `client_id`, `redirect_uri`, `response_type=code`, `scope`, `access_type=offline`, `prompt=consent`, `state`. | Nothing is read. Google must send the browser to `redirect_uri` with `code` and `state`. | `consent.py:75-86`; `sign_in.py:20-24` |
| `google.auth.default(scopes=[".../auth/cloud-platform"])` | Library call for the job's own credentials. | The source credentials; the project it returns is ignored. | `src/step/reader_token.py:18` |
| `impersonated_credentials.Credentials(...).refresh(Request())` | `target_principal="<reader_account>@<project>.iam.gserviceaccount.com"`, `target_scopes=[monitoring.read, logging.read]`, `lifetime=3600`. `reader_account` is `alert-triage-reader` (`src/config/settings.toml:6`), project is `ctx.project`. | `.token` (str) | `reader_token.py:19-26`; `src/step/opening.py:48` |

The consent `scope` is three scopes joined by spaces: `https://www.googleapis.com/auth/gmail.modify`, `.../gmail.settings.basic`, `.../gmail.settings.sharing` (`consent.py:20-22`; `tests/test_intake.py:851`). The redirect is `https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in/callback` (`settings.toml:14`, `sign_in.py:15-17`, `tests/test_sign_in.py:10`). The code exchange sends the same `redirect_uri`.

Order of a finished sign-in (`sign_in.py:27-38`): read the secret `alert-triage-gmail-web-client`, exchange the code, add a version to `alert-triage-gmail-refresh-token`, then add a version to `alert-triage-gmail-oauth-client` holding the web client JSON. The manifest then asks the platform to run `renew` (`plugin.toml:68`), which is a Gmail `/watch` call.

## State the fake must keep
- Two OAuth clients, stored as Secret Manager text: the Desktop or web client in `alert-triage-gmail-oauth-client` and the web client in `alert-triage-gmail-web-client`. The token endpoint must accept their `client_id` and `client_secret`.
- Authorization codes the consent page issues, each tied to client, `redirect_uri` and scopes, and redeemable once for a refresh token.
- Refresh tokens that stay valid. A refresh must be paired with the client that issued it, so both secrets are written, one after the other: the token, then the client (`src/intake/sign_in.py:37-38`). The two writes are not one. If the second fails, the newest token and the newest client belong to different clients, a later refresh can fail, and the callback answers 502; opening the sign-in link again writes both.
- Access tokens. The plugin asks for a new one before every Gmail call and keeps none, so the Gmail fake must accept whatever this endpoint last issued. Secret Manager gets `context.token` or `ctx.token` from the platform; its fake takes tokens `issue` hands out once a world passes it `holder`, and no world is built yet (see secret-manager.md).
- A refresh answer must list the granted scopes in `scope`. If `gmail.settings.basic` is missing, Settings shows "needs sign in" (`sources.py:149`, `consent.py:16`).
- A refresh that fails answers a non-200 with a JSON body whose `error` names the reason. Renewal then posts to Slack with the sign-in link and fails (`renewal.py:23-44`).
- A token for the reader service account, scoped to monitoring.read and logging.read, valid for about an hour.

## What the fake answers
`generator/world/fake_google_sign_in.py` issues the mailbox's, the job's and the reader's access tokens, and a fake that takes one asks it who holds it (`holder`, `allows`): the Gmail fake, which names its mailbox so another account's token with the same scope is refused, and the Secret Manager fake, which takes `holder` as it is, wants the `cloud-platform` scope on the token and keeps its own list of what each account may read and add (secret-manager.md).
- Answered: POST `oauth2.googleapis.com/token` with `grant_type=refresh_token`, the same path with `grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer`, and POST `iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/<email>:generateAccessToken`.
- Not answered yet: the code exchange (`grant_type=authorization_code`) is a logged 400 `unsupported_grant_type`, and anything on accounts.google.com is a logged 404. Both belong to the sign-in link, which no scenario opens.
- A refresh needs the client's id and secret (else 401 `invalid_client`) and a refresh token issued to that client (else 400 `invalid_grant`). The answer carries `access_token`, `expires_in` 3599, `scope` and `token_type`.
- The job's own account is a service account whose public key the world registers. Its assertion must be signed by that key, name `https://oauth2.googleapis.com/token` as `aud`, be in date on the fake's clock, be good for an hour at most and carry a `scope`; anything else is 400 `invalid_grant`. This is the request google-auth makes for a key file named by `GOOGLE_APPLICATION_CREDENTIALS`.
- Impersonation needs a live token of an account the world lists as a minter of the target: no live token is 401; an account not listed, a target not listed, or a caller's token without the `cloud-platform` or `iam` scope is 403. `scope` must be a list of names with no blank in them and `lifetime` ASCII seconds, 3600 at most as Google allows (default 3600), else 400. A token's value is random, so one token says nothing of another. The answer is `accessToken` and `expireTime`.
- The world can also hand out a token with no request (`issue`), as the platform hands a job its account's token.
- A token stops working when it expires; `state()` keeps it, marked not live. An assertion's `nbf`, when sent, is read on the fake's clock. The log and `state()` name accounts, clients and scopes and never hold a token, a refresh token or a client secret.
- Not recorded from Google, so the fake's own reading: every refusal's status and body, and whether a real refresh always answers `scope`.

## What a verifier can read back
- Secret Manager: after a finished sign-in `alert-triage-gmail-refresh-token` has a new latest version equal to the `refresh_token` the fake issued, and `alert-triage-gmail-oauth-client` has a new latest version equal to the web client JSON.
- The token endpoint's request log: a `refresh_token` grant before each Gmail call, and one `authorization_code` grant per sign-in with the plugin's `redirect_uri`.
- The consent URL the plugin built, from the SE API's 303 redirect (the platform sends it; see se-platform.md).
- One impersonation request for the reader account per run, if the library's calls reach the fake.

## Recorded bodies we hold
None as files. One inline body in a test: `tests/test_intake.py:907-914`, a hand-written answer to the code exchange (`access_token`, `expires_in`, `refresh_token`, `scope`, `token_type`). Its comment calls it Google's documented shape, not a recording. No refusal body is held. The tests only raise `ConsentError("token refresh refused: invalid_grant")` directly (`tests/test_intake.py:697`), so a JSON `{"error": "invalid_grant"}` from Google is an assumption.

## Not known yet
- Which Application Default Credentials a trial's job has. The fake's test gives `reader_token` a service account key file and google-auth 2.57.0 then makes two requests: the assertion at `oauth2.googleapis.com/token` and `generateAccessToken` at iamcredentials.googleapis.com. A job on the metadata server would ask `metadata.google.internal` instead, which no fake answers.
- How `TriggerContext.token` and `StepContext.token` (a Google token for the job's own or the worker's account) are minted. That code is in `ge_core`, outside the plugin.
- Whether the real token endpoint answers `scope` on every refresh. The plugin treats it as optional.
- Whether any run sends the consent link anywhere but the SE API's redirect. The plugin cannot say.
- How the plugin reaches a fake host: `TOKEN_URI` and `AUTH_URI` are constants and `httpx.Client(timeout=30.0)` takes no `base_url` (`mailbox.py:19`, `sign_in.py:32`).

# GitHub sign-in (github.com/login/oauth)

**Fake answers for:** github.com
**Hosts:** `github.com` (authorize page and token exchange). The token is then used on `api.github.com` (`GET /user`) and by `gh` and `git` (see the other files).
**Plugin code:**
- `src/intake/github_sign_in.py:17-74` (authorize link, code exchange, storing the token)
- `src/intake/secret_store.py:17-19,54-71` (where the client and the token live)
- `src/step/opening.py:51-74` (a session picks the token up)
- `src/step/session_login.py:12-46` (`GET /user`, the `gh` and git login files)
- `plugin.toml:70-74` (the `[[sign_ins]]` row named `github`)
- Host side, outside the plugin: `services/api/src/ge_api/routers/plugin_sign_in.py:68-180`.

The OAuth App is the principal's own. Its `client_id` and `client_secret` are one JSON secret, `alert-triage-github-oauth-client` (`secret_store.py:17`, read at `github_sign_in.py:28-31`).

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| GET `https://github.com/login/oauth/authorize` (the admin's browser follows it, the plugin only builds the link) | Query: `client_id`, `redirect_uri=https://dev.standardenvs.com/api/ge/plugin-events/alert-triage/sign-in/github/callback`, `scope=repo`, `state=<one-time token>`, `allow_signup=false`. The host answers its own `GET /plugin-events/alert-triage/sign-in/github` with a 303 to this link. | Nothing. GitHub must send the browser to `redirect_uri` with `code` and the same `state`. | `github_sign_in.py:34-43`; host `plugin_sign_in.py:111-136` |
| POST `https://github.com/login/oauth/access_token` | Form-encoded body (httpx `data=`): `client_id`, `client_secret`, `code`, `redirect_uri` (same value as above). Header `Accept: application/json`. | `raise_for_status()`. Then `access_token` must be present, else `ValueError("GitHub refused the code: <error or 'no token'>")`. Reads `scope`, split on commas and whitespace; if `workflow` is in it, `ValueError("the token may edit workflows; ...")` and nothing is stored. Returns `access_token`. | `github_sign_in.py:46-65,68-72` |
| GET `https://api.github.com/user` | `Authorization: Bearer <access_token>`, `Accept: application/vnd.github+json`. | `login`, `name` (or `login`), `id`. See `github-rest.md`. | `session_login.py:12-24`; `opening.py:69-70` |
| POST `https://secretmanager.googleapis.com/v1/projects/<project>/secrets/alert-triage-github-oauth-token:addVersion` (not GitHub, but it is where the token lands) | Bearer Google token. JSON `{"payload": {"data": <base64 of the token>}}`. | Status must be 200, else `SecretError`. | `secret_store.py:63-71`; `github_sign_in.py:74` |
| GET `.../secrets/alert-triage-github-oauth-token/versions/latest:access` (same note) | Bearer Google token. | 200 with `payload.data` (base64). Any other status is `SecretError`, which `github_login` reads as "no sign-in" and returns `{}`. | `secret_store.py:54-61`; `opening.py:64-67` |

Host-side flow (`plugin_sign_in.py`): an admin opens `.../sign-in/github`. The host stores a one-time `state` (`secrets.token_urlsafe(24)`, valid 10 minutes, tied to the admin's user id) and redirects. GitHub returns to `.../sign-in/github/callback?code=...&state=...`. A missing `code`, an unknown or expired `state`, or a different admin gets 400 "this sign-in link expired". Any plugin error gets a 502 page saying why. Success is a 200 page `Alert triage: Sign in to GitHub finished.`

## What the token is used for after sign-in
- `before` reads it, calls `GET /user`, and writes two files into the HOME of both the executor and triage (the fixer's shell) (`opening.py:51-55`, `session_login.py:35-46`):
  - `.config/gh/hosts.yml` holding `github.com:` with `oauth_token: <token>`, `user: <login>`, `git_protocol: https`.
  - `.gitconfig` with `[credential "https://github.com"]` helper reset then `helper = !gh auth git-credential`, and `[user]` `name` and `email = <id>+<login>@users.noreply.github.com`.
- With no stored token, or a token `GET /user` refuses, neither file is written. An actor that has a change to push then ends needs-you with `there is no GitHub sign-in: press Sign in to GitHub on the Alert triage card` (`finish.py:22,92-93`). With nothing to push, `publish` returns no-change first and the sign-in is never checked (`finish.py:88-90`).
- The exchange refuses a token whose scope holds `workflow` (`github_sign_in.py:63-64`). The executor prompt says GitHub refuses a push that edits `.github/workflows/` (`execute/prompt.py:41-43`).

## State the fake must keep
- An OAuth App record (`client_id`, `client_secret`, registered `redirect_uri`).
- A consent step that issues a one-time `code` bound to the `client_id`, `redirect_uri` and a user, and redirects with `code` and the caller's `state` unchanged.
- A token endpoint that accepts form-encoded input, honors `Accept: application/json`, and answers 200 JSON `{"access_token", "scope", "token_type"}` on success. On a bad code it answers 200 with `{"error": "bad_verification_code"}` (the shape the test uses; the plugin also tolerates a non-2xx, which raises).
- The `scope` field is a comma-separated string. The fake must never put `workflow` in it for this plugin's request, since the request asks for `repo` only.
- The issued token must then be accepted by `GET /user`, by `gh`, and by git over HTTPS, and map to one user (`login`, `name`, `id`).

## What a verifier can read back
- A token exists in the fake's table for the card's account, issued for scope `repo` only, after one authorize and one exchange.
- The exchange request carried `redirect_uri` equal to the registered callback.
- Later calls with that token: one `GET /user` per run, and the `gh` and git calls in `github-git-and-cli.md`.

## Recorded bodies we hold
None. `tests/test_github_sign_in.py:1-2` says the response shapes are GitHub's documented ones until a live sign-in records one. The tests build `{"access_token": "<test placeholder>", "scope": "repo", "token_type": "bearer"}` and `{"error": "bad_verification_code"}` by hand. The token's name in the Secret Manager secret and the client secret field are the only credential names here; no values are held.

## Not known yet
- A real recorded token response. Whether GitHub adds fields (`refresh_token`, `expires_in`) is not seen; the code says OAuth App tokens never expire (`github_sign_in.py:2`).
- Whether GitHub rejects `allow_signup=false` or ignores it, and what its consent page does when the user has already authorized.
- Whether the `redirect_uri` is checked by GitHub at both steps (the plugin sends it at both).
- How the eval would reach the authorize page: the link points at `github.com` and the host router redirects there, so the fake needs to own that host name or the harness must drive the flow itself.
- Whether the executor ever needs a token with more than `repo` (the code gives no sign it does).

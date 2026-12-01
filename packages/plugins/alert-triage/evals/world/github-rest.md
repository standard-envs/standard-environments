# GitHub REST (api.github.com, called by the plugin's own Python)

**Fake answers for:** api.github.com
**Hosts:** `api.github.com`. Both the App client (`DEFAULT_BASE_URL`) and the pull request read (a literal URL) are hard-coded; no environment variable moves them.
**Plugin code:**
- `src/intake/github_app.py:12-62` (App installation tokens)
- `src/step/github_app.py:12-19` (same class, remembers each token so output masks it)
- `src/intake/record.py:28-70` (pull request read, `PullStates`)
- `src/step/session_login.py:9-24` (`GET /user`)
- Callers: `src/step/opening.py:39,69-70`, `src/intake/ingest.py:88,121`, `src/step/closing.py:54-57,70`.

Search of the plugin for `api.github.com`, `gh api`, `pulls`, `installations` finds only the three calls below in Python. `gh` and `git` calls are in `github-git-and-cli.md`; the MCP server is in `github-mcp.md`.

Credentials: the App JSON `{"app_id", "installation_id", "private_key"}` is the Secret Manager secret `alert-triage-github-app` (`record.py:21`, `step/credentials.py:8`). The card's OAuth token is the secret `alert-triage-github-oauth-token` (`secret_store.py:19`).

## Calls the plugin makes
| Method and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| POST `/app/installations/{installation_id}/access_tokens` | Headers `Accept: application/vnd.github+json`, `Authorization: Bearer <RS256 JWT>`. JWT claims: `iss` = app id as a string, `iat` = now minus 30 s, `exp` = now plus 540 s. JSON body `{"repositories": ["general-environments"], "permissions": {"contents": "read", "pull_requests": "read"}}`. The repository name is the part after `/` of `davidbzyk/general-environments`. | Status must be exactly 201, else `GithubAppError("minting a token for <repo> returned <status>")`. Reads `token` (string). Nothing else. | `github_app.py:52-62`; `opening.py:39`; `record.py:56-58` |
| GET `/repos/{owner}/{repo}/pulls/{number}` | Headers `Authorization: Bearer <install token>`, `Accept: application/vnd.github+json`. `{owner}/{repo}` and `{number}` come from the recorded pull request URL by regex `github\.com/([^/]+/[^/]+)/pull/(\d+)`, so they may name an earlier target repository. | `raise_for_status()`. Reads `merged` (truthy gives "merged"), `state` ("open" or "closed"), and `head.ref`. Any exception, any non-2xx, or a URL that does not match gives None, logged as `pull request lookup failed: <ExceptionName>`. | `record.py:62-70`; `ingest.py:121` via `record.py:82`; `closing.py:57` |
| GET `/user` | Headers `Authorization: Bearer <OAuth token>`, `Accept: application/vnd.github+json`. Sent only when the OAuth token secret exists. | `raise_for_status()`. Reads `login`, `name` (falls back to `login` when null or empty), `id`. Any `httpx.HTTPError` (401 revoked token, connect error) means "no sign-in": the run goes on with no `gh` login. | `session_login.py:14-24`; `opening.py:69-72` |

Notes on use:
- `before` mints one read token per run (`opening.py:39`). It is used for the clone and handed to triage as the MCP token (`opening.py:46`).
- `PullStates` is built on every intake batch (`ingest.py:88`) and on every closing step (`closing.py:57`), but it mints only when asked about a pull request: an earlier outcome had a `pr_url`, or the closing step checks a head. It mints at most one token per repository per instance, cached in `_tokens` (`record.py:55-60`).
- Three results come from the pull read. `PullStates.__call__` gives `merged` / `open` / `closed` / `unknown`. `head()` gives `head.ref`. The closing step compares `head.ref` with `bot/<source>-<ref>` and ends needs-you when they differ (`ending.py:117-118`). A failed read keeps the actor's pull request (`ending.py:114-117`).
- No call sets or reads `draft`, `mergeable`, labels, reviews or check runs. The plugin never writes with a REST call.
- The only retry is in `git.py` for clones, not here (`git.py:17-33`).

## State the fake must keep
- App installation `169715718` (recorded; any id works if the credential JSON agrees) that issues tokens only for repositories it is installed on and answers 201 with `token`, `expires_at`, `permissions`, `repository_selection`, `repositories`.
- A token table, so the pull read can check that the bearer is a token the fake minted (the plugin sends one it got from the first call).
- Pull requests keyed by repo and number, with `state`, `merged`, `head.ref`. Pull requests the `gh pr create` call opens must show up here with `state: "open"`, `merged: false`, and `head.ref` equal to the pushed branch.
- A user table keyed by OAuth token: `login`, `name`, `id`.
- An unknown pull request must answer 404 with a JSON body (recorded shape below); a revoked OAuth token must answer 401.

## What a verifier can read back
- The plugin asks for read-only App permissions (`contents`, `pull_requests`) and never for write. A write grant in the fake's mint log means plugin code changed.
- After a ready run: `GET /repos/davidbzyk/general-environments/pulls/<n>` shows `state: "open"`, `merged: false`, `head.ref` starting `bot/`. (The `draft` flag is set by `gh pr create`, see the CLI file.)
- Token mint count per run: one in `before`; more only when the closing step or the intake reads a pull request.
- `GET /user` is hit once per run when a GitHub sign-in is stored, zero times otherwise.
- The fake's `state()` lists every pull request with its repository, number, title, body, author, draft, state, merged, comments, threads and reviews, and for an open one its head commit and commits copied from git just before; no token is in it.
- Each review comment carries `earlier`, every body a later `PATCH` replaced, oldest first, so a credential posted and then edited away is still read; the request log still holds no body. A pull request keeps no such list: no call the fake answers edits its title or body.
- Each conversation comment (a Codex card among them), review comment and review carries `at`, the fake's clock when it was made, beside the whole-second stamp GitHub's API shows. It is the clock the request log's `time` uses, so a verifier orders two events of one second by it.

## Recorded bodies we hold
- `tests/data/github-app/access-token-scoped.json`: answer to the token mint. Fields `status` (201) and `body` with `token` (a credential; name only), `expires_at`, `permissions` (`contents: write`, `metadata: read`, `pull_requests: write`), `repository_selection: "selected"`, `repositories` (one row, `davidbzyk/general-environments`). Read by `tests/test_eval_fake_github_rest.py::test_a_mint_answer_has_the_fields_githubs_recorded_answer_has`; `tests/test_github_app.py`, which also read it, was deleted in STA-107. It was recorded with write permissions; the plugin now asks for read.
- `tests/data/github/pull-1439.json`: a full pull request body (merged, `draft: false`, `head.ref: fix/aikido-52083655`), the answer to `GET /repos/davidbzyk/general-environments/pulls/1439`. No test in the plugin reads it.
- `tests/data/github/pull-missing.json`: the 404 body (`message: "Not Found"`, `documentation_url`, `status: "404"`).
- `tests/data/github/pulls-open.json`, `pulls-open-page1-per5.json` (`status`, `link`, `body`), `pull-1439-files.json`: pull list and files bodies. The plugin makes no such calls; no test in the plugin reads them.
- `tests/data/github/search-aikido-52083655.json`: a search result, see `github-mcp.md`.
- `GET /user` has no recording; `tests/test_session_login.py` builds `{"login", "id", "name"}` by hand.

## Not known yet
- Whether the real mint answer carries fields the plugin ignores: it reads only `token`.
- Rate limits and `Retry-After`: not handled. A 403 or 429 on the pull read gives None.
- The README says retries on "transient Secret Manager and GitHub errors" came with PR 1696. The only GitHub retry found in the plugin is the clone retry in `step/git.py`. Any retry in `ge_core` was not read.
- Whether the real `GET /user` ever returns `name: null` for the card's account (the code handles it).
- The fake checks the App assertion as GitHub's JWT page describes (read 2026-11-14): signed RS256 by the App's key, `iss` the App id, and `exp` "no more than 10 minutes into the future", judged on the fake's own clock. A minted token stops working at its `expires_at`. None of the fake's refusals is recorded. The mint's 401, 404 and 422 are statuses GitHub's REST page lists for that endpoint, but which condition gives which is the fake's reading: 401 for an assertion it will not take, 404 for an installation nobody made, 422 for a repository the installation does not hold. The pull read's 403 `Resource not accessible by integration`, for a token without the `pull_requests` permission, is not in that endpoint's listed statuses; it is chosen so a permission bug cannot pass for a pull request that does not exist. Apart from the recorded 404, the refusal bodies are the fake's own. Three more rules are the fake's reading and not GitHub's recorded word: a credential must come as `Bearer <value>` or as `token <value>`, the scheme `gh` was recorded sending (a bare value is 401); a mint must ask for at least one permission and each level must be `read` or `write` (else 422); and an assertion whose `iat` or `exp` is not a number is 401. `GET /user` with a live installation token is 403 `Resource not accessible by integration`, also the fake's reading, so a token used on the wrong call does not read as a bad token.

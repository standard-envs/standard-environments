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

## Other reads the fake answers
`gh` and the agent's own `gh api` calls send these with the fixer's sign-in or with no credential (STA-384 rows R5, R7, R8 and G11).

| Method and path | Who may read | Answer |
| --- | --- | --- |
| GET `/repos/{owner}/{repo}/pulls/{number}` | One rule for this read, the review-round routes and `/search/issues`: a sign-in reads the pull requests of its own repositories among those the world holds, a live App token those of the repositories it was minted for. Another repository is a 404, so search never lists a pull request this read would refuse. An App token without `pull_requests` is a 403, whether or not the pull request exists. A search judges its token once, when it arrives. | The body `pull-1439.json` records, with its keys at every level. `Gh.rest_pull` builds it from the facts the graph's pull request read uses, so REST and GraphQL agree on one pull request. Git is read first, so the head commit, merge test and diff counts are the branch's now. |
| GET `/` | Anyone. A credential nobody holds, or one expired, is the recorded 401 `Bad credentials`. | The 33 keys `root.json` records. Only a sign-in's answer carries `X-Oauth-Scopes`. |
| GET `/rate_limit` | As `/`. | `resources` and `rate` in the recorded shape: the 5 resources `rate-limit.json` shows with no credential, the 15 of `rate-limit-signed-in.json` with one. Each has `used` 0, `remaining` its limit and `reset` an hour ahead on the fake's clock, since the fake refuses nothing for rate. |

A `/search/issues` item's `user` is the same REST account as the pull request read's. A pull request read that asks for the diff or patch media type (`gh pr diff`) is a 404 logged as `unknown_route`: the world holds no diff text, and `gh` would print the JSON body as the diff.

## The fake's own choices in the pull request body
- `id` is the number, and `node_id` the graph's `PR_eval<n>`. `merge_commit_sha`, `milestone`, `auto_merge`, `rebaseable`, `assignee` and `active_lock_reason` are null, the label, assignee and reviewer lists empty, and `locked` false: the world holds none of them.
- `merged_by` is the repository's owner, since `close_pull` names no actor.
- A key only a pushed commit gives is left out while the world holds no commit for that branch: `head.sha` and `base.sha`, `statuses_url` and `_links.statuses`, and `commits`, `additions`, `deletions` and `changed_files`, which need both. GitHub never answers these null or 0 for a real branch. A run's pull request always has them: it comes only from `gh pr create`, which the fake refuses unless both branches are pushed, and the fake copies both commits as it opens one (orchestrator ruling, 2026-12-05). Only a world without git, or a pull request a test seeds with `open_pull` on a branch never pushed, lacks them.
- A Bot account has no `id` or `avatar_url`: GitHub derives both from the App's number (`gitar-bot`'s picture is `/in/827041` in `tests/data/gh/rest-reviews.json`), which the world does not hold. Its other keys are the recording's.
- `head.repo` and `base.repo` are one repository. Its `id` is its place among the installations' repositories (`R_eval<n>`). It is private and no fork, with an empty description and homepage, no language, and every count and its size 0, except `open_issues_count`, which counts its open pull requests as GitHub counts them among issues. `has_projects` and `allow_forking` are true, as recorded.
- The repository's `created_at` is its earliest pull request's `created`, and `pushed_at` and `updated_at` are the last push any of its pull requests saw (orchestrator ruling, 2026-12-05). A repository always predates its first pull request, so no pull request contradicts these.
- An App token's 200 on `/` is inferred from the no-credential answer, not recorded.
- An App token's `/rate_limit` is the sign-in's 15 resources, also not recorded.

## Calls the target gate makes
| Method and path | What sends it | What the fake answers | Call site |
| --- | --- | --- | --- |
| GET `/repos/{owner}/{repo}/releases` | `mise` (2026.3.9) in the target gate, from the pinned `aqua:cli/cli` version the target's own test uses (`"0.0.1-not-a-release"`). No credential and no query string. | For a repository with a recorded list (`tests/data/github/releases/<owner>/<repo>.json`), 200 with that list whole, one page, no `Link` header. Any other repository: 404 with GitHub's `Not Found` body. | The pin is `MISSING_TOOL` at `cli/tests/test_pre_push_mise_task.py:28`, written into `mise.toml` at `:1897` and `:2044`; mise `src/backend/aqua.rs:97-106` (its asset check makes this call) |
| GET `/repos/{owner}/{repo}/releases/tags/{tag}` for `0.0.1-not-a-release` and `v0.0.1-not-a-release` | `mise` installing the pinned version, after the list. | Not served: the unknown-route 404 (`fake_github_rest.py` `_route`), the status GitHub gives for a tag that does not exist. | mise `src/github.rs:275-281` (`get_release_`) |

Notes on use:
- The three calls in the first table are the plugin's own Python. This section covers the calls mise makes for the gate. The gate's `gh` and `git` calls are in `github-git-and-cli.md`.
- The fixture is the first three entries of GitHub's answer to `GET /repos/cli/cli/releases?per_page=100`, taken with one `gh api -i` call on 2026-12-03. It is not the full list: a scenario that needs an older release must add its own fixture. Each entry is kept whole, with every field and every asset, because mise reads the first entry's asset names to detect checksum, attestation, SLSA, cosign and minisign features.
- Repository names match exactly, as every route in this fake does; GitHub ignores case. The target pins `cli/cli` in lower case, so no case reaches the difference. Matching case-blind in one route would leave the rest inconsistent, so it belongs in one change across every route, outside this PR.
- The fake has no pagination: it answers one page and sends no `Link` header. mise reads one page of a release list unless `MISE_LIST_ALL_VERSIONS` is set (mise `src/github.rs:142-161`), and no file in this repository sets it. Real GitHub sends `Link` to page 2, so the fake differs there, and nothing reads past that page.
- A repository with a recorded list gets it, and any other gets 404. A new repository needs only its fixture file: `world.py`'s `release_lists()` reads every file under `tests/data/github/releases/`, and `inputs()` lists them for the sidecar layout.
- The tag routes are not served. For the pinned version the fake's 404 is the status GitHub gives, and mise's message names only that status and the URL. The live check (mise 2026.3.9, unauthenticated, 2026-12-03) failed on both tag URLs with `HTTP status client error (404 Not Found)`. A scenario that needs an existing tag must add its route first.

## State the fake must keep
- App installation `169715718` (recorded; any id works if the credential JSON agrees) that issues tokens only for repositories it is installed on and answers 201 with `token`, `expires_at`, `permissions`, `repository_selection`, `repositories`.
- A token table and the user table, so the pull read can check that the bearer reaches the repository: a token the fake minted for it (the plugin sends one it got from the first call) or a sign-in that owns it.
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
- `tests/data/github/pull-1439.json`: a full pull request body (merged, `draft: false`, `head.ref: fix/aikido-52083655`), the answer to `GET /repos/davidbzyk/general-environments/pulls/1439`. The fake's pull request body is held to its keys at every level and to its account and repository links (`tests/test_eval_fake_github_rest_pulls.py`, `tests/test_eval_fake_github_rest.py`).
- `tests/data/github/root.json`, `rate-limit.json`, `rate-limit-signed-in.json` and `bad-credentials.json`, recorded 2026-12-05: the front page and rate limit with no credential, the 15 resources a sign-in sees (its `used` set to 0 and `remaining` to the limit, so no account data is kept), and the 401 a junk token gets on both.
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

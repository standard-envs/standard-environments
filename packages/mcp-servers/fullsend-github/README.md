# Fullsend GitHub MCP server

Run one Python 3.12+ stdio process per identity against a shared, isolated
[Fullsend GitHub Emulator](https://github.com/fullsend-ai/github-emulator/tree/344fa29825afc4cd8ef5804a55d1647804436fe7)
at that commit (Apache-2.0). The adapter uses the standard library.
Its 28 tools cover repositories, branches, commits, files, issues, pull requests,
conversation and review comments, reviews, check runs, commit statuses and merge.
Use `tools/list` for names and schemas. Results carry REST JSON as text.

## Prepare the service

Use an isolated network with outside traffic blocked for agents, the service
and any workers. Install Git and run `uv sync --frozen` in the pinned checkout
before isolation. From that checkout, set the service environment and run
`uv run --frozen uvicorn app.main:app --host 0.0.0.0` on the private network.

| Setting | Value |
|---|---|
| `GITHUB_EMULATOR_DATA_DIR` | Fresh absolute directory for SQLite and bare Git repositories |
| `GITHUB_EMULATOR_BASE_URL` | Trial origin, for example `http://fullsend:8000` |
| `GITHUB_EMULATOR_SEED_DATA`, `GITHUB_EMULATOR_SSH_ENABLED` | `false` to skip the default admin and SSH |
| `GITHUB_EMULATOR_SECRET_KEY` | Fresh private value per trial |
| `GITHUB_EMULATOR_ACTIONS_UPSTREAM_API_URL`, `GITHUB_EMULATOR_ACTIONS_UPSTREAM_ARCHIVE_URL` | `http://127.0.0.1:1` |
| `GITHUB_EMULATOR_RAW_CONTENT_UPSTREAM_ADDR` | Empty |

Leave the database URL unset. PostgreSQL is unnecessary. Give the operator
exclusive access during setup. Fullsend's user and token creation endpoints
require no authentication. Keep the backend private and expose only the
trial's required routes through a proxy, excluding admin endpoints. Restrict
direct merge access if the trial depends on the adapter's checks.

## Bootstrap a synthetic repository

Set `GITHUB_API_URL` to the private REST root, e.g. `http://fullsend:8000/api/v3`.
From the adapter folder run the following with trial-provided names and a new
file path outside the package and agent workspaces.

```sh
python3 backing-service/bootstrap.py "$ORG" "$REPO" "$TOKEN_FILE" \
  --writer "$AUTHOR" --writer "$REVIEWER" --reader "$OBSERVER"
```

Provide at least two distinct `--writer` logins so another writer can approve
the author's PR. Add optional `--reader` seats. Use each login once across
both roles. This Fullsend revision treats logins as case-sensitive.

Bootstrap creates a public repository inside the isolated service with
an initial commit on `main`,
one required current approval and admin enforcement. Supply any authorized
starting tree separately. The operator gets a private JSON login-to-token map.
Give each agent its own token only.

The adapter treats `--reader` seats as strictly read-only, including issues,
comments and reviews. Discovery lists the same tools for every seat. Before
each write the adapter checks for repository write or admin permission or
site admin status. This policy applies to MCP calls. Restrict direct access
to Fullsend separately.

To publish CI results with `create_check_run` or `create_commit_status`,
provision a separate trusted CI or operator identity with repository admin
permission or site admin status. Keep its token out of agent environments.
Bootstrap grants neither role to trial seats. Writers can inspect results
with `get_pull_request_checks`.

After a failed seed or between trials,
stop Fullsend and start with a new data directory and new token file.
There is no HTTP reset.

## Connect a seat

Run `python3 -u server.py` with the seat's `GITHUB_TOKEN` and private
`GITHUB_API_URL` (see `.env.example`). The direct command in `harbor.example.toml`
is for trusted agents whose launcher already supplies these settings.
Harbor's `environment.env` applies to the whole task. Leave credentials out of it.

For untrusted agents, replace `command` and `args` with a trial-supplied
stdio launcher that relays MCP messages to an adapter in a separate service.
Give that service the seat settings. Deny the agent access to those settings
and to the backend. A script running as the agent cannot provide this isolation.
For untrusted agents, limit native Git to clone and fetch through a trial
gateway that allows only upload-pack discovery and transfer. Deny receive-pack
discovery and transfer. Fullsend checks repository write access for pushes
but does not enforce branch reviews there. Use MCP for edits and merges.
Without this isolation, untrusted trials are unsupported.

Discovery runs offline. A missing setting fails a call by name. The adapter
and bootstrap refuse github.com and its subdomains, ignore environment proxies
and do not follow redirects. The trial still needs outbound network controls.

For trusted seats, Git uses Smart HTTP at the trial origin plus
`/<org>/<repo>.git` with a private credential helper and
`GIT_TERMINAL_PROMPT=0`. For trusted gh use, map `ghemu.local` to
Caddy on port 443 using Fullsend's Caddyfile with the same route restrictions.
Trust its internal root CA in the client, set `GH_HOST=ghemu.local` and provide the seat token as
`GH_ENTERPRISE_TOKEN`. gh requires HTTPS and ignores `GITHUB_API_URL`.

## Limits at this pin

| Surface | Behavior |
|---|---|
| Smart HTTP | Private clone and fetch can fail for non-owner collaborators. Use public repositories inside the isolated network. |
| gh | Basic repo, issue and PR operations and `gh api` work within the emulator's subset. `gh pr review`, `gh pr checks` and `gh pr merge --match-head-commit` are unsupported. |
| GraphQL | Missing add, submit and dismiss review mutations. Status rollup returns null. Merge lacks expectedHeadOid and updates database state without Git. |
| REST reviews | Self-approval returns 422. Use the current `commit_id` on approval. Code-owner reviews, actor restrictions, conversation resolution, signatures, merge queues and branch locking are unsupported. |
| CI | The checks tool reads one page of check runs (`page`, `per_page`) and combined commit status at the PR head. Publishing results does not run a CI worker. Supply isolated workers and dependencies separately. |

For `create_or_update_file`, specify an existing unprotected `branch`.
Use `create_branch` first for a new work branch. The adapter checks the
branch name and protection before writing. Keep branch policy stable during
writes and restrict direct service access separately.

Choose the target `base` when calling `create_pull_request`. To change the
target, open a new PR and request fresh reviews. The adapter rejects `base`
in `update_pull_request` because Fullsend retains reviews after retargeting.

Use `merge_pull_request` with `expected_head_sha`. After the permission
check, the adapter compares the supplied SHA with the PR's reported head.
When stale dismissal is enabled, it counts approvals at that SHA using each
user's latest nonpending review. Fullsend handles remaining protection rules.
Raw REST merge lacks equivalent permission and SHA checks. Atomic merge
with concurrent writers is unsupported. A push between the checks and the
merge can change which revision lands. The trial must serialize writes,
including native Git pushes, during merge. Fullsend can fall back
to a stored head or a database-only merge when Git refs are unavailable.
Grade independently against the actual base ref and expected tree.

## Catalogue

Publish this directory as `fullsend-github` in group `isolated` using
`se mcp push` with Python, stdio, the linked upstream and full commit,
`--tool-count 28` and `--needs-credentials`. Pull with
`se mcp pull isolated-fullsend-github fullsend-github` into a new directory.

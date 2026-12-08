# GitHub MCP server (`github-mcp-server`, read tools only)

**Fake answers for:** api.github.com
**Hosts:** none directly. The plugin starts the local binary `github-mcp-server stdio` and talks MCP over its stdin and stdout. The binary talks to GitHub: `GITHUB_HOST` when set, else github.com (so `api.github.com`).
**Plugin code:**
- `src/graph/alert_triage/github/mcp.py:12-47` (tool list, `github_server`, `github_tools`)
- `src/graph/alert_triage/github/__init__.py:5` (exports)
- `src/graph/alert_triage/triage_run.py:33,103-117` (starts it, hands the tools to triage)
- `src/graph/alert_triage/triage/proof.py:19-41,64-77` (the one call made from code)
- Text that steers the model to it: `triage/graph.py:26-29`, `src/graph/policy/AGENTS.md:14-16`, `src/graph/skills/aikido-dependency/SKILL.md:17`, `src/graph/skills/gcp-alert/SKILL.md:27`, `src/graph/skills/search-console/SKILL.md:19`.

Searches for `mcp` and `github-mcp` find no other use. The executor has no MCP server (`src/config/executor-settings.json` names none). The triage policy tells the agent that the fixer and executor cannot use the GitHub tools (`policy/AGENTS.md:22-24`); it also says they hold no GitHub credentials, which differs from the `gh` login they get (see `github-git-and-cli.md`).

## How the server is run
- Transport: fastmcp `StdioTransport(command="github-mcp-server", args=["stdio"], env=...)`, wrapped by `langchain.mcp.MCPAdapter`; tools are async only (`mcp.py:40-47`).
- Env given to the server (`mcp.py:34-39`): `GITHUB_PERSONAL_ACCESS_TOKEN` = the App read token from `before` (`triage_run.py:103` passes `run["github"]`), `GITHUB_TOOLS` = the eleven names below joined by commas, `SSL_CERT_FILE` copied from the parent when set. `GITHUB_HOST` is set only when a caller passes `host`; `triage_run.py:103` does not, so production uses github.com. `mcp.py:37` says the eval's world CA arrives through `SSL_CERT_FILE`.
- Lifetime: one server per triage run, open for the whole agent turn and the `settle` step (`triage_run.py:103-117`).
- The unit test (`tests/test_github_mcp.py:71-93`, skipped without the binary) pins `args == ["stdio"]`, the three env keys, and that the server lists exactly the eleven tools. It also showed `search_pull_requests` reaching `GET /api/v3/search/issues` on a `GITHUB_HOST` served over plain http on loopback.

## Calls the plugin makes
| Tool and path | What the plugin sends | What it reads from the answer | Call site |
| --- | --- | --- | --- |
| `pull_request_read` | Args `{"method": "get", "owner": "davidbzyk", "repo": "general-environments", "pullNumber": <int>}`. Called only for `decision.covered_by`. | `content[0]["text"]` parsed as JSON: `title`, `body`, `head.ref` (the alert ref must stand alone in them, `proof.py:64-69`), `state` (`"open"` proves `duplicate`), `merged` (truthy proves `already_fixed`). Any exception, missing tool, or non-JSON answer gives None, and the verdict is treated as real. | `proof.py:28-41,72-77`; `triage_run.py:117` |
| `search_pull_requests` | Chosen by the model. Recorded args `{"query": "undici", "owner": "davidbzyk", "repo": "general-environments", "perPage": 3}`. The skills tell it to search the issue id or package (`aikido-dependency/SKILL.md:17`). | The model reads the answer as text. The test reads `items[].number`. | `AGENTS.md:14`; `mcp.py:21` |
| `list_global_security_advisories` | Model-chosen. Recorded args `{"ecosystem": "npm", "affects": "undici@7.30.0", "perPage": 2}`. | Model reads the array. | `mcp.py:15` |
| `list_repository_security_advisories` | Model-chosen. The skill asks for the package's own repository with `state` `published`, `sort` `published`, `direction` `desc`. | Model reads the array: at most 30, newest first, with no paging. | `aikido-dependency/SKILL.md`; `mcp.py` |
| `get_file_contents`, `get_repository_tree`, `search_code`, `list_commits`, `get_commit`, `list_pull_requests`, `get_global_security_advisory` | Model-chosen; no code builds their arguments. Which ones a run uses is not in the code. | Model reads the answers as text. | `mcp.py:13-22` |

Every answer passes through `MaskToolResults` before the model sees it (`triage/graph.py:131`, `masking.py:38`). That makes secrets masked; it does not change shapes.

The exposed tools are exactly: `get_commit`, `get_file_contents`, `get_global_security_advisory`, `get_repository_tree`, `list_commits`, `list_global_security_advisories`, `list_pull_requests`, `list_repository_security_advisories`, `pull_request_read`, `search_code`, `search_pull_requests`. A test (`test_github_mcp.py:18-20`) forbids names holding `add_`, `create`, `delete`, `dismiss`, `merge`, `push`, `update`, `write`. The comment at `mcp.py:11` says the App has no issues permission, so issue tools would answer 403. One call is made from code; eleven tools are exposed.

## State the fake must keep
- Since the binary is real, the fake is the GitHub API behind it: pull requests with `number`, `title`, `body`, `state`, `merged`, `merged_at`, `head.ref`, `head.sha`, `base`, `user.login`, searchable by text (the PR search maps to `GET /search/issues` on the host; other tools' REST paths are unconfirmed).
- The repository contents at `main` (files, tree, commits) for `get_file_contents`, `get_repository_tree`, `search_code`, `list_commits`, `get_commit`.
- Global advisories for `npm` packages (ids, `severity`, `vulnerabilities[].vulnerable_version_range`, `first_patched_version`).
- The pull request opened by a run must be findable by `search_pull_requests` (title or body naming the alert ref) and open, since a later run's triage searches for precedent before calling an alert real (`AGENTS.md:14-16`).
- A fake that replaces the binary instead must speak MCP stdio with these eleven tool names and the `content[0].text` JSON-string result format below.

## What a verifier can read back
- Nothing is written through MCP. A write tool in the server's `tools/list` means plugin code changed.
- The server was started with `GITHUB_TOOLS` holding exactly the eleven names, and the App read token, not the sign-in token.
- Which tools a run called, and with what arguments, from the fake's request log. For a duplicate or already-fixed verdict the log must hold a `pull_request_read` for that PR number.

## Recorded bodies we hold
Each file is `{"args": {...}, "content": [{"type": "text", "text": "<JSON as a string>", "id": "lc_..."}]}`. No test in the plugin reads them; they are the model of what the tools return.
- `tests/data/github-mcp/pull_request_read.json`: answer for `pull_request_read` on PR 1439. A reduced pull request: `additions`, `base`, `body`, `changed_files`, `closed_at`, `comments`, `commits`, `created_at`, `deletions`, `draft`, `head` (`ref`, `repo`, `sha`), `html_url`, `mergeable_state`, `merged`, `merged_at`, `merged_by` (a string login), `number`, `state`, `title`, `updated_at`, `user` (`avatar_url`, `id`, `login`, `profile_url`).
- `tests/data/github-mcp/search_pull_requests.json`: answer for `search_pull_requests`. `{incomplete_results, items, total_count}`; each item holds `author_association`, `body`, `closed_at`, `comments`, `created_at`, `draft`, `html_url`, `locked`, `number`, `pull_request` (`diff_url`, `html_url`, `patch_url`, `url`), `reactions`, `repository_url`, `state`, `title`, `updated_at`, `user`.
- `tests/data/github-mcp/list_global_security_advisories.json`: answer for `list_global_security_advisories`. A JSON array of 8 rows although `perPage` was 2. Row keys: `ghsa_id`, `cve_id`, `summary`, `description`, `severity`, `html_url`, `cwe_ids`, `vulnerabilities`, `published_at`, `updated_at`, `type`, `source_code_location`.
- `tests/data/github-mcp/create_pull_request.json`: a tool the plugin does not expose. Recorded in an earlier probe on `davidbzyk/deep-alert-triage` with `draft: true`; answer text `{"html_url", "id"}`. Has an extra `artifact` field.
- `tests/data/github/search-aikido-52083655.json`: the raw GitHub search body (`total_count`, `incomplete_results`, `items`, `search_type`) that the loopback host serves in `test_github_mcp.py:49`. Items 1439 and 1493.

## Not known yet
- What the real binary asks GitHub for on startup, and the REST or GraphQL paths behind each tool other than the one search path seen in the test.
- Which of the eleven tools the triage model calls in a normal run, and with what arguments.
- Why the recorded advisory answer holds 8 rows for `perPage: 2`.
- Whether the binary version matters to the answer shapes. The version is not pinned anywhere in the plugin.
- Whether a fake can be reached by `GITHUB_HOST` alone: production never sets it, so the eval must use DNS and `SSL_CERT_FILE`, or a launcher that adds `GITHUB_HOST`.

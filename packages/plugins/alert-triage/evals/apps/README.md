# Fake apps for the alert-triage eval

Fakes of the outside apps the alert-triage plugin talks to, kept for the eval's rebuild. There is no eval
here: the earlier five-task eval was deleted on 2026-12-06 because no agent had ever run it.

- One module per app: `fake_gmail.py`, `fake_slack.py`, `fake_google_sign_in.py`, `fake_logging.py`,
  `fake_monitoring.py`, `fake_error_reporting.py`, `fake_secret_manager.py`, `fake_resource_manager.py`,
  and GitHub as `fake_github_rest.py`, `fake_github_gh.py` (GraphQL against `github.graphql`),
  `fake_github_git.py` (with `git_hooks/pre-receive`), `fake_github_rounds.py` and `fake_github_search.py`.
- `exchange.py` is what they share: a request, its answer, auth-scheme matching and one request log that
  never holds a token. `server.py` serves them behind one router by host name. `authority.py` makes the
  TLS certificates they answer on. `logging_filter.py` parses Cloud Logging filters.
- `contracts/` has one note per app: the calls the plugin makes and the vendor behavior each fake copies.
- `fetch_github_schema.py` rewrites `github.graphql` from GitHub's docs.

These are HTTP fakes of the real hosts, not MCP servers. Their tests are
`packages/plugins/alert-triage/tests/test_app_*.py` and `test_apps_*.py`.
The rebuild spec is `okf/architectures/alert-triage.md`, "The eval".

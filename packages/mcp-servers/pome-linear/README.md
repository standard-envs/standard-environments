# Pome Linear MCP server

Linear tools for an isolated trial. `server.py` speaks MCP over stdio for one identity
and forwards each call to a shared local service, `@pome-sh/twin-linear` 0.3.3. It needs
Python 3.12 or later and installs nothing.

It serves Pome's 22 tools with their own names and inputs, and adds one input: `project`
(a name or id) on `list_issues`, which Pome's own tool refuses. That filter reads the board
page by page: with no match among 5,000 long issues it took 11 seconds.

## Start the service

Pome needs Node 24 or later and keeps its data in SQLite. PostgreSQL is not required.
npm marks the package deprecated ("Internal to @pome-sh/cli"); version 0.3.3 still installs.

Make two secrets first, new ones for each trial:

```sh
export TWIN_ADMIN_TOKEN="$(openssl rand -hex 32)" TWIN_AUTH_SECRET="$(openssl rand -hex 32)"
cd backing-service
npm ci --ignore-scripts
LINEAR_TWIN_HOST=0.0.0.0 LINEAR_TWIN_DB=:memory: LINEAR_TWIN_NO_SEED=1 npm start
```

Keep both out of the agents' environment; `seed_reset.py` needs the first.

- `TWIN_ADMIN_TOKEN` guards reset and seed. Without it, any process on the same host can use them.
- `TWIN_AUTH_SECRET` signs Pome's own tokens. Without it, a service on loopback uses a
  public default, and anyone who reaches it can sign in as any user.

The service listens on port 3337; `PORT` changes it.

## Load and reset a board

Write a seed file with the trial's users, teams, projects, issues and tokens. Give each
identity its own token starting with `lin_`. Set `strictScopes` to `true`, or Pome does
not check scopes:

```json
{
  "strictScopes": true,
  "users": [{"email": "writer@example.test"}, {"email": "reader@example.test"}],
  "teams": [{"key": "ENG", "name": "Engineering"}],
  "projects": [{"name": "Alpha", "team": "ENG"}],
  "issues": [{"team": "ENG", "title": "First task", "project": "Alpha"}],
  "tokens": [
    {"token": "<writer token>", "user": "writer@example.test",
     "scopes": ["read", "write", "issues:create", "comments:create"]},
    {"token": "<reader token>", "user": "reader@example.test", "scopes": ["read"]}
  ]
}
```

```sh
python3 backing-service/seed_reset.py seed /path/to/trial/board.json   # before every trial
python3 backing-service/seed_reset.py state                            # JSON for the grader
```

Keep the seed file outside this folder: `se mcp push` uploads everything here, and its scan
does not recognise `lin_` tokens.

`seed` uses `POME_LINEAR_URL` and `TWIN_ADMIN_TOKEN`; `state` uses `POME_LINEAR_URL` and a
`POME_LINEAR_TOKEN`. `seed` replaces the whole board. If Pome refuses the file, the old board
stays, so do not start the trial. The request log at `/_pome/events` also stays; restart the
service to clear it.

## Connect an agent

Set `POME_LINEAR_URL` (the service's base URL) and `POME_LINEAR_TOKEN` (that agent's own
token) for each adapter. `.env.example` lists the names. Tools are listed without either;
a call without one fails and names it. `harbor.example.toml` has a stdio entry and an entry
for Pome's own HTTP endpoint, which has no `project` filter. Check that your agent passes
its environment to stdio servers; if it does not, start `server.py` from a script that sets both.

The adapter refuses `linear.app` and its subdomains, does not follow redirects and ignores
proxy settings. That is not network isolation: also block outside traffic for the agents
and the service.

Pome has limits the adapter cannot remove:

- Any seat's token, a read-only one included, can read `/_pome/state` and `/_pome/events`
  straight from the service: the whole board and every seat's calls, with tokens hidden.
  Put nothing in the board that an agent must not see.
- A list of more than 250 issues is read in pages. If another agent changes an issue during
  the read so that it no longer matches, a different issue can be missing from the result.

## Not supported

| Operation | What happens |
|---|---|
| Initiatives, milestones, releases, attachments, project status updates, agent skills, diffs and reviews, `list_project_labels` | No such tool |
| `list_issues` by label or cycle | Refused as an unknown input |
| `milestone` and due date on `save_issue`; an initiative as a document's parent | Refused as an unknown input |
| `search_documentation` | Always returns no results |
| Webhooks to private addresses | Blocked unless the service sets `LINEAR_TWIN_ALLOW_PRIVATE_WEBHOOKS=1` |
| Webhooks for project changes | Not sent |
| GraphQL outside Pome's subset | Refused by the service |
| State export past 2,000 rows in a collection | Cut at 2,000 |

## Publish and pull

```sh
se mcp push . --name pome-linear --group isolated --language python --transport stdio \
  --upstream https://www.npmjs.com/package/@pome-sh/twin-linear/v/0.3.3 \
  --version-or-pin 0.3.3 --tool-count 22 --needs-credentials
se mcp pull isolated-pome-linear pome-linear
```

## Licence

Apache-2.0; see `LICENSE`. Tool names, descriptions and input schemas in `server.py` follow
[`@pome-sh/twin-linear`](https://github.com/pome-sh/digital-twins) 0.3.3, also Apache-2.0,
with the `project` input added.

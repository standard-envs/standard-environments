---
type: adr
title: "ADR-0085: The GitHub App writes as itself to one linked repository"
description: "A second App token can push a branch and open a pull request in one linked repository. It is minted only while the person who connected the repository may push there."
resource: "packages/ge-core/src/ge_core/github_app.py"
tags: [adr, github, repo-sources, authorization]
status: stable
timestamp: "2026-12-22"
sources:
  - "packages/ge-core/src/ge_core/github_app.py"
  - "services/api/src/ge_api/services/repo_sources.py"
related:
  - "okf/architectures/repo-sources.md"
  - "okf/architectures/prompt-workspaces.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1365"
---

# ADR-0085: The GitHub App writes as itself to one linked repository

The platform opens a pull request today with the signed-in person's own GitHub token,
for one request (`okf/architectures/prompt-workspaces.md`). That needs the person at
the page. Work that finishes later, in a private service of ours, has nobody there to
sign in ([STA-1365](https://linear.app/standard-environments/issue/STA-1365)).

## Decision

`GithubApp.write_token` mints a token for one repository with `contents: write`,
`pull_requests: write` and `metadata: read`. GitHub ends it after an hour, and the
platform stores no copy. What it pushes and opens shows as the App's.
`installation_token` stays read-only, and every caller it has keeps it. The write token
is a type of its own, `WriteToken`, whose repr hides the value.

GitHub checks a person's token against that person's access. It cannot do so for the
App's own token, so the platform does. `authorize_source_write` first makes the checks
every read makes, then asks GitHub whether the person who connected the repository may
push to it now (`write` or `admin`), and only then mints. Someone who may only read a
repository cannot have the App write there.

New App permissions take effect on an installation only once its account approves them.
GitHub answers the mint with the same 422 for a permission not approved and for a
repository out of reach. On that answer the platform reads the installation's
permissions, and when a write permission is missing it names the account and links the
installation's page on GitHub.

The same App token also backs explicit personal connected-repository access for cloud
sandboxes and local Docker grants. A launch or grant names a repository connection's
`source_id` and a scope of `read` (default) or `write`. Read asks for contents and
metadata read access. Write asks for contents and pull-request write access as well;
neither scope asks for `workflows: write`. The platform checks the connection and the
person's current GitHub permission before use, mints a fresh installation token for
each request, and requests its revocation when the request ends, including on errors
and disconnects. The token is not stored. Shared organization workspaces, shared
setups, triggers and schedules cannot use this opt-in.

## Alternatives

- **One token with both permissions for every caller.** Every import and manifest read
  would then hold the power to push.
- **Telling the two 422 answers apart by their text.** GitHub documents no text for
  them, and public reports quote more than one.
- **The person's own token, kept for later.** The platform would store a credential that
  reaches every repository the App and that person share.

## Consequences

- A change under `.github/workflows/` cannot be pushed with this token: GitHub asks for
  a third permission, `workflows: write`, which it does not request.
- The person who connected a repository and later loses push access there stops the App
  from writing to it, though reads go on while they may read.
- One route returns the token: the refinement service's
  ([ADR-0092](adr-0092-refinement-job-admission.md)), to a job it runs and for that job's
  own repository.

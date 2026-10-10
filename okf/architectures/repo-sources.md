---
type: architecture
title: "Repository sources through the GitHub App"
description: "Stage 1 of repositories as task sources: connecting a GitHub repository through the platform's GitHub App and reading its ge.toml."
status: draft
tags: [repo-sources, github, authoring]
sources:
  - resource: "packages/ge-core/src/ge_core/github_app.py"
  - resource: "services/api/src/ge_api/services/repo_sources.py"
verified:
  by: "claude/github-app-repo-sources"
  at: "2026-10-10T12:10:00Z"
  method: "Written with the code. The client was built against one live GitHub response per endpoint, recorded on 2026-10-09 (tests replay trimmed copies); the flow was walked in a browser on worktree servers: sign-in popup, grant for two selected repositories, davidbzyk/code_review_private connected, manifest read as missing at 70fab4b."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/runbooks/workos-auth-foundation.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/github_app.py"
  - "packages/ge-core/src/ge_core/repo_manifest.py"
  - "packages/ge-core/tests/test_github_app.py"
  - "packages/ge-core/tests/test_repo_manifest.py"
  - "services/api/src/ge_api/db/tables/repo_sources.py"
  - "services/api/migrations/versions/20261009_repo_sources.py"
  - "services/api/src/ge_api/services/repo_sources.py"
  - "services/api/src/ge_api/routers/repo_sources.py"
  - "services/api/tests/test_repo_sources_api.py"
  - "web/src/data/repo-sources-client.ts"
  - "web/src/app/(app)/settings/repositories.tsx"
  - "web/src/app/(app)/settings/repositories.test.tsx"
  - "web/src/app/(app)/github/repo-picker.tsx"
  - "web/src/app/(app)/github/callback/page.tsx"
  - "web/src/app/(app)/github/callback/page.test.tsx"
---

A user connects a GitHub repository through the platform's GitHub App, and the platform reads it with a token it mints per use. Nothing here runs the repository's code, edits it or listens for pushes; later stages build on the record and the token.

## The App

One GitHub App per deployment, configured by `GE_API_GITHUB_APP_ID`, `_SLUG`, `_CLIENT_ID`, `_CLIENT_SECRET` and `_PRIVATE_KEY` (the PEM on one line with `\n` escapes, which `ApiSettings` unescapes). With any of them unset the repo-source routes answer 503. The App asks for Metadata read, Contents, Pull requests and Checks read and write, and "request user authorization during installation". Its user-authorization callback is `<web origin>/github/callback`. The dev App `ge-dev-davidbzyk` (id 5254801) was made through GitHub's manifest flow on 2026-10-09; production needs its own App with the production callback.

## Connecting

Settings → Repositories → Connect GitHub calls `GET /repo-sources/github/start`. It returns GitHub's sign-in URL and the App's install page, both carrying a `state` that only this caller can complete for 15 minutes (an HMAC over user id and expiry keyed by the client secret). The page opens the sign-in in a popup, or redirects when the popup is blocked. Signing in returns to the callback whether or not the App is installed. Sending people to the install page alone dead-ends anyone who already has the App, since GitHub shows its settings there and redirects only with "Redirect on update" on.

The callback page posts `code` and `state` to `POST /repo-sources/github/connect`. The API checks `state`, exchanges the code for a user token, and lists `/user/installations` and each installation's repositories, every page of them (GitHub returned 85 repositories at 30 a page). It then revokes the user token, so none is stored. Each installation becomes a `github_installation_grants` row: the user, installation, account, the repository ids GitHub listed for that user, and when. A reconnect replaces it. GitHub answers a bad or expired code with 200 and an `error` field, which reads as 403. In the popup the callback posts the result to its opener (same origin only; the opener re-parses it) and closes. The page shows the picker, or "Install on GitHub" when the App is on no account the user uses.

## Sources

`POST /repo-sources` records a `repo_sources` row: owner, installation, GitHub repository id, full name, default branch and manifest path (default `ge.toml`, relative). It refuses unless the caller holds a grant for that installation, verified within the last hour, that lists the repository, so access GitHub has since revoked cannot add one. GitHub is asked for the repository by name with a token scoped to its id, and the ids must match. One source per owner and repository; adding it again returns the existing row. Reads and deletes are owner-only (an admin reads too), and `/repo-sources` responses are `private, no-store` with `Vary: X-Dev-User`. Deleting a source leaves the App installed; removing it on GitHub is the user's choice.

## Tokens and the manifest

`GithubApp.installation_token` signs the App JWT (RS256, issued a minute back, valid ten) and mints a token scoped to one repository with `contents: read`. Nothing caches it; each use mints its own. A 404 there means the App was uninstalled, and the source's manifest reads as `disconnected`. `GET /repo-sources/{id}/manifest?ref=` resolves the ref (the default branch when absent) to a commit and reads the manifest there, capped at 64 KiB. It answers `found` with the parsed manifest, `missing`, `invalid` with the reason, or `disconnected`.

`ge.toml` v1 (`ge_core/repo_manifest.py`) declares `schema = 1`, `[generate]` (command and output folder), `[pipeline]` (the command that prints the pipeline digest), `[[images]]` (name, Dockerfile, context) and `[[arms]]` (name, light or heavy). Every path is relative inside the repository. Keys v1 does not name are ignored, so a newer manifest still reads here. The fields are to be checked against the code-review repository once its split lands.

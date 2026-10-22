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
  by: "claude/repo-import-owner-trust"
  at: "2026-10-11T22:00:00Z"
  method: "Attestation only (trust removal, 2026-10-11): settings/repositories.test.tsx's import fixture now carries a gate-file refusal and the summary drops its trusted count; this body names neither, and the source reads it describes are unchanged. Earlier: Prompt workspaces (2026-10-11): the manifest paragraph now names [prompts], read against ge_core/repo_manifest.py and test_repo_manifest.py; services/repo_sources.py splits read_manifest into authorize_source and manifest_at with behaviour unchanged, read against the diff and test_repo_sources_api.py. Earlier (claude/repo-evals-import, 2026-10-10): re-read the body against the diff; the intro, App settings, source read fields, manifest fields and the Repositories page lines were edited to say what changed (github_app_config moved to services/repo_sources.py, the [gate] evidence field, benchmark_id and current_import_id, the Evals column). GithubApp.tree and GithubApp.blob are described in repo-imports.md. Earlier: written with the code and revised for the pre-push review fixes; the client was built against one live GitHub response per endpoint, recorded on 2026-10-09, and the flow was walked in a browser on worktree servers."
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
  - "services/api/migrations/versions/20261021_repo_prompt_cache.py"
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

A user connects a GitHub repository through the platform's GitHub App, and the platform reads it with a token it mints per use. Nothing here runs the repository's code, edits it or listens for pushes. Imports of a repository's committed evals build on the record and the token (`okf/architectures/repo-imports.md`).

## The App

One GitHub App, shared by every deployment whose callback it registers, configured by `GE_API_GITHUB_APP_ID`, `_SLUG`, `_CLIENT_ID`, `_CLIENT_SECRET` and `_PRIVATE_KEY` (the PEM on one line with `\n` escapes, which `ApiSettings` unescapes). With any of them unset the repo-source routes answer 503 and the worker records each import folder as refused. `github_app_config` builds the App from these settings in `services/repo_sources.py`, read by the API's dependency and by the worker. The App asks for Metadata read, Contents, Pull requests and Checks read and write, and "request user authorization during installation". Its user-authorization callback is `<web origin>/github/callback`: both sign-in starts (`GET /repo-sources/github/start` and the prompt pull request's start) take the page's own callback as `callback` (an http(s) URL ending `/github/callback`, else 422) and send it to GitHub as `redirect_uri`, which GitHub accepts only when the App registers it. So one App serves every origin it lists (localhost:3000, localhost:3011 and production); the install page takes no `redirect_uri` and returns to the first callback listed, so production goes first. The dev App `ge-dev-davidbzyk` (id 5254801) was made through GitHub's manifest flow on 2026-10-09.

## Connecting

Settings → Repositories → Connect GitHub calls `GET /repo-sources/github/start`. It returns GitHub's sign-in URL and the App's install page, both carrying a `state` that only this caller can complete for 15 minutes (an HMAC over user id and expiry keyed by the client secret). The page opens a blank popup on the click itself, since a browser (Safari especially) counts only a synchronous `window.open` as user-initiated. It then sends the popup to the signed URL, falls back to a full redirect when the popup is blocked, and closes the popup if the API cannot start. Inside the popup itself (its callback page), Install navigates that window instead, since re-opening by name would blank it. Signing in returns to the callback whether or not the App is installed. Sending people to the install page alone dead-ends anyone who already has the App, since GitHub shows its settings there and redirects only with "Redirect on update" on.

The callback page posts `code` and `state` to `POST /repo-sources/github/connect`. The API checks `state`, exchanges the code for a user token, and lists `/user/installations` and each installation's repositories, every page of them (GitHub returned 85 repositories at 30 a page). It then revokes the user token, so none is stored; if GitHub refuses the revoke, the connect fails with 502 instead of leaving the token live. Each installation becomes a `github_installation_grants` row: the user, installation, account, the repository ids GitHub listed for that user, and when. A reconnect replaces those rows and deletes the user's grants for installations GitHub no longer lists. Task orgs also read these rows by installation to list a linked GitHub Organization's members (`okf/architectures/task-orgs.md`); `ix_github_installation_grants_installation` serves that lookup. GitHub answers a bad or expired code with 200 and an `error` field, which reads as 403. In the popup the callback posts the result to its opener (same origin only; the opener re-parses it) and closes once the opener acknowledges, within a second. Otherwise it shows the picker itself, since the code is already spent. `useSearchParams` sits inside a Suspense boundary so the page prerenders. The page shows the picker, or "Install on GitHub" when the App is on no account the user uses. Below a non-empty list, "Add repositories on GitHub" opens the same install page, where an existing installation's repository selection is edited; connecting again then lists the new ones. The page keys its queries and the received connection by the signed-in user, so switching dev identities never shows another account's repositories.

## Sources

`POST /repo-sources` takes an installation, a GitHub repository id and an optional manifest path (relative, no `..` and no NUL, the table CHECK's rule plus what Postgres text refuses). A new source without one gets `ge.toml`; a re-add without one keeps the stored path. It refuses (403) unless the caller holds a grant for that installation, verified within the last hour, that lists the repository, so access GitHub has since revoked cannot add one; a repository the installation no longer reaches (GitHub 422) also reads as 403, and a removed App as 409. GitHub is asked for the repository by its id and, as on every read, whether the caller can still read it (403 if not, before anything is stored or returned). The row stores the owner, the owner's GitHub id, installation, id, full name, default branch and manifest path. One source per owner and repository: adding it again upserts the installation, name, branch and GitHub id, and the manifest path when one is given, so a reinstall, rename or new path refreshes it; a new path takes along the benchmark the old path kept, unless one already keeps the new path. The picker counts a repository as connected only under the same installation, so after a reinstall its Connect button stays open to make that refresh. Refs and paths are percent-encoded into GitHub's URLs, so a branch named with `/`, `#` or `?` reads whole. `GET /repo-sources` lists the caller's newest `limit` sources (default 50, at most 200, as the overlay list). The Repositories page asks for 200 and says so when it gets that many, since older sources are then not listed or marked connected in the picker. A source read carries `benchmarks`, one entry per eval set a live benchmark keeps (its `manifest_path`, `benchmark_id` and `current_import_id`), and, for older clients, `benchmark_id` and `current_import_id` when it keeps exactly one. Reads, deletes and manifest reads are for the owner or an admin; anyone else gets 404. An admin can therefore read another user's private-repository manifest through the App. Every `/repo-sources` response, reads and writes alike, is `private, no-store` with `Vary: X-Dev-User`, since connect and add return the caller's repositories too. Deleting a source leaves the App installed; removing it on GitHub is the user's choice. A removal that fails shows its reason beside the row.

## Tokens and the manifest

`GithubApp.installation_token` signs the App JWT (RS256, issued a minute back, valid ten) and mints a token scoped to one repository with `contents: read`. Nothing caches it; each use mints its own. A 404 there means the App was uninstalled, and the source's manifest reads as `disconnected`. `GET /repo-sources/{id}/manifest?ref=` resolves the ref (the default branch when absent) to a commit and reads every eval set there, each manifest capped at 64 KiB (`eval_sets`). Each `ge.toml` is an eval set, imported and kept by a benchmark of its own (`repo-imports.md`). A source left at the default `ge.toml` reads every `ge.toml` in that commit's tree whose path an import can name (relative, no `..`, at most 255 characters, `nameable_manifest_path`), such as one per plugin in a monorepo (one recursive tree read; a truncated tree reads only the root's); a repository with none has one set, `evals`, under the key `ge.toml`. A path the owner set is the source's only set, so the tree's other files are not read. The answer's `sets` lists each set's path and its own status, `found` with the parsed manifest, `missing` or `invalid` with the reason, so one invalid file spoils no other set; the top-level `status`, `reason`, `manifest` and `path` describe the one set when there is one; with several, `status` is `found` when any set is, else the first set's status with its reason, and `manifest` and `path` stay null. A read of the default branch (no `ref`) also names the set of imports and links made before eval sets (`resolve_legacy`, `repo-imports.md`); a read of another ref names none, since its sets may sit elsewhere. Imports and links pick their set from this list (`[generate] output` is then that manifest's folder, relative to the repository root), and the Prompts tab reads its import's set with `manifest_at`. Every read first reads the repository by id and checks the owner's access (below). Only then does it store a moved name or default branch, so a user without access learns nothing new about the repository. A ref with no commit (GitHub 422, or 409 for an empty repository) reads as `missing`. The answer also carries the source's name and branch as now stored, and the page reloads its list when they moved. It answers `found` with the parsed manifest, `missing`, `invalid` with the reason, `disconnected` (App removed, or the repository left the installation), or `no-access`. Any other GitHub error or timeout on these routes is a 502 naming GitHub's status.

Repository authorization separates `authorize_source_access`, which uses GitHub
without a DB session, from `authorize_source`, which also flushes an authorized
rename in the caller transaction. Prompts discovery reuses the remote-only helper
on detached inputs and revalidates source/import rows before storing authorized
metadata changes (`prompt-workspaces.md`).

An import's commit never moves, so the first Prompts read keeps that commit's tree
and parsed `ge.toml` in `repo_import_trees` (one row per import, so import lists
never load a tree), and each committed file of at most 2 MiB it reads is copied into CAS
under `repo_blob_objects` (source, git blob sha, digest) after its sha1 checks out. Later
reads skip those GitHub calls; a file whose tree entry is over 2 MiB is streamed from GitHub
on every read, uncopied, and the access check below still runs on every read.

Every read also asks GitHub whether the owner still has access. Connect stores the user's GitHub id from `/user`, and each source keeps it. Logins can be renamed and then claimed by someone else, so the id is stored, never the login. Before reading, `can_read` resolves the id to its current login with `GET /user/{id}`. It then asks `GET /repos/{full_name}/collaborators/{login}/permission`, both with the App's token, which carries `metadata: read` alongside `contents: read`. A permission of `none`, or a 404 for an id or login GitHub no longer knows, reads as `no-access`, and nothing from the repository is read. So a user removed from the repository or its org stops seeing anything that originates there, and a renamed account keeps working.

`ge.toml` v1 (`ge_core/repo_manifest.py`) declares `schema = 1`, `[generate]` (command and output folder), `[pipeline]` (the command that prints the pipeline digest), `[[images]]` (name, Dockerfile, context), `[[arms]]` (name, light or heavy), `[gate]` (`evidence`, the file in each task folder holding its local gate result, `gate.json` when absent) and `[prompts]` (`skills` and `files`, what the Prompts tab lists, and `mirrors`, folders baked with a copy of each skill that a prompt pull request writes too; `okf/architectures/prompt-workspaces.md`). Every path is relative inside the repository. Keys v1 does not name are ignored, so a newer manifest still reads here. The fields are to be checked against the code-review repository once its split lands. Settings → Repositories gives each eval set a row of its own under the repository's name: a missing manifest reads "no ge.toml: evals/ is read", since an import then looks in `evals`, a found or invalid one names its path under the status when it is away from the source's path, and the Evals column shows that set's newest import and its own Import evals.

Harness source imports reuse connected repositories through `POST /harnesses/imports`; they create private immutable source archives rather than task imports. A single bounded commit archive replaces per-blob downloads, with its file set, sizes and executable modes verified against the commit tree. Saved source reads reauthorize repository access, and disconnecting a source leaves its harness version metadata but refuses its content (`harness-library.md`).

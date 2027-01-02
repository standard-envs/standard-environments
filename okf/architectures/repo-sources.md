---
type: architecture
title: "Repository sources through the GitHub App"
description: "Stage 1 of repositories as task sources: connecting a GitHub repository through the platform's GitHub App and reading its se.toml."
status: draft
tags: [repo-sources, github, authoring]
sources:
  - resource: "packages/ge-core/src/ge_core/github_app.py"
  - resource: "services/api/src/ge_api/services/repo_sources.py"
  - resource: "services/api/src/ge_api/routers/github_repo_webhook.py"
  - resource: "services/api/src/ge_api/services/github_webhooks.py"
  - resource: "web/src/app/api/github/repo-sources/route.ts"
  - resource: "web/src/lib/zero-reads.tsx"
  - resource: "web/src/components/repo-imports.tsx"
  - resource: "services/zero/src/schema.ts"
  - resource: "services/worker/src/ge_worker/workflows/repo_snapshot.py"
  - resource: "services/api/migrations/versions/20261204_repo_source_snapshot.py"
verified:
  by: "claude/repo-import-owner-trust"
  at: "2026-10-11T22:00:00Z"
  method: "Attestation only (trust removal, 2026-10-11): settings/repositories.test.tsx's import fixture now carries a gate-file refusal and the summary drops its trusted count; this body names neither, and the source reads it describes are unchanged. Earlier: Prompt workspaces (2026-10-11): the manifest paragraph now names [prompts], read against ge_core/repo_manifest.py and test_repo_manifest.py; services/repo_sources.py splits read_manifest into authorize_source and manifest_at with behaviour unchanged, read against the diff and test_repo_sources_api.py. Earlier (claude/repo-evals-import, 2026-10-10): re-read the body against the diff; the intro, App settings, source read fields, manifest fields and the Repositories page lines were edited to say what changed (github_app_config moved to services/repo_sources.py, the [gate] evidence field, benchmark_id and current_import_id, the Evals column). GithubApp.tree and GithubApp.blob are described in repo-imports.md. Earlier: written with the code and revised for the pre-push review fixes; the client was built against one live GitHub response per endpoint, recorded on 2026-10-09, and the flow was walked in a browser on worktree servers."
  status: pass
stale_after: "2027-01-01"
related:
  - "okf/runbooks/workos-auth-foundation.md"
  - "okf/adrs/adr-0085-app-write-token.md"
  - "okf/adrs/adr-0121-committed-eval-reads.md"
  - "okf/adrs/adr-0131-authorized-repository-tree-scans.md"
depends_on: []
covers:
  - "packages/ge-core/src/ge_core/github_app.py"
  - "packages/ge-cli-core/src/ge_cli_core/repo_manifest.py"
  - "packages/ge-cli-core/src/ge_cli_core/sandbox_manifest.py"
  - "packages/ge-cli-core/tests/test_sandbox_manifest.py"
  - "cli/src/ge_cli/_sandbox.py"
  - "cli/src/ge_cli/_sandbox_push.py"
  - "cli/tests/test_sandbox_push.py"
  - "cli/src/ge_cli/_sandbox_mcp.py"
  - "cli/tests/test_sandbox.py"
  - "cli/src/ge_cli/_sandbox_template.py"
  - "cli/tests/test_sandbox_template.py"
  - "cli/tests/test_sandbox_mcp.py"
  - "cli/src/ge_cli/_sandbox_files.py"
  - "cli/tests/test_sandbox_files.py"
  - "cli/src/ge_cli/_sandbox_schedule.py"
  - "cli/tests/test_sandbox_schedule.py"
  - "packages/ge-core/tests/test_github_app.py"
  - "packages/ge-core/tests/test_repo_manifest.py"
  - "services/api/src/ge_api/db/tables/repo_sources.py"
  - "services/api/migrations/versions/20261009_repo_sources.py"
  - "services/api/migrations/versions/20261021_repo_prompt_cache.py"
  - "services/api/migrations/versions/20261104_se_toml_manifest_paths.py"
  - "services/api/src/ge_api/services/repo_sources.py"
  - "services/api/src/ge_api/services/eval_tree.py"
  - "services/api/src/ge_api/services/repo_tree_scan.py"
  - "services/api/src/ge_api/services/public_repo_scan.py"
  - "services/api/tests/test_repo_tree_scan.py"
  - "services/api/src/ge_api/routers/github_repo_webhook.py"
  - "services/api/src/ge_api/services/github_webhooks.py"
  - "web/src/app/api/github/repo-sources/route.ts"
  - "web/src/lib/zero-reads.tsx"
  - "web/src/components/repo-imports.tsx"
  - "services/zero/src/schema.ts"
  - "services/worker/src/ge_worker/workflows/repo_snapshot.py"
  - "services/api/migrations/versions/20261204_repo_source_snapshot.py"
  - "services/api/src/ge_api/routers/repo_sources.py"
  - "web/src/data/repo-sources-client.ts"
  - "web/src/data/repo-sources-client.test.ts"
  - "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-compare.tsx"
  - "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-compare.test.tsx"
  - "web/src/app/(app)/settings/repositories.tsx"
  - "web/src/app/(app)/settings/repositories.test.tsx"
  - "web/src/app/(app)/settings/repositories-refresh.test.tsx"
  - "web/src/app/(app)/settings/repositories.test-support.tsx"
  - "web/src/app/(app)/github/repo-picker.tsx"
  - "web/src/app/(app)/github/callback/page.tsx"
  - "web/src/app/(app)/github/callback/page.test.tsx"
---

A user connects a GitHub repository through the platform's GitHub App, and the platform reads it with a token it mints per use. Nothing here runs the repository's code or edits it; a signed App webhook listens for default-branch pushes and repository changes and refreshes the source's stored eval-set snapshot. Imports of a repository's committed evals build on the record and the token (`okf/architectures/repo-imports.md`).

## The App

One GitHub App, shared by every deployment whose callback it registers, configured by `GE_API_GITHUB_APP_ID`, `_SLUG`, `_CLIENT_ID`, `_CLIENT_SECRET` and `_PRIVATE_KEY` (the PEM on one line with `\n` escapes, which `ApiSettings` unescapes). With any of them unset the repo-source routes answer 503 and the worker records each import folder as refused. `github_app_config` builds the App from these settings in `services/repo_sources.py`, read by the API's dependency and by the worker. The App asks for Metadata read, Contents, Pull requests and Checks read and write, and "request user authorization during installation". Its user-authorization callback is `<web origin>/github/callback`: both sign-in starts (`GET /repo-sources/github/start` and the prompt pull request's start) take the page's own callback as `callback` (an http(s) URL ending `/github/callback`, else 422) and send it to GitHub as `redirect_uri`, which GitHub accepts only when the App registers it. So one App serves every origin it lists (localhost:3000, localhost:3011 and production). GitHub's install and configure pages take no `redirect_uri`. With user authorization during installation and "Redirect on update" on, every install and every repository change returns to the first callback listed, with `code`, `installation_id` and `setup_action` but no `state` (recorded 2026-10-29). Production's callback is listed first, then localhost:3011 and localhost:3000; GitHub orders the list by when each URL was added and refuses a save that moves a URL onto another's row, so reordering means deleting the others and adding them back. The dev App `ge-dev-davidbzyk` (id 5254801) was made through GitHub's manifest flow on 2026-10-09.

## Stored snapshot and events

`repo_sources.snapshot` holds the default branch's last eval-set read: its status, commit,
headline reason and each set's path, status and reason. A read of the default
branch writes it and clears `snapshot_stale_at` only when neither that marker nor the stored
snapshot moved meanwhile; a write that lost that race publishes nothing, and an explicit
`?ref=` read never writes either column. Every reason is cut to 2,000 characters as it is read, so neither the
report list nor JSONB holds more. A snapshot whose compact JSON exceeds 1 MiB is not stored;
a clean row is marked stale once, and an already-stale marker is left unchanged so a
fallback read cannot retrigger itself. The manifest route remains for explicit refs and API
reads. Zero publishes the snapshot and `snapshot_stale_at` on the owner's `repoSources` row;
the Repositories page renders the snapshot's sets while the marker is null, and falls back to
the GitHub-backed manifest read only when the snapshot is absent or stale. A current snapshot
costs no per-source manifest GET, its Refresh button rereads it on demand, and the fallback
read stores a fresh one. The worker
refresh also runs `resolve_legacy`, so the page's read is not what names old import and link
sets.

`POST /repo-sources/github/webhook` verifies `x-hub-signature-256` with
`GE_API_GITHUB_APP_WEBHOOK_SECRET` before any database read; with the unset secret it answers
404. GitHub reaches it through the public `api/github/repo-sources` relay, which forwards
the raw body, signature, event name and delivery id and is outside the AuthKit matcher. A push whose ref is the repository's default branch, a repository edit, rename, transfer,
privatization or deletion, and installation additions or removals mark the matching rows stale
and start one `RepoSnapshotWorkflow` per source on the import queue. Its activity rereads and
stores the snapshot; a second event signals the running refresh for one more pass after the
current read, and no timer starts one. A source removed before that read is skipped, and every
matching source is started even when one start fails. The route never uses the App private key.

An added router's lifespan may yield `github_delivery_listener`. After the marks commit, the
route calls it beside the refresh starts with the event name, the delivery id (empty when the
header is missing) and the payload, for every signed delivery whose body is a JSON object,
events the snapshots ignore included. GitHub signs the body alone, so the event name and delivery
id are unsigned headers. A failing listener or start does not stop the others, and the delivery
answers 500.

## Connecting

Settings → Repositories → Connect GitHub calls `GET /repo-sources/github/start`. It returns GitHub's sign-in URL and the App's install page, both carrying a `state` that only this caller can complete for 15 minutes (an HMAC over user id and expiry keyed by the client secret). The page opens a blank popup on the click itself, since a browser (Safari especially) counts only a synchronous `window.open` as user-initiated. It then sends the popup to the signed URL, falls back to a full redirect when the popup is blocked, and closes the popup if the API cannot start. Inside the popup itself (its callback page), Install navigates that window instead, since re-opening by name would blank it. Signing in returns to the callback whether or not the App is installed. Sending people to the install page alone dead-ends anyone who already has the App, since GitHub shows its settings there and redirects only with "Redirect on update" on.

The callback page posts `code` and `state` to `POST /repo-sources/github/connect`. The API checks `state`, exchanges the code for a user token, and lists `/user/installations` and each installation's repositories, every page of them (GitHub returned 85 repositories at 30 a page). It then revokes the user token, so none is stored; if GitHub refuses the revoke, the connect fails with 502 instead of leaving the token live. Each installation becomes a `github_installation_grants` row: the user, installation, account, the repository ids GitHub listed for that user, and when. A reconnect replaces those rows and deletes the user's grants for installations GitHub no longer lists. Task orgs also read these rows by installation to list a linked GitHub Organization's members (`okf/architectures/task-orgs.md`); `ix_github_installation_grants_installation` serves that lookup. GitHub answers a bad or expired code with 200 and an `error` field, which reads as 403. In the popup the callback posts the result to its opener (same origin only; the opener re-parses it) and closes once the opener acknowledges, within a second; if the browser refuses the close, it says the repositories are on the page it came from. Otherwise it shows the picker itself, since the code is already spent. The callback page does not spend the code of an install return (`setup_action`) in a popup. It posts the installation id to its opener with target `*`, since GitHub may have landed it on another deployment. The opener takes it only from the popup it opened, and sends that popup to a fresh sign-in for its own origin. When no opener answers within a second, the page connects with `code` and `state` if both came back, else signs in again itself. Connect marks each listed repository `added` when the caller's previous grant for that installation did not list it (every one on a first grant), and after an install return the opener connects the `added` repositories of the installation GitHub returned from. `useSearchParams` sits inside a Suspense boundary so the page prerenders. The page shows the picker, or "Install on GitHub" when the App is on no account the user uses. Below a non-empty list, "Choose repositories on GitHub" opens the same install page, where an existing installation's repository selection is edited; its return lists the change and connects the repositories picked there. Only the Repositories page takes that return; the callback page's own picker (popups blocked, or no opener left) opens GitHub in its own window, and the in-place sign-in lists the picked repositories without connecting them. The page keys its queries and the received connection by the signed-in user, so switching dev identities never shows another account's repositories.

`se push --repo <github-url>` (2026-11-13, issue 1690) connects nothing, since only this browser flow writes the grant `POST /repo-sources` needs. It takes `https://github.com/<owner>/<repo>` (a trailing slash allowed) or `git@github.com:<owner>/<repo>`, with `.git` optional on both, and refuses anything else before uploading (`_push.github_repo`). That includes an owner that starts or ends with a hyphen or holds two in a row (GitHub logins do neither) and a repository named `.` or `..`. Once a task has uploaded (not when every task was refused; a task whose `--trust` receipt was then refused has uploaded) it asks `GET /repo-sources?full_name=<owner/repo>` with the CLI key. It also matches the answer by full name itself, ignoring case, since a platform older than the filter ignores it and answers with its newest sources. A match prints that it is connected, so Import evals can refresh the tasks; no match prints the Settings › Repositories link (`/settings?section=repositories`). A refused list, a request that fails, or an answer that is not a list (an empty object or string included) prints that the check could not be made, and the uploads stand.

## Sources

`POST /repo-sources` takes an installation, a GitHub repository id and an optional manifest path (relative on POSIX and Windows, with no drive prefix, `..` or NUL). A new source without one gets `se.toml`; a re-add without one keeps the stored path. A path naming a manifest under the older `ge` prefix (`ge.toml`, `ge.<name>.toml`) is stored under its `se` name (`manifest_path` in `repo_manifest.py`), as is the `manifest_path` an import or benchmark link request names, so either name reaches the same set. It refuses (403) unless the caller holds a grant for that installation, verified within the last hour, that lists the repository, so access GitHub has since revoked cannot add one; a repository the installation no longer reaches (GitHub 422) also reads as 403, and a removed App as 409. GitHub is asked for the repository by its id and, as on every read, whether the caller can still read it (403 if not, before anything is stored or returned). The row stores the owner, the owner's GitHub id, installation, id, full name, default branch and manifest path. One source per owner and repository: adding it again upserts the installation, name, branch and GitHub id, and the manifest path when one is given, so a reinstall, rename or new path refreshes it; a new path takes along the benchmark the old path kept, unless one already keeps the new path. The picker counts a repository as connected only under the same installation, so after a reinstall its Connect button stays open to make that refresh. Refs and paths are percent-encoded into GitHub's URLs, so a branch named with `/`, `#` or `?` reads whole. `GET /repo-sources` lists all the caller's sources, newest first, with no cap (2026-12-01: the 200 came with #797, which named no incident; Code rule 12); the page reads the same list over Zero (`okf/architectures/zero-display-sync.md`), and REST answers only its fallback and the CLI. A connect shows from the write's answer until the replica lists the source. A remove that follows a connect this tab made keeps the row out until the replica lists the source and then drops it; if the connect was already confirmed, its absence confirms the remove at once, as it does for an existing source. Past the 10-second one shot the page reads REST until the replica confirms the commit. Its `full_name` query (2026-11-13) keeps only the caller's sources of that `owner/name`, compared in lower case on both sides, so a repository behind many newer sources is still found; another user's source of that name never shows, and a blank name is refused with 422. The stored name moves only when the platform next reads the repository from GitHub (a re-add, a manifest read or a prompts read), so a renamed repository reads as not connected until then. A source read carries `benchmarks`, one entry per eval set a live benchmark keeps (its `manifest_path`, `benchmark_id` and `current_import_id`), and, for older clients, `benchmark_id` and `current_import_id` when it keeps exactly one. Reads, deletes and manifest reads are for the owner or an admin; anyone else gets 404. An admin can therefore read another user's private-repository manifest through the App. Every `/repo-sources` response, reads and writes alike, is `private, no-store` with `Vary: X-Dev-User`, since connect and add return the caller's repositories too. `GET /repo-sources/{id}/tree` (2026-12-22, STA-1419) is for the owner alone, admins included in the 404: it lists the files and their sizes at the default branch's newest commit, for picking a folder in a workflow's row (`web/src/components/workflow-repository.tsx`). It checks the owner's access first, as every read does, and answers 409 with the reason when the App or the owner can no longer read the repository or it has no commit. When GitHub cuts the tree short it answers `truncated: true` and no files, since part of a list would hide folders. It reads only the caller's own connection, so it answers whether or not the refinement service is set up. Deleting a source leaves the App installed; removing it on GitHub is the user's choice. The delete also removes the workflow and lane links to that source ([ADR-0088](../adrs/adr-0088-workflow-repository-link.md)): it locks the source, sends `trace_folder:<id>` once per affected workflow across `workflow_repositories` and `workflow_lane_repositories`, then deletes, so an open workflow page can refresh the target. A lane whose override disappears inherits any remaining workflow link. A removal that fails shows its reason beside the row, and a failed refresh of the sources list, a repository's manifest or its imports keeps the cached view on screen beside an error alert.

### A committed eval's files

`GET /repo-sources/eval-tree` lists one eval's files at the default branch's newest commit, and
`GET /repo-sources/eval-tree/file` reads one of them (STA-1875,
[ADR-0121](../adrs/adr-0121-committed-eval-reads.md)). Both take the publication receipt's
`path` (`evals/<name>`) and its `repository_id`, or its `repository` name when it has no id. The
list also takes an optional `revision`; the file read needs it, with `file`.

- **404:** the repository is not one the caller connected (admins included), two of their
  connections share the receipt's name, that name is no longer the repository's on GitHub, the
  folder has no `task/task.toml` on the branch, or the file is not in the list.
- **409:** the branch is not at `revision`, it has no commit, GitHub cuts the repository's file
  list short, the App is uninstalled or no longer holds the repository, or the owner can no longer
  read it. Listing again without a `revision` gives the new one, or the reason.
- **422:** another form of `path`, a `revision` that is not a full commit id, or no repository.
- **502:** GitHub does not answer, or answers another error, as it does for a suspended App.

The list leaves out links, submodules, paths with a backslash or another unsafe form, files whose
name means a credential (`secret_name`, so `.env.example` stays) and what a folder named like a
dotenv file holds. Both name checks read the whole repository path in lower case, so
`CREDENTIALS.json` is left out and an eval folder named `evals/.env` answers 404.

A file's text has credentials masked, then is cut at 256 KiB with `truncated: true`, as the
refinement service cuts the build's own files. Only the first 512 KiB are read. When a file is
longer, a credential or keyed value still open where the read stops is left out
(`before_open_match`), unless it has been open for half the text read. A character across either
cut is dropped whole. A NUL in the first 8 KiB makes the file `binary`, with no text.

Neither read holds a database connection while GitHub answers or a file is masked: `_open` commits
once the source is found, and again once the owner's access is confirmed. A repository's new name is
therefore stored even when the read then fails.

On the web side (STA-1899), `fetchCommittedEvalTree` and `fetchCommittedEvalFile` in
`web/src/data/repo-sources-client.ts` call both routes for `/tasks/eval-library/[taskId]`'s
**Current (Git)** and **Compare** views (`eval-library-compare.tsx`): `repoSourcesKeys.evalTree`
keys the tree by signed-in user and publication target, while `repoSourcesKeys.evalFile` pins
each file read by signed-in user, target, immutable `revision`, and file path, with
**Reload current files** re-fetching `/repo-sources/eval-tree` without `revision` on 409 drift.

### Repository scans for EDD and Eval Planner

Each selection takes exactly one of `repo_source_id` and `public_repo` (STA-2185).
For `public_repo`, the app accepts a GitHub HTTPS repository URL or `owner/repo`.
It groups names without regard to case and checks GitHub's canonical name,
positive numeric ID, public visibility and private flag. It reads metadata and
the branch ref from `api.github.com` and the pinned tarball from
`codeload.github.com` without credentials or redirects. The anonymous client
ignores proxy and certificate settings from the environment. The source ID is
`github-public-<id>`. A public scan needs no App installation or connection row.

For `repo_source_id`, the scanner loads a connection owned by the caller, including
when the caller is an admin. It releases the database connection before asking GitHub
whether the owner still has read access. It never retries a refused connection
as a public scan. Both readers resolve the requested branch, or the
repository's current default branch, to a full commit SHA. An expected SHA that differs
from the branch tip stops the scan before the archive request. The connected reader
requests revocation of the per-use installation token
when the scan exits. [ADR-0131](../adrs/adr-0131-authorized-repository-tree-scans.md)

The scanner streams the archive in memory and returns UTF-8 text keyed by paths relative
to the requested folder, or to the repository root when no folder is set. When the
selection ends in `.github` or `.github/workflows`, keys retain that suffix so the
Actions detector sees `.github/workflows/release.yml` even within a subproject.
The scanner still excludes files outside the selection. It refuses unsafe
member paths, multiple roots, duplicate paths, paths that collide after Unicode NFC
normalization and case folding, and conflicts between files and directories. It skips
links and other non-regular entries. It selects Compose, Dockerfiles, GitHub Actions
workflows, manifests and source files for the detectors. It omits dependency and Git
metadata directories, lockfiles, database files, credential filenames, files with
detected credentials, and non-UTF-8 or NUL-containing files. The dotenv names eligible
for scanning are `.env.example`, `.env.sample`, and `.env.template`, with one
optional qualifier before the suffix, such as `.env.dev.example`. The qualifier
allows letters a–z, digits, underscores and hyphens after lowercasing.

The result carries the source ID, GitHub repository name, commit SHA, folder, file map,
warnings and a truncation flag. A successful scan sets `truncated` to `false`. The
shared archive expansion and tree-entry limits reject an oversized archive. Warnings
count matching non-regular entries, invalid text and detected credentials. Path
exclusions and detector selection apply before counting omitted entries.

[EDD](../adrs/adr-0133-hosted-edd-whiteboard.md) uses the scanner for each
selection in a scan or generation request (STA-2089). Its logical path
starts with the source ID and either `default` or `branch/<encoded ref>`, then
the optional folder. Encoding branch slashes keeps `topic/ui` with folder `app`
distinct from `topic` with folder `ui/app`. The commit SHA travels separately.
A missing or foreign connection gives 404. Lost access, a missing branch tip or
a GitHub 404 for the repository or pinned archive gives 409. Unconfirmed public
visibility or a mismatched repository name also gives 409. For public scans,
GitHub 429 or 403 with `x-ratelimit-remaining: 0` or `retry-after` gives 429.
The app suggests retrying or using a connection. It returns `Retry-After` in
seconds when it can read a numeric retry delay or an exhausted quota's reset
time. Other GitHub HTTP failures give 502.
The scanner distinguishes 422 responses for invalid folders,
invalid branch names, missing folders, malformed branch metadata, invalid
archives, oversized archives and file or text limits. A folder must match an
explicit or implied directory exactly, even if it has no eligible files.
EDD groups selections by connection UUID or public name in order of first appearance.
It scans the groups sequentially under one [scanner slot](../adrs/adr-0131-authorized-repository-tree-scans.md).
Each group uses one access check. The scanner looks up each branch name once,
then fetches one archive per distinct commit in that group. Within each archive,
the scanner applies the detector rules relative to each selected folder, reads
matching file text once and charges each copy to the file and character budgets.
EDD sends the trees in request order. The scanner's omission counts stay local.
For both EDD routes the scanner uses the deployment's `identity.api_key_prefix`
to detect platform keys in file paths and contents.
Generation rejects duplicate selections before scanning, even when their roles
or notes differ. An empty folder selects the same root as an omitted folder.
More than 20 distinct source and `ref` pairs return 422 before lookup. A default
selection and an explicit branch name count separately even if they share a tip.
EDD counts the notes for every selection before looking up a connection.
Each group gets the expansion, file and character budgets left after notes and earlier groups.
Expansion includes the entire archive even for a single folder.
EDD maps `RepoScanBusy` to 429. A failed scan or a request over the app's
[EDD limits](../adrs/adr-0133-hosted-edd-whiteboard.md) stops the request before
any trees reach refinement.

[Eval Planner](../adrs/adr-0134-hosted-eval-planner.md) creation with sources
and rescan share EDD generation's grouping, scan budgets, key prefix, error
mapping and request order (STA-2117). The branch path uses the same encoding.
Planner sends the folder separately and checks for duplicate folders on a
source across branches.

## Tokens and the manifest

`GithubApp.installation_token` signs the App JWT (RS256, issued a minute back, valid ten) and mints a token scoped to one repository with `contents: read` and `metadata: read` (`github_app.py`, `installation_token`). Nothing caches it; each use mints its own. A 404 there means the App was uninstalled, and the source's manifest reads as `disconnected`. `GET /repo-sources/{id}/manifest?ref=` resolves the ref (the default branch when absent) to a commit and reads every eval set there, each manifest capped at 64 KiB (`eval_sets`). Each evaluation manifest in `se.toml` defines an eval set, imported and kept by a benchmark of its own (`repo-imports.md`). A source left at the default `se.toml` reads every `se.toml` or `ge.toml` in that commit's tree (`_manifests_listed`); a folder holding both is one set, read from `se.toml` whose path an import can name (relative, no `..`, at most 255 characters, `nameable_manifest_path`), such as one per plugin in a monorepo (one recursive tree read; a truncated tree reads only the root's); a repository with none has one set, `evals`, under the key `se.toml`. A path the owner set is the source's only set, so the tree's other files are not read. The answer's `sets` lists each set's path and its own status, `found` with the parsed manifest, `missing` or `invalid` with the reason, so one invalid file spoils no other set; the top-level `status`, `reason`, `manifest` and `path` describe the one set when there is one; with several, `status` is `found` when any set is, else the first set's status with its reason, and `manifest` and `path` stay null. A read of the default branch (no `ref`) also names the set of imports and links made before eval sets (`resolve_legacy`, `repo-imports.md`); a read of another ref names none, since its sets may sit elsewhere. Imports and links pick their set from this list (`[generate] output` is then that manifest's folder, relative to the repository root), and the Prompts tab reads its import's set with `manifest_at`. Every read first reads the repository by id and checks the owner's access (below). Only then does it store a moved name or default branch, so a user without access learns nothing new about the repository. A ref with no commit (GitHub 422, or 409 for an empty repository) reads as `missing`. The answer also carries the source's name and branch as now stored, and the page reloads its list when they moved. It answers `found` with the parsed manifest, `missing`, `invalid` with the reason, `disconnected` (App removed, or the repository left the installation), or `no-access`. Any other GitHub error or timeout on these routes is a 502 naming GitHub's status.

`authorize_source_write` returns a second token, which can push a branch and open a pull
request in that one repository as the App (`GithubApp.write_token`: `contents: write`,
`pull_requests: write`, `metadata: read`). It is minted after the read checks below and
only while the owner's permission on GitHub is `write` or `admin`; otherwise this call
alone is refused as `no-access`, and an owner who can still read the repository keeps every
read. When the installation's account has not approved the write
permissions, `GithubPermissionsNotApproved` names the account and links the page that
approves them. Every read keeps the read token
([ADR-0085](../adrs/adr-0085-app-write-token.md)). The write token also backs the
opt-in personal connected-repository access for cloud sandboxes and local Docker grants
([ADR-0090](../adrs/adr-0090-sandboxes.md),
[ADR-0107](../adrs/adr-0107-local-docker-github.md)): each request checks the
connection and the person's GitHub access, mints a fresh installation token, and requests
revocation when the request ends. `services/refinement_jobs.py` also asks for the write
token, handing one to a refinement job the service admitted to write, while that
job runs and its workflow exists, for the repository its round started on, even if the
workflow was unlinked or linked elsewhere since. Each request makes the owner's checks
again, and nothing is stored
([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)).

`GithubApp.pulls_token` mints a read token that also has `pull_requests: read`. Only the
refinement service's workflow route hands it out, after the read checks passed on a plain
read token. An installation that does not hold that permission gets
`GithubPermissionsNotApproved` there, naming the permission and the installation's page
([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)).

`GithubApp.pull_only_token` mints a token with `pull_requests: read` and no other
permission asked for. The app uses it to say how a refinement round's pull request stands,
after the read checks passed on a plain read token, hands it to nobody and ends both
tokens before it answers ([ADR-0086](../adrs/adr-0086-refinement-service.md)). Where GitHub gives none, the state
reads as not known.

During set discovery, only integer schema 2 manifests containing a `[team]` table describe
plugin workflows. A `[sandbox]` table without `[tasks]`, `[generate]` or
`[pipeline]` also puts a file outside eval discovery. The team check runs first.
Both Import and CLI push skip these metadata files and try the
older manifest name in the same directory, including at the root. If no
repository manifest remains, Import reads `evals/` and push searches for task
folders. Other invalid manifests still have
a diagnostic. For committed team collections, use `tasks.root` for both the
full read and the stored snapshot. With `kind = "team-package"`, that root
holds the launcher directories. A package import captures the manifest for
worker reads so its `launcher_files` mapping stays fixed at the selected commit.

`se sandbox check [PATH]` reads `[sandbox]` independently of eval settings in
the repository root (the current folder by default). It checks `se.toml` or
the older `ge.toml` and the Dockerfile locally. A missing file, missing table
or invalid configuration exits with code 2. A valid check prints the settings
for `linux/amd64`. Rebuild ARM-only images for that platform.

`se sandbox build`, `create` and `run` read the same table and save the setup in
the workspace that `GET /sandbox-workspace` names. `se sandbox build --pull`
sends `pull: true` to join a running build or build again from the newest base
image; without the flag the request and reuse are unchanged, and `create` and
`run` never send `pull`. When the build-start answer is lost, unreadable or 5xx,
none of them looks the build up: all three exit 2 and say the build may be
running and billed and to run the same command again to follow it; `--pull` adds
that if it has already finished, that starts and bills another build (without
`--pull`, a ready older image would be returned instead of the new build).
`create` and `run` send the
launch only the options given on the command line, so the uploaded file decides
the rest, and `--secret` or `--static-mcp` replaces the file's list. In a shared
organization, the caller's own keys that the file names are confirmed once before
anything is built; with no terminal the command exits 2 and prints every
`--secret` to add. `--on-timeout stop|delete` on either is sent only when given,
so the setup's own choice stands without it. `--github-app-source UUID` and
`--github-app-scope read|write` (default `read`, refused without a source) send
`github_app: {"source_id": "<UUID>", "scope": "read"|"write"}` in the launch body;
`create` and `run` take the same options, and `run` of an existing sandbox reports them
as unused. `--carry-in FILE` on either opens
that file without following a symlink in any path component (descriptor walk
with `O_NOFOLLOW` on POSIX; refused on Windows where `O_NOFOLLOW` or `dir_fd`
is unavailable), refuses anything but a regular file, excludes that opened file
(and any hardlink to it) from `local_files` by `(st_dev, st_ino)` before size
accounting and packing so it never enters the setup archive, sends
`wait_for_carry_in: true` and streams
its bytes to `POST /sandboxes/{id}/carry-in` before the start is followed; a
missing file, a path that is not a regular file, or an unreadable one exits 2
before any call. A failed, interrupted or unreadable upload exits 2 (3 when the
server answers 402) and says the file may not have arrived, so the sandbox waits
up to an hour or until expiry and then fails with no charge, or it did arrive
and the sandbox starts and costs money, and names `ls` and `rm`; under `--json`
it prints the row first. `run NAME` of a sandbox already there sends nothing and
says the file was not sent. Without the flag the launch body is unchanged and
nothing is uploaded. `run NAME` of a running sandbox that
is ready opens its shell and launches nothing, and says so when that leaves
options or a folder of that name unused.
`run --json` is refused without `--detach`. The `ssh` and `rm` commands they
print for a new sandbox carry its id, never its name: your own and your
organization's sandbox can share a name, and `ssh` and `rm` refuse such a name.
For a new sandbox they print a `Data` line under `Price`, as `inspect` does: what each
GiB it sends costs, from the row's `data_price_micros_per_gib`. A row without that
price gets no line.
`create` and `run` check the options they are given by the file's rules for those
settings before anything is sent. The file's scan for keys refuses no option,
`--name` is left to the server, which makes a name out of any text, and `--type`
is not held to the file's disk, which neither command sends. Both name the
sandbox's secrets before the build. The file's secrets are not asked about in
your own workspace: most keys go in as a made-up value, a plain one as itself.
`run NAME` of a stopped or resuming sandbox, and of a stopping one that is the
caller's own, starts that sandbox once (after a stop finishes) and follows the
live stream to ready before opening its shell; `--detach` starts it without a
shell and prints the start's outcome, the row under `--json`. `attach NAME` opens
the live sandbox of that name, or the newest ended one to say why it ended; it
starts a stopped or resuming sandbox, or a stopping one of the caller's, the same
way. A start that answers `resuming` is followed to ready. `run NAME` without
`--detach` of a starting or saving sandbox exits 2 and launches nothing, even with
a folder of that name, which `./NAME` starts from. A running sandbox with a start error is the
exception: `run NAME` prints the error and opens the shell. A followed start that
ends stopped or failed prints why and opens no shell; for `--detach`, a failed
start prints the row under `--json` and exits 1. A lost, unreadable or 5xx start
answer says the start may have been sent and names `ls`. A non-detached start of
a sandbox that is not the caller's says the start was sent and names `ls` and
its `stop` command. Ctrl-C during the start
or follow says what may be running, prints the row under `--json`, and exits 130;
once the start is answered it names the `stop` command.

Set `name` and `size`. The disk default and minimum are 20 GB for `micro`,
30 GB for `small`, 40 GB for `medium`, 50 GB for `large` and 100 GB for
`xl`. The default Dockerfile is `Dockerfile`, `stop_after` defaults to `1h` and
`privileged` defaults to `true`. `on_timeout` takes `stop` or `delete` and has
no default here. Unset, it is left out of the dumped table that a server stores,
so a reader without the key still reads that revision; such a reader refuses a
file or a page save that names it. A blank start command opens an idle shell
and skips the image's CMD.
Write `{name}`, `{repo}`, `{branch}` and `{prompt}` bare in the start command.
The renderer quotes their environment references and supplies `SE_PROMPT`
only when the command requests it. Keep secret values out of the file.
`se sandbox secret set NAME` and `se sandbox secret set-custom --env NAME --host HOST` save a sandbox secret. The value comes from a hidden prompt on a terminal and from standard input otherwise, and it is never an argument and never printed. `set` takes a name the server lists and sends the name, the kind and the organization; `set-custom` takes any name and sends its hosts, header and format. `--org` takes the organization's id. A secret you already own is updated when its hosts, header and format match, and refused with the differing field otherwise. A provider key saved under Credentials is never changed. Once the value is sent, a refusal prints our own sentence for its status. No prepaid credit exits 3, and any other refusal exits 2.

`se sandbox secret ls` lists secrets by name with their owner, what the agent gets (a made-up value or the value itself) and their hosts, and marks provider and proxy keys that come from Credentials. It lists yours, and with `--org` the organization's beside them; no value is ever sent. `se sandbox secret rm NAME` deletes one sandbox secret of the named owner, yours or with `--org` the organization's, and never a Credentials key. A variable such as `GH_TOKEN` finds its preset unless a secret has that very name. It asks first, naming what it deletes, because running sandboxes lose it; with no terminal and no `--force` it exits 2. It says `deleted` only when the server accepts the delete; after a lost or unreadable answer it says the secret may be deleted.

`se sandbox secret set-registry NAME --registry HOST --username USER` saves a build-only registry credential using a hidden prompt or standard input (`--password-stdin` is accepted). `--org` selects the organization's credential; otherwise it is personal. An existing secret is rotated only when its kind and normalized host match, and `secret ls` calls it `builder pulls only`.

`se sandbox push LOCAL --name NAME --to TAG` checks for a local linux/amd64 image, tags and pushes it with Docker, checks that Docker lists the reported digest under the target repository (entries it cannot parse are skipped), and registers the pinned image. `--published REPO@sha256:DIGEST` skips Docker. A new setup needs `--size`; an existing one keeps its size unless one is supplied, and the CLI sends its current revision with the update. `--org` selects the organization; otherwise the setup is personal. Without `--registry-secret`, the CLI checks the pinned manifest anonymously, including a Bearer token exchange, and sends a null credential so a previous one is cleared. With `--registry-secret`, it selects a matching registry credential with the organization's first and the caller's own second, rejects hosts with a port, and confirms a personal credential in a shared organization. Once Docker has pushed, a failure of the digest check, the anonymous check or the registration says the image was pushed and prints one `--published` retry with the supplied `--size`, `--org`, `--registry-secret` and `--json`; when Docker reported no digest, the retry holds `sha256:DIGEST` for the user to fill in. A 401 or 403 on the anonymous check adds `--registry-secret NAME` to that retry, and prints it for a `--published` run too, without saying an image was pushed. For a registry host with a port it asks for anonymous pulls instead, because a registry credential cannot cover a port. Each request of the anonymous check that leaves the named registry's host and port, for a token or by a redirect, must use HTTPS, and every address its name resolves to must be public; NAT64 (`64:ff9b::/96`), IPv4-compatible and site-local IPv6 addresses do not count as public, so on an IPv6-only network a host with no IPv6 address of its own is refused. A name that does not resolve locally is refused, with the same `--registry-secret NAME` retry as a denial, or for a registry host with a port the advice to retry where the name resolves. Proxy settings still apply and the address is not pinned, so a proxy that resolves a public name to an internal host is not covered. `--json` prints the server's response and digest; the command does not start a build and tells the user to build before launching.

`se sandbox template ls`, `inspect` and `rm` work on saved setups; a template is Docker's word for one. `ls` shows the server's list of yours and your organizations', newest first, and `--org` filters it by an organization's id in the CLI, since the route has no such filter. `inspect NAME|ID` adds the current revision's main fields, the latest build's state with its error when it failed, and whether the setup is ready to launch. `rm NAME|ID` without `--org` looks in yours and your organizations', because `build` saves a member's setup in the organization, and a name both hold exits 2 with both ids. It asks first, and with no terminal and no `--force` it exits 2. The setup leaves the list and its name is free, running sandboxes stay, and webhook triggers that use it stay and do not move to a new setup of that name. It says `deleted your template` or `deleted the organization's template` only when the server accepts the delete; after a lost or unreadable answer it says the template may be deleted.

`se sandbox mcp ls [SANDBOX]` lists MCP connections from `GET /sandbox-connections`: server, owner (`you` or `organization <id>`), state in the page's words (`Connecting`, `Connected`, `Sign in again`), account, approver and allowed tools (`all`, `none`, or a count); `--org` keeps only one organization's rows, `-q` prints server names, and `--json` prints the rows. With a sandbox it shows the servers the sandbox was started with and each one's connection state (`Not connected` when there is none), or says it started with no servers. `se sandbox mcp auth SERVER` matches the server against the server's registry, reuses that owner's connection or creates one, starts sign-in, prints the sign-in address once and opens a local graphical browser only for an interactive terminal sign-in without `--json`, SSH or piped output; it never waits. Without `--org` it uses the personal connection and with `--org` that organization's; the address never goes into an error or a log. A lost create answer says a row may have been created and names `auth SERVER` again and `auth status`. `se sandbox mcp auth status [SERVER]` reads the list once and never starts sign-in or lists tools. `se sandbox mcp auth rm SERVER` names the setups that use the connection, asks once (exit 2 without a terminal and without `--force`), then deletes it; running sandboxes stay, and after a lost or unreadable answer it says the connection may be deleted and names `auth status`. A 404 on the connections list reads `This server does not run sandboxes.`

`se sandbox rm NAME` saves the sandbox's files first, then deletes it. It asks once, `Delete NAME? Its files are saved first. [y/N]`; anything but yes sends nothing, and `--force` or `-f` skips the question. With no terminal and no `--force` it exits 2 and names `--force`. `--discard` deletes without saving: it asks once, `Delete NAME without saving? Its files, its unpushed commits and its save paths are lost. [y/N]`, and sends `{"discard": true}` to the delete route. `--discard --force` asks nothing; with no terminal and no `--force`, `--discard` exits 2 and names `--force`. Without `--discard` the request has no body, so the server saves first. `--json` prints the server's answer. The line it prints says `delete requested` with the state the server returns, not `deleted`, because the sandbox's workflow acts after that answer.

`se sandbox stop NAME...` sends `POST /sandboxes/{id}/stop` and `resume NAME...` sends `POST /sandboxes/{id}/start`, one request a name, and `--json` prints the answered rows as a list. A name that fails is printed with its sentence and the next is still asked, so those that worked stay as they are; the command exits 3 when any answer was 402, else 2 when any name failed. A lost, unreadable or 5xx answer says the sandbox may have been stopped or resumed and names `ls`. A server without the route (404 `Not Found`, or 405) gets one sentence and no further request. `ls` adds an `AT EXPIRY` column when a row has `on_timeout`; a stopped row reads `paused, kept until` its `expires_at`, and its price is `attempt_hourly_price_micros`, not the running price. `inspect` shows the same facts. `ttl NAME` shows the paused clock, the kept day and `on_timeout`, and names the states `stopping`, `stopped` and `resuming`; `template inspect` adds `At expiry` when the setup sets it.

`se sandbox files NAME|ID` lists what a sandbox saved: each file's whole name (`files/…`, `folders/….tar`, `unpushed.tar`), its size, and the save paths not found. `--json` without `--download` prints the server's answer, each file's signed address included. A name finds a live sandbox first and an ended one only when no live one has it; two ended ones of one name exit 2 with both ids. `--download DIR` writes each file under its name in DIR, and replaces a file already there only once the new one has arrived at its listed size. An address starting with one slash is fetched from the API with the stored login: a 402 ends the command with exit 3 and a 403 with exit 2, each with the server's own words, and neither is listed again. An external address is fetched with no login, and one storage refuses with 400 or 403 is listed again once. Nothing is written when any name is absolute or has a `..` part, a backslash or a drive. A file whose folder in DIR is a link that leads outside DIR is not written; a link that stays inside DIR is followed, and a link where a file goes is replaced, not written through. A file that cannot be written is named and the others are still tried, with exit 1; on a disk that ignores case, the second of two names that differ only by case is one of those. An empty list prints the sandbox's `error` when it has one; `--download` then exits 1, as it does while the sandbox is still saving.

`se sandbox cp SRC DST` copies one file or folder between the machine and a sandbox with the system `scp` and the SSH config `se sandbox ssh` writes. Exactly one side is `NAME:/path` (an empty path is the work folder); relative paths start in the sandbox's work folder, links are followed, a local name with a colon is written `./a:b`, a side starting with `:` or holding `/` before the first colon is local, a local path starting with `-` gets `./`, and `-` is refused. It runs `scp -s -r`, so OpenSSH 8.7 or newer is needed: a missing `scp` exits 2, and an older one fails with scp's usage and exit 1. A remote source path doubles `\` and escapes `*`, `?` and `[`, and the command exits with scp's code. Like `ssh`, its connection starts a stopped sandbox; that was read from the server's connection code and not run.

`se sandbox schedule create SETUP`, `ls`, `inspect SCHEDULE_ID`, `update SCHEDULE_ID [SETUP]`, `rm SCHEDULE_ID` and `run SCHEDULE_ID` manage schedules on `/sandbox-schedules`. `create` requires a 5-field `--cron` expression and defaults `--timezone` to `UTC` and `--enabled` to on; it maps `--type`, `--ttl`, `--network` (`open`, `list` or `off`), `--static-mcp`, `--secret`, `--privileged/--no-privileged` and `--on-timeout` (`stop` or `delete`) into `overrides`, and omits `--org` because the server files schedules under the caller's workspace (`GET /sandbox-workspace`). `ls` maps setup names from `GET /sandbox-setups` (falling back to the id), filters `--org` client-side on `owner_key`, and accepts `-q` and `--json`. `inspect` filters `GET /sandbox-schedules` client-side because there is no single-item route. `update` sends `{"enabled": ...}` alone when only `--enabled/--no-enabled` changes; otherwise it merges supplied overrides over the stored row, drops `overrides.secrets` or `overrides.mcp` when matching the chosen setup's list regardless of order, drops `overrides.prompt` when `--prompt` is passed, and sends only changed fields plus `personal_secrets`. `create`, non-`enabled` `update` and `run` check `GET /sandbox-secrets` when there is an effective secret name in a shared workspace or on a setup not owned by the caller, printing the warning line for `Members of <org>` or `Others can edit this setup, so they can use this while the sandbox runs.` On `create` and non-`enabled` `update`, every selected personal key (including one named with `--secret`) is warned on stderr and confirmed on a terminal; without a terminal, an unnamed personal key exits 2 with every effective `--secret NAME` flag while keys named with `--secret` proceed, sending all selected personal keys in `personal_secrets`. On `run`, keys named with `--secret` and MCP servers named with `--static-mcp` skip the warning and prompt; when the workspace is personal and the setup is shared, `run` also checks `GET /sandbox-connections` for the caller's own connections matching effective MCP servers, warns with each registry name and `Others can edit this setup, so they can use this while the sandbox runs.`, asks once for keys and servers together on a terminal, and without a terminal exits 2 naming every effective `--secret` and `--static-mcp`. `rm` asks once (exit 2 without a terminal and without `--force`) and uses the unsure-delete message on lost, 5xx or unreadable answers. `run` reads `GET /sandbox-schedules` and `GET /sandbox-setups/{id}`, posts `setup_id`, `revision_id`, every stored override as a top-level field (keeping explicit `privileged: false`), `prompt`, `on_timeout` (override, else setup, else `delete`), and optional `--secret`/`--static-mcp` replacements to `POST /sandboxes` with no `organization_id` or `personal_secrets`, prints the launched id, name and expiry without waiting for boot, leaves the schedule untouched, and prints the server's detail on every 409 response (exit 2). A 404 on `/sandbox-schedules` or `/sandbox-schedules/{id}` with `Not Found` or `HTTP 404` reads `This server does not run sandboxes.`

The TOML reader passes the decoded table to `validate_sandbox`. This shared
check rejects NUL, lone surrogates, known credential shapes and invalid
connection names. Errors name the setting without echoing its value.
It cannot recognize arbitrary passwords.

An eval set is keyed by its manifest's path under the newest name (`MANIFEST_PREFIXES`, `se` then `ge`), whichever file the commit holds. So `a/ge.toml` is the set `a/se.toml`, read from `a/ge.toml` until the repository renames it. A source naming its own file reads that file or, while it is missing, the older-named file beside it (`manifest_candidates`). Renaming `ge.toml` to `se.toml` keeps a set's imports, benchmark links and prompt picks. Migration `20261104_se_toml_manifest_paths.py` rewrote the stored `manifest_path` of sources, imports and benchmark links (71 rows on 2026-11-04) and the `repo_sources` default from `ge` names to `se`. It also rewrote the copy each skill refinement froze in `target.prompt_snapshot` and in its apply receipts (21 refinements, 5 receipts), because applying a Prompts refinement compares that snapshot with the import's current path and answers 409 on any difference. Its downgrade restores all of them.
The manifest migration test uses the shared reflected-table insert at the prior revision
and checks that an omitted path takes the historical `ge.toml` default.

After `authorize_source_access` checks GitHub, `authorize_source` refreshes the
stored name and default branch only if GitHub reports a change. It locks the row
with `FOR NO KEY UPDATE` and compares both fields with their values before the
GitHub call. If another writer moved either field, its pair stays. If the source
is gone at that lock, manifest reads, eval imports and benchmark links return
404, and a worker snapshot refresh stops. An unchanged name and branch require
no lock for authorization. Prompts discovery reuses the remote-only helper
on detached inputs and revalidates source/import rows before storing authorized
metadata changes (`prompt-workspaces.md`).

An import's commit never moves, so the first Prompts read keeps that commit's tree
and parsed `se.toml` in `repo_import_trees` (one row per import, so import lists
never load a tree), and each committed file of at most 2 MiB it reads is copied into CAS
under `repo_blob_objects` (source, git blob sha, digest) after its sha1 checks out. Later
reads skip those GitHub calls. A Prompts read never copies a file whose tree entry is over
2 MiB: it streams that file from GitHub unless the repository already kept a copy, which every
read then serves from CAS. A task import keeps a copy of each file, of any size, in a folder it
reads: `repo_imports.prefetch_blobs` copies ahead and `read_folder` copies what is still missing.
Neither copies a folder its tree alone refuses (`_tree_refusal`): prefetch skips it, and the
folder read refuses it.
The access check below still runs on every read.

Every read also asks GitHub whether the owner still has access. Connect stores the user's GitHub id from `/user`, and each source keeps it. Logins can be renamed and then claimed by someone else, so the id is stored, never the login. Before reading, `can_read` resolves the id to its current login with `GET /user/{id}`. It then asks `GET /repos/{full_name}/collaborators/{login}/permission`, both with the App's token, which carries `metadata: read` alongside `contents: read`. A permission of `none`, or a 404 for an id or login GitHub no longer knows, reads as `no-access`, and nothing from the repository is read. So a user removed from the repository or its org stops seeing anything that originates there, and a renamed account keeps working.

`se.toml` v1 (`ge_cli_core/repo_manifest.py`) declares `schema = 1`, `[generate]` (command and output folder), `[pipeline]` (the command that prints the pipeline digest), `[[images]]` (name, Dockerfile, context), `[[arms]]` (name, light or heavy), `[gate]` (`evidence`, the file in each task folder holding its local gate result, `gate.json` when absent) and `[prompts]` (`skills` and `files`, what the Prompts tab lists, and `mirrors`, folders baked with a copy of each skill that a prompt pull request writes too; `okf/architectures/prompt-workspaces.md`) (a skill folder whose parent folders hold a `plugin.toml` naming its `SKILL.md` is read as that plugin's whole baked skill, with no further key) and `[scan]` (`allow`, globs against a task folder's files that the owner checked, as `se push --allow`; nothing when absent). Every path is relative inside the repository. Keys v1 does not name are ignored, so a newer manifest still reads here. The fields are to be checked against the code-review repository once its split lands. Settings → Repositories gives each eval set a row of its own under the repository's name: a missing manifest reads "no se.toml: evals/ is read", since an import then looks in `evals`, a found or invalid one names its path under the status when it is away from the source's path, and the Evals column shows that set's newest import and its own Import evals.

## Human-review support count

An import response includes `human_review_task_count`, calculated from task rows
whose effective review snapshot was captured during that import (and from the published
stored generated boolean `has_review_snapshot` when read through Zero, keeping
`review_snapshot` in PostgreSQL). The Repositories
page shows this count as supported tasks. It reports the saved import capability;
it does not re-read the repository manifest when the page loads. The import and
launch binding is described in [repository imports](repo-imports.md).

<!-- Review finding declined (STA-892 local review): the save's `key_share` lock without `read`
renders FOR NO KEY UPDATE in SQLAlchemy 2.0.52 (`lock_authorized_source`). -->
Harness source imports reuse connected repositories through `POST /harnesses/imports`; they create private immutable source archives rather than task imports. A harness import can run alongside another import or source read (STA-892). It ends the source lookup transaction before GitHub authorization. The transaction that saves the version locks the source row (`FOR NO KEY UPDATE`), then the user row, the order Task QA approval takes them (it locks the source, then its `approved_by` write key-shares the user row), and writes the authorized repository name and default branch to that locked row in the version's commit, unless the row's name or branch moved since the import read it (a newer value another read stored stays, as `revalidate_repo_read` compares). A source disconnected while the archive arrived gets 404: no version is saved, and the import's storage reservation stays charged because the archive is already in CAS. An import of a commit already saved writes the authorized name to the locked source row in a commit of its own and returns the existing version, without the 404. A single commit archive, parsed as it arrives, replaces per-blob downloads, with its file set, sizes and executable modes verified against the commit tree. Saved source reads reauthorize repository access, and disconnecting a source leaves its harness version metadata but refuses its content (`harness-library.md`).

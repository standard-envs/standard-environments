---
type: architecture
title: "Prompt workspaces on repository benchmarks"
description: "Editing a repository benchmark's skill, template and instruction prompts on the platform, and running the edits against the committed prompts as one comparison."
status: draft
tags: [repo-sources, custom-benchmark, authoring, skill-overlay]
sources:
  - resource: "services/api/src/ge_api/services/prompt_discovery.py"
  - resource: "services/api/src/ge_api/services/prompt_workspaces.py"
  - resource: "services/api/src/ge_api/async_tasks.py"
  - resource: "services/api/src/ge_api/services/prompt_instruction_recovery.py"
  - resource: "services/api/src/ge_api/services/prompt_task_listing.py"
  - resource: "services/api/src/ge_api/routers/prompt_workspaces.py"
  - resource: "web/src/components/prompts-workspace.tsx"
verified:
  - by: "claude/sticky-prompt-ticks"
    at: "2026-10-12T01:01:33Z"
    details: "Open prompt files are remembered per benchmark in local storage and reopen on the next visit; a file no longer listed is dropped. The rest of the note was not re-read."
    method: "Read the added sentences against PromptsWorkspace's keyed BenchmarkPromptsWorkspace, readOpen, writeOpen, openablePaths and the one-time prune on the first fetched listing; reopens the files ticked on this benchmark at the last visit and drops a remembered file the benchmark no longer lists fail on the prior source."
    status: pass
  - by: "claude/benchmark-prompts-workspace"
    at: "2026-10-11T22:00:00Z"
    method: "Pull requests (2026-10-11): the Pull requests section read against push_pull_request and _pull_link in services/prompt_workspaces.py, the start and push routes, GithubApp.user_session and the git write methods in ge_core/github_app.py, and the callback page; test_prompt_pull_requests_api.py (14 tests: edits already on main, a refused revoke, file modes, others' commits and discarded edits, a pull GitHub refuses) and the write tests in test_github_app.py pass against bodies recorded from code_review_private that day. Pick prompts and task exclusion (2026-10-11): the picks paragraph and the Run section's exclusion read against set_picks, clear_picks, prompt_tree and open_repo in services/prompt_workspaces.py, the routes, the 20261011_prompt_picks migration and prompts-workspace.tsx; the three picker API tests and two component tests pass. Earlier: written with the code from services/prompt_workspaces.py, routers/prompt_workspaces.py, prompt_workspace_schemas.py, db/tables/prompt_workspaces.py, the 20261011_prompt_workspaces migration, ge_core/repo_manifest.py and the web files listed; test_prompt_workspaces_api.py (35 tests), test_repo_manifest.py, prompts-workspace.test.tsx and prompt-workspaces-client.test.ts pass. Not yet walked in a browser: the walk needs a repository connected to a local stack."
    status: pass
stale_after: "2027-04-01"
related:
  - "okf/architectures/repo-sources.md"
  - "okf/architectures/repo-imports.md"
  - "okf/datasets/custom-benchmarks.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/prompt_discovery.py"
  - "services/api/src/ge_api/services/prompt_workspaces.py"
  - "services/api/src/ge_api/async_tasks.py"
  - "services/api/tests/test_async_task_batches.py"
  - "services/api/tests/test_manifest_loop_lifetime.py"
  - "services/api/src/ge_api/services/prompt_instruction_recovery.py"
  - "services/api/src/ge_api/services/prompt_task_listing.py"
  - "services/api/src/ge_api/services/skill_overlays.py"
  - "services/api/src/ge_api/services/skill_refinement_targets.py"
  - "services/api/src/ge_api/services/skill_refinement_drafts.py"
  - "services/api/tests/test_skill_refinement_drafts.py"
  - "services/api/src/ge_api/routers/prompt_workspaces.py"
  - "services/api/src/ge_api/workspace_errors.py"
  - "services/api/src/ge_api/prompt_workspace_schemas.py"
  - "services/api/src/ge_api/db/tables/prompt_workspaces.py"
  - "services/api/migrations/versions/20261011_prompt_workspaces.py"
  - "services/api/migrations/versions/20261017_prompt_workspace_content_revision.py"
  - "services/api/migrations/versions/20261011_prompt_picks.py"
  - "services/api/migrations/versions/20261011_prompt_pull_requests.py"
  - "web/src/app/(app)/github/callback/page.tsx"
  - "services/api/tests/test_prompt_workspaces_api.py"
  - "services/api/tests/test_prompt_instruction_saves_api.py"
  - "services/api/tests/test_prompt_discovery.py"
  - "services/api/tests/prompt_workspace_helpers.py"
  - "web/src/components/prompts-workspace.tsx"
  - "web/src/components/prompts-workspace-recovery.tsx"
  - "web/src/components/prompts-workspace-editor.tsx"
  - "web/src/components/prompts-workspace-styles.ts"
  - "web/src/components/prompts-workspace.test.tsx"
  - "web/src/components/prompts-workspace-view.test.tsx"
  - "web/src/components/prompts-workspace-pagination.test.tsx"
  - "web/src/components/prompts-workspace-open-files.test.tsx"
  - "services/api/src/ge_api/services/repo_blobs.py"
  - "services/api/migrations/versions/20261021_repo_prompt_cache.py"
  - "web/src/components/prompts-workspace.test-support.ts"
  - "web/src/data/prompt-workspaces-client.ts"
  - "web/src/data/prompt-workspaces-client.test.ts"
  - "web/src/data/prompt-workspaces-hooks.ts"
  - "web/src/components/prompts-workspace-view-hooks.ts"
  - "web/src/data/prompt-workspaces.test-support.ts"
---

A benchmark that a repository keeps (`okf/architectures/repo-imports.md`) has a
Prompts tab on `/benchmarks/custom/{id}`. Its owner opens the repository's prompt
files, edits them on the platform, and runs the edits against the committed prompts
as one linked comparison, then opens a pull request that carries them to the
repository under the owner's GitHub account. Edits stay on the platform until then.

The tab follows `has_prompts` on the benchmark read, which says a repository keeps the
benchmark. Reaching that read takes `benchmark_access`, and `load_base` makes the same
check for every Prompts route, so shared accounts open the tab with the owner and admins.
A View share reads the committed prompts on a read-only page, and its writes answer 404:
`_workspace` shows it no workspace, because authoring keeps drafts from it. So does an
Edit share once `edit_grant_applies` is false: on an account whose role cannot write, or
on an archived or deleting benchmark. Otherwise an Edit share works the owner's drafts,
since a benchmark has one workspace and only the ticks are per user. The tab does not
read the caller's own repository sources, since `/repo-sources` lists only the sources
they own and every non-owner would lose it.

A published Community benchmark reaches every signed-in account as a View share does
(`benchmark_access(edit=False)` admits `public_benchmark()`): its readers read the committed
prompts on the read-only page, only the prompts it declares, through the owner's GitHub App
installation, with no consent beyond the publish (`custom-benchmarks.md`, Publishing).

A shared organization's benchmark reaches its members the same way (2026-12-08, STA-598,
`member_benchmark`). It can hold a task one of them made before joining, which the others
cannot read, so the listing leaves out each task the caller may not read
(`list_prompt_tasks`), and reading that task's instruction is a 404.

Overlays belong to whoever builds them, because a launch loads only its caller's. So
`build_overlays` reuses the workspace's committed overlay through `own_overlay_like` and
otherwise stores the caller's own copy. Task QA keeps its own owner-or-admin gates, so a
shared account refines in Prompts by hand; a pull request still needs the GitHub account
that connected the repository.

A share reaches only the benchmark's prompts: those `se.toml` declares, or the owner's
picks where they replace them. `/prompts/tree` and the picks routes read the whole
repository, so they stay with the owner and admins (`load_base(whole_repository=True)`)
and the page hides **Pick prompts** from a share.

A write through `_locked_base` holds the `prompt-source` advisory lock through its final
check and commit. A grant change (`require_grant_change`) takes the benchmark's review
key, then that lock shared, then checks owner or operator again under a row lock, so a
revocation or downgrade either waits for the write or lands before the check. The lock
is not the benchmark row, as authoring's is, because deletion and import completion take
that row and the repository link in opposite orders.

Task QA's Apply to Prompts action saves reviewed benchmark skill candidates into
these same drafts, preserving support files and requiring the frozen full bundle,
repository mapping, ownership, import and edit revisions to remain unchanged. All
changed files and the retry receipt save atomically. Applying needs no evaluation
and opens no pull request; the owner can test the drafts here before promoting them.
Skill/template saves and removal of an edit advance `content_revision`, even when
the file returns to repository bytes. This invalidates prepared Task QA snapshots
across the workspace, including saves outside the selected skills. Retried draft
application uses the revision saved in its receipt and does not advance it again.

The revision migration test seeds existing workspaces through tables reflected at
the old revision, so later ORM defaults cannot prevent the backfill assertion.

Without a saved view, Prompts selects enabled skill roots' `SKILL.md` entrypoints, or
current task instructions when no eligible root entrypoint exists. Support files,
including nested `SKILL.md` files, start unchecked and remain available to select.
Refinement targets use these same actual skill roots for their default paths; saved
selections still permit explicitly selected support files.
An explicitly saved empty view remains empty. Task QA edits exactly these per-user
benchmark ticks and never writes the view; its Apply holds the same per-user view
lock, so an untick here waits until an Apply that read the ticks commits. Successful
Prompts saves refresh open Task QA conversations and refinement targets.
Mounted editors reconcile refreshed saved ticks after local saves settle and keep
unsaved text mounted independently of proposal permissions.
A confirmed Edit-to-View change on the benchmark discards local text drafts and
refreshes each open file's exact read, including its retained draft and revision when
present. The saved text stays readable and server-saved drafts remain.
Every ticked file, restored defaults and saved selections included, opens its editor
and loads its text at once; reads run in parallel through the query cache, and
restoring a selection writes no selection change. Recovery remains an explicit
content-open action.

Task QA's [prompt preparation and approval contract](task-qa.md#prompt-changes-and-comparisons)
owns detached source reads and revalidation. Applying a proposal reads current
workspace CAS edits and saves all selected changes atomically.

## What is listed

`se.toml`'s optional `[prompts]` table names `skills`, folders whose child folders are
skills, and `files`, other prompt paths or globs such as a generator's template
(`ge_cli_core/repo_manifest.py`). The table read is the one in the benchmark's own eval
set's `se.toml`, the set its import came from (`repo-imports.md`), so two plugins of
one repository list their own prompts. `GET /custom-benchmarks/{id}/prompts` reads the
tree at the benchmark's imported commit once, through the source's access check, and returns
each skill folder with its files, the template files no skill folder holds, and each
member task's executable instructions from its imported bundle. Harbor's shared
`declared_instruction_paths` helper uses the steps named in `task.toml`, or the root
`instruction.md` when no steps are declared; other step-shaped files are excluded.
Task QA uses the same declared instruction list. Without `[prompts]` only
instructions are listed.
Listing uses the authorized task-manifest reader; missing tasks return 404 and
unavailable or invalid task manifests return 409 through shared error translation.
No request limit refuses prompt reads, saves or listings: a user's parallel reads all
run, and capacity is scaled in the infrastructure (principal, 2026-10-21). Read, save
and discard prepare inside the request's transaction; the route commits before
consuming the returned CAS or GitHub iterator.
A package import saves only its mapping and an empty tree. The first prompt
read fills in that tree without changing the pinned manifest.
The first read of an import keeps its commit tree and parsed `se.toml` as that
import's `repo_import_trees` row; later reads skip GitHub's head
commit, manifest and tree calls, since a commit never changes. Only a repository read
loads that row (`prepare_repo_read`, `read_repo`); `load_base` leaves it, so saves, view
writes and instruction reads never decode the tree. Task QA discards its discovery
writes but keeps the tree its read fetched, in its own transaction. The first read of a
committed file verifies the git blob sha1 and copies the bytes into CAS, recorded in
`repo_blob_objects` (source, blob sha, digest); later reads, skill overlays and Task QA
stream that copy (`services/repo_blobs.py`). Repository imports write the same rows, one
per blob whose bytes hash to its sha (`record_blob`, shared with `keep_blob`), so a file
an import copied is read from CAS here too, and the reverse (`repo-imports.md`). An
import keeps blobs of any size, so a blob larger than the 2 MiB prompt cap is served from
its kept copy when an import made one, and otherwise streamed from GitHub uncopied; one
whose entry fits but whose bytes from GitHub pass the cap is refused (413,
`BlobTooLarge`) and never served. The first
read's copy runs under the read's shared source locks but before the workspace row lock,
so other reads never wait on it and a writer waits for the cold fetches in flight; two
cold reads of one blob may both fetch it, and one row is kept. The live access check (installation token,
repository, collaborator permission) still runs on every read, so revoked access
refuses cached files too.
Listing, picked-root migration and instruction discovery impose no aggregate
member-count, input-transfer or instruction-path output threshold. Responses retain
complete ordered selections. Existing per-manifest, file and Harbor declaration
validation still applies.
The discovery boundary test lists 1,001 members through the real endpoint. Its shared
fixture imports two tasks, then seeds the remaining members with distinct verified CAS
manifests, exact benchmark references and import metadata. Separate marked/unmarked
cases compare seeded task, gate and import rows against a real reimport. New seeded
families have no jobs or trials, so their empty score projections are already complete;
the fixture clears only their refresh marks, with production projection parity checked
in the small cases. Real-import tests still cover authorization, source changes and
instruction edits, and the boundary test checks the benchmark's lexical member order.
The `prompt_instruction_recovery.py` service owns retained lookup, identity checks
and old-draft read/save/discard, alongside shared instruction text and mutation
helpers. The workspace service retains base authorization, workspace
locks and synchronization; it passes an already-locked workspace to recovery.
The recovery service exposes shared instruction reads, mutation, error translation,
retained identity and lookup as public operations; workspace callers use that API.
Instruction helpers never commit. Shared batch lifetime handling in `async_tasks.py`
drains owned work through repeated cancellation and retains child exceptions.

The `prompt_task_listing.py` service authorizes all member tasks in one query before
manifest I/O and reads current draft revision metadata in one SQL query, binding the
complete UUID selection as one array so asyncpg's argument limit does not cap it.
It projects members in batches of at most eight. Each batch holds only its base and draft
manifests and verified `task.toml` bytes; full inputs are released after producing
that batch's task and recovery rows. Repeated digests are reused within a batch,
while later batches may fetch them again. Metadata and complete response rows still
grow with the selection; this bounds retained full inputs, not total response heap.
The shared reader admits eight manifest fetch/decode pipelines per API event loop
before fetching raw bytes, with one decoder slot after fetch. Later readers wait
without raw bytes. Cancellation drains owned fetches and decoding before pipeline
admission is released. Separate loops/processes have separate slots. Registry values
are weak references; active readers retain their slots, so completed contended loops
can be collected. Generic callers retain the existing complete-manifest result contract.
Task configurations verify content addresses and obey Harbor's per-file cap.
Manifest indexing and Harbor declaration parsing run off the API event loop;
cancellation drains that worker before releasing admission. Base/draft comparison
reuses each batch's verified entries and preserves folder order without concurrent
operations on the SQLAlchemy session.
Listing-driven import rebase and retained recovery scope their full input cache to
one old/current task and revision comparison at a time. Prepared synchronization
carries the member map and reusable cache, clearing full entries and file bytes
between drafts. Other callers seed a per-comparison cache from verified old entries.
Existing authoring reads retain their 16 MiB manifest and 2 MiB file limits, and
Harbor retains its per-task declaration validation. A later integrity or declaration
failure rolls back workspace import links and draft revision pointers.
The `prompt_discovery.py` service owns detached source reads and revalidation.
It also exposes workspace-facing repository reads and converts saved picks to
executable prompts. `prompt_workspaces.py` retains compatible imports for existing
callers.
Prompts GET, PUT picks, and Task QA session discovery prepare detached source/import inputs,
end their read transaction explicitly, then authorize and fetch GitHub reports and trees
without a DB session. Database synchronization re-reads and validates those inputs,
then applies authorized renames and legacy import naming in the caller's transaction.
PUT picks takes its source advisory lock after GitHub completes, then holds a shared
benchmark-link row lock while refreshing and validating the source/import and saving.
A source or import changed during GitHub reads returns 409 without changing picks.
An archive committed during detached GitHub reads also returns 409 without saving
picks; detached inputs do not retain a benchmark ORM row across that boundary.
The listing returns files with their imported commit and normalized configured roots.
Callers use `discover_prompts`; the router's prepared-listing entry projects a
repository read fetched outside its transaction.
A benchmark source lock serializes picked-root changes before workspace
locks. A file read takes the source lock and source/link row locks in shared form
(`pg_advisory_xact_lock_shared`, `FOR KEY SHARE`), so reads of one benchmark run
together and wait only for a writer. QA approval and comparison preparation acquire
the source lock exclusively before reading workspace prompt bytes. Refinement snapshots acquire that advisory lock, then source and
benchmark-link row locks in the same order as picked-root updates, before workspace
locks. Locked inputs are refreshed before use. Shared helpers never commit
caller-owned writes.
Prompts listing holds source-row then benchmark-link locks before unconditionally
refreshing its base and members through migration; resetting picks uses the same
fence and refuses a stale workspace until listing synchronization and any retained
recovery finish.
File read/save/discard, bulk instruction edits, ordinary overlay snapshots and
publication authorize first, then take the source advisory, source-row and
benchmark-link locks before refreshing the base and locking the workspace.
Import completion cannot remove a folder between declaration and an acknowledged
mutation; unrelated saved draft links and revisions remain unchanged.
Refinement overlay builds reuse their caller's snapshot locks. Ordinary overlay
builds retain their existing commit before archive streaming.
An open ordinary editor whose path is no longer available keeps its text read-only
and copyable, disables Save, and offers local Discard without a file mutation.
Only retained instruction paths remain writable through unlisted recovery; ordinary
skill and template edits offer the separate Unlisted Discard action.
The API marks exact retained instruction rows with `instruction_recovery`; UI recovery
eligibility uses that marker, defaulting false, independently of executable declarations.
A deleted current declared instruction opens as empty and Save or Discard recreates it
under the linked draft revision fence, preserving other edits and required-root rules.
Fresh instruction edits reject paths absent from the imported task's declarations.
Retained changed instructions have the recovery access described below.
Rebasing preserves only instructions declared by the replacement
task; retaining a retired step file does not carry its old edit onto the new import.
A deleted declared step stays deleted after rebase, distinct from an empty file;
a replacement without that declaration skips the old change. Reads authorize the old
draft and use the comparator's immutable revision without adding a task identity lock.
Before replacing a draft link, rebase checks every changed instruction-shaped path
against the original task's declarations. A saved legacy root or undeclared step
blocks migration and publication. Listing catches only that specific conflict,
rolls back attempted migrations to a savepoint, and returns `rebase_conflict` with
the old import and each instruction's exact task, draft, revision and CAS metadata.
Current task rows remain separate; stale draft links never become current run inputs.
Other refusals, including unavailable or corrupt objects, retain their existing errors.
Read, save and discard resolve exact changed legacy paths from the stored old link
before synchronization, preserving ownership and draft permissions. Writes retain
the checked revision fence; current declared instructions still synchronize normally.
The internal instruction-location record names the folder, task id and relative path;
workspace and retained recovery use those fields for reads, saves and discards.

The owner may pick the prompts instead (Pick prompts on the tab). `GET
/custom-benchmarks/{id}/prompts/tree` lists the commit's folders and files; `PUT
.../prompts/picks` stores `skills` (folders) and `files` (paths or globs) on the workspace
(`picked_skills`, `picked_files`), each refused with 422 unless the commit has it; and
`DELETE .../prompts/picks` returns to `se.toml`. Picks replace the manifest's `[prompts]`
for every read, save and overlay build, and the listing says which applies (`picked`). A
skills entry holding `SKILL.md` is one skill; any other is a folder of skills,
whose child folders count only when they hold `SKILL.md` (an unrelated sibling folder
is skipped rather than failing the overlay build). A skill folder is its own files unless a
`plugin.toml` in a folder above it has a `[skill]` whose `entry` is that `SKILL.md`: the skill
is then what `ge_core.run_plugins.skill_layout` bakes for that plugin (the entry, each
`include` folder and each `shared` component from the plugins root's `shared/` under its own
name, and a `VERSION` made from the manifest; `_joined` normalizes the component's
`../shared/<name>` to the tree path the repository lists; since 2026-12-03 `SkillSpec`
refuses an `entry` or `include` that is not a normalized relative path, so a manifest whose
path climbs out of its plugin folder does not parse and no other folder's files join the skill;
and `_joined` refuses the Prompts read with `WorkspaceRefused` when a path leaves the repository,
as a repository-root `plugin.toml` naming a `shared` component does, since that root has no folder
beside it), so the listing,
the overlay, Refine's editable set and the pull request's mirrors cover scripts, config and
brief templates that sit outside the skill folder. `RepoPrompts.skills` builds it from the manifests
`fetch_repo_read` reads with the tree, at or above every declared or picked skill root (`plugin_manifest_paths`), each through `fetch_verified_blob` like any other repository blob, so a manifest GitHub no longer has refuses the read. If the owner changes picks while that read is in flight and the new picks need a manifest it did not fetch, `open_repo` refuses with "Prompt picks changed; reload before continuing" rather than lay a plugin skill out as a plain folder. An overlay with two skills of one name is refused, as the listing refuses it. A `plugin.toml` that does not parse, or names another entry,
leaves the folder plain. Each list, declared or picked, holds
at most `MAX_PROMPT_PATHS` (200) entries, which bounds a listing's matching work. A
picked `SKILL.md` file stands for its skill folder, so its edits run instead of only
reaching the pull request; picks stored before this read the same way. Changing or
clearing the picks drops the cached committed overlay, so the next run builds it from
the new picks. The cache also records `committed_members`, a digest of the overlay paths,
blob shas and `VERSION` it was built from, and is served only while that digest and the
commit still match, so a change to what a skill holds rebuilds it (a row written before the
column existed has none and rebuilds once). The listing returns the applied roots unexpanded (`roots`), and the
picker starts from them, so a picked folder of skills or a glob stays one pick; a glob
has no tree row, so the picker lists it apart to be unticked. A skill edit
reaches every task in the run through its overlay; a picked file outside a skill folder is
not run, since no generator runs here, and only goes into the pull request.
`files` globs match folder by folder: `**` spans any number of folders, and other
parts go through `fnmatchcase`, so a repository's pattern cannot make the match
backtrack without bound. Each file is marked when the workspace holds an edit, and
"changed upstream" when the edit was made from content the imported commit no longer
has. Each task carries its draft, the draft's current revision, and the paths besides
the instruction where the draft differs from the task (`other_changes`). An edit whose
file the listing no longer shows (a later import removed it, or it is no longer picked)
is listed under `unlisted`, marked changed upstream when its file is gone, and the tab
shows Discard, since it would otherwise still reach a pull request.
A changed legacy root or step retained in the current workspace draft also appears
here, with its exact CAS metadata. Its Open action uses the existing editor, whose
dirty state blocks closing and GitHub publication; other unlisted files keep only
Discard. The retained instruction can be read, revised and discarded while that
actual change remains linked to the stored workspace import; no fresh undeclared instruction
is admitted. Current legacy saves and discards compare the checked revision under the
authoring draft lock; a generic draft write after eligibility returns 409 and requires reload.
An added legacy root or step absent from the committed task can also
be revised and pushed as an addition; saving empty text keeps an empty added file.
Discard removes an added file through an immutable draft revision, or restores an
existing file's committed bytes, then ends legacy access. Removing an added root
requires workspace-validated eligibility, supplied at the authoring boundary.
Generic authoring independently checks the immutable task base has no root and
retains required-root refusal by default; it does not query workspace tables.
Roots present in the base and new-task scaffold roots remain required. Other task edits
and declared steps are preserved. Push
includes every changed retained instruction-shaped path, including these legacy
edits. Authorization and path validation are unchanged. QA selection still admits
only Harbor-declared instruction paths, so these retained edits do not become QA
proposal targets.
After a reimport conflict, a fresh Prompts load shows retained old instruction
editors with Save and Discard. Normal picking, publication, bulk edits, comparison
and view autosave pause while recovery is active. Current editor buffers stay mounted
but hidden. A dirty recovery editor blocks its list Discard; failed explicit editor
Discard keeps its text. Background removal preserves unsaved old text read-only until
local Discard clears it; that action does not delete current task content.
If the benchmark detail confirms an Edit-to-View downgrade, the workspace closes
recovery and clears its local recovery draft. It waits for any earlier listing read,
then refreshes the exact viewer's listing once to show the committed prompt tree.
If that read fails while a cached conflict hides the tree, the error offers Retry.
Retry reads the viewer's listing on click and keeps recovery closed. The refresh
over a cached conflict has no retry on failure, focus or reconnection. A first
visit without a cached conflict follows the usual listing retry policy.
The last retained discard refreshes the current task projection and migrates remaining
declared edits. Server migration and publication remain blocked until review completes.
Recovery GET, PUT and DELETE send both `X-Prompt-Draft-Id` and
`X-Prompt-Revision-Id` from the conflict listing. A retained path without the pair
returns 409 and requires a reload; an incomplete pair returns 422 and a stale
identity returns 409 before current-file fallback. Ordinary current files still
accept requests without recovery headers. Responses to task saves include their exact
`revision_id`, allowing the editor to rebind its own successful save safely.


## Where edits live

A `prompt_workspaces` row per benchmark holds the workspace. A skill or template edit
is a `prompt_workspace_files` row naming the CAS digest of the file's whole content;
`PUT /custom-benchmarks/{id}/prompts/files/{path}` stores it, capped at the draft file
size (2 MiB, 413 above), `GET` streams the edit or the committed blob, and `DELETE`
discards it. Single-file and batch save services also cap encoded bytes before
writing any file; a batch containing an oversized file writes none of its files.
An instruction has one store: the task's draft, recorded in
`prompt_workspace_drafts`, so the same routes on an `instruction.md` path write, read
and reset a draft revision. When a new import moves the benchmark's members, skill and
template edits stay, and each drafted task's draft is remade on its new version with
the same instruction text. Owners, operators and shared accounts reach a workspace, as the access paragraphs above say; anyone else
gets 404, and a lost GitHub grant answers 409 with the reason. Disconnecting the
repository keeps the workspace; its `import_id` is set null with the source's imports.

`POST /custom-benchmarks/{id}/prompts/instructions` applies one append or replace to
the selected tasks' instructions, all or none. It takes at least one task id and
sets no member-count cap, so a select-all's identifier list fits one request.
A task the edit leaves alone (no match,
already ending with the text, a replace whose new text equals the old, or an append
or replace that would grow it past the file cap in UTF-8 bytes,
sized before the string is built) is listed with the reason. The route holds one of
the caller's upload slots, as the file and overlay routes do, because each task's
bundle is read and rewritten. In the Prompts tab a checkbox on the "Task instructions"
heading ticks each task with a declared root instruction or clears the selection,
half-ticked when only some eligible tasks are ticked. The edit form starts folded
behind an "Edit selected instructions · N" toggle
and opens on a paper card; text typed there survives closing it.
The bulk route authorizes all selected tasks in one UUID-array query before storage
reads, including full-size requests without PostgreSQL's per-argument limit. Verified
manifests and task configurations are read in batches of at most eight and released
after producing compact root-eligibility decisions. Repeated digests and root
eligibility are reused within each batch, keyed by the full
`task.toml` entry and the root's existence, directory flag and mode. Root content bytes
and other step files do not affect Harbor's root eligibility; the unchanged Harbor
helper decides each key, and verified layer manifests cannot contain symlinks.
The bulk route validates every selected task's declared root before synchronizing
the workspace or editing any task; an absent or undeclared root returns 422 for the whole
batch. Subsequent draft reads and writes retain their existing authoring limits.
The checkbox and saved selection include only
tasks whose declared instruction paths contain the root path; step-only instructions stay
available through their individual Open controls. Listings without `instruction_paths`
keep the legacy root-only fallback.

## Running the edits

`POST /custom-benchmarks/{id}/prompts/overlays` builds two skill overlays from whole
skill folders: the committed files, streamed from GitHub, and the same folders with
the workspace's edits, streamed from the CAS. Both are the caller's. The
edited id equals the committed one when no skill file is edited, and both are null
when the manifest declares no skills. Run in the tab builds them, then opens the run
launcher with `promptArms`: each launched version runs twice, as Committed prompts
(the committed overlay) and Edited prompts (the edited overlay plus `task_drafts`, the
drafts that run in their members' slots; see `okf/datasets/custom-benchmarks.md`).
The listing carries each edit's content digest; arms built before an edit or discard are
dropped with "Edits changed since the arms were built", so a launch never runs stale
prompts. An editor holding an unsaved draft says so when its file changes underneath
(a bulk edit, say), but not while its own save or discard rereads the file and the
listing, cannot be closed until it is saved or discarded, and holds the
pull-request redirect. The tab stays mounted (hidden) once opened, so switching to Tasks,
Runs or Run scores keeps unsaved text, and an open file rereads on window focus, so a
save from another tab raises that warning before Save. Each user's ticks (the files selected for prompts and the tasks picked for a bulk edit) are kept per benchmark in `prompt_workspace_views`, keyed `(user_id, benchmark_id)`: the listing returns the caller's own `view`, and `PUT /custom-benchmarks/{id}/prompts/view` replaces it on every change, one save in flight at a time with only the latest state sent next, so the ticks come back in any browser or on any port. Ticks a browser kept in local storage before 2026-10-17 (`ge.prompts.open.<benchmark id>`) are not imported: that key names no user, so any identity on the same origin could have claimed them. Remembered files and tasks are checked against fresh listings, never the cache. A refreshed saved view replaces settled ticks, while any editor holding unsaved text remains mounted until saved or discarded. The workspace remounts per benchmark, so no open file or draft carries into another one. The arms' key includes the imported commit, so a newer import
drops them too. The Run section lists every task, all included; an excluded task leaves both arms (the
launch becomes a subset selection, and its draft is not sent). The listing's
`instruction_edited` flag identifies revisions that change a Harbor-declared instruction.
Only those drafts enter the Edited arm; legacy-only and grader-only drafts use committed
task bytes, including when a skill edit enables Run. Older listings without the flag
cannot add task drafts to the arms. Run stays disabled, with
its reason, until a skill file or a declared instruction is edited and one task is included;
template edits are not run, since no generator runs on the platform. The arm summary
names any draft that changes files besides its instruction. Each version runs twice, so
the launcher refuses more than two versions with prompt arms. A launch switches the page
to Analyze with its new run groups selected. On an archived benchmark, or for a caller without write access, the tab
opens files read-only and offers no save, pick, bulk edit, run or pull request.

Each ready GE Analyze report offers **Use recommendations** when the benchmark has
a Prompts tab. It opens that tab with `previous_analysis` set to the displayed report,
retaining the selected runs and baseline. The workspace reads that authorized report's recommendations beside the editors; applying them is
manual. The URL retains the context when the new groups open in Analyze, and each
subsequent analysis launch records `previous_analysis_id` and stages those suggestions.
The button shows for every ready report, but a run-analysis 0.21.0 report writes no suggestions,
and 0.21.0 does not read the staged file, so only a report from before 0.21.0 has suggestions to use.
A launch from the tab sends that report and any issue the applied refinement named
(`origin_issue_id` on the overlays read) as the comparison's `origin`, which
`comparison_origins` keeps, so its measured verdict reaches the report and the issue.

## Pull requests

**Open pull request** (**Push edits to GitHub**, beside a link to the last pull, once one exists) asks `POST
/custom-benchmarks/{id}/prompts/pull-request/start` for GitHub's sign-in URL, which returns
to the page's own callback (`callback`, see `okf/architectures/repo-sources.md`); its state
is `pr.<benchmark id>.<expiry>.<mac>`, an HMAC over the caller and the benchmark, so
only that caller can complete it for that benchmark. GitHub returns to `/github/callback`,
which sees the `pr.` state and posts the code to `POST .../prompts/pull-request`.

That route exchanges the code for a user token with `GithubApp.user_session`, which
revokes the token when the push ends, however it ends; nothing stores it. A refused
revoke is logged rather than raised, since the work is already on GitHub and the token
expires within 8 hours. The token
writes as the owner, so GitHub allows only what both the App (contents and pull
requests: write) and the owner may do. The push refuses a GitHub account other than the
one that connected the repository, and refuses with the paths when `main`'s copy of an
edited file differs from the one the edit started from. An edit `main` already holds (its pull merged)
has landed: it is neither a conflict nor pushed again, and when every edit has landed
the push answers that there is nothing left to commit. It then creates a blob per
edited skill or template file (streamed from the CAS) and per present edited
instruction, one tree on the commit the branch started from, and one commit;
missing changed instructions use null-sha tree entries without blob uploads.
Publication authorizes the draft and reads the comparator's exact immutable revision,
keeping deletion distinct from empty text and preserving upstream conflict checks;
an already-absent upstream file counts as landed. As before, each file takes its mode
from `main` (or the imported tree for a file `main` lacks), so an executable stays one
and a chmod made on `main` is not undone.
`se.toml`'s `[prompts].mirrors` names folder globs where the repository bakes a copy
of each skill (the code-review repo's `evals/team-tasks/*/environment/skills`): each
edited skill file is written, with the same blob, to `<mirror>/<skill>/<path>` in every
matching folder on `main` whose copy of that skill has its own `SKILL.md`, at the path the
skill's overlay gives the file (a plugin skill's `scripts/...` file lands under
`<mirror>/<skill>/scripts/...`), so the pull keeps the evals in
step and the repository's staleness test passes. A shared component's file is baked by
every skill that declares it, so since 2026-12-03 its edit is mirrored for each of those
skills, not only the first one listed. Picks keep the manifest's mirrors, and
the mirrored paths join `pr_paths`, so discarding the edit reverts them too.
The first push makes branch `ge/prompts/<benchmark>-<commit>` off `main` and opens the
pull request, deleting the branch again if GitHub refuses the pull. The pull is titled
"Prompt edits from <benchmark>", and its body reads "Edited on Standard Environments:"
(the product name in `ge_api.settings.PRODUCT_NAME`) followed by one line per edited
path. While that pull is
open, a later push commits onto the branch tip, so commits others pushed to other paths
stay (a pending path takes the workspace's content, the owner's latest edit), and a path
the last push wrote (`pr_paths`) that is no longer edited goes back to its content on
`main` now, not at the pull's base, so the pull never reverts a change `main` made since. Once the pull is closed or merged, the next push starts a
new branch and pull. The workspace keeps the pull's number, link, branch and base commit
(`pr_*` columns). A 403 or 404 on a write answers 409 "the GitHub App or your account
cannot write to …", and nothing points at the objects already written.

## Task QA and step instructions

[Task QA](task-qa.md) can propose selected prompt edits for admin review. Instruction
read, save, reset, rebase and PR paths now accept `steps/<step>/instruction.md` as
well as the root instruction. The task rail offers root Open only when that root
is listed; step-only tasks retain their individual step Open actions.
The rail shows 25 tasks per page and 20 step instructions per visible task, with
Previous/Next controls and displayed ranges. Paging changes neither saved file
choices nor global bulk selection; open editors remain mounted across pages.
Refreshed listings clamp task and instruction pages when their rows shrink.
Step edit badges use the owning task's `other_changes`, without scanning other tasks.
Resetting one path preserves the other step edits.
Instruction saves and QA approvals compare every draft file with the committed
bundle to detect a complete reset, including tasks with no root instruction.
The listing's `other_changes` keeps its existing non-root file contract, so edited
step instructions remain visible there until they are reset.
Rebasing onto a newer import carries edits only to instruction paths still present;
removed step instructions are dropped instead of blocking workspace synchronization.
Approved repository QA edits are tested from this tab's run launcher; Task QA's own
comparison is for My Tasks and ordinary collections. The [comparison protocol](task-qa-comparisons.md) describes this lifecycle
and its per-task input lifetime; no aggregate transfer/cache allowance is introduced.
Both APIs use `workspace_errors.py` for the same 404/409/422 workspace refusals
and sanitized 502 transport errors; neither router imports the other.

Task QA uses the public `synchronize_workspace` and `inspect_task_draft` service
operations for import rebasing and revision/change inspection. Draft inspection
lives in `prompt_task_listing.py`; `prompt_workspaces.py` retains its public import.
Workspace routes use the same synchronization and file comparison operations.
Refinement provenance snapshots also synchronize through this public operation.
Reviewed skill handoffs batch declared file edits from the authorized repository
snapshot while keeping the workspace lock through validation and persistence.

Benchmark Task QA skill refinement uses the same enabled skill roots and current
workspace edits. Each new benchmark preparation uses the latest saved draft;
an older active private revision does not override it. Explicit revision history
can supply prior feedback while preserving the current draft baseline.
Its editable-file defaults follow the files checked in Prompts,
using the caller's persisted `PromptWorkspaceView.open_paths` and the API's exact
source-to-overlay path mapping. The former browser-local selection helper is removed. An explicit empty saved selection stays empty;
without a saved view it selects skill entrypoints. Successful view saves invalidate
refinement targets and Task QA conversations without waiting for active refetches, so queued selection saves
can proceed. In-flight saves still invalidate targets after the workspace unmounts.
Returning from another browser tab refetches these defaults. Users can adjust the files in refinement before preparation; whole
enabled folders, including unchecked support files, stay in the frozen bundle. Other standalone prompt
files and task instructions remain in their existing prompt-edit workflow.

Refinement discovery and bundle construction share canonical skill basename
validation, refusing collisions with guidance to rename or disable one skill.
Refinement opts into an atomic overlay build: the workspace lock is refreshed
before reading picks and remains held through streaming, so selection and edit
writes cannot overtake preparation or activation. Other Prompts builds keep their
existing commit-before-stream behavior. Refinement routes hold the shared per-user
upload slot while streaming; any later refusal rolls back their overlay rows.

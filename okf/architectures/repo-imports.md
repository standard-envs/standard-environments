---
type: architecture
title: "Repository imports: a repository's committed evals as tasks and a benchmark"
description: "Stage 3a of repositories as task sources: importing a connected repository's committed eval tasks at its newest commit into private versions, trusted on each folder's gate result, and held by a repository benchmark."
status: draft
tags: [repo-sources, github, authoring, custom-benchmarks]
sources:
  - resource: "services/api/src/ge_api/services/repo_imports.py"
  - resource: "packages/ge-core/src/ge_core/repo_tasks.py"
  - resource: "services/worker/src/ge_worker/workflows/repo_import.py"
verified:
  - by: "claude/import-fetch-ahead"
    at: "2026-10-12T14:28:33Z"
    details: "Import speed (2026-10-12): packed reads up to FILES_IN_FLIGHT (8) files of a folder from GitHub at once, in tree order."
    method: "Read the added sentences against repo_tasks.packed/_opened/_release and FILES_IN_FLIGHT; test_a_folder_reads_several_files_from_github_at_once fails before (peak 1) and passes after; the release sentence against packed's finally/_release and bundle_stream.store_streamed_bundle's finally, with test_a_body_the_reader_stops_on_is_closed_before_the_refusal red then green; timed live against davidbzyk/code_review folder tree efd5f171 (119 files): 21.9 s at 1, 3.2 s at 8, same sha256 (rerun after the review fixes). The rest of the note was not re-read."
  - by: "claude/import-archive-bytes"
    at: "2026-10-12T13:58:03Z"
    details: "Import archives (2026-10-12): an archive in an imported folder is skipped before both archive findings, so an uncompressed .tar or stored .zip whose member bytes look like a credential imports too."
    method: "Read the changed sentence against upload_secrets._reasons (is_archive and not archives skips the entry); test_a_folder_holding_a_code_snapshot_imports[repo.tar] and [repo.zip] fail before and pass after, [repo.tar.gz] passes both. The rest of the note was not re-read."
    status: pass
  - by: "claude/import-archives"
    at: "2026-10-12T13:37:16Z"
    details: "Import archives (2026-10-12): a nested archive in an imported folder is no longer a finding; other findings still fail the folder."
    method: "Read the changed sentence against repo_imports.import_task and upload_secrets.check_upload_secrets/_reasons (archives); test_a_folder_holding_a_code_snapshot_imports fails before and passes after, test_a_folder_holding_a_credential_is_refused still passes. The rest of the note was not re-read."
    status: pass
  - by: "claude/import-fanout"
    at: "2026-10-12T00:32:11Z"
    details: "Folder fan-out: RepoImportWorkflow reads up to FOLDERS_IN_FLIGHT (8) folders at a time behind workflow.patched; the rest of the note was not re-read."
    method: "Read the changed sentences against workflows/repo_import.py, RepoImportActivities.task's one transaction, and index_prepared_bundle, which takes lock_task_identity first and reaches org_refusal (orgs._lock_org) only after its existing-digest return; test_folders_are_read_several_at_a_time_up_to_the_bound fails on the prior source with a peak of 1."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:01:20Z"
    details: "Credential check (2026-10-11): imported folders run the upload credential check with no allow globs. The rest of the note was not re-read."
    method: "Read the added sentence against repo_imports.import_task (member_scan, check_upload_secrets) and RepoImportActivities' key_prefix; test_a_folder_holding_a_credential_is_refused fails on the prior source."
    status: pass
  - by: "claude/security-gaps"
    at: "2026-10-10T22:59:03Z"
    method: "Attestation only: links the threat model, whose TM-28 (task-name takeover through the shared indexer) and TM-29 (folder activities on the control queue's slots) describe this note's import path. Re-read the claims those rows rest on: imports index through index_prepared_bundle, and RepoImportWorkflow runs one folder activity at a time with a 15-minute timeout. No sentence in this note changes."
    status: pass
  - by: "claude/repo-evals-import"
    at: "2026-10-10T17:40:00Z"
    method: "Written with the code. The GitHub calls were built against live responses recorded on 2026-10-10 (recursive commit tree, one folder's tree, unknown tree 422, unknown blob 404, tarball size); the flow was walked in a browser on worktree servers with a local Temporal and the worktree worker: Create benchmark from davidbzyk/code_review_private imported all 16 folders at 1a49895 (126 MB) through RepoImportWorkflow, and a second import reused all 16 without reading GitHub."
    status: pass
stale_after: "2027-01-01"
related:
  - "okf/architectures/repo-sources.md"
  - "okf/architectures/security-threat-model.md"
  - "okf/architectures/task-orgs.md"
  - "okf/datasets/custom-benchmarks.md"
depends_on:
  - "okf/architectures/repo-sources.md"
covers:
  - "packages/ge-core/src/ge_core/repo_tasks.py"
  - "packages/ge-core/tests/test_repo_tasks.py"
  - "services/api/src/ge_api/services/repo_imports.py"
  - "services/api/src/ge_api/services/repo_import_pointers.py"
  - "services/api/migrations/versions/20261010_repo_imports.py"
  - "services/api/migrations/versions/20261014_eval_sets.py"
  - "services/api/tests/test_repo_imports_api.py"
  - "services/api/tests/test_repo_import_lifecycle.py"
  - "services/api/tests/test_repo_import_prefetch.py"
  - "services/api/tests/repo_import_pointer_support.py"
  - "services/api/tests/test_repo_imports_pointer_ownership.py"
  - "services/api/tests/test_repo_import_pointers_query.py"
  - "services/api/tests/test_repo_import_package_secrets.py"
  - "services/worker/src/ge_worker/repo_imports.py"
  - "services/worker/src/ge_worker/workflows/repo_import.py"
  - "services/worker/tests/test_repo_import_workflow.py"
  - "web/src/components/repo-imports.tsx"
  - "web/src/components/repo-imports.test.tsx"
---

An import reads the eval tasks a connected repository already commits, at the newest commit of its default branch, into the owner's private versions. Nothing in the repository runs: its own CI regenerates and checks the tasks, and the platform only reads what is committed. There is no commit picker; backing out is done by making an earlier import current.

## Finding the tasks

When GitHub reports a rename or default branch change during eval set selection,
an import or benchmark link returns 404 if the source was removed before the
metadata update could lock it. The worker skips a snapshot refresh in the same
case, before resolving legacy links.

`POST /repo-sources/{id}/imports` needs the contributor role, as `POST /bundles` does, since an import writes and trusts versions; making an import current and linking a benchmark need it too. It reads the source's eval sets at the default branch's newest commit (`chosen_set`; each `se.toml` is a set, `repo-sources.md`) and imports one: the body's `manifest_path` names it, and may be left out only when the repository has one set. A repository with several refuses an import that names none with 409 "this repository has several eval sets; name one: …", and a path that is no set with "no eval set at …"; the pages always name the set, so only an API caller meets these. A removed App, lost access or an invalid manifest refuses the import with 409 too. With a manifest, `[generate] output` names the folder of tasks (`.` is the repository root, and `./` segments are dropped, since git paths never carry them); without one, the folder is `evals`. One recursive tree listing of the commit (`GET /repos/{full_name}/git/trees/{sha}?recursive=1`) finds every folder under it holding a `task.toml` (`task_folders`); a `task.toml` inside another task's folder belongs to that task. A listing GitHub truncates is refused rather than read in part. No folder found is a 409, which adds why no manifest was read when there is a reason (no `se.toml` in the repository, say). The import records its set in `repo_imports.manifest_path`.

The commit tarball was probed and not used: it was 151 MB for `code_review_private`, most of it outside the task folders.

## Reading the folders

When indexing a new version, `parse_bundle` adds the semantic tag
`team-harness` for a nonempty `metadata.team.members` in task.toml. Runtime index revision 3 records this fact.
Reimporting an existing digest or running `ge-ingest task-runtime-backfill`
on older revisions also adds this tag while retaining
existing labels. To repair an existing version, take the batch member locks
and reread its labels before adding the marker. The tag opens the planner, which verifies the workflow
from storage. The tag alone gives no access to a task or its runtime.

A schema 1 `[tasks]` table with `kind = "team"` and a repository-relative
`root` selects committed tasks in place of `[generate]` and `[pipeline]`.
Both readers normalize backslashes in the collection root to forward
slashes before checking the relative path. A drive prefix is outside the
repository. Both the CLI and GitHub use the stored bundle preparation path. Harbor's file
list omits `team/`. CLI discovery applies the same no-link rule to the manifest and the declared root.
A linked `se.toml` or `ge.toml` cannot trigger a repository-wide fallback. Plugin
sources name directories under `team/` with POSIX separators and no parent
or drive components. For those declared in `metadata.team.plugins`, the API
hashes their sorted paths and content digests with a common 0644 mode.
Executable bits alone do not change the task version. It writes the fingerprint as a trailing
`# se-team-plugins-sha256=` comment in the stored task.toml, replacing its prior
stamp even when the author appended settings below it. If no file matches a declared directory, direct import, stored
import and curation remove any old stamp. Harbor hashes this file normally. The checkout stays unchanged.

With `kind = "team-package"`, each direct child of the root with both
`start.sh` and `task/task.toml` supplies one version. The CLI reads committed
Git blobs at HEAD. Both readers map `task/` to the Harbor root, keep wrapper
files under `team/launcher/` and put exact `launcher_files` paths from the
task under `team/launcher/task/`. Pull restores these paths. Both readers
exclude top-level jobs, .env and .eval-venv from the task version, and separate the package gate file
before remapping. A file of the same name under `task/` stays in the task.
An untrusted CLI push accepts a missing solution folder. Hosted image validation
still applies to the Harbor view. The version stamp includes all package files
except task.toml itself, which Harbor already hashes. CLI push and the API
derive the same `se-team-package-sha256` comment from sorted paths and their
content digests. Pull removes that stamp and any following plugin stamp.
An imported run of the folder without the stamp still finds its version
([ADR-0076](../adrs/adr-0076-private-job-history.md)).
The CLI reads the manifest and the blobs from one revision. The importer keeps
only the manifest and an empty tree in `repo_import_trees`. Reuse also requires the
same manifest digest so changing the mapping takes effect.

The shared CLI and GitHub indexer can register a team package's optional launcher input
mapping on a new version. It uses the row's UUID and final archive address. An invalid
mapping leaves the version unbound. A reused version keeps its existing registration.
[ADR-0105](../adrs/adr-0105-register-authored-launcher-inputs.md) describes registration.

For an existing version, [ADR-0106](../adrs/adr-0106-register-existing-launcher-inputs.md)
defines the optional `PUT /tasks/{task_id}/launcher-inputs`. As on `start-env`,
a missing or invisible version, another contributor's version (even for an admin),
a missing archive address, a legacy tarball or an absent launcher gives 404.
A malformed request gives 422. A version, archive or mapping conflict, an
unreadable bundle or a failed location check gives 409. A transient storage
failure gives 503. Success returns 204 without disclosing the mapping.

The task page offers to run a stored package's own `start.sh` (STA-1585). It asks
`GET /tasks/{task_id}/start-env`, only when the viewer added the version, and shows the
option when that answers. `read_start_env` answers 404 for a version the viewer cannot
see, for anyone but the person who added it (`start_sh_refusal`, admins included), and for
a version with no stored `team/launcher/start.sh`. A bundle stored as one tarball also gets
the 404, although its tree route answers 409: it is not read file by file, and a 409 would
show an error on its task page. The answer is 409 for a stored object that is gone, damaged
or does not decode, as the tree and file routes give, and for one of these files over its
read cap. Otherwise it returns the names declared in the stored
`.env.example`, `team/launcher/task/.env.example` and `team/launcher/.env.example`
(`declared_names`: a commented line is optional) and what each of the viewer's own live
logins can fill, by id and label, never a secret. For the team panel it also returns the CLIs
whose agents can take each login (`agent_clis`), and the names that give the package's judge
each login (`judge_login_env`) whose address the verifier may call: `verifier_reaches` reads
the network from the stored `task.toml` as Harbor does. The benchmark pages and the Tasks
selection do not offer it.

An import reads jobs under the selected task root separately. The CLI reads
local jobs even when it stages committed task files. GitHub reads committed
jobs from the chosen revision. Both keep regular files in recognized trials,
shared job files and audit artifacts. Inside jobs, both skip links, submodules
and unrelated sibling directories. A link or submodule in a selected GitHub
task bundle still disqualifies the folder. History archives stay opaque.
The CLI puts jobs with regrade locks after execution jobs. It splits large
inventories between whole jobs, counting folders as entries. If one job exceeds a session’s file list, entry or byte budget,
the CLI names it and stops that history upload. A superseded folder
rolls back its history if it cannot record the summary. The importer rereads a
folder with trial markers if the previous history summary is missing or
reports incomplete or conflicting attempts. The folder reports imported,
reused, conflicting and incomplete counts. A job never enters the task archive.

Each folder becomes one `repo_import_tasks` row with its git tree sha. A folder whose path and tree sha match a finished row of an earlier import of the same source, read with the same gate file and `[scan] allow` list, reuses that version when the history check above permits it, and GitHub is not read for it; its trust is reread from the version as it stands, so an acceptance or a trust granted since shows; a manifest that names another gate file reads every folder again. The route commits the rows, then starts `RepoImportWorkflow` on the deployment's import queue. If Temporal cannot start it, the route marks the import failed and answers 503, which frees the set's one running slot (a partial unique index on source and set, so each set of a repository imports beside the others); an import the workflow already closed (only Temporal's answer was lost) is left as it is and the route answers 202. An import still running an hour after it began (the API died between the commit and the start, or its workflow did) is failed as superseded by the next import of the repository, every such import of every set at once. A failed or superseded import's unread folders are failed with the reason that says to import again. A folder step of an import that is no longer running writes nothing, so neither a superseded import nor one the API failed after Temporal's acknowledgement was lost leaves versions behind, and its late finish changes nothing.

A task folder may name large files in the content store instead of committing them: a `<name>.cas.toml` pointer holds `manifest` (a layer manifest's `sha256:` digest) and an optional `prefix` inside it (`StorePointer`, `ge_core/repo_tasks.py`). The import reads the manifest and lists each file under the prefix in the bundle at `<name>/` by its digest, beside the files the repository commits, and keeps the pointer too. Those files are not read, packed or written again, and the runner pulls them like any bundle's. Their credential check reads each digest once: `upload_secrets.flagged_stored` looks up the `content_scans` verdict recorded under the scanner's rules digest (`secret_scan.scan_rules`: the scanner's code and every compiled shape, the key prefix's included) and at the size the bytes were read at, reads only digests without one (an entry declaring another size is read, and the store's reader refuses it), and records theirs in digest order, so folders sharing digests lock them in one order. The lookup's transaction ends before any file is read, and the verdicts are recorded in a transaction of their own, so no connection waits on the store. A verdict describes bytes, so a refused folder keeps the verdicts it reached. A `.npmrc`, `.pypirc` or dotenv template is judged by its name as well, so it is read every time and never recorded. The content-store sweep drops a reclaimed digest's verdict, so a file the store lost is read again and refused. On 2026-10-29, scanning `ra-2f4c470b`'s 4,629 pointed files (607 MB, in memory on a laptop) took 4.1 s against 18.6 s before, and a re-import of the changed folder reads none of them. A pointer resolves before the folder's blobs are copied (`repo_import_pointers` before `_copy_blobs`, reading unkept pointers from GitHub up to `MAX_MANIFEST_BYTES` without storing them). For non-admin repository owners, it accepts only a manifest on a task version readable by the source owner (`visible_to` in their real role: own, public, or shared), on one of their own drafts, or on the parent task version of one of their forks (`Task.forked_from_digest` or `TaskDraft.forked_from_digest`); admin-owned sources may also name raw-staged manifests in the content store (since admins already write the store directly), which keeps operator eval snapshots working. `prefetch_blobs`'s `_scan_pointed` enforces the same check once per page before reading manifests or scanning pointed files. An unowned, self-staged, or missing digest fails with the same refusal ("`<pointer>`: `<digest>` is not in the content store") without reading the content store, and so does a file the manifest lists that the store no longer holds (named by its path) or a pointed-to path the repository also commits. An import never reads an archive for credentials, so it checks that each pointed archive exists (`_archives_exist`). The bundle limits count pointed-to files: the entry cap (`MAX_BUNDLE_ENTRIES`) is met while pointers expand, so no further manifest is read once a folder passes it, and the expanded folder meets the entry and unpacked limits by declared sizes before any file is read. The run-analysis and benchmark-builder evals keep each case's staged files this way under admin-owned sources (`evals/generator/snapshot.py` writes the pointer).

The workflow runs `repo_import_pending`, then `repo_import_blobs` for that page, then `repo_import_task` once per pending folder, up to `FOLDERS_IN_FLIGHT` (8) folders at a time, then `repo_import_finish`. `repo_import_blobs` (`prefetch_blobs`) reads the commit's tree once, lists each pending folder of the page the way its read does (`folder_files`), skips every folder its tree alone refuses (a link or submodule, a pointer over `MAX_MANIFEST_BYTES`, or past the bundle limits by declared sizes: `_tree_refusal`, which the folder read applies too), drops every blob sha the repository already keeps (`repo_blob_objects`, by source and sha, the rows Prompts writes too), and copies each other blob once, however many folders hold it (`copy_blob`). A copy streams the blob from GitHub (`GET /repos/{full_name}/git/blobs/{sha}`, raw) into the content store: up to 2 MiB is held whole and put, larger goes to `put_stream` through `stream_into`, so no larger file is held. As the bytes pass it checks their length against the tree and hashes them as git does, and checks them for credentials by bytes alone unless every path naming the blob is an archive. Each blob's row and its `content_scans` verdict are committed as it lands, so the folder's read finds the verdict and does not read the blob again. Bytes that do not hash to the sha are imported as GitHub served them, as before, logged, and never kept, so no later import reuses them. The step also expands each remaining folder's pointers, skips a folder whose files and pointed-to files together exceed the bundle limits, and checks the pointed-to files no verdict covers, one folder at a time (`flagged_stored`). Its failure fails nothing: the workflow reads the folders anyway and each copies what it lacks the same way. A run started before this skips the step on replay (`workflow.patched`), and one started before folders were read side by side reads them one at a time. Each folder is its own activity of three short transactions, none held across GitHub reads, blob copies or the credential check (TM-29). The read step mints an installation token, checks the owner's access with `can_read`, lists the folder's tree, resolves each file to the repository's kept copy, expands pointers (reading unkept pointers in memory before copying), copies any missing blobs the page step missed, runs the credential scan, writes the bundle's layer manifest (`store_listed_bundle`) and reads the gate file. The index step locks the folder's row, rechecks that the folder is pending and the import running, indexes and commits, so score projection runs at that commit. The trust step locks the row again, records trust and marks the folder done; recording trust reads the version's stored manifest and image-policy files under that lock (`trust_task`, as the trust route reads them). Indexing takes the task-identity lock (`lock_task_identity`, per `org/name`, held to commit), so a folder that reaches an identity second finds the first one's row, and folders that declare the same `org/name` get versions in the order they reach that lock, not in path order. Only a new version goes on to the org guard and its lock (`orgs._lock_org`), so new versions in one org index one after another, each holding the lock through its commit's score projection; a folder whose content digest already exists returns before the org guard and does not wait on it. A run reads at most `FOLDERS_PER_RUN` (1,000) folders, by path, and continues as new from the last path it read, so a large repository stays under Temporal's history limit; a folder whose activity failed stays pending behind the cursor for the finish to mark. The API starts the workflow on `import_task_queue` (`ge-repo-imports.<deployment>`), which only the worker's `imports` scope polls, with its own `GE_WORKER_MAX_CONCURRENT_IMPORTS` slots, so a burst of imports never delays job dispatch or cancellation on the control queue (TM-29). Blob copies of every import a worker runs share its `GITHUB_READS_IN_FLIGHT` (64) reads, and one copy step keeps at most that many copies in flight however many blobs wait. Re-importing the code-review eval set (20 folders, 2,400 files, 400 MB) from cf16d78f0 to 724e04c2b, 34 blobs changed, read 34 blobs from GitHub instead of 2,400 and took 8.5 s for one set and 16.5 s for four at once, against 36.5 s and 125 s before (2026-10-29: the worker's activities on a local database and store, GitHub answering at the latency measured live, each family seeded with production's runs and trials); the versions were byte-identical. Most of what remains is that serial indexing, about 0.3 s of score projection per version. Taking the org lock only to claim or read membership removed the 22 s of summed waiting but not the time, as the projections then contend (one set 8.0 s, four 19.3 s), so the lock stays. `store_listed_bundle` meets the limits a streamed upload meets (`store_streamed_bundle`: entry cap, path checks, unpacked bytes, the root `task.toml`) and writes the same manifest for the same files, keeping each file's git mode (`100755` executable). A file whose length differs from its tree entry is refused, and so is a folder holding a symlink or submodule, named in the reason, since the version would lack what the gate ran against. Before indexing, the stored files go through the credential check `POST /bundles` runs (`check_upload_secrets`, with this deployment's key prefix), each judged by its `content_scans` verdict as pointed files are, so bytes an earlier import, folder or pointer already checked under the same rules are not read again. An import does not read an archive's bytes for credentials, since it reports no archive finding. The import takes the `[scan] allow` globs of the `se.toml` it read (`repo_imports.allow_globs`), the same globs and limits as `se push --allow`, so an owner can name a file they checked. Any other finding (a credential file name or text) fails the folder with it as the reason. This affects every lane, since a folder that fails is never indexed. A nested archive is not a finding here (`archives=False`), nor are the credential-shaped bytes an uncompressed `.tar` or stored `.zip` exposes to the byte scan, since an import reads the owner's own repository into private versions; `POST /bundles` still reports one. `index_prepared_bundle` indexes the bundle as the owner, the same path `POST /bundles` takes. A version the import created is set private, since a dev-header deployment defaults new versions to public and an import belongs in My tasks. Versions are identified by content digest, so a folder identical to another user's version would find that user's row; it is refused ("another user already owns this exact task version") instead. A folder with new content under another author's `org/name`, or a new name in an org the owner is not a member of, fails with the org guard's reason (`task-orgs.md`).

A refusal (GitHub 4xx, a missing blob, a bundle the server refuses, lost access) is recorded on the folder's row and not retried. A GitHub 5xx or rate limit (429, or 403 with `x-ratelimit-remaining: 0` or a `retry-after` header, GitHub's secondary limit) raises instead, and like anything else retries the activity up to three times, a `retry-after`, or a spent primary limit's `x-ratelimit-reset`, setting the next attempt's delay; the read is idempotent because the store is content-addressed and versions are identified by digest. A folder still pending when the workflow ends is marked failed with a reason saying to import again; the workflow runs `repo_import_finish` even when listing the pending folders fails, so an import never keeps its repository's running slot. An import with any failed folder ends failed.

A folder read as a new version of a task the owner already has is followed as a push of it is (`follow_pushed_version`, 2026-11-10). The version copies the old one's taxonomy labels. The owner's other live benchmarks that still hold the old version move to it, unless they are published, since the import acts as the owner in the contributor role. Campaigns run only on published benchmarks, so an import never moves a campaign's tiles; an admin's push or save of the version does. The repository's own benchmark is kept out of that follow (`keep`), so an import that fails part way leaves it where it was; it takes the whole import's versions when the import finishes.

## Trust

Each folder's gate result file (`[gate] evidence` in `se.toml`, `gate.json` by default, and never a file every task needs, `task.toml` or `instruction.md` (`REQUIRED_TASK_FILES`), which the manifest refuses) stays out of the version, so re-running the gate makes no new version. When present it is read (64 KiB at most; a GitHub 4xx or a missing blob leaves the version untrusted with that reason) and passed to `trust_task`, the same check `se push --trust` meets: nop scoring 0.0, oracle 1.0, the server's schema check and approved source images. The file is optional: the owner's private version runs without it, since admission takes any author-scoped version that passed the schema check (`run-submission.md`). The folder's row records whether a receipt was recorded, and the reason when a present file was refused; without the file the row is untrusted with no reason, unless the version failed the server's schema check ("the version failed the server's schema check, so it does not run") or an earlier gate result's receipt still holds ("trusted by an earlier gate result"), and a reused row that carried the old "no gate.json in the folder" reason drops it. The pages list only failed folders and refused gate files, and the import summary counts folders read, not trusted. A folder whose bytes are an accepted version is reported trusted ("accepted after review, so it runs without a gate result"), since admission runs accepted versions on review alone. A receipt is never revoked: when an earlier gate result trusted the same version and this commit's is refused, the version still runs, and the row says "trusted by an earlier gate result; this commit's was refused: …". `se task validate <folder> --json` prints the document the file holds.

## The repository benchmark

`PUT /repo-sources/{id}/benchmark` makes one of the owner's live custom benchmarks one eval set's own (`repo_benchmarks`: one benchmark per set, by source and `manifest_path`, and one set per benchmark). The body's `manifest_path` names the set, as an import's does, with the same 409s. It takes the set's newest finished import's versions at once. A link and an import's finish both lock the source row first, so a link committed while an import finishes still ends holding that import. Each import that finishes with no failed folder moves its set's benchmark to its versions, by folder path, through `replace_owned_tasks`; a failed import leaves the benchmark where it was. An import that cannot move it (the benchmark was archived) still ends done, with "the benchmark was not moved: …" as its reason, which the pages show beside its counts. A published benchmark is not moved either (`require_unpublished`, `custom-benchmarks.md` Publishing): the import ends done with "the benchmark was not moved: this benchmark is published; only an admin changes it now", and Make current or linking it answers 409 with that message, until an admin unpublishes it. Its members stay editable by hand; the next import, or Make current, replaces them again. `POST /repo-sources/{id}/imports/{import_id}/current` moves it to an earlier finished import to back out, and the next import returns it to the newest commit. An archived benchmark keeps what it held and frees its repository: source reads stop naming it, the benchmark page rereads the repositories as it archives, and linking a new benchmark replaces the link. A link checks the set's and the benchmark's existing links both, so a benchmark another set holds is refused with 409 even past an archived link. Every source read, the add route's included, carries `benchmarks`, each live benchmark with its set and current import.

Imports and links made before eval sets (2026-10-14) carry no set, those of a source with its own manifest path too, since the owner may have moved that path after importing. They stay null until the next sets read (including the webhook snapshot refresh), import or link names them (`resolve_legacy`): an import by the set whose `[generate] output` folder holds every folder it read, even in a repository with one set. An import whose folders lie under no set's folder, or under two, stays unnamed rather than guessed. A link takes its import's set, and a link with no import the repository's only set. A read whose tree GitHub truncated, or could not list, names nothing, since it sees only the root manifest. Until then a null import and a null link still pair with each other, so a finish or Make current moves the same benchmark as before, and the Prompts tab names the import it opens, and only that one, by the sets at that import's commit (`name_import`), since an older commit's sets may sit elsewhere. Starting an import rereads the sources, so a page whose link the start named follows the import it began.

## Where it shows

Create benchmark on My tasks has a Repository choice listing every eval set no benchmark keeps yet, from each connected repository's sets ("repository · path" when the set is not the source's own path; a list it cannot read says so, with a Retry, and so does a repository whose sets could not be read, by name); creating with one links that set and starts its first import. If the link or the start is refused, the form says the benchmark was created and which of the two failed, gives the reason and a link to it, and stays disabled so the benchmark is not created twice. The benchmark page shows the repository and its set's path (or, when the repositories cannot be read, "Could not check whether a repository keeps this benchmark" with Retry rather than nothing; a failed refresh keeps the cached panel beside the alert), an Import newest commit button for that set, and every import of the set, newest first in a table that fits four rows and scrolls for the rest, with its commit, how many folders were read, the folders to look at (failed, or a refused gate file) with their reasons, and Make current; a history it cannot read says so with a Retry, keeping any cached history on screen beside the alert. Settings › Repositories shows each eval set's newest import, with its folders to look at, and Import evals (contributors only, as the route requires), for using the versions as one-off tasks without a benchmark. Both pages read import history over Zero (`repoSources.imports`, `okf/architectures/zero-display-sync.md`), where a running import's folder updates stream live with no REST read and a newly started import stays overlaid until its row replicates or the 10-second pending-write hold expires; REST and the `repo_imports:` live event (`okf/architectures/live-events.md`) take over whenever Zero cannot answer (unavailable, disconnected via `fallbackOnDisconnect`, or revoked) or when a started import's pending-write hold expires even while Zero still holds older rows until the replica catches up, never on a timer. When an import a page started or saw running finishes, even one done before any read saw it running, My tasks and the repositories reread, and the benchmark page rereads its members. The list shows each eval set's newest 20 imports (50 through the API, whose `manifest_path` query names the set; without it the window spans every set), ordered by `created_at` descending then `import_id` descending, and has no cursor; an older commit comes back by reverting it and importing again.

Not yet: a webhook or pipeline-digest trigger (stage 3b), and running a repository's generator on the platform for a repository whose CI does not commit its tasks.

## Captured human-review context

Task bundle validation uses the import's captured review settings. A task that
explicitly enables human review can inherit those defaults without copying them
into task metadata. Direct bundle uploads have no repository context and still
require a task-owned descriptor for explicit enablement.

Recognized `se.toml` review defaults and the raw manifest digest are captured when
an import starts, independently of the lazy Prompts cache. Each folder resolves its
complete task override or inherited defaults. Unchanged task bytes can be reused
while a new import holds a different review contract. Legacy unparsed folders are
reread once to validate their task metadata. Launch copies the selected context into
the immutable group member; source unlink does not erase saved review evidence.
See [repository human review](repository-human-review.md) for the group workflow.

## Lifecycle unit tests

`test_repo_import_lifecycle.py` checks start (two team packages under one root are two folders), stale-import closure, folder read/index/trust ordering, gate document decisions, finish, Make current and the ordered detail read with synthetic inputs. It exercises the selected statement filters and requested locks, recording the lock and write calls in sequence; mocked sessions cannot prove PostgreSQL lock acquisition or concurrency. GitHub blob reads use in-memory chunks and record stream closure. No test connects to GitHub, a database or a content store.

`test_repo_import_prefetch.py` checks prefetch, pointed-file scan, legacy naming, folder trust, blob copy and benchmark hold on synthetic rows: `selected_rows` (`selected_reads_support.py`) answers the pending-path statement from stored folder and import rows, judging its join, filter, order and limit, and the trust lock is the get's `with_for_update` argument, which a mock cannot prove PostgreSQL acquired.

`test_repo_import_index_decisions.py` checks folder read/index short circuits, indexing decisions and review binding, benchmark linking and history reads. Its synthetic rows include unrelated sets, repositories and import states; selection applies the actual predicates, ordering and limits to them. Recorded lock arguments and call order show intent, not PostgreSQL lock acquisition.

`test_repo_import_package_secrets.py` checks that a made-up credential in a team package's `start.sh` refuses the folder, naming `team/launcher/start.sh`.

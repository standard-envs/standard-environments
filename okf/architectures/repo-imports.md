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
  - "services/api/migrations/versions/20261010_repo_imports.py"
  - "services/api/migrations/versions/20261014_eval_sets.py"
  - "services/api/tests/test_repo_imports_api.py"
  - "services/api/tests/test_repo_benchmarks_api.py"
  - "services/worker/src/ge_worker/repo_imports.py"
  - "services/worker/src/ge_worker/workflows/repo_import.py"
  - "services/worker/tests/test_repo_import_workflow.py"
  - "web/src/components/repo-imports.tsx"
  - "web/src/components/repo-imports.test.tsx"
---

An import reads the eval tasks a connected repository already commits, at the newest commit of its default branch, into the owner's private versions. Nothing in the repository runs: its own CI regenerates and checks the tasks, and the platform only reads what is committed. There is no commit picker; backing out is done by making an earlier import current.

## Finding the tasks

`POST /repo-sources/{id}/imports` needs the contributor role, as `POST /bundles` does, since an import writes and trusts versions; making an import current and linking a benchmark need it too. It reads the source's eval sets at the default branch's newest commit (`chosen_set`; each `ge.toml` is a set, `repo-sources.md`) and imports one: the body's `manifest_path` names it, and may be left out only when the repository has one set. A repository with several refuses an import that names none with 409 "this repository has several eval sets; name one: …", and a path that is no set with "no eval set at …"; the pages always name the set, so only an API caller meets these. A removed App, lost access or an invalid manifest refuses the import with 409 too. With a manifest, `[generate] output` names the folder of tasks (`.` is the repository root, and `./` segments are dropped, since git paths never carry them); without one, the folder is `evals`. One recursive tree listing of the commit (`GET /repos/{full_name}/git/trees/{sha}?recursive=1`) finds every folder under it holding a `task.toml` (`task_folders`); a `task.toml` inside another task's folder belongs to that task. A listing GitHub truncates is refused rather than read in part. No folder found is a 409, which adds why no manifest was read when there is a reason (no `ge.toml` in the repository, say). The import records its set in `repo_imports.manifest_path`.

The commit tarball was probed and not used: it was 151 MB for `code_review_private`, most of it outside the task folders.

## Reading the folders

Each folder becomes one `repo_import_tasks` row with its git tree sha. A folder whose path and tree sha match a finished row of an earlier import of the same source, read with the same gate file, is marked done at once, on that row's version, and GitHub is not read for it; its trust is reread from the version as it stands, so an acceptance or a trust granted since shows; a manifest that names another gate file reads every folder again. The route commits the rows, then starts `RepoImportWorkflow` on the deployment's import queue. If Temporal cannot start it, the route marks the import failed and answers 503, which frees the set's one running slot (a partial unique index on source and set, so each set of a repository imports beside the others); an import the workflow already closed (only Temporal's answer was lost) is left as it is and the route answers 202. An import still running an hour after it began (the API died between the commit and the start, or its workflow did) is failed as superseded by the next import. A failed or superseded import's unread folders are failed with the reason that says to import again. A folder step of an import that is no longer running writes nothing, so neither a superseded import nor one the API failed after Temporal's acknowledgement was lost leaves versions behind, and its late finish changes nothing.

The workflow runs `repo_import_pending`, then `repo_import_task` once per pending folder, up to `FOLDERS_IN_FLIGHT` (8) folders at a time, then `repo_import_finish`. Each folder is its own activity and transaction, so its GitHub reads, packing and credential check run beside the others'. Indexing then takes the task-identity lock (`lock_task_identity`, per `org/name`, held to commit), so a folder that reaches an identity second finds the first one's row, and folders that declare the same `org/name` get versions in the order they reach that lock, not in path order. Only a new version goes on to the org guard and its lock (`orgs._lock_org`), so new versions in one org index one after another; a folder whose content digest already exists returns before the org guard and does not wait on it. A run started before this ran its folders one at a time, and replays that way (`workflow.patched`). A run reads at most `FOLDERS_PER_RUN` (1,000) folders, by path, and continues as new from the last path it read, so a large repository stays under Temporal's history limit; a folder whose activity failed stays pending behind the cursor for the finish to mark. Each folder runs in its own transaction on the worker (`RepoImportActivities`). The API starts the workflow on `import_task_queue` (`ge-repo-imports.<deployment>`), which only the worker's `imports` scope polls, with its own `GE_WORKER_MAX_CONCURRENT_IMPORTS` slots, so a burst of imports never delays job dispatch or cancellation on the control queue (TM-29). The activity mints an installation token, checks the owner's access with `can_read` and lists the folder's tree. It then streams each regular file's blob (`GET /repos/{full_name}/git/blobs/{sha}`, raw) through `packed`, which writes the `.tar.gz` that `store_streamed_bundle` reads, so no file is held whole. `packed` opens up to `FILES_IN_FLIGHT` (8) files' answers at once, holding only each one's first chunk, and writes them in tree order; a refusal, a cancel or a reader that stops early (`store_streamed_bundle` closes its body then) releases every read already opened; eight folders of eight files stay inside httpx's default pool of 100 connections. A 119-file code-review folder packed in 3.2 s this way against 21.9 s one file at a time (2026-10-12, same bytes). A file whose length differs from its tree entry is refused, and so is a folder holding a symlink or submodule, named in the reason, since the version would lack what the gate ran against. Before indexing, the stored files go through the credential check `POST /bundles` runs (`check_upload_secrets`, with this deployment's key prefix). An import carries no `allow` globs, so any finding (a credential file name or text) fails the folder with it as the reason, and the author can push that folder with `ge push --allow` instead. A nested archive is not a finding here (`archives=False`), nor are the credential-shaped bytes an uncompressed `.tar` or stored `.zip` exposes to the byte scan, since an import reads the owner's own repository into private versions and has no `--allow` to send; `POST /bundles` still reports one. `index_prepared_bundle` indexes the bundle as the owner, the same path `POST /bundles` takes. A version the import created is set private, since a dev-header deployment defaults new versions to public and an import belongs in My tasks. Versions are identified by content digest, so a folder identical to another user's version would find that user's row; it is refused ("another user already owns this exact task version") instead. A folder with new content under another author's `org/name`, or a new name in an org the owner is not a member of, fails with the org guard's reason (`task-orgs.md`).

A refusal (GitHub 4xx, a missing blob, a bundle the server refuses, lost access) is recorded on the folder's row and not retried. A GitHub 5xx or rate limit (429, or 403 with `x-ratelimit-remaining: 0` or a `retry-after` header, GitHub's secondary limit) raises instead, and like anything else retries the activity up to three times, a `retry-after`, or a spent primary limit's `x-ratelimit-reset`, setting the next attempt's delay; the read is idempotent because the store is content-addressed and versions are identified by digest. A folder still pending when the workflow ends is marked failed with a reason saying to import again; the workflow runs `repo_import_finish` even when listing the pending folders fails, so an import never keeps its repository's running slot. An import with any failed folder ends failed.

## Trust

Each folder's gate result file (`[gate] evidence` in `ge.toml`, `gate.json` by default, and never a file every task needs, `task.toml` or `instruction.md` (`REQUIRED_TASK_FILES`), which the manifest refuses) stays out of the version, so re-running the gate makes no new version. When present it is read (64 KiB at most; a GitHub 4xx or a missing blob leaves the version untrusted with that reason) and passed to `trust_task`, the same check `ge push --trust` meets: nop scoring 0.0, oracle 1.0, the server's schema check and approved source images. The file is optional: the owner's private version runs without it, since admission takes any author-scoped version that passed the schema check (`run-submission.md`). The folder's row records whether a receipt was recorded, and the reason when a present file was refused; without the file the row is untrusted with no reason, unless the version failed the server's schema check ("the version failed the server's schema check, so it does not run") or an earlier gate result's receipt still holds ("trusted by an earlier gate result"), and a reused row that carried the old "no gate.json in the folder" reason drops it. The pages list only failed folders and refused gate files, and the import summary counts folders read, not trusted. A folder whose bytes are an accepted version is reported trusted ("accepted after review, so it runs without a gate result"), since admission runs accepted versions on review alone. A receipt is never revoked: when an earlier gate result trusted the same version and this commit's is refused, the version still runs, and the row says "trusted by an earlier gate result; this commit's was refused: …". `ge task validate <folder> --json` prints the document the file holds.

## The repository benchmark

`PUT /repo-sources/{id}/benchmark` makes one of the owner's live custom benchmarks one eval set's own (`repo_benchmarks`: one benchmark per set, by source and `manifest_path`, and one set per benchmark). The body's `manifest_path` names the set, as an import's does, with the same 409s. It takes the set's newest finished import's versions at once. A link and an import's finish both lock the source row first, so a link committed while an import finishes still ends holding that import. Each import that finishes with no failed folder moves its set's benchmark to its versions, by folder path, through `replace_owned_tasks`; a failed import leaves the benchmark where it was. An import that cannot move it (the benchmark was archived, or its old and new members together would pass the 100,000 cap, since the new ones are appended before the old are removed) still ends done, with "the benchmark was not moved: …" as its reason, which the pages show beside its counts. Its members stay editable by hand; the next import, or Make current, replaces them again. `POST /repo-sources/{id}/imports/{import_id}/current` moves it to an earlier finished import to back out, and the next import returns it to the newest commit. An archived benchmark keeps what it held and frees its repository: source reads stop naming it, the benchmark page rereads the repositories as it archives, and linking a new benchmark replaces the link. A link checks the set's and the benchmark's existing links both, so a benchmark another set holds is refused with 409 even past an archived link. Every source read, the add route's included, carries `benchmarks`, each live benchmark with its set and current import.

Imports and links made before eval sets (2026-10-14) carry no set. The migration names those of a source whose owner set a manifest path, which only ever read that file; the rest stay null until the next sets read, import or link names them (`resolve_legacy`): a repository's only set, else the set whose `[generate] output` folder holds every folder the import read. An import whose folders lie under no set's folder, or under two, stays unnamed rather than guessed. A link takes its import's set. Until then a null import and a null link still pair with each other, so a finish or Make current moves the same benchmark as before, and the Prompts tab names the set of the import it opens the same way.

## Where it shows

Create benchmark on My tasks has a Repository choice listing every eval set no benchmark keeps yet, from each connected repository's sets ("repository · path" when the set is not the source's own path; a list it cannot read says so, with a Retry); creating with one links that set and starts its first import. If the link or the start is refused, the form says the benchmark was created and which of the two failed, gives the reason and a link to it, and stays disabled so the benchmark is not created twice. The benchmark page shows the repository and its set's path (or, when the repositories cannot be read, "Could not check whether a repository keeps this benchmark" with Retry rather than nothing), an Import newest commit button for that set, and every import of the set with its commit, how many folders were read, the folders to look at (failed, or a refused gate file) with their reasons, and Make current; a history it cannot read says so with a Retry. Settings › Repositories shows each eval set's newest import, with its folders to look at, and Import evals (contributors only, as the route requires), for using the versions as one-off tasks without a benchmark. A running import is reread every two seconds while the page is visible. When an import a page started or saw running finishes, even one done before any read saw it running, My tasks and the repositories reread, and the benchmark page rereads its members. The list shows the newest 20 imports (50 through the API) and has no cursor; an older commit comes back by reverting it and importing again.

Not yet: a webhook or pipeline-digest trigger (stage 3b), and running a repository's generator on the platform for a repository whose CI does not commit its tasks.

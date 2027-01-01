---
type: architecture
title: "Run Submission and Durable Run Groups"
description: "Ownership of evaluation submission, frozen selections, job workflows, and retry lineage."
resource: "services/api/src/ge_api/services/run_groups.py"
tags: [architecture, okf, integrity]
timestamp: "2026-12-26"
status: stable
verified:
  - by: "codex/harbor-analyze"
    at: "2026-10-12T19:25:00Z"
    details: "Harbor Analyze storage review: the storage map now states remote wrapper and snapshot staging is transient and removed on success or failure, while retries use retained CAS."
    method: "Scoped to prepare_trial_analysis and its worker caller; local/remote scrubbed-wrapper and retry tests cover publication failure cleanup and success cleanup. No hosted run or full-note verification."
    status: pass
  - by: "claude/docker-auto-publish"
    at: "2026-10-12T17:00:00Z"
    details: "Dependency-only (Docker auto-publish, 2026-10-12): sandbox.py, the jobs and run-groups routers and the worker's image-publish remap changed so the Docker lane holds a job on the dataset publish; this note's own text was not changed."
    method: "Dependency-only: searched the body for image publish, ImagePublishPending, wait_reason, dataset-images publish and the Docker lane's image freeze; no passage was read against the change. The rest of the note was not read."
    status: unknown
  - by: "claude/ge-analyze-trial"
    at: "2026-10-12T13:20:00Z"
    details: "Attestation only (GE analyze, 2026-10-12): run-groups-table.tsx renames its button; the note names no button label."
    method: "Dependency-only: Searched the body for Analyze and GE analyze: no passage names the run group's button. Not re-read otherwise."
    status: unknown
  - by: "claude/import-archives"
    at: "2026-10-12T13:37:16Z"
    details: "Import archives (2026-10-12): the credential-check paragraph says a repository import does not count a nested archive as a finding."
    method: "Read the added sentence against upload_secrets._reasons/check_upload_secrets and repo_imports.import_task; test_a_folder_holding_a_code_snapshot_imports red then green, the upload-secret suite unchanged and passing. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-create-with-tasks"
    at: "2026-10-12T00:14:40Z"
    details: "Attestation only (create with tasks, 2026-10-12): services/api/openapi.json gives POST /custom-benchmarks an optional tasks list; nothing this note describes changed."
    method: "Searched the body for custom-benchmarks, custom benchmark, tasks/append and benchmark creation, and read each hit: every one still holds, and none describes the create body. Not re-read otherwise."
    status: pass
  - by: "claude/upload-targets-lock"
    at: "2026-10-12T11:46:02Z"
    details: "Target reads (2026-10-12): the session passage says a target read locks the session row only to check it and note activity, commits before signing, and holds one of two target-read slots."
    method: "Read the added sentences against services/upload_sessions.upload_targets (the commit before asyncio.gather of upload_url), routers/uploads.list_targets (the TargetSlot dependency) and deps.target_slot and _hold_slot; two tests fail when the commit or the slot is removed. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-12T00:29:36Z"
    details: "Upload sessions PR round 3 (2026-10-12): the session passage says the pack writes a second hard link as a regular file, the list refuses a member that is not a regular file, and a repeated finalize answers with the archive digest of the session's own file list."
    method: "Read against cli _push (_member, pack, pack_skills, bundle_files) and services/upload_sessions._indexed; test_a_file_hard_linked_twice_is_packed_and_listed_as_two_files, test_a_bundle_member_that_is_no_regular_file_is_refused_not_left_out and test_a_repeated_finalize_answers_with_the_archive_this_session_sent cover each. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:58:03Z"
    details: "Upload sessions PR round 2 (2026-10-11): the session passage says the file list is held to 1 MiB for every caller, allow globs are bounded by the request model, an open takes an upload slot, a user opens at most 1,000 sessions with a file to send in an hour, finalized sessions older than ten minutes go on the owner's next open, a session cancelled, refused or replaced has its staged files deleted at once, and the CLI re-sends on a 408 or 429 from storage."
    method: "Read against services/upload_sessions (open_session, _count_open, _clear_staged, finalize, close_session), routers/uploads.create_upload and cancel_upload, schemas.UploadSessionCreate, web api-transport uploadBodyLimit and cli _push._send; test_upload_session_limits, api-transport.test and cli test_push cover each. The staged-file delete has run against the fake bucket and a local store only. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:23:13Z"
    details: "Upload sessions PR round 1 (2026-10-11): the session passage says a target is a signed storage PUT of the exact size, why no resumable session is signed, and that the CLI re-sends a dropped file whole."
    method: "Read against gcs_storage.upload_url, services/upload_sessions.upload_targets and cli _push (_send_file, _send); test_gcs_storage and cli test_push cover each. That storage honours the size header on a PUT only is Google's XML API header reference, not something run here. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:19:05Z"
    details: "Upload sessions PR round 1 (2026-10-11): the session passage says a file arriving through the API refreshes its session's activity, the bridge allows it 2 GiB, and a finalized session signs no targets."
    method: "Read against services/upload_sessions.keeping_active and upload_targets, routers/uploads.put_upload_file and web api-transport uploadBodyLimit; test_upload_sessions and api-transport.test cover each. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T23:11:35Z"
    details: "Upload sessions PR round 1 (2026-10-11): the session passage says the CLI's file list is read from the bundle it scanned and gated, and the packed route sends that bundle."
    method: "Read against cli _push.bundle_files, upload and _upload_packed and main._push_one; test_the_upload_is_bound_to_the_bundle_that_was_checked covers both routes. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T22:43:00Z"
    details: "Upload sessions third review (2026-10-11): the session passage says how finalize groups its read-back, that every refusal ends the session, that a NUL in a path is refused, and that the CLI asks the session again after a dropped request."
    method: "Read each sentence against services/upload_sessions (_finalize, _batches, _fetch, _check, _publish, finalize), bundle_stream.unsafe_path and cli _push._resumable; test_upload_sessions and cli test_push cover each. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T21:45:14Z"
    details: "Upload sessions review (2026-10-11): the session passage says finalize publishes only the staged version it read back, staged copies stay until the task is indexed, a missing skipped file is refused by name, the CLI keeps a session active and re-reads an old target, sends only files from its own list, and packs a task whose list is over the bridge cap."
    method: "Read each sentence against services/upload_sessions (_finalize, _read_back, _drop_staged, upload_targets limit), routers/uploads, cli _push (upload, _Session, _own_file, _upload_packed, _resumable) and web api-transport; test_upload_sessions, cli test_push and api-transport.test cover each. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T20:14:31Z"
    details: "Upload sessions cap (2026-10-11): the session paragraph says an open at the cap replaces only a session idle for ten minutes and is otherwise refused (429), what counts as activity, that DELETE /uploads/{id} and a refused finalize end a session, and that ge push cancels on failure."
    method: "Read the sentences against services/upload_sessions.open_session (IDLE_AFTER, UploadSessionLimit), upload_targets, needed_file, finalize and close_session, routers/uploads.cancel_upload and cli _push.upload; test_upload_sessions and cli test_push cover each. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T18:07:50Z"
    details: "Upload sessions review (2026-10-11): the open-session cap sentence now says a further open replaces the oldest and that one caller's opens are serialized on the user row; the finalize sentence says a repeat answers with the same task and size."
    method: "Read both sentences against services/upload_sessions.open_session and _indexed; test_upload_sessions covers the replaced session (404), the concurrent open staying at the cap, the out-of-range ordinal and start (422) and the repeat's size_bytes. The rest of the note was not re-read."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T17:58:09Z"
    details: "Upload sessions rebuilt on main (2026-10-11): the upload-session passage read again after #810 merged; finalize runs the same credential check, with each file's size and the allow limits, and a session re-push repoints the pusher's benchmarks."
    method: "Read the passage against services/upload_sessions.finalize (member_scan, check_upload_secrets, follow_pushed_version) and routers/uploads.py; test_upload_sessions passes, with the re-push test failing without the follow."
    status: pass
  - by: "claude/upload-sessions"
    at: "2026-10-11T12:25:09Z"
    details: "Upload sessions (2026-10-11): a section says how ge push uploads through POST /uploads, signed staging targets and finalize; schema head 9b4d2f6a8c15."
    method: "Read the new section against routers/uploads.py, services/upload_sessions.py, bundle_stream.staged_upload, the migration and cli/_push.upload/_send/_resumable; test_upload_sessions.py and the new cli push tests pass. The rest of the note was not re-read."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T23:14:12Z"
    details: "Run again review (2026-10-11): the rerun paragraph says a landing clears only the key it was sent under."
    method: "Read against web runs/use-run-again.ts; its test covers a late landing. The rest of the note was not re-read."
    status: pass
  - by: "claude/alembic-head"
    at: "2026-10-12T10:20:00Z"
    details: "Attestation only (ALEMBIC_HEAD, 2026-10-12): schema_revision.py now names b7d2e9f4c1a6, the public_inputs migration PR 827 added last; no text here changes."
    method: "Searched the body for ALEMBIC_HEAD, schema_revision, schema revision and Alembic head: no passage names the runtime revision. Not re-read otherwise."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T10:40:00Z"
    details: "Check skill layout (2026-10-12): the final check's skill copy now holds SKILL.md and VERSION beside the folders, laid out by run_plugins.copy_skill as publish_skill stores it."
    method: "Read the changed sentence against run_plugins.copy_skill, publish_skill and plugin_exec.final_check; test_the_check_sees_the_skills_entry_and_version_as_the_agent_did fails before the change and passes after."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T10:20:00Z"
    details: "Final check review fixes (2026-10-12): the check copies only the skill's folders from the image, the agent stops at its own timeout, and the execution's timeout adds a reserve for the check and upload."
    method: "Read the changed sentences against plugin_exec.final_check, execution_timeout and run_plugin and ge_worker.plugin_runs.launch; test_the_check_runs_the_skill_folders_without_the_staged_inputs, test_an_agent_past_its_timeout_is_stopped_and_files_no_report and the worker timeout assertion fail on the prior source. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T09:50:00Z"
    details: "Final check (2026-10-12): the plugin section adds that the entrypoint reruns the plugin's declared check, offline in the sandbox from a fresh skill copy, and fails the run when it refuses."
    method: "Read the added sentences against plugin_exec.final_check, sandboxed(egress=False), run_plugin and run-analysis plugin.toml; test_the_plugins_own_check_refuses_an_incomplete_report fails with the gate removed. The rest of the note was not re-read."
    status: pass
  - by: "claude/storage-unreachable-503"
    at: "2026-10-12T09:31:30Z"
    details: "Task storage unreachable (2026-10-12): the admission section says an outage reaching the store as a view opens, a token refresh that loses the network included whether as TransportError or a VM's wrapped RefreshError, raises TaskStorageUnreachable and both submit routes answer 503 with a retry message."
    method: "Read that sentence against sandbox._enter_view and _admission, main._task_storage_unreachable and gcs_storage._transient; test_a_launch_that_cannot_reach_task_storage_answers_503 and test_a_metadata_refresh_failure_on_gce_is_retried_and_transient pass. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T07:05:00Z"
    details: "Report names (2026-10-12): the credential-values sentence now says a report file's name, not only its bytes, is matched."
    method: "Read the changed clause against plugin_exec._report_files; the file-name case of test_a_report_holding_the_runs_credential_is_not_filed fails on the prior source. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T05:58:00Z"
    details: "Credential values in plugin output (2026-10-12): the plugin section adds that the entrypoint matches the run's own credential values literally, withholding an error tail and refusing a report that holds one."
    method: "Read the added sentences against plugin_exec.credential_material, _holds_credential, _holds_material, _report_files and run_plugin; test_a_failure_naming_the_runs_own_token_is_withheld and test_a_report_holding_the_runs_credential_is_not_filed fail on the prior source. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T06:11:22Z"
    details: "Task delete review (PR 844, 2026-10-12): the delete section's lock sentence now says identity, then benchmarks by id, then the task row and groups, and why that meets both a version save and a launch."
    method: "Read the sentence against task_deletion.delete_task, private_versions.save_private_version (identity, task NO KEY UPDATE, benchmarks by id) and run_groups._select_custom_tasks (benchmark FOR SHARE); test_a_delete_locks_identity_then_benchmarks_then_the_task fails on the previous order and passes after. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T05:47:05Z"
    details: "Task delete review (PR 844, 2026-10-12): the delete section says the confirm locks the version's custom benchmarks before the identity lock and the task row, the order launches, forks and imports use."
    method: "Read the sentence against task_deletion.delete_task, run_groups._select_custom_tasks (benchmark FOR SHARE) and forks.fork_for_user (benchmark FOR UPDATE, then identity locks); test_a_delete_locks_its_benchmarks_before_the_task_like_a_launch fails before the change and passes after. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-delete"
    at: "2026-10-12T04:55:51Z"
    details: "Task delete review (PR 844, 2026-10-12): the delete section now says an archived benchmark loses the member too, a predecessor is pointed at the deleted version's successor, and a version deleted mid-admission answers 404."
    method: "Read those sentences against task_deletion.delete_task (the superseded_by_task_id update and the archived-membership note) and _blockers (one_or_none to TaskDeletionNotFound); test_deleting_a_middle_version_keeps_one_current_version and test_a_version_deleted_during_admission_is_not_found fail before the change and pass after. The rest of the note was not re-read."
  - by: "claude/batch-gpus-per-task"
    at: "2026-10-12T03:53:57Z"
    details: "Attestation only (gpus per task, 2026-10-12): run_group_lanes.py adds gpus to the gcpbatch lane row's per_task_kwargs; this note does not list which sandbox kwargs a group's children may differ on."
    method: "Searched the body for per_task, per-task, execution plan and gpus; the hits are per-task source builds and the route snapshot's one plan, neither of which names the gcpbatch kwargs."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-12T02:10:00Z"
    details: "Plugin-run infrastructure (2026-10-11): the plugin section adds a paragraph on the job's image, account and release step. Earlier: Plugin execution redesign (2026-10-11): the 'In-app plugin runs' section is rewritten: a plugin run is no job; settings take a run-capable CLI on the admin's own credential; the launch queues an analysis; PluginRunWorkflow stages, writes a per-run secret, runs the Cloud Run job with the CLI inside a sandbox, follows and files it. 'Where run files live' names the report layer and plugin-runs/<id>/result.json."
    method: "Read the new paragraph against images/plugin-run/Dockerfile, infra/control-plane/dev/plugin_run.tf, infra/gcpbatch/main.tf (ge-plugin- condition) and deploy.yml. Earlier: Read the section and the CAS bullet against plugin_runs.launch_plugin_run/_check_route/cancel_plugin_run, plugin_inputs.stage_plugin_run, ge_worker.plugin_runs and workflows/plugin_run.py, plugin_exec.run_plugin/sandboxed/store_report, plugin_results.file_plugin_result, and their tests (test_plugin_runs_api, test_plugin_results, test_plugin_run_activities, test_plugin_run_workflow, test_plugin_exec); the sandbox claims against the 2026-10-11 live probe. The rest of the body was not re-read."
  - by: "claude/batch-graded-in-place"
    at: "2026-10-12T00:51:35Z"
    details: "The job sandbox paragraph adds sandbox_graded_in_place: a task Harbor cannot regrade is admitted to grade in place on gcpbatch, not refused. The rest of the note was not re-read."
    method: "Read the added sentence against sandbox_columns and JobSubmission.environment_kwargs, the agent retry in jobs.py and the frozen replacement in run_group_retries.py (both copy the column), and the grading-retry builders, which stay behind stored_task_regrade_reasons; test_the_job_row_hands_grading_in_place_back_to_the_runner fails on the prior source."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T21:23:41Z"
    details: "Run again review (2026-10-11): the rerun paragraph says a comparison sibling's button names the whole comparison and siblings share one key until the rerun lands."
    method: "Read the clause against web runs/use-run-again.ts and run-groups-table.tsx; their tests cover it. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T21:19:24Z"
    details: "Model picker (2026-10-11): the 'In-app plugin runs' section now says the admin picks with the run form's AgentSelector, the saved pick is the run form's resolved request, and the launch goes through submit_task_job with a PluginRunSubject; the launch's own credential, catalog, estimate and ceiling checks are gone in favour of the shared builder's."
    method: "Read the two rewritten paragraphs against plugin_runs.launch_plugin_run/_submit/_payer, jobs.submit_task_job's PluginRunSubject branches, settings/plugins.tsx and plugin-settings-client.pickFromRequest, with test_a_saved_pick_launches_as_the_run_form_sends_it and plugin-settings-client.test.ts. Not re-read otherwise."
    status: pass
  - by: "claude/benchmark-rounds"
    at: "2026-10-11T20:02:20Z"
    details: "Run again (2026-10-11): a paragraph says every group stores its launch and POST /run-groups/{id}/rerun submits it again, with the bound key, the submitter-only rule for credentialed runs, the unsettled refusal and the Runs list button."
    method: "Read the paragraph against routers/run_group_reruns.py, services/run_group_reruns.py (rerun_request, _rerun_key, _unsettled, _rerun_selection), routers/run_groups.submit_group and submit_comparison, and web runs/use-run-again.ts; test_run_group_reruns and test_run_groups_api_intent cover it. The rest of the note was not re-read."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T19:05:00Z"
    details: "PR 827 review (2026-10-11): the 'In-app plugin runs' section adds per-plugin de-dup skipping cancelled runs, the launch's credential-fit, catalog and ceiling checks with the stored estimate, the round revision and plugin version taken at recording, jobs_not_run, and the filed report's credential check."
    method: "Read the changed sentences against plugin_runs.launch_plugin_run/_active_launch, plugin_inputs.prepare_plugin_run/bind_recorded_round, ra_fetch.build_index and plugin_results.file_plugin_run/_copied, with each fix's test in test_plugin_runs_api, test_plugin_inputs, test_plugin_results, test_plugin_run_job and test_fetch. Not re-read otherwise."
    status: pass
  - by: "claude/in-app-plugins"
    at: "2026-10-11T17:37:40Z"
    details: "In-app plugins (2026-10-11): new 'In-app plugin runs' section, and the shared-CAS bullet of 'Where run files live' names a plugin run's skill folder with its staged inputs."
    method: "Read the new section against run_plugins.py, plugin_runs.launch_plugin_run, plugin_inputs.prepare_plugin_run/record_inputs, plugin_results.file_plugin_run/end_unfiled and their tests (test_plugin_runs_api, test_plugin_inputs, test_plugin_results, test_plugin_run_job); the rest of the body was not re-read."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T17:19:03Z"
    details: "Round 22: dotenv templates read as python-dotenv reads them, npm inline comments, a root task.toml its size refuses streams unscanned, allow limits refused before the body, the 8-header chain, and the private save scanning before its locks."
    method: "Read the sentences against secret_scan (_dotenv_bindings, _before_comment, _npmrc_value, _SECRET_NAMES), upload_secrets.member_scan (_Unscanned, allow_limits_refusal), bounded_tar._proc_member and private_versions.save_private_version; the new tests fail on ec98ed791 and pass."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T16:22:36Z"
    details: "Round 21: .pypirc continuation lines join their option; quoted dotenv keys are checked by name; the draft editor bounds task.toml before parsing it."
    method: "Read the sentences against secret_scan._pypirc_auth_values, _DOTENV_LINE, _template_secret and authoring._bounded_task_toml (write_draft_file, patch_draft_config, compile_draft); the continuation, quoted-key and deep-task.toml tests fail on 81d37b93c and pass."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T15:16:09Z"
    details: "Merge of main (#814): analyses of every target (round, run group, jobs) run the credential check."
    method: "Read the sentences against services/analyses.store_analysis (member_scan, check_upload_secrets) and routers/analyses.publish, which both the /analyses and the round routes call; test_dataset_reads_api's analysis credential tests pass through the round route."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T15:13:45Z"
    details: "Round 20: quoted npm placeholders, dotenv template values, and every tomllib error refused as unreadable TOML."
    method: "Read the sentences against secret_scan._unquoted, _config_auth, _template_secret, _DUMMY_VALUE and toml_secrets; the quoted-npm, dotenv-template and tomllib-ValueError tests fail on 67b633084 and pass."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T12:28:17Z"
    details: "Round 19: package-config auth keys match in any case; ge push refuses a task.toml it cannot parse, with the API's words."
    method: "Read the sentence against secret_scan._CONFIG_AUTH (re.IGNORECASE) and cli/_push._findings (toml_secrets' refusal raised); test_a_pypirc_password_is_found_whatever_its_case and test_an_unreadable_task_toml_is_refused_before_any_upload failed before and pass."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T11:48:42Z"
    details: "Round 18: a task.toml the credential scan cannot parse (not UTF-8 or not valid TOML) is refused."
    method: "Read the sentence against secret_scan.toml_secrets and upload_secrets._reasons; test_a_round_analysis_with_an_unparseable_task_toml_is_refused failed before and passes."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T11:14:47Z"
    details: "Round 17: a non-string value under a sensitive task.toml key is a finding; an empty package-config auth value is not."
    method: "Read the sentence against secret_scan.toml_secrets and _config_auth at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T07:11:58Z"
    details: "Round 16: compile mutations checked; inherited files' assurance qualified; scan time charged per window, excluding I/O; placeholder defaults and package-config placeholders."
    method: "Read the passage against authoring.compile_draft (check_written_files on replacements), upload_secrets (ScanTime, _UploadScan), secret_scan (_PLACEHOLDER, _config_auth, LeakScan._check) and private_versions._changed_files at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:52:31Z"
    details: "Round 15: the server's byte scan runs under one 120 s deadline per upload."
    method: "Read the sentence against upload_secrets.member_scan/_UploadScan and secret_scan.LeakScan/scan_deadline; test_an_upload_whose_scan_runs_past_its_deadline_is_refused fails on the prior source."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:22:53Z"
    details: "Round 14: the credential-check passage rewritten as the current contract, adding the draft editor's per-write check and the private save's check of changed files."
    method: "Read the passage against upload_secrets (check_upload_secrets, check_written_files, _reasons, _flagged), authoring.write_draft_file, private_versions.save_private_version/_changed_files, repo_imports.import_task, round_analyses.store_round_analysis and secret_scan at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T06:00:54Z"
    details: "Round 13: repository imports and round analyses run the credential check with no allow globs; task.toml nesting counts only keys, headers and brackets; allow-glob matching work is budgeted; extended headers stay out of the reported size."
    method: "Read the credential-check text against repo_imports.import_task, round_analyses.store_round_analysis, secret_scan (_toml_too_deep, _toml_string_end, allow_matcher, AllowWorkSpent) and bundle_stream._consume at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T05:40:13Z"
    details: "Round 12: task.toml nesting refused outright like its size (shared task_toml_refusal, server and ge push); every key normalized, with escapes decoded in one linear pass."
    method: "Read the credential-check text against secret_scan.task_toml_refusal/toml_secrets, upload_secrets._reasons, _push.unsafe_reasons, and scrubber._unescaped/is_sensitive_key at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T05:19:01Z"
    details: "Round 11: task.toml past 256 KiB refused on the server before scan and parse, and by ge push before upload (shared task_toml_refusal); extended headers charged to the upload's unpacked limit; sensitive-key names capped at 256 characters and normalized in linear time."
    method: "Read the credential-check text against upload_secrets._reasons and _push.unsafe_reasons (task_toml_refusal), bundle_stream._consume (unpack, _Charged.charge), and scrubber.is_sensitive_key/_normalized_key at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T04:58:58Z"
    details: "Round 10: every sparse form refused by the upload's tar reader; nested links checked by name in ge push; allow globs matched against the finding path."
    method: "Read the credential-check text against bounded_tar.BoundedTarInfo (_refuse_sparse, _apply_pax_info), bundle_stream's link refusal, and secret_scan (add_finding, allow_matcher, the tar branch of _scan_archive) at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T04:41:28Z"
    details: "Server scope narrowed (2026-10-11): the credential-check text says the server opens no nested archive (one finding each, allowed by X!*), bounds task.toml before parsing, refuses sparse upload members, and leaves nested scanning to ge push."
    method: "Read the new text against upload_secrets._reasons and NESTED_NOT_SCANNED, bundle_stream's flagged handling, bounded_tar.BoundedTarInfo, and secret_scan (allow_matcher, toml_secrets, _toml_too_complex, refusal_summary, _open_tar) at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T04:23:54Z"
    details: "Omitted count and CLI limits (2026-10-11): the paragraph says findings past the caps are counted in a field and the CLI checks the allow limits before packing."
    method: "Read the sentences against secret_scan.FindingList, Findings, add_finding and allow_limits_refusal, upload_secrets.check_upload_secrets, and cli _push.check_allow and refusal_text."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T04:06:39Z"
    details: "Names and TOML (2026-10-11): the parsing paragraph adds non-UTF-8 tar member names as findings and task.toml literals capped while walked."
    method: "Read the two sentences against secret_scan._scan_archive's tar loop, _undecodable and toml_secrets."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T03:51:18Z"
    details: "Allowed findings apart (2026-10-11): the parsing paragraph says zip members are read only stored or deflate, and allowed findings are listed and capped apart from refused ones."
    method: "Read the two sentences against secret_scan._ZIP_METHODS, Findings and add_finding, upload_secrets._reasons and check_upload_secrets, and cli _push.unsafe_reasons."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T03:36:13Z"
    details: "Upload check rewritten (2026-10-11): the credential-check paragraph is now a budget list and a parsing paragraph, adding the per-archive cost, the stop once spent, refused zip compressions, multi-stream xz and the findings cap, and saying plainly that nested tar headers have the upload's 1 MiB cap."
    method: "Read the new text against secret_scan (InspectionBudget, add_finding, scan_file, scan_archive_file, _scan_archive, _zip_records, _open_tar, _XzReader, _has_jwt) and upload_secrets._reasons and check_upload_secrets at this branch's head."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T03:18:45Z"
    details: "Scan bounds (2026-10-11): the upload paragraph adds the 120-second budget, tar header and zip directory bytes charged, the 64 MiB directory cap and the 80 MiB xz decoder limit."
    method: "Read the changed sentences against secret_scan.InspectionBudget.spend, _zip_records, _open_tar, _XzReader and bounded_tar.BoundedTarInfo.charge at this branch's head. Not re-read otherwise."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T02:19:08Z"
    details: "Upload check review fixes (2026-10-11): the upload paragraph adds single charging (a skipped or unsupported member charged in full), zip folders as members, the 64-glob allow cap, the counted zip records (malformed ones unreadable) and file order, dotenv templates matched without a regex, the 64 MiB nested copy, the tar header cap, and the unread oversized task.toml."
    method: "Read the changed sentences against secret_scan.scan_file, _stream_leaks, allow_matcher, scan_archive_file, _scan_archive and _zip_records, bounded_tar.BoundedTarInfo, and upload_secrets._reasons and check_upload_secrets at this branch's head. Not re-read otherwise."
    status: pass
  - by: "claude/server-secret-scan"
    at: "2026-10-11T00:10:55Z"
    details: "Linear upload shapes (2026-10-10): the upload paragraph says the byte check replaces the scrubber's PEM and JWT shapes with linear forms (the BEGIN line alone; a JWT starting a token run). Earlier: Server credential check (2026-10-10): the SN-U5 upload paragraph says POST /bundles runs ge push's credential check on what it stored, before indexing, with repeatable allow globs and a 422 listing the findings; the skill overlays paragraph says overlays pass the same check; review fixes add that an upload's archives share one inspection budget and a zip's entry count is read from its end record first. openapi.json adds the allow query parameter to both routes."
    method: "Linear upload shapes (2026-10-10): read the new sentence against secret_scan._UPLOAD_SHAPES, _QUADRATIC_SHAPES and _leaks, and the shapes in sensitive-key-policy.json. Not re-read otherwise. Earlier: Server credential check (2026-10-10): read the changed passages against upload_secrets.check_upload_secrets and _reasons (one InspectionBudget), bundle_stream._consume (LeakScan per member) and store_streamed_bundle (rooted leaks), secret_scan._scan_archive (_EndRecData before ZipFile), routers/bundles.ingest and skill_overlays.store_skill_overlay; test_upload_secrets.py and test_secret_scan.py fail on main and pass here. The rest of the note was not re-read."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T03:45:33Z"
    details: "Unindexed blocked (2026-10-11): the run_readiness paragraph says an unindexed version is not runnable, with its reason."
    method: "Read the sentence against run_admission's UNINDEXED branch and test_a_version_whose_runtime_is_not_indexed_is_not_read_as_an_image."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T03:09:17Z"
    details: "Readiness contract (2026-10-11): the paragraph says trust checks image sources in the call and the published schema requires run_readiness."
    method: "Read it against run_admission's NEEDS_TRUST branch, owner_trust.trust_task's admission_view block, schemas._readiness_required and services/api/openapi.json."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-11T02:37:05Z"
    details: "Review fixes (2026-10-11): the run_readiness paragraph adds unindexed runtimes and can_trust following the schema check."
    method: "Read the paragraph against run_admission.run_readiness and _runtime_indexed, owner_trust.trust_task's schema check, and sandbox's unindexed-runtime path. Not re-read otherwise."
    status: pass
  - by: "claude/run-readiness"
    at: "2026-10-10T22:17:22Z"
    details: "Run readiness (2026-10-10): the Immutable source dependencies section gains a paragraph on run_readiness: every task read carries it, from services/run_admission.py, with its values and what it leaves to the launch."
    method: "Read that paragraph against run_admission.run_readiness and source_build_admitted, sandbox._require_generated_validation and skill2env.runnable_generated_tasks, task_reads.attach_run_readiness and the detail route; test_run_readiness.py covers needs_trust then trusted, needs_review, image on list and detail, no_bundle and the generated receipts. The rest of the note was not re-read."
    status: pass
  - by: "claude/task-set-table"
    at: "2026-10-11T11:56:58Z"
    details: "Result key (2026-10-11): the launch-hold section says the launcher can show its result under resultKey while submitting the live selection."
    method: "Read the added sentences against benchmark-run-launcher.tsx (resultKey, controlledSelectionKey, stale), lib/held-launch.ts and both detail pages; the launcher result-key test fails on the previous code and passes. The rest of the note was not re-read."
    status: pass
  - by: "claude/ge-analyze"
    at: "2026-10-11T02:58:20Z"
    details: "ge-analyze (2026-10-10): the skill-overlay paragraph's upload-slot list now says analysis uploads of a round, run group or jobs share the slots (POST /analyses joins POST /rounds/{id}/analyses); the analyses rename and ALEMBIC_HEAD move change nothing else here."
    method: "ge-analyze (2026-10-10): read the upload-slot sentence against deps.upload_slot and publish_analysis in routers/analyses.py; searched the rest of the body for analyses, schema-head and SecretPayload claims, none moved."
    status: pass
  - by: "claude/task-orgs"
    at: "2026-10-10T23:44:58Z"
    method: "Attestation only: the schema head moved to the orgs migration and tables/__init__ registers Org and OrgMember; run submission tables, routes and file locations are unchanged."
    status: pass
  - by: "claude/regrade-route-symlink-timeout"
    at: "2026-10-11T01:30:00Z"
    details: "Regrade route, symlinks, messages (2026-10-10): an unchanged judge keeps only its own route (_regrade_source_judge_route; no route for a self-hosted agent with a non-gateway judge, a hosted route still cloned), and bounded_tree_digest admits in-tree symlinks by link text while a link leaving the trial refuses."
    method: "Regrade route, symlinks, messages (2026-10-10): read the retry-grading and evidence-digest paragraphs against _regrade_source_judge_route and bounded_tree_digest in services/api/src/ge_api/services/jobs.py and tree_entries in packages/ge-core/src/ge_core/layer_manifest.py; test_a_regrade_keeping_its_judge_carries_no_agent_model, test_a_credentialed_judge_regrades_a_self_hosted_run_without_its_model and test_a_regrade_accepts_an_agent_workspace_with_in_tree_symlinks fail before and pass after. The rest of the note was not re-read."
    status: pass
  - by: "claude/repo-evals-import"
    at: "2026-10-10T17:40:00Z"
    details: "Attestation only (repo imports, 2026-10-10): services/api/openapi.json adds the repository import and benchmark routes and their schemas; db/schema_revision.py moves ALEMBIC_HEAD to 6a36865f45b6 for repo_imports, repo_import_tasks and repo_benchmarks; db/tables/__init__.py exports RepoImport, RepoImportTask and RepoBenchmark; nothing this note describes changed. Earlier: Attestation only (repo sources, 2026-10-10): services/api/openapi.json adds the /repo-sources routes and their schemas; db/schema_revision.py moves ALEMBIC_HEAD to c6d1a8e3f027 for the two repo-source tables; db/tables/__init__.py exports GithubInstallationGrant and RepoSource; schemas.py adds the repo-source request and read models; nothing this note describes changed."
    method: "Repo imports (2026-10-10): searched the body for openapi, Alembic and schema-head claims, the table registry and repo sources; its one schema head is named as superseded. Not re-read otherwise. Earlier: Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise."
    status: pass
  - by: "claude/cli-judge-effort"
    at: "2026-10-10T15:43:53Z"
    method: "Read the new local-gate sentence against effort_selector in job_env.py, secure_gate_run in ge_cli/_harbor.py and the ge push and ge task validate options in ge_cli/main.py. The rest of the note was not re-read."
    status: pass
  - by: "claude/github-app-repo-sources"
    at: "2026-10-10T12:15:00Z"
    details: "Attestation only (repo sources, 2026-10-10): services/api/openapi.json adds the /repo-sources routes and their schemas; db/schema_revision.py moves ALEMBIC_HEAD to c6d1a8e3f027 for the two repo-source tables; db/tables/__init__.py exports GithubInstallationGrant and RepoSource; schemas.py adds the repo-source request and read models; nothing this note describes changed."
    method: "Repo sources (2026-10-10): searched the body for the schema head, GitHub App settings, requestErrorDetail, private-cache paths and route lists; no claim names what changed. Not re-read otherwise."
    status: pass
  - by: "codex/skill2env-docs-consolidation"
    at: "2026-10-10T13:50:46.220869+00:00"
    method: "Conflict repair: preserved main body and verification records at eda2f56c2; changed only incoming Skill2Env links to the consolidated specification. Checked the unchanged main body after link normalization. Other passages were not re-verified."
    status: pass
  - by: "claude/self-service-api-keys"
    at: "2026-10-09T19:30:00Z"
    details: "Per-user upload slots on overlays (2026-10-09): the skill-overlay paragraph says the upload holds one of its uploader's two upload slots. Earlier: Skill overlays PR 792 review (2026-10-09): the section now says both overlay reads are private, no-store; an overlay is capped at 64 MiB and the CLI and browser check it first; the browser marks #! files executable; both upload clients refuse a bad folder name first; comparison siblings differ by overlay digest, not id. Earlier: Skill overlays (2026-10-08): added the Skill overlays section (RunRead.skill_overlay reaches only the owner or an admin) (upload, ownership, launch fields, job config record, manifest digests on gcpbatch, host-lane materialisation, Harbor injection, intent digest, comparisons, retries, round replay, reads and tables) and named overlays in Where run files live; the four new overlay files join covers. Earlier: Owner trust (2026-10-08): the Immutable source dependencies paragraph gains one sentence on the author's trust receipt. Earlier: Merge of main (#784) into round analyses (2026-10-08): both sides' stamps kept; the merge changed no note text except the schema-head sentence where named. Main: Rounds keyed by the model (2026-10-08): the leaderboard paragraph now says a round's digest leaves out the judge and that the completion confirm may choose another judge and regrade a task whose agent finished. Earlier: Attestation only (round analyses, 2026-10-08): this branch adds the round_analyses table and migration d7a3f19c2e40, analysis read schemas and latest_analysis_id on leaderboard rows, registers the round-analyses router, and makes task_tree's manifest reader shared without changing the task routes' behavior or messages; nothing this note describes changed. Earlier: Attestation only (completed round ids, 2026-10-08): this branch exports a new CompletedRound table, adds two round read schemas and round_id on leaderboard rows, and registers a rounds router; nothing this note describes changed. Earlier: PR 766 dial-back (2026-10-07): the saved-request admission paragraph now says admission compares context, lanes and variant against stored facts kept current by the throttled live refresh, and that optional load settings are not compared; the 30-second live-status gate is gone. Earlier: PR 766 review (2026-10-07): a cached Studio status is discarded when a later load changed an optional setting. Earlier: PR 766 review round (2026-10-07): the saved-request admission sentence now names each requested optional load setting and says a differing argument list is named without its text. Earlier: Merge with main (2026-10-07): only the stamps conflicted; the body merged without conflict, keeping main's sentences and this branch's Studio settings text. From main: Gateway pick past the page (2026-10-07): the launch-gate section gained one paragraph: a gateway-marked pick past a truncated gateway page is a gateway route (own-key models excepted), one that is no longer a gateway route is dropped and refused, never sent native, and the delisting lookup covers it; that lookup now ignores stale and unavailable answers. Earlier: User profiles (2026-10-07): added the Owner names section (the run groups table shows a saved name and role label, never submitted_by) and said in the leaderboard paragraph that display_name is the saved profile name. Earlier: Regrade button (2026-10-07): added the Regrade bullet (action, selection, regradable_count, which builder serves which run, the digest, acting for the run's owner) and named Regrade in the automatic grader-stage bullet. Earlier: Run-group retry panel (2026-10-07): rewrote the grader-stage retry bullet (automatic only), replaced the ticket 458 bullet with three (one selection for retry-state and the retry, refusal text in skipped_details, no operator spend ceiling) and the account-ceiling bullet's last sentence. Earlier: Compute credential review fix (2026-10-07): attestation only. services/jobs.py now checks a judge credential named on an exact-target or gateway submission through assert_usable_for_run, so a compute credential is refused there too; this note states nothing about how a named judge credential is admitted on submission, so no claim moves. Earlier: Compute credential (2026-10-07): attestation only. The diff's one change to services/api/openapi.json adds `huggingface` to the CredentialProvider enum; this note states no list of credential providers and nothing about the credential-options route, so no claim moves. Earlier: Frozen entry must hold its values (2026-10-07): an agent is off when its job froze no setting for it; an entry holding none of a frozen setting's values is unresolved. Earlier: One-agent retry (2026-10-07): a run group's retry of one agent keeps that agent's compaction setting alone and sets the route's column from it. Earlier: Frozen compaction check (2026-10-07): the record checks a trial against the setting its job froze, not today's registry row. Earlier: Compaction switch (2026-10-07): per-agent compaction settings, sent only as each agent's own setting and never as a context size. Earlier: Local image platform review round 1 (2026-10-06): the paragraph says the declared platform is compared as os/arch, its variant and arch spelling ignored. Earlier: Local image platform review fixes (2026-10-06): the platform paragraph says a declared-platform conflict is refused on a native image too, and that a single-manifest pull is checked for a central image. Earlier Skill2Env: Self-hosted reasoning (2026-10-06): added the paragraph on the reasoning literal frozen with a route's sampling, migration e7a41c9d2b58, and the retry rule for a route frozen before it. Earlier: Self-hosted names (2026-10-06): added the paragraph on a self-hosted route (model name, entry, funding CHECK, frozen facts); the studio admission sentence and the platform_funded sentence now name the entry and the name. Earlier: Viewer time zone (2026-10-06): the stock-out note shows its clock in the viewer's zone, not UTC; the example text and one clause changed. Earlier: Round completion spend limit (2026-10-06): a round completion carries the caller's own launch limit and its confirm shows the spend box; a single run's retry and a regrade still take the Settings number. Earlier: Launch spend limit (2026-10-06): a launch may state max_spend_per_run_usd, which becomes each child job's gateway budget and each group replacement's; blank keeps the Settings number; never required. Earlier: Review follow-up (2026-10-06): re-read only source snapshot persistence and remote-purge resolution against their callers. Real FileCAS cancellation and independent PostgreSQL admission regressions fail before and pass after; 440 affected API and 168 intake tests pass. Three existing shipped-tree purge HTTP controls pass, including the unpurged control. No full-note, cloud or hosted acceptance is attested. Earlier: Studio settings (2026-10-07): scope check for the additive requested load-options response and unified settings form. Earlier: Merge with main (2026-10-07): main's user profiles change (#768) and this branch's Studio load settings both changed this note; both texts are kept. From main: User profiles (2026-10-07): added the Owner names section (the run groups table shows a saved name and role label, never submitted_by) and said in the leaderboard paragraph that display_name is the saved profile name. Earlier: Merge with main (2026-10-07): main's run-group Regrade button (#769) and this branch's Studio load settings both changed this note; both texts are kept. From main: Regrade button (2026-10-07): added the Regrade bullet (action, selection, regradable_count, which builder serves which run, the digest, acting for the run's owner) and named Regrade in the automatic grader-stage bullet. Earlier: Merge with main (2026-10-07): main's run-group retry change (#767) and this branch's Studio load settings both changed this note; both texts are kept. From main: Run-group retry panel (2026-10-07): rewrote the grader-stage retry bullet (automatic only), replaced the ticket 458 bullet with three (one selection for retry-state and the retry, refusal text in skipped_details, no operator spend ceiling) and the account-ceiling bullet's last sentence. Earlier: Merge with main (2026-10-07): main's Hugging Face compute credential (#763) and this branch's Studio load settings both changed this note; both texts are kept. From main: Compute credential review fix (2026-10-07): attestation only. services/jobs.py now checks a judge credential named on an exact-target or gateway submission through assert_usable_for_run, so a compute credential is refused there too; this note states nothing about how a named judge credential is admitted on submission, so no claim moves. Earlier: Merge with main (2026-10-07): main's compaction switch (#761) and this branch's Studio load settings both changed this note; both texts are kept. From main: Frozen entry must hold its values (2026-10-07): an agent is off when its job froze no setting for it; an entry holding none of a frozen setting's values is unresolved. Earlier: Studio load settings (2026-10-07): added the paragraph on the load settings and lanes a submission freezes on job_gateway_routes, which two enter the gateway intent's identity and the fingerprint's frozen build, the reads that return them and the retry and admission refusal."
    method: "Per-user upload slots on overlays (2026-10-09): read the skill-overlay upload sentence against upload_skill_overlay's signature and test_upload_slots.py. The rest of the note was not re-read. Earlier: Skill overlays (2026-10-08): read the new section and the Shared CAS bullet against skill_overlays.py (service and router), jobs.task_job_config and prepare_task_job, gcp_batch.runner.run_phase and resolve_job_config, gcp_batch_runner's agent manifest, bundle.resolve_task_references, run_groups._canonical_run_intent, routers/run_groups comparison check, round_completion._replayed_launch, runs.skill_overlay_read and the web tables; the overlay tests in api, worker, ge-core, cli and web pass. The rest of the note was not re-read. Earlier: Owner trust (2026-10-08): read that paragraph against sandbox._require_generated_validation and owner_trust.owner_trusted_tasks; test_owner_trust.py's admission test fails without the union and passes with it. The rest of the note was not re-read. Earlier: Merge of main (#784) into round analyses (2026-10-08): checked the merged note holds both sides' sentences unchanged. Main: Rounds keyed by the model (2026-10-08): read that paragraph against evaluation_config.round_identity_digest, round_completion._replayed_launch's judge override and _regradable, and the retry-grading route the page posts to. The rest of the note was not re-read. Earlier: Round analyses (2026-10-08): searched the note for the schema head, leaderboard row fields, router registration and task tree reads the diff touches; it names none of them. Not re-read otherwise. Earlier: Completed round ids (2026-10-08): searched this note for the leaderboard row, table exports, schemas and router registration the diff touches; no claim here rests on them. Not re-read otherwise. Earlier: PR 766 dial-back (2026-10-07): read that paragraph against _refresh_lane_facts, _saved_settings_refusal and studio_admission_for_tick in studio_admission.py and verify_loaded_settings in studio_control.py; the rest of the note was not re-read. Earlier: PR 766 review (2026-10-07): read the saved-request admission paragraph against studio_admission._status_superseded, which now also compares reported load settings, and test_a_cached_status_from_before_a_settings_change_is_superseded; the rest of the body was not re-read. Earlier: PR 766 review round (2026-10-07): read that sentence against verify_loaded_settings in studio_control.py and _saved_settings_refusal in studio_admission.py; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): checked that the merged body holds both sides' sentences unchanged; neither side's passages were re-read against code in this merge. From main: Gateway pick past the page (2026-10-07): read the launch-gate section against targetIsCurrent, runTargetRefusal and useDelistedTargetConfirmation in run-setup.tsx, targetsUseGateway in data/run-setup.ts and agentOffersGatewayModel and gatewayPickPastPage in harness-routing.ts after the change. The rest of the note was not re-read. Earlier: User profiles (2026-10-07): read the new section against run-groups-table.tsx, person-name.tsx, person-names-hooks.ts and routers/identity.py, and the leaderboard sentence against dataset_leaderboard.contributor_label and services/profile.save_profile; schemas.py changed only PersonRead and schema_revision.py moved to head b7d3f9a1c6e2, which touches only users. The rest of the note was not re-read. Earlier: Regrade button (2026-10-07): read both bullets against _operator_regrade_candidates, _regrade_trial_id, _trial_regrade_job, _create_run_group_attempt_replacement, _operator_retry_request_digest, retry_grading_job and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Run-group retry panel (2026-10-07): read those bullets against _operator_retry_candidates, read_run_group_operator_retry_state, retry_run_group_failures, _create_run_group_attempt_replacement, _agent_run_source, _refusal_text, decide_retry_schedule, revision f8b52d0a3c69 and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Compute credential review fix (2026-10-07): read the jobs.py hunks (_named_judge_credential and its two call sites), then searched this note's body for judge credential, named credential and not runnable; the hits describe disclosure, the retry path and regrade, none the submission check. The rest of the note was not re-read. Earlier: Compute credential (2026-10-07): read the openapi.json hunk (one enum value), then searched this note for CredentialProvider, credential_provider, credential-options, huggingface and compute; nothing in it enumerates credential providers or describes that route. The rest of the note was not re-read. Its CheaperInference and DeepSeek passages are about user-funded model routes, which this diff does not touch. Earlier: Frozen entry must hold its values (2026-10-07): read the record paragraph of the Compaction switch section against evaluation_config._expected_compaction and _safe_retained_env; test_an_agent_the_job_froze_a_setting_for_must_hold_its_values and test_an_agent_switched_off_in_a_job_that_compacts_is_the_off_configuration cover both sides; the rest of the body was not re-read. Earlier: One-agent retry (2026-10-07): read the retry-clone bullet of the Compaction switch section against run_group_retries._keep_compaction_of, _build_frozen_replacement and _clone_gateway_route; test_a_retry_of_one_agent_keeps_only_that_agents_compaction covers an agent that is on, one that is off and one with no setting; the rest of the body was not re-read. Earlier: Frozen compaction check (2026-10-07): read the Compaction switch paragraph on what the record checks against evaluation_config._expected_compaction, evaluation_config_lineage.route_frozen_compaction and source_agent_quantization, results.py and evaluation_config_backfill.py; test_ingest_and_backfill_read_the_agent_jobs_frozen_compaction covers live ingest and backfill, plain and regrade; the rest of the body was not re-read. Earlier: Compaction switch (2026-10-07): read this note's compaction text against ge_core/harbor/compaction.py, the nine registry rows, jobs.py, local_runner.py, harbor_process.py and evaluation_config.py at this branch's head; the rest of the body was not re-read. Earlier: Scoped merge reconciliation: read the combined generated-task receipt and local-platform passages against sandbox admission, runnable_generated_tasks, pin_overlay and stage_local_images. Preserved both partial attestations without claiming a whole-note re-verification. Earlier main: Local image platform review round 1 (2026-10-06): read the platform paragraph against pinned_environment.pin_overlay and local_image_staging.platform_os_arch; the parametrized test for linux/arm64/v8, linux/aarch64 and linux/x86_64 failed before the change (3 failed, 33 passed) and passes after. Earlier: Local image platform review fixes (2026-10-06, the commit pushed after PR 738 merged): read the local-lane platform paragraph against pinned_environment.pin_overlay (the declared platform is compared whenever a platform is inferred, before the native check) and local_image_staging.stage_local_images (verification runs for a non-central image or when no platform was chosen); test_local_image_platform.py's two new tests fail on main's code and pass with the change. The rest of the body was not re-read. Earlier Skill2Env: Scoped private-creation correction: read only the changed creation, receipt and execution passages against engine.py, both phase runtimes, TaskPostChecker, the importer and sandbox admission. The affected Skill2Env core/API/worker suite passes 1,445 checks with two deselected; seven-source-file mypy and Ruff pass. A local existing-task packaging check preserves the python-dotenv task recipes and its 42-file project archive, without trial rewards. Fresh authoring and hosted creation remain pending. Earlier evidence: Scoped generated-task execution update: read only the Immutable source dependencies paragraph against sandbox._approved_sources and runtime_validated_tasks; standalone/group receipt and portfolio checks pass. Execution grants neither sharing approval nor public visibility. Earlier evidence: Self-hosted reasoning (2026-10-06): read that paragraph against tables/gateway_routes.py, the migration, endpoints.owned_alias_facts and sampling.sampling_drifted; the rest of the note was not re-read. Earlier: Self-hosted names (2026-10-06): read those three passages against jobs.py, gateway_routes_sql.py, migration d52e8fa3c171, studio_admission._ALIAS_MATCH and platform_spend.platform_funded; the rest of the note was not re-read. Earlier: Viewer time zone (2026-10-06): read only the stock-out sentence against run-groups-table.tsx stockoutLabel and lib/utils.ts formatViewerTime; the rest of the note was not re-read. Earlier: Round completion spend limit (2026-10-06): read the spend-limit section's last paragraph and the Complete this round sentence against round_completion.py and benchmarks-index.tsx; the rest of the note was not re-read. Earlier: Launch spend limit (2026-10-06): read the gateway-route paragraph, the concurrency-cap section and the new spend-limit section against RunGroupLaunchRequest, run_spend_cap_usd, submit_task_job, _fan_out_group, _create_run_group_attempt_replacement and benchmark-run-launcher.tsx; the rest of the note was not re-read. Earlier: Read the source paragraph against _snapshot_sources, write_batch and owner admission; traced purged remote phase rows through phase_output_digests before lane storage resolution. Earlier: PR 766 feedback: read changed Studio sections against nonblocking reservation, live verification, model identity and worker admission regressions; then as before: Studio settings (2026-10-07): searched this body for Studio, sampling, load_options, requested_load, ModelSettings and context length; read matching passages against the settings diff. Submission and harness notes updated below; other described request, roster and outcome contracts retain their shape. This is a scoped check, not a full re-verification. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: User profiles (2026-10-07): read the new section against run-groups-table.tsx, person-name.tsx, person-names-hooks.ts and routers/identity.py, and the leaderboard sentence against dataset_leaderboard.contributor_label and services/profile.save_profile; schemas.py changed only PersonRead and schema_revision.py moved to head b7d3f9a1c6e2, which touches only users. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Regrade button (2026-10-07): read both bullets against _operator_regrade_candidates, _regrade_trial_id, _trial_regrade_job, _create_run_group_attempt_replacement, _operator_retry_request_digest, retry_grading_job and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Run-group retry panel (2026-10-07): read those bullets against _operator_retry_candidates, read_run_group_operator_retry_state, retry_run_group_failures, _create_run_group_attempt_replacement, _agent_run_source, _refusal_text, decide_retry_schedule, revision f8b52d0a3c69 and run-groups-table.tsx; the rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Compute credential review fix (2026-10-07): read the jobs.py hunks (_named_judge_credential and its two call sites), then searched this note's body for judge credential, named credential and not runnable; the hits describe disclosure, the retry path and regrade, none the submission check. The rest of the note was not re-read. Earlier: Merge with main (2026-10-07): read the sentences each change added in the merged text against the merged code. From main: Frozen entry must hold its values (2026-10-07): read the record paragraph of the Compaction switch section against evaluation_config._expected_compaction and _safe_retained_env; test_an_agent_the_job_froze_a_setting_for_must_hold_its_values and test_an_agent_switched_off_in_a_job_that_compacts_is_the_off_configuration cover both sides; the rest of the body was not re-read. Earlier: Studio load settings (2026-10-07): read that paragraph against services/jobs.py (PlatformGatewayIntent, _platform_gateway_intent, the retry route copy, _regrade_judge_route), run_group_retries.py, run_groups._frozen_build, tables/gateway_routes.py, the f3b82d6a1c47 migration, routers/jobs.py and services/endpoints.self_hosted_route_refusal with test_self_hosted_run_api.py. The rest of the note was not re-read."
    status: pass
covers:
  - "packages/ge-core/src/ge_core/harbor/task_compose.py"
  - "services/api/src/ge_api/services/run_list_rows.py"
  - "services/api/src/ge_api/db/tables/run_list_rows.py"
  - "services/api/migrations/versions/20261114_run_list_rows.py"
  - "services/api/migrations/versions/20261231_trial_seat_score_parts.py"
  - "services/api/src/ge_api/services/trial_seat_scores.py"
  - "services/api/migrations/versions/20261115_run_list_reads.py"
  - "services/api/migrations/versions/20261118_run_list_counted_trials.py"
  - "services/api/src/ge_api/services/run_list_reads.py"
  - "services/api/src/ge_api/services/run_visibility.py"
  - "services/api/src/ge_api/services/trial_keys.py"
  - "services/api/migrations/versions/20261129_trial_keys.py"
  - "services/api/src/ge_api/services/trial_records.py"
  - "services/api/src/ge_api/db/tables/trial_records.py"
  - "services/api/migrations/versions/20261101_trial_records.py"
  - "services/api/src/ge_api/services/skill_overlays.py"
  - "services/api/src/ge_api/routers/skill_overlays.py"
  - "services/api/src/ge_api/db/tables/skill_overlays.py"
  - "services/api/migrations/versions/20261008_skill_overlays.py"
  - "services/api/migrations/versions/20260930_run_group_cancel_requested_at.py"
  - "services/api/migrations/versions/20261103_run_group_pause.py"
  - "services/api/migrations/versions/20261103_cancelled_trial_retry.py"
  - "services/api/migrations/versions/20261103_run_group_reopen.py"
  - "services/api/migrations/versions/20261120_batch_grader_cancel_requested_at.py"
  - "services/api/src/ge_api/services/job_logs.py"
  - "services/api/src/ge_api/services/job_log_redaction.py"
  - "services/api/src/ge_api/services/credentials.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/schema_revision.py"
  - "services/api/migrations/versions/20260911_job_log_redaction_contexts.py"
  - "services/worker/src/ge_worker/service.py"
  - "services/worker/src/ge_worker/store.py"
  - "services/worker/src/ge_worker/studio_admission.py"
  - "services/api/src/ge_api/services/review.py"
  - "services/api/openapi.json"
  - "services/api/src/ge_api/db/tables/model_routes.py"
  - "services/api/src/ge_api/db/tables/gateway_routes.py"
  - "services/api/src/ge_api/services/run_group*.py"
  - "services/api/src/ge_api/services/draft_deletion.py"
  - "services/api/src/ge_api/services/jobs.py"
  - "services/api/src/ge_api/services/job_env.py"
  - "services/api/src/ge_api/services/task_runtime.py"
  - "services/api/src/ge_api/services/regrade.py"
  - "services/api/src/ge_api/services/submission_eligibility.py"
  - "services/api/src/ge_api/services/sandbox*.py"
  - "services/api/src/ge_api/routers/run_groups.py"
  - "services/api/src/ge_api/routers/jobs.py"
  - "services/api/src/ge_api/routers/run_purge.py"
  - "services/api/src/ge_api/services/run_purge.py"
  - "services/api/src/ge_api/db/tables/run_groups.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/db/tables/run_purges.py"
  - "services/api/migrations/versions/20260920_455_run_purges.py"
  - "packages/ge-cli-core/src/ge_cli_core/models/job_env.py"
  - "packages/ge-core/src/ge_core/retry_policy.py"
  - "packages/ge-core/src/ge_core/comparison_fingerprint.py"
  - "packages/ge-core/src/ge_core/harbor/lane_reservation.py"
  - "services/api/src/ge_api/services/run_group_retries.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/migrations/versions/20260918_445_operator_platform_failure_retry.py"
  - "web/src/components/trial-grading-retry-control.tsx"
  - "web/src/data/run-groups-client.ts"
  - "web/src/data/run-groups-hooks.ts"
  - "web/src/data/run-setup.ts"
  - "web/src/components/run-setup.tsx"
  - "web/src/components/target-refusal.ts"
  - "web/src/app/(app)/runs/benchmark-run-launcher.tsx"
  - "web/src/lib/use-studio-model-bindings.ts"
  - "web/src/lib/use-studio-alias-handoff.ts"
  - "web/src/lib/harness-versions.ts"
  - "web/src/app/(app)/runs/benchmark-runs.tsx"
  - "web/src/app/(app)/runs/run-groups-table.tsx"
  - "services/api/src/ge_api/services/content_store_sweep.py"
  - "services/api/src/ge_api/services/run_outputs.py"
  - "services/api/src/ge_api/cli.py"
  - "packages/ge-core/src/ge_core/ports/storage.py"
  - "packages/ge-core/src/ge_core/adapters/local_storage.py"
  - "packages/ge-core/src/ge_core/adapters/gcs_storage.py"
  - "services/api/src/ge_api/services/sandbox.py"
  - "services/api/src/ge_api/services/image_bindings.py"
  - "services/api/src/ge_api/services/sandbox_image_admission.py"
  - "packages/ge-core/src/ge_core/models/sandbox_images.py"
  - "services/api/src/ge_api/services/run_group_lanes.py"
  - "packages/ge-core/src/ge_core/config.py"
---

# Run Submission and Durable Run Groups

At startup, the worker's `assert_database_schema_current` checks that `alembic_version`
contains the exact effective head set of the migration scripts the code ships with:
`alembic_heads()` in `services/api/src/ge_api/db/schema_revision.py` reads each script's
`revision`, `down_revision`, `depends_on` and `branch_labels` from `services/api/migrations`
as literals, never running a script or following a symbolic link (a link refuses the read),
and Alembic's `RevisionMap.get_revisions("heads")` names the effective heads matching
`alembic upgrade heads` (one revision on the public chain alone or when the `hosted` branch
depends on the current public tip; two revisions otherwise, ADR-0083). The control-plane
image stages those scripts under `/app`. `services/api/migrations/HEAD` repeats the public
head, and `test_the_head_file_names_the_scripts_head` keeps it equal, so two public
migration PRs made off one head conflict on that line instead of both merging (2026-11-07,
Q3); the code never reads it.
Since 2026-11-15 the pre-push hook runs that test for every new or changed file under
`migrations/versions/` (`SHARED_GUARD_INPUTS`). Before then the hook never selected it for a
revision, because no test names one. #1907 added `c7d2e5a19f43` without moving the file and
merged beside #1896's `b5e81d0c4a37`; both revised `e9cb8dc66a24`, so main's migrate (run
43753669719) refused the two heads. #1973 put `c7d2e5a19f43` after `b5e81d0c4a37` but left the
file at `b5e81d0c4a37`; it now names `c7d2e5a19f43`.

## Billing organization attribution

Since 2026-12-03 (`20261203_organizations_launch_cols.py`, STA-65 PR B), `run_groups`,
`job_submissions`, and `analyses` carry a nullable UUID `organization_id` (`ON DELETE RESTRICT`
to `organizations.organization_id`, indexed; see `okf/architectures/organizations.md`). A
`BEFORE INSERT` trigger on each table fills `NULL` `organization_id` via
`launch_organization(NEW.submitted_by)` (`admin`/`dev` to `Standard Environments`, others to
their shared organization, or their personal one when they are in none), and keeps an
`organization_id` the launch already set. No request names one.
Retries and reruns copy a source launch's organization only when the replacement has
the same submitter and that person can still launch under it. Otherwise the insert
trigger selects their default. A rerun passes the organization to its group and every
child job; [billing organizations](organizations.md) states the entitlement rule.

## Inline launch presentation

The benchmark launcher and single-task setup group controls into Agent, Grading, and Execution. Every applicable control stays visible inline, including rounds, concurrency, retries, and execution lane where supported; grouping adds no wizard steps or hidden advanced settings. Submission payloads, defaults, readiness checks, and lane authorization are unchanged.

The shared judge picker re-reads a pending account model list when the main VM stores a
listing (a `listings:` live event, `okf/architectures/live-events.md`) for up to 120
seconds, including lists requested for an Anthropic API key or OAuth subscription.
It shows that listing is pending, then offers a retry when the wait expires; an empty
pending list does not mean the selected model was removed. A credential change or retry
starts a new wait. These checks apply to every lane and every page using the shared
judge picker, including benchmark launches, single-task runs and regrades.
Each of its lists takes its column's width and cuts a long name with “…”, on every page using it.

The benchmark launcher refuses a launch until the judge it restores is on the form: a
campaign join's locked judge, or the judge kept in a free launch's draft. The refusal reads
"Wait for the judge catalog to load." and covers the render between the judge catalog
loading and that judge being picked. Before 2026-12-02 that render enabled the button, and
a click in it submitted a join or run with no judge env and no judge credential (STA-113).


## Implemented boundary (source checked 2026-09-05)

Benchmark task selection is prospective execution; Runs is retained history.
The frontend composes harness, model, judge, lane, and repetitions and submits
through the jobs or run-group API. Group creation resolves an explicit selection
against canonical dataset membership and persists the selected task identities,
target configuration, and logical attempt slots. It is not a mutable query that
silently picks different tasks when resumed.

The shared API session commits before the response is sent, so a successful
submission is immediately readable by another request, including before any
execution lane starts work; a commit failure cannot return launch success.
Streaming handlers finish their request-session reads before returning and open
their own sessions when they need database access during a stream.
The benchmark launcher caches every returned group before notifying its caller
or opening Runs, then refreshes live progress through the existing queries.
Its confirmation says the group was submitted; trials start as capacity becomes
available. This applies to public and custom benchmarks on every lane.

API services check access, credentials, harness/model eligibility, sandbox
configuration, and lane readiness before accepting work. Draft approval copies
the bundle's parsed `runtime_image_policy` into the accepted immutable Task,
alongside its other runtime requirements. Approving a new-task draft takes the
task-identity lock before the draft row, as that draft's private save does (#908), so
the two never deadlock. `POST /review/submissions` refuses (409) a `review_only`
submission unless the task, or a draft's base, is `rfq_submitted`, `benchmark` or
`listed` (`NOT_USER_SETTABLE`): private, shared and collaborative work saves without
review, and a new-task or fork draft has no base to review. `rfq` and `catalog`
submissions are not refused by this, since they are how private work leaves private
(#908). An on-demand source task can have an
empty image-reference list while retaining its `on_demand` policy. Each persisted submission
is driven by its own Temporal `JobWorkflow` in the worker. A queued or provider-scheduled
job is not evidence that an agent has started or a model has answered.

The model-route tables retain admitted per-job targets, prices, credential
references, and catalog freshness. Gateway-route rows retain protocol, secret references, and
key-release state; plaintext keys remain in SecretStore. The launch estimate is metered
against the account ceiling and shown; no key carries a LiteLLM `max_budget`.
These persisted contracts are consumed by launch and retry paths.

For an identical active user-funded (CheaperInference or DeepSeek, 460) submission, admission reconstructs
the gateway intent from that retained route before any provider catalog request.
The normal locked comparison still checks fanout, environment, credentials,
budget, and gateway identity before returning the active job. A new job checks the selected login's model list. An API proxy uses its
own saved listing to check both the model and any selected reasoning effort.
The benchmark launcher submits a native credential with its selected agent.
Complete this round keeps proxy trials separate from native trials because
the proxy changes the recorded model identity. A native round can still use
either a login or a native API key for the same CLI and provider.
Grading binds a separate credential matching the CLI judge. The selected
judge harness determines its transport variables, including when a rubric
supplies the judge. On claim, the worker restores a queued proxy judge's
old own-key selector to the matching CLI and model even when the agent
has no gateway route. A native API key keeps its own-key selector. Each role reads
its own proxy endpoint and key without a LiteLLM route. Switching from a
Studio server drops the alias and local options before the next selection.
With a proxy judge credential and no explicit judge, the worker inspects
the task rubrics. No named judge means the verifier receives no key. One
compatible model runs on the matching CLI. Other cases require a judge selection.
The runner uses the agent proxy host for inference only. A verifier with an
allowlist receives the judge proxy host independently. The private credential
payload carries each URL. A private multi-model job signs a grant per model.
The runner matches each grant by harness and model so two trials using the
same CLI receive only the grant for their own model. Public proxies share
the saved key under each CLI's own variable names.
Credentialless entries receive none. Exact targets keep each harness paired
with its model through admission, spend estimates, trial counts and launch.
For jobs queued before the switch, the worker converts a proxy route to an
agent binding when it still names the submitter’s saved
secret version. A pause can clear IDs while a key is live. The worker releases
the old aliases before deleting the route and keeps it for retry if release
fails. It restores the original model for the task or Harbor checker.
Missing or stale model rates never block a BYOK launch.
For a proxy agent, ingestion validates the model and options against the
CLI transport. A judge-only proxy leaves the agent's identity checks unchanged.
A proxy can report a vendor's model name without proving its identity. Ingestion
and configuration backfill therefore group these scores under an `api-proxy`
provider. Since 2026-12-21 the record keeps the model's own name (`grok-4.7`), so
every page shows it bare. The provider names which roles went through the proxy
and the provider the model reported (`api-proxy-agent-openai`,
`api-proxy-judge-<provider>`, `api-proxy-agent+judge-<provider>`). Every pool keyed
on provider and model (rounds, campaigns, model groups) keeps them apart from each
other and from direct runs, whose records do not change. The configuration
backfill re-proves records stored before then under the old
`proxy-agent/<provider>/<model>` name. Regrades take the agent's credential kind from the
source job and the judge's from the grading job. A credential recorded on
both the job and its gateway route counts once for the same role. Distinct
credential IDs stay distinct. Vendor rounds stay separate.

The public OpenRouter list a launch or an agent retry checks a native model against is its
stored row, read once per request before the first write, and fetched again only when it
is missing or a day old. A retry of a priced own-key route (`model_route`) still checks
its key's own list through the gateway (`prepare_run`), as before. Since 2026-12-19 a
retry of a user-funded gateway route keeps its key and model and takes its quote from
`own_key_retry_prices` instead of being refused, as the platform gateway note describes;
the operator run-group route and the worker's automatic retries pass their model catalog
for it, and a regrade of such a route is still refused. A retry whose
replacement already exists returns that job and runs neither check; [the platform
gateway note](platform-gateway.md) lists the routes and checks.

## Retry and presentation

The runs table shows concurrency as “N of M tasks running · at most C trials at once”, without a subscription-setting parenthetical.

Logical attempt slots and physical executions are separate. Retrying a permitted
failed slice preserves its predecessor and records replacement lineage; current
execution is an authority marker, not a successful-outcome marker. Retry count
and spend authority are explicit and bounded. Valid low scores are not repaired
by infrastructure retries.

The group exposes job progress separately from trial outcomes. UI clients must
not add failed counts across those axes. Exact drill-down carries both task and
job identity. Harbor retains numeric metric and pass@k authority; GE projects
state and comparison-safe evidence rather than inventing scores.

Delivery submission has a separate eligibility service over validity-gate
history and credential provenance. Permission to run a task is not proof that
its evidence is eligible for a delivery target. A task-version submission is
refused once the task is past `draft` or `validated`, so an accepted import
cannot be reopened for review; the 409 names the task's state rather than the
validity gate.

## Launch-gate freshness rule (ticket 169)

`web/src/components/run-setup.tsx` gates a chosen target through
`targetIsCurrent` and `runTargetRefusal`, which `benchmark-run-launcher.tsx`
calls before submission; its key refusals (`selectedKeyRefusal`, `gatewayCredentialRefusal`,
`routeLacksModelRefusal`) live in `web/src/components/target-refusal.ts` (PR 2700 follow-up). `selectedKeyRefusal`
reads the targets as chosen, before the fill below, so it names only a key the user picked: a
keyless platform-gateway pick no gateway list offers gets the not-offered refusal, never "no
route for the selected key" for the sign-in the fill attached (PR 2707 r1). The benchmark
launcher fills its targets for the selector, so it hands the gate each target with only the
key the user picked (`asPicked`, PR 2707 r2), and it stores the selector's next cards the same way: an untouched card maps back to its pick and an edit that kept a filled key on its route drops it, while a switch to that key's own route keeps it as the user's choice, and a sign-in or own-key switch (`switchCredential`, `pickByokRoute`) names the cards it moved (`keysChosen`), so a switch onto the very key a card shows as its fill keeps it, and adding, editing or removing another card, even while a switch reads, never turns the fill into a pick (`asPickedCards`, PR 2707 r4, r5, IkB-). The selector marks a keyless gateway pick a whole gateway list lacks as not offered even when the roster filled its key, since the roster's own key on no own-key route is its fill, while a saved key no route lists stays unmarked because Run refuses it for that key (`gatewayPickNotOffered`, PR 2707 Hstw and review), and never marks a keyless pick one of the user's own keys lists, which Run asks that key for (`byokModelProvider`, PR 2707 IvA0). Only a loaded gateway
list proves that: an unreadable one gives its reason, and the smoke-only fallback says the list
has not loaded (`routeLacksModelRefusal`, PR 2707 r2); with no list at all, the platform-funded gateway route is not offered to that caller (own keys may still route through the gateway), and a keyless pick is told the platform gateway is not available (PR 2707 r3). A launch checks no gateway list (`jobs.py` checks only that a registered provider qualifies the model), and Run claims no absence from a cut page either: a pick past it launches unless a live lookup confirms the gateway delisted it (`gatewayPickDelisted`, PR 2707 r1), and a keyless pick an own key lists is asked for that key (`missingOwnKeyProvider`), never told the gateway lacks it (PR 2707 r4). This holds on every lane, since Run refuses before submission. Both first fill a native target that names no credential
with the roster's satisfying one (`withSatisfyingCredential`, 488), so a selection built
before the roster could name one self-heals instead of being refused. A named OpenRouter
model that the row's own credential does not run is filled from the default or only OpenRouter
key instead (STA-1482); with several and no default, `runTargetRefusal` asks for one; the launcher
derives the targets it hands the selector through the same fill, so listing discovery
sees the credential too, and a target whose effective route is the gateway (a
self-hosted alias) is left alone. The roster both launchers pass the gate comes from
`usePickerRoster` (2026-09-29). From 2026-09-30 that roster holds only the full
`GET /agents?agent=` rows of picked agents; the verdict list feeds the options
alone. A target whose row is still loading is refused as "Loading <harness>'s
models…", and one whose read failed is refused with that error
(`pickedRowRefusal`), before any other gate runs. The rule: refuse a pick only on an explicitly
unavailable match in the provider's snapshot, or when the whole embedded
catalog is stale and the pick itself was never proven fresh. A model's mere
absence from the embedded snapshot is not staleness and is not grounds for
refusal, because the OpenRouter roster is now a bounded page, not the full
catalog — a pick can be real and simply outside the page that was embedded.
The one exception (T14b) is a fresh stored user list of the whole account taken at the
card's own release (`nativeListIsWhole`; a fallback list from another release does not count,
PR 2688 r1): it proves absence, so a pick it lacks is refused as "<harness>
<release> does not offer <model> with this credential; pick a model it lists." on Run setup
and the benchmark launcher ([agent roster](../schemas/agent-roster.md)).
A pick carrying its own live-fresh source freshness (`modelFreshness`,
populated by the combobox search in `openrouter-model-combobox.tsx`)
overrides a stale embedded snapshot: the pick's own proof outranks the
snapshot it was found outside of.

In run setup, the benchmark launcher, external plugin cards and the team planner's seat
messages, `useDelistedTargetConfirmation` confirms an absent-but-selected pick with one exact
live lookup per id per roster refresh, deduped, and never blocking on a failed lookup or on one
whose catalog came back `stale` or `unavailable` (2026-10-07: only a fresh catalog can say a
model is gone). An answer counts for the roster and viewer it was asked for, also when the
targets changed while it was out (2026-12-23). A native pick uses the selected credential's
provider and catalog: OpenRouter search cannot delist an xAI sign-in's model because the harness
also has an OpenRouter route (2026-11-15). Once that
lookup comes back with no match, the pick is refused with `"no longer
offered"` instead of staying silently current until the provider itself
rejects it at execution time.
In-app plugin settings skip this lookup; plugin run admission validates the saved model against
its credential and refuses an unavailable gateway model.

What a card starts on by itself (2026-12-24, `defaultRoute` in `agent-selector.tsx`): the row's
own sign-in or key, else the own-key route or self-hosted server that is the only one there, else
the one own-key route whose key is marked default. A row with `credential_choice_required` starts
on nothing, and no card starts on the owner's key: it is picked in the route list. No model is
taken from a CLI API proxy's list or the owner's, which are sorted by letter
(`defaultNativeModel`), so such a card has no model until one is picked. A card with no
credential and no model reads "choose a credential". `runTargetRefusal` answers "Choose a
credential for <harness>." when the CLI has a maker, or its row asks for a credential or offers
credential choices, as opencode's does for a saved proxy (2026-12-25). It answers "Pick a model to
start the run." for a gateway card with no model, and for a CLI with none of those, such as
opencode with two API keys and no proxy, where picking a model sets the key. A plugin's card, which
only saves, shows that one as "Pick a model to save this pick." (2026-12-25).
Before this a card fell through to the first route that had a model, the owner's included.

The same absence rule covers the platform gateway's list (2026-10-07). A row's
`gateway_models` is also one page (`truncated`), and `agentOffersGatewayModel`
(`web/src/lib/harness-routing.ts`) reads a pick the picker marked `gateway` as a
gateway model when the page is cut short and holds no row for it; the server then
admits or refuses it. A model an own-key route lists is the exception: it is that
route's to offer, so the form still asks for that credential. When the target names
the key, a public delisting cannot override an available model on that key's
fresh list under either supported ID. On every lane the launcher checks reasoning
effort against the selected row and submits the saved spelling (STA-872). Before this the gate
looked only in the page, so a searched model past it, on an agent that also holds a
native credential (claude-code with an Anthropic subscription), was given that
credential and sent as a native run, which the server refused with `models not
allowed for credential`. A pick marked `gateway` that is not a gateway route (the
whole list is embedded and lacks it, or its row is unavailable) is dropped by
`targetIsCurrent` and refused by `runTargetRefusal` as "The platform gateway does not
offer <model>; pick a model it lists or another key." (on an own key, that key's label in
place of the gateway; "The selected model is no longer offered on this route." with no
model); it is never sent as a native run.
Two refusals are checked before that one. A key the roster no longer carries (no own-key
route, native sign-in or satisfying credential has its id) is refused as "The selected
credential is no longer available." whether or not another key or the gateway lists the
model, and before an ordered run of several harnesses is told it needs live server models
(PR 2700 r2). That check reads only an available harness, since an unavailable one may list
no key route, or only one whose list is unreadable. Such a harness goes on to the later
checks, which show the ordered-run live-model refusal or else its own reason (PR 2700 r3).
Once the vault list has loaded,
a key it still holds is never called removed: with no own-key route (the gateway is off,
or the key's fresh list is empty) it is refused as "The platform gateway has no route for
the selected key on this harness.", as the native path reads the vault (PR 2700 r4). That
refusal
comes from the same first check, so neither another own key that lists the model ("Select a
credential for this … model") nor the ordered-run refusal can hide it (PR 2700 follow-up).
An own key whose model list could not be read is refused with that reason after its
label (`catalogUnavailableText`, PR 2688 r3 and r5, PR 2700). An own key whose route the roster emitted
unread (no freshness, models or choices: `ownKeyRouteUnread`, STA-866) is refused as "<label>'s model list has not
loaded; try again shortly or pick another key." until its listing lands, never as lacking the model; a read-empty
or populated route keeps "does not offer", and Save and Run stay off, on every lane since the rule is in the form.
On the plugin page a stored card's whole fresh list of a key (STA-872) is that key's listing in the
form (`storedListings`) and sends no listing read; run setup and the benchmark launcher take no
stored lists, and their launch reads' own-key routes carry choices only, so both still read each key.
In the launchers and external plugin cards, `useDelistedTargetConfirmation` gives such a pick the same exact lookup a page-absent
native pick gets (the route's retained smoke model excepted), and one the lookup finds
gone is refused with `"no longer offered"`. The rule is in the form, before a lane is
chosen, so it applies to every lane.

## Native credential choice at launch (PR 346)

`benchmark-run-launcher.tsx` hands `AgentSelector` the vault credentials the
judge picker already fetches; the agent's route select lists every usable one
matching the roster's provider and kinds, and the pick's `credential_id` and
source ride the launch request unchanged. Without a list the select shows the
server-preferred credential alone, as before. Since 2026-11-13 (#1784) the roster loads a
choice's model list only for the preferred credential and the credentials a read names, so
each card's `GET /agents?agent=` read names its own sign-in. When the user picks another
credential, the selector first reads every card's row naming it. The select is disabled until
those reads arrive, and a failed read is shown as the pick refusal. Every page using
`usePickerRoster` behaves this way.

In a single-target picker, changing harness retains the selected credential when the new harness offers it as a usable native choice or own-key gateway route. Otherwise the new harness uses its default selection. This applies to workbench and campaign launches, team seats and plugin picks.

A credential edited in place keeps its id. A launch's `credential_id` stays
valid after its secret is replaced, and a queued job resolves the replaced secret
at launch (`resolve_for_run` reads the row's current `secret_ref`).
An edit takes the credential's admission lock as revoke does, and a submission
whose key changed after its catalog or price admission is refused rather than
launched on a key it never admitted. OpenRouter submissions and model-route
retries hold that lock through enqueue (`_hold_route_admission`), so an edit
committed after admission is seen before the job row exists. An own-key gateway
submission, a team's BYOK seats and a plugin run's queueing hold it too. All of
these take it shared: they wait for an edit or a revoke, which take it alone, and
never for another launch or retry. A plugin-run or
conversation launch takes the same lock shared before it reads the vault
(`claim_credential_use`), so it waits for a revoke or edit in flight, not for another launch,
then reads the credential's current `secret_ref` and health, as the launch's own check does.
Given the ref the launch prepared, the claim also refuses a replaced refreshable sign-in that is
due inside the lead the launch's refresh uses (`preflight_lead`): it raises `CredentialUnusable`
("start it again") instead of refreshing, so it takes no lock beyond the shared scope and calls no
provider, and the next attempt refreshes it (a plugin run in the batch before its first transaction,
a conversation in its first transaction). An unchanged ref, an API key and
a replacement with token to spare are handed over as before.

## Task secrets and the verifier handoff (2026-10-29)

Harbor requires every no-default `${VAR}` in a task's `[verifier.env]` and
`[environment.env]` from the host, and a task that reads a variable it does not
declare never receives it. Both lanes (the local Docker lane and the GCP Batch VM,
which runs the same `LocalHarborRunner`) now fill those names in `_credential_channels`:

- The selectors a run selected (`REWARDKIT_JUDGE`, `REWARDKIT_MODEL`, the effort
  selectors) always enter the verifier channel, so a task that reads them without
  declaring them (os_1000_t4, synth-astronomy) receives them.
- An API judge (`openrouter/...`, `openai/byok/...`) names its model inside
  `REWARDKIT_JUDGE` and selects no `REWARDKIT_MODEL`. The verifier channel then carries
  `REWARDKIT_MODEL` equal to the judge selector, declared or not, because published
  graders refuse to score with it empty (2026-11-14: 14 of 36 trials of one run group).
  Reward Kit 0.2 accepts a model equal to the judge; 0.1.8, which older grader images
  bake, never reads it for a model judge. A CLI judge with no model still gets it blank.
  The leaderboard's settings check reads that value as the runner's own
  (`api_judge_model_fill`, shared by the runner and
  `evaluation_config._grader_judge_env`), so a filled trial gets the same record, and
  lands in the same round, as a trial graded before the fill. Any other model the job
  never named still leaves the trial unrecorded. From 2026-11-14 16:23 UTC until the
  check learned this, the fill left every API-judge trial unrecorded as
  `agent_option_not_accepted` on both lanes (39 trials);
  `ge-ingest evaluation-config-backfill` repairs them.
- A no-default entry whose host variable is a judge name the run did not select
  (`JUDGE_FILL_NAMES`, derived from the selector, credential and gateway-protocol
  registries, never `REWARDKIT_JUDGE`) is set to the empty string under the task's
  own key, through the channel's explicit `blank` list. Undeclared names are never
  emptied. Harbor skips a task key the job-level `verifier.env` already holds, so its
  preflight passes.
- A saved API key judging a task's own judge (no `REWARDKIT_JUDGE`) never reaches the verifier
  raw (2026-11-21, #2527): the worker adds `REWARDKIT_JUDGE=openai/byok/<provider>/<model>` to the
  spec's verifier selectors, not to the job's env rows, and the grader holds a per-job gateway
  key; a grader script that reads the key's variable itself fails the launch; rules and
  refusals are in the platform gateway note's task-default judge bullet.
- A task whose `[verifier.env]` or `[steps.verifier.env]` references `REWARDKIT_JUDGE` via
  `${REWARDKIT_JUDGE}` or `${REWARDKIT_JUDGE:-}` (or a whitespace-only default, read by
  `task_judge.task_requires_judge` via Harbor's `get_required_host_vars` and carried on
  `TaskContinuation.requires_judge`) is refused at submit with HTTP 409 (`JobSubmissionRefused`,
  or `GateRunRefused` on validity gate routes and `ge-api gate`) when the launch provides no
  non-empty `REWARDKIT_JUDGE` and no `judge_credential_id` (`missing_launch_judge_refusal`,
  STA-459). Non-empty defaults (such as `${REWARDKIT_JUDGE:-anthropic/claude-haiku-5-5}`),
  hardcoded literal values, tasks with no `REWARDKIT_JUDGE` template, `start_sh` launches graded
  in place (`sandbox_graded_in_place` / `GRADED_IN_PLACE`), and Harbor checks
  (`POST /tasks/{id}/harbor-checks`, per the 2026-11-12 ruling) are not refused. Run groups,
  comparisons, reruns, campaigns, and team launches validate every selected task up front before
  creating child jobs or starting image publishes (`start_sh` groups evaluate placement first so
  in-place packages stay exempt, still before creating any child job or starting any publish),
  and `retry_grading_job` checks the target task via `read_task_requires_judge` when neither the
  request nor the inherited source job provides `REWARDKIT_JUDGE` or a judge credential.
- A task's own Compose services get the run's judge through a third channel. Its
  names are `SERVICE_CHANNEL_NAMES` (the fill names, the selector and the gateway base
  URLs), taken from the verifier channel. The owner-only file stays in place while
  Harbor runs, and only its path enters Harbor's environment (`GE_SERVICE_CHANNEL`).
  `GuardedDockerEnvironment` adds the values to `docker compose`'s own environment,
  so Compose substitutes one wherever the task's file writes `${NAME}`: `environment:`,
  `command` and `build.args`, in any service, `main` included. Harbor's process
  environment, `[environment.env]` and the commands Harbor runs in `main` do not hold
  them unless the task's own file puts one in `main`, which nothing refuses.
- A saved task secret (`TASK_SECRETS`, first row Hugging Face to `HF_TOKEN`) is
  resolved at launch. The worker reads each task's `task.toml` and removes names
  supplied by `start.sh`. On Docker, GKE and GCP Batch it applies the
  [raw judge rule](../adrs/adr-0066-grader-credential-boundary.md) to the
  remaining required registry names before calling `resolve_task_secrets`.
  A refusal ends the job with `credential_unusable`. For eligible jobs it fills
  `[verifier.env]` through the verifier channel under the task's key (`GA_JUDGE_KEY`),
  and `[environment.env]` through Harbor's host env, which Harbor resolves before any
  override. A `${HF_TOKEN:-x}` default is not filled. The Batch lane carries the values
  in the per-job Secret Manager payload (`SecretPayload.task_secrets`), never in a
  phase manifest.
- A `start_sh` launch also carries the logins picked for its `.env` in `task_secrets`
  (`resolve_start_env`; [vaulting](oidc-byok-vaulting.md)). On the VM `start_env_text`
  joins them with the plain values in the job config's `start_sh.env`, and `_write_env`
  writes the file beside the package's `start.sh`, mode 0600, before the container is
  created. `env_quoted` quotes each value for a shell, so a launcher that sources the file
  reads it exactly. One that parses the file and strips a pair of quotes does too, except
  that in a value holding an apostrophe it also gets the backslash written before each
  `\`, `"`, `$` and backtick. The file is in no Docker argument and in no shipped file. A
  name filled this way is not also asked of `TASK_SECRETS`. A login picked for an agent or
  the judge is an entry there like any other. A login that cannot be used
  fails the job as `task_secret_missing`, naming the line. Plain values alone read no
  vault, so this step refuses a job with no submitter only when it needs a saved value.
  A selected launcher BYOK seat instead freezes a `seat/` gateway route and projects
  the worker's virtual key into the same private payload. An independently graded
  BYOK launcher holds a grader version without those entries. After agent release,
  Batch grants the runner access to the grader secret and removes the entire old
  agent secret before starting the grader on the pinned version. An in-place run
  uses one payload.
- With no usable saved token, or two live rows and no default, that job fails before
  `submit` with `failure_reason = task_secret_missing` and an error naming the
  Settings entry; sibling jobs of a run group launch. Both lanes refuse the same way.
- A `task.toml` that cannot be read from the store (a corrupt object, a storage
  error) is nacked as "bundle unavailable" with the read error, the same nack the
  Docker lane's bundle materialisation takes; on the Batch lane this read is the
  control plane's only one before `submit`.

## Archive-required launch (STA-149, 2026-12-05)

A task version whose `archive_digest` is NULL is refused before a launch publishes a sandbox image or queues a job. One helper, `require_stored_archive` in `services/jobs.py`, enforces it at four launch entry points:

- `create_job` in `routers/jobs.py`, as the first statement inside its `try`, before `freeze_launch_versions` and `resolve_sandbox`. Model admission and the subject read still run first.
- `_resolve_sandboxes` in `routers/run_groups.py`, before `resolve_run_group_sandboxes`, for every member of a group. `submit_comparison` also checks every arm's members before its first `_resolve_sandboxes` call, because arms with the same draft subjects share one resolution and would otherwise skip the check for every arm after the first. So neither run-group route publishes an image for a refused member or arm.
- `_run_job_submit` in `cli.py`, as the first statement inside its `try`, before `resolve_sandbox`. Its existing handler prints the refusal and exits 2.
- `submit_task_job`, as its first statement, which backstops every caller that reaches it directly.

Each raises `JobSubmissionRefused` with the text in `NO_STORED_ARCHIVE_REFUSAL`, followed by the task's org, name and version (`_no_archive_refusal`; a draft revision names its revision and org instead, since a draft has no name or version). `create_job` and the run-group routes answer 409 with that text. The run-setup guide quotes the sentence under Execution and says the identity follows it. A stored draft cannot reach the draft branch: a draft revision cannot carry an empty archive digest (`manifest_digest` has the `sha256:` format check), so that branch only guards a direct call.

Lanes affected: every lane, because the check runs before lane selection. A SQL count on 2026-12-05 found 0 of 356,552 task versions with no archive, so no existing run is refused today. The exact writable-mount count is still queued; it does not change this rule.

Not changed: the gate keeps its own refusal for a subject with no storage digest (`services/gate.py`), and the worker's `prepare_task_job` is unchanged because no new no-archive job can reach it. Harbor checks keep their own refusal (`enqueue_harbor_checks` in `services/harbor_checks.py`), which runs before the lane admission that starts a publish.

Recovery: `ge-ingest restore-layered` cannot repair this case, because it re-stores only rows whose archive digest is set. A push of changed content creates a new version with its archive set. A push of identical bytes returns the existing row unchanged (`existing.get` in the bundle ingest), so pushing the same content again does not repair a NULL-archive version. The refusal therefore states the fact and no recovery step.

## A launch holds the page's selection (2026-10-01)

A page that owns the launcher's task selection (the catalog and custom benchmark
pages) is told through `onLaunchingChange` while a launch is in flight, and
holds its selection controls until it lands: the launch captured the selection,
and its outcome is dropped as stale once that selection changes. A page may pass
`resultKey` to name that selection apart from what is submitted: both pages keep the
launched selection's key until the reader's picks move after the launch settles, so a
task turning unrunnable keeps the result, while every launch submits the live runnable
selection. Both pages keep
their Tasks view, launcher included, mounted and hidden under Runs, so a tab
switch neither drops a pending launch's lock nor offers a second launch. A
launcher that does unmount mid-launch reports `false`, so its page never keeps
a lock nothing can release.

## Concurrency cap (429, 442; every route 2026-10-01)

The launcher always shows "Max concurrent trials" (`max_concurrency`, which the
worker enforces per group on every lane); blank starts every trial at once. When
an ordered target or the judge rides a `byo_oauth` credential, an untouched field
shows the
`subscription_max_concurrency_default` registry row (keyed by provider and
kind), served as `default_max_concurrency` on the roster's credential choices
for targets and, since 442, on each `oauth_subscription` row of
`GET /settings/credentials` (`UserCredentialRead`) for the judge. A target's
default wins over the judge's; an untouched field follows its source, and an
edited or cleared one stays as typed.

## No per-run spend limit (removed 2026-11-06)

The per-run spend limit is gone: Settings' "Spend limit" section, `GET`/`PUT
/settings/spend-limit`, the launcher's "Max spend per task (USD)" box and the
round-completion confirm's "Spend at most $" field. Migration `5cf673671c48` drops
`users.max_spend_per_run_usd`, `run_groups.max_spend_per_run_usd` and
`job_gateway_routes.max_budget_usd`, so no job key carries a LiteLLM `max_budget`. Between Migrate and Deploy the old API still
maps these columns, so its user loads fail until Deploy finishes; the owner accepted that
window (2026-11-06). The limit
capped one task's key only, never a launch, credential or account, and a direct-key or
subscription run has no gateway key at all (principal, 2026-11-06). Launches stored
before the removal still carry the field; Run again drops it before re-validating
(`_RETIRED_LAUNCH_FIELDS` in `run_group_reruns.py`). The account ceiling (below) still
refuses a launch before it starts, and the judge-certification ($0.01) and operator smoke
($0.10) keys keep their own budgets through `mint_scoped_key`.

## Agent reasoning effort (2026-09-14)

A run may carry one reasoning effort for its single native agent. Since 2026-11-09 a
gateway launch whose CLI can pass a level and whose model lists a tier it can take must
name one (`_refuse_a_gateway_tier_without_effort`, below). That check reads the
provider's list live (`ADMISSION_FRESH`), once per launch on the first CLI that needs
it, so a gateway launch makes at most two live list fetches (this one and the
launch-options check) and an OpenRouter outage refuses it at once; the stored public
row serves display reads only. A gateway launch with nothing
to choose freezes the catalog row's reasoning on its route instead
(`_with_catalog_reasoning`, and the own-key path from its admitted row): whether the
model takes an effort and the provider's default, read allow-stale, so an unreadable
catalog freezes nothing and refuses nothing (2026-10-19). The provider
registry row is the whole rule: `effort_agent_kwarg` names the Harbor
`agents[].kwargs` key (codex → `reasoning_effort`), `effort_values` is the
closed vocabulary, and the live catalog model's `efforts` narrows it per slug.
`JobSubmitRequest.model_effort` and `RunGroupLaunchRequest.model_effort` are
refused with a target matrix or more than one agent, for a harness whose row
names no kwarg, for a level outside the vocabulary, and for a tier the picked
model does not list. The accepted effort is written into
`harbor_job_config.agents[].kwargs`, Harbor's own shape, so every lane runs it
unchanged; the runner compares an admitted model route on `name`/`model_name`
only and admits only flat scalar kwargs. Since launch-options layer 3 the web
sends the effort as `agent_options.reasoning_effort` through the generic
control described below; `model_effort` remains an API alias for one release.

The submitted effort and other admitted performance-affecting options also feed
the trial's evaluation-configuration projection after result ingestion. That
projection records the observed harness version and judge selectors alongside
the submitted agent settings, so later comparisons do not infer configuration
from mutable catalog state. The persisted identity includes coarse agent and
judge credential-source/provider categories, but never credential identifiers,
account details, routing endpoints, or secrets. The community leaderboard's
ranked public rows remove those funding-route categories. Its incomplete-round
projection retains the coarse agent and judge routes and persisted digest a
contributor needs to add runs to that round (the agent route only when the round's
trials agree on one), but never a credential id or secret. Incomplete
retained evidence is reported as unresolved rather than guessed. The leaderboard is
strictly read-only. It neither submits replacement work nor changes retry lineage;
it groups only completed public trials whose configuration can be proven. A round
is its model's (2026-10-08): the digest it is keyed on leaves out the recorded judge,
so tasks graded by different judges fill one round, which lists its judges, and
since 2026-10-30 the agent's credential route, so an API key and a sign-in of one
setup fill one round too. Rounds
are communal (2026-09-30): the round key is one `round_pool` value, `community`
for every run, so the n-th comparable scored run of each task, from anyone, forms
round n; a solo-round option would change only that key. A ranked round still
requires full publication-task coverage. Every round carries `contributors`: each
submitter's task count, largest first, named by `contributor_label` (the user's
`display_name`, which since 2026-10-07 is the first and last name saved in
Settings → Profile, else "Contributor"; jobs with no submitter read "Imported"; never
an email). Every viewer, visitors included, gets the highest-coverage round that
fresh launches can still complete, preferring the earliest reachable round when
coverage ties. A non-public missing task, or one this viewer cannot open,
disqualifies a candidate for that viewer; a failed or invalid attempt leaves its
task missing and does not consume a scored-round ordinal. Missing task ids and
names are separately paged and link into the existing submission flow. A "Complete this round" action (2026-10-01) builds `RunGroupSubmitRequest` bodies
server-side by replaying a contributing job's `execution_snapshot` with the round's CLI
version pinned, the caller's own credentials bound and the subscription default as
`max_concurrency`; the web posts each body unchanged through `submitRunGroupBody` unless
the caller edits the cap in the confirm, so this route's checks apply unchanged. Since 2026-10-08
the confirm may choose another judge, which the server writes into the replayed `env`
and judge credential, and a missing task whose caller-owned trial recorded an agent
result is regraded through `POST /trials/{trial_id}/retry-grading` with that judge
instead of re-run. Since 2026-11-03 the same plan also completes a private benchmark's
Standard or Model groups round and a dataset model group's round: the body names
`custom_benchmark_id` for a private benchmark, and a pooled row pins the CLI version the
caller picked from those its group admits (`okf/datasets/custom-benchmarks.md`, "Complete
this round").

## Launch options (2026-09-14, layer 2)

`agent_options: {kwarg: value}` on `JobSubmitRequest` and
`RunGroupLaunchRequest` is the generic form of the effort field above. The
service admits it with `admit_launch_options` from
`ge_core.harbor.launch_options`: the option must be declared by the pinned
agent, allowed by the policy table, fit its kind (enum choice, int, bool; JSON
strings coerce by the one `spelled_scalar` rule: unpadded `true`/`false`,
`-?[0-9]+`), sit inside the policy's `int_range` (`0..10_000_000`, so a
`max_turns` cannot stretch a run without bound), obey any scalar bounds on the
agent's `options_model` (`ge=1`), and, when bound to a catalog field (`efforts`
or `context_windows`), be offered by every picked catalog model (a present model
with no entries offers none). The
options ride one agent with at most one model, or exactly one exact target
(an OpenRouter-routed harness such as junie submits that way; PR 388's
browser walkthrough found the gap). Gateway routes accept explicit
`agent_options.reasoning_effort` under [ADR-0068](../adrs/adr-0068-reasoning-effort-on-every-gateway-route.md).
For a self-hosted pick, `endpoint_option_kwargs` checks the row for the caller's selected alias. Other gateway
options and the legacy `model_effort` alias remain refused. A pass-through effort
(mini-swe-agent, swe-agent, openhands, openhands-sdk, aider and computer-1, 2026-10-28)
has no list of its own: it is admitted only when every picked catalog model lists the
tier, and `launch_option_kwargs` refuses it on any lane when no catalog model is in hand. A non-gateway exact target carries no catalog row into
admission, so a catalog-bound option (codex `reasoning_effort`) is refused
there rather than admitted against the vocabulary; a Harbor import or
descriptor failure while admitting options is a 409, never a 500. For the stored
CLI rows (`codex`, `claude-code`, `agy`, 2026-10-02; `muse` since 2026-11-28, until
when a `meta/<slug>` was admitted by shape) admission reads the list of the
launching sign-in's group (its user, CLI and credential kind, since 2026-11-17) at each
agent's frozen release (`_listed_for_admission`). A release with no good list reads the
group's newest list, as the launcher does. Since 2026-11-28 a row whose account sets its
models (`models_follow_account`, only `agy`) reads the frozen release's list plus each
model and tier of the group's current list (`listed_catalog`, which the roster shares): a
campaign round pinned to agy 1.5.5 had run Carbon, but the 2026-11-17 regroup kept the
other sign-in's 1.5.5 list, which lacked it. `codex`, `claude-code` and `muse` still
read only the frozen release's list. A group with no list yet is refused as being
listed on the main VM. A failed list, or a sign-in whose own listing was refused
(`credential_unusable`), is refused with its reason. Either refusal names the sign-in
`credential '<label>'` since 2026-11-12, as an API key is listed the same way, and the
round panels hold their start until the list is stored (`okf/architectures/campaigns.md`).
Since 2026-11-17 admission queues no listing. On every lane, a sign-in whose secret the
user replaced is admitted against its group's current list until the listing the
replacement queued is stored. Before 2026-11-17 the replacement dropped the sign-in's
lists, and admission refused it as being listed. Since 2026-11-09 a run
names its reasoning level: on every lane and credential, a CLI that lists its own levels
(Claude Code among them) or a model listed with tiers is refused without one
(`_refuse_a_tiered_model_without_effort`, and `_refuse_a_gateway_tier_without_effort` on
a gateway route whose CLI can pass one), so nothing new is left to a CLI's default. A direct
OpenRouter target cannot carry a tier-bound level, so a CLI that could take a tier its model lists
is refused there and launches through the gateway instead (`_direct_target_without_effort`, read
from the catalog that route already fetches with the user's key). A
tier-bound CLI with a model listing no tiers, a CLI with no level option, or a route that
cannot pass a level has nothing to choose and runs as before; so does an option named
`thinking` (Pi, Cline), which this rule does not cover. A judge follows its own rule below. Every launch goes through
this, `ge-ingest job-submit` (which names one with `--reasoning-effort`) and a Run again of
an earlier default configuration included; a retry
of a launched run keeps its stored configuration. One launch skips it: a fill of a round
recorded at the default sets `keeps_default_effort` (since 2026-11-11), so it sends no level and
its trials keep that round's `provider_default` request. A round completion plan sets it,
so Complete this round and Convert to Campaign do, and a join to a campaign locked with no level
gets it from the lock (`_kept_default` in `campaigns.py`). The launch field is honoured on any
`POST /run-groups`; a level named beside it is refused
(`_refuse_a_level_beside_a_kept_default`). Run again re-posts a group's stored run, so a group
that filled a default round keeps the default; a group stored before the field is refused. Launch options fit one model, so a
job of several agy bases is refused with the way out of naming each tier in its
slug. Any other launch of several agents or models that needs a level is told to split
into one agent and one model per job (`_how_to_name_a_level`), and the launcher says the
same for an order of several targets (`launchOptionRefusal`). A direct OpenRouter order
of several targets is told to go through the gateway, one target per job, and the launcher
sends a tier-bound CLI on a direct OpenRouter target to the gateway the same way.
The launcher's effort control offers no "model default" and picks no tier for the
user, since every catalog-bound effort option is `required`; an earlier run's tier-suffixed agy slug
still admits through its base. A catalog-bound context-window option (`grok-build`
`context_window` -> `context_windows`, 2026-11-19) stays optional (`required: false`): when the
picked model lists `context_windows` on a native route, the launcher renders a `<select>` whose
default label reads `model default (<size>)` from `model.contextLength` and whose options display
compact `k` labels (`256k`, `500k`) over whole-token integer wire values; models with empty
`context_windows` hide the control.

The launcher's effort control and its launch gate read the picked model's row through one lookup
(`pickedCatalogModel`, 2026-11-11). It takes the row the pick carried, then the own-key route's
catalog for the target's credential, which holds that key's live listing. Only then does it fall
back to the gateway page or the native catalog. Before, the gate read only the gateway page, and
the roster sends that page cut short, so an own-key OpenRouter model past it was offered an effort
and then refused it ("Launch options apply to the native route only."). With no row in hand on a
gateway route, the gate refuses only an option that no gateway takes (empty `gatewayProviders`)
and leaves every other option, and its tier, to admission. A model id's prefix does not name its
provider: the platform page lists OpenRouter rows by bare id (`aion-labs/aion-2.0`). With a row,
the gate refuses an option the row's provider cannot take, by name ("claude-code cannot set
reasoning effort on this route."). This holds on every lane: the gate runs before the lane is chosen.

Every judge runs at a level (principal, 2026-11-10: "Every judge has a level"). Each judge
row names the selector carrying it (`ModelProvider.judge_effort_env`): `CODEX_MODEL_EFFORT`,
`AGY_MODEL_EFFORT` and `CLAUDE_CODE_MODEL_EFFORT` (passed as `claude --effort`) for the CLI
judges, and `REWARDKIT_JUDGE_EFFORT` for every routed (LiteLLM) judge, which the pinned
RewardKit applies over the rubric's `reasoning_effort` (harbor-patches #84). A self-hosted
endpoint (`AccessMode.USER_ENDPOINT`) takes none: its frozen reasoning is its level and the
gateway drops a sent one ([self-hosted-model-relay](self-hosted-model-relay.md)). A job whose judge
names no level gets `medium` where that judge takes it. `with_default_judge_effort` adds it in
`submit_task_job`, which a launch, round fill, Run again, retry, campaign and `ge-ingest
job-submit` all pass through, and in a regrade that picks a new judge. Every gate rung fills it
too (`enqueue_gate_run_idempotent`; a draft gate fills it before comparing a repeat with its
active quality check), as does the local gate behind `se task validate` and `se push --trust`.
"Add a judge" checks its judge with the level filled, since each grading it queues runs with
it. A regrade that inherits its judge keeps the rows it stored. A judge whose levels lack `medium` runs at its only level
when it has one (an agy slug that names its own tier), else is left as it was. A judge's levels
are its model's own where the catalog lists them, else its row's (`judge_effort_values`), and
`/judges/models` serves a model only the levels its row's selector admits (DeepSeek's catalog
lists `max`). LiteLLM's `max` is never offered, since the pinned LiteLLM runs it as `xhigh`. The launcher shows a judge effort on every judge that takes
a level, from what `/judges/models` serves: `effort_selector`, `effort_values` for a model that
lists no levels of its own (`judge_unlisted_levels`, empty on agy, whose slugs carry their tier)
and `default_effort`. It starts at `default_effort` (`medium`), else the model's default, and has
no unset choice. `useJudgeSetup` returns the level the control shows, and a picked level that a
catalog refresh removes still refuses the launch and stays shown, disabled, as `(no longer
offered)`. A run records its judge's level
as `judge.effort` in its evaluation config. Runs from before this keep `provider_default`:
nothing was backfilled, and the round digest leaves the judge out, so no configuration splits.
A launch that names no judge level is never refused for it: the request check lets an agy judge
name none too, and `build_job_env` refuses a tiered slug only if submit left it unfilled. A launch naming a level its judge
does not take is refused by the selector check, and the `job_env` CHECK and trigger refuse
the stored row (migration `9b4e7f2a1c63`). An agy judge takes a base with one of agy's tiers in
`AGY_MODEL_EFFORT`, or a suffixed slug with its own, in the selector, `job_env` and
the `enforce_job_env_complete_mapping` trigger (migration `2c7d9e1f3a5b`). The local gate
(`se task validate`, `se push --trust`) takes the same effort as `--judge-effort`, sent under
the judge's own selector (`effort_selector`) and checked by the same rule; a judge with no
effort selector refuses it, and both commands list the registry's judges. Other rows enumerate
with `enumeration_credential`'s pick. When the launching credential's
kind cannot enumerate the row and that pick is another
credential, admission re-enumerates with the launching credential instead
(`borrowed_catalog`, 2026-09-30). When that pick is a sibling key
whose catalog is unavailable for any reason (`rejected_elsewhere`), it
re-enumerates with the launching credential itself (PR 391 r3) and rechecks
that credential's health after the fetch (`selected_account_catalog`). Before, only a
401-style refusal triggered this, so an Anthropic organization key's 400 refused
subscription launches. The launcher's judge picker shows its picked judge
credential's stored rows for the same reason, read through Zero, or asks
`/judges/models` with `credential_id` when Zero has no whole catalog (STA-1920 P3). That
listing gates launch while it loads or fails, like the unscoped one.
`useJudgeCatalog` holds each cold REST read for up to one second until the live stream reports
ready for `credentials`, `endpoints` and `platform_models` (`useLeaderboardRestEnabled`),
keeping `catchUp: true` so changes committed before `ready` still re-read. While a cold
plain or picked listing has no data and no error (or while a plain retry is fetching),
`useJudgeSetup` reports `judgeCatalogLoading` and refuses launch. `model_effort` stays for one release as an alias for
`agent_options[<the row's effort kwarg>]`; the two disagreeing is refused.
Admitted values are written to `harbor_job_config.agents[].kwargs`, so they
enter the run-group cohort fingerprint. Both request digests hash one
canonical intent (`_canonical_run_intent`): the single harness comes from
`agents` or the sole exact target, option values are normalised by the same
`spelled_scalar` rule admission uses (`"12"` and `12`, `"false"` and `false`
hash alike; `" false "` and `"--5"` stay strings, never raise; independent of
which Harbor agents are importable), a generic effort option folds back into the
PR 384 `model_effort` digest key on native routes; gateway effort stays in
`agent_options` so stored intent remains replayable. Empty `agent_options` / absent
`model_effort` stay absent, so a replay in either syntax returns the original
group and pre-existing groups still match. `sandbox.disk_gb` (ticket 415)
sets the gcpbatch boot disk's floor per launch on jobs and run groups (a task
needing more raises it, since 2026-11-14; see two-vm-gcp-batch.md); the lane
registry row (`sizes_boot_disk`) says which lanes accept it, the value is
stored as `sandbox_disk_gib`, retries and regrades copy it, the comparison
fingerprint names it only when set, and a null is dropped from the request
digest, so historical groups and replays are unchanged. The task and draft pages
send it only while the lane it was typed for is picked
(`useRunSetupController`, `web/src/components/run-setup.tsx`).

Layer 3 (web): `LaunchOptionControls` renders one control per roster
`launch_options` row for a target (`RunTargetSelection.options`): enum and
bool as a select with the default first (a `required` option shows a disabled `select <name>` prompt instead, except when `reasoning_effort` has one offered level that the model ID ends with as `-<level>` and the editable target already holds that derived value),
int as a number input, str as text. `withFixedLaunchOptions` (`web/src/lib/launch-options.ts`) fills that unset fixed effort from `freshPickedModel` during `carryLaunchOptions` (not refilling a same-identity refresh drop), `targetFor`, `targetForByokRoute` (preferring an explicit fresh listing item when passed), and `targetsOnListedModels` (when unlocked), leaving stale, explicit, folded unrelated single-choice, optional, and `keepsDefaultEffort` targets unchanged. On a gateway route, only options whose
`gateway_providers` includes the model's provider are shown, with the intersection
of the harness's choices and the model's efforts. An unsupported harness displays
an explanation when the model offers effort. Self-hosted picks allow “Harness default”.
If a refresh removes the selected level, the user can clear or replace it.
`launchOptionRefusal` refuses an unset required effort unless the target keeps the default.
Native catalog-bound controls remain
hidden until the picked model lists a vocabulary (a
live-search pick beyond the embedded page keeps its tiers on the option, so
the bound control still renders). A rebuilt target carries its options across
credential changes in both the launcher and the workbench (`carryLaunchOptions`);
a model or route change resets gateway effort. A live-search pick retains its
catalog metadata beyond the embedded page; admission reads the full catalog. `launchOptionRefusal`
mirrors the server before launch: undeclared name, unsupported gateway option, declared
enum choice, whole-number int, boolean bool, and a bound value the picked
model does not offer. The same component sits in `AgentSelector` and the task
workbench's `EmptyRun`; the request carries `agentOptions` -> `agent_options`
on jobs and run groups, on the single-agent form and on a single exact target
alike (an OpenRouter-routed harness submits as one exact target; a
multi-target order with options is refused before launch). No
harness-specific code remains in the web launcher. `EmptyRun` is its own scroll container (`min-h-0
flex-1 overflow-y-auto`, `place-content-center-safe`) inside the workbench's
clipped run column, so the whole set-up panel down to Run stays reachable (487).

## Retry-policy registry (ticket 182)

`ge_core.retry_policy.RETRY_POLICY_REGISTRY` is the single declarative table
naming which `failure_reason`s are retryable, at which stage, and whether
retry is automatic; both `run_group_retries.py` and the worker's
terminalization derive their behavior from this one row set (principal
intuition 9 -- no parallel copy). `capacity_unavailable` is registered for
the agent and grader stages; the earlier five reasons remain agent-only.
`task_image_build_setup_failed` is also registered for agent and grader stages,
using the existing `SANDBOX_STARTUP_LOSS` classification. Builder creation and
bootstrap failures enter the same bounded retry path; contributor recipe failures
do not become retryable. This adds no credential substitution or budget authority.
`grader_lowered_limit_failure` (grader stage, `CAPACITY_UNAVAILABLE`, automatic, since
2026-11-01) is a GCP Batch grader under limits lowered to its measured peak that was killed
out of memory, timed out, or could not be watched: its grade is dropped and the retained
output regrades at the declaration (`two-vm-gcp-batch.md`).
`artifact_collection_failed` (agent stage, `PLATFORM_FAILURE`, operator retry only, since
2026-12-02, STA-170) is a GCP Batch agent phase whose artifact copy failed, such as on a full
boot disk; the user still pays for it (`metering/payer.py` `USER_PAID_REASONS`). Ingest
also stores it as a trial's attempt failure, on every lane, when the trial's copy
failed, it has no reward, and no earlier check recorded a cause (`run-outcome-classification.md`).
Such a trial is not `regradable_trial`, so the group's Retry failed reruns it and Regrade
skips it.
`provider_unavailable` (agent stage, `TRANSIENT_PROVIDER_5XX`, automatic, since 2026-11-10)
is a model provider's 5xx, overload or dropped stream that ended the agent's run, named from
Harbor's transient API error types (`run-outcome-classification.md`). Rate limits stay out,
since in production they were mostly quotas that reset hours later.

- **A saved trial can contain work worth keeping.** A packed job may contain another
  slot's success (388 of 6,422 GCP Batch jobs in Oct-Nov 2026 backed multiple slots).
  `schedule_automatic_run_group_retries` keeps the original trial and refuses automatic
  replacement unless the source backed exactly one execution and a retry rule applies.
  A replacement preserves the original trial in the slot's history. Retry count, spending
  limits, cancellation and credential checks apply across lanes.
  - The `after_trial` rule covers `provider_unavailable`. An xAI 525 on 2026-11-09
    left four one-slot runs with trials that would otherwise have stopped. A single-step
    Docker run classifies no agent record. A multi-step Docker run can match this rule
    through `classify_step_failures`. Quota, credit and sign-in failures stay manual.
  - The `empty_setup_exception` rule covers an agent-stage `task_image_build_setup_failed`
    with exactly one `TaskImageBuildSetupError` trial whose grade status is unscored
    (`grade_status_unscored`). Environment setup must have started. Any agent setup, execution,
    result, step record, verifier work, reward, gateway request, token usage or model cost
    prevents this exception. It excludes grading replacements. Dockerfile failures retain their
    separate classification.
    This changes new retry decisions only. Previously refused attempts stay settled.

- **A decision a lock skipped is reported, never dropped.** A batch over every due source takes
  each source's run group, current-execution rows and own row with `skip_locked`. A source any of
  them skipped comes back in `AutomaticRetryBatchResult.held` and stays undecided. A call that
  names its sources, as a job's `finish` does, waits for those locks instead, so its `held` is
  empty. Its wait has a 2 s `lock_timeout`, after which the call fails and its caller retries it
  (`temporal-orchestration.md`). A slot whose decision is already recorded no longer counts toward
  a source's completeness (since 2026-11-18), so a packed job with one decided slot gets its other
  slots decided, not held. A source left with no undecided slot, because another call decided it
  while this one waited, is not among the call's decided `sources`. The call reports it in
  `decided_elsewhere`, with every other candidate that stopped being due before the call reached
  it. The startup drain counts those as progress, so a batch made only of them does not end the
  drain. The startup drain skips held
  sources while deciding later eligible sources, then names the held ones, a batch's source limit
  at a time, in calls that wait for their locks. After such a call times out, a skip-locked batch
  decides the held sources whose locks freed. The deployment orphan reconcile recovers a failed job with an undecided retry if
  its workflow ended before `finish` could decide it.

- **Terminalization narrows, never widens.** A runner reports
  `failure_retryable`; the worker's `_record_terminal_failure` ANDs that
  with the registry's decision for `(failure_reason, failure_stage)`, so an
  unregistered reason stays non-retryable even if a runner claims otherwise,
  and a registered reason a runner explicitly narrows to `False` stays
  non-retryable.
- **An automatic grader-stage retry regrades, not re-runs.** When the automatic
  scheduler replaces a failed slot whose stage is `grader` and which carries a
  `retained_output_ref` (a durable CAS digest of the agent phase's output),
  `create_run_group_attempt_replacement` builds an agent-less replacement
  (`source_jobs` pointing at that digest) instead of cloning the agent config. The
  GCP Batch adapter's `submit()` detects the marker and starts the replacement
  handle already in the grader phase. An operator's Retry failed of the same slot
  reruns the agent, and an operator's Regrade grades it again (2026-10-07, below).
  On Docker, GKE and GCP Batch, a later automatic regrade without an original trial
  requires the original's matching CAS output and a registered pre-start grader
  failure or a verified source-agent outcome; other no-trial sources, including
  unverified `batch_job_failed`, are withheld.
- **A retained trial whose agent did not fail is regradable** (`POST /trials/{trial_id}/retry-grading`,
  principal 2026-09-15). Its gates are evidence and concurrency: every agent
  run must have recorded a result (each step's for a multi-step trial,
  `regrade_policy.agent_outputs_recorded`), its source must be an ordinary Harbor
  run whose evidence is still reachable, Harbor must be able to regrade the
  chosen task version from the trial's record (`harbor_regrade_refusal`: the same
  ordered steps; since 2026-10-18 a missing container state record is no refusal,
  as below), and no replacement may be queued or running
  (`grading_replacement_is_active`; a finished one, however it ended, is history).
  On Docker direct, legacy GKE and GCP Batch, a root with a recorded agent failure is refused on
  trial and group actions and rerun by round completion. A source-only CAS replacement
  without a verified source-agent outcome or an unambiguous retained source trial is
  withheld from operator and automatic regrades, except the pre-start automatic retry
  above; ingest stores an errored grade with its reason when the source check refuses.
  A zero-counter source is verified only by its job's answered gateway calls on a job
  that ran exactly one trial and was not planned for more, with every agent output
  recorded and every execution finished; a grader exception then counts as grading only,
  and a multi-trial job's shared calls prove nothing. Nor do the calls of a job whose
  judge rides the agent's own gateway (`JobGatewayRoute.judge_model` matching a
  self-hosted or CheaperInference judge route, with or without litellm's `openai/`
  wrapper): its usage mixes the judge's traffic, so the job is left out of the count. A
  route submitted since STA-101 keeps the judge's calls on a key of their own, but is
  left out all the same.
  An unknown provenance record and a legacy row with no record both use the existing
  source-evidence path. Unattested source trials on that path are tracked in #2472.
  On that path a GCP Batch source-only grade that scores is stored errored unless its
  retained agent trial's `result.json` was read and its `lock.json` names the source
  job's own task digest (#2524), so a source job with no task is errored too; the grader
  may still run another version of the task. Ingest applies this check to every such
  grade it reads from a Batch phase tree (`_TrialEvidence.batch_tree`), so an agent
  `result.json` whose read fails, or that is not JSON, also stores the errored grade.
  A grade with a verified (`succeeded`) source record skips this check, since the request
  already verified that source from its attested trial or by reading the answer and lock
  (`retained_agent_provenance`), so a later failed read does not withhold it. When the
  source job ran a package's own `start.sh` (`harbor_job_config["start_sh"]` is not
  `None`), both `retained_agent_provenance` and ingest's fallback lock check
  (`_regrade_source_failure`) compare the agent `lock.json` against the expected digest
  rebuilt in memory from the pinned `Task.archive_digest` (`bundles.restored_package_digest`
  via `regrade.expected_source_task_digest`, STA-1727): the stored archive must match
  `Task.digest`, `harbor_job_config["tasks"]` must hold one reference resolving to
  `Task.archive_digest`, `team/launcher/start.sh` must exist as a file, `team/launcher/task/`
  overrides must not collide with base files or directories or sit under a non-directory
  `team/launcher/task`, `authored_package_task` strips package stamps, and
  `start_sh._write_members` applies `start_sh.members` in its saved key order.
  Concurrent reads on one event loop share an active rebuild for the same storage
  instance, task digest and frozen package inputs. Cancelling a waiter leaves that
  rebuild running. A retry request reuses the digest across its slots and checks
  each job’s retained output separately. Ingest
  computes that `start_sh` digest before taking `FOR NO KEY UPDATE` on `job_submissions`
  (`with_for_update(key_share=True)`, stored in `_SourceTaskSnapshot`) and re-reads the
  source's relevant copy inputs (`JobSubmission.task_id`, `Task.digest`, and
  `PackageCopySpec` from `Task.archive_digest`, `harbor_job_config["tasks"]`, and
  `harbor_job_config["start_sh"]` including ordered `members`) under lock and in
  post-commit `_recheck_replacement`, refusing any mismatch (including
  package-to-ordinary or ordinary-to-package) with no storage read under lock; ordinary
  jobs keep their fresh database read of `Task.digest`. Run-group retries include
  `PackageCopySpec` in `_SourceProvenanceState` so a change between prefetch and retry
  lock raises `SourceChangedDuringRead`; a launcher that changed the task tree further,
  or any absent, mismatched, or malformed input, stays `unknown`. For this
  check, ingest reads the agent `lock.json` only for a job it applies to
  (`_checks_agent_lock`, before the tree read), so this read cannot fail the ingest of a
  verified grade or of a job that is not a source-only regrade. A local corpus import
  (`ingest_job`) asks the same of the job an earlier ingest wrote under its Harbor id, and a
  submission the import creates names no source agent. The gate covers no other lock read:
  the Batch phase check (`_trial_reason`) treats an agent lock it cannot read as a
  task-digest mismatch, and a storage error reading a trial's own `lock.json` fails the
  ingest, which retries. Ingest finds the retained agent trial under the source job's id, the
  layout of the agent digest a regrade-only job mounts (`regrade_source_job_id`). A
  missing `lock.json`, or one that is not JSON or holds no `task` object, also stores
  the errored grade; any other read failure fails the ingest, which retries.
  Payload and resolved-source refusals use the same mapping in `regrade_policy.py`.
  If an ordinary source trial is later reclassified as an agent failure, that root
  refuses further regrades and its queued replacement grades are errored, even when a
  replacement recorded an earlier successful source outcome. The backfill that stores
  that failure (`fail_stored_attempt`) also errors, in the same write, the scored
  grades of replacements already graded from that trial, and of the replacements
  graded from those (#2524); a replacement whose provenance names no trial is included
  only when its source job ran one trial, as ingest reads it. The walk passes through a
  replacement whatever its rewards and stores the source's failure on one not yet
  failed, as its ingest would, so a scored retry of an all-errored retry is errored too;
  one already failed with no score keeps its own failure, which its replacements take
  when it is an agent failure, as their ingest reads it first (#2563). A replacement
  whose job has a provenance decision is failed only by the agent trial that decision
  verified (or a grader trial linked to it), as ingest reads it, never by a failure
  stored on the trial it retried. Without a decision, the source job is read directly
  only for a job with no `retry_of_trial_id` or a retry written over the trial it
  retried. A trial stored with no
  job is no job's source, so only its own retries are included. The backfill report
  and CLI list these replacement trials (`replacement: <id>`), and a `--dry-run` lists
  the same ones without writing, walking through each trial it would fail earlier in
  the run as apply does. `--include-stored-failures` also walks from trials an earlier
  pass already failed on the agent and fails only what that walk yields, skipping a
  trial the graded-timeout rescore gives its grade back to.
  This also applies to a source-only CAS replacement when its verified source trial
  or a stored grader trial linked to it has an agent failure; an absent trial alone
  does not undo the verified outcome.
  Nested replacements follow their trial lineage to that source-only root and check its
  original agent, including when an already queued grade is ingested.
  The run-group count checks a retained CAS replacement trial under the same rule as
  its direct retry, so a refused trial is not offered in the count.
  A completed agent timeout or refusal whose reward Harbor counts stays regradable.
  A new grading replacement stores the source-agent outcome and source trial id once,
  and later replacements copy that record. Docker and GKE require an attested source
  trial to record a verified outcome; current platform Docker trials lack that
  attestation. GCP Batch can also use a uniquely bound, attested agent-phase CAS result
  when no source trial was ingested. Operator and automatic group retries read that
  Batch evidence before their retry locks, closing the session after the row reads so no
  transaction is open while storage answers, then refuse it if the source reference or
  task changed before the locked decision, or what the tree read checks in the handle:
  its provider column, whether it parses as a GCP Batch handle (`parse_batch_handle`,
  where a JSON `provider` other than unset or `gcpbatch`, malformed values included,
  reads as another provider's handle), and the fields in `batch_evidence.ATTESTED_HANDLE_FIELDS` (job, regrade source, and
  agent phase state, status and output digest) (#2485). The runner's other rewrites of a
  finished handle (terminal status, released holds) keep the checked outcome. A handle
  change after the locked check cannot change what is graded: the replacement's
  `source_jobs` path is the checked reference, and the Batch launch reads that path
  (`_foreign_regrade_reference`), never the source's handle. An operator Regrade
  prefetches that evidence only for the sources its max_replacements slot budget keeps,
  in the replacement loop's order. The budget read and the locked loop build their
  candidate rows from the same query builder (`_current_slot_candidates`); only the loop
  adds its row lock. That budget is the caller's existing replacement limit, not a
  separate cap. A source whose read shows its agent failed is refused under the lock and
  spends no slot, so the budget read counts no slot for it either. The budget read moves
  on to the next source and repeats until the limit fills or no candidate is left, all
  before the retry lock (`_operator_source_snapshots`). A Batch source still outside
  that read stays outside it when an earlier source is refused under the lock for
  another reason, because reading the tree then would hold the retry lock. Its runs
  count under `replacement_limit`, which the runs table shows as over the replacement
  limit. The runs table always asks for the highest limit, and the budget read takes
  sources in slot order (task, target, sample), so a later press reads the source once
  the sources ahead of it no longer fill the limit. A source the limit already excludes
  when the loop reaches it is skipped before any trial lookup. Which of those Batch
  sources kept a trial is read in one query under the retry lock, when the first of them
  still has a slot, and that query also covers later ones the limit then skips. A source
  graded from its trial follows the unspent slot budget, so that refusal does not block
  it. Unknown outcomes use the existing source check; there is no backfill.
  Source-specific zero-counter evidence is tracked in #2436.
  If a GCP Batch source's retained evidence is temporarily unreachable, or the source's
  stored identity changes while that evidence is read, the automatic scheduler leaves
  that source undecided and logs `automatic retry deferred` with its id and cause, while
  committing healthy sources from any lane. A source with no pre-read evidence is still
  refused.
  The startup drain skips the unavailable source until other due work is drained, then
  retries it with failure backoff; a named finish fails retryably so Temporal retries it.
  An operator Regrade fails the request with 503, with no partial replacement, when that
  evidence is unreachable; when the source's identity changed during the read it skips
  that source with the reason `retained source agent outcome is unavailable` and stores
  no decision, so the next press reads it afresh.
  Since 2026-10-27 a record Harbor has refused with `RegradeError` is refused for that
  version, with Harbor's message: the same record and version can only be refused again.
  Since 2026-10-28 that holds only while the Harbor that recorded the refusal is the one
  running (`regrade_policy.recorded_regrade_refusal`, against `running_harbor_commit`).
  Ingest stamps each platform run's records with a Harbor commit (`_ge_harbor_commit`):
  the grading VM's own report on GCP Batch, the ingesting worker's install on the docker
  and gke lanes (an ingest after a worker redeploy stamps the new one), and none on a CLI
  import. A refusal under another commit, or
  one ingested before the stamp, is offered again. That is how the 56 model.patch records
  `d74ee938` refused, which `8b4b2d46` accepts, become regradable.
  The verdict sits on the trial itself on GCP Batch (its grader phase is that regrade)
  and on the regrade's own trial on worker-local lanes; `regrade.regrade_refusals` finds
  the second through `retry_of_trial_id`, and `regrade.recorded_version_refusal` reads
  both inside `regrade.task_toml_regrade_reasons`. So the version choices, the submit
  admission and a round's regrade plan all apply it, and the run-group panel's count
  reads it for every slot that kept a trial, with no bundle read. `regrade_task_choices`
  reads every version's bundle after its queries, and the trial detail route
  (`GET /trials/{trial_id}`) passes `before_io=session.close` so the pooled connection is
  released across those reads. The route works out `grading_retryable`, the `grading_retry_*`
  fields, `grading_source_judge`, `grading_task_versions` and `latest_version_rerun` only for
  the trial's submitter, and `?grading_actions=false` leaves them, and these reads, out
  (2026-12-25, STA-1602). The web app's own trial read sends it; Retry grading and the Grades
  panel's regrade lookup ask without it. Other versions stay
  open, since only Harbor can judge their declared inputs. A record nothing has refused
  is still asked of Harbor once. Before this, seven Gemini trials whose agent never ran
  each booted a grader VM that Harbor refused.
  Since 2026-10-31 a counted regrade from the trial page grades against the latest
  version of the trial's task (same org and name) the user may run, whatever the request
  names (`regrade.latest_regrade_choice`), so a version a View grant only reads is never
  picked and its verifier never gets the user's key: the trials route passes it no version, and the
  trial page names the latest and offers no other. A latest version Harbor cannot
  regrade refuses the regrade, with no fallback to an older one. A run group's Regrade
  instead names the version it grades, as below (2026-11-27: Use latest version reran agents whose
  output only needed a regrade), and an added grade may name `task_id`, a version the user may run, staying on the trial's own without it. A version whose
  ordered step names differ from the recorded trial's is refused, since Harbor
  replays the same steps. Another version is admitted on the source's lane exactly
  as a fresh run of it would be (the trials route and the group Regrade both pass
  `sandbox.version_admission`, which calls `resolve_sandbox`, to `retry_grading_job` as
  `admit_version`), so its own images and approved bases apply. On the same lane its
  admission also sets the grader machine (project, region, machine type, provisioning,
  disk and GPUs) in place of the source's, so a fix that gives its grader a GPU gets one
  (2026-11-27). When missing images are the sole obstacle on Docker or GCP Batch,
  `version_admission` can plan an image publish for any user's regrade. A trial regrade
  starts or joins that workflow after the spending ceiling and prepaid checks pass. A retry, same-version
  regrade or run-group replacement does not copy the source's
  images: it keeps every valid digest the source froze, whether or not
  the stored index names it, and resolves the rest through the version's own bindings
  (`jobs.replacement_images`, 2026-10-30), so a later inspector fix reaches it. A regrade against another version or lane takes its admission's images.
  So does every regrade of a `start.sh` run that was graded in place, on its own version too, since that launch
  froze none (STA-1597). `retry_grading_job` reads `start_sh` from the job whose output it grades, because a regrade's own
  config no longer has it. A task that admission refuses is a 409 on the press, before a grader machine starts.
  A run-group slot's regrade names its `task_id` (`_trial_regrade_job`): in a custom
  benchmark's group the newest benchmark member of the root task's `org/name` the run's
  owner may run, when that is newer than the root's version; otherwise, and in a Library
  dataset's or a comparison's group, the root's own version (`_regrade_versions`). That
  rule covers slots that kept a trial: a GCP Batch slot whose job failed at grading and
  kept its output but no trial regrades on the slot's own version in every group
  (`_build_frozen_grading_replacement` on the slot's `task_id`). This replacement
  keeps the source agent job ID and the retained output path. It drops `start_sh`,
  `agents` and `n_attempts` from its copy of the job config.
  The group row's Regrade
  line says "on the newest version" only when the retry state's `regrade_on_newest` is
  true (`_grades_newest_members`): each slot Regrade offers grades the same version
  as the newest member of its `org/name` in the group's benchmark, whoever may run that
  member; a Library dataset's group, a task that left the benchmark, and no offered slot
  make it false. The versions are the ones `_withheld_regrades` reads for the slots it
  offers (`_RegradeEvidence.version`), so a slot with no trial is judged on its own
  task's version. The
  execution's foreign keys pin `(slot_id, group_id, task_id)` to the slot and `job_id`
  alone to its job (migration `b4d81f3c6e27` dropped the `(job_id, task_id)` pin,
  2026-11-27), so a regrade on a newer version is the slot's next attempt, its execution
  keeping the slot's `task_id`. Cancel, Pause, concurrency, spend, progress, settlement
  and automatic retry cover it as they cover any replacement, and a replay returns it
  as the slot's replacement. Scoring credits the slot through the regraded trial's
  lineage (`retry_of_trial_id`), whose summary triggers already ask for the slot's
  group. `active_task_job` ignores a job that backs a run-group execution, and each
  regrade is registered on its slot before the next, so one press regrades two slots of
  one task onto the same newer version. The migration's downgrade fails once a slot
  holds a newer version's regrade. A benchmark round plans a regrade only for a trial on the latest
  version the user may run and re-runs the others, since a regrade elsewhere could
  never fill that round. It plans a
  multi-step trial as a regrade when every step's agent recorded a result
  (`round_completion._regradable` reads `step_results`, `agent_outputs_recorded`),
  and the run-group Regrade offers a job graded in place when it kept its trial
  (2026-10-15). Both apply Harbor's rule to the trial's own version first
  (`regrade.stored_task_toml`, read once per bundle, then
  `regrade.task_toml_regrade_reasons`), so a trial whose steps differ from the
  version is rerun by the round and offered only Retry by the panel. A trial's evidence is complete only when each container state
  folder its result names holds its `manifest.json` (`recorded_trial_complete`). The
  trial page names the grading version whenever the task has several. The digest no longer has to
  match: Harbor matches a recorded trial to a task by name, steps and artifact
  coverage. Ingest files the regraded trial under the version it was graded
  against. The trial page lists the versions (`grading_task_versions`) and shows
  a version select when more than one can grade the trial. This applies on every
  lane with grader-only regrade (docker and the worker-local lanes, gcpbatch). Since
  2026-11-12 (Harbor fork `6eec8148`) Harbor's regrade keeps a reward a sidecar collected
  and the trial restored into `/logs/verifier` only when that trial's artifact manifest rows
  carry `provenance`, which Harbor writes from that pin on. Regrading such a task's trial
  collected earlier (textarena, erpnext-tasks, gitlab-tasks) loses the reward, as it did at
  the previous pin and does on upstream 0.25. A
  worker-local trial's recorded evidence is complete when its config, result and
  every unit's `agent/` and artifacts manifest exist (each `steps/<name>/` for a
  multi-step trial, `regrade_policy.recorded_trial_complete`). Since 2026-10-15 a
  worker-local regrade reads only the tree the run shipped to the bucket
  (`LOCAL_SHIP_PHASE`), never a folder on any host's disk: submit takes the trial's
  digest from the shipped tree's manifest under the same entry, byte and manifest
  bounds the worker's rehash applies (`_shipped_trial_digest`), reading each link by
  its text as the rehash does (`fingerprint_entries`), and the worker re-hashes the
  rebuilt folder against it before running. A run whose ship never
  landed (a workspace holding a link, which the bucket's layered store refuses, or
  a failed upload) is refused as "retained agent outputs are unavailable" until
  `docker-output-backfill` ships it; a digest the worker retained does not stand in
  for the tree. This affects the docker and gke lanes. Since 2026-10-15 a trial whose task
  grades any step in shared mode, inside the agent's container, also keeps a
  container state record before each verifier (Harbor
  `harbor.trial.container_state`): `state/` for a single-step trial,
  `steps/<name>/state/` per step, each a `manifest.json` plus `files/`, listed in
  the result as `container_state`. It holds what the container's root filesystem
  gained, changed and lost since the previous record, leaving out every mount point,
  `/logs`, `/tmp`, `/var/tmp`, `/root` and `/home/*` (where Harbor's agents keep their
  sign-ins and settings); a system account's home such as `/var/www` is recorded. A
  regrade
  starts the task's agent environment, replays the records in order and runs that
  verifier there. Trials recorded before then have no record: since 2026-10-18
  (principal: remove the refusal; harbor-patches #37) Harbor keeps a shared step's
  recorded verdict and verifier files instead (`carried_verdict_units`, marked
  `carried_verdict` on the step result), and runs one with no recorded verdict in a
  fresh container. Separate steps regrade as usual, so trial 9936ea3f (ge-x632 v4)
  carries its seven reviewer checks and regrades its validator. This applies on every lane. What went wrong last time is
  reported on the trial's `attempt_failure`, not used as a gate. The request
  may name a `judge_credential_id` and reviewed `env` selectors; selectors go
  through the same `build_job_env` rule a submission uses; a request that
  names `REWARDKIT_JUDGE` is the whole judge selection and replaces the
  source's judge rows (so a picked default model clears a refused pinned one),
  a CLI judge is refused a credential from another provider by its registry
  row, a judge credential of a run-only provider is refused (`assert_usable_for_run`,
  judge role): Cursor, Meta and xAI always, Google whenever the effective env (the
  request's, or the one inherited) names a judge selector and accepted when it names none, a
  credential-required judge with no credential is refused before enqueue. A run of a
  package's `start.sh` can hold its judge in its rows, in `start_sh.env`, or its name in the
  rows and its model and effort in `start_sh.env`. `start_sh_judge_env` puts the rows over the
  reviewed selection among those plain values, for `judge_selectors_for_jobs` and for a
  regrade. A regrade of a run with no judge credential takes, as the source's
  judge credential, the one saved login its `JUDGE_ENV_*` names picked
  (`start_sh_judge_login`; none when they pick two). A judge the request leaves unchanged keeps only what it grades with
  (`_regrade_source_judge_route`, 2026-10-10): a source judge on the gateway
  (`judge_model` set) gets a judge-only copy of its frozen judge fields, and only
  that alias is re-admitted, on the gateway the deployment runs now; a judge
  credential, or a self-hosted agent graded by any other judge, gets no route, so a
  stale or unloaded agent model never refuses or loads for a regrade; a hosted
  platform route with no judge credential is still cloned whole, since its env
  then reaches the verifier. A switched judge gets a route rebuilt for it (ticket 445, below). The
  lane is the source's unless the request names `environment` (2026-10-18, principal:
  "the choice to run on gcp or local"); another lane is admitted exactly as a fresh
  run's (`admit_version`, `resolve_sandbox`), refused by the deployment's lane list or
  `regrade_lane_refusal`, and takes that admission's sandbox placement. The web
  retry control offers the lanes a launch offers, defaulting to the run's own. Every
  run's trials live in the one CAS bucket under the job that archived them
  (`source_output_tree`: a worker-local run's shipped tree, else its `cas:` retained
  output ref), so either lane can grade either lane's run. The run-group and round
  regrades keep the slot's lane, since a slot is one lane's run. A worker-local
  target has `prepare_grading_retry` rebuild the one trial from
  that tree (`LOCAL_SHIP_PHASE`, 457; `_shipped_trial_dir`,
  `trial_subtree`), whether or not its folder is still on disk, and rehash it
  under the same evidence check; a trial name that is not one path segment is
  refused ("retained trial path leaves its source job"); a Batch target builds the same agent-less `cas:`
  `source_jobs` config the run-group grader retry builds, naming the source's tree; a lane the registry does not list
  (`lane_for`), a remote source with no retained output ref, or a multi-slot
  remote source is refused with a reason rather than an error. `grading_judge_switchable` is kept on the trial detail for a web build
  one release behind and is always true since ticket 445. Regrading a
  replacement trial regrades the attempt at its lineage root
  (`regrade_root_trial`), so every regrade of one attempt shares one
  `retry_of_trial_id` and only the newest successful one is authoritative. A
  worker-local tree is digested with a stat-first byte bound
  (`REGRADE_EVIDENCE_MAX_BYTES`) and a streamed hash, never a whole-file read.
  `bounded_tree_digest` (API admission, worker retention and its pre-launch rehash)
  passes `internal_symlinks`, so a link to a file inside the trial, such as npm's
  `node_modules/.bin`, is fingerprinted by its link text and charged its target's
  bytes. Links are walked inside the trial, never by the host path, so an absolute
  link, one climbing above the trial, a loop or a link to a directory still refuses
  as invalid outputs; a link-free tree keeps its digest
  (2026-10-10). Remote sources read a CAS tree, whose manifest carries a link entry only for a run folder shipped by `put_run_tree`.
  Since 2026-10-28 every lane ships its run folder through `layer_manifest.put_run_tree`:
  a link to a file inside its own trial whose text lands on that file is stored as the
  file's bytes plus a `link` entry field holding the link text (manifest version 4, written only when a tree has a
  link; version 3 trees keep their digests and still read), as is a link outside any
  trial to a file in the folder, and both storage adapters recreate it as a link on
  materialisation, so a regrade's patch derivation sees the symlink the repo tracks
  (preactjs__preact-3567's `node_modules/.bin/karma`); trees stored before this hold
  those links as plain files; any other link (absolute, leaving its
  trial for the run's own files or another trial, dangling, or naming a directory) and
  any socket or fifo is left out and named in the folder's
  `unshipped-paths.json`. Before, one such link stopped the whole tree shipping and lost
  the run (2aa783dd, 0d6d24b8, 184d873d). A rebuilt trial holds no links, so it rehashes
  to the digest admission read from the manifest.
  Harbor's cas regrade reprocesses every trial in the source it is given. A
  trial-level regrade therefore names its trial on the `cas` source (`"trial"`); the
  gcpbatch adapter carries it to the grader manifest (`source_trial_name`), and the
  grader VM links only that trial into `source/one-trial/` for Harbor. One attempt
  of a packed run (a run group's `n_attempts`) is regraded, or takes another judge,
  on its own; until 2026-10-26 such a source was refused. Add a
  judge's preview runs the same evidence check (`grading_evidence_refusal`) as the
  press, so its counts match what a press queues.
- **Operator "retry retryable failures"** (`POST /run-groups/{id}/retry`
  with `reason_codes` omitted) auto-selects every reason an operator may rerun
  that the group's failed current slots carry: the registry-retryable ones, and
  `platform_failure` (ticket 445, below).

On every lane, a trial or workbench's grading retry status opens the replacement's
own task version. The authorized job detail returns a nullable navigation task
only for requests with include_navigation_task. The action checks that detail
again before opening. The original trial and its grading keep their own reads.

## Operator retry, result recovery and judge switch (ticket 445, 2026-09-18)

Principal rulings: "everything should be retryable and with a different judge if
need be", and "this all needs to be in the database or the bucket". Six gcpbatch
runs had succeeded on the VM, failed result processing, and read "not retryable".

- **The automatic scheduler keeps the registry; the operator does not.**
  `SystemErrorKind.PLATFORM_FAILURE` is retry-eligible, and its one registry row,
  `artifact_collection_failed` (2026-12-02), is not automatic, so
  `schedule_automatic_run_group_retries` never selects it and nothing relaunches
  spend on its own. `_operator_retry_classification` returns the registry kind for a
  retained retryable failure and `platform_failure` for any other failed,
  uncancelled current slot, including one with no `failure_stage`,
  `failure_reason` or `failure_retryable` at all. A registry reason waits only
  until the automatic scheduler has recorded a decision, whatever it decided
  (`_operator_retry_eligible_clause`; before 445 only count or spend exhaustion and
  a credential refusal opened it); a platform failure does not wait
  (`_operator_selectable_clause`). A refusal that would repeat is refused again on
  the operator's attempt and counted as skipped. A double press is one
  replacement: the operator request's idempotency key is unchanged.
- **A void or failed trial of a succeeded job is rerun as a slot replacement
  (`void_trial`).** A batch job's trials carry no slot, so each rerun records the trial
  it replaces in `replaces_trial_id` (unique, one rerun per trial). `_void_rerun_pairs`
  places each unreplaced `rerunnable_trial` on a free slot of its job for the trial's own
  target, matched from the agent entry Harbor writes into `config.agent`; `slot_agent_index`
  says which entry a slot ran, the only one when its job has one. A trial
  whose agent produced a result (`agent_output`) is not rerun when it is void or when its
  grader did not score (a `verifier_not_scored` failed attempt); `regradable_trial`
  decides this (issue 1870). It also needs the tree a regrade reads, the
  `output_dir` and shipped `grader` phase tree of a worker-local lane or the
  `retained_output_ref` of a remote one (`_run_tree_kept`, the SQL form of
  `grading_evidence_refusal`'s data rule); a trial whose run kept neither is rerun,
  since its regrade would be refused. A trial Harbor already refused
  (`RegradeError`) stays marked: that refusal binds one version under one Harbor
  commit (`recorded_version_refusal`). The card marks such a trial for Regrade on its
  trial page, and it counts as void or failed, never a 0, until a regrade scores it.
  Before 2026-11-14
  every failed attempt was rerun, and the rerun discarded an answer that only needed
  grading. When such an attempt demoted its one-slot job to FAILED, the job takes the
  failed-run path below (Retry failed, Regrade) instead. The slot's execution moves
  to a one-trial job (`n_attempts` 1) and the source keeps its counted trials, because the
  lineage walk (`agent_receipts._parent_job`) steps through a predecessor only when no
  slot still runs it. `retry-state` adds `void_rerun_count` (inside `retryable_count`
  and the estimate); the same operator retry and `POST /jobs/{id}/retry-agent` (no
  longer refused for a run-group job; it reuses the run's credentials) create the
  replacements. `void_trial` is a registry row: `SystemErrorKind`, one Alembic revision
  extending `system_error_kind` and the operator-reason CHECK, the payer row.
- **Retry failed reruns every failed run, and retry-state counts the same set** (run
  group `d9157dab`, 2026-10-07: the panel offered 9 runs and a press created none; 7
  held a void trial from a failed grade and were skipped, 2 were refused for a reason
  nothing showed). `read_run_group_operator_retry_state` and `retry_run_group_failures`
  take their slots from one clause, `_operator_retry_candidates`: the failed,
  uncancelled current slots of an uncancelled group that are a platform failure or a
  registry failure the scheduler has decided. So the count and the estimate equal what
  a press replaces. An operator's retry always clones the agent config
  (`_build_frozen_replacement`), also for a source that holds a `Trial` and for a
  grader-stage failure with retained output. Nothing is counted twice: a failed job's
  trials never count toward a grade (`completed_graded_run` needs a succeeded job) and
  the old trial stays on the old job. A grading-only job has no agent config, so its
  rerun clones the run named by its `source_agent_job_id` in the same slot
  (`_agent_run_source`) and is refused when that run was purged. The automatic
  scheduler is unchanged: it still regrades a grader-stage failure and still refuses a
  source that holds a trial. This holds on every lane.
- **Regrade is its own button and its own action** (principal, 2026-10-07: "regrade would
  be a regrade button"). `POST /run-groups/{id}/retry` takes `action`, `rerun` by default;
  `regrade` grades a failed run's agent output again and runs no agent. It selects
  (`_operator_regrade_candidates`) the retryable slots whose failure stage is `grader`,
  or whose job is a regrade job (`retry_of_trial_id`) at any stage, since it ran no agent
  (issue 2419: older workers stamped a regrade whose step raised outside Harbor's grader
  exception types at `agent`, and Regrade offered none of them), whose job ran for one slot only (counted over every execution, so a two-trial job
  with one slot since replaced stays out), and whose job still names agent output: a
  `Trial`, the `retry_of_trial_id` of a regrade job that failed, or a
  `retained_output_ref` on a job with no gateway route (the GCP Batch lane writes that
  ref; its runs routed through a platform gateway are not offered, because a
  grading-only job cannot yet clone the route, and Retry failed still takes them).
  `retry-state` returns that count as `regradable_count`, and the runs table shows a
  Regrade button with it beside Retry failed. A slot a press would refuse
  (`_withheld_regrades`) leaves that count and is returned in `regrade_skipped_details`,
  refusal to slot count, in the press's `skipped_details` wording (issue 2436: Regrade
  vanished with no reason; a source-only regrade takes the press's own
  `_source_only_refusal`, a root whose regrade was queued between the preview's reads is
  named as `_trial_regrade_job` refuses it, and a slot whose own job was purged, or is no longer
  failed, is named first, as `_create_run_group_attempt_replacement` refuses it, such as
  the cancelled regrades that a Retry cancelled group capped below the group's size leaves
  current). Every slot that kept a trial grades the version `_regrade_versions` picks for
  its lineage root's task, read once per owner: in a custom benchmark's group, the newest
  benchmark member of that `org/name` the job's owner (else the viewer) may run, the one
  Use latest version would rerun (`_runnable_newest_members`, the same read
  `newer_version_task_ids` makes), when it is newer than the root's version; otherwise,
  and in a Library dataset's or a comparison's group, the root's own version. The press
  (`_trial_regrade_job`) names that version as `task_id`, so an owner's newer version
  outside the benchmark, such as a private successor, never grades a slot its readers read
  (untested since STA-107 deleted `test_benchmark_sharing_group_version_pins.py`). In a custom benchmark's group, a root
  version the owner can no longer see (a private version the benchmark replaced) still
  grades on that newer member: its `org/name` and version are read only to find it. A view
  or withdrawn grant runs no member, so it gets none. A root version the owner cannot see
  with no such member, and no version at all, is named `no task <root's task id>`, and
  `no task None` when the root has no task id. On every lane
  (Docker, GKE and GCP Batch), for a job that ran for one slot, a slot whose trial a
  regrade grades is no longer a failure (`_regrade_holds_slot`: a regrade is queued or
  running, or a completed one replaced the trial's grade, so `authoritative_trial`
  fails). A job that ran for several slots holds none of them, so Retry failed still
  offers its failed slots. A held slot leaves the operator candidates, so
  Regrade and Retry failed skip it. It also leaves the retry state's failed and pending
  counts, so the runs table's "not retried" count leaves it out. A trial-page regrade of a slot's trial holds it the same
  way. The automatic scheduler leaves a held slot undecided (`automatic_retry_due`). A
  regrade's worker `finish` names the regrade to the scheduler however it ended, and the
  scheduler adds the current job of each slot whose trial it graded
  (`_slots_regrades_held`), so a regrade that ended unscored hands its slot to the retry
  decision at once instead of leaving it to the reconcile. The version's own regrade reasons, Harbor's task.toml rule and recorded
  verdicts, are read on the lineage root's record, as the press reads them. The press
  reads the task.toml of every version the owner can see (`regrade_task_choices`). The
  preview reads only the version the slot would grade, and only when the slot's own run
  or its root's run graded in place, or the slot grades another version than the root's
  run ran. Otherwise that run ran the version's steps, so Harbor's same-steps rule passes,
  but a version with no stored bundle is still named `task cannot be regraded: task has no
  stored bundle` with no read, as `regrade_task_choices` refuses every such version. A
  record's agent is proven by its job's answered gateway calls only when
  `source_job_trial_counts` gives that job one admitted trial, the count the press reads,
  for a lineage root's record as for a slot's own. The lineage walk reads that count
  once for every record, a plain run's included, and keeps it on
  `RegradeRoot.trial_count`, so neither the preview nor the press (`retry_grading_job`)
  reads a record count of its own. The walk also keeps a root's source job count
  (`RegradeRoot.source_trial_count`), so the preview's one other count read covers only
  jobs the walk did not count, such as a cyclic lineage's. The press walks each slot's
  lineage with the source check before its locks and passes the root it found to
  `retry_grading_job` as `walked_root`, which then skips its own walk before the locks.
  The source check runs again under the job locks, because trial ingest holds `FOR NO
  KEY UPDATE` on its job until it commits, so a trial written after the first walk is
  still read. One
  `visible_to` read per owner decides this before any task.toml is read, so no viewer
  sees a hidden version's step names or TOML errors. Each of the preview's batched reads,
  its lineage walk included, binds its ids as one array, so the preview still loads for a
  group with more slots than asyncpg's 32767-parameter limit. The runs table shows each
  reason as an `n × reason` status line in the warn color, also when no slot is left and
  the button is gone. A run that kept a trial is regraded by the
  task page's own `retry_grading_job`, under every refusal it applies (task regrade
  eligibility, task digest, missing agent result, retained evidence), so every lane that
  regrade serves is served here; a Batch run that kept only its output ref takes
  `_build_frozen_grading_replacement`. Either job becomes the slot's next execution, so
  the group's child is the regrade job. When a regrade job fails, a rerun clones the
  run that executed the agent, never the regrade job (`_agent_run_source`). A preflight refusal
  skips that run and is returned in `skipped_details`. Group Regrade starts or joins
  the planned image workflows for surviving replacements after checking the totals
  and every payer. A spend refusal (402) starts no publish. If the publisher cannot
  start or join a workflow, the request rolls back its replacement jobs (409). The request digest names the action only for a regrade, so one key
  cannot stand for both and a rerun's stored keys still replay. Group owners and authorized operators may regrade retained output without a new
  agent execution grant: the regrade job is queued for the run's owner with the owner's
  own role (`owner_principal`), so the task page's visibility rule is the owner's even
  when an admin presses the button. On every lane, a run whose trial already has a
  regrade queued or running from the task page is skipped with "a regrade of this run's
  trial is already queued or running": a slot takes only a job made for it.
- **A retry says why it skipped a run** (ticket 458, run group `8f46380b`, 2026-09-21: a
  retry that created nothing answered 202 with no reason). `retry_run_group_failures`
  counts each skipped slot under a code in `skipped_reasons`: a `RunGroupRetryExhausted`
  by its `RetryScheduleReason` value, `replacement_limit`, `credential_unavailable`, and
  any other refusal as `refused`. Since 2026-10-07 it also returns each refusal's own
  text with its slot count in `skipped_details`, whole (issue 2436 removed the
  300-character cut, which had no recorded incident), and logs it at warning. The text can name an image or an endpoint;
  the route admits only the group's submitter or an admin. Neither field is stored, so
  an idempotent replay returns both empty. A retry or regrade of the same task and lane
  probes no registry in its request: a replacement with images waits on
  `sandbox_preflight`, and the worker's one probe at claim fails a dead image before
  launch, on every lane. A regrade onto another version or lane is admitted and probed
  like a launch. The runs table reports a retry that created nothing as an alert
  and lists each refusal text under the counts.
- **The operator retry has no spend limit** (principal, 2026-10-07: "that retry spend
  doesn't make sense.. we should remove it"). `RunGroupOperatorRetryRequest` has no
  `spend_ceiling_usd` and refuses a body that sends one;
  `run_group_operator_retry_requests` lost the column (revision `f8b52d0a3c69`), the
  per-slot `run_group_attempt_retry_requests.spend_ceiling_usd` is null for an
  operator's request, and `decide_retry_schedule` skips the spend check when it is
  given no ceiling. A rerun is still bounded by the account ceiling (below). The automatic scheduler keeps the group's
  frozen `retry_spend_ceiling_usd`. A key stored before the migration no longer
  replays. That frozen ceiling is extra spend on top of the launch's own attempts (194).
  A slot's automatic retry is refused as `spend_ceiling_exceeded` when the group's
  retained spend plus the replacement's estimate would pass the ceiling plus the launch's
  own spend (`_retained_group_spend`). Since STA-950 an automatic retry of a failure the customer
  pays for (`payer_for(FAILED, failure_reason)` of the failed attempt, not of the agent run a
  local regrade's retry clones, is `Payer.USER`) is also refused as
  `replacement_refused` when its organization's prepaid balance is spent; one the platform
  pays for is not gated ([organizations](organizations.md#prepaid-launch-gate-sta-950)). Since STA-101 a measured job's retained spend is
  its `cost_usd` plus its `judge_cost_usd` when the platform pays for its judge: the job's
  `job_env` `REWARDKIT_JUDGE` passes `_billed_gateway_judge`, the same test by which
  `_launch_estimate_usd` budgets a judge share into the estimate the ceiling derives from.
  The launch stores that share in `job_submissions.judge_estimated_usd`; an agent retry,
  a grading replacement and a version regrade copy it, and a slot replacement stores one
  slot's part (`_per_slot`, the divisor its estimate uses). A paid judge on its own key
  counts the larger of its `judge_cost_usd` and that share (`_paid_judge_spend`), since
  the worker reads the judge key once and that read can return nothing or less than the
  judge spent. A retry with no `cost_usd` counts its estimate, which holds that share,
  plus any `judge_cost_usd` past it (`_judge_above_share`). Since STA-1077 a retry whose
  `cost_usd` is marked `_ge_partial_trial_cost`, a run of any harness whose whole cost is
  not known, counts the larger of these two sums; before, it counted its partial cost
  alone, so the limit is now stricter when the estimate is larger. A launch's partial
  cost still counts as it is, in the retained sum and in the baseline. A judge overage
  requires a judge-only key minted for the job (`job_gateway_routes.judge_token_id`, read by an
  outer join in the same query). A judge that rides the agent's key has none: a route
  whose judge model is its model, a regrade's route serving only its judge, a route from
  before STA-101, or a route a worker from before STA-101 claimed mid-deploy, which has a
  `judge_secret_ref` but never mints its key. Its calls are in that key's metered spend, which
  `project_retained_job_metrics` writes as `cost_usd` when the harness reported no cost
  of its own, so nothing is added for it. A job records where its `cost_usd` came from
  in `jobs.cost_measurement_source`, the enum its trials use. `ingest_job_result` writes
  `harbor_context` for Harbor's reported cost. `project_retained_job_metrics` writes
  `model_gateway_snapshot` for the gateway's reading and otherwise the trials' one source
  (`summed_cost_source`; a mix counts as the harness's). When `cost_usd` came from the
  harness, the shared-key judge's calls are in no metered cost, so `_paid_judge_spend`
  floors it at its share like an own-key judge. A job with no recorded source (written
  before STA-177) adds nothing, as before. A row
  written before the share column has none: a measured one counts its `judge_cost_usd`
  alone, and an unmeasured retry counts the larger of its estimate and its
  `judge_cost_usd`, since that estimate holds a share of unknown size. Other
  submit paths store no share, but the sum reads only jobs with a run-group execution
  row, which only `submit_task_job` and the three retry builders write.
  Terminalization can record gateway spend when a job's result is missing or
  collection, ingest or pre-commit bookkeeping fails. It saves agent and judge
  costs separately and keeps the higher value for each key if the job already
  has a spend row.
  An agent cost taken from the meter is recorded as `model_gateway_snapshot`.
  Re-importing a recovered result uses that source to keep the metered amount
  when Harbor repeats an equal estimated amount. A measured zero stays recorded
  when Harbor reports zero or no cost and recovery writes no positive measured
  trial cost. A positive Harbor total or a later positive meter reading takes precedence.
  When Harbor still reports zero or no cost, a partial recovery records the measured
  trial subtotal and its source for retry accounting. The payload marks that subtotal
  as provisional so a later recovery can replace it as more trial results arrive.
  An authenticated replay of a pre-anchor job compares the scrubbed Harbor fields
  after removing the derived subtotal marker and retained metrics.
  A CheaperInference judge's calls therefore count against the ceiling on every lane,
  since the worker's terminal ingest records them; only a shared-key judge on a job with
  no recorded cost source stays out. `judge_cost_usd` also records a
  self-hosted judge's key and an own-key judge's route, but no estimate budgets those, so
  the ceiling leaves them out. A judge that calls its provider without a gateway key
  records no `judge_cost_usd` and stays uncounted, as before. `retry-state` still returns `retryable_estimated_usd`: each slot priced as a
  replacement stores it (`_estimated_slot_spend` through `float`), the sum rounded up
  to 8 places and serialised as fixed point, covering every retryable slot, also past
  one request's replacement limit. The runs table shows it beside the button, rounded
  up to cents on the decimal string. Every id list the retry service binds (the
  void-rerun slots and their jobs, the priced slots, the newer-version task ids, the
  press's and the automatic scheduler's job and slot ids) is one array parameter, so a
  group with more slots than asyncpg's 32767-parameter limit still reads and retries.
- **A model's own failure is retryable too** (principal, 2026-09-18: "models are non
  deterministic one fail today might be one that passes in 5 mins"). `agent_execution`
  and `model_execution` are operator-selectable as `platform_failure` like any other
  unregistered reason; the automatic scheduler still never retries them
  (`test_automatic_retry_ignores_model_execution_failure`, deleted in STA-107). The replacement is an
  ordinary lineage replacement, so the original attempt stays in the slot's history.
  `unavailable_count` counts failed and cancel-stopped runs that are neither pending nor
  retryable: in a group still running, those whose own cancel was requested; in a
  cancelled or reopened group, only stopped slots whose task its owner can no longer
  run, since the retry takes every other one.
- **A run-group cancel drains.** `cancel_run_group` sets
  `run_groups.cancel_requested_at` and flags current jobs that have not started
  plus failed ones. A local Harbor process and a running Batch agent can finish.
  On GCP Batch groups outside campaigns, explicit Cancel stops separate graders
  that have yet to start and preserves the saved agent output. It saves the request
  time in `job_submissions.batch_grader_cancel_requested_at` for live Batch jobs it
  leaves to finish the agent. This controls grading across a Retry that reopens the group.
  The worker uses current Batch and reservation state to let already running graders
  finish. Once it proves a grader stopped, it copies the request time to the job's
  cancellation stamp so the stopped slot remains eligible for Retry. Campaign end,
  giving back campaign work, and benchmark deletion let started trials finish grading.
  Campaign end and benchmark deletion cancel their locked groups together. The job
  lock takes current jobs in job ID order. If it finds any, `unsettled_group_ids`
  checks their groups before cancellation, including queued work on paused runs.
  While the group stays cancelled the scheduler retries nothing and lineage reports no
  pending automatic retry. Retrying a cancelled group (principal, 2026-11-03) is the
  one way back: `_operator_retry_candidates`
  then picks every current slot left failed or cancelled, whatever stamp the cancel
  put on it, cancelled ones under the operator-only reason `cancelled_trial` (revision
  `9d2f6b8e4a17`); `retry-state` prices them and lineage names their reason. The retry
  clears `run_groups.cancel_requested_at` and any earlier `paused_at` and stamps
  `run_groups.reopened_at` (revision `e3b8c1f04a26`, read under the group's row lock, so
  it follows a racing cancel's stamps) before it creates replacements,
  and puts all three back if none was created. A failed or cancelled slot the cancel
  stamped before that reopen, or one cancelled before it with no stamp (a fail-fast
  sibling), stays retryable on the reopened group (`_cancel_stopped_clause`, which lineage selects as a column, so it names a reason only for slots the retry reruns, never one a regrade holds). So a retry
  that `max_replacements` cut short leaves the rest for the next one, and a stamped job
  the worker seals after the reopen stays retryable too; an unstamped failure stays
  with Retry failed and the scheduler, as on any group. Regrade
  (`_operator_regrade_candidates`) offers nothing on a cancelled group, so only this
  retry reopens one. The runs table labels the button "Retry cancelled group". Result recovery re-terminalizes the same job and is not
  a replacement, so a finished result can still be read back. The runs table shows
  "cancelling — … finishing and grading" while a job is live, then "cancelled".
- **A run-group pause holds the queue** (principal, 2026-11-03, waiting out a
  subscription's five-hour limit). `POST /run-groups/{id}/pause` sets
  `run_groups.paused_at` (revision `7c4e2a91b5d3`); `claim_readiness_conditions` then
  claims none of the group's jobs on any lane. A claim made just before the pause returns
  to the queue at `_stopped_before_launch`, which checks operator intent before submit.
  Local Docker trials already submitted finish and grade. GCP Batch can also hold an
  unstarted trial after submit. Pause and Resume commit the group's timestamp and
  wake the dispatcher. Its full pass reads owned Batch handles for unobserved pauses
  and parks awaiting Resume. An unused Batch reservation is released before the
  trial parks. The same job and trial continue with fresh capacity on Resume, and quota
  waits show **acquiring capacity**. A running agent and its grader finish during Pause.
  A cancellation sent before RUNNING can land after Batch starts the agent. That ends
  only the Batch attempt and keeps the same trial for Resume without a failure or retry
  charge. For a run whose platform gateway key expired 16 days after issuance, cancel
  and use **Run again** to get a fresh key.
  `POST /run-groups/{id}/resume` clears `paused_at` and also wakes queued admission. Both authorize like cancel; a cancelled group cannot be paused, and there
  is no timed resume. Since a pause has no deadline, a paused group's queued jobs no longer
  count as going for Analyze boards and the public listing (2026-11-17). An owned Batch
  job keeps the run open until the worker confirms that it parked or finished. The
  run-group summary consumer rechecks committed state and releases the held results
  when the group has no claimed job still going. Resume holds them again until the
  run ends ("A pause ends a run for
  its boards" in `okf/architectures/analyze-board.md`). A held row keeps its runner-image proof while paused: the
  admission pass's invalidation (`_invalidate_runner_preparations`) skips every row
  `store.held_from_admission()` holds, the pause and a filling campaign's pledge, so a
  worker release no longer wakes each held row to re-prepare; the first pass after the
  resume returns it to preparation if its proof went stale. Before 2026-11-14 one
  paused group's 87 rows each took about 36 such wakes in six days.
  The runs table shows a "paused" chip and line and a Resume group
  button beside Cancel group; Pause and Cancel show while a child is live or a failure
  awaits automatic retry, and neither takes a click while the other's request runs; the
  "paused" chip shows until resume, and a paused group's queued work keeps neither the
  runs list, a pinned group, nor an expanded group's lineage and retry state on the
  active refresh cadence.
- **A group's rows cancel one job.** An expanded group shows Cancel to the launcher and admins on a
  task's row while the task's one current job is pending or running. A task with several current jobs
  has Cancel on each pending or running current lineage row instead. Both call `POST /jobs/{id}/cancel`,
  so that job ends cancelled and the scheduler never retries it. Cancel group instead lets running
  agents finish. The page holds "cancel requested" in memory, so a reload shows Cancel again until the
  job ends.
- **Operator cancellation stops current work.** Admin-only `POST /jobs/{id}/operator-cancel`
  and `POST /run-groups/{id}/operator-cancel` return only `{accepted: true}`, including
  for another owner's private execution. The group route marks current running children
  as well as unstarted work and prevents automatic retries; its owner can reopen it with
  Retry cancelled group, as Run again already relaunches it. Workers own shutdown and cleanup;
  neither route returns job/group metadata or grants evidence access. Ordinary owner
  cancellation retains its existing drain behavior and response.
- **Exhausted result processing names itself.** `_finalize_terminalization_failure`
  stamps `terminal_result_processing_failed` (stage from `job_demotion.retry_failure_stage`,
  `failure_retryable` false) when nothing classified the job, so a failed run never
  reads "classification pending" for ever.
- **A rerun is held to the account ceiling and the prepaid gate.** The retry route puts the
  summed estimate of the replacements it just created, per submitter, to `enforce_ceiling`
  (the same meter call a first submit makes) inside one savepoint, so a refusal answers 402
  and leaves no replacement behind (`replacement_estimates`,
  `test_an_operator_rerun_is_held_to_the_account_ceiling` (deleted in STA-107); Codex security, PR 441).
  Since STA-950 the same savepoint reads the prepaid launch gate once per submitter and
  organization of those replacements, with the same 402
  ([ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)). The account ceiling and, for an
  enrolled prepaid organization, its balance are the only spend bounds on a rerun.
- **Result recovery is the free rung.** `POST /run-groups/{id}/recover-results`
  (`recover_run_group_results`) selects current slots that are `FAILED` with
  `terminal_status` `SUCCEEDED`, not cancelled, and no ingested result, and resets each to
  what `phase_of` (`ge_worker/phases.py`) routes to the terminalize phase: `RUNNING`, the terminal status kept,
  `terminalization_attempts` zero, no `workflow_run_id`, no failure fields. The
  dispatcher of the row's own `deployment` starts a fresh job workflow, which collects and ingests it; no job is created and no VM runs, so
  a second press finds nothing. `retry-state` reports `recoverable_count`.
  A `jobs` row carrying only gateway spend remains eligible for collection in both
  the recovery selector and the worker. A real ingest replaces its spend-only marker.
  Live and stored run reads across every lane keep measured agent cost visible and
  leave the six result trial counters unset until a Harbor result is ingested.
  When the parsed trials prove Harbor copied an estimate that matches earlier
  gateway spend within the estimate comparison tolerance, ingest keeps the gateway
  amount and source even if a trial write later fails. A larger gateway reading
  can raise that spend.
  A partial result or missing retained summary can refresh an earlier gateway
  amount when the gateway reports a larger total for metered requests and Harbor
  has no higher cost. The refresh checks for a separate agent phase in both
  the current trial records and the stored trial identities before using the key total.
  The Runs cost column reads this job-level total while usage retains partial coverage.
  `GcpBatchRunner.collect` reads `result.json` from the shipped grader manifest
  (`phase_tree`, SN-U11), so any replica collects without a tree on its host.
- **A regrade may switch to any judge.** When `REWARDKIT_JUDGE` differs from the
  source's, `_regrade_judge_route` builds the route. A gateway-routed judge
  (self-hosted, CheaperInference) gets a judge-only `job_gateway_routes` row: `model`
  and `judge_model` both the judge alias, its own key, validated by
  `_gateway_judge_intent` exactly as a fresh submit validates it, funded `platform`,
  with no key budget; one judge trial
  (`estimate_task_job_usd`) still raises the spend-ceiling estimate for a platform-billed judge. A credentialed judge gets no route,
  so an agent's self-hosted model need not be loaded to grade, and a gateway judge
  drops the source's judge credential. No gateway, an unserved or uncertified alias,
  a judge over the copied settings budget or whose GGUF build is unknown,
  or a BYOK-funded source is refused; no path accepts a switch it cannot serve.

### Add a judge (2026-10-23)

`POST /trials/{trial_id}/retry-grading` takes `purpose`: `replace` (the default, every
regrade above) or `additional`, another judge's grade of the same retained output that
never replaces the counted grade (run-outcome-classification.md). Its response names the
job's `grading_purpose`. The trial's owner may ask for either; anyone who can read the trial
(`trial_readable_to`, through `may_grade` in `services/jobs.py`, so a private trial of a public
run stays its owner's) may ask for `additional`, and the grading is theirs: their credential,
their meter, their job. Only the graded job's submitter inherits its judge rows, judge credential
and judge route; anyone else names the judge, gets a route built from their own facts (`name the judge to add (REWARDKIT_JUDGE)`, the bulk
action's refusal too) and their own credential, the copy drops the owner-only skill overlay
record, and the bulk action counts a credential refusal under
`the judge credential is not yours or no longer exists`, never its id. The trial page offers
Retry grading (a replace) only to the run's owner: on another user's run, a judge's own added
grading shows `only the run's owner regrades it; add another judge instead` (every lane;
`trial_projection`, through `may_grade`). An additional grading is a regrade job in every other respect:
`retry_grading_job` builds it with the same Harbor config, a regrade entry in
`source_jobs` and no agent run (Harbor substitutes a nop agent; the gcpbatch config drops
`agents`, the docker config keeps the roster and its regrade source is the local job), so
it grades the recorded output and never reruns the agent, on either lane. Any judge, the
launch judge and one that already graded the run included, may grade it again: each ask
queues a new grading (principal, 2026-10-23). Authorization is checked on the run a
grading stands for (`regrade_root_trial`), not only the trial asked for, so a judge someone
added never lets them `replace` the owner's counted grade. Two refusals apply to
`additional` only: `another judge grades only a run that scored`, when the run's counted
trial has no complete grade; and `a judge added to another user's run grades its own task
version on its own lane`, when someone other than the run's owner names another `task_id`
or `environment`, so the owner can always read the grading. A run's owner reads every additional grading of it, whoever added the judge
(`grades_own_run` in `services/visibility.py`, part of `trial_readable_to`).

An additional grading is outside the task-wide one-active-run rule both ways: it never
counts as a task's active job, and the adder's own active run on that task does not refuse it
(`retry_grading_job` skips `_lock_retry_scope_and_refuse_active` for it). Two judges may grade
one run at once, and neither blocks a regrade or a launch.

`POST /run-groups/{group_id}/additional-gradings` (`services/additional_gradings.py`) is the
Runs tab's Add a judge: with `env` (`REWARDKIT_JUDGE` required), an optional
`judge_credential_id` and `dry_run`, it locks the group row `FOR KEY SHARE` before walking
its current slot trials (`FOR SHARE` on their current-execution rows, so presses share while
a group-first `FOR UPDATE` locker waits at the group lock until the press commits without a
slot-then-group deadlock), refuses a
run the caller may not grade (`may_grade`, the queue's own check, so a preview never scores or
prices a hidden run), skips a run `not scored`, counts every other refusal by its text, and
on a dry run returns `to_grade_count`, the skip and refusal counts and an `estimated_usd`
summed over each source job's regrade estimate (`grading_estimate_usd`, the existing regrade
rule, not a judge-only price; a grading by anyone but the graded job's submitter is budgeted
as a switched judge, since it gets its own route). Otherwise it first checks that summed
estimate against the caller's spend ceiling once (`enforce_ceiling`, as a group submit and
retry do; refused with 402 before anything is queued), then queues one additional grading per remaining run,
each in its own savepoint so one refusal never undoes the others, and stores a
`run_group_additional_grading_requests` row under `(submitted_by, idempotency_key)`; a
repeated key with the same group, judge and credential returns that row's counts and job
ids (`replayed`), and with another request it is refused (`idempotency key belongs to
another request`). Anyone who can read the group adds a judge (`can_see_run_group`: its
submitter, an admin, a benchmark share or a member of its shared organization, the rule
`read_run_group` applies); a caller who
cannot read it gets 404.

Add a judge passes the trial's `task_id` and the same `sandbox.version_admission`
callback as group Regrade to `retry_grading_job`. A `JobSubmissionRefused` from
admission counts against that trial. A dry run or a replay queues no new grading.

On the Runs tab (`RunGroupsTable`, both the dataset and custom-benchmark pages) the viewer
ticks groups (select-all takes every group on the page), presses `Add a judge to N
selected`, picks a judge in the launcher's picker (`JudgePicker`), and sees a preview summed
over one dry run per group (groups, trials to grade, skipped, refused, estimate) before
`Queue M gradings` sends one request per group, each with its own key kept until that group
answers. An open row with scored attempts has the same flow for itself beside
`Retry failed` and `Regrade`. Results appear in Analyze, the trial page's gradings list and
the export, never on the Runs tab or the leaderboard.

## Admin run purge (ticket 455)

Principal: "we should ... give admins the authority and a button in settings to
delete failed runs." Completed runs are never touched (ticket 453). A purge removes
a failed or cancelled run's files and keeps its rows, stamped `purged_at`
(principal's decision O1, 2026-09-21).

- **Why the rows stay.** Measured on the application database (2026-09-21): of 195
  eligible jobs, 180 carry a `run_group_attempt_executions` row (`ON DELETE
  RESTRICT`), 76 a `job_gateway_routes` row, and 10 carry `cost_attribution`
  rows, which cascade off `trials`. A row delete would fail for most jobs after
  their files were already gone, and would erase spend for the rest. Ten foreign
  keys restrict a delete of these tables. Stamping walks none of them.
- **Two routes, admin-gated** (`deps.Admin` for preview; `deps.FreshAdmin` for purge, requiring OIDC `auth_time` within `GE_IDENTITY__ADMIN_FRESH_AUTH_SECONDS`, 900 s default, else 403 `reauthentication_required`): `POST /admin/runs/purge/preview`
  (`preview_purge`) reads only, and `POST /admin/runs/purge` (`execute_purge`)
  acts on exactly the jobs a live preview showed: at most `_PREVIEW_JOB_IDS_SHOWN`
  (200) a purge, with `total` saying how many more are eligible. A purge without a
  matching, unexpired token is refused with 409 `purge_preview_expired`, and a token
  is good once. Since Q-SN4 (2026-10-01) the preview is a `run_purge_previews` row
  named by the token's sha256 (never the token), holding the filter, the exact ids and
  `expires_at` on the database clock; minting drops expired rows and any past the newest
  256, and `_consume_preview` is one `DELETE ... RETURNING`, so a confirm served by
  another replica or after a restart still purges
  (`test_a_preview_confirmed_on_another_replica_purges` (deleted in STA-107), `test_an_expired_preview_is_refused`, deleted in STA-107).
  The preview
  also returns `counts`, every eligible run by lane and status (`eligible_counts`, the
  same query grouped), so it covers the whole set and not only the ids one purge acts on.
- **Settings, "Failed runs"** (`web/src/app/(app)/settings/failed-runs.tsx`, admin
  only, a row in `settings-sections.ts`). The filter is status, lane and age; the lane
  options are read off an all-lanes preview's `counts`, so a new lane needs no web
  edit. Nothing is removed by a preview. A purge needs a preview on screen and a second
  confirm that names the number of runs; changing the filter drops the preview, and the
  token is dropped after every purge attempt. The filter is locked while a purge is
  running, so its progress stays on screen. The result lists each run that was not
  purged with its step and reason, and the cached runs lists are invalidated.
- **Never eligible is a property of one query** (`eligible_jobs_query`): the job
  is a `harbor_run` (gate and trial-analysis jobs share the table and are never
  purged), `PURGEABLE_STATUSES` (`failed`, `cancelled`) is intersected with the
  caller's statuses, `finished_at` must be at least `MIN_PURGE_AGE` (24h) old,
  `purged_at` must be null, a job with any `trial_rewards` or
  `trial_criterion_results` row is out, since a failed job can hold graded trials,
  and so is a job one of whose trials a pending or running regrade points at
  (`retry_of_trial_id`), because `prepare_grading_retry` reads that trial folder in
  place. `_purge_one_job` first takes `FOR NO KEY UPDATE` on the job row, the lock
  `ingest_job_result` takes, holds it to that job's commit, and only then runs the
  same query for the one job (`_still_eligible`). Not closed: ingestion does not
  refuse a job that is already purged.
- **One commit a job** (`execute_purge`). The audit row commits first, then each
  job's stamp and outcome row commit together. A job's files cannot come back, so a
  failure on a later job must not roll back an earlier stamp; a job that raises is
  rolled back alone and recorded with its reason. A commit that fails after a job's
  files went is inside that boundary (`_record_outcome`): the job is recorded as not
  purged at step `database` with the counts of what went, the next job goes on, and
  the unstamped job is still eligible, so a later purge stamps it. The header's totals
  are added to in each job's own commit; there is no totals step after the loop to fail.
- **Bucket, then local folder, then the stamp; a job stops at its first failed
  step** (`_purge_one_job`). Objects already deleted when the bucket step fails are
  still counted (`_BucketStepFailed`), as are bytes removed before the local step
  fails (`_LocalStepFailed`), and a store whose `close()` fails is logged,
  not failed (`_close_store`). The bucket step deletes the named
  `jobs/<job_id>/...` objects (remote lanes only). Nothing under `sha256/` goes
  here (459): a leaf blob may be shared with a kept run, and the tree's root
  manifest is the sweep's only trace to those leaves, so
  `ge-ingest content-store-sweep` reclaims both once nothing reaches them. The local
  step acts only on a local lane's run folder (`run_outputs.local_run_folder`) inside
  `Settings.runner_work_dir`, named for this job's id (`_local_target`); since SN-U11 a
  remote lane keeps no folder on any host, so a batch job has no local step.
- **A purged run is hidden, not gone from the database; its tree is meant to be
  gone from the routes that serve it.** `GET /runs` leaves out `purged_at` rows
  unless `include_purged=true`, including when `graded_only=true`; grade completeness
  does not imply retention. Public projections and benchmark counts still exclude
  purged jobs, and `RunRead.purged_at` tells audit rows apart. The submitter and authorized operators keep the job in
  group detail and history. [Shared group totals and history](#stored-run-group-rows-2026-11-06)
  exclude it on Docker, GKE and GCP Batch. `run_outputs.phase_output_digests` returns nothing for a job whose
  `purged_at` is set (459) -- the one rule both `job_output_reference` (trial
  files, artifacts) and `job_logs.read_job_logs` (retained logs) resolve through,
  so none of the three routes reads a purged job's tree even though the bucket
  copy the local step could not reach (a local-ship lane's shipped tree, a shared
  leaf blob) may still physically exist until the sweep runs.
- **`ge-ingest content-store-sweep`** (459, `content_store_sweep.py`) reclaims
  a purged run's content-store tree, which the purge step leaves in place, in every
  store a tree can land in (`configured_content_stores`: the CAS bucket and any configured
  protected evidence store; the gcpbatch bucket holds no trees since #710 and is not walked): it walks
  `default_storage.iter_digests()` against every digest the schema's own
  `digest_check` columns declare as a possible CAS reference (read off
  `Base.metadata`, so a new digest column needs no edit here), plus
  `job_provider_phases.output_digest` and the two `cas:<digest>:<job_id>`-wrapped
  columns (`retained_output_ref`, `source_evidence_digest`, 182) that predate that
  constraint, plus a CLI import's `output_dir` digest (a bare `cas:<digest>` since
  SN-U9, or an older row's path leaf) and its projection
  snapshot digests inside `harbor_job_config` -- a job-scoped digest is excluded from the live set for every job
  whose `purged_at` is set (a subquery, never an expanded id list). A still-live
  root's manifest is decoded to protect its leaves too, whatever its size: an
  object is recognized as a manifest by its first bytes (`MANIFEST_HEAD`), so an
  archive is read no further, and a Skill2Env receipt is read whole the same way
  for the references it names. No size limit applies, and a read that fails for any
  reason but a missing object, a short GCS download included, stops the pass before
  any delete, since an object the sweep skips leaves what it names looking
  unreferenced to `--delete`. A purged job's
  roots come from its phase rows or, for a job that failed before ingest, the
  runner handle it kept. Imported snapshots
  are traced from output references and private/public projection roots. A private root must match its recorded storage scope; old unscoped originals belong only to the default store. Protected-store passes claim only private roots. Storage repair excludes those protected namespaces from its public CAS replicas, while retaining readable lane stores. Every unpurged
  job's handle digests are in the live set too (471: `run_outputs` serves the
  tree a handle names even when no phase row was ever written). Dry run by default; `--delete` removes only a digest this pass can
  trace to a purged job's own manifest (that job's `output_digest`, decoded now):
  leaves during the walk, the root manifests last and only when no `--limit` cut
  the walk short, since a root deleted before its leaves would leave them
  untraceable; anything else unreferenced is reported (counts, plus a bounded
  sample), never deleted by this command. A deleted analysis's report root is
  reclaimed the same way: the analysis delete records it in `deleted_analysis_trees`
  (no `digest_check`, so it never counts as live), and the default-store pass traces its
  leaves. Removing a trace group, or a deleted trace folder on its date, uses the same
  ledger for its upload manifests and lane digests. The sweep protects any address still reached by a
  live row before reclaiming it (see [Uploaded trace data](trace-data.md)).
  A separate `deleted_analysis_runs` record retains the deleting actor,
  launcher, credential UUID, agent, status and known token counts, independently of content
  reclamation. It retains deployment and execution for worker shutdown recovery;
  audit fields cannot be updated or deleted, while a late launch may fill an absent
  execution handle once. Unknown usage remains null. Each repeat delete renews the root's `deleted_at` from the database clock.
  A complete `--delete` pass drops only matching root and timestamp pairs captured
  before tracing live references, so a new or renewed delete waits for the next pass.
  Reclamation is manual maintenance: first stop every writer to all configured CAS
  stores across every deployment, including API uploads/imports, workers and
  external plugin executions. Keep them stopped until the sweep exits. Run
  `ge-ingest content-store-sweep` to inspect, then
  `ge-ingest content-store-sweep --delete --writers-stopped` to reclaim.
  `--delete` refuses without that explicit operator confirmation; the service also
  requires `writers_stopped=True`. This assertion does not stop or lock writers.
  The active-run/queued-analysis count is a secondary refusal only: an idle count
  cannot detect in-flight uploads or prevent a new publisher from reusing a blob. The storage port gained `stat` and
  `delete`, one object by digest, no prefix delete, implemented on all three
  adapters. Since SN-U1 its whole-object reads are verified streams (`open_reader`,
  which raises `CorruptObject` at end of stream on a size or digest mismatch) and its
  stream writes need no local file (`put_stream`); `read_range` serves an unverified
  preview window (a tail) without streaming the object; the GCS adapter keeps no
  per-process set of digests it believes present, which had let a `put_*` skip an
  upload after another process's sweep deleted the object. SN-U14 removed `get_bytes`
  from the port; a static guard (`test_control_plane_stores_nothing.py`) fails on the
  next control-plane whole read or temp tree.
- **Every purge writes an audit row** (`run_purges`, `run_purge_job_outcomes`;
  migration `455f6a7b8c9d`, which also adds `job_submissions.purged_at`): who,
  when, the filter, the job id set, and one outcome row per job. Normalized, not
  jsonb.

## Owner-selected run deletion

`POST /runs/delete/preview` and `POST /runs/delete` operate on an owner's exact
selected terminal Harbor runs, including successful runs, at most 200 per confirmation
(`MAX_SELECTED_RUNS`). The durable preview is
owner-bound and consumed once. Pending sharing requests, active regrades, retained replacement trials and
pending or running trial analyses keep their source runs ineligible; a retained regrade
selected in the same deletion does not, and confirmation purges each regrade before
the run it regraded (`_children_first`), so a source whose regrade failed stays. Public
canonical graded runs and recoverable group results are also excluded. The pending sharing
requests are Skill2Env's (`skill2env_share_requests`). Their withdraw route was removed on
2026-11-21, so a run one of them names stays ineligible until those tables are dropped. Owner
confirmation has no age cutoff; the admin bulk sweep keeps its minimum age.
The purge audit's `requested_by` names whoever confirmed: the owner here, or the admin who
deleted an idle benchmark. Benchmark deletion (below) reuses this path through
`freeze_deletable_runs`, which checks eligibility in chunks of 1,000 ids, freezes at most 200
with each regrade ahead of its source, and drops a source whose regrade fell past the cap to a
later round; it also passes `submitters`, so runs an admin launched on the benchmark qualify.

Regrade, analysis and run-group replacement admission hold and refresh the source job before accepting work that
reads its outputs; replacement admission refuses purged executions. Deletion holds the same job through cleanup and the outcome
commit; an admission that waits must recheck the source's purged state. Confirmation also takes the publisher's existing Harbor task-identity locks before job locks and reacquires them for each cleanup transaction. A publication that wins the lock makes canonical membership visible before deletion rechecks eligibility; deletion that wins commits its tombstone before publication proceeds.
Successful deletion removes the selected run's cached transcript projections, rewards and criterion results and
releases its trials' `artifacts_digest` roots. Trial identities, job tombstones,
spend and the purge audit remain. Ordinary readers cannot open purged trials; admin audit responses suppress the Harbor result and disable analysis in both list and detail views. Failed cleanup keeps those roots, and the
operation never deletes shared CAS objects or task bundles directly. A purged
CLI import cannot resolve its public snapshot or retained private original; the
projected-transcript reads reject its tombstone before reading cached text. The content sweep reclaims only unreferenced CAS content. See
[the Skill2Env removal](skill2env-authoring.md#removal-2026-11-21).

The completed-runs tables (`CompletedRunsTable`: a task row's graded runs, benchmark and custom
benchmark detail, in the Details cell) and benchmark Runs tabs (in the actions cell) put a `⋯` menu with
Delete run… on each finished run whose `submittedBy` is the viewer, for a writer
(`web/src/components/run-delete.tsx`, calling `previewOwnerRunDeletion` and `deleteOwnerRuns`
in `runs-client.ts`). Since 2026-11-21 it is the web's only run deletion, because the Skill2Env
task history panel and its bulk selection were removed.
It drops the deleted runs' cached job, log and trial reads through `forgetDeletedRuns`. It previews that one run,
confirms in place, and rereads the run lists after the delete. Another user's run, or one still
pending or running, shows no menu; when the preview refuses (409), the menu shows the server's reason.

## Deleting a task version with its runs (2026-10-12)

`POST /tasks/{id}/delete/preview` and `POST /tasks/{id}/delete`
(`services/task_deletion.py`) let the owner delete one private version (a shared one
may hold other people's runs, so it refuses).
The preview counts its runs, trials, benchmarks and run groups. Its runs go through
`preview_owned_deletion` and `delete_owned_runs` above (same files, same tombstones),
and the delete accepts only a token that previewed exactly this version's runs. Then
it removes the version's `custom_benchmark_tasks`, `run_group_tasks` (cascading to
slots and executions) and `repo_import_tasks` rows, and the `tasks` row; jobs and
trials keep their tombstones with `task_id` nulled. Any other reference that would
block the delete, read from the schema's foreign keys (`_blocking_columns`), refuses
it by table name, as do `access_grants`, `listing_sample_tasks` and `submissions`, a
queued or running run, and any job, trial, benchmark, run group, import or MCP intake
of another person (`_others`). Rows a cascade would take are read from
`CASCADE_OWNERS` (table to the column naming whose row it is and its scope column:
`mcp_intake` and `run_group_attempt_retry_requests` by `task_id`, `analyses` and
`run_group_operator_retry_requests` by a group the delete removes), and another
person's row there refuses too; a row whose author was deleted (NULL) counts as
another person's. Another judge someone added to the owner's run is the run's child,
not another person's run (`judge_added_to` in `owned_run_deletion.py`): its job and trial
never refuse the delete and are purged with the run, and its Add a judge request
(`CHILDREN_OF_OWNERS`) goes with the group. A version with more runs than one confirmation takes
(`MAX_SELECTED_RUNS`) refuses until the rest are deleted from the benchmark Runs tab or task runs. A
completed validity gate run's row goes with the version; the gate job's own row, with
its submitter and spend, stays. A queued or running validity gate run of the version refuses, since
its job names the task only on `validity_gate_runs`.

After reading the task row afresh, `_blockers` checks the remaining references
and saved analyses together in one query. It counts each referencing column
separately, even when several belong to the same table. `_others` checks ownership
in one query and, for a non-admin, checks the owner's published benchmarks in
another. Task and draft confirmation repeat these checks after locking the versions.

Each custom benchmark that loses
the member has its `updated_at` touched, as the other membership paths do; an archived benchmark loses the member too, since no route unarchives one and a refusal would keep the version for good. A predecessor whose `superseded_by_task_id` named the version is pointed at the version's own successor, so deleting v2 of v1, v2, v3 leaves v3 the one current version. A version deleted by another confirmation mid-admission answers 404. The owner's own `task_shares` grants and
`task_owner_trusts` go with the version (`OWNERS_OWN`); a test walks every cascade
from `tasks` and `run_groups` at any depth and fails on a table naming a person that
is in neither. A job that also ran another task's trial refuses too, since run
deletion purges whole jobs. Each owned run group pinning the version drops it from
`selected_task_count` and `planned_trial_count`; a group whose only member it was is
deleted. Deleting the group also removes its stored summary and any `run_group_activity`
row. `_others` checks the group's submitter even when the activity row's submitter is NULL.
Human-review rounds holding one of its runs go with its slots.
[Repository human review](repository-human-review.md#deletion) describes which
comparisons the deletion marks due. The confirm takes the task-identity lock, then the removed versions' review family keys
(`human_review_access.lock_review_families`, STA-900), then the version's custom benchmarks `FOR UPDATE` in
id order, then the `tasks` row and its run groups `FOR UPDATE` before its last check (a version
save locks the identity before its benchmarks, and a launch holds its benchmark `FOR SHARE`
before it needs the task, so this order meets both without a cycle), so a launch's foreign-key check waits for it, and a
reference that still lands answers 409 "preview again". An unknown task, or another
person's, answers 404 as the other task routes do. A failed run purge keeps the task
and asks for a fresh preview, which the page fetches itself. Removing the import row
means the next import reads the folder again and makes a fresh version. Tests:
`services/api/tests/test_task_deletion.py`.

## Deleting a draft with everything it alone holds (2026-10-12)

`POST /drafts/{id}/delete/preview` and `POST /drafts/{id}/delete`
(`services/draft_deletion.py`) let a draft's owner delete it. Another user's draft
answers 404. The delete works in rounds like a benchmark delete:
- **Runs:** each confirmation deletes up to 200 of the draft's finished harbor runs
  through `delete_owned_runs`, bound to the draft's lineage by `within_job_ids`. The
  lineage (`regrade_lineage`, shared with the benchmark delete) is the runs of its
  revisions (`draft_revision_runs`), the runs of task versions published from it, and
  every regrade and retry of those.
- **What stays for later:** a run still queued or running, a gate or quality check
  still queued or running, or a run past the cap keeps the draft (outcome `kept`,
  `remaining` > 0).

The final recount locks the draft's revisions so a launch cannot add a binding
between the count and removal. On every lane, before removing the bindings,
`_keep_runs_private` sets `owner_only` on each group pinned to a revision.
It sets the same flag in the job configuration and on retained trials for
draft runs with a task ID, including retries and regrades. Standalone draft
runs without a task ID keep their existing access.

The submitter keeps the group and the deleted job records. Other admins lose
access to the group and its draft jobs and trials. Organization membership
also stops granting job detail for a committed task in that group. If the
task is public, members still see the run in the list and can open its trial.
The usual key refresh removes the old grants from open pages.

With no run left, the same transaction removes, children first:
1. its submissions;
2. draft gate results;
3. validity gate results;
4. quality check runs;
5. gate history trials, rungs and history rows;
6. validity gate runs;
7. `draft_revision_runs`;
8. `run_group_task_revisions`;
9. the draft row (its `prompt_workspace_drafts` links cascade; the workspaces stay);
10. each private task version published from a revision, through task delete's own
    `remove_version`;
11. its revisions.

**Refusals** (409):
- a submission in review (submitted, in review or changes requested); an accepted or
  closed submission goes with a private draft, its reviews by cascade, and each deleted
  approve or reject comes off the contributor's counts (`review.CONTRIBUTOR_COUNTERS`,
  updated in SQL both ways); an earned status stays;
- a published version that is not private;
- a published version some other reference still holds (`_blockers` with the tables
  this delete clears, plus `_others`);
- a run of a published version that also ran another task, since run deletion purges
  whole jobs (`task_deletion.jobs_with_other_tasks`, the check task delete uses).

**What made it possible** (migration `d7e1a9c3b502`):
- The three draft keys (draft to current revision, revision to draft, revision to
  parent) are now `NO ACTION DEFERRABLE INITIALLY DEFERRED`. They were `RESTRICT`,
  which Postgres checks per row even when the key is deferrable, so the draft and its
  revisions could not go in any order.
- The append-only triggers on `draft_revisions`, `gate_history`, `gate_history_rungs`
  and `gate_history_trials`, and the sealed quality-run trigger on
  `draft_quality_check_runs`, still refuse every UPDATE. They also refuse every DELETE,
  except inside a transaction that ran `set_config('ge.draft_delete', 'on', true)`,
  which only `draft_deletion._remove` does.

On My tasks, each card under Drafts has a ⋯ menu with Delete draft… for a writer (`web/src/components/draft-delete.tsx`). It previews what goes (revisions, runs, private published versions with their `published_task_ids`), and a deleted draft's published versions leave the page's run selection. A confirm that keeps the draft says how many runs are left and when to delete again, or, when more remain than the preview counted, that runs started after it. The removal takes `task_deletion.lock_versions` first: identities, then review family keys, then benchmarks by id, then the task rows and their run groups; a version save and a launch take that order without the family keys. Only then does it lock the draft row, re-check the refusals (reading each published version fresh) and count the runs, gates and quality checks still live, so one launched just before the locks keeps the draft. A conflict during the removal answers 409 "preview again". Tests: `services/api/tests/test_draft_delete_api.py` (deleted in STA-107).

## Admission reads the small files, never the bundle (2026-09-29)

A 40-task apex-agents run group once made the API copy every task's whole bundle
into `bundle_root` before answering (9.5 GB, then a Cloudflare 524). Every submit
path now reads a task's small files through its layer manifest instead
(`ge_core.bundle.admission_view`): the rows of `ADMISSION_FILES` (`task.toml`,
the role Dockerfiles and Compose files) plus the Dockerfiles its executed Compose
build services name (`declared_build_files`, matched by exact path), and
each declared step's `steps/<name>/tests` Compose and Dockerfile (`step_files`, for
every step `declared_step_names` accepts, bounded since 2026-11-10 only by `MAX_BUNDLE_ENTRIES`), held in memory as a `ManifestTree` under per-file caps (SN-U2/U3), never written to a
temporary tree. For a non-on-demand task, a role with a prebuilt image skips its
Compose main service's build recipe, while still reading sidecar recipes; an on-demand
task reads its main recipe even when it names the image to build. Default role
recipes are selected after reading `task.toml`, so an unused oversized recipe does
not block a prebuilt role. A sidecar explicitly naming that same recipe still reads
it under its cap. Named step Compose
files may require a second bounded fetch to discover their build Dockerfiles.
Harbor's executed `docker-compose.yaml` names build recipes; `.yml` is still read for
validation but does not expand unused recipes.
An over-cap admission file is refused at submit with its path and cap on both lanes.
Expanded metadata views also allow at most 64 MiB of file bytes cumulatively
across the initial selection and both named-file rounds, with no file-count limit
(1,024 paths until 2026-11-10). Admission's image-source inspections on that view
(`_admission_sources`, `local_image_references`, `_retain_runtime`) run in a worker
thread, as Compose validation does.
Each batch is checked against the manifest before its files transfer; per-file
caps still apply, and an over-budget view is refused whole rather than truncated.
Image analysis also refuses the whole task after 262,144 dependency work items,
2,048 distinct references, an 8 KiB reference, or 4 MiB of candidate bytes.
Tokens, mount fields, dependency edges and projected argument substitutions count
before their results are retained. Stage dependency closure and source-recipe
ordering use explicit stacks, so deep chains stay within these limits without
depending on Python's recursion depth. Docker and GCP groups share a 1,048,576-work,
32,768-distinct-reference and 32 MiB candidate-plus-retained-reference budget;
GCP inspects and drains batches of at most 16 tasks before retaining another batch.
These limits apply to ordinary and on-demand images and do not truncate a launch.
The largest group measured against them, all 51 Multi-step SWE tasks (2026-11-20),
takes about 23 s of analysis in one process, most of it per-task file reading.
Stored-image inventory reports analysis and metadata-view size refusals as named,
non-retryable activity errors for ordinary and on-demand tasks. Submit paths keep
their early `JobSubmissionRefused` before mapping or publication.
Docker derives mutable and digest-pinned references from one inspection; unindexed
GCP group tasks reuse inspected references when retaining runtime metadata.
Docker groups check all candidate work and bytes before registry mapping, bootstrap
resolution or publication. Mapped reference outputs, including partial mappings,
remain subject to the retained-reference budget before publication.
Group facts retain bounded reference strings and approved maps, not task views.
`sandbox_image_admission` owns the compact facts and shared accounting; Docker and
GCP charge candidate bytes through the same ledger before retaining task facts.

A launch logs one INFO line per pre-flight stage with its elapsed ms:
`run-group preflight stage=` for `admission_files`, `image_map` and `publish_start`
(`sandbox._timed_stage`), and `lane preflight stage=contract_check` for a remote
lane's whole readiness check (`run_group_lanes.remote_lane_reasons`); for GCP Batch that
time includes the registry call only when the lane's settings do not refuse it first.
Each module writes them through its own `.stage` logger opened by
`ge_core.process_logging.info_line`, so they reach the log under the API's WARNING root
while an INFO call on either module's own logger stays below it; until 2026-11-18 the API dropped
them, and a 20 s campaign launch logged no stage. The contract-check line is written in
a `finally`, so a registry call that raises still logs its time.
Test: `services/api/tests/test_launch_stage_lines.py`.

`resolve_run_group_sandboxes` reads every stored task's admission files, 16 at
a time, because the bundle and never a stale row decides source approval (297);
`resolve_sandbox` and `_docker_frozen_images` read the
same view, and none of them takes a `bundle_root` any more. Regrade eligibility
(`stored_task_regrade_reasons`, used by `retry_grading_job` and the trial page)
reads `task.toml` alone. Trial detail materializes every visible task version before
reading their immutable bundles with at most four reads active; choices retain
newest-first order. Fatal own-version or storage errors cancel and drain the other
eligibility tasks immediately; request cancellation also awaits those tasks.
A legacy `put_dir` tarball is refused by name
(`LegacyTarballBundle`, pointing at `ge-ingest restore-layered`): the batch lanes
read through `sandbox._admission`, which turns it into a "refused at submit", as the
docker lane already did. When the store cannot be reached as a view opens (the GCS
adapter's transient failures after its retries, a token refresh that loses the network
included, whether as `TransportError` or the `RefreshError` a VM's credentials wrap it in), the read raises `TaskStorageUnreachable` (`services/task_storage.py`, which
asks the store's own `ObjectStorage.is_transient`, so no service names a backend's
exceptions), and
the API answers 503 "Can't reach task storage right now; retry in a moment." instead
of a 500 (2026-10-12). Every task-store read on a submit path goes through it: every
lane's admission view (`sandbox._enter_view`), a launch's draft manifest comparison
(`run_groups.with_task_drafts`), the continuation `task.toml` read
(`continuation.read_task_continuation`), the creation receipt of a version Skill2Env generated
(`generated_task_receipts.runnable_generated_tasks`), a regrade's `task.toml`
(`regrade.stored_task_regrade_reasons`, for `retry-grading` and a run group's Regrade)
and `POST /tasks/{id}/trust`'s view. The trial page reads the same regrade policy and
still renders, marking eligibility temporarily unavailable. Ingest now stores layered by default, uploads included,
and refuses a bundle containing a symlink with a `BundleError` (422). Since SN-U5 an
upload is never spooled or unpacked on the host: `routers/bundles.py` parses the
multipart body as it arrives and `services/bundle_stream.py` reads the tar.gz
member by member, storing each regular file at its content address; a link or
special file is refused by name, and so is a bundle that unpacks past
`MAX_BUNDLE_DECOMPRESSED_BYTES` (2 GiB, Q-SN2) or holds more than `MAX_BUNDLE_ENTRIES`
(100,000) members, each one counted, the archive root and repeated paths included. Its packed size has
no limit (2026-12-28: the 256 MiB cap dated from the first commit, with no incident behind it).
Unzipping stops where the gzip ends, so a gzip that ends inside a member is refused there and
nothing sent after it is held in memory. Since
2026-10-08 it also refuses tar extended headers (PAX or GNU long name) past 1 MiB before
tarfile reads them: global PAX headers summed over the upload, a member's own summed and at
most 8, a regular file at the archive root, a member name that is not UTF-8 or holds a NUL, a member path past 4,096 bytes, and a tree that lists more than the reader's
100,000 entries with its folders, counted as members arrive and before any parent is built. A parsed file past its read cap is a 422 naming it; a storage failure
mid-upload surfaces as itself, never as an unreadable archive. The archive readers run on
their own executor, so concurrent uploads never hold the threads their storage calls need, and each upload gets a reader as it starts, never a queued one. On 2026-10-29, with eight shared readers, four repository imports started 29 folders; the folders waiting for a reader kept GitHub read slots the folders being read needed, so every import stalled.
A full upload queue waits for the reader to consume a chunk or for the store to finish;
it never rechecks queue capacity on a timer. Reader-thread notifications enter the
producer's event loop, and cancellation still waits for the store thread to finish.
`se push` signs in with the key `se auth` stored (mode 0600); the CLI is installed as `ge` too.
With neither setting set, it reads `~/.config/se/auth.json`, else the older `ge auth`'s
`~/.config/ge/auth.json`, so nobody signs in again, and `se auth` writes the first. A set
`SE_CONFIG_HOME`, or `GE_CONFIG_HOME` when only it is set, is the one folder both read and
write, with no fallback (`ge_cli/_push.py`, `_config_homes`). `se auth` opens the login file
with `O_NOFOLLOW`, so a symlink there is refused and the file it points at is left
untouched. Before STA-85 (2026-12-01), it truncated the link's target and wrote the key there.
<!-- Review finding declined (PR 3090 r1): dated notes are this bundle's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->
`se push` uploads through an upload session instead of `POST /bundles`, so no task byte
crosses the web tier; a task whose file list is over the bridge's 1 MiB cap on that list
(several thousand files) still goes as one packed `POST /bundles`. `POST /uploads` takes the task's file list (path, sha256, size,
executable and optional hints for the task name and allowed globs), checks it against the bundle caps and
path rules, checks task-org permission read-only (`orgs.org_refusal(..., claim=False)`, 409) for new task names when a valid task name is given (deferring existing-task checks to finalize so identical-byte retries match `POST /bundles`) so an unknown or unauthorized org is refused before any file is sent, and records it (`upload_sessions`, `upload_session_files`, 24 hours, at most two
open per user. At the cap a further open replaces a session with no activity for ten
minutes, longest idle first, so an interrupted push never locks its owner out; activity is
the client reading targets or sending a file through the API (`last_active_at`). Bytes
sent to a signed URL never reach the API, so between the chunks it reads `se push` reads one target
(`limit=1`) once four minutes have passed without a request; a client that does not would
count as idle after ten minutes on one file.
A session whose row a request holds locked, as a finalize does while it reads files back,
counts as in use whatever its last activity, and the open does not wait for it.
With none idle the open is refused (429), so a push still going is never cut off. One
caller's opens are serialized on their user row (a no-key lock) so the cap holds across API
processes; the caller's expired sessions, and those finalized more than ten minutes ago
with their file lists, are deleted on their next open).
The bridge holds the list to 1 MiB for every caller, a key or a browser session; the
request model holds `allow` to 64 globs of 512 characters; and the open takes one of the
caller's two upload slots (`deps.upload_slot`), as a finalize does. The request model leaves
`files` without an upper item cap, so `open_session` (`_check_files`) enforces
`MAX_BUNDLE_ENTRIES` (`100_000`) and raises `UploadRefused` (422 string `detail`) instead.
There is no hourly limit on opens. The 1,000-an-hour cap on opens with a file to send
(`MAX_OPENS_PER_HOUR`, 429 with the wait) was removed on 2026-11-19 by EQ-40. No incident
is recorded for it. It came with the feature in #833, and its count lived in each API
process. `se push` opens one session for each task, and each open with a file to send is
admitted. Only the sessions open at once are bounded, by the cap above.
`DELETE /uploads/{id}` ends the caller's open session, which `se push` calls when a push
fails or is interrupted, and a finalize the platform refuses for its bytes (422) deletes the
session with the refusal. A session cancelled, refused or replaced as idle has its staged
files deleted at once (`clear_staged` on the names that start with the session's id). What
waits for the staging sweep: a file that arrives afterwards through a signed URL still
inside its 15 minutes, the files of a session that expired, and any the store refused to
list or delete (logged). Nothing caps the bytes signed for or staged by one user.
A file is skipped only when it is in one of the caller's own five newest versions of that
`org/name`, never because it exists in someone else's task. `GET /uploads/{id}/targets`
pages up to 100 needed files with a signed storage PUT URL each (`signed-put`), bound to
the file's exact size by `x-goog-content-length-range`. Storage honours that header on a
PUT and ignores it on the POST that starts a resumable session, whose URL would also be a
week-long bearer for the object, so no resumable session is signed; a
store that signs nothing names `PUT /uploads/{id}/files/{n}` (`put`), which streams the
body to staging and is refused where the store signs (the bridge streams that PUT as an
upload route, under the same slots, up to the 2 GiB a task may unpack to). While such a
file arrives its session's activity is refreshed every two minutes, so a long one is never
taken for an idle upload. A finalized session signs no more targets (404). The row is locked only to check the session and note its activity, and is committed before any URL is signed (signing is a call to IAM for each file); a target read also holds one of the caller's two target-read slots (`deps.target_slot`, 429 past them), apart from the upload slots. The CLI sends
each file in one PUT, read 8 MiB at a time, and sends a file again whole after a dropped
upload or a 408, 429 or 5xx answer from storage, four times at most; the platform key never goes
to storage. A signed URL lasts 15 minutes, so a file reached more than ten minutes
after its page was read gets its target read again (`start=<ordinal>&limit=1`). The CLI
sends the file its own list holds at the target's ordinal and refuses a target naming
another path or size, so the platform never chooses which local file is sent. That list is
read from the packed bundle `se push` scanned and ran its local gate on, not from disk again,
so a file edited since fails finalize's digest check, and the packed route sends that same
bundle. The pack writes a path that is a second hard link to a file already packed as the
regular file it is, and the list refuses a member that is not a regular file, so no path
the task holds is left out of an upload.
`POST /uploads/{id}/finalize` (holding an upload slot) reads every file back,
staged ones from staging and skipped ones from their content address, refusing any whose
sha256 or size differs from the list (422) or that was never sent, runs the byte scan on the
same pass, publishes the staged files, writes the layer manifest and then runs the same
credential check, parse and index as `POST /bundles`, repointing the pusher's benchmarks
as it does (201, or 200 when already indexed; a repeated finalize answers with the same
task, size and archive digest, the digest being that of the session's prepared file list, which
differs from the task's when the task was stored earlier with other file modes).
Both upload paths qualify a bare `[task].name` with the authenticated user's ID
before parsing and hashing the stored declaration. When an upload adds the org,
the stored declaration and any plugin or package stamp must fit the 256 KiB upload
limit. The task name hint at session open uses the same default for locating the
caller's own earlier versions.
If qualification or plugin versioning edits `task.toml`, finalize saves its
prepared digest and size on the session file after accounting for the original
transfer. The client can still write a staged file while finalize runs, so finalize
publishes the version it read back and no other (`publish_staged(version=...)`): a file
written again in between is refused (422) and its digest key is never written. Staged
copies stay until the task is indexed and are then deleted, so a finalize that failed
partway on a storage error runs again over the same files. A skipped file whose stored
copy is missing is refused by name (422), also on a store that finds that only on read.
STA-958 records only the needed files' verified bytes as zero-charge ingress when
finalize commits. A repeat finalize records no new bytes, and a multipart upload to
`POST /bundles` records the compressed bundle part.
The read-back takes files in order: those of at most 1 MiB are fetched from storage eight
at a time and then hashed and scanned one at a time (the scan has one time budget), a larger
file streams by itself, and a group's publishes run together, so a task of many small files
does not pay a serial round trip per file. Every refusal at finalize ends the session, a 409
for the task's org or an open draft included: a session is one push.

`test_upload_session_decisions.py` covers file-list decisions, session replacement and cleanup,
activity refresh, stored-file selection, task finalization and repeated results using synthetic
rows and content-addressed in-memory storage. Recorded lock arguments and transaction calls
show intent, not PostgreSQL locking. `test_upload_scan_decisions.py` exercises stored verdict
selection, recording and refusal handling with benign bytes or classified outcomes.

`POST /uploads` also accepts `kind: "trace_group"` (with `folder` or
`folder_id` and optional `label`, reusing the existing bundle caps and signed
staging targets). All five `/uploads` routes authenticate with `CurrentUser`
and enforce per-kind access in `services/upload_sessions.py`: `kind: "task"`
preserves `Contributor` role enforcement (403 for `Role.LAB`), while
`kind: "trace_group"` admits signed-in non-operators and refuses `admin`/`dev`
operators with 404. Only `kind: "trace_group"` skips credential-shape refusal
at finalize (D4 masks traces at conversion) and returns `TraceGroupRead` after
inserting an `uploaded` `trace_groups` row; `kind: "task"` continues to run
`member_scan` and `check_upload_secrets` and returns `BundleIngestResponse`.
See `okf/architectures/trace-data.md` for trace layout validation and
the notice that wakes the dispatcher.

Since STA-1574 (2026-12-24) `BundleIngestResponse` also carries `start_sheet`, the lines
of [ADR-0100](../adrs/adr-0100-a-start-sheet-says-what-will-start.md) read from the
archive just sent, on `POST /bundles` and on the upload finalize (`ingest_response`). The
upload is committed before the sheet is read, and a sheet that cannot be read is one line.
`POST /bundles/start-sheet` answers the same lines for a `.tar.gz` that is not uploaded:
contributor role, an upload slot, the size and path checks of `store_streamed_bundle`, and
no write to disk or the bucket: the files are held in memory for the answer, and past
`MAX_EXPANDED_VIEW_BYTES` of contents the answer is the one "could not be read" line. Its
`unread` names the files a stored copy's sheet reads that came empty, and `se` sends those
once more. `GET /tasks/{task_id}/start-sheet` answers the lines for a stored version the
caller can see (404 otherwise, 409 when no bundle is recorded), and waits for a slot of
`task_workspace._projection_semaphore`. The key lines are the caller's own.

The API runs `se push`'s credential check (`ge_cli_core.secret_scan`, shared with the CLI) on
what it stored, before anything indexes it (`services/upload_secrets.py`). `POST /bundles`
and `POST /skill-overlays` take `allow` globs; repository imports and analyses (of a round, a run group or jobs) take
none, so any finding refuses an imported folder or a report. The draft editor checks each
file it writes and each file a compile's mutations write, before the revision is stored, and
a private save checks every file whose bytes differ from the base version's at that path,
before it takes the task identity and row locks (a revision and a version never change, and
the locked rechecks refuse unless they are still the ones saved);
none of these takes globs, so a finding refuses the write, the compile or the save. Files
inherited unchanged are not checked again. That rests on the base having passed the check:
a version indexed before the check existed, or by a path that runs none (dataset
publication, review approval), carries its files as they were.

The upload and import scan searches every vendor token shape (`sensitive-key-policy.json`,
and its own `github_pat_` and `ya29.` shapes) behind the platform key's guard in place of a
leading `\b`: no ASCII key character or `-` right before it (`_scan_shape`, `_DASH_GUARD`).
A token's characters inside a base64url blob, such as a Codex reasoning record's
`encrypted_content`, are then no finding, while a token after a space, quote, `=`, `:` or `/`
still is. Masking (`scrubber.SHAPES` and the browser's redaction) keeps the policy's `\b`, so
a key right after a `-` is still masked wherever run files are shown. Each 4 MiB window
carries its 64 KiB overlap plus the byte before it, so a run at the overlap's start is judged
beside its real neighbour. Dotenv templates have a separate line buffer.
CR, LF and CRLF end a line. Other control characters stay in the line. The buffer holds up to
64 KiB between windows and finishes the last line at end of file. On longer lines the
scanner skips comments and nonsensitive assignments, remembers sensitive assignments
across padding and keeps enough of a possible placeholder to check its ending.
Before 2026-11-04 the scan used `\b`, which let a match start after
a `-` inside such a blob and refused an import.

The shared scanner searches each credential shape from its literal: a shape's leading
`\b`, or that guard, is checked at each hit rather than at every
position, which took a 607 MB run-inputs scan from 18.6 s to 4.1 s with the same verdicts
on 5,344 files (2026-10-29, in memory). A guard that binds only one alternative stays in
its regex, and near-misses past one text's worth finish with the shape as written, so the
scan stays linear. The JWT check remains separate. Deterministic parity and linear-time
checks run in the gate; the unchanged relative throughput threshold runs explicitly
with `uv run pytest packages/ge-core/tests/bench_secret_scan.py` outside default collection.

The check finds a credential file name, bytes that look like a credential (each file scanned
as it streams in, with no time limit; a repeated path is judged by its last copy, the one
stored; a file already in the store, such as a repository import's pointed file, is judged
by the verdict `content_scans` holds for its digest and size under the scanner's rules, and
read only when there is none), a Google access token (`ya29.`) only when its body holds a capital
letter or digit, so a placeholder such as `ya29.not-a-real-token` in a test or transcript
passes, a platform key under this deployment's prefix, auth set in a `.npmrc` or `.pypirc` to anything but nothing or
`${NAME}` (its key matched in any case and its deeper-indented continuation lines joined,
as Twine reads `.pypirc`; one pair of outer quotes dropped, or the value cut at an unescaped
`#` or `;`, as npm reads `.npmrc`), a sensitive name, quoted or bare, in a dotenv template
(`.env.example`, `.sample`, `.template`, `.dist`, read a line at a time as python-dotenv
reads it: CRLF, quotes, an unquoted ` #` comment, an unclosed quote judged a literal) set to
anything but empty, `${NAME}` or an obvious dummy (`changeme`, `xxx`, `<...>`, `your-...`),
and a literal string, or any list, table or other non-string value, under a
sensitive `task.toml` key. Only `${NAME}` and `${NAME:-}` name a
secret without holding one; a nonempty default is a literal, used whenever NAME is unset. A
`task.toml` past 256 KiB is refused unread, whatever `allow` says, so it never reaches the
parse; a root `task.toml` (or `<folder>/task.toml`) whose declared size passes that is not
scanned as it streams either, only flagged, and `se push` refuses it the same way before uploading; so is one, once read, with more
than 64 dots in a key or table header or arrays and inline tables nested past 64 deep
(strings, comments and values are skipped). The draft editor applies the same bound before it
parses a `task.toml` on a write, a settings save or a compile. A `task.toml` that is not UTF-8 or not valid
TOML is refused too (any error tomllib raises, its integer-digit limit included), since a
analysis or skill overlay never parses it again and its keys would otherwise go unchecked. Every key is checked for a credential name, its
escapes decoded in one linear pass. The upload's own tar reader refuses extended headers past
1 MiB, a member carrying more than 8 of them, any link, and any sparse member (old GNU, or a PAX record with a `GNU.sparse.*` key),
and counts every extended header against the unpacked-byte limit, never in the reported size.

The server opens no archive the task holds. Each `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`,
`.tar.xz` or `.zip` is one finding ("nested archive not scanned on the server; scan locally
with se push or allow it"), which the glob `X!*` allows along with everything in X, so a task
holding `environment/repo.tar.gz` pushes with `--allow 'environment/repo.tar.gz!*'`. A repository import, which reads the owner's own repository and passes only its `se.toml`'s `[scan] allow` globs, does not count an archive as a finding (`check_upload_secrets(archives=False)`, `repo-imports.md`). `se push`
opens nested archives on the author's machine, under one budget per shipped archive (512 MiB,
100,000 members, 3 levels, 120 seconds, with skipped members, headers, zip directories and
each archive opened charged) and parsing bounds: zip directories counted and capped at 64 MiB,
members only stored or deflate, compressed tars opened by their magic, xz held to 80 MiB; a
nested hardlink or symlink is checked by its own name.

An `allow` glob is matched against a finding's path, kept apart from its diagnostic. At most
64 globs of at most 512 characters are accepted (`se push` and `se skills push` check that
before packing, `POST /bundles` and `POST /skill-overlays` before reading the body), matched as one compiled pattern whose work past a budget refuses the push.
Findings a glob names are kept apart from refused ones. Each kind is listed up to 1,000 or
1 MiB of text, and the rest are counted in a separate field (`omitted`). Any refused finding
refuses the upload with a 422 that names the first ten and how many more, so nothing is
indexed. The byte check uses the scrubber's shapes except its PEM and JWT forms, whose search
time grows with the square of a hostile input: a PEM key's BEGIN line alone is a finding, and
a JWT is found at each word boundary by a linear search. The stored files stay in the CAS
unreferenced, as after any other refusal. Forks and drafts derive a new
manifest from the parent's entries (`derive_bundle`) and compute the Harbor
digest from entry digests over a skeleton view (`parse_view`): `fork_task`,
draft seed, fork draft, file edit, compile, revert, the draft gate's static
checks and the review seal read no file outside `PARSE_FILES`. Tests:
`services/api/tests/test_no_local_task_data.py`.

A role that names a `docker_image` contributes that image and not its
role-level Dockerfile's `FROM` lines (`task_runtime.image_references`, 2026-09-30). Harbor
pulls a set `docker_image` and never builds that role's Dockerfile
(`should_use_prebuilt_docker_image`; the separate verifier always starts with
`force_build=False` and GE never sets it for the agent), so an unbuilt base is
not an image to map. Compose sidecars that build still contribute their external
dependencies even when the main role uses a prebuilt image. Ordinary inventory
uses each executed Compose service's build arguments and target with the canonical
reachable-stage closure; explicit main builds replace the implicit role recipe.
Key-only Compose build arguments need a usable Dockerfile default when a selected
dependency uses them; otherwise both lanes refuse submission before mapping.
For Docker and GCP Batch, `dockerfile_dependencies` expands `$NAME` and `${NAME}`
in reachable `FROM` sources under the image work and byte limits. Except for the
[automatic platform arguments](per-task-image-builds.md#admission-and-execution),
a caller value takes effect at its `ARG` declaration before the first `FROM`.
Caller values are literal and override defaults. Otherwise the last default wins,
including `ARG NAME=` for an empty value. A bare `ARG NAME` keeps any previous
binding. Defaults use the bindings visible at declaration. Unused defaults stay
unexpanded and the parser does not read the controller environment.
Ordinary inspection shares each Compose document between image and build analysis,
reading and parsing it once per inspection.
Root and step service images also come only from the executed `.yaml`; `.yml`
contributes validation inputs. Shared recipes are decoded once per resolved path,
with dependency results reused for identical build arguments and targets within
that inspection; different options retain separate results.
Strict on-demand validation is unchanged, including its refusal of `.yml`.
FrontierSWE v2 pins both images per task, and all 34 tasks
were refused by the gcpbatch lane over 19 unbuilt bases (`ubuntu:24.04`,
`nvidia/cuda`, ...). Tests: `services/api/tests/test_sandbox_preflight.py`
(fixture `data/frontier-swe-v2-flash-fs`). `FROM` lines are read instruction by instruction, so a
heredoc body's Python `from pkg import name` or SQL `FROM table` is not an image
(2026-10-12; it once made `vpp-loss-divergence` name a `megatron.core` image no registry holds);
a Dockerfile that does not parse is read line by line, as before. Compose `build:` services and `COPY --from` / `RUN --mount from=` are images to map too
(2026-10-28, job da7d9671: apex-swe's `collector` is built from
`environment/collector/Dockerfile`, `FROM apex-swe-collector:0.1.0`, which was never in
the job's `images` map, so the VM asked docker.io and was refused in one second).
`task_runtime.image_references` reads every Dockerfile a compose `build:` names
(`image_sources.compose_builds`, with its `args` and `target`) and every Dockerfile's
bases through `image_sources.dockerfile_bases`, which keeps each `FROM` as before and adds
what `dockerfile_dependencies` resolves. A compose `build:` service is built whatever
`docker_image` says, so its bases are mapped even for a prebuilt role. The refusal is the
existing one: an unregistered base now stops the gcpbatch and docker lanes at submit,
naming the image, instead of failing on the VM. Tests: `test_sandbox_preflight.py`
(`test_a_compose_build_services_dockerfile_base_is_a_local_image` and the three after
it), `test_image_sources.py` (`test_the_lenient_and_strict_collectors_name_the_same_bases`). Admission reads the bundle, but a
task indexed before this change keeps the old list in `runtime_image_references`,
which the dataset-images inventory still reads; re-index it with
`uv run ge-ingest task-runtime-backfill --force --dataset-id <uuid>` (this also clears a
false heredoc reference and adds compose-build bases: gitlab-tasks, apex-swe and lhtb were
indexed without theirs). The backfill also sets `tasks.case_key` from
`[metadata] case`, as indexing and minting a draft's task do; the Analyze board pairs a
case's graders by it. It sets the `declared_*` limits too, which nothing reads at submit
(`okf/runbooks/dataset-image-readiness.md`). Since
2026-10-12 a step whose verifier runs separately is a role too, keyed
`steps/<name>/tests` (`image_sources.step_verifier_roles`), with the environment
table Harbor picks for it; a multi-step task indexed earlier needs the same re-index.

## Task Compose permissions (2026-10-28)

Import, fork, submission and Docker startup use one role-aware Compose policy across plain,
digest-pinned, and source-built task environments. `NET_ADMIN` is permitted for
task-owned firewall rules. A dedicated verifier definition resolved by Harbor
may also use boolean `privileged`, `cgroup: host`, and validated stack `ulimits`.
Root and separate step verifiers use that policy even when the job grades in
place; shared verifiers and a fallback to the agent environment retain the agent
policy. The role does not depend on a service name, dataset, image source, or
whether GCP calls the outer VM an agent or grader phase.
Legacy stored bundles are rechecked before runtime image discovery, mapping or
publication on Docker and GCP, for individual and grouped submissions. Recipe
discovery uses the same bounded YAML parser before inspecting build options;
shared Compose paths, caps and step enumeration live in `ge_cli_core.task_layout`,
with compatibility exports from the existing bundle and instruction modules.
Docker groups close each view after retaining compact image facts and check the
whole group's candidate budget before mapping any images.
Compose validation runs in a worker thread; cancellation drains that worker before
the admission view closes. Source approval, which parses every step recipe's Dockerfile,
and the per-step task.toml checks also run in worker threads; the admission view is an
in-memory tree, so a thread a cancelled admission leaves running reads nothing its exit removes. A selected build dependency that needs an unresolved
Compose build argument is refused before image mapping or publication on both
lanes, rather than dropping its base from inventory. Inventory never reads the
controller's environment to resolve authored arguments; known Harbor context paths
include `${CONTEXT_DIR:-.}`.

When any baseline or phase needs allowlist or no-network, admission, resource
parsing, and startup refuse `NET_ADMIN` in services sharing Harbor's firewall namespace, including
`main` with named networks and transitive `network_mode: service:...` joins.
Helpers with their own network namespace may retain `NET_ADMIN`. These phases
refuse `privileged: true` anywhere in loaded authored Compose because host
authority can change that firewall from another namespace; cgroup and stack
settings remain permitted. Wholly public environments retain both permission profiles.

Other malformed Compose, host-path/socket, device, and network restrictions
continue to refuse import or fork with the file and reason. The same runtime
check runs before Docker source builds or container startup; generated image
overlays remain trusted platform inputs. Runtime Compose validation runs in a
worker thread so parsing does not block Harbor's event loop; source builds retain
the post-build check of live authored files. Legacy directory-import dry runs and
unchanged-digest resumptions report parser refusals as `unparseable` before task
or image writes rather than reporting a successful import. These checks do not
claim host isolation for a privileged verifier; see the accepted scope in
[the security threat model](security-threat-model.md).

For an agent service with `privileged: true`, API admission and worker launch on
Docker, GKE and GCP Batch check the task author's lineage. They allow an accepted
version, a curated benchmark or a version whose author owns each unreviewed
ancestor up to acceptance or a curated benchmark. The worker resolves the gate
or draft before the job's task slot. Sysbox alone skips this lineage check.
Privileged verifiers still need separate approval.

A task may opt its own agent environment into the boolean `privileged` key, or into
`runtime: sysbox-runc`, with `[metadata.ge] privileged_environment = true` (2026-11-09,
Sysbox 2026-11-10), for example for a Docker-in-Docker daemon. Import, admission, resource
parsing and Docker startup read the flag from task.toml through
`privileged_environment_unlocked` and open only those two keys, only in `environment/`; a
non-boolean `privileged`, or any `runtime` but the exact string `sysbox-runc`, is refused
(`runtime` stays refused without the opt-in and in verifier services), and so is the opt-in
whenever the agent environment has an allowlist or no-network baseline or phase, by the
task's declared policy even where the host gives Harbor no egress firewall. A privileged
service controls its VM, the grader on it included, so its results are only as trustworthy
as its agent; a Sysbox service maps container root to an unprivileged host user and sees no host devices (measured once on the Batch image, not a proof of isolation), and needs a Sysbox host (on the GCP Batch lane a
boot image baked with `scripts/bake_batch_boot_image.py --sysbox`, mapped to the dataset's
org), and fails to start without one. A gate job (Harbor checks, nop/oracle ladder) or a draft
run carries no `task_id`, so the worker's `store.task_org` resolves the org as the image publish
does (`publish_org`): from its `ValidityGateRun` (task, or draft revision's draft) or its
`DraftRevisionRun` (2026-11-12; before, these jobs booted the stock image, and a Sysbox task's
Harbor checks failed with `unknown or invalid runtime name: sysbox-runc`).

Tasks needing a newer host kernel declare `[metadata.ge] host_kernel_min = "6.12"`
(`MAJOR.MINOR`). Bundle ingest (`bundles.parse_bundle` before `validate_task_compose`
and via `inspect_task_runtime` -> `BundleError`, syntax-only), explicit GCP Batch
admission (`sandbox._gcpbatch_toml_admission`), omitted `sandbox` on default
`GE_RUNNER__ENVIRONMENT=gcpbatch` (which checks only `host_kernel_min` via
`_admission`, keeping keyless tasks and unreadable/legacy/oversize bundles identical
to `(environment, {})` on `main`), run-group admission (`sandbox._task_step_facts` /
`resolve_run_group_sandboxes`), and the Batch runner (`_derived_shape` / `_submit_shape` /
`preflight_reasons`) all enforce the declaration fail-closed: malformed values or missing
`GcpBatchSettings.kernel_boot_images` (`GE_GCPBATCH__KERNEL_BOOT_IMAGES`) entries refuse
publish (malformed only) or admission/submission (malformed or unmet) instead of falling
back to the default boot image. Valid floors are preserved in
`environment_kwargs["host_kernel_min"]` (`"host_kernel_min"` is registered in
`run_group_lanes.py` `per_task_kwargs` so mixed-floor run groups pass `_resolve_sandboxes`).
Because a published task revision and any fork copied from it (`forks.fork_task`) embed their
existing `task.toml`, already-published tasks and forks must be republished / refreshed to
opt into `host_kernel_min`.

## Docker lane stages digest-pinned public images (2026-10-02)

The Docker lane admits an approved `metadata.ge.source_images` target or a
digest-pinned `docker_image` from any registry, not only the central one
(`sandbox._docker_image_facts_from`; approval already requires
`<host>/<repo>[:<tag>]@sha256:<64 hex>`; a pinned `docker_image` needs no approval,
as on gcpbatch). The worker pulls that exact digest
(`local_image_staging.stage_local_images`) without its central-registry
token, tags it under the task's name
unless the name contains a digest, and before Harbor starts requires the
local image to carry that repository@digest for the platform it was pulled for;
a mismatch or a missing RepoDigest is `LocalImageUnavailable`. Central refs keep
their old path, and bare tags still need a central binding. terminal-bench-4
`bun-sourcemap-leak` (`docker.io/oven/bun@sha256:fdc3d9dd...`) was refused at
submit before this. Tests: `packages/ge-core/tests/test_local_image_staging.py`,
`services/api/tests/test_sandbox_preflight.py`.

The local runner's `GE_RUNNER__CENTRAL_REPOSITORY` setting chooses the central
repository for staging; its default remains `CENTRAL_REPOSITORY`. The Batch VM
constructs its runner from phase arguments and keeps the default.

A tag beside the digest (2026-10-28): `<host>/<repo>:<tag>@sha256:<64 hex>` counts as
digest-pinned in source approval, Docker-lane submit and staging
(`source_approval.image_digest`), because `docker pull` ignores the tag. Identity checks
compare `source_approval.pinned_image`, which drops the tag, since Docker 29 records the
pull as `<repo>@sha256:...` (probe in `.notes/plans/probes/2026-10-28-tag-digest-refs/`),
and BuildKit's source policy is given that tagless form. Until then every DeepSWE 1.1 fork
(`public.ecr.aws/d3j8x8q7/swe-bench-202605:<tag>@sha256:43ce...`) was refused at
Docker-lane submit as not digest-pinned. GCP Batch already ran these images.

A shorthand pin (2026-10-30): a digest with no registry host, such as
`condaforge/miniforge3@sha256:...`, takes its registry row when one exists. With none, the
Docker lane stages it under its full `docker.io/` name and GCP Batch leaves it to Docker at runtime
(`image_bindings.pulled_at_runtime`), on every submit, group and retry path; neither waits
on a publish.

When a task names a digest under an alias that maps to a different registry
repository, both Docker and Batch stage the mapped digest without tagging the
digest alias. A repository alias containing `@sha256` needs a digest-pinned target,
which may be another digest of the image (2026-10-30): both runners, direct stagers and
pinned overlays refuse an invalid or unpinned target before pulling or replacing the
alias. Bare `sha256:` image IDs
remain distinct from repository manifest pins. Harbor's pinned environment resolves
the task's prebuilt image,
Compose services, image mounts and build contexts to the staged reference.
Batch phase receipts inspect that staged reference and retain the task alias as
the image-digest key, including when a lock repeats the alias.

### Platform on a non-amd64 host (2026-10-05)

Images published to the central registry are linux/amd64 only. On a host whose
platform is `linux/amd64` staging is unchanged (no manifest lookup, pull
`--platform linux/amd64`). On any other host (Apple Silicon: `linux/arm64`),
staging reads the image's manifest (`docker manifest inspect`; the host platform is the daemon's, from `docker info`), skips
attestation entries, and pulls the host's own platform when the index has it,
else a manifest platform the local `default` builder lists as runnable
(`docker buildx inspect default`)
with the warning "image is linux/amd64 only; running under emulation on
linux/arm64". An index with no platform the host can run raises
`ImagePlatformUnavailable` (a `LocalImageUnavailable`) naming the platforms and
how to enable emulation. `PinnedDockerEnvironment` then reads each staged
alias's platform from the daemon and writes `platform:` on every service that
runs the image or builds from a Dockerfile or build arg naming it; a service
needing two platforms, or declaring a different one itself, is refused, whether or
not the image's platform is the host's. The declared value is compared as `os/arch`:
`linux/arm64/v8` and `linux/aarch64` both name `linux/arm64`. A single-manifest image, for which staging
chooses no platform, is checked after the pull (`_verify_pulled`) for a central image
too. A cached
non-native variant is pulled again at staging so a native one replaces it. A
digest the task names itself (no alias) is not given a platform. GCP lanes run on amd64 and take none of these paths.
Tests: `packages/ge-core/tests/test_local_image_platform.py`.

## Related contracts and evidence

- [Outcome classification](run-outcome-classification.md) owns ingest decisions.
- [Worker operations](../runbooks/worker-loop.md) owns job workflows and recovery.
- [Credential vaulting](oidc-byok-vaulting.md) and [gateway routing](platform-gateway.md)
  own role selection and runtime model access.

This page was reconciled against services and their frontend consumers. It does
not certify a fresh benchmark run or claim completion of canary/quota admission
work retained in private Ticket 174.

## Read-only bulk task results

`POST /runs/by-tasks` is a bounded result read for the benchmark Tasks view, not
a submission surface. It accepts unique visible task ids, caps the requested
task-by-row product, and returns completed graded runs under the existing
principal visibility rule. An optional `offset` continues each requested task
through the same bounded query; dataset membership is read only for task versions
on that page. Expanding all visible tasks therefore creates no
jobs, changes no frozen selections, and has no effect on retry or regrade
lineage. The response includes each run's persisted evaluation configuration so
reasoning effort and judge identity come from retained evidence rather than a
new launch default.

Beside each task's page the response carries per-viewer totals for the configurations of
that page's runs (2026-10-20, `services/run_totals.py`):
- **Counts:** trials, graded trials and solved successes (`trial_outcomes.solved`).
- **Best grade:** the best grade (the task's mean score) and its trial.
- **pass@k:** `binary_pass_at_k` (Harbor's estimator and ladder, as the leaderboards use) over the solved flag, not over the grade.

They are summed from stored `trial_outcomes` over every eligible run the viewer may see
(`job_visible_to` and `trial_visible_to`), not just the page. A total is keyed by task
version and the public configuration digest the run rows carry, adding up stored digests
that share one public digest. The response also returns `grade_counts` (trials whose run
has more than one grade the viewer may see) and `scores_updating` / `scores_stale` (the
family's projection is queued, or its last attempt failed).

The [public Benchmarks page](../datasets/custom-benchmarks.md) applies the public
team scoring rule to its configuration totals on every lane. A visible team grade
without proof stays separate even when its job also has qualifying trials.
The signed-in task history keeps the per-viewer totals above.

A split row takes its model, harness and reasoning from its own configurations.
Without one, those cells show dashes. An unsplit run with unresolved identity
still shows its configured model, harness and registry-validated reasoning effort.

Ingest reads root or `steps/*/agent` trajectories and preserves explicit ATIF
reasoning effort or Codex session `turn_context.effort` as a public-safe retained
projection. Collection and run projection validate explicit efforts against the same
harness launch-option registry, including harness-specific choices.
Run tables prefer those recorded efforts over omitted launch options;
an unspecified effort is labeled `Not recorded`, not a claim of provider behavior.
A session file over the per-file byte limit, the 1,024-file ingestion cap, and
malformed events keep already observed effort; the
projection records available evidence without claiming every turn was readable.
One session file or step trajectory is read up to 64 MiB (`MAX_INGEST_JSON_BYTES`),
with no byte total across files; an oversize session file leaves usage unknown while
later files are still read. The session-file and 4,096-entry traversal budgets span all
trials; every visited local or manifest session entry consumes traversal allowance, including
nonmatching files and directories. Exhaustion preserves ATIF metrics and explicit
effort while leaving incomplete session usage unknown. Local session reads reject
symlinks and special files without blocking; unreadable step inventories leave
optional metadata unknown. Oversized JSON integers are malformed session events.
Ingest streams each trajectory and Codex session once for metrics, effort and agent
identity; session limits also bound cost and token parsing across the job.
`retained_agent_metadata` owns these bounded readers; `retained_job_metrics` owns
post-trial aggregate reconciliation. Manifest session paths stream before the cap,
without a whole-tree glob or sort.

For each Codex rollout, `_session_metrics` adds the last cumulative counts of
each segment. A change of session ID or a drop in any comparable input, output
or total count starts a new segment, even if another count grows. A counter
missing from a segment stays unknown in the combined snapshot. The reader
records at most one snapshot per file, keyed by its first session ID or,
without one, its filename. For copies with the same key, the largest combined
input count wins, with the later snapshot winning ties.

Missing job cost falls back to retained trial costs only when the expected trial
count is complete and every trial has a measured cost. A zero fallback requires
explicit ATIF totals; default Harbor and gateway counters do not prove free usage.
Run and run-group readers share the same bounded trial-cost query; existing job
totals take precedence. Recorded trial subtotals keep partial coverage even when
no trajectory metadata is available. Run-group totals use complete receipts, while
the retained usage summary and retry spend still include known partial amounts.
Runs reads a provisional job amount through retained usage while coverage is partial.
Measured cost (including zero) with complete trajectory coverage can replace a provisional
amount or a historical zero in the Runs read. Replay preserves the stored amount.
Run-group summaries preserve retained estimates when a historical job cost is a
placeholder zero. Zero establishes recorded aggregate scope only when the retained
summary proves a job-scoped zero or complete measured zero coverage; positive
recorded costs keep their independent authority across grading retries. Group currency
uses those same proven receipts, and combined summaries claim aggregate recorded
scope only when every constituent has authoritative cost; mixed groups keep estimates.
Run rows retain token usage, recorded spend and separate estimates from every
execution receipt, including superseded attempts. Grade, configuration and visible trial authority
still use the successful replacement. Stored job receipts retain aggregate scope;
missing sibling receipts or metadata leave known usage visible with partial inventory.
Retained ingestion preserves a positive recorded job aggregate when trial amounts
are missing or smaller, including on re-ingestion without fresh job cost stats.
Its cost projection identifies the job scope without assigning dollars to individual
trajectories or promoting token coverage. Explicit harness estimates clear a copied
cost only when complete retained costs and the original contexts agree on the amount;
agent evidence cannot identify a grader job's aggregate as that copy. Positive job
gateway receipts remain at job scope when multiple trials prevent allocation.
Re-ingestion preserves recorded trial costs over absent or weaker evidence and keeps
CostAttribution consistent when an explicitly identified old estimate is cleared.
Harbor context counts must match retained trajectory inventory before their token
or cost aggregates can establish complete coverage, including nonzero subtotals.
Harbor totals containing a zero without retained cost evidence remain partial across
steps and job trials. Exact legacy copies are cleared from Trial, CostAttribution and
Job totals; independently recorded aggregates, provider receipts, explicit ATIF zeros
and complete positive Harbor contexts remain recorded.
Step trajectories are parsed one at a time, with no byte total across them; one over
the per-file limit is not opened and leaves complete totals unknown.
Multi-step usage includes every expected step directory, preferring step trajectories
when a root summary also exists. Complete totals require every step to report the
field; known subtotals carry explicit trajectory coverage. Per-call ATIF metrics
or the last cumulative Codex session usage can fill missing sealed totals without
adding the overlapping sources or charging reasoning tokens again. An invalid or
missing harness-estimated sealed cost falls back to complete per-call costs,
keeping their estimated provenance. Session usage
shares the ingestion's byte and file-count limits; exceeding them preserves sealed totals
and leaves missing usage unknown. Split Batch
jobs read the source agent phase, never the grader's trajectory.

A separate cost estimate rates known usage against the model's frozen JobModelTarget
or JobGatewayRoute prices in the database. Where historical runs lack a frozen
price, worker ingestion and CLI imports can use the existing cached model catalog.
That fallback is labeled current advertised catalog API pricing, with its endpoint,
freshness and observation time; the retained projection keeps the rate snapshot.
The estimator preserves recorded costs and cache rates and matches canonical model
identity. Catalog reads, including failures, are reused only within one job or import
transaction and only for the same anonymous or platform provider source.
Frozen target and route reads are also cached within ingestion; configured API
catalog keys are passed to worker and CLI ingestion catalog lookup; CLI
constructors also use the configured refresh interval. Unknown cache-write attribution
prevents token pricing when its rate differs from ordinary input pricing.
A list or page read never requests a provider catalog. An explicit OpenRouter route
prefix selects its catalog; otherwise retained model-provider evidence supplies the
catalog for an unprefixed vendor/model identity.
Harbor ATIF costs explicitly tagged `litellm_estimate` stay estimates, including
the copy Harbor writes into its context; they never become measured spend.
Untagged ATIF dollar values remain recorded evidence, not a provider-billing guarantee.
Cache creation/write counters use their harness-provided extra key and frozen cache rate.
Per-call write aliases aggregate once only with complete coverage; an incomplete
write count leaves its estimate absent rather than assuming zero.
Missing usage or pricing reduces coverage. Context pricing tiers and non-token
fees are excluded and stated in the pricing basis; an estimate is never written
as measured cost or billed spend. Run, trial, private/public round and run-group
projections carry the same usage coverage and separate estimate. Grader-only
retries count the original agent execution once. Same-job receipts match the exact
trial. Across ancestor jobs, task receipts are attributable only when both jobs
have one trial for that task; ambiguous ancestors remain unknown instead of
charging sibling usage to every round. Historical rows require retained
artifact re-ingestion or a scoped retained-metrics backfill to gain this projection.
Matching protected receipts can add a missing retained-usage projection during replay.
Replay uses the ordinary ingestion proof for copied harness estimates before
labeling a positive stored job cost as recorded spend.
This backfill preserves receipt identity, grades, agent costs and ingest timestamps.
A matching replay can raise recorded gateway judge spend. Conflicting receipts do not
gain usage. Persisted trajectory metadata contains only
supported bounded metrics and model identity. Malformed optional identity stays unknown.
Provider registry prefixes match frozen rates for native CLI model names. Unknown
cache usage prevents pricing when a separate cache rate could change the charge;
a rejected token estimate preserves an available harness estimate. SQL aggregates
validate numeric bounds before casting and retain other known metrics on overflow.
Mixed historical rounds or groups keep known estimates while marking missing
trajectory inventory; their denominator covers only inventoried trajectories. Trial
review, the task page's Runs section and group views preserve estimate and partial labels.
Completed graded-run tables, in the app and on the public site, show an estimated cost as the bare amount (since 2026-12-19, no “estimated” word); the cell's tooltip
carries the full label (“· partial” for a partial cost, with no trajectory or run counts) and the pricing basis.
Rendering never turns missing cost into zero. Groups without a completed Job summary
aggregate retained Trial evidence in one batch, preserve unknown sibling inventory
and deduplicate source-agent receipts. Individual and summed token counts must fit
the database's signed 64-bit range; malformed legacy counts remain partial.
Recorded and estimated cost aggregates must remain finite; an overflowing total is
unknown with zero coverage while valid tokens and independent receipt evidence survive.
The test database rebuild guard does not count a NULL backend_type. A visible
backend other than an autovacuum worker, including a logical replication worker,
still blocks it. Teardown uses ordinary DROP, never DROP WITH (FORCE).
Local and manifest-backed trials enumerate at most 1,025 immediate step entries
before sorting; more than 1,024 leaves retained metadata unknown, including a root
summary that cannot establish the oversized inventory’s completeness.


A task row tracks its task across versions (2026-10-12): the graded-run count
(`task_graded_counts`), `POST /runs/by-tasks` and `GET /runs?task_id=&all_versions=true`
read the runs of every `tasks` row sharing the asked task's `org/name`, so a re-imported
version still shows the earlier versions' scores. All three also take the runs of forks
returned to that task ("Returning a fork's runs" in `okf/datasets/custom-benchmarks.md`).
Each run is still filtered by
`job_visible_to` against its own version (an optional `candidate_job_ids`, which must name every job
the caller tests, limits the shared and organization runs it builds to those jobs since STA-1351, and
a call without it is unchanged), so another user's private version contributes
nothing, and an asked id resolves to its family only when the caller can see that task
(`visibility.visible_to`), so a hidden id reads nothing. The batch reads each family's
runs once however many of its versions were asked for, then pages them per asked id. Every run row carries `task_version`, and the expansion table's Version column shows it
(`v3`) with no mark for the row's own version. Plain `GET /runs?task_id=` still reads one version.
`GET /trials?task_id=&all_versions=true` (2026-11-30, STA-114) reads the trials of the same
family through the same `family_task_ids` join, and `trial_visible_to` still filters each trial.
Each `TrialRead` row names its `task_version` (`family_versions`, next to `run_family`: a returned
fork's is its parent's). The task page's Runs section pages through the trials and the
visibility-filtered `GET /tasks/{org}/{name}/versions` concurrently. It uses the versions
to match bundled corpus runs even when a version has no API trials. For a version named
only by a trial, the page confirms task visibility with `GET /tasks/{task_id}` before adding
matching bundled runs. A moved page boundary restarts once immediately, and a second mismatch
surfaces the error. Changed totals and unexpected duplicates use the shared query retry. Plain
`GET /trials?task_id=` still reads one version.
<!-- Review finding declined (PR 3053 r6): dated, ticket-cited notes are this note's convention
on main; the "timeless language" line is a plugin checklist, not a repo rule. -->

Two of these statements pin their plan with `plan_as` (`ge_api/db/plan_mode.py`,
2026-11-17), so a connection's sixth run no longer moves them to a slower plan. The
graded-count statement of `task_graded_counts` runs under `force_custom_plan` for every
caller (`audience_graded_counts` shares `_graded_counts_for_clauses` for the identity-free
`"signed_in"` and `"evidence"` baselines; since STA-1511, `canonical_task_counts` uses
`all_audience_graded_counts` to compute `"public"`, `"signed_in"`, and `"evidence"` plus
non-baseline `override_candidates` in one `force_custom_plan` statement scoped via
`agent_receipts.superseded_among`, and passes those candidates into `batch_task_graded_counts`
so per-viewer queries share one candidate-scoped `_shared_job_ids` CTE and recheck
`JobSubmission.purged_at IS NULL`, in
[Zero display sync](zero-display-sync.md)): since STA-408 the signed-in baseline builds
`shared_job` as one family-filtered set joined into the count statement, so its plan no longer
carries the per-row lineage walk and a returned fork is included through its parent family;
the evidence baseline is unchanged. The benchmark members list
(`GET /custom-benchmarks/{id}/tasks`), dataset reads
and catalog search, which since 2026-11-18 reach it as the live fallback of
`graded_counts` ("Member counts" below). The `candidate_runs` page statement of `POST /runs/by-tasks` runs
under `force_generic_plan`, because its custom plan scans every stored run once per asked
task; a keyed-window rewrite of that statement also flipped plans (106 to 524 ms at 330
ids on a local seed, 2026-11-17), so the pin stays. Each pin costs two statements. The
live fallback `list_graded_runs_by_tasks` is not pinned. It materializes only the requested
families' task versions and returned forks before joining jobs, then applies the same live
visibility and grading rules. On a local 330-task seed its warm service median fell from
90.53 s to 0.71 s (2026-11-19), with identical serialized results for the benchmark owner; production fallback
timing is unmeasured. It answers while no run-list build has finished, a shape is stale or
a run's ask waits, and the public benchmark listing also calls it directly.
The other reads of `GET /runs` were not measured. `okf/runbooks/cloud-sql-database-cutover.md` holds the production figures and
the pins' revert.

## Campaign contributions (2026-10-31)

`POST /campaigns` and `POST /campaigns/{id}/joins` (`services/campaigns.py`) launch through the same `submit_group` as any run group, so a contribution is an ordinary run group on the contributor's own credential, on any lane that group may use. `run_groups.campaign_id` is set by the server, never read from a request. A join claims its range and commits, launches, then binds the tasks to the new group in one commit: losing a claim costs no launch, and a launch that fails or loses its claims gives them back. Since 2026-11-01 a campaign starts `filling`: the launch happens as above, but `claim_readiness_conditions` in the worker holds the group's jobs at admission until the commit that pledges the last open task fires the campaign, on every lane (`okf/architectures/campaigns.md`). A start that sets `run_immediately` (2026-11-06) is written `open` with `fired_at` in the launch's own commit instead, so nothing is held. A job a readable campaign's board links to (`campaign_job` in `services/visibility.py`, a `campaign_tasks.job_id` under the board's own `campaign_readable` rule, so a board whose member task goes private closes the grant too) opens to every signed-in user on `GET /jobs/{id}` and on its live trial stream, on every lane, so a teammate can watch a running task; its `/jobs/{id}/logs` stay with the owner, and an `owner_only` job stays private. These rules refuse a start or join:

- **Own credential only.** A campaign runs on the caller's API key or sign-in, one harness on one model. A run on the owner's keys, a self-hosted model or judge, a CLI judge with no named model (`campaign_judge_refusal` in `evaluation_config`, over `judge_model_unnamed`), a private skill overlay and a task draft are refused, and so is a credential the caller does not own, before anything is written.
- **A public benchmark.** On a Library benchmark every member must be public (`public_task_clause`); on a Community benchmark the benchmark must be published and live, and its members are pinned at start, so a join runs the pinned task versions through an admin's remove, reorder or version swap; a member added later gets an open tile (`follow_added_members`, 2026-11-25), and an unclaimed tile follows a new version ([campaigns](campaigns.md)). `campaign_readable()` hides the campaign from every read if that stops being true, and unpublishing, archiving or deleting a Community benchmark ends its live campaigns.
- **One campaign per setup.** A start matching a live (filling or open) campaign's setup is a 409 naming that campaign and what the pick changes; one meeting a campaign still starting is a 409 asking it to try again, because that board reads as 404 until it opens.
- **A locked setup.** A join compares what its launch resolved (`execution_snapshot`) with the first launch's and refuses, naming the fields that differ. The judge and its reasoning level are compared too (`same_judge_selectors`, 2026-11-12); from 2026-11-06 to then each pledge picked its own named judge. An API key and a sign-in of one setup fill one round, so they may join one campaign.
- **Free tasks only.** Two contributors never hold one task, and a range with none open says how many remain. A join's `max_tasks` is the count its form showed, and the claim stops there.
- **A live campaign only.** A join lands only on a filling or open campaign. `_hold_open` takes `FOR KEY SHARE` on the campaign at the claim and again before the bind, so an end either sees the join's group and cancels it, or the join is refused and rolled back.

`retry_grading_job` refuses a counted regrade whose effective lane leaves the lock of a campaign that can still publish, or whose judge is self-hosted, names no model, or is not the campaign's own judge at its reasoning level (`campaign_regrade_refusal`, "a campaign keeps its judge and reasoning level until it publishes"); from 2026-11-06 to 2026-11-12 any named judge could regrade. A campaign's join form shows that judge, its model and its level and does not let them change (`judgeLocked` on `JudgeControls`), while the judge credential stays the joiner's pick ([campaigns](campaigns.md)). It finds the campaign through the cell that the agent job's run group still holds, because a finished regrade moves the cell's job and a returned task rests on no trial. An `additional` grading replaces nothing and stays open, and an ended campaign holds no lock.

An admin, or the starter while it fills or while nobody else has joined, may end a campaign: waiting tasks stop through group cancel and running ones finish as public trials. A claim whose launch never bound is freed by the deadline-driven `campaign_expiries` consumer (and startup/residual campaign recovery) after 15 minutes, on an ended campaign too. `GET /campaigns/{id}/comparison` reads the stored comparison snapshot. Campaign reconcile leaves a finished job's task claimed while `score_refresh_queue` still holds that job, so a score still owed is never read as unscored. A failed row retries on that family's next change or the score worker's next start, and the task stays claimed until then. Publishing needs one digest and one model across a campaign's tiles. `environment.source_build` and `continue_until_budget` follow the task, through its image policy and its own task.toml, and are outside a round's identity (`ROUND_EXCLUDED_PATHS`, 2026-11-12), so a benchmark that mixes image kinds (`terminal-bench-4` 1.1.0) is one digest and one row on its campaign board.

## Custom benchmark runs

A benchmark's Runs tab (`BenchmarkRuns`) adds `submitted_by` for the viewer until they clear Only mine ([result presentation](run-outcome-classification.md#result-presentation), 2026-11-14). `GET /runs` and `GET /runs/active` take `custom_benchmark`, narrowing to the runs of that benchmark's member tasks. It narrows and never widens: the caller's `job_visible_to` rule still applies, so another user's run of a private member task is admitted only when that run is in a group `shared_group` admits: never owner-only evidence or an owner-only or draft-revision group, and an unapproved group (a generated task whose security review has not passed) only to the benchmark's owner. No handler branches on the execution lane (`docker`, `gke`, `gcpbatch`), so the rule holds for a run of any lane; the replica lane scopes by the benchmark's `cb:<id>` key for a viewer whose stored list holds `bench:<id>`, `bench_owner:<id>` or `audience:evidence`, and by `cb:open:<id>` for anyone else, so a benchmark the viewer may not read selects nothing, as REST answers it not found (`benchmarkRuns`, `services/zero/src/queries.ts`; [Zero display sync](zero-display-sync.md) says when a row holds `cb:open:<id>`). The benchmark owner, an operator, a named benchmark recipient or, for a published live benchmark, any signed-in account may use it; other accounts get 404, visitors 401, and naming `dataset` as well is 422. A benchmark grant includes its ordinary execution jobs and retries, but never owner-only evidence or authority to cancel or retry another user's jobs.

Shared `GET /jobs/{id}` reads use the same operational-field boundary as run reads: environment selectors, rejected-selector names and process references remain owner/operator-only, while model arguments are fingerprinted. Published status, trial IDs, costs, diagnostics, sampling and quantization remain available to recipients.

Benchmark View grants authorize task and evaluation reads only. Job admission, runnable-copy forks and dataset task selection require Edit for access obtained through benchmark sharing; existing independent task permissions still apply. Retrying a recipient-owned job or run-group slot rechecks task execution access before a new agent attempt, including automatic group replacements. Downgrade, archive or member removal can remove that access; mixed group retries skip unauthorized slots. The single-run `can_retry_agent` projection applies current task execution access in the existing bounded read. Null-task jobs require a linked revision that remains current in the caller’s own draft; stale revisions and missing draft scope disable retry. Submission enforces the same scope checks. Retry counts and cost estimates apply the same filter, while `can_run_again` reflects current live benchmark Edit access for a fresh group launch. Owned-run cancellation, retained-result recovery and regrade without agent execution keep their existing authorization. The group row requests operator retry state only for its submitter or an operator; other shared readers load lineage and evidence without that request. This boundary applies across execution lanes. Task detail and workspace responses expose `can_run` from the same execution predicate; the workbench refuses launch when it is false. They expose `can_run_gate` from `may_run_task`; the workbench's Run nop → oracle button follows it instead of the role-based write capability.

An owner-published fork grants signed-in read access on every lane. Writers can
copy it through `forkable_to`. Launch and Update still require `runnable_to`. Even if the fork inherited benchmark reference
provenance, only the contributor and operators can start gates or Harbor checks
while it has `public_fork` visibility.

## Execution lane registry

Execution lanes come from one registry (`ge_api.services.run_group_lanes.EXECUTION_LANES`):
the readiness endpoint lists every lane with its live readiness, the CLI `--sandbox`
choices and the launcher radios derive from that list, and a sandbox provider outside
the registry is refused at validation (PR 248).

Since 2026-12-11 (STA-749), the registry module imports `ge_api.services.jobs`,
`ge_api.db.tables` and the `ge_core.adapters` package only inside the Docker probe
and `_gcpbatch_reasons`, the functions that use them. Loading the module now costs
about 0.05 seconds instead of 2. Every API test loads it, because the API test
conftest stubs `require_local_docker` for each test.

The AWS Batch lane was retired on 2026-10-02 ([tombstone](aws-batch.md)), and with it
the per-execution fan-out it needed (one physical job per task, target and sample) and
`run.parallelism`. Every lane now creates one child job per task (a
[team lineup](#team-lineup-run-groups-2026-12-22-sta-1076) launch creates one per task, lineup and
round), `max_concurrency` is
the one concurrency cap, and a launch that names `parallelism` is refused with a 422.
Capacity and startup refusals stay typed retryable system failures through the shared
retry-policy registry (`capacity_unavailable`, `grader_capacity_unavailable`,
`startup_timeout`), bounded by the group's frozen automatic-retry budget.

Jobs, groups, comparisons, campaign joins and reruns check eligibility before
`ModelAdmission.prime` refreshes a cold public catalog or reads an own-key
account. The primer reuses that read-only check for both lookups. Submission
still checks the task or group under its usual admission rules.

A launch's fan-out does per-launch work once (2026-11-01). `_cover_longest_run` reads
every task's `task.toml` facts in one batch, before the credential preflight, and covers
the preflight for the longest run any task declares. No credential is then refreshed after
the launch wrote a job row naming it (ADR-0008 says why that deadlocked). A per-request
`ModelAdmission` checks the models against the bound credential's lists once per distinct
input, not once per task, and since 2026-11-15 also runs `select_credentials_for_job` once per
distinct input, so a launch that names no credential lists the stored ones once (an exact OpenRouter-target launch included, through `ModelAdmission.stored`; each of its priced routes still refreshes the key, takes its admission lock and flushes its own rows per task), and `ModelAdmission.digests` reads a pinned harness's recorded release digests once per distinct set of pins (antigravity-cli's `version_digests`), and the slots go in as one INSERT (`RunGroupAttemptSlot.slot_id`
is an insert sentinel). Each added task then still cost its own job, credential and
`job_env` inserts, because `submit_task_job` flushed once per job. Since 2026-11-14
`_fan_out_group` passes `flush=False` and flushes once after its loop, so each table gets
one INSERT for the whole launch (`JobSubmission.job_id` takes a client `uuid4` default and
is the insert sentinel). A job on a priced gateway route still flushes on its own, so a
failed insert rolls back before its route is abandoned, and so does a job running a draft
revision, since no relationship orders its `DraftRevisionRun` insert after the job. The loop also holds the launch's
agent and judge credential rows, since a session holds rows weakly and each child's
`session.get` would otherwise read a collected row again. An added task now adds no statement
(`test_each_added_task_adds_no_statement`): a local 500-task campaign start with a judge
went from 1,591 statements to 94, and production starts ran about 2,400 (2026-11-14). Comparisons share
the same cover and admission across their versions.

The `docker` row is ready when a worker serves the lane and `docker info`, run by
`require_local_docker`, exits zero with nonempty output within 5 seconds (it asks for
the server version and does not parse the answer). It names
five failures apart: no `docker` on `PATH`, a CLI that cannot be started, a daemon
that did not answer in time, a CLI lost to an I/O error after it started, and a prompt
answer that is a nonzero exit or empty ("not running or reachable", with the CLI's
last error line). A probe that times out, fails mid-read, or whose request is
cancelled, is killed and given at most one second to exit. The wait is bounded
because asyncio also waits for the probe's pipes, which a child process may hold open
(measured: refusal 1.3 seconds after a 0.3 second deadline with the pipes held). Docker Desktop's Resource Saver stops its engine
after 5 idle minutes, and that alone does not fail the probe: measured on 2026-10-04,
Docker Desktop answered `docker info` from its cache in 0.1 seconds while the engine
was stopped and during a 14 second wake. The wake is paid by the first Docker write.

The `ec2` row (2026-10-02) was retired on 2026-10-05 ([tombstone](aws-ec2-lane.md)): its
admission, sizing and SSH readiness are gone, and `_docker_image_facts_from` serves the Docker
lane alone again. A stored row that still names `ec2` or `awsbatch` lists and opens as
before; a retry, a regrade or a round completion that would launch on it is refused with
the message `config.retired_lane_refusal` builds from the stored lane's name (for `ec2`,
"the ec2 lane is retired: no worker runs it"), which `RunnerSettings.lane_refusal` and
`jobs.grading_source_refusal` both return.
The worker's automatic run-group retry asks the same rule in
`run_group_retries._create_run_group_attempt_replacement`, the path every replacement
shares: a failed source on a retired lane is recorded `replacement_refused` with that
message, because its replacement would copy the lane and wait on a queue nobody serves.
`round_completion._source_job` reads only sources on a live lane (`config.LIVE_LANES`) when it
picks the launch to replay, and only a job the caller may see (`visibility.job_evidence_allowed`:
not another user's owner-only run, including an owner-only skill overlay) and only a trial
the caller may see (`visibility.trial_evidence_allowed`: a trial stays owner-only when its
source agent run is private even if this job is not). When none of those can be replayed it
says no run is one the caller may replay, whether or not a job they cannot see also exists.
A retired lane is named only from a retired job and a trial the caller may see, and the
message does not say that lane was the only run.

## Studio settings before submission (2026-10-07)

The benchmark launcher awaits each selected Studio model's unified Save settings
operation before creating runs, including the self-hosted judge. Repeated target
cards for one endpoint and model share one editor. Before any settings callback,
each submitted sibling group is checked with its shared judge: different aliases
on one Studio endpoint are refused within that group. Separate comparison groups
may use different aliases on the same endpoint; worker admission serializes their
loads. Settings saves remain deduplicated across all groups. Clean forms verify live settings
before launch. Edited load fields must validate and the API must
verify the model, requested context, lanes and explicit quantization. A failed save
keeps edits visible and creates no runs. Untouched unloaded models with unknown load
values still use worker automatic loading from saved preferences or observed facts.
After settings save, the launcher checks the Studio judge's fresh certification,
including a judge that shares its target's editor. Invalidated certification refuses
submission and directs the user to Servers → Certify judge; launch never certifies
automatically. Workbench has no Studio settings editor and uses saved preferences.
Studio jobs with saved requests compare context, lanes and explicit variant with the
model's stored facts during worker admission, which the throttled live status refresh
keeps current (at most every 30 seconds); an unreachable Studio keeps the stored facts
and admission goes on. Optional load settings are not compared.

Loads reserve `model_endpoints.studio_load_expires_at` under the worker admission
transaction lock. Existing trials drain while new admissions wait; completion clears
the reservation and a crashed process's reservation expires. The request identity and
outcome are stored in `studio_load_jobs`; after expiry a queued run can start a new
request under a new fence, without retrying the dead request. Requested settings stay
separate from observed facts. The route freezes entry and judge context independently
after apply; retries preserve both windows and admission rejects known-window drift.
A variant rename updates the selection after successful or failed load verification
and requires launch retry so a request prepared with the old alias cannot be
submitted. The launcher's Studio reconciliation uses the fresh active REST list
when available. With a ready Zero list it reads that owned endpoint once after
the Studio action, using the same answer to rekey selections and check judge
certification before submission. The settings editor stays attached to the same
active endpoint and model when the roster or endpoint feed publishes a replacement
alias. Run can join the pending save until reconciliation updates the selection.
When owner detail returns the replacement first, the editor and certification check
use its model facts through the pure Studio alias handoff state machine
(`web/src/lib/studio-alias-handoff-machine.ts`, wrapped by
`web/src/lib/use-studio-alias-handoff.ts`) while the current list still shows any
superseded alias for that active model. Consecutive saves chain superseded aliases
(so `A → B → C` keeps `C`'s confirmed settings even when the feed publishes the
intermediate `B`) and same-alias saves refresh the bridged facts; returning to an
alias the live feed already carries (`A → B → A`) removes the target from the
superseded set so the handoff retires immediately and later live feed updates reach
the editor and certification check. The launcher also drops the handoff once the list
catches up or moves to an unrelated alias, the model leaves it, or the owner or
controlled selection changes (and discards both late owner-detail replies and late
owner-detail errors after a controlled selection change). Pending Studio refreshes,
same-selection refresh failures, and superseded-model replays (isolated in
`web/src/app/(app)/runs/studio-launch-verification.ts`) are scoped to the models
used by the active launch so removed Studio models never delay or block an
unrelated launch; failed or superseded refreshes stay unverified across Retry
launch until a fresh owner-detail read succeeds even after an editor unmounts, and
independent superseded endpoints re-fetch concurrently before reconciliation. A read of another server checked only because it shares the alias prefix does not refuse the launch when one of those servers confirms the model, and an alias still missing from the feed stays marked until a snapshot lists it, including across a launch that selects another model. Revoking the endpoint or
removing the model clears the editor. Ordinary page entry
reads endpoints from Zero. Failed verification preserves the saved requested
settings in the rebound editor. Applying or following a standalone load also
reconciles failures.

## Studio lane admission (ticket 415, layer 3 of 3, 2026-09-16)

A self-hosted endpoint of `ServerKind.UNSLOTH_STUDIO` or `ServerKind.LLAMACPP`
carries a probed lane ceiling (`endpoint_models.parallel_slots`, valid only
while `loaded` is true). `ge_worker/studio_admission.py` reads every PENDING
job's self-hosted aliases off `endpoints.JOB_MODELS`: `job_gateway_routes`
(`entry_model`, `judge_model`) and, for a hosted team, each seat's
`plugin_run_gateway_routes.deployment_alias` (2026-12-24, STA-1072). It
matches an endpoint row by its `gateway_alias` or the `legacy_gateway_alias`
a renamed row keeps registered (`JOB_MODEL_SERVED`), sums the `n_concurrent_trials` already reserved on RUNNING jobs touching the
same endpoint(s), and admits oldest-first up to what remains -- the rest stay
PENDING. `store.claim` gained `exclude_job_ids` for this, wired into the
local/remote claim loop. An admitted job's `n_concurrent_trials` is
stamped onto its `harbor_job_config` at claim time, capped at
`min(requested, trial_count, remaining lanes,
RunnerSettings.n_concurrent_trials)` -- never raised above a caller's own
lower concurrency. Submission never refuses for capacity; it refuses only
when a lane-bearing endpoint has nothing loaded yet.

A hosted team is charged by its agents, because its `n_concurrent_trials`
counts trials and is 1. `_team_lanes` gives the lanes it holds on each server while the
job is RUNNING: for each of its models there, one lane for each agent on it, at most the
model's `parallel_slots`, added up. To start, a team needs that many lanes free on each
of those models, or all the lanes of a model that has fewer. An ordinary job's agent and
judge on two models of one server are each judged alone, and the server is charged for
both. A team
short of lanes on one server stays PENDING and reserves nothing on its other
servers. On the server it is short on, its models' free lanes go to no newer job. Jobs
on servers no team waits for are admitted as before. A team that waits for a
model to load reserves nothing. A team that needs two models on one Unsloth
Studio server fails, as any job does. The wait reason goes to the worker's log,
as for every job, and no page shows it.

A self-hosted submission freezes the model's stated reasoning on its route
beside `model_quantization`: `_platform_gateway_intent` copies
`SelfHostedAliasFacts.supports_reasoning` and `default_reasoning_effort` into
`job_gateway_routes.model_supports_reasoning` and
`model_default_reasoning_effort`, and both retry paths
(`jobs._retry_gateway_route`, `run_group_retries._clone_gateway_route`) copy
them. `owned_alias_facts` finds a row by either alias column and keys the facts
by the name the frozen route asked for, so a retry frozen on a pre-quant alias
still resolves.

A route that names a gateway judge also records where its judge-only key is stored
(STA-101, TM-26). `PlatformGatewayIntent.route_row` and both retry paths set
`job_gateway_routes.judge_secret_ref` through `judge_key_secret_ref`, named by the job's
judge role. The worker mints that key for the verifier, and the agent's key lists the
agent's model alone (`platform-gateway.md`). A route whose judge is its own model, as
a regrade's is, and an agent-only retry set none. The secret sweep counts `judge_secret_ref` as owned
(`credentials._SECRET_REFERENCE_COLUMNS`).

A self-hosted run does the same since 2026-10-06: `model` and the Harbor config hold
`self-hosted/<model id>`, `deployment_alias` holds the endpoint model's alias, and the
funding CHECK lets a `platform` route name an entry of that shape only (migration
`d52e8fa3c171`, which also adds `model_context_length`). The route freezes the model's
quantization, sampling and context window; a retry is refused once any of them changed
(`self_hosted_route_refusal`). [The relay note](self-hosted-model-relay.md) has the run path.

A run on the submitter's own key (a `LITELLM_BYOK` provider) stores the canonical
model as `job_gateway_routes.model` and in the job's Harbor config, and the login's
gateway entry as `deployment_alias` (2026-10-05). The entry is one per login and model,
so the column is no longer unique and both retry paths copy it. `gateway_login_models`
(migration `e6a1c4d8b702`) records what the gateway was last told for each entry;
[the platform gateway note](platform-gateway.md) describes when it is written. Because
every child of a run group names the same model, `execution_snapshot` no longer sees
one name per child, which had refused every own-key launch of two or more tasks.
The migration's downgrade refuses while `gateway_login_models` holds a live row or an
own-key route is unreleased, because the table is the only record of those entries.
Migration `e3a9c51f7b20` (2026-10-18) adds `gateway_login_models.cache_markers`, so an
entry written without prompt-cache markers is rewritten on its login's next run, and
`cost_attribution.n_cache_write_tokens`, the cache-write count a direct OpenRouter
reconciliation priced and compares on replay. Ingest, `sync_cost_attribution` and that
reconcile write the column from `checked_cache_writes`. NULL means the total is unknown
(or the guard dropped it because reads plus writes exceed the input), never zero, and
`ge_api.cli backfill-cache-write-tokens` fills only null rows that have a total.
`job_serving_providers` (migration `b7c41e8a2d90`) stores, per job, model and
serving provider, the gateway's call count and prompt, cache-read and
cache-write tokens. A settle upserts those totals, so a replay does not add
them. The rows reference the submission, so a run with no result file can
still store them, and deleting the submission deletes the rows. A success
that retries because the result file is missing commits those totals in
their own transaction before that rollback. A missing spend read leaves
stored rows. `cache_share_by_provider` reads
the cache-read share. Since 2026-11-14 (#1610, migration `5d2e8b7c1f43`), a job
with no gateway route also gets calls-only rows from its direct-lane trials,
with `calls` set and the token columns null. Each ingest deletes and rebuilds
them from every stored trial's `served_by_calls`, read from each step that ran
an agent when the trial has steps. They never
replace a row with token counts (platform-gateway, "Serving provider"). Past
calls are not backfilled. A run that never reached the gateway has no row if
its client named no provider, or if it is one of the direct OpenRouter route's nine
CLI agents that stayed on that route, which make their own calls (platform-gateway,
"Serving provider", #1610).

The same submission freezes the model's sampling (2026-10-04):
the fields of `SelfHostedAliasFacts.sampling` that the route's protocol carries
go to `job_gateway_routes.model_sampling_*`, both retry paths copy them, `JobSubmissionRead.model_sampling` and `RunRead.model_sampling`
return them, and `self_hosted_route_refusal` refuses a retry or a queued job whose
frozen values differ from the model's current ones. A self-hosted judge's values
are frozen the same way in `judge_model_sampling_*` and returned as
`JobSubmissionRead.judge_model_sampling`. The facts are read under the endpoint's sampling
lock (`hold_sampling`), shared, which a sampling change takes alone. `task_job_config` also writes
the values as `sampling_<field>` kwargs for an agent whose `CustomAgentBinding`
row declares `run_sampling_fields`, because a value the agent sends itself beats
the gateway deployment's. `execution_snapshot` strips those kwargs like
continuation's, so a child that pairs such an agent with another still shares
one execution plan. The snapshot instead carries the route's frozen
`model_sampling` and `judge_model_sampling`, and the comparison fingerprint
hashes them when set, so groups sampled differently are separate cohorts and
a group with none keeps its earlier digest. See
[Sampling per model](self-hosted-model-relay.md#sampling-per-model-2026-10-04).

Reasoning is frozen with them since 2026-10-06 (migration `e7a41c9d2b58`):
`SelfHostedAliasFacts.sampling` is the model's `run_sampling`, which always holds a
literal `reasoning` (`on` unless the owner chose `off`) for a model whose server
reports a thinking switch, and it goes to `model_sampling_reasoning` and
`judge_model_sampling_reasoning` like any other field. A retry or a queued job is
refused once the literal changed; a route frozen before the change has none, and is
refused only once the model is `off` (`sampling_drifted`). See
[Reasoning per model](self-hosted-model-relay.md#reasoning-per-model-2026-10-06).

A Studio model's load settings and lanes are frozen with them since 2026-10-07
(migration `f3b82d6a1c47`): `SelfHostedAliasFacts.load_settings` and `parallel_slots`
go to `job_gateway_routes.model_load_cache_type_kv`, `model_load_speculative_type`,
`model_load_gpu_memory_mode`, `model_load_llama_extra_args` and
`model_parallel_slots`. Both retry paths and the judge-only regrade route copy or
freeze them, and `JobSubmissionRead` and `RunRead` return `model_load_settings` and
`model_parallel_slots`. KV cache type and extra arguments are part of a platform
gateway intent's identity and of the comparison fingerprint's frozen build, so two
launches that differ in either are two routes and two cohorts, and a group with
neither keeps its earlier digest. `self_hosted_route_refusal` refuses a retry or a
queued job whose model now holds another KV cache type or other extra arguments; a
route that holds neither ran with neither. See
[Load settings per model](self-hosted-model-relay.md#load-settings-per-model-2026-10-07).

**PR 410 review round 1** (seven Codex findings, all fixed with a named
red-then-green test): a live `/v1/status` refresh runs before judging
candidates on any endpoint with a pending lane-bearing candidate, throttled
to once per endpoint per `STUDIO_LANE_REFRESH_SECONDS` (30s) and
best-effort, so a model unloaded from Studio's own UI is not admitted on
stale stored facts. A RUNNING job with no `n_concurrent_trials` stamp (a
legacy row) is charged `min(trial_count, ceiling)`, not zero. A RUNNING row
holding no execution slot -- `terminal_status` set, or a GCP Batch
quota-wait with no Batch job yet -- is excluded from used lanes. The
admission candidate query and `store.claim` share one readiness predicate
(`ge_worker/store.py` `claim_readiness_conditions`), so a job still waiting
on its image build is invisible to admission and cannot block a ready
sibling. `n_concurrent_trials` is excluded from the duplicate-submission
intent compare (`_fanout_config` in `ge_api/services/jobs.py`) and stripped
by every retry/clone site in `jobs.py` and `run_group_retries.py`
(`ge_core/harbor/lane_reservation.py` `strip_lane_reservation`), so the
worker's own claim-time stamp cannot make an identical retry read as
changed intent (409) or hand its reduced concurrency down to a new
physical job.

## Per-task source builds (GE-265)

Individual and grouped GCP submissions inspect explicitly opted-in source
bundles and exclude source output aliases from registry requirements. For these
tasks, the immutable bundle takes precedence over stale flattened image indexes.
Image-only Compose services use the same immutable task approvals. Shared-image
inventories retain their catalog mapping behavior. Automatic image publication on
both lanes permits host inspection, push or build only for one active catalog
association matching the planned directory, rechecked at apply. The association
requires an admin-published canonical dataset with pinned task membership in the
org; exact and suffix name matches alone grant no host authority. A slash-qualified
catalog id from the post-publication workflow needs an exact canonical publication
with pinned membership. Uncataloged orgs
can use live mappings or record existing central-registry tags, including under
`force`; missing registry images remain unbuildable. Before canonical import,
automatic publication remains registry-only on both lanes and the CLI. The association
does not prove each reference's source or approval of the current catalog revision;
explicit operator-directed image pushes remain separate.
Provider enablement, resource admission,
and credential requirements continue to gate launch.

## Compose network admission (232 follow-up)

The direct Harbor runtime rejects task-authored Compose networking that can escape the
managed bridges before startup, including extra Compose overlays: `network_mode` other
than `none` or a sibling service in the file, network definitions beyond `internal`,
`driver: bridge`, `attachable` and `labels` (so `name`, `external`, `ipam`, `driver_opts`
and `enable_ipv6`), attachment options beyond `aliases`, `extra_hosts` naming the metadata
server or a link-local address, includes and extensions, and, when Harbor's egress
sidecar applies, `ports`, `expose`, `hostname` or `extra_hosts` on a service the sidecar joins. Since 2026-10-02 `parse_bundle`
runs the same check on a task's Compose files, so no submit reaches a task it would refuse.
Frozen task selection, durable job workflows, retry lineage and gateway-route persistence
retain their existing contracts.

## Immutable source dependencies (GE-265B)

Source submissions require an accepted task or an exact trusted creation or
runtime receipt for an owned private generated version, plus its stored image
approvals. A creation receipt permits the first trial and does not claim its
result. Docker
and GCP Batch apply this exception to standalone and grouped submissions; a
missing or invalidated receipt refuses the run on every lane, and since revalidation was
removed on 2026-11-21 that refusal is permanent. Execution keeps the task
private and does not grant security approval for sharing.
A contributed private, shared, collaborative or public-fork version that passed the
server's schema check is admitted the same way, with no receipt
(`owner_trust.author_scoped_tasks`), for its exact digest and only while it keeps one
of those visibilities; the launch still checks its image sources against the approved
bases. An author's trust receipt (`task_owner_trusts`,
`POST /tasks/{task_id}/trust`, `se push --trust`) records their local nop and oracle scores
for the exact version. A draft revision builds the same way, alone or in a run-group slot
(`sandbox._trusted_runtime`): both draft routes run a draft only for its own submitter, and a
slot's draft may not change what decides its images. A comparison resolves each distinct set
of slot drafts on its own, so a committed arm never shares a draft arm's admission.

A separate verifier that requests `privileged: true` or `cgroup: host` needs an accepted
task version or an exact owner-trust receipt. The rule covers root and step verifiers
on Docker (including GKE workers) and GCP Batch. Uploads can stage a version for review.
Admission names the Compose file and setting in the refusal. The worker applies the
same rule to queued starts, including retries, regrades and jobs released from holds.
It checks Batch again at phase creation after runner image and capacity holds clear.
If `restore-layered` repointed a version while a Docker or GKE job still names its
legacy tarball, the worker can use the version's approval only when the private
launch copy reproduces the current layered manifest digest, executable bits included.
A web draft with either setting cannot
pass the required pre-review gate. Use an accepted or owner-trusted committed version
when keeping the setting. See
[TM-27](security-threat-model.md#threat-register).

Every task read (detail, lists, dataset and custom benchmark members, forks) carries
`run_readiness` from `services/run_admission.py`: the same accepted-or-trusted rule the
sandbox applies, read from task columns, schema-check results and the origin rows of versions Skill2Env
generated (kept after its removal on 2026-11-21), with no
storage read, so a creation receipt reads as runnable and the launch still checks its
evidence. It is `image`, `accepted`, `trusted` or `generated` when admitted, else
`needs_trust` (an author-scoped version that failed the schema check, so its author fixes
and re-pushes it), `needs_review`, `needs_revalidation` or `no_bundle` with a
reason. A version whose runtime was never indexed reads `unindexed`, not runnable, with a
reason (re-push it, or have it accepted): only a launch, reading its bundle, could
tell whether it builds its images on demand. A missing image policy means a published image
only once the runtime is indexed. The published schema requires the field on `TaskRead` and `TaskDetail`. Lane readiness stays
with the launch.
An admin benchmark import counts as that acceptance. `benchmark_reference`
imports land `accepted` (`TaskProvenance.imported_state`), and migration
`1c2a3b4d5e6f` moved existing imports. Forks and uploads stay `draft` until reviewed.
Missing, foreign, mutable, or unavailable digests produce named admission
refusals; source dependency failures never trigger per-task image publishing.
See [source image approval](source-image-approval.md) for the metadata
contract, supported dependency forms, receipts, and rollout limits.
At admission, configured `GE_RUNNER__SOURCE_IMAGE_MIRRORS` replace registry
prefixes while preserving approved digests for Docker and GCP Batch source
builds. Individual jobs and run groups freeze those mirror references for both
environment and verifier images; existing jobs keep their recorded references.

## Isolated source-build networking (GE-265A)

On-demand admission now requires metadata.ge.build_network and a pinned trusted egress helper independently of runtime networking. Runtime phases validate policy again before staging, reject mixed source/shared manifests, and stage only trusted bootstrap images. Task-controlled dependency pulls run inside the build boundary.

Registry token fetching is forced into the isolated daemon. The private build client
retains authentication only for approved dependency hosts matching the trusted
provider registry origin: configured GCP registry host, or the local bootstrap
registry. A public GCP bootstrap does not narrow the private dependency grant;
task kwargs cannot expand it.

For long GCP phases, every source recipe/import refreshes the private client token
for the exact registry authorized by the GCP runner, intersected with approved
platform dependency hosts. The fixed metadata request bypasses environment proxies
and rejects redirects; task kwargs cannot grant this capability, and cleanup does
not depend on metadata. Local authentication behavior remains unchanged.

Exact digest-pinned ancillary images are sized without mutable task bindings.
Exact-reference inspection evidence is retained across registry-copy RepoDigest
differences; repository/alias fallback requires matching the pulled digest.
Duplicate content sizes use the maximum once, and unrelated mutable aliases remain
restricted to the accepted task's bindings.


## Runner image readiness (2026-10-01)
Each Batch job ships the launching worker's ge-core wheels. A runner image needs
rebuilding only when Harbor, locked dependencies, the bootstrap, or the Dockerfile
recipe changes. Worker and OCI-label contract formulas include the same executable recipe epoch when automatic preparation activates; a signed image from an altered recipe cannot be adopted after its source is reverted. `GET /run-groups/readiness` remains read-only: an image refusal
keeps `ready=false` and sets `can_prepare=true` only when every refusal is an
image-contract, missing-image, or provider mismatch. Configuration and registry
probe failures still block launch.

`POST /run-groups` accepts these repairable refusals. Remote jobs pass through
`wait_reason=runner_image` after dataset publication and sandbox preflight, before
admission spends capacity. Direct jobs, replacements, and grader-only runs use
the same hold. The launcher allows selection and says "prepares automatically".
Lane pickers read on open and refresh when the current deployment's Batch check
or runner policy changes. The benchmark launcher, task and draft workbenches, and
grading retry have Recheck readiness for a Docker daemon change. The benchmark
launcher reads again on submit. The API checks the selected lane when a task run
is submitted. Grading retry keeps an explicit lane choice and blocks both submit
actions if its readiness read is pending, fails or marks the lane unavailable
without a preparation path. A repairable GCP Batch verdict keeps the option
selectable, and the grading retry sends it as the request's `environment`.
Job progress reports `preparing_runner`.
The stage parser maps unknown API strings to `null`; Job, Run and RunGroupChild
expose that nullable stage, while `SandboxStage` names known tone-map keys.
A missing stage uses the status tone.

The worker starts or joins `RunnerImageWorkflow` on the selected publisher's
runner-image queue; receipt storage stays on that publisher's dataset queue.
Local development selects the production publisher through
`GE_RUNNER_PUBLICATION__TEMPORAL`, independently of local evaluation workflows.
See [local publisher configuration](../../infra/runner-builder/README.md#local-development-uses-the-production-publisher).
Its ID contains the repository hash, provider, requested toolchain contract and signing-authority fingerprint; a code-only commit shares that ID. The job stores the exact workflow run in typed
`runner_image_*` columns, so restarts keep waiting for the same run. Since 2026-10-30 that
holds for a RUNNING phase boundary only: a queued job reads its deployment's shared verdict
in `preparation_builds` and waits for the build's awaiter to wake it, with no timer
(`temporal-orchestration.md`, Admission and launch). Cancelling a
job does not cancel the shared build. Builds retry at most three times, with
five-minute backoff and a 45-minute overall limit; an unlaunched job fails when
preparation cannot finish. Running jobs check preparation before a status call
can create another phase; permanent build failure first requires confirmed
provider cancellation before terminalization.

Automatic GCP image adoption requires a versioned receipt from the
trusted build activity as well as compatible OCI metadata. The receipt binds the
digest, provider, configured repository, contract and source revision.
`RunnerPublicationWorkflow` retains it across worker restarts and completed
build-history expiry, so an unchanged image can be reused without rebuilding.
A launch reads the receipt from that workflow's Temporal history, so it needs no
worker on the receipt's queue.
An old string result or a registry writer's matching labels cannot authorize
replacement.
Before registry inspection, the build activity authorizes only the provider's
configured GCP runner repository.
It also requires the actual activity workflow ID to equal the exact
request-derived workflow ID. The activity rejects foreign destinations and
mismatched workflow IDs before inspection, as specified in the
[runner builder setup](../../infra/beast/runner-publications.md).

The 2026-09-23 change removed the earlier rebuild queue (migration
`63a252230ed3`). This recovery uses Temporal, not that retired poller or a CI
build on each merge. See [worker image preparation](../runbooks/worker-loop.md#automatic-runner-image-preparation-2026-10-01).

`GET /jobs/{job_id}` returns `stage`, computed by the same `sandbox_stage` call the
runs list uses, so the exact-run page reports placement, capacity and boot the way
the bulk screens do (2026-09-28).
It also names the job's live streams in `live_trial_ids` while no trial is stored. On the
docker lane a finished job whose folder is gone from this host has them read from its
shipped folder (`_stored_trial_refs`, STA-1581), so a run cancelled before a trial was
stored still opens what it had streamed ([dataset loading](dataset-loading-pipeline.md)).

## Task references and runner state are rows (SN-U9, SN-U10)

A job row names its task as `cas:<digest>` (`ge_core.bundle.task_reference`), or a
wrapper the local worker assembles at claim (`local:quality-<uuid>`,
`local:analysis-<uuid>`); no enqueue function takes a `bundle_root`. The local lane
resolves the references to host paths under its own bundle root when it claims the
job (`resolve_task_references`), hands Harbor that resolved copy and leaves the row as
it was; a remote runner decodes either form, and the legacy `sha256-<hex>` directory
name, to the same agent manifest (`test_a_cas_row_and_a_legacy_row_stage_the_same_agent_manifest`).
A remote runner's per-job handle is a `runner_handles` row (migration `4c9e6a3b7d2f`),
saved in its own transaction while the worker holds the job row. It has no foreign key
because that lock was `FOR UPDATE` until #1227. See
the two-VM GCP Batch note for the rehydrate order. The worker awaits a runner's
`read_handle`, `provider_metadata` and `discard_secrets` when they are coroutines.

## A start.sh run's trial and its task (2026-12-24, STA-1585)

A package's `start.sh` can add files to its copy of the task. The digest in the trial's
`lock.json` can then differ from the stored version's. For a `harbor_run` job with
a `start_sh` launch, the worker skips the digest lookup and passes ingest the
job's own `task_id` (`_finish_terminal` in `ge_worker/service.py`, `slot_task_id`), as it
does for a draft run. The trial keeps the digest it ran. The dataset and benchmark
leaderboards count a trial only when that digest is a task version's or its group's
recorded draft (`_member_trials` in `dataset_leaderboard.py`, `ran_in_slot` in
`leaderboard_groups.py`). A package team can therefore have a recorded setup and still miss
a leaderboard when the digest differs.

For GCP Batch package teams, ingest and `evaluation-config-backfill` derive setup funding
from the agent's saved launch bindings and routes. A regrade uses the original agent job
for funding. Private custom benchmarks accept shared logins and in-place grades.
[Team scoring](run-outcome-classification.md#team-scoring) describes how dataset and live
published boards check the original launch and the current grade.

## Where run files live (2026-10-05, #710)

Saved [Eval library artifacts](../adrs/adr-0132-eval-library-artifacts.md)
belong to the owner's refinement storage across lanes. The app streams the selected
revision from the refinement service without staging a copy in a run folder.

The GCP Batch launcher reads temporary gateway seat keys from its private per-job
secret and writes them to `.env` on the agent VM. A separate grader payload excludes
those names. The agent secret is retired on phase advance.

The [private workflow bucket](gcp-control-plane.md#live-workflow-traces)
`<project>-workflow-traces` is reserved for external agents' live runs.
The API in #4293 names each batch under its workflow, lane and dated run folder,
`users/<owner>/workflows/<workflow>/<lane>/<YYYY-MM-DD-HHMMSS>-<id8>/live/<session_id>/batches/NNNNNNNN.jsonl`.
When a run with recorded steps ends, the control worker streams each session's batches into
`atif/<cli>/<session>.json`, for each session it can convert, and writes `run.json` last in that
same folder while leaving `live/` intact (STA-1144). A run with no steps gets neither. A CLI or session name too long for a file
is saved under its SHA-256, and `run.json` names the path.
Existing `se traces push` uploads stay in the shared CAS.

2026-12-21. Only the owner can read an imported job in the shared CAS.
The CLI stages identical history files once. The API checks each dotenv
template and package config for credentials under its own filename, even
when another path has the same bytes.
Each submission names a layered snapshot in `output_dir` with its own
trial and shared job files.
The trial stores the digest of its subtree. The owner can open imported
history in the custom benchmark task expansion, including controls and
partial evidence. Only identified versions with complete non-control
grades can enter comparisons. Regrades link to their original trial.
History does not start a worker lane or issue a payment.

For `team-harness` trials, or trials with persisted `TrialTeamMember` rows (`trial_is_team`,
never raw payload alone when sidecars were rejected), the same trial tree can hold
`agent/<member>/trajectory.json` (or `steps/<step>/agent/<member>/trajectory.json`) for every
member. The artifact catalog lists each member separately for playback and download, with the
usual permission and masking rules. The records reader keeps hub diagnostics and uses fallback
logs per member when its trajectory is absent or unreadable. No parallel trace joins the
sequential step timeline. One shared SQL predicate (`trial_records._extractor_version_sql`:
`agent_name == "team-harness"` or correlated `EXISTS` on `trial_team_members.trial_id`) governs
`trials_missing_records`, `_record_at`, and `save_trial_records`: team copies use extractor
version 4 and other trials remain current on version 3.


A run's stored tree leaves out installed dependencies (2026-10-31, every lane, from the Harbor pin
at `4402459d`). A directory artifact a task declares, such as `/app`, is collected without
`node_modules`, `__pycache__`, `.pytest_cache`, `.mypy_cache` or `.ruff_cache`, so those folders do
not appear in a run's files or downloads. `/logs/artifacts`, traces and logs are collected whole. A
separate grader keeps the copies in its own image, so a package the agent installed does not reach
it. Runs stored earlier keep their files.

Completed trial playback also has a derived Postgres copy: scrubbed ATIF metadata
and ordered step fragments, each at most 128 KiB, in `trial_display_projections`
and `trial_display_chunks`. The control worker prepares root and per-step playback
for retained terminal runs across lanes; source changes enqueue a new revision.
Purge and owned-run deletion remove the derived rows. Raw evidence remains in its
existing store, and live playback keeps the existing stream. See
[prepared display reads](prepared-display-reads.md) for freshness and access rules.

A finished trial's trajectories, logs and grading output also have a Postgres copy (2026-11-01):
one `trial_records` row per copy, bound to the trial's source revision, with `trial_record_files`
(one row per file: kind, phase, digest, size), `trial_steps` (one row per trajectory step: the
outline columns and the whole step) and `trial_record_text` (64 KiB chunks of a log or grading
file). `RECORDED_PATHS` in `services/trial_records.py` says which paths record, inside the trial
folder or a step folder: `agent/trajectory.json`, `*.log`, `exception.txt`, `image-build-*`,
`result.json` and everything under `verifier/`, plus the job-level `harbor.log`, `job.log` and
`result.json`. Since 2026-11-02 (`RECORD_VERSION` 2) an agent folder, in a trial or a step, that
holds no `trajectory.json` is a run that failed, and its CLI's own log records too, under the name
the harness registry gives it (`HarnessLiveProfile.agent_log_name`, `trial_records.recorded`). So
does a folder whose ATIF no copy parses: the copy notes it and records that folder's log (grok
trial `5a92b9d1`'s validator step, whose ATIF the whole-file scrub breaks). Since 2026-11-03
(`RECORD_VERSION` 3) such a folder also records every `.log`, `.err` and `.jsonl` file in it or
below it (`FAILED_RUN_LOGS`): antigravity's event streams and stderr, pi's `sessions/`, opencode's
log folder. The copy walks a failed agent folder whole to find them; a survey on 2026-11-03 put
them at about 17 MiB across every failed trial.
Other raw agent output, `sessions/` beside a readable ATIF, `state/`, `artifacts/` and binary files stay in storage alone;
a stored tree names `.patch`, `.diff` and `.sql` text since 2026-11-02, so a verifier's `model.patch` records. Rows hold what a reader of the file is served, scrubbed, so a digest cited from rows
is the file's; Postgres cannot hold NUL or an unpaired surrogate, so those read as U+FFFD and `?`.
The worker copies at the end of a run's workflow in batches of about 1 MiB, each in its own
transaction, and makes the copy current only once whole, so a reader never sees part of one.
Readers use a complete copy of the current revision and `file_scrub.SCRUB_VERSION` and otherwise
read the file, so a new scrub rule never serves text scrubbed under an older one. A trajectory that
names its agent after its steps stays a file, since an outline needs the agent as it is written. A trajectory that does not
parse keeps no rows. When two copies of one trial overlap, the newer replaces the older, which stops
at its next batch; of two finishing together the first to seal stands. A worker start finishes
copies left unfinished and redoes ones a regrade or a version moved past;
`ge-ingest trial-records-backfill --saved-group <group_id>` copies history. Purge and owned-run
deletion remove the rows; the files stay the source.

A source image build writes `image-build-<role>.jsonl` into the folder of the trial whose
environment ran it (`ge_core.harbor.source_environment`). On a split-phase gcpbatch job that is
the agent phase's trial, so the log sits in the agent tree's trial folder, which the grader
regrades under another name. The run folder routes read it with `phase=agent` (2026-11-18,
#2281; see "The agent phase folder" in [dataset loading](dataset-loading-pipeline.md)).
`trial_records` copies only the trial's own tree, so the agent tree's log is served from the
bucket alone, and `plugin_inputs._stage_trial` records `/trials/{id}/files?phase=agent` and
stages the agent tree's `image-build-*` logs beside the trial's files when the launcher may read
the trial's run folder (`owned_run_folder_trial`, 2026-11-19, #2281).

A Harbor checks run (2026-11-11) writes `harbor-checks.json` beside the job-level `result.json`, so
it is part of the job's tree on every lane: shipped in the phase tree on gcpbatch, kept in the job's
output folder on the docker lane. The worker reads it once into `harbor_check_runs.report`, scrubbed with the job's own scrubber (its credentials' exact values, then token shapes).
`harbor analyze` also writes an `analysis.json` into each nop and oracle trial folder. The analyze and
check steps' own Harbor jobs run under `harbor-checks/` in the job's work folder, outside the output
folder, and are not kept. Before Harbor starts, the supervisor (`harbor_process._snapshot_task`) copies
the task tree to `harbor-checks/task`, and check and lint read that copy (2026-11-12): Harbor builds
on the task's own `environment/`, so a service's `${CONTEXT_DIR}` bind could otherwise rewrite the files
they judge.

Human review prepares its final documents from a run's retained files and stores each one
as its own object in the shared CAS, named by digest columns on `human_review_samples`. Run
files stay where they are, unchanged, and a review only reads them.

An analysis's report files stay in shared CAS under its `manifest_digest`; since
2026-10-21 Cloud SQL also holds one `analysis_files` row per file (path, digest, size,
mode, whether every reader sees it), written in the transaction that files or uploads the
analysis. Every reader pages those rows and opens a file by its row's digest, so no read
decodes the manifest; an older analysis is indexed from its manifest once, on first read.
The rows cascade with the analysis, and the manifest stays the root the content sweep walks.

Skill refinement retains complete baseline/candidate overlays and its immutable
input packet in shared CAS, rooted by `skill_overlays.manifest_digest` and
`skill_refinements.packet_digest`/`inputs_digest`. Selected analyst native/ATIF
objects are copied into that authorized input manifest without deleting their
original `plugin-runs/<analysis_id>/traces/` objects. Synthetic execution receipts use
`execution-receipts/<analysis_id>.json` in the input bundle, outside uploaded report paths.
Refinement reports and the
refiner's own traces follow the existing plugin-run storage path. Evaluations
follow the existing run-group lane paths.

A trial of a shared-mode task carries its container state records inside its own
trial folder (`state/`, or `steps/<name>/state/` per step: `manifest.json` plus the
changed files under `files/`, no links), so they ship with the run tree to the same
place as its `agent/` and `artifacts/`, CAS included, and a regrade reads them from
there (2026-10-15).

A trial-page regrade reads its source run's tree from the shared CAS bucket on either
lane, whichever lane produced it (2026-10-18, `jobs.source_output_tree`): a
worker-local run's shipped tree (`LOCAL_SHIP_PHASE`) or a remote run's
`cas:<digest>:<job_id>` retained output, the trial filed under
`jobs/<job_id>/<trial>/` in both. A docker regrade rebuilds the one trial from it;
a gcpbatch regrade names it as its CAS source. Ingest reads a regrade-only gcpbatch
job's agent trial from that mounted digest under `jobs/<regrade_source_job_id>/`, the
source job's folder, not its own (#2524). Since 2026-10-28 a run folder that
held a link or special file the tree could not carry lists those paths in its own
`unshipped-paths.json`, at the folder's root beside `harbor.log` (`put_run_tree`).

Task QA stores masked native rollouts and Harbor ATIF conversions in shared CAS.
Its layered checkpoint includes both and is rooted by the digest-constrained
`task_qa_sessions.checkpoint_digest`; only native files are restored into a new
runtime. Transcript, evidence and proposal metadata remain in Postgres. Approved
prompt comparisons use the existing run-group submission and lane storage paths.
See [Task QA](task-qa.md) for the separate conversation runtime.
Two routes read those trace files back, each streamed from the CAS and never read whole: the
conversation's owner (`GET /task-qa/sessions/{id}/artifacts/{index}`) and, since 2026-11-12, an
admin in Settings → Plugins (`GET /settings/plugins/conversations/{id}/files/{index}` and `/archive`).

Protected real-agent CLI snapshots retain each discovered step trajectory and
registry-mapped transcript using the same bounded, steps-first agent inventory.
Analysis-only projections continue to exclude agent evidence. Analyze charts and CSV
exports consume compact projections in `trial_metric_projections`: counts, plus the
names of the skills, MCP servers, models and stop reasons a trace recorded (since
2026-10-21, `okf/runbooks/worker-loop.md`), never message or argument text. Since 2026-12-23 the
extractor also opens the CLI's session files under each step's `agent/` for the first-token times
(`agent_files`, `session_ttft.py`), and stores only the percentiles and call counts. The worker
populates them for each finished harbor-run trial at the end of `finish`, the job
workflow's last step, reading the trial's trajectory from its shipped output as the API does
(`save_trial_metrics`). When the worker serving `finish` starts, `refresh_stale_metrics` re-reads saved projections
whose source revision or `EXTRACTOR_VERSION` changed, or that lack `skill_reads` (STA-1515). `ge-ingest trace-metrics-backfill`
can run the same refresh by hand. A viewer can use a
[compatible earlier reading](../adrs/adr-0035-gateway-ttft-read-time-attribution.md#extractor-upgrades)
without opening the trace or changing its saved version (STA-1538).
When an empty local read confirms the job's output
path is absent and no stored tree is named, the shared metrics reader can mark a stale
projection `files_not_on_host` at the current revision and extractor version. The
marker skips further refreshes until either value changes or a shipped phase tree is
recorded. An authorized cold read can replace it when the files become readable.
Unreadable stores remain retryable.
Private and public reads apply the trace-visibility predicate before a cache lookup.
After artifact I/O a normal cache write locks the job against purge. The
`files_not_on_host` update checks the stale row and source without that job lock.

For a finished trial and job on any lane, a verified stored tree can establish that
the selected trajectories yield no document. The reader can save `no_trace` under
the normal job lock for missing entries, including missing steps alongside malformed
ones, or an empty root object. A complete trace with zero steps keeps its counts.
A failed file read, an unresolved agent fallback, a protected CLI projection or
a failed native fold with a readable root entry cannot establish absence.
The marker preserves compatible figures by skipping the write when they exist.
A viewer or saver reuses it for the same revision, extractor version and selected
tree digests, including the agent tree for a regrade. The response stays
`unavailable` and carries no measurements (STA-1575).

The metrics reader uses the shared bounded artifact reader, in recorded step order,
and keeps missing steps uncovered. It excludes copied context and preserves measured
zero separately from missing values; trace costs remain separate from indexed cost.
Only numeric turn metrics, counts and trace metadata enter this cache. Original
trajectories and native transcripts remain in their existing stores and viewers.

The runner uses two GCS buckets, and each kind of file is written to exactly one of them.
Harbor Analyze stores its wrapper bundle and Markdown report in shared CAS, referenced
by `trial_analyses.bundle_digest` and `report_digest`. Digest constraints make these
references visible to the storage sweep. Local workers materialize the wrapper;
remote lanes build the bounded scrubbed wrapper and snapshot in transient staging under
`bundle_root` (the hosted capped data tmpfs), publish CAS, and remove staging before
return or error. They receive only its CAS task reference; a retry uses the retained
bundle without reading the source again. Result recording reads retained artifacts
through the shared resolver on both lanes. A report-upload failure retries terminal
bookkeeping without launching Harbor again.
CLI imports may retain private originals in a separately configured protected evidence store.
The import records that store's scope beside its private snapshot digest; the content sweep visits it and preserves live or shared roots.

- **Shared CAS (`<project>-cas`):** every hash-named file. That covers task bundles,
  phase trees, the pinned project snapshots and private creation receipts Skill2Env stored
  (its rows stay until its tables are dropped, and the sweep holds those receipts),
  the runner wheels a Batch job ships (`_code_env` through
  `clients.tree_cas`, since U9 in #620), the run folders local lanes ship
  (`run_outputs.ship_run_folder`, into the app's storage; since 2026-10-15 a
  worker-local regrade reads its trial only from that tree), and uploaded skill
  overlays (`skill_overlays.manifest_digest`), which a lane reads beside its task
  bundles. A plugin run's skill folder lands here too, with its staged inputs inside
  (`<skill>/inputs/`: the read responses recorded for it and `run-files.json`, the list
  of the target's served run files, `plugin_inputs.record_inputs`), and so does its report
  layer. Since 2026-10-31 (#1320) the worker reads no run file: each listed row names the
  raw object in the trial's stored tree, every one of which is in this bucket
  (`phase_storage` refuses another). The run lays its inputs out at `$HOME/inputs`, outside
  every CLI's skill folder, then reads each listed file once, scrubs it with the download
  route's own code (`ge_cli_core.file_scrub`) and places it under `files/<trial_id>/`, in the
  trusted parent before the agent starts (`plugin_exec.stage_run_files`). A local lane's
  tree is the exception: the job cannot reach that host, so the worker uploads a scrubbed
  copy. Since 2026-11-02 a plugin run gets only the files the record writer names, on every
  lane (`trial_records.recorded`): trajectories, logs, grading output, and a failed run's CLI
  logs, streams and stderr, plus anything the trial's current record holds
  (`trial_records.record_paths`); a binary one among them stages with no row. A trial with no
  current record yet (a job just finished, or a version's re-copy has not reached it) stages
  every CLI log beside an ATIF, since no copy has said which ATIF parses. It does not stage
  that folder's other streams (`recorded(unsure=...)`), so a codex or claude run's native
  session stays in storage. The workspace under `artifacts/`, state records, configs, a CLI's data
  folder and a native log beside an ATIF stay in storage. The recorded listing counts them under
  `omitted_unrecorded`, and a regrade still reads every file. Its named objects sit beside each other under `plugin-runs/<analysis_id>/`: the
  result document `result.json` (`plugin_exec.result_name`), the run's live role stream under
  `live/` (`live_relay.plugin_live_prefix`: append-only `<role>/batches/NNNNNNNN.jsonl`,
  `<role>.stderr/batches/NNNNNNNN.jsonl`, one-shot `meta.json`, and `-trials/<channel>` discovery
  markers, written create-only while each role runs with no overwrites to match
  `roles/storage.objectCreator`), and the run's final traces under
  `traces/` (`plugin_exec.trace_name`; a plugin with several roles keeps each role's under
  `traces/roles/<role>/`). Deleting the analysis removes that prefix, and the
  worker's `plugin_run_finish` removes it again when a run ends after its row was deleted.
  A live workflow run, which a user's own agents send and no lane runs, has a folder of
  named objects under `users/<owner>/workflows/<workflow>/` in the private
  `<project>-workflow-traces` bucket
  ([trace data](trace-data.md#live-workflow-runs-sta-1139), STA-1139). When a run with
  recorded steps ends, the control worker streams each session's stored live batches into
  `atif/<cli>/<session>.json`, for each session it can convert, and writes `run.json` last in that folder while
  keeping `live/` intact (STA-1144).
  Hash-named files are written only through the CAS client; no batch-bucket store exists.
  Run-analysis reports now include `metrics.json`; comparison inputs pin source
  report manifests and copy their summary, metrics and recommendations into the
  staged CAS layer. Previous recommendations are staged alongside ordinary inputs.
  Run-analysis final validation uses a separate temporary HOME, outside the analyst's
  mount. It copies bounded regular report files, restores original inputs from their
  CAS reference, and rebuilds run.json and raw evidence before recomputing metrics.
  Only this checked output is published; the temporary tree is removed on exit.
- **GCP Batch bucket (`<project>-batch`):** per-run state that is not hash-named.
  `jobs/<job_id>/<phase>/` holds `manifest.json`, `done.json` and, since 2026-11-01,
  `usage.json`, what the phase's VM used (`gcp_batch/manifest.py`, `gcp_batch/usage.py`;
  its trial counts steer whether an agent phase ends the job, as
  [two-VM GCP Batch](two-vm-gcp-batch.md#an-agent-phase-with-no-agent-output-ends-the-job-2026-11-19) says,
  and since 2026-12-02 its count of trials whose artifact copy failed fails the job at the agent stage),
  plus the live transcript stream (`live_relay.live_prefix`). A Cloud Storage notification
  (`infra/gcpbatch/relay_events.tf`, `OBJECT_FINALIZE` under `jobs/`) only observes writes: the
  worker's event consumer keeps those under `jobs/<job_id>/agent/live/<trial>/` (a batch, a
  boundary batch, `meta.json`, `restart.json`; `live_relay.relay_notice`) and announces them to
  open trial streams. It announces the job's own `trials.json` and `harbor.log.tail` beside those
  folders to the job's open pages (`live_relay.job_notice`). `LiveRelayReader` stays the reader, and nothing writes or deletes
  through the notification.
  For structured previews the publisher writes `.ge-live/usage-state.json` locally
  before appending a batch. It keeps the matching previous checkpoint, if present,
  and the proposed one. Recovery matches stream reference, full cursor and last
  step ID. The cursor includes a generation after same-inode log truncation (STA-2039).
  If the checkpoint is unreadable, has missing or mistyped fields,
  or has no matching entry, the projector resumes from the batch's flat totals.
  Claude Code and Codex exec add their input and output counts to that earlier
  total. Terminal publication removes the file (STA-1951).
  A checkpoint that lacks only the universal projector's session fields, as an
  earlier release saved it, is still used. Model names are masked before the
  file is written, and session IDs are hashed.
  An enrolled GCP Batch canary writes through its own service account and
  managed-folder grant at `jobs/<job_id>/`. Retiring that grant preserves the
  files in place. See [ADR-0036](../adrs/adr-0036-gcp-batch-job-write-isolation.md).
  `job_submissions.artifact_ref` and every GCP Batch handle point there. It is the only
  cloud copy of that run data. The operator's nightly backup mirrors it
  (`okf/runbooks/nightly-database-dumps.md`). The app's admin-confirmed per-run purge
  (`run_purge._purge_bucket`) deletes one run's `jobs/<job_id>/` and never `sha256/`;
  outside that path the prefix is never deleted, moved or put under a lifecycle rule
  without the principal's yes. The Skill2Env plugin, removed on 2026-11-21, kept its
  request, handle and auth markers in `skill2env/control/<job>/`, and its phase
  archives, results, progress and receipts in `skill2env/<phase>/<job>/`.
  Those objects stay, nothing writes them now, and the nightly backup still mirrors
  the `skill2env/` prefix. The Harbor run purge selects `harbor_run` jobs, so
  conversion jobs are excluded and no purge deletes these records.
- **The batch bucket's `sha256/`:** empty. On 2026-10-17 all 66,077 pre-U9 originals
  (161.5 GiB) were matched against the CAS by name, size and CRC32C and deleted (#710);
  soft delete keeps them restorable for 90 days. Nothing reads or writes trees there:
  `gcp_batch.runner.run_phase` refuses a manifest without `tree_cas`, and
  `handle.tree_location` gives a pre-U9 handle (no recorded `trees`) the shared CAS.

**Nothing on the control-plane VM (2026-10-05, #733).** The hosted containers bind no
data path, so no run file is written to or read from the VM's disk. A GCP Batch job's
handle is read from its `runner_handles` row and nowhere else: the one-time read of a
`handle.json` a worker from before that row left on disk is removed. Rows whose
`output_dir` names a folder under `/data` (3 `ec2` and 40 `gcpbatch` on 2026-10-05) keep
that value as history. No control-plane process can reach those folders, a purge of
those rows deletes their bucket side only, and the folders stay on the detached disk
until its removal, which needs the principal's yes.

## Retained job logs (2026-09-10)

`GET /jobs/{job_id}/logs` and job status use one authorization check: the submitter,
an authorized operator, a benchmark recipient with readable shared evidence, or a member of
the run's shared organization ([Billing organizations](organizations.md), Runs members see).
Owner-only evidence stays submitter-only; other callers receive a non-disclosing 404.
Logs do not require a Trial row. GCP reads use the phase output manifest and
configured cloud estate (`phase_storage`, which reads every tree, a pre-U9 one included,
only from the shared CAS, and `phase_output_digests`: the ingested
`job_provider_phases` row, else the runner handle in `external_ref`; the trial
artifact locator of ticket 445 uses the same two); the local lane reads the fixed runner log path and
immediate trial directories while this host holds them. A finished docker job's folder is shipped and, once
that upload is verified and its row committed, removed (457, `_ship_local_output`); on a
host that does not hold it, `read_job_logs` finds the local log missing and reads the same files from the shipped tree's
manifest through `retained_log`, the reader the batch lanes use
(`test_a_shipped_docker_job_serves_its_log_from_the_bucket`,
`test_log_route_serves_a_shipped_docker_job_once_the_folder_is_gone` through the route). The allowlist includes `harbor.log`, `job.log`,
`trial.log`, and `exception.txt`, so environment-setup tracebacks remain visible
even when stdout contains only Harbor's summary. File headers identify each source;
configuration files are excluded. Sources share the 32 MiB budget and a 128-file cap.
Local files must be regular files before and after opening. Nonblocking,
no-follow opens reject FIFOs and replacement races without holding reader slots
indefinitely. No caller may select arbitrary paths, buckets or content digests.

Reads are bounded to the shared layer-manifest limit (`read_layer_manifest`'s
default) and a 32 MiB source log. The complete
bounded log is verified and scrubbed against submitter credential values as well
as recognized token patterns before returning its final 256 KiB, so
truncation cannot expose credentials spanning the preview boundary and late
errors remain visible. Larger sources return an explicit `too_large` state, decided from the
manifest's recorded sizes before any byte is fetched (SN-U8); each stored log is then read
through the verifying reader and scrubbed whole, and the in-process `_LOG_CACHE` is gone, so every request reads the store. A
windowed scrub of the tail alone was tried and refused: the keyed-JSON pass pairs quotes across
the whole text, and a registered composite secret can straddle any newline. Excess companion-file counts
fall back to the root log when present, or a capped companion set otherwise,
with the preview marked truncated.
Since 2026-09-29 a launch keeps no per-run key copy. A capture without an agent,
seat, judge, task-secret or gateway credential marks the job without taking the registry lock.
Team launches include the seats' saved credential IDs in the revocation check. Even a team
with no judge or shared agent key uses the vault and role routes for preview and ingest.
For a credentialed capture the worker still holds that lock while refusing revoked
credentials. Both set `job_submissions.log_redaction_by_pattern` (revision
`184c1d2e3f40`), committed before runner submission. A reader of such a run scrubs with the vault's current
material, the submitter's live secrets and token patterns: `gateway_redaction_materials` (`job_logs.py`)
collects every `JobGatewayRoute` secret-ref column listed in `_SECRET_REFERENCE_COLUMNS` (`secret_ref`,
`judge_secret_ref`) and every `PluginRunGatewayRoute` row for `job_id` (one query per scrubber built,
covering judge-only plugin routes under a bound `JUDGE` credential without a `JobGatewayRoute`). Final ingest
and terminal previews build this scrubber before `_ack_terminal` and `finish` release and delete the
gateway keys; a later read or `save_trial_records` pass skips a missing vault blob rather than refusing
(at which point the virtual token is already revoked on LiteLLM and `SHAPES` still matches token shapes),
and an OAuth run is not withheld.
Since 2026-12-01 (STA-115), revoking, expiring, or deleting a bound credential or
launch capture never withholds a finished run's logs, transcripts, grading details,
files, live previews, or trial records: `credential_scrubber`, `build_run_scrubber`,
and the worker's live-preview/provenance scrubbers skip missing or uncertified
credentials and captures and continue masking with remaining live vault keys plus
shape patterns (text from an opaque removed key without a known prefix is no longer
masked by exact value; only a genuine vault or database outage still fails closed
with 503 or retries).

On every lane, explicit trial output, trace, file and folder archive downloads and saved
trial analysis report downloads meter sent bytes as `artifact_download`. The API applies
the prepaid credit check after authorizing the trial or report and before sending the
attachment, returning HTTP 402 when the caller's enrolled prepaid organization runs
out of available credit. Read-only previews continue through their existing routes.
[Transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)

Since 2026-11-15 a trial's files are served under the same exact scrubber, on every lane
(`resolve_trial_artifacts(secrets=...)`): file and trace listings, trace previews and
downloads, outputs, grading details, the run folder's files and archive, and Task QA's
file reads; a name the scrubber would change is left out of every listing (files, traces,
outputs, archive members, grading reports) and the archive, and is refused (404) when asked for by name.
Before, they were masked by token patterns only, so a key with no known prefix was served
as written. When a genuine vault or database outage stops that scrubber from being built, those
routes answer 503 rather than serve unmasked text. Trial records are copied under it
too, and `file_scrub.SCRUB_VERSION` 2 marked the older pattern-only copies stale (3 since
2026-11-21, for copies whose forced 16 MiB cut could split a shape match; 4 since 2026-12-10,
STA-673, for copies made before a sign-in file's base64 copy was masked); a copy whose
scrubber an outage stops (the vault or database unreachable) keeps its incomplete record, so
the next refresh retries it. Since 2026-12-01 (STA-115), `save_trial_records` no longer
marks rows `trial_records.refused` on missing or revoked credentials, and
`trials_missing_records` treats only `complete=true` rows as current so previously
`refused` rows re-record through the existing refresh and `trial-records-backfill` paths. A
streamed window is never cut inside a registered key, the cut forced at the 16 MiB buffer
limit included (`Scrubber.straddle`). Since 2026-11-21 that forced cut also moves back
before any unregistered shape match (a JWT, a provider key, a `bearer` value, a private-key
block), JSON key-and-value pair or backslash run it would split, or that the buffer's end
leaves open (`scrub_cuts.before_open_match`, using the `regex` module's partial matching on
the same `SHAPES`, its spans streamed in order and never all held at once). Every pair counts,
not only sensitive ones, because a cut inside an innocuous pair makes the next window pair its
quotes out of step and miss a later keyed value. Such a buffer waits for that match's end, and
is looked at again at its next newline, but searched again for a forced cut only once it grows
by another 16 MiB. A match still open
16 MiB past its start is no credential (principal, 2026-11-21): once the buffer reaches 32 MiB
only that match is cut through, still holding back a registered key and any shorter shape
match or keyed value at the cut (`before_open_match(..., longest=...)`), so a stray
`-----BEGIN … PRIVATE KEY-----`, an unclosed quote or a long data URL no longer holds the rest
of the file. A preview whose first byte falls inside one drops the
key's end (`Scrubber.cut_head`); and a key that is a whole JSON string is masked inside its
quotes, at every encoding depth, so the document still parses. A window is searched for a
key's forms only as deep as its longest run of backslashes allows (a form JSON-encoded d
times holds a run of 2^(d-1) or more; `_holdable_depth`). The reusable `Scrubber` goes one
level deeper, since a cut or a preview's first byte can leave only part of a form's
backslash run in the window; the one-shot `scrub` does not. A `Scrubber` reused across
windows keeps the forms each window needed (`_known_forms`), and builds none that is as
long as one window and as deep as another. Since 2026-11-23, above 1,000 forms for each key
length (a sign-in file's tokens; a key is the first 16 characters of a form, or all of a shorter
one), `_forms_in` scans a window once per key length and masks only the forms whose key it
holds, so the work is those scans plus one key per form, not one pass per form; forms that
share a key all stay once the window holds it. At or below that count the plain pass per form is
faster (28.5 ms against 30.7 at 800 forms on 256 KiB), so it runs.
The masking is the same, longest form first, except that a form found only in text an earlier
mask wrote (a secret holding part of `[redacted:`) is no longer tried. A key with a non-ASCII
character is also matched as JSON spells it in ASCII (`\uXXXX`, hex in either case) and as
its UTF-8 bytes read in a binary file. A saved sign-in file (the text of a JSON object or
array) is also matched as its standard base64, the copy `env_for` hands a Codex run as
`CODEX_AUTH_JSON_B64` (STA-673); a plain key gets no base64 form. A buffer that is all the start of one registered key
waits for the key's end instead of being cut at the 16 MiB limit. A saved key that is itself a
JSON object or array, standing as a value inside a JSON file, is replaced by a JSON string
(`_mask_json_text`), so a grading report or trajectory that embeds it still parses. On Local Docker and GCP Batch, an individual trajectory JSON download stream preserves the ATIF envelope, recognized tool-definition and per-call record containers, recognized JSON Schema containers under either function-tool parameters field, tool-result structures and per-step metrics after the document exceeds the longest registered composite credential length. Nested credentials in those records and schemas remain masked. Draft 7 dependency property-name arrays keep their list shape; non-boolean scalar values where schema maps require schemas are masked. An unrecognized schema keyword before overflow makes the schema fail closed as a whole; a scalar extension value first seen after overflow is masked in place. Other in-span containers stream unless they match a saved login; buffered objects with repeated keys and over-bound non-structural candidates are replaced whole with `[redacted:credential]`, with their remaining contents discarded. After an ATIF structural container exceeds the span, repeated values are replaced while distinct keys’ canonical JSON spellings alone still fit within the span; once those spellings rule out a saved-login match, the remaining object streams with ordinary scalar and nested-credential scrubbing. A container within the hold span whose canonical value equals a saved login is likewise masked whole as the parsed routes mask it (`_composite_events`). The matcher parses each event once, counts every open container's canonical length as it streams, and canonicalises only a container whose length equals a saved login's. It indexes buffered ranges from each candidate's opening event and removes nested matches from the suffix, so a wide array does not revisit earlier siblings; string lengths are counted without building canonical text. For a grading-only regrade, on every lane, `run_scrubber` joins the
scrubber of its source agent run (`source_agent_job_id`), whose files it serves; `/jobs/{id}/logs` uses the same join, and a gateway route whose job id does not match still contributes its secret. When the source row is missing, the scrubber falls back to the source and grading owners' live and revoked vault keys plus shape patterns and still serves (STA-154; the principal's withhold choice is open). It fails closed only when a vault or database outage stops a scrubber from being built. `run_scrubber` lives in
`job_logs.py`, beside `credential_scrubber`. The
projected transcript masks itself; a plugin's staged run files stay pattern-masked (PR 827).
The rest of this section describes runs launched before then, whose copies stay
readable until purged; the gateway cleanup deletes unreferenced ones at a worker's start.
No production path writes a new context; tests still seed legacy captures through
`record_job_log_redaction_context` so their rows keep the shape production wrote.
Before that change, before runner submission, the worker committed an append-only redaction context
containing the exact injected agent, judge and gateway masking inputs. SecretStore
holds the values; `job_log_redaction_contexts` contains only opaque references.
Readers union all attempts, extracting sensitive JSON leaves as well as masking
recognizable token formats. Original credential rotation or gateway-key deletion
therefore does not remove those masking inputs. Explicit credential revocation
immediately invalidates associated contexts, including inherited regrade copies.
User erasure nulls credential associations instead of blocking deletion. Each cleanup
page can delete up to 32 invalidated copies, recording attempts and completion.
A refused delete waits on its context ID's own retry deadline while new copies
can be purged. Physical cleanup is asynchronous,
while reads immediately refuse incomplete masking. Missing or corrupt recorded
contexts refuse access. Job deletion releases the references
for the existing serialized secret garbage collector. A capture exceeding the
1 MiB diagnostic limit persists an explicit unavailable marker instead of failing
an otherwise valid execution. Readers cap captures at 128 and aggregate context
at 16 MiB; uncertified diagnostic states propagate through retries and regrades.
Missing/corrupt secret material still refuses capture. These limits never permit
partial masking against only an older subset of inputs. Incremental length checks
bound the unique input set before JSON serialization; the final encoded-size check
still enforces the exact stored-byte limit.

The first claim commits an empty (or inherited regrade) baseline before prelaunch
preparation. A transient gateway failure can then retry and record the first real
execution's inputs, while historical attempts without a baseline remain unknown.
A retry cannot establish coverage for old appended logs that lack a context.
Regrades inherit their source job's inputs. Automatic grader retries resolve their
FK-backed predecessor and verify owner, task, retained reference and CAS regrade
configuration. Unknown retry history or unverified lineage persists an explicit
uncertified marker; execution continues while previews refuse partial masking.
Untouched historical jobs retain the existing credential lookup policy;
subscription history without recorded inputs remains
withheld. Capturing injected inputs does not capture arbitrary credentials minted
inside a child process during execution: this is read-time masking, not a claim
that raw stored artifacts were sanitized at their source. Missing artifacts and
retrieval failures remain distinct states. OAuth batches complete their network calls under per-credential locks before
short registry publication, so a slow token endpoint does not hold the global
launch lock. The context tables require migration
`f641a0d27e9b` before deploying the new worker or reader.
Logs are streamed while execution runs (414 layer 3): the docker lane's growing
`harbor.log` from the worker's disk and, on the batch lanes, the
`harbor.log.tail` object the agent VM pushes to its bucket, which the API reads
there (`relayed_log_tail`, ticket 445; no worker copy), are returned with
`streaming: true`, scrubbed like every other read, and cut at the last newline
so a partially written credential cannot escape through a live snapshot; a
batch job whose tail has not arrived answers `agent: pending`. An open page reads the tail
again when its write is announced (`job_log:<id>`, [live events](live-events.md)).
The VM relay's native wake, failure retry and final flush contract is described
in [Live publication from the agent VM](two-vm-gcp-batch.md#live-publication-from-the-agent-vm-414).
Cloud cleanup
failures affect only their own phase and do not discard other phase
diagnostics.

No cache retains previews and no read is refused for following or joining another: every
request reads the store, local or remote. The limiter that did (`LOG_READS`, one read per person
in two seconds and two per process) went on 2026-12-25: it had no recorded incident and refused
a log that moves every second. The route closes its database session before the store is read, so an
open log holds no connection meanwhile. A cancelled request still drains its read before it ends.

GCP reads act as the configured worker account (`GE_GCPBATCH__WORKER_SERVICE_ACCOUNT`),
impersonated through `factory.gcp_worker_credentials`; no key or vault read is involved.
Completed agent/grader digests can be read from the current durable handle while
the job is still running, without waiting for terminal phase-table projection.
This is retained output, not live cloud stdout streaming. Reading logs neither
creates a trial nor changes job status.

## Provider-qualified platform intent — 2026-09-10

Explicit `gateway: "litellm"` submission canonicalizes an unqualified legacy
model to OpenRouter, while a registered prefix such as
`cheaperinference/gpt-4.1-nano` remains unchanged. For compatibility, any
unregistered qualified-looking value remains an unqualified legacy OpenRouter
model id; malformed ids and invalid registered-provider ids fail before a key
is minted. The browser uses the same qualified roster id
when deciding whether a selection needs the gateway, so it cannot silently
reinterpret a CheaperInference choice as OpenRouter.
The run-setup credential selector delegates that comparison to the shared
`gatewayModelId` helper, keeping the retained smoke fallback consistent with
the provider-qualified choices returned by the roster.

## User-funded CheaperInference intent — 2026-09-11

The roster may expose two choices for the same `cheaperinference/<model>`: the
operator-funded Platform route and a `byo_api_key` route keyed by the caller's
CheaperInference credential UUID. The browser preserves the funding route,
`gateway: "litellm"`, and credential UUID together. Admission rejects mixed
funding routes, credentials, providers, or canonical models within one physical
job.

BYOK admission requires a model available to the selected credential and retained
LiteLLM proof for every selected harness. It persists the canonical model and the
name of the login's gateway entry (shared by that login's jobs on the model, see the
own-key paragraph above) but never the upstream key. Input, output, available cache prices and the per-request fee are frozen with
the route (`request_cost`). The spend ceiling uses the direct attempt budget: the token bound at the highest input or cache rate plus output, plus one request fee per trial. Model calls inside a trial sit outside that bound.
Immediately before launch the worker makes sure the login's entry holds the admitted
key and price (`ensure_login_model`) and mints the virtual key. Harbor sees neither the
provider key nor a provider-specific environment variable, and the job names the
canonical model throughout, so ingest replaces no alias.
Queued jobs retain their route when the quote expires or a fee is unknown.
The worker verifies the original credential reference before minting a key.

The server switch `GE_CHEAPERINFERENCE_BYOK_ENABLED` defaults false. Disabled
servers omit the BYOK route and refuse new credential custody, admission, and
activation while leaving active-route cancellation and cleanup operable. It is
enabled only after the LiteLLM GW-05 recovery gate passes.

## Any `LITELLM_BYOK` row funds a run — 2026-09-22 (460)

The user-funded intent above is no longer CheaperInference's alone. Admission
(`_litellm_byok_intent`) finds the `LITELLM_BYOK` row whose harbor prefix names
the target (`litellm_byok_provider_for_model`), requires the credential to be
that row's provider, lists the row's catalog on the credential, and freezes the
listed model's price. DeepSeek's `/models` carries no prices, so its catalog
prices a listed model from the row's `static_prices` (peak USD per million,
2026-09-22). Models without a matching rate remain available. A DeepSeek route
records `upstream_model = deepseek/<model>`, the row's per-token prices and
`catalog_endpoint = https://api.deepseek.com/models`. Refusal messages and the
retry refusal name the route's own provider.

Own-key task submits and benchmark launches prepare the account listing and
any required public price refresh before the first job or group write. Admission
checks the task or draft, or the group or comparison's runnable selection, before
the credential-scoped lookup. Group and comparison preparation still checks
idempotency and selection under its existing locks. Children share the request's
public snapshot and their credential's listing. A rerun reads
its stored sibling launches before taking the advisory lock. An own-key lookup
checks Run again's settlement and current task access or Use latest version's
task eligibility first.
The advisory lock protects the replay check and final task selection. An
existing own-key rerun replays its frozen group and quote. See
[platform gateway](platform-gateway.md) for price freshness and refresh rules.
For a held own-key campaign job, submission stores estimate inputs in
`ge_own_key_budget` inside the existing `harbor_job_config`, including the
trial count. A join replay returns its existing group, including a legacy pledge
without that field, without comparing child job configs. Only a quote fresh
at submission and expired by campaign fire is eligible, while the route remains
unminted and unreleased. The worker can update a matching route's prices and
estimate together. If the refresh fails, launch keeps the original estimate.
See [platform gateway](platform-gateway.md) for the detailed checks.

**Judges on a saved key (2026-11-09).** Any saved API key judges with no CLI, through the
gateway. The picker's API-key rows send `REWARDKIT_JUDGE=openai/byok/<provider>/<model>` and
the row's credential as the JUDGE binding; a picked key on OpenRouter or CheaperInference takes
that route too, and CheaperInference with no key keeps the owner's platform route. `POST
/jobs` refuses such a judge when own-key routing is off, with no key, or with another provider's
key; a regrade refuses it when no gateway is configured. The worker freezes and activates its
route at launch, so a model the key cannot list fails the launch before the agent
runs, as "gateway route unusable". A group copies its first job's selectors into `run_group_env`,
so that table and `job_env` hold the same CHECK. See Own-key judges in [platform gateway](platform-gateway.md).

**Every upstream (2026-10-22).** Anthropic, OpenAI and OpenRouter keys fund the same
intent: each has an own-key row reading its endpoint and LiteLLM provider from
`PROVIDER_UPSTREAMS`, and the route records `upstream_model = <litellm provider>/<model>`.
Launch (`_own_key_row_for`) skips the own-key row when the target's harness takes that
provider's key natively, so a claude-code target with an Anthropic key, a codex or
qwen-coder target with an OpenAI key and an archipelago target with an OpenRouter key
keep their native route (`native_key_provider` in `harbor_roster.py`, the one rule the
roster also reads). The own-key intent runs only when that selection says so
(`byok_selected`), so a native key sent with `gateway: "litellm"` (a run group's shared
choice) is refused as on main, never frozen onto the gateway. A key never takes another
provider's row: OpenRouter lists `openai/`, `anthropic/` and `deepseek/` ids too, so such an
id with an OpenRouter key and no gateway stays on the direct OpenRouter route. The nine CLIs on the direct OpenRouter route are the one exception (#1610): `submit_task_job`
receives `gateway_lifecycle` from the routers (the jobs router, and run groups per child)
unless a cloud lane cannot dial it (the worker's launch rule; local Docker is not checked), and an order of exact targets that are all of those CLIs
on the submitter's own OpenRouter key, one model, one registry plan, no `model_effort` and
only launch options every CLI carries and the gateway catalog lists for the model, takes the
own-key route with no `gateway` field. Anything else stays on the direct route, and so does
an order that names a judge the gateway serves (self-hosted or CheaperInference), one
`_litellm_byok_intent` refuses, or one whose own-key budget fails the spend ceiling (checked
before the redirect is kept; an active gateway job of the same order is answered without it):
the redirect never adds a refusal and never changes the direct route's refusal. On a gateway
pick an OpenRouter key names OpenRouter's bare id, the roster's selection id
(`gateway_selection_id`, now in `ge_cli_core/models/model_shapes.py`), and `own_key_model` maps
it to `openrouter/<id>` for the route's model and upstream; it may do so only for a provider
OpenRouter lists (its upstream's `openrouter_namespace`), so CheaperInference ids stay its own.
The launcher sends that pick by its Harbor name (`openrouter/<id>`) once the key's live listing
is merged (`rosterWithListings`). `ModelTarget` keeps the bare id for either form, and
`ModelTargetRequest` builds a `ModelTarget` when a request is parsed, so a target it refuses is a 422 on
every route. Until 2026-11-11 the Harbor name reached `ModelTarget`, which refused it, and every
own-key OpenRouter launch answered 500; none had ever launched. A gateway-only key (CheaperInference,
DeepSeek) is judged by its own row whatever the target, so another provider's model is
refused with "this <key provider> key cannot be combined with the <model provider> model
<model>", and an unprefixed one as "<provider> model route is invalid", on every lane. Anthropic and OpenAI list no prices, so a listed model takes
OpenRouter's price for the same model when the match is unique.
A key whose own listing fails is refused as "<provider> could not list models for this key
(<reason>)", before any price check, on every lane (live check 2026-10-22: an Anthropic key
not scoped to a workspace answers HTTP 400 and reads `provider_unavailable`).

## Provider-named route picks — 2026-09-16 (PR 412)

The workbench run-setup route and funding-route selects label the gateway route
by the provider the owner's key funds (`ownerKeysRouteLabel`, was `platformRouteLabel`; "<Provider> · owner's key" since 2026-11-14, #1581) and a user-funded
route by provider and credential (`byokRouteLabel`), both shared with the
launcher's agent selector. The submitted intent (`gateway: "litellm"`,
`credential_source`, `credential_id`) is unchanged; only the option text is.

## Harness versions (2026-09-23)

The benchmark launcher and campaign start submit the Version field's exact release in `harness_versions`. An uncataloged launch release returns 409 with the display text in `detail` and a `harness_version_refusal` object identifying the harness and release. For a comparison that object also carries the one-based `comparison_run` index. The launcher uses these fields to place the refusal on the card that submitted it. A campaign start locks the cataloged release it freezes, and a harness with no release to freeze starts an unpinned campaign. A join to a locked campaign keeps that pin; a join to an unpinned campaign launches on its own pick, and any release counts.

Launch requests (`JobSubmitRequest`, `RunGroupLaunchRequest`) carry `harness_versions`, a harness to CLI release map. Before any child job exists, the job and run-group routers and the `ge-ingest job-submit` CLI call `freeze_launch_versions` (which freezes the launch's targets, else its agents, and re-raises a refusal as the caller's own error) once, so every child of one launch runs the same release: a cataloged pick is kept, a pickable harness left out takes its newest live release, and a harness with no release row or no catalog rows runs unpinned as before. The worker refreshes releases at startup, and an admin can refresh a card's harness; an unpinned trial runs whatever CLI its environment image baked in, which can be too old for a new model (a baked codex 0.153.4 refused gpt-6.1-sol). An admitted unknown exact pick refreshes its harness once; a pick still outside the catalog, or any pick while `GE_HARNESS_VERSIONS_ENABLED` is off, is refused with 409, before image publication. A `/jobs` request that replays an active job keeps that job's frozen release for every harness it did not pick explicitly, so a newer catalog release does not turn the replay into a 409; run groups replay before freezing, after the pre-lock missing-release check. The `ge-ingest job-submit` CLI freezes the same way the API does. The catalog and release rows are described in [Harness release catalog](harness-release-catalog.md).

`task_job_config` writes the frozen release into each matching `agents[]` entry under the row's Harbor kwarg (`version` today); for a row with a `digests_kwarg` (antigravity-cli) it also writes the release's recorded digests (`release_digests`), and a release recorded without them is refused at submit as `JobSubmissionRefused`. `execution_snapshot` lifts those kwargs out before comparing the shared kwargs and records it in `ExecutionSnapshot.harness_versions`; the harness identity digest includes it only when non-empty, so unpinned and older groups keep their fingerprints and replay digests (the intent digest also drops an empty `harness_versions`); both `execution_snapshot` and the `/jobs` replay read a stored pin through `pinned_version`, so a pin the release row does not admit is refused or ignored. `run_group_targets.harness_version` persists it and `RunGroupTargetRead` returns it; retries copy the frozen `agents[]` entry verbatim, so a retry runs the launch's release even after a newer one is cataloged.

Every group stores the launch it was submitted with (`run_groups.launch_request`: its selection mode and the request's `run` part, a validated document stored whole). `POST /run-groups/{id}/rerun` (`routers/run_group_reruns.py`, rules in `services/run_group_reruns.py`) submits it again as a new group through the same checks and fan-out as `POST /run-groups` (`submit_group`, `submit_comparison` in `routers/run_groups.py`), over the source's tasks now: all of them when the launch selected all, the same ids for a dataset subset, and one current member per task it ran for a custom benchmark subset (`custom-benchmarks.md`). A comparison sibling's rerun submits every sibling again through `POST /run-groups/comparisons`'s path, linked under a new `comparison_id` and keyed `<bound key>:<i>`, and answers with the new group in the asked sibling's place; each sibling stores the comparison's own launch, not its share of `max_concurrency`, so the split is made once again. A retried key, bound to the run it reruns, replays its group first; a credentialed run is its submitter's alone to rerun (403); a run or sibling still going, or with a failed task awaiting the automatic retry decision, is refused (409), as is a group from before the column or a stored launch the form no longer accepts. The submitter's rerun keeps each stored key (`credential_id`, `judge_credential_id`) while its health is runnable (#2819, 2026-11-26). A stored key that is revoked, expired or otherwise unusable is replaced by the owner's default or only key of its provider and kind (API key or subscription): `rerun_credential` in `services/credentials.py` applies `preferred_credential` (the one default, else the only one) to the owner's runnable keys of that provider and kind. The launch checked the run's route (native, LiteLLM gateway or OpenRouter targets) and its judge selector against the key's provider and kind alone, so such a key runs it the same way (PR 2846: a Codex run on an Anthropic key through LiteLLM, and an API judge with a default subscription, were refused before). A run whose agents are all spendless (`SPENDLESS_AGENTS`, such as nop) and has no other key of that provider and kind takes the owner's default or only runnable key of any provider, or none when no other is usable, as `select_credentials_for_job` picks for it; when several tie with no default among them, the refusal says to mark one as the default, and when several are each the default of their own provider, it names the stored key's provider and kind, since adding one of those clears it (PR 2846). A key that starts machines (a compute provider's token, such as Hugging Face's) is never a candidate for either role. A key the launch picked by itself was never stored, so a rerun picks one again as a new launch would. The judge is resolved first and its key is never an agent candidate, as in `select_credentials_for_job`; an agent that named the judge's own key takes the judge's replacement, since the launch accepts one named key for both roles. When the judge's key was replaced too and the agent's keys tie, the agent also takes the judge's replacement if that key has the stored agent key's provider and kind (any, for spendless agents), since marking another key of that kind as the default would only move the judge's pick (PR 2846). That shared key breaks no tie between defaults of different providers (`preferred_credential` returns no key when two are defaults), so a spendless agent's refusal still asks for a key of the stored provider and kind. Run again, Use latest version and the trial page's one-task offer all go through it, for each sibling of a comparison too. A Task QA experiment's rerun matches its approved request with each arm's `credential_id` and `judge_credential_id` taken from the approved arms (`RERUN_KEYS`), since only `_keys_now` swaps them, and keeps the approved request as it was, so a resent first launch still replays (`validate_experiment`). With several keys and no default, or with none, the rerun is refused (409) with the key's own reason, the role, and the Settings fix (mark one as the default, or add one). That refusal comes after the rerun's own refusals (still going, no moved task, a task the caller may no longer run), as the launch's revoked-key refusal did before. A retried key still replays its group. Automatic retries never swap a key (ADR-0009). The runs table offers Run again on every finished group, dataset and custom alike (`run-groups-table.tsx`, `runs/use-run-again.ts`): a retry of a failed click keeps its key, so the server dedupes it, while a landed rerun or another group mints a new one; a comparison sibling's button says it reruns the whole comparison, and every sibling's row sends the comparison's one key until that rerun lands, a landing clearing only the key it was sent under; and a rerun from a custom benchmark's Runs list marks its Run scores read stale.

Use latest version is the same route with `scope: "newer_versions"` (`RunGroupRerunRequest.scope`, default `"all"`). It reruns only the failed tasks of a custom benchmark group whose benchmark now holds a newer member of the same org and name, read with `member_rows_query` visibility (`newer_version_task_ids` in `services/run_group_retries.py`, which returns the distinct newer task ids in member order; the rerun slices that list to its launch limit). It names nothing unless the caller could launch on the benchmark now, by the rule every launch applies (`load_launchable` in `services/custom_benchmarks.py`, which `_select_custom_tasks` also calls, read here without the row lock): Edit access or a published benchmark, neither archived nor being deleted, and for a campaign group a published benchmark, with its live campaign checked on the tiles. So a submitter who lost Edit access, or whose benchmark was archived, sees no newer member ids and no button, on the runs table and the campaign panel alike; the launch refuses the same caller anyway. Each newer member must also be one the launch would run for that caller, by the launch's own per-task rule (`selection_runnable` in `services/run_groups.py`, which `_select_custom_tasks` uses): `runnable_to` for a plain group, while a campaign group's pinned tasks were granted by its join. A launch holding one unrunnable task refuses the whole selection ("the exact task selection is not runnable"), so a lab account whose Edit grant reads a newer version it may not run (its owner's next version of a fork shared with it, which `trg_tasks_visibility` lands private, and a task share names one version) is not offered that version, and the rest still are. It also names nothing where Run again would refuse the stored launch, by the same rule (`stored_launch_runs` in `services/run_group_retries.py`, which `rerun_request` calls): no stored launch, a stored launch that no longer validates, or, for a caller other than the submitter (an admin, whom the runs table also shows the button), a launch that used the submitter's stored credentials or task drafts. A comparison sibling names nothing either, so the button is never shown for one. A slot counts when its current job FAILED with no cancel stamped and no automatic retry pending, or when it is a void-rerun slot; scored and cancel-stopped slots never count, and the rest of the run may still be going, so this scope skips the unsettled refusal. Since 2026-11-27 a failed slot a regrade holds (`_regrade_holds_slot`) does not count either, nor one the group Regrade would grade (`_slots_regrade_takes`): a Regrade candidate (`_operator_regrade_candidates`) whose job's own trial or lineage root kept its agent output and run tree (`regrade_evidence`, whatever code its grader recorded) and that the Regrade preview does not withhold (`_RegradeEvidence.withheld`), because Regrade grades that answer on the newest version with no agent run; both apply only to a job that ran for one slot. Such a slot still counts when Regrade's task.toml check could refuse it: the newer version declares steps or has no runtime step index yet (`runtime_has_explicit_steps` is not False), the run recorded steps (`recorded_step_names`), or Harbor already refused a regrade of that trial on that version (`recorded_version_refusal`) (`test_use_latest_version_leaves_a_slot_regrade_grades_on_the_fix`, deleted in STA-107). An agent-stage failure, or one with no recorded stage, is no Regrade candidate, so it still counts whatever answer it kept (`test_use_latest_version_reruns_an_agent_failure_regrade_does_not_take`, deleted in STA-107). A newer task id any group with `launch_request.rerun_of` = this group already holds is not offered again, so each version reruns once whether Use latest version or Run again took it, and a new run that fails or is cancelled is retried from that new run. One press takes at most `RUN_GROUP_SUBSET_LIMIT` (500, the launch limit) moved tasks in member order, on both paths, so the next press runs the rest. A Library dataset group never qualifies. Nothing to move is refused (409, "no failed task of this run has a newer version in its benchmark"), and a direct call for a comparison sibling is still refused (409, pointing to Run again, since its siblings failed different tasks). Before its replay check and task selection every rerun request, Run again and Use latest version alike, takes a transaction advisory lock scoped to its source (`pg_advisory_xact_lock` on `["run-group-rerun", <comparison_id or group_id>]`), not a row lock, so the source run's own writers never wait on a launch. A second press under another key (two tabs, or Run again beside Use latest version) waits there; two Run again presses still both launch, one after the other; on the plain path the lock holds until the request's one commit, after the rerun's `run_group_tasks` rows are written, so the waiter finds the newer tasks held and gets the nothing-to-move 409. On the campaign path `join_campaign` commits its tile claim before the launch, which ends the lock earlier, but the waiter then finds those tiles claimed, not open, and if an `adopt_scored` commit ends it before the claim, the claim's `ON CONFLICT ... WHERE state = 'open'` lets only one join take the tiles; the stored-launch, credential and draft checks still apply. It runs the benchmark's published newer versions, so the launch it submits carries no `task_drafts` on either path: a run that ran task drafts reruns the published versions, not the drafts, whose mappings name the old task ids. Its key is `rerun-latest-<hash>` beside Run again's unchanged `rerun-<hash>`, so the same client key replays each apart. A non-campaign group submits the moved ids as a subset through `submit_group(rerun_of=...)`. A campaign group rejoins its campaign through `join_campaign(only=...)` with the campaigns router's launcher (`campaign_launcher`, which now passes `rerun_of` into `submit_group`), over the whole ordinal range but claiming only the moved tasks, and only while the campaign is live and their tiles are open; its replay looks up the campaign launch key `campaign:<id>:<key>` (`campaign_launch_key`). A repeat under the same key that arrives after its join committed the tile claim but before the group is stored finds no group and no open tile; the tiles its own join key holds (`held_claims` in `services/campaigns.py`, the read the join's own repeat uses) count as its tasks, so it goes on to `join_campaign`, which replays the claim, waits on the run-group key and answers the same group (`test_a_repeat_of_a_launching_campaign_press_answers_its_run`); a press under another key is still refused there (`test_two_use_latest_presses_in_a_campaign_launch_one_rerun`). `GET /run-groups/{id}/retry-state` reports `newer_version_task_ids`, the distinct newer task ids in member order rather than slots, so a two-attempt task appears once. The runs table shows the action beside Regrade only when that list is not empty and the viewer may control the run, and on success a status notice with an Open the new run button.

The trial page's no-output offer reads the same selection. `GET /trials/{id}`
returns `latest_version_rerun` (the group and the newer task id) only for a
submitter whose trial's root job belongs to a group, when
`newer_version_task_ids` names an eligible newer member of the trial's own org
and name; the page sends `scope: "newer_versions"` with `newer_task_id`. The
request reads the eligible list in full, refuses an id not in it (409, "that
task's newer version is not offered by this run"), and then selects only that
id, before the per-press slice. Its key is `rerun-latest-<hash>-<task id>`
beside the unfiltered `rerun-latest-<hash>`, so the same client key cannot
replay a one-task press as a whole-run press or the reverse; an omitted filter
keeps the old key and selection.

Two versions of the same harness are compared as sibling run groups over the same task selection, linked by a `comparison_id` (persisted on `run_groups`, returned on `RunGroupRead`). One group never holds two versions of one harness: routing dedup, cost reconciliation and per-target attribution all key on harness and model.

`POST /run-groups/comparisons` (`RunGroupComparisonSubmitRequest`: one `dataset_id`, `selection` and `idempotency_key`, and a `runs` list of 2 to 4 launches, since every version fans out inside one held transaction) creates every sibling in the request's one transaction, or none: any refusal names the compared version and rolls all of them back. Sibling i is stored under `<idempotency_key>:<i>` through the same check, resolve and fan-out steps as `POST /run-groups`. The route first looks every sibling key up: all present with the same intent, and as many as the stored comparison created, returns those groups and their stored `comparison_id`; only some present, or a different intent, is a 409; none present mints a new `comparison_id`. Every sibling must name the same sandbox, so its sandboxes resolve once (under the LiteLLM gateway when any version routes through it, since only resolution refuses an unreachable gateway), after every version's gateway and credential-ownership checks, the lane readiness and one live credential preflight shared by all versions; a publish therefore starts at most once per comparison, as on the single-group route. A harness left on newest resolves once for the whole comparison (across exact-target and agent-form versions alike), two siblings with the same launch and frozen releases are refused as identical, a sibling whose frozen releases equal an earlier one's is refused because nothing it compares is a release, and `max_concurrency` is the comparison's total, which every version must state identically, split evenly; a total smaller than the number of versions is refused, since each version runs at least one at a time. The single-group request no longer takes a `comparison_id`, so a comparison can only come from this route. The created or replayed groups come back from one batched read whose statement count does not grow with the number of versions. The request's optional `origin` names the analysis and issue the comparison tests; `comparison_origins` keeps what the launcher reads and drops the rest without refusing, and a rerun copies its source's row (`ge-analyze-implementation.md`).

Since 2026-10-02 the launcher reads one row per card, at the card's release (`usePickerRoster` keyed by `cardRowKey`), and its launch gate (`run-setup.tsx`) judges each card against that row (`cardRow`); a stored CLI list is checked as of its release rather than as a live catalog. The web launcher (`benchmark-run-launcher.tsx`) builds those siblings with `siblingRunGroups` in `web/src/lib/harness-versions.ts`: group i takes each harness's i-th card. Before launch it refuses two cards that would run the same harness, route, model and release (a card left on newest resolves to the roster's `newestVersion`), two sibling groups that resolve to the same releases, more than `MAX_COMPARED_VERSIONS` (4) groups, and a second card for a harness that cannot pick a version; the selector stops offering cards at that cap, and counts a kept pick that aged out of the roster window as a release. More than one group is sent as one `submitComparison` request; a single group still uses `submitRunGroup` with the same body as before. `harness_versions` carries the cards' explicit picks, including a pick older than the roster's window (the picker still shows it and the API checks it against the catalog); a pick on a harness the roster cannot version is dropped. Subset task ids, including a subset handed in by the benchmark page, are sorted as the server's canonical intent sorts them. The launch's idempotency key is kept in `localStorage` in a slot per viewer, dataset and exact request, and decided under a Web Lock named for that slot where the browser has one, so two tabs launching the same request share one key; the in-page key of an unsettled launch is reused only for the same request, so a request a roster refresh changed gets a new key; so a retry of the same request within 15 minutes of a lost response, even after a page reload, replays the launch instead of running it again (an older entry is ignored, so a later identical launch runs again); it is cleared once any response arrives or the API refuses with a status below 500, and an identical launch after an accepted one runs again under a new key. The form says the concurrency and execution caps are shared across the compared versions. A response that arrives while the benchmark page shows a different task selection than it was launched for, or after the launcher unmounted, updates nothing (a selection changed and changed back still shows it), and Launch stays disabled until that request settles. The form keeps the task count a launch started with until that launch settles or its selection changes (`held`, 2026-11-14, issue 1871). A campaign join's own claims take the tiles its live count comes from, so that count fell to 0 mid-launch and the form read "Select at least one task." beside "Launching…" while the launch went through. A count of 0 with no launch running still refuses with that message and disables Launch, on every caller. The runs table tags each group of a comparison with the first eight characters of its `comparison_id`. An empty card list keeps the "Select at least one harness" refusal. Since 2026-11-11 a launch that joins no campaign also keeps its picks (cards, rounds, cap, continuation, skills, retries, lane and judge) in `sessionStorage` per viewer, benchmark and launcher (`web/src/lib/launch-draft.ts`), so a reload in the same browser tab reopens the form as it was left; a stored model freshness is dropped on reading, and a campaign join stores nothing.

The runs table labels a pinned target `harness@version` in both the row and its details (`run-groups-table.tsx`, from `harness_version` on the target read), and leaves an unpinned target as the bare harness. The row's details name each task by the `org/name` the group ran (`RunGroupChildRead.task_name`) in the task list, the Harbor metrics and the execution lineage, falling back to the task's short id when no name was recorded. Each child also carries the stage and reason of its failed execution (`failure_stage`, `failure_reason`) and the indexed trial that carries that error (`failure_trial_id`); `RunRead.failure_trial_id` carries the same correlated trial on benchmark Runs tabs (projected through `run_list_rows` and filtered per viewer subset in `subset_run_read`, falling back to `soleTrialId` on single-trial runs; calculation version 6, 2026-12-01, asks worker start to refill stored rows so a long exception whose whitespace is outside POSIX `\s` matches the trial the live read finds), and `RunGroupRead.root_error_task_id` names the task of the child behind `root_error`. On `GET /runs`, a row the live read left unresolved gets its failure trial from `viewer_failure_trials`, which matches over every trial and drops a match the viewer cannot open. The expanded row's failure trace (`components/failure-trace.tsx`) names that task, stage and reason, states what the failure means (the reason's sentence, or the task-defect meaning for a refusal that names the reference solution, from `web/src/data/failure-reasons.ts`), shows the stored text, and lets its submitter or an admin download the failed trial's verifier log (**Download verifier log**) when one was indexed; an agent failure offers none. A trial's transcript header names a mismatch with both versions, says "version unverified", or otherwise shows the version the trial ran (the CLI's report, else Harbor's), from the trial-level check in [Run outcome classification](run-outcome-classification.md).

## Owner-only platform funding and the lane allowlist (2026-09-25)

Only the owner (role `admin`) may launch or retry a run the platform gateway funds, except for local `dev_header` fixtures. Local OIDC logins require the owner. `services/owner_key_spend.py` holds the rule: `may_spend_owner_keys` requires `is_owner` or both `settings.is_local_environment` and the `dev_header` identity backend, and `spends_owner_keys` counts a route unless it is a caller's own key (it names a credential: `JobGatewayRoute.is_byok`) or every model on it is served by a self-hosted entry (the route's `entry_model` and its judge are both self-hosted aliases, whichever shape the route has). `submit_task_job` and `retry_run_group_failures` refuse everyone else with `OWNER_KEYS_SPEND_REFUSAL`; the retry checks the acting principal because a clone keeps the original submitter. The gateway's keys are the owner's own, not a separate funder, so since 2026-11-14 (#1581) every refusal and label a user reads says so on every lane: `OWNER_KEYS_SPEND_REFUSAL` ("the model keys here are the owner's own; ..."), `OWNERS_JUDGE_REASON`, the judge conflict ("a <judge> judge is billed to the owner's key and cannot share a run on your own <key> key"), the `<Provider> · owner's key` route badge and the confirm sentence "on the owner's keys". #1581 also renamed the identifiers in code: `CredentialSource.PLATFORM` is `CredentialSource.OWNER_KEYS` and `GateCredentialPolicy.PLATFORM_REQUIRED` is `OWNER_KEYS_REQUIRED` (the API reads `platform_required` too this release). The stored and wire values stay `platform` and the API keeps sending the old codes (`platform_revalidation_unavailable`, `required_credential_source: "platform"`) while the web reads both spellings; the `funding_route` column is still written (a clone copies it) but no decision reads it, and a later release drops it and flips what the API sends. `Payer.PLATFORM` and the compute books keep their names until the platform-payer rename that follows.

`RunnerSettings.allowed_lanes` (`GE_RUNNER__ALLOWED_LANES`, unset means every lane) names the lanes a deployment launches trials on; the hosted VM sets `["gcpbatch"]`. `RunnerSettings.lane_refusal` returns the reason every refusal uses, and refuses any lane that is no longer a `RunnerEnvironment` on every deployment. `POST /jobs` refuses after `resolve_sandbox` picks the lane. `POST /run-groups` refuses before any lane probe. Past the allowlist, both refuse on the lane's own live readiness (`run_group_lanes.remote_lane_reasons`, every non-Docker lane) before writing a job row. `lane_readiness` reports the lane not ready with the same reason, so the launch form shows it.

Agent retries and regrades take the same gate. `_retry_gateway_route` refuses a non-owner a cloned route on the owner's keys, and `_regrade_judge_route` refuses a switch to a judge billed to them, so `POST /jobs/{id}/retry-agent` and `POST /trials/{id}/retry-grading` answer 409 `OWNER_KEYS_SPEND_REFUSAL`.

The job and retry services require each caller to pass `may_spend_owner_keys` explicitly. API routes derive it from the acting principal; `ge-api job-submit` passes `False`, since its `--as-user` is attribution and it has no owner-key gateway route.

The same retries, and run-group operator retries, ask `lane_refusal` about the lane they clone, and the Temporal dispatcher's start pass leaves a row on a lane the allowlist leaves out unowned (and Studio admission never claims it), so a docker job queued by any path never runs on a gcpbatch-only VM.

## Zone stock-outs on benchmark Runs tabs (2026-09-28)

`gcp_zone_stockouts` (`db/tables/run_groups.py` `GcpZoneStockout`, revision `183b1c2d3e4f`) holds one row per `(zone, machine_type)`: the newest failed reservation insert's `observed_at` (database clock), `reason_code` and `observed_by_job_id` (set null when the job is deleted). The worker writes and clears it (`ge_worker/store.py` `record_zone_stockout`, `clear_zone_stockout`); how placement ranks on it is in the worker runbook's run-group placement section. It is shared by every job, so it is keyed on the zone, not on a run group, and stays bounded at one row per zone and shape.

`RunGroupRead.stockout` (`RunGroupStockoutRead`: `machine_type`, `region`, `zones`, `marks`, `last_seen_at`, `expires_in_seconds`) is built in `services/run_groups.py` `stockout_read` from marks younger than `STOCKOUT_TTL_SECONDS` whose shape is the decision's and whose zone is in the decision's region. It is null otherwise, and null once the group has no queued or running child: a finished group has nothing left to place, so the benchmark Runs tab stops showing the warning for it (GCP Batch, the one lane that writes marks; 2026-11-06). The API holds no placement settings, so it reports the marked zones as observed and never judges the region full. The runs table (`run-groups-table.tsx` `stockoutLabel`) renders it as `no n2-standard-4 stock in us-central1-a, -b, -c, -f (last seen 14:39 EDT); placing elsewhere when a region has room`, with the clock in the viewer's own time zone (`formatViewerTime` in `web/src/lib/utils.ts`). The quota-paced badge and its console link render beside it, since the API cannot tell a partial stock-out from a full one and both can be true (PR 526 review).

## Stored run group rows (2026-11-06)

`run_group_summaries` (`db/tables/run_groups.py` `RunGroupSummary`, revision `e7a2c4b8d15f`)
holds one row per group: `summary` (what a list row shows, with the two facts a collapsed row
derives from `children`), `detail` (`children`, `harbor_aggregates` and owner-only `skill_overlay`, up to 170 KB), a
`digest` of both, the read model's `shape`, and `computed_at`, which moves only when the
numbers do. `_run_group_reads` stays the only calculator, and `services/run_group_summaries.py`
stores what it returns. `GET /run-groups` reads rows and the total in one statement;
`GET /run-groups/{id}` reads one row. Either calculates, and logs `run_group_live_read` with
`reason=missing` or `reason=schema`, for a group with no usable row. Other services (skill
refinement, task QA, observability) still call the calculator.

For a package target with no launch lineup or seats, the calculator uses a lineup
digest when every finished, retained package trial produced the same usable lineup.
The stored detail keeps those rosters for REST readers who can open the contributing
trials. Each seat's role and label map are included when the trials agree on that field.
The summary sent to Zero carries frozen launch lineups.

For a package launch, the worker derives its funding tier from saved model-provider
bindings and routes. Saved task-only credentials carry no model funding evidence.
An unknown package tier falls through to the job's ordinary funding calculation.
At gateway-seat activation, an unknown package tier uses the activated seats'
API-key funding.

Launch and comparison write the first row in their own request. Cancel, pause and resume commit,
then `store_answer` takes the group's summary lock before reading the actor's answer.
This keeps a control from overwriting a newer pass with an older read (2026-12-30, STA-1149).
After a purge it stores a separate shared calculation and returns the actor's audit read.
That write leaves an ask, which brings the next pass. Everything else
arrives through `run_group_summary_asks`: each table in `ASK_TABLES` appends in the
writer's commit, with no foreign or unique key, so concurrent job ends never wait on each
other. An insert or delete asks once per group per statement (a transition table), and an
update per row whose read columns moved. Since migration `7c4e1a9d2f60` (2026-11-13) a `trials`
update also asks when `evaluation_config_digest` or `evaluation_config_unrecorded` moves, because
a row counts its scored trials with no leaderboard record by reason (`RunGroupRead.leaderboard_unrecorded`;
since 2026-12-18 no page shows it; see [Run outcome classification](run-outcome-classification.md)).
Since migration `fcc1fa9bc54b` (2026-11-14) a job's shipped run tree asks too. The row lists a
void or failed trial for regrade only when its run kept the tree (`trial_policy._run_tree_kept`):
a worker-local job's `output_dir` and its `job_provider_phases` row for the `grader` phase with
an `output_digest`, or a remote job's `retained_output_ref`. The worker writes that phase row
in the terminal commit, but an upload that fails or passes `_SHIP_DEADLINE_SECONDS` leaves it
unwritten, and `docker_output_backfill` writes it later in a commit of its own. So that table
asks on insert, delete and an `output_digest` update of the `grader` phase only (other phases,
such as a remote lane's `agent` report, ask nothing), and a `job_submissions` update also asks
when `output_dir` or `retained_output_ref` moves. A tree shipped before the revision asked
nothing, so its upgrade asks once for every group a `grader` row with an `output_digest`
already feeds: 256 of 412 groups on the 2026-11-14 production copy. The consumer refreshes
asked groups one at a time, each in its own transaction, and rests `SPACING_SECONDS` (5 s)
after a pass, the same path that answers every group when `SHAPE` changes. `output_dir` and
`retained_output_ref` need no such ask: the worker-local check reads `output_dir` only beside a
shipped `grader` row, and `retained_output_ref` is written with `terminal_status`
(`_commit_terminal_proof`) or when the job is inserted.
`results._ingest_rewards` replaces a trial's map as
one delete and one multi-row insert per 4,000 rows (asyncpg's executemany would send one
statement per row), so a verifier's map costs two asks, not one per dimension. A regrade runs in a job outside the group, so a job's groups also follow
`retry_of_trial_id`. A stockout mark asks only for groups with queued or running children:
production's worst zone reaches 154 groups, and 3 have open work. `run_group_task_revisions`
asks too: a draft runs in its base task's slot, so deleting the draft removes that row while
the group stays, and the stored child drops its draft revision label. Since migration
`b4d81f3c6e27` (2026-11-27) a `job_submissions` update asks when `task_id` moves too: a stored
child names the task its current job ran (`current_job_task_id`, a newer version after a
slot's Regrade), and deleting that version clears it on the job; lineage then reads that
execution with no `job_task_id`. The runs table opens a job that names no task from the Runs
list, found by job id, because a task page refuses another task's job.

`run_group_activity` (`RunGroupActivity`, revision `5d2c9e7b1f46`, 2026-12-30, STA-1149,
[ADR-0127](../adrs/adr-0127-run-group-activity-rows.md)) holds each custom benchmark group's
submitter and whether any of its trials is queued or running. The trigger `project_activity`
writes it in the commit that stores the summary, whichever worker or route that is, and
writes nothing when neither fact moved. `active` is NULL when the group's trial data is
withheld or a count is not a whole number, `submitted_by` when it is blank or the summary's
column and JSON disagree, and both when the JSON names another group. A dataset group has no
row, and deleting the summary deletes the row. The migration creates the table empty. At worker
start `ask_for_stale_rows` ends with `fill_activity`, which writes the row of each custom
benchmark group that has a summary and none, one commit per group. This is the same on every
lane.

`run_group_keys` (`RunGroupKey`, revision `a4d2f6b81c37`, 2026-11-29, STA-72) holds the
keys Zero reads a group through, one row per group and key;
[zero display sync](zero-display-sync.md) says what each key is and who holds it.
`store_group_keys` (`services/run_group_keys.py`) makes the named groups' rows what
`group_keys` derives, deleting the stale and inserting the missing, so a group whose
keys did not move writes nothing, and returns the groups it rewrote. The group pass
(`_key` in `run_group_summaries.py`, at `refresh_group`, `_key_asked` and worker start)
hands those groups and the ones it was asked for to `store_run_page_keys`
(2026-11-30, STA-74), which keys again the stored leaderboard pages of each custom
benchmark with a rewritten group or a group its owner does not see
([zero display sync](zero-display-sync.md), Stored page keys). That write follows the
group keys in the same commit and takes the board key lock (`analyze-board-keys`) after
class 1527, only when it selects a benchmark; no writer takes the two in the other
order. A write of stored groups first takes one
transaction-level advisory lock (class 1527), so each writer derives from what the
writer before it committed. Launch and comparison call it after their first summary
row with `created=True` and take no lock: no other writer sees a group before its
commit, and a launch goes on to its campaign join and commit-time projection, while a
paused group's refresh takes owner locks (`plan_settled`) before it asks for 1527, so
a launch holding 1527 could wait on a refresh that waits on it
(`test_a_launch_keys_its_new_group_without_the_keys_lock`, deleted in STA-107). The lock's wait is held by
`test_a_key_write_that_waited_on_the_lock_stores_what_was_committed_meanwhile` (deleted in STA-107): a write
that waits stores what the holder committed. A launch writes no key while the table is
empty, which it is from the migration until worker start: the web takes a source's list
as complete when Zero's rows and ids agree, so one launch's key in an empty table would
list that group alone. The launch's ask has the pass key it instead
(`test_a_launch_into_an_empty_key_table_leaves_its_group_for_the_pass`, deleted in STA-107). `refresh_group` calls it as
its last statement, so a refresh commits a group's
summary and keys together. `store_answer` writes no keys; the ask it leaves brings the
pass. The pass also keys ahead of its summaries: `_key_asked` reads every ask it has not
read yet and rewrites those groups' keys in one commit that recalculates no summary. It
runs before the first refresh, and after a refresh only when an ask's wake arrived during
the pass (`drain_asks` subscribes to `SUMMARY_SUBJECT` before its first read), when the
last key commit failed, or when the wake listener is down, so a pass no ask joins reads
the asks once (`test_a_pass_no_ask_joins_reads_the_asks_once`, deleted in STA-107); one read took 155 to
283 ms from a laptop on the shared database (2026-11-29), which a start pass over 608
groups used to pay 608 times. A group that turned owner-only, or whose
benchmark was unpublished, while other asks wait therefore leaves Zero's lists after one
refresh at most (`test_a_group_closed_during_a_pass_is_keyed_before_the_next_summary`, deleted in STA-107).
A failed key commit counts as a failed group: its asks stay unread, and the pass rests
and retries as it does for a summary. A group whose rewrite fails keeps its stored
summary and keys until one succeeds, on every lane; the run pass instead drops a run's
stored row (`_withhold` in `run_list_rows.py`), which the group pass does not do.
Every input of a key already asked for its group before this table: `owner_only` and
`submitted_by` on `run_groups`, a benchmark's `visibility`, `archived_at` and
`deletion_started_at`, a task's `generated_origin`, and a draft revision row. A
task's approval asks for a group whose job has no trial yet through the execution a
launch writes for every group task
(`test_approving_a_generated_task_rekeys_a_group_that_has_no_trial_yet`, deleted in STA-107).
The `org_member:` key of a shared organization's group (2026-12-08, STA-598,
[Billing organizations](organizations.md)) also reads who may read each task the group runs.
A task's own change already asked for its groups, and a benchmark's asked for another
benchmark's group only once its run had a trial, so revision `6d2f8b41c9e5` adds the runs with
none. A replacing regrade counts toward the group of the run it grades, and neither change
found that group until the regrade had a trial, so the same revision has both find it by the
regrade's task, whether or not it has one. The
migration creates the table empty. At worker start `ask_for_stale_rows` calls
`store_group_keys` for every group, in the commit that asks for stale summaries: one
statement that writes only the rows that differ and recalculates no summary (deriving
all 607 production groups' keys took 42 to 46 ms on 2026-11-29). It fills the table at
the release that adds it, and it corrects keys an older worker left after a rollback
(its pass clears asks and writes no key) or a later change to `group_keys`, neither of
which asks for a group
(`test_worker_start_makes_every_groups_keys_the_calculated_ones`, deleted in STA-107).

The seat-score migration adds statement triggers that ask the affected run lineage and
keep activity or counted-grade markers in `trial_seat_score_pending`. A marker names
the same transaction's run-list ask and survives deletion of that ask. Score-evidence
changes and reward insertions, deletions, status changes and key changes mark the counted
scope. [A trial's seat-score parts](#a-trials-seat-score-parts) says who answers them.

`trial_keys` (`TrialKey`, revision `d8f2b5c6e471`, 2026-11-29, STA-73) holds the keys Zero
reads a trial's documents through, one row per trial and key;
[zero display sync](zero-display-sync.md), Trial documents, says what each key is and who
holds it. The run pass writes them: `_answer` calls `store_trial_keys`
(`services/trial_keys.py`) after `store_runs`, in the same commit and under the same lock
(class 1526), for the trials of every run it was asked for, a grading job's included, and
for each trial whose job row is gone, which holds its submitter's key alone. It returns
the trials whose keys changed, and the same commit asks the board rule again for each
stored Analyze board covering one, or covering a trial of an asked run that was purged
(`_purged_trials`: a purge moves no trial key, yet takes the page from every reader
but operators) (`store_covering_board_keys`;
[analyze board](analyze-board.md), Delivery through Zero). An Analyze rebuild answers the asked
runs whose trials its page covers and hold no key the same way, before it stores the page
(`answer_unkeyed_runs`, through `_answer_batch`; 2026-12-24, STA-1536). A stored run's share keys (`SHARE_KEYS` in
`run_visibility.py`, the prefixes the `share_part` part also takes) are read back from
the `run_list_keys` rows that commit wrote, and calculated only for asked runs with no
stored row. `_withhold` drops a run's trial keys with its stored row and asks the board
rule for each stored board covering its trials (`store_job_board_keys`)
(`test_a_run_that_cannot_be_rewritten_loses_its_trials_keys_until_it_is_stored`, deleted in STA-107), and
with them every key but its submitter's of each trial whose job row is gone, since a
trial that left the failed run names no job and would otherwise keep the run's share
keys; the submitter's key is the rule's for any trial with no job, so that row stays as
it was and a failed pass rewrites no other such trial
(`test_a_failed_pass_leaves_a_jobless_trial_only_its_submitters_key`, deleted in STA-107). A key write that fails in the pass
commits no rewritten row: the run is withheld the same way and its ask stays for the pass
that succeeds
(`test_a_pass_whose_trial_key_write_fails_commits_no_row_and_keeps_its_ask`, deleted in STA-107). At
worker start `ask_for_stale_rows` writes every trial's keys from the rule under the same
lock (`test_worker_start_writes_every_trials_keys`, deleted in STA-107), in the commit that asks for stale
runs, so a start whose key write fails commits no ask
(`test_a_start_whose_key_write_fails_commits_none_of_its_asks`, deleted in STA-107).

A job on a task other than its slot's names it only to a reader who can view that version, on
Docker, GKE and GCP Batch alike (`benchmark_access.slot_version_readable`; the
shared-job check reaches such a job only through the lineage walk of `shared_job`,
2026-11-28). The group's REST detail checks the reader for a child's
`current_job_task_id`, and the execution lineage for its `job_task_id`. A stored row is read
with no principal, so it checks the group's list audience (`_group_list_audience`): an
operator for a dataset group, the benchmark's own audience for a custom one. An owner-only
row is checked the same way, so its submitter can get no id there for a version of theirs the
benchmark cannot show. A withheld row drops `current_job_task_id` and keeps
`current_job_id`. The group read takes each job's task id from the statement that reads the
jobs, and only when a slot's job ran another task does one more batched statement check who
can view it, one branch per benchmark for a stored batch; any other read looks benchmark
grants up only in its access statement (`test_benchmark_sharing_batch_reads.py`, deleted in STA-107). The
lineage checks in a column of its own statement.

Before storing a shared row, `store_run_group` checks the surviving source trials and authoritative
replacement grades, including grades whose source was purged, with one query against the least-privileged audience
context (`_hidden_shared_group_ids` in `run_group_visibility.py` groups non-`owner_only` rows
by distinct `(audience, benchmark_id)` with `group_id = ANY(uuid[])` over `_hidden_group_arms`,
keeping bind parameters constant as groups grow for a fixed set of audience buckets—bind count
grows with distinct buckets rather than per group—instead of hitting asyncpg's 32,767 limit
above ~565 groups; measured 2026-11-28 on local Postgres 18: N=100 2,125 ms to 12.4 ms, N=1,000
CRASH to 63.3 ms, N=10,000 CRASH to 318.7 ms warm median, failing closed on NULL or missing
access). Owner-only groups need no check because only their submitter reads them. Dataset
groups use an identity-free operator context; both public and private custom benchmarks use
the identity-free benchmark context `(None, custom_benchmark_id)`, and the visibility
predicates evaluate that benchmark's visibility and read-share grants.
Each context still excludes owner-only trial evidence and private skill-job evidence.
On Docker, GKE and GCP Batch, owner deletion and operator purge remove the old summary
under the group lock in the deletion transaction. The job update asks the worker to
rebuild it.
The shared calculation skips purged executions, including jobs without trials, when
checking access and computing children and totals. Shared history skips them before
counting and paging and omits a purged predecessor's id. The group's launch settings
and planned counts stay fixed. For a purged current execution, `surviving_regrades`
keeps a successful, complete, unpurged, authoritative replacement grade in the
outcome counts without restoring the source's cost, usage or history. When the last
execution is purged, shared history is empty and `_all_purged` withholds shared
values unless such a grade remains. A private
benchmark share reaches only its current members and shared run lineage. If any
trial is unreadable in that context, the one shared row sets
`trial_data_visible: false` and drops all trial-derived values from `summary` and `detail`:
outcomes and counts, trial errors and ids, usage, costs, retained metrics, Harbor aggregates,
leaderboard-unrecorded reasons, newer task-version ids, and the stockout and quota-pacing
badges, which exist only once the group's work is placed and would show that the work is
running and how large its placement wave is. The Zero grant stays at the group
list level; the row itself is safe for every reader. Non-owner list reads always use this
shared projection, even when a reader's own grants could open more. A reader who cannot open
every contributing trial (`group_trial_data_readable_to`) gets the row withheld from REST
either way: read from its stored row, or recalculated because that row was missing or of an
older shape. For reports published over a group, `shared_analysis_grants`
(`shared_analysis_grants_query` in `run_group_visibility.py`) runs the same check without its
purge filter (`trial_evidence_allowed`/`_trial_readable_with` and `job_evidence_allowed`/
`_job_visible_with`), built over `_hidden_group_arms(..., probe_each_trial=True)` so it keeps
the submitter override, 3-valued `IS NOT TRUE` semantics, and correlated `EXISTS (... OFFSET 0)`
probes in `_hidden_trials_probe` and `_hidden_jobs_probe`, while materializing the batch's
distinct groups' contributing trials (`analysis_group_trials`), trial-less jobs
(`analysis_trialless_jobs`, so empty trial-less sets never execute the job probe), and one
candidate-anchored `_shared_job_ids` CTE (`shared_report_jobs`) shared with the named-job arm
in one statement (`group_trial_data_readable_to` without `probe_each_trial`,
`_hidden_job_group_ids`, `trial_data_visible_to_group_list`, and `_hidden_shared_group_ids`
retain the join arms). `GET /run-groups`
(`list_run_groups`) asks `group_trial_data_readable_to` with `probe_each_trial=True`, the same
predicates and purge filter read through that probe: it asks it for every group up to the page's
end, the ones its offset skips too, and on a 16,824-trial fixture the join arm read about 16,000
trials for each one (STA-1297, 2026-12-22). `_evidence_readable_groups` and the cohort keep the
join arm. `GET /run-groups/{id}` (`read_stored_run_group`), the execution lineage
(`list_run_group_attempt_execution_history`) and the verdict check (`_readable` in
`comparison_verdict_reads.py`) ask `open_groups` instead (STA-954, 2026-12-23): one statement for
any number of groups, purge filter included, which reads those groups' trials and trial-less jobs
once and works out sharing and organization access for their jobs alone. The lineage's check
before it worked out every job shared with the reader. An id `open_groups` leaves out is refused:
detail and verdicts withhold the values, and the lineage answers no rows and a total of 0. The check
does not look for a run whose job row is missing, because the database refuses that state: the
foreign key on `run_group_attempt_executions.job_id` is `RESTRICT` (`db/tables/run_groups.py:662`).
A group with no execution stays open to whoever `GET /run-groups` lists it for, because each of the
three routes asks the group rule first and answers 404 to anyone else. The group branch of
`shared_analysis_grants` pairs the
evidence check with `shared_group` (alongside the `analyses.owner_only IS FALSE` and named-job
branches in the same statement) to gate
reports published over a group, where an unreadable input fails the group branch for
non-submitters while a purge alone does not (2026-11-28, probe 2026-12-14, unified CTE 2026-12-23).
That statement is built once per process and shape, and reused (STA-1242, 2026-12-23):
`_shared_grants_statement` uses `BoundViewer` and the presence of group and job ids as its key.
`BoundViewer` records operator status and whether an Analyze worker supplies a benchmark share
or organization membership. Each read binds its own `viewer_id`, id arrays and any audience id. A new input
that changes the statement's SQL must join its key. The reason is garbage, not database
time: one build of the sharing statement for a non-operator left about 31,000 objects only the
garbage collector frees (local measurement), and full collections of 697 to 786 ms fell inside 6 of
7 measured history reads. `viewer_statement` beside `BoundViewer` keeps any other statement the
same way, keyed on its builder, the kind of viewer and flags; the trial access check and the Run
scores freshness check use it (STA-868, 2026-12-23), and so do `open_groups` and the workbench links
beside detail and lineage (`workbench_targets`, one statement for tasks, one for runs and one for
both; STA-954, 2026-12-23). So do the other callers of `job_readable_to` and `job_detail_granted_to`
(STA-1495 follow-up, 2026-12-24): the job read of `GET /trials`, `GET /jobs/{id}`, the targets of
`GET /trials/{id}` and a trial's human review; and the jobs history of analyses, which `GET /trials`
asks too. These and the workbench links go through `viewer_rows`, which also pins Postgres's
reusable plan (`plan_as`), and each passes its job ids as one array. Checks that name the
grants themselves, such as a live transcript's (`trial_stream.py`), `resolve_target` and
`jobs_target_context`, build their statement per call and are not pinned. An admin's
`job_readable_to` is `job_owned` alone, the evidence rule every grant repeats, so no sharing is
read for one. The Runs list reads
this one shared Zero row for every reader, and for the submitter lays a REST read over their
own withheld rows (STA-1516, 2026-12-23; both benchmark kinds, every lane).
`useViewerRunGroups` (`web/src/data/run-groups-hooks.ts`) asks `GET /run-groups` with one
`group_id` for each of them after the live stream covers those `run_group:<id>` subjects
(or the one-second deadline expires, [ADR-0049](../adrs/adr-0049-leaderboard-first-read.md)),
keeping `catchUp: true` so a late ready or `run_group:<id>` event still re-reads them.
It draws an answer only when the API says the viewer submitted the group. The custom benchmark
page's settle refresh reads the viewer's own groups the same way per 50-group page when their
stored `active` is unknown (`useMembersRefreshOnSettle`, STA-1149). Anyone else who may
not open every trial still sees the row withheld, a benchmark's owner looking at another
person's group included. Until 2026-12-23 the submitter saw the withheld row there too, the
choice made in #2871 (2026-11-28). Direct REST detail reads for other readers apply trial
visibility per reader: `GET /run-groups/{id}` through `open_groups`, and a comparison's batch or a
chart snapshot, for a benchmark-share reader, in the statement that looks up its grant
(`_granted_reads`).
An expanded row loads execution lineage only when its resolved REST
group read says trial data is visible. The shared stored row stays universal for non-owner
list readers.
A surviving job with no trial row yet gets the same check at the job level. It must
not be owner-only or a private skill job, and must be on a public task or in a
shared run. One job that fails withholds the group, as an unreadable trial would. A withheld
row lists no jobs and fetches no comparison verdicts. `GET /run-groups/{id}/verdicts` returns a
comparison's rows on one measure only when the reader may open every group in that comparison and
every contributing trial, since each row's Holm-adjusted p carries its siblings'; one unreadable
sibling withholds the whole measure ([measured verdicts](../strategy/ge-analyze-implementation.md)).
On Docker, GKE and GCP Batch, a pending retry can leave a stored verdict based on
a deleted score. For verdicts, `open_groups` therefore withholds a group containing
a purged launch job, execution or replacement grade from a reader who is neither
its submitter nor an operator. The rule applies even after remeasurement.
`GET /run-groups/{id}/cohort` lists a member only when the reader can open every contributing
trial, since membership shows that the group finished and was fully graded. An initially
unreadable anchor answers 404. An anchor that passes that check but fails the later cohort
eligibility check answers 409 by default or 200 with `ineligible_reason` when requested via
`include_ineligible=true`; that check also includes trial visibility. The group's own submitter
still finds it in the cohort when it is eligible.
An expanded replica row
whose REST re-read fails drops the earlier read and shows the error, so an old visibility
marker no longer keeps lineage on screen. An expanded replica row whose Zero row says
nothing is running reads its detail, cohort, lineage and retry state once, with no re-read at
the live stream's `ready`; their frames still re-read them (`live-events.md`).
`CALCULATION_VERSION` 6 refills the existing rows, so a withheld row stored before the badges
were withheld loses them; a stored row without the marker fails
closed in the web reader while the worker recalculates it. Direct task-share, benchmark-share
and account-role changes do not ask for a new row; task visibility, task state, benchmark
visibility, membership and fork changes still do. This applies to Docker, GKE and GCP Batch
groups.

For a campaign group on a custom benchmark outside a comparison, `store_run_group`
stores `newer_version_task_ids` when the shared row can show trial data. On Docker,
GKE and GCP Batch, `_newer_versions` checks the submitter's access for surviving
failed or void slots. It asks `settled_failed_or_void_tasks` for those slots because
a task's status can read queued over a failed slot. With no such slots it stores
an empty list. The shared summary skips failures from purged jobs. The retry state and Use latest version keep the failed slot under
the usual rerun rules. A pass over a quiet campaign group costs
2 added statements (14 to 16), and a pass over a failed group costs 7 (14 to 21,
measured by `test_campaign_newer_versions_stored.py` before STA-107 deleted it). An ask row holds only its group, not what
moved, so every pass over a campaign group recomputes the list, at most once per
`SPACING_SECONDS`. The REST reads drop the key. Raising `CALCULATION_VERSION` to 4
makes worker start ask once for every stored row, so each run summary is recalculated once
after the deploy.
Migration `e9cb8dc66a24` asks for such a group when an open tile, a benchmark member or a
rerun of it moves (a member also when it is reordered), or when the retry scheduler settles a failed slot of it with no
replacement ([live events](live-events.md)); the campaign page reads it from Zero
([campaigns](campaigns.md)).

One consumer under the worker's control queue reads asks, recalculates each group in its own
commit, writes only when the digest moved, and deletes only the asks it read. It leaves one
5-second gap after a pass that did work, so a group recalculates at most that often and the
first ask after a quiet spell is served at once. A failed group keeps its asks and backs off
1 to 30 s, through any new asks; the others still clear. A row's shape is a digest of the read model's schema, without its prose, and
`CALCULATION_VERSION`, which a change to what the calculator computes bumps. A group's
retained jobs and outcome counts are read in group, task and job order, so a list built from
them (`harbor_aggregates`, a child's `void_trials`) does not follow the query plan; version 2
refilled the rows written in plan order, which moved only `harbor_aggregates` order in 40 of
383 production groups. A reader
calculates a row of another shape and logs `reason=shape`, and at worker start one
statement asks for every group with no row or a row of an older shape; there is no other
backfill. A row keeps each zone's stockout
mark and a reader drops lapsed ones on the database clock, because a clock-derived field would
rewrite the row forever. The row also keeps the marks' life (`ttl_seconds`), so a Zero reader,
which has no server constant, ages them on its own clock; version 3 refilled the rows to add it.

Measured read-only on production, 2026-11-06: the stockout ask took 47 ms on its worst row, and
one group's calculation took a median 263 ms and at most 1.17 s, so filling all 383 groups takes
about 100 s.

## A trial's seat-score parts

The run pass turns the asks and markers of a team run's lineage into the rows of `trial_seat_score_parts` that the
trial page reads (`services/trial_seat_scores.py`, called from `_answer` after `store_runs`):

1. `seat_score_scope` reads the asked jobs' markers before any source row, so a write that commits later keeps its
   marker for the next pass. It then finds the team trials those jobs touch and walks each regrade up to the trial it
   grades (`resolve_regrade_roots`). A lineage that loops gets no part.
2. `store_trial_keys` keys the asked jobs and every job in those lineages, because a part is read through the keys of
   each trial it names.
3. `store_seat_scores` rebuilds every part of each root, writes those that changed, deletes those that no longer apply,
   and deletes exactly the markers it read. The asks are deleted last, in the same commit.

| Part | Stored for | Payload |
| --- | --- | --- |
| `activity` | A trial with seats and a job | Each seat as `not_used` or `ungraded`, with no grade read |
| `counted` | The same trial, when its counted grade scores a seat or conflicts with the run | Those seats' score, or `conflict` with no number |
| `root_link` | Each regrade below that trial, at any depth | None; the row names the trial |

`resolve_seat_grade` decides each seat. The counted grade is the one trial, of the root and its direct regrades, that
`counted_grade` in `trial_policy.py` marks for the Grades panel; when it marks more than one, no `counted` part is
stored. A pass that fails rolls back, so markers and parts stay as they were.

`drain_run_asks` ends by asking again, under the run-list lock, for each job with a marker and no ask. An older worker
leaves one when it answers an ask it does not know the marker of, even an ask this drain had already read. The insert
notifies the consumer, so a new drain answers it. `ask_for_stale_rows` asks at worker start for each team trial's job
with no `activity` part, unless the job is a regrade.

## Stored run rows (2026-11-14)

`run_list_rows` (`db/tables/run_list_rows.py` `RunListRow`, revision `577af28f5169`) holds one
row per listed run (a Harbor run that adds no grade). `row` is the `RunRead` every viewer reads.
The columns beside it are what the runs list filters and sorts on with no join: submitter
(NULL once the submitting account is deleted), submit time, status and its rank, best reward,
task, grouped, graded, purged, `live_check`, `counted_trials` and `counted_trials_open` ("Member counts"
below), then the search fields twice: `search_fields`, the
`text_search` fields as a `text[]` that the facts statement computes once, and `search_text`,
those fields joined by newlines under a trigram index. `stored_text_search(q)` matches a run
when the joined text holds `q` (the index narrows) and one field holds it, so a `q` spanning
two fields matches nothing, as in `text_search`; the joined pattern ends in one more `%`, so a
`q` ending in a lone backslash, which escapes the closing `%` for a field, never narrows it; a task title can hold a newline, so the joined
text alone could not tell. Then a `digest`, the `shape` and `computed_at`. `run_list_keys`
holds each run's keys: its audiences, its submitter (none when the submitter is NULL), its
shares, and each value of a filter a scalar column cannot hold (`dataset:`, `cb:`, `family:`,
`agent:`). REST reads them (below, "REST reads"), and Zero's runs queries read
`run_list_rows` and `run_list_keys` (the replica publishes them,
`okf/architectures/zero-display-sync.md`). It also publishes the preference-only projection
of `run_list_parts`, but neither the part bodies nor `run_list_asks`. A run of a member task
of a published, live benchmark also holds `cb:open:<benchmark id>` (`OPEN_SCOPE_KEY`, written
by `_keys`) beside its `cb:<benchmark id>`, whether or not one of the benchmark's groups
launched it; an unpublish, archive or deletion takes the key at the next pass. A run of a
member task of a shared organization's live benchmark likewise holds
`cb:org_member:<organization id>:<benchmark id>` (2026-12-08, STA-598). No account holds a key
that starts with `cb:`, so neither opens a run.
Zero's benchmark scope narrows by them for a viewer holding none of the benchmark's keys
(`benchmarkRuns`, `services/zero/src/queries.ts`); REST's scope still matches `cb:<id>` behind
its own benchmark check (`_require_custom_benchmark_scope`).

`run_list_parts` holds what some viewers read on top of `row`, one row per key that unlocks it:

- key `(job_id, part, key)`, cascading from the run's row, indexed on `(key, job_id)`;
- `part` names a `PARTS` entry, and `key` is the one key whose holder reads the part;
- `body` holds the `RunRead` fields it changes: its `trial_rewards` join the row's, its
  `trial_outcomes` are left out of every REST read, and any other field replaces the row's
  (`assemble_run`);
- generated columns `has_preference` and `preference` expose only the presence and value of
  `human_preference`, preserving an explicit null; one `ALTER TABLE` fills existing rows;
- generated columns `has_outcomes` and `outcomes` (2026-11-30, migration `5d81c3f9a2b7`) expose
  only the body's `trial_outcomes`, for Zero's task-family totals, below.

Parts are rows, never columns, because a reader that filters rows (Zero) cannot hide a column
from someone who may read the row. `PARTS` in `services/run_list_rows.py` is the registry:

| Part | Key rule |
|---|---|
| `row` | none; every reader |
| `share_part` | `bench:` (a benchmark's id, or `bench:open`), `bench_owner:`, or `live:<job>` |
| `submitter_part` | `user:<trial submitter>` |
| `owner_part` | `owner`, which no viewer holds; laid over when `viewer_owns` holds |
| `evidence_part` | `audience:evidence` |

Which part a trial's reward lands in follows `trial_visible_to` for the run (`_readers`). A
public trial of an unpurged run goes in `row`. Otherwise its readers are: `audience:evidence`
when the trial is not `owner_only` and the run allows evidence, which covers an admin reading
a purged run; the run's share keys as well when the run is also unpurged; and `user:<trial
submitter>` when the run is unpurged and either allows evidence or was submitted by that
person. A run of an approved group of a published benchmark holds two share keys,
`bench:<id>` and `bench:open` (2026-11-29, [custom benchmarks](../datasets/custom-benchmarks.md)),
and a part is stored once per key, so each of its share parts is two rows with one body
(production held 11,877 runs keyed by its one published benchmark that day).
A `live:<job>` key is unlocked by a reader that runs `shared_job(viewer, job)`. The
trial-derived run fields (`DERIVED_RUN_FIELDS` in `services/runs.py`: `best_reward`, `solved`,
`has_dimension_scores` (the [Runs label](run-outcome-classification.md)),
`evaluation_configurations`, `evaluation_configuration_unresolved_count`,
`evaluation_configuration_unrecorded`, `reasoning_efforts`, `retained_metrics`, and the
`retained_cost_usd` fallback on `cost_usd`) follow the same trial visibility rule across every
run-list lane (`GET /runs`, `GET /runs/active` and `POST /runs/by-tasks` for the Runs table,
benchmark in-progress lists and benchmark task expansions), while `trial_ids` still lists every authoritative
trial of the run. On the live path (`_hydrate_run_rows`), `_trial_evidence_by_job`,
`retained_trial_cost_totals` and `best_of_trials` (over `trial_grade_summaries` when
`job_outcomes` has projected the run) include only trials `trial_visible_to` (or
`public_task_trial_clause` for a visitor) admits. On the stored path (`calculate_runs`), when a
run holds a trial that is not open to every reader of the run (`_readers` returns a key set not
covering the run's `reach`), `row` stores `DERIVED_RUN_FIELDS` from the run's open trials alone
(`subset_run_read`), and each key that opens a restricted trial stores its own
`DERIVED_RUN_FIELDS` in `run_list_parts` where they differ from `row`. A
`row` also stores `trial_outcomes` (2026-11-30, calculation version 5), which no REST read
returns: per trial of the run whose stored outcome is filed under the job's own task, its public
configuration digest, `eligible`, `graded` (a `score_reward`), `solved`, its `display_reward` and
the grade trial ids of its root run trial (`TrialGrade.run_trial_id`). A trial goes in `row` or in
its reader keys' parts as its reward does. Since calculation version 12, when
`public_team_score()` rejects an unpurged public trial on any lane, the row keeps
its reward with `eligible: false` and `individual: true`. The trial submitter's `user:` part
supplies the original eligibility. Without a submitter there is no override.
Each grade follows its own `_readers`. A key that adds a grade alone carries
`{"grades": [...]}`. The browser unions grade IDs without changing eligibility.
`assemble_run` skips outcome-only parts. Zero's `runs.byFamily` folds the outcomes
into the totals and grade counts `POST /runs/by-tasks` computes per request
(`run_totals.py`). A grading job's share keys come
from `_keys` on that job, and a `live:` share of it is never followed, so a run's parts do not
change with the batch that stores it (`test_a_runs_outcome_parts_do_not_depend_on_its_batch`, deleted in STA-107). A
regrade's `human_preference` points at its source run's answer only in `row` when everyone reads
the source trial; otherwise each reader key of the source trial gets the pointed answer in its
part, written only where it differs from the run's own. `can_retry_agent` is never stored and
the row keeps `False`. It turns on `runnable_to(viewer)` and on who holds the current draft
revision, so a draft save would ask for every run its author has on the task. The server checks
again at `POST /jobs/{job_id}/retry-agent` (`routers/jobs.py:552`, `retry_agent_job` in
`services/jobs.py`: submitter at line 1488, `runnable_to` at line 1532). On every lane it
refuses an ungrouped regrade job (`retry_of_trial_id`), which has no agent run to clone; a
grouped one goes to `retry_run_group_job` first and reruns the run behind it through its slot,
as the group's Retry failed does (`_agent_run_source`). The runs table hides Retry agent on any
regrade row: its trial page regrades it, and the group's Retry failed reruns the agent.

Asks follow the run-group design. Each `ASK_TABLES` row names a table, the SQL that finds the
runs a written row reaches, and the columns the calculator reads there. An insert or a delete
asks once per statement through a transition table. An update asks from each old or new row
that has no twin, a row on the other side with the same key and read columns, since Postgres
refuses `UPDATE OF` together with transition tables; a changed key asks for the run the row
left and the run it joined, and a statement matching no row asks nothing. The key is the
primary key, except for `custom_benchmark_tasks`: one UPDATE permutes its deferrable
(benchmark, ordinal) key (`_rewrite_members`), so its twins match on (benchmark, task) and a
reorder asks nothing while a repoint (`repoint_members`) asks for the old and the new task's
runs (`TWIN_KEYS`; no other asked table's positions are ever rewritten). The
`custom_benchmarks` row (revision `c8e4a17b93d6`, 2026-11-29) asks when a benchmark's
`visibility`, `archived_at` or `deletion_started_at` moves, the columns `public_benchmark`
reads: for the runs of its groups, which gain or lose `bench:open`, and for the runs of its
member tasks: each gains or loses `cb:open:<benchmark id>`, or its organization's scope key at
an archive or a deletion, and a share crosses to a member
of any published benchmark. Publishing or
unpublishing production's published benchmark asks for about 11,877 runs, answered in
commits of `RUN_BATCH`. The runs reached are
walked through retries, regrades and their sources, and the reward map's sources: dataset
publications, pipeline runs and definitions, and fork ancestors through
`tasks.forked_from_digest`. A task's runs (`_TASK_RUNS`, stated once and used by the family,
fork, member and dataset seeds) are the submissions naming it and the runs whose trial names
it, since the calculator reads a task through `Trial.task_id` and an imported Harbor run can
have a trial naming a task while its submission names none. Each insert into `run_list_asks` carries
`asked_in = pg_current_xact_id()` under `UNIQUE (job_id, asked_in)` with
`ON CONFLICT DO NOTHING`, so a commit asks once per run, and it sends `queue:run-list`.
The generated-origin backfill runs before the tasks ask starts watching the mark.
A mark change addresses the task's existing runs and the groups holding it, the same
scope as the retained origin ask. Both writes in a normal fork share one transaction.
Production's widest reach is 62 runs for one task family, 460 for one run group and 2,948 for
one dataset's pinned tasks. The migration copies the registry as it stood (frozen SQL, asking
for nothing), and `test_run_list_rows.py` fails when either copy changes alone; the benchmark
row's migration holds its own frozen copy under the same test module. Its guard test
records every column the calculator reads, `row` and parts alike, and fails on one no ask covers.
`RUN_JOB_COLUMNS` and `RUN_GATEWAY_COLUMNS` in `runs.py` name the job and route columns
shared by the run read and this ask registry;
the graded-runs read refuses an unlisted job-column load.

The consumer `run_list_rows` runs under the worker's control queue. At start it asks, in one
statement, for every listed run with no row or a row of another shape (the backfill). A pass
reads every ask present and answers them in commits of `RUN_BATCH` (500) runs, oldest ask
first, and before each commit after the first it reads the asks committed since and answers them next, in commits that hold no run of the backlog (a run that fails whenever it is asked for would otherwise send each batch of a rebuild to one-at-a-time commits; `test_a_run_asked_during_a_pass_shares_its_commit_with_no_waiting_run` (deleted in STA-107)), and one batch of the backlog follows each such commit, so a run asked for again during every commit cannot hold a rebuild (`test_a_run_asked_for_during_every_commit_does_not_hold_the_waiting_runs`, deleted in STA-107), and a
run made private during a rebuild is rewritten within two commits and not after the rebuild
(2026-11-29; Zero lists a run by its stored keys alone, `zero-display-sync.md`); a run whose rewrite fails alone has its stored row, keys and parts dropped in its own commit (`_withhold`), on every lane, while one of the asks the pass read for it is left (none left means a commit stored the run after all, its reply lost or another worker's, so the row stays), so no Zero list shows a dropped run until a later pass stores it, while REST lists it by the live rule, because a run whose ask waits with no stored row sends the read to the live queries (`_moving`, below), and it keeps its asks; a drop that fails is logged and holds up no run after it, and that run keeps its old row and keys, which Zero still lists it by, until a later pass rewrites or drops it from the asks it kept; each commit takes advisory lock class 1526, reads its asks again and leaves out a run whose asks
are gone (another answer stored it while this one waited; 2026-12-24, STA-1536), recalculates its runs, rewrites a run only
when its digest moved (the digest covers the parts), and deletes the asks it read for them. A
rewrite writes only the key and part rows that differ (`_store_changed`): it deletes the
stored keys and parts the run no longer has, inserts the new ones, and updates a part whose
body moved, so a row it keeps is untouched and Zero copies no change for it. Until
2026-11-27 it deleted and reinserted every key and part of the run, so a commit that moved
only a token count rewrote all of them (about 200 `run_list_keys` and 110 `run_list_parts`
writes a second on production, 00:07-00:12Z that day, with no grant changing). A second
five-minute window, 01:59:56-02:04:59Z, wrote no key or part rows, and the write-ahead log
grew about 14 MB a minute against about 32 MB in the first. After #2855 deployed, its one-time start pass
rewrote 3,900 runs in 03:03:47-03:08:49Z, with 13,197 key writes (3.4 per rewrite) and
6,625 part writes (1.7 per rewrite). The pass finished around 03:09Z. On `ge-dev-pg`,
`pg_stat_wal` showed about 30 MB/min during the pass and about 10 MB/min in steady state,
mostly full-page images. These are instance-wide WAL rates, so the share of the difference
due to key and part writes remains unverified. A commit that fails retries each of its runs
alone, and a failed run keeps its asks with a 1 to
30 s backoff. One commit over all 10,670 runs of the production copy took 38.8 s and 746 MB on
an 8 GB worker VM (2026-11-15), about 70 KB a run, so a batch of 500 holds about 35 MB for
about 2 s, however many runs a write such as a member removal asks for. Nothing is refused or
left out: the pass goes on until every ask it read is answered. `SHAPE` digests the read
model and `CALCULATION_VERSION`. Version 3 (2026-11-29) makes worker start ask for every
row again, so each published-benchmark run gains `bench:open` and each run a share now
crosses to gains its benchmark key; the migration creates the ask's triggers before it
rewrites every account's list, so it locks `custom_benchmarks` before any account row as a
benchmark write does, and it asks for nothing itself, because Migrate
runs before Deploy and the old worker would answer with the old keys. `viewer_run_keys`
named each published benchmark until that pass had run; it now returns the stored list alone
(2026-11-29, STA-71), so a row stored before version 3 is closed to other accounts until rebuilt.
Version 4 (2026-11-29) asks for every row once more so each member run of a published
benchmark gains `cb:open:<benchmark id>`; it needs no migration, because the
`custom_benchmarks` ask already names a benchmark's member-task runs.
The organization's scope key (2026-12-08, STA-598) took no new version, because production had
no shared organization: a run stored before that deploy gains the key when its row is next rewritten.
Version 9 (2026-12-08) asks for every row once more, so each run a shared organization opens to
its members gains `org_member:<organization id>`; run groups' own version goes to 9 with it.
Version 5 (2026-11-30) asks for every row once more so each gains `trial_outcomes`; its
migration adds the `trial_outcomes` ask (`ASK_TABLES`, seeded by the outcome's own `job_id`,
with JIT off like every ask function), so a projection that changes an outcome rewrites its
run's row.
The `trial_team_members` ask (2026-12-25, STA-1591) names the run of a team's agent whose
planned harness, planned effort or effort it ran at (`observed_reasoning`) changes. Its
migration (`c4a7e19d35f2`) installs the ask's triggers and that empty column, and asks for no
run already stored. Version 11, in the release that reads the agents, asks for every row once more,
so a stored team run gains its agents' efforts and a stored control run loses the harness's default.
Version 8 asks again at worker start so completed receipt replays also show their measured
cost in stored run rows on Docker, GKE and GCP Batch. REST uses the live calculation until
the new shape is built. Zero receives the corrected rows as the worker commits them.
Both this consumer and `run_group_summaries` run one loop,
`serve_asks` in `services/ask_consumer.py`: start ask, drain, failure-only backoff, and an idle
wait with no timer; only the summaries pass a gap after a pass that did work.

The owner part sits under one key for every run because `viewer_owns` also admits an admin to a
run that is not private, including one whose submitter was deleted, so the owner part cannot
hang on the submitter's key. Such a run stores no `user:` key. Each pass walks the run lineage
twice, once for `live_check` and once for the keys, in two statements that cannot share a walk
(a shared `run_lineage()` still compiles into each); each walk starts only from jobs naming a
parent, not from the asked runs.

### REST reads (2026-11-15)

`GET /runs`, `GET /runs/active` and `POST /runs/by-tasks` answer from these tables through
`services/run_list_reads.py` (`read_runs`, `graded_runs_by_tasks`). `RunFilters` lives in
`services/runs.py`, where `list_runs` and `run_conditions` take it whole; the router's
`run_filters` builds it. A reader's keys come from `viewer_run_keys`
(no statement for a visitor and one read of the account's stored `users.permissions`;
[custom benchmarks](../datasets/custom-benchmarks.md) says what writes that list).
The run list uses `fallback_run_keys` for visitors and readers without stored
accounts (benchmark ranking reads stored shared counts on
`canonical_dataset_publications` since 2026-12-02, STA-208). One
`viewer_run_grants` statement finds both its
live-shared runs and live preference-source keys,
including sources without a stored run row; candidate ids come from live rows and preference
parts. A partial index on preference-bearing part keys supports those candidate reads.
Source keys open parts only, while `keys` open run rows; the page is the
runs that hold a key or are a live share, filtered and sorted on the stored columns and
`run_list_keys`, and one statement lays each run's unlocked parts over its row
(`assemble_run`). The owner part is laid over the reader's own runs and, for an operator,
every run. `can_retry_agent` is computed per request for the reader's own runs
(`retry_access`, one statement), so a grant downgrade needs no rewrite. A signed-out page
reads no trial and no job total outside the checks over asked runs, because the row holds
whether a run is graded. After the caller is authenticated a page sends two statements to a
visitor, three to an operator (four when the page holds their own runs) and six to a signed-in
account (two for keys, one for live shares, the total, the page, retry access).
For a nonempty by-tasks batch, `task_run_totals` reads projection states and
configuration totals. With trial IDs it also reads grade counts and the IDs to show
individually. For multi-trial runs containing such an ID, one more query reads
visible trials' configurations. Each page supplies its own `individual_trials`
and `split_configurations` so the table can regroup the remaining trials by digest.
A comparable import adds a separate read for import totals.

`GET /runs/active` takes a `cursor` and returns `next_cursor` (`ActiveRunPage`). The cursor
holds the submit time and job id of the last run the page fetched, taken before the live rule
drops any run it re-reads. So a short page can still name a next page, and a null `next_cursor`
ends the walk. `read_runs_page` returns that key; `read_runs` keeps its `(items, total)` return
for `GET /runs` and the other callers.

Until a build is recorded (next section) these routes answer from `list_runs` and
`list_graded_runs_by_tasks`, as before, and log `run_list_live_read reason=building`. Once it
is, the statement that reads the total also compares two sets of the runs whose ask waits in
`run_list_asks` (by-tasks does this in its build statement). One set is the runs the live rule
lists under the page's filters: `run_conditions`, or `graded_run_conditions` over the requested
tasks' families for by-tasks, both in `services/runs.py` and used by the live reads themselves.
The other is the runs the stored columns and keys list (`_conditions`). By-tasks pairs each run
with the requested family it is listed under: the live side by `run_family`, the stored side by
the row's `family:` keys. When the two sets differ (`_moving`), the whole read is the live
queries' and logs `run_list_live_read reason=pending`, so a run submitted after the build,
purged, made private, finishing, moving into or out of a filter, or returned from a fork to its
parent's history is listed or left out at once, total included (`test_run_list_waiting.py`, deleted in STA-107).
Both directions of the comparison read the same materialized sets. On 2026-11-27,
this cut the local by-tasks build check from 11.3 s to 0.4 s. PostgreSQL's JIT was
compiling each input twice, even when the unfinished build skipped them.
Undoing a return needs no pair: a returnable fork is private, so the run's stored audience is
wider than its live one and `withheld_runs` leaves it out (next paragraph). This applies to every lane the routes
serve: the Runs table, benchmark in-progress lists and the benchmark task expansions that call by-tasks. A
read with no asked run, or none that moves, sends no extra statement. Within a stored page, a
row of another shape, a row with no reward map or that no longer validates as a `RunRead`, and
a run whose ask waits are read by `live_run_reads` (the live queries over just those runs) and
logged `run_list_live_read job=<id> reason=shape`, `schema` or `asked`; `_stale` is that check.
That read applies the page's live rule again (`run_conditions` under the page's filters, or
`graded_run_conditions`), so a run that left the page after `_moving` looked, because its ask
committed between the two statements, is left out rather than shown with its new values
(`test_a_run_that_leaves_the_page_after_the_check_looked_is_left_off`, deleted in STA-107). By-tasks keeps each
task's first `limit` fetched rows and says more follow from the rows it fetched, so a run
deleted or left out between its page and its live read leaves a hole and moves no other run
onto the page (`test_by_tasks_pages_by_the_rows_it_fetched_when_a_run_vanishes`, deleted in STA-107).

What the stored row hides these routes hide on those lanes, so the two cases under "Where this
differs from the plan" are what they show. A run `withheld_runs` names (next section) is left
out of the stored page; when the live rule still lists it, such as a run whose trial turned
owner-only, its read is the live one, which shows each reader only the rewards it may read
(`test_a_trial_turned_owner_only_is_read_live_for_every_reader_until_the_pass`, deleted in STA-107). Zero's list
cannot read live and withholds that run until the pass (`okf/architectures/zero-display-sync.md`).
The order of a stored page still comes from the stored columns, so a change to a value a sort
reads moves the run when the pass writes its row (one pass over all 10,670 runs of the
production copy took 38.8 s). The row's write sends `job_stage:<job>` and
`user_runs:<submitter>`, which the Runs table and benchmark in-progress lists hear for the viewer's own runs
and for each moving run they list.

Where this differs from the plan: `owner_part` is a part row, not a column on `run_list_rows`;
updates ask through statement triggers, not `UPDATE OF ... WHEN`; and the plan's source list
lacked the reward map's tables, `trials.submitted_by` and `trial_rewards.value`, which the
guard test found. Two cases differ from the live read (`list_runs`), each held by a test, and
now differ from what REST showed before it read these rows. The live read's signed-out redirect to
a regrade's source has no unpurged check on the source run, which a signed-in non-admin read
has, so for a purged source it shows a visitor the pointed answer and the stored row does not;
copying it would show a visitor what a signed-in non-admin is refused
(`test_the_stored_row_has_no_redirect_to_a_purged_source_for_a_visitor`, deleted in STA-107). An admin who submitted
an `owner_only` trial of a purged run gets no key for its reward, which the live read shows them
when the run allows evidence (`trial_evidence_allowed` admits a trial's own submitter); no key
tells that admin from another submitter, whom the live read refuses a purged run's trial. The
same holds for any trial of a purged `owner_only` run that admin submitted, which only ownership
opens (both cases of `test_an_admins_own_trial_read_only_by_ownership_has_no_key_once_purged`, deleted in STA-107).

Cost, measured on 2026-11-15 on a local copy of production (data to 2026-11-09, 10,670
listed runs) with each rebuild rolled back, at a load average of 60 to 236, so single timings
vary widely. One run alone, `store_runs` three times, median: a lone small run 0.86 s, a run in
the copy's largest group (300 jobs) 0.71 s, a run in the 62-run family 0.15 s, each 26 to 30
statements. The widest single write, one dataset's members, reaches 2,978 runs; one pass over
them took a median 14.4 s (3.8 to 22.4 s, 1,078 statements). One pass over all 10,670 runs,
the backfill, took 22.2 s once. Those figures are for one commit over all the runs; a pass now
commits every 500, and only a failing batch's runs go alone, 1 to 7 minutes at those medians.

### Builder run times (2026-11-30)

`run_visibility.account_run_keys()` names the stored keys every non-operator account holds
whoever it is: its audiences (`audience:public`, `audience:signed_in`) and `bench:open`. The
benchmark builder's `task_times`, which takes no principal, counts a run whose `run_list_keys`
hold one of them ([benchmark builder](benchmark-builder.md), Run times), so it reads what any
signed-in account could, for admins too.

### Member counts (2026-11-18)

On 2026-12-22, STA-1070 updates run-list calculation version 10 to refresh
existing imports. When the build records its new shape, it queues member
counts for families with imports, including the parents of returned forks.
The existing score drain refreshes the viewer overrides.

`graded_counts` (`services/run_list_reads.py`) gives `task_graded_counts`' per-family graded-run
and graded-trial counts from the stored rows. The benchmark members list, dataset reads and
catalog search call it through `run_visibility.graded_counts`, which imports it where it runs
(`run_list_rows` reaches those reads, so a module-level import is circular), and get the same
figures the live statement gives each reader. The canonical Tasks fallback opts into
`GET /tasks?dataset_id=…&include_member_counts=true` (STA-409): the route counts only the
filtered visible page once and attaches `member_counts` to its task reads, with explicit zeros.
Without the flag it does not count; the flag without a dataset ID is refused. The existing
canonical POST remains available to API callers, not the web page.
`calculate_runs` writes two columns on each row: `counted_trials`, the run's authoritative
trials that `counted_trial` accepts, and `counted_trials_open`, those among them that every
reader of the run reads. A trial is
open when `_readers` gives it no key set (a public-task trial) or a set holding every key the
run is reached by: its audience key, its submitter's `user:` key, its `bench:` shares and its
`live:` key. The read counts the rows each asked `family:` key reaches for the reader
(`_conditions` with `graded_only`) and sums `counted_trials`, behind the by-tasks gate
(`_families_live_reason`): with no finished build of `SHAPE`, or a waiting ask that moves a run,
the whole read is the live statement's and logs `run_list_live_read reason=building` or
`pending`. A family with a run whose two numbers differ, whose shape is not `SHAPE`, whose
counts are unset or whose ask waits is asked of the live statement alone, and the read logs
`reason=mixed`. So a trial a reader cannot read never changes a figure. The gate sees an ask only
when it moves a run in or out of the graded set. A trial that starts counting inside a run that
stays graded moves nothing, so the waiting ask itself sends the family live until the pass
answers it (PR 2210 review, 2026-11-18). A trial that does not count is in neither number, and
its run still serves from the rows. In production (census of 2026-11-18: 16
benchmarks, 519 families, 477 with a graded run) no run holds a counted trial some reader of the
run cannot read, so no family answers live today; the rule stays for when one does.
`test_task_graded_counts_readers.py` held the figures until STA-107 deleted it: nine families, four readers (owner,
grantee, stranger, operator) and a visitor, counts written by hand, run on the live statement
and on the rows. The ninth family is a private-evidence run with no submitter. No key reaches
it, so its row is stored as open and no reader counts it. The same file held the waiting-ask
cases (a run that stays graded, and one that leaves the graded set, which logs `pending`) and
compares the rows' counts with the live statement for every viewer and share state over the
`test_run_audience_keys` corpus, where it pins the two live-checked runs' open counts by hand.
The live and stored counts are equal by design, so only a statement capture can see which one a
read uses: the same file asserts that `list_members` and `search_catalog` each run the count
gate once; STA-107 deleted `test_catalog_query_work.py`, which asserted it for `list_publication_tasks`.

The stored read costs more statements than the live one: the owner's and a stranger's counts
call runs 5 against the live 3, the member's and the operator's 2. On the local seed DB time
fell for all four readers (median per request, live to stored, 20 requests each: owner 69 to
37 ms, member 68 to 23, stranger 50 to 37, operator 64 to 25) and wall time for three; the
stranger's rose 7 ms (2026-11-18). Those timings are warm (the first request per reader was
dropped and the local buffers were warm); no cold-cache timing was taken. A waiting ask adds
one `EXISTS` per stored row and sends its family to a second live statement. With 20 asks
waiting and no worker answering, the owner's request was worse than live (DB +8 percent, wall
+64 percent) and a stranger's was worse on wall time (+15 percent) but better on DB time (-6
percent). The member's and the operator's stayed under live. With none waiting all four were
under live. These figures are from the local seed on 2026-11-18, with the machine at load 17
to 26, so compare each reader's stored figure only with that reader's live one. The live
statement costs about 1.0 s in production (`EXPLAIN` 981 to 1,077 ms, 330 members,
2026-11-18). The production target is a median of at most 500 ms for the counts step of
`dev-admin` on the 330-member benchmark over 7 warm requests, with a byte-identical body; the
stored read has not run there yet. The stored statements are not pinned with `plan_as`: the
member's and the operator's count statement ran no generic plan in 24
reads on one connection (`pg_prepared_statements`, 2026-11-18). The owner's and a stranger's
statement is not listed there, and production is not measured.

The asked families reach the statements as two `unnest` arrays. A `VALUES` list had no
SQLAlchemy cache key, so the gate was rebuilt and compiled on every call and added 30 to 50 ms
of wall time for the owner and a stranger (2026-11-18, local seed);
`test_the_count_gate_is_cached_whatever_families_it_asks` held the key until STA-107 deleted it.

Revision `3a2668370544` adds both columns as nullable, a catalog change with no table rewrite,
and `CALCULATION_VERSION` 2 makes worker start ask for every row again. That pass runs on the
worker, not in a request and not in the deploy. A pass commits 500 runs at a time
(`RUN_BATCH`): 10,670 production runs took 38.8 s (2026-11-15), and 17,301 rows of the local
seed took 49 s (2026-11-18). Until the build is recorded, every run-list read, these counts
included, is the live statement's. The downgrade drops both columns; the older code's shape
then differs from the rows', so its worker start rebuilds them.

### The build record and the withheld runs (2026-11-15)

`run_list_state` (revision `8c3e5a17d924`) holds one row, the `shape` the rows were last built
for and when. `record_built_shape` writes `SHAPE` in the commit that leaves no listed run
without a row of that shape, which the start ask and every pass run, one that finds no ask
too, so a failed write is retried
(`test_a_build_record_that_failed_is_written_by_the_next_pass_with_no_asks`, deleted in STA-107). A run listed
later does not take the record back; its row waits for its ask like any write
(`test_a_build_is_recorded_only_once_no_listed_run_lacks_a_current_row`, deleted in STA-107). A deploy that changes
`SHAPE` leaves the old record until every row is rebuilt
(`test_a_marker_of_an_older_shape_is_replaced_by_the_next_finished_build`, deleted in STA-107). A REST read serves
from the rows only while the record equals its `SHAPE`; until then it answers from the live
queries and logs `run_list_live_read reason=building`.

While a run's ask waits in `run_list_asks`, its stored keys, rewards and preference can be
older than the live rule. `withheld_runs` (`services/run_visibility.py`) names, for a reader's
keys and live shares, the asked runs the reader reaches but must not be served the stored row
of until the pass rewrites it and deletes the ask. A run is named when:

- it holds one of the reader's keys that `job_visible_to` now refuses (its task gone private,
  or purged for a visitor);
- its row still shows a trial's reward that not every reader reads (a trial turned owner-only,
  or the run purged), for every reader, the submitter and operators included;
- one of its parts still holds a trial's reward that `_readers` no longer gives that part: a
  share or evidence part once the trial is owner-only, a share or submitter part once the run
  is purged. It is named to every reader who reaches the run, not only that part's key holders
  (`test_a_trial_turned_owner_only_withholds_a_share_part_holding_its_reward`, deleted in STA-107);
- it is a regrade whose row holds a preference and the trial it regrades stopped being
  everyone's (`test_a_regrade_whose_source_turned_owner_only_is_withheld_with_its_preference`, deleted in STA-107).
  The row takes its source run's preference while that trial is everyone's, and `withheld_runs`
  cannot tell that preference from the regrade's own, so a regrade holding its own is held too
  until the pass: the rule errs toward withholding and never toward showing;
- a preference part the reader's key opens still points to a source trial the reader can no
  longer read (`test_a_regrade_with_a_shared_preference_is_withheld_when_its_source_closes`, deleted in STA-107).
  After the pass, Zero lists the run by the keys stored with its rewritten row.

The rule is read once per asked run, in a one-row lateral inside `withheld_runs`, so what
a call reads of `trials` follows the asked runs and not the table, for Zero's authorize
answer and the stored REST pages alike
(`test_the_withheld_rule_reads_the_asked_runs_trials_not_every_trial`, deleted in STA-107). As a plain filter
the visitor rule could be planned as one hashed set of every qualifying trial, built when
the first asked row reaches the rule (2026-11-27: 1,741-2,741 ms per anonymous authorize call with 2,200
asks pending).

The rule applies to every run that has a stored row, so to a run of every lane (`docker`,
`gke` and `gcpbatch`): neither it nor the rows' run set (`_stale_runs`) reads a lane. The runs
outside it are the ones with no row, an additional grading and any job whose kind is not
`harbor_run`. That is read from the code, not tested lane by lane. A run is named only to a
reader who holds a key of it or a live share of it
(`test_a_run_whose_row_no_key_of_the_reader_opens_is_not_named_to_it`, deleted in STA-107), so the rule discloses
no run's id to a stranger.

The withholding ends with the ask. Until 2026-11-30 the pass also wrote a release floor
(`run_list_floors`, revision `3f1d6b9a2c47`) for each run its rewrite narrowed, which the
permission endpoint answered so that a trailing Zero replica could not serve the old row. Zero
stopped reading floors on 2026-11-29 (STA-71), when it began listing a run by the keys stored
with its row, and the writer (`run_list_floors.py`) went with the endpoint (STA-76); revision
`c4a8e1f6b2d7` dropped the table on 2026-12-01. Readers
match a run by `bench:open` since 2026-11-29 (STA-71: `viewer_run_keys` returns the stored list),
so on a Zero replica an unpublish closes a run to other accounts when its pass rewrites the row
and that row arrives, and until then the replica lists the row stored before the unpublish
(`test_an_unpublish_closes_a_run_to_other_accounts_once_its_row_is_rewritten`, deleted in STA-107). `GET /runs`
leaves the run out from the unpublish's own commit: its waiting ask withholds it from an account
the live rule refuses (`withheld_runs`), on every lane. Zero's side of the
rule is in `okf/architectures/zero-display-sync.md`.

## Custom benchmark source (2026-09-30)

A run group names exactly one task source: `dataset_id` (a canonical
publication) or `custom_benchmark_id` (a user's private custom benchmark, see
`okf/datasets/custom-benchmarks.md`). `run_groups.dataset_id` is now nullable,
`custom_benchmark_id` references `custom_benchmarks` with RESTRICT, and the
`one_task_source` CHECK holds exactly one. Both request models validate the same,
`GET /run-groups` takes either filter and refuses both or neither with 422, and
comparison siblings copy the custom id. Each repeated `group_id` on that route only narrows the
list, in the same statement as its visibility rule: an id the reader may not list, or one of
another benchmark, is absent from the answer, with no error naming it.

Over a custom benchmark, selection resolves against its ordered members: only the
owner launches (404 otherwise), an archived benchmark is refused (409), and a
subset must be members. `dataset_manifest_digest` holds `custom_benchmark_digest`
over the whole `[ordinal, task_id, digest]` membership, so the comparison
fingerprint moves when a member's version does. `_canonical_run_intent` pops
whichever source key is unset, so a dataset request hashes exactly as before; a
frozen literal in `test_run_groups_custom_source.py` holds that. This change moved the
schema head to `1d9e2f3a4b5c` (since superseded; `2a7c4e1f9b3d` revises it), whose downgrade refuses while any run group uses a custom
benchmark.

`schemas.require_one_task_source` holds the one-source rule for both request
models and the list route. `review.py` moves the task mint out of the reviewed
seal into `mint_task_from_revision`, which the private save shares; the reviewed
path still mints `accepted`.

On the web, the launcher, runs view and group table take a `BenchmarkSource`
(`dataset` or `custom`). Links, cache keys and pending-launch slots derive from it,
and a dataset keeps its bare id as the key, so existing cached and pending entries
still match.

Owners can populate the selected benchmark through [exact owned-version append](../datasets/custom-benchmarks.md#owned-generated-tasks).

## Continue until budget (2026-10-02)

Whether an agent keeps working until its time budget is the task's own setting, read
from its task.toml and nothing else: on when `[metadata.ge] continue_until_budget` is
`true`, off when it is `false` or absent (`task_continuation` in
`ge_core/harbor/continuation.py`), on every lane. An agent budget turns nothing on
(2026-11-12): before then an absent key continued a task allowing 8 h or more, so a
task that relied on that now runs one turn until its task.toml states the key. A
declared value that is not a boolean refuses the launch.

No launch sets it (2026-11-12). `POST /jobs` and a run group's `run` have no
`continue_until_budget` field, so a body that sends one is refused with a 422 naming
it, on every lane. From 2026-10-02 until then a launch could force it on or off for
every task; on 2026-11-10 a server-built round completion did that to 146 tasks of
one production round, each of which then ran until its timeout. A stored launch
that carries the old field still reruns and retries: `_current_launch`
(`run_group_reruns.py`) drops it with the other retired fields.

The submit reads task.toml with `read_bundle_files` (a run group reads its tasks 16
at a time; a missing or legacy bundle has no default), and `plan_continuation` gives
every harness with a `CONTINUATION_SUPPORT` row its kwargs. Codex is the only row:
`continue_min_remaining_sec = 600` plus `continue_remaining_cmd = "sandbox-timer
remaining"` when the task sets `[environment.env] TASK_BUDGET_SECS`, otherwise
`continue_budget_sec` = the agent timeout. A harness without a row, or a task with
neither a timer nor a finite timeout, launches single-turn. The job config records
`continuation: {requested, applied, unsupported}` (Harbor ignores the key); a
single-turn job has no record. The raw `continue_*` launch options stay hidden: the
runner admits the codex kwargs only in the registry's exact shape and only when the
record names the harness.

A run group's intent digest has no continuation key, as a group that left it unset
always hashed. `execution_snapshot` drops continuation kwargs before comparing
children, so a group whose tasks continue differently (timer, budget or single-turn)
still resolves to one execution plan. A round completion and a campaign name no
continuation either, so each missing task keeps its own setting, and a trial's
`agent_options.continue_until_budget` label records what its task did. That label is
outside a round's identity (`ROUND_EXCLUDED_PATHS`, 2026-11-12), as is the image kind,
so one setup's continued and single-turn tasks fill one row and a completion plan
offers every missing task without opening a task bundle, on every lane and row kind.
For one day (PR 1798) the label split a setup into two exact rows and the plan read
each missing task's task.toml to leave out the other row's tasks; the merged identity
replaced that filter. The task and
draft workbenches and the benchmark launcher offer no control for it, and the task
and draft workspace reads no longer return `continue_until_budget`.

Toolchain refusal diagnostics state the mismatch and required compatible image. Readiness and the durable preparation hold supply recovery status; a terminal refusal does not promise another automatic attempt. Recipe hashing activates with this repair path, preserving compatible images during the preceding foundation rollout.

Single-job and run-group launch preflight share the registered lane readiness helper. It admits repairable runner-image refusals only for bootstrap image lanes, preserving ordinary readiness refusals for host lanes; the readiness response keeps the original reasons for the preparation UI.
The GCP Batch check reads the current policy's stored verdict. Without a
completed check for that policy, it reports `not ready: no check recorded`.

## Skill overlays (2026-10-08)

Task QA refinement bundles are an owner-only exception to ordinary overlay admin
access. Their launch metadata preserves that marker; generated groups, trials and
derived reports retain it after revision or source-job deletion. Other admins cannot
read those bundles, launch them or retrieve their private execution evidence.

A run may replace a task image's own skills with uploaded ones, so edited prompts run
before they are committed. `POST /skill-overlays` takes a `.tar.gz` whose top level is
skill folders, each holding a `SKILL.md` (Harbor injects only such a folder); a file at
the top level, a hidden folder name and compiled Python are refused. It streams into
the CAS through `store_streamed_bundle` with no entry file, passes the same credential check
as `POST /bundles` (with its own `allow` globs, which `se skills push --allow` sends; the
Prompts step sends none), and a `skill_overlays` row
(migration b4e8f2a61c09) records the owner, manifest digest and folder names. Only the
owner or an admin reads or launches one; anyone else gets 404, and both reads are
`private, no-store` with `Vary: X-Dev-User`. An overlay is capped at 64 MiB
(`MAX_SKILL_OVERLAY_BYTES`), which `se skills push` and the Prompts step also check
before sending. `se skills
push DIR` and the launcher's Prompts step upload the same shape and refuse a folder name
the server would refuse before uploading. A browser cannot read file modes, so the Prompts step archives a
file that starts with `#!` as 0755 and every other file as 0644. While it streams, the upload holds one of its uploader's two upload slots
(`deps.upload_slot`, shared with bundle, upload-session, prompt-workspace, task-QA, skill-overlay, docs-media and analysis (round, run group or jobs) uploads; 429 past that).

`POST /jobs`, a run group's `run` and the operator's `job-submit --skill-overlay` take
`skill_overlay_id`. The launch writes `cas:<digest>/<folder>` for every folder into
each agent entry's `skills` and records `skill_overlay: {overlay_id, manifest_digest,
folders, label}` in the job config (Harbor ignores the key). The gcpbatch agent and
grader manifests, and a grade-only regrade's, list the digest in `skill_overlay_digests`
(a regrade keeps only the record, and Harbor re-resolves the source trial's skill paths
on the grader VM, which shares the agent VM's `WORK_DIR`); the VM materialises only listed
overlays beside its bundles, refuses an undeclared one, and `resolve_job_config`
rewrites the entries to those folders. The host lanes (docker, gke) do the same in
`prepare_task_job` and `resolve_task_references`. Harbor's `_upload_injected_skills`
then replaces `<skills_dir>/<folder>` before the agent starts; skills the overlay does
not name stay as the image built them. Skills ride beside an admitted model route like
`kwargs` (`local_runner._route_identity`).

An unset overlay is popped from a run group's intent digest, and a set one joins the
comparison fingerprint's `normalized_params`, so overlay groups form their own cohort. A
comparison's siblings must differ in harness releases or overlay digest (two uploads of
one folder are the same skills), so one release run with the image's skills
and with an overlay is a prompt A/B; the launcher offers it as "Also run the image's own
skills to compare". Retries copy the frozen config, overlay included, and round
completion replays the caller's own copy of the source job's overlay (the recorded one, or
their newest upload of the same digest) and refuses with "push the same folder with `ge
skills push`" when they have none.
`RunRead.skill_overlay` and `RunGroupRead.skill_overlay` project the record only when
the viewer owns the run or group (`viewer_owns` / `group_viewer_owns`: its submitter,
or an admin when the run or group is not `owner_only`), on every lane (`docker`,
`gke`, `gcpbatch`), and return `null` to share recipients and other readers on
`GET /run-groups` and `GET /run-groups/{id}`; `run_group_summaries.summary` omits
`skill_overlay` (kept in `detail`, unpublished to Zero; `CALCULATION_VERSION` 7).
REST stops serving pre-v7 rows immediately via `SHAPE` mismatch, `fromStoredSummary`
strips `skill_overlay` fail-closed on the client during the worker refill window, and
Zero stops syncing `skill_overlay` from pre-v7 `summary` rows once worker start's
`ask_for_stale_rows` and `drain_asks` pass refills them. The run groups table and
the completed-runs table print "prompts: <label>" when visible (for Zero-listed
groups, once the owner expands the row and `GET /run-groups/{id}` loads `detail`),
and the run groups table prints "prompts: image's skills" for a comparison sibling
only when the viewer owns the group and REST or expanded detail confirmed
`skill_overlay` is null.

## Compaction switch (2026-10-06)

The switch is per agent. A launch carries `compaction` on `POST /jobs` and on a run
group's `run`: a map of harness to boolean, in the shape `harness_versions` uses for a
per-card value. Since 2026-12-20 (ADR-0070) an agent left out is off, so a request
states only the cards that are on (`{"codex": true}`); `false` is also off. On asks that
the agent be told to compact at
N = floor(0.9 x C), where C is the run's frozen context length
(`job_gateway_routes.model_context_length`), through its own compaction setting; the
context length itself is never sent to an agent. Off sends that agent nothing.

Compaction is applied to an agent only when its card is `true`, the route froze a
context length, and its registry row states a compaction setting that lands on N for
that length (`compaction_lands`; each row states its range, in
`harbor-harness-matrix.md`). Every route freezes the model's window when its source
lists one, one rule for every provider: a self-hosted route from its endpoint, an
own-key route from the key's model listing (`CatalogModel.context_length`), and a
platform route from the platform catalog (`_with_catalog_facts`, which keeps a window
already frozen). `_with_compaction` then works out the agents per card, after the
window is known, for every route but a team agent's.
`task_job_config` freezes each such agent's row setting into the job config as
`gateway_compaction: {<agent name>: {env, kwargs, reserve, assumed_window,
least_context, most_context}}`, as templates,
beside `gateway_channel` (Harbor ignores the key). An agent that is off, or has no
setting, has no entry. `job_gateway_routes.compaction` (migration `f1c62d8a3e47`, not
null, default false) is the job-level fact: true when at least one agent has an entry.
A model whose catalog lists no window freezes none, so its route is false, and so is
every route from before the column.

The job keeps one shared channel, so an order that mixes agents on one model is still
one job, and in it one agent can be on and another off. The worker puts the context
length on `GatewayRuntime.context_length` only when the route's column is true; the
runner then fills each frozen setting and hands the values to the supervisor per agent
name, and `_inject_channels` applies them to that agent's entry only, after the shared
channel values. `platform-gateway.md` and `harbor-harness-matrix.md` state the blanks
and what each agent is sent.

Both lanes behave the same. The docker lane (which also serves gke) and the gcpbatch
lane launch through `LocalRunner`. On gcpbatch the frozen settings travel in the phase
manifest's `harbor_job_config`, which `GcpBatchRunner` copies whole, and the context
length travels in `SecretPayload.gateway_runtime`; the VM's runner rebuilds the job spec
from the two and fills the settings with the same code. A manifest or payload written
before this change loads and sends nothing. The regrade phase has no agent entries and
gets no agent values. No lane is left out. A route with no frozen context length gets
no setting on either lane, by the rule above.

What follows the per-agent choice:

- The two retry clones copy the job config, with its frozen settings, and the column.
  A run group's retry of one agent out of a mixed job keeps that agent's setting alone
  and sets the column from it, so retrying an agent whose switch was off is a job
  with no compaction. A retry or a replayed own-key route keeps the window it froze.
- An active job and a new request on the same task compare the agents compaction is
  applied to, so another choice for any agent is refused as
  `active job has incompatible intent: gateway_route`. A choice that cannot apply
  changes nothing and replays the active job. The route's window enters that
  comparison only when the route compacts (`_compacting_window`), so a catalog that
  re-lists a window does not refuse a resubmit of a route that compacts nothing.
- The launch sends one choice per harness, so the selector ticks every card of the
  same harness together; the team seat picker offers no checkbox.
- A run group's intent digest keeps each stated choice (`true` or `false`) of a card that
  could compact: the run is on a gateway route, the agent is in the order, and its row
  states a setting. No choice, or a choice that cannot apply (a native run, an agent
  with no setting), leaves the field out. A stored `{"<harness>": false}` from an older
  client therefore keeps its digest, and the web form now sends only cards that are on.
- A self-hosted child's comparison snapshot (`_frozen_build`) holds its quantization
  and load settings only; since 2026-12-20 neither the window nor compaction is in it
  (ADR-0070). The 18 earlier groups keep the fingerprint stored at launch.
- Round completion says nothing about compaction: the round does not depend on it.

The record is per agent. A route that applied compaction adds `compact_at` (N) to its
model parameters. `evaluation_config` then reads the trial's own stored agent entry
against the setting the job froze for that agent in `gateway_compaction` (for a regrade,
the source agent job's), at live ingest and in the backfill, so changing a registry row
later does not unresolve earlier trials. When the job froze a setting for the agent and
the entry carries its values, exactly as filled for the route's context length, the
configuration keeps `compact_at`. When the job froze none for it, that agent ran with
its switch off and the configuration has no `compact_at`, the same configuration as a
run from before the switch. Since 2026-12-20 (ADR-0070) `compact_at` and
`context_length` are outside the round identity, so on and off are recorded
differently but are one round. An entry that carries none or some of a frozen setting's
values, other values, or values the job froze no setting for has no evaluation
configuration and is shown unresolved, on both lanes.

A regrade's configuration is proven under its source agent job's credential source too
(`configuration_credential_source`, at live ingest, after its insert, and in the backfill). Its
own job carries the judge's (`JobSpec.credential_source`), so until 2026-11-03 a sign-in agent's
run regraded by an API-key judge was proven under `byo_api_key`, its runner sign-in path was
refused, the configuration stayed empty and the run counted nowhere once the regrade replaced
its root. A source job with no recorded source leaves the trial's own. The backfill also
re-proves a regrade whose stated source differs from its source job's (nine regrades stated a
sign-in judge's `byo_oauth` for a platform agent); the digest leaves the source out, so no round moves.

The launch form shows a "Compact before the context window fills" checkbox on a card
when the roster row has `compaction: true` and the picked self-hosted model states a
context length; both facts come from the roster. It starts checked and changes that
card alone. The request carries `compaction` only for cards that offer the switch and
have it off.
The roster carries each row's range (`compaction_least_context`,
`compaction_most_context`), so the checkbox is not offered when the model's context
length is outside it; the server applies nothing there either, on both lanes. A
`compaction` key for an agent the launch does not run is ignored, not refused.

## Declared GPUs (2026-10-02)

A gcpbatch submission records the GPUs each phase's task environment declares as `job_sandbox_gpus` rows (phase, count, types; migration `3b8d5f2a0c6e`), as typed rows; a declaration no registered GCP shape can hold is refused at submit. Agent and grading retries, and run-group frozen replacements, copy the rows. A `[[steps]]` or shared-verifier task is no longer refused there: admission sets `job_submissions.sandbox_graded_in_place` (migration `e4b7c19a0d52`), which `environment_kwargs` hands the runner as `graded_in_place`, so the job runs one agent phase graded in place (`two-vm-gcp-batch.md`); agent retries and run-group frozen replacements copy it. A grading retry never copies it: since 2026-10-15 such a trial regrades afterwards as a grader phase, from its retained output and (for a shared verifier) its container state records, per Harbor's rule in `regrade_policy.harbor_regrade_refusal`.

Worker preparation (2026-10-03) stores a composite runner identity, exact publication run, immutable digest, permanent error and original hold clock on the job. The control holder selects provider, repository, contract, signing authority and full configured reference in `runner_preparation_policies` per deployment/environment. Queued completion must match that selection before admission; explicit pointer changes return it to preparation, while an unchanged pointer retains its exact pin. Actual Temporal build IDs remain shared. This worker layer precedes launch-readiness activation in the next stack layer, which maps runner-image holds to preparation stages in run, job and run-group projections.

The AGY judge-mapping SQL tests delete accepted cases' committed job in `finally`.
Refused mappings raise `IntegrityError` at transaction exit and roll back their job
and environment rows; the same final delete then matches no row. Later admission
and worker-capacity tests therefore see only their own jobs when files run on the
same test database.

## Skill2Env integration (2026-10-01, removed 2026-11-21)

Skill2Env conversion was removed on 2026-11-21 ([removal](skill2env-authoring.md#removal-2026-11-21)). The worker no longer dispatches `skill2env_generate`, and migration `0fe4b2a49b67` fails any such job still pending or running. The `skill2env_*` tables, the origin marks on generated tasks and the receipt check at run admission stay.

Owners' selected-terminal-run deletion preview and confirmation ([above](#owner-selected-run-deletion)) is separate from the admin failed/cancelled purge policy, which stays scoped to admin purge. Deleted successful runs are excluded from completed-grade projections.

## Owner names on run groups (2026-10-07)

The run groups table's Owner column, for every lane, shows the submitter's saved name and a role label and never the account id. The API still returns `submitted_by`; the table resolves the page's distinct ids in one `usePersonNames` read (Zero's `people.names` since 2026-11-30, or `GET /identity/names` where no replica answers; `zero-display-sync.md`, Person names) and renders `PersonName`. A submitter who has saved no name reads "Unnamed", and while the names are loading or the request has failed the cell shows a dash. The individual runs table, trial review and task pages pass the viewer's id to their requests and do not print one. Where the launcher's "Subset tasks" checklist (a dataset launch) lists a task as `title — org/name vN`, an org that is an account's user id reads as that person's saved name, with the raw `org/name` on hover and no other change to the checklist; the launcher reads the page's orgs in one `usePersonNames` read, and an org reads as written until the names arrive (`TaskLabel`, `okf/architectures/ui-lab-consoles.md`). Migration `b7d3f9a1c6e2` adds the profile columns to `users` ([profiles](../runbooks/workos-auth-foundation.md#profiles-and-names-2026-10-07)).

The single-task execution lane select and boot-disk field stay within their form column even when an unavailable lane has a long diagnostic. The full readiness reason remains in the form's explanatory text.

## Run-group read cost (2026-10-11)

Public-dataset and private-benchmark run-group reads fetch target metadata and
frozen launch settings together; the regression test requires both projections
in one statement. Retained aggregate reads project `harbor_payload.stats.evals`
and retained coverage rather than each job's full Harbor document. A missing Job
summary uses a page-scoped grouped Trial projection in that same retained-job read;
one and three groups stay within the existing nine-query budget. An absent model
provider adds no metadata key, while a recorded provider remains available for pricing.
The list and detail keep the same response fields, ordering, retry authority,
missing-value handling and score semantics.
`runGroupsQuery` shares the existing run-list identity with readers such as Analyze;
those readers can observe its cached page without adding network reads or polling.

## In-app plugin runs (2026-10-11)

Expanded run-group controls preserve shared report reads while offering a new GE Analyze
launch only to the group submitter or an authorized operator. Run-group tables in
public/custom benchmark Runs tabs show four measured rows before scrolling, with
sticky headers and paging controls outside the viewport. An opened group's panel sits in its
own row spanning every column under the group (#1818, 2026-11-14), not in the Tasks cell, and the
panel wraps a long unbreakable string. One wrapper with inline-size containment holds the whole
panel, so no column changes width when a group opens or closes. The viewport counts each of its four groups together with
that open panel, on the dataset and custom-benchmark Runs views alike. A deep-linked group appears first.
New pages start at the top when their data arrives, preserving pinned-group control state;
switching viewers or benchmark sources also resets the viewport, including cached pages.
The last linked row stays mounted while its detail is pending, scoped to the same viewer,
benchmark and group; a settled detail refusal or source mismatch clears that fallback.
A group with an unfinished task shows no Harbor-metrics or comparable-cohort box, and a
finished group with no Harbor aggregates shows none; on every lane, each appears once it has content.
Expanded Harbor metrics, child jobs and
execution lineage each show four entries and scroll the rest through `FourRowScroll`,
including wrapped text and row gaps.

STA-885 scopes workbench actions to the expanded group detail and the current execution
lineage page, for both REST and replica lists. Each batches the exact task-version read
checks, including returned forks, and checks job detail access (`job_readable_to` with
`board=True`) before returning a job's actual task target. STA-997 reuses the same
predicate to project standalone `TrialDetail.readable_job_id` in one query alongside
`navigation_task_id`, and `TrialHumanReviewRead.readable_job_id` when review is enabled,
so trial-page `fetchJob` callers skip unauthorized `GET /jobs/{job_id}` requests across
every lane while keeping `job_id`, direct `GET /jobs/{job_id}` 404 refusals, global
retry rules and shared-report visibility unchanged. Retained slot references and trial
links keep their evidence rules. An absent target leaves the label as text. The
collapsed list and stored summary carry no viewer-specific targets. Direct task and job
URLs authorize on their own read.

Task QA's `skill-refinement` plugin uses a `refinement` target whose inputs are owned
by its conversation. Generated revisions stay inactive until a fixed-arm evaluation
and human decision. `analyses.skill_overlay_id` freezes a user's adopted private
plugin bundle at admission; staging adds recorded inputs to that exact bundle.
The final checker's code still comes from the installed plugin package; since 2026-12-03
its `[skill] editable` prose comes from that bundle, so a revised registry checks the
report it produced. New benchmark
runs resolve adopted private overlays after idempotency replay checks and only
when the request opts into `use_active_skill` and did not supply an overlay.

A plugin that declares a `[trigger]` also reads an `event` target (2026-11-07): the worker's
trigger consumer launches it as the admin who saved the plugin's settings, with no click, and
`analysis_events(plugin, event_key)` holds the event's key and the intake's verdict, so one key
starts one run. Staging publishes the verdict as `event.json` in the inputs folder; the analysis
has no job, round or group, and its report is visible to admins and that admin
(`run-analysis-plugin.md`, "Runs a trigger starts").
Comparison launch records retain each resolved overlay with the original concurrency
totals, so ordinary Run again reuses those bytes after an activation changes or is reset.
A controlled Task QA comparison also retains its proposal identity: reruns revalidate
frozen tasks, arms and activation state, then retain the previous evaluation IDs and
record the replacement pair. Replayed older launches never rewind that pair.
Null/omitted overlay without that opt-in still means image skills. A plugin version
change uses the shipped bundle; Settings exposes and resets private revisions.
See [Task QA](task-qa.md).

A plugin is a folder under `packages/plugins/<name>/` with a `plugin.toml` the app
loads as data (`ge_core.run_plugins`): its target kinds, skill folder, inputs folder,
report folder and files, instruction template and agent time. The control-plane image
ships the folder at `/app/packages/plugins`. A second plugin is a second folder. A plugin
run is not a job: no Harbor, task, trial, verifier, lane or `job_submissions` row.

Settings → Plugins is where a CLI, model and credential are picked, and the launch switch says
whose pick a run spends (2026-11-08, `plugin_runs.launch_picks`). Its pickers pass
`pluginPicks` to `useTargetPick`, so they read each saved pick's stored card, or else
`GET /agents?plugin_picks=true`, under their own
query keys and offer what a plugin run admits; the run form reads the trial roster as before
(2026-11-12, `okf/schemas/agent-roster.md`). On Everyone each person saves
their own, in `user_plugin_picks`, from their own credentials, and a launch runs on the launcher's;
someone with no pick cannot launch (`not_picked`), and every Analyze control links them to the
plugin's own settings page in place of the button. On Admins only, admins and devs launch on the
pick saved on the plugin's page, and everyone else is refused (`admins_only`). Since 2026-11-10 the
section opens on one tile per plugin (Set up or Needs setup, plus its launch level for an admin); a
tile opens that plugin's page at `/settings?section=plugins&plugin=<name>`, and every link that
knows its plugin (`pluginSettingsHref`) opens that page directly. Non-admins see only plugins on Everyone, with
no launch switch and no recent runs (`GET /settings/plugins/mine`). A conversational plugin answers to the
same switch and picks since 2026-11-12 ([Task QA](task-qa.md), Who may chat). An external plugin's
page (2026-11-12, the two pull-request reviewers) offers Admins only and Off, lists no recent runs and
says it runs outside the app ([External plugins](run-analysis-plugin.md)). Only CLIs whose pinned
row carries run instructions (`pinned_clis.toml` `[cli.run]`: Codex, AGY, Claude Code and,
since 2026-10-27, Grok Build) are offered to a one-shot plugin; Task QA offers only the rows
with a conversation adapter, so not Grok Build. Each runs on
the picker's own sign-in for that CLI's provider, or on an API key of any provider the gateway
can call (a CLI whose row takes no key, Antigravity and Grok Build, takes a sign-in only);
routes on the owner's keys are refused with the reason. Since 2026-11-07 every API key is routed
through the gateway, and none reaches a CLI directly: launch freezes a
`plugin_run_gateway_routes` row for the CLI's own model id, priced by `admit_own_key_price`
as a job's own-key route is, the CLI keeping its own protocol and the key's provider being the
upstream. A deployment with no gateway, or user-funded routing off, refuses the launch
(`gateway_required`).

Since 2026-11-07 a fifth row, `langgraph`, is a runner row (`[cli.run] command`): it has no
vendor binary, so it pins no artifact and `pinned_clis` install, check and verify skip it.
`plugin_binary` resolves it to the image's `python`, which runs Harbor's own
`harbor.agents.installed.langgraph_runner` over the plugin's skill folder as a LangGraph
project (its `langgraph.json` and graph module; the runner picks the one graph, or the one
named). `run_plugin` writes the prompt to `HOME/prompt.txt`, makes `HOME/harness-run/`, and
fills the row's argv with `{project}`, `{prompt_file}`, `{run_dir}` and `{provider}`; the
model is addressed as `anthropic:<model>`. The row speaks the Anthropic protocol
(`api_key_env = ANTHROPIC_API_KEY`), so a gateway-routed run sets only `ANTHROPIC_BASE_URL`
in the sandbox and the gateway key reaches it through the private key file, as any CLI's
does. The row takes no sign-in. The runner writes `result.json`, `subagents.json` and
`summary.json` into `harness-run/`. The `plugin-run` image carries deepagents and the
chat-model packages through ge-core's `langgraph-runner` extra, which the API package
requests. The row is offered only to a plugin one of whose `[skill] include` folders holds `langgraph.json`, and that folder is the project it runs
(`[cli.run] project_file`); settings and launch refuse it for any other.

Since 2026-12-22 the `opencode` and `pi` rows are `external_only` (`[cli.run]`, [ADR-0091](../adrs/adr-0091-runner-installed-clis.md)):
an external plugin's runner installs them, so they pin no artifact, `pinned_clis` install and
check skip them, and no image holds them. `plugin_harnesses_for(external=...)` offers them to
an external plugin only; the settings and launch of a plugin the app runs refuse them
(`cli_cannot_run`).
`POST /analyses/launch` checks the settings, the credential's
health, a live probe and the model against its catalog, then queues an analysis (status
`queued`, no execution). A second launch of the same plugin on the same target while one is
queued returns it. Cancel marks the analysis `cancelled` and then cancels its workflow, so a running stage stops at its next heartbeat.

A plugin whose manifest declares `[[roles]]` is picked role by role (2026-11-08): on Admins only the pick of each
lives in `plugin_role_settings`, and a plugin with none keeps its one pick in `plugin_settings` as the implicit role
`default`; on Everyone each person's picks are rows of `user_plugin_picks`, one per role. Launch is refused as
`not_set_up` (Admins only) or `not_picked` (Everyone) until every role is picked. Launch freezes every role's pick
(the first role's on the `analyses` row, later roles' in `analysis_role_picks`) and one
`plugin_run_gateway_routes` row per role, keyed (run, role); see "Roles" in
[the run-analysis plugin](run-analysis-plugin.md). The execution runs the roles in order, and
its timeout holds every role's agent limit (`plugin_exec.execution_timeout`).

An external plugin's service slots are settings for the account that chose them. Workflow refinement stores the Linear reference apart from model roles. See [plugin service credentials](run-analysis-plugin.md#service-credentials-in-settings-sta-1664).

Run-analysis 0.4 accepts comparison targets through `analysis_ids` and a member
`baseline_analysis_id`. `analysis_sources` retains exact membership; queued launch
reuse includes membership, baseline and previous-analysis context. Comparison
sources cannot themselves be comparisons; failed and cancelled sources are refused
at launch, while queued sources remain eligible to wait. Every source is authorized at launch,
staging and read time. Comparison reports are private to the launcher and admins;
adding private previous recommendations also makes an otherwise public analysis
private. A source round's stale revision propagates to its comparison.
Comparison launch accepts at most 20 hosted GE Analyze sources. Ready sources need
supported structured metrics; uploaded reports remain readable but cannot establish
verified comparison metrics. `GET /analyses?comparisons=true` lists comparisons using
the named target, and each response identifies its sources and baseline. A follow-up
only accepts a run-group source and a distinct run-group target. Round, jobs and
comparison targets cannot supply or evaluate prior recommendations; launch and staging
enforce this boundary so alternate target aliases cannot reuse the original evidence. Structured `metrics.json`
uses a shared 16 MiB publication/read cap; other report files remain at 2 MiB, and a
report has no byte total (2026-10-21): its upload follows every bundle's limits. Comparison admission and staging share a 32 MiB aggregate
source-file budget, checked from verified manifests before decoding metrics. API
admission takes one of two request slots per process/event loop before authentication
or request-session SQL and holds it through session cleanup. Metrics decode on a
worker thread; an authorized identical queued launch returns before rereading artifacts. Staging rechecks actual UTF-8
bytes and shares two materialization slots per worker. Missing or non-object previous
recommendations are refused at launch and revalidated at staging. A task-deletion preview names saved comparisons that pin
reports in a sole-member group before deleting any of that task's runs. Benchmark
delete preview and confirm also refuse saved comparisons that pin a group report,
before purging runs; the final deletion rechecks after cleanup. Group and source-report
locks prevent a new comparison reference from racing that final cascade.
Run-analysis declares its comparison input path, byte limit and digest environment
variable in `report.input_integrity`. The generic entrypoint captures that input’s
SHA-256 before starting the analyst and keeps it outside the writable sandbox. The fresh final check
requires the original bytes before calculating or publishing comparison numbers; changing
the staged input, raw copy, summary marker or report mode cannot replace that authority.
Run-analysis opts into the optional `report.prepare_check` command to restore
ordinary round, group and jobs evidence, including planner facts and transcript
outlines cited by observations, before the final check; other plugins keep
their existing behavior when this option is absent.
The serialized snapshot also has a 32 MiB cap, including JSON escaping. Admission
and staging use the same bounded UTF-8 JSON encoder off the event loop; ready
sources that exceed the encoded limit are refused before queueing. A comparison
waiting on a queued source records its 24-hour deadline as its `look_at` (an earlier look is kept), and a source
whose status changes sets `look_at` on every comparison listing it, so the comparison looks again when a source
settles or the deadline passes, with no timer of its own; expiry fails the comparison with an instruction to retry
once its source finishes.

A public round report keeps `SUMMARY.md`, `recommendations.json`, `findings.json`, existing
`results.csv`/`ledger.tsv` and Markdown under `sections/` readable to signed-in viewers. Enriched execution artifacts (`run.json`, `metrics.json`
and raw/facts files) are listed and served only to its launcher and admins, including on legacy
`/round-analyses` routes. Comparison launch, staging and saved-report reads
require that same access to every round source's metrics. Run-group and jobs reports
retain their existing target permissions; a group owner can still read a report
published by an admin when those permissions allow it.

The shared Analyze tab on standard benchmarks selects groups or public registered
rounds; on private benchmarks it selects the leaderboard group's model rows or a run
inside one (see custom-benchmarks.md). It launches each master for a selected run. A separate action compares ready reports;
the API also permits queued sources and waits before starting synthesis.
It reads the last ready report even after a newer failure. Its metrics preserve
missing measurements, sources and coverage, partition recorded model/harness
configurations, and average scored repeats per matched task. Draft arms match their
recorded base-task lineage and retain revision differences; task names never match
versions. These means do not replace leaderboard attempt selection. Costs are
reported subtotals, including failed attempts where measured, and analyst usage is
separate. Old reports remain readable without metrics. Group changes do not yet
produce a stale badge. Trace-metric projections are saved by the worker at finish (above).

The worker's dispatcher pass starts `PluginRunWorkflow` for each queued plugin analysis
its own stack launched (`ge_worker.plugin_runs`). The launch stamps `analyses.deployment`
with the API's `Settings.deployment`, as `job_submissions.deployment` scopes jobs, and a
worker starts, or fails as unrunnable, only rows carrying its own name. A row with no stamp
(written by an older API while the migration ran ahead of its deploy) is claimed by the
first worker to look, in one conditional update. Stage, launch and finish each check the
owner again, so a workflow an older worker started for another stack's run stages and
launches nothing, and at finish stops only its own execution, leaving the row and its
secret alone. `ge-ingest retag-deployment` moves a stopped stack's plugin runs with its jobs
and refuses while one is executing. A laptop stack and the VM share Cloud SQL but not one
Temporal, so without the stamp both started the same run (two executions of `2f4c470b`
on 2026-10-12). It records the target as the launcher and stages the inputs
(`plugin_inputs.stage_plugin_run`): the routes' bodies and each file the plugin would
download, scrubbed, inside the published skill folder. Each task's whole file tree is recorded
as one `/tasks/{id}/tree` body, read page by page, which run-analysis hashes to tell a task's
grader variant from different work; a tree that answers 404 or 409 is not recorded. Staging
retries through worker restarts with no attempt cap, so a run staged across several releases
is delayed, not failed; a refusal fails it at once with its own message (2026-11-02,
[temporal-orchestration](temporal-orchestration.md)). It writes the run's credential to a
per-run secret `ge-plugin-<analysis_id>` that names only the plugin job's account as reader,
or, for an API-key run (every one is gateway-routed), the key it mints for the CLI's model after
writing the login's entry, with the gateway's address on the order (`gateway_base_url`); and starts one execution of the Cloud Run job `ge-plugin-run` with the run's order as its
only env (`plugin_exec.PluginOrder`). It looks at the execution each time its
workflow is woken: the execution's `/Jobs.RunJob` audit entry on the `ge-run-events` subscription, the reconcile's
listing of the job's executions (every `reconcile_interval_seconds`), a status change on the analysis row or an
access-changing write's `look_at` mark. Deleting an analysis signals its exact workflow after
commit; the next activity read sees the missing row and stops the execution. If the signal fails,
the next `remote-lane-reconcile` pass (every `reconcile_interval_seconds`, never under 60 s, and
every 300 s when that is 0) finds the open workflow with no analysis row and signals it.
The 10 s batch status sweep was removed on 2026-11-27. It cancels it
once the analysis is no longer queued (cancelled, or already filed by another execution), then publishes credential rotations and files the
result before revoking a gateway-routed run's key and deleting the secret. Retryable finish errors retain the per-run secret;
terminated workflows still require the labelled-secret operator cleanup.
If execution starts but recording its handle fails or is cancelled, the launch activity
returns the handle and existing secret references through a typed Temporal failure.
The workflow waits for launch cancellation to complete, recovers those references,
and preserves cancellation while finish verifies shutdown before deleting files.
In that window only a cancel the workflow asked for stays a cancel. Since 2026-12-05
(STA-457) a cancel from anything else there (a worker shutdown, or one the SDK gives no
details for) stops the execution and fails the run on either lane with its reason, such
as `launch cancelled (worker shutdown)`; before, it was filed as a user cancel. A cancel
that lands before `:run` returns a handle still ends the run as cancelled, and finish
stops any execution that call started by its attempt key (STA-456).

Before deletion removes an observed result, its report roots and known final token
counts commit in an earlier transaction. `analysis_usage_finalizations` keeps the first
nonempty observation of input, cached-input and output counts; missing counts remain
null and later observations do not overwrite it. Worker cleanup records the same
counts for discarded results. `deleted_analysis_trees` owns the shared root-persistence
helper used by API deletion, result filing and worker cleanup.

Ordinary task submission stores the declared credential run duration in the job config.
At launch the worker uses that duration when refreshing bound sign-ins; older rows
without it use the provider lead. An expired sign-in that cannot be refreshed is not launched.

Before launch, workers refresh only the provider/kind pairs registered in
`credentials.REFRESHABLE`, each with its provider's `preflight_lead` (Codex one hour, Grok
five hours, as a trial launch); Claude's raw subscription token is not refreshable and
passes through unchanged while its stored health remains runnable. The run's secret holds
what a trial of that CLI gets: `credential.agent_secret` takes `env_for`'s value for the
CLI's sign-in variable, harness file or API key. For Grok that is the session without its
single-use refresh token; every other CLI gets its secret unchanged. Task QA's launch does
the same.

In the execution, the trusted entrypoint (`python -m ge_core.plugin_exec`) builds a HOME with
the skill in the CLI's skill folder, its inputs at `$HOME/<[inputs] folder>` and the CLI's own
sign-in. The inputs sit outside every CLI's skill folder (`plugin_exec.stage_inputs`) because
codex scans and watches its skill folder recursively; a run-group analysis with its inputs
there ran out of file descriptors (2026-10-27). They are staged once in a trusted folder beside
the HOMEs, and the HOME gets that folder: moved when nothing else reads it, copied when a later
role or a plugin step does. The entrypoint then runs the CLI once inside a Cloud Run
sandbox (`sandbox do --allow-egress`, HOME bind-mounted): the sandbox sees no container
environment and cannot reach the metadata server (probed live 2026-10-11). Afterwards the
entrypoint reads back only link-free regular files: it stores the report files the manifest
records as one CAS layer, hands back a sign-in the CLI refreshed (a new refresh token for
the same account, as model listing decides) as a new secret version, and writes
`plugin-runs/<analysis_id>/result.json`: exit code, report layer, token counts, error tail.
The worker named-object client uses its impersonated credentials for late-output cleanup.
The worker and API VM runtime each have a custom `storage.objects.delete` grant restricted
to CAS `plugin-runs/`; these grants do not authorize deletion under `sha256/`.
A plugin with several roles repeats the HOME and the sandbox for each role that runs, in order
(2026-11-08): a later role runs only if the role before wrote its `prompt_file`, the report is the
first role's files with the later roles' laid over them, the token counts add up, and the plugin's
`[step]` runs in this trusted parent before the first role and after the last; see
[the run-analysis plugin](run-analysis-plugin.md).
Claude errors-only terminal results retain newline-joined diagnostics through the
same result-text projection as Task QA, before existing masking and tail limits.
The token counts are every agent session's, lead and subagents: once the CLI exits, before
`result.json`, `plugin_exec.convert_traces` has the row's Harbor agent read each HOME session
once and `session_usage` sums the `n_input_tokens`, `n_cache_tokens` and `n_output_tokens` it
fills (codex `exec --json` and Claude's `result` report only the lead). A killed or timed-out
CLI still records them. If any session fails to convert or lacks a count, usage is unknown
(null), never a partial sum; with no session file, or no `harbor_agent`, usage is the stdout
events' (`parse_usage`). Since sessions sit in the agent's HOME, each summed count is floored
at the stdout's, which the agent cannot reach. Claude stdout usage includes cache reads and writes in `input_tokens`,
using the same projection as Task QA.
While a role runs against a `NamedObjectStore`, `ge_core/live/plugin_role.py` (`run_role_process`)
spawns it on OS stdout/stderr pipes (decoupling `process.wait()` from leaked descendant FDs) and
pumps raw output to `logs/` while streaming boundary-masked output event-driven into a private live
tree watched by `VmLivePublication` and `LiveRelayPush` (`prefix=plugin_live_prefix(analysis_id)`,
`create_only=True`), pushing append-only batches and one-shot `meta.json` under
`plugin-runs/<analysis_id>/live/` within a second of output (and flushing on timeout or cancel). However the CLI ended (finished, failed, timed out or refused at the check or the report), the
entrypoint writes `result.json` and only then keeps the run's traces under
`plugin-runs/<analysis_id>/traces/` (`plugin_exec.store_traces`), whole and uncapped. A
container killed during that upload still leaves the result the run is filed from:
- `cli/`: the CLI's stdout events, its stderr and the check's output;
- `home/`: every link-free file under HOME that the CLI row's `[cli.run] traces` globs or the
  role's manifest `[[roles]] traces` globs name (manifest globs join `store_traces` only, not
  Harbor's `convert_traces`).
  For Codex that is `.codex/sessions/**/*.jsonl`, one rollout per agent, the main one and
  each subagent. Claude Code uses `.claude/projects/**/*.jsonl`, including subagents.
  Grok Build keeps `.grok/sessions/**/*.jsonl` and `**/meta.json`.
  Neither pattern includes sign-in files. A file reached again by another hard link
  is kept once.
- `home/<path>.trajectory.json`: beside each HOME trace, the ATIF trajectory Harbor's own
  agent wrote from it in that pre-result conversion (never converted twice). The row's `harbor_agent` names the agent and `harbor_logs` the place
  in its logs folder it reads from (Codex: `sessions/run`; Claude: `sessions/projects/plugin`;
  Grok: each `chat_history.jsonl` at `sessions/plugin`, with the stdout as `grok-build.txt`
  for its counts, read by an agent built after the run). `plugin_exec.harbor_conversion`
  links the file there and calls the agent's `populate_context_post_run`, so no converter is
  copied into this repo. A conversion that fails or writes nothing keeps a sibling
  `<path>.atif-status.json` receipt with the failure type, without exception text.
  The native trace remains available; conversion failure never fails the plugin run.
  A row's `harbor_siblings` are files beside the converted trace that the agent's post-run
  step also reads: `harbor_conversion` copies each into the same logs place, as a regular
  file under the trace's folder within the same ATIF bounds, and leaves out a link or an
  oversized one, so the trajectory is written without it. LangGraph's are `subagents.json`
  (each subagent's own messages, embedded as ATIF subagent trajectories linked from the
  coordinator's `task` result) and `summary.json` (every model call's token totals, the
  subagent's included). A runner row's conversion is also given the skill folder as the
  agent's project path (`project_path`), which Harbor's langgraph agent validates and does
  not run. Its counts are `summary.json`'s, read by `populate_context_post_run`.
Each file is masked a line at a time (`scrubber.scrub` plus the run's own credential values),
holding 16 MiB: only a longer line is cut, at a space, tab, quote, `,` or `;`, and never
through one of the run's own values or through a shape match, key-and-value pair or
backslash run (`scrub_cuts.before_open_match`, since 2026-11-21: a `bearer` value or
`"api_key": "…"` holds spaces and quotes). Both checks run again after either moves the cut,
and a line is held, never written whole, when a value or match runs from its start
(`plugin_exec._unsplit_cut`). A line held for such a match is looked at again at its next
newline, but searched again for a forced cut only once it grows by another 16 MiB, and once it reaches 32 MiB only that match is cut
through, never one of the run's own values or a shorter shape match or keyed value (principal, 2026-11-21: a match open
16 MiB past its start is no credential). A private-key block is held until its END line,
so the key shape matches it whole, up to that same 32 MiB. Each file streams straight into its object, with
no second copy in the job's memory-backed `/work`, and nothing is refused. A name that
masking changed, or one already taken, gets the file's index so no two collide. A file that
fails to upload is logged and never fails the run.
Admins read them back in Settings → Plugins: `GET /settings/plugins/{name}/runs` lists a
plugin's runs newest first (default `limit=50`, optional keyset `cursor=<created_at>|<analysis_id>`
with no `total`; 422 on malformed or naive cursor, skipping unreadable runs across `max(limit, 50)`-row batches so
pages do not shrink; the page requests `limit=51` and shows a `Load more` button for older runs),
`GET /settings/plugins/runs/{id}/files` lists everything under
`plugin-runs/<id>/` and `GET /settings/plugins/runs/{id}/files/{path}` streams one file as
an attachment, never read whole. `GET /settings/plugins/runs/{id}/archive` streams the whole
folder as `plugin-run-<id>.zip`, written as it is sent and copying each file 1 MiB at a time,
and returns 404 until the run has kept a file. Each is admin-only, returns 404 for an upload
or a path that leaves the folder, and reads the CAS bucket with the API's own account.
A conversational plugin has no runs, so the same panel lists its conversations instead
(`GET /settings/plugins/{name}/conversations`, admin-only, accepting the same optional
`cursor=<created_at>|<session_id>` pagination with `Load more`), each with the traces its checkpoints kept.
Before keeping either, it matches the run's own credential values literally (an API key
whole, each token and key of a sign-in, a refreshed one included), since an opaque refresh
token fits no credential shape. An error tail holding one is replaced by a fixed message,
and a report file whose name or bytes hold one stores no report and fails the run, for every plugin and
target: every signed-in user reads a round's analysis (`plugin_exec.credential_material`).
When the agent exits 0, the entrypoint first runs the plugin's own check (`[report] check` in
`plugin.toml`; run-analysis declares `ra_report.py finish`) in the sandbox without egress, from
this image's copy of the skill laid out as the agent got it, `SKILL.md` and `VERSION` included
(`run_plugins.copy_skill`; never the staged inputs, nor the copy the agent ran), with the
plugin's `[skill] editable` prose replaced by the run's stored bundle copies, so a Prompts
revision is checked against the files the agent got (`plugin_exec._revised_prose`, 2026-12-03).
A non-zero exit, or none within 10 minutes, stores no report and fails the run with the check's
problem list (`plugin_exec.final_check`). The agent itself is stopped at the manifest's
`agent_timeout_sec`, and the execution's timeout adds a reserve for the check and the upload
(`plugin_exec.execution_timeout`). Claude's row sets `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0`,
so a Claude run whose last turn leaves background agents running waits for them up to that
same timeout; `--print` would otherwise stop them ten minutes after the turn ends.
`plugin_results.file_plugin_result` files that under the upload's limits and credential
check, records the token counts, and ends the analysis ready, failed or cancelled; the
analysis page shows the counts. A run that exits 0 with no report takes its reason from the
agent's last message in its stdout. When `plugin_exec.last_message` finds no message there
(Grok prints its words as text chunks), the harness's live projector
(`native_projection_registry`) joins the chunks and the last agent message is used.

When deleting named plugin-run files, API deletion and late worker finish retain a
valid report root from any bounded result document they observe. API deletion
commits all observed roots using its current session before locking deletion rows,
then reloads the root and revalidates permissions, state and the plan under locks.
This needs one connection at a time and preserves roots across later file/commit
failures while leaving rows retryable. Confirmation admission runs before auth/DB:
at most two per API process, lowered to leave one slot in a finite configured pool.
Excess requests fail fast with 429; a finite pool below two slots disables
confirmation with 503. File cleanup still runs before the row-deletion commit.
Filing that loses
to cancellation or deletion retains both the original and normalized report roots.
This preserves known roots for manual cleanup, not atomic publication: an aborted
upload or a result arriving between the read and prefix removal can still leave
unknown CAS objects, which the sweep deliberately leaves alone.
Markers renew on repeated filing; live references protect shared content.

The job runs the `plugin-run` image, built on this release's shared `runtime` image as root, since
`--allow-egress` needs a root launcher; the CLI still runs only in the sandbox. The image
installs every pinned row with run instructions (`pinned_clis --plugins`) under
`/opt/ge/conversation-clis` and checks each one's version; a row with no archive `member`
is a bare executable, installed from its verified download (Grok). Terraform
creates the job, its account `ge-dev-plugin-run` (CAS read and create, delete only under
`staging/`, and read of alert triage's four named secrets in `alert_triage.tf`, the only secret role Terraform gives it) and the worker's run, read and cancel rights;
each release sets the job's image with `--sandbox-launcher` (`okf/runbooks/main-vm.md`).

Custom-benchmark observability can also read existing group lineage, jobs and
indexed trials when no structured report exists. Shared lineage jobs are read once;
each distinct trial retains its recorded model and harness when the job has multiple
targets. Saved reports retain scored criterion labels and values from reward details.
It does not regenerate the master
analysis. Primary traces load automatically for every selected run through the authorized trial reader;
missing, truncated or unreadable traces are reported separately. This prototype
adds no ingestion projection or new artifact storage.

The local observability branch extends run-analysis task briefs with optional
behavior observations: kind, finding, observed/inferred basis and evidence locators.
The checker validates their shape and relative raw/facts paths; CSV and metrics
exports retain them. Older reports without the field remain readable. Metrics are
calculated from recorded facts, not numbers estimated by the analyst.

Analysis predecessor retention uses schema head `b73f9c14d208`, after `a62d8e90f713`.
The predecessor foreign key is deferred NO ACTION: deletion cannot clear a surviving
follow-up’s requested recommendation source, but can remove a whole chain together.
Benchmark and sole-task-group deletion preflights and final checks name surviving
follow-up references before removing source analyses. Recommendation launch admission
requires a suggestions list, as the staged plugin reader does.

If a saved-report reference appears after benchmark run purging, final deletion keeps
the benchmark and returns the completed run deletions with outcome `kept`.

Private benchmark launches reference a full exact membership snapshot, including
when the selection contains one task. Each benchmark stores a membership digest
once in `benchmark_membership_snapshots`, avoiding copies per launch. An owner-scoped
transaction lock enforces the shared 256 MiB / 10,000-snapshot retention quota
before a new revision is inserted; exceeding it refuses the launch without committing
child jobs, while existing revisions remain reusable. Preparation captures
this membership with the source digest in one query; finalization applies
the executed revision overrides to the snapshot. The overall private leaderboard
uses this snapshot to pool comparable attempts across launches; see
[custom benchmarks](../datasets/custom-benchmarks.md#overall-leaderboard).

Owner deletion and admin run purge also remove `trial_metric_projections` and
`trial_actor_metric_projections` rows;
keeping a trial audit row does not retain its derived metrics.

Runtime schema readiness uses xAI-provider revision head `9e1a2b3c4d5f`, which adds
`xai` to `credential_provider` for Grok sessions after display-read `d4e10f962ab7`.
Revision `a9e6c023d710` adds derived task/trial content and its preparation queue
following compute-amount-parts head `a4c2f90b1d37`; `d4e10f962ab7` adds revocable
replica read grants. Retained run evidence stays in its existing storage.

## Human preference on run groups

A finished run's ⋯ menu offers **Review task outputs**, which opens that task's review
across its run groups. Each authorized editor gets a private presentation and can save a categorical
choice with notes; this launches no work and changes no machine grade. Prepared review
documents live where "Where run files live" says. The review contract and its scope
(every shared run group on the benchmark, in rounds) are in
[repository human review](repository-human-review.md). The `run_group_tasks` rows that
keep a review (`review_snapshot IS NOT NULL`) have their own partial index on `task_id`,
`ix_run_group_tasks_reviewed`. The predicate applies to the reconcile's repair
sweep, a round's other-submitter read (`_other_submitters` in `ge_worker/human_reviews.py`),
the review inventory (`_inventory_rows` in `services/human_review_access.py`), and a task
deletion's reset of affected comparisons (`services/task_deletion.py`). Migration
`859b4c2e1f0a` (`STA-859B`, [ADR-0055](../adrs/adr-0055-pending-human-review-selection.md))
adds nullable private `job_submissions.review_route_token` (rotated `BEFORE UPDATE` on
deployment retag) and `run_group_tasks.review_claim_token`, private FK-free
`human_review_requests`, `human_review_recipients`, and `human_review_capture_state` tables
(all excluded from Zero), and single-table capture triggers with no deferred settle pass;
the reconcile sweep keeps its full selector until Slice E. In Slice C the sweep seeds
reviewed owners once and expands requests into recipients on the current job deployment.
The launch deployment still defines the comparison. Losing the last draft pin can move
every reviewed family on a benchmark group to shared scope, even when the removed task
had no review. The resolver includes the private peers left behind. Slice D moves
their outstanding work with the current scope and family. Version removal clears
preparation stamps and claim tokens for the affected comparisons described above.
A worker checks the original claim and source job generations before crediting
observed work, including a retry on a retained execution.


## AGY mailbox notification blocker (2026-11-05)

`AgyConversation._broker` still enumerates requests every 20 ms, and the copied
`agy_mcp_bridge` still checks response existence every 20 ms. Native filesystem
notifications cannot replace these waits across Cloud Run's sandbox HOME bind
mount. A controlled live probe made the child enter its second inotify wait
before the host atomically published a response: that wait returned no events at
its two-second test deadline, then the child read the exact response and exited
successfully after 2.0775 seconds. Execution
`ge-native-mailbox-probe-20261105-vcl7b` used the actual sandbox launcher; the
non-barrier roundtrip had passed because the response could precede the wait.

This matches [gVisor's documented external-write limitation](https://github.com/google/gvisor/blob/master/pkg/sentry/vfs/g3doc/inotify.md#L152-L159).
Removing these polls needs a supported host-to-sandbox producer notification hook
or a separately reviewed transport that preserves the filesystem capability and
epoch boundary. This change retains the mailbox transport, its 120-second tool
and 125-second response deadlines, and its existing authorization checks.

## BYOK judge labels (T66)

Across all run lanes, Run Groups target metadata, the transcript viewer, benchmark index,
custom benchmark rounds, leaderboard tables and round-completion views display judge backend
and model through `displayModelName` or `judgesText`. A `REWARDKIT_JUDGE` value shaped as
`openai/byok/<provider>/<model>` shows as `<model>`: since 2026-12-18 `displayModelName` and
`configurationModelLabel` also drop a known provider (`KNOWN_CREDENTIAL_PROVIDERS`), recursing
past `openai/` when it is the gateway route, so every model and judge label is the model alone.
The stored judge snapshot and transcript retain the original fields.

## Catalog harnesses in launch selectors (2026-11-30)

Both trial-launch surfaces — `BenchmarkRunLauncher` (`web/src/app/(app)/runs/benchmark-run-launcher.tsx`)
and `useTargetPick` (`web/src/components/run-setup.tsx`, when `pluginPicks` is false) — read
`useAgentCatalog` (`web/src/data/agent-catalog-hooks.ts`) in addition to `usePickerRoster` and
merge missing catalog items (since STA-470 read from Zero's stored `harnesses.catalog`, with
`GET /agents/catalog` as the fallback, [harness library](harness-library.md)) with `selectorVerdictsWithCatalog` / `withCatalogHarnesses`
(`web/src/lib/harness-routing.ts`).
Unintegrated catalog harnesses render as disabled `unavailable` options in `AgentSelector` with
their catalog blockers or status in `title` and `Harness compatibility`, keeping every `/harnesses`
library entry visible on launch forms while `GET /agents` remains the runtime-discoverable roster;
a pending or failed initial roster read with empty cached `verdicts`/`unreadable` leaves the
selector unpopulated (while a failed refetch preserves cached verdicts and catalog merges), and a
pending or failed catalog read leaves the runtime roster intact without blocking launch.

## Team workflow preview (STA-1070)

`POST /tasks/team-plans` accepts one benchmark page of up to 500 versions.
The route counts streamed bytes before parsing JSON. Requests over 2 MiB or
16,384 seat overrides return 413 before individual seat models are built.
The web client halves the number of tasks on a 413 and retries the same
position. If one task alone is too large, the client shows the error.
The API returns a prefix in request order, breaking before a task would take
the page past 500 seats or 2 MiB of task files. A larger roster gets a page
of its own. On a short page, `next_offset` counts the versions returned.
The web client continues with the remaining versions and adds totals as integers.
The API authorizes all requested versions in a page and releases the
database connection before reading their manifests, task.toml and Compose files.
Hidden tasks return 404, unavailable files 409, and invalid choices 422.
Each team returns the public roster, the CLI experiment and decimal strings for
lineups and trials. The team's `has_start_sh` flag reports a non-directory entry
at `team/launcher/start.sh` in the same manifest. The planner reads no script
bytes for this flag. Check the contributor's setup through
[`start-env`](../adrs/adr-0098-launch-from-a-packages-start-sh.md) before
offering script execution. Ordinary versions return null and add no trials.
A worker thread parses one lineup per version. The preview shows the agents' machine
that an ordinary launch of the task takes when it names none: `shape.agent_phase_need`
with the task's Compose services counted, or the first GPU shape for a GPU task
([ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)). A separate
grading machine is not shown. A Compose file is read once its task is on the page, by the
size its manifest records; one above the preview's file limit (`MAX_FILE_BYTES`) is not
read, so only `task.toml` counts. Each task reports the machine
and the peak for the lesser of its trials and concurrency. Invalid sizes or kernel
metadata, or no fitting machine, leave the estimate unavailable. The preview prices explicit LiteLLM seat selections
and a selected judge when their authorized route and stored catalog rate are known.
Owner routes require owner spend authority. A saved key must belong to the
caller, be a runnable API key and match the route's provider. The deployment
must enable own-key routing. The preview resolves seats and judges to the
provider and catalog model ID. An OpenRouter key takes the stored OpenRouter
snapshot's rate for that ID. Any other saved key is priced by
`ModelCatalogService.own_key_priced`, the rule own-key admission prices a launch
with: the price in the key's stored list while it is under 24 hours old
(`PRICE_MAX_AGE`), else the provider row's `static_prices` however old, else the
OpenRouter snapshot's rate for a unique match in the row's public namespace. Any
other rate still 24 hours old or older after that, and a model the list marks
unavailable, are unpriced. A model the stored list lacks, or a list that is
missing or cannot be read, counts as listed with no price, so only the row and
OpenRouter can price it, and the CheaperInference and Gradiated rows have
neither. Admission lists the key live, so its listed price can differ from the
stored one.
Unknown, authored-only, scripted and OAuth seats count as unpriced.
The team preview also leaves seats and judges unpriced when the model names
the `self-hosted/` namespace or ends in a reserved self-hosted alias, even
inside a provider or judge route. This applies before lane selection.
Pricing does not call the [hosted credential resolver](../adrs/adr-0082-team-credentials.md).
Rates are per million tokens.
The route releases the database session after reading
credential metadata and again after catalog snapshots. The keys' stored lists are
one query on the caller's `user_cli_models` rows. With authorized keys,
one worker call prices the page's seats. Each keyed seat requires its own
credential check before reusing a route for the same harness, selected model ID
and key provider. The request shares rate indexes across seats and judge.
Exact matches use the first available priced row.
Borrowed rates use the last priced row per public ID before checking uniqueness.
After pricing, the preview fills each task's `seat_keys`: for each model seat but a harness pick that
names its key, the id, label and provider of the caller's key the launch would use, or the launch's
reason for refusing the seat. A seat that keeps the task's own command also gets the effort its row would
store on that key (`effort`, from `_freeze_seats`; none is the CLI's own default). `members` shows an explicit
`override.reasoning` even on a headless CLI. For inherited effort it uses `used_reasoning`. The preview runs the launch's own code on the version's `task.toml`: `plan_lineups`,
then `TeamLaunch.admit` on that one seat, which calls the hosted credential resolver. A harness pick
off the gateway gets the launch's choice of a key (`_own_key`) and then its binding check
(`_seat_binding`) at the release the launch would freeze; `admit`'s model and option check of a pick
(`_catalog_options`) does not run here, so the launch can refuse a pick the preview names a key for,
or word a refusal differently. A page makes one choice for each distinct CLI, model, reasoning level,
pick and set of fields its command takes (`command_inputs`; a seat with no command is its own case),
and reads a key's list once per catalog and release. The planner reads the preview again
on a `credentials:` or `listings:` live event. The judge key is checked first: when it is missing,
not the caller's or unusable, no seat is named. A gateway pick without a key names none;
for a self-hosted model the page shows its server there, from the viewer's vault.
For a self-hosted gateway pick without a key and with explicit options, the preview
reads the caller's alias without a sampling hold. It reports a missing alias, settings
over the copy budget or an unsupported level on that seat. The preview skips this read
when the options are empty. It does not check the harness registry, so a seat without
a preview refusal can still fail gateway routing at launch. Each choice
runs in a savepoint: an unexpected error in one is logged and leaves out only the seats that share
it. One outside the choices is logged, rolls the session back and keeps the names already read;
lineups, trials, compute and rates stay as they were. The launch's checks on the run as a whole,
such as the lane, are not run here. The choice reads stored rows and lists no key live. It refuses
nothing at launch or on the page.

The endpoint accepts named seat choices and an optional judge for the selection. Each exported experiment
includes that judge's reviewed selectors under `[judge.env]` and its optional
saved `credential_id` under `[judge]`. The CLI shows the same judge in full and
summary output. Preview checks selector shapes without resolving secrets. The preview takes no profiles, linked axes or mixed
experiments; the CLI and `POST /run-groups` do. It creates no jobs, run groups or ledger entries.
The web client sends a seats map keyed by the task's agent names.
An entry contains a saved credential UUID alone or a catalog harness with
its model, credential reference, gateway, compaction and launch options.
The API and CLI also take `override` with a nonempty `model` or `reasoning` string or both,
plus an optional sibling `credential_id`. The preview and its unpriced seat row use the
resulting model. The exported TOML keeps the explicit fields. Remove `override` to reset
both fields, leaving a login alone or omitting the seat. Scripted members and `start_sh`
launches cannot use this form.
Numeric options must be finite so the CLI can stream valid JSON.
An omitted member keeps its task configuration. The seat map and profile
experiments are separate formats. The Bespoke submission route below remains separate.

## Team lineup run groups (2026-12-22, STA-1076)

`POST /run-groups` takes `run.team_lineup`, the CLI experiment's lineup choices (`LineupChoices`).
Each distinct lineup is one target, and each task, lineup and round is one job with one trial, so
2 leads by 3 linked worker choices over 3 rounds is 18 slots and 18 jobs. `n_attempts` is the rounds,
and `max_concurrency`, pause and cancel act on those jobs as on any others. The judge comes from `env` and
`judge_credential_id`. `services/team_submission.py` plans, checks and writes the launch.

`GET /run-groups/readiness` reports `supports_start_sh` for GCP Batch, the lane that gives a run a
machine of its own (`start_sh_lane_refusal` reads the same row), and `supports_team_harness` for GCP Batch and local Docker
when the release carries the team package (`release_runs_teams`,
[ADR-0095](../adrs/adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)). It is false
on every release without it and in a checkout. On an unsupported lane,
`require_team_lane` refuses a new team launch with 409 before the route
refreshes a picked harness version, selects tasks, checks a key or creates a group or job. A replay is still
answered. A task needs what an ordinary run of it needs, and no team package stamp. The job is an
ordinary one: its sandbox, images and grading machine come from the task, and its config holds
no `team_execution`. The private roster stays in `JobTeamLineup.effective_team`.

`se task team-run` submits an experiment for one task version and one benchmark
source. It uses a deterministic key for the request, with an override for a new
launch. A single-lineup dry run calls the hosted preview; a profile or grid dry
run counts against a local task file and cannot estimate compute or prices. A
dry run refuses an empty experiment when `authored` is false and no other lineup
was selected, or when profile credentials and seat selections are combined. The
web launcher makes one group for each set of selected teams that share a roster, picks and
grading, each with its own key for a retry ([one launcher](ui-lab-consoles.md)). It disables
launch unless the chosen lane can run every team and is ready or has `can_prepare` true, when
it shows "prepares automatically".
Both may name the Batch VM's `sandbox.provisioning_model`: the CLI with
`--provisioning-model`, the run forms with a VM provisioning select, shown when the lane row's
`takes_provisioning_model` is true. The sandbox validator reads the same field. Left out, the
worker's `GE_GCPBATCH__PROVISIONING_MODEL` applies.

A launch is also refused when:

- it sets a field a seat names for itself, such as `agents`, `targets`, `gateway` or `credential_id`, or
  a skill overlay, task drafts or an estimate (422);
- `profile_credentials` comes with a `seats` choice (422), or names no agent seat or profile;
- it is part of `POST /run-groups/comparisons` (422), since one group already compares lineups;
- a task's stored `task.toml` has no team, or one the hosted contract rejects (ADR-0080);
- the choices make more than `RUN_GROUP_TARGET_LIMIT` (32) lineups, the bound `targets` already had;
- two tasks resolve to different lineups or seats, because a group stores one roster per target;
- the judge rides the platform gateway, since a team job has no agent route to share;
- a model seat fails its credential check, or the judge fails its own (409, "Seat and judge credentials" below).

`profile_credentials` maps a seat or profile name to a saved key. The key follows that runtime to each seat it
runs and stays outside the lineup digest. A launch that compares lineups (`axes`, `uniform` or `mixed`) treats
names with the same runtime as one, so they must share a key; in any other launch each seat keeps its own. A
`seats` choice may name its own `credential_id`, which is in the digest. A key must be the caller's and
runnable; when Harbor knows the CLI and no gateway is used, its provider and kind must fit too. A gateway seat
with no key whose model is not self-hosted is refused to anyone but the owner as the owner's spend. One whose
model is self-hosted spends nobody's key. Any other seat that names no key gets the one an ordinary run would, or
a saved one that can run it where an ordinary run has no default ("Seat and judge credentials" below). It is
stored on the seat and refreshed before any row is written, as a named one is.

`run_group_targets.lineup_digest` and `run_group_team_target_seats` hold the group's lineups;
`job_team_lineups`, `job_team_seats` and `job_seat_credentials` hold each job's. Rows hold credential IDs, never
secrets. A run group read returns each target's `lineup_digest` and `seat_summary`, without commands, prompts or
credentials. The lineup digest includes explicit seat choices. For comparison, `_cohort_digests` starts
from the team with named model and effort changes applied and keeps the catalog picks.
A team group's comparison fingerprint adds each lineup's digest without its keys and compaction choices
(ADR-0070), each seat key's provider, and the build of each seat's self-hosted model when any seat has one
(`ExecutionSnapshot.seat_builds`); other groups' fingerprints are unchanged.

A retry that runs the agents again, automatic or asked for, copies the source job's lineup, seats, seat keys and
bindings. It reads each seat's key from the target's seat row, which outlives a deleted key. A missing or dead
key, or a seat that no longer resolves to its binding, refuses the retry and names the seat. So does a self-hosted
model whose setup changed (`self_hosted_seat_refusal`). Studio admission asks the same again before it admits a
team on an Unsloth Studio model. Run
again does not swap a dead seat key. Only the submitter may rerun a team whose seats ran on saved keys, named in
the launch or chosen for it (`require_own_seat_keys`), and a rerun chooses again for a seat that named none.
Round completion skips team jobs, and a campaign refuses a team launch.

### Seat and judge credentials (2026-12-22, STA-1073)

`POST /run-groups` and `POST /jobs` check each distinct seat of a team launch with `resolve_team_seat`
([ADR-0082](../adrs/adr-0082-team-credentials.md)), after the ownership, model and owner's-keys checks. A seat
that starts on a message is checked like the others. `_seat_binding` picks the one route the CLI has for the
key's provider and kind, reads that key's own model list, and refuses with 409 and the seat's name when:

- the seat has a model, names no saved key and none can be chosen for it: besides the judge's, the launcher has no
  live key of the harness's own provider, or several and no default. When the harness has no provider of its own, or
  several harnesses install the seat's program, the keys that count are those with a route whose own list has the
  seat's model (`_listed_key`, [ADR-0082](../adrs/adr-0082-team-credentials.md)), except one on a `direct` route,
  which must be named. There is no host login to fall back to. A gateway seat gets no default key;
- the CLI is not a harness or a program one installs, or an ordinary run of it could not use that provider and
  kind (`team_cli_route`);
- a picked Codex or Antigravity release has no list of its own on a sign-in or native key. A catalog seat with
  no pick freezes the harness's newest release, whatever release its list was read at, and stores it as
  `harness_version`. A seat that keeps the task's own command freezes its list's release, or none, as nothing
  here reads the image;
- the key's list is stale or failed, or does not name the model exactly once;
- a catalog seat's level is not one the list names for the model. A self-hosted seat can leave the level unset.
  The seat may name no level when its harness can
  take none of them on that route, as in an ordinary run (`effort_option`). The effort of a seat left on its task's
  default refuses nothing, whatever lane it runs on
  ([ADR-0082](../adrs/adr-0082-team-credentials.md#the-effort-of-a-seat-left-on-its-tasks-default));
- the seat sets compaction, or an option an ordinary run of that harness refuses on that route. A gateway key
  takes only `reasoning_effort`.

A seat given a harness in the launcher, off the gateway, first passes an ordinary launch's model check
(`_catalog_options`). The page sends the model's id from the list it shows, so for a team seat that check takes a
listed model by its id or by its Harbor name (`by_id`). So does the check of a refinement job's role
([ADR-0092](../adrs/adr-0092-refinement-job-admission.md)), whose CLI is told the list's id. An ordinary launch's
bare id stays refused, because Harbor runs that name as sent.

For a named override, the preview and both submission routes check
[the command inputs and effort](../adrs/adr-0082-team-credentials.md#decision)
in `_freeze_seats`. The preview puts a refusal in `seat_keys` for that seat.

Before anything is stored, `_freeze_seats` writes each admitted seat's model and effort into the seat row, its grant and
the team the VM runs. The row holds the model that was admitted (`admitted_model`): a level written after it
(`gpt-x-high`) is left out, and a name the list holds whole stays. So a retry of the row resolves as the launch did,
also when the list has since dropped that level. The row's effort is what the seat launched with
(`launched_reasoning`), and pages show "default effort" when it has none. A CLI that runs the task's own command starts
with the effort that command passes, also one Harbor cannot take, and else with none; the grant then holds none either.
On a gateway key the command gets the served name, so a level that is only in the model's name needs `{reasoning}`
there, unless the key's list holds that name whole. In the team, a level in the name that runs moves to the
effort, but the name is kept when the seat's own command has a `{model}` and no `{reasoning}`, as `agy` and
`cursor-agent` commands do: there the name is the only place the effort is passed. The team also names a
level Harbor cannot take, for the command that fills it in.

A catalog seat that picks the gateway and names no saved key runs as an ordinary platform gateway run does
([ADR-0082](../adrs/adr-0082-team-credentials.md#seats-with-no-saved-credential)). `_owner_binding` calls the same
`_platform_gateway_intent`, so it refuses what that refuses, and compaction. Its binding has a null `kind`, and its
route is frozen with no price or credential. On a self-hosted model the binding also has `self_hosted`
(`_self_hosted_record`): the gateway entry its key is scoped to, the quantization, the context window, the sampling
and the load settings that define a setup.

A script seat gets no key. The result is stored beside the key in `job_seat_credentials.binding`: provider, kind,
route, protocol, harness, version, model and effort, never a secret or a vault reference. It is not in
`job_team_seats.options`, which feeds the public evaluation digest and takes plain values only.

For a `byok` binding, `add_team_rows` freezes a [gateway route](platform-gateway.md#hosted-team-seat-keys)
in the same transaction. This applies to single jobs and each run group slot. A seat with a saved key requires enabled own-key
routing, a gateway, a catalog and a matching saved key. The API checks the provider, key kind,
protocol and canonical model against the harness's route and prices the model on that key.
A failed check names the seat. A launch or agent retry first takes each own-key seat's credential admission
lock, which it holds to commit, so a [revoke](platform-gateway.md#hosted-team-seat-keys) either refuses the
launch or finds its routes and cancels it. Admission writes no virtual key. Replaying the active job keeps its routes.
An agent retry prices new routes under the replacement job ID. A regrade creates no seat routes.

A launch that names a judge or a judge key needs both, and `resolve_team_judge` checks them against that key's
own list, after the ADR-0066 rule on whose task may see a raw key. A launch that names neither keeps the task's
own grading. An agent retry checks the judge again.

An agent retry resolves each seat again from its stored CLI, model, effort, release and key, and refuses unless
the result equals the binding. A seat with no saved key keeps its binding and is not resolved again
(`require_seat_bindings`). So a retry never moves a seat to another model, route, release or way of paying. A level
that the list gains or loses after the launch refuses no retry. A Codex
or Antigravity seat whose release has no list is checked on the key's newest list and keeps its release. A regrade reads no seat key: `retry_grading_job`
and the run group's grader retry carry only the judge's, so a dead seat key does not block one.

The worker checks the stored seats against the lineup's roster before resolving model
seats. It refreshes each shared sign-in once per launch
batch and gives each proxy seat its own signed grant. Each grant carries the seat's
[agent entry](../adrs/adr-0082-team-credentials.md#each-seats-agent-entry). It keeps the independent
judge on its own channel and refuses a partial selector and key pair. For a
regrade without agents in its config, the worker looks up the source lineup
without reading its seat grants. Historical log reads still scrub source files
against the source job's keys.

The worker commits the team's `credential_source` with its seat grants before
submission. Any sign-in seat gives the job `byo_oauth`. Other model seats
give it `byo_api_key` when no seat uses a sign-in, and `owner_keys` when none has a saved key. A team that mixes
saved keys and the owner's carries the user's label. Without model seats the
judge supplies the tier, or it stays `unknown` when there is no judge.
Ingest uses the recorded tier for the trial. An unknown tier cannot establish
evaluation configuration or delivery eligibility.

A saved proxy records its family, Anthropic or OpenAI compatible, not which APIs it serves. A `codex` seat on an
OpenAI-compatible proxy passes here without proof that it serves Responses.

### One team job outside a run group (2026-12-22, STA-1076)

`POST /jobs` takes `team_lineup` and `profile_credentials` with the run group's names, types and rules for one
stored task. The workbench sends the selected seats here without an `agents` field, including an empty seat map for task defaults.
It makes one job with one trial (`team_submission.submit_team_job`). The route refuses it with 409
on a lane whose `supports_team_harness` is false, before it refreshes a picked harness
version, reads the task, checks a key or writes a row. With no `sandbox`, that lane is the runner's configured
default, which can be `gke`. A launch is also refused when:

- it sets one of the single-agent fields a run group's team refuses, or `team`, `draft_id` or an estimate (422);
- `n_attempts` is above 1 (422) or the choices make more than one lineup (409); both name `POST /run-groups`;
- `profile_credentials` has no `team_lineup`, or comes with a `seats` choice (422);
- the task's `task.toml`, a seat's model or route, or the judge fails the check a run group makes (409);
- a named key is dead (409), someone else's (403) or missing (404).

Each seat's key and the judge's is refreshed to cover the task's declared run before the launch takes its submission lock. While
the caller has an active ungrouped job on the task, the same launch returns that job. A launch with another
lineup, seat, seat key, seat binding or explicitly picked release is refused with `team lineup` in the message; the judge,
sandbox, estimate and other fields are compared as for a single agent. A harness release the launch did not pick
is not compared, so a newly listed release does not turn the replay into a 409. The spend ceiling and the
organization's balance are checked only for a new job. A single-agent launch that finds a team job active on the
task is refused the same way: a team job's config names only `team-harness`, so `submit_task_job` reads its lineup
too. A key that has died since refuses a replay, for a team as for a single agent, since keys are checked first.

`POST /jobs/{job_id}/retry-agent` gives the failed job's replacement the same lineup, seats, seat keys, bindings,
judge selectors and config, after the checks above. The caller may name another judge key, which gets the same check. A seat key that is revoked, expired or no longer the submitter's refuses the retry and names the
seat. Deleting a saved key only revokes it, so `job_seat_credentials` still names it. A gateway seat launched with
no saved key retries the same way, for a caller who may spend the owner's keys.
A seat whose binding says a saved key paid never does: without that key the retry is refused.

### A launch from the package's own start.sh (2026-12-24)

A version's `task_launcher` says whether its `start.sh` starts the agents (ADR-0098). When it
does, `POST /jobs` and `POST /run-groups` turn a request for its team that names no `start_sh`
into the launch below, on `gcpbatch` when the job names no sandbox (`services/task_launcher.py`,
2026-12-28). A group whose tasks do not all start their own is refused, naming those that do.
Run again and Retry repeat the launch they were given.

`POST /jobs` with `start_sh: {"args": [...], "env": {...}}` runs the version's own launcher
([ADR-0098](../adrs/adr-0098-launch-from-a-packages-start-sh.md)). The request must name
a stored task and `agents: ["team-harness"]`, and may add only `sandbox`,
`estimated_usd`, `team_lineup`, and the judge's `env` and `judge_credential_id`, since
the launcher sees no other choice (422 otherwise). An
agent in that lineup may name no `gateway`, `compaction` or launch option but effort; the
same 422 names the agent. Submit answers 409 when the caller is not the version's
`contributor_id` or its fork lineage includes an unreviewed foreign task, admins included
(`owner_trust.start_sh_refusal_for_subject`), when the sandbox is
not `gcpbatch`, and when the stored files hold no `team/launcher/start.sh`.
`resolve_sandbox` then refuses nothing for the Compose policy or the images. It asks what an
ordinary launch would (STA-1597): when that is admitted it freezes the same images for our
grader, and when it is refused, or Harbor cannot regrade the task, it marks the job
`graded_in_place`. `start_sh_grading` marks it too, and drops the images, when
`literal_start_sh_args` returns a list (nonempty `args`, or `literal_args: true` with
`args: []`, while omitted `args`, `args: []` with `literal_args` unset or `false`, and
legacy saved empty `args: []` rows keep default flags) or when `start_sh.env`
holds a judge selector, a `JUDGE_ENV_*` name or a name
`[verifier.env]` reads that `env` and `judge_credential_id` do not give our grader. So does a
name `[verifier.env]` requires that is not in `env`, not a judge name the runner leaves empty
(`JUDGE_FILL_NAMES`) and not a saved task secret: `REWARDKIT_JUDGE` when no judge is picked. It
writes the judge's names into `start_sh.env`, and its login's names only for a launcher
that grades. `GET /tasks/{id}/start-env` (`read_start_env`) runs `resolve_sandbox(...,
start_sh=True, image_publisher=None)` and the same `_verifier_rules` helper, failing closed
to `site_grades: false` on transient errors, and returns `site_grades`,
`verifier_in_place_names`, `verifier_required_names` and `judge_env_prefix`. The task page
sends the judge in `env` and `judge_credential_id` when `site_grades` is true, the task has
a separate verifier and no `[[steps]]` (`siteCanGrade`),
no filled `.env` name outside the picked judge triggers `verifier_in_place_names` or
`judge_env_prefix`, and any complete picked judge satisfies `verifier_required_names`
(`startShSiteGrades`), and in `start_sh.env` otherwise. When `verifier_required_names` is
non-empty (such as `REWARDKIT_JUDGE`), the picker stays usable to choose an ordinary judge
while `startShUnsetTaskDefault` labels the unset judge option `Task default` to match server
fallback to running the package's script on no pick or after clearing (without assuming the
script provides a default judge); picking a judge still requires a login and routes
to site grading.
`resolve_sandbox` also stores `STANDARD` when the request names no
`sandbox.provisioning_model`, whatever the deployment's default, since Batch reruns a
preempted SPOT task and the launcher would start the whole team again. A request that names
no `machine_type` stores `e2-custom-8-16384`, or a larger type when the sizes the task
declares already take more (`_start_sh_machine`), and one that names no `disk_gb` stores
100, or the deployment's default when that is larger. A GPU task stores no machine type. The worker's own Compose check (`_require_job_compose`) skips one graded in place. A regrade drops the key and the agent name, so it never starts the launcher. For a run graded in place it admits the task as a fresh ordinary run would be, which gives the grader its images. Such a
job has no lineup row, so `runs_team` does not count it as a team run; its trials name
`team-harness` and read as a team's. The task page, a private benchmark and a Tasks
selection offer this launch to the person who added the version and name no machine, so it takes
the defaults above. The Import from GitHub guide describes the page and the request.

`resolve_start_sh_launch` runs after sandbox admission. It uses `start_sh_picks`
when the request includes a `team_lineup`, fills the package's `LANE_PROXY` and
`LANE_PROXY_KEY` when it has live lines for both and the launch gives neither: from the CLI proxy
picked for an agent, else a private one saved by the launcher (`with_team_proxy`), then passes the resulting launch to
`start_sh_grading` before the job stores the launch and sandbox.

For `POST /run-groups`, `run.start_sh` maps every selected task version to its
individual launcher request. The group checks exact membership, contributor-authored
fork lineage (`owner_trust.start_sh_refusals_for_subjects`), saved bindings, Batch sandbox and effective grading placement
before fan-out. Package sandbox resolution charges each task's image analysis
work, candidate bytes and collected references to the existing group ledger.
An ordinary grader check still counts if the package ends up grading in place.
The group stops before fan-out if the ledger refuses admission. One supplied
lineup uses the ordinary shared lineup check.
Otherwise each task's own package supplies its roster. A package round is one
job and fills one slot. The frozen invocation contributes a digest per version
to the comparison fingerprint. `finalize_run_group` skips dataset image
identities when the package grades in place. The stored launch preserves the
explicitly selected versions for Run again, which refuses a changed selection.
`newer_version_task_ids` offers no newer version from that group, and the rerun
request directs the caller to select the version from its benchmark. Campaigns
and harness-version comparisons continue to use their existing route.

The group target's judge field reads the initial job with the lowest job ID for
that target. An in-place judge named by another package stays on that child job.

Each agent picked with a harness gets an entry in `start_sh.members`
with the roster fields that differ from the package's, a dropped one as null
(`_launcher_member`). On its own CLI it keeps its command, and its effort when none was
picked. Its own CLI is the first harness `seat_harnesses` gives for its program and the package's
model, so a `cursor-agent` on `grok-4.7` is Grok Build's and a Cursor pick replaces it (`_keeps_cli`;
the panel gets the same answer as `harnesses` of `POST /tasks/team-plans`). It keeps its model too when neither a model nor a login was picked; a harness picked
with a login and no model is a 409. When the package ends the model's name with the effort and
the command has no other place for one, a picked effort takes that place in the name, and a
model picked with no effort replaces the whole name, so the old effort goes with it. On
another CLI it is named by
the program that starts, or by its harness when others run that program too (Cursor, Kimi Code and
Kimi CLI today), without the old command, image and Dockerfile. Each agent picked with a saved login is admitted as in any team launch, so a
login that does not serve its model is a 409 before a machine starts. Native logins and CLI
proxies use `agent_login_env` in `start_sh.env`. A saved gateway key uses the named
binding in `start_sh.gateway_seats`, per-role gateway rows and the exact served model.
With a saved gateway key, a retained package command must pass any explicit
catalog-picked effort after the served name is substituted. A mismatch is a 409
naming the seat (`start_sh_picks`, `used_reasoning`).
Admission keeps the explicit pick even during effort fallback. When it
refuses that for want of an effort (`EffortUnnamed`), an agent on its own CLI is asked for
again (`_login_binding`): without an effort when the model lists no levels, which a CLI with
levels of its own is refused for otherwise, and else with the effort it keeps, so one the model
does not list, or the CLI does not have, is a 409. Its login and model are enough when its
command has no place for an effort and the package names none. It stays a 409 on another CLI, and for a model with levels
when the effort went with the model's name, or when the agent has no command, or one that takes
an effort, and the package names none. An agent with no login picked runs on the launcher's own,
so none is chosen for it. A lineup that makes more than one team is a 409 too. The job still
has no lineup row.

## Multi-agent team submission (2026-12-08, STA-571)

`POST /jobs` (`JobSubmitRequest`, `services/api/src/ge_api/schemas.py`, `services/api/src/ge_api/services/jobs.py`) admits `agents=["team-agent"]` on `gateway="litellm"` (`POST /run-groups` support for `team-agent` is deferred to the run-group/UI phase):

- **Team launch options:** `require_valid_launch_options` (for `JobSubmitRequest`) and `launch_option_kwargs` admit `TEAM_AGENT_ADMITTED_KWARGS` (`harness`, `orchestration`, `agent_names`, `max_turns`) via `admit_team_agent_kwargs`, refusing `model_effort`. `submit_task_job` resolves `_platform_gateway_intent` / `_litellm_byok_intent` against the inner harness (`codex` or `claude-code`; `antigravity` is unsupported because upstream `multi-agent-harness` calls Gemini `/v1beta/models` while GE's platform gateway exposes OpenAI and Anthropic surfaces only), clears `compaction=()` on `PlatformGatewayIntent` for team launches so active-job replay agrees on `gateway_route`, and skips single-agent `gateway_option_models` lookups.
- **Team sizing and budget (`JobSubmitRequest.team: TeamLaunchConfig`):** Optional `team` accepts `n_agents` (`ge=1`), `hub_cpus` (`ge=1`), `hub_memory_mb` (`ge=512`, matching upstream `environment.py:236`), `budget_usd` (`gt=0`), and `agent_budget_usd` (`gt=0`), with no artificial upper caps and no cross-field refusal between `agent_budget_usd` and `budget_usd`. Sending `team` on a non-`team-agent` job is rejected with 422 because team environment kwargs have no consumer on single-agent jobs. `submit_task_job` merges `team.as_env_kwargs()` into `config["environment"]["kwargs"]` (preserving `source_build_images`) and raises `base_estimated_usd` and `estimated_usd` to at least the effective per-trial budget (`team.budget_usd`, or upstream `DEFAULT_TEAM_BUDGET_USD = 5.0` from `environment.py:207` when omitted) times `trial_count` (plus `additional_estimated_usd`) before both the BYOK budget calculation and `enforce_ceiling`.

### Sequential team roles

Set `agent_options.orchestration` to `role-relay` and `team.n_agents` to the
number of ordered roles in the task's `team/team.json`. GE maps the admitted
name to the strategy installed with the runner. Launch options accept strategy
names and refuse filesystem paths. Roles receive their own prompt and use the
board for handoffs. A push to the trial hub may update main only within a
role's declared folders, from its launch until the runner collects them. Before
that collect, the runner kills every process in the role's sandbox whose parent
chain reaches the sandbox's PID 1 (each parent read from `/proc/<pid>/status`,
which escapes a newline in a process name), sparing PID 1, its own processes
and any command in a live exec (whose chain ends outside the sandbox) and
holding the harness's checkpoint lock meanwhile. It then commits on main from
the hub; Git checks a push's old value of main as it lands, so that commit
refuses every push the role sent before it and none lands during the collect.
For both refresh and collection, the runner uses a fresh Git directory and the
harness credential store. It ignores system and global Git settings and the
seat's include file, including on repeat turns. The runner then empties the
push policy and commits on main again, which
refuses any push admitted during the collect. A role that
runs as root in its sandbox can change what later commands there run (a binary,
`/etc/ld.so.preload`) and so leave a process running, which can push only as
the same role during that role's later turns. The task's verifier mode and artifact
declarations determine how Harbor runs the grader.

On every lane that runs a team trial (local and `gcpbatch`), the checker
verdict counts only from the top level of a complete JSON object that the
current checker run wrote (the runner removes the file before each checker run,
under the same symlink and mount refusals as the clears below), and only as a
JSON string or `true`/`false` (NaN, Infinity, JSON nested too deeply to read, a
number anywhere in the file with an exponent too large to read, and a number,
null, array or object at the key all count as missing); anything else
shows as `missing` in `metadata.role_relay.phases` and does not pass. Before
each role, the runner refuses to clear a workdir or hide path that is a symlink,
is reached through one, or overlaps a non-root sandbox mount or harness seat
folder. The check covers special files and matches paths using the mount
table's escapes for whitespace and backslashes. A refusal fails the trial
with `role-relay sync for <role> failed`.

## Raw judge credential boundary (2026-12-18, ADR-0066)

On every execution lane (`docker`, `gke`, `gcpbatch`), submissions, retries,
regrades, additional gradings, run-group slot retries, validity gates, and
explicit Harbor-checks judge overrides refuse raw non-proxied judge credentials
(`OAUTH_SUBSCRIPTION`, non-gateway `API_KEY`, and public `API_PROXY` with no
`tailnet_id`) unless the submitter owns the task or draft, the task is
`ReviewState.ACCEPTED`, or the task is `TaskVisibility.BENCHMARK`, with no
admin bypass (`owner_trust.raw_judge_credential_admitted` and
`credentials.raw_judge_credential_refusal`). Harbor checks on an unowned
unreviewed task skips auto-picking a raw judge from the saved checker pick so
the press still runs with Oracle void, while refusing an explicit raw
`judge_credential_id`. At worker launch (`ge_worker/service.py`), any remaining
raw `CredentialRole.JUDGE` binding is re-checked against storage (checking
`DraftRevisionRun` before `job.task_id`) before `resolve_job_credentials`,
failing unstarted with `credential_unusable`. Gateway-routed BYOK API judges
and private Tailscale `API_PROXY` judges remain allowed on all runnable tasks.

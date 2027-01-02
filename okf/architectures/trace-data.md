---
type: architecture
title: "Uploaded trace data"
description: "Private trace folders, inherited reader grants, agent lane trees, CAS retention and live workflow runs."
status: draft
tags: [architecture, traces, privacy, retention]
related:
  - "okf/architectures/live-events.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/task-qa.md"
  - "okf/architectures/prepared-display-reads.md"
depends_on: []
sources:
  - resource: "packages/ge-core/src/ge_core/trace_convert.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json"
  - resource: "cli/src/ge_cli/_trace_discovery.py"
  - resource: "cli/src/ge_cli/_traces.py"
  - resource: "cli/src/ge_cli/_entry.py"
  - resource: "cli/src/ge_cli/_workflow.py"
  - resource: "cli/src/ge_cli/_workflow_state.py"
  - resource: "cli/src/ge_cli/_workflow_cli.py"
  - resource: "cli/src/ge_cli/_workflow_upload.py"
  - resource: "cli/src/ge_cli/_workflow_batches.py"
  - resource: "cli/src/ge_cli/_workflow_push.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/trace_layout.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/claude_code_projection.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/codex_session.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/antigravity_session.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/pi_session.py"
  - resource: "packages/ge-cli-core/src/ge_cli_core/grok_session.py"
  - resource: "services/api/src/ge_api/db/session.py"
  - resource: "services/api/src/ge_api/db/tables/traces.py"
  - resource: "services/api/migrations/versions/20270102_trace_lane_atif_v2_manifest_digest.py"
  - resource: "services/worker/src/ge_worker/run_end_events.py"
  - resource: "services/api/src/ge_api/db/tables/uploads.py"
  - resource: "services/api/src/ge_api/routers/traces.py"
  - resource: "services/api/src/ge_api/services/workflow_repositories.py"
  - resource: "services/api/src/ge_api/services/workflow_databases.py"
  - resource: "services/api/src/ge_api/services/workflow_staged_settings.py"
  - resource: "web/src/components/workflow-repository.tsx"
  - resource: "services/api/src/ge_api/routers/uploads.py"
  - resource: "services/api/src/ge_api/services/traces.py"
  - resource: "services/api/src/ge_api/services/share_accounts.py"
  - resource: "services/api/src/ge_api/routers/workflows.py"
  - resource: "services/api/src/ge_api/routers/refinement.py"
  - resource: "services/api/src/ge_api/services/refinement_service.py"
  - resource: "services/api/src/ge_api/services/refinement_collected.py"
  - resource: "services/api/migrations/versions/20261224_refinement_sessions_kept.py"
  - resource: "services/api/src/ge_api/services/workflow_archive.py"
  - resource: "services/api/src/ge_api/services/zip_stream.py"
  - resource: "services/api/src/ge_api/services/trace_ingest.py"
  - resource: "services/api/src/ge_api/services/live_metrics.py"
  - resource: "services/api/src/ge_api/services/run_end_calls.py"
  - resource: "services/api/src/ge_api/services/workflow_events.py"
  - resource: "services/api/src/ge_api/services/trace_reads.py"
  - resource: "packages/ge-core/src/ge_core/gateway_key_runs.py"
  - resource: "services/api/migrations/versions/20261222_workflow_deletion.py"
  - resource: "services/worker/src/ge_worker/call_record_deletion.py"
  - resource: "services/worker/src/ge_worker/run_save.py"
  - resource: "packages/ge-core/src/ge_core/live_relay.py"
  - resource: "packages/ge-core/src/ge_core/gcp_batch/objects.py"
  - resource: "services/api/src/ge_api/services/trace_upload_finalize.py"
  - resource: "services/api/src/ge_api/services/transcript_projection.py"
  - resource: "services/api/src/ge_api/services/upload_sessions.py"
  - resource: "services/api/src/ge_api/services/deleted_analysis_trees.py"
  - resource: "web/src/components/agent-traces.tsx"
  - resource: "web/src/components/workflow-lane-row.tsx"
  - resource: "web/src/components/workflow-lane-delete.tsx"
  - resource: "web/src/components/workflow-proxy-line.tsx"
  - resource: "web/src/components/app-sidebar.tsx"
  - resource: "web/src/lib/nav.ts"
  - resource: "web/src/app/(app)/tasks/workflows/workflow-addresses.ts"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/lanes/[lane]/page.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/settings/page.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/runs/[runId]/page.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/runs/[runId]/workflow-run-agents.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/rounds/[roundId]/page.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/refine/page.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/rounds/[roundId]/eval/page.tsx"
  - resource: "web/src/app/(app)/tasks/refinement-sessions/[workflowId]/runs/[runId]/page.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/workflow-run-actions.tsx"
  - resource: "web/src/app/(app)/tasks/workflows/[workflowId]/workflow-run-agent.tsx"
  - resource: "web/src/components/loop-model-combobox.tsx"
  - resource: "web/src/components/workflow-setting-field.tsx"
  - resource: "web/src/components/workflow-manage.tsx"
  - resource: "web/src/components/workflow-download.tsx"
  - resource: "web/src/components/trace-drop-zone.tsx"
  - resource: "web/src/components/workflow-keys.tsx"
  - resource: "web/src/data/traces-client.ts"
  - resource: "web/src/data/refinement-cards-client.ts"
  - resource: "web/src/data/refinement-status-client.ts"
  - resource: "web/src/components/refinement-availability.tsx"
  - resource: "web/src/app/(app)/tasks/evals-list.tsx"
  - resource: "web/src/app/(app)/tasks/eval-artifacts.tsx"
  - resource: "web/src/app/(app)/tasks/eval-state-items-upload.tsx"
  - resource: "web/src/app/(app)/tasks/eval-state-pack-upload.tsx"
  - resource: "web/src/app/(app)/tasks/eval-artifact-write.ts"
  - resource: "web/src/data/state-items-client.ts"
  - resource: "web/src/data/state-pack-client.ts"
  - resource: "web/src/data/state-pack-hash.worker.ts"
  - resource: "web/src/data/tar-gz.ts"
  - resource: "web/src/app/(app)/tasks/edd/edd-library.tsx"
  - resource: "web/src/app/(app)/tasks/evals/[evalId]/eval-files.tsx"
  - resource: "web/src/app/(app)/tasks/eval-library/[taskId]/page.tsx"
  - resource: "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-task-page.tsx"
  - resource: "web/src/app/(app)/tasks/eval-variation.tsx"
  - resource: "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-compare.tsx"
  - resource: "web/src/components/workflow-lane-controls.tsx"
  - resource: "web/src/components/refinements.tsx"
  - resource: "web/src/app/(app)/tasks/traces/[groupId]/trace-group.tsx"
  - resource: "services/worker/src/ge_worker/trace_conversions.py"
  - resource: "services/worker/src/ge_worker/workflows/trace_conversion.py"
covers:
  - "web/src/components/workflow-lane-row.test.tsx"
  - "web/src/data/workflow-runs-client.test.ts"
  - "web/src/app/(app)/tasks/workflows/workflow-route-ids.test.tsx"
  - "web/src/components/app-sidebar.test.tsx"
  - "web/src/app/(app)/tasks/workflows/[workflowId]/workflow-run-actions.test.tsx"
  - "web/src/app/(app)/tasks/workflows/[workflowId]/lanes/[lane]/lane-page.test.tsx"
  - "packages/ge-core/tests/test_trace_convert.py"
  - "cli/tests/test_trace_discovery.py"
  - "cli/tests/test_traces_push.py"
  - "cli/tests/test_traces_cli.py"
  - "cli/tests/test_workflow_cli_rows.py"
  - "cli/tests/test_workflow_upload.py"
  - "cli/tests/test_workflow_push.py"
  - "cli/tests/test_workflow_codex.py"
  - "cli/tests/test_workflow_pi.py"
  - "cli/tests/test_workflow_grok.py"
  - "packages/ge-core/tests/test_trace_layout.py"
  - "packages/ge-cli-core/tests/test_claude_session_projection.py"
  - "packages/ge-cli-core/tests/test_codex_session_projection.py"
  - "packages/ge-cli-core/tests/test_pi_session_projection.py"
  - "packages/ge-cli-core/tests/test_grok_session_projection.py"
  - "services/api/tests/test_traces.py"
  - "services/api/tests/test_trace_ingest.py"
  - "services/api/tests/test_live_metrics.py"
  - "services/api/tests/test_workflow_reads.py"
  - "services/api/tests/test_workflow_archive.py"
  - "services/worker/tests/test_workflow_deletion.py"
  - "services/worker/tests/test_run_save.py"
  - "packages/ge-core/tests/test_named_object_store_names.py"
  - "services/api/tests/test_trace_display_projection.py"
  - "services/api/tests/test_trace_lane_tree.py"
  - "web/src/components/agent-traces.test.tsx"
  - "web/src/components/workflow-proxy-line.test.tsx"
  - "web/src/data/traces-client.test.ts"
  - "web/src/data/refinement-cards-client.test.ts"
  - "web/src/components/refinements.test.tsx"
  - "web/src/components/refinement-availability.test.tsx"
  - "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-task-page.test.tsx"
  - "web/src/app/(app)/tasks/eval-library/[taskId]/eval-library-compare.test.tsx"
  - "web/src/app/(app)/tasks/eval-artifacts.test.tsx"
  - "web/src/app/(app)/tasks/eval-state-items-upload.test.tsx"
  - "web/src/app/(app)/tasks/eval-state-pack-upload.test.tsx"
  - "web/src/data/state-items-client.test.ts"
  - "web/src/data/state-pack-client.test.ts"
  - "services/api/tests/test_refinement_status.py"
  - "web/src/app/(app)/tasks/traces/[groupId]/trace-group.test.tsx"
  - "services/api/tests/test_trace_uploads.py"
  - "services/api/tests/test_trace_upload_finalize.py"
  - "services/worker/tests/test_trace_conversions.py"
  - "services/api/tests/test_trace_upload_finalize_locking.py"
---

# Uploaded trace data

`trace_folders` names an owner's collections. Each name is unique for that
owner. `trace_folder_shares` grants one account read access to a folder and the
groups and lanes it holds. `trace_groups` records the source, upload size, lane
count and conversion status (`uploaded`, `converting`, `ready` or `failed`).
The ORM loads the source and status as enums from the existing checked text columns.
`trace_lanes` holds the lead and its subagents. A parent link can reference only
a lane in the same group. At most one lead per group has no parent and depth zero.
Trace conversion (STA-283) owns cross-row ancestry and cycle validation and
derives each child's depth from its parent when writing lanes.
`atif_v2_manifest_digest` is nullable text with the lane digest format check.
Existing lanes start with a null value (STA-2156).

## CLI workflow connection

`se workflow connect <workflow>` (STA-1243) reads the address saved by
`se auth` before prompting for the key. `<workflow>` is a name or an ID. A name is
looked up in `GET /trace-folders` with the workflow key, and only the ID is saved, so a
rename breaks no connection. That list also holds workflows shared with the key's owner,
so of several with one name the CLI takes the one the key opens. After the local link
checks it calls `GET /workflows/{workflow_id}` with the same key. It shares the URL and
bearer header helpers in `_workflow_state` with `done` and the uploader.
A 200 must include the matching ID and a nonblank name. An invalid reply,
a redirect, 404 or 405 indicates an incompatible or outdated API. The CLI
distinguishes a missing login, an unreachable address, a rejected key (401)
and a missing workflow or mismatched key (403). The 403 message tells the
user to check the workflow's name or ID and create a new key for that workflow,
since a key is shown once and cannot be copied again. A key made under
Settings > API keys belongs to no workflow. Other HTTP errors include the
status code. These failures exit 1 without changing the project, key
or tracing history. Success prints the workflow name, ID and address.
Displayed addresses omit userinfo. The CLI replaces the submitted key in
the name and turns nonprintable characters into spaces.

Workflow requests append their path to the selected API URL. A non-string value
or a literal `?` or `#`, even at the end, makes that URL invalid. In this
case `connect` refuses before prompting and `done` cannot send an end.
If tracing is on and a workflow key is saved, the uploader records the error
when the next hook attempts an upload. `status` shows
`invalid API address` and exits normally without `--check`. Run `se auth --url https://<site>/api/ge`
again to correct the address.
If the uploader cannot make its HTTP client, for example over a proxy or
certificate variable, `status` shows `could not make the HTTP client` with the
exception type. The exception's text is left out, as it can hold part of a proxy
password. Nothing is sent and the read position stays, so a later hook sends the
steps.

By default the command stores the UUID in `.se/workflow.json` at the
Git root, or the current directory outside Git. It prompts for the workflow key
and saves that key in the user's `se` config folder with owner-only permissions;
`--key-stdin` reads it from standard input. `--cli codex`, `--cli antigravity`,
`--cli pi` or `--cli grok` also adds our hooks or extension to that CLI's own
settings, after the user's; without it no CLI setting changes.
The hooks go last: if only they fail, `connect` says so, exits 1 and leaves the
project connected.
`--lane` (STA-1456) saves a lane beside the ID, in each named CLI's `standardenvs.json` with
`--all-projects`, and connecting without it removes it. `connect` checks the name with the
server's rule (`ge_cli_core.workflow_names.clean_lane`) before it asks for the key. A new run
takes `SE_WORKFLOW_LANE`, else `lane` in the project file, else in the CLI's file, else
`default` (`configured_lane`), also when `SE_WORKFLOW_ID` names another workflow than the
project file. The uploader (`run_lane`) takes the variable; else the lane this session's lead
record or earlier checkpoint of the run already has, so an edit of a file cannot split it;
else the lane a new run takes. A lane the variable named (`lane_from_variable`) is not
carried over from a record: it stays with its process. An edit before a session's first
record is written can still move it. `status` prints the lane a new run takes and where it
is named.
Each hook runs the Python and package that ran `connect` (`hook_command`), because a CLI
runs hooks outside its sandbox and a bare `se` could be the project's own. `-PE` keeps the
project folder off the import path and ignores Python's settings, in the hook and in the
worker it starts. Python still reads `PYTHONUSERBASE` under `-E`: it says where
`pip install --user` put the package, and without it Python looks under `HOME`. So the
command sets it to the folder Python used at `connect`.
Connecting again from another installation updates our own entry in its place; only a
command of exactly this shape counts as ours (`is_hook_command`).

`--all-projects` requires at least one `--cli`. Each registry row supplies
the home for `standardenvs.json`. Claude Code uses `CLAUDE_CONFIG_DIR` or
`~/.claude`. Codex uses `CODEX_HOME` or `~/.codex`. Antigravity uses `~/.gemini/config`.
Pi uses `PI_CODING_AGENT_DIR` or `~/.pi/agent`. Grok uses `GROK_HOME` or `~/.grok`,
separate from its `hooks/standardenvs.json`. The command leaves the
project and its switch alone, verifies the key, saves it privately and
sets `enabled`, `api_url` and `workflow_id` in each selected file. It
defaults `agent_id` to the CLI name and preserves existing fields. An existing
inline key must agree with the submitted key, address and workflow.
The command checks this before verification and reads the file again
before writing to preserve unrelated fields edited during verification.
The configured home can be linked. The file itself must be regular and unlinked.

The first available ID wins and must be a UUID. Lookup checks nonempty
`SE_WORKFLOW_ID`, the project file, then the CLI default. A project supplies
only the ID. A clone naming a workflow uses the key saved for that workflow
by default unless tracing is off for the project or CLI. Run `se workflow off`
in the clone to stop sending. For a matching ID, the CLI file's optional
`api_key` takes precedence and requires its own `api_url`. Otherwise the workflow's
saved key uses the current login address, as before. If the file also names
an address it must match, ignoring trailing slashes. The client sends nothing
on mismatch. Both routes use the selected pair.
`SE_WORKFLOW_SEAT` overrides `agent_id` for new sessions.

`SE_WORKFLOW_KEY` and `SE_WORKFLOW_URL` (`environment_pair`, STA-1272) come before both
keys, for every CLI. `Connection.credentials` takes the environment's key with the
environment's address and no other. `check_environment` refuses that key when the address
is missing or blank, and refuses `SE_WORKFLOW_URL` without `SE_WORKFLOW_KEY` when it
differs from the address of the key in use, ignoring trailing slashes. The uploader records
the refusal as its last error, and `done`, `pull` and `status` report it. `connect` makes the
same check before prompting. With both set and no `--key-stdin` it needs no login, verifies
the key at `SE_WORKFLOW_URL` and saves no key; with `--key-stdin` it uses the login address and
saves the submitted key. The detached worker inherits the variables, so the key is in none of
its arguments. `Settings.has_key` is the early check for any of the three keys, shared by the uploader
and the session-start instruction, so a machine set up with variables only is told too.

`enabled: false` pauses this CLI across projects, including environment
overrides. Project off intervals still apply. Because both edits can happen
between hooks, the uploader discards unsent history through the file's ctime
on each edit, including permission changes. It uses the existing reset and
pending receipt recovery below. A missing file supplies no cutoff.
The uploader rechecks the switch before posting each batch and end.

Lookup walks from the current directory to the Git root. Outside Git it checks
the current directory. Reads and writes refuse linked `.se` directories and
workflow files.
Workflow commands and connection lookup are refused where the platform cannot
open relative to a directory fd; the fast hook still exits quietly.
`se workflow off` starts a private interval in the user's config for that project.
It needs just the project folder, even if a CLI file is broken. In that case
`status` reports the error by CLI, shows the other configurations and exits 1.
With a steady clock, repeating `off` keeps the first start. A successful project
`connect` closes the interval. The old plain `off` marker uses its modification
time. New histories are replaced atomically. Unreadable or invalid histories
disable uploads. `status` explains how to repair one with `se workflow off`
then `se workflow connect`. A refused connect leaves the project file and
keys unchanged when history is damaged. Repair discards unsent history.
If reconnect finds the clock behind the last switch, the uploader skips
work dated before that switch and sends work dated at or after it, even
while the clock is behind.
The uploader checks the switch history again before sending. While off, it
records a lead's `SessionEnd` locally. A resume while off cancels the saved
end for a previously started lead without sending a request. Otherwise the
next hook for that lead after reconnect sends the end for an uploaded session
unless a resume supersedes it.
Without another hook, the owner can end the run on the page.

`status` reports the sources of the workflow ID, API address, seat, key and
sending state without printing keys, and without `--check` contacts no server; for the environment's key and
address the source is the variable's name. It warns about
group or other read permission on a file with a key. Use `--cli` on `status`
to select one CLI or on `done` and `pull` to disambiguate connections.
It shows sending off during an open interval or when the endpoint cannot be
used (no key, signed out, `SE_WORKFLOW_KEY` without an address, invalid address or address mismatch). It reads the connected workflow and its saved session
batch and error state, and notes when the active `SE_WORKFLOW_RUN` is ended.

`status --check` (STA-1275) prints a `Hooks` line per CLI, then a `Server check` line in each
connection's block, and exits 1 if either check fails; no sending path reads the result.
The server check is `connect`'s own `GET /workflows/{workflow_id}` with the resolved key and
address; an endpoint `status` refuses is reported with that refusal and not called.
Each `WorkflowCli` row's `check_hooks` answers for its hooks. The default compares the hook
file with what `add_hooks` would write, as text or as JSON. A file that differs but holds our
command reads `differ from what this se installs`. Antigravity's row also fails a current hook
whose `enabled` is false.
Claude Code's hooks are the `live-traces` plugin's, so its row asks `claude plugin list --json`
with a 30-second one-shot deadline; that starts no agent session. With `--cli`, that CLI must
report installed; without it, at least one of the five must.

The uploader keeps the `run_id` of each stored batch's reply in the session's file under the
user's `workflows/sessions` folder, and `status` prints `Run page:` from it and the resolved
address, without its `/api/ge`. `page_run` takes the run of the session the shell names (`done`'s
picker with `own`, which never picks by name or another session's open run), else
`SE_WORKFLOW_RUN`'s in the lane a new run takes, else that of tracing's last batch (in
`SE_WORKFLOW_LANE` when set). It prints `none yet` with no stored ID, a
refused endpoint, or when that picker refuses (no run of the session, or more than one). The
session comes first because hooks in a shared Codex or Antigravity process drop `SE_WORKFLOW_RUN`
(below), which a shell may still hold.

`done` selects the run by
`SE_WORKFLOW_RUN`, the calling CLI session's env var (`WorkflowCli.session_env_vars`:
`CLAUDE_CODE_SESSION_ID` for Claude Code, `CODEX_THREAD_ID` for Codex,
`ANTIGRAVITY_ROOT_CONVERSATION_ID`/`ANTIGRAVITY_CONVERSATION_ID` for Antigravity,
`PI_SESSION_ID` for Pi, and `GROK_SESSION_ID` for Grok when set; when unset in a
shell, `done` falls back to open-run selection), or the project's sole open run
(refusing and listing open runs when more than one is open). It sends
`SE_WORKFLOW_LANE` when set. Otherwise a named override takes the lane of the calling
session's record of that run, else the lane a new run takes, and a run selected from local
leads uses its recorded lane. Of one session's unnamed runs in two lanes, open ones count first,
then the lane a new run takes. Antigravity prefers
the root ID. A conversation ID can match a lead or a child in its recorded files.
After a cut, the child must have a checkpoint in the current run. An unknown
conversation ID alone selects nothing and the command lists open choices.
Caller and open-run selection use leads and earlier uploads in the project
and workflow. An earlier checkpoint needs a run name and `last_sent_at`,
with no parent, `start_offset` or lead of the same filename. Open-run selection
excludes rows marked `done` or `ended`. The CLI and lane filters narrow the
candidates. Once the run and lane are known, the command locks matching
participants across CLIs, even when `--cli` selected the connection.
On a direct 200 from `POST /end`, earlier checkpoints get `ended` and the
time of the explicit cut, captured before the request. Their next hook
carries that time into lead routing before checking for a resume. An ordinary
session close has no such time and still reopens. Deferred retries leave
earlier checkpoints unchanged.

For an open unnamed lead, `done` locks the sender, saves the boundary and adds
the run to `end_pending`, then holds the lock through `POST /end`. Success or
a 404 after an acknowledged batch removes that run from the list. A 404 before
the first batch keeps it pending. A named 404 leaves the run alone.
A 401, 403, 413 or 422 restores the previous cut state. On a lost response the
command reports the saved end and exits 1. The next sending hook can finish it.
A repeated end returns the original end time on the server.
The fast `se workflow hook` entry starts `ge_cli._workflow_upload` detached with
its original stdin and inherited environment, with `-PE` as above for every CLI, so a
package reached only through `PYTHONPATH` sends nothing; that uploader owns
session state and dispatches per-CLI hook validation, child discovery and
session projection through `ge_cli._workflow_cli.WORKFLOW_CLIS` (the
`claude-code`, `codex`, `antigravity`, `pi` and `grok` rows). `se workflow hook <cli>`
names the row and no name means `claude-code`; the fast entry does not import that registry.

For Claude Code, each worker records the hook event before trying the lead's
waiter lock. One waiter can block on the send lock. It releases the waiter
lock before collecting the events, so a hook arriving during an upload can
start the next send. The worker lists pending events, waits one second for
Claude to finish writing, then consumes the listed events. A stop arriving
during the wait gets another full second before its final read. If the waiter
dies, its pending event stays on disk for the next hook.

`PostToolBatch` runs once all of a reply's tool calls have finished, and lists their
ids. The event keeps those ids and none of the calls' text. The worker sends that reply
once the file holds the whole batch and a result for every call the reply shows. It also
reads the ids from events that arrived during its wait, because the batch hook starts
just after the last tool's own. If the file is not that far yet, a later line or a stop
closes the reply, as it does without this hook: after Escape, or when the plugin or Claude
Code does not run it. The ids find a sub-agent's reply too, though its hook names the
lead's file. The saved request keeps them, so a retry sends the same steps.

Each send
reads the lead file and `agent-*.jsonl` under both `<session>/subagents/`
and its `workflows/wf_*/` directories. A sidecar's `toolUseId` identifies
the spawning Agent or Task call. A fork's log opens with a copy of that call, so a
child's own call never counts as one it made. A child can upload as soon as both the sidecar
and the call are present. Without a match, it appears under the lead at its
own `SubagentStop` or at the lead's `SessionEnd`.

For Codex, each hook names the log to read: the lead's, or the sub-agent's own,
which the lead's saved state keeps, so a child uploads from its `SubagentStart` on.
The child's own log names its parent and marks where its copy of the parent's
history ends; the copy is skipped. A rewind gives the session a new file holding only
later records. The uploader reads a session's files in the order hooks named them, as
one log, so turns the first still held go out before the new ones. If an earlier file is
deleted, or Codex compresses it (off by default in 0.179.0), that session sends nothing
more. A reply is sent whole, with the model and usage Codex recorded for it, cache
writes included, which is what the server needs to price it. Codex writes that usage
record since 0.153.0 and names the model in it since 0.174.0. Without a record the
model is the turn's, and the usage is what Codex's running total shows the reply added:
its last usage if the total grew by exactly that, and zero if the total did not grow, as
for a reply the user stopped part-way. The first reply of a session has no total yet, so
there the message Codex adds for the stop shows it, if the read has it. Anything else
stays without usage, and the session then has no cost. The uploader keeps the turn's
model and the total with the byte position (`SessionPiece.carried`), so a read from the
middle of a log gives the same steps as one read of it all. The session record takes the
turn's model at the newest prompt or reply that a read makes, and a system step does not
count. Codex writes the next turn's `turn_context`, and the text a session-start hook
adds, before that turn's prompt, so neither renames the run that a `done` cut ends.
Usage that belongs to no step, such as a compaction's, counts in the session's total. With
no step left to send, it goes in a batch with no steps.
Usage without an input or output count is left out rather than read as zero.
A list tool output whose items are all dicts with `type` `text` or `input_text` and a string
`text` is joined with newlines in `codex_projection.py`, matching Harbor's converter
(`harbor/agents/installed/codex.py`); empty lists and all other lists (such as images or
non-string `text`) stay JSON so nothing is dropped. Uploaded traces go through Harbor's
converter, not `codex_projection.py`.
In workflow tracing (`codex_session.py`), a `response_item` message with `role` `"user"` (or
absent) whose `internal_chat_message_metadata_passthrough.content_item_kinds` is a non-empty
list of strings with no `user.*` or `unknown` entry (seen in Codex 0.179.0 as
`["agents_md.instructions", "environments.environment_context"]`, absent in 0.147.0) becomes
a `system` step with no cancel mark (stop messages matching `tells_of_stop` take precedence
and keep their cancel mark), without inspecting message text in `_is_injected_context` or
changing `_holds`, switch handling, or turn starts. Live previews of Harbor trials
(`codex_projection.py` directly) keep Harbor's `user` label. Their token total
includes earlier sessions when a context clear starts a new session (STA-1951).
After a rewind the new rollout contributes its own count even with the same
session ID. Within one file a lower count for the active ID is treated as a replay.
See the [worker loop](../runbooks/worker-loop.md) for session boundaries.
Only files under `sessions` in the hook's own Codex home are read, never through a link.
Plain `codex` runs every terminal's hooks in one shared process with the variables of the
terminal that started it. So before the uploader is detached, `_entry.py` asks `/bin/ps` about
the first caller that is not a shell, for each CLI in its `SHARED_SERVERS` table (`codex`
and `antigravity`).
It drops every `SE_WORKFLOW_` variable if that caller is the shared server or cannot be read,
and the session is then its own run in the project's workflow or the CLI default. A caller with no
terminal keeps `SE_WORKFLOW_KEY` and `SE_WORKFLOW_URL` when neither is blank, and `SE_WORKFLOW_ID`
with them (`_CONNECTION`), else drops them too; it never keeps the run, lane or seat. Where
`/bin/ps` does not exist, as on small Linux images, `_caller` reads the same facts from `/proc`, so a
named run in a terminal works there too; a `ps` that fails still counts as unreadable. A
seat in its own process (`codex --no-daemon`, or the team's flags) keeps them. If the caller
cannot be read in the middle of a named session (`ps` fails or takes over half a second),
the session so far is copied into a run of its own in the project file's workflow or the CLI default, which
stays open until someone ends it. The next hook whose caller can be read sends the named run
what it missed.
`status` and `done` run in the user's own terminal: of these, `status` reads
`SE_WORKFLOW_ID`, `SE_WORKFLOW_SEAT` and `SE_WORKFLOW_LANE`, and `done` reads the ID, run
and lane. Both read the
key and address.

For Antigravity, `connect --cli antigravity` adds a named handler in
`~/.gemini/config/hooks.json`. PostInvocation, PostToolUse and Stop name one
conversation's transcript under `~/.gemini/antigravity-cli/brain`; only named
files are read and links below the chosen root are refused. Children use the
root conversation as their displayed parent. A visible `PLANNER_RESPONSE` with
an integer `step_index` `P` and a non-empty list of valid `tool_calls` (every
entry a dict with a string `name`) is held until all `N` results arrive, any
record that is not one of its results is read, or the piece closes with `force`,
a complete-line `final` (within `final_before`), or a complete-line idle Stop
whose `boundary` equals the read end and whose `generation` is in
`[state["switches"], len(periods.boundaries)]`; while held, `consumed` and the
saved privacy state stay before the reply while `held` reflects the working
state through the read end, so a running call shows once it finishes. Each
visible `GENERIC` record with an integer `step_index` in `[P + 1, P + N]` whose
slot `step_index - P - 1` is still empty attaches to that call in call order
(`_result` marks failure when `status` is `ERROR` or `FAILED`, `error` is a
non-empty string, or `exit_code` is a non-zero `int`, appending
`[error] tool reported failure` and setting `extra.tool_result_is_error = True`
alongside `status`, `error` and `exit_code`; `status == "CANCELED"` marks the
reply aborted). Unanswered calls when a held reply closes get
`[no output recorded]` with `extra.tool_result_missing = True`; private results
are dropped without attaching, and any unmatched `GENERIC` record stays a
separate system step. Its prompt and session
token totals include reported cached input. Stop flushes but
does not end the run. A canceled reply appears after the next prompt finishes; closing
Antigravity right after canceling leaves that reply unsent. Without a named run, a new
lead conversation starts a new run.
Antigravity hooks keep `SE_WORKFLOW_` variables by the same caller check as Codex. `status` still
reads `SE_WORKFLOW_ID`, `SE_WORKFLOW_SEAT` and `SE_WORKFLOW_LANE`. `done` reads that ID, `SE_WORKFLOW_RUN` and `SE_WORKFLOW_LANE`.
Installed hook commands keep the Python, `se` package and user package folder used
by connect; `Stop` adds `--capture-pos` (leaving `PostInvocation` and `PostToolUse`
plain) and reconnecting updates or upgrades existing commands in place.
Antigravity runs hooks from `~/.gemini/config/hooks.json` with the hook process in
`~/.gemini/config` and passes the workspace path in `event["cwd"]`; `ANTIGRAVITY` and
`POS_CAPTURE["antigravity"]` set `cwd_key = "cwd"`, so `_entry.py`, `upload()` and
`_enqueue()` all resolve the project from `event["cwd"]` via `hook_cwd()` with no
fallback to `Path.cwd()` (an event missing a usable absolute `"cwd"` captures nothing
and sends nothing; Claude Code, Codex, Pi and Grok leave `cwd_key` unset and use
`Path.cwd()`).
A switch while work is open holds that session until its own idle Stop, even
when the Stop arrives while tracing is off. On `Stop` with `fullyIdle` set to `true`,
`_entry.py` reads the hook payload from stdin, resolves `event["cwd"]`, measures the
confined transcript byte size via `POS_CAPTURE["antigravity"]`, reads that project's
current switch count and reset time via `Settings.read_home("antigravity", cli_settings_home("antigravity")).boundaries(project)`
(or `state.off_boundaries(project)` when `settings_home` is unset, avoiding heavy imports), and
pipes the payload with `--pos <n>`, `--generation <k>`, and (when a reset boundary is active) `--reset <t>` before detaching
`ge_cli._workflow_upload`; non-idle Stops, unusable `"cwd"` values, missing files and
refused links pass neither flag, and `_antigravity_accept_hook` adds `"idle_boundary"`
only when `idle` is `True`. The worker applies `--pos` to `"idle_boundary"` and
`--generation` (falling back to `len(periods.boundaries)` when omitted, or `0` if `--reset`
no longer matches `state.reset_time(periods)` after a later settings edit) before both
off-period recording and enqueuing, so each idle Stop keeps the boundary and switch
generation from when the hook ran and clears only work whose record started before that
boundary; a delayed Stop behind already-read work is ignored. During `_take_wakes()`'s
1-second coalesce wait, `ANTIGRAVITY.peek_wake` also observes any newly landed idle Stop
wakes (without unlinking them) so an earlier `PostInvocation` flush does not read past a
queued prompt before that turn's Stop boundary is applied. The worker
saves the privacy state, pending idle stops and effective idle history (every
hold-releasing stop plus the latest non-clearing stop per switch generation)
with the byte cursor, and saves off-period idle wakes without transcript text or
a network request. When a receipt sits behind `base_step`, rewind restores the
retained idle history and resets privacy and carried state to offset zero;
history repair discards old session state and old-generation idle stops before
transferring new idle wakes. A whole-second timestamp that overlaps a switch is
private; a fractional timestamp is treated as an instant.

For Pi, `connect --cli pi` writes one extension file under Pi's own `extensions`
folder, leaving other extensions and its settings alone. The extension runs the
hook command connect wrote, keeping the Python, `se` package and user package
folder used by connect, detached with only the event, session id and session file;
`turn_end` reads the completed turn. The worker reads only the named session file
under `$PI_CODING_AGENT_SESSION_DIR` or the agent folder's `sessions`, never
through a link. A clone or fork header names its parent file, and records dated
before that header are copied parent history and are skipped. `session_shutdown`
ends the run, a resume or `--continue` reopens it, and Pi has no built-in
sub-agent event. Pi uses the same turn rule: `carried.turns` holds the prompt times
as of the last consumed byte, and `carried.unopened` marks a log read from its
start with no prompt yet. A user message opens a turn at its `message.timestamp`
when present, else its record time; with switch history a record with no usable time
is never sent. A queued prompt or reply whose `message.timestamp` and outer record
sit in different periods is skipped with its turn. Pi usage is
sent in the metric names the server prices, with reasoning tokens under
`extra.reasoning_tokens` (already inside `output`), the one-hour cache-write
subset under `extra.cache_creation`, and positive finite `usage.cost.total`
under `metrics.cost_usd` (leaving zero or missing costs to server estimation).

For Grok terminal 2.0.25, `se workflow connect <workflow> --cli grok` merges nine hooks into
`~/.grok/hooks/standardenvs.json` (or `$GROK_HOME/hooks/standardenvs.json`) without
modifying other hook files. Installed hooks keep the Python, `se` package and user
package folder that `connect` ran with (`hook_command("grok")`), and reconnecting
updates existing entries in place via `is_hook_command(command, "grok")` (stripping a
trailing `--wait` or `--capture-pos` where installed before matching).
`UserPromptSubmit`, `Stop`, `StopCancelled` and `StopFailure` add `--capture-pos`.
For those events `_entry.py` reads the hook
payload from stdin, measures the confined transcript byte size via `POS_CAPTURE`
before detaching (0 when the file is absent), and pipes the payload with `--pos <n>`
to `ge_cli._workflow_upload` (which applies `--pos` to the wake key named by
`POS_CAPTURE[cli]["wake_key"]`, defaulting to `"pos"`). Every other in-turn hook inherits `stdin=None` and detaches at once;
`SessionEnd` adds `--wait` (bounded by `timeout: 10`; exit can wait up to 10 seconds
when the server does not answer) because Grok's daemon reaps subreaper descendants as
soon as `SessionEnd` exits. Each Grok terminal runs its own
per-PID agent-host process, so Grok is not in `SHARED_SERVERS`, hooks inherit their
terminal's `SE_WORKFLOW_` variables, and folder trust is required before hooks run.
Grok's transcript under `agent-host/projects/<project>/agent-transcripts/<session>/<session>.jsonl`
holds prompts, assistant text and tool calls without tool results, timestamps, model
names or token counts, and rewrites the trailing assistant record in place. The model
and tokens come from `agent-host/sessions/<session>/usage.json`, which Grok writes
before a turn's `Stop` hook, one entry per finished turn under the prompt's id.
`_grok_count` adds the turns not counted before to a piece's `total_tokens`, and keeps
their ids as `counted` in `carried`, so a run cut from a session starts at zero and a
batch sent again gives its first total. A fork's file opens with its parent's turns,
which are skipped, and after a tracing switch only a turn whose text can be sent
counts. The file counts turns, not steps, so Grok sessions show no estimated cost.
The `grok` row masks each `PostToolUse` /
`PostToolUseFailure` result with `credential_materials` (including env vars ending in
KEY, SECRET, TOKEN or PASSWORD) before writing it privately (mode `0600`) under the
session's state folder. It masks the same inline, saved and login keys as the uploader.
It joins the result by `toolUseId` once a later record follows (with all
calls answered) or at `Stop` (`end_turn`), `StopCancelled`, `StopFailure` or
`SessionEnd` (without letting a prior turn's `Stop` finalize a trailing open turn
whose `stop_ts` is unset), deletes result files once the byte cursor advances past their confirmed or
dropped bytes (keeping turn entries on the session row and storing `last_user_pos`
and the last `user_run` `[start, end, count]` across its replies inside `carried` so
cursor and marks save atomically in `_advance`, `pending`, and `reset_position`, and
deleting unjoined results on `SessionEnd` only when no batch is
pending), and excludes turns in or crossing off periods using one `[pos, prompt_ts, stop_ts]`
entry per `UserPromptSubmit` (plus its `promptId` if present). `Stop` closes the latest
earlier open entry. Before any switch, a textless submit can hold a queued reply open.
After a switch it cannot identify a prompt. The reader rechecks switches after reading
the file and holds an unmarked trailing prompt until its hook, another turn or session
end. A session that ends while
tracing is off, or is killed before confirmation, keeps its masked results on disk
until resumed with tracing on. Sub-agents were not observed
and are not tracked.

After early cancellation or `/rewind`, the reader checks the last saved prompt's
digest through its replies and walks back on mismatch. It rebuilds the cursor and
adjacent user count at the first changed prompt. An empty batch recovers the
acknowledged prefix of a changed pending batch. Older rows gain digests on read.
Submit fingerprints cover the whole user text and the text after the first
`<user_query>`, minus one framing newline at each end. A closing tag must start
a line and end the record or precede a new line opening a different tag.
If a held line disappears or the file shrinks back to or before an unmatched
submit, its mark expires. A cut position and fingerprint only detect a resubmit.
After a switch, shell commands (`!`) lack a submit hook and stay private. A mark
at the file end waits for another record, Stop or session end. The reader drops
unmatched marks stopped before a switch. It also drops a stopped mark if its
Stop size no longer ends a line in the read window or a textless submit after
Stop falls before that size or at or before the prompt start. A switch after a
Stop with no size or reply bytes blocks new replies unless one was already sent.
A private repeat can look like a late read if the prompt is identical, its hook
never arrived, no read saw the cut and a line still ends at the old Stop size.
Under those same conditions, typing a closing tag on its own line followed by
another opening tag can make a matching prefix expose the private suffix and reply.

The worker resolves the configured Claude home and accepts paths under
either spelling. It refuses links below that root. When an enabled hook using a saved key
finds no saved login it records an error asking the user to run `se auth`.
`status` displays that saved error separately from the current login address.

The session also reports a 401 or 403 answer to a batch or an end (STA-1275). `Destination.post`
writes the status to `workflows/notices/<digest of CLI and session>.pending` unless that session's
`.shown` file already holds it, and a 200 or a 409 (a batch's position, sent only once the key is
taken) removes both files. The file is named for the session the sender posts under, which for a
Claude Code or Codex sub-agent is the lead's; a Grok hook names its own session, and the adapter
links it to no lead. Each hook of a CLI with a row in `_entry.NOTICE_ROWS` lists the folder, and
reads the event for this only when some `.pending` file is there. At that session's own prompt or
turn end (Pi: turn end) it renames the file to `.shown` and, if the status differs from the one
shown before, prints `{"systemMessage": ...}` with fixed words: no key, address or server text.
Antigravity has no row, and `se workflow push` writes no marker.

The uploader masks known credential shapes and uses the same login key,
provider environment values, other environment secrets and nested tokens as
`se traces push` (`credential_materials`), plus the saved workflow key and the CLI file's key.
Other secrets are
the values of variables whose names end in KEY, SECRET, TOKEN or PASSWORD, in any case.
It skips exact matches shorter than eight characters or with fewer than five distinct
characters, and may miss a value that a tool has re-encoded, for example as base64.
Manual push still refuses such a login or provider key, and skips the rest.
A session token total includes only usage the log reports; replies without usage add no tokens.
The uploader saves each session's byte position, token count, batch and
step numbers under the user's workflow config. It retries interrupted
requests on the next hook, using the saved byte boundary. A 200 or 409
sets the counters from the receipt. A 413 splits a batch between steps.
If a single step is too large, status shows its ID and byte size and the
cursor stays behind that step. A 413 that cannot split or a 422 leaves
the error on that session and lets other sessions and end requests proceed.
A failed request stops the group and preserves the stop and end events. At
session end, or on Antigravity's idle Stop, a transport failure (other than a
malformed URL), 408, 429 or 5xx retries up to seven times after 1, 2, 4, 8,
16, 32 and 64 seconds (127 seconds total), releasing the send lock between
attempts and allowing one retry worker per lead. With `wait=True` (Grok), a
retry whose delay would end more than 8.5 seconds after the worker began
queueing the event is not started. That limit never cuts a request: Grok's
10-second hook timeout can, and the saved batch and end then wait for the
next hook.
Each retry reloads settings and stops when the workflow changes, tracing is
off, or a non-idle lead is no longer ending and has no saved end; permanent
4xx refusals and mid-session hooks make one attempt.

`Stop` and `SubagentStop` record the end of the file as read after the wait.
An incomplete turn keeps its stop until the cursor reaches that position.
Later hooks can send the missing result without treating a newer turn as
stopped. `SessionEnd` flushes remaining turns before ending the implicit run
or just its sessions when `SE_WORKFLOW_RUN` names a shared run (unless `done`
already ended it). Each CLI session keeps one lead routing record (`leads/`)
sharing its Run 1 wake/lock/state folder (`sessions/<key>/`, `Session.state_dir`,
so Run 2 shares Antigravity off-idle wakes and Grok `results/` and `send` lock).
After `done`, closing-turn bytes flush to the ended run as late batches without
`reopen`. Saved ends survive a cut. Both `done` and the sender count a positive
`last_batch` from any session in the same project, workflow, lane and run.
The sender then retries `/end` without running `on_ended`, so leftover Grok
results clear at CLI session end. A permanent 401/403/413/422 on that end or
on the current lead before its run has a batch clears the saved end.
After `done` on an unnamed run,
each flush scans complete records for the first prompt starting at or beyond
the saved end of the lead transcript, measured across its files. If no position
was available it uses the first prompt at or after `done_at`.
Group reads and retries stop at that checked byte position
even before the prompt hook arrives. For the run boundary, an undated Grok
prompt waits for its hook or takes the time of the next dated prompt in
the unread records. The next run starts once the uploader sees the prompt and a
`new_work_events` wake at or after `done_at` (any wake for Antigravity and Pi).
`WorkflowCli.prompt_time` counts a top-level image without text in a Claude Code
or Pi user record, and an `input_image` in a Codex user record. It identifies
prompts, including Claude slash commands,
skipping `tool_result`, `isMeta`, `isCompactSummary`,
`isVisibleInTranscriptOnly`, local-command/bash output, `[Request interrupted
by user`, `<task-notification>`, and Codex injected context/notification blocks; Antigravity `USER_INPUT`; Pi `message`/`user` after
any `parentSession` fork cutoff. Grok matches a user record to a saved turn
position or uses the latest prompt wake since the cut when no position matches.
A missing path does not borrow a position from a previous file.
The new run (`<session>-2`, …) starts at `start_offset` (batch 1, step 1, 0 tokens),
carrying session state (`carried`, `saved`, `antigravity_idle`, `reset`, `interval`,
`fork_cutoff`, Grok turns with their marks and stop positions). Antigravity passes
`tail=False` at a mid-file cut.
The lead record keeps each closed run, the time of the prompt that opened the
next one and each child's first sighting, even after session end. The sender
keeps child files and pending stops through the cut. It uses the lead's
sequence number to find a child's checkpoint and
resume at the saved byte, even after the lead ends. Across a cut, a child
without a checkpoint follows its parent. For a direct child the first timestamp
in its log selects the run, with first sighting breaking a tie. An undated child
waits until session end. The sender then uses the first hook time if recorded,
otherwise the run open at first sighting, including an unlinked Claude file.
Without an observation it uses the current run.
After `/clear`, a new session starts a new run.
`SessionStart` with source `resume` (or a prompt after a plain close) requests
reopening only when `done` is false; after `done`, resuming stays closed until the
next prompt starts a new run (or, for `SE_WORKFLOW_RUN`, keeps sending late batches
without `reopen`). A session that first joins a named run after its `done` does the
same: `_load_meta` starts its lead record as done when a lead of that project, workflow,
lane and run already is (`ended_named_run`). Ending on the page sets no local flag.

A forked Claude Code or Grok session has its own id and a log that opens with a copy
of the parent's turns. The uploader finds where the copy ends once, before the reader
runs, and saves that byte as `copy_end` with the cursor there. Step numbers and tokens
cover only the fork's own turns, and a replay from the start goes back to `copy_end`
(or, in a run cut after it, to that run's `start_offset`).
The parent's turns stay out whether or not `se` ever sent the parent session.

- Claude Code (`_claude_copy_end`): copied lines keep their dates, so the copy ends at
  the first line dated at or after the fork's start. `launch_hook` takes that time before it detaches and passes it as
  `--at=<time>`; only a `SessionStart` with source `fork` saves it, as `fork_at`. While
  the log holds only copied lines, nothing is sent. The copied turns' dates stay in
  `carried`, so a summary the fork writes after a switch is still held back when it can
  repeat the parent's private work. If that hook never came, came from
  an `se` that passes no time, or its time is damaged or in the future, the whole log
  is sent, the parent's turns included.
- Grok (`_grok_copy_end`): `agent-host/sessions/<session>/grok-fork` names the parent.
  The copy is the whole lines at the start that both logs share, up to the size recorded
  at the first prompt `se` saw. A fork made during a turn also holds the reply the
  parent was writing, which can differ from the parent's log; it is known by its tool
  call ids. The fork waits for that prompt or its end. If the mark
  or the parent's log is missing or unreadable, the whole log is sent.

A resume is not a fork and sends what it did before. State is kept per run and lane, so
a Claude Code fork resumed under another run name or lane sends its whole log there.
Pi's reader skips its fork's copy, and Codex's reader the parent history a sub-agent's
log can open with, as above. A forked session copied nothing into its log in Codex
0.179.0 and Antigravity 1.6.3; Codex's older, non-paginated logs were not checked.

Blank run and lane values count as unset. `SE_WORKFLOW_LANE` selects
the lane for both writes and ends, ahead of a lane saved by `connect --lane`, and
`SE_WORKFLOW_SEAT` labels the session.

## Routes and access

Every signed-in user can create folders and read and upload to their own folders.
Contributors and lab accounts can also read folders shared with them. Admins and
devs get 404 for another user's folder, even with a grant from before a role
change. This keeps other users' private traces out of operator access (STA-1136). The one
exception is what was [collected of refinement jobs](#refinements-sessions-collected-for-the-admins),
which every admin reads and nobody owns.
`_listed` checks the folder list, folder details, groups and lane displays
on each read. `_opened` checks a run, its sessions and the subscription, which are asked for by
the folder's id; it alone lets an admin into the collection. The REST routes return 404 for both missing and denied IDs.
The stream checks `trace_folder` access when the subscription opens.
Only the owner can rename or delete a folder, grant or revoke a share, upload
a group or delete one. The owner reads its sharees with `GET /trace-folders/{id}/
shares`, which returns each account's `user_id`, `email` and `display_name`; any
other caller gets the same 404 as the other owner-only routes. Sharing takes a
`user_id` or an exact email on `POST /trace-folders/{id}/shares` and answers an
empty 204. The email path uses the lookup benchmark sharing uses, in
`services/share_accounts.py` ([ADR-0038](../adrs/adr-0038-share-suggestions-from-organization.md)):
trimmed and case-insensitive, it needs one active account that is not the owner's.
A missing, deleted or duplicate email and the owner's own answer 422. An admin's or
dev's account, by either, and the owner's own `user_id` answer 409. A `user_id` that
names no account answers 204 and creates no grant.

`GET /trace-folders/{id}` also carries `refinement` (STA-1419,
[ADR-0088](../adrs/adr-0088-workflow-repository-link.md)). It is null while
`GE_API_REFINEMENT_SERVICE_URL` is empty. Otherwise its `repository` is null or the
linked repository's name, the folder (empty for the whole repository), when it was
linked and, for the owner only, `source_id`. Its `lane_repositories` maps explicitly
linked lanes to the same fields. `repository_links` has the same two fields whether or not
the setting is empty (STA-1775). The owner sets the link with
`PUT /workflows/{id}/repository` and removes it with `DELETE` on the same path. Both
take an optional `?lane=<name>`. Omitted or empty selects the workflow-wide link. Both
answer 404 to everyone else, and work while the setting is empty. `PUT` takes only a
repository the caller connected, and an admin gets no exception. It locks the
workflow, then the source `FOR KEY SHARE`, so a source being removed at that moment is
not found. `workflow_repositories` keeps one row per workflow and cascades from both
`trace_folders` and `repo_sources`.

`workflow_lane_repositories` keeps explicit per-lane links `(workflow_id, lane)`
(STA-1635, [ADR-0088](../adrs/adr-0088-workflow-repository-link.md)) with `lane <> ''`,
the same `folder_inside_repository` check, and cascades from both `trace_folders` and
`repo_sources`, leaving `workflow_repositories` unchanged through rollout.
`link_workflow_repository` and `unlink_workflow_repository` change the workflow
link for an empty lane or the named override after `clean_lane` validates it.
`linked_repository` and `read_lane_repository` use `repository_target` (STA-1930).
An override wins. An absent, cleared or cascade-deleted override leaves the lane
using the workflow link if present. Clearing that default leaves overrides intact.
`read_workflow_lane_repositories` lists explicit overrides. Readers other than
the owner get a null `source_id`. Existing `RefinementRound` pins stay independent.

`workflow_databases` keeps a workflow's team database (STA-1431,
[ADR-0092](../adrs/adr-0092-refinement-job-admission.md)): one row for the workflow, whose
`lane` is empty, and one for each lane that has its own. Each row references a vault
entry that holds the password or, for a passwordless Tailscale login, an empty string
(STA-1854). The owner can read, save and remove these connections via
`/refinement/workflows/{id}/database`, and list all connections across workflows they own
via `GET /refinement/databases` (for `Settings → Databases`, STA-1778, owner-only with
active owned Tailscale key labels and no passwords, excluding shared and other users'
workflows even for admins), even while the refinement service is unconfigured;
shared readers of a workflow see only whether a connection exists. `close_trace_folder` deletes these rows
when the workflow is deleted, 30 days before its other rows, and hands their passwords to the cleanup.

POST on the database route copies an exact owned source row to another scope
(STA-1909). Both phases lock the distinct folders in UUID order. The session
closes for vault reads and the login check. Under the secret registry lock the app
checks the source again and compares the destination's save time and vault
reference (or absence) with the first read. On a match it writes a new password
reference and queues any previous destination reference for cleanup.
The destination folder announces the change.

`workflow_staged_settings` keeps the Loop settings an owner saves while the refinement service
has no address (STA-1775, [ADR-0110](../adrs/adr-0110-staged-loop-settings.md)): one row for each
setting of the workflow, whose `lane` is empty, or of a lane. The owner reads them with
`GET /refinement/workflows/{id}/staged-settings`, `?lane=` adding one lane's, and saves one with
`PUT .../staged-settings/{name}`. Empty text or null deletes the row. Anyone else gets 404, an API
key gets 403 on the save, and a lane being deleted 409. A save queues `refinement:<id>`. With an
address a value gets 409 and only clearing works. `POST .../staged-settings/handoff`, and each of the
owner's presses that saves a setting or can start work, then call `hand_over`. It claims the rows for
10 minutes (`claim_id`, `claim_until`), sends them to the service's `POST settings/{name}` in order
with no database connection held, and deletes each one it takes. A refused one stays with its
`reason`, is listed for the owner in the settings read's `staged_left`, and makes a press that can
start work, other than a save, answer 422 with the service's sentence. When one gets no answer the
request answers 503, and it and the rows after it stay. The owner's own save of a refused one deletes
the old row, unless the service refuses that save. During a claim another handoff, a save and a press
that can start work answer 409. Any other press, such as turning a lane off, sends no staged setting,
and no `GET` does. Each handoff that had rows queues `refinement:<id>` once at its end.

The app passes on what the refinement service knows (STA-1380,
[ADR-0086](../adrs/adr-0086-refinement-service.md)) through two routes of its own:
`GET /refinement/workflows` for every workflow the caller may read and
`GET /refinement/workflows/{id}` for one (which also attaches `run_name` to rounds and master
`sources` via `_with_run_names` in one batched lookup with deduplicated folders, keeping raw
`lane` and `run` folders intact). `_read_access` decides first, so a workflow the
caller can't read answers 404 and the service is never asked. Each call carries a signed
claim with the caller, the owner and the workflows; only the owner's says they may act. The
list makes one call for each owner and each 200 of their workflows, one after another, and
answers with the service's documents as they came. If the service fails, is slow or refuses
anything, both answer 503 with one sentence, and the reason goes to the log; the list makes
no further call. They answer 404 while `GE_API_REFINEMENT_SERVICE_URL` is empty. The
settings and the key are in [the runbook](../runbooks/refinement-service.md).

`GET /refinement/status` requires an authenticated caller and returns `configured` from
whether the app has a service URL; it does not check service reachability. Refinements, Evals,
Eval planner and the Eval library read this first: false shows `Refinement is not switched on yet.` without mounting
their lists or live subscriptions. A status refusal with 401 or 403 shows an access message;
other status errors offer Retry. The page keeps the last answer (on, off or refused) while it
reads the status again and when that read fails, so a loaded list and its live subscription stay
mounted under the alert until an answer of off or a refusal. Until a first answer it shows loading or the error.
A configured service's list failure, including 404 or 503, remains an error rather than an
off-state message.

`GET /refinement/refinements` (STA-1641) uses the same owner batches and makes one
`GET /v1/refinements` call per batch. The workflow query uses current ownership and
shares for ordinary readers and current ownership alone for admins and devs. The
service returns the cards and associated records for that claim. Actions are empty for
shared readers, and the service leaves out saved draft goals, form times and agent
session IDs and CLIs in shared cards. The app returns the documents as received. With no readable
workflows it returns an empty array without calling the service. If any batch fails,
it returns 503 for the whole read. The route answers 404 when the service URL is empty.

Hub → Refinements (STA-1651) joins card text and builds within each signed
document. Every build must match the card's workflow. The page preserves the supplied
build order and selected round, interleaves cards by the service's descending
timestamp strings, and preserves input order for ties. Cards with no work run are
identified by workflow and session. Only when the current list has no error and at least
one visible card does the header show `counted(visible.length, "refinement")` followed by
`, newest first.` (STA-1726); loading, stale, empty and failed states omit it. The page
shows only titles and goals the service supplies, labels a non-empty goal with `Goal:`,
and shows supplied form times and agent sessions to workflow owners. Each card shows
`counted(card.rounds.length, "plan")` above its `<ol aria-label="Plans">` links.
Plan links use the card's workflow and the named round, and pass `from=refinements`
through `workflowRoundHref` (`REFINEMENTS_PLAN_SOURCE`) with `prefetch={false}` (STA-1672).
Separate messages cover denied
reads, an unconfigured service, and a successful empty list. Other failures replace
the cards with a Retry button.
The list follows one viewer-scoped refinement notice. Delivery uses the same listed-workflow
access check as the signed read, including when a share ends before a notice is delivered.

`GET /refinement/workflows/{workflow_id}/refinement-logs` (STA-1944) takes the
workflow owner's browser session and exactly one of `round_id`, `request_id`, or
both `lane` and `run` (the run folder). It sends an acting claim for that workflow.
The no-store response carries `format` and `refinement_logs`, with up to 20 stored
progress lines, up to 30 redacted activity lines from failed phases, and Batch state
timestamps when available. The service limits line text to 240 characters.
API keys and upstream `owner_only` refusals get 403. A missing or inaccessible workflow,
missing logs, or an unconfigured service gets 404. Lane removal can also hide logs
selected by lane or round ([ADR-0108](../adrs/adr-0108-workflow-lane-deletion.md)).
Invalid selectors get 422. Upstream 404 and 422 must carry `not_found` and `bad_request`,
respectively. A successful response must use format 1, with typed progress and activity
lists and typed Batch details when present. Added fields pass through. Malformed
successes and other service failures get 503.

One person's evals are read the same way, with a claim that names them and no workflow (STA-1394).
An ended map-only eval or a failed eval reads its map. A null map draws no map. When the
service includes an outlook, the page shows any missing setup, the trial status and time limit,
and the reason if given (STA-1866). Older maps without an outlook remain readable.
On a completed map-only eval (`mapOnly` and `status === "done"`), once its saved map loads,
`eval-map.tsx` reads `GET /refinement/evals/{eval_id}/build-form` under the eval's query prefix
and links `Build from this map` to `/tasks/workflows/{workflowId}/rounds/{roundId}/eval?map={evalId}`
when `actions` offers `start`, shows a `refused` summary in `text-warn` without a link, hides
404 responses silently, and offers non-blocking Retry on other errors (STA-1886).
On the list and detail pages (STA-1858), the client retains optional `builder.cli`, `round`,
task `previous`, trial `steps`, `model`, seat `cli`/`model`, and `criteria` from the same
read; `round` renders as plain text because eval records carry no `workflow_id`, and a task
with both `previous` and `retry_of` links to `#task-<previous>` on the earlier eval.
STA-1397 adds `GET /refinement/evals/{id}/reasons`, `.../tasks/{task}/files` (with `?path=` for
one file's text) and `.../target`, the repository a task would go to and whether it is public.
`POST /refinement/evals/{id}/tasks/{task}/decision` accepts, takes, drops or opens an
unscored setup pull request (`action: "setup"`, STA-1879) for a task, for a signed-in
browser alone, and then queues the person's `refinement_evals` notice.
Alongside the action, it forwards `repository` and a positive integer `repository_id`
when supplied. For Accept, Take (STA-1659) and Setup PR (STA-1879), the browser shows the
name, visibility and GitHub ID returned for the source lane or, for a master, the workflow.
It sends the displayed name and ID together. Each confirmation needs a fresh read. A later
success leaves the displayed target in place. A failed read, empty name or missing
or invalid ID (anything except a positive safe integer) leaves Retry and Back.
`refinement-client.ts` exposes the `setup` button only on `setup_draft` tasks.
Drop skips the lookup and sends the action alone.
On the eval page, only a completed Accept or Setup PR (state `made`) can show its direct
`pull_request` as current (labeled `Pull request` for Accept and `Setup pull request` for
Setup PR, with `Setup PR (unscored)` in `text-warn`). The page labels other links Earlier
pull request, with distinct `shared` links newest first, then any remaining direct link.
It accepts HTTPS URLs without embedded credentials through `safeHttpsUrl`.
`accept`, `take` and `setup` start a machine, so the app puts no time limit on the service's answer.

For Retry team build (STA-1895), the detail page asks for a retry form on a failed
or cancelled team build that was not map-only. The service checks the result
and saved inputs. The app reads the parent round under the matching owner claim.
An open removal of the round's lane or a source lane hides the form and blocks a start.
The signed-in owner's POST rechecks ownership and sends the service the request
UUID and supplied numeric limits. Omission retains a limit and null resets it.
The form reads sign-ins and keys for the parent workflow and lane. The owner
can choose one for each fixed role. An unavailable pick or an unusable default
without a replacement blocks submission. The app reserves the explicit choices
under the workflow and request UUID before dispatch. Changing the reserved set
returns 409 ([ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 16).

Opening the retry form does not write a retry draft. Editing a limit or a
credential gives the draft a new UUID, so edits in a copied tab start a separate
request. The tab saves edits and the submitted UUID, limits and picks per viewer
and parent when tab storage works.
If storage fails, the open form keeps the submission but a reload can lose it.
After a lost response, **Recover retry**
resends those inputs unchanged even when the form refuses new builds.
A failed recovery keeps the submission. Success clears it and renews the UUID.
When the form offers a build, **Start over** copies the settings to an editable
draft with a fresh UUID. Submitting that draft can start another paid build.

`GET /refinement/eval-library` and `GET /refinement/eval-library/{task_id}` (STA-1871)
forward the service's owner-only Eval library reads with a claim naming the caller as
owner and no workflow. The list accepts optional `before`, `limit` (1–500), `q`, `project`,
`workflow`, `status`, `published` and `files`; it forwards only supplied filters so the
service keeps its own default page size, and returns `library_tasks`, `library_projects`,
`total` and `next`. `status` allows `gated`, `held`, `not_gated`, `no_gate` and
`setup_draft`; `published` allows `published`, `with_pr` and `unpublished`; `files` allows
`available`, `still_running` and `files_lost`. Text filters must be non-empty and contain no
NUL. The detail returns one `library_tasks` entry with `evals`, `tasks`, `gates` and
`library_files`; another owner's task reads as missing. A malformed `before` or `task_id`
answers 404 `Eval not found` before calling the service. Invalid filters answer 422,
an unconfigured service answers 404, and an unreachable or erroring service answers 503
with the same sentence as the other refinement reads.

**Saved Eval library artifacts** ([ADR-0132](../adrs/adr-0132-eval-library-artifacts.md)).
For every lane, `GET /refinement/eval-artifacts` signs the caller as owner with no
workflows. It forwards supplied `section`, `q`, `before`, positive `limit` and repeated
`include_sections` values. The service accepts up to 500 items per page and defaults
to 50. Send `next` back as `before` with the same filters. The section is `eval-plans`,
`edd`, `state-packs`, `eval-builds` or `state-items`. The service includes manual
fixtures and their count when you request `section=state-items` or opt in with
`include_sections=state-items`. The default omits the section from both fields.
Append `/{section}/{id}` to read the manifest.
The app checks IDs against `^[a-z0-9][a-z0-9._-]*$`. The service enforces the
96-character maximum. Append `/file` with `path` for a preview or
`/archive` for a streamed gzip tar. Both require the manifest's `revision` as 64
lowercase hexadecimal digits. A pack lists `files` and `scenario_files` separately. For `state-packs` the
manifest also carries `gym`, `project`, `save_id`, `captured_at`, `repo`
(`work_repo`, `base_ref`, `base_sha`, `issue_count`) and `privacy` (`tier`,
`sanitized`, `redacted`, `contains_db_dump`, `excluded_count`).

Without a service address these routes return 404. With one, an anonymous request
gets 401. Missing and foreign artifacts both give 404. A changed revision or
unavailable artifact gives 409, invalid selectors give 422 and a service outage
before streaming gives 503. Discard a download that breaks off.

With refinement configured, `POST /refinement/eval-artifacts/state-packs/{pack_id}/save`
accepts a session or a personal API key for a contributor, dev or admin.
Workflow keys get 403. The app signs the caller as acting owner with no
workflows. Send a query UUID `request_id` and a raw `application/gzip` tar.
The bridge and API stop uploads over 16 MiB with 413. Invalid IDs, UUIDs or
media types give 422. Retry with the same UUID and bytes after a lost response.

Direct State Pack uploads use the same sign-in, API key and owner rules.
Send `POST /refinement/eval-artifacts/state-packs/{pack_id}/uploads?request_id=<UUID>`
with the original UTF-8 `state-pack.json` as `application/json`. The bridge and
API read at most 1 MiB of control JSON. The service checks the original bytes,
including duplicate keys, and returns the upload ID, expiry, revision and
needed digest and size pairs, or a saved receipt on replay.

For each needed digest, send `{sha256}` to
`POST .../uploads/{upload_id}/target?request_id=<UUID>`. The response uses
`Cache-Control: no-store` and carries the signed URL, method and required headers.
PUT the file straight to the returned Cloud Storage URL. Then send `{request_id}`
to `POST .../uploads/{upload_id}/finalize` for a revision-pinned receipt, or
to `POST .../uploads/{upload_id}/cancel` to stop. Use canonical lowercase
hyphenated UUIDs and reuse both IDs after a lost reply.

Look in `detail` for `request_conflict`, `artifact_conflict`, `artifact_unavailable`,
`artifact_in_use` or `upload_expired` on 409. OpenAPI describes the string
and structured `detail` forms for the four controls. For `upload_incomplete`,
`detail.error` names the code and `detail.needed` lists the digest and size
pairs to retarget. Use a new request ID after expiry. Oversized JSON gets 413,
invalid input gets 422 and an unavailable service or signer gets 503. A newly
committed finalize sends an [eval notice](live-events.md) for the owner.
An ambiguous finalize also refreshes the library so the owner can see a commit
whose reply was lost. Receipt replays, open, target and cancel are quiet.

`POST /refinement/eval-artifacts/state-items/{item_id}/save` takes the same UUID
query, media type and 16 MiB compressed limit. It requires a signed-in browser
session and returns 403 to API keys. The app uses the acting owner claim and
streams to the service for archive and fixture validation. Use
`se eval ls --section state-items` to find the ID and
`se eval pull state-items <id> --revision <revision>` to verify its `artifact.json`
and files before publishing them locally. Confirmed deletion uses the normal
artifact delete API with the saved revision.

`se eval push state-packs <source_dir> [--id ID] [--json]` checks the manifest ID
against the folder name or supplied ID and requires `privacy.sanitized` to be
true. It verifies the files and SHA-256 digests in both tables, preserves
scenario executability in the tar and prints a pull command pinned to the
returned revision.

The CLI skips gzip when the files total over 32 MiB. Otherwise it uses
`/save` unless the padded tar exceeds 32 MiB or the gzip exceeds 16 MiB.
For [direct uploads](../adrs/adr-0136-direct-state-pack-uploads.md), it
hashes the files while copying them to a private temporary directory,
including files the service may reuse. It sends each requested digest
with an exact length to its signed staging path at `storage.googleapis.com`.
Each PUT uses a fresh client with the CLI proxy settings. A 403 refreshes
the target within the existing retry budget if its deadline has passed or
the storage error reports an expired request, signature or token.
After a lost PUT reply or a 412, finalize determines which files still need
uploading. The CLI retries a lost control request once with the same IDs and
checks the final receipt against the session revision. If both finalize replies
are lost, the CLI tries to cancel and accepts a saved receipt that matches
the pack and session revision. It removes the local copy on exit.

On every lane, the following POSTs under `/refinement/eval-artifacts` require
a browser session (API keys get 403). The app signs for the caller as acting
owner with no workflows. Send a UUID `request_id` and reuse it with the same
body to retry a lost response. Extra fields and duplicate aliases give 422.

- `/eval-plans/{plan_id}/save` takes the draft's nonnegative integer
  `expected_version`. Plan IDs match `^[a-z0-9][a-z0-9_-]*$`. Optional fields
  are `artifact_id`, `include_scaffold` (default true), `gym_id`, `world`
  (`captured` or `invented`) and `state_pack_id` (alias `state_pack`).
  Omit the pack to use the draft's link or send null to save without it.
- `/edd/{board_id}/save` takes an [EDD board ID](../adrs/adr-0133-hosted-edd-whiteboard.md)
  and returns 404 for an invalid ID. Optional fields are `artifact_id` (string or null),
  `include_scaffold` (boolean, default true) and `port_base` (integer from 1024 to
  64500 or null). The web client expects section `edd`, `id` and `revision` in the receipt.
- `/eval-builds/{task_id}/save` takes a task UUID and just the request ID.
- `/{section}/{id}/delete` takes `confirm` set to JSON true and the manifest's
  64 lowercase hexadecimal digits as `expected_version` (alias `revision`).

On 409, `detail` carries `error: newer_version`, an integer `version` and a safe
`summary` for a stale draft with a version number. Other conflicts give a
sentence or a code (`request_conflict`, `artifact_unavailable`, `artifact_in_use`,
`revision_changed`). An unreadable success gives 503 and still sends the
[owner's eval notice](live-events.md).

Inside `/tasks?section=eval-library`, `EvalLibrary` (`eval-library.tsx`, STA-2073) keeps
**Tasks** as the default view and adds a URL-synced **Saved artifacts** view
(`view=artifacts`, optional `artifactSection` and `artifact=<section>/<id>`) using two
buttons whose pressed state identifies the current view. The view is backed by
`EvalArtifacts` (`eval-artifacts.tsx`), `EvalStatePackUpload` (`eval-state-pack-upload.tsx`,
STA-2135), `state-pack-client.ts`, `state-pack-hash.worker.ts`, `EvalStateItemsUpload`
(`eval-state-items-upload.tsx`, STA-2132), `state-items-client.ts` and `refinement-client.ts`. Unfiltered and `All` list reads
opt in with `include_sections=state-items`; when a legacy server response omits `counts["state-items"]`,
the `All` pill renders **All (legacy)** and the **State items** pill omits a count rather than showing zero.
Section pills show counts when the unfiltered list has data. When a valid `artifactSection` filter is active,
`selectionForSection` drops a selected artifact from a different section when parsing the
URL (`parseLibraryUrl`) and clears it in both view state and URL updates (`updateNav`,
STA-2114); `All` and an invalid `artifactSection` keep the selected artifact.

On **All** and **State packs** (including empty lists), `EvalStatePackUpload` renders a
complete State Pack folder drop zone and `webkitdirectory` picker labelled **Browse & pull only**.
Drops capture `webkitGetAsEntry()` handles synchronously and drain all `readEntries` directory
batches before stripping only the single selected top-level folder segment. Local validation
refuses `.tar.gz`/`.tgz` archives, ambiguous roots, missing root `state-pack.json`, manifests over
1 MiB, invalid `schema_version` or pack IDs, `privacy.sanitized !== true`, missing required
`initial_state/` files (`board.json`, `history.pack`, `initial-state.json`, `shallow`), unsafe or
case-alias paths, undeclared extra files, missing declared files, inconsistent optional
`initial_state/manifest.json`, and conflicting duplicate-digest lengths. `hashFileStreaming`
streams each declared file one at a time via `File.stream()` through `state-pack-hash.worker.ts`
(using exact-pinned `@noble/hashes` incremental SHA-256 with inline fallback when `Worker` is
absent) and verifies byte counts and SHA-256 digests before displaying paths, sizes, sanitized
review, and **Upload state pack**. Uploads post raw `state-pack.json` bytes to
`/api/ge/refinement/eval-artifacts/state-packs/{pack_id}/uploads?request_id=<UUID>`, request
just-in-time signed PUT targets only for server-listed `needed` digests (never caching signed
URLs in React Query), validate exact `https://storage.googleapis.com` origin,
`/{bucket}/state-pack-uploads/{role}/{upload_id}/{sha256}` path shape, method, size, digest and
exact 3-header set (`Content-Type`, `x-goog-content-length-range`, `x-goog-if-generation-match`),
and send `File` bodies with `credentials: "omit"`, `redirect: "error"`, and
`referrerPolicy: "no-referrer"`. Targets refused with HTTP 400 or 403 refresh once on demand without refusing on local clock skew; 412 and lost PUT replies are
treated as ambiguous for `/finalize` verification; `409 upload_incomplete` retargets only missing
digests; `409 upload_expired` resets the session for **Start new upload**; `409 artifact_conflict`
offers **Open existing pack**; `422` staged verification failures cancel the session and require
a new UUID; transient or unreadable finalize replies retain `{requestId, uploadId, reusedDigests, uploadedDigests}` for **Retry upload**;
and **Cancel**, **Clear**, or replacing a failed folder aborts active work and sends best-effort `/cancel` (accepting a saved receipt
if commit won). Successful uploads invalidate owner saved-artifact queries, select
`{section: "state-packs", id}`, and show a copyable revision-pinned `se eval pull` command.

On **All** and **State items** (including empty lists), `EvalStateItemsUpload` renders a
drag-and-drop and multi-file upload panel labelled **Browse & pull only** (never runnable or
automatically sanitized). Dropped or chosen files are validated and hashed locally with Web Crypto
SHA-256 without uploading on drop: plain ASCII filenames under `items/`, UTF-8 `.json` (up to 1 MiB),
`.csv`/`.sql`/`.txt` (up to 2 MiB), no `.env*`, directories, path traversal, binary control bytes,
`#!` prefixes, invalid JSON, case-insensitive duplicates or `notes.txt` collisions. Saving requires
a valid item ID (`^[a-z0-9][a-z0-9._-]{0,95}$`), at least one staged file or optional `items/notes.txt`
body, and explicit **Reviewed locally for secrets** confirmation (which resets whenever staged files or
notes change). `buildStateItemsArchive` packages
`artifact.json` (`schema_version: 1`, `section: "state-items"`, `privacy: { redacted: true }`) and
non-executable (`0644`) `items/<leaf>` entries via `tar-gz.ts`, enforcing the 1,024 header, 32 MiB
expanded and 16 MiB compressed limits before `saveStateItems` posts `application/gzip` to
`/api/ge/refinement/eval-artifacts/state-items/{item_id}/save?request_id=<UUID>`. Transient or
unreadable failures retain the frozen `request_id` and archive bytes for **Retry save** until an input
changes; 409 conflicts offer **Open existing item** without implying overwrite; owner changes or
unmount abort in-flight uploads and clear staged inputs. Successful saves invalidate the owner's
saved artifact queries and select `{section: "state-items", id}` so the manifest view displays
**Browse & pull only**, **Redacted** (when set), **Manual upload** (when set), read-only file previews,
the revision-pinned `se eval pull` command and normal confirmed deletion. Manifest detail renders `files` and `scenario_files`
separately for `state-packs` with a copyable `se eval pull <section> <id> --revision <revision>`
command. A state pack also renders `EvalArtifactPackOverview`
(`eval-artifact-pack-overview.tsx`, STA-2090): Sanitized or Unsanitized when
`privacy.sanitized` is boolean, the privacy tier, Redacted and Contains database
dump when those flags are set, and a fixed **Browse & pull only** chip that does
not authorize running an eval. Contents counts `initial_state/` files, scenario
files and executable scenario entries, shows `repo.issue_count` when it is a
non-negative integer, and marks `initial_state/application.dump`,
`initial_state/prior-job.json` and `*.bundle` paths present or absent. Inline
previews render API-returned text or `binary`/`truncated`/`withheld`
states with **Reload manifest** when an initial preview returns 409 or 404. A failed
manifest reload leaves the preview as it was. A successful reload with the same revision
retries the selected preview.
The file lists and preview use the theme's panel fill. File lists keep a divider
under the heading and omit dividers between files.
A failed Show more request retries its page cursor. The pull command requires a matching
manifest section and ID and a 64-digit lowercase hexadecimal revision. It quotes each
selector as a shell argument.
`refinement_evals:<user_id>` refreshes the list and open manifest. The preview key includes
the selected file's revision and sits outside that refresh. If an explicit preview refetch
fails and leaves cached data, the preview stays visible with **Retry**.

On every lane, the owner artifact manifest offers **Delete** once the read validates
the selected section, ID and revision. The dialog displays a revision prefix and
pins the full revision and request UUID. **Keep** closes the dialog. **Retry delete**
resubmits the same request after a network failure, an unreadable success, a 408,
429 or 5xx response. Reopening the dialog on the still-open manifest keeps that
retry available with its original UUID and revision. A revision conflict offers
**Reload manifest** and requires fresh confirmation after that read succeeds. A failed reload keeps the conflict
visible. Other refusals keep the selected manifest and dialog open. A successful
delete evicts the manifest cache entry, invalidates the owner's saved lists and
counts, clears the matching URL selection and shows **Artifact deleted.** (STA-2100).
Selecting an artifact or changing the section or committed search clears the notice.
The save and delete controls accept one submission at a time.

In [Eval planner](../adrs/adr-0134-hosted-eval-planner.md), `refinement_evals:<user_id>`
refreshes the owner's plan list and the open plan. Catalog queries use separate keys.
A 401 or 403 on a draft read hides its cached content. A 503 keeps a loaded draft
visible with Retry. The receipt links to Saved artifacts with `artifactSection=eval-plans`
and the saved copy's ID in `artifact`.
Every tab uses that plan and its read state. Recorded sessions, in Scope & Situation,
reads the viewer's workflow list, filters it to owned workflows and refreshes that
list on `trace_folders:<user_id>`. A session selection stays local to its workflow;
Add session stages it for the selected draft's scope (STA-2118).
A newer draft leaves staged repository edits pending review in Sources (STA-2120).

`/tasks/eval-library/[taskId]` (STA-1893) reopens one owner library task by canonicalized
UUID via `fetchEvalLibraryTask` behind `RefinementAvailability`, keyed by viewer and task
UUID for owner-only isolation, and refreshes live on `refinement_evals:<user_id>`. Missing
or foreign UUIDs render `Task not found.`, 401/403 refusals hide loaded task data and render
an access refusal, and 503 reads offer Retry while preserving loaded data under a refresh
banner on stale failures.
The page renders task status, org/type/builder metadata, provenance (project, workflow/lane,
source round, refinements, `retry_of`, `from_map`, `variation_of`, `previous`, and map link
when `has_map`/`map_eval` is present), confirmed/unconfirmed publication history with
`safeHttpsUrl`-filtered PR links, gate rounds via `RoundLine` and `fetchEvalReasons`, and
original task files via `TaskFilesBrowser` (`eval-files.tsx`) with `All files`/`Tests`
filtering plus binary, >256 KB truncated, withheld, `still_running` and `files_lost` states.
On every lane, the owner's task page offers **Save to library** once the task loads.
**Retry save** reuses the request UUID after the same unconfirmed outcomes as deletion.
Other write refusals leave the task details open. On success the page invalidates the
owner's saved artifact queries and **Open saved artifact** opens the manifest with
`view=artifacts`, `artifactSection=eval-builds` and the returned ID as `artifact` (STA-2100).
On every lane, a loaded EDD board offers the same **Save to library** in a dialog with the
scaffold and port base options (STA-2109). **Retry save** repeats the kept body after the same
unconfirmed outcomes, until an option or the board's `updated_at` changes. Other refusals keep
the options, and a 404 also re-reads the board. On success the page puts the receipt on the
cached board and invalidates that board and the owner's saved artifact queries.
**Open saved artifact** uses `artifactSection=edd` and the ID in the board's `eval_artifact`.
When a confirmed publication receipt names an `evals/<name>` folder and repository ID (or
legacy repository name), `EvalLibraryFilesSection` (`eval-library-compare.tsx`, STA-1899)
adds lazy **Original**, **Current (Git)** and **Compare** views over `fetchCommittedEvalTree`
and `fetchCommittedEvalFile` (`repo-sources-client.ts`): Current (Git) reuses
`TaskFilesBrowser` pinned to `tree.revision`, Compare aligns original `p` against committed
`task/<p>` with presence chips before text loads. For a file on both sides, Compare checks
non-binary, non-truncated, non-withheld displayed text for exact equality (`Matches` or
`Modified`). Modified files show a unified line diff with up to three equal context lines
on each side of a change and counts for omitted lines. Compare keeps each LF with the
line it terminates. It shows `\ No newline at end of file` below an added or removed
line that lacks a final LF. The selectable text shows tabs as
`→`, carriage returns as `␍` and trailing spaces as `·` on removed, added and context lines.
Underlines distinguish these markers from literal symbols. If more than 2,000 lines remain
across both versions after trimming their shared prefix and suffix, Compare directs readers
to Original or Current (Git). Added and removed files keep their single-side notices
without a file read. Compare offers file-level Retry on read errors, and
**Reload current files** refreshes the default branch (409) and retries any errored
committed-file reads without mixing revisions.
Hub → Eval library (STA-1872) reads the list route through `refinement-client.ts` under
the shared refinement status check. It keeps one filtered query keyed by `userId` and its
filters, follows `liveSubject.refinementEvals(userId)`, and reads older pages with the `next`
cursor through `Show more`. It groups tasks by viewer-local date of `created_at`, falling back
to `updated_at` and else `Undated`, in API order; each task shows its status, project, org,
kind, publication/PR state and file availability, and links its name to
`/tasks/evals/<evalId>#task-<taskId>`. Search commits trimmed `q` on Enter or blur, the selects
send `status`, `published` and `files`, and project buttons send `project`. Initial failures
show Retry (503 uses the shared unavailable sentence); refresh and next-page failures keep
shown rows. Empty results say `No eval library tasks yet.` without filters and `No tasks match.`
with them. `tasks-eval-library` is the docs target, and the sidebar core section sits directly
after Evals.

`GET /refinement/evals/{eval_id}/resume-form` and `POST /refinement/evals/{eval_id}/resume`
(STA-1898) pass on the service's owner-only resume routes (`STA-1894`). Both name the caller's
own workflows, without shared ones, one claim's worth at a time until the service finds the
eval, and answer 404 `Eval not found` when no claim does. Both read the form first, then the
eval's round (`GET /v1/rounds/{round_id}`) for its workflow and lane, except a `POST` whose form
refuses:

| The form | The round | `GET` | `POST` |
| -- | -- | -- | -- |
| offers Resume | read | the document with `workflow_id`, `workflow_name` and `lane` beside `resume_form` | saves the picks, then asks the service |
| offers Resume | missing | 404 | 404 |
| offers Resume | cannot be read | 503 | 503 |
| offers Resume | its lane is being deleted | 404, so the page hides the panel | 409 `LANE_DELETING` |
| refuses | read | as in the first row | asks the service; the round is not read |
| refuses | missing or cannot be read | those three fields are null | the same |
| refuses | its lane is being deleted | 404 | the same |

`POST` requires a browser session and accepts
`{id, roles?, builder_timeout_minutes?, map_timeout_minutes?}` with `extra="forbid"`. `roles` maps
a role of the form to one of the owner's credentials; another role answers 422, and the CLI
comes from the form. The picks are kept under `id` before the service is asked, by the rules of
[ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 16, and a role without one
follows the usual order there. The service is sent only `id` and the limits it was given: `null`
clears a limit and an omitted one keeps its saved value. `resume` has no time limit of the app's
own (`_starts_work`) and emits the caller's `refinement_evals` notice.

The tab keeps the draft, the exact request sent and the started child for each viewer and eval,
and checks each saved field on reload. A damaged field falls back to its empty value; a draft
without a readable request ID starts afresh. Editing a pick or a limit gives the draft a new
request ID, and so does a refused first press. An edit also clears the refusal shown. A pick that
is no longer offered shows as Unavailable and blocks submission until the owner chooses again.
A request without an answer stays until it gets one or the user presses **Start over**, also
when repeating it is refused. A kept request or child shows even while the form cannot be read;
a 404 hides the panel. After a child has started, **Resume again** offers the form again with a
new request ID.

`GET /refinement/workflows/{id}/events` is a workflow's event log (STA-1421,
[ADR-0093](../adrs/adr-0093-workflow-run-ended-event.md)), for the same people and with the
same 404s. The app's `workflow_run_events` are the list: newest first by `at` and then by id,
50 to a page, and `next` is the id to pass as `before` for the page after. Each event has its
run, its `delivery` (`waiting`, `retrying`, `delivered` or `refused`, with a sentence and never
the code) and its `result`, which is what the service's record says came of it. The service is
asked once, for the records of the page's events. An event it has no record of has a null
`result`. So has one it refused: a record under that id would be of other facts.

- **Searches:** `run` is text in the run's lane or name, `from` and `to` are times, and
  `outcome` is what the row shows. `not_delivered` is the app's own answer, `refused` is either
  side's and the others are the service's. For those the app reads the service's own search on
  until the page is full or it has no more.
- **The service doesn't answer:** the rows still come, with `results` as `unavailable` in place
  of `ok`. A search for an outcome that only the service knows answers 503.
- **`before` is no event of this workflow:** 422.
- **Not in the list:** calls to the end route that were refused or repeated. `kind` is `event`
  on every row, so that they can come later as another kind.

Two routes press a button (STA-1393): `POST /refinement/workflows/{id}/switch` with a lane
and `on`, and `POST /refinement/workflows/{id}/settings/{name}` with a value and, for a
lane's own, the lane. Only a signed-in owner may: an API key, a workflow's own included,
answers 403, and anyone else 404. A 402, 409 or 422 of the service answers with its sentence, or
one of the app's own where that holds a path, a stack trace or nothing; anything else but
a 200 answers 503; where no claim could be made to call with, a press's 503 says that nothing
was sent. After the call the app tells the open pages: `refinement:<id>` and one
subject for each round the service's `X-Refinement-Changed` names, or the workflow's alone
when no answer came.

STA-1634 uses the trace ingest lane rule for both writes. It trims outer whitespace and
requires a printable, nonempty lane of at most 255 UTF-8 bytes after trimming. A lane
cannot be `.` or `..` or contain `/` or `\`. Internal spaces and literal percent sequences
stay as sent. Omit `lane` or send JSON `null` to save at workflow scope. The switch requires
a named lane. The settings path takes one segment of lowercase ASCII letters, digits or
underscores, and the service decides whether the setting exists.

Under the same owner and service rules, `POST /refinement/workflows/{id}/models`
(STA-1631) adds to or removes from the owner's model list across their workflows.
The body takes `cli` and `model` as strict NUL-free text, `efforts` as a list of
that text (default `[]`), and `remove` as a boolean (default `false`). It rejects
extra fields. The service validates the values, stores the catalog and returns the
requested workflow's settings. The app sends its `refinement:<id>` notice with
the owner-only `refinement_models:<user>` on success or when the write may have
been saved. The owner's settings queries across their workflows and on eval forms
re-read on the catalog notice. A shared settings reader receives no model catalog
in the choices.

Three more press from a workflow's page (STA-1440), under the same rule of who may:
`POST /refinement/workflows/{id}/refine` with a run's lane, folder, `seen` (the newest
round the page showed for it or null), and optional `agent` (`{cli, model, effort}` or null,
with `cli`, `model` and `effort` each required strict NUL-free text when an object and no
extra keys, forwarded only when sent so the service validates the pick and owns defaults,
STA-1617); `.../mark` with the lane, folder and `refined`; and
`.../rounds/{round_id}/build/retry` with no body. Refine's run id and times come from the
app's own row, so a run the service has no record of can be refined, and a folder the
workflow has no run at answers 404 with no call. A press that can start work (Refine, a
build's or a pull request's retry, a switch on, the grouping and master-start settings, and a
master now or again) has no limit of the app's on its call: the web proxy stops waiting for it
after 240 seconds and answers 502, and Cloud Run's request timeout on the service, 300 seconds
unless its release sets another, ends the call itself.

On a lane's run row (STA-1648), Refine takes `seen` from the final ID in the service's
oldest-first history for that run's lane and folder. Mark can clear the displayed round
while history still holds earlier rounds. With empty history the click uses the
displayed round, or null if there is none or the service has no record of the run.

On every lane, an owner's finished run with an optional agent input on Refine
uses the lane's Loop settings read (STA-1693). The row lists CLI choices with
model lists in service order. A disabled or pending Refine disables the picker.
Each row keeps its choice across redraws within the current viewer, workflow and
lane. A missing built-in or custom choice selects the first remaining model and keeps
a supported effort. A credential pick keeps its model ID outside the service list.
Choosing a newly listed effort uses the refreshed account options for that model.
Refine sends the CLI, model and effort for one run. If either role uses a different
credential, the picker links to lane settings. Choosing `On the lane's CLI` or losing the CLI removes the override.
Missing settings or lost settings access hide the picker and leave the run
actions in place. Mark sends no agent, and picking an agent saves no settings.
Refine and Mark work independently. Each ignores repeat clicks on the same row
while its request and the following workflow refresh are pending.

Two press for a group of lanes (STA-1402): `POST /refinement/workflows/{id}/master` with the
number `n` of the group the page showed, and `.../replan` with `n` and the ticked round ids.
The workflow's page combines saved rounds and master controls in one **Master & rounds** card
(`WorkflowTracker` using `master-plan.tsx` helpers, STA-1753) whenever the detail has `rounds`
and either `tracker` or `workflow.group`: a one-line `GroupHeader` (`Group N · plan done: …`,
or `Group N · gathering from each lane's next run` / `no lane is grouped` when empty), a single
`MasterStatus` line, compact day-grouped rows, deduplicated master rows with inline `DrawnFrom`
and `RetryBuild` (folding any extra earlier masters), and one side-by-side `MasterActions` row
with a single `MachineCost` line (keeping disabled `whyNot` on button tooltips for empty
unstarted groups). While a group has a start request or saved `picked` plans (`asked || picked.length > 0`)
and non-empty `missing` lanes, `GroupHeader` still shows `not in yet` even when no lane is in
yet; an unstarted group with no plans and no start request keeps its empty-group line (STA-1725).
While `asked` is true with no `note` and `picked` is non-empty, `MasterStatus` uses neutral wording
(`Starting a master plan from the selected plan…` / `from N selected plans…`) for both owners and
shared viewers, resolves each saved ID against the workflow detail's `rounds` in selected order
(`Master of group N` for prior masters, lane names qualified by run name or viewer-zone minute only
when labels collide), and retains the count alone without exposing internal IDs if any selection is
missing, incomplete or still collides after minute formatting. The plan page names them from the app's own rows, as it does its own run. The
list of workflows, with lanes that are off hidden, keeps one listed while its plan is held by
the group or a master still at work was drawn from it.

A refinement that a person starts from one run (STA-1403) has two routes. `GET
/refinement/workflows/{id}/refinements` passes on the service's list for whoever may read the
workflow, as a round's plan is read: those going or waiting and the newest, or with `before`,
one's id, the older ones a page at a time. The app adds each run's own name, in one read. `POST`
to the same address is a press under the rule above, with no limit of the app's on its call.
The browser sends an id for this opening of the form, the lane, the run's folder and the typed
`goal`, `wrong` and `notes`. The app adds the run's id and times and its lane's linked
GitHub repository ID and folder. The app answers 409 if neither the lane nor the workflow has a link. The app stores none of the text. The workflow's header holds `Start a refinement` for owners
with workflow refinement enabled, and `CustomRefinements` renders its card only while loading,
on error, or when rows or earlier refinements exist, with one shared `MachineCost` line at the
foot when any visible row offers `Try again` (STA-1753). `/tasks/workflows/{id}/refine` is the form,
whose header renders `Workflows` and the workflow name (`WorkflowCrumbs`) in `refine-form.tsx` (STA-1750).
The page keeps what was typed in the tab. The form
uses the selected lane's override or the workflow link from the current folder
read, including for restored selections outside the loaded runs. Start needs that
link, a selected run and either a goal or what went wrong. The repository row shows the
link's name and folder, or `None linked` when there is no link for the selected lane.
Repository reasons in workflow lane rows, opened lane runs and custom requests use the
relevant lane. The master uses the workflow-wide link. A linked scope shows the reason
the service returned.

When `Start` on `/tasks/workflows/{id}/refine` or `Try again` on a saved row returns
HTTP 409 (`DatasetRequestError` with `status === 409`, without parsing error text),
the UI offers `Start again` (STA-1690). On the form, repeated `Start` clicks keep
sending the original request ID; `Start again` sends nothing, keeps the current run
and typed text (including edits made after the 409), writes a fresh UUID through
`keepDraft` (not relying on browser `sessionStorage` reset across inherited tabs),
and clears the error via `start.reset()`. It remains available even if neither link
remains (`None linked`, `Start` disabled). On a saved row,
repeated `Try again` clicks keep sending `row.id`; `Start again` reuses `again()`,
stays enabled even if refetch disables `Try again`, suppresses a duplicate button on
`plan_failed` rows, asks `window.confirm` before replacing different unsaved form
text (leaving the draft, error and page intact on cancel), writes the fresh UUID via
`storeDraft` (staying on the row with `Could not save the new draft in this tab.`
instead of navigating to a stale draft if `setItem` throws), clears the error via
`press.reset()` only on a saved copy, and sends nothing. Lost replies, timeouts,
5xx, 422 and 404 responses alone never show `Start again`, and a 200 response that
records `plan_at_work` is distinct from an HTTP 409 refusal. No old row, permission
or backend contract changes.

Workflows navigate across four addresses (STA-1612): the list on `/tasks?section=workflows`
summarizes each workflow from `GET /workflows/{id}/lanes` (`useWorkflowLanes`, re-read on
`trace_folder:<id>` only, with no `/runs`, `gateway_calls` or `trace_run` traffic and no
running total inferred from `newest`). Every workflow's name links to level 2,
`/tasks/workflows/{id}`, whether `folder.refinement` is set or not; when refinement records
also render on level 1 or level 2, `WorkflowSummary` and `WorkflowLaneRow` keep the stored app
counts and newest timestamp visible under a `Stored:` label so they never disappear or blend
with service counts. When a lane's workflow detail record carries safe `overrides`, `WorkflowLaneRow`
renders them in service order under `Own settings:` using the supplied labels and values (including
explicit `0`, label-only when `value` is `null`), omitting `group` so `LaneHeading` remains the single
Grouping display and showing no settings summary or inheritance claim when `overrides` is empty,
omitted or `group`-only, with no extra settings requests (STA-1699). Level 2 lists lanes from
`useWorkflowLanes` newest activity first (labeling an open newest run `newest running` only,
and keeping an off lane visible under `HideOffLanes` whenever `has_open_run` is true so an older
open run is never hidden behind an ended newest run),
any service-only lane when refinement is set, and uploaded `TraceGroupRow`s at the foot (still
rendered while lanes load or fail). When shown, the owner's checkbox counts lanes `hideable`
would remove, with a generic label when that count is zero; the same predicate filters the list.
Each level 2 row starts with a status mark, and one legend line explains the marks while any row
shows. `roundState` (`workflow-round.tsx`) sorts a round status into working, failed, done or
waiting for both `RoundChip`'s color and the mark; `plan_ready` and `not_published` are waiting. `laneMark`
(`workflow-lane-row.tsx`) uses the matched round described below. Without one it takes the word and
color of the lane's own chip, except that a `done` lane reads `○` `Result unconfirmed`, because the
service also answers `done` for unpublished rounds and runs marked by hand. An off lane, or one the
service has no record of, reads `Off`; missing workflow detail or an unknown lane status reads
`Refinement status unknown`. A `done` lane whose matched round is waiting shows that round's chip without `Done`.
The workflow overview, lane, settings, plan, custom refine, eval and
both run pages use `canonicalUuid` (`workflow-addresses.ts`) on the workflow route UUID before building cache
keys and live subjects (STA-1728). Both run pages also apply it to the run UUID. The helper preserves
non-UUID strings. Lane names, round IDs, session selections and the two forms' draft slots keep their
existing inputs. The overview derives the workflows of its children from `folder.folder_id`.
When workflow detail supplies `ordering` on lanes (STA-1707),
`orderWorkflowLanes` (`workflow-lane-order.ts`) applies hosted `activityMs` only to an exact
workflow (UUID-case-normalized via `canonicalUuid`), lane, newest ended run folder,
`canonicalUuid`-matched `run_id`, and normalized exact save instant match (preserving
sub-millisecond fractional digits across UTC offsets and trailing zeros, never matching on display
name) or to a service-only lane, while preserving app activity for open,
reopened, app-only and mismatched runs, service order on tied hosted rows, app order among app rows,
and unmodified order on absent service data, legacy responses or refusals without mutating
`query.data` or `records.lanes` for `WorkflowTracker` or other callers; it
keeps the `Runs` and `Event log` tabs, `LaneHeading`, `HideOffLanes`, `WorkflowTracker`,
`CustomRefinements`, and `Start a refinement` when `folder.refinement` is set. For owners, `Settings` links
(workflow header, L2 lane rows, and L3 lane header) and each L2 lane's `Grouping` select (`PUT /refinement/workflows/{id}/staged-settings/group`, backed by one `GET /refinement/workflows/{id}/staged-settings?all_lanes=true` query shared with `LoopSettingsCard`) also render while `folder.refinement` is absent, whereas `On`, `Refine`, `Start a refinement`, `Event log`, `Master & rounds` and `Custom models` remain gated on `serviceOn` (STA-1777). Each lane links to level 3,
`/tasks/workflows/{id}/lanes/{lane}` (`encodeURIComponent(lane)`), which reads
`GET /workflows/{id}/runs?lane=` a page at a time via `useRunPages` (re-read on
`trace_folder:<id>` and, when `owned`, `gateway_calls:<user_id>`, matching
[the runs list](#live-updates) with no `trace_run` subscription) and shows both running (`EndRun` for the
owner, sending v1 `workflow.run.ended`) and ended runs; when `folder.refinement` is set it joins each run
to `GET /refinement/workflows/{id}` by lane and run folder, keeps the unsent notice and run
actions on ended runs only, and follows the owner/Plugins rules (STA-1440, ADR-0092). After a
press the page reads the workflow again, shows a 409 or 422 sentence with a capital, says for
a 404 that the run or the round was not found, and for a 502, 503 or dropped connection that the
press may be under way (unless the app says it sent nothing), and presses nothing again. Level 4,
`/tasks/workflows/{id}/runs/{runId}`, is the only level that opens `trace_run:<runId>` and the
live session SSE stream; its header shows breadcrumbs to `Workflows`, the workflow and the lane
while collected runs keep their back link to `Workflow refinement`, and its root uses `h-full`
instead of `h-[calc(100dvh-3.5rem)]` so Sessions and transcript keep scrolling inside the rail grid (STA-1750).

On level 2 and level 3, only the workflow owner sees a lane's actions menu (`WorkflowLaneDeleteMenu`) with `Delete…`; shared readers see none. Opening it shows an inline danger confirmation with `Delete` and `Keep` (`Delete lane "<name>"?`), matching `WorkflowManage`. Confirming calls `DELETE /workflows/{workflow_id}/lanes?lane=<name>` via `deleteWorkflowLane` (`workflow-runs-client.ts`); on success `dropDeletedLaneCaches` (`workflow-lane-delete.tsx`) removes the lane's `workflowKeys.runs`, exact workflow-wide `workflowKeys.runs`, `workflowKeys.runPrefix`, `workflowKeys.runRowPrefix`, lane `refinementKeys.settings` and `refinementKeys.credentials`, `refinementKeys.roundPrefix`, `refinementKeys.evalFormPrefix`, `refinementKeys.events`, and `refinementKeys.custom` `"earlier"` pages (plus `workflowKeys.lanes`, `traceKeys.folder`, `refinementKeys.workflow`, `refinementKeys.database`, and `refinementKeys.custom` when `refetchType === "none"`), and invalidates `workflowKeys.lanes`, exact workflow-wide `workflowKeys.runs`, `traceKeys.folder`, `refinementKeys.list`, `refinementKeys.workflow`, `refinementKeys.settings`, `refinementKeys.events`, `refinementKeys.credentials`, `refinementKeys.database`, `refinementKeys.custom`, and `refinementCardsKey` so the server remains the single source of truth for lane and master-round removal. On level 3 it calls `router.push(workflowHref(workflowId))` first and runs `dropDeletedLaneCaches` with `refetchType: "none"` (while `useRunPages` pauses via `enabled: !disabled`) so the mounted lane page does not refetch the deleted lane. While deleting, the row or header shows `Deleting…`, disables `Settings`, `Grouping` and `On` (and on level 3 disables mounted lane settings and run actions: `End run`, `Refine`/`Mark`, `Retry` and `Show more`), and shows a refusal's message in a `role="alert"` under the lane. It works for 0-run service-only and refinement-off lanes.

On level 2, owners and shared readers see the selected run’s save time on enabled lanes
(STA-1718). The detail must identify the run by folder and ID and agree with the run’s lane,
folder and exact save instant. App lanes also require the ordering match above. An import
start takes precedence over a round. Otherwise a current round must be in that run’s history
and match its ID, kind (`lane`), lane and folder. Missing or mismatched records leave the
app time intact. An unknown round status adds no chip or step time.
A waiting or skipped build leaves the plan as the step. Running, done and failed steps use
the end time or, if absent, the start time. The row shows valid times in the viewer’s time
zone and omits times for queued steps.
The row keeps `Built` and `Not published` and hides `PR status unconfirmed` on unlinked lanes.
In `workflow-round.tsx`, `pr_opening` reads `PR status unconfirmed` and a `running`
`pull_request` step reads `Pull request status unconfirmed` (keeping `accent` styling and any
recorded `started_at` time), because the build finished with no recorded pull request result
(STA-1730).

The Workflows overview shows the signed-in viewer's compact **Plugins pick** line (`Plugins pick: <state> · Change`) even
when every workflow is shared with them (STA-1646, STA-1751). On a workflow's lane list and each
lane's run list, only the owner gets the line. Shared readers and the Event log skip its
reads. The line uses the `workflow-refinement` card's `agent` pick and links via `Change`
(with `aria-label="Change Workflow refinement plugin pick in Settings"`) to that card
in Settings → Plugins. An unlisted card hides the line. Off and an empty pick skip the vault.
For a saved pick on an enabled card, the line reads the viewer's credential label, kind and
usability and looks up a removed label if the live list lacks the pick. A failed read leaves
navigation available. [ADR-0092](../adrs/adr-0092-refinement-job-admission.md) gives the
order in which a job takes saved choices.

The page's second view, Event log (`?view=log`, STA-1421), reads
`GET /refinement/workflows/{id}/events` with the search fields the reader picks, `from` as
the start of their first day and `to` as the start of the day after their last, and asks on
with the answer's `next`. It says an event's result is unknown only where `results` is
`unavailable` and the delivery was tried. It re-reads on `refinement:<id>` and
`trace_folder:<id>`. Its search and loaded pages are not kept in the page's address, as the
runs list's are not.

A fourth read, `GET /refinement/workflows/{id}/settings` with an optional `lane` (STA-1396),
passes on the service's settings records under the same rules as the other three. An omitted
or empty query lane reads the workflow's settings. A supplied nonempty lane follows the
trace ingest rule above. The app sends the models in an agent's choices (and the service sends
`setting_defaults`, such as the default brief) to the owner alone. `parseRefinementSettings` (`web/src/data/refinement-client.ts`) reads `placeholder`,
`setting_defaults`, `instead`, and `models[].added` (keeping raw saved `value` intact), and
`agentSettingOf` adapts either separate `cli`/`model`/`effort` records (preferring
`model.instead` when present) or legacy combined `type: "agent"` records for the eval form's
builder default (`eval-form.tsx`).
For numbers, `numberPlaceholder` previews the service's optional `cleared_value` while
the input is empty (STA-1703). The preview accepts nonnegative safe integers, including zero.
Without a usable answer, the card shows the current safe integer for a default or a lane
that inherits from the workflow. Other clears stay blank. An ordinary save refusal keeps
the preview and reports the error.
The page `/tasks/workflows/{id}/settings`, `?lane=` for a lane, renders `<WorkflowCrumbs>`
(including the lane crumb when `?lane=` is set) and `<h1>Loop settings</h1>`, and mounts the reusable
`LoopSettingsCard` section with `defaultOpen` (`web/src/components/loop-settings.tsx`, STA-1647, STA-1660, STA-1751).
The inline disclosure heading includes `"Refinement is not switched on yet."` (`role="status"`) when off,
Target when on and accessible, and, when present, Stop at and workflow New lanes, with its bottom border only when open.
The workflow and lane cards start collapsed; the standalone settings page passes `defaultOpen` and starts open,
whether refinement is on or off.
The owner's ADR-0099 session-retention disclosure sits inside the expanded `<details>` footer.
A late interruption reopens it. Toggling leaves the fields mounted. The settings read
error and Retry, save status and interruption notice sit outside the disclosure.
While closed, the card shows Target, Database and credential failures in its own section
through `SettingFailure` in `loop-settings-alert.tsx`. They appear inline when open.
The embedded picker offers Retry for repository list and tree read failures, including
a failed refresh with a cached list. Each setting draws from its record's type, label, help,
placeholder and choices, so a new setting of a known type needs no change here; shared readers
get no control and make zero writes. The workflow Target sets the default (STA-1930).
Both cards embed `WorkflowRepository`. A lane shows `Inherited from workflow` with
an owner-only Override button or `Lane override` with owner-only Change and Unlink.
An explicit entry counts as an override even when both targets match.
With neither link the lane shows `None linked for this lane.` and the owner can link one.
`linkWorkflowRepository` and `unlinkWorkflowRepository`
(`web/src/data/workflow-runs-client.ts`) accept an optional `lane`, trim it with `trimLane`, refuse blank
values locally before calling `fetch`, and percent-encode non-blank values as `?lane=` while leaving
server `clean_lane` validation to the API. `WorkflowRepository` serializes writes per
`(userId, workflowId, lane)` across remounts and retired viewer clients through module-scoped queues
backed by `WeakRef` handles so retired caches are not retained. Each write clears its originating control's saving state in `finally`. On normal success or inline
failure, reconciliation, picker close and inline error display stay gated on the latest queue
generation. Workflow access loss (`401`, `403`, or workflow `404`) clears any inline error, closes
the picker and persists or delivers the refusal even when an earlier queued write receives it. Missing-source `404` (`PUT` with detail other than `"Workflow not found"`),
`422` and tree `409` errors stay inline. `activeSourceId` drops disconnected sources and disables new
tree fetches on an empty source list while keeping prior tree failures retryable. `401`, `403` and
workflow `404` refusals persist in `zero-revocation-gate` via
`recordWriteRefusal(..., { persistWhenAbsent: true })`. `WorkflowRepository` and `LoopSettingsScope`
observe them with `useKeyRefusal`, and `TraceFolderRow` masks refused folder data before rendering L1
summary or refinement subscriptions. Refusals survive outages, manual cache patches, partial recovery
and repeated remounts until fresh REST `200` reads succeed. `extras` (`folders`, "Skills and plugins to bundle") takes multiline
repository-root-relative folders independently of Target's link scope with withheld/Replace
and own-scope reset handling, refusal draft preservation and clear-to-reset. `WorkflowRepository` (`key="target"`)
and `WorkflowDatabase` (`key="database"`, after `linear` or at the foot) render as direct keyed
siblings in one flat list so pending or 503 transitions never remount open pickers or forms. A
lane's `group` and workflow `hide_off` stay on the workflows list. Split `cli`/`model`/`effort`
records render as linked controls (`AgentSettingsRows` in `workflow-setting-field.tsx`,
preserving legacy `type: "agent"` controls with reset and raw `model.value` vs. effective
`model.instead`, never writing solely because `instead` exists). A per-`(QueryClient, userId,
workflowId, lane)` `ScopeCoordinator` (`WeakMap`, client-local drafts, errors, status, and
same-client `pendingAgent` cleared on that client's last agent batch) and cross-client
`SCOPE_LIFECYCLES` record (holding non-secret per-queue `chains`, direct `pendingCli`/`pendingModel`
outcome and target handles, `pendingAgentBatches`, `suppressedRepair`, `interrupted`, and active
`views`) serialize agent and field saves across remounts and `ViewerQueryClient` replacements,
skip dependent agent writes on parent refusal, client retirement, or expected CLI/model target
mismatch (surfacing a non-sensitive notice in the active scope when no local refusal or
interruption banner is already shown, cleared by a later successful agent save), suppress
automatic cross-CLI repair across client replacements (including refusal after retirement) until a
subsequent active `cli`/`model` save succeeds (effort alone does not clear it) and on
account-interrupted partial agent writes until a successful active owner agent batch clears the
interruption, cancel pre-commit GETs on late commits, prevent cross-account writes or fetches,
clear abandoned legacy agent dirty markers on unmount without disturbing other drafts or timers,
and prune idle state. `AgentSettingsRows` gates the owner credentials query on the resolved
effective CLI (including a pending clear-to-workflow on a lane) while keeping all-default Plugins
enabled and shared viewers disabled. Selects and legacy controls clear local draft on settlement
for retry; typed inputs keep refused text with 600 ms debounce and same-viewer unmount flush. The card re-reads on `refinement:<id>` and, for the
owner, `refinement_models:<user>`. The owner gets a fresh settings read on scope mount
(STA-1694). The first successful read is the scope's chance to correct a saved split
model when the service supplies `model.instead`, the active CLI lacks the model and
another CLI lists it, subject to the existing pending, refused and all-default checks. A listed `instead` takes precedence over the active CLI's
first model. The repair clears an explicit effort the replacement does not take. An
agent save before the opening read finishes consumes the check. Later reads refresh the
choices and preserve the saved model and effort. Directly after `Effort` on owned workflow
scopes (`owned && !lane`), `AgentSettingsRows` renders `YourModelsRow`
(`web/src/components/workflow-models-row.tsx`, STA-1633), passing `serviceEfforts` from
`parseRefinementSettings` (`setting_efforts`, preserving `[]`; when omitted by an older
service, `effortChoicesOf` orders built-in efforts before added-only efforts). It calls
`saveRefinementModel` (`POST /refinement/workflows/{workflow_id}/models` with no `lane`),
serializing writes per `(userId, workflowId)` through `WeakRef`-backed `MODEL_SCOPES` queues
so retired viewer clients are neither retained nor cancelled. On `200`, it preserves any draft
edited while the save was pending, cancels pre-commit settings reads, and invalidates
`refinementKeys.settings(userId, workflowId)` rather than writing workflow-only replies into
lane caches. On `401`/`403`/`404`, it preserves the `DatasetRequestError` through
`refuseSettings` and `recordWriteRefusal(..., { persistWhenAbsent: true })` (observed via
`useKeyRefusal(settingsKey, serviceOn)` in `LoopSettingsScope`), delivering or buffering
retired-client commits and refusals to `useModelScopeHandoff` (mounted on owned workflow
`LoopSettingsScope` so buffered refusals latch even when remount `GET /settings` returns `503`)
while dropping stale outcomes on `onAccountChange` or dev identity switches. Ordinary refusals
stay inline via `SettingFailure` (portaled when folded), switching `cli` resets draft text,
checked efforts and errors. The Custom models section opens for saved additions or
**+ Add custom model…** and filters effort checkboxes to the chosen CLI. With refinement
off, the card omits the section and makes no credential or model requests.

For owners, `LoopModelCombobox` (STA-1759) groups models by the credentials the
workflow API offers for that CLI. The picker reads stored model lists from the
viewer's [workflow card](zero-display-sync.md) when it covers the offered native sign-ins.
A dirty marker withdraws those lists. The picker waits for the rebuild, then reads
the plugin row with the offered sign-in IDs if the wait deadline expires.
The picker requests account lists for the active API key or proxy and those used for
role checks on mount. Opening Model loads the other key and proxy lists.
The credential filter sits above the list when there are multiple offered
credentials or a pinned credential disappears while the picker stays open.
Each opening starts on the active credential when it has models or its list is
still loading, else all groups. An empty search shows that scoped view plus
Built-in and custom models; the filter can be switched to any offered credential
or All credentials, and that choice stays pinned until the popover closes. Duplicate
credential labels add a short credential ID. A missing pin stays scoped with a
"Credential no longer offered" option until the user changes the filter or closes
the picker. Typing searches every credential unless pinned to a specific group,
matching model ID, display name, credential label and
provider label, including OpenRouter lists. Selecting a match selects the credential
of its group. If there are no rows to display, the picker shows "Loading models…"
while a credential in scope awaits its first roster row or an API key's first
account response. A partial catalog from the roster can be shown before the
account read finishes. Otherwise the picker distinguishes an empty search result
from an empty model list.
Loop settings, Refine and Eval keep the last full account list on a failed refresh
if it still applies to the route. A 401, 403 or 404 hides the list until a successful read.
Built-in and custom choices in Loop settings leave role
credentials unchanged. Catalog efforts take precedence over the service list.
A saved model missing from both lists uses CLI levels. When a custom entry
shadows a built-in, the defaults snapshot supplies that built-in's levels for
other models. For split roles, the picker uses a recent
account selection for effort while that account still belongs to either role.
Manual credential changes share the agent save queue, including on legacy agent
rows. A manual role save that returns 401, 403 or 404 hides this scope's fields
and cancels delayed edits. A 409 stays on the role. A successful manual
role save clears that role’s earlier error from a model change.
Refine shows Retry when the credential read fails.
An Antigravity model with no separate levels
disables Effort and clears it on selection. See [ADR-0092](../adrs/adr-0092-refinement-job-admission.md)
for what each picker saves.

Standalone direct-link handling lives in `settings/page.tsx` (`resolveSettingsLane`) and level 3
lane path handling in `lanes/[lane]/page.tsx` (`resolvePathLane`), sharing `trimLane` in
`web/src/app/(app)/tasks/workflows/workflow-lane-name.ts` (STA-1650, STA-1632).
Omitted or empty `?lane=` opens workflow scope. Repeated `?lane=` (same name, different names,
or empty plus named) and whitespace-only values (on `?lane=` or `/lanes/<lane>`) render
`Failure("This page was not found.")` without mounting the page. A single padded name is trimmed
with Unicode `White_Space` plus `U+001C`–`U+001F` to match Python `str.strip()` in `clean_lane`,
leaving `U+FEFF` and all other `clean_lane` checks to the API. Neither route performs a second
URL decode (level 3 decodes its Next.js path param once), keeping internal spaces, Unicode, `+`,
literal `%2F`, and legacy `/` trace lanes intact.

Both level 2 (`workflow-page.tsx`, when `!log`) and level 3 (`lane-page.tsx`) mount
`LoopSettingsCard` with `credentialMode="summary"` (STA-1632, STA-1777), and standalone
`/tasks/workflows/{id}/settings` (`workflow-settings.tsx`, `requireRefinement={false}`) mounts it with
`defaultOpen` whether `folder.refinement` is set or not. `LoopSettingsCard` separates `canEdit` (`owned`)
from `serviceOn` (`Boolean(folder.refinement)`). When `serviceOn === false`, the card starts collapsed on
level 2 and level 3 (and open on standalone `/settings`), showing `"Refinement is not switched on yet. Edits
are saved and apply automatically when it is."` (`role="status"`) for owners and `"Refinement is not switched
on yet."` for shared readers. For owners while off, it reads `GET /refinement/workflows/{id}/staged-settings`
(`?all_lanes=true` on workflow scope, `?lane=<name>` on lane scope; subscribed to `refinement:<id>`), overlays
staged values over `DEFAULT_LOOP_SETTINGS` (lane over workflow over defaults), saves via
`PUT /refinement/workflows/{id}/staged-settings/{name}` (omitting `lane` at workflow scope), unlocks `Target`
from `folder.repository_links ?? folder.refinement` (`WorkflowRepository`), and enables all three `Agent CLI`
options plus `LoopModelCombobox`, `Effort`, credentials (`useRefinementCredentials`), and `Database` while
keeping `YourModelsRow` (`Custom models`) hidden and opening cross-CLI auto-repair off. Shared readers stay
strictly read-only with no controls, model catalog, `/staged-settings`, or `/credentials` requests, seeing
read-only defaults, Target, and database presence. When `serviceOn === true`, the
card never substitutes defaults during errors or empty responses, parses optional `staged_left` from
`GET /refinement/workflows/{id}/settings` to display each leftover row's `reason` (or waiting notice when
`reason` is null) beside its matching field (or in a card-level alert when no field is on screen, and in the
footer when collapsed for refused rows) with a `Clear` action (`PUT /refinement/workflows/{id}/staged-settings/{name}`
with `{value: ""}` and optional `lane`), and renders an explicit `"Send saved settings"` button whenever
waiting rows (`reason === null`) are present so `POST /refinement/workflows/{id}/staged-settings/handoff`
fires only on an explicit owner click (never from a page-load effect or live-event refetch; HTTP 409
shows a non-error in-progress status alongside `"Send saved settings"` while waiting for the live notice), distinguishes `401`/`403`
denied and `404` missing on reads or saves (latching
refusals via `useObserveQueryRefusals`/`keyRefusal` and `maskRefusedQueryResult` until a real
`200` read succeeds so a later `503` refetch cannot unmask cached private settings, credentials,
or database rows, hiding cached rows and dropping delayed writes without Retry, visible even
when folded via outer alerts and `SettingFailure`; `useRefinementCredentials` also masks cached
`credentials.data` on `401`/`403`/`404` so split and legacy agent rows do not retain stale
Plugins picks), `200` empty scope, and retryable outages (`503`/standalone `422`), and
`WorkflowFolder` unmounts stale private views on `404`, `401`, and `403`. On mounted workflow
and lane pages (`credentialMode="summary"`), the header `WorkflowProxyLine` remains the single
Plugins pick/link (since STA-1770 showing the saved harness and model ahead of `<label> (<kind>)`
when set) while `WorkflowCredentialSummary` appears inline only when an actual saved
workflow or lane override exists for the active CLI (both split and legacy agent rows, including
mixed lane-own and workflow-inherited scopes with direct `workflowSettingsHref` edit/clear links;
`401`/`403`/outage errors route through `SettingFailure`).

A 401, 403 or 404 on a settings save cancels the matching read and clears its cached
data for that viewer and workflow or lane. This includes Grouping on each lane and
Hide the lanes that are off on the workflow. The card, run picker and eval form hide
those settings across remounts and manual cache updates until that REST read succeeds.

The workflow owner can open Logs on a loaded plan by round ID or on a custom
refinement by request ID (STA-1944). A lane run with a matching refinement record
uses the lane and run folder. The run hides Logs while the lane is being deleted.
Shared readers have no Logs control. Opening Logs, Refresh and Retry each request
one snapshot. Live notices do not refresh it. Closing discards it.

On level 3 (`workflow-page-run.tsx`), each row leads with the linked run name and inline
status chips (`running` on an open run, or `RunStatus` and `BatchChip` when refinement
records exist), followed on the next line by a short local `run.ended_at` in a `<time>`
element (or the start date when open) and any positive trace-file count, then a visible
summary strip showing the run length (`ended_at - started_at`, or `last_event_at - started_at`
when open, via `formatWorkflowRunDuration` / `formatDuration`; omitted when invalid or negative),
session count, available token count, and available gateway and estimated costs (showing
`(<priced> of <total> sessions priced)` via `formatWorkflowEstimatedCost` when
`0 < priced_sessions < total_sessions`). The `Usage`
disclosure holds the full local time and the last update for open runs. The row passes
`isNext={lane?.nextRun === run.folder}` into `RunStatus`, which replaces only the normal
`Waiting` chip with `Next to refine` so importing, round, skipped, marked done, saving, and
`Lane off` states keep precedence and `Waiting` never appears beside `Next to refine`.
A `record.waiting` whose `code` is `no_repository`, `disconnected`, `no_access`, `no_commit`,
`folder_missing` or `repository` replaces that chip with the reason in the warning tone, and the
row shows `last_attempt` and the owner gets a `Target` link to the lane's settings below it. Any other
`record.waiting` still renders below the row. Because hosted `saved_at` stores the first
recorded end time (`outside/hosted/runs.py`), a run reopened and ended again can have a newer
app `run.ended_at`; when `run.ended_at !== null`, the row displays app `run.ended_at`.

For STA-1943, `BatchChip` shows `Batch · Scheduled` or `Batch · Running` for a
record with `launch_phase` (`SCHEDULED` or `RUNNING`) and adds `PID` with the
positive integer `pid` when supplied. Without a phase the chip disappears.
Lane run rows show the run and its rounds separately. The matched lane summary
uses the run during import and otherwise prefers its launch over the matched round's.
Custom refinements use the request until its round appears in the response, then
use that round. Saved rounds, plan pages and Refinements cards use their own round.
The existing workflow, round and card notices refresh these reads.

On level 3 (`workflow-page-run.tsx`), `Grades` uses `run.outcomes` when supplied and
falls back to `record?.outcomes`. The summary opens to the seat table. When all seven counts
are zero, the summary reads `"0 graded events"` (`counted(0, "graded event")`) and still opens to the ten column
headers and any supplied seat rows, with no `vm` footer. With neither report the row
omits the summary. The service's unread notice in `record.board` is independent.

Under an agent setting the owner also gets **Sign-in or key** (STA-1441), which is the app's own
record and not the service's (ADR-0092), together with a read-only link to `Settings, Plugins,
Workflow refinement` (`pluginSettingsHref("workflow-refinement")`, no switch of its own). The
page reads `GET /refinement/workflows/{id}/credentials` with the lane, saves one role's pick
through `PUT /refinement/workflows/{id}/credentials/{role}`, re-reads on `credentials:<owner>`,
on `refinement:<id>`, which a saved or cleared choice queues, and draws no row where that read
answers 404. That read also has the owner's picks under Settings, Plugins: a workflow or lane
with no agent of its own shows the picked one, and the first entry of each list names the picked
sign-in or key. The eval form starts its roles on them too. An owner's page that is open follows
a pick or a switch changed there from another tab (`useFollowPlugins`); with Zero off it shows it
once it is opened again.

A round's plan has its own page, `/tasks/workflows/{id}/rounds/{round}` (STA-1398), which
the workflow's page links to from each round whose planner has started, and an event log
line links to where its result names a round. When `searchParams.from` equals
`"refinements"` strictly (STA-1672), the authorized round header shows **Back to the list**
linking to `tasksSectionHref("refinements")` with `prefetch={false}` beside the heading while
loading, unavailable, absent or loaded, and `WorkflowsNavShell` highlights `Refinements` in the
Hub rail (STA-1750). Missing, unknown or repeated `from` values keep `Workflows`
highlighted and omit **Back to the list**; workflow access checks run unchanged. The plan header
renders `<WorkflowCrumbs>` with `Workflows`, the workflow, and the lane when `data.lane?.trim()`
is truthy (omitted on master rounds and before load). The page reads `GET
/refinement/workflows/{id}/rounds/{round}` under the read rules above and reads it again
only on `refinement:<id>:<round>`. The service knows a run by its folder alone, so both
plan routes add the run's own name to the round, and the page shows that name. The owner's
draft comment on a point is saved with
`POST .../rounds/{round}/comments` `{item, text}`, under the buttons' rule of who may;
an empty text removes the draft. The round's id must have the service's shape, so it can
name no other address, and the service's `not_found` answers 404 where any other 404
stays 503. The page takes points and their line numbers from the record and parses no
headings, draws a comment control only where the record offers the `comment` action, and
shows why the service keeps a version or an answer back. Words typed and not saved stay
in the browser's storage under the user, the round and the point until they are saved,
discarded or seen on an approved plan.

For lane, custom and master plans (STA-1653), the page checks the workflow and round
IDs on both the read and the comment reply. It joins `details` and `detail_texts` by
round ID. The service supplies the visible title and goal and limits draft goals to the
owner. The page shows the round's compact header (title, round number, `repo/folder@short_commit`, start time, goal and steps before approval) and moves steps to **Build** after approval. Raw IDs (`Plan ID`, `Work run`, `Session tree`, `Input run`), labeled repository fields and `report_index` counts (including zeros, when reading the newest version with available text outside the editor) sit inside a collapsed `Round details & index` disclosure (STA-1761). A withheld version stays hidden even if an older version has text.

For lane, custom and master plans (STA-1709, updated in STA-1761), the GET and comment reply can supply `plan_version_summary`. Before any version exists, the browser shows the supplied wording in Round details when one matching detail agrees with the single matching plan's saved version count and approval. An approved version must be in the saved list. Zero requires empty plan and plan text lists, an explicit detail count of zero and no detail approval. An omitted, blank or inconsistent summary leaves the legacy display. Once a version exists, the sticky review bar displays `Version X of Y`, source, age and approval state (`Version N approved` or `Not approved`) without duplicating `plan_version_summary`. The round's saved approval stays the same when the reader picks a different version. A successful comment reply replaces the summary with that reply's value, including absence, while the access and refresh rules apply to the whole round.

On lane, custom and master plan pages (STA-1713, updated in STA-1761), **Saved Markdown** sits as a utility button in the sticky review bar and uses the selected version's readable `plan_texts` entry from the same round document. The button shows the `<version>.md` filename and the UTF-8 byte count, including zero for saved empty text. It opens the saved string as preformatted text directly below the sticky bar. Withheld or missing text has no button. The preview closes on version, round or viewer changes, when the text disappears, on a change between owner and shared access, and when the existing access checks hide the plan.

The selected round GET can add `round_repository` with the stored `full_name`,
`folder` and `commit` (STA-1641). The signed read uses the caller's current workflow
access, and the service still decides which actions and drafts it returns. The app
matches the requested round and workflow to the hosted round and its detail. The
detail's app round ID, the claimed workflow owner, the workflow ID and the actual
lane select one `refinement_rounds` row. An explicit null lane on a master matches
the empty lane. Missing identity fields or a missing match leave the property absent.
Changing or disconnecting a link leaves the saved target readable to authorized
viewers while the matching round and workflow records exist.

For lane, custom and master rounds, the plan page shows the saved repository location (`repo/folder@short_commit`) in the compact header and the labeled saved repository, nonempty folder and short commit inside `Round details & index` (STA-1761). A comment save or removal keeps the
repository from the latest read for that viewer, workflow and round. A successful
read without `round_repository` clears it. [Access refusals and failed refreshes](live-events.md)
apply to the whole plan.

On lane, custom and master plan pages (STA-1714), ReasonLine keeps the service's
summary for a failed plan without a saved version, a saved plan problem, or an
approved plan's build or pull request failure. For `repository`, `repository_changed`
and `app_permission`, workflow owners get a link to `/settings?section=repositories`
with prefetch disabled.
Shared readers see the summary alone. The generic `revision_failed` note has no
repository link. The Settings destination is the same for any saved or current repository.

The plan page's other presses sit in the sticky review bar alongside version controls and Saved Markdown (STA-1422, updated in STA-1761): `POST .../rounds/{round}/revise` with no body, `.../plan` with `{plan, version}`, `.../approve` with `{version}`, and `plan` when the text was edited there, and `.../send` with an edited `plan` and its `version`, or neither. Routine disabled reasons (`offer.whyNot`) appear in button `title` tooltips and a compact `aria-describedby` line under the buttons while actionable blockers (unsaved edit, unsent comments, stale version) stay inline. Inline `+ Comment` triggers hide while a point's box is open and regain focus when Escape closes an empty box. Revise, approve and send can start a machine, so the app puts no limit of its own on their call, as for Refine; saving the plan keeps the ten seconds. After a press the page reads the round again. An unsaved edit of the plan stays in the browser's storage under the user and the round until it is saved or discarded, or the plan is approved.

Another read, `GET /refinement/workflows/{id}/rounds/{round_id}/pull-request` (STA-1401),
says how the pull request a round's record names stands: `open`, `merged`, `closed` or
`unknown`, for the same people and with the same 404 and 503 as the other reads. The link is
the service's record's, never the browser's, and GitHub is asked only about a repository
that a round of this workflow worked on, while the person who connected it can still read
it, with a token that reads pull requests and nothing else. A name that rounds of the
workflow used for two repositories is `unknown`, as is whatever GitHub refuses, leaves
unanswered or answers in a shape of its own, each a 200. The tokens made to ask are ended
before the answer. The answer is stored nowhere and no timer asks again.

Above an approved plan the page draws **Build** as a compact summary strip (STA-1401, updated in STA-1761): the round's `stages`, its failure
sentence, the pull request the record names with the state from that read, what a
`not_published` entry says, what the record's `kept` says the round still has and, for the
owner, the buttons the record offers, `retry_build` and `retry_pull_request`. Each button keeps its own `MachineCost` line when shown alone, and both share one cost line noting that only building runs a model when both show together. The `not_published` refusal text states that the final build was not pushed
(`plan-build.tsx`), since hosted builds push best-effort recovery snapshots to
`trace-to-skill/recover-<Plan ID>-<attempt>` in the linked repository before hand-in
(`trace-to-skill` `e38a4979`). Those branches stay in the linked repository without
auto-merging and are separate from the final pull request; updates may stop if a check or push
fails or the branch changes elsewhere. The workflow's page draws the same two on a round. The page asks GitHub's state
when it is shown, on the round's notices and when the tab is looked at again, and not once
it is `merged`. `POST .../rounds/{round_id}/pull-request/retry` passes to the service under
the rules of the build's retry. `GET .../rounds/{round_id}/patch`, offered where
`kept.patch` is true, passes the service's text on to the owner alone as a file download,
answers 404 for anyone else or where there is none, and 503 when the service gives no
usable answer.

For Make variation (STA-1897), the eval page reads
`GET /refinement/eval-library/{source}/variation` with the caller as owner and no workflow.
The app accepts a lowercase task UUID or `eval-` followed by 16 lowercase hex digits.
Other source strings answer 404 before forwarding. A seed with the eval's round and a
workflow supplies the form link on each task card, or on the eval when it has no tasks.

The round form reads `?variation={source}` under the workflow owner and Eval creator checks.
It refuses empty, repeated or malformed sources, a failed seed read or a different source,
workflow or round. A fresh variation uses the current form's fields and commit with saved
editable settings and unselected roles. The tab keeps a separate draft and request UUID
per user, workflow address, round and source. Start over restores the initial settings
with a new UUID. The start forwards the top-level `variation_of` and ignores that name in
`values`. The new eval links to the source task or eval.

A round's eval form is at `/tasks/workflows/{id}/rounds/{round}/eval` (STA-1399). Its header
renders `<WorkflowCrumbs>` with `Workflows`, the workflow, and the round plan label from
`planTitle(round.data)` linking back to `/tasks/workflows/{id}/rounds/{round}` (STA-1750). The Build card
of the round's plan links to it as Make an eval, for the owner, while the form's read below offers
`start`; the card asks when it is shown and on the round's notices, and draws no link when that read
fails. For the workflow's owner alone the form reads
`GET /refinement/workflows/{id}/rounds/{round}/eval-form`, the service's record of what an eval
of the round can test and with what, and starts one with `POST .../rounds/{round}/evals`
`{id, commit, folder, roles, use_refinement_rubric, values}`, under the buttons' rule of who
may. The page makes `id` when the form opens and sends the same one until a start is accepted,
so pressing again after a lost answer starts no second eval. A role's `credential_id` stays in
the app, kept under that id (ADR-0092); the service gets the rest. A pick the credentials read no
longer offers shows as Unavailable and blocks the start until the owner chooses again, so a
withdrawn one never falls back to a default account, and neither does a pick for a CLI the
credentials read no longer lists. Editing the form clears a refusal the last press showed, and
leaves a press that is still out, or one that got no answer and may have gone through, as it is.
Start over and the map-or-build switch are the exception: each moves to another request id, so the
notice of the one left behind goes with it. A refused press reads
the credentials again, since they stop updating while a request is out. The page reads the form again
on `refinement:<id>:<round>` and the person's `refinement_evals`, and keeps what was changed on
it in the tab's storage until Start over or the tab closes. Where the service's form has a team,
the type "MAC team" shows its members, and every start of a team sends the team's folder and an
explicit `map_only` (STA-1896). While the form's `actions` hold both `map_workflow` and `build_eval`,
the page asks which one, on Map the workflow at first. A map sends `map_only: true` and the builder
alone. Build eval sends `map_only: false` and the roles in that action's `input`, review only
while check or analyze is on, and lists for a role only the CLIs in its `choices` when they are not
null. It shows every field a MAC team has but `solver_timeout_minutes`, which the engine ignores for
a team. Without both actions the page only maps, whatever `team.map_only` says, and never sends a build. The two
choices have separate form ids in the tab, since the service answers a second start of one id with
the first eval. The app forwards `map_only` when it is true or false and sends none when it is left
out or null. The page never sends `team_smoke`. Start waits for a team time limit
only when the round learned from one run and that run has `needs_time_limit`. Where the form has
a `team.reason`, the page shows that sentence and nothing else of a team. The form offers the
fields the service lists, including an optional author name and MCP server names, and a mapping
deadline for a MAC team that is empty to inherit the builder and review limit or 0 for none. Where
`rubric.sections` lists the approved plan's sections, the page shows each heading with its count,
and where `team.run_issue` names why the team's runs cannot be mapped, the page shows that sentence.

With MAC team selected and a nonempty `form.state_packs` (STA-1890), Starting state
offers the service's sanitized packs. The draft keeps the chosen ID. The page looks up
that ID in the current offers for both the preview and the optional `state_pack` and
`base` on the start request. The refinement's `commit` still comes from `form.source`.
No state pack, a missing offer or a skill eval leaves both fields out. The app passes
the selection to `POST /v1/evals` and returns the service's 422 sentence for an
unoffered pack or a mismatched base.

**Edit team** opens the hosted MAC draft (STA-1887). The session-authenticated
`POST .../rounds/{round}/team-check` shares the eval form's owner and deleting-lane checks.
It sends the published commit and optional typed `team_overrides` to the refinement service
as a read. The response supplies linked folder choices and, for a valid draft, the editable
roster and effective commands. **Check team** reads the current draft. Indexed issues appear
in their plugin or member row, and limit issues appear by the corresponding input.
The tab keeps changed sections in the viewer, workflow and round slot with their source commit.
**Start over** clears the draft. **Map the workflow** sends those sections with `map_only: true` and the companion
validates them before queueing. Its indexed Start refusals are also shown by row. A service that
cannot return an editable base leaves the saved-team path available for untouched forms.
See [ADR-0128](../adrs/adr-0128-hosted-eval-team-drafts.md).

When opened with `?map={evalId}` (STA-1886), `eval/page.tsx` and `eval-form.tsx` read
`GET /refinement/evals/{eval_id}/build-form` (owner-only; the API resolves the parent eval's
owning workflow across caller-owned claim batches, checks open lane removals, and attaches
top-level `workflow`), verify the returned `round` and `workflow` match the URL (rejecting
forged, empty, repeated or mismatched `?map` values cleanly), render `build_form.mapped` as
read-only plain-text `<dl>` rows under `Locked from saved map` (never raw JSON), expose only
`build_form.fields` and role picks with live team trials off, isolate the tab draft under
`ge.eval-build-form.v1:{userId}:{draftWorkflowId}:{roundId}:{mapEvalId}`, and submit strictly
`{id, roles, ...buildFields}` to `POST /refinement/evals/{eval_id}/build` (`SessionUser`,
`extra="forbid"`, saving per-eval `credential_id` choices under the resolved workflow before
forwarding unhurriedly and emitting `refinement_evals`).

Creation and rename trim surrounding whitespace and reject an empty name.

Group and folder responses omit all CAS digests. Group reads build and encode the
nested lane tree iteratively, starting at root lanes and preserving ID order.
The display route waits for a shared transcript projection slot after authorizing
the lane's folder. The slot covers the stored ATIF size check and verified read,
then parsing, masking and fragmentation. A cancelled request holds its slot until
an active storage read or projection thread finishes. The route uses the trial
display's existing limits. A lane without readable ATIF returns 404. An oversized
playback returns 413.

## Trace uploads

Private trace groups reuse the existing `/uploads` session endpoints with
`kind: "trace_group"` and either `folder` (owner get-or-create by name) or
`folder_id` (an existing folder the caller owns), plus an optional `label`.
All five `/uploads` routes authenticate via `CurrentUser`. In
`services/upload_sessions.py`, `kind: "task"` retains `Contributor` access
(403 for `Role.LAB`). Any signed-in user can open a `trace_group` upload.
The API checks session ownership on subsequent requests. A folder ID the caller
does not own returns 404 at open and at the ownership check before conversion billing.

File lists are held to the existing bundle entry, path, tree, and decompressed
size caps with no new caps, and relative paths are validated by
`ge_cli_core.trace_layout` against the copied plugin fixture
(`packages/ge-core/tests/fixtures/trace-group-layout.json`). A Harbor trial's
`<trial>/agent/trajectory.json`, or a step's
`<trial>/steps/<step>/agent/trajectory.json`, uploads as the group's
`<trial>/trajectory.json` lead, named for the trial above `agent/` and `steps/`.
Multi-file Codex
uploads also verify at finalize that every child rollout's `parent_thread_id`
chains to one lead rollout.

At `POST /uploads/{id}/finalize`, `kind: "trace_group"` verifies exact byte
sizes and SHA-256 digests and publishes the files and layer manifest to CAS
without holding row locks (with path and Codex link validation offloaded to
worker threads), skipping credential-shape refusal per D4 (conversion masks
before storage and display), whereas `kind: "task"` keeps `member_scan` and
`check_upload_secrets`. Once storage I/O finishes, finalize locks
`trace_folders` then `upload_sessions` (matching folder deletion order),
and inserts a `trace_groups` row with `status='uploaded'`, `upload_manifest_digest`,
and `lead_path` (neither field is returned on `TraceGroupRead`; `lead_path`
preserves uploader lead order for multi-file Antigravity groups across sorted
CAS manifests). The insert's trigger (`trace_groups_dispatcher_insert`)
notifies the job dispatcher in the same commit, so the conversion worker
(STA-283, step 5 of STA-172) consumes uploaded groups without polling. `UploadSession.kind` loads and binds
through an `UploadSessionKind` `TypeDecorator` over the text column. Repeat
finalize returns HTTP 200 with the same `TraceGroupRead`.
The successful finalize records the verified size of needed files as ingress once per
upload session: a registered transfer writer prices it at zero, and with none the event
has no price. Repeat finalize and reused stored files add no ingress
volume. [Transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)

Since STA-950 ([ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)), once the folder is
found to be the caller's and before any staged file is read, a new group's finalize calls
`admit_launch` for the caller, who owns the folder and pays for the conversion. In a build that
registers the prepaid gate, an enrolled prepaid organization with no credit left gets 402, and
the upload stays open. The
inserted group and its ingress event use the organization that call returned. The conversion's
compute attempt uses the group's stored `trace_groups.organization_id`
([organizations](organizations.md#prepaid-launch-gate-sta-950)). A repeat finalize and the
conversion of a group already finalized are not gated.

Shared upload-session lifecycle unit tests in `test_upload_session_decisions.py` check
the selected row identities, staging cleanup and activity refresh using mocked sessions
and keyed in-memory storage. They do not exercise real storage or database locking.

## Trace conversion

When a `trace_groups` row commits as `uploaded`, its trigger's notice wakes
`JobDispatcherWorkflow`, whose `dispatch_trace_conversions` pass claims
unassigned rows for the active deployment (paged in `uploaded_at` order by
`_PASS_LIMIT`), transitions `uploaded` to `converting`, and starts
`TraceConversionWorkflow`. That workflow launches one offline `ge-plugin-run`
Cloud Run execution (`GE_TRACE_CONVERT_ORDER`) and waits without timers until
`RUN_EVENTS` matches `trace_groups.execution` through the `TRACE_CONVERSIONS`
`WakeTable` and signals `wake()`; `JobService.mark_cloud_run_looks()` covers
`TraceGroup` in the shared lost-event reconcile pass. The launch is tried once
(`ONE_ATTEMPT`, named in `RESTART_EXEMPT`): a retry would start a second paid
execution, so a launch a worker restart cuts short fails, and
`trace_conversion_finish` files the group as failed. That also holds after `:run`. Since
2026-12-05 (STA-457) a cancel the workflow did not ask for, landing while the handle is
saved, fails the launch with its reason (`launch cancelled (worker shutdown)`); before, it
ended the workflow as cancelled. An execution that Cloud Run
accepted before such a restart, or whose `:run` response was lost, has no handle on
the row, so finish finds it by the attempt key its `:run` env carries, cancels it,
reads and retires what it wrote, and closes its usage from its own times. Until
2026-12-05 (STA-456) it ran to its own `_CONVERSION_TIMEOUT_SECONDS`, its usage
closed as never started, and nothing reclaimed what it wrote after finish had run.

Inside `ge-plugin-run`, the trusted parent stages each validated lane from
`upload_manifest_digest` into an isolated input directory and runs Harbor
conversion inside `sandboxed(..., egress=False)` bounded by `STAGE_RESERVE_SEC`.
Every lane converts on its own through `harbor_conversion` (with Cursor IDE
`role`-keyed lines normalized to `cursor-cli` events and Harbor ATIF validated
directly), so subagent lanes never fold into their lead. Both native bytes
(`scrubbed_text_chunks`) and ATIF outputs (`plugin_atif.mask_trajectory`) are
D4-masked before the trusted parent reads outputs with `O_NOFOLLOW`, streams
masked native files to CAS, and checkpoints published digests under the
worker-authorized `plugin-runs/trace-conversions/` prefix after each lane. A lane
that exceeds `plugin_atif` limits or fails Harbor conversion keeps its masked
native copy with `atif_digest` NULL and the group still becomes `ready`.

`trace_conversion_finish` takes the execution from the workflow, else the row, else
the one carrying the group's open attempt key (`launched_execution`, for a worker that died
between `:run` and the handle write), then cancels and confirms any non-`SUCCEEDED`
execution has stopped before reading its final result, inserts parent-before-child `TraceLane`
rows inside a savepoint, sets `status` to `ready` (or `failed` with scrubbed
`failure`), clears `upload_manifest_digest`/`execution`/`look_at`, records the
retired raw upload manifest in `remember_deleted_cas_roots` so the CAS sweep
reclaims unmasked uploads, deletes the result object, and calls
`ge_api.services.live_changes.notify_trace_folder(session, folder_id)`. Mid-run
group deletion stops the execution and records any newly published lane digests
in `remember_deleted_cas_roots`.

## CLI trace groups

`se traces push <path>... --folder <name> [--label <text>]` discovers complete
native groups from explicit paths and validates their relative paths and Codex
ancestry with `ge_cli_core.trace_layout`. Claude session-directory inputs exclude
native tool results and lane metadata. Codex scans regular JSONL without following unrelated symlinks, ignoring
unusable metadata while refusing incomplete or ambiguous identifiable ancestry.
A selected metadata-less rollout with no identifiable children is standalone.
The CLI stages masked snapshots, hashes
those bytes and sends them through the existing upload session; the task packed
fallback does not apply to trace groups. Masking covers known credential shapes,
the SE login key, available provider credential environment values and the other
environment secrets named above before any trace bytes leave the machine, and refuses
filenames containing credential material. It cleans the temporary snapshot after the
push, and the API masks again at conversion. Partial multi-group failures name
the failed lead and report previously finalized group IDs. The result links to
`/tasks/traces/{group_id}`, whose `page.tsx` wraps `TraceGroupView` in `TasksNavShell` with
`Workflows` active and `scroll={false}` while the viewer uses `h-full` inside the rail grid
(STA-1750). `se traces ls [--folder <name>]` uses authorized
folder and group reads and prints status and lane count. The CLI uses the same folder permissions as the web app.

## Session files in the live view

`ge_cli_core.claude_code_projection.project_claude_session` turns a Claude Code session file
under `~/.claude/projects` or `$CLAUDE_CONFIG_DIR/projects` into ATIF steps in pieces.
A piece's `consumed` offset stops before a turn that is still pending, so the caller keeps
that offset and `next_step_id`, and a file fed in pieces gives the same steps as the whole file.

- The worker checks lead and child timestamps against the project's off periods,
  including the start and excluding the end. Undated lines follow the previous
  dated line across reads for the saved position. With switch history, a record
  with no usable time is never sent in Claude Code, Codex or Pi; without switch
  history nothing changes. With switch history and no date yet, the uploader waits.
- Once tracing is off at any point of a Claude Code, Codex or Pi turn, nothing more
  of that turn is sent, sub-agents included, until the next prompt. The saved session's
  `carried.turns` holds the time of the first prompt in each interval between
  switches, and a record is sent only if one of them is in its own interval. It is
  saved as of the last consumed byte, so a held reply is judged again without the
  turns after it. With switch history, a sub-agent's records are sent only from its
  own first prompt on, so one with no prompt sends nothing. A Claude Code lead that a
  hook woke has no typed prompt, so its log's first work (a reply, or a line with
  `promptSource: system`) opens its first turn. `carried.unopened` marks a log read
  from its start with no work yet.
  When it is not known where a log's work began, the first entry of `carried.turns` is
  null, which lies in no interval: the first prompt has no usable time, a Claude Code
  log opens with a compaction summary, a Codex log has work before any `task_started`,
  or a checkpoint has neither key. Such a lead sends nothing before its next dated
  prompt. So a session that only hooks wake, running at a switch, sends nothing more
  until a person types in it. A sub-agent with `[null]` stays private for good, as with
  `[]`, which says its first prompt was private or followed no public one of its
  parent. A session not read before a history reset is read from its start.
  The Codex version comes from `session_meta`, read whenever tracing was on. A Claude Code fork's log opens with a
  copy of its parent's call, so that call and the task on its result's line are not
  sent there; the parent's own call holds the task.
  A person's text line opens a Claude Code turn. Tool results, `isMeta` lines,
  compaction summaries, interrupt markers, local commands, command output and lines
  with `promptSource: system` do not. In workflow tracing (`ClaudeSessionProjector._emit_user`),
  any emitted user record that `_opens_turn` rejects (`isCompactSummary`,
  `promptSource == "system"`, blank stripped `_user_text`, or stripped `_user_text` starting
  with `_NOT_TYPED`: `[Request interrupted by user`, `<bash-stdout>`, `<bash-stderr>`,
  `<command-name>`, `<local-command-`, `<task-notification>`) becomes a `system` step with
  its text kept, after any abort mark is placed on the flushed reply; `session_lines`,
  `TracingPeriods`, turn starts, and Harbor live previews (`IncrementalClaudeCodeProjector`)
  are unchanged, and the run page still starts a new turn on any `setup` step after agent
  work (`web/src/modules/transcript-viewer/trajectory-turns.ts`). A prompt queued before tracing came back
  (`sentAtMs`) counts as typed while off, though Claude Code dates its line when it
  starts work on it. Codex logs seen so far give no such time. `task_started` opens a
  Codex turn, so a message typed during a turn does not. A sub-agent's prompt opens
  one only after a prompt of its direct parent in the same interval
  (`carried.parent`), and one started in a private turn, or while off, stays private
  whatever it is sent later. With switch history, a sub-agent whose parent has no saved
  turns stays private too: no hook has named the parent's log, or the server refused
  the parent's first batch.
- With switch history, a compaction summary (Claude Code) and a finished task's notice
  (`<task-notification>`, Codex `<subagent_notification>`) are sent only in the
  interval of the first entry of `carried.turns`, as they can repeat earlier private
  work. A sub-agent's turns start with null if its parent's first turn is not in the
  same interval, since a fork inherits the conversation. A later reply can still
  mention private work.
- A message and its tool results are omitted together if any part is. Omitted
  bytes consume no step numbers or tokens. A wholly private session sends neither
  batches nor an end. Retries use the original switch history unless it was reset. After a reset, a retry
  with no steps recovers the server counters. The uploader skips the pending
  batch's completed turns even if dated after the reset boundary. It keeps
  the start of an unfinished turn for the next read.
- A Claude Code reply takes the earliest nonempty timestamp string on its assistant
  blocks for that message ID, in the same string order Harbor uses for dated logs.
  Tool results do not set the time. Without a timestamp the projector leaves it null.
  The platform's native tail still stamps undated steps on arrival.
- A turn is returned once a later line closes it.
- With `batches` (call ids from `PostToolBatch`) the newest turn is returned if every call in
  it has a result and it holds all the ids of one batch. A result line can precede later
  calls of its own reply, so results alone do not count. A line of that reply that still
  comes after it was sent is a step of its own with no usage, since each line repeats the
  reply's usage. `carried` keeps the sent message ID for that.
- With `final=True` (a turn-stop hook) the newest turn is returned too, if its last assistant
  line has a terminal `stop_reason` and a `text` block and the turn began before
  the stop's byte boundary when one was supplied. A thinking line of the same message
  already carries that `stop_reason`, so it alone does not count. In a subagent's
  own file, a last assistant line with `stop_reason: tool_use` and pending calls
  also qualifies. A subagent must have a result for every call. A null stop
  reason leaves the turn pending even when the calls have results.
- With `force=True` (session end) the newest turn is returned as it is, and a last line with no
  newline is read if it is whole JSON.
- A tool's result text includes the output streams in `toolUseResult`, `isMeta` user lines are
  skipped, and `isSidechain` lines are read only from a subagent's own file.
- Steps count output tokens, since a session file holds a message's final usage.

A saved trace can hold more than the live view: `ge_core.trace_convert` converts an uploaded
lane with Harbor's Claude Code converter, which keeps `isMeta` lines as user steps.

## Retention

The sweep discovers live CAS roots from the pending upload manifest and the lane's
native, ATIF v1 and ATIF v2 manifest digests. A group's deletion, and a deleted
folder's removal on its date, record the pending upload manifest, native digest and
ATIF v1 digest as reclaimable in the same transaction that deletes the rows. Both lock the
folder, groups and lanes before collecting their addresses. The existing stopped-writers
content-store sweep reclaims eligible objects from the shared CAS while
preserving objects that another live record or its manifest still references.

## The Workflows panel on Hub

`/tasks?section=workflows` (the **Workflows** sidebar section on Hub) shows the
Workflows panel (`web/src/components/agent-traces.tsx`, labeled "Workflows list") for every signed-in
user. Neither the section nor a group's page checks the refinement plugin's
launch switch or saved conversations. Both use the API's folder permissions
on every lane. After the first successful folder list read, the section shows
the upload drop zone (`web/src/components/trace-drop-zone.tsx`) above the list,
even when the list is empty. The upload card includes the amber masking notice.
A nonempty list has its own card with a divider between workflows.
A failed first read shows an alert with Retry.
The page labels trace folders as "workflows" (while keeping "folder" for local
disk directory pickers). `CreateWorkflowForm` and `WorkflowSetupPanel`
(`web/src/components/workflow-keys.tsx`) let any signed-in user create a
workflow via `POST /trace-folders` (`createTraceFolder`). For write-capable
accounts (`capabilitiesFor(identity).canWrite`), creating a workflow also calls
`POST /settings/api-keys` with `workflow_id` (label trimmed to 100 chars, no
expiry since 2026-12-24, ADR-0013); a failed key creation keeps the workflow and shows the error in its
setup panel so the owner can retry. Each owned workflow row shows its copyable
workflow id, live keys (filtered from `useApiKeys(userId)` by `workflowId`, with
no extra request per row), inline key-creation form (for write-capable
accounts; others read "Only accounts that can write can create a key."), step 1 install-only Claude Code setup prompt (running `uv tool
install --upgrade standardenvs`, `claude plugin
marketplace add standard-envs/live-traces`, and `claude plugin install
live-traces`, never containing or asking for the key), and step 2 terminal
connect commands (derived from `window.location.origin` + `API_BASE_URL`; the second names
the workflow by its name, quoted when the shell needs it, which takes `se` 0.2.4; with a
line saying `se auth` asks for an API key, from Settings → API keys or this
workflow's, and `se workflow connect` asks for this workflow's; an optional Lane or
process name, kept only in the panel, adds `--lane` to the second, quoted when the
shell needs it) behind
a `Setup` toggle; the panel opens automatically right after creation. Each copy
button says "Copied", or "Copy failed" when the clipboard cannot be written.
`AgentTraces` owns one key slot: idle, creating (a workflow, or a key for one
workflow) or shown. The slot is taken before the first request, and `Create
workflow` and `Create key` are disabled until it is idle again. While a new
workflow's first key is made, its name form and its panel both read "Creating…".
The new secret
is held in component state and drawn once in a notice at the top of the section,
outside every panel, so closing a panel or losing a row to a 404 does not remove
it; **I have copied it** does, and so does a reload or leaving the Workflows
section. The latest attempt's error shows in its own workflow's panel and clears
when an attempt starts. Owned rows carry an Actions menu
(`web/src/components/workflow-manage.tsx`) with Rename…, Share…, Download and Delete….
Rename… opens an inline Workflow name form, updates the cached row and re-reads the
folder, since the workflow's own page takes its name from that read. Share… opens the
Share workflow dialog, which says what the person will be able to read, reads
`GET /trace-folders/{id}/shares`, shares by exact email and removes a recipient.
Export workflow (.zip) saves the workflow's zip ([below](#downloading-a-workflow-sta-1417)).
Delete… asks in the row, naming the workflow and saying that it leaves the list now, that
its runs and saved traces are deleted 30 days later, that stored files of uploaded traces are
removed later by cleanup and that its keys stop at once. A test reads the number from
`KEPT_DAYS`. Starting a delete puts away every panel of that
workflow, its rename form and the setup panel shown after a create included; the
new key's notice stays. While it runs the row stops its detail, refinement and live
reads and hides its body; on success it leaves the list at once without a 404, and
on refusal it shows the server's error, restores its body and lets `Setup` open
again. Shared rows show no Actions menu, `Setup` toggle, workflow id, or keys.
The target workflow selector includes only workflows the caller owns (`owner_id === userId`)
plus a "New workflow…" option (or a direct "New workflow name" field when the caller owns
none), keeping shared workflows read-only; a blank new workflow name shows an inline alert
and sends nothing. Dropping files or directories (capturing every `webkitGetAsEntry` / `getAsFile` item synchronously before awaiting filesystem reads) or using the
button-styled "Choose trace files" / "Choose trace folder" pickers uploads immediately
through `uploadTraceGroup` (`web/src/data/traces-client.ts`): it strips one shared outer
wrapper folder when the inner paths begin at a canonical harness root (preserving
`.system_generated` for Antigravity and delegating full layout checks to `POST /uploads`),
drops recognized Claude session sidecars (`<session>/tool-results/**` and
`<session>/subagents/*.meta.json` when `<session>.jsonl` is present),
refuses bare root Codex, Antigravity, Cursor, or Harbor files (stream-scanning JSONL
lines across the file with the server's 1 MiB `MAX_CODEX_META_LINE_BYTES` per-line limit)
so directory-dependent
formats are never uploaded as Claude Code, refuses credential filenames (`isSecretFileName`
from `packages/ge-cli-core/src/ge_cli_core/secret-filename-policy.json`, shared with
`ge_cli_core.secret_scan.secret_name`, and token-bearing paths under `redactSecrets`) and
binary or non-UTF-8 files before any bytes are sent, masks each file sequentially
using `redactSecrets` (`web/src/lib/credential-patterns.mjs`, reading the same
`packages/ge-cli-core/src/ge_cli_core/sensitive-key-policy.json` registry as Python and the CLI,
including `se-api-key`, `github-fine-grained-token` and `google-oauth`)
before hashing the masked UTF-8 bytes with Web Crypto SHA-256 and staging those masked
bytes for upload (browser masking covers known secret shapes and sensitive JSON keys
only, never local environment-variable secrets or CLI login keys, and the server re-masks
at conversion), opens a `kind: "trace_group"` upload session, pages `GET /uploads/{id}/targets`,
refreshes aging `signed-put` targets older than 10 minutes via `start=<ordinal>&limit=1`
(retaining each page's original timestamp for sibling targets),
sends each verified target (`signed-put` directly to HTTPS storage with `credentials: "omit"`
and `x-goog-content-length-range: <size>,<size>`, or local `put` to
`/uploads/{id}/files/{ordinal}`), calls `POST /uploads/{id}/finalize`, and issues
best-effort `DELETE /uploads/{id}` with a bounded one-shot deadline on failure only when a
session ID exists (including 2xx open responses carrying `session_id` whose remaining
fields fail validation) to free the session slot.
Browser `signed-put` uploads to GCS are enabled by the CAS bucket CORS rule in
`infra/control-plane/dev/cas_bucket.tf` (`PUT` from `https://${var.public_web_host}`,
headers `Content-Type` and `x-goog-content-length-range`, `max_age_seconds = 3600`).
The drop zone displays the plain privacy notice in a distinct warning tone: "Masking
catches known secret shapes, not every secret or personal detail." Under each folder, each
group shows its label, source, lane count, upload time and status chip: grey for
`uploaded`, blue for `converting`, green for `ready`, red for `failed`. A failed
group also shows its `failure` text. A folder row whose detail answers 404, because
the folder was deleted or unshared after the list was read, renders nothing until
the list's re-read drops it. Open goes to `/tasks/traces/<group_id>`.
That page shows the lane tree from
`GET /trace-groups/{id}` as one flat list in reading order, the lead first and
each subagent after the lane that started it, one indent level (`aria-level`)
deeper. The client validates the tree and builds that list from a queue and a
stack, never by recursion, because the API serves chains of any depth: a recursive
schema overflowed the stack near 1,000 levels and nested lists near 2,000. It plays
the lead lane in the trajectory viewer (`diagnosticsLayout`'s `trajectory` slot), or
the lane the reader picks. That viewer shows a step's `reasoning_content`, masked,
as a closed thinking row that its search reads and that loads no image the thinking
points at, and shows a call's whole input as a block instead of the one-line view
when an argument is a string over 42 characters, an object or a list, or that view
would be over 110 characters (`previewCuts`). The page body is keyed by group id,
because Next keys a dynamic segment without its value, and moving to another group
would otherwise keep the last group's picked lane. Until the group has been read,
the page shows a "Loading trace group…" status. While the group is `uploaded` or `converting`
the viewer pane says its lanes play once it is ready, and while a lane's display
loads it says so. The client decodes the lane display with the trial display's
`createDisplayAssembler` as one finished page. A display holding fewer steps
than its `step_count` is refused instead of played cut short. A 404 shows as not
found. A lane read the route refuses (404, or 413 over the playback limit) shows
its message; any other failed group or lane read offers Retry. A group whose re-read
fails for any reason but 404 keeps its page and lane on screen, with the alert and
Retry under its header, and the section's folder list and folders keep their rows the
same way. A group re-read that answers 404 replaces the page with not found. A group
with no lanes says so in the viewer pane.

When a workflow's `refinement` is not null, its row on Hub > Workflows also
shows its repository and folder (`web/src/components/workflow-repository.tsx`). Its
owner can link one, change it or unlink it; other readers see the names and no buttons. The picker lists the caller's
connected repositories, then the folders at the newest commit of the default branch
(`GET /repo-sources/{id}/tree`), with a "Use folder" button on each folder. In folder-picker
mode (`SourcePaths` with `onSelectFolder` and no `onSelect`), folders are deduplicated,
sorted shallowest-first then alphabetically, filtered across the full list by search, and
paged 500 folders at a time so many files or subfolders under one directory do not push
sibling top-level folders off page 1 (STA-1853). Pages whose folders plus ancestors exceed
2,000 entries fall back to a flat list of that page's folder paths. When GitHub
cuts that list short, the picker says so and offers only the whole repository.

The row also shows what the refinement service knows (STA-1393,
`web/src/components/workflow-refinement.tsx`): the workflow's status and counts, and on
each lane its status, counts, grouping and On switch. `web/src/data/refinement-client.ts`
is the one place the service's records become front-end types. On a workflow detail read
(STA-1645), it parses each run's optional `saved_at` (`savedAt`, null when omitted) and
the optional `tracker` list (`round`, `role`, `phase`, `at`, `queued_at`, `pr_url`),
keeping unknown role or phase strings and ignoring unknown extra fields. `recordsOf`
distinguishes an omitted `tracker` (`null` on list seeds, older details or unseen
workflows) from an empty `tracker` (`[]`), filters tracker rows to the requested
workflow's `rounds` by id in service order while keeping full round history, and
`withoutStarts` keeps `tracker` while stripping start actions. `resolvedTrackerOf` joins
those rows against the same records' filtered rounds by id and, for non-master rounds
(`kind !== "master"`), to the matching run by exact lane and folder so each row keeps that
run's `savedAt` even when another run was saved later. It also parses each lane's optional
`overrides` list (`name`, `label`, and `value` as string, non-negative integer, or null)
while ignoring unknown extra fields (STA-1617). `recordsOf` maps an omitted `overrides`
list (workflow index or older detail) to `null` and preserves a supplied list (including
`[]`, explicit `0`, and withheld `null` values) in service order without remapping, and
`withoutStarts`, `switchLane`, and workflow re-reads after lane setting saves keep it as
supplied. It also parses each lane's optional `ordering` object (`run`, `run_id`, `saved_at`,
and non-negative integer `activity_ms`), stripping unknown extra keys, mapping omitted `ordering`
(index or older detail) to `null`, retaining raw `saved_at` strings without `Date` conversion,
and keeping `ordering` across `withoutStarts` and `switchLane` (STA-1707). On each workflow
record, `workflowSchema` parses optional non-negative integer `lanes` and `open` counts
(`countSchema`), keeps existing `z.number()` wire acceptance on `lanes_on` and `runs`, and
parses optional `active` (`kind`, nullable `lane`, `phase`) and `review` (`kind`, nullable
`lane`) lists, accepting unknown `kind` or `phase` strings while stripping unknown extra keys
(STA-1717). `recordsOf` maps omitted `lanes`, `open`, `active`, or `review` to `null`
(distinct from `0` and `[]`) while keeping supplied lists in service order, and
`withoutStarts` and `switchLane` preserve them unchanged. For a run's Refine action, `refineActionOf` keeps `label`, `note`, `enabled`,
`whyNot` and `choices` and sets `acceptsAgent` when an input entry has `name === "agent"`,
`type === "agent"` and `required === false` (STA-1692). Shared `actionSchema` accepts
optional unknown `name`, `type` and `required` metadata so legacy records and other
actions decode unchanged without granting `acceptsAgent`, and `withoutStarts` or empty
`actions` leave `refine` null. `refineRun` accepts an optional `AgentPick` separately from
`PressedRun`, omits the `agent` property when it is `undefined` or `null`, and sends
`{lane, run, seen}` (plus `agent: {cli, model, effort}` when supplied) while leaving
`seen` and `markRun` unchanged. On the list and workflow page, owners and shared
readers see the supplied lane total, waiting count for enabled lanes, active phases
and plans awaiting review (STA-1729).
An omitted count stays absent. The list reads one batch for the mounted folders, even
with hidden lanes. Each row follows its own [live changes](live-events.md). Only
the owner gets controls. "Hide the lanes that are off" keeps a lane with a run still
going, a round still working or a plan waiting for review, and hides nothing before the
rounds are read. While the service does not answer, no lane reads off and the runs stay.

### Saved rounds and master controls on a workflow (STA-1652, STA-1753)

On the workflow's Runs view, `RefinedLanes` passes the existing detail records (along with any
loaded lane newest runs from lifted `useWorkflowLanes`) to `WorkflowTracker` without waiting
for the app's lane query. `resolvedTrackerOf` supplies the rows in service order inside the
unified **Master & rounds** card. The card groups consecutive `at` dates in the viewer's time
zone, with an Undated group for null times. Run saved uses the matched run's `runSavedAt`.
The round kind identifies a master. Each compact row shows its `RoundChip` status, time,
`Run saved` when available, scoped failure summary via `reasonText`, and inline `Open` and
`PR` links (omitting redundant `Phase` text and `RoundSteps`); master rows include `DrawnFrom`,
any `plan_failed` note and `RetryBuild` inline without duplicating the latest master, while
extra masters absent from `tracker` render as a featured fallback row (when the newest master
overall is absent from `tracker`) and a folded earlier-masters list.

An omitted tracker with no group leaves the card absent. A supplied empty tracker with no
fallback master shows No rounds to show. Hide off applies to the separate lane list. Shared
viewers can read the card and open its links.

#### Choosing saved plans for a master (STA-1657, STA-1753)

The workflow's replan action carries optional `round_ids` on its `runs` input of type
`rounds`. `replanActionOf` projects these IDs independently of choices and button state.
A supplied array gives checkboxes to the resolved tracker rows with matching IDs, in
tracker order, when the current owner has the workflow's replan action and a group, placing
`Plan the master now` and `Plan the master again from the ticked plans` side by side with one
`MachineCost` line. A supplied empty array gives no checkboxes. When `round_ids` is omitted
(or `tracker` is absent), the same action row offers the legacy `Plan the master again…`
chooser from round history, constrained to `round_ids` (and disabled when empty) whenever
`round_ids` is supplied. Shared viewers and readers without start access receive no picker
or action buttons.

The tracker keeps ticks in click order for the current viewer, workflow and displayed
group. It clears ticks for plans that leave the offer. The button needs a tick and
an enabled action. Both picker layouts use the same viewer and workflow mutation
key to block another replan until the press and its detail refresh settle. The
tracker sends the displayed group number and ticked IDs through the existing replan
request. A successful press clears the sent IDs from that picker's current ticks.
A refusal leaves the remaining eligible ticks and shows the press failure.

`useWorkflowDetail` masks the exact viewer and workflow's cached signed records after a
401, 403 or 404, including on the workflow list, the workflow page and the lane run list.
A later temporary failure or cache seed cannot lift the refusal. A successful detail read
restores access. A temporary failure without a refusal keeps any held records. The
existing `refinement:<id>` notice refreshes the detail independently of the app's stored
lanes and runs.

## Live workflow runs (STA-1139)

A workflow is a trace folder: its id is the `folder_id`. A user's own agents send their
steps to it while they work. `trace_runs` holds one row per run, named by the sender and
unique in its lane of the workflow, with its folder and an optional `source_url` link. The
sender names the lane too, and one that names none gets
`default`. `trace_sessions` holds one row per CLI session or subagent in a run: its CLI and
the CLI's own id, its seat, its parent by name, the last batch number, step and token
counts, and the prefix of the key that opened it. `trace_group_id` is for the finished
session saved as an ordinary trace; nothing writes it yet.
The nullable `stream_format` column reserves a format discriminator for future live
streams; existing sessions and writers leave it null.

A server can also start a run before any batch, with `trace_ingest.start_run`: it takes the
workflow, the run's name, a lane and the link the run page shows as **Source**. The run is
listed with no session until an agent sends a batch under that lane and name, and ending it
with none saves no files. A run already there is left as it is, so a run created without a
link stays without one. A deleted workflow starts no run, and a link that does not begin
`http://` or `https://` is refused. No route calls it.

| Route | Does |
| -- | -- |
| `GET /workflows/{workflow_id}` | checks the workflow key and returns `{workflow_id, name}` |
| `POST /workflows/{workflow_id}/batches` | stores one numbered batch of steps |
| `POST /workflows/{workflow_id}/end` | ends a run and its open sessions, or one session; with `type` and `version`, also the run's one [run-ended event](#the-run-ended-event-sta-1364) |
| `GET /workflows/{workflow_id}/runs` | lists runs newest start first (`limit`, `before`, `lane`) |
| `GET /workflows/{workflow_id}/lanes` | lists each lane that has a run, its run count, whether any run is open and its newest run |
| `GET /workflows/{workflow_id}/runs/{run_id}` | reads one run and its sessions, oldest start first |
| `GET /workflows/{workflow_id}/sessions/{session_id}/stream` | streams `step` and `state` SSE frames without polling |

**Who may call them.** The connection check and both writes use `_require_workflow_key`
to match the authenticated key's `api_keys.workflow_id` to the path. A different
or unmapped key gets the same 403 whether or not the workflow exists, and on
the batch route before the body is read. A browser session without a key gets 403 on
the connection check and batch route. `end` also takes the workflow owner's browser session.
A sharee or stranger signed in gets 404. Batches skip the prepaid credit check.
The run list, the lanes, run detail and saved files use `opens_workflow`. The session stream
uses `readable_trace_folders`. Both apply the same folder rule. Owners of any role and
explicit readers other than admins and devs have access, and every admin to the
[collected refinement sessions](#refinements-sessions-collected-for-the-admins). Other callers and
missing or cross-workflow IDs get 404.

**Reading and streaming (STA-1209).** `GET /workflows/{workflow_id}/runs` pages by
`(started_at DESC, run_id ASC)` using `ix_trace_runs_workflow_id_started_at`, returns empty when
`before` does not match a run in the workflow (and lane, when filtered), and sums `session_count`,
`step_count`, `total_tokens` (null when no session reported tokens) and
`estimated_cost_usd` across each run's sessions.

**Estimates and agents (STA-1935).** On every lane, the run list, the lane's newest run,
run detail and each agent sum the available session estimates. A zero price counts
toward `priced_sessions`. `total_sessions` counts every session, even before its first
batch, and equals `session_count` on runs. The estimate is null when no price is
available or the sum overflows.

Run detail returns `agents` in order of first appearance in `sessions`. A seat groups
sessions across CLIs. Sessions without a seat group by CLI, separately from a seat
with the same name. Each entry gives the `label` (seat or CLI), nullable `seat`,
`session_ids` in session order, `step_count`, `total_tokens` (null if none reported),
and the estimate and counts above. The span from `started_at` to `last_activity_at`
runs from the first start to the latest event or end in the group.

**Exposed live metrics (STA-1942).** `read_workflow_run` reads each loaded session's
stored totals through `live_metrics.totals_through(row.metrics, row.last_batch)`,
combines valid sessions per run and per agent via `live_metrics.add_totals`, and
computes display figures via `live_metrics.measures`. When at least one session in the
run or agent has valid stored totals, `WorkflowRunDetailRead` and `WorkflowAgentRead`
include `metrics` (`measured_sessions`, `total_sessions`, and `measures` mapping each
measure name to `{value, source, covered, eligible}`); when no session has valid stored
totals, `metrics` is omitted. `WorkflowMetricRead.value` keeps unbounded Python integers
as `int` (`int | float | None`, nonnegative, finite) and `workflow-runs-client.ts` parses
them with finite-number and `Number.isInteger` checks rather than Zod `.int()` so counts
above `Number.MAX_SAFE_INTEGER` parse safely. `list_workflow_runs` and
`list_workflow_lanes` do not select `trace_sessions.metrics` and omit `metrics` on
`WorkflowRunRead`. Both lists read `trace_runs.outcomes` from the run row.

**Lanes (STA-1611, STA-1640).** `GET /workflows/{workflow_id}/lanes` returns `{lanes: [{name, runs, has_open_run, newest}]}`
for every lane that has a run, from one statement on `trace_runs`, with no limit or cursor. `runs`
counts the lane's runs. `has_open_run` is true if any run in that workflow and lane has a null
`ended_at`, even when it falls beyond the first page. `newest` is the first run by `(started_at DESC, run_id ASC)`,
running or ended, as the list returns it, with its session sums and, for the owner, its gateway cost.
Lanes are ordered by the later of their newest run's `last_event_at` and `ended_at`, latest first,
then by name. A workflow the caller may not open gets the list's 404.
`web/src/components/use-workflow-lanes.ts` subscribes to `trace_folder:<workflow_id>`.
A new run, the end of a run, or a reopen sends this notice. A regular batch for an
existing run wakes its run subject. Stored gateway calls wake the owner's
`gateway_calls` subject. Between lane reads, the counts, ordering and gateway cost
shown for the newest run reflect the last lane response. STA-1612 owns the workflow
page integration.

**Cancelled replies (STA-1462).** A session reader sets `extra.stop_reason` to `aborted` on
a step its log or hook says the user cancelled, the value Harbor writes for a saved Pi run. Claude
Code's reader marks the reply it still holds when a user line starts
`[Request interrupted by user`: a cut reply, a cancelled tool or a rejected permission
prompt. A line whose `interruptedMessageId` names another message marks nothing: Claude Code
writes that for a next reply it never saved. A reply already sent keeps no mark, since an
uploaded step is not changed. A line written while tracing was off marks nothing. Codex's log names no cancelled
reply, so its reader marks the `<turn_aborted>` message, a system step. Antigravity's marks a
record whose `status` is `CANCELED`, and marks the held tool-calling reply when a paired
`GENERIC` result has `status` `CANCELED`. Pi's marks an assistant record whose `stopReason` is
`aborted`, never an `error` one. When the user stops a tool, or cancels a
reply before it writes anything, Pi's record is empty. The reader keeps it as its own step, so the
cancel shows; with zero usage that step is priced at 0. An empty record with no usage at all is
still dropped, since a step without a price can clear the session's estimate. Harbor leaves an
empty aborted message out of a saved Pi trial, so a saved trial has no mark for either case.
Grok's transcript records no cancel, so its mark comes from the `StopCancelled` hook. With
tracing on, the hook saves the prompt id and time of a cancel the user made (`cancelledBy`
`user`: Ctrl+C or a rejected permission prompt) privately beside the tool results, before it
queues its wake. The reader marks that prompt's last record when it is a reply with no tool
call, or with a call that has no result. Some stops mark nothing. A turn that had already
stopped is one: Ctrl+C while a Stop hook runs, or during a turn a Stop hook kept going. So are
runtime stops (turn limit, no progress, a hook's block), cancel-and-send (Grok reports no
cancel for it), a cancel before the reply wrote anything, one after a finished tool and before
the next reply, and a report that arrives after a queued prompt already sent the reply. A batch
awaiting its receipt is sent again with the cancels it was first built with. Cancel files are
removed when the session's end is confirmed; a session that never ends keeps them, as it keeps
tool results. The run page and the trial page label a marked step
cancelled, on live runs and saved Pi trials, and show no `Final answer` for a reply up to the
newest marked step. The diagnostics view (`trajectory-viewer`, on `/bench/[trial]` and
`/tasks/traces/[groupId]`) shows no mark and is unchanged.

**Missing tool results (STA-1462).** A session reader writes `extra.tool_result_missing`
true with its `[no output recorded]` placeholder only for a call whose result never arrived:
Claude Code (`claude_code_projection.py`), Grok (`grok_session.py`), Codex's rollout projection
(`codex_projection.py`, used by `codex_session.py` and the live sessions-dir tail), Pi
(`pi_session.py`), and Antigravity (`antigravity_session.py`) when a held tool-calling reply
closes with unanswered calls (an unheld reply with a non-integer `step_index` or malformed
`tool_calls` emits no observation and also reads `no result`). Codex's `codex_exec_projection.py` fallback writes placeholders for finished items
that ran, so it is not flagged. Goose (`goose_projection.py`), the universal projection
(`universal_projection.py`) and Grok Build (`grok_build_projection.py`) still write an unflagged
placeholder for a call with no result and are outside the five workflow tools, so they are left
out. Steps already stored keep their text. The run page and the trial page read the flag
in `transcriptFromAtifView` (`web/src/data/hooks.ts`): a flagged result leaves the tool row's
`result` and `failed` unset, so the transcript viewer shows its existing `no result`, while a
real result (including one whose text is empty) keeps its text and its `ok` or `failed`.
The diagnostics `trajectory-viewer` (`web/src/lib/atif.ts` `deriveRun`, on `/bench/[trial]` and
`/tasks/traces/[groupId]`) skips flagged results, so a call shows its existing `no result recorded`
and counts neither as failed nor as passed. Training export
(`web/src/components/training-export/records.ts`) exports the recorded text and is unchanged.

**ATIF v2 in the browser (STA-2176, STA-2178).** `web/src/contracts/atif.ts` types the v2 records of the
`atif` 2.0.0 SDK beside the v1 types. `detectAtifFormat` (`web/src/lib/atif.ts`) names a text as v1,
v2 `trajectories` or v2 `events` from line 1, or from the whole text for an indented v1 file, and
otherwise gives a reason. `normalizeAtif` (`web/src/lib/atif.ts`) reads v1, v2 `trajectories`, and
v2 `events` (folding active-path events by R2–R10 and resolving compaction `step_id_start`/`step_id_end`
from `event_id_*`) into one shape with null for unrecorded values. No page calls either helper yet.
`useWorkflowSessionStream` labels a live session with its `schema_version` when one is sent, else
`ATIF-v1.7-preview`; the API sends none.

**Failed tool results (GROK-FAIL, STA-1490).** Readers such as Grok (`grok_session.py`) set
`extra.tool_result_is_error` true without adding an `[error]` text line. Both
`transcriptFromAtifView` (`web/src/data/hooks.ts`, run page, trial page and live view) and
`deriveRun` (`web/src/lib/atif.ts`, `trajectory-viewer` on keyed and lone-unkeyed call results)
read `RESULT_ERROR_KEY` (`"tool_result_is_error"`) beside `MISSING_RESULT_KEY`: a result fails when
the flag is strictly `true` or when its text matches the existing markers, `false` or absent keeps
text-only behavior, and `tool_result_missing` still wins. `looseResults` in `trajectory-viewer`
(`failed={false}`) and `trace_tool_metrics.py`'s `RESULT_ERROR_FIELDS` (no `grok` row) are unchanged.

**Cost (STA-1147).** The server prices a batch that names no cost of its own, in the
off-loop step, and adds it to the session's `estimated_cost_usd` under the lock that
advances the batch, so a batch stored twice adds nothing. Each agent step is priced by
its own model from LiteLLM's bundled list, then from a small table in `ge_core/live/cost.py`
for the current models that list lacks: Claude Sonnet 5.6, Opus 5.6 and Fable 5.2, read
2026-12-22 from Anthropic's pricing page and LiteLLM's published list, which agree, and
`gemini/gemini-4-neon`, `gemini/gemini-4-carbon` and `gemini/gemini-4-hydrogen`, read
2026-12-22 from Google AI Studio and Vertex AI, which agree (implicit caching only; cache
write rates are `None` and fail closed if non-zero). The table also prices `gpt-6.3-astra`
and Gemini Helium from LiteLLM's model cost map, read 2026-12-30. Astra's whole prompt and
output use its higher tier when the prompt exceeds 272,000 tokens; its 1-hour cache write
rate and Helium's write rates are unpriced. A `gemini-api://<id>` name is looked
up as `gemini/<id>` in the bundled list then the table, without changing the stored or
shown model name; only on a miss is a trailing `-xhigh`, `-high`, `-medium` or `-low`
(from `agy 1.6.2` `agy models`) stripped and the lookup retried. A bare name is priced with its
row's provider when `provider/name` is also in the list, since `cost_per_token` cannot infer
one and raises; a name the list lacks stays unpriced.
A `github_copilot` or `chatgpt` name stays unpriced, because pricing it starts a sign-in.
The table's Google rows (Neon, Carbon, Hydrogen and Helium under `gemini/` and `vertex_ai/`) win over
the bundled list. LiteLLM 1.112.9 holds Carbon at the half price Google ended on
2026-11-30, prices Gemini 4 cache writes that have no price yet (2026-12-28), and lacks Helium.
The bundled list wins for every other model it has, so `gemini/gemini-4-argon` keeps
LiteLLM 1.112.9's $2/$10/$0.10 per 1M promotional rate rather than Vertex AI's
$4/$20/$0.20 rate starting 2026-12-01. The `us.`, `eu.`, `apac.`, `au.`, `jp.`, `ca.` and
`in.` Bedrock forms are 1.1x and `global.` and the plain `anthropic.` and `anthropic/` forms are
1x, as the bundled list prices Sonnet 5.5 and Haiku 5.5. Anthropic and Bedrock fallback
names cannot use a different provider's qualified model key. AWS's Bedrock offer file of that day
lists no Claude 5 model, so the Bedrock rows rest on those two sources. A user step costs
nothing. An agent step whose built token counts are all zero costs nothing, whatever the
model. One step whose model or usage has no price, or a total that is not finite, clears the
session's figure, and a session that stored a batch while it had no figure stays empty. A cost the client sends is stored
as sent, including a finite non-negative `metrics.cost_usd` on an agent step.
`GET /workflows/{workflow_id}/runs/{run_id}` orders sessions by `(started_at ASC, session_id ASC)`,
resolves `parent_session_id` from `(cli, parent_cli_session_id)` in the same run (ignoring self-links
and leaving it null when the parent has not arrived), and omits `se_key_prefix`.

**Running metrics (STA-1936).** `trace_sessions.metrics` holds a session's totals so far. No page
or route shows them yet. `add_batch` counts the batch's stored steps in a thread
(`live_metrics.count_batch`), and `_record` adds them (`fold`) only when the batch advances the
row, so a replay, or a duplicate that lost the race, adds nothing. A retry after a crash counts
the steps of the stored object, as the step count does.

| Key | Holds |
| -- | -- |
| `last_batch` | the number of the last batch counted |
| `last_step` | the time of the last timed step, and whether it was an agent's and called no tool |
| `totals` | the counters below, each a whole number |

- **Calls:** an agent step counts its `llm_call_count`, or 1 without a usable one; 0 is no call. A
  Claude Code reply sent in two pieces is two steps, so it counts twice in `model_calls` and once
  in `usage_calls`.
- **Tokens:** `input_tokens` includes the cached and written ones. `net_tokens` is input minus
  cached input plus output, so cache writes stay in. A call without usable input and output
  counts, or with more cached than input tokens, adds to no token counter and is missing from
  `usage_calls`. An absent cached count is 0, as in pricing. `cache_write_calls` counts the calls
  that reported a write count, 0 included, and is what `cache_write_input_tokens` covers. So the
  writes of an Antigravity session, whose reader sends none, are unknown.
- **Tools:** `tool_results` counts results known to have worked or failed, and leaves out one
  marked `tool_result_missing`. The Claude Code, Antigravity, Pi and Grok readers flag a failure,
  so an unflagged result there succeeded. For any other CLI only a result that carries
  `extra.tool_result_is_error` counts. Codex's reader never sets it, so the errors of a Codex
  session that called a tool are unknown.
- **Time:** the gap between two timed steps is `waiting_ms` when the first is an agent's step that
  called no tool and the second is not an agent's, else `turn_ms`. It is approximate: a step has
  one time, not a start and an end. A step without a time that names its zone is passed over, and
  a clock that went back adds 0. Grok's steps have no times.
- **No metrics:** the column is null, and stays null, once a batch after the first finds no
  metrics or finds that the batch before it was not counted. So a session that was already
  sending when the column was released has none.
- **Left behind:** a batch taken by an older server advances the row and not its metrics. The next
  counted batch clears them, but it may never come, so a reader takes the totals through
  `live_metrics.totals_through`, which returns none unless `metrics.last_batch` is the row's.

`live_metrics.measures` turns totals into the figures to show, each with how much it covers, and
`add_totals` sums sessions first. A figure is null when nothing covers it though there was
something to cover. The cache hit rate is `cached_input_tokens` over `input_tokens`, and null with
no input. A new counter is a row in `COUNTERS`; a session stored before that row leaves it out, so
it reads as unknown.

**Gateway cost (STA-1147).** For the owner on every lane, list and detail read
`gateway_key_runs` once per page with candidate sessions, pairing each opening key
prefix and the shared `gateway_run_id` for that owner's CLI session. A key switch
leaves the opening prefix unchanged. The same session on the same key in two runs
matches the same summary. Revocation leaves the row readable. A late call or removal
changes the next read even for ended runs. With no match the reader keeps the estimate.
Shared readers and session stream state receive no gateway fields.

Each directly matched session and each run with matches gets `gateway_cost`.
`cost_usd` sums priced calls, with `cost_usd_known` priced out of `call_count`.
Zero is a known amount. No priced calls or a nonfinite result gives null.
The run counts distinct summaries once. For Claude Code and Codex, an unmatched
descendant of a match in the same run and CLI gets `gateway_cost_included_in_parent: true`.
The API assumes the ancestor's gateway row covers that helper, so calls billed
on another key or without the session ID do not appear in the total. The run's
`unmatched_session_count` and `unmatched_estimated_cost_usd` exclude those helpers
and direct matches. The latter is null with no estimates, a nonfinite sum or
an uncovered session that stored a batch without a price. The run estimate
`estimated_cost_usd` includes priced sessions even when they have gateway matches.

`GET /workflows/{workflow_id}/sessions/{session_id}/stream` returns 503 when the shared database
listener is disconnected, closes the request's database session before streaming, and subscribes
via `open_trial_stream_wakes` to `trace_session:<session_id>`, `trace_run:<run_id>` (so
late-arriving parent sessions resolve `parent_session_id`), and `trace_folder:<workflow_id>`
(plus `user:<user_id>` auth hints) before its first read. It reads stored batches through
`LiveRelayReader` under `workflow_run_prefix(...) + "live/"` without closing the shared
`WorkflowTraceStore`, loops across pages until caught up (stopping on `stalled_at` so an
unreadable batch never spins), reauthenticates the presented credential via
`reauthenticate_stream` (`services/api/src/ge_api/services/trial_stream.py`) and rechecks folder
access after storage reads (and again if a `user:` hint arrives during the DB read) before
yielding any frame, ignores `restarted`, enforces monotonic `step_id > cursor` from `Last-Event-ID`,
emits `step` (with `id: <step_id>`) and `state` (at connect and on change, no `id`), stays open
after `ended_at` so late batches arrive, and follows the quiet-heartbeat, sign-in and closing rules
in [Browser Live Events](live-events.md).

**What one batch does** (`trace_ingest.add_batch`):

1. Reads the session's counters. A number already stored returns them and changes nothing.
   A skipped number, or a first step that does not follow the last one, is a 409 with the
   counters to resume from. The live reader lists what is stored past its cursor and does
   not notice a hole, so a gap is never stored.
2. Masks the steps by known credential shapes. A batch whose masked form is over the
   reader's 64 MiB limit is a 413, since the reader stops for good at such an object.
   Parsing and masking each run in a worker thread through `asyncio.to_thread`, not in the
   two projection slots transcript views share.
3. Makes the run and session rows on a session's first batch. A caller can supply a
   `source_url` for a new run; a run that already exists keeps its existing link. The
   source URL, if supplied, must start with `http://` or `https://`.
4. Writes one create-only object (`write_new`) with no database connection held.
5. Moves the rows on and queues the notices in one transaction, locking the run before its
   session, as `end_run` does.

If the API stops between 4 and 5, the retry finds the object there. The row then takes its
steps, tokens, cost and model from that object and not from the retry, because the object is
what readers get. Its `byte_count` grows by the retry's own request size. If
the workflow was removed meanwhile, step 5 finds no rows and answers 403 after deleting the late
object or, if deletion fails, queuing a cleanup of the run's folder. A batch under way when its workflow is
only deleted is stored, and goes with the workflow on its date.
One gap stays: when the prefix was swept before a late write and step 5 then never finishes, because the
API stops or cannot reach the database, that batch's object remains.

A run stays ended when a late batch arrives; the batch is still stored. A batch with
`reopen: true` clears the end of its session and run. Ending twice returns the first time.

Names must be printable text. A lane and run name together, or a CLI and session id
together, are at most 2,600 bytes, the measured index limit `MODEL_ID_MAX_BYTES`. A lane is
one folder of the stored path: no `/` or `\`, not `.` or `..`, and at most 255 bytes, since a
GCS object name stops at 1,024 bytes and the rest of the run's path shares it. Any other
name is a 422, as is a step id over 2,147,483,647, the limit of the `step_count` column, or a
batch number over 99,999,999 (`MAX_BATCH_NUMBER`), the last one with an eight-digit name.
A body over 64 MiB is a 413, since the live reader takes no larger batch
(`MAX_LIVE_STREAM_BYTES`). The web bridge streams the batch route with the same limit.

**Storage.** Batches go to a private bucket of their own, `<project>-workflow-traces`
(`StorageSettings.workflow_traces_bucket`, derived from `storage.project`), because the Batch
runner account can list and read the CAS bucket. When a call to the store fails (the bucket
is missing, refuses the API or cannot be reached), the batch route answers 503, the counters
stay as they were and the client sends the same batch again. Nothing falls back to the CAS
bucket, and the API starts without asking for the new one.

Each run has one folder there, placed as rex-agent-teams saves a run, with the workflow as
the root:
`users/<owner>/workflows/<workflow>/<lane>/<YYYY-MM-DD-HHMMSS>-<id8>/`
(`workflow_run_prefix`). `<owner>` is the user id, percent-encoded so that an id with a `/`,
a `.` or another special character stays one path part (`workflow_prefix`). The server names
the folder when it makes the run and never renames it: the UTC start, then the first 8
characters of the lead session's id. The lead is the first batch's `parent_session`, or its
`session` when it has none. The run's own id stands in when the lead's id has characters
other than letters, digits and `-`, when another run in the lane already has that folder, or
when `start_run` made the run, which has no session yet.

`se workflow push` (`_workflow_push`, STA-1382) sends a run recorded elsewhere, over the
connection `done` would use. Without `--lane` it takes the order tracing does, reading the
settings file of the CLI whose logs it sends, or the connection's where those CLIs' lanes
differ (`_traced_lane`), so it finds what tracing saved of the run in that lane. It finds each
CLI's logs by their own folders, sends each session through the live uploader's
`Session.send` from its start, so the server's counters decide what is still missing, and ends
the run, with the run-ended event only under `--run-ended`. A session follows the saved state
for this workflow, lane and run of itself or the nearest session above it, by the parent each
pushed log names: it is read with the periods tracing would count (that project's off periods
and the CLI's `standardenvs.json`), its own saved state copied into
a staging folder, and each parent before its sub-agents (ADR-0094, decision 4). A fork's copied
turns are skipped where that state skipped them; a state that had sent without skipping keeps
them, since the server counted them. One with no such state goes whole, with no tracing-off
period and with any copy of a parent's turns, and is named in the output when the way up
leaves the pushed logs. Where that history has off periods, a sub-agent whose parent was not
sent is held back and named. A Claude Code sub-agent's log is read only from beside its lead's,
and one given without it stops the push. A seat left out keeps the one tracing saved.
Its batches carry `started_at`,
the first step time in them, leaving out every session read as traced where that tracing has
off periods: only the batch
that makes the run uses it, for the run's start and folder, and a time before 1970 or after the
server's clock counts as the server's clock. The receipt's `new_run` marks that batch, and the
command says so when the lane already had the run.

Batches are in that folder at `live/<session_id>/batches/NNNNNNNN.jsonl`, one
`LiveStepBatch` each, readable by `LiveRelayReader` with the run's prefix plus `live/` and a
session id. Its `trials()` is not for these: a run's sessions are its `trace_sessions` rows. An
app that stores files locally keeps them under `<data_dir>/workflow-traces`.

A refinement job admitted for an ended run reads that run's batches from the bucket itself,
with a Google token the app has narrowed to the run's `live/` folder
([ADR-0092](../adrs/adr-0092-refinement-job-admission.md), decision 14). The job reads `live/` and
not the saved copy below, which may not be there yet and leaves out a session it could not
build. `refinement_jobs.trace_run_id` names the run and is emptied when the run is deleted.

[Linear report reservations](../adrs/adr-0092-refinement-job-admission.md) live under
`workflow_prefix` in `_refinement/linear/`, outside the run folders. Each filename
is a digest of the round, issue UUID and phase. A second file with the suffix
`.posted` records confirmation. Both hold empty JSON objects. Workflow downloads
exclude this directory from the zip and its file count. The workflow prefix
sweep removes it with the runs.

### The run-ended event (STA-1364)

A workflow's owner tells the app that a run is over, and the control worker tells the
refinement service ([ADR-0093](../adrs/adr-0093-workflow-run-ended-event.md)). These are the
rules for the sender:

- **Who:** the workflow's owner, from their own workflow. The app never guesses an end.
- **When:** once, as the last step: every agent has stopped, their last batches were
  accepted, and the last rows are saved, also those in the workflow's own database.
- **Where from:** the safest place is the workflow's own last script step, not an agent's
  turn.
- **Not:** when one agent closes, when a pull request merges, or on a timer.
- **How:** `POST /workflows/{workflow_id}/end` with the workflow's key and
  `{"type": "workflow.run.ended", "version": 1, "lane": "...", "run": "..."}`. Without `lane`
  it is `default`. `se workflow done` sends the same from `se` 0.2.5 on, also when it had to
  save the end and the hooks send it later. An older one sends a plain end. The owner's
  **End run** button sends the same body while signed in (no key call row is written).
- **200** means recorded, not that a round started. The same `event_id` comes back each time.
  A null `event_id` means that no event was sent: `type` and `version` were missing.
- **No answer or a 5xx:** send the same again. It never counts twice.
- **403, 404, 422:** nothing was recorded. Fix what the message names, then send again.
- **One event for each run.** A run that goes on after its event starts nothing new when it
  ends again: use a new run name, or press Refine.
- **From inside an agent's turn:** what the agent still writes in that turn is kept, but a
  round may not see it.

**Workflow outcomes (STA-1940).** An owner or mapped key can send `outcomes` on a
whole-run end with or without the event. A session-only end rejects a report.
The API treats `outcomes: null` like an omitted field, including on a session close.
`se workflow done --outcomes '<JSON>'` takes the report itself. A deferred end
keeps the report by run name on its lead until that pending end clears. A retry
reads the saved report under the lead's send lock even after a cut starts a
new run in the same lane. The retry leaves the new run's state alone.

The object has `counts` and `seats`. Counts are nonnegative integers named
`outcome`, `round`, `finding`, `reopen`, `regression`, `mistake` and `wrong`.
Use an empty array for totals alone. Each seat repeats those seven fields beside
`seat` (name), `models` (list of names) and `pr_rounds` (nonnegative integer).
`ge_cli_core.workflow_outcomes` rejects extra fields, NUL or unpaired surrogates
in labels, home paths in seat names and paths or environment names in model labels.
The CLI masks labels before sending or saving a pending end. The API does the same
before storing a report. When the trace scrubber detects a credential in a seat
or model name, the whole name becomes `[redacted:credential]`.

The first non-null report fills `trace_runs.outcomes` under the run lock. A later
end can supply a missing report even after the event, but cannot replace one.
The write wakes the run and folder readers. Readers see the report in the run list,
each lane's newest run and the run detail. The run row prefers it over refinement
counts, even when the supplied counts are zero.

`workflow_run_events` keeps one row for each run: when the app took the event (`at`), the run's
end as it was then (`ended_at`), the prefix of the key that sent it, and its delivery
(`attempts`, `next_attempt_at`, `last_error`, `delivered_at`, `refused_at`). `last_error` is one
of seven codes and never the service's own text. The row goes with its run or workflow. Each
answer also queues `refinement:<workflow_id>`, so an open page reads it again.

`ge_worker.run_end_events` posts each event to the service's `/events/runs` with `type`,
`version`, `id`, `owner`, `workflow`, `lane`, `run` (the run's folder, not its name), `run_id`,
`at`, `started_at`, `ended_at` and `attempts`, which counts this one. A plain end, such as the
one the `se` CLI sends when it closes, writes no event.

**What is refused, and the log of calls (STA-1372).** The route checks the key first, so a
wrong key gets its 403 whatever the body holds. A body with `type` or `version` is read as the
event, and refused with `{code, message}`:

| Code | Answer | What was sent |
| -- | -- | -- |
| `wrong_type` | 422 | another `type`, or none beside a `version` |
| `wrong_version` | 422 | anything but the number 1, also `true`, `1.0` and `"1"` |
| `no_run` | 422 | no `run`, or an empty one |
| `bad_field` | 422 | invalid outcomes, an unexpected field such as `cli` or `session`, or a name that isn't allowed |
| `not_json` | 422 | not one JSON object, or no JSON content type |
| `unknown_run` | 404 | a run this workflow doesn't have in that lane |

The message says what to send instead and never repeats what was sent. `workflow_run_event_calls`
keeps one row for each such call made with the workflow's own key: when (`at`), its `outcome` (a
code above, or `accepted` or `repeated`), and the run it named when the workflow has it. Not
logged: a call with a wrong key, the owner's own while signed in, and a plain end, since the
CLI's own ends look the same as an owner's who forgot `type`. A plain end is refused as before:
a list of fields, or `Run not found`. A body that isn't a JSON object is logged, as nobody can
tell what it was meant to be. Each row queues `refinement:<workflow_id>`.

**Saving an ended run (STA-1144).** Ending a run (`end_run` with no `cli_session_id` when
`ended_at` was null) and any late batch accepted after `ended_at` is set (without `reopen: true`)
queue a 3-element `workflow` row `[owner_id, workflow_id, run_id]` in `gateway_call_work` in the
same transaction (no migration; an older worker unpacking 2 elements fails safely and leaves the
row queued). Ending one session in a shared run, repeating an end, or reopening queues nothing.
The control worker (`run_save.settle_run_save`) streams each session's stored `live/` batches
one batch at a time into `atif/<cli>/<session>.json` (validating each step against
`harbor.models.trajectories.step.Step`, sequential `step_id`, and `tool_calls` references, plus
the `Trajectory` envelope and `FinalMetrics`, whose `extra.total_tokens` and `total_cost_usd` are
the session's own figures as the run page shows them, while the prompt, completion and cached
sums come from the steps; subfolder and file names are percent-encoded from
`cli` and `cli_session_id` with no hardcoded CLI names; one over 200 bytes, `.json` included, is
the value's SHA-256 plus `.sha256` instead, and `run.json` keeps the real id and names the path).
On re-saves after late batches or a
resume, any session already listed in `run.json` with the same `batches` count whose ATIF file
streams to the recorded `sha256` is reused without reopening a writer. Stream writes (`open_write(..., atomic=True)`)
commit atomically on clean close and abort on error, a failed close included (temp+replace
locally; `BlobWriter.terminate()` on GCS, which sends none of the text still held), leaving
`atomic=False` unchanged for `plugin_exec`. A session whose ATIF cannot be built (no steps, missing or oversized batch,
or validation error) aborts cleanly and is listed in `without_atif` while sibling sessions still
save. `run.json` is written last via a version-checked write (`read_versioned`/`write_versioned`;
GCS checks the object's generation, a local disk compares the hash under a lock on the folder)
whenever any session in the run had steps, with `workflow`, `workflow_id`, `lane`, `folder`, `run`,
`session`, `seats` (each saved session naming `atif`, `sha256`, `batches`, `steps`, and optional
`parent`, never nonexistent raw log files; failed sessions with steps keep their seat with an
empty `sessions` list), `started_at`, `ended_at`, `saved_at`, `session_batches` (per-session
`last_batch` counters), and `without_atif`; only a run with no steps at all gets no `run.json`. `live/` batches stay untouched. Stale passes whose `seen` lags an
existing `run.json`'s `session_batches` exit without writing; passes that see a DB change or
`run.json` version conflict re-queue a fresh `workflow` ask and raise `RunChanged`; passes that
find the run or workflow deleted (locking `trace_folders` -> `trace_runs` -> `trace_sessions` in
`remove_trace_folder` order) sweep the run folder or workflow prefix so nothing is left behind.

One control worker serves a deployment at a time (`control_lease.py`) and ends this drain before
it gives the lease up, so an ordinary deploy has no two savers. Two can still save one run when
the lease's connection drops during a save, or when two deployments use one database, as an ask
names no deployment. So each save holds a Postgres advisory lock for its run (`_run_lock`) from
before its first read until it ends, on errors and in that sweep too. The lock sits on its own
autocommit connection, so no transaction stays open. A worker that finds it taken raises
`RunBusy` without waiting: the ask stays for the usual backoff, and the drain goes on to its
other asks, deletions included. If the lock's connection drops mid-save, Postgres frees the lock
and another worker can save the run and delete the shared ask while the first still streams. So
the first asks that connection for an answer before it closes a finished ATIF file and before it
writes `run.json`; with none it raises, and its unfinished file is dropped. Its unlock fails
too, so it queues a fresh ask, and that save checks each file against its recorded `sha256` and
writes again any that differs. A drop during the close itself can still leave an ATIF file that
differs from `run.json` until then.

**Pulling a saved run (STA-1279).** `GET /workflows/{workflow_id}/runs/{run_id}/files/{path}`
uses the live workflow reader rule and streams `run.json` or an ATIF file in the run's folder.
An unreadable run returns 404, an open run 409 and an invalid path 404. The API then checks
the reader's prepaid credit for each file and returns 402 on refusal before opening storage.
A missing `run.json` returns 409 and a missing ATIF returns 404. The API meters bytes sent
as artifact downloads. It opens the requested object directly, so a reader can fetch an
earlier save at `atif/<cli>/<file>` even if the current manifest omits it.
The run ID printed by `se workflow done` is the server-returned ID used as `<run-id>` here.
`se workflow pull <run-id> --root <directory>` validates the manifest and stages the ATIF
files it names. It checks each SHA-256 and publishes `run.json` last under
`<directory>/<lane>/<folder>`. On a missing or changed file it rereads the manifest and
restarts once, reporting a save in progress if the next download also fails that check.
New directories and files are private to the caller; existing directories keep their modes.

**Deletion (STA-1207, STA-1417).** A deleted workflow is shut at once and its traces are kept
for 30 days ([ADR-0096](../adrs/adr-0096-deleted-data-is-removed-on-a-date.md)).
`close_trace_folder` moves `owner_id` to `former_owner_id`, so every read that asks for the
owner refuses it. It deletes the shares and database connections and empties the links that
deleting the row would empty; a test reads those from the tables, so a new one can't be
forgotten. A read that finds a workflow by its ID alone has to ask for an owner itself, as
`_place` does for a batch. On the date the reconcile's `remove_kept_workflows` deletes the row.
No conversion starts for a deleted workflow: `trace_conversion_launch` fails an upload that
still waits for one and hands its unmasked original to the sweep at once, not on the date.

Deleting the row, or a hard delete of the owner's `users` row, cascades the runs and
sessions. A user delete blocked by a reference such as `organizations.created_by` leaves
the workflows intact. The `trace_folder_deletion_ask` trigger records the owner, or the
former one, and the folder ID in `gateway_call_work` before commit, including for empty
folders. The control worker deletes everything under `workflow_prefix` in
the private store. It acknowledges the work after success, so a failed listing,
partial delete or worker restart leaves a retry that lists the prefix again.
A WorkOS deletion writes a tombstone and requests removal of recorded gateway calls
through `gateway_call_deletion_identity`. The next reconcile shuts the account's workflows, and
their traces go 30 days later.

**Single-lane deletion (STA-1755).** `DELETE /workflows/{workflow_id}/lanes?lane=<name>`
([ADR-0108](../adrs/adr-0108-workflow-lane-deletion.md)) lets a workflow's owner delete one lane
immediately (`404` for non-owners, shared readers and `keeps_refinement`; `422` for invalid
`clean_lane` names). `delete_workflow_lane` locks the owned `trace_folders` row with
`FOR NO KEY UPDATE` (serializing with `FOR SHARE` in `start_run`/`_make_place`), locks and
deletes the lane's `trace_runs` ordered by `run_id` (`FOR UPDATE`), enqueues one 4-element
`workflow` row `[owner_id, workflow_id, lane, folder]` in `gateway_call_work` per deleted run
(which `_ensure_run` checks so recreated runs take a fresh `run_id` prefix), removes lane
`workflow_lane_repositories`, lane `workflow_databases` (discarding vault secrets) and lane
`refinement_credential_choices` (`eval_id IS NULL`), nulls `refinement_rounds.workflow_id` for
`(workflow_id, lane)`, emits `trace_run:<run_id>` / `trace_session:<session_id>` for deleted
runs, and emits `notify_trace_folder`. When `refinement_service_url` is set and the lane existed
in the app or refinement service, it inserts an immediate `scope = 'lane'` row in `data_removals`
and emits `notify_refinement` with affected hosted round IDs (nonexistent lanes enqueue no row,
and a 503 service read on a zero-run lane returns `503`); while that row stays open
(`removed_at IS NULL`), refinement reads hide that lane (`404` on its round/patch/pull-request/eval-form
reads), lane-targeting presses, round-scoped writes, and repository/database/credential puts return
`409`, `admit_job` refuses with `409 lane_deleting`, and `run_end_events` holds that lane's events
until `DataRemovals` completes `/removals/remove`, scrubs `lane`, clears held events'
`next_attempt_at`, and wakes `queue:run-end-events`.

**Volume.** Each accepted batch adds its request's size to `trace_sessions.byte_count`. Each end
of a session, alone or with its run, records the bytes since its last end as one zero-charge
ingress event ([transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)), and
`metered_bytes` keeps how many are recorded, so a repeated end adds none. When
the event cannot be recorded the session still ends, and its next end tries again. A session
nobody ends adds no event, and batches after an end wait for the next one.

**Load.** The target, no measurable change in read p95 with 50 sessions each sending a batch a
second, is not met. Measured on 2026-12-22 with the API held to two cores: with no batches, p95
was 14 to 24 ms for a user's own `/tasks`, 25 to 35 ms for forks and 43 to 61 ms for the run page;
at 10 batches a second in total 31, 33 and 74 ms; at 50 a second 293, 401 and 448 ms. The main cost
is the event loop's work for each batch (key check, database steps, framework), not masking.

### Refinement's sessions, collected for the admins

While an admin has collecting on, the sessions of everybody's refinement and eval jobs are kept in
one row of `trace_folders` that belongs to nobody
([ADR-0099](../adrs/adr-0099-refinement-sessions-kept-for-the-admins.md)). A job sends them
to `POST /internal/refinement/jobs/{job_id}/session`, one batch of one session at a time, with
its `work` (`refinement` or `eval`) and no lane, run or workflow. `collected_in` takes those from
the job's rows, and `add_batch` stores the batch as it stores any other.

| Column | Holds |
| -- | -- |
| `trace_folders.keeps_refinement` | that the row is this one; a unique partial index allows one, and a check lets it alone have no owner |
| `trace_folders.collecting` | whether new sessions come in |
| `trace_runs.source_workflow_id` | the workflow a collected run is of; its deletion deletes the run |
| `trace_runs.source_job_id` | the job, one run each |

- **For the role `admin` alone:** `GET /refinement-sessions` says whether sessions are collected
  and under which id. `PUT` with `{"collecting": true}` or `false` turns it on or off; the first
  `true` makes the row, and off leaves what is there. The runs are read through the workflow
  routes by that id. `GET /refinement-sessions/runs/{run_id}/archive` is one run's saved files as
  a zip, for a signed-in browser and not for an API key. In the page all of it is under Settings →
  Plugins → Workflow refinement (for `capabilities.isOwner`).
- **Never refined:** the row has no owner, and every check in front of a job asks for one. No
  run-ended event is written for a collected run, and `named_run` refuses one by its
  `source_workflow_id`.
- **Nothing collected:** the route answers 204, before it reads the body, while collecting is off.
  The first batch of a session also gets 204 when the job ended while it was sent.
- **Files:** under `users/app/workflows/`, where a workflow's have its owner's id
  (`TraceFolder.files_owner`).
- **Lane and run:** `<workflow's name> <first 8 of its id>`, with ` evals` behind it for an eval,
  and the run `<first 8 of the round>-<first 8 of the job>`. A `/`, a `\` or a character that
  doesn't print becomes `-`, and the name is cut so that the lane fits 255 bytes.
- **Size:** 64 MiB, as for any batch. The web relay passes the body on as it comes, so the API
  checks the caller before anything holds it, and then counts.
- **End:** `finish_job` ends the run, which saves its files. The
  transaction that makes a run or a session holds the job's row (`FOR SHARE`) until it commits,
  so a job never ends beside a run it can't see yet, which would stay open. It locks the job's
  workflow before the job, as a workflow's deletion does.
- **Deletion:** such a run goes while the collection stays. The trigger
  `kept_session_run_deletion_ask` then queues a 4-element `workflow` row
  `["app", collection, lane, folder]`, and the control worker deletes that run's folder alone.
  `remove_trace_folder` calls `notify_trace_folder` for the collection, whose admins still read it.

### Downloading a workflow (STA-1417)

`GET /workflows/{workflow_id}/archive` gives a workflow's owner its runs, uploads and
refinement as one zip (STA-1772 skips covered `live/` raw step batches):

| In `workflow-<id>/` | From |
| -- | -- |
| `README.md` | what is in the zip, the packed form of each run (`saved atif/`, `saved atif/ and live/ raw batches`, `live/ raw batches`, or `run.json`), and which uploads are left out because they are still being converted |
| `traces/<lane>/<run>/` | `atif/` and `run.json` when saved; `live/` raw step batches are omitted for ended-run sessions listed in `run.json` (not under `without_atif`) with an existing `atif/` file and `batches` equal to `trace_sessions.last_batch` (any batch numbered past `batches` stays) |
| `uploads/<group>/` | `group.json`, and each lane's masked `native.log` and `trajectory.json` |
| `refinement/` | the refinement service's own tar, unpacked; left out when it holds nothing |

- **Who:** the owner, signed in with a browser. Anyone else gets a 404, and an API key a 403.
- **Made while it is sent.** Nothing is stored, no job runs and nothing is charged or metered.
  The database session is closed before the first byte, after reading uploads and ended runs'
  sessions in one `trace_sessions` query.
- **Covered `live/` skip (STA-1772).** Before streaming the first byte, the app reads `run.json`
  for each ended run that has both `run.json` and `live/` files in the listing. It skips a
  session's `live/<session_id>/batches/<n>.jsonl` files (for `1 <= n <= batches`) only when the
  run has ended (`ended_at IS NOT NULL`), `(cli, cli_session_id)` is listed under `seats` (not
  under `without_atif`) with a safe existing `atif/` path, and `batches` equals the session's
  current `last_batch`. Open runs, missing or unreadable `run.json`, `without_atif` sessions,
  sessions whose `last_batch` moved past `batches`, and batches numbered past `batches` keep
  their `live/` files.
- **GCS trace reads (STA-1786).** The listing supplies each trace file's size and generation.
  A trace ZIP member up to 2 MiB takes one media GET. A larger member takes 1 MiB ranges
  through the listed size, with a shorter last range when needed. Each request checks the
  listed generation. The ZIP writer consumes the reads in listing order and starts up to
  16 chunks ahead. Closing the response cancels queued reads and waits for started ones.
  Workflow and single-run ZIPs use DEFLATE level 1.
  The archive test compares complete ZIP bytes and checks each object's range and generation
  requests independently of when the storage workers reach the fixture.
- **Whole or broken off.** A missing file, an uploaded trace that isn't its stored size, an unsafe
  name, a GCS trace that changed generation or does not match the listed length, or a service tar
  that stops before its end raises, and the server cuts the connection. The web client
  (`fetchWorkflowArchive`) reads the zip to its end in memory before it saves it.
- **The service first.** The app opens the service's tar before it answers, so a service that
  cannot be reached is a 503 and no zip. After a 404 the app asks the service for the workflow,
  and only an answer that it holds none counts as nothing to include. A copy of the app with no
  service address does not ask.
- What was [collected for the admins](#refinements-sessions-collected-for-the-admins) of the
  workflow's refinement jobs is not in the zip.
- An upload still `uploaded` or `converting` has only its unmasked original, so it is left out.

- **Single-run download (STA-1779).** `GET /workflows/{workflow_id}/runs/{run_id}/archive` gives
  the workflow's owner (signed in with a browser; 404 for non-owners or missing runs, 403 for API
  keys) one run as `run-<run_id>.zip`, free and unmetered, with no refinement service call. It
  reuses `read_ended_sessions(..., run_id=run_id)`, `prepare_archive_traces(..., scope_prefix=run_prefix)`,
  `archive_trace_members(..., member_prefix="")`, `_run_forms` and `zipped(..., whole=True)` via
  `RunArchive` and `RunArchiveResponse`, keeping STA-1786's generation-checked GCS reads and
  shielded `self._chunks.close` on exit or disconnect. It packs `README.md` (with the run's packed
  form) and the run's files directly under `run-<run_id>/`. `Download run (.zip)` renders owner-only
  in the run page header
  (`web/src/app/(app)/tasks/workflows/[workflowId]/runs/[runId]/workflow-run.tsx`) through
  `fetchWorkflowRunArchive` and `useZipDownload`, grouped beside `Source` when present.

Export workflow (.zip) is in the Level 1 Actions menu (`WorkflowManage`) and in the Level 2
workflow header's `⋯` menu (`WorkflowExportMenu`), both through `useWorkflowDownload`
(`web/src/components/workflow-download.tsx`).

## Live updates

`services/live_changes.py` registers three kinds:

- `trace_folder:<folder_id>` is a `rest` kind admitted by `readable_trace_folders`.
  It applies the routes' folder read rule at subscription time.
- `trace_folders:<user_id>` is a `self` kind for the folder list.
- `trace_run:<run_id>` is a `rest` kind admitted by `readable_trace_runs`, which applies
  `readable_trace_folders` to the run's workflow.

`notify_trace_run` queues `trace_run:<id>` when a run or session starts or ends and on each
stored batch, with `trace_session:<id>` beside it for a batch or an end. `trace_session` is
for a stream inside the server and is not a browser subject. When a run starts, ends or
reopens it also calls `notify_trace_folder`, so a runs list need not re-read on every batch.

**The runs list (STA-1143).** Each workflow's row on Hub › Workflows lists its runs,
grouped by lane and newest start first inside a lane, from `GET /workflows/{id}/runs`. A run
shows its name, running or ended, its session count, its tokens, its cost and
the date and clock time of its last event while open (relative once ended), and
links to `/tasks/workflows/<workflow_id>/runs/<run_id>`. The list is one `useInfiniteQuery`
under `workflowKeys.runs`, subscribed to `trace_folder:<workflow_id>` and, when `owned`, to
`gateway_calls:<user_id>` (including after runs end); Show more asks for
the next page with `before` set to the last run of the previous full page, and a
`trace_folder` or `gateway_calls` notice re-reads every page shown. Each row has its own `useQuery` under root key
`workflow-run-row` (outside `workflowKeys.runs`), seeded from the list row with
`initialDataUpdatedAt` and `staleTime: Infinity`, and displays whichever of the list row or
single-run read has the later `dataUpdatedAt`. While the displayed run has `ended_at === null`,
the row subscribes to `trace_run:<run_id>` and re-reads only that run with `fetchWorkflowRun`;
once it ends, the row keeps its place and drops that subscription, and a `trace_folder` notice
that reopens it restores the subscription. Nothing refetches on a timer.

**The run page header (STA-1308, STA-1147).** `/tasks/workflows/<workflow_id>/runs/<run_id>`
shows the run's cost after its tokens, followed by its length (`ended_at - started_at`, or
`last_event_at - started_at` when open, via `formatWorkflowRunDuration` / `formatDuration`;
omitted when invalid or negative) before `ended` or `updated`, and the same cost rule holds
on the runs list and session pane.
For the owner, a run or session with a matched `gateway_cost` whose `cost_usd` is non-null
renders that spend bare via `formatMeasuredUsage` and `formatRecordedCost` (`$0.00` for zero,
four decimals below `$0.01`, two decimals at or above `$0.01`), or
`<amount> known (<known>/<calls> calls)` when `cost_usd_known < call_count`, reusing the same
wording as Settings > API keys (which keeps `$0.0000` for zero). On the list and header, a
non-null `unmatched_estimated_cost_usd` renders separately beside it as `estimated <amount>`
and is never added into one number. While a run is open the header shows the date and clock
time of `last_event_at` in the viewer's time zone rather than a relative age; an ended run
keeps `ended` with a relative age, and each Sessions row shows the date and clock time of its
own `last_event_at` (`formatViewerTimestamp`). On the session pane, a Claude Code or Codex helper marked
`gateway_cost_included_in_parent` hides its own estimate with no note or caption while the run
has a known `gateway_cost.cost_usd`. When `gateway_cost` is absent or its `cost_usd` is null
(no priced call or overflow), and for shared readers, all three run consumers (`workflow-runs.tsx`,
`workflow-page-run.tsx`, and `workflow-run.tsx`) format the labelled estimate through
`formatWorkflowRunCostParts` and `formatWorkflowEstimatedCost` (omitted when null): bare
`estimated <amount>` when all sessions are priced or counts are absent, and
`estimated <amount> (<priced> of <total> sessions priced)` when
`0 < priced_sessions < total_sessions` (using `total_sessions ?? session_count`).
When run detail supplies a non-empty `agents` array, `WorkflowRunAgents`
(`workflow-run-agents.tsx`) renders a collapsible `Agents` rollup table below the header
(columns `Agent`, `Sessions`, `Steps`, `Tokens`, `Net tokens`, `Cache hit`, `Model calls`,
`Tools / errors`, `Duration` via `formatWorkflowTimeSpan`, and `Cost` via
`formatWorkflowEstimatedCost`; keyed by seat vs seatless CLI plus label) where each
agent expands inline to numbered session buttons (`1 of N`, `2 of N`, ...) that select
`?session=<session_id>`. When `agent.metrics` has `0 < measured_sessions < total_sessions`,
the `Sessions` cell adds `(<measured> measured)`. Absent metrics or null measure values
render `—`, `Tools / errors` renders `0` when `tool_calls == 0`, `<calls> / —` when
`tool_errors.value` is null (such as Codex), `<calls> / <errors>` when fully covered, and
`<calls> / <errors> (<covered>/<eligible>)` with a hover title when `0 < covered < eligible`;
`Net tokens` and `Cache hit` show clean formatted values with a neutral hover title when
`0 < covered < eligible` so split Claude Code replies (2 `model_calls`, 1 `usage_calls`)
never display error wording. The run header appends non-null `formatWorkflowRunMetricParts`
segments (`<n> net tokens`, `<pct>% cache hit`, `<n> model call(s)`, tool calls/errors, and
`<measured> of <total> sessions measured` when partial) after cost when `run.data.metrics`
is present, attaching matching hover titles to partial usage and tool-error segments. In `SessionPane`, `SessionChainNav` shows `<label> · Session <k> of <N>`
with `Previous session` and `Next session` buttons whenever the selected session belongs to an
agent with `session_ids.length > 1`. Stream `state` frames carry no gateway fields, so the
run page overlays REST session cost props onto `stream.transcript` so a stream frame never
wipes gateway cost or unhides a covered helper. For the owner only, the run page subscribes to
`gateway_calls:<user_id>` alongside `trace_run:<run_id>`, including after `ended_at` is set.
Because `gateway_calls:<user_id>` fires on any `gateway_call_records` statement for that user,
unrelated gateway calls also cause one event and one read per owned list or open owned run page,
throttled by `BATCH_SECONDS` (1 s) to at most about one read a second while the tab is visible
and held while hidden. A response that omits `estimated_cost_usd`, `gateway_cost`,
`total_sessions`, `priced_sessions`, `agents`, or `metrics` parses cleanly as absent, so a page newer than
its API shows the run instead of failing the read.

**End run** is on each open row for the owner, and on the run page for the owner. It posts
`{ "type": "workflow.run.ended", "version": 1, "lane", "run" }` to
`POST /workflows/{id}/end`, writing the run's one run-ended event (without a
`workflow_run_event_calls` row, since the owner is signed in rather than using a key; when
the lane is off, the refinement service starts nothing). A sharee sees the runs and no
button. The confirmation says it closes the run here and does not stop the agent: steps a
session still sends are saved, ending it can start refinement if the lane is on, and the run
stays ended. `add_batch` clears `ended_at` only when a batch carries `reopen: true`, so a
session that keeps sending without `reopen: true` leaves the run ended. Ending a run that
already ended returns the first end time with no error, and records the run's one run-ended
event if none was written yet (for example after a plain end or closing session). On a workflow's
lane page, an ended run the service has no record of shows "End report missing", and the owner gets
**Send end report** there (`EndRun` with `variant="report"`), which posts the same body, confirms with
its own wording, and shows "End report sent" once the post succeeds (STA-1864). A second post records
nothing new, since the run keeps one event.

**Where a run starts and stops.** With `SE_WORKFLOW_RUN` set, `se workflow done` ends that
run in the lane `SE_WORKFLOW_LANE` names, or in `default` when `SE_WORKFLOW_LANE` is unset, so
a named run in another lane needs both. Without a run name, the calling session
selects the run. With no session variable, `done` ends the project's sole open run
or lists the choices if several are open. A lane override narrows the search.
A run name joins the run that already has it, even one that has ended, and that run stays ended
until a batch with `reopen: true` arrives, so a new run needs a new name.

`se workflow hook <cli> --session-start` drops `SE_WORKFLOW_*` where any hook of a
shared-server CLI does, reads the full stdin payload, finds the project with `hook_cwd()`, and
prints the CLI's context JSON for `run_end_instruction(cli)`. It prints nothing for Grok,
sub-agents, named runs, projects that are off or unconnected, or a workflow without a key
(`Settings.has_key()`, the uploader's own check). It pipes the original bytes to the detached
uploader when `session_start_uploads` is true. That is `False` for Pi, whose `session_start`
event already wakes it: there `before_agent_start` runs `--session-start` with a 2-second
limit, asks once more at the next prompt if the call failed, and asks again after
`session_compact`.
`se workflow connect --cli grok` prints the same words for `AGENTS.md`.

`notify_trace_folder(session, folder_id)` queues `trace_folder:<id>` and one
`trace_folders:<user>` for the owner and each sharee. Its SQL reads those
readers when the statement runs, and the notices go out at commit. The order
decides who hears a write:

- Create, rename and share call it after their write, so a new sharee hears the
  share.
- Folder delete, group delete and unshare call it before their delete, so the
  removed reader still hears the removal.

A write that adds a group or moves its status (upload finalize, the conversion
worker) must queue `trace_folder:<folder_id>`, through this helper or the bare
key.

What re-reads on each notice:

- The section re-reads the folder list on `trace_folders:<viewer>`.
- It re-reads each folder on that folder's `trace_folder:<id>`.
- The group page re-reads on its folder's subject.

If a share is revoked or its recipient becomes an admin or dev, an open
stream can still report the folder ID and the timing of changes until the
tab drops the subscription or reconnects. The notice contains no trace data.
The next read of that folder returns 404. On unshare, the `trace_folders:<sharee>`
notice makes the page reload the list and drop the folder's subscription.

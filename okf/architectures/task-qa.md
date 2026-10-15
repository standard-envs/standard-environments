---
type: architecture
title: "Task QA conversations"
description: "Private, selected-evidence chat and approved prompt comparisons."
resource: "services/api/src/ge_api/routers/task_qa.py"
status: draft
tags: [architecture, task-qa, plugins]
sources:
  - "okf/architectures/prompt-workspaces.md"
  - "okf/architectures/run-submission.md"
depends_on: []
covers:
  - "images/plugin-run/Dockerfile"
  - "infra/gcpbatch/main.tf"
  - "infra/main-vm/env.example"
  - "packages/ge-core/src/ge_core/conversation.py"
  - "packages/ge-core/src/ge_core/conversation_harness.py"
  - "packages/ge-core/src/ge_core/claude_conversation.py"
  - "packages/ge-core/src/ge_core/claude_usage.py"
  - "packages/ge-core/src/ge_core/conversation_tools.py"
  - "packages/ge-core/src/ge_core/bundle.py"
  - "packages/ge-core/src/ge_core/pinned_clis.py"
  - "packages/ge-core/src/ge_core/pinned_clis.toml"
  - "packages/ge-core/src/ge_core/plugin_exec.py"
  - "packages/ge-core/src/ge_core/plugin_session.py"
  - "packages/ge-core/src/ge_core/run_plugins.py"
  - "packages/plugins/task-qa/README.md"
  - "packages/plugins/task-qa/plugin.toml"
  - "packages/plugins/task-qa/src/app/instruction.md"
  - "packages/plugins/task-qa/src/config/fetch-rules.toml"
  - "packages/plugins/task-qa/src/plugin/skills/task-qa/SKILL.md"
  - "services/api/migrations/versions/20261013_task_qa.py"
  - "services/api/src/ge_api/db/schema_revision.py"
  - "services/api/src/ge_api/db/tables/__init__.py"
  - "services/api/src/ge_api/db/tables/task_qa.py"
  - "services/api/src/ge_api/deps.py"
  - "services/api/src/ge_api/main.py"
  - "services/api/src/ge_api/routers/run_groups.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/api/src/ge_api/routers/task_qa.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/api/src/ge_api/services/authoring.py"
  - "services/api/src/ge_api/services/plugin_runs.py"
  - "services/api/src/ge_api/services/prompt_workspaces.py"
  - "services/api/src/ge_api/services/task_qa.py"
  - "services/api/src/ge_api/services/task_qa_proposals.py"
  - "services/api/src/ge_api/services/task_qa_tools.py"
  - "services/api/src/ge_api/services/trial_projection.py"
  - "services/api/src/ge_api/task_qa_schemas.py"
  - "services/api/src/ge_api/workspace_errors.py"
  - "services/worker/src/ge_worker/main.py"
  - "services/worker/src/ge_worker/settings.py"
  - "services/worker/src/ge_worker/task_qa.py"
  - "services/worker/src/ge_worker/workflows/dispatcher.py"
  - "services/worker/src/ge_worker/workflows/task_qa.py"
  - "web/src/app/(app)/task-qa/[sessionId]/turns/[turnId]/sources/[sourceId]/page.tsx"
  - "web/src/app/(app)/task-qa/[sessionId]/turns/[turnId]/sources/[sourceId]/source-view.tsx"
  - "web/package.json"
  - "web/src/app/(app)/benchmarks/custom/[id]/custom-benchmark-detail.tsx"
  - "web/src/app/(app)/runs/benchmark-run-launcher.tsx"
  - "web/src/app/(app)/settings/plugins.tsx"
  - "web/src/app/(app)/tasks/[id]/inspect/hero-task-inspector-view.tsx"
  - "web/src/app/(app)/tasks/[id]/inspect/page.tsx"
  - "web/src/app/(app)/tasks/[id]/inspect/task-inspector.tsx"
  - "web/src/app/(app)/tasks/page.tsx"
  - "web/src/app/(app)/tasks/selection-run.tsx"
  - "web/src/components/task-qa.tsx"
  - "web/src/components/task-qa/workspace.tsx"
  - "web/src/components/task-qa/conversation.tsx"
  - "web/src/components/task-qa/transcript.tsx"
  - "web/src/components/task-qa/evidence-picker.tsx"
  - "web/src/components/task-qa/experiment.tsx"
  - "web/src/components/task-qa/types.ts"
  - "web/src/data/client.ts"
  - "web/src/data/dataset-client.ts"
  - "web/src/data/plugin-settings-client.ts"
  - "web/src/data/run-groups-client.ts"
  - "web/src/data/task-qa-client.ts"
---

Task QA appears in My Tasks and private benchmark pages for admins. Private
benchmarks show it as a tab after Prompts, with the chat inline and retained when
switching tabs. My Tasks keeps its floating panel. Settings →
Plugins selects Codex or Claude Code, its model, effort and credential; Off disables new turns
and stops active runtimes. The settings form normalizes a saved Everyone launch
value to Admins only for conversational plugins, matching the choice it submits.
Public entry points and other harnesses are deferred. Settings offer only harnesses
with an installed conversation adapter, native trace patterns and a Harbor converter.
The same capability check rejects unsupported settings and session creation.
Changing the harness or credential applies to new conversations; existing sessions
keep their frozen credential while it remains healthy and its owner active.
Off, clearing the configured credential, and credential revocation still stop them.
The conversation itself is not an evaluation task or a run-analysis report.
Repository-backed benchmarks use prompt workspaces; ordinary private collections
use their tasks' drafts and do not require a GitHub connection.

## Conversation and evidence

The resizable assistant-ui panel keeps GE-owned messages and ordered SSE events.
Closing or refreshing the page does not cancel a turn. Request UUIDs deduplicate
messages; sequence numbers replay events without duplicating text. Stop interrupts
the native turn and preserves the conversation. A closed SSE transport reconnects
from the last delivered event; older history responses cannot rewind streamed text. A saved scope revision belongs to
each turn. Changing the task, run, report or editable-file selection requires Apply.
While Apply saves, evidence controls and Send stay disabled until the saved revision
loads. Rejected actions refresh saved state, including evidence-revision conflicts.
Context events update the selection directly; history can advance its revision
without rewinding text that arrived while the request was in flight.
Tasks need not be runnable to be discussed. Opening QA loads benchmark member
choices on any tab; unopened Runs and Prompts views keep their lazy loading.
Blocked browser storage does not prevent creating or selecting a conversation;
only restoring the last selected conversation requires local storage. Task-run
pages support both directions and preserve checked runs across pages.

Only the conversation owner may read or change it, including when the caller is
another admin. The history picker returns only the owner's session IDs and titles;
older pages remain reachable through Load older conversations. Opening a
conversation rechecks all current and historical evidence scopes.
SSE rechecks those scopes before every event batch and every 15 seconds while idle.
An idle runtime poll checks the owner and credential; claiming or returning a turn
also rechecks historical evidence. Completed groups freeze their job membership and displayed aggregates;
saved reports freeze their manifest. Later retries cannot silently change a turn's
evidence. Each selected execution also freezes its task manifest, draft revision
and injected skill-overlay identity. Task file tools accept `job_id` and require it
when selected arms differ. Injected skills use the separate `skill_overlay` source;
a changed or missing binding refuses the read instead of falling back to published
bytes. Explicit task selections without runs continue to read the published bundle.
Missing artifacts and unavailable cost remain unknown. Scalar rewards
retain their existing authority, separate from execution errors and rubric detail.

The trial API and QA tools share `services/trial_projection.py` for authorized
trial detail, including reward authority, redaction and grading-retry eligibility.
QA and prompt-workspace routes share HTTP error translation in `workspace_errors.py`.
Tools list files separately from reading them. Each read records its source IDs,
path, digest and available step/session identity. Trial outcome pages record each
trial URL and a digest of its returned projection. Task-file citations retain their
job, revision, manifest and source namespace. Executed task-file citations open a
read-only source view bound to the turn and exact file identity; advancing the draft
does not change the displayed bytes. The view reauthorizes the owner and frozen
source before each page. Prompt reads also retain exact bytes in shared CAS,
including reads without a proposal. Their turn-bound source view preserves path,
kind, digest, size and repository commit where available, and scrubs displayed text.
Later approval or workspace edits cannot change those cited bytes. Published task citations open the read-only inspector at
the file. Text reads are paginated, bounded to 32 MiB per artifact;
ATIF pages contain at most 20 steps and 48,000 characters, with further reads for
large steps. There is no 20-report selection cap. The model receives selected IDs,
then retrieves evidence through the broker rather than receiving all stored run data.

## Runtime and storage

`TaskQaWorkflow` owns one deployment-scoped session generation. The dispatcher
claims queued sessions, creates a generation capability and launches the existing
Cloud Run plugin job. The API stores only the capability hash. The trusted parent
holds the broker capability; the sandboxed harness process receives only its provider
credential and registered evidence/proposal tools. Shell, browser and web search
tools are disabled by the pinned session command. Evidence text remains untrusted
model input.

The image installs pinned Codex 0.159.2, its separately checksummed code-mode
host, and Claude Code 2.1.296 into `/opt/ge/conversation-clis`. One-shot Codex keeps
its existing runtime; Claude one-shot plugins use the pinned fallback binary.
`ConversationHarness` defines open/resume, turns, interrupt and close. Codex uses
App Server; Claude uses its streaming control protocol with an SDK MCP server over
stdio. Claude disables built-in tools and accepts only the declared GE broker tool.
Stop cancels pending tool handlers before another turn may use the process.
Both adapters stay warm for ten idle minutes and checkpoint each turn. A later
generation resumes the native thread; Claude restores its transcript under the new
HOME's project path on a worker thread. Cancellation waits for that copy to finish
before HOME cleanup. Model and effort remain frozen for the session. Empty checkpoints do not publish
a preallocated native ID, so failure before the first transcript remains recoverable.
An accepted turn ending completed or interrupted requires changed native content
before acknowledgement. Each turn
fingerprints masked native content after restore/open using temporary files inside
the owned session HOME; retained digests must include
new content. Path moves, auth rotation and ATIF changes cannot make stale history
fresh. Both terminal outcomes allow a bounded two-second grace period for new native
content before conversion/upload; unchanged traces then fail the turn. Fingerprint
workers drain on cancellation before HOME cleanup. Fingerprinting, native resume
and checkpoint staging share `thread_work.shielded_thread` for this lifecycle. Failed-turn recovery still
retains partial evidence. An accepted turn stopped before any native write fails
closed after the grace period; Stop consumed before dispatch remains interrupted
without a checkpoint because no native turn ran. This gate does not prove every terminal line has flushed
or establish a stronger native protocol durability guarantee.
A missing transcript for an established thread still refuses resume. Claude result
errors retain their explanation as text through the same result-text projection as
one-shot plugins, joining native error lists with newlines. Native tool results
complete activity by their tool-use ID and original name; successive text blocks
retain paragraph breaks.
API keys and raw Claude subscription tokens enter only the sandbox child's
environment through a private credential file. Codex retains its auth.json flow.
Claude subscription refresh is not implemented because the credential vault stores
an access token, not a refresh bundle. Workers refresh only provider/kind pairs in
`credentials.REFRESHABLE`, so raw Claude tokens are launched without a Codex refresh.
A generation exits after 110 minutes, before Cloud Run's two-hour job limit.
The worker polls revocation and execution status and deletes the generation secret
on completion. Lost launch responses recover the saved execution handle. Each turn
has the plugin timeout and the remaining runtime limit; Stop allows ten seconds
for the native interrupt before failing the stalled turn. Stop during startup
invalidates its capability; a racing launch or subsequent poll cancels that execution. Evidence reads release
the session lock during storage I/O and check the lease and Stop state again
before returning. Refreshed credentials are retained on idle and error exits.
Command setup, restoration, streaming and checkpoint publication have named helpers;
turn dispatch owns its watcher cancellation, failure recovery retains partial
evidence, and the session loop owns final resource cleanup. Detached tool replies
retrieve their exceptions and report only the exception type as a transport error;
expected cancellation stays quiet. A native stdout
disconnect raises through failure cleanup, which retains available traces and
records the failed turn before the generation exits. A failed recovery checkpoint
logs its exception type without suppressing the failed-turn and idle events.
The failed-turn message reports evidence recovery failure when saving raises;
it does not promise retained evidence when optional recovery returns without artifacts.
Failed events retain scrubbed
error details; history, exports and the transcript project the reason alongside
any partial answer without changing usage or evidence records.

Masked native rollouts and Harbor ATIF conversions live in shared CAS. The layered
checkpoint includes both, rooted by `task_qa_sessions.checkpoint_digest`; restore
copies only native rollout files matching the pinned CLI trace patterns. Auth files and symlinks are excluded. An ATIF
conversion failure preserves the native checkpoint and records `atif_status` on
the native artifact. The chat labels failed conversions and exports retain that status.
Each matching main or subagent trace is converted separately through Harbor;
GE does not copy Harbor converters or use Harbor to execute chat turns. Checkpoint masking, conversion,
hashing and cleanup run off the event loop; cancellation drains the staging worker
before deleting its files. Exports contain conversation,
evidence, feedback, usage and artifact links; nothing automatically enters training.
Chat token usage is recorded separately from evaluation spend. Claude prompt totals
include cache reads and writes; both conversation and one-shot modes use shared
`cached_input_tokens` and `cache_write_input_tokens` fields for those portions.

The schema retains whole selection snapshots, native usage/artifact records,
events and proposal/comparison receipts as JSON documents. SQL never queries
inside them. Ownership, status, lease generation, sequence and approval identity
remain relational columns. The category-B guard names these exact document columns;
the execution-host allowlist confines checkpoint materialization to the Cloud Run job.

## Prompt changes and comparisons

Only explicitly selected `instruction.md`, `steps/<step>/instruction.md` and skill
Markdown/text files are editable. Templates, code, graders, rubrics and environment
configuration are excluded. A proposal stores its original digest, replacement
bytes and exact diff. Approval compares every base before writing the existing
draft/workspace transaction. Proposal orchestration uses public workspace
synchronization and draft-inspection operations. A stale base refuses the whole approval. Proposal
creation and repeated approvals cannot silently rewrite a manual edit.

Configure comparison freezes exact draft revisions, skill overlays and task IDs.
For My Tasks and ordinary collections, the task set comes from the proposing
turn's saved scope, so later evidence changes cannot alter the comparison.
The review shows all prompt differences in those arms, including existing workspace
edits. Code/grading edits and unlisted skill changes refuse preparation. The existing
launcher accepts one target version for QA and submits committed and edited arms
with the same model, effort, judge,
repetitions and lane; the API verifies that equality and the frozen references.
At least one selected task must be affected by the proposal. The proposal retains
the comparison and run-group links. An approved edit is not evidence of improvement;
inspect the completed evaluations before using the existing manual PR flow.

## Deployment and validation

Set `GE_WORKER_TASK_QA_API_URL` in `/etc/ge/control-plane.env` to the API address
reachable from the Cloud Run job and using the same database and artifact storage
as its control worker. The callback authenticates the session generation capability,
not a browser cookie; the worker still dispatches only its deployment's sessions.
A local worker using the shared Cloud SQL database and GCS may use the hosted
callback without exposing the local development identity bridge. Isolated local
databases require their own reachable callback. Existing plugin-run
project, job, service-account, CAS and Secret Manager configuration is required.
The worker secret-management IAM condition admits both `ge-plugin-` analysis
secrets and `ge-task-qa-` conversation-generation secrets; no other prefix is added.
On `dev.general-environments.ai`, the tunnel routes only
`^/task-qa/runtime/[0-9a-fA-F-]{36}/[0-9]+/(next|events|tools)$` to the hosted API
at `http://127.0.0.1:8001`. Other paths keep the web service and its sign-in boundary.
Set `GE_WORKER_TASK_QA_API_URL=https://dev.general-environments.ai` in the
control-plane Secret Manager env and recreate the worker after changing it.
No production runtime depends on a developer machine. Enabling Settings alone does
not deploy the updated image or supply the worker's API URL.

Focused API, worker, harness and UI tests cover duplicate events, ownership,
revocation, stale approval, exact revisions, fixed judge settings, native interruption,
checkpoint privacy and restoration of the panel. Local real-model acceptance uses
an isolated test database and a local broker adapter; it does not prove Cloud Run
network reachability or a deployed production image. See the plugin's acceptance
record for the executed cases and their limits.

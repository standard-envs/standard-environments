---
type: architecture
title: "Task QA conversations"
description: "Private evidence chat, prompt comparisons and evaluated skill revisions."
resource: "services/api/src/ge_api/routers/task_qa.py"
status: draft
tags: [architecture, task-qa, plugins]
sources:
  - "okf/architectures/prompt-workspaces.md"
  - "okf/architectures/run-submission.md"
  - "okf/architectures/task-qa-comparisons.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/skill_refinement_discussion.py"
  - "services/api/tests/test_skill_refinement_execution_display.py"
  - "services/worker/src/ge_worker/plugin_runs.py"
  - "web/src/components/task-qa/selector-divider.tsx"
  - "web/src/components/task-qa/refinement-dialogue.test.tsx"
  - "services/api/src/ge_api/routers/task_qa_sessions.py"
  - "services/api/src/ge_api/services/task_qa_commands.py"
  - "services/api/tests/test_task_qa_commands.py"
  - "services/api/migrations/versions/20261105_task_qa_commands.py"
  - "services/api/src/ge_api/services/task_qa_prompt_discovery.py"
  - "services/api/src/ge_api/services/task_qa_prompt_types.py"
  - "services/api/src/ge_api/services/task_qa_prompt_reads.py"
  - "services/api/src/ge_api/services/task_qa_approval.py"
  - "services/api/tests/task_qa_prompt_concurrency_support.py"
  - "services/api/tests/test_task_qa_prompt_selection.py"
  - "web/src/components/task-qa/benchmark-start.test.tsx"
  - "web/src/components/task-qa/evidence-selection.ts"
  - "web/src/components/task-qa/evidence-picker.test.tsx"
  - "web/src/components/task-qa/test-setup.tsx"
  - "images/plugin-run/Dockerfile"
  - "infra/gcpbatch/main.tf"
  - "infra/main-vm/env.example"
  - "packages/ge-core/src/ge_core/skill_refinement.py"
  - "packages/plugins/skill-refinement/plugin.toml"
  - "packages/plugins/skill-refinement/README.md"
  - "packages/plugins/skill-refinement/src/plugin/skills/skill-refinement/SKILL.md"
  - "packages/plugins/skill-refinement/src/scripts/check.py"
  - "packages/plugins/skill-refinement/src/app/instruction.md"
  - "packages/plugins/skill-refinement/src/config/fetch-rules.toml"
  - "services/api/src/ge_api/services/skill_refinement.py"
  - "services/api/src/ge_api/services/skill_refinement_targets.py"
  - "services/api/src/ge_api/refinement_schemas.py"
  - "services/api/src/ge_api/db/tables/skill_refinements.py"
  - "services/api/migrations/versions/20261014_skill_refinement.py"
  - "services/api/migrations/versions/20261015_merge_refinement_and_metrics.py"
  - "services/api/migrations/versions/20261015_merge_refinement_and_benchmark_snapshots.py"
  - "services/api/migrations/versions/20261015_merge_refinement_and_harness_quota.py"
  - "services/api/migrations/versions/20261015_merge_refinement_and_analysis_usage.py"
  - "web/src/components/task-qa/refinement.tsx"
  - "web/src/components/task-qa/timeline.tsx"
  - "web/src/components/task-qa/timeline.test.ts"
  - "web/qa/task-qa-short-pane.check.js"
  - "web/src/components/task-qa/prompts-draft-review.tsx"
  - "packages/ge-core/src/ge_core/conversation.py"
  - "packages/ge-core/tests/test_conversation.py"
  - "packages/ge-core/src/ge_core/conversation_harness.py"
  - "packages/ge-core/src/ge_core/claude_conversation.py"
  - "packages/ge-core/src/ge_core/claude_usage.py"
  - "packages/ge-core/src/ge_core/agy_checkpoint.py"
  - "packages/ge-core/src/ge_core/agy_conversation.py"
  - "packages/ge-core/src/ge_core/agy_mcp_bridge.py"
  - "packages/ge-core/src/ge_core/agy_usage.py"
  - "packages/ge-core/tests/test_agy_checkpoint.py"
  - "packages/ge-core/tests/test_agy_checkpoint_security.py"
  - "packages/ge-core/tests/test_agy_checkpoint_streaming.py"
  - "packages/ge-core/tests/test_agy_checkpoint_schema.py"
  - "packages/ge-core/tests/test_agy_checkpoint_freshness.py"
  - "packages/ge-core/tests/test_agy_conversation.py"
  - "packages/ge-core/tests/test_agy_trace_responsiveness.py"
  - "packages/ge-core/tests/test_plugin_atif_limits.py"
  - "packages/ge-core/src/ge_core/conversation_tools.py"
  - "packages/ge-core/src/ge_core/bundle.py"
  - "packages/ge-cli-core/src/ge_cli_core/task_layout.py"
  - "packages/ge-core/src/ge_core/pinned_clis.py"
  - "packages/ge-core/src/ge_core/pinned_clis.toml"
  - "packages/ge-core/src/ge_core/plugin_exec.py"
  - "packages/ge-core/src/ge_core/plugin_atif.py"
  - "packages/ge-core/src/ge_core/native_trace.py"
  - "packages/ge-core/tests/test_trace_module_boundaries.py"
  - "packages/ge-core/tests/test_agy_mcp_bridge.py"
  - "packages/ge-core/tests/test_agy_broker_lifecycle.py"
  - "packages/ge-core/tests/test_agy_event_shapes.py"
  - "packages/ge-core/src/ge_core/plugin_session.py"
  - "packages/ge-core/tests/test_plugin_session.py"
  - "packages/ge-core/tests/test_plugin_session_review.py"
  - "packages/ge-core/src/ge_core/run_plugins.py"
  - "packages/plugins/task-qa/README.md"
  - "packages/plugins/task-qa/ACCEPTANCE.md"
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
  - "services/api/src/ge_api/plugin_inputs.py"
  - "services/api/src/ge_api/services/analyses.py"
  - "services/api/src/ge_api/services/prompt_workspaces.py"
  - "services/api/src/ge_api/services/task_qa.py"
  - "services/api/src/ge_api/services/task_qa_wakes.py"
  - "services/api/src/ge_api/services/task_qa_expiry.py"
  - "services/worker/tests/test_task_qa_expiry.py"
  - "services/api/src/ge_api/services/task_share_invalidation.py"
  - "services/api/tests/test_task_qa_wakes.py"
  - "services/api/src/ge_api/services/task_qa_analyze.py"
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
  - "web/src/app/(app)/settings/settings-sections.ts"
  - "web/src/app/(app)/settings/settings-surface.tsx"
  - "web/src/app/(app)/tasks/[id]/inspect/page.tsx"
  - "web/src/app/(app)/tasks/[id]/page.tsx"
  - "web/src/components/task-sections/task-sections.tsx"
  - "web/src/app/(app)/tasks/page.tsx"
  - "web/src/app/(app)/tasks/selection-run.tsx"
  - "web/src/components/task-qa.tsx"
  - "web/src/components/benchmark-details.tsx"
  - "web/src/components/task-qa/conversation-title.ts"
  - "web/src/components/task-qa/workspace.tsx"
  - "web/src/components/task-qa/conversation.tsx"
  - "web/src/components/task-qa/transcript.tsx"
  - "web/src/components/task-qa/conversation.module.css"
  - "web/src/components/task-qa/evidence-picker.tsx"
  - "web/src/components/task-qa/group-picker.tsx"
  - "web/src/components/task-qa/analyze-selection.tsx"
  - "web/src/data/task-qa-analyze.ts"
  - "web/src/lib/leaderboard-group-selection.ts"
  - "services/api/src/ge_api/services/task_qa_choices.py"
  - "web/src/components/task-qa/experiment.tsx"
  - "web/src/components/task-qa/types.ts"
  - "web/src/components/four-row-scroll.tsx"
  - "web/src/components/four-row-scroll.test.tsx"
  - "web/src/data/client.ts"
  - "web/src/data/dataset-client.ts"
  - "web/src/data/plugin-settings-client.ts"
  - "web/src/data/run-groups-client.ts"
  - "web/src/data/task-qa-client.ts"
---

Task QA appears in private benchmark pages as a tab after Prompts, for the benchmark's
owner or an admin whom its launch switch lets in (see Who may chat),
with the chat inline and retained when switching tabs. My Tasks has no floating
Task QA entrypoint; conversations begin in the benchmark or eval-set context. Settings →
Plugins selects Codex, Claude Code or Antigravity CLI, its model, effort and credential; Off disables new turns
and stops active runtimes. The settings form offers Everyone, Admins only and Off for a
conversational plugin, as for a one-shot one (2026-11-12).
Public entry points and other harnesses are deferred. Settings offer only harnesses
with an installed conversation adapter, native trace patterns and a Harbor converter.
The catalog harness `antigravity-cli` resolves to the pinned `agy` binary through
the registry row's existing Harbor agent identity. Run analysis, Skill refinement
and Task QA share that mapping without importing the catalog back into the registry.
Antigravity keeps its own OAuth subscription, live model and effort choices.
The same capability check rejects unsupported settings and session creation.
In the Plugins grid, Harbor checks follows the plugin tiles and reads its own settings.
Both kinds of detail page have an All plugins control above the form.
Dividers separate recent runs. The recent-runs list fits four collapsed summaries; older rows and expanded report files scroll
inside that viewport, which adjusts when summaries wrap and counts the list's own row gap
between rows (`FourRowScroll`), so a fourth row is never clipped; in a table, a visible caption
counts with the header (2026-10-19), and `grid` mode groups multi-column cards into visual rows
with the list's vertical padding (`paddingTop`, plus `paddingBottom` when all rows fit). Its default
four rows are exported as `FOUR_ROW_SCROLL_DEFAULT_ROWS` for callers that prioritize row reads.
Settings navigation lives in the contextual Settings sidebar (inside the navigation drawer on narrow screens), and the plugin content stays within its column.
Settings passes the `GE_WEB_OPEN_SIGN_UP` flag to People; Plugins does not use it.
Settings → Activity (owner only, 2026-11-05) counts conversational sessions by `plugin` and status,
next to run plugins and skill2env. It reads the session rows as they are and writes nothing
(`services/activity.py`, `okf/architectures/gcp-control-plane.md`).
Changing the harness or credential applies to new conversations; existing sessions
keep their frozen credential while it remains healthy and its owner active.
Off, clearing the configured credential, and credential revocation still stop them.
On Everyone a session runs on its starter's own pick, so clearing the card's credential stops no session.
A session on a CLI API proxy receives the selected endpoint and client key
for each generation. It uses no platform gateway route.
A session on an ordinary API key goes through the platform gateway like a plugin run
(2026-11-07), the key being any provider's the gateway can call: where the deployment has no
gateway or user-funded routing is off, `create_session` refuses it (409), and a generation whose
session has no route (created before the rule) fails with "start it again". `create_session` freezes a `plugin_run_gateway_routes` row keyed on the
session id and the `default` role (a conversational plugin has no roles) with the key's admitted price, and each generation's launch mints a fresh gateway
key for the CLI's model into the generation secret, revoking the previous generation's key.
The order carries `gateway_base_url`, and the runtime sets the CLI's gateway address from it.
A replacement credential must still list the selected model. The price and fee
are optional, and their age does not prevent resuming a session. Finish revokes the key only
when its generation is still current, under the session lock the next launch takes
(`okf/architectures/platform-gateway.md`). A release step after finish (`task_qa_release_gateway`,
behind `task-qa-release-gateway-after-finish-v1`) repeats the revoke and raises while a key is
live, so a refused revoke retries that step alone on `STEP_RETRY` and logs one ERROR from its sixth
try (a heartbeat marks it sent). Once the key is released, the gateway cleanup pass
deletes the login entry its revoke or re-key made stale.
The conversation itself is not an evaluation task or a run-analysis report.
Repository-backed benchmarks use prompt workspaces; ordinary private collections
use their tasks' drafts and do not require a GitHub connection.

## Conversation and evidence

The resizable assistant-ui panel keeps GE-owned messages and ordered SSE events.
In private benchmark tabs, chat fills the remaining workspace height. The divider above
the tabs resizes benchmark details with pointer or arrow keys; Expand workspace hides
them, Show details restores them, and Reset layout clears the per-user, per-benchmark
height preference. The Task QA tab keeps that preference under its own key and starts
collapsed, so opening it never inherits another tab's height. Show details there stores
natural height.
Public benchmarks have no equivalent repository-details panel or Task QA tab, so this
resize control is private-only.
The conversation is one terminal window in the mono family on the app's theme tokens,
so it follows light and dark. It has a 1px border with 12px corners, sits 12px inside its
pane, has the page's own near-black as its screen in dark mode and white in light mode, and has a title bar naming the
plugin and the conversation (`TerminalTitle` in `conversation.tsx`). The start view before a conversation exists is the
same window. Each message is a bordered bubble (`.turn`, `.userMessage` and `.assistantMessage`
in `conversation.module.css`). The person's message is on the right on a blue tint, after a
`>` prompt. The agent's answer is on the left in a neutral bubble, under the plugin's name in
the model color. The composer is a box with a 1px border, and the border turns blue on focus.
Task QA and the Benchmark builder share this view.
The transcript is one centered column between the header and the composer. Each answer
keeps its sources in a collapsed `Sources · N` disclosure and shows its `Useful` and
`Needs work` feedback buttons directly beneath the answer, so evidence reads per message
while feedback stays accessible without expanding sources. While the floating drawer is
open, Tab pressed inside it wraps at its first and last control (`trapTab`), except in the
portalled Width popover, and the trigger it covers leaves the tab order until it closes
(`workspace.tsx`). Revision cards and
prompt proposals render in the transcript where they were prepared, ordered by server
timestamps (`timeline.tsx`): a revision follows the last saved turn at or before its
`created_at`, and one with no timestamp yet is the newest item. The current revision is
open and takes focus; earlier ones are collapsed and mount their card on opening. The rail
keeps the index of revisions, with a link to each inline card. The status line under the
composer carries the model and the connection status (`Connecting…` before the first stream
opens, `Reconnecting…` only after a drop; a refused stream is reopened after 2 s doubling to
30 s with jitter, back to 2 s once it opens). The header carries an Export menu holding the
conversation bundle and trace downloads. The evidence rail and the header stay in the
surrounding chrome.
The single composer selects Ask a question or Refine skills without clearing its text.
Send and Stop swap in one place, Stop showing only while a turn is queued or running.
The composer mode and the rail's visibility and width survive switching conversations.
Refine skills opens the selector rail and skill-file controls. Send continues the
conversation with a refinement intent; Prepare proposal separately freezes the draft
objective and saved discussion. Nonempty composer text takes precedence over the saved
refinement objective; completed, failed and interrupted refinement turns supply that
fallback after Send clears the composer. Ordinary questions
remain background discussion and do not replace that objective; without a saved
refinement message, preparation requires an explicit objective. Objectives over 16,000
characters disable Prepare with guidance to enter a concise objective; the saved
discussion remains unchanged. Launch and reviewed
application remain separate
actions. Preparation waits for the active discussion to finish or be stopped. The evidence group's Tasks
list names a task whose org is an account's user id by the person's saved name, with the raw `org/name` on hover
(one `usePersonNames` read for the inventory's orgs; `okf/architectures/ui-lab-consoles.md`); the saved
context holds task ids and is unchanged. Evidence selectors and skill
files/history occupy a scrolling left rail beside the transcript, and the attached-evidence
summary lives at the top of that rail. Hide selectors gives chat the full width and moves
the summary's counts into the header beside Show selection, so nothing sits between the
transcript and the header. The summary reads the saved context, independently of staged
selector changes.
If the pane is shorter than its summary and composer, the conversation column keeps
a vertical scroll fallback so Send and Stop remain reachable; the transcript retains
its independent scrollbar at normal heights. `web/qa/task-qa-short-pane.check.js` checks
actual column overflow, bottom scroll position and action reachability after
scrolling the column to the bottom; a non-overflowing setup cannot pass the short-pane check.
Runs, tasks and reports are attached evidence; prompt proposal permissions and
editable refinement skill files are labeled separately. The skill-file list shows six
rows before it scrolls; each folder's header stays pinned with its ticked count, and its
files are named below the folder they share, wrapping at slashes. Narrow workspaces collapse
the rail by default; opening it reveals a bounded drawer over the upper transcript
without reducing chat height. Short chat panes can scroll to reach the composer.
Edit selection moves focus to Hide selectors; hiding the rail returns it to Edit selection.
Automatic compact collapse returns focus there only when the rail held focus.
The panel observer owns the compact breakpoint; CSS follows its data attribute.
A keyboard-focusable separator resizes the selection rail with captured pointer
movement, left/right arrows, Home and End. It clamps the rail to available workspace
width, preserves the chosen width across hide/show, and returns focus to Edit selection
when compact mode hides the focused divider. Selectors and transcript scroll separately;
wheel overscroll does not move the other pane.
`web/qa/task-qa-drawer.check.js` checks actual narrow-screen geometry in a browser;
jsdom tests cover selection state and focus, not rendered positioning.
Closing or refreshing the page does not cancel a turn. Request UUIDs deduplicate
messages; sequence numbers replay events without duplicating text. Stop interrupts
the native turn and preserves the conversation. A closed SSE transport reconnects
from the last delivered event; older history responses cannot rewind streamed text. A saved scope revision belongs to
each turn. Changing the task, run, report or editable-file selection requires Apply.

New benchmark conversations use the active shared leaderboard group and available
tasks when no Analyze selection is staged. An unavailable group blocks creation;
an oversized group opens the existing evidence picker before any session is created.
All group sources stay staged locally with their actual run and job-plus-trial counts
and limits; an explicit nonempty selection within capacity enables creation.
Model-only narrowing preserves the current task scope; explicit task filters replace
that scope and All tasks restores it. Prompt permissions stay selected. These choices preserve
saved group and execution settings. Run evidence within capacity supplies its own
task scope and permits creation while benchmark member discovery is pending or
failed. Oversized selections and task-only starts wait for member discovery;
failures expose Retry benchmark tasks. Creation refreshes run evidence; a failed
refresh or newly empty group cannot use its older evidence. An empty benchmark
can discuss selected Prompts files. When `blocked` is `pick` (missing pick) or
`closed` (launch switch off or limited to admins) for a normal start without a
staged precreate, the workspace skips the start-evidence read; saved
conversations remain available, and the pick notice keeps its setup link.
Repository proposal permissions use the caller's saved Prompts selection, including
an explicit empty selection. Without a saved view, enabled skill roots' `SKILL.md`
entrypoints start selected,
or executable task instructions when no eligible root entrypoint exists. Nested
support files, including another `SKILL.md`, start unchecked. Templates and other
non-executable paths remain available in Prompts without granting QA proposal access.

Session creation, restoration, Apply, and Send discover repository files before
taking conversation write locks. GitHub reads run without an open database transaction.
The final transaction validates the same source/import and normalized picked roots.
A repository session's editable files are the caller's Prompts ticks that Task QA can
edit, read fresh on every load, context update, Send and Apply
(`task_qa_proposals.prompt_context`); Task QA never writes the Prompts view, and paths
a client names in `editable_paths` for a repository session are ignored. Ticks it
cannot edit come back as `unavailable_prompts` with a reason: not a `.md`/`.txt`
file, changed upstream, a retained instruction awaiting recovery in Prompts, or
(`NOT_PROMPT`) a template or other listed file that is not an executable prompt.
Task QA sets no limit on the number of files. Send snapshots current permissions into
its turn without rewriting older turns. Message retries compare content, context
revision and optional intent before discovery; the default intent is `question` and
accepted retries do not repeat source reads.

Discovery failure leaves retained history readable with `prompt_selection_error`; the
composer shows that failure, disables Send, and offers Retry prompt selection. The
evidence picker lists a repository session's ticks read-only with Edit in Prompts
(`prompts_tab` on the session read). My Tasks and ordinary collections have no Prompts
tab, so they keep picking instruction files in Task QA; the API validates those paths
against their executable declarations, and changing their tasks clears the picks.
Approval rechecks the current ticks and holds source/import and view locks through
byte validation and apply, including repository reads, so an untick or an import
switch cannot commit between the permission check and writing the candidate. A file
unticked since the proposal refuses with 409 naming it.
The session/history/proposal routes live in `routers/task_qa_sessions.py`; runtime,
evidence and refinement routes retain their existing router and public paths.
Open questions can be sent with no selected evidence. The composer and message API
accept an empty scope; ownership, revision and credential checks still apply.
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
another admin. Its kept traces are the one exception (2026-11-12): Settings → Plugins lists
every user's conversations of a plugin to admins and devs, each named by its owner's saved name
("Unnamed" when none, never the `owner_id` the read carries, since #1494). Starting with
STA-231, the status and descriptors for masked native logs and ATIF traces update from
Zero. The list keeps 50 per page, newest first, with a Load more button and a full
timestamp and session ID as its cursor. `GET /settings/plugins/{name}/conversations`
serves the same list when the replica cannot answer. Downloads are separate actions. Those files hold the
conversation's prompts, answers and tool calls, masked of credentials only, so an admin who
downloads one reads what was said; its page, title, history and export stay the owner's. The history picker returns only the owner's session IDs and titles;
older pages remain reachable through Load older conversations. The picker omits session
identifiers, shows New conversation for the default untitled name, and refreshes the
server-generated first-message title after acceptance; meaningful saved titles remain visible.
Repeated names receive numbered labels in retained history order, including unsent chats. Opening a
conversation rechecks all current and historical evidence scopes.
SSE rechecks those scopes before every event batch, once on its first pass after it
subscribes (so a change between the route's check and the subscription is not missed), and
whenever an authorization hint arrives. After an empty read the next batch
waits out the second since the last one, while events that commit during a batch are read at
once. A hint-driven recheck starts the same one-second hold, so a burst of hints costs one
recheck a second. Between wakes an open stream runs no query and has no timer that reads:
`append_event` runs `pg_notify` on `ge_task_qa_events` in its own transaction, so a committed
event wakes that conversation's streams through the API's one `LISTEN` connection and a
rolled-back event wakes nothing. Revocation uses the `ge_task_qa_commands` hints below: the
stream subscribes with `command_wakes.subscribe(session_id, auth_only=True)`, which hears
authorization hints and listener resyncs but not command-revision notices, and
`identify` scopes it to the user and frozen evidence its own authorization read returned. A
hint that revokes ends an idle stream with `event: unavailable`; a dependency that no hint
names is caught at the next event batch or at reconnect. A comment frame every 15 seconds
keeps the tunnel from closing a quiet connection and reads nothing. When LISTEN drops, the
stream rechecks once and ends, the browser reopens it from its cursor (the first pass
reads everything after it), and a new stream gets 503 before any database read until LISTEN
is back. A LISTEN connection that stays open but stops delivering is dropped by the
listener's own probe (`SELECT 1` every 30 s, terminated after 5 s with no answer) and
then handled as a drop, for this stream, the live stream and the runtime stream alike.
Runtime commands use capability-authenticated `GET /runtime/{session}/{generation}/events`;
`POST` on that path still ingests transcript events. Both the transcript stream
(`routers/task_qa_sessions.py`) and the runtime command stream (`services/task_qa_commands.py`)
watch `app.state.stream_shutdown` and exit cleanly (with `event: reconnect` on the runtime
command stream) when the API server shuts down so rolling swaps finish HTTP chunked framing
before exit. The runtime sends `X-QA-Capability`
and subscribes before the authoritative ready snapshot. A command snapshot checks the
current generation, owner, role, credential, plugin setting and historical evidence.
The short idempotent `/next` claim runs only after an actionable command snapshot.
Active turns accept Stop for their own ID and ignore replayed running-turn commands.

`command_revision` changes in the source transaction for messages, Stop, generation
and lease changes. PostgreSQL publishes `ge_task_qa_commands` on commit. Authorization
sources remain durable in their own tables: their writes publish auth hints without
locking session rows. Identity mapping inserts, changes and deletes target their old
and new user IDs. Identity tombstones target the user mapped by their provider and subject,
so provider deletion wakes a quiet runtime even when `users.is_active` stays true.
User, credential, plugin, evidence and membership hints target
subscribed sessions by current and historical authorized references. Status changes
for unrelated jobs and analyses do not wake quiet chats. The existing authorization
read supplies these references without a second history query. Overlapping connections
keep the union of authorized references until their final connection closes; a slower
snapshot cannot remove another connection's source wake.
Each auth wake rechecks the durable sources even when the command revision is unchanged.
A runtime started by someone who is not an admin (Task QA on Everyone, 2026-11-12) reads a
shared task through its share, so deleting the share refuses that runtime's next claim; the
targeted share hint wakes it. An admin's runtime is unaffected, since task visibility
grants admins access independently of shares.
Transcript text, answer writes and checkpoints do not trigger command reads. A LISTEN
reconnect wakes subscriptions to reread durable state; a new HTTP connection always
receives a fresh ready snapshot. A listener disconnect wakes existing streams for one
fresh authorization read before closing with a reconnect frame. New connections return
503 before any database read until LISTEN is available again. Wire keepalives every
15 seconds read no database state. Trial streams (2026-11-07) subscribe to the same hints
under keys of their own, scoped by `identify` to what their read right rests on and following the
same LISTEN-loss rule (`live-events.md`); the shared listener carries no `ge_task_share_invalidation`
channel and no authorization cache any more.
Credential expiry is a one-shot authorization deadline. Idle and 6,600-second lifetime
deadlines bound command waiting across keepalives and reconnects. Once actionable work
arrives, `/next` completes under its existing bounded HTTP retry rules rather than the
idle-wait deadline. A response after the lifetime expires retains the claimed turn ID
for failure cleanup and starts no native turn. Authenticated command data resets the
consecutive application-error budget; errors separated by healthy connections do
not exhaust it.

The Stop watcher waits for native start acceptance before requesting interruption.
Codex waits for its start reply; Claude and Antigravity wait for the initial native write.
Each adapter clears this readiness at turn end, so an early Stop also works on the next
turn. Native readers retire the matching active turn before event dispatch or
Antigravity trace persistence can wait. A later Stop preserves successful and failed
native outcomes. The same adapter can run the next turn. The interrupt request timeout
and shutdown grace follow native start acceptance. The native turn cancels its
interrupt subscription before checkpoint publication.

A terminal session transition records `execution_ended_at`. A new generation clears that
time and the previous generation's heartbeat. The history rebuild of a build with a
billing pass (none here since STA-1061 slice 1.10) requires execution
or real broker activity; a terminal timestamp or pre-launch usage record alone is not
runtime proof. It uses the current generation's recorded launch time when available and
keeps the flagged session-creation fallback for legacy missing-attempt records. Terminal
time takes precedence over legacy heartbeat close. Existing closes remain immutable;
normal metering still uses Cloud Run's execution timestamps. The release
applies the migration and deploys the API before updating the plugin-run job image.
The [hosted image build](../runbooks/main-vm.md) can tag an existing plugin-run
digest for the release when its inputs match.
Existing runtimes retain their two-second `/next` calls until their current
generations drain, within 110 minutes.
The browser transcript stream takes the same hints with no timer; see the paragraph on SSE above.

Completed groups freeze their job membership and displayed aggregates;
saved reports freeze their manifest. Later retries cannot silently change a turn's
evidence. A selection naming a run's jobs may include a regrade whose trial outcome roots in a job
that run holds (`run_group_membership.credited_membership`); the root need not be named.
That is the run the leaderboard credits the regrade's evidence to, so an Analyze handoff
naming a regrade resolves (two regrades in RandomBench's model groups were refused before
2026-11-04). A run selected without naming jobs keeps its own executions and never takes a
regrade; a regrade of another run's trial is still `A selected execution is outside this
run`. A selected regrade's task source is the published archive of the version it ran, since
`jobs.retry_grading_job` never runs the run's slot or draft pins.
Each selected execution also freezes its task manifest, draft revision
and injected skill-overlay identity. Task file tools accept `job_id` and require it
when selected arms differ. Injected skills use the separate `skill_overlay` source;
a changed or missing binding refuses the read instead of falling back to published
bytes. Explicit task selections without runs continue to read the published bundle.
Expanded task metadata views allow at most 64 MiB cumulatively, with no
file-count limit, retaining per-file caps; an over-budget view is refused whole.
This source-read bound applies on every lane when an expanded view is used.
Docker and GCP run admission also apply ingestion's existing task-wide Compose
safety policy to older stored bundles before image mapping or publication.
Launches that request host authority for a separate verifier also require
[approval of the exact task version](run-submission.md#immutable-source-dependencies-ge-265b).
Recipe discovery uses the shared bounded YAML parser before traversing builds.
Compose validation runs off the API event loop, and cancellation drains it before
the admission view closes. Single/group Docker and GCP submissions refuse a selected
build dependency that needs an unresolved Compose argument before image mapping or
publication; inventory never substitutes values from the controller's environment.
Key-only arguments without a usable Dockerfile default follow the same refusal.
Selected dependencies resolve earlier ARG defaults lazily under the image bounds.
Prebuilt ordinary roles skip unused default recipes before fetching them, while
explicit sidecar builds and on-demand recipes retain their file caps.
Image inspection refuses a task after 262,144 dependency work items, 2,048 distinct
references, an 8 KiB reference, or 4 MiB of candidate bytes, including projected
argument substitutions. Docker and GCP group admission also refuse above 1,048,576
work items, 32,768 distinct references or 32 MiB of candidate and retained reference
bytes. These bounds apply to ordinary and on-demand images; results are not truncated.
Docker inspects each task once for mutable and pinned image references; unindexed
GCP group tasks reuse that inspection for runtime metadata. Group candidate budgets
are checked before image mapping or publication, and retained facts contain only
bounded reference strings and approved mappings. Partial mapped outputs also count
toward the retained-reference budget before publication.
Both lanes use the accounting and compact facts in `sandbox_image_admission`.
Missing artifacts and unavailable cost remain unknown. Scalar rewards
retain their existing authority, separate from execution errors and rubric detail.

Leaderboard, Analyze Metrics, GE Analyze and Task QA share the canonical saved-group
catalog and active group/partition preference per user and benchmark. Evidence types
and pure selection calculations live in `evidence-selection.ts`, shared by conversation
creation and the picker. Explicit URL
selections take precedence over the browser preference; navigation and storage events
refresh mounted pickers. Canonical group definitions key the private inventory, so cross-tab
group edits refresh choices without persisting execution evidence. Group saves refresh
catalog and inventory before publishing their active choice; staging waits for in-flight
reads. A catalog error shows Retry even when a saved filter or Analyze handoff
is waiting for its preview. A changed active
group stages evidence in Task QA after the picker opens; unavailable groups remain pending
until usable, and implicit-to-explicit default normalization preserves the draft. Opening preserves retained
drafts, including All and narrower choices. Without a saved filter the Analyze group
defines the saved scope, so growth of that group alone raises no new selection warning.
A changed group missing from the cached
catalog triggers an inventory read before staging. If current group membership differs
from the exact draft, the picker labels it retained evidence and offers Update from group;
Apply retains those displayed sources, including older contexts without an explicit job map.
Empty drafts offer Use active group without staging evidence automatically.
`evidence_choices` adds one "Model groups" group when the benchmark has saved model groups:
its `parts` are the saved groups, each listing the executions the group's rule admits
(`group_comparison`, the predicate the model page uses) of the exact provider, model and
effort it names, and an execution can sit in two parts. The picker lists the parts as its
Models choices, a ticked part's id goes into the frozen `model_keys` filter (stored filters
holding model-key digests keep working on Standard groups), and the picker opens on it
when that group is available and the [Leaderboard grouping rule](../datasets/custom-benchmarks.md)
selects Model groups. The workspace and picker each call `useGroupingChoice`, so mounting the
picker can request the opening setup again. A saved choice applies when the opening audience
and setup ID match. A switch during the read takes effect immediately. If the read fails,
the picker uses the remembered choice or, without one, Standard.
Choosing Model groups switches to that grouping. Choosing a Standard group switches back
when Model groups is available. Choosing All leaves the grouping unchanged. The picker reads
group metadata and previews the selected group and filter, paging matching runs on request.
A full-selection 413 reads facets separately so the user can narrow or retry.
If the filter lists exceed capacity, Matching runs opens with older runs available
through Load more runs. Use whole group resets the current filters. Clear remains
available and retained sources stay unchanged until a matching preview is staged. Selection
and facets have distinct cache keys under the saved-group invalidation prefix. While a staged
group read is pending, task, report and prompt edits and Update from Analyze are disabled;
Clear cancels the choice. A failure restores those controls but leaves Apply disabled until
the choice is retried, narrowed or cleared. An oversized preview also keeps the draft until
narrowed or cleared; a bounded precreate uses the selected runs' tasks even if benchmark
members are still loading or failed. A new chat
with no Analyze handoff starts from the same grouping: under Model groups, the saved
model groups' executions. The Start conversation and New buttons wait until that grouping is known. Saving a model group reads the choices again, as a Standard save does.
Apply is required to change a retained chat.

Private benchmark Analyze Metrics and GE Analyze pass their selected model/reasoning
rows (under Model groups, the selected saved model groups) and individual runs into new
Task QA chats, with no baseline: each frozen row states its own score, and a chat stored
before 2026-11-03 keeps its `baseline_id`, ignored (`QaAnalyzeSelection` drops it, and
`retain_analyze_snapshot` compares selections without it). The selection names its
`grouping` (`standard`, the default, or `models`) and `ROW_SOURCES` in
`task_qa_analyze.py` resolves it: Standard reads the saved group's leaderboard page
(`row:<configuration id>`), Models the setup's model page (`group:<model group id>`, since
two groups of one model share a configuration id; no group or partition). A model row's
snapshot carries `model_group`, the group's name. A saved group with no graded attempts yet
is frozen as a row with none; a selection with no graded attempts at all is refused. The server reuses canonical
leaderboard eligibility and checks the exact graded-attempt checksum before freezing
row identity, harness configuration and membership; unbalanced graded attempts remain
included. Each frozen row, or run narrowed from one, states `mean_score` and
`scored_attempts` from the samples the board averages, so a comparison covers every
attached row, including rows with no saved analysis. A chat frozen before these fields
keeps its snapshot without them until its evidence selection changes.
Handoffs read canonical membership without usage-receipt enrichment;
legacy and saved-group leaderboards keep their normal page usage summaries.
Both paths retain their shared row and byte budgets. Revision or attempt drift
refuses the handoff instead of substituting scope. A group whose page is Building (its build
has not stored rows yet, or since STA-125 on 2026-11-30 a build replaced its stored page between the leaderboard's
two reads) is refused with 409 "This Analyze group is still building; select
evidence once rows appear", on Standard and Model groups alike (2026-11-07). A grouping change refuses it too. Analyze stores
with each handoff the grouping the viewer chose; it stays in the browser and is never sent. Once a
private benchmark's chosen grouping moves and the handoff's rows no longer fit it, the handoff is
refused ("Open Analyze to resolve…"). A Standard handoff Analyze saved as its fallback while Model
groups had no usable group stands under Model groups.
With no group chosen, Analyze opens one by itself (2026-12-22, STA-1240; which one is in
[Analyze board](analyze-board.md)). It marks that Standard handoff `opened`, in the browser only, rows still
waiting for evidence included. Task QA accepts the group while it is still saved and no group is chosen,
wherever the list holds it. A handoff from a group the viewer chose, then cleared, is refused unless that is
the first saved group, as before.
Existing chats keep their frozen sources until Update from Analyze is chosen, and
permission-only changes preserve server provenance and the original source revision,
even if that group changes or disappears. Context updates resolve new canonical
Analyze evidence before locking the session, then reread its revision under lock
and reject intervening edits or turns before saving. Pending off-page selections block
handoff until every selected row is resolved; clearing the active group resolves its
canonical default before preview or creation. Public dataset Analyze has no handoff.

When a custom Standard Metrics split page leaves no rows selected, the
browser clears the previous handoff, even if the page has no default row.
It keeps rows awaiting trial evidence separate from the last confirmed
handoff. While those rows are pending, Task QA
withholds the old preview. If Analyze closes first, Task QA reads one page
of the named group for the selected partition, including an explicit partition.
Metrics saves the current offset when a ranked row on a later page is selected.
Otherwise Task QA reads the first page, including for older drafts without an
offset. Task QA keys the page read by offset, stored page version when present
and the draft's UUID. Even a repeat pick needs a fresh read because a new
grade can arrive without a revision change. When Task QA confirms the draft,
it keeps that UUID in the browser so the default partition can use the same
answer. A failed read leaves the draft pending for retry.
The offset, group, partition and revision must match. The default group's page
names no group, so it counts as the group asked for (STA-1501). A page still Building,
a missing row or incomplete trial evidence leaves the selection unresolved.
The checksum includes attempts from incomplete rounds. Before publishing it,
the browser checks that another selection or a discard has not superseded it.
A hidden Task QA panel waits until it is shown to start these reads. If the URL
still names a run picked before Metrics switched to whole rows, the browser
compares that original pick and sends the row. The preview request omits the
grouping preference, opening mark, URL pick, offset, page version and draft UUID.

On a custom benchmark, Model groups Metrics uses the selected groups' trials
from Zero when available (STA-881). It reserves the lineup while the trials
load, defaulting to the first group with graded attempts.
If Analyze closes first, Task QA reads every saved model group
over REST, 500 to a page, keyed by the draft's UUID. A group on a later page
therefore resolves as the first does. The revision and every reserved
group must match, and each group's attempts must be complete. A group not run
yet stays in the handoff and adds no attempts. The rules above for an empty
lineup, a failed read, a superseded selection and a hidden panel hold here too.
The Model groups read is retried once, after about a second, unless the server
refuses access. The Standard read is not retried. With more than 500 groups, a
rebuild or a score change can move the pages apart between two reads. A list that
misses or repeats a group is never used: the retry reads it again, and a second
change shows "The model groups changed while they were loading. Try again." beside
Retry Analyze selection. If no group changes page, two pages of a live answer can
hold scores from two moments. This read follows no rebuild notice, but Task QA
takes only the reserved groups' attempts from it and shows no score or rank.

A used handoff leaves its rows in the URL (`compare`, or `model_lineup` under Models) for Analyze, so the browser records them
with that field. The other grouping's rows the URL keeps are no request either, and New starts a plain conversation until
Analyze publishes a selection again. A changed Model groups lineup asks the user to resolve the selected model groups.

<!-- Review finding declined (PR 3077): dated notes are this note's convention on main;
the "timeless language" line is a plugin checklist, not a repo rule. -->

Private benchmark evidence starts with a saved leaderboard group or all benchmark
runs. Model, harness, harness version and individual-run controls narrow that
selection without editing the leaderboard. The shared comparison predicate applies
task families, fixed version ranges and allowed harness versions; legacy groups
retain their task-source and exact-digest rules; an unreadable source disables its group. Completed, failed and cancelled
executions are selectable, including jobs without indexed trials. Changing model or task subsets clears
harness, harness version and run filters that may no longer apply. Running jobs are
excluded. Partially indexed failed/cancelled jobs retain configured agents that never
produced a trial; historical malformed agent entries do not break other choices.
An observed trial suppresses a configured choice only when model, effort and any
recorded harness version identify one configured identity; ambiguous choices remain.
Agent/model and reasoning projections share the historical agent-entry filter.
A terminal job with neither indexed trials nor valid configured agents remains selectable
with an unknown identity, unless trial privacy excludes it.
Job and trial privacy predicates apply even for admins. Visible sibling trials remain
selectable, but any hidden indexed trial disables inferred job-agent choices for that
job so its identity cannot return as a trial-less fallback.
The legacy evidence-choices endpoint reads eligible trials, execution inventory and legacy projection through
one `ReadBudget`, with a 10,000-choice expansion limit, a 250,000-cell projection limit
and an 8 MiB serialized response limit. The Model groups choice has no cell limit of its own,
since none was measured for it; the 8 MiB response limit still bounds it.
Configured-agent matching shares its 250,000-cell allowance across all run/job
batches in one inventory request; small individual jobs cannot reset that allowance.
Saved-group matching runs the leaderboard's own SQL rule (`classify_executions`), where
a missing run, harness or harness version fails its boundary. Each choice carries its
leaderboard `model_provider` and `model_name` into that rule, so a group's per-version
model list (`harness_models`) drops another model's runs from its choices as the board
does. Eligible trials, execution
inventory and final legacy projection share one ReadBudget;
legacy settings and saved-group metadata are read without one since the leaderboard
readers lost their caps (2026-10-21), and legacy settings are loaded only once.
Oversized history returns 413 instead of a partial selection. Interactive selections
are limited to 100 runs; a selection over that remains browsable and must be narrowed,
never silently truncated. The jobs and trials inside the selected runs are not counted.
The 500 job-plus-trial budget had no measured reason and was removed on 2026-11-03,
after one model group of 257 graded attempts (514 jobs and trials) exceeded it. Packet byte limits still bound
what a turn reads. Capacity is checked on creation, selection changes, new turns and new
refinement preparation or artifact collection, not retained-history reads. The same
admission policy applies to private benchmarks and My Tasks; a selection over 100 runs
returns 413 with narrowing guidance. Older oversized chats remain readable and can clear
or narrow evidence; all current and historical source privacy checks still apply.
Admission checks selected run visibility, and an implicit run containing a private job
is refused before expansion.
Session ownership is checked before context-update admission. Clear run evidence remains available
while inventory is loading or has failed, and can be applied even after prior report
discovery fails or is cancelled. Report discovery
runs four requests at a time and stops on cancellation. The inventory publishes both
limits; retained clients use the same compatibility defaults. The Hub (`/tasks`) picker remains
task-based and also offers Clear run evidence. Switching derived task scope clears old
task-based prompt permissions; repository Prompts permissions remain independent.
Clearing only runs preserves task and prompt choices.
An empty or over-budget group preview retains the current task and prompt choices,
so Clear followed by Apply cannot erase them while recovering from rejected staging.

The evidence-choices response publishes typed group and execution schemas in OpenAPI.
Alongside the legacy `GET /task-qa/benchmarks/{benchmark_id}/evidence-choices` endpoint
(which keeps its `ReadBudget` limits unchanged for rolling-deploy compatibility),
`GET /task-qa/benchmarks/{benchmark_id}/evidence-groups` (`QaEvidenceGroups`) reads
Stage 1 comparison group metadata inside a `REPEATABLE READ READ ONLY` transaction
snapshot started before `chat_allowed` and `load_owned` (`_read_only_task_qa_user` in
`routers/task_qa_sessions.py`). It returns `max_selected_runs` and metadata for `all`, saved
Standard and Legacy groups (checking `visible_run_scope` only for pinned
`run_group_ids` and loading `read_settings` only when a legacy group exists, without
running `benchmark_group_evidence` or `_load_executions`), and `models`
(`default_audience` before `model_group_context` and `setup_families`). It does not
materialize an execution inventory; for non-admin callers on private benchmarks,
`visible_run_scope` and `read_settings` (`source_group_access`) still evaluate their
shared group-visibility predicates (`benchmark_evaluation_access` -> `organization_group`
-> `open_group`), which include correlated existence checks against `run_group_jobs`,
`run_group_attempt_executions`, `job_submissions` and `trials`.
`POST /task-qa/benchmarks/{benchmark_id}/evidence-selection` (`QaEvidenceSelectionRequest`
-> `QaEvidenceSelection`) runs under the same `ReadOnlyTaskQaUser` snapshot and
`load_owned` gate and evaluates only the requested `filter.comparison_id` (`all`, `models`,
one saved Standard group, or Legacy), reusing Stage 1's `_load_standard_catalog` and
`_load_model_catalog` and skipping unused catalogs (`all` skips both; `models` skips
Standard; Standard/Legacy skips Model groups). It streams authorized runs
(`RunGroup.custom_benchmark_id`, `RunGroup.submitted_by`, `run_group_evidence_allowed`,
plus pinned `run_group_ids` when set) via lossless keyset-paged `_iter_run_batches`
(`_EXECUTION_PAGE_ROWS = 2_500`, `_RUN_BATCH_MAX_RUNS = 25`,
`_RUN_BATCH_TARGET_TRIALS = 2_500`) and lossless keyset-paged `_EXECUTION_PAGE_ROWS = 2_500`
`MATERIALIZED` CTE reads over `group_job_membership`, `JobSubmission.status.in_(TERMINAL_JOBS)`,
`job_evidence_allowed`, batch-scoped `MATERIALIZED visible_trials` membership
(`trial_visible_to(principal, candidate_job_ids=page_jobs)`), and narrowed JSONB
projection (`harbor_job_config['agents']` and five `evaluation_config` keys). Trailing
`(run_id, job_id)` rows are carried across keyset page boundaries (`_iter_batch_records`)
so multi-trial jobs never split hidden-trial fallback suppression. Stage 2 adds no new row,
cell, or input-array limits (`enforce_budget=False`); it normally returns complete cascading facets
(`models` or `parts`, `tasks`, `harnesses`, `versions`, lossless 50-run
`EVIDENCE_RUN_PAGE_SIZE` offset-paged `runs` plus off-page `selected_run`), exact counts,
canonical `selection_digest`, and frozen `selection` only when `include_selection` is true
and `0 < run_count <= MAX_SELECTED_RUNS` (100). The existing `MAX_RESPONSE_BYTES` (8 MiB)
limit returns 413 (`capacity_error`) when exceeded, and callers can retry with
`include_selection=false` to recover facets, counts and `selection_digest`.
If that response or an individual run exceeds the limit, `runs_only=true` omits
model, part, task, harness and version choices. Applied filters, run pages, counts,
digest and any requested selection stay exact. A response still over budget
returns 413, including a single run whose identities alone exceed the limit.
Apply is disabled for an empty group selection; Clear run evidence restores task-only selection.
Apply freezes the selected jobs per run and trial IDs in the conversation JSON.
Models and tasks support independent checkbox subsets within the selected group;
their intersection freezes exact execution identities. Model choices use canonical
model, provider and reasoning identity, merging aliases while keeping reasoning
efforts distinct. Checkbox accessible names include the provider. Unset subsets mean
all; explicitly empty subsets match nothing.
The pickers print the request through the shared label (2026-11-09): a choice stored with
`provider_default` reads `default effort`, never the raw word, because identity here is the request
and no level is looked up for it. A trial's own read carries `effective_reasoning_effort`, the
level its session log states when it was not asked (Claude Code, Grok Build; Codex and others
read `default effort`). An Analyze handoff freezes `effective_reasoning_effort` with each row, so
its selection line reads the level the leaderboard shows; a handoff frozen earlier reads the request.
Explicit trial authorization applies the same visibility predicate as inventory,
including owner-only restrictions for admins, both on admission and retained reads.
For selected reports, `analysis_facts` queries sharing for run-group reports and
when a non-operator views a job or event report. Round, comparison and
refinement reports follow their own rules. A comparison still checks its source
reports, including their sharing rules when applicable. The lookup includes
the named-job rule only when a sharing candidate has a link in the report's job facts.
Implicit all-trial tool listings use that predicate before pagination, retaining visible
siblings without attempting forbidden detail reads.
Trial IDs select artifacts globally; one model/harness filter spans all selected runs,
so shared job membership does not imply independently filtered views of the same trial.
A shared job cannot expose an unselected model's trial through QA tools or refinement
staging. Narrowed refinement job responses retain identity, task, status, timestamps,
selected trial IDs and job-level failure diagnostics (last_error, failure_stage,
failure_reason and failure_retryable), including failed/cancelled jobs without trials.
Whole-job costs, configurations and future aggregate fields are
excluded by an allowlist. Subsequent runs and group edits do not expand the saved selection. Whole-run
summaries remain available for context; reports are attached separately and may cover
other executions in those runs. Tasks, reports and prompt permissions are collapsed
by default. A filter change clears attached reports before the next explicit Apply.

The trial API and QA tools share `services/trial_projection.py` for authorized
trial detail, including reward authority, redaction and grading-retry eligibility.
The QA tools' paged trial read passes `rerun_offer=False`, so it omits the trial
page's one-task rerun offer and its group and benchmark scans.
On Docker, GKE and GCP Batch, retry grading is refused when the root trial records an
agent-phase failure; a new agent run is needed even if it retained its output.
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
Later approval or workspace edits cannot change those cited bytes. Published task citations link to
`/tasks/{id}?view=files&file=<path>`, the task page's Files section with that file previewed. Text reads are paginated, bounded to 32 MiB per artifact;
ATIF pages contain at most 20 steps and 48,000 characters, with further reads for
large steps. `trial_outline` reads the same authorized file and lists 100 steps a page
with no step text: each row has the index `trial_file`'s `step_index` reads, plus the
step's tool names, token counts, size and failed tool calls. That count comes from
`RESULT_ERROR_FIELDS`, so it is null, not zero, unless a result in the step recorded
success or failure. When a trial has a current copy in `trial_records`, `trial_outline`
and `trial_file` read its rows with no storage read and cite the same digest and size; the
turn's selection and the viewer's access to the trial's files apply to rows the same way. A
window reads only the chunks it overlaps and a search reads a chunk at a time, casefolded as the
file reader does, until the first match, so no read holds the whole file and the 32 MiB bound
does not apply. A file with no current copy, after a regrade for example, is read from storage. There is
no 20-report selection cap. The model receives selected IDs, then retrieves evidence through
the broker rather than receiving all stored run data.
Since 2026-11-15 a trial file read, and the trial record rows it may read instead, are
masked by the run's saved keys' exact values, as the trial file routes serve them, and a
file is refused (503) when those keys cannot be checked. A record's rows are masked with the
keys known when the copy was made: on a run scrubbed by pattern or with no captured key list, a
key saved later is masked by the file routes but stays in an existing copy until it is rebuilt
(open decision, PR 1899).

## Conversational plugins (2026-10-30)

A session belongs to one conversational plugin. `task_qa_sessions.plugin` defaults to
`task-qa`, so every session from before the column reads as Task QA, and the row's value picks
the settings row, skill, title and tool set; the tables, workflow, `/task-qa` paths and
`ge-task-qa-*` secrets keep their names for every plugin. `POST /task-qa/sessions` takes `plugin`
and refuses one that is not shipped (404) or not conversational (422). `GET /task-qa/sessions`
takes `plugin` and lists only that plugin's chats, so two plugins share the no-benchmark bucket
without seeing each other's. Turning one plugin Off stops only its sessions.
`built_benchmark_id` names what a chat built and is `ON DELETE SET NULL`, unlike `benchmark_id`,
whose cascade removes the chat.

### Who may chat (2026-11-12)

A conversational plugin answers to the same launch switch as a one-shot one
(`plugin_settings.launch`). Its card, switch and saved picks are also stored for Zero
(2026-12-03, [the run-analysis plugin](run-analysis-plugin.md), "Cards stored for Zero"). `task_qa.chat_allowed` reads it for a new conversation, before any
evidence is read, and `task_qa.session_switch` for an existing one (each write, each runtime
claim, and a prompt comparison's admission in `validate_experiment`); both use
`plugin_runs.switch_refusal`. On Everyone any
signed-in user may start a conversation, which freezes their own saved pick (harness, model,
effort and credential, `user_plugin_picks` through `plugin_runs.launch_picks`) and spends that
credential; with no pick saved the start answers 409 and the web shows Set up, a button to the
plugin's Settings page. On Admins only the card's shared pick serves admins and devs, and
anyone else is refused (403). Off refuses everyone. A plugin no admin has saved counts as
Admins only. Narrowing Everyone to Admins only refuses another user's next message and
their runtime's next claim. Widening to Everyone stops a conversation frozen on a credential
its owner does not hold (one started on the card's shared pick while Admins only): its next
runtime claim answers 409, as `queued_run_refusal` does for a one-shot run, and the owner
starts a new one on their own pick.

The chat routes take any signed-in user: the session-bound writes check the owner
(`session_for`) and then the switch (`ChatUser` in `routers/task_qa_sessions.py`), and Task
QA's three benchmark routes check the switch for the default plugin (`TaskQaUser`). Stopping
a turn and every owner read (history, stream, export, artifacts, cited sources) need only
ownership. Evidence stays scoped by the caller's own rights, so a user who is not an admin
reads benchmarks they own, tasks visible to them, their own runs and trials visible to them
(`authorize_context`); Task QA does not open on a benchmark that is only shared with them.

The web asks `GET /analyses/launch-options?plugin=<name>` through `useChatAccess`
(`web/src/data/chat-access.ts`) at every entry point: the Task QA tab, the chat component,
Build with agent and its page, and Refine on an Analyze issue. The switch and the pick gate
starting, never reading: a caller with no pick keeps their conversations, and the start panel
shows Set up where Start conversation would be. A caller the switch keeps out is asked once
whether they have conversations in that workspace (`GET /task-qa/sessions`); with any, the
entry point stays and the start panel says the plugin is off or limited to admins, and with
none it is hidden. Chat reads opt in to `empty_if_absent`, which answers 204 when the plugin
is unknown; older servers answer 404. Both hide every entry point without an error, while
other failed reads set `failed` and the entry point says the check failed. Without the flag,
the launch-options API keeps its 404 for an unknown plugin.
The web builds the launch-options query and the `GET /task-qa/sessions` query (`benchmark_id`,
`plugin`, `offset`) with a `toString()` test (STA-1605), so browsers without
`URLSearchParams.size`, Safari 16.4 and Chrome 111, send them too; before that they dropped them.
Workflows and trace group pages use the folder permissions in `trace-data.md`
independently of chat launch access (STA-1136).
None of this reads the lane, so every harness with a conversation adapter
behaves the same on every lane.

A conversational `plugin.toml` needs a skill and little else: `targets`, `inputs`, `report` and
`instruction` are optional for it and still required of a one-shot plugin. Its `[conversation]`
table holds `evidence` (default true; off drops the "Active evidence revision" line from each
turn), `operations` and `tool_description`.

Task QA judges an output by issue #2341's failure-analysis method (2026-12-02): its manifest's
`[skill] shared = ["failure-analysis"]` bakes `packages/plugins/shared/failure-analysis/` beside
SKILL.md, whose "Judge an output" section points the agent at `failure-analysis/METHOD.md` when
asked whether an attempt failed, whether its grader scored it accurately or whether a task is
realistic. Run-analysis bakes the same folder and inlines it into its task brief, so both plugins
apply one method. `ge_core.run_plugins` resolves each `shared` name under the plugins root's
`shared/` (`SHARED_FOLDER`), a folder with no `plugin.toml` that never loads as a plugin, and
`SkillSpec.folders` lists it after the `include` folders, so every bake (`skill_layout`,
`copy_skill`, `publish_skill`, `published_skill_files`, the Prompts tab's repository layout in
`prompt_workspaces._baked_skill`) places it at its own name; two folders of one name are refused.
The hosted image ships only the components under `packages/plugins/shared/` that a running plugin's `[skill] shared` names at HEAD (`_plugin_paths`, 2026-12-03); an undeclared component stays out. `plugin_paths(live=True)` applies the same rule to the manifests in the working tree, for a caller that builds from uncommitted files; the default reads HEAD.

Task QA's `issues` and `issue` operations (2026-11-01) read the improvement issues of the chat's
benchmark through the owner's own rights: `issues` lists them with state and the verdicts the owner
may read, and `issue` opens one and cites it as `improvement_issue`. A chat names a benchmark or
nothing, so it never reads a dataset's issues: a chat on no benchmark has none, and an issue
outside its benchmark answers 404. Dismissing is a person's act on the Analyze panel, with no tool. A thread started earlier keeps its registered
tools, so it does not see these two (the rule at `TASK_QA_SPEC`).

`conversation_tools.OPERATIONS` is the registry: a row has a name, a handler key, a write flag,
an optional JSON Schema for its arguments and an optional role, which `runtime_tool` requires of
the session's owner. Handler `builder` reaches `BuilderTools`
(`okf/architectures/benchmark-builder.md`). The builder's `search_tasks` and `grep_tasks` rows share
one filter schema, `_CATALOG_FILTERS`, so a new filter reaches both. A manifest naming an unknown operation, or listing
operations with no description, fails at load. The agent sees one `ge` tool whose `operation` enum
is the plugin's list, and Task QA's spec is held byte-identical by a hash in
`test_conversation_tools.py`. A plugin with no operations gets no tool. The container refuses an
operation its manifest does not list, and so does `runtime_tool`, which reads the session lock
from the row's write flag and answers a schema failure with a 422 naming the argument, which the
model reads. Codex registers tools only when a thread starts, so operations may be added to a
plugin but not removed from it while its threads can resume.

A proposal has a `kind`: `prompt`, or a chat's `benchmark_picks` list. The session read gives each
kind its own shape and carries `plugin_title` and `evidence`, which the web uses to label the chat
and hide what its plugin does not show. Approval and experiment routes serve prompts only.

The order a worker issues names `plugin` only when it is not the default: `SessionOrder` forbids
unknown fields, and a job started between the VM release and the plugin job's image update still
runs the previous model.

The conversation's saved trace download checks prepaid credit after the owner and
scope checks. It returns HTTP 402 for an enrolled prepaid launch organization with
no available credit and records sent bytes as `artifact_download` under the checked
organization. Admin-only downloads from Settings stay outside the user charge path.
[Transfer metering](../adrs/adr-0048-per-user-transfer-metering.md)

## Runtime and storage

`TaskQaWorkflow` owns one deployment-scoped session generation. The dispatcher
claims queued sessions, creates a generation capability and launches the existing
Cloud Run plugin job. The API stores only the capability hash. The trusted parent
holds the broker capability; the sandboxed harness process receives only its provider
credential and registered evidence/proposal tools. The parent retries a server error
four times, and an API that is away (no connection, or a gateway's 502, 503 or 504 that
is not the API's own JSON) for the session's `idle_seconds`, so a deploy's API restart,
measured at 49 seconds, leaves live runtimes running. An API that stays away longer fails
the session; the next message restarts it from its last checkpoint. A tool call the API took too
long to answer is the exception: the parent tells the model it timed out and never sends it again,
because a call that stalled once would stall again and pile up. When the parent stops listening, the
tool route cancels the call and any query it is running, and answers 499. Shell, browser and web search
tools are disabled by the pinned session command. Evidence text remains untrusted
model input.

`create_session` stores a new conversation as `queued`, so its first generation launches
when the conversation is created, not at its first message. The runtime opens the CLI and
waits up to `idle_seconds` (600) for a message. If none comes, it sends `idle` and exits,
and a later message launches a new generation as before. A launch that fails before any
message marks the new conversation failed with its error, and its first message requeues
it (`submit_message`). A launch that a worker shutdown cancels after `:run` returned its
execution stops that execution and fails with its reason, `launch cancelled (worker
shutdown)`, even when the stop itself fails, since 2026-12-05 (STA-457); the SDK completed
it as cancelled before, so the conversation's error read only "Cancelled". A handle write
that fails any other way, except through a cancel the workflow asked for, also fails the
launch with its own message, which no longer starts with the exception's class name. Either
failure carries the execution handle to finish, as trace conversions do, so finish stops an
execution whose launch-time stop failed without needing the attempt-key lookup (STA-457
review). A cancel the workflow asked for still tries to stop the execution and stays a
cancel, carrying no handle. Opening an existing Task QA
conversation starts nothing. Opening a
benchmark-builder conversation (`POST /task-qa/sessions/{id}/open`, once when its chat
mounts) queues it when it is idle or failed, and leaves a queued, starting or running one
as it is. The launch switch still refuses, and the page shows that reason. The open
writes no chat event. A later idle while that page stays open starts nothing; the next
message requeues it.

The image installs every pinned row with run instructions and a download into
`/opt/ge/conversation-clis`:
Codex 0.159.2 with its separately checksummed code-mode host, Claude Code 2.1.319,
Antigravity 1.4.2 and Grok 1.0.70, which serves one-shot plugins only. The `langgraph`
row (2026-11-07) is a runner row for one-shot plugins only: it names an interpreter the
image already holds (`[cli.run] command`), so nothing is installed or version-checked for
it, and it has no conversation adapter. One-shot Codex keeps
its existing runtime; Claude, Antigravity and Grok one-shot plugins use their pinned binaries.
The Claude row sets `CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0`. Without it, `--print` stops any
background agent still running ten minutes after the last turn ends, so the report goes unwritten
(analysis 4869818b); `agent_timeout_sec` still bounds the run.
`ConversationHarness` defines open/resume, turns, interrupt and close. Codex uses
App Server; Claude uses its streaming control protocol with an SDK MCP server over
stdio. Claude disables built-in tools and accepts only the declared GE broker tool.
Stop cancels pending tool handlers before another turn may use the process.
A turn's text streams masked (`scrubber.scrub` plus the session's credential values) with its
last 1 KiB held back, cut never inside one of those values, a shape match such as a JWT, a
key-and-value pair or a backslash run (`plugin_session.masked_prefix`, since 2026-11-21). After an
unclosed quote or a `-----BEGIN` the rest of the turn's text waits for its end or the turn's end,
with no size bound (principal, 2026-11-21), and a held buffer is looked at again only once it
doubles. A turn that fails or times out still sends its held text, masked, before the error.
Text no longer than the 1 KiB held back is never scanned. Each scan and final mask runs in a worker thread (`asyncio.to_thread`) and is awaited in
place, so a long hold never stalls the session loop's interrupt watcher, timeout or events.
The Codex adapter retains Stop while awaiting its native turn ID, then interrupts
that matching turn. A completion received first wins, and every turn exit clears
the pending Stop.
All adapters stay warm for ten idle minutes and checkpoint each turn. A later
generation resumes the native thread; Claude restores its transcript under the new
HOME's project path on a worker thread. Cancellation waits for that copy to finish
before HOME cleanup. Model and effort remain frozen for the session. Empty checkpoints do not publish
a preallocated native ID, so failure before the first transcript remains recoverable.
The runtime event API rejects a checkpoint whose `artifacts` value is present but is not an array, or whose descriptors omit a non-empty `path`, a `sha256:<64 lowercase hex>` `digest`, a non-empty `format`, or a non-boolean non-negative integer `size_bytes` (with optional string `atif_status`); an omitted `artifacts` value keeps the existing empty-list default.
An accepted turn ending completed or interrupted requires changed native content
before acknowledgement. Each turn
fingerprints masked native content after restore/open using temporary files inside
the owned session HOME; retained digests must include
new content. Path moves, auth rotation and ATIF changes cannot make stale history
fresh. For a CLI declaring separate resume-state paths, only those artifacts can
satisfy freshness and resumability; AGY transcript or stream writes cannot substitute
for a changed SQLite snapshot. Both terminal outcomes allow a bounded two-second grace period for new native
content before conversion/upload; unchanged traces then fail the turn. Fingerprint
workers drain on cancellation before HOME cleanup. Fingerprinting, native resume
and checkpoint staging share `thread_work.shielded_thread` for this lifecycle.
AGY appends each native stream event through the same worker helper before publishing it;
only one append is outstanding, and cancellation drains it before closing the file or HOME. Failed-turn recovery still
retains partial evidence. An accepted turn stopped before any native write fails
closed after the grace period; Stop consumed before dispatch remains interrupted
without a checkpoint because no native turn ran. This gate does not prove every terminal line has flushed
or establish a stronger native protocol durability guarantee.
Missing native resume state refuses an established thread. Antigravity requires its
matching SQLite checkpoint before launch and checks the returned native ID, because
the CLI otherwise starts a new conversation when the requested state is missing. Claude result
errors retain their explanation as text through the same result-text projection as
one-shot plugins, joining native error lists with newlines. Native tool results
complete activity by their tool-use ID and original name; successive text blocks
retain paragraph breaks.
API keys and raw Claude subscription tokens enter only the sandbox child's
environment through a private credential file. Codex retains its auth.json flow.
Claude subscription refresh is not implemented because the credential vault stores
an access token, not a refresh bundle. Workers refresh only provider/kind pairs in
`credentials.REFRESHABLE`, each with its provider's `preflight_lead`, so raw Claude tokens
are launched without a Codex refresh. A refreshable sign-in past its access-token expiry
remains eligible for launch so that the launch can refresh it; an idle sign-in is
not refreshed on a timer. The session's secret holds `credential.agent_secret`'s
value, which for its three CLIs is the stored secret unchanged. A conversation's launch and a
plugin run's launch each set the credential's `last_used_at`, so Settings shows the key's use, when
the stored time is missing or over five minutes old (`LAST_USED_WINDOW`), in a transaction holding
nothing else, since a revoke locks the credential and then its runs. Before it stamps, the launch
takes the credential's admission scope shared, refuses a credential that is no longer
usable and reads back its current `secret_ref` (`claim_credential_use`), so a revoke or
edit in flight commits before the sign-in is read, and the launch reads the replaced
blob rather than the ref it captured earlier. If another replacement deletes that blob before it is read,
the launch claims again and reads the new one (`claimed_secret`, STA-576). When that ref differs from the one the launch
prepared and the pair is in `credentials.REFRESHABLE` and due inside `preflight_lead`, the claim
refuses the launch (`CredentialUnusable`, "start it again") instead of refreshing, so it takes no
lock beyond the shared scope and calls no provider; the next launch's first transaction refreshes it.
Antigravity 1.4.2 uses native stream input, incremental step text and SIGINT to stop
a turn. Its custom primary agent has no built-in tools and enables only the GE MCP
server. A PreToolUse hook denies every other native tool, server or tool name; the
trusted broker independently checks the declared tool and active turn. Its stdio MCP
relay exchanges bounded, link-free files through the sandbox's existing HOME mount,
without exposing the broker capability or opening another network listener. The broker
keeps at most eight request tasks active and releases path bookkeeping when each
task finishes, including failures and cancellation. Removing the AGY mailbox
polling remains blocked by the sandbox's missing host-write notifications
([measured limitation](run-submission.md#agy-mailbox-notification-blocker-2026-11-05)).
Syntactically valid AGY events
remain in native traces, but non-object events and malformed step/result payloads
are skipped while awaiting the next valid event; invalid JSON retains the transport
disconnection behavior. Control
messages from the Claude protocol are unsupported and are never sent to Antigravity.
A generation exits after 110 minutes, before Cloud Run's two-hour job limit.
The worker checks revocation and execution status each time the generation's workflow is
woken (`task_qa_poll`, evaluating `credential_health` at `max(datetime.now(UTC), workflow_now)`
under `task-qa-credential-expiry-v1/<waits>`): the execution's Cloud Run audit entry (`ge-run-events`), the
reconcile's execution listing, a status or generation change on the session row, and a write that
ends access (a tombstone of the owner or payer, a credential revoke or rejected probe, a save of
the plugin's settings, a role change of the owner) set `look_at` (`temporal-orchestration.md`).
A benchmark delete removes its chats' rows and reads their generations in one statement
(`DELETE … RETURNING`, 2026-11-28), so a dispatcher pass skips a row being removed and the
deletion reads a generation a pass committed first. After commit the API signals each `starting`
or `running` generation, whose next activity sees the missing row and stops. A signal that
arrives before its workflow has started finds none and is dropped: that launch finds no row and
starts nothing, and a launch already past its first read cancels the container it started
(`test_task_qa_benchmark_deletion.py`, deleted in STA-107). If a signal fails, the next `remote-lane-reconcile`
pass (interval: `temporal-orchestration.md`, Schedules) finds its open workflow with no
session row and signals it. `test_benchmark_deletion_decisions.py` now checks the
returned starting/running positive generations and active or rollback revision
refusals using mocked session results; it does not run a workflow or a real deletion.
The 10 s batch status sweep was removed on 2026-11-27. A credential that is never refreshed
(an API key given an expiry in Settings, an imported Claude Code sign-in) sets a one-shot `wait_condition`
deadline at `Seen.expires_at` (re-armed only when `expires_at` moves, with `wake_expiring_sessions_beside`
waking live pre-deploy sessions once at control-worker startup, and a re-import that fills in a held
sign-in's expiry setting a fresh `look_at` on its live sessions, even over a pending one, for the dispatcher's next `wake_due`; a signal that finds no workflow
(`NOT_FOUND`) clears the look, and any other RPC failure keeps `look_at` for each later `wake_due`
pass to retry). The Credentials guide's `settings-credentials-expiry-stops-conversations`
paragraph covers that re-import unchanged: it stops a never-refreshed sign-in's conversation when
its expiry passes, however that expiry was set. A sign-in that each launch refreshes
(a `SUBSCRIPTION_REFRESH` row: Codex, Grok) arms no deadline, because past `expires_at` it reads
`EXPIRING_SOON`, not `EXPIRED`. A Codex launch refreshes a token with under 1 h left
(`preflight_lead`), but a generation lives up to 6,600 s and idles out after 600 s, so the token can
lapse up to about 50 minutes before the generation ends. If it lapses and cannot be refreshed, the
generation's provider calls fail until it ends at idle or lifetime. The next launch's refresh is then
refused and starts nothing, and revoking the credential in Settings still stops the generation at
once. Grok's 5 h lead outlasts a generation. It deletes the generation secret on completion. A lost launch response is recovered from the handle the row saved, or, when the worker died before saving it, from the execution carrying the generation's attempt key (`launched_execution`, [compute usage metering](compute-usage-metering.md)), which finish then cancels and closes. Each turn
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
checkpoint includes both, rooted by `task_qa_sessions.checkpoint_digest`; restore,
native digesting, checkpoint staging, trace collection, and optional ATIF sibling/event
reads open each file through one `O_NOFOLLOW | O_NONBLOCK` `dir_fd`-walked descriptor
(`pinned_clis.open_plain_file`, STA-246) so auth files, symlinks, and FIFOs are excluded
without blocking or check-then-read TOCTOU. An ATIF
conversion failure preserves the native checkpoint and records `atif_status` on
the native artifact. Generated ATIF is masked again before retention and hashing,
including text a converter reads from an auxiliary event stream. The chat labels
failed conversions and exports retain that status.
Shared native trace readers and masking live below the execution and conversation
modules; bounded ATIF parsing and masking live in `plugin_atif`.
Optional ATIF processing bounds each converter input (including auxiliary streams)
and produced trajectory to 8 MiB before parsing. A pre-parse scan limits nesting
to 64 and unquoted structural delimiters to 100,000. Verified, bounded descriptor
reads create converter snapshots, so growth after a size check cannot bypass the
byte limit. Over-limit ATIF keeps the native trace uncapped and records failure
through the one-shot receipt or conversation artifact status. An over-limit optional
auxiliary stream is omitted while the selected session may still convert. If that
valid trajectory has no Harbor usage counters, bounded parsing of the same verified
stream supplies terminal counts once per shared stream identity; partial counters
or a missing/failed trajectory remain unknown. Selected session limits still fail
conversion.
Antigravity separately declares SQLite resume-state paths. The trusted parent takes
a WAL-consistent snapshot through private hardlinks to checked database and journal
inodes. Directory traversal and file opens refuse symlinks; the uploader passes its
already-checked file identity. SQLite opens only the private aliases, and changed
or incomplete journal sets fail before retention. Scratch must share the source
filesystem and remain outside the child sandbox. The parent checks the measured
table and column schema, masks protobuf
text while rebuilding wire lengths, and inserts rows into a fresh database using
the trusted measured schema. Source defaults, constraints, comments, custom indexes
and obsolete pages are never copied; original rowids and measured primary indexes
are preserved. The snapshot stays on disk and masking iterates rows; envelope encoding and restore use bounded chunks
instead of whole-database serialization. Memory still scales with individual values
being masked and SQLite caches. If credential
material remains in bytes whose text/message type cannot be established, masking
refuses the checkpoint before writing its envelope; valid protobuf syntax alone
does not establish that a blob is a nested message. CAS stores that state
as an `agy-sqlite-v1` JSON/base64 envelope at the native `.db` path, with explicit
encoding metadata; this artifact is decoded before native resume and excluded from ATIF
conversion. Restore accepts the two v1 string fields (`format` and `data`) in either
order with JSON whitespace and escapes; unknown or duplicate fields, invalid base64
and trailing content are refused. A private decoded file replaces the envelope only
after schema and integrity checks, before invoking `--conversation`.
Nullable metadata blobs retain NULL and their stored size. Unknown schemas fail checkpoint publication.
Native transcript and stream JSONL remain
separate artifacts; Harbor converts the transcript with its retained usage stream.
Harbor conversion receives the pinned run configuration as one value for agent,
source filtering, log placement, filename and auxiliary stream mapping.
Each matching main or subagent trace is converted separately through Harbor;
GE does not copy Harbor converters or use Harbor to execute chat turns. Checkpoint masking, conversion,
hashing and cleanup run off the event loop; cancellation drains the staging worker
before deleting its files. Exports contain conversation,
evidence, feedback, usage and artifact links; nothing automatically enters training.
Chat token usage is recorded separately from evaluation spend. Claude prompt totals
include cache reads and writes; both conversation and one-shot modes use shared
`cached_input_tokens` and `cache_write_input_tokens` fields for those portions.
Antigravity usage results are cumulative across turns and native resume; the adapter
restores the last stream counters and records only the increase for each new turn.
Live turns, restored streams and one-shot totals merge valid native counters
individually; missing or invalid fields preserve the last valid value. Input and
cache-read counters stay separate until normalization, so partial reports cannot
reset the baseline or charge prior turns again.
Its cached input is included in shared input totals and also recorded separately.
One-shot plugin runs record the sum of Harbor's per-session counts over every
agent session (`plugin_exec.session_usage`). When several transcripts use the same
run-wide usage stream, its file identity contributes once; AGY keeps every session's
ATIF without multiplying its cumulative token totals. Missing counts or a failed
conversion still leave usage unknown. Conversation usage is unchanged.

The schema retains whole selection snapshots, native usage/artifact records,
events and proposal/comparison receipts as JSON documents. SQL never queries
inside them. Ownership, status, lease generation, sequence and approval identity
remain relational columns.
The execution-host allowlist confines checkpoint materialization to the Cloud Run job.

## Prompt changes and comparisons

Only explicitly selected `instruction.md`, `steps/<step>/instruction.md` and skill
Markdown/text files are editable. Templates, code, graders, rubrics and environment
configuration are excluded. A proposal stores its original digest, replacement
bytes and exact diff. Approval compares every base before writing the existing
draft/workspace transaction. Proposal orchestration uses public workspace
synchronization and draft-inspection operations. A stale base refuses the whole approval. Proposal
creation and repeated approvals cannot silently rewrite a manual edit.
Repository approval and comparison preparation lock the source and import before
workspace prompt reads. Prompts refinement snapshots use the same source-before-link
row order as picked-root updates, preventing either flow from holding a dependent row
while waiting for an earlier source lock.

Prompt-call arguments are parsed once and carried through detached preparation and
execution; runtime listings contain exactly the active turn's selected editable paths.
Prompt tools and approval fetch authorized repository trees and selected committed
blobs before taking conversation write locks, with no database transaction during
GitHub reads. Committed blobs must match their Git object IDs and fit the existing
2 MiB prompt limit before CAS retention. Each GitHub blob iterator closes on normal
completion, size refusal and cancellation, releasing its HTTP response immediately.
The shared prompt-content consumer closes current workspace iterators on every exit.
Discovery-side writes are rolled back. Discovery retains current skill-edit paths
internally, so edited prompts skip committed-base fetches and read current CAS bytes
under the final source locks. If an edit disappears, missing prepared bytes refuse
with 409; changed edits still face proposal and approval digest checks. No remote
fallback runs under those locks.
A saved proposal request skips committed blob
fetches on retry; the runtime still discovers and revalidates its current authorized
source, lease, active turn and exact saved payload. If that saved proposal disappears
during preflight, missing prepared bytes refuse creation instead of fetching under locks.
After detached reads, runtime tools recheck the principal, lease, active turn and
frozen context; approval refreshes and locks the session and displayed proposal.
Both bind fetched data to the current import and picked roots before reading drafts
or applying changes. Approval keeps current prompt permissions locked through its
base checks and atomic draft writes; a concurrent manual edit refuses the candidate.
Prompt reads roll back speculative source/workspace writes before the final lease,
Stop and context checks. The final broker holds its session row lock through commit,
serializing concurrent citation merges. Successful reads revalidate the prepared
source/import and picked roots under that lock, then bind source metadata without
repeating GitHub or prompt-content reads. Refused reads cannot commit those metadata changes.
No request limit refuses Task QA prompt reads. Workspace conflicts keep their
shared 409 response, while invalid tool arguments remain 422.

Instruction discovery follows Harbor's `declared_instruction_paths`: steps named
in the imported `task.toml`, or the root instruction when no steps are declared.
Repository and My Tasks pickers exclude undeclared step-shaped files.
`task_layout` also holds `IMAGE_POLICY_ON_DEMAND`, the `[metadata.ge] image_policy` value
that `harbor/image_sources.py` and Batch sizing (`gcp_batch/shape.py`) both compare against.
For My Tasks and ordinary collections, a declared instruction missing from the
authorized current draft reads as empty and can be restored by proposal approval.
Reads capture one immutable revision; approval retains its digest checks and passes
the read revision to the existing compare-and-swap write.
Prompts may expose an existing changed legacy instruction for recovery, but that
compatibility does not grant QA selection or proposal permission. Repository
discovery shares the Prompts listing and its explicit 404/409 failures. Committed
skill bytes come from the repository blob copies in CAS (`services/repo_blobs.py`):
a blob not yet copied is fetched once, checked against its git sha and kept.
While Prompts reports a retained rebase conflict, only the conflicted instruction files
are unavailable to Task QA; chat and every other file stay usable. Prompt discovery
has no aggregate task-count, manifest/configuration-transfer or instruction-output
threshold. Repository listings release full manifest/configuration inputs between
batches, while My Tasks and ordinary collections read and release one task's inputs
at a time. Existing per-object integrity, schema and size checks remain. Complete
picker metadata still grows with the selected tasks and instructions.

Configure comparison runs for My Tasks and ordinary collections only: it freezes exact
draft revisions and task IDs. Approved repository edits land in Prompts, so the card
links to Prompts and its run launcher, and the route refuses repository proposals with
409 "Test approved repository prompt edits from the Prompts tab".
The [comparison preparation protocol](task-qa-comparisons.md) describes proposing-turn
scope, detached reads, per-task input lifetime, draft/source revalidation and retained
concurrent retries. Both lanes admit only changes to instructions declared by the
immutable task base; undeclared instruction, code/grading and unlisted skill changes
refuse preparation. The launcher requires equal model, effort, judge, repetitions and
lane across committed and edited arms and at least one task affected by the proposal.
The selection launcher refuses that comparison while a team task is selected, and says how
many to remove: team run groups cannot carry comparison arms.
An approved edit is not evidence of improvement; inspect completed evaluations before
the existing manual PR flow.

## Skill refinement

The no-op merge revision `e947d6a3f218` joins refinement revision `d912f46ac830`
and metrics/evaluation revision `d6a3f2189b07`. The later no-op merge `e947f6b8a02d`
joins that head with benchmark membership snapshot revision `f6b8a02d913c`.
The no-op merge `e947b79d42e8` joins that history with harness quota head
`b79d42e8a016`. The no-op merge `e947b955d610` joins that history with analysis
usage head `b955d610a015`; runtime expects this single head with all histories retained.

The Refine a skill panel prepares and launches the GE-native `skill-refinement`
plugin, named `trace-to-skill` before `0.6.0` (STA-172); migration `7ed01c51b572`
moved its settings, personal picks and run producers to the new name. Version `0.3.0`
adds the task's grader files and pairs ATIF with native logs (below); `0.2.1` added frozen authenticated discussion beside the objective
and existing evidence. User messages with saved refine intent are requirements, with later
corrections taking precedence; ordinary questions remain discussion and prior assistant
messages remain hypotheses. Discussion grants no permission
to edit outside the selected files, launch, or apply a candidate.
The snapshot includes at most 24 recent terminal turns and 128 KiB of dialogue.
Completed, failed and interrupted turns retain their authenticated user messages;
only completed turns contribute assistant answers. Partial failed or stopped answers
are excluded. Queued and running turns continue to block preparation.
Human excerpts take the budget before assistant excerpts and preserve message tails
when truncated; assistant excerpts use at most 16 KiB each. Sources retain complete
message digests and explicit omitted-byte counts. Coverage names included turns and
omitted turns/bytes; byte totals include eligible messages outside the 24-turn window,
using a database byte aggregate without loading those older messages. Incomplete
assistant answers are outside that eligible byte total. The UI reports this coverage
beside the proposal. Later conversation
changes do not change an existing packet; a new explicit preparation gets a new snapshot.
Retained assistant answer excerpts carry their original frozen evidence contexts; every
refinement read or restaging reauthorizes those contexts as well as the current proposal
scope. Legacy packets resolve their retained answer turn IDs within the same conversation
and refuse missing or foreign references. Human-only requirements remain recoverable
when unrelated historical evidence becomes unavailable. Refinement uses the shared plugin
settings, harness runner, Cloud SQL and CAS; there is no separate standalone service or
database. The scope is private Task QA, for whoever its launch switch
lets in. Benchmark conversations discover their refinement target from
that benchmark's enabled Prompts skill folders, using the imported eval set's
`se.toml` or saved Pick prompts selection. All eligible prose remains available,
and the caller's database-backed Prompts view defines initial editable files through
exact repository-to-overlay path mappings. Explicit empty saved choices stay empty;
without a saved view, enabled skill entrypoints start selected. Successful Prompts view saves
start target invalidation without waiting for active refetches, so queued selection
saves proceed. In-flight saves still refresh targets after the user leaves Prompts;
returning from another browser tab also refreshes these defaults. Users can adjust
editable files while the complete enabled skill bundle retains unchecked support
files. A skill whose `SKILL.md` a `plugin.toml` names as its entry is that plugin's whole baked
skill, so its scripts, config and brief templates are part of the bundle and its prose files are
eligible. Standalone prompt files, task instructions and unrelated plugin/uploaded
overlays are not skill targets. A benchmark without enabled repository skills
returns an empty target list with guidance to Pick prompts. Attached analyst
reports and traces are evidence, not a request to refine the analyst plugin.
While open, the panel names the harness and model refinement runs with from the
same plugin cards read as Settings → Plugins (2026-12-03,
[Zero display sync](zero-display-sync.md)): an everyone card gives the viewer's
own pick, so a non-admin is named theirs, and any other card gives an admin the
shared one.
New benchmark preparations use the latest saved Prompts draft; older feedback is
an explicit choice and does not replace that baseline. Refinement history is collapsed,
newest first, and opens one selected revision for evidence review. If refresh removes
the selected revision, both the selector and details fall back to the first result. Preparing reveals
history for explicit launch; unreviewed proposals are never activated automatically.
The current proposal appears in the transcript outside the collapsed controls, stays
available when history pages or filters change, and scrolls into keyboard focus after
preparation. A locally prepared proposal stays current until an unfiltered first-page
server refresh includes it; the newest server revision then becomes current, including
proposals prepared in another tab. Revising restores its objective and files into the same composer after
refreshing target choices from the server on every action, including a fresh cache.
A failed refresh refuses restoration instead of falling back to cached choices; removed
files show an error beside the action. Each ready proposal exposes one revise control,
including Prompts candidates before and after draft application.
A lost-response preparation retry reuses its request ID only while the objective,
selection and terminal discussion turn IDs are unchanged; completed, failed and
interrupted user corrections all start a new preparation identity.
Current-proposal refresh failures stay visible outside collapsed controls with Retry
current proposal, including when no candidate was cached. The same refresh failure is
not repeated inside the history controls.
The current proposal and unfiltered first history page share one read, and no refinement
read runs on a timer: a `refinement` stream event re-reads every page of the list. Opening
the default saved history explicitly re-reads that shared page even while its cache
is fresh, so newer cross-tab proposals are discoverable without focus polling.

The retained non-benchmark API supports registered plugins that opt in through
`skill.editable` prose paths; My Tasks no longer exposes a launcher. Plugin instruction rendering accepts an explicit inputs directory for
evaluation tasks; ordinary plugin runs pass `$HOME/<[inputs] folder>`, where
`plugin_exec.stage_inputs` lays the inputs out apart from the installed skill.
New benchmark refinement requests must name the Prompts target; historical
refinements remain readable and their owned rollback remains available.
Discovery reads the canonical repository selection without synchronizing or
writing the prompt workspace. It uses the overlay builder's canonical basename
validation; duplicate skill names require renaming or disabling one in Prompts.
Saving or resetting prompt picks refreshes the benchmark's open refinement targets.
Narrowed selections drop removed paths while retaining the typed objective; Revise
refuses historical paths outside the enabled selection. Target load errors retain
visible feedback and offer a retry.

Benchmark proposals offer Apply to Prompts after the user opens each retained diff
and enters review feedback. This saves immutable candidate bytes as drafts through
the existing workspace service, without evaluation, activation or a GitHub write.
The success link opens Prompts for testing; Refine these drafts with feedback
prepares the next iteration from those saved drafts and retains prior feedback.
Plugin proposals retain their evaluation-gated private activation flow. The API
refuses activation for Prompts targets; historical active revisions can still roll back.
The Prompts review form, apply/reject actions, applied receipt and cache refresh live
in `PromptsDraftReview`; candidate evidence and diffs remain shared with plugin revisions.
Evaluation setup remains in the refinement card.

### Refining from an issue (2026-11-01)

The Analyze panel offers Refine on an issue whose `where` is `agent_setup`, on a custom benchmark,
to its owner or an admin whom Task QA's launch switch lets in, unless the issue is dismissed. Other kinds and public datasets show no button: the loop
tunes the agent's setup, and a refinement target is a benchmark's Prompts. Production held 525
`agent_setup` issues of 846 on 2026-11-01.

Refine opens Task QA in place at `?view=qa&issue=<id>` (a URL rewrite the page follows, with no router navigation), and `GET /task-qa/benchmarks/{id}/issues/{issue_id}/start`
(`task_qa_issues.issue_start`) turns the issue into a context: its report, run groups, jobs and
trials, read through the admin's own rights, with `issue_id` on the context. The largest
`agent_setup` issue names 60 jobs and trials and the median 2, against a limit of 500, so a start has
no narrowing step. A jobs report's attempts usually name no run group (14 of 15 such reports on
2026-11-01), so their jobs find their groups through `group_job_membership`; a trial whose job no run
group holds stays out, since Task QA selects evidence by run group. The report that read such a job
stays out too, since Task QA opens a jobs report only with every job selected, and its held trials
still start the conversation (2 of the 14 ready jobs reports on 2026-11-01). `IssueStart` shows that
evidence.
Start refinement creates the conversation, chooses Refine skills, opens the selectors and places the
issue's change and expected result in the composer once, and only while the conversation has no turn,
so a later open of that conversation keeps what the composer held. The panel hides at that moment
rather than when the URL drops the issue, so a second click cannot open a second conversation.

The issue stays on `QaContext.issue_id`, so it survives a reload and reopening from history, and
`PUT /sessions/{id}/context` keeps the stored one whatever an evidence edit sends. A context issue
that is gone or unreadable loses the link without refusing the conversation. `create_refinement`
copies it to `SkillRefinement.issue_id`, Apply to Prompts copies it to
`prompt_workspaces.origin_issue_id`, and the overlays read hands it to the launch's arms. Applying a
refinement with no issue clears it. So does the first skill edit saved onto a workspace with none,
however the last one went (Discard, saving its committed bytes, or an Apply that restored them), since
those arms no longer test that change; a `[prompts].files` template edit left behind holds nothing, because those
templates never enter the arms (a brief template a plugin skill bakes does, as a member of that skill). The run then lands on the issue as [GE Analyze's measured
verdicts](../strategy/ge-analyze-implementation.md) describe.

Draft application validates the full frozen bundle and selected file boundaries
inside one transaction, checking repository ownership, import, enabled skill roots,
exact source mappings and draft edit revisions against preparation. Changed user
drafts, including a file edited and restored, require a fresh refinement. The
workspace content revision advances on skill/template saves and removal of draft
rows, so restoring repository bytes or discarding a new edit cannot revive a stale
review. Any such workspace save invalidates the snapshot, including template saves
outside the selected skills. Both target discovery and snapshots use the overlay
builder's shared source mapping; only discovery filters out ineligible prose.
Historical proposals prepared from a private active baseline cannot apply drafts
when that baseline differs from their frozen Prompts snapshot. Retained proposals
prepared before provenance snapshots remain readable but require fresh preparation
to apply drafts. Snapshots without a workspace content revision also require fresh
preparation. A receipt in feedback permits retries only while the saved drafts
remain unchanged; copied parent feedback cannot apply the next candidate implicitly.
The handoff reuses its authorized repository snapshot and batches file edit writes;
GitHub reads do not grow with the number of changed files.

Preparation validates context revision, execution capacity and authorized evidence
before building overlays. Its source benchmark, conversation and workspace locks
remain held through the bounded stream and refinement insertion; a rejected request
rolls back generated overlay rows. Preparation and decisions share the caller's
two-upload admission limit with ordinary uploads.

Preparation freezes the complete skill overlay, selected editable files, objective
and evidence scope. Preparation reads the selected final baseline as bounded UTF-8
text and rejects an editable/objective/feedback packet already over 16 MiB. The full
evidence packet is checked during staging before Cloud Run starts; adding evidence
can still exceed that cap. Uploaded report-only analyses lack analyst execution and
are refused for refinement, while remaining usable in ordinary Task QA.
Prompts preparation validates requested editable paths against the enabled targets,
then freezes the current edited full skill overlay. New benchmark preparations use
the latest saved Prompts draft, including when an older private revision is active.
An explicitly linked older revision contributes its candidate and feedback without
replacing this baseline. Plugin preparations retain their compatible private active
candidate behavior. A request UUID deduplicates preparation. Staging retains one
packet and input manifest: editable baseline bytes, source identities and digests,
file paths and byte counts, full source artifacts, the complete baseline bundle and prior feedback.
The plugin publisher combines retained and synthesized input directories without
duplicate paths, preserving file modes and empty folders.
A linked revision also receives the prior candidate as a proposal, not evidence.
Skill refinement `0.2.0` packets inventory evidence without downloading prefixes or limiting the file count to 499.
The version change fences queued `0.1.0` executions and excludes overrides for that older contract.
The serialized packet remains capped at 16 MiB, including the editable baseline and objective.
Construction and retained packet reads use the same size limit.
Report files, receipts and prior proposals consume the same inventory byte budget as analyst traces.
The remaining trace budget first reserves serialized baseline, objective, feedback and framing bytes.
Trace enumeration rejects minimum path metadata that cannot fit before opening the file.
After opening, it measures the file size and checks the resulting metadata before CAS upload;
refusal closes the stream and named-object store.
The agent selects staged files to read and cites their packet source IDs. Empty and large files
remain in the inventory; empty `text` means content was not preloaded. Citation reads fetch a
64 KiB prefix on demand from the authorized source digest, scrub it, show its first 16,000
bytes and report omitted bytes; the scrub reads past the cut so a key block it would split
is still masked. Since 2026-10-31 a run file's source digest names the trial tree's raw object
(#1320), so this scrub is what keeps a citation clean; a packet from before then points at text
scrubbed once already, which a second scrub leaves unchanged.
Missing objects and provider prefix-integrity failures return unavailable evidence (HTTP 409).
Existing packets keep their stored excerpts. Full files still stage before the agent starts,
now in the job rather than the worker, so a large selection holds no worker CPU and cannot
stall dispatch; the job's execution timeout gained the hour staging was allowed.
Analyst trace files stream from their named objects into CAS. Oversized packets refuse staging.
A selected analysis with no retained traces (an uploaded report, an older run, or no trace
storage) stages its report alone and never refuses; the skill tells the refiner an absent
trace proves nothing. Names are listed first so a `home/<x>` is left out when
`home/<x>.trajectory.json` was retained; unpaired natives, `cli/*` and `.atif-status.json`
receipts stay.
Since 2026-11-02 every plugin gets the files a benchmark trial's record writer names
(`trial_records.recorded`): trajectories, logs and grading output in the trial and each
step, plus, in an agent folder with no `trajectory.json` (a run that failed), the CLI's own log
under the name the harness registry gives it and, since 2026-11-03, every `.log`, `.err` and
`.jsonl` file at any depth there. Plugins also get any file the trial's current record holds
(`trial_records.record_paths`), such as a CLI log beside an ATIF no copy parses. With no current
record yet, every CLI log stages, since nothing has said which ATIF parses; that folder's other
streams wait for the record. On 2026-11-02, 391 of 6,794 complete trial records
had no trajectory; their agent folders also held CLI data folders (5,324 files for one opencode
run), which stay in storage. So do the workspace under `artifacts/`, container state snapshots,
configs, and any native log or stderr beside an ATIF. Text ones are the trial's rows; a binary
file there, such as a verifier's screenshot or database, stages with no row. The recorded listing names only what was staged and counts the rest under
`omitted_unrecorded`, which run-analysis carries into each execution's facts (`unrecorded_files`)
and its report's download line, so an absent workspace file is not read as one never written. Cause: analysis `17b804ea` of run group `7036925a` (254 trials) staged
46,747 files and 3.35 GiB, mostly a Rust build under `artifacts/`, and the 8 GiB job ran out of
memory. The same trials now stage 2,660 files and 169.7 MiB. The run-analysis replay hard-links each
staged file into `raw/` instead of copying it, since the job's filesystem is held in memory; the
inputs stay whole for a second replay, the eval collect hook and a re-plan, and a copy is the fallback.
A run's recorded `/trials/{id}` bodies leave out the launcher's grading retry choices, on every
lane and for both run-reading plugins, so the `grading_*` fields stay at their defaults. Working
them out read `task.toml` from every version of the task for every trial, and neither plugin
reads them. The trial page and the chat's trial tools keep them.
Each selected execution's grader comes from the manifest it ran, so a draft arm reads its own
tests. `_task_grader_entries` resolves `task_sources`, reads each distinct manifest once, and
stages `is_grader_path` files by CAS reference under `task-graders/<manifest hex>/`:
`task.toml`, `tests/**`, `steps/*/tests/**` and registered verifier companions, at the root or
in a step. `solution/**` never counts, by the principal's decision, so the refiner learns what
a grader rewards without a reference answer to copy. `task-graders/index.json` maps each job
to its task, revision, manifest and folder. The refusals `task_sources` raises still refuse;
a manifest unreadable from CAS after that is marked `unavailable` in the index and the
refinement proceeds.
Benchmark executions, analyst native/ATIF traces, analysis reports and task graders remain
distinct source kinds. The `analysis_files` tool pages a report's files 100 at a time from its
`analysis_files` rows (`{items, next_offset}`, as `task_files` pages), narrative files only
when the asker may not read the evidence, and `analysis_file` finds its file by row (2026-10-21). Selected analyses with private overrides stage the actually executed
overlay manifest and full files as owned `executed_skill` evidence, separately from
the editable baseline. Execution receipts name both overlays and manifest digests,
flag content mismatches, and never infer execution identity from the current pointer.
They use `execution-receipts/<analysis_id>.json`, separate from uploaded `reports/` paths;
the shipped refinement skill reads this reserved receipt path.
Missing historical shipped bundles remain an explicit evidence limitation. An immutable packet is reused on staging retries. The staging coordinator delegates
evidence collection and CAS packet assembly, then reauthorizes under a row lock
before persisting the winning snapshot. These artifacts can
contain prompt injection. Skill refinement uses the existing credential-bearing,
egress-enabled plugin sandbox: TM-30 explicitly accepts that shipped-plugin evidence
risk through November 12, 2026; evidence instructions do not isolate credentials.
This acceptance does not cover substituting another user’s private instruction bundle,
which admission and execution reject through the credential-owner check.

GET lists saved revisions without mutation in newest-first pages (20 by default,
50 maximum). A queued analysis with an execution handle and launch timestamp reports
`execution_status: launched`, which confirms submission rather than provider start.
Ready, failed and cancelled statuses take precedence. The panel exposes older/newer pages and an Activated revisions only
filter using current activation pointers. `plugin_run_finish` collects the revision
a run was launched for, as the conversation's owner, and appends a `refinement` event
to the session; `plugin_run_launch` appends the same event once the execution is
recorded. An open conversation re-reads `GET /refinements` on that event, so the panel
holds no timer and a run finishes into a proposal with no page open. Collection commits
each revision separately and marks malformed outputs invalid without hiding healthy
siblings. Unreachable CAS storage or a revoked source leaves the revision unchanged,
and the worker's batched reconcile retries it (`collect_refinements` in
`reconcile_remote_lanes`); a report file that can never be read marks it invalid.
Collection and cited-source reads share a bounded packet
reader that checks the retained digest before parsing. Citation artifact failures
return 409 after authorization without exposing altered text; missing source IDs
still return 404. Diff reads also
isolate unavailable artifacts: the card keeps adoption disabled and its Retry artifacts
button reads them again. Analysis listings batch revision/conversation lookup
and reauthorize each distinct frozen benchmark/context once per request, including
failed authorization results. Distinct source scopes still receive separate checks.
Shared analysis listings scan bounded pages after source authorization, so unreadable
recent reports cannot consume the requested limit or hide older readable reports.
The refinement list checks session ownership before per-revision authorization and
reauthorizes each distinct frozen context once per request; only a passed check is
remembered, so a refused context is checked again for each revision. Revoked current or
historical conversation sources cannot hide recovery metadata.
Conversation content still requires every retained source scope to be readable.
Revoked evidence yields only owner recovery
metadata, with no objective, paths, candidate, feedback or report content.

A completed candidate must name this refinement, existing editable paths, exact
baseline digests and known evidence IDs. The API checks these independently of the
plugin's final check, scans replacement text for secrets, and creates a complete
candidate overlay with unchanged files and modes preserved. Generated trees obey the
same unpacked-byte and entry limits as uploaded overlays. Candidate output cannot
replace trusted checker code. The panel shows diffs, claims, counterexamples and
retained source excerpts. Rejection records feedback; another attempt links to the
rejected revision and carries that feedback forward. An insufficient-evidence result
retains full SUMMARY.md with `no_candidate` status; history stores only its first
4,096 characters and analysis/path reference. It produces no adoptable overlay.
System summaries and validator errors use `outcome`; only reasons with an authenticated
actor enter the next packet as human feedback, including when reading older history.
Failed or cancelled induction marks the revision terminal. Relaunch refuses with
a create-revision instruction; Revise preserves the prior execution and its access checks.

Evaluation uses the existing comparison launcher with two frozen skill overlays.
Overlay discovery and preparation require a private benchmark; public and unscoped
conversations offer plugin targets only. Discovery refuses archived sources and sources marked for deletion.
Preparation shares the source benchmark lock before locking its conversation, and
refuses archived sources and committed deletion before retaining a revision. Legacy
archives still allow owned rollback; admitted deletion retains
its existing recovery fence. Benchmark deletion refuses while a linked induction is
queued; cancel it or wait for completion first. Generic analysis deletion refuses
executions still referenced by a refinement, preserving its retained history.
Idempotent preparation replays reauthorize the saved revision scope even after conversation evidence changes;
revoked sources return 404, while history retains redacted recovery metadata.
New induction launches take the activation-target lock before the refinement row
and require the frozen active baseline to remain current. Evaluation shares that
baseline check; an already-linked queued induction reuses its immutable execution
even if the activation pointer subsequently changes.
The evaluation picker fetches 100 tasks per page and retains at most 200 selections
across pages. The picker offers private benchmarks only; a benchmark-overlay revision is restricted
to its target benchmark, which the picker reads by id because an admin's own benchmark list omits
another account's, while plugin revisions can select another of the caller's private benchmarks.
For plugin skills its private benchmark may differ from the conversation's benchmark, so analyst
skills can run on separately authored analysis eval tasks. The evaluator is not
rewritten by refinement. Harbor empties each injected skill folder before copying
the complete overlay. Evaluation tasks must keep case inputs and trusted checker
files outside that folder and reference those stable paths; data baked inside the
replaced folder is removed. Model, judge, effort, repetition and lane settings must
match between arms. Configuration share-locks the evaluation benchmark and requires
every selected task to be a current member before retaining a proposal. Evaluation
admission locks the source benchmark, activation target, refinement and proposal in
that order through the comparison transaction. It refuses a changed active baseline,
so replacement or rejection cannot overtake an admitted launch. A skill proposal has `evaluation_ready` status and can lack a
chat turn; it does not approve or write a prompt workspace. Existing prompt proposal
approval rules remain unchanged.
Controlled comparison reruns reauthorize the same frozen proposal before submission,
including task selection, overlay identities and current activation state; a key the
rerun replaced passes the approved-request match ([comparisons](task-qa-comparisons.md)). Successful
submission changes the effective evaluation pair while retaining prior comparison and
group IDs. Failed submission and idempotent replay do not replace that pair. Adoption
checks the effective pair's completed, scored trials; a failed rerun is not adoptable.

The history filter “Currently active only” follows the owner's current activation
pointers. It does not filter enabled Prompts skills or every revision activated in
the past.

Prompts activation rebuilds the current full enabled bundle under the workspace
lock and compares its canonical manifest digest with the prepared baseline. Changes
to enabled skills, editable prose or support files require preparing again. The
workspace lock serializes picks, edits and discards through the final activation
write; a successful check deletes its temporary edited overlay row, retaining the
workspace's cached committed overlay. Historical reads, replay and rollback use
their retained scope without this activation-only freshness check.

Activation requires both comparison arms to finish with every planned trial scored,
plus an explicit human decision and reason. Adoption and rejection reauthorize the
frozen evidence; ownership-only rollback remains available for recovery. Completion alone does not claim improved
quality. The decision retains the evaluation summary and atomically replaces the
user's active pointer only if its expected predecessor still matches. Plugin
activation affects that user's newly admitted executions of the same plugin version.
Queued-launch deduplication includes the resolved overlay identity, so changing
the active skill admits a distinct run while preserving existing work.
A private override must belong to the configured credential owner, checked at admission
and again by the worker before staging and secret materialization. Launches on an
Admins-only card's credential still work for shipped plugin instructions. Before staging any private
override, the installed plugin name/version must match the admitted producer; a
deployment change refuses the queued override and requires a fresh launch.
New admissions use the shipped bundle until a compatible revision is prepared.
Settings lists no skill revisions: its Private skill revisions section and the
`/task-qa/skill-activations` list and reset routes were retired on 2026-11-10, when no
activation was live. An owner recovers an active revision through Roll back in Task QA,
which Task QA's launch switch must still allow them. Benchmark activation supplies the overlay only
when the user opts into `use_active_skill` and supplies no explicit overlay.
The submit route freezes the resolved overlay in the saved launch request and each
child job configuration; omitting the opt-in retains the image default. Frozen
QA experiments refuse that opt-in so the approved arms cannot change. Request replay retains the original run. Rollback restores
the previous pointer or the shipped default. Cross-version fallback records a visible
system outcome separate from the unchanged human reason; incompatible predecessors remain superseded and stale candidates must be
prepared again against the current baseline. Neither action changes queued work.

Generated refinement overlays carry a durable owner-only marker. Their frozen job
records, groups, ingested trials and derived analyses retain that privacy independently
of revision history or nullable job links. Other admins cannot read or launch those
bundles, select their jobs in QA, or retrieve their run details, logs and trial artifacts.
Live trial previews and final streamed trajectories enforce the same owner policy
before output reads, for UUIDs and live references on local and remote lanes.
Ordinary uploaded overlays and executions retain existing admin access. Downgrade
refuses while private execution evidence remains rather than dropping its access marker.
Native Harbor trial analysis inherits source privacy in a job-level `owner_only` config
marker at admission and staging; derived trials retain it after source and job deletion.
Recommendation follow-ups inherit predecessor privacy even after an override reset;
admission and staging still authorize the predecessor before copying recommendations.
Operators can cancel private jobs, groups or plugin analyses through admin-only `operator-cancel` routes
that return only an acceptance acknowledgment; private read projections stay denied.

Refinement evidence reads reauthorize their frozen scope; using or clearing an
owned activation does not require access to its old evidence. The My Tasks run picker lists the runs `authorize_context` accepts (`visibility.job_owned`: the caller's own, and for an admin every run that is not private skill evidence) before pagination.
Generic plugin
diagnostics apply source authorization to refinements, private overlays and derived
comparisons across inventories, file lists, individual downloads and archives.
Inventories scan bounded batches until the requested number of authorized rows is
found or history ends; unreadable recent runs cannot hide older readable runs.
Benchmark rounds and overall leaderboards apply owner-only group, trial and job
privacy before aggregation, including snapshot metadata and failure counts.
Ordinary admin diagnostics retain their established access policy. Benchmark deletion
refuses while it would remove an active revision or a rollback predecessor; the
owner can roll back that activation in Task QA first. Rollback and deletion pins use the
same reachable predecessor chain, stopping at a recorded reset or the shipped default
while retaining the full
audit history. Mutations lock the source benchmark, target activation and revision
rows in that order. Deletion holds the benchmark lock through validated purge admission
and commits `deletion_started_at` with the purge audit before deleting any artifacts.
Activation refuses marked sources even after cancellation, storage failure or disconnect.
Retrying deletion completes recovery; invalid confirmations roll back without a fence.
Removed or invalid plugin packages return the same activation conflict as a changed
version, rather than an internal error. Refinement reports open with their own heading and no empty jobs-history lookup.
The QA broker reauthorizes each listed revision's frozen evidence before returning
its objective; revoked rows expose only owned ID/status/unavailable metadata, while
healthy siblings remain readable. It can list and read revisions; it cannot launch,
activate or reject them. Target, context, candidate metadata, feedback and activation
history documents are retained in JSONB; candidate file bodies stay in CAS; SQL queries use relational identities.
Schema downgrade refuses while refinement rows, refinement executions or ordinary
analyses with a retained private-overlay identity remain, even if their source
benchmark and refinement chain have already been deleted.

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
On `dev.standardenvs.com`, the tunnel routes only
`^/task-qa/runtime/[0-9a-fA-F-]{36}/[0-9]+/(next|events|tools)$` to the hosted API
at `http://127.0.0.1:8001`. Other paths keep the web service and its sign-in boundary.
Set `GE_WORKER_TASK_QA_API_URL=https://dev.standardenvs.com` in the
control-plane Secret Manager env and recreate the worker after changing it.
No production runtime depends on a developer machine. Enabling Settings alone does
not deploy the updated image or supply the worker's API URL.

Focused API, worker, harness and UI tests cover duplicate events, ownership,
revocation, stale approval, exact revisions, fixed judge settings, native interruption,
checkpoint privacy and restoration of the panel.

STA-653's session unit tests advance the native checkpoint and committed-claim
deadlines without waiting on wall time; native file fingerprints and broker
claim processing remain real. The optional-stream limit test stages the native
files and checks usage fallback and deduplication against a mocked Harbor agent
factory, not a live converter.

Local real-model acceptance uses
an isolated test database and a local broker adapter; it does not prove Cloud Run
network reachability or a deployed production image. See the plugin's acceptance
record for the executed cases and their limits.

The October 15 hosted acceptance record adds real open chat, selected-report
answers, same-thread idle resume, refinement, six scored paired evaluations and
temporary private activation through Cloud Run and GCP Batch. A fresh candidate
execution completed and rollback restored the shipped skill. The new post-rollback
analysis has no overlay and completed with the full shipped skill observed in its
native trace, a rendered report and valid ATIF traces. Relative report citation
navigation passed the October 16 hosted check after PR #989 deployed: summary,
nested task report and results CSV all opened inside the viewer. See
[`packages/plugins/skill-refinement/ACCEPTANCE.md`](../../packages/plugins/skill-refinement/ACCEPTANCE.md)
for the retained identities and deployment evidence; the earlier local checks
remain separate.

The composer displays a pending question immediately for Enter and Send, then uses the
accepted turn returned by the API while history catches up. History and optimistic turns
are reconciled by durable request ID, so SSE-before-POST delivery cannot duplicate a
question or collapse separate identical questions. A rejected submission restores
the draft through assistant-ui and retains its request ID for retry; the panel displays the
error and retry guidance. Evidence saves block submission until the revision refreshes.

Early indexed failures recover missing harness pins only from a uniquely matching recorded
job agent. Unindexed jobs use the retained slot revision digest, falling back to the frozen run
task digest when no draft override exists. Clear run evidence
returns to task-only context; the picker height is capped to leave the transcript visible.

## Compute usage metering (2026-10-18)

Each conversation generation is one compute usage attempt (`task_qa:<session>:<generation>`) under its plugin's feature (`task_qa` for Task QA, `conversation_feature` for the rest), recorded with the plugin job's template shape before `:run` and closed from the execution's own times; Settings gains the owner-only Compute usage section beside People (`compute-usage-metering.md`).

Since STA-950 ([ADR-0046](../adrs/adr-0046-prepaid-launch-gate.md)) a conversation reads the
prepaid launch gate whenever it would start a runtime: creating a session, opening an idle or
failed one, and a message to an idle or failed one. A message to a queued, starting or running
session is not gated, since its runtime was admitted. An enrolled prepaid organization with no
credit left gets 402 and the session stays as it was. Otherwise the session stores the owner's
organization the gate read (`task_qa_sessions.organization_id`), and the worker files the
generation's attempt there ([organizations](organizations.md#prepaid-launch-gate-sta-950)).

---
type: adr
title: "ADR-0079: Live Tracing for External Coding Agents"
description: "Decided architecture for live agent tracing: a workflow is a trace folder, an SE API key carries an optional immutable workflow_id, clients project and mask steps locally into create-only batches in a private bucket, and the API streams them over database-woken SSE without polling."
resource: "services/api/src/ge_api/services/api_keys.py"
tags:
  - adr
  - traces
  - api-keys
  - live-events
  - storage
status: stable
timestamp: "2026-12-22"
sources:
  - "services/api/src/ge_api/db/tables/identity.py"
  - "services/api/src/ge_api/services/api_keys.py"
  - "services/api/src/ge_api/routers/settings.py"
  - "services/api/src/ge_api/routers/workflows.py"
  - "services/api/src/ge_api/services/trace_ingest.py"
  - "services/api/src/ge_api/services/live_metrics.py"
  - "services/api/src/ge_api/services/trace_reads.py"
  - "packages/ge-core/src/ge_core/gateway_key_runs.py"
  - "cli/src/ge_cli/_workflow.py"
  - "cli/src/ge_cli/_workflow_state.py"
  - "packages/ge-core/src/ge_core/live_relay.py"
  - "services/api/src/ge_api/schemas.py"
  - "services/zero/src/schema.ts"
related:
  - "okf/adrs/adr-0013-self-service-api-keys.md"
  - "okf/adrs/adr-0048-per-user-transfer-metering.md"
  - "okf/architectures/trace-data.md"
  - "okf/architectures/live-events.md"
  - "okf/architectures/zero-display-sync.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1935"
  - "https://linear.app/standard-environments/issue/STA-1147"
  - "https://linear.app/standard-environments/issue/STA-1904"
  - "https://linear.app/standard-environments/issue/STA-1928"
  - "https://linear.app/standard-environments/issue/STA-1104/setup-capability-to-add-realtime-tracing-to-coding-agents"
  - "https://linear.app/standard-environments/document/plan-live-tracing-for-your-own-coding-agents-sta-1104-42a207e18190"
---

# ADR-0079: Live Tracing for External Coding Agents

## Status

Accepted (2026-12-21; amended 2026-12-22 and 2026-12-30). Built across the STA-1104 ticket sequence:
the folder rule for owners of any role landed in STA-1136, the `api_keys.workflow_id` mapping
and its Zero and Settings reads in STA-1138, the run and session tables, both write routes
and batch storage in STA-1139, and the three workflow read and session SSE routes in STA-1209.
STA-1243 adds the workflow connection check.
STA-1936 adds each session's running metrics (decision 8).
The remaining components described below are decided design to be implemented and updated here
by their tickets (STA-1137, STA-1140 through STA-1148, STA-1207 through STA-1208).

## Context

Platform-launched runs already stream live transcripts, while a coding agent running on
a user's own machine (Claude Code, Codex, Antigravity, Grok, or Pi) has no live ingest
path and no workflow identifier to file sessions under. Users need to create a workflow
under `/tasks?section=workflows`, obtain a workflow id and an SE API key, connect a
local agent, watch sessions live, and feed completed traces into evaluations, Task QA,
and trace-to-skill without slowing the single-process API.

## Decision

1. **A workflow is a trace folder.** There is no second workflow container: `workflow_id`
   is `trace_folders.folder_id`. Folder naming, sharing, deletion, and live folder
   notices (`trace_folder:<id>`, `trace_folders:<user>`) already exist in
   `services/api/src/ge_api/services/traces.py` and
   `services/api/src/ge_api/services/live_changes.py`. Owners of any role read
   their own folders, and admins and devs get 404 on other users' folders, an earlier
   share included (`_read_access`, STA-1136).
2. **SE API key to workflow mapping (implemented in STA-1138).** `api_keys` carries a
   nullable `workflow_id` foreign key referencing `trace_folders.folder_id` with
   `ON DELETE SET NULL` and a partial index (`WHERE workflow_id IS NOT NULL`).
   - A key belongs to at most one workflow; a workflow may have multiple keys for
     rotation or multiple machines.
   - `POST /settings/api-keys` accepts an optional `workflow_id` owned by the caller
     (verified under `FOR KEY SHARE`; unowned or missing ids return 404). Keys are still
     created only from a signed-in browser session, by a contributor, an admin or a dev
     (a lab account gets 403), and shown once (ADR-0013). They have no expiry and last
     until revoked (2026-12-24), so traces do not stop on a date.
   - The mapping is set at creation and does not change afterwards. Deleting the
     workflow revokes the key (2026-12-24, STA-1417). Before that the key went on working
     as an ordinary SE key.
   - A workflow key can also have gateway access. STA-1147 matches gateway cost
     (`gateway_key_runs`) by key prefix and session id. A workflow key cannot upload
     a [State Pack](adr-0132-eval-library-artifacts.md) to the owner's Eval library (STA-2092).
   - `ApiKeyRead` (REST `GET /settings/api-keys` and `POST /settings/api-keys`) and
     Zero's `api_keys` publication expose `workflow_id`; workflow views filter the
     owner's live keys by `workflow_id` instead of adding a per-folder key route.
3. **Runs and sessions (implemented in STA-1139).** Live runs cannot use `trace_groups`
   (which allows one lead per group and requires a finished upload digest). Two tables
   hold live runs:
   - `trace_runs`: `run_id`, `workflow_id` (`ON DELETE CASCADE`), `lane` (not null,
     defaults to `default` when the sender names none; validated as a single safe
     path segment — no `/`, `\`, `.`, `..`, or control characters), `name` (unique with
     `(workflow_id, lane)`), `folder` (not null, unique with `(workflow_id, lane)`,
     generated once on creation as `<YYYY-MM-DD-HHMMSS>-<id8>` in UTC), nullable
     `source_url` (`http://` or `https://` check constraint), `started_at`,
     `last_event_at`, `ended_at`. `<id8>` is the first 8 characters of the lead session id.
     It is the first 8 of `run_id` instead when the lead id has characters other than
     letters, digits and `-`, when another run in the lane already has that folder, or when
     the run has no session yet. A first batch makes its run, or a server can make it earlier
     with a link back to what started it (`trace_ingest.start_run`); such a run has no
     session until an agent sends one. A first batch can also supply `source_url`.
   - `trace_sessions`: `session_id`, `run_id` (`ON DELETE CASCADE`), `cli` (open text,
     no fixed enum), `cli_session_id` (`(run_id, cli, cli_session_id)` is unique), nullable
     `parent_cli_session_id` (stored by name because a subagent's first batch may arrive
     before its parent's), `seat`, `se_key_prefix` (not returned on reads), `last_batch`,
     `step_count`, `total_tokens`, `estimated_cost_usd`, `model_name`, `byte_count`,
     `metered_bytes`, nullable `trace_group_id` (`ON DELETE SET NULL`, linked by STA-1144),
     `started_at`, `last_event_at`, `ended_at`, and nullable `metrics` (decision 8).
4. **Client-side step projection and local CLI commands (decided for STA-1137, STA-1140,
   STA-1141, STA-1208).** The step projectors move into `ge_cli_core` so the user's
   machine parses, masks, and builds ATIF steps; the single-process API never parses
   transcripts. The CLI group is `se workflow` (`connect`, `hook`, `done`, `status`,
   `off`), leaving `se trace` for gateway call records. Before saving a connection,
   `se workflow connect` takes the workflow's name or its ID (decided 2026-12-24, as people
   know the name and the ID is only in the page's address). It looks a name up in
   `GET /trace-folders` with the workflow key and saves the ID, so a renamed workflow stays
   connected. It then calls `GET /workflows/{workflow_id}` with the workflow key
   at the address saved by `se auth`, or, when `SE_WORKFLOW_KEY` and `SE_WORKFLOW_URL`
   are set and `--key-stdin` is not given, with that key at that address, without a login
   and without saving the key. A failed check preserves the previous connection.
   Success prints the workflow name, ID and address. `status` also shows that address.
   `status --check` (STA-1275) repeats that call with the key and address `status` resolved,
   checks each CLI's hooks as its registry row says, and exits 1 when either fails; `se`
   saves nothing from it and no send depends on it. The session also reports a send
   answered 401 or 403 (STA-1275): the uploader leaves a marker for that CLI session, and its next
   prompt or turn-end hook (Pi: turn end) prints it once as `systemMessage`, which Pi's extension
   shows with `ui.notify`. Antigravity shows none. The uploader keeps each batch reply's run ID
   in the session's file, and `status` prints that run's page: the run of the shell's own
   session before `SE_WORKFLOW_RUN`, since hooks in a shared process drop that variable.
   The project config file holds only the workflow ID. A nonempty `SE_WORKFLOW_ID`
   overrides it. Each CLI can also supply a default ID and seat from
   `standardenvs.json` in its user folder (STA-1272). A file key travels only to
   its own API address for its own workflow. Saved keys still use the login
   address. If a file names a different address, the client withholds the saved key.
   A project cannot set either address or key.
   `SE_WORKFLOW_KEY` and `SE_WORKFLOW_URL` connect a machine that has no login or file
   (STA-1272). The key is used before a file's or a saved key and goes only to that
   address; without the address the client sends nothing. The address without the key
   sends no other key there: it must equal the address of the key in use, or the client
   sends nothing. There is no variable for `agent_id`, since `SE_WORKFLOW_SEAT` sets it.
   That key has its owner's account access, and commands the agent runs can read it from the
   environment, as they can from a saved file. The guide says to make one for that machine
   alone, with an expiry, and to revoke it when the machine is gone.
   Hooks detach immediately, coalesce changes within a second, and run no
   background daemon or polling loop. A Claude Code reply with tool calls goes out once
   its `PostToolBatch` hook has listed those calls and the session file has their results;
   no line in that file marks a reply's last call. Claude Code ships first through its
   own small public marketplace repository (`standard-envs/live-traces`). Codex follows in
   STA-1145: `se workflow connect --cli codex` adds the hooks to the user's Codex
   settings after their own, and the user approves them in Codex. Antigravity uses
   its own named hooks and transcript reader. Pi also connects through
   `se workflow connect --cli pi`, which writes one extension under Pi's own
   extensions folder and Pi loads it without a separate approval prompt. Grok terminal
   connects through `se workflow connect --cli grok`, which adds nine hooks to
   `~/.grok/hooks/standardenvs.json` (or `$GROK_HOME/hooks/standardenvs.json`), the user
   trusts the project folder, masked tool results are kept privately on disk until
   joined by `toolUseId` and confirmed by the server, and `SE_WORKFLOW_` terminal
   variables apply.
   Setting `enabled` to false pauses that CLI across projects. Hooks can miss
   both edits of a pause and resume, so the client drops unsent work through
   the file's change time on any edit. Removing it restores ordinary lookup.
   The client keeps per-project off periods in private user state. It excludes
   lead and subagent messages written while off, including their tool results.
   Once tracing is off at any point of a Claude Code or Codex turn, nothing more
   of that turn is sent, sub-agents included, until the next prompt.
   Pi skips a turn that crosses either switch, including its tool results.

   Antigravity retains steps sent before a switch and drops steps while held.
   It records the acknowledged byte offset and interval together so reconnecting
   and retrying preserve those exclusions.
5. **Where a run starts and stops (decided for STA-1139, STA-1140, STA-1143).**
   - A run is one piece of work, cut by `se workflow done`. Without `done`, one
     session is one run and ends when the lead session ends. After `done`, the rest
     of that turn still arrives as late batches (leaving `ended_at` intact), and the
     next prompt after `done` starts a new run (`<session>-2`, `<session>-3`, …)
     from batch 1, step 1, and 0 tokens; sub-agents already running stay with the run
     that started them. After `/clear`, a new session starts a new run.
   - For an open unnamed lead, save the transcript position and pending end under
     the sender lock before contacting the server. Use the cut time if the position
     is unavailable. Keep the end with its run across a cut. A subagent can
     supply the first stored batch that lets the sender retry the end. A late
     child resumes its checkpoint even after the lead ends. Nested children
     follow their parent. For a direct child, use the run open at its start
     or, without a timestamp, at first sighting.
   - A lane can be saved with the connection (STA-1456): `connect --lane` puts it where it
     puts the workflow ID, and a new run takes `SE_WORKFLOW_LANE`, else the project file's
     lane, else the CLI file's, else `default`. A session keeps the lane a file or the default
     gave its run, so an edit cannot split it; the variable applies to the process that has it.
     The Setup panel's optional Lane or process name writes the option into its command.
   - With `SE_WORKFLOW_RUN` set (and optional `SE_WORKFLOW_LANE` and `SE_WORKFLOW_SEAT`),
     every session sharing that lane and run name joins one run across seats, CLIs, and
     `/clear`, ending only at `se workflow done`. After `done`, later batches keep
     sending without `reopen` so the run stays closed, also from a session of the same
     project on that machine that first joins afterwards, and `status` tells the user to
     choose a new `SE_WORKFLOW_RUN` for new work. A Codex session joins only from its
     own process in a terminal, such as `codex --no-daemon`; its shared background
     process gives hooks another terminal's variables, so there every
     `SE_WORKFLOW_` variable is ignored (STA-1146).
     Antigravity hooks also keep them from their own terminal process and ignore them
     for a shared server or an unreadable caller. For both CLIs a caller with no
     terminal, such as `codex exec`, keeps the key and address when both are set,
     and the ID with them, and drops the run, lane and seat: it sends where the machine is set up to, as a
     run of its own, never as the seat that started it (STA-1272).
   - `se workflow done` ends `SE_WORKFLOW_RUN`, or the calling CLI session's current
     run (by its row's `session_env_vars`: `CLAUDE_CODE_SESSION_ID`,
     `CODEX_THREAD_ID`, `ANTIGRAVITY_ROOT_CONVERSATION_ID`/`ANTIGRAVITY_CONVERSATION_ID`,
     `PI_SESSION_ID`, or `GROK_SESSION_ID` when present), or when no session variable
     is set the project's sole open run (refusing and listing open runs when more than
     one is open).
   - When sending is on for a lead session outside a named run, Claude Code (with a
     `live-traces` plugin newer than 0.1.2, which discards the output), Codex,
     Antigravity, and Pi pass `run_end_instruction(cli)` at session start
     through `se workflow hook <cli> --session-start` (Pi via `before_agent_start`,
     with `session_start_uploads=False`, one more try after a failed call and reset on
     `session_compact`); Grok does not give session-start hook output to the agent
     (its hook guide: `SessionStart` reads only a `systemMessage`), so
     `se workflow connect --cli grok` prints the same words for `AGENTS.md`.
   - A crashed run stays open showing `last_event_at` and is closed manually via the
     **End run** button (`POST /workflows/{workflow_id}/end`); no timer guesses run end.
   - Resuming after a plain close sends `reopen: true` (clearing `ended_at` and
     emitting start notices); after `done`, resuming stays closed and the next prompt
     starts a new run. Ending on the page leaves the local checkpoint unchanged.
   - A forked session is its own session and sends only its own turns, not the parent's
     copied into its log, even if the parent was never traced (STA-1503). Where the end
     of the copy cannot be found, the whole log is sent, so no new turn is lost.
6. **Live ingest, placement, storage, and transfer metering (ingest, `live/` batches and
   metering implemented in STA-1139, deletion in STA-1207, ended-run ATIF save in
   STA-1144).**
   - `GET /workflows/{workflow_id}` returns the ID and name using the same key check as
     batch uploads. After authentication, a missing workflow, an unmapped or mismatched
     key and a browser session without a key receive the same 403.
   - `POST /workflows/{workflow_id}/batches` and `POST /workflows/{workflow_id}/end`
     accept an SE key whose `api_keys.workflow_id` equals the path `workflow_id` (any
     other key gets 403; `end` also accepts the workflow owner's browser session). The
     batch route checks the key before it reads the body; its parsing, validation and
     server-side re-masking run off the event loop. Name fields (`run`, `seat`,
     `cli`, `session`, `parent_session`) and `lane` reject control characters, unsafe
     path segments, and oversized values with 422.
   - Numbered batches start at 1 with no gaps (`409` `batch_gap` or `step_gap` returns
     current `last_batch` and `last_step_id` so the client resynchronizes). Runs are
     placed under the workflow root matching `rex-agent-teams` layout
     (`workflow` -> `lane` -> dated run folder). The API stores live batches in the
     private `<project>-workflow-traces` bucket (`storage.workflow_traces_bucket`) because
     the shared Batch runner can list and read CAS objects, and it uses the private
     bucket's delete permission to remove a batch written during workflow deletion. A
     missing or refused bucket answers the upload 503, which the client retries, and
     nothing falls back to the CAS:
     - `users/<owner_id>/workflows/<workflow_id>/<lane>/<YYYY-MM-DD-HHMMSS>-<id8>/live/<session_id>/batches/NNNNNNNN.jsonl`
       (written once, create-only, with no database connection held during storage I/O;
       STA-1139; session folder stays a server UUID; client cursors are zeroed so local
       paths and inodes are not stored)
     - `atif/<cli>/<session>.json` (one `ATIF-v1.8` `Trajectory` per session,
       including subagents, streamed by the control worker straight from the stored
       double-masked `live/` batches — one conversion done once on the user's machine —
       using the percent-encoded CLI name and session id, or its SHA-256 when that name
       passes 200 bytes) and `run.json` (written last
       whenever any session had steps, carrying its lane and folder, per-session `session_batches`
       counters and `without_atif` reasons) under the same run folder once the run ends
       (STA-1144). One worker saves a run at a time, under a Postgres advisory lock that is
       tried, never waited for; a worker that finds it taken leaves the ask for a later try.
       `live/` stays intact so the run page plays as before; late batches and resumed runs
       rewrite only changed sessions' `atif/` files plus `run.json` under version checks
       without a second upload or migration. Raw masked logs and checksums are deferred to
       a separate ticket.
     - `GET /workflows/{workflow_id}/runs/{run_id}/files/{path}` streams `run.json`
       or an ATIF file in the run's folder under the existing workflow read rule.
       Each file requires the reader's credit check and counts as an artifact
       download under ADR-0048.
       `se workflow pull` reads the file names and hashes from `run.json` and verifies
       each file before publishing the lane and run folder locally.
     - `GET /workflows/{workflow_id}/archive` gives the workflow's owner its runs,
       uploads and refinement in one zip, free of charge (STA-1417); since STA-1772,
       for an ended run it omits a session's `live/` raw step batches when `run.json`
       lists that session with a saved `atif/` file (not under `without_atif`) whose
       `batches` count equals `trace_sessions.last_batch`, and keeps `live/` for open
       runs, unsaved or unreadable runs, `without_atif` sessions and sessions with newer
       batches (plus any batch numbered past `run.json`'s `batches`).
     - `GET /workflows/{workflow_id}/runs/{run_id}/archive` gives the workflow's owner
       one run's files under `run-<run_id>/` with `README.md`, free of charge and
       without calling refinement, applying the same covered `live/` skip rule
       (STA-1779).
     - If the workflow disappears during a write, `add_batch` tries to delete the
       batch, queues a fresh cleanup if that fails and returns 403.
   - Live batches skip the prepaid credit check, so with no credit the live copy stays
     viewable; session-end uploads (`se traces push` via STA-1144) keep the check.
   - Per ADR-0048, accepted batch bytes accumulate in `trace_sessions.byte_count`, and
     each end of a session records the bytes since its last end as one zero-cost
     `LocalTransfer.TRACE_PUSH` ingress event (`metered_bytes` holds how far they got).
   - A deleted workflow keeps its runs and files for 30 days, with nobody able to open them
     ([ADR-0096](adr-0096-deleted-data-is-removed-on-a-date.md)). Deleting its row then, or
     its owner’s `users` row, cascades its runs and sessions. A folder trigger queues
     deletion of the private prefix `users/<owner_id>/workflows/<workflow_id>/` in the same
     transaction. The control worker retries failures through `gateway_call_work` (STA-1207). A WorkOS
     tombstone requests removal of recorded gateway calls, and the account's workflows are
     then treated as deleted.
7. **Live reading and streaming without polling (routes implemented in STA-1209; pages
   decided for STA-1142 and STA-1143).**
   - Workflow owners and sharees read `GET /workflows/{workflow_id}/runs` (optional
     `lane` filter; `Run` includes `lane` and `folder`),
     `GET /workflows/{workflow_id}/runs/{run_id}`, and the SSE endpoint
     `GET /workflows/{workflow_id}/sessions/{session_id}/stream` (non-readers get 404).
     Pages group by workflow, then its lanes, then each lane's runs newest first.
     A lane's run row keeps exact usage in a `Usage` disclosure beside its compact summary.
   - **Agent summaries and estimates (STA-1935).** A seat can start several sessions.
     Run detail groups them by seat and groups sessions without a seat by CLI.
     Run and agent estimates sum the known prices and report how many sessions
     have a price. [Trace data](../architectures/trace-data.md#live-workflow-runs-sta-1139)
     defines the order, time span and coverage fields.
   - **Gateway spend (STA-1147).** On every lane the run list and detail look up
     [gateway summaries](adr-0051-gateway-key-run-summaries.md) for the workflow
     owner alone. A share grants access to estimates. Neither read exposes key
     prefixes. The session's opening key and CLI session ID identify its retained
     spend, even after key revocation. Changing keys leaves later spend on the
     other key. Reusing a session on the same key in two runs shows the same
     spend in both. Late calls count on the next read, even after the run ends.
   - A run counts each matching summary once and keeps estimates for uncovered
     sessions separate. In local header checks Claude Code and Codex helpers
     shared the lead's gateway session. Nested helpers were not measured.
     For these two tools we follow parent links within the same run and CLI.
     We assume a matched ancestor's gateway row covers an unmatched helper,
     so calls it bills on another key or without the session ID are omitted.
     Pi sent the lead alone and matched on openai-responses. Its openai-completions
     and anthropic-messages drivers, Antigravity and Grok sent no recognized
     session header, so those calls leave the estimate in place.
   - The stream reads the stored batches through `LiveRelayReader` under the run's `live/`
     prefix (`workflow_run_prefix(...) + "live/"`) and wakes on database `LIVE_CHANNEL`
     notifications (`trace_session:<session_id>`, `trace_run:<run_id>` for late-arriving
     parents, and `trace_folder:<workflow_id>` for share revocation inside the server;
     `trace_run:<run_id>` in `LIVE_KINDS` for open run pages and open rows in the runs list;
     `trace_folder:<workflow_id>` for run start/end on the runs list). Because step ids
     never restart within a workflow session, the stream ignores `LiveRelayReader`'s
     `restarted` flag (including after an empty batch 1). Quiet-stream heartbeats,
     revocation and closing follow [Browser Live Events](../architectures/live-events.md).
8. **Running metrics on ingest (decided in STA-1904 and STA-1928, implemented in STA-1936).**
   - Each batch adds its counts to one JSONB column, `trace_sessions.metrics`, in the row write
     that advances `last_batch` and under the same lock, so a replayed batch adds nothing. The
     cost of adding a batch does not grow with the session. Totals of an agent or a run are to be
     summed when they are read.
   - `services/api/src/ge_api/services/live_metrics.py` alone defines the counters and the
     figures made from them. Net tokens are input minus cached input plus output, which keeps
     cache writes in (STA-1928).
   - A session with an uncounted batch has no metrics, and a figure is unknown, not 0, when the
     session had something to measure and its CLI recorded none of it. The rules are in
     [trace data](../architectures/trace-data.md), "Running metrics".

## Alternatives considered

- **A database trigger, or a table of totals per run and agent, for the running metrics.**
  Rejected in the STA-1904 research: the trigger was the slowest option in each of its rounds,
  and the table is a second write for every batch.
- **A separate `workflows` table.** Rejected: duplicating folder naming, sharing,
  deletion, and live folder notices would create two parallel containers under
  `/tasks?section=workflows`.
- **Workflow-scoped restricted API keys.** Rejected: a workflow key that could not call
  the gateway would prevent correlating gateway model cost (`gateway_key_runs`) with the
  traced session. A leaked workflow key with gateway access can still make model calls.
- **Parsing transcripts on the API server or storing batches in the gateway-calls
  bucket.** Rejected: parsing on the single uvicorn process risks blocking interactive
  requests, and the gateway-calls bucket expires objects after 30 days.
- **Storing batches in the CAS bucket.** Rejected: the Batch runner account holds
  `roles/storage.objectViewer` on it (`infra/gcpbatch/main.tf`), and a task with a
  privileged environment can use that account (TM-27), so its author could read other
  owners' batches. A condition on that grant would change one every production job uses.
- **Listing workflow keys on `GET /trace-folders/{folder_id}` or a per-folder route.**
  Rejected: folder detail is readable by sharees and API-key callers (`se traces ls`),
  whereas ADR-0013 restricts API key listing to the owner's browser session. Zero's
  `apiKeys.own` query (`services/zero/src/queries.ts:809-812`, `schema.ts:90-95`)
  replicates the owner's `api_keys` rows with `workflow_id`, including revoked and expired
  rows. `GET /settings/api-keys` returns the live subset selected by `_live_key_at`
  (`services/api/src/ge_api/services/api_keys.py:93-98, 255-272`): `revoked_at IS NULL`
  and (`expires_at IS NULL` or `expires_at > now`).

## Consequences

- Ordinary SE keys without a `workflow_id` keep identical behavior. Keys whose workflow
  was deleted before 2026-12-24 stay live as ordinary SE keys (rejected with 403 for live
  batch ingest); since then the delete revokes them (STA-1417).
- Subsequent tickets in STA-1104 must keep `plans/contract.md` and this ADR synchronized
  as each piece lands.
- A compromised workflow key retains its account access until revoked in Settings or
  with its workflow. State Pack uploads require a session or a personal key with push access.
- The write routes share the API's one event loop, and the first version ships without
  meeting LOAD-1139's target of no measurable change in read p95 at 50 batches a second.
  Measured on 2026-12-22 with the server held to two cores, p95 for a user's own `/tasks`,
  forks and the run page was 14 to 24, 25 to 35 and 43 to 61 ms with no batches, 31, 33
  and 74 ms at 10 batches a second, and 293, 401 and 448 ms at 50
  ([trace data](../architectures/trace-data.md), "Load").
  A separate process for the two write routes is proposed and not yet decided by the
  principal.

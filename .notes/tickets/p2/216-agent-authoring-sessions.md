---
id: 216
title: Agent authoring sessions — roster, terminal, and commit-back as a draft
spec: "D22, §8.4j, §8.4a (credential-derived selector), §5.3c (D14), §5.3d (versioning), §6.4"
depends_on: [215, 217, 019, 102, 105, 108]
estimate: L
---

## Context
§8.4j's pitch is one sentence: "pick your coding agent, bring your own credential, and build
the task with it — in a terminal-like surface, with every relevant skill already loaded." The
spec then lists what remains to be written: "the orchestration: session lifecycle, PTY
streaming to the browser, and committing the resulting bundle back as a draft version
(§5.3d)." That is this ticket. 215 owns the box; 217 owns what is in it; this owns the loop a
contributor actually experiences.

Two rules from elsewhere in the spec constrain the design more than anything in §8.4j itself.

**The agent roster is derived from credentials, not from a menu.** §8.4a: "The model selector
is derived from credentials present, not a static list — a viewer with only a Codex token sees
Codex agents, not a menu of things that will fail on submit." **P1 102 already computes that
roster** from the credentials a user actually holds, so this ticket consumes it and filters to
the agents that can serve as an interactive coding agent in a sandbox. Building a second
roster here would guarantee the two disagree the first time Harbor adds an agent.

**A session produces a draft, never a version.** §5.3d is explicit that approval is the
sealing event: before first approval a task is a freely-mutable draft, and a version is minted
when an *approved* task is edited. So commit-back writes draft bytes; it does not mint a
version, does not touch review state, and does not compute a new digest for anything other
than change detection.

## Scope
In:
- `authoring_sessions` — category B, normalized: `session_id`, `user_id`, `task_id`, `agent`,
  `image_ref`, `skill_set_version` (217), `sandbox_ref`, `state`
  (`starting | running | idle | committed | expired | failed`), `credential_source`
  (§5.3c — a session is BYO or platform-metered and the record must say which),
  `started_at`, `last_activity_at`, `ended_at`.
- A sandbox-capable filter over P1 102's roster: of the agents that user's credentials can
  run, which can drive an interactive authoring session. An agent with no usable credential is
  absent, not disabled-with-a-tooltip — 102's rule, inherited.
- Session lifecycle API: `POST /tasks/{id}/authoring-sessions` (start),
  `GET /authoring-sessions/{id}` (state + cost so far), `DELETE` (stop),
  `POST /authoring-sessions/{id}/commit`. One live session per (user, task); a second start
  attaches to the existing one rather than racing two agents over one bundle.
- **PTY streaming** over a websocket, with the terminal surface in the workbench. Input and
  output both flow; output is also persisted to the session log (scrubbed by 215's scrubber
  before it is written, not after).
- **Commit-back as a pull, not a push** — the host reads the writable mount, packs the bundle,
  and hands it to **P1 108's draft-write path**. The container never holds a platform
  credential and therefore cannot call our API (215's identity boundary, and its third spec
  gap). Commit is idempotent, reports whether the bytes actually changed (§5.3d: a
  byte-identical edit is not a change), and refuses if the tree is not a structurally valid
  bundle.
- Cost visibility while it runs: compute metered always, model spend metered only when the
  session is platform-credentialed. §8.4j is blunt that BYO is what makes this feature
  affordable — "without BYO this feature would be the platform's largest unbounded cost" — so
  the session must refuse to start on a platform credential unless that is explicitly
  permitted by config, and the running meter must be on screen (§8.4i's argument: a viewer
  spending their own credential deserves to see the meter, not discover it afterward).
- Web surface: a terminal panel in `web/src/app/(app)/tasks/[id]/workbench.tsx` — agent picker,
  terminal, meter, commit button, and the session's state. Gated on §6.4's design phase like
  every other real frontend surface in this wave.

Not in:
- Isolation mechanics (215) and the skill pack (217).
- Credential storage and the vault UI (P1 101); the roster computation (P1 102); the bundle
  draft-write path (P1 108 — this ticket commits *through* it, not around it); trajectory
  streaming for trials (P1 105, whose transport work this reuses where it fits).
- The MCP dev container (§8.4h) — same sandbox port, different flow, not this wave.
- Live *trial* trajectory streaming (P1 105, §8.4i / D21). Different stream, different source
  — ATIF steps tailed from a finished-or-running trial versus a live PTY — so reuse 105's
  transport and rendering primitives where they fit, and do not merge the two viewers on the
  grounds that both scroll.
- Multi-user collaborative sessions.

## Spec gap
1. **Nothing says what happens to uncommitted work.** §8.4j says the container is destroyed on
   idle timeout or hard ceiling and "only the committed bundle survives" — which, read
   literally, means a contributor who works for an hour and steps away loses everything. That
   is a product decision the spec makes by omission. This ticket proposes an **autocommit on
   expiry** (the same pull path, recorded as `expired` rather than `committed`) so the timeout
   destroys a container and not an afternoon. Confirm before shipping — the alternative
   reading, that expiry discards, is defensible for security and should then be said out loud
   in the UI.
2. **Session resume is unspecified.** The container is per user per task and is destroyed on
   timeout; whether the *next* session starts from the committed draft (cheap, stateless) or
   restores prior container state (expensive, requires snapshotting) is not addressed. This
   ticket implements the first.
3. **PTY transport is not named** anywhere in the spec. Websocket chosen here; SSE cannot
   carry input, which §8.4i's design (SSE for trajectory *output*) does not need but a
   terminal does.
4. **Base-image drift mid-session is unaddressed.** A session runs on the task's base image;
   if the task's image reference changes while a session is live, the session is authoring
   against something the task no longer declares. Pinned at session start here, with the
   mismatch surfaced at commit.

## Acceptance
```
uv run pytest services/api/tests/test_authoring_sessions.py -q
```
passing, including:
- `test_roster_is_102s_roster_filtered_to_sandbox_capable_agents` — a user with only a Codex
  credential sees codex agents and no claude-code entry; a user with none sees an empty roster
  and a message, not a launch button. Asserted against 102's output, not a local list.
- `test_second_start_attaches_to_live_session` — one session per (user, task).
- `test_commit_writes_a_draft_not_a_version` — asserts `tasks.version` is unchanged and no new
  row is minted (§5.3d), and that review state is untouched.
- `test_commit_is_idempotent_and_reports_no_change_for_identical_bytes`.
- `test_commit_is_a_host_pull` — asserts the container was never given a platform token, by
  checking the injected env against 215's denylist from inside the session.
- `test_commit_refuses_a_structurally_invalid_bundle`.
- `test_expiry_autocommits_and_marks_session_expired` (see gap 1 — if the decision flips, this
  test flips with it and the ticket is not silently wrong).
- `test_byo_session_meters_compute_only` and
  `test_platform_credentialed_session_refused_by_default`.
- `test_session_log_is_scrubbed_before_persistence`.

```
cd web && pnpm test
```
passing, with a terminal-panel test covering: roster empty state, streaming render, commit
button disabled while `starting`, and the meter updating from the session payload.

```
cd web && pnpm exec playwright test tests/e2e/authoring-session.spec.ts
```
one end-to-end path against a seeded local server: dev contributor opens a task, starts a
session with a stubbed agent, sees output stream, commits, and the workbench shows the changed
draft.

## Notes
- Sandbox port and adapter this drives: 215's `ge_core/ports/sandbox.py`. This ticket must not
  reach past it to Docker directly — same rule as `JobRunner`
  (`packages/ge-core/src/ge_core/ports/runner.py`).
- Per-agent credential env vars, verified in Harbor source per §5.3c:
  `harbor/agents/installed/claude_code.py` (`api_key_envs`, `CLAUDE_FORCE_OAUTH`) and
  `agents/installed/codex.py` (`OPENAI_API_KEY`, opt-in `auth.json`) under
  `/Users/djb/Projects/datasets/harbor`.
- Draft-versus-version rule and its diagram: SPEC §5.3d. Task rows and `version`:
  `services/api/src/ge_api/db/tables/tasks.py:35`.
- Bundle write path to reuse: `services/api/src/ge_api/services/bundles.py` (`ingest_bundle`,
  `archive_dir:501`); storage port `packages/ge-core/src/ge_core/ports/storage.py`.
- Cost records: `db/tables/ledger.py:71` (`CostAttribution`, `credential_source` added by
  013). A session is not a trial — if attribution needs a session-shaped row, say so in the PR
  rather than overloading `trial_id`.
- Workbench to extend: `web/src/app/(app)/tasks/[id]/workbench.tsx`; module host and contract
  at `web/src/modules/{host.tsx,types.ts}`; data seam `web/src/data/client.ts`.
- 019 provides `pnpm test` and the playwright harness.

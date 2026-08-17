---
id: 308
title: Agent-assisted authoring — session orchestration, terminal surface, commit back as a draft
spec: "D22, §8.4j, §8.4i, §5.3d, §5.3c"
depends_on: [101, 305, 306]
estimate: L
---

## Context
D22 and §8.4j: "pick your coding agent, bring your own credential, and build the task with it —
in a terminal-like surface, with every relevant skill already loaded." The spec's case for why
this is tractable is that we already have the pieces: Harbor's installed agents with their own
credential handling, the task's base image as the container, existing plugin skills for the
domain knowledge, and the trajectory viewer for output.

What it names as unbuilt is exactly this ticket: "the orchestration: session lifecycle, PTY
streaming to the browser, and committing the resulting bundle back as a draft version (§5.3d)."
305 owns the container's boundaries and 306 owns the credential crossing it, so what is left
here is the surface and the lifecycle — the part a contributor actually touches.

Sequencing is stated and worth honoring: §8.4j says this is P2+ "after the authoring loop and
validity gate exist standalone… building it first would mean an agent confidently producing
tasks nothing can yet validate." Hence the dependency on 101.

## Scope
In:
- **Agent selection derived from credentials present**, not a static list (§8.4a, §8.4j). A
  contributor holding only a Codex token sees Codex agents. A menu entry that will fail at
  launch is a bug, not a disclosure.
- **Session start** against a 305 sandbox on the task's own base image, with the bundle mounted
  writable and the skills preloaded (309 writes ours; Harbor's `rewardkit` and `create-task`
  plus the `archipelago-to-harbor` plugin skills are installed into the image or mounted
  read-only).
- **PTY streaming to the browser.** Bidirectional, resumable, and scrubbed at the tail per 306.
  Reuse §8.4i's transport decision — SSE with monotonic ids so a reconnect resumes rather than
  replays — instead of introducing a second streaming mechanism for terminals.
- **Live cost on screen.** §8.4i requires the running total to be visible because "a viewer
  spending their own credential deserves to see the meter, not discover it afterward." Same
  rule applies with more force here, since authoring sessions are open-ended.
- **Commit back as a draft version** per §5.3d: the bundle is written back as a *draft*, and a
  version is minted only when an approved task is edited — never on session end. Byte-identical
  output produces the same digest and therefore no new version, which §5.3d specifically calls
  out as a property worth preserving.
- **Gate feedback inside the session.** The nop/oracle gate (§8.4b) and `harbor tasks check`
  are runnable from the session and their output is rendered with the defect vocabulary §8.4b
  defines — `nop > 0.0` means the task measures nothing, `oracle < 1.0` means no agent can
  score full marks, exceptions mean the trial is void and not failed. The agent sees the same
  text the contributor does.
- **Session limits are visible before they bite**: remaining idle time, hard ceiling, and spend
  shown in the UI, so a destroyed container is never a surprise.

Not in:
- The sandbox itself (305) and credential handling (306).
- The `ge-authoring` skill content (309).
- Failure-mode analysis and diagnostics surfaces (§8.4d/§8.4e — P4 or wherever the diagnostics
  wave lands).
- Multi-user collaborative sessions. One user per session, per D17's default and 305's
  per-user container rule.

## Acceptance
```
uv run python -m ge_api.cli session author --task <id> --agent <name>
```
starts a session, prints the agent roster it derived from the caller's stored credentials, and
attaches a PTY.

In the web app, opening the workbench (`web/src/app/(app)/tasks/[id]/workbench.tsx`) with a
session running shows: the terminal, a running cost figure, remaining session time, and a gate
panel that re-runs nop/oracle on demand.

```
uv run pytest services/api/tests/test_authoring_session.py -q
```
passes, including:
- `test_agent_roster_derives_from_credentials` — no credential for a provider means no agent
  from that provider in the list.
- `test_pty_reconnect_resumes_not_replays`.
- `test_commit_writes_draft_not_version` — an approved task edited in a session yields a draft;
  the version appears only on the next approval (§5.3d).
- `test_byte_identical_commit_produces_no_new_draft_digest`.
- `test_session_end_does_not_commit` — an abandoned session leaves the task untouched.

```
cd web && pnpm test
```
includes a test of the terminal component's streaming state, in the same place 019 put the
trajectory viewer's.

## Spec gap
**§5.3d and §8.4j disagree about when bytes stop moving, and nobody has reconciled them.**
§5.3d's versioning rule is that a draft is "freely-mutable" until approval. A long-running
agent session mutating a draft continuously means the *draft* has no stable identity at all —
fine for authoring, but the gate results, quality-check output, and any diagnostics produced
mid-session attach to bytes that have already changed. Proposal: gate runs inside a session
record the draft digest they measured, and the UI marks a gate result stale when the working
tree has moved past it. Otherwise a contributor submits on the strength of a green gate that
described an earlier state.

Second: §8.4j says nothing about **what the agent may run**. The container is ringfenced (305),
but within it the agent has a shell and the task's whole toolchain. Whether it may invoke
`harbor run` — spending metered compute autonomously, from inside a session the user is
already paying for — is unspecified and is a real cost-control question, not a theoretical one.

## Notes
- The skills the spec names as already existing: DJB's `archipelago-to-harbor` plugin
  (`convert-benchmark`, `build-mcp-image`, `design-verifier`, `debug-trial`,
  `generate-dataset`) plus Harbor's own `rewardkit` and `create-task`. 309 layers ours on top.
- `cli/src/ng_cli/main.py` already implements `task init/validate/run/grade` with the gate
  logic (`_gate_runs`, `_score_with_agent`, `_gate_quality`). The session should call that same
  code path, not a second implementation of the gate.
- Module contract for anything rendered here: `web/src/modules/types.ts`. A terminal is a
  module like any other — props-injected, no API client (`web/src/modules/README.md`).

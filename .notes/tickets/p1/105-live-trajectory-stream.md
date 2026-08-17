---
id: 105
title: Stream a running trial's trajectory to the browser
spec: "D21, §8.4i, §8.4a, §6.3"
depends_on: [104]
estimate: L
---

## Context
§8.4i is emphatic about why this matters: "watching a real agent work a real task *is* the
teaching artifact; a static transcript is a much weaker one." For an authoring loop it is
more than teaching — a contributor who cannot see where a run went wrong is reduced to
reading a score and guessing.

The renderer already exists. `web/src/modules/transcript-viewer/module.tsx` takes a
`Transcript` with a `status` field, handles `running` with a pulse dot, and renders steps by
kind. What does not exist is anything producing that data live: `web/src/data/client.ts:75`
resolves a fixture, and the server has no streaming endpoint.

**The spec's proposed mechanism does not work as written**, and this is the ticket's central
finding — see the spec gap. The trial directory is host-local
(`logs_dir=self.paths.agent_dir`,
`/Users/djb/Projects/datasets/harbor/src/harbor/trial/trial.py:845`), so watching it is
sound. But `agent/trajectory.json` is not appended to during a run; it is written once, whole,
after the fact, converted from the agent's own session log — see
`src/harbor/agents/installed/claude_code.py:1495-1520`, which reads the session dir, converts,
and dumps the file in one `json.dump`. Verified against a real trial:
`/Users/djb/Projects/datasets/jobs/2026-08-17__15-02-20/world425-jrf-01__PPELNM2/agent/`
holds a complete 39-step `ATIF-v1.7` `trajectory.json` **and** the codex-native, genuinely
append-only `sessions/2026/08/17/rollout-*.jsonl` next to it.

So live streaming means reading the agent's native log and projecting it into ATIF shape
ourselves; ATIF stays the single format at rest and post-hoc, which is still most of what
D21 buys us.

## Scope
In:
- A trial watcher in the worker: for a running trial, tail the agent's live log and emit
  normalized steps. Per-agent projection is required and should be one small adapter per
  agent, registered by Harbor agent name, with an explicit `unsupported` result for agents we
  have not written one for — an agent with no live projection must degrade to "running, no
  live output", never to a silently empty timeline.
- Normalize into the ATIF step shape (`step_id`, `timestamp`, `source`, `message`) so the
  live stream and the finished `trajectory.json` are the same thing to the client. Where the
  native log carries less than ATIF does, emit less; do not synthesize.
- `GET /trials/{trial_id}/stream` — SSE, keyed on `step_id`. Reconnect resumes from
  `Last-Event-ID` rather than replaying, which §8.4i calls out as free given `step_id` and
  `timestamp` are on every step.
- **Reconciliation at completion is mandatory.** When the run finishes and Harbor writes the
  real `trajectory.json`, the client swaps to it. The live projection is a preview of the
  record, not the record — a viewer must never be left holding a transcript that disagrees
  with the stored artifact.
- Running cost on screen. §8.4i: a viewer spending their own credential deserves to see the
  meter. `final_metrics` only exists at the end, so the live number comes from whatever the
  native log carries and is labelled as an estimate until the trial closes.
- `system` and `user` steps collapsed by default. The real trajectory's step 1 is a
  `<skills_instructions>` preamble hundreds of lines long — verified in the file above — and
  expanding it by default buries the agent's actual work below the fold.
- Codex-style flattening handled as the common case: §8.4i notes codex's conversion flattens
  messages to plain strings, so the viewer treats a string message as normal and structured
  tool-call payloads as an enrichment, not a requirement.
- Web: the transcript-viewer module keeps its props contract exactly. The stream is wired in
  `web/src/data/hooks.ts`, which is the only place allowed to know both how to fetch and what
  the module contract is named. If this ticket edits a module to know about SSE, the module
  contract has been broken and the change is wrong.

Not in:
- Verifier output (106). This ticket ends when the agent container is torn down.
- OTel export via `atif2otel` (§8.4i item 4) — post-hoc, and worth its own ticket once there
  are runs worth querying across.
- Replaying cached prior trials for the credential-less viewer (§8.4a row 1). Same renderer,
  different source; it is a read of a stored artifact and does not need the streaming path.

## Acceptance
```
uv run pytest services/worker/tests/test_trial_watcher.py services/api/tests/test_stream.py -q
```
passes, including:
- `test_projection_matches_stored_atif` — replay a real captured native log through the
  projector, then assert the step sequence equals the steps in that trial's own
  `trajectory.json` for the fields we claim to carry. This is the test that keeps the live
  view honest, and it should use a checked-in fixture derived from
  `/Users/djb/Projects/datasets/jobs/2026-08-17__15-02-20/world425-jrf-01__PPELNM2`.
- `test_reconnect_resumes_from_last_event_id` — no duplicate `step_id`, no replay from zero.
- `test_agent_without_a_projector_reports_unsupported` — the stream opens, says so, and does
  not emit a fabricated empty timeline.
- `test_stream_requires_visibility` — a trial on a task the caller cannot see gets 404.

```
cd web && pnpm test
```
includes a trajectory-viewer streaming-state test (019 already names this suite as expected
coverage).

Manual, end to end: launch a run through 104 against a task using a real agent, open
`/trials/{id}`, and watch steps appear before the run finishes. Then reload after completion
and confirm the rendered steps are identical to the stored `trajectory.json`.

## Notes
- Real ATIF sample (39 steps, `schema_version: "ATIF-v1.7"`, `agent.name: "codex"`):
  `/Users/djb/Projects/datasets/jobs/2026-08-17__15-02-20/world425-jrf-01__PPELNM2/agent/trajectory.json`.
  Its live sibling:
  `.../agent/sessions/2026/08/17/rollout-2026-08-17T19-02-23-01a0111a-….jsonl`.
- Harbor's spike jobs under `docs/spike/jobs/` are all nop/oracle runs and carry **no**
  trajectory at all (`agent/oracle.txt` only) — do not use them as the fixture for this.
- Renderer: `web/src/modules/transcript-viewer/module.tsx` (already handles
  `transcript.status === "running"`). Contract: `web/src/modules/types.ts` — `transcript` is
  a declared resource, and the host supplies it.
- Data seam: `web/src/data/client.ts:75` (`fetchTranscript`) and `web/src/data/hooks.ts`
  (`useWorkspace`).
- Trial output paths are the runner's: `packages/ge-core/src/ge_core/adapters/local_runner.py:73`
  (`_harbor_output_dir`).

## Spec gap
**D21/§8.4i's streaming mechanism is not implementable against ATIF, verified in source.**
The spec says "tail the running trial's `agent/` output and push appended ATIF steps as they
land", and that "Harbor emits per-step trajectory events". It does not. `trajectory.json` is
produced by each agent as a single whole-file dump converted from its own session log at the
end of the run (`claude_code.py:1511`, and every other agent follows the same shape via
`harbor.utils.trajectory_utils.format_trajectory_json`). Nothing appends to it.

The consequence is real and should be written back into the spec: **"one format, one
renderer" holds post-hoc, not live.** Live rendering costs one projector per agent, which
re-introduces exactly the per-agent adapter D21 claims to avoid — bounded, because we only
need projectors for agents we actually offer (102), but not free. The alternative worth
considering, and not chosen here, is contributing an incremental ATIF writer upstream; that
is open question 2's "contribute upstream where it protects us" in concrete form.

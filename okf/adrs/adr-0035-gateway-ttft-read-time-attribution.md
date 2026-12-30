---
type: adr
title: "ADR-0035: Gateway Time to First Token by Read-Time Trial Attribution"
description: "A gateway-routed job's calls reach a trial by its agent window and session when the drain reads them, with no per-trial key or header; a trial without them uses the first-token times in the session its CLI saved."
resource: "services/api/src/ge_api/services/gateway_ttft.py"
tags: [adr, gateway, analyze-board, metrics]
timestamp: "2026-12-23"
status: stable
sources:
  - "services/api/src/ge_api/services/gateway_ttft.py"
  - "services/api/src/ge_api/services/session_ttft.py"
  - "services/api/src/ge_api/services/trace_metrics.py"
  - "services/api/migrations/versions/20261212_gateway_call_ttft.py"
  - "services/api/migrations/versions/20261229_trial_actor_metric_projections.py"
  - "services/api/src/ge_api/services/actor_metrics.py"
  - "services/api/src/ge_api/services/metric_registry.py"
  - "services/api/src/ge_api/services/score_projection.py"
  - "packages/ge-core/src/ge_core/adapters/litellm_route_lifecycle.py"
  - "services/worker/src/ge_worker/call_record_deletion.py"
related:
  - "okf/architectures/platform-gateway.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/lane-contract.md"
links:
  - "https://linear.app/standard-environments/issue/STA-121"
  - "https://linear.app/standard-environments/issue/STA-940"
  - "https://linear.app/standard-environments/issue/STA-966"
  - "https://linear.app/standard-environments/issue/STA-1538"
  - "https://linear.app/standard-environments/issue/STA-1839"
---

# ADR-0035: Gateway Time to First Token by Read-Time Trial Attribution

## Status

Accepted for [STA-121](https://linear.app/standard-environments/issue/STA-121) on 2026-12-11
(decision 1, option A, and decision 2, per model). Decision 3 builds no judge-model
backfill: 0 of 3,511 rows had a job judge route, and sampled stored reward files
named `judge.agent` but no `judge.model`.

Extended for [STA-966](https://linear.app/standard-environments/issue/STA-966) on 2026-12-23 with
the saved sessions as a second source.

## Context

The gateway records `first_token_at` on every streamed call, but a job's key is minted once per
job with no trial id (`litellm_route_lifecycle.py`). Harbor creates the trial id on the machine
after the key has gone out in the job's frozen channel (`lane-contract.md`). So a call record
names its job and, except where a client sends one, no trial. On 2026-12-11 the 84 calls of the 3
benchmark jobs that used the gateway each fell inside exactly one trial's agent window.

On 2026-12-23 none of the 7,746 trials on the boards had used the gateway, so no board showed a
first-token time. The CLIs had recorded one in the session files each trial keeps.

## Decision

The score drain attributes calls when it reads them. A routed job's successful calls to the
route's own model go to the trial they name, else to the one trial whose agent window holds the
call's start, else, where windows overlap, to its session's owner if that trial's window holds the
call. A session gets an owner only when an assigned call names a trial or starts in a unique open
window, and all assigned calls in the session agree on that trial. A
call names the route's model, or its gateway entry where the route stores one (`deployment_alias`:
a login's alias, or a self-hosted endpoint's). Any other call is left out, never guessed. The
registry stores each trial's p50 and p90 delay in milliseconds. Untimed calls can establish
or contradict session ownership. PostgreSQL assigns calls within the paired `(job_id, model)`
partial index scope and computes both exact continuous percentiles. The worker receives one
result per measured trial. Inserting an eligible record or correcting its attribution or timing
queues the job and task family for the existing score drain. The new projector's startup pass
marks trials with retained samples and missing TTFT metrics, so a job that ran before deployment
can be projected too.

### Trials the gateway did not time

A trial with no gateway value uses the times its CLI saved (`session_ttft.py`). The trace extractor
reads every step's session files, pools their calls and stores p50, p90, the calls timed and the
calls made in the trial's trace projection. The registry takes the gateway's pair when there is one,
else the projection's, and never one percentile from each. A trial with neither has no row.

| CLI | Session file | First-token time of a call |
| -- | -- | -- |
| `codex` | `sessions/**/rollout-*.jsonl` | the start of its first output item, minus the last input row |
| `claude-code` | `sessions/projects/*/*.jsonl`, and each `*/subagents/*.jsonl` and `*/subagents/workflows/*/*.jsonl` below it | the start of its thinking, minus the request row, or the last input row when there is none |
| `grok-build` | `sessions/*/*/events.jsonl` | `first_token` minus `loop_started` |
| `antigravity-cli` | `antigravity-conversation.db`, with its `-wal` file when the CLI was stopped mid-turn | the duration the CLI stores (`gen_metadata`, field 1.11) |

Claude Code saves how long a call's thinking took and no first-token time for any other call, so only
calls that open with thinking are timed. Such a value counts as complete, because a board drops an
incomplete one, and the metric's help says what was timed.

Calls to another model are left out, as they are for the gateway. The trial's model is the one its
trace names. When no call names it, the sessions' own name counts if they name just one model,
because a CLI can write an alias (`sonnet`) or a build name (`grok-4.7-build`); with two or more the
trial has no session value. A call that names no model counts. Claude Code's `<synthetic>` row, an
API error, is no call. The parent history copied into a forked Codex session is skipped
(`own_events`, which workflow tracing uses too), as is the parent's call a Claude Code fork's log
opens with, and a Codex call the run was stopped in counts once its first output is saved. Negative
delays are left out. A file that cannot be read, or is over the extractor's 64 MB limit, leaves the
trial without a session value and keeps its other trace measures. A line cut short ends its file and
keeps the calls before it.

A `-wal` file's committed pages are put into the database in memory, because the control plane writes no
file to disk.

The run writes that database, so it is read only when SQLite's own check calls it sound and it holds no
view, trigger or generated column. Any other leaves the trial without a session value.

### Team seats

For [STA-1839](https://linear.app/standard-environments/issue/STA-1839), `seat_ttft` reads
the job's `seat/<name>` roles from `plugin_run_gateway_routes`. The gateway records each
role's `route_id` as the call's `job_id`. The reader applies the trial attribution rules
above to each route and groups by route and trial, keeping seats separate even when they
share a model and session name.

`seat_session_calls` applies the member's CLI reader to files under `agent/<name>/`
or `steps/<step>/agent/<name>/`, and `pooled_ttft` takes the percentiles over the calls of
all its steps. Pi needs gateway timing. Its saved stream in
`packages/ge-core/tests/fixtures/pi-stream.jsonl` repeats each assistant message's
timestamp at the start and end and has no first-token event.

The gateway's pair is kept in `trial_actor_metric_projections`. When the score drain projects a trial's job,
`refresh_seat_ttft` puts it in the columns of each `seat` row that has one and sets `ttft_source` to `gateway`.
The session's pair is stored in the row's `document.metrics` and shown, as `session`, while the seat has no
gateway pair. A `step_seat` row, and the `phase` row of a lone agent's step, show the session's alone. A
late call is seen through two triggers on `gateway_call_records`, for an insert and for an update, which find
the job through the call's `seat/<name>` route. As for a trial, no trigger fires when calls expire or are deleted:
the pair stays until the job is next projected. A late call never changes a stored cost.

## Alternatives considered

- A trial header from each agent CLI: a harbor-patches change for every installed agent, and the
  header is whatever the client sends.
- A per-trial key minted on the machine: it puts the gateway master key on the machine, which the
  lane contract rules out.
- A separate backfill job for the session times: the worker's start pass already re-reads every stored
  trace when `EXTRACTOR_VERSION` rises, so version 11 fills them.

## Consequences

Every lane and harness that calls its model through the gateway gets the rows with no client or
key change. Calls made in the verifier phase or before the agent starts, failed or disconnected
calls, judge calls and calls to other models (a harness's background model included) do not count.
Job keys carry no trial id, so a session needs a call in a unique open window to gain an owner unless
the client names a trial. In concurrent attempts or targets in one job, such as pass@k or multi-target
run groups, an attempt whose whole agent window overlaps sibling windows can have all its calls left
unplaced even with a session header. On 2026-12-13 the principal chose to document this limit and
observe overlap in the live two-round concurrent check, rather than add per-trial keys or headers.

Each score rebuild that covers the trial computes TTFT from its remaining calls (`_metric_values`,
`score_projection.py:471`). A rebuild covers a trial when a job in its lineage changes, or when a
change names no job and the whole family is rebuilt (`project_changes`, `score_projection.py:905`).
The records go when their owner asks for deletion (`call_record_deletion.py:107`, rows deleted at
:144), or when they expire (`settle_expiry`, `call_record_deletion.py:265`) 30 days after the
record was stored (`object_created_at`, `call_record_retention.json`, #3888). A rebuild
after that has no gateway value for the trial and uses its session's, which does not expire. Without
one, `project_family` deletes the stored values the rebuild did not compute
(`score_projection.py:764-775`), and the trial shows no `ttft_p50_ms` or `ttft_p90_ms`. A trial no
rebuild covers keeps its rows.

The two sources start the clock at different places: the gateway when a call reaches it, a session
when the CLI records the call. In 8 Codex trials that had both, the session's p50 was 36 to 56 ms
higher. Claude Code was compared on 1 trial, and Grok Build and Antigravity on none. A board can hold
both kinds, and nothing on it says which trial used which. Every other CLI stays blank without the
gateway.

### Extractor upgrades

[STA-1538](https://linear.app/standard-environments/issue/STA-1538) keeps compatible trace
figures during a reread on every lane. Scores, authorized snapshots and direct viewer reads
opt into earlier versions in `current_projection`. The source revision must match and the
document must pass the size and map checks before and after schema validation.

An older version must be at least `OLDEST_COMPATIBLE_EXTRACTOR` (10) and below
`EXTRACTOR_VERSION` (11). It must pass strict `TraceProjectionRead` validation, be
`available`, include `trace_steps`, `step_metrics` and every map in `_COUNT_MAPS`, and
have non-null `steps` and `tool_calls` values with covered equal to eligible.
Raise the floor when a change invalidates earlier readings.

Version 10 supplies no session times. A trial without gateway timings can therefore
keep its tool counts while it waits for version 11 to measure first-token delays.

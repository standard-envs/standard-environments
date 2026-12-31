---
type: adr
title: "ADR-0111: Team analytics are built from stored seat rows into Analyze board parts"
description: "A team's lineup is compared as one competitor. Its seats' figures are read from stored rows while a board is rebuilt, kept as lazy parts of that board, and refreshed because every write to a seat row marks the board."
resource: "services/api/src/ge_api/services/analyze_stats.py"
tags: [adr, analyze, teams, leaderboard, database, triggers]
status: stable
timestamp: "2026-12-29"
sources:
  - "services/api/migrations/versions/20261231_trial_seat_score_parts.py"
  - "services/api/migrations/versions/20261229_trial_team_member_triggers.py"
  - "services/api/migrations/versions/20261229_team_member_labels.py"
  - "services/api/tests/test_trial_team_member_triggers.py"
  - "services/api/migrations/versions/20261229_trial_actor_metric_projections.py"
  - "services/api/src/ge_api/services/actor_metrics.py"
  - "services/api/src/ge_api/services/analyze_parts.py"
  - "services/api/src/ge_api/services/analyze_queries.py"
  - "services/api/src/ge_api/services/analyze_team.py"
  - "services/api/src/ge_api/services/analyze_stats.py"
  - "services/api/src/ge_api/services/seat_grade_resolution.py"
  - "services/api/tests/test_analyze_team_parts.py"
  - "services/api/tests/test_analyze_team_document.py"
  - "services/api/tests/test_seat_grade_resolution.py"
  - "services/api/src/ge_api/services/actor_parts.py"
  - "services/api/src/ge_api/services/team_hub.py"
  - "services/api/src/ge_api/services/trial_seat_scores.py"
related:
  - "okf/adrs/adr-0054-deferred-settlement-lock-order.md"
  - "okf/adrs/adr-0061-public-analyze-boards.md"
  - "okf/adrs/adr-0063-team-evaluations.md"
  - "okf/adrs/adr-0067-run-facts-and-grade-facts.md"
  - "okf/adrs/adr-0089-analyze-first-view-parts.md"
  - "okf/architectures/analyze-board.md"
  - "okf/architectures/live-events.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1782"
  - "https://linear.app/standard-environments/document/sta-1782-team-agent-analytics-epic-plan-and-round-1-decisions-703bc64598f0"
  - "https://linear.app/standard-environments/issue/STA-1838"
---

# ADR-0111: Team analytics are built from stored seat rows into Analyze board parts

## Status

Accepted on 2026-12-29 for [STA-1782](https://linear.app/standard-environments/issue/STA-1782). The
principal's decisions are in the
[epic plan](https://linear.app/standard-environments/document/sta-1782-team-agent-analytics-epic-plan-and-round-1-decisions-703bc64598f0).
The work ships as several pull requests. Each updates the decisions it implements.

| Decision | Issue | State on 2026-12-29 |
|---|---|---|
| 1. Seat writes mark boards | [STA-1838](https://linear.app/standard-environments/issue/STA-1838) | built |
| 2. Lineup identity | [STA-1837](https://linear.app/standard-environments/issue/STA-1837) | PR 03 built lineup identity. PR #5062 records package funding and displays inferred run-group rosters. Ingest and historical backfill now score eligible package teams. |
| 3. Labels | [STA-1836](https://linear.app/standard-environments/issue/STA-1836) | built (PR 02) |
| 4. Seat and step metrics | [STA-1839](https://linear.app/standard-environments/issue/STA-1839) | built: the readers in #5052 (PR 04a), the stored rows and their triggers in PR 04b, steps, the hub's call log and session files in PR 04c, the hub's record of its seats in PR 04d |
| 5. Board parts | [STA-1840](https://linear.app/standard-environments/issue/STA-1840) | PR 06 built the roster, `team_seats` and `team_seat_tasks`. PR 06b adds substitutions and bounded skill/MCP name maps. PR 06c adds workflow and seat steps. PR 06d adds roles. |
| 6. Pages | [STA-1841](https://linear.app/standard-environments/issue/STA-1841) | API discovery, root-trial seat consensus, counted-grade step scores, automatic dataset groups and filters for REST and Zero are built. Standard and Model groups display rosters and workflow filters. Analyze Metrics shows team comparison, stored role and seat metrics, and step breakdowns when the board records them. |

## Context

A team trial has one reward and several agents, each with its own row in `trial_team_members`
([ADR-0063](adr-0063-team-evaluations.md)). The principal asked for every figure Analyze shows for a
single agent, per seat and per role, first-token times included, and put correct live updates and
efficient queries first.

Until this change only three effort columns of a seat row were watched, for the runs list. Any later
write to a seat, such as a cost found after the run, left the Analyze boards and the open trial page as
they were.

## Decision

1. **Every write to a seat row marks the boards that count its run.** Statement triggers on
   `trial_team_members` add a `score_refresh_queue` row that names the trial's job and is `drain_only`.
   Row triggers send `trial:<id>`, `job:<id>` and `run_group:<id>` to open pages. A change to
   `startup_error`, `trajectory_path` or `trace_digest` alone sends only the notices, because no board holds
   those three. No timer re-reads a seat.
2. **A lineup is one competitor.** Any trial with a seat roster is scored as a team, whichever harness
   started it. A seat counts as planned, or as observed where it has no plan. A seat that ran something
   else keeps its planned identity and is shown as drifted. Teams started by a task's own `start.sh`
   carry `launcher: "package"` in `agent_options`. The package agent class and, for a package
   environment, its class and container retention settings distinguish setups with the same seats.
   The lineup scores the trial's net `reward`. Private custom benchmarks accept any login.
   Dataset boards, live published benchmarks and campaigns require a hosted team that
   passes the [model and judge checks](../architectures/run-outcome-classification.md#team-scoring).
3. **Labels are open.** A member may declare any flat map of text labels, such as `rung = "HIGH"`. Labels
   group and filter; they are no part of a lineup's identity, as `role` is not.
4. **Seat and step metrics are extracted off the ingest path.** The event-driven `display_preparation`
   queue reads the files once and stores the figures. First-token times come from the seat's own gateway
   route, or from its session files. A cost estimated from the catalog is stored apart from the measured
   `cost_usd`, with how many calls each covers. The rows are in `trial_actor_metric_projections`, one for each
   seat, each step and each seat in one step
   ([prepared display reads](../architectures/prepared-display-reads.md)). A seat that ran in steps is the sum of
   its steps, with its first-token percentiles taken over all their calls, and has no total when one step cannot
   be read. A team's call log prices the calls of a seat whose trace recorded no cost. The hub's own record of its
   seats gives their wall time, the figures that a trace lacks, and which were idle. Whether a seat worked in a step
   is one rule in `ge_core.harbor.team_evidence`, called here and by the reader that fills `trial_team_members`, with
   the message log as a required input. One trial's hub logs and session files are read under one budget of 128 MiB, so a very large trial loses
   some of these figures and does not hold the queue: 2 GiB of sessions took 67 to 156 s, and a full budget
   about 12 s, or up to 22 s on a busy host (synthetic files, 2026-12-29 and 2026-12-30).
5. **The figures are parts of the board.** A rebuild reads seat and step rows outside the
   write transaction, and stores `["team_seats"]`, `["team_seat_tasks"]`, `["team_roles"]` and
   `["workflow_steps"]` beside the parts of [ADR-0089](adr-0089-analyze-first-view-parts.md).
   It keeps sanitized `configurations[*].team` and optional `workflow_modes` in `["board"]`.
   - Workflow usage, counted grade dimensions and `team_seats[*].steps` share
     [one ranking per configuration](../architectures/analyze-board.md#stored-as-parts).
   - The join is on `trial_outcomes.root_trial_id`, because a Replace regrade keeps its seats on the run it
     regrades ([ADR-0067](adr-0067-run-facts-and-grade-facts.md)).
   - Individual seat scores in `["team_seats"]`, `["team_seat_tasks"]` and `["team_roles"]` join
     `trial_seat_grade_reports` and `trial_seat_grades` strictly on the counted `trial_outcomes.trial_id`
     (never `root_trial_id` and never non-counted Append grades), combined with root
     `trial_team_members.activity_state` under the shared precedence in `seat_grade_resolution.py`.
     An inactive seat (`activity_state = 'not_used'`) never enters `seat_score_mean` and renders `not used`
     only when every counted instance is `not_used`; `used` + finite `ok` score counts once (including `0.0`);
     `used` + `grader_not_used = true` counts as `seat_conflict_count` and renders `—` (`Ungraded`);
     omitted, `unknown`/null activity or non-`ok` reports render `—` (`Ungraded`). Neither individual rankings
     nor step-level seat scores are added.
   - Their digest is `first_view.team_later`. `first_view.later` keeps its meaning, so a page from an older
     release still matches it.
   - In `["team_roles"]`, each retained configuration counts toward lineup coverage.
     Each retained seat contributes its metrics once per root trial.
   - No part holds `startup_error`, `trajectory_path` or `trace_digest`. A read of the trial already hides
     `startup_error` from a viewer who does not own the run.
   - A substitution compares team results when one seat changes and the remaining setup
     and scored task versions agree. The build checks the scored records privately because
     the public configuration omits the environment. Each board considers up to 200
     configurations for substitutions and stores up to 200 matches.
   - For retained seats, PostgreSQL selects up to 15 skill names and 15 MCP servers
     per eligible summary, then per seat and configuration. It recounts them and totals
     the rest. The [board rules](../architectures/analyze-board.md#stored-as-parts)
     describe how the build pairs lineups and ranks names.
6. **Pages turn the views on by themselves.** A board that holds teams, steps or both says so, and the page
   shows the matching views with nothing to set up. A team's reward is never shown as a seat's score. Two
   lineups that differ in one seat are compared on the tasks they share, apart from the plain averages.
   Each leaderboard row combines seat observations across counted roots with compatible plans.
   Step scores use the counted grade's verifier steps, including on a Replace regrade.
   Dataset rounds keep a workflow summary under the existing header so a page read need not scan
   the rosters. The automatic public group has a stable stored identity for board and page grants
   (see [Analyze boards](../architectures/analyze-board.md)).
   Analyze filters the stored appearances at their published grouping and displays paired
   substitutions separately. Member Breakdown presents the published seat, step and task rollups
   and links to the configuration's trials. Arbitrary regrouping and attempt-to-seat drilldown
   require additional producer data.
   The Leaderboard applies seat and score predicates before slicing the page. Grouping runs over the
   rows the page loaded. A named step adds its score to the table and becomes the score-range input.

## How a grader gives each seat a score

A grader declares its seat scores in the same flat `reward.json` as the team's reward:

```json
{"reward": 0.75, "seat_scores_v1": 1, "seat_scores/agent1": 0.5, "seat_not_used/agent2": 1}
```

- `seat_scores_v1` is the number 1. Without it, a key with a slash is an ordinary dimension of the team.
- `seat_scores/<seat>` is a finite number. `seat_not_used/<seat>` is 1. A seat takes one of the two, and a seat
  left out is ungraded, which is neither 0 nor not used.
- `<seat>` is the seat's name in the run, percent-encoded as UTF-8. Ingest redacts a name that looks like a
  credential, as it does in the seat's own row, and then looks for it in the team. An unknown seat, a seat named
  twice or any other value makes the whole declaration `malformed` and stores no seat.
- Every value is a number because Harbor refuses a `reward.json` that holds a null, a string or an object, and the
  whole grade fails with it.
- In a task with steps, Harbor either copies the last step's map or takes each key's mean, with a missing key as 0.
  The trial's record does not say which. A map that equals the last step's and cannot be the mean is a copy and is
  read as it stands. Any other is read as a mean, so an agent that a step left out is ungraded even where the task
  copies and the two maps happen to be equal. From a mean, a seat is stored only when every step scored it or every step
  marked it not used, and a step with no declaration, or one that never ran, makes the report `unavailable`.

### Showing it on the trial page

The trial page shows each seat's score from stored parts and never from the raw rows. The run-list pass writes three
kinds ([how](../architectures/run-submission.md#a-trials-seat-score-parts)): what the run says of each seat, what the
counted grade adds, and a link from a regrade to the run it grades. They are separate because a regrade can have
other readers than its run, so each part opens only to a viewer of every trial it names
([the query](../architectures/zero-display-sync.md#trial-seat-score-storage)). A write that may change a part leaves a
marker in its own commit, which hides that part until the pass rebuilds it. The score is of the grade the Grades panel
counts, by the one rule both call (`counted_grade` in `trial_policy.py`).

## Why the queue row looks as it does

Seat-grade storage permits at most one `trial_seat_grade_reports` row per grading trial and
zero or more `trial_seat_grades` rows for its named seats. Reports carry the contract
version and its status; each seat row holds either a finite score or a not-used marker.
Nullable `activity_state` and `activity_provenance` columns on `trial_team_members`
can hold root-seat activity evidence. Writes to either grade table and changes to these
member columns queue a drain-only refresh when watched values change and the trial
joins a task; the member changes also notify open pages.
The raw grade tables are not published to Zero. Ingest fills them and the member columns
([how](../architectures/run-outcome-classification.md#seat-scores-and-seat-use)).

- **It names the job.** A `drain_only` row with a job is a metric re-read: it ends no run, and while the run
  is going it only holds the board's mark. A row with no job marks every board of the task family.
- **It says `queued_by_insert` on update and delete too.** Without that, a write to a private run's seat
  counts as a removal and scores inside the writer's commit. No seat write takes a trial or a score away.
- **It adds no lock.** A row that names a job is inserted without locking a queue row. A trial with no job
  uses the `SKIP LOCKED` path every drain-only row uses, so
  [ADR-0054](adr-0054-deferred-settlement-lock-order.md)'s passes stay as they are.

## Alternatives considered

- **A stored total per seat, written when a family is scored.** It multiplies the rows written under the
  family and owner locks by the size of the team, and needs its own Zero tables, keys and public-board rules.
  Board parts already have all three.
- **Reading seat rows when a page asks.** Every open page would run the join again. A board's parts are read
  whole and change only with a rebuild.
- **A fixed `rung` column.** It would serve one workflow's vocabulary.

## Measurements

Scratch PostgreSQL 18.7, synthetic rows, JIT off as the app sets it, 2026-12-29.

- An 11-seat insert, commit included, took a median of 6.38 ms with the new triggers and 3.97 ms without
  (100 of each, in turn). It queued one row.
- 40 commits from two writers, crossing over the same trials while a third session held the family's queue
  rows, ended with no lock timeout and no deadlock.
- A draft of the two seat queries over 3,000 trials and 33,000 seat rows (50 tasks, 20 lineups, 3 rounds,
  11 seats). Warm medians of 15 runs:

| `trial_outcomes` rows | Seat rows | By seat | By role | Read of `trial_outcomes` | Read of `trial_team_members` |
|---|---|---:|---:|---|---|
| 3,000, narrow | 33,000 | 16.4 ms | 50.4 ms | whole table | whole table |
| 53,000, narrow | 143,000 | 31.3 ms | 62.7 ms | whole table | primary key |
| 203,000, narrow | 693,000 | 44.4 ms | 108.4 ms | whole table | primary key |
| 203,000, 558 bytes each | 693,000 | 53.2 ms | 92.8 ms | primary key | primary key |
| 203,000, 1,166 bytes each | 693,000 | 37.3 ms | 101.6 ms | primary key | primary key |

A second run of the third row gave 70.8 ms and 99.7 ms, so differences of that size between rows mean little.
No index is needed. Narrow rows left most columns empty, at about 154 bytes, so the whole table was cheap to
read. The table sizes and row widths were chosen for the test and are not production's.
- Final PR 06 queries (`TEAM_SEATS` with O(1) `<= 256` B uncompressed bounds on all 9 text
  columns, canonical `seat_drifted` equivalence, bounded-unanimous singular identity and
  `<= 1,024` B `labels`, `has_planned_*` conflict guards, `known_cost_trials`/`unmeasured_call_trials`
  cost coverage, O(1) registry-derived `commands_total`/`skills_used`/`mcp_servers_used` scalar
  lookups, and `MAX_CONFIG_SEATS` (100) per-config cap; `TEAM_SEAT_TASKS` with round-robin
  board-wide budget `MAX_BOARD_SEAT_TASK_SEATS` (256) / `MAX_BOARD_SEAT_TASK_CELLS` (32,000) and
  SQL `array_agg` collapse into sparse `task_indices`, joining `trial_team_members` and
  `trial_actor_metric_projections` on `root_trial_id` with `DISTINCT ON` deduplication, strict
  `am.cost_usd`, and 1/3 Replace regrades) on the same 50 × 20 × 3 × 11 target plus 15,000 team
  and 45,000 single background trials (warm medians of 10 runs, `auto` / `force_generic_plan`,
  2026-12-29): `TEAM_SEATS` 466.3 / 422.7 ms (220 rows), `TEAM_SEAT_TASKS` 199.9 / 147.6 ms
  (220 SQL-collapsed rows). Combined lazy payload for seats and seat tasks:
  862.1 KiB raw (882,750 B; 8.9 KiB gzip; `configurations[*].team` in `["board"]`: 31.5 KiB raw).
  Adversarial 500-task × 1,000-seat check: 100/64 rows, 56.5 ms, 0 disk spill (and 256 KiB TOASTed
  text / >256 B `seat_name` rejected in O(1)). Adversarial 32-config × 500-task × 100-seat
  `TEAM_SEAT_TASKS` board-wide check: 64 rows (<=256), 32,000 cells (<=32,000), 734.6 KiB raw
  (752,193 B), 196.7 ms warm median, 0 disk spill. Adversarial 500-trial × 100-seat (50,000 seat
  rows) `TEAM_SEATS` pre-`GROUP BY` scan-cap check (`MAX_CONFIG_SEAT_SCAN = 4,000`,
  `MAX_BOARD_SEAT_SCAN = 64,000`): `LATERAL ... LIMIT` stopped at 4,000 rows in 9.87 ms, 100
  seats returned, 373.2 ms warm median, 0 disk spill. Adversarial 32-config × 500-task × 100-seat
  `TEAM_SEATS` board-wide final-join budget (`MAX_BOARD_SEAT_ROWS = 160,000`): 320 seats across
  32 configs, 160,000 joined rows (<=160,000), 1,843.1 ms warm median, 0 disk spill.
  These measurements predate PR 06b and the step rollups in PR 06c.
- On PostgreSQL 18.7 with 4 MB `work_mem`, 500 tasks × 8 attempts each had one seat
  with 256 KiB repeated strings in the role, planned model and label value. The bounded
  role query produced one 565-byte compact part. Neither automatic nor forced generic
  plans wrote temporary blocks. The same number of attempts with 500 short role names
  retained 200 groups in a 104,020-byte part.

## Consequences

- A result ingested again deletes and re-inserts its seats, so it marks the run's boards even when nothing
  changed. Rewards already work this way.
- A column added to `trial_team_members` must join the triggers, or be named as one no board holds.
  `test_trial_team_member_triggers.py` fails until it is.
- When a trial is deleted its seats go after it, so their trigger finds no trial and queues nothing. The
  trigger on `trials` queues the family.

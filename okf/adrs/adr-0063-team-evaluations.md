---
type: adr
title: "ADR-0063: One Harbor trial per team lineup"
description: "A workflow declares its roster. An experiment varies the runtime of named seats and keeps the team's grade separate from member evidence."
resource: "packages/ge-cli-core/src/ge_cli_core/team.py"
tags: [adr, harbor, evaluations, teams]
status: stable
timestamp: "2026-12-25"
sources:
  - "packages/ge-cli-core/src/ge_cli_core/team.py"
  - "cli/src/ge_cli/_team_run.py"
  - "services/api/src/ge_api/db/tables/run_groups.py"
  - "services/api/src/ge_api/db/tables/jobs.py"
  - "services/api/src/ge_api/db/tables/harbor.py"
  - "services/api/src/ge_api/db/tables/score_projection.py"
  - "services/api/src/ge_api/services/bundles.py"
  - "services/api/src/ge_api/routers/team_plans.py"
  - "services/api/src/ge_api/services/team_submission.py"
  - "web/src/components/team-lineup.tsx"
  - "web/src/components/team-seat-picker.tsx"
  - "web/src/components/trial-team-members.tsx"
  - "web/src/components/trial-team.tsx"
  - "web/src/data/team-plans-client.ts"
  - "services/api/src/ge_api/services/reward_rules.py"
  - "services/api/src/ge_api/services/trial_artifacts.py"
related:
  - "okf/architectures/repo-imports.md"
  - "okf/architectures/run-submission.md"
  - "okf/adrs/adr-0062-public-core-private-hosted-boundary.md"
links:
  - "https://linear.app/standard-environments/issue/STA-1070"
---

# ADR-0063: One Harbor trial per team lineup

[STA-1070](https://linear.app/standard-environments/issue/STA-1070) records the
decision and acceptance tests. The orchestrator can leave a member idle. Changing
the number of containers to match the number of assignments would remove that
choice from the evaluation.

## Decision

The author resolves the workflow into `metadata.team` in the committed task.
The repository manifest locates the tasks. Bind declared plugin content to the
stored task version so a loader change invalidates the Harbor lock digest.
Preserve the task's role, prompts, startup, communication and stop rules.
For self-running packages, ADR-0073 also binds the launcher and its helpers
to the task version.

Treat a lineup as one target. The web editor starts from the task and picks
one runtime per named seat. A credential reference alone preserves the original
command. A replacement uses the harness catalog and its supported settings.
Opening the editor displays the member’s current values without adding a seat
choice. Browsing replacements keeps the original credential until a pick.
The roster displays the saved label and provider from the viewer's vault. For a model
seat with no credential picked it shows the key the preview says the launch would choose.
A seat that keeps the task's command shows the effort it runs at on its key. Both, and a
harness pick with no credential, show the launch's refusal in place of Run setup's. The
planner reads the preview again on a `credentials:` or `listings:` live event.
Choose one optional judge for the selection using the standard grading controls.
Keep the rubric with its task. Store the judge selectors and credential ID
outside the seats so changing a judge keeps each lineup digest and trial count.
Only credential IDs enter the plan. A preview cannot establish runtime
compatibility or spend on providers.
The [hosted credential resolver](adr-0082-team-credentials.md) checks each
seat and judge separately against the selected account's listing. Scripted
members receive no model credential.

The CLI can also select the authored team, replace every model-backed
seat, replace particular seats, or cross independent choices. Seats on one axis
share a choice. Keep scripted members and every seat off the selected axes.
Compare targets and determine pass status using the rubric's `reward`, even
when the dataset maps other dimensions. A missing aggregate stays ungraded.
Keep arbitrary dimensions, criteria and each member's own trajectory separately.

The hosted design uses the private `team-harness` integration. Existing Bespoke
`team-agent` jobs keep their current semantics. Each active team needs its own
execution machine. Since 2026-12-23 the hub and all members share the task's own
container there ([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md)).
Harbor owns execution and grading. Verifier credentials stay separate from the
agents'. A seat's picker offers no compaction checkbox, since a team launch sets none (ADR-0070). It offers each connected self-hosted server as a route, as Run setup does, and the seat's row and the
trial preview then show the model's own name and the server where another seat shows a key.
Outside `start.sh` mode, the planner renders one shared model settings and Studio load editor per selected self-hosted alias across the team tasks and judge, stays mounted across seat and task switches, verifies Studio saves and alias refreshes before submitting a new batch, and blocks submission on active reloads or unsaved non-Studio sampling edits.
Restore the same version and lineup on retry with fresh external state.
In `start.sh` mode the existing team picker also offers an eligible seat's saved
gateway API keys using the package's start-env response ([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md)).

## Implementation boundary

The task workbench and My Benchmarks share a planner. The importer
adds a discovery tag so an ordinary selection needs no extra storage reads.
The API reads the frozen workflow after checking task visibility. Both clients
use the same lineup counter. The web planner exports one CLI experiment per
version and shows trial counts, estimated machine capacity and peak concurrency,
and available per-token rates before anyone allocates a machine. It counts seats
without an established stored rate as unpriced. The web planner judges a seat's
harness pick by ordinary Run setup's rules, shows a refusal on the seat's row and
preview line, and blocks neither preview nor submission. For a self-hosted seat with an
explicit level, the API preview also checks the selected alias and can return a refusal
for that seat ([ADR-0068](adr-0068-reasoning-effort-on-every-gateway-route.md)).
The web check reads the roster row, so Run setup, which also reads the key's live list,
can refuse more: for example when that read fails or the list no longer has the
model. Where the row cuts a list (an OpenRouter key with more than 200 models), no
seat on any lane says the key does not offer the model. A team launch still refuses
an unlisted model. The planner re-reads those rows when the viewer's model lists
change.
[STA-1704](https://linear.app/standard-environments/issue/STA-1704) makes Launch submit the current choices
directly. Since [STA-1766](https://linear.app/standard-environments/issue/STA-1766) a team launches from the
ordinary run form, whose Agent section holds its seats, and one lineup serves every selected team
([ADR-0098](adr-0098-launch-from-a-packages-start-sh.md#one-launcher-2026-12-28-sta-1766)). A benchmark submits one run group for each set of teams that
share a roster, picks and grading. The standalone workbench
submits one lineup through `POST /jobs`. The lane must advertise team support and be ready or able to
prepare its runner image. In a version that starts its own agents the seats go to its script and a seat
with no credential picked shows Task default.
On a lane whose registry row takes a provisioning model, GCP Batch today, the run forms and
`se task team-run --provisioning-model` may name STANDARD or SPOT VMs. A launch that names
neither takes the deployment's default.

The CLI and `POST /run-groups` accept profile experiments. The hosted preview
accepts one configuration per seat and skips template comparisons.
For [STA-1682](https://linear.app/standard-environments/issue/STA-1682), the CLI
and ordinary team API also accept `seats.<name>.override` with a model, reasoning
level or both. Merge those fields into that agent’s own runtime. A catalog pick
on another seat still replaces its runtime. The lineup digest records the explicit
choice. The comparison uses the resulting runtime, so restating a task default
does not split the cohort.
A run group stores each distinct lineup as one target and each task, lineup and
round as one job (STA-1076, 2026-12-22). Its tasks must share the same lineups and
seats. A comparison ignores whose key a seat uses and whether it compacts.
[Run submission](../architectures/run-submission.md#team-lineup-run-groups-2026-12-22-sta-1076)
lists the refusals. `POST /jobs` takes one lineup of one stored task as a single job, and
sends more lineups or rounds to a run group. Its agent retry copies the lineup and seats, and each model
seat's key and binding (ADR-0082). It keeps the judge's selectors and checks the judge again, on
the original key or another one the caller names.
No lane accepts a team launch until a release carries the team package
([ADR-0095](adr-0095-a-hosted-team-runs-as-one-ordinary-task.md#what-turns-it-on)).
The CLI previews one task's lineups. It groups identical runtimes on each axis
before counting combinations. A command template counts only the model
and reasoning arguments it consumes, including reasoning inside a model name.
An implicit command takes a model. Preserve original fields on unchanged seats. It counts explicit choices outside the grid once. Count from changed seats and
linked group membership. Build full rosters only when streaming CLI targets.
`--summary` returns these counts directly. Full output streams each distinct target. Import, stored version identity, seat playback
and grade display can be checked independently of a hosted run.
A seat's tokens and its cost come from its own transcript, as an ordinary run's do, and from the hub only
where the transcript has none (2026-12-25, [STA-1592](https://linear.app/standard-environments/issue/STA-1592)).
The hub's cost counts for a seat only when it priced every call, because a sum of some calls is not the seat's
cost. The trial's and the run's tokens are the seats' added up, and their cost keeps its own rule.
[Run outcome classification](../architectures/run-outcome-classification.md) states both.
The trial page lists each stored seat's state, own score, assignment and usage (STA-1077, [ADR-0111](adr-0111-team-agent-analytics.md)). It shows no seat of a
running trial, because seats are stored when the trial's results are. Since STA-1568 it also shows a failed
seat's recorded error and files, to viewers who may read the run folder. Since STA-1624 it shows each agent's
transcript with a download, and no longer lists the hub's raw messages (which stay in the run folder; [What a team run shows](../architectures/ui-lab-consoles.md#what-a-team-run-shows-and-the-file-each-view-reads)). That page and the planner write
`default effort` for a planned model seat with no level, on every lane that takes a team launch. Since STA-1591
(2026-12-25) the page shows the level a seat ran at first, and names the planned one beside it when they differ.
A script seat has no effort, and a seat with no plan, such as an imported one whose version is unknown, shows only a level its run
recorded (`seatEffortLabel`, `web/src/lib/effort-label.ts`). The planner writes no
`default effort` for a pick whose line is Run setup's `needs a reasoning effort` (`seatLine`,
`web/src/components/team-lineup.tsx`). The normalized persistence schema (`run_group_team_target_seats`,
`job_team_lineups`, `job_team_seats`, `job_seat_credentials`, and
`trial_team_members`, plus nullable `lineup_digest`/`lineup_label` on
`run_group_targets`, `grader_task_digest`/`rubric_revision`/`grade_status` on
`trials`, and `grader_task_digest`/`rubric_revision` on `trial_grades`) is
shipped in place while keeping `run_groups.planned_trials_exact`,
`job_credentials`, and Zero publications (`services/zero/publication.json`,
which do not publish these tables) untouched. Hosted ingest/projection wiring, private runtime
distribution, provider routing, Batch launch and comparison
UI are separate acceptance steps on STA-1070. A preview does not allocate compute.
`trial_team_members.observed_reasoning` (2026-12-25, STA-1591) is for the effort an agent ran at,
apart from `planned_reasoning`, so a run that differs from its plan keeps both. Its migration shipped
alone and left it empty; results stored since the next release fill it.
Since STA-1838 (2026-12-29) a write to a seat row also marks the Analyze boards that count its run and wakes
the pages open on it ([ADR-0111](adr-0111-team-agent-analytics.md)).
Each `[[metadata.team.members]]` entry may also declare `labels`, a flat map of non-empty string keys and
values (for example `labels = { rung = "HIGH" }`) validated by `FrozenSeat` and stored as JSONB on
`run_group_team_target_seats`, `job_team_seats`, and `trial_team_members` (2026-12-29, STA-1836).
Like `role`, `labels` is excluded from lineup and evaluation-config digests so grouping metadata never splits
an existing lineup's identity.

A trial that declares seats belongs to its lineup even under another harness
([STA-1837](https://linear.app/standard-environments/issue/STA-1837)). Frozen job seats define the lineup
when present. Otherwise each seat contributes its plan, or its observed runtime when it has no plan.
Trial detail flags drift separately so a change from the plan leaves the lineup intact.

A team's reasoning is its agents' own (2026-12-25, STA-1591). The harness is asked for no level, so its
`provider_default` never stands for the team. The runs list, a run's trials and the trial read take the
levels of the stored agents through `team_levels`. An agent counts at the level it ran at, else the planned one,
and as `default effort` only when it has a planned harness with no level. An agent whose log or steps name several levels
counts at each. The trial's own logged levels stand in for `default effort`, and for a team with no level at all, since
results stored before each agent had its log's level name it only there. Each value is judged by the CLI it
belongs to, since some have levels of their own (`off` on Pi). A value that is neither a level of that CLI
nor one of a model provider counts as not recorded. Leaderboard and Analyze use the union of observed seat levels and
trial logs in `configuration_observed_efforts`. The row only grows, so ingest and the effort backfill
leave out plans and `provider_default`.
[Run outcomes](../architectures/run-outcome-classification.md#hosted-team-harness-evidence-rubric-revisions-and-withheld-grades)
says where each value comes from.

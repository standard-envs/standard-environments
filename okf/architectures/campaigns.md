---
type: architecture
title: "Campaigns: a public benchmark run by a team"
description: "How signed-in users pledge one public benchmark across their own credentials, how an incomplete leaderboard round becomes a campaign, how a full campaign fires every pledge at once, how the board follows the runs with no polling, and how a finished campaign reaches the leaderboard."
resource: "services/api/src/ge_api/services/campaigns.py"
status: draft
tags: [architecture, campaigns, benchmarks, leaderboard, zero]
timestamp: "2026-10-31T02:00:00-04:00"
sources:
  - resource: "okf/architectures/run-submission.md"
  - resource: "okf/architectures/zero-display-sync.md"
  - resource: "okf/architectures/analyze-board.md"
depends_on: []
covers:
  - "services/api/src/ge_api/services/campaigns.py"
  - "services/api/src/ge_api/services/campaign_cells.py"
  - "services/api/src/ge_api/services/campaign_reconcile.py"
  - "services/api/src/ge_api/services/campaign_comparison.py"
  - "services/api/src/ge_api/routers/campaigns.py"
  - "services/api/src/ge_api/db/tables/campaigns.py"
  - "services/api/migrations/versions/20261101_campaigns.py"
  - "services/api/migrations/versions/20261101_campaign_filling.py"
  - "services/api/migrations/versions/20261106_campaign_custom_benchmarks.py"
  - "web/src/data/campaigns-client.ts"
  - "web/src/data/campaigns-hooks.ts"
  - "web/src/lib/campaign-copy.ts"
  - "web/src/lib/campaign-contributor.ts"
  - "web/src/lib/campaign-range.ts"
  - "web/src/lib/campaign-standing.ts"
  - "web/src/lib/campaign-target.ts"
  - "web/src/app/(app)/campaigns/campaigns-index.tsx"
  - "web/src/app/(app)/campaigns/[id]/campaign-board.tsx"
  - "web/src/app/(app)/campaigns/[id]/campaign-join.tsx"
  - "web/src/app/(app)/benchmarks/campaign-start.tsx"
  - "web/src/components/campaign-board/task-grid.tsx"
  - "web/src/components/campaign-board/standings.tsx"
  - "web/src/components/campaign-board/team-panel.tsx"
  - "web/src/components/campaign-board/campaign-setup.tsx"
  - "web/src/components/campaign-board/running-now.tsx"
  - "web/src/components/campaign-board/scoreboard.tsx"
  - "services/api/tests/test_campaigns_convert_api.py"
---

# Campaigns: a public benchmark run by a team

A campaign lets several signed-in users finish one public benchmark on one setup, each pledging a range of its tasks on their own API key or sign-in and their own judge. Nothing runs until every task is pledged, and then every pledge launches at once. A starter who ticks Run immediately skips that wait. An incomplete leaderboard round can become a campaign, its scored tasks carried in finished. It exists to share the cost and finish quickly, in the open: anyone signed in can watch every task. A finished campaign becomes a row on the benchmark's leaderboard and Analyze board.

## Rules

Each rule holds on every lane.

- **Who.** Any signed-in user can start a campaign on a public Library benchmark or a published Community benchmark (a custom benchmark an admin published), or join a live one with a range of any size. A private custom benchmark cannot have one, and a start naming one, or an id that does not exist, gets the same 404 ("no Community benchmark"). The benchmark's owner gets no campaign rights of their own. Every campaign is visible to every signed-in user, and to no one signed out.
- **Pinned tasks on Community.** A Community campaign copies its benchmark's members into `campaign_tasks` as open tiles at start, ordinals renumbered from 0 in member order, in one statement (`_pin`), and that list is its task total. Each join selects from that pin (`_select_custom_tasks` with `pinned_to`), so an admin's add, remove, reorder or version swap never changes a running campaign's tasks, and every join's group carries the same membership digest; the next campaign runs the edited list. A pinned task an admin removed still runs through that campaign for anyone joining it, and through nothing else; its failed attempts retry the same way while the campaign is live and readable (`_runnable_retry_task` with the group's `campaign_id`). Hard-deleting a pinned task version removes its bytes, so that task cannot run and the campaign cannot finish until the starter or an admin ends it.
- **Closing a Community benchmark ends its campaigns.** Unpublishing, archiving or deleting it ends every live campaign on it (`end_benchmark_campaigns`), as End does: waiting tasks cancel, running ones finish. A campaign's launch also needs the benchmark published, checked under the launch's `FOR SHARE` lock (`_select_custom_tasks` with `pinned_to`), so a start racing an unpublish is refused even for an admin, who may otherwise run a private benchmark.
- **Filling first.** A campaign starts `filling`. A start or join is a pledge: its run group launches as any join does, credential checks and the setup lock included, but its jobs wait at admission and nothing runs. The commit in which every task becomes held by a live, launched pledge sets `open` and `fired_at`, and every pledge then starts at once on its owner's credential, spend limit and concurrency. A start over every task fires as it starts. A filling campaign has no deadline. **Run immediately**, ticked on a start (`run_immediately`), writes the campaign `open` with `fired_at` in the launch's own commit, so the starter's range and every later join run as they are sent. A fired campaign never fills again: a task that comes back reopens, and a join on it launches straight away. A contributor who pauses their run group keeps its pledged tasks: they stay theirs, unrun, until a resume or a leave.
- **Converting a round.** Any signed-in user can turn a Library benchmark's incomplete round, or a published Community benchmark's Standard row round, into a campaign: a start naming `round` (the identity the round's panel sends). The server reads the round again (`convertible_round` in `round_completion.py`). A setup that would not fill the round gets 409 "this round ran <model> on <harness> <version> at <effort>; its campaign runs the same setup", decided by the rule a completion's campaign hold uses (`RoundGap.fills`). Options, continuation and skill overlay must match too (`RoundGap.launches`, the matcher a running completion uses), or the start gets "this round ran with options …; its campaign runs the same options, continuation and skill overlay included". While a live campaign holds one of the round's missing tasks the convert answers 409 `{reason, campaign_id}` ("join it instead"), and while the converter's own completion still runs one it is refused until that completion ends, because a campaign claims open tasks and would pay for them twice (`_unheld`, sharing `_round_holds` with a completion). Each task the round scored becomes a finished tile on that trial, credited to whoever ran it (`_carry` in `campaigns.py`), when the trial ran the campaign's CLI release: a pooled row admits several releases and a campaign publishes one, so a task scored only on another release stays open. The converter's range then claims open tasks, at most `max_tasks`. On a Community row, only trials of non-private run groups launched on that benchmark carry over, so the public board shows no private trial: a task scored only privately stays open. A model-group round pools several versions and models while a campaign locks one, so it is not offered, nor is a round planned on platform funding.
- **One at a time.** A benchmark has one live (filling or open) campaign per harness version and model. A duplicate start lands on the live campaign and says which picked fields differ, reasoning effort included.
- **Locked at start.** The model, harness, harness version, task versions (on Community, the pinned list), reasoning effort, attempts, harness options and lane are what the first launch resolved. A continuation set on a start made through the API is locked too, and a join sends it back. While a campaign can still publish, a counted regrade of a trial its task still rests on keeps the lane and a named judge, read from what would run, so an inherited one counts too. A returned task rests on no trial, so nothing locks that regrade. A counted regrade grades the latest task version like any other, so a task's score can rest on a version newer than the one it ran on. A grade added beside it replaces nothing, so it stays open, and an ended campaign has no result to hold, so its trials regrade freely. The credential, judge, judge credential, spend limit, concurrency and automatic retries are each pledge's own, so a person may pledge again on another key, sign-in or judge. The judge and retries stay out of the round digest (`ROUND_EXCLUDED_KEYS`). The stored `setup.judge` is the starter's, kept only as the join form's default (`_PLEDGE_OWN` in `campaigns.py`).
- **Own credential.** A campaign runs on an API key or a sign-in. Platform funding, self-hosted models, a private skill overlay and a task draft are refused, as is a harness with no versioned release.
- **A named judge.** A self-hosted judge and a CLI judge with no named model are refused on a start, a join and a counted regrade of a campaign trial (`campaign_judge_refusal` in `evaluation_config.py`), because their trials carry no evaluation record and no task of them could finish. Every judge picker asks for a model, on every lane, so the launch form never offers a CLI's default.
- **Claims.** A start and a join both open on the next 10 open tasks, and the person can pick any range. A range claims every open task inside it, in benchmark order, and skips taken ones. A join sends the range it was given and the count its form showed, and claims at most that many, so tasks given back just before the click cannot raise how many it takes. The cap is a count, not a spend limit, so which tasks it takes, and what they cost, can shift with the board. A retry keeps that count, because it replays its claimed pieces. A range over 500 tasks launches in pieces, and a claim that loses rows to an overlapping join claims the next open ones, so a short piece means the range has nothing left. The worker adds up one person's capped run groups in a campaign and checks each group's own cap against that total (`run_group_concurrency.py`), so a cap holds across a long range. A later join with a different cap uses the cap chosen for it, and an uncapped join stays outside the total. A claim has no time limit: a task stays with its contributor until it scores, ends with no score and no retry left, or is given back. It is then open again, with its return count and failure kind on the board. A scored zero is finished.
- **Team, not rivals.** Contributors are never ranked against each other. The team is ranked against the benchmark's other run groups.
- **Ending.** An admin can end any campaign. While it fills, the starter can cancel it whoever has pledged, since nothing has run. After it fires, the starter can end it only while they are its only contributor; whoever ran a converted round's tasks never joined, so their carried tiles do not count. An ended campaign never publishes, and its scored trials stay public; one cancelled while it filled has no `fired_at` and ran nothing.

## What a campaign shows that other pages hide

These are stated here under OKF rule 3.

- **Names.** The board shows each contributor's display name beside their tasks, to every signed-in user, and never an email. A converted round's carried tiles name whoever ran each trial, as the round's own panel already does. A trial page and a trial read still hide `submitted_by`. Start and join forms state this before a launch.
- **Running jobs.** A job a readable board links to (`campaign_job`, a `campaign_tasks.job_id`) opens to every signed-in user on `GET /jobs/{id}` and on its live trial stream, so a teammate can watch a running task. Its `/jobs/{id}/logs` stay with the owner, and an `owner_only` job stays private.
- **Provisional numbers.** The headline is the benchmark score: the mean reward over the campaign's finished tasks. It and the position are marked provisional until the campaign completes. The position counts only run groups that cover every task the team has finished. Any other run group with at least two shared tasks shows a difference and a shared-task count, with no position. A run group sharing one task is left out.

## Model

A contribution is an ordinary run group, launched through the same `submit_group` as any other, with `run_groups.campaign_id` set by the server. Credential checks, spend limits, retries and cancel apply to it unchanged.

`campaigns` holds the locked `setup`, the counts a card shows and `fired_at`. The migration that added `filling` set `fired_at` to `created_at` for every earlier campaign, since each launched its first range as it started. The old API can still write an `open` row with no `fired_at` between Migrate and Deploy, so `recount_campaigns` stamps `created_at` on any open row missing it. `campaign_tasks` holds one row per task someone has claimed, which is both the claim and the board's tile; a task nobody has claimed has no row and is open. `contributor_ref` hashes the campaign and the user, so a board tells contributors apart without carrying a user id. A carried tile is `finished` with no `claimed_at` and no group (`carried_tile()` in `campaign_cells.py`). Claims and the abandoned-claim sweep skip it. It counts toward filling, the score and the round digest like any finished tile, and the comparison leaves its trial out of `outside_trials`. If its trial is purged, the next sweep reopens it.

A start or join claims its range and commits, launches, then binds the tasks to the new group and recounts in one commit (`_claim_launch_bind`). Losing a claim costs no launch, and a launch that fails gives its claims back. One launch takes 500 tasks at most, so the browser sends a longer range in pieces, each with its own idempotency key, and reports how far it got if one is refused.

## Event chain

No new topic or per-task timer exists. While a campaign fills, `claim_readiness_conditions` (worker `store.py`) leaves its jobs unclaimed, so no admission pass reserves anything for them. Their image preparation still runs, so they start warm. `recount_campaigns` fires a filling campaign once every task is finished, running or claimed by a live launch (its job pending or running with no cancel requested), and marks that commit for a dispatcher wake (`wake_dispatcher_on_commit`), since no job row changes in it. A claim not yet launched, given back or failed does not count: its cell can still reopen before the worker moves it. `score_projection.drain` already wakes on every landed trial; after its loop `follow_queued_jobs` moves the affected tiles and `recount_campaigns` updates the counts, in savepoints, so a job outside any campaign pays one query.

`reconcile_campaigns` runs as the `campaign-reconcile` sweep every five minutes, across all campaigns. It recounts filling and open campaigns, so a full campaign that a crash, or two launches binding at the same moment, left filling fires there. It also repairs tiles a drain missed, frees claims a crashed launch left unbound after 15 minutes, and publishes completed campaigns. On a Library benchmark, publishing adds the campaign's harness and model to the benchmark's system-maintained Community group (`publish_campaign_group`), then marks its boards for rebuild; a failure is stored in `publish_error` and shown on the board. On a Community benchmark it saves no group and only records `published_at`, because that leaderboard already pools every shared run group by membership snapshot, and the pin gives all of a campaign's groups one snapshot. The same sweep then measures any settled comparison with no verdict rows (`reconcile_comparisons`, [measured verdicts](../strategy/ge-analyze-implementation.md)), which adds no timer.

## Reads

- **List.** The Campaigns tab is the landing page: tiles in Filling, Running and History (complete and ended), each section newest added first by `created_at`, each tile naming its model, harness and reasoning and the time it was added in the viewer's time zone. A filling tile shows how many tasks are pledged and how many remain.
- **What is tested.** A board opens on a band naming the benchmark, model, harness and reasoning, which reads "default" when none was locked. While it fills, the board shows pledge progress in place of the score.
- **Who is up.** Running now groups the running tiles by contributor, each linking to its live run. Each contributor has one colour, derived from `contributor_ref` so no user id reaches the browser. That colour outlines their pledged tiles, fills their running ones, and marks their finished ones beside the score colour.

`campaign_readable()` in `services/visibility.py` is the one read rule for REST, Zero, a join and the running-job grant: a campaign past `starting` on a Library benchmark whose members are all still public, or on a Community benchmark that is published and live (`public_benchmark()`). A Community campaign is hidden, finished ones too, while its benchmark is unpublished or archived, and shows again on a republish. Its comparison reads that benchmark's own run groups as the viewer may read them (`private_group_scope`), not a Library community pool.

- **Board.** Zero replicates `campaigns` and `campaign_tasks` through a named column list, which leaves out user ids and join keys, so a tile moves with no reload. A viewer the replica cannot serve gets the stored rows, a notice that live updates are paused, and Refresh, with no timer. A failed tile read replaces the board with its error, and a failed comparison read hides the standings, so neither shows an empty result as a fact. A board that loses a replica read rereads its stored row, as the task page does: the cached board stays hidden while that read is out, and a refusal replaces it. Other public trials of a campaign's setup pool with it on the leaderboard row, so while any exist the finished board says "On its own trials" rather than "Final standing", because its score can differ from that row.
- **Size.** A 10,000-row campaign, measured 2026-10-31 on a laptop against a local Postgres and zero-cache: a first load took a median 202 ms over Zero and 219 ms over REST, one row reached 10 clients in 21 ms at worst, and a 500-row commit in 194 ms. A browser tile moved 96 ms after the commit.
- **Viewer fields.** `viewer_ref`, `viewer_group_ids` and `viewer_can_end` come only from `GET /campaigns/{id}`. When the replica moves a stored `filling` campaign to `open`, the board rereads it, since who may end it changes at the fire, and hides the end action until the two agree. `setup` comes from both REST reads and never from the replica.
- **Comparison.** `GET /campaigns/{id}/comparison` reads each other run group's mean per task, once per page load. The ladder is `campaignStanding`, a pure function of those rows and the live tiles, so a landed task asks the server nothing. On the largest public pool (2,238 trials) the read took 1,375 ms cold and about 467 ms warm from a laptop, above the 200 ms target; the cost is the shared `eligible_round_trials` read, and it runs once a page.

## Joining

Start A Campaign opens from the Library page, each Library card, the Campaigns tab, the Community page and each Community card the viewer can launch that holds a task. Its Library | Community switch (`BenchmarkSectionSwitch`) changes the list in place and clears the pick; the Community side lists published benchmarks with `can_launch` and at least one task (`opensCampaign`), since a start on an empty benchmark is refused. A start names exactly one of `dataset_id` or `custom_benchmark_id`; both or neither is a 422. A campaign's links and its joins' launches go to whichever benchmark it runs on (`campaignSource`), so a Community campaign's board, tile and join reach `/benchmarks/custom/{id}`.

The launcher takes a `campaign` prop; while the campaign fills its action reads "Pledge tasks" and its notice says pledged tasks wait until every task is pledged and the last pledge starts them all. The start form's Run immediately checkbox swaps that notice for one saying the range starts now, and sends `run_immediately` on the first piece only. Both forms say each pledge runs on the person's own key and judge. On a join the launcher seeds its card from `setup`, hides what the setup owns, and leaves the credential, judge, spend limit and concurrency; the judge picker starts on the starter's judge. A snapshot stores option values as `str(value)`, so `lockedTarget` gives each back the kind its launch option declares. The server compares what the launch resolved and refuses a mismatch, so the form is a convenience, not the lock.

Convert to Campaign sits beside Complete this round on a Library round's panel and on a published benchmark's Standard rows (`round-completion.tsx`). It reads the same plan, judge pick and CLI version pick, then asks how many of the missing tasks to pledge and offers Run immediately. The start posts the plan's own `run` unchanged with `round`, over the whole benchmark, with that count as `max_tasks`. A completion refused because a live campaign holds the round's tasks answers `{reason, campaign_id}`, and the panel links to that campaign.

"Give them back" (`campaign-join.tsx`) cancels the viewer's groups: started tasks finish and count, and the rest return to open.

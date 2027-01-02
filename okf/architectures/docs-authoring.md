---
type: architecture
title: "Documentation authoring"
description: "Operator drafts, publication and revision-aware editing."
resource: "web/src/components/docs/docs-editor-visual.tsx"
status: draft
tags: [architecture, web, documentation]
sources:
  - resource: "okf/architectures/in-app-docs.md"
  - resource: "okf/architectures/docs-rendering.md"
covers:
  - "web/src/components/docs/docs-editor*"
  - "web/src/components/docs/docs-discussion*"
  - "web/src/components/docs/docs-feedback*"
  - "web/src/components/docs/docs-contributions.test.tsx"
  - "web/src/lib/docs-editor-return.ts"
  - "web/src/app/(app)/docs/**/edit/page.tsx"
  - "services/api/src/ge_api/docs_seed.json"
  - "services/api/src/ge_api/docs_public.json"
  - "services/api/src/ge_api/docs_seed/*.json"
  - "services/api/src/ge_api/docs_seed/media/*"
  - "services/api/src/ge_api/services/docs_seed.py"
  - "services/api/tests/test_docs_seed_content.py"
  - "services/api/tests/test_docs_seed_guides.py"
---

# Documentation authoring

Admin and Dev operators create and edit private drafts in a full-screen BlockNote
editor. Edits preserve block IDs, support image and video upload and Mermaid preview, and
are saved after 900 ms without further edits. Publishing requires an explicit
operator action after the current local snapshot has been saved.
The editor's file panel sends a video to the video route and any other file to the image route; a file the browser could not type goes by its `.mp4` or `.webm` extension.
BlockNote 0.58 dropped the image and video `showPreview` property (2026-12-31), so `docs-editor-image.ts` declares it again: an edit keeps a saved page's hidden preview, and the editor shows that block as its file name. The editor has no button to change it.
Opening an existing editor loads its draft and complete hierarchy before enabling
editing. A failed load offers Retry; each attempt cancels the preceding request.

Every save, publication and restore uses the expected draft revision. A conflict
halts autosave and keeps local work until the operator chooses a resolution.
Recovery stays in memory for the current operator across in-app navigation; role
change, sign-out and shell unmount clear it, and an identity change replaces the
app's query cache before the shell remounts. History restores a selected revision
as a private draft rather than publishing it.
`/docs/[slug]/edit` stays inside `(app)` behind authentication. Because `/docs` and
`/docs/<slug>` serve public SSR guides ([ADR-0111](../adrs/adr-0111-public-guides-from-checked-in-files.md)),
`web/src/lib/docs-editor-return.ts` defaults fallback return paths to `/tasks?docs=`
(`DEFAULT_DOCS_RETURN`, via `DEFAULT_APP_PATH`), and `DocsFeedbackQueue` links `Read published` to
`/tasks?docs=<slug>&docsBlock=<block_id>` so operators return to the authenticated reader.
The editor test checks the settled save before asserting that its own matching
revision is not a conflict and Publish remains enabled. The test for an edit made
after an earlier save completes holds the clock, so the reopened editor's autosave
cannot run first and move the draft to another revision.

## Discussion and review

Readers can comment on a page or select a passage and suggest changes. Comments
keep their original revision and show earlier text when its anchor changes.
Operators review contributions in a queue. Acceptance creates a private draft;
publication remains a separate action. Decisions show the recorded operator ID,
name and time when present; older decisions without those fields remain unknown.

## Initial guides

Getting started explains what happens when WorkOS revokes a session. Once the app records
the revocation, requests using that session are refused and open views lose private updates
on reauthentication. Signing in again starts a new session. See [WorkOS identity lifecycle](../runbooks/workos-identity-lifecycle.md).
Getting started also explains the neutral navigation and Reload action when account
verification is unavailable, without a verified account's views or actions. See
[WorkOS auth foundation](../runbooks/workos-auth-foundation.md#user-and-request-flow).

The Hub guide describes the owner-only EDD whiteboard API: its reads, previews, stored
changes and refusals (STA-2071). It also covers scanning a connected GitHub
repository, generating a board and detaching a repository (STA-2089).
The EDD section explains the browser controls for scanning and removing repositories,
where to connect a repository, how to clear drafts, and when to retry a conflict
(STA-2113).
It also explains how to review the GitHub selections for **Generate board from repos**
and recover from a failed lookup or a changed selection (STA-2116).
The Repositories paragraph documents the optional **Subfolder** input, blank omission,
nested slashes and spaces, and invalid path refusals (STA-2119), plus editable
Board nodes/edges and Create Eval Plan handoff to Eval planner (STA-2128).
The EDD and Validate & Compose paragraphs document the Seed First saved State Pack picker
(with pagination, retry, and manual ID entry) and guarding the CLI pull command until
the board is saved to the Eval library (STA-2126).
The Hub guide describes the owner-only Eval Planner catalog and draft API, its
search filters, draft actions, version conflicts and live notice (STA-2072).
It also describes workflow trace search, scope, checks, conversion and the
three stateless Planner previews (STA-2095), plus GitHub source selection,
scan limits and versioned rescans (STA-2117).
The Eval planner section (`tasks-eval-planner`, STA-2108) explains catalog search
and filters, the page a visit opens, the six tabs and their counts, plan selection, creation,
saving, retry, reload and confirmed deletion (STA-2183).
It also describes recorded sessions, conversion, seeds and previews (STA-2112),
including preview copy/download actions and optional catalog gym template and
world mode overrides (STA-2127), and how to add to a draft's scope, apply it,
and recover from a failed or outdated change (STA-2118).
It covers GitHub selection, scan confirmation and rescan recovery (STA-2120).

The checked-in guides, listed parents first in `services/api/src/ge_api/docs_seed.json`,
distill the cited OKF notes in application navigation order and are maintained manually.
Each navigation section has a top-level guide (`tasks` is titled `Workspace`, `credentials`
is titled `Settings`), and its detail guides are children by `parent_slug`. Section-level
context targets bind to the guide that explains them, and `DOCS_TARGETS` names that guide's slug.
Since STA-700 the Runs guide remains in the reader without a site-wide Runs target:
it describes the benchmark Runs tab and task runs, and trial reveals fall back to Hub.
The Runs guide describes how browser history restores the benchmark tab and run group named in the address.
Since STA-1236 its `runs-comparison-verdict` paragraph says how a comparison's verdict is decided and why its interval agrees with it.
It also explains when comparison verdicts update in an open Runs tab or Analyze issue list.
Its `runs-section-0-trial-privacy` paragraph says which readers a run group's values are blank for, and when the Runs list reads the submitter's own values (STA-1516).
The `runs-organization-purged` paragraph describes shared totals, surviving regrades and history after deletion (STA-1525).
Its `runs-p` paragraph says a task page's run rows appear and take a regrade with no reload, and what shows only after one: gate runs, and others' runs where live updates are unavailable (STA-1539).
Evaluations' `tasks-agent-traces-workflow-page-status-p` says an ended run the service has no record of shows "End report missing." and that the owner sends it with Send end report, which asks for confirmation and records the run-ended event once (STA-1864). The same paragraph says a refusal of the linked repository replaces the Next to refine and Waiting chips, that the row says when the attempt was refused, and that the owner gets a Target link to the lane's settings (STA-1938).
Review and Retry and rerun direct readers to those scoped surfaces.
Getting started links to the public guide index and explains which pages the app
asks search engines to skip ([ADR-0117](../adrs/adr-0117-app-search-indexing.md)).
Quickstart is the single setup page (STA-1799): when open sign-up is enabled on dev.standardenvs.com it directs visitors to sign in or create an account with Google or GitHub, and while access is invite-only it tells them to request access at
`https://standardenvs.com/#access`, gives `uv tool install --upgrade standardenvs`, checks
`se --help`, and walks through Settings → Profile, Settings → API keys,
`se auth --url https://dev.standardenvs.com/api/ge`, Settings → Credentials, then Benchmarks → Run →
Trial with `se trace trial`. Its Next links are workflow-setup and task-format;
`test_docs_seed_content.py` holds those phrases, links and the install command.
Billing (STA-1799) is the public customer FAQ registered last (30 non-admin core guides): it
covers model calls versus platform compute and outbound sandbox data, Personal versus shared
payer, in-flight charges and accrued usage, the prepaid refusal with no amount and its link to
Settings → Usage (STA-1856), owner-only card top-up where payments are available, with the $5
minimum, popup and Stripe Checkout fallback, sandbox and paid-download credit (linking to
`/docs/sandboxes?docsBlock=sandboxes-sizes-table` for the `Sizes` table anchor). It carries no
unpublished rates or private hosted owner guides, and `run-setup.json` is the only other
guide linking it.
`test_docs_seed_content.py` checks those points and that the stale unbilled-compute lines are gone.
Read a trial and Retry and rerun explain the replacement workbench action and its access recheck.
The Runs guide says a failed workbench recheck shows its message once, and that the message is gone when the group is opened again after the read succeeds.
Its `runs-row-updates-p-4` paragraph says Tokens and Cost for a table's first four group rows fill first, and the remaining rows fill as their reads finish.
The Workbench guide explains when a batched rubric with separate evidence files needs a CLI judge and why its source stays read-only.
Its Criteria section explains how to distinguish read-only rows with the same ID by their source paths and where to check a Python syntax error.
The Settings guide’s Profile section explains how to save a name and answer or skip the [first sign-in questions](../adrs/adr-0115-new-user-onboarding-questions.md).
The Settings detail guides sit in tab order by `position`: `settings-credentials` 0, `settings-api-keys` 1, `settings-repositories` 2,
`settings-organizations` 4 (Task orgs), `settings-plugins` 5 and `settings-admin` 6; the top-level `credentials` (`Settings`) guide also binds `settings-profile` and `settings-databases` (STA-1778). Its Databases section and the Loop settings instructions in Tasks explain how to paste a masked Postgres connection string, use Show and Hide, or choose Enter fields separately to add a missing password (STA-1854). Both explain that the form ignores URI query options. The Settings guide explains when a Tailscale login can omit the password and where to put it for a public address. The guides for Organizations, Usage, People, Charges and Compute usage are not checked in here (STA-1062): a build that registers those Settings sections adds them through `guide_folders`, as `settings-billing-organizations` at 3 and `settings-people-usage` at 7, and `DOCS_TARGETS` names those two slugs for the sections' keys.
A checked-in guide names one of those guides in plain text and never links to it, because a build without it has no page there. The Runs guide's Runs in a shared organization says which of a teammate's runs you see.
The Agent Control Plane guide (`sandboxes`) binds 47 owner targets across the five sidebar views, their sections and launch controls, and nine sandbox-detail sections. A build without the `sandboxes` section omits those registry rows. Its Triggers section opens with a worked Command trigger example (`review`, `lane-start {name}` as that setup's Sandbox command, Starting command `Review`, Saved prompt `the changes`, and Extra text for this run `Check 42`) before the detailed fields, explains Saved prompt as the base of each press, a one-run edit or Clear, and one-space joining of Extra text for this run, Play access, Off and Retry, one-pass `<event-data-…>` wrapping and plain fields for Webhook, Linear and GitHub, and distinguishes Schedules `Cron` and `Run now` from Command `Play` with `{prompt}`, `$SE_PROMPT` and `${SE_PROMPT}` opt-in. `test_sandboxes_triggers_guide.py` checks these.
The `mcp-catalog` starter guide (titled `MCP`, `position` 3 right after `harnesses` in `services/api/src/ge_api/docs_seed.json`, STA-475) covers catalogue columns, single-source file browsing and downloads, the `[[environment.mcp_servers]]` task TOML snippet, and the `se mcp push`/`pull` commands (STA-474), `pull --digest` and its refusals included (STA-2172), binding targets `mcp`, `mcp-library`, and `mcp-source`.
Since STA-892, the MCP guide describes opening files or downloading an archive while
another source read is in progress. The Harnesses guide describes browsing in another
tab while a repository import runs, and that disconnecting the repository before the
import finishes saves nothing but still counts toward the storage limits.
The Workbench, Harnesses and MCP guides describe choosing a file for its numbered
preview, which sits below the tree on narrow screens.
Both benchmark guides describe Download training data. The public guide requires write access. The custom guide limits the action to owners of editable benchmarks. Both cover task scope, reuse rights, exclusions, SFT and DPO records, review and local downloads.

The Custom benchmarks guide explains how Community search and filters narrow published cards.
The Benchmarks and Custom benchmarks guides describe how cards wrap to fit the available space.
Its Labels section says when to pick Robotics & Embodied AI and when Engineering (STA-1079).
The Benchmarks guide describes the stale-score notice and its precedence over the updating notice.
Its Ranked search API section explains declared and empirical difficulty, audience-specific
summaries, how to omit benchmark summaries, runtime filters, task labels,
publication selection, drill-down, paging and error recovery
on the [legacy routes](catalog-search-index.md#ranked-http-search).
The Benchmarks guide covers live Zero search, whole words, badges and paging.
The Admin guide covers the first fill and
incremental builds under `settings-admin-ranked-build`.
The Task search section binds `benchmarks-tasks` to `benchmarks-task-search`
and describes More filters, scoped searches, task cards and paging.
The Analyze guide covers model group editing in Metrics and custom SE Analyze, including
dataset audiences, exact model selection and the Standard results shown when model statistics are unavailable.
Its Team and multi-step workflows section describes Team Comparison, By Role / Seat Viability, Member Breakdown and Step Breakdown.
Read a trial explains how the breakdowns link from a configuration to its Trial pages.
The Analyze guide also says the frontier scatters' reward axis fits their dots and intervals, and where their names stand on a phone (STA-1234).
Its `analyze-metrics-lineup` and `analyze-metrics-p` paragraphs (STA-1233) cover the lineup before a viewer chooses and a board with no complete round; [`analyze-board.md`](analyze-board.md#reading-a-board) states the rules.
The lineup paragraph also explains how to toggle a checkbox with Space and dismiss chart help with Escape.
Its `analyze-metrics-workflow-api` paragraph explains how to match step scores to seat usage and identify overflow in the board API.
The Analyze guide's `analyze-metrics-traces` paragraph explains when Metrics and Export CSV can reuse a saved reading during a trace update (STA-1538).
The Analyze and Custom benchmarks guides describe Create model group on the Standard group bar, including who is offered it, and say the form it opens scrolls into view (STA-1285).
The Analyze guide's `analyze-cost-p` and `analyze-time-p` paragraphs also say which tasks the two reward scatters' dots, frontier and Cost per 0.1 reward use (STA-1223).
Since 2027-01-02 (STA-2157), `analyze-cost-p` also documents the `Efficiency` card (`Cache write tokens`, `Uncached input tokens`, `Cache hit rate`, `Thinking share`).
The Analyze guide also says which measures the Sector card's bars take as a median and which as a mean, and why Where the time goes shows means (STA-1224).
The Analyze guide also says a rebuilt board's numbers replace the old ones in place, and that the board comes off first when a run group or attempt has left its group (STA-1501).
Since STA-1034 (2026-12-23) that paragraph (`analyze-metrics-note`) says the same of a model group, and that a rebuilt board shows by itself on an open page except a published benchmark's shared board without the live connection, which needs a reload.
The Analyze guide also says Metrics checks a setup it shows Standard for again at each recalculation, and returns to Model groups by itself once the reader can read it (STA-1543).
The Analyze and Custom benchmarks guides describe how the composition ring names and colours its sectors, and the Analyze guide that one chart's bar figures share one form, a lower-is-better rate axis fits its values, and how the stacked bars and board tables read (STA-1234).
The Analyze guide also says which failed attempts raise the agent failure rate, which recorded errors count as the platform's after output began (STA-1512), that Trial outcomes splits failures into agent, grading and system (STA-1222), and how each figure treats an attempt a retry replaced (STA-1226) or a failed one launched again as a new run (STA-1518).
The `analyze-standard-lineup` paragraph (STA-1229) explains when the lineup can change while trial details load, which row Task QA receives by default and how it checks a new selection.
The Analyze guide also says an attempt whose agent window overlaps sibling attempts throughout can have calls left unplaced even with a session header (STA-940).
Since STA-1231 its `analyze-outcome-p` paragraph says what a Rasch ability bar measures, and `analyze-significance-p` says a gap's interval and its detectable gap are widened to match the Holm-adjusted p.
Its `analyze-metrics-narrow` paragraph (STA-1278) says how a chart narrower than 480 px, as on a phone, is laid out.
Its `analyze-metrics-hidden-tasks` paragraph (STA-1039) says how a task you cannot see is named and lists when a published benchmark names an earlier version of its task instead.
Its `analyze-metrics-shared` paragraph (STA-1034-P2, STA-1034-G2, STA-1034-G4) says which selections of a published, live custom benchmark show one shared board to every signed-in reader, the owner included, what that board counts, that a selection with no shared board reads with the reader's own access, how the board updates on an open page with and without the live connection, that an open page keeps the last charts while new scores, a regrade or a public re-run recalculate the board and takes them off after another change, when Building this board shows (STA-1034-P2Z), that unpublishing or archiving, or a counted task or run withdrawn or made private, takes the shared board off once that change reaches the page, also during a recalculation, and then reads with the reader's own access, that on private, archived, or proof-failed custom benchmarks owners and admins receive their own stored authorized board over the same live connection, and that public dataset groups and setups deliver stored authorized boards to signed-in readers and admins while custom dataset groups and setups deliver them to their creators; `analyze-metrics-note` and `analyze-metrics-choices` say Building can show between the old and the recalculated shared board and that taking it off resets the cards; `test_docs_seed_content.py` checks those predicates.
Its `analyze-metrics-opening-group` paragraph (STA-1240) says which group Standard opens on when neither the link nor an earlier visit names one, which groups it passes over, when Metrics waits to know the group, and that the page keeps that group without saving it.
The Task format guide covers API downloads by version UUID and distinguishes errors before streaming
from interrupted downloads. It directs clients to verify the gzip trailer before extracting (STA-775).
STA-958 adds the prepaid download and retry instructions to Task format, Harnesses, MCP and
Read a trial.
Hub locates the tag list under Task metadata. Custom benchmarks covers
seat defaults, catalog overrides, the shared judge, the one lineup for every selected team, a lineup of one task's own, mixed selections and the shared cap (STA-1766). Run setup says that a team opens in the ordinary run form.
Its `custom-benchmarks-team-axes` paragraph says which options a replaced seat takes, and which effort a
seat on its task default runs with. Its `custom-benchmarks-team-selection` paragraph says how large a team can be.
Its `custom-benchmarks-team-launch` paragraph says how to give a seat a self-hosted model, when the launch is refused, how many lanes the team takes and when it waits (STA-1072). `custom-benchmarks-team-modes` says what such a seat shows.
Custom benchmarks and Import from GitHub explain how to change a member’s credential directly or choose a replacement harness or model (STA-1733).
The CLI guide describes the judge fields in each downloaded experiment.
Its `cli-team-override` section shows how to change a model or effort while keeping
the command, choose a saved login and reset the seat (STA-1682).
It shows where to select a credential, how to identify it on a closed row
and where to add one when the account has no usable credentials. The CLI guide specifies finite numeric options. The CLI also supports linked grids. The guide distinguishes counting trials
from verifying provider access and starting a run.

The CLI and Validate and push guides describe choosing a private benchmark with
`se push --benchmark`. Validate and push covers the check before upload, deprecated options and retries.
Since STA-1574 (2026-12-24) Validate and push also covers the start sheet
(`validate-and-push-start-sheet`): where it shows, what `--start-sheet` sends, each line
and when it asks for a fix. Task format points to it.
The CLI guide shows how to run `se sandbox check [PATH]` locally. It includes a
minimal `se.toml`, field defaults, validation rules and how to read errors.
The CLI guide explains trace group discovery, local masking, named-folder upload,
and the trace folder listing (STA-174). Its layout paragraph names a Harbor trial's
`agent/trajectory.json` or a step's `steps/<step>/agent/trajectory.json` as uploading
to the trial's `trajectory.json` (STA-425).
Its `cli-workflow-pull` paragraph says `se workflow done` prints the server run ID,
the final part of the run page address, and covers the saved-run command, destination,
file checks, artifact charges and how to retry after a credit refusal (STA-1279).
Its command table includes the MCP and trace commands; its options explain that
`--skip-run` still runs the quality check unless `--skip-quality` is passed, and
list the run, grading and trust-judge options. Its Live gateway tracing section
(STA-784) explains `se trace live`, `ls`, `sessions`, `recording` and `delete`:
calls print after they are indexed, sessions group on `Session-Id`, `Thread-Id` or
`X-Claude-Code-Session-Id`, and recording and deletion use the stored key. The same
section (STA-785) adds `se trace env`, `exec` and `trial`: `env` and `exec` route a tool
through a saved key with an optional model and reasoning level, `env` prints a
placeholder instead of the key unless `--reveal-key` is given, `exec` sets the key in
the child's environment only, and `trial` follows a hosted trial's steps and exits 1
unless it completes. The command table lists all three.
The workflow tracing section opens with the setup steps in the live-traces README's order (STA-1215):
a Settings → API keys key for `se auth` (a workflow's key works too), the two Claude Code `/plugin`
commands, Create workflow, Create key and Setup on the page, then `se workflow connect` with the workflow's name.
It covers connecting a project (verifying the address,
key and workflow against `GET /workflows/{workflow_id}` before writing), the
user-held key, status (including how to correct an invalid API address), off, the detached hook,
named runs, seats, lanes and ending a run. It explains per-CLI defaults,
credential and address selection, permission warnings and the loss of unsent
work through the latest change to `standardenvs.json`.
Its `cli-workflow-check` paragraph (STA-1275) says what `status --check` asks the server and each
CLI, the lines it prints, when it exits 1 and what it does not check, and `cli-workflow-run-page`
says which run `Run page` links and when it reads `none yet`.
Its `cli-workflow-lane*` paragraphs (STA-1456) say how `connect --lane` saves a lane, which name a
new run takes, which runs keep theirs and how `done` picks one; `cli-workflow-create-p` names the
Setup panel's Lane or process name.
Its `cli-workflow-environment-*` blocks (STA-1272) cover a machine with no login: the three
variables, which key and address are used together, `connect` without a login, and the Codex and
Antigravity flags and Codex setting that decide whether the variables are seen.
It explains how `se workflow done` handles an upgrade and a shared run across CLIs,
how a lead or subagent upload triggers a saved end, and where the closing
turn and next prompt go.
The CLI guide shows `--outcomes` with totals. Set up a workflow gives the report
fields and the Hub guide explains when the row uses refinement counts (STA-1940).
It describes the session-start instruction and the line Grok users can add to `AGENTS.md`.
It lists the credentials the uploader masks, the symlink rules and how
to sign back in. It covers resumed sessions, forks that send only their own turns, retries and which session pauses
when a batch is malformed or a step is too large.
Its `cli-workflow-upload` paragraph (STA-1531) says when a failed send at session end or an Antigravity idle Stop is
retried, for which failures and how long, and what stops the retries; `cli-workflow-grok` gives Grok's shorter limit.
It says what a tracing switch in the middle of a Claude Code or Codex turn keeps back, that a Claude Code prompt queued while tracing is off is not sent, and that a later reply can still mention private work.
It says which reply the run page labels cancelled in Claude Code, Codex, Antigravity, Pi and Grok, and that no reply up to it shows as Final answer (STA-1462); Read a trial's Transcript row says the same of a finished Pi trial's cut-off reply.
It says that in Claude Code, Codex, Antigravity, Pi and Grok, live and saved, a tool call whose result never arrived reads no result (STA-1462).
Its push section (STA-1382) says how to send a run recorded elsewhere, that the run-ended event goes only with `--run-ended` and that files named by hand are sent whole.
Its Antigravity paragraph covers hook setup, parent display, manual completion, terminal override handling, switch-second exclusion and the idle boundary after a tracing switch.
Its Pi paragraph covers extension setup, detached hook execution, fork history exclusion, named-run variables, session file confinement and stated Pi limits.
Its Grok paragraph covers hook installation, folder trust, masked tool results, resumed sessions, early cancellation and rewind, what a tracing switch can hide (including `!` shell commands) and where Grok's model and tokens come from and why it shows no estimated cost.
The `cli-workflow-team` section gives one connection for Codex, Antigravity, Pi and Grok; shared run and distinct seat commands; Codex and Antigravity startup flags; Pi's custom session-directory and no-session rules; end and pull steps; and the results of missing variables or flags.
The API keys guide's CLI example prints the signed-in user ID. The Credentials
guide says each role can list its own keys while contributors and admins can
create them. The Harnesses guide says init updates a supported manifest or
creates `se.toml`, while pull requires a new destination that can be validated
and pushed.
The Custom benchmarks guide's See more entry says that under a picked term a tile hides only when none of its measures has figures, and otherwise the tile says so in one line (2026-12-04, STA-334). It also says that on a thin term every tile but By task draws nothing (2026-12-22, STA-1235).
The Custom benchmarks guide's public-site paragraph says the Benchmarks page keeps the rows it has received in the visitor's browser so a return visit to a benchmark's results draws them from that copy at once and then brings them up to date from the live results, and loads as before when a browser cannot keep them (2026-12-11, STA-461).
The Read a trial guide's failure table explains when provider rejections and exhausted
budgets count as zero and names the current one-machine Harbor grading gap (STA-345).
Its budget evidence paragraph names readable Batch sidecars, the source-trial, task-digest
and artifact-manifest checks, and the checked grader-only regrade case.
The Benchmarks and Custom benchmarks guides say where the Library and Community counts sit, and the Benchmarks, Custom benchmarks and Analyze guides describe each detail page's back arrow and where it returns to (2026-12-03, STA-291).
The half rule (2026-12-22, STA-1218) is stated in full once per guide: in the Analyze guide's `analyze-metrics-half-rule` paragraph, which its other blocks name, and in the Custom benchmarks guide's See more entry.
The Analyze guide's `analyze-metrics-export` paragraph lists the files Export CSV downloads, which attempts their summaries leave out (STA-1228), what happens when a trace can't be read (STA-1579), and the additive ATIF v2.0 analytics columns on `executions.csv` and `steps.csv` (STA-2224).
The `analyze-metrics-export-figures` paragraph after it says which tasks each summary figure rests on, when the figures over rounds are empty, and what sets k (STA-1299).
The Analyze guide's `analyze-behaviour-p` paragraph says what Tool calls and MCP calls count, which attempts count as 0 there (STA-1306), that they and Tools called average by task (STA-1307), when two spellings of an MCP server share a row in Tools called, which measures a board that mixes harnesses leaves out, that Tool mix keeps the lineup's order there (STA-1232), when a shell command counts as a read or a search (STA-1239), and what Skill calls and Skills used count and which attempts they leave out (STA-1515).
`analyze-time-p` also says that By task opens on a task whose bars differ, and `analyze-behaviour-p` and `analyze-time-first-token` say which measures the drawn run groups leave out (STA-1302).
`analyze-metrics-sections` says that By task, Tools called and the tasks under Where to look load as the reader reaches them (STA-1392).
`analyze-standard-lineup` says that charts under Model groups open while trial details load, and what Task QA uses when you open it before they arrive (STA-1034).
It also says which SE Analyze rows and reports stay on screen when scores change while the tab is open (2026-12-23).
`analyze-time-p` says how Ranked narrows to a sector and which measures are medians, `analyze-time-first-token` and `analyze-behaviour-p` point at it, and `analyze-metrics-sections` lists both By task cards in the fold (STA-1506).
`analyze-tasks-p` says which tasks Task discrimination opens on and when the Difficulty card's (i) counts tasks with no dot, `analyze-behaviour-p` which kind Tools called opens on, and `analyze-reliability-p` that Trial outcomes' axis counts attempts (STA-1514).
The Campaigns guide explains when an expired pledge quote is checked again,
that the quote includes the token bound plus one request fee for each trial and
that model calls inside a trial sit outside that bound, that an older pledge
with no stored trial budget is refused when the fresh price has a request fee,
and when that task returns to the board. Its Start or join section also gives the
15-minute recovery window for interrupted starts and claims without a run.
Its rules table has a Tasks added later row: a task added to a Community benchmark joins its live
campaigns at the end of the board, and a removed or reordered one stays where it was (2026-11-25).
Reading the board explains where Refresh appears and how it updates saved standings
or retries a failed read on a completed campaign.
It also explains that spectators see the live board without participant details.
The Run setup guide's who-pays row
for a saved key says a gateway launch includes the token bound plus a request
fee once for each trial when that key's catalog price has one, and that model
calls inside a trial sit outside that bound. Its CLI route says that same fee
is in the gateway quote for those redirected orders.
The Automatic retries row in Run setup explains how older retries with no stored judge
share count against the spend limit. It also explains how failed or cancelled jobs
without Harbor results still contribute metered spend.
Run setup's Execution section explains when GCP Batch readiness refreshes. It points
to Recheck readiness in the launcher and workbenches after a Local Docker daemon change.
Retry and rerun explains the same action beside the grading lane picker, both
actions' readiness checks, and when automatic preparation allows submission.
The Hub guide explains the copied task identity and the task page's archive download.
Its fork-update section says other benchmark edits can proceed while files
are prepared and that access and the draft are checked again before the update saves.
Its Build with agent section's run-times paragraph (`tasks-build-with-agent-run-times`, STA-90)
says what the builder's `task_times` reports and lists every run it leaves out or counts.
Its opening sentence (STA-89) says opening the chat starts the agent, and that the agent
does not start when the builder is off, when its credential is no longer available, or
when the conversation owner or credential owner is inactive, which the page shows.
Its Evals section (`tasks-evals`, STA-1394) explains the service-off message, access refusal,
status Retry and the list staying when a later status check fails (STA-1774). It covers what a row and each status say, what an eval's page shows while it runs, what a
gate round shows and what each score is (STA-1397), and who may cancel an eval and what Cancel
does. STA-1397 also says what a round's reasons and a draft's missing setup are, what Files shows
and cuts, and what Accept, Take and Drop do, cost and read afterwards. STA-1659 covers
the confirmed GitHub repository ID, Retry and earlier pull requests. STA-1858 adds builder CLI,
source round reference, earlier task attempt links, step scores, team model, seat CLI/model,
and criteria. STA-1879 adds the unscored Setup PR decision flow (`Push setup PR` / `Retry setup
PR`, `Open setup pull request`, `Setup PR (unscored)` in warning color, `branch_taken` and
`files_lost` handling, and same-target repeat safety). STA-1893 extends `tasks-evals-files-p`
with `All files`/`Tests` filtering and withheld text handling, and adds
`tasks-evals-library-detail-p` covering `/tasks/eval-library/<taskId>` availability,
not-found/retry states, owner isolation, provenance, safe PR history, map links, gate
rounds, original files, and live refresh. The guide also covers
**Original**, **Current (Git)** and **Compare** committed-file views, `task/`
alignment, exact equality comparison, bounded line diffs with collapsed context, non-text guards,
and 409 **Reload current files** recovery.
STA-1898 adds `tasks-evals-resume-p` covering
Resume mapping, Resume map and build, fixed roles, picking a credential for each, editable time
limits, refusal, a lane being deleted and lost-answer retry.
The Evals guide covers Retry team build, its fixed settings, adjustable limits,
per-role sign-ins and keys, machine cost and how to recover a lost response (`tasks-evals-retry-p`, STA-1895).
Its Eval library section (`tasks-eval-library`, STA-1872) describes the owner task list grouped
by local date, search and project/status/publication/file filters, task links to eval anchors,
Show more, empty/error/retry states and live refresh.
The saved artifact paragraph (`tasks-eval-library-artifacts-p`, STA-2067, STA-2073, STA-2090) covers the
Eval library **Saved artifacts** view (`view=artifacts`), section pills with available
unfiltered counts, search, Show more,
manifest detail with separate pack tables, the state-pack inspection overview (privacy
badges, **Browse & pull only**, opening fields, content counts and path indicators),
preview states, **Reload manifest** on an
initial 409 or 404, preview retry after a successful manifest reload, **Retry** for a
failed preview refresh, retry of the requested next page, and pinned `se eval pull` copy
from a matching manifest with a valid revision,
live list and manifest refresh, and the owner GET routes.
The CLI and Tasks guides cover sanitized State Pack archives (STA-2092)
and when the CLI switches to direct Cloud Storage uploads (STA-2134).
The Tasks guide also describes opening a direct upload, getting each PUT
target, finalizing or cancelling, and recovering a lost reply (STA-2133).
STA-2135 adds `tasks-eval-library-pack-browser-p` for the Saved artifacts **State pack folder**
drop and directory picker panel on **All** and **State packs**, local streaming SHA-256
validation, direct-to-GCS uploads of missing files, cancel/retry/expiry/conflict recovery,
and **Browse & pull only** labeling.
The Tasks guide covers the browser-session save API, archive and fixture checks,
and explicit listing of manual State Items. Both guides show the revision-pinned
`se eval pull state-items` command (STA-2124). STA-2132 updates the Tasks guide for
the Saved artifacts **State items** filter pill, `include_sections=state-items` opt-in
with **All (legacy)** fallback, **Manual state items** drag-and-drop and multi-file
upload panel (local preflight checks, SHA-256 review, **Reviewed locally for secrets**,
**Retry save**, and **Open existing item** on 409), and **Browse & pull only** detail chips.
The next paragraphs cover session-only plan and build saves, request IDs, pack selection and
confirmation of the exact revision to delete (STA-2084).
The EDD save paragraph covers the optional artifact ID, scaffold and port base (STA-2104).
The EDD section's `tasks-edd-p`, `tasks-edd-repos-p`, and `tasks-edd-save-p` cover the Board-first
view order (`Board` default, `Paths & Probes`, `Seed First`, `Agent Loop & QA`) with live tab counts
and board picker counts, header/subnav parity (`Generate from Repos`, `Save to Evals` /
`Update in Evals`, `Saved in Evals` pill, `generation_summary`, `board.goal`), visual template cards
and `template_repo` in `New EDD board`, the collapsible **Agent Architecture & Model Track** drawer
(6 fields, 3-step Model Roadmap, `Drop starter agent on board`, and architecture draft guard),
and **Save to library** options, saved link, pull command, **Retry save**, and what starts a new save
(STA-2109, STA-2184).
STA-2100 documents **Save to library** on the owner task page, **Open saved artifact**
after success, and **Delete** or **Keep** for a matching manifest with a valid revision.
It covers retry after an unconfirmed write, including closing and reopening the
delete dialog while its manifest stays open. It explains **Reload manifest** on
a changed revision and the list and counts refreshing as the deleted selection closes.
The Make variation paragraph (`tasks-evals-variation-p`, STA-1897) covers source links,
owner access, saved settings, fresh role choices and separate drafts.
Its Refinements section (`tasks-refinements`, STA-1641 and STA-1651) is bound as target `tasks-refinements` in `docs_seed/tasks.json` and listed in `NEW_TASKS_KEYS` (STA-1947), and documents the visible list and per-card plan counts,
the `Goal:` label (STA-1726), card fields, plan links and Back to the list (STA-1672), live refresh and Retry, and the list API's batch shape, workflow visibility,
shared card fields, and empty, unconfigured and failed responses.
STA-1774 adds the service-off message, access refusal, Retry, the service-address status read and
the list staying when a later status check fails.
It also documents the round detail API and when it returns the original repository, folder and commit.
The Logs paragraph (`tasks-refinements-logs`, STA-1944) tells workflow owners where to open
a snapshot and how to refresh it or retry a failed read.
Its Custom refinements subsection (`tasks-agent-traces-custom`, STA-1403, updated in STA-1753) says who can start
a refinement from the workflow header, when the Custom refinements card appears (only when rows exist, loading, or on error), what to fill in and what keeps Start off, what starting one is charged
to, that it stops at its plan, what a row shows and offers, and who can read the typed text.
STA-1930 explains how Start uses the lane override or workflow link and when it stays disabled.
STA-1690 adds conflict recovery with `Start again` on the form and saved row, keeping
normal retries on the original request, warning before replacing different form text,
handling failed tab storage writes in place, and leaving HTTP status and UUID details
out of the user guide.
STA-1442 adds what the map of a map-only eval shows. STA-1866 adds failed evals with a saved
map and its setup and trial outlook where the service supplies it. STA-1886 adds Build from this
map on completed map-only evals and the `?map=<evalId>` form with locked mapped inputs, build-only
fields, per-map draft isolation, idempotent retries and refusal handling.
Its Agent traces section (`tasks-agent-traces`) explains that every role can upload
to its own folders and that admins and devs can read only their own folders.
`tasks-agent-traces-refinement-kept-p` tells owners what is collected of their refinements and
when it goes (30 days after deletion), and tells accounts with the admin role to turn that on and read it under Settings →
Plugins → Workflow refinement (ADR-0099). `settings-plugins-refinement-li-6` notes the same block.
It says how to create a workflow and follow its Setup panel, and `tasks-agent-traces-connected-p`
(STA-1215) says a session's first send starts at the beginning of its transcript, that a clone
naming your saved workflow sends to it too, and where `se workflow off` and `status` are explained.
The folder instructions cover what deleting a workflow or an account does at once and what goes later (STA-1417); a test ties the number of days to `KEPT_DAYS`. `tasks-agent-traces-lane-delete-p` (STA-1755) covers owner single-lane deletion via `DELETE /workflows/{id}/lanes?lane=<name>`, what it removes immediately versus keeps, nonexistent-lane handling, and the 409 / event-holding cleanup window.
It also says what a group row and each status
show, that live updates refresh folder groups when a group is uploaded or deleted, and how the
group page plays the lead lane or a picked lane, shows a step's thinking and a call's whole input,
and loads no image from the thinking, as Read a trial's Transcript row says of a transcript.
Its upload paragraph (`tasks-agent-traces-upload-p`,
2026-12-05, STA-284-DROP) documents the upload drop zone's Target workflow (owned workflows only,
New workflow… / New workflow name, blank-name refusal), optional Trace label, Choose trace files /
Choose trace folder buttons, supported trace layouts, credential-filename, token-bearing
path, and binary/non-UTF-8 refusal, pre-upload masking of known shapes and sensitive keys
only (not env-value secrets), `/uploads` session flow with best-effort cancel on failure,
live status updates, and the plain privacy notice that masking catches known secret
shapes, not every secret or personal detail. It gives the group page's
loading and no-lanes texts, says what stays under the alert and its Retry when a later read
fails, and shows a `curl` request that creates a workflow with an SE key (2026-12-04, STA-284).
Its conversion paragraph (`tasks-agent-traces-conversion-p`, STA-283) explains offline
per-lane conversion, D4 credential masking, ATIF-optional native retention, raw upload
deletion, and failed-group reasons.
Its first paragraph also covers the owner's Actions menu (STA-1244): the rename form, the
Share dialog, what a person it is shared with can read and which emails are refused, and the
delete confirmation with what stays afterwards. Since STA-1417 it also says what Export
workflow (.zip) (renamed from Download in STA-1772, and moved into the Level 2 header `⋯` menu
in STA-1779) saves, which covered `live/` raw step
batches are omitted for ended runs, what else is left out and what a download that breaks
off shows.
Its Linked repository subsection (`tasks-agent-traces-repository`, STA-1419) explains how the workflow owner
can set the link in Loop settings before refinement is on. It covers picking a folder or the whole repository, a file list GitHub cuts
short, what removes the link, the reasons shown when folders cannot be listed, and the
`PUT` and `DELETE` requests. STA-1637 adds the optional lane query and explains which
repository fields folder detail returns to owners and shared viewers. STA-1930 explains how lanes
inherit the workflow target and what happens when a link is removed. It notes that `se` uploads stay independent and a saved link does
not grant GitHub PR permission.
`test_docs_seed_content.py` holds its labels and messages to
the page's and the API's code.
Its Live workflow runs subsection (`tasks-agent-traces-live-run`, STA-1214) covers opening
`/tasks/workflows/<workflowId>/runs/<runId>`, header details including the run's
estimated cost (with `(<priced> of <total> sessions priced)` when partial, STA-1939),
the collapsible `Agents` rollup table with expandable numbered sessions (`1 of N`) and
`Previous session` / `Next session` transcript header chaining (STA-1939), load/error states and
the empty-sessions line (STA-1181-2, 2026-12-25: "No sessions yet." while the run is going,
"No sessions." once it has ended), selecting a session or subagent with `?session=` links,
completed-step arrival, collapsed
prompts behind `+ context`, stream reconnection from the last received step, and the owner-only
`Download run (.zip)` action (STA-1779). Two more
paragraphs (`tasks-agent-traces-run-ended-p` and `tasks-agent-traces-run-ended-answers-p`,
STA-1364) and a request between them (`tasks-agent-traces-run-ended-example`, STA-1372) say
when and how a workflow sends its run-ended event, and what each answer means.
Its subsection "A workflow's page" (`tasks-agent-traces-workflow-page`, STA-1395, STA-1612, STA-1699, STA-1707) covers
opening `/tasks/workflows/<workflowId>` from any workflow's name (with `Stored:` lane, run and
upload counts on the Workflows panel when refinement counts also appear), the workflow's lanes with
stored counts and newest times alongside any refinement controls, each lane's own settings
(including zero values, label-only hidden values, and Grouping kept separate), hosted lane
ordering for matched newest ended runs and service-only lanes while preserving app activity for
open, reopened, app-only and unmatched runs, and `Hide the lanes that are off`
(available when a lane is off or checked; off lanes with open runs, imports, unfinished rounds,
or plans held by or used in an unfinished master stay visible), uploaded trace groups kept visible
while lanes load or fail. STA-1774 adds the hide count, the `Own settings:` label, and the lane
marks with their legend. STA-1777 documents the owner's workflow and lane `Settings` links and
lane `Grouping` choices (`Group`, `Group after review`, or `Separate`) before and after
refinement is turned on. It covers
each lane's page at `/tasks/workflows/<workflowId>/lanes/<lane>` with
`Show more` and `End run` for open owned runs, the run row with visible length, session count,
tokens and cost (including partial session pricing coverage, STA-1939) plus its `Usage`
disclosure for full local timestamps (STA-1933),
each run's status (ordered precedence and
`Not published` in `tasks-agent-traces-workflow-page-status-p`), steps and grade counts, and
breadcrumbs back from `/tasks/workflows/<workflowId>/runs/<runId>`. It describes lane save and step times
and when the lane can show `PR status unconfirmed` (STA-1718, STA-1730). Its actions paragraph
(`tasks-agent-traces-workflow-page-actions-p`, STA-1440) covers the owner's buttons on a
finished run and on a failed or unstarted build, what a pressed run reads until its round shows
or while a new sign-in's models are being read, what the page says when a press gets no answer,
and what is left for an owner whom Settings → Plugins leaves out. It also says that
earlier rounds count for Refine's newer-round check after Mark (STA-1648).
It explains how to choose an agent for one round or clear the CLI to use the lane settings (STA-1693).
The Hub guide's `tasks-agent-traces-workflow-launch-p` (STA-1943) explains where
to follow a Batch launch, what Scheduled, Running and PID show, and when the badge disappears.
The workflow refinement paragraph (`tasks-agent-traces-refinement-p`, STA-1729) explains
which runs count as waiting and how owners and shared readers see activity and review lanes.
The Hub guide's Refinements section (`tasks-refinements-logs-api`, STA-1944)
documents the owner-only Logs GET, its three selectors, the progress and activity
limits, optional Batch details and refusal statuses.
The Agent traces link paragraph says uppercase workflow and run UUIDs keep receiving live updates (STA-1728).
The Plugins paragraph (`tasks-agent-traces-workflow-plugin-p`, STA-1646) explains where the
viewer sees their Workflow refinement pick, how to change it and what the credential states mean.
The lane deletion paragraph (`tasks-agent-traces-workflow-lane-delete-p`, STA-1760) documents
the owner-only Delete lane menu and confirmation on workflow lane rows and the lane page header,
what deletion removes, the disabled controls and Deleting… status while it runs, and the redirect
back to the workflow from the lane page.
Its subsection "A plan's page" (`tasks-agent-traces-plan-page`, STA-1398, updated in STA-1761) covers reaching a
round's plan with Open the plan, its versions and what Compare with marks, who may comment and
when a comment is saved (with `+ Comment` hidden while open), what happens to words not yet saved,
and what an approved plan and a shared reader show. Since STA-1422 it also covers the owner's buttons
in the sticky review bar: Send comments, Edit the text, Approve and build and Send to the master,
tooltip vs inline disabled reasons, what each charges for, and what a refused save or an unanswered press shows.
The plan guide also explains the compact round header, collapsed `Round details & index` disclosure,
who sees a draft goal, when report counts appear and how to retry a failed patch download (STA-1653, STA-1761).
Its versions paragraph explains the sticky version strip and when the pre-plan summary appears
in Round details (STA-1709, STA-1761).
It explains how owners and shared readers open Saved Markdown from the sticky bar for a readable
version and see its filename and UTF-8 byte count (STA-1713, STA-1761).
It identifies the original repository, subfolder and short commit on the plan page (STA-1641).
It directs workflow owners to Settings → Repositories to check GitHub App access
for repository failures and explains that shared readers see the failure message alone (STA-1714).
Its build paragraph (`tasks-agent-traces-plan-page-build-p`, STA-1401, updated in STA-1746, STA-1761) covers
the compact summary strip and pull request above an approved plan, when GitHub is asked about it, the owner's
retry buttons (sharing one cost line when both show), Not published scoping refusal to the final build,
and the change's download.
Its recovery paragraph (`tasks-agent-traces-plan-page-recovery-p`, STA-1746, STA-1761) explains how to
find best-effort hosted recovery branches (`trace-to-skill/recover-<Plan ID>-`) using the
round's Plan ID from `Round details & index`, noting they stay in the linked repository without auto-merging and are
separate from the final pull request. Its eval paragraph
(`tasks-agent-traces-plan-page-eval-p`, STA-1399) covers the card's Make an eval, what the eval form
asks, what each role starts on, when Start eval stays off and what an eval costs. STA-1921 adds
that a sign-in or key picked for this eval that is no longer offered shows as Unavailable and holds
Start eval until another is chosen, and that a CLI the credentials read no longer lists holds its
pick until another CLI is chosen or Start over is pressed. STA-1896 adds a MAC
team's choice between Map the workflow and Build eval: what each asks for and shows, and that the form
only maps where Build eval is not offered.
It also explains how to choose or clear a MAC team's sanitized starting state and
check its base environment and recorded run (STA-1890).
Its subsection "The master plan" (`tasks-agent-traces-master`, STA-1402, updated in STA-1725 and STA-1753) shows only
where the refinement service is turned on. It covers Group, Group after review and
Separate, the unified Master & rounds card's one-line group summary (including missing lanes when a master
start is requested and resolved selected plan names or count-only fallback on the single status line), the owner's side-by-side buttons and legacy pick
list, the single shared machine-cost note, what a failed master says, and how a master's plan page and a
grouped lane's link to each other.
Its subsection "Loop settings" (`tasks-agent-traces-loop-settings`, STA-1396, updated in
STA-1660, STA-1632, STA-1639 and STA-1751) covers how to open or close a workflow's or a lane's Loop settings card
mounted on workflow and lane pages (collapsed read-only defaults before switch-on with
`"Refinement is not switched on yet."` in the heading summary, `"Default"` for Brief, `"—"` for unfetched
Target, and Database, which works before switch-on; live service settings after switch-on, with inline Sign-in or key summaries
only for saved overrides, and the owner session-retention disclosure inside the expanded footer)
and on the standalone settings route (open by default with breadcrumbs), with inline cards closed initially, how to
retry a failed read while closed, who sees controls, owner link/change/unlink controls and
read-only viewer display for inherited Target and lane overrides, `Skills and plugins to bundle` (`extras` repository-root-relative folders,
independent of Target's link scope), how setting lists, repository/legacy pickers and typed boxes
save and report refusal sentences on the bottom status line, linked `Agent CLI`/`Model`/`Effort`
ordering and refusal handling (with legacy combined agent reset support), and placeholder or
clearing inheritance. Since STA-1441 it also covers the owner's Sign-in or key under the agent
(with a link to Settings, Plugins, Workflow refinement), for the planner and the builder: a lane's
own pick, clearing stale choices, what the first entry falls back to, what a removed, expired or
unusable one stops, and what a public CLI proxy sends to the refinement's machine and a private
one does not. Since STA-1431 it also covers the database embedded right after Linear: saving,
changing and removing it, what others see, a login that can only read it, and both ways to reach
the server.
The Settings and Tasks guides also explain how to copy a saved database, which
changes remain independent and where to check an unanswered save (STA-1909).
The inheritance paragraph (`tasks-agent-traces-loop-settings-inherit-p`, STA-1703)
explains the preview when clearing a number, a missing preview and a refused save.
The saves paragraph (`tasks-agent-traces-loop-settings-save-p`, STA-1694) covers
model list updates on an open page and when the settings can correct a saved choice on load.
The picker paragraph (`tasks-agent-traces-loop-settings-picker-p`, STA-1759, updated
in STA-1771) explains the model picker's [credential filter, search and result
messages](trace-data.md#routes-and-access), role credential changes and effort for
saved models outside the loaded lists.
The Refine and Eval paragraphs explain the warnings for missing models.
The `Custom models` paragraph
(`tasks-agent-traces-loop-settings-models-p`) covers adding and removing models,
drafts after refusals and when the workflow hides the control.
The model list paragraph (`tasks-agent-traces-loop-settings-model-api-p`, STA-1631)
describes the owner's API request to add or remove a model, the request defaults and
the shared reader's view of the settings.
The API names paragraph (`tasks-agent-traces-loop-settings-api-names`, STA-1634) gives
the workflow scope for reads and saves, the lane name rule and the setting path format.
The direct links paragraph (`tasks-agent-traces-loop-settings-links-p`, STA-1650) covers
empty, repeated, whitespace-only and padded `?lane=` links and encoding examples for spaces, `+` and `%2F`.
The Saved rounds subsection (`tasks-agent-traces-saved-rounds`, STA-1652, updated in STA-1753) explains
the unified Master & rounds card's local date groups, compact rows with saved-run times and inline Open/PR links,
master provenance/retry controls inline, and what shared access, an empty selection, or a failed refresh shows. Its replan
paragraph (`tasks-agent-traces-saved-rounds-replan-p`, STA-1657, updated in STA-1753) explains the owner's
checkboxes, tooltip/inline disabled reasons, and how ticks behave after a press or a refresh.
The Master plan subsection covers the older picker.
Its subsection "A workflow's event log" (`tasks-agent-traces-event-log`, STA-1421) shows only
where the refinement service is turned on. It covers the Runs and Event log views, which calls
write an event and which do not, each line a row can show, the search by run, outcome and days,
and that the log updates without timers.
Its runs list and bounds paragraphs (`tasks-agent-traces-runs-p` and
`tasks-agent-traces-run-bounds-p`, STA-1143) cover the lane-grouped runs list, each run's
estimated cost (left out when a step's model has no price, STA-1308), Show more
paging, live updates without timers, the owner-only End run confirmation (closing the run
here without stopping the agent; later steps are saved, ending it can start refinement if the
lane is on, and the run stays ended), the
ATIF and `run.json` save in the workflow's private folder when a run with recorded steps ends
(STA-1144), and the
CLI's `SE_WORKFLOW_RUN`, `SE_WORKFLOW_LANE`, and `se workflow done` behavior.
Its sessions paragraph (`tasks-agent-traces-live-run-sessions-p`) says the Agents table lists each agent's sessions (with partial measured count), steps, tokens, net tokens, cache hit percentage, model calls, tool calls and errors (dash or partial checked ratio), duration, and estimated cost, and says the open session's
cost shows in the transcript header, marked estimated, that the server estimates a
batch that names no cost of its own, that a cost the client sends is shown as sent, and
that it is left out when a step's model or usage has no price and the client sent none.
Its live run header (`tasks-agent-traces-live-run-p`) and agents API (`tasks-agent-traces-run-agents`) paragraphs also document run/agent `metrics` (`measured_sessions`, `total_sessions`, `measures`), split Claude Code replies (`2 model_calls`, `1` usage record), and Codex `null` `tool_errors` (STA-1942).
The gateway paragraph (`tasks-agent-traces-gateway-cost`, STA-1147) explains how owners
read gateway costs, priced call counts and uncovered estimates through the runs API.

Since 2027-01-02 (STA-2146) the Benchmarks, Custom benchmarks and Hub (`tasks`) guides say which keys move along a tab strip and open a tab.

The Analyze guide's `analyze-se-analyze-where` describes opening benchmark history, refreshing after a failure and pausing reads by closing the list (STA-1288).
The Analyze guide's `analyze-se-analyze-ownership` explains how rows load histories together and match reports by job and trial selection (STA-1242).

Getting started defines Round in its Core concepts table and has a Roles section (contributor, dev, admin and
lab) with a "Who can read a run" table, both written from `ADMIN_ROLES`, `job_visible_to`, `can_read_run_group` and, for a shared organization's members, `organization_run` and `organization_group`;
a run carrying a private skill's instructions is owner-only even for an admin. Getting started's "Signing in" section distinguishes open sign-up deployments from invite-only deployments, describes signing in or creating an account with Google or GitHub, and says signing in agrees to the Terms, which the sign-in page links to `TERMS_URL` in `web/src/lib/site.ts`; `site.test.ts` pins that origin to `landing/wrangler.jsonc`. Its "Analytics choices" section names the public landing pages and guides that Google Analytics can measure. It explains the effects and lifetime of the shared choice and how to change it from the landing footer or app Settings ([ADR-0112](../adrs/adr-0112-analytics-consent-choice.md)). It also names the pages and account details PostHog can see after Allow ([ADR-0114](../adrs/adr-0114-signed-in-analytics.md)). Its `getting-started-analytics-moments` paragraph says which four account events the server sends, what each service gets and when No thanks clears what was kept ([ADR-0116](../adrs/adr-0116-account-moments.md)). Run setup's Run on row names both
lanes (Local Docker, GCP Batch); its boot disk row is not part of this slice. The Analyze guide has one heading for each board section and `analyze-se-analyze-where` for where a finished
SE analyze report opens; `analyze-se-analyze-diagnosis-p` and `analyze-se-analyze-issues-p` (run-analysis 0.21.0, extended in 0.24.0 with the per-attempt `invented_claim` assessment) give the own score, the 0.60 line, the
failure tiers, grader ratings, issue kinds with their owners and realism points from the shared Task QA method `METHOD.md`; its Cost and tokens paragraph (`analyze-cost-p`) says a reasoning figure is what a harness reports in its usage, so one that reports none has none; its Time and speed section explains the task means and configuration medians of measured trial percentiles (`analyze-time-first-token`, STA-971) and which gateway calls count and why unassigned calls are left out (`analyze-time-gateway`, STA-121), and what each CLI's saved session times when the gateway did not (`analyze-time-sessions`, STA-966); its Grader agreement paragraph (`analyze-judge-p`) excludes pairs with conflicting retained-output references or local evidence digests (STA-111) and says its judge cards count one judge per model and recorded effort, over grades that gave a score (STA-1230); its Metrics sections and sector paragraphs (`analyze-metrics-sections`, `analyze-cost-p`, `analyze-time-p`, `analyze-outcome-p`, `analyze-outcome-invented-claims`, `analyze-reliability-p`, `analyze-behaviour-p`, `analyze-tasks-p`, `analyze-sectors-p`) describe Sectors first, the upright linear-from-0 ranking bar cards, Chart-first defaults on By task and Task discrimination, `(i)`-only card explanations, and the Show detailed statistics fold for dense tables (2026-12-11, STA-795; By task/Coverage/pass@k pickers and Sectors measure switch from 2026-12-01, STA-109; `analyze-cost-p` and `analyze-time-p` say how the two reward scatters name their run groups and fit their cost and time axes, 2026-12-22, STA-1220; `analyze-sectors-order-p` says when Where the order changes calls a sector's leader different, 2026-12-22, STA-1225, and `analyze-sectors-marks-p` when a sector counts as strong or weak, STA-1281, and when the table shows and which axes it offers, STA-1505; `analyze-outcome-p` says a task exactly on a line counts, 2026-12-23, STA-1513); `analyze-outcome-invented-claims` (2026-12-12, STA-111) gives the Model-judged hallucination (invented-claim) rate's rule: each scored attempt's newest assessment from a finished in-app SE Analyze report the reader can read, no fallback past an unknown newest, uploads and older reports never counted, and a round's report only for its launcher and admins; Read a trial's section table lists what the trial page draws, and its transcript, grades
and SE analyze headings are bound; its Traces row says direct ATIF trajectory downloads keep recognized metadata and record containers
while the document exceeds the saved composite credential span. Explicit Draft 3 dependency
property names survive only under one unambiguous Draft 3 URI, with or without a trailing #;
missing, ambiguous and other dialects stay strict. Over-bound non-structural candidates and
buffered objects with repeated keys are replaced whole with `[redacted:credential]`, while
other in-span containers remain unless
they match a saved login; an unrecognized schema keyword before overflow makes that schema fail closed as a whole, while a scalar extension value first seen after overflow is masked in place. Custom
benchmarks' Tabs heading is bound to the tab strip (issue #1658, first
slice), and the Benchmarks guide's Tabs heading under Open a benchmark to the catalog page's strip.
The Custom benchmarks guide's Delete a benchmark section covers deletion rules, preview counts, blockers, and that every Task QA chat on a removed benchmark is deleted. The Benchmarks guide's evidence paragraphs describe group and run filters, retained selections, capacity, pending edits and recovery through Matching runs. Its `benchmarks-task-qa-method-p` says Task QA judges an output by the shared failure-analysis method (`packages/plugins/shared/failure-analysis/METHOD.md`): its own score first, the 0.60 pass line, failure tiers, the grader rating by gap and never Great on a false pass, issues with owners and realism; `analyze-se-analyze-issues-p` says Task QA applies that same method (2026-12-03). Its `benchmarks-task-qa-controls` paragraph (STA-2143) explains the visible `Useful` and `Needs work` feedback buttons beneath each finished answer outside the collapsed `Sources` disclosure, the floating drawer's `Width` popover (`Panel width` slider, `360px` to `1000px` in `20px` steps, disabled while `Expand` is active), and `Escape` dismissal preserving text fields/IME composition and closing open disclosures first before restoring focus to the trigger button, and that `Tab` and `Shift+Tab` stay among the open drawer's controls. The Settings and
credentials guide's What a run receives paragraph says what a revoke stops, and what a launch's
key check stops when the provider rejects a key (2026-11-28).
Its Open a benchmark paragraph also says a Library benchmark's Standard leaderboard is shared
across readers, updates after a run's end build or a publish lands (staying marked as updating
while a public run is still in progress), and shows the Building notice until its first or
publish build finishes (2026-12-01, STA-135).
The Benchmarks and Custom benchmarks guides explain the leaderboard's Columns control and
its unsaved visibility choices; the Benchmarks guide also describes compact judge and contributor cells.
Both guides describe the leaderboard GET filters, their validation limits, preserved
ranks, group totals and when filtered reads can return Building.
The Custom benchmarks guide's shared leaderboard paragraph covers access to stored Standard
and Model pages and how the Standard GET selects a partition of a current saved group.
The first page paragraph explains when members of a shared organization can read the owner's
stored page and when that access ends.
The Custom benchmarks and repository guides describe imported grades in
the usual trial count and say an owner's imports, ungraded ones too, sit in a
task's graded runs and the Runs list.

The Custom benchmarks guide's `custom-benchmarks-leaderboard-revisions` paragraph says which runs
add an entry to a private benchmark's Benchmark revision menu for their launcher, the owner and
admins, and which saved task sets every reader sees (2026-12-17).
The Custom benchmarks and Benchmarks guides say to open Details to see a row's task grades and
links to each task and trial (plus run links on custom), to expand a row before using browser
Find to search its grades, and that closing Details removes those grades and links (2026-12-22, STA-1303).
The opening paragraphs for Custom benchmarks Standard and Model groups, and Library Model
groups, describe the brief loading wait for live updates when no stored first page is available.
It says what a failed round progress refresh shows and retries (2026-11-27; `live-events.md` is
a source ref). It also says a round whose Complete this round confirm is open stays on screen
through those refreshes until Cancel or Done, whatever the launch's result, and that moving to
another incomplete round or switching the model group audience or comparison group releases it.
It also says a refused plan shows its reason, offers another judge when that alone is
missing, and links to a campaign holding the round.
The Custom benchmarks guide's `custom-benchmarks-model-groups-stored` paragraph says which
readers can see stored Standard and Model groups pages, which extra evidence
matters outside live publication, and how pending scores and loss of access
affect the displayed page (STA-880, STA-881).
The Custom benchmarks guide explains which earlier task versions a live published
benchmark can include on stored Standard and Model groups pages (STA-1292).
The guide's Run scores paragraph explains when stored rounds can include a readable
trial on a task version the reader cannot open and when the tab calculates scores live.
It also names the readers who get checked results on a benchmark with no shared ones,
when a direct recipient can qualify individually and when the tab asks the server
for results (STA-870).
The Benchmarks guide lists the three fork destinations. It and the Custom benchmarks
guide explain why even admins cannot fork into a published benchmark. The Tasks and
Benchmarks guides say a refused fork shows the platform's reason, and the Benchmarks
guide says what a refusal before or after some copies keeps. The Tasks and
Custom benchmarks guides describe who can read a fork in a shared private benchmark.
The Tasks guide explains how the fork owner publishes a version to signed-in
readers and withdraws it. Signed-in writers can copy that version even when Run
is disabled. The guide distinguishes this from updating an existing fork.
The Tasks and Custom benchmarks guides name the persistent Update fork action. The Tasks guide
describes the current-fork preview and the Custom benchmarks guide locates the row menu action.
Both guides explain how to retry a failed Prompts listing after an Edit-to-View downgrade.
The Custom benchmarks Prompts row and the Repositories guide say a Prompts edit reaches the repository only
through Open pull request, which opens a pull request and never writes the default branch. While it is open the
same button reads Push edits to GitHub and adds commits to it. The row also
says the tab shows for every benchmark a repository keeps (2026-12-11; `test_docs_seed_content.py` checks both).
The Admin settings guide's Dataset imports section separates a lost start response,
a stalled upload and a scheduled retry. An operator can cancel a queued or running import.
Cancel retry clears the schedule and changes the error code to `dataset_retry_cancelled`.
The attempt stays failed. A matching
start can redeliver a queued run. A conflicting start names the unfinished run
(`dataset-loading-pipeline.md`). It also says a cancel that cannot read how the stopped workflow ended returns 503
`cancellation_dispatch_failed` and can be retried, and that publication for a finished run is refused with
`publication_run_finished`.
The Set up a workflow guide (`workflow-setup`, a child of Hub, STA-1383) takes a new workflow from nothing to
its run-ended event: what it needs, the names, when a run is over, the request for a team with a lead, for one agent
and for a caller's own code over HTTP, the answer and the refusal codes, common mistakes and what refinement works
from, the workflow's own database under Loop settings included. It points at the CLI reference's team section and at
Hub instead of repeating them. Where agents send through `se`, no block on it both starts an agent and sends the event: the reader checks the run in between.
STA-1275: its background paragraph says a session says in the chat when the server refuses its key, and the CLI
reference's `cli-workflow-notice` paragraph gives the statuses, the tools and moments, and the versions needed.
`test_docs_seed_workflow_setup.py` runs each code block with stand-ins for `curl`, `date` and the agent CLIs, reads what
they were sent the way the routes do and holds the code table to `RefusalCode`.
`test_docs_seed_guides.py` holds the import and update tests. `test_docs_seed_content.py` holds the checks of what
the guides say and runs without the database. It checks the Round row, that the roles table has one row for each
`Role`, every row of the readers table and the words of its rule (the audience rows widest first, the reverse of
the order `AUDIENCES` lists them in, and the admin row naming each role in `ADMIN_ROLES`), that the Run on row names
every lane in `EXECUTION_LANES`, and the report location.
Getting started explains that deleting a draft leaves its group visible to the
submitter and keeps it out of published rankings and Analyze on every lane.
The Runs guide explains why a quota-paced agent or grader can show acquiring capacity after
an unused Google Cloud reservation has been released and where to find the quota limit.
The Runs and Read a trial guides explain why workbench actions depend on current task
access, what a still-visible action does after a share ends, and how to read retained trials.
The Runs guide covers the individual table and In progress, submitter logs and task-only retries.
Its `runs-list-dimensions` paragraph explains the [dimension score label](run-outcome-classification.md) and points readers to the trial verifier.
It also says how to cancel one job from an expanded group, what that job ends as, and that Cancel group leaves running agents to finish.
Its Execution logs paragraph (`runs-list-live-log`, 2026-12-25) says a run's log on the task page gains lines as they are written on GCP Batch, and only when the run's state changes on the Docker lane.
It also says the text and the reader's place stay when the run ends, while the finished log is read.
Its Failure traces paragraph (`runs-section-0-failure-trace`, STA-67) says a Runs-list submitter or admin can download the verifier log for the trial whose stored failure matches the run's error, or for the lone trial when the run has one, and offers no download when several trials disagree or the matching trial is hidden from the viewer.
It also says Retry agent never shows on a regrade, which runs no agent, and that its trial
page grades that answer again; the trial guide says a regrade that failed at any stage can
offer Regrade. Since the Harbor 0.28 pin (STA-378) the trial guide names every agent error that
gets no Retry agent: a time limit, a refusal, an agent version too old for the task, model
settings the provider rejects, and a judge CLI that failed its check or is out of date.
Since STA-902 (2026-12-13) the trial guide has a paragraph (`read-a-trial-no-trajectory`) saying a trial with no
retained trajectory shows No steps recorded, and that `empty_if_unavailable=true` on the artifact preview gives an
empty 204 instead of a 404 for the combined, root or step trajectory of a trial the caller may read, while other files,
a purged run, an unreadable trial and server errors answer as before (`prepared-display-reads.md`);
`test_docs_seed_content.py` checks the option, the step path and those unchanged answers.
The guide excludes team-harness trials and trials with saved members from this empty state.
It directs readers from Team summary to the agent buttons on the task and trial pages (STA-1738).
Since STA-1077 the trial guide's section table has a Team row. Two paragraphs explain that table:
`read-a-trial-team-seats` says when it shows and what each seat state means, and
`read-a-trial-team-seat-figures` says how each column is filled, which files an imported trial's
seats are read from, how importing the same files again fills them and counts the token totals again,
and why its seats' costs can then add up to more or less than the header's.
`test_docs_seed_content.py` holds the states to those of `TrialTeamMemberRead`. Since STA-1073
(2026-12-24) both also say how a task with several steps fills a seat's one row,
`read-a-trial-team-traces` names a step's trace path, and `read-a-trial-imported` says a
seat's trace may be in any step.
Since STA-1591 (2026-12-25) `read-a-trial-team-seat-figures` says a seat shows the level it ran at, else the planned
one, and both when they differ, and that an imported trial's plan is the roster of the version that ran. The Runs guide's `runs-list-reasoning` paragraph says what the Reasoning column shows and
when it reads `—`, and the benchmark guide's `benchmarks-open-a-benchmark-rows` says a team's row shows its seats' levels.
Since STA-1568 (2026-12-24) the trial guide's `read-a-trial-team-why` paragraph says what a team trial shows about
why it ended and a failed seat, and who sees each (its raw message list went with STA-1624 while `agent/hub/messages.json` stays in the run folder); `read-a-trial-no-trajectory` leaves team trials out.
Since 2026-12-24 the trial guide's `read-a-trial-grades-unread-p` paragraph says Grades shows a failed rewards read as an
error with Retry, and keeps a known grade when only a regrade or the grading details cannot be read.
Its `read-a-trial-traces-unread-p` paragraph says Traces shows a file list it cannot read as an error with Retry, and keeps one already shown.
Its `read-a-trial-run-end` paragraph (2026-12-25) says what stays on screen when a run ends while its Transcript is read,
where the workbench keeps a reader's place, when the saved steps replace the live ones, and that signing out or losing access removes them.
Since STA-1602 (2026-12-25) `read-a-trial-team-traces` also says `outputs=false` leaves the output files out of the list,
and since STA-1624 that `task_log=true` adds the log a task names.
The trial guide covers explicit seats under other harnesses in `read-a-trial-team-seats` and
`read-a-trial-team-traces`. The latter explains the lineup's net reward. The Runs and Analyze
guides distinguish private and public [team scoring](run-outcome-classification.md#team-scoring).
Since STA-1568 (2026-12-24) the trial guide's `read-a-trial-grades-void` paragraph says what a void trial's verifier
panel shows, who sees the recorded failure text and how a criterion with no id is listed.
Since 2026-12-18 the Runs guide's `runs-not-on-leaderboard` section is titled What reaches the leaderboard: it lists
the check behind each reason a trial can be left off, says pages show no notice and models show by their own name,
and the trial guide's `read-a-trial-not-on-leaderboard-p` paragraph about the removed notice is gone.
Since 2026-12-19 the benchmark guide's `benchmarks-open-a-benchmark-rows` paragraph says a run that named no
reasoning level shows the level its CLI's log states, else its route's stated default, and `default effort` only
when neither says; the trial guide's Grades row says a task graded by its own tests (a CTRF `ctrf.json`) lists each
test that ran as a criterion with its failure message, a skipped test left out and the task's reward kept as the
score (ADR-0067).
`test_run_setup_harness_options_table_follows_the_pinned_harnesses` checks that the Run setup
guide's harness options table lists each pinned harness's user-facing options. The test loads
Harbor's LiteLLM dependency during collection, then reads the installed declarations. At 0.28 the
table gained the kiro-cli and opencode-v2 rows and copilot-cli's, pi's and computer-1's new options.
The Retry and rerun guide says a Regrade's replacement limit also bounds
the Batch evidence read. A source whose read shows its agent failed is refused without
taking a slot, so the same press reads on to the next source. A Batch source outside that
limit stays unread when an earlier source is refused for another reason, with its runs
listed as over the replacement limit (a later Regrade reaches them once the runs ahead of
them no longer fill the limit), and a source graded from its trial still takes a slot that
refusal did not spend.
The guide's `retry-and-rerun-package` item explains why a newer version needs
a fresh package launch.
The Retry and rerun and Campaigns guides explain why a purged failure can
qualify for Use latest version without appearing in the campaign count.
The admin row of that roles table says only the owner runs on the owner's keys (the gateway's provider keys). No
checked-in guide may call them "platform keys" or "platform funding", or a variant such as "platform-funded";
`test_owner_keys_copy.py` fails on any of these in a guide's title or block text, styled runs read as one sentence (#1581).
It also reads each row of the roles table and fails unless the row of the role `Principal.is_owner` is true for (`admin`)
says "only the owner runs on the owner's keys" and no other row does, so deleting the clause, rewording it vaguely or
moving it to another row turns it red (#1952).
Run setup's Who pays section (issue #1658, second slice) is a cost table (model calls on the user's own
credential, on the owner's keys and on a self-hosted server, GCP Batch and Local Docker compute, plugin runs and
Task QA chats), a table of who pays for an attempt, and The owner's keys with the words each surface shows for
them. The owner's keys paragraph says a provider list taken from the gateway reflects
the models configured there. The attempt table follows `OUTCOME_PAYERS`, `PAYER_ROWS`, `PLATFORM_FAILURE_REASONS` and
`USER_PAID_REASONS` (`ge_core/metering/payer.py`): its platform-failure row names `artifact_collection_failed`
as the user's (STA-170), and Retry and rerun's paragraph on that reason says the same. The section links Billing for charges, balances and prepaid credit, and says only the owner reads compute amounts. Run setup's Harness
options section (under Agent, #2361) says the controls come from the pinned harness, that a gateway route offers only
reasoning effort when the model and harness share levels (ADR-0068). It explains how to choose an optional level for a self-hosted
agent or team seat and clear a level the server stopped listing. Its `Shared model settings` paragraph (`run-setup-team-model-settings`, `test_run_setup_explains_team_model_settings`) explains team setup's per-alias shared model and Studio load editor across seats and judge, kept open across seat and task switches, manual `Save settings` versus `Launch` competing-model refusal and alias refresh, non-Studio `Save sampling` gating, and `start.sh` exclusion. An own-key route uses the key's list
when the provider has no public one. The guide describes the public list's effort requirement for CLI
and API launches. Grok Build's `context window` takes a whole number of tokens and needs a picked model. Its table
lists each pinned harness's other user-facing options and values as `user_facing_launch_options` returns them at the pin;
`test_run_setup_harness_options_table_follows_the_pinned_harnesses` compares every row's names, values and defaults
with the pin, so a pin move that changes them fails until the table is edited.
Since 2026-11-28 the Agent paragraph says Muse Code lists the models `muse` offers and that the server refuses a
model the launching credential's list does not hold. The Credentials guide says a Muse sign-in lists with its file's
`providers.meta.api_key`. `test_guides_describe_muse_code_s_stored_model_list` checks both.
Since 2026-12-08 the Credentials guide says Harbor installs Muse Code at Meta's latest stable release and a launch
cannot pin it; until then it said Harbor ran Meta's installer.
Since 2026-12-24 the Credentials guide says which rate prices a run on a DeepSeek API key.
The Agent section also explains choosing or typing Version, the newest-release default, the catalog check, and the campaign join's pinned version.
When there are no live suggestions, it tells the reader to enter a cataloged release on the first card, select the same harness again after the release loads, and pin each comparison card before launch. `test_run_setup_explains_comparisons_without_live_releases` checks those instructions.
`test_run_setup_web_search_sentence_follows_the_pinned_harnesses` does the same for the sentence above it: most pinned
harnesses offer `disable web search`, with the values and default it states.
`test_run_setup_names_the_unrouted_saved_key_refusal` checks that the Agent paragraph gives Run's words for a key
still saved that no route reaches, when they show, and that a saved key no longer usable gives its own reason, and
`test_run_setup_says_another_releases_list_marks_nothing_not_offered` checks that a model missing from another
release's list is not marked “not offered” (PR 2700 follow-up); the first also checks that an unavailable harness gives
its own reason first, and `test_run_setup_says_which_gateway_picks_the_model_search_marks_not_offered` checks the
sentence on platform-gateway picks (PR 2707 r1). The Grading guide's Judged criteria section
(harbor-patches#105 pin) says the platform grades each rubric file on its own, so files that share a judge never share a
request. The platform verifier (`ge-rewardkit`, `ge_criteria/verifier.py`) runs each reward alone. In `individual` mode each
request shows every criterion of the file, the evidence, then the one to score. With a Claude judge, once that shared
opening reaches the model's minimum length for prompt caching, the provider serves it from its cache to every request after
the first; the guide says a shorter opening is sent in full with every request. The first request for each set of evidence
files goes out before the rest. In `batched` mode the judge returns the scores of criteria that share a score format as one list
(RewardKit's `_scores_as_array` in `judges.py`). Its Programmatic criteria section
(STA-82, STA-142) says an output that is a symbolic link, resolves outside the workspace, sits under `tests/reference` or is a
directory scores 0.0 in the `ge_criteria` checks in every grading mode. Judge evidence that is a link, climbs out of the workspace, sits under `tests/reference` or is neither a file nor a folder errors its reward. RewardKit's own file-reading built-in
checks such as `rk.file_exists` enforce the same four refusals on the agent path, `rk.file_not_exists` checks `lstat` so a dangling symlink counts as present and fails, and a rubric's own reference and schema files (such as `expected_path` and `rk.image_similarity` `path2`) still resolve
(`ge_criteria/_evidence.py`, `resolve_artifact` in `_sheets.py`, RewardKit `_evidence.py`). It also says (STA-83) that a database check on a data
file lets the rubric's SQL read only that file and write no file, and a query that reads another file or writes one errors with a permission error. The Plugins guide's Skill refinement section says Refine skills
launches only inside a Task QA chat, so Task QA's switch (Admins only until saved) comes before Skill refinement's
own (Everyone until saved). Its section "Workflow refinement and Eval creator" (`settings-plugins-refinement`, 2026-12-24) says whose pick a refinement's or an eval's job runs on, what it runs on with none, and what the Access setting starts and stops. The Linear key bullets (STA-1664, STA-1757) explain how to select or clear a key, which issues and comments a job can read, when a job can request an automated comment and how to check an uncertain delivery. Since STA-2068 (2027-01-01) its Linear tools bullet (`settings-plugins-refinement-linear-tools`) covers the hosted Linear tools setting, scoped to deployments that enable and enforce hosted Linear MCP (Off by default, workflow setting with lane override, master rounds use the workflow setting, owner's personal sandbox Linear MCP connection only, planner read plus issue create/update and comments, builder read-only, merge/automation/other tools blocked, eval builders excluded, `linear-read`/`linear-report` retained, and switching off stops subsequent calls). Since 2026-12-25 a paragraph under that page's plugins table (`settings-plugins-plugins-table-refinement`) says those two differ from the table. Run setup and Plugins say harness availability updates while open as credentials change; Run setup also names server changes. Since STA-1482 (2026-12-23) Run setup (`run-setup-agent-grok-sign-in`) says that Grok Build takes an xAI sign-in or CLI API proxy before saved OpenRouter keys, and when a key is used instead. Since 2026-12-24 it also says what a card starts on by itself (`run-setup-agent-defaults`): a marked default or the only one that fits, a pick asked for otherwise, never the owner's key. Since STA-866 (2026-12-12) the Plugins guide's Pick your own section has a paragraph (`settings-plugins-pick-your-own-lists`) saying the picker lists the saved key's models on open and another key's when its route is chosen, searches the OpenRouter catalog only on typing, Free only or Show more, keeps an unusable route disabled with its reason, checks a saved model past the held page at in-app plugin run time and refuses the run if the credential no longer lists it, while external plugin cards confirm it on the page, offers Show more again after a failed search, and says a switched-to key's model list has not loaded. Since STA-872 (2026-12-13) it says the card holds the whole list of each key the saved picks name, so those models show with no further read and a model the key lists but cannot serve now is refused from the start, and that a key whose card holds only the first page of a longer list, or none, is listed on open. It also says a first page proves no model missing, so the saved pick is neither marked “not offered” nor holds up Save until the whole list is read, and that the card says when that list cannot be read; the Run setup guide says the same of Run. Since STA-1357 (2026-12-22) the guide named one drop-down for the credential and model, with reasoning effort beside it, in Pick your own, the Code Review card steps and the list-reading paragraph; since STA-1497 (2026-12-23) the first two have the CLI chosen in the Harness box before it, and Pick your own says Save waits until that harness has loaded; since STA-1770 (2026-12-28) Pick your own and the Code Review card steps name Credential / route separately before the Model drop-down (with reasoning effort beside Model), the opening paragraph says Credential / route names a removed sign-in or key followed by removed (updating STA-1464), and the list-reading paragraph notes that Free only appears when the chosen route lists a free model or uses live OpenRouter search. Since STA-1471 (2026-12-23) its harness-offer paragraph (`settings-plugins-plugins-offered`) says Grok Build and Antigravity CLI take no API key for a plugin, an OpenRouter one included. The Plugins guide's outside-the-app list names the Open Code Review traces artifact, its 14 days and the credential words `keep_traces.py` matches (2026-11-19), and says a file is left out when a credential still shows once marks are removed, JSON escapes read first, and `test_docs_seed_content.py` holds the name, days and words equal to the workflow's upload and the script's. The Plugins guide's Alert triage paragraph says a ready report is kept only when the pull request is open, not a draft, its merge state is CLEAN, no review thread is unresolved, and no check is pending or failed. Since 2026-12-05 (STA-446) a second Alert triage paragraph (`settings-plugins-alert-triage-refused`) says the plugin posts once to its Slack channel when it cannot start runs, naming the credential, its roles and why it cannot be used (revoked, including a key its provider rejected, expired, or owned by an inactive account) but never the key, or the role whose credential was deleted; that held alerts start with the next alert mail after the fix; and that it posts again for a different reason, or for the same one after a new alert has started a run. The Credentials guide's lead links Who pays instead of saying compute is metered,
and its model-list section explains that a key awaiting its first check stays pending
if a different key was refused. It distinguishes shared CLI-kind lists from each
Anthropic, CheaperInference, DeepSeek, Google, Gradiated, OpenAI and OpenRouter API key's stored
provider list, which page reads do not fetch live. Since STA-1500 (2026-12-24) it says a model whose
entry in the provider's list cannot be read is left out while the rest still show. It explains that OpenRouter's
account list is separate from the public list, refreshes on service startup,
and launch checks the actual current price. Its catalog refresh description says the public list serves all pickers,
while each gateway list serves pickers using that gateway. Its `settings-credentials-expiry-stops-conversations` paragraph says a
conversation on a key or sign-in that is never refreshed stops when its expiry passes, and a Codex or
Grok sign-in sets no such stop (`task-qa.md`). The Self-hosted servers section says
server status updates automatically and a connected relay may read "seen recently".
Its `settings-credentials-self-hosted-servers-kept` paragraph says the server list stays through
a live reconnect or a failed read, and that an account switch or withdrawn live access
clears it; a refused read is no longer named, as the route never sends one (2026-12-03, STA-331).
Its Sign Codex in for the platform section
(2026-11-26) gives the steps for the dedicated login ADR-0008 requires. They use a separate
`CODEX_HOME` with `cli_auth_credentials_store="file"`, so Codex writes `auth.json` where it would
otherwise use the system keychain, and add `--device-auth` and `scp` for a machine reached over SSH.
Each step creates that home with `mkdir -p` first, because Codex refuses to start when a set
`CODEX_HOME` does not exist. The SSH steps put the remote commands and the `scp` in separate code
blocks, because Copy drops a block's comment lines and joins its commands into one paste.
The steps for signing in again start by deleting a folder left from the last sign-in, because
`mkdir -p -m 700` leaves an existing folder's mode and `auth.json` as they were. Those steps, in the
browser and SSH sections alike, end in Edit on the saved credential, because adding the new file
instead saves a second copy, and Edit on the first one is then refused as a duplicate
(`test_credentials_guide_replaces_a_codex_sign_in_with_edit`). A paragraph after
the sign-in table says macOS and most Linux file pickers hide dot folders such as
`~/.codex-platform` and `~/.grok`, and names the keys that
open one (Cmd+Shift+G or Cmd+Shift+. on macOS, Ctrl+H in most Linux pickers).
Its sign-in table names that file for Codex and a separate grok login for Grok, and
`test_docs_seed_content.py` holds each row to the home the guide's code signs that CLI in under
(`CODEX_HOME="$HOME/<dir>" codex`, spaces or tabs between, on one line): the row must name `~/<dir>/auth.json`, and a home whose line runs no `codex` command fails. `codex` counts when whitespace, a shell metacharacter (`|&;()<>`) or the line's end follows it, so `codex<&0` passes and `codex-login` fails. A home set any other way, such as unquoted `CODEX_HOME=~/.codex-other`, fails too, so no home skips these checks. Its Studio section explains that an interrupted
load is shown after its reservation expires and that the owner or a queued run can start a new load.
The CLI guide gives separate `uv tool install --upgrade` and `pip install --upgrade` commands for
`standardenvs` and names no version, since every merge to the CLI publishes one (ADR-0030, STA-1488). Its live workflow tracing section says it needs 0.2.4 or later, the first
release whose `se workflow connect` takes a name. 0.2.5 has been on PyPI since 2026-12-26 UTC. 0.2.4 has been on PyPI since 2026-12-25; 0.2.2 reached TestPyPI only.
Set up also covers the Python floor in `cli/pyproject.toml` and
the checkout option for the pinned Harbor fork (STA-790).
It links to the public CLI reference at `https://standardenvs.com/docs/cli` (STA-855).
The CLI guide's and Task format guide's opening paragraphs say a task also runs under stock `harbor run` unless it
relies on a change the platform has made to Harbor (2026-12-11; `test_docs_seed_content.py` checks both).
The CLI and Validate and push guides cover `se task fork` (STA-783), including exact
source versions, the vacant checkout path, a refused fork's printed reason, recovery
after an acknowledged or uncertain write or a refused download, and keeping the
assigned identity when pushing private edits.
The Run setup guide describes admin refresh of a harness release card, the startup sync and the single refresh on an admitted unknown pick. It also describes when a launch through a saved API key uses a
stored OpenRouter price and when it refreshes the list before refusing. Tasks in
one launch share the list for each key and still check that key for each task.
The Workbench guide's Harbor checks AI judge paragraph says only a press on the presser's own pick may name a judge key or judge settings, as `harbor_checks.enqueue_harbor_checks` refuses another admin's (SEC-1808, 2026-11-21).
Its Runs paragraph (`workbench-runs-p`) says the list contains the full visible history across task versions, newest first and labelled by version. It covers bundled runs for readable versions with no platform runs. The header count, mean duration and total cost cover the combined history. Analysis actions load as the reader scrolls, and **Try again** reloads a failed history (STA-114, 2026-12-02). It tells readers to open Outputs for retained files. It reserves the run folder for the trial's submitter and eligible admins, with private skill evidence reserved for the submitter, and describes when a regraded trial can show the agent phase folder (STA-876, 2026-12-13).
<!-- Review finding declined (PR 3053 r6): dated, ticket-cited notes are this note's convention
on main; the "timeless language" line is a plugin checklist, not a repo rule. -->
The Task format guide's `[environment] network_mode` row says an allowlisted agent reaches its model and sign-in hosts when `run_hosts` knows them and gets none added otherwise; the source-build refusal for unknown hosts follows the runner's settings in every network mode, so the row leaves it out, and that Antigravity CLI's `www.googleapis.com` is Google's shared API origin, so such a run can reach Cloud Storage's API (2026-11-25); `test_docs_seed_content.py` holds it to each host in that harness row's `added_inference`. Its `[environment] gpus, gpu_types` row lists each GPU type in `gpus.GPU_OFFERINGS` with the counts that type sells, the zone rule for A100 and A100-80GB, that the VM is sized from the run's CPU machine type and never from the task's `cpus` or `memory_mb`, each A100 type's vCPUs and GiB per GPU, the vCPU total of any A2 type with fewer than 12 per GPU (the 16-GPU `a2-megagpu-16g`, 96), and that a task naming none gets `DEFAULT_GPU_TYPES` (T4, then L4) and never an A100 (2026-11-26). The `[environment] cpus, memory_mb, storage_mb` row says `cpus` and `memory_mb` size no GPU phase's VM; `storage_mb` still adds to every phase's boot disk (`shape.boot_disk_gb`). `test_docs_seed_content.py` holds the types, counts, default order, A100 sizes and that vCPU total to the registry, and the sizing words to what `placement.phase_shapes` and the runner's `phase_need` do.
Its `[environment] cpus, memory_mb, storage_mb` row tells a task author to give every Compose service other than `main` a CPU and a memory limit on GCP Batch, and says a missing one adds nothing but, when the launch names no type, gives the agent's VM at least the default machine type's vCPUs (STA-1561, 2026-12-24).
Its `[metadata.ge] host_kernel_min` row documents the strict `"MAJOR.MINOR"` floor (`"6.12"`), GCP Batch selection of the lowest configured kernel image `>=` that floor overriding any dataset boot image, syntax-only validation at publish (malformed values fail import), and admission/launch refusals when malformed or unmet.
`test_docs_seed_content.py` checks these against code: the cost rows against `LANES`' `meters_compute`, each
payer row of the attempt table, the quoted refusals (`OWNER_KEYS_SPEND_REFUSAL`, `OWNERS_JUDGE_REASON`, the roster
reason and `NO_OWN_CREDENTIAL`), the Python
floor, the words "checkout" and "clone" and the commands `uv sync` and `uv run se doctor` in the CLI's Set up (`se`
and its alias `ge` are scripts in `cli/pyproject.toml` whose targets must each resolve to the fast dispatcher,
with `doctor` a command of the app it loads), and both switch defaults against `plugin_launch`.
The Upload requirements guide (`upload-requirements`, `position` 7 under `tasks`, STA-1574) lists what a task folder must hold,
where each item goes and which check finds it, in four tables: every task, a task with services, a team, and a team that works
in Rex. It says which files `se push` leaves out without a message (`_push.publishable_files`), that an archive in the task
uploads only when `--allow` names it (`upload_secrets.NESTED_NOT_SCANNED`), which faults only a launch shows
(`source_approval.approved_source_images`, `team_submission._read_lineups`) and which rows are not proven. It says that
getting a task ready changes only where things are, and that what an author's own launcher does during a run needs a service
or a member. A change to one of those checks, or a proof of such a row, updates it. The Task format and Validate and push guides link to it.
`validate-and-push` states what stops `se push` (a structure failure or a flagged credential stops
it; a missing `[ge]` profile or canary only prints a note), how `--allow` globs clear a checked file,
and that `--repo` says after the upload whether that GitHub repository is connected, even when a `--trust` receipt is then refused, and which URLs it takes (`repo-sources.md`);
the `cli` guide's options table lists `--repo` beside `--trust` and `--allow`.
The Import from GitHub guide shows how to publish a committed launcher
package. It lists the files excluded on push, the local override mapping,
the scan and trust options and the layout restored by pull. Its section
"Run a package's own start.sh" (STA-1585) starts with which versions run theirs and who may
launch them (`task_launcher`, which the Task format guide's Launcher section sets out), which
names the page asks for, that the team's proxy is the saved one, what a saved login or a plain value fills, what a
private proxy's key opens, which logins are not listed, where the `.env` goes, the machine the run gets,
who grades the run and when the script does (`start_sh_grading`, STA-1597), what is kept
and what a regrade does. "Pick its agents and judge" follows: what the seats'
picks change in the run's `task.toml`, the `cli` name a script finds there, when an agent needs an effort and the launch
waits for it, the names a picked login and judge are written
under, which this guide alone lists, the declared names and reachable HTTPS origin
needed for a saved gateway API key, when the judge picker is an ordinary run's (`siteCanGrade`),
what the trial page shows of the judge and what Retry
grading takes from it, and what is not offered. "What a team's script reads and
leaves" (STA-1590) lists the files the page reads of such a run, which are those of any team run, and
what it shows without the optional ones. A change to what `parse_team_evidence` reads updates it, and
`test_docs_seed_content.py` runs its example files through that reader. The `start_sh` request of
`POST /jobs` has its own heading: who may send it, where it runs, what `args` and `env`
hold, what may stand beside it, and that a regrade of a run its script graded checks the task's images first and what its 409
names (`approved_source_images`, STA-1597). A change to that check, `start_sh_grading`, `read_start_env`, `login_parts`,
`start_env_text`, `StartShLaunchRequest`, the checks beside it, `_start_sh_machine`,
`start_sh_picks`, `agent_login_env`, `judge_login_env`, `start_sh_judge_env`,
`start_sh_judge_login` or the page's
`lib/start-sh-picks.ts` updates it, and `test_docs_seed_content.py` validates its example.
The same guide explains the benchmark API's version-keyed package selection, the
shared sandbox and grading requirements, and one job per task and round.
The Upload requirements guide links to it and says that an ordinary run does not start such a script. The Credentials guide
names a private proxy's key for such a run beside an ordinary run's. The Hub guide's Drafts section says when such a run counts as
the authored run a submission needs, so a change to `services/authored_runs.py` updates it.

Every other guide that shows a `$ se` command (Validate and push, API keys, Harnesses, Grading, Import from GitHub)
links the CLI guide's Set up before its first one and says `se` installs from PyPI; the version pin lives only in the
CLI guide's two install commands, and `test_docs_seed_content.py` checks the link for every guide (a block before the
first command that links `/docs/cli` and says Set up), so a new one that runs `se` needs the link. The CLI guide's Set
up also says those bare `se` commands are `uv run se` from the checkout, or `se` once its `.venv` is activated (issue #1658).
The Set up a workflow guide's Trace your first run section points a reader at the three ways to follow a run (`se trace
live` for gateway calls, `se trace trial` for one hosted trial, `se traces push` for saved uploads), and the CLI guide
links it. The Agent Control Plane guide says the released app lets only the platform owner launch a sandbox, that a
GitHub trigger takes a pull request opened, a comment, an issue labeled and a push, and that a schedule run missed while
its timer was down still starts within 10 minutes.
Dataset imports also explains when a registered import reuses an earlier release,
which imports require full validation and which checks can refuse publication.
It distinguishes a run ID used for recovery from the dataset ID used at launch.
Replay confirms that repeating the import returns the same publication.

The Task format guide's Live log section says how a task names the log its runs show live, that a trajectory named there
stays the agent's transcript, how a line is read, when the live view stops and what it leaves out
([ADR-0097](../adrs/adr-0097-a-task-names-its-live-log.md));
`test_docs_seed_content.py` holds its example and its size to the live reader. The Workbench guide's Live log section
says what the tab does, that the log loads only while the tab is open, that the text and the place stay when the run
ends, that the tab is then named Combined log and shows the stored file, how a log over 4 MiB opens, what the tab does
when that file cannot be read, when a regrade has the tab, and that Cancel stands beside it.
The Read a trial guide's What a team run shows section says, in one table, what a team run shows while it is live and
after it has ended, and which file each part comes from (STA-1624).
Its Runs section says how Transcript shows a team run: one button for each agent, the order of the buttons, and when a transcript loads (STA-1588).

The Task format guide's Separate verifier approval section explains when Docker and
GCP Batch require approval and how to run a draft without privileged verifier settings.

Credentials covers CLI proxy setup, refresh and direct backend calls. Plugins
distinguishes reviewer order authentication from the CLI client key. Benchmarks,
Custom benchmarks, Hub and Run setup walk through the agent, its
reasoning level and the independent CLI judge selection.

The API keys guide's Call models section (`settings-api-keys-call-models`) gives the gateway
address, header, model and level, one `curl` per protocol and each refusal. Its examples name
`https://gateway.standardenvs.com`, and one note before the first example says an installation with
its own gateway uses the address its Credentials lines show. `test_call_models_guide.py` checks
each protocol's `export` lines against what `saved_key_route` yields and its `curl` route, each in
that protocol's own block, that each `curl` keeps its protocol's headers (the Anthropic one sends
`ANTHROPIC_VERSION`) and body fields, each refusal's table row (status and message) against the
status the gateway source sends it with, the row for LiteLLM's own 401 `Key is blocked`, that the host note and the rule that an OpenRouter model id
starts with its vendor (said once) come before the first example, that the no-lines paragraph covers
an installation without a gateway and directs readers with an invalid gateway port to the site operator,
and that the section keeps calls as records only while recording
is on. LiteLLM sends that 401 for an SE key minted blocked (2026-11-21), and no gateway source
sends it, so only its row is checked. Its example for a decisions model (`settings-api-keys-call-models-curl-decisions`,
2026-12-22) is held to the route and the body fields the taxonomy classifier sends. Its "Prompt caching on Claude calls" part (`settings-api-keys-call-models-cache`,
2026-11-20) lists the conditions `fill_end_marker` applies; no test holds that text to the
hook. The Credentials lines open the section
through the `ui.openGuide` action.
Its Your keys section describes the Runs button for active keys, session grouping,
no-session single-call rows, owner-only live totals, paging, unknown or partial
usage, the unavailable state without a live connection (STA-509), and opening a run
to list its recorded call metadata in order with live updates and cursor paging (STA-510).
Its Call records section describes the Settings Delete saved call records action, confirmation, live
pending/completion status and request errors. The registered `settings-api-keys-call-records-deletion`
target follows and reveals that passage. The section also describes the account-scoped API, account deletion,
the seven-day restoration window after storage deletion, and the 30-day automatic retention period,
and names failed-call code, class and message fields plus the callback's exact provider-key replacement
limits: only literal matches of provider-key strings at least eight characters are replaced, so escaped,
shorter or non-string keys and other credentials can remain. The API keys page opens the guide from its top
with `?docs=settings-api-keys`
(`guideHref` in `web/src/lib/guide-links.ts`).
A guide's image or video block may name a file checked in as `docs_seed/media/<sha256>.<ext>`.
Import and update store that file in the CAS and record its `DocImage` row before validating, so
the guide validates on any installation; media with neither a row nor a checked-in file is
refused with its digest. The Benchmarks guide's Start a campaign section carries the How It Starts
video this way, right after its first paragraph. `test_docs_seed_guides.py` imports, updates and
publishes stand-in guides over rows a fake session stores, and `test_docs_seed_content.py` checks the
checked-in guide files. Neither test fetches a media file from the image or video route.
An operator can import missing guides as private drafts; import never publishes or
replaces an existing page, and a target key an existing guide still holds stays with that
guide, so a new draft can arrive without it. **Update from repo** (`POST /docs/seed/update`, operators only) is
the path that does. It creates missing guides, appends a new draft revision where a file differs,
writes nothing for an unchanged guide, and moves target keys between guides in either manifest
order, releasing a key held by a page outside the files. **Update and publish** also publishes
those guides in the same transaction, so one invalid guide changes nothing. Both routes also
read the guides in the folders the app was built with (`create_app(guide_folders=...)`,
[ADR-0062](../adrs/adr-0062-public-core-private-hosted-boundary.md)): `load_seed_guides` puts a
folder's guide in the place of a checked-in one with the same slug, adds its other guides at the
end, and leaves each help key with the folder's guide that names it. A parent must still come
before its child in that order. A folder carries no media of its own, so its guides may only name
files in `docs_seed/media`. Earlier drafts stay in History. Import and both update actions retire
no guide whose file was removed. An
installation that imported such a guide keeps its page, published if it was, and no docs route
unpublishes or deletes a page. The Registry guide's file was removed on 2026-11-13 with the
Registry page (#1791), so an installation that imported that guide still has its page.
The Skill2Env guide's file (`skill2env`) was removed on 2026-11-21 with the Skill2Env tile, and the
Tasks guide lost its Skill2Env row, section and `tasks-skill2env` target. An installation that
published the Skill2Env guide keeps that page until an operator edits it.
When importing onto an installation that still holds a
legacy starter guide (`tasks-and-harnesses`, `starting-runs`, `results`, `benchmarks`,
or `task-qa`) whose targets moved to a separate starter guide (`tasks`, `harnesses`,
`runs`, `run-setup`, `review`, `campaigns`, or `benchmarks`), import retires the split target bindings from the
legacy guide's draft revision so the new drafts receive their route bindings. Publishing
any guide takes the keys it holds off other pages' published revisions, so a key that moved
in the drafts cannot leave its new owner unpublishable.
Historical published slugs retain their page identity
and remain valid parent references. If all guides already exist, import opens a
matching private editor by stable ID.
Concurrent imports serialize before checking which guides exist. Campaign and human
review context links target their corresponding guide headings. If the new-page form has
entered fields, an operator confirms before importing; while a request is pending,
leaving the form prevents its completion from redirecting back into the editor.
Created and imported drafts retain the originating workspace and selected passage
through the editor return link.

The Hub guide (`tasks`, `docs_seed/tasks.json`) also describes pre-activation Loop settings staging, standalone `/settings`, workflow and lane `Settings` links and lane `Grouping` choices (`Group`, `Group after review`, or `Separate`) while refinement is off, and explicit `Send saved settings` handoff with `staged_left` Clear actions once refinement is on (STA-1777).

Its Live workflow runs section explains how to follow an agent's sessions and check how many sessions have a price (STA-1935).

Its My benchmarks section describes live list updates, the explicit share rule for Shared with me and Retry for a failed list read (STA-1922).

Its round eval form section describes the MAC team editor, including the linked
folder picker, member routing, time limits, per-row problems and command preview
(STA-1887). See [ADR-0128](../adrs/adr-0128-hosted-eval-team-drafts.md).

The CLI, Repositories and Custom benchmarks guides cover historical job
discovery, duplicate handling, version labels and the private trial links.

The Agent Control Plane guide (`sandboxes`, `docs_seed/sandboxes.json`, position 10)
covers what a sandbox is, its sizes, the `se sandbox` check, create, run, attach,
inspect, ls, ttl, stop, resume, cp, rm, ssh, exec, files, secret, setup, mcp, schedule,
build and push commands, registry credentials, carrying a file in (`--carry-in FILE`),
the network and privileged
options, the `on_timeout` choice and
expiry and save behavior, the site's launch form, browser terminal, Triggers, the Schedules
view and its CLI commands, Setups and builds, and lost-machine row, as the CLI, the
sandbox routes and the pages do today. The local Linux Docker section covers GitHub
access for one repository with `se github docker` and `se github pr create`,
including the connected-repository `--source` option. The guide also names
`--github-app-source` and `--github-app-scope` on `se sandbox create` and `run`.
Network maps the web choices to CLI and manifest values and covers setup revision
hosts, web exceptions and blocked-host reports. Troubleshooting explains the
10-minute outage fallback for web approvals and stand-in keys and when it
ends early. Secrets explains Credential hosts.
The Triggers section covers Command triggers (five-field form with Sandbox command and Saved prompt, Play cards with Extra text for this run, literal first
message, branch refresh and build-before-launch, status and history states, and the
`on_timeout = "stop"` exception) alongside Webhook (labeled "Only for these event
names"), Linear and GitHub event triggers.
The schedule commands explain how to clear a network override on the web. The expiry
choices include 48 hours, Extend offers `+48 h`, and the Sandboxes table section
documents the `Total cost` and `Time left` columns and the `Columns` toggle (`Name`
stays visible).
The browser terminal section calls the first tab Main. Its live tracing section covers
setup workflows, project and environment routing, run links and the host image dependency.
It says that the data a sandbox sends is charged
and where the price of a GiB is shown. It names no price, machine type, region, private
repository or ticket. It also covers the MCP tab, sandbox ports and setup editing. Since STA-2068 (2027-01-01) its MCP connections section (`sandboxes-mcp-refinement-linear`) also notes when a deployment that enables and enforces hosted Linear MCP reuses the owner's personal Linear MCP connection for Workflow refinement and how the connection's saved tool selection narrows access further.
Its SSH and Ports sections explain Connect's ordered setup, the ID-based SSH address,
and named reported ports alongside the custom forwarding input.
Import adds it as a private draft (`import_guides` in
services/api/src/ge_api/services/docs_seed.py).

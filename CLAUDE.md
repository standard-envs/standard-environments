# general-environments

One sentence per rule. Reasons and history belong in tickets and PRs.

## Code

1. Match the surrounding code's naming, idiom and comment density.
2. Every function, method and class gets a docstring (the limit caps length, never a reason to skip one), and no comment or docstring body runs over 2 lines, except a note of up to 4 lines where a review finding was shown invalid, saying why the code stands.
3. State a fact once: add a row to the existing registry instead of another special case.
4. If the next provider, CLI or grader would need a code edit, derive it from data the system already carries.
5. Default to the narrowest, backwards-compatible value.
6. Harbor owns execution and grading; we own the marketplace, calibration, catalog and authoring.
7. Run `uv run ruff format .` before committing, and keep ruff, mypy, `tsc` and eslint clean on what you touched.
8. Keep parity: what a change does for one lane, route, harness, model kind or page it does for every one of that kind in the same PR, and a case left out is named in the PR body with its reason, never left as a known gap nobody stated.
9. No band-aids: fix a rule where it lives so every task, lane, harness and provider gets it, never by reshaping one task, caller or dataset around it, and a fix only the case at hand can use is not done.
10. Polling is forbidden in every layer, including timers, timed waits and hidden dependency behavior that repeatedly read unchanged state; a page, job, run or row waits for an event, and the only recurring state-recovery timer is one bounded batched reconcile per application deployment, shared across its jobs and rows.
11. Failure-only backoff, lease and activity keepalives, one-shot deadlines and expiry, batching after an event, and resource sampling needed for safety are waits rather than polling when they do not repeatedly read unchanged application state; Zero sets no authorization timer of its own, leaving zero-cache's built-in 300 s token check, and no timer retries an Analyze-board rebuild, which only the marking write asks for, its process retries on failure, and each process's start pass recovers (`okf/architectures/live-events.md`).
12. Never add a cap (a limit on size, count, length or rate) unless a measured or actually experienced incident needs it, named with its date beside the constant; a cap with no such record is removed, never built around.
13. No API or worker process holds application data in memory across requests: it reads the stored row that owns the data, and a change reaches it as an event, because a value held in memory is as wrong as a REST read where an event exists.
14. Add no new gate, check, refusal or fail-closed step to a build, push, deploy, merge or run unless the principal asked for it, and answer a review finding that asks for one with this rule instead of building it (2026-12-05: a deploy-time image digest check was built from a review finding).
15. Before changing a function, find every caller, including indirect calls through wrappers and callbacks, and check which inputs, return values, exceptions and side effects each relies on.
16. After each change, including a review fix, verify every caller’s results, exceptions and side effects, trace what gets saved or shown to users, and check the function’s assumptions about its dependencies.

## UI

1. Actions, status and notices each get their own color, so none of them blends into the text around it.
2. No page a visitor or user sees carries a note, caption, caveat or comment about its figures unless the principal asked for that text.
3. Read `DESIGN.md` before any page work and put every tile in the shared `TileGrid` (`web/src/components/ui/tile-grid.tsx`).
4. Before page work run `impeccable context` when the skill is installed, follow `DESIGN.md` where the two differ, and run `impeccable detect --changed` before the push, fixing each finding or naming in the PR body why it stays.

## In-app docs

1. Every user-facing feature or enhancement adds or updates its section in the in-app guides (`services/api/src/ge_api/docs_seed/`) in the same PR, saying what it does and how to use it, and listing every check, rule or option it applies, and updates `landing/src/lib/llms.ts` (or `landing/src/pages/llms.txt.ts` for input loading or response behavior, and `services/api/src/ge_api/docs_public.json` when guide visibility or metadata changes) when the change alters what `/llms.txt` says.

## Tests

1. Before pushing, run only tests and checks for changed files and directly affected behavior; touching one API, worker or web file does not authorize its entire owning suite or the whole gate.
2. Every fix has a test that fails before it and passes after it.
3. Fixtures match the shape production writes.
4. Never weaken an assertion to go green.
5. No test uses a database: STA-107 removed the database fixtures, so a test mocks the session instead of creating a `ge_test_*` database.
6. Before blaming a change for a red test, re-run it alone on `main`.
7. Run each test suite and gate on one lane per 25 test files, up to four and only from free slots, at most ten lanes at a time, as [pre-push reviews](okf/runbooks/pre-push-reviews.md) describes.
8. Never write a tautological test, one that still passes when the code under test is broken (it asserts only that a mock returned what it was given, or compares against a value the code itself computed); if you cannot write one that catches a real break, write none and hand the test to a Haiku subagent (an exception to Agents rule 1; a Codex session hands it to no one and names the missing test in the PR body) that follows the `test-driven-development` skill and checks its work with `test-guard`.
9. Every new test runs in under a second: unit-test the function with mocks, never build real database rows, boards or API flows where a mock exercises the same behavior, and an existing test file averaging over five seconds a test is deleted, not sped up, with its behavior rewritten later under this rule, and this rule wins over any skill that prefers real code to mocks, including rule 8's `test-driven-development` (STA-107).
10. For shared functions, cover each distinct calling pattern and include a regression case for behavior that must stay unchanged.

## Evidence

1. Never claim done without the real command output.
2. Use `set -o pipefail` whenever output is piped through `tail`, `head` or `grep`.
3. Never fake a result: a step you cannot run is reported as skipped.
4. Before implementing a performance fix, reproduce the reported flow and record repeated baseline timings, dataset, environment and cold/warm cache state, trace the measured delay to its owning layer, and define a measurable acceptance target.
5. Before expanding an optimization across pages or infrastructure, use the smallest isolated experiment to demonstrate that the proposed mechanism improves the measured bottleneck while preserving results and authorization.
6. Before declaring a performance fix verified, compare the same flow under equivalent conditions against the baseline, check data parity and live-update behavior where applicable, and report missing evidence as unverified rather than substituting passing tests or review approval.

## Dependencies and migrations

1. Pin every dependency with `==`.
2. Every new or updated package must be at least 7 days old when resolved, except a security fix with its advisory recorded and an exact version or fixed release cutoff, which needs no wait or approval when the project's own release pipeline published it, Aikido has not flagged it, and the tests and image builds that use it pass; the Harbor fork's commit pin is outside this age rule, as recorded beside the pin in `packages/ge-core/pyproject.toml`.
3. Keep exactly one Alembic head per repository.
4. No runtime, image or library pin is older than the main project's own version of it: every Node pin is `.nvmrc`'s release, held by `cli/tests/test_aikido_dependency_floors.py`.

## Database

1. The shared application database is Cloud SQL, named by `GE_API_DATABASE_URL` in the root `.env` with no default; isolated local development (ADR-0011) may instead name its own `ge_test_dev_<user>` from `mise run dev:db`.
2. The local Postgres on `5432` is for `ge_test*` databases only: test databases and each developer's isolated `ge_test_dev_<user>`.
3. Everything the app needs to start lives in this repo: settings in `.env` (no value names `/tmp`), connections made inside the app (Cloud SQL through `GE_API_CLOUD_SQL_INSTANCE`, never a side proxy), and nothing it needs under `/tmp` or `~/.cache`; throwaway test temp (the gate's TMPDIR, pytest trees, downloads) goes to `~/.cache/<slug>/`, never the repo.

## Storage

1. Hash-named files (task bundles, phase trees, runner wheels) go to the shared CAS bucket; nothing new writes to the GCP Batch bucket's `sha256/`.
2. The GCP Batch bucket's `jobs/` is the only cloud copy of each run's manifests, done markers and live transcripts: outside the app's admin-confirmed per-run purge (`run_purge`), never delete, move or lifecycle it without the principal's yes.
3. A change to where run files are written or read updates "Where run files live" in `okf/architectures/run-submission.md` in the same PR.

## Production

1. Macs are for local development and recovery files only; no production process, service, credential refresh or deployment automation may depend on a Mac staying online.
2. The control plane only launches and watches a lane: Harbor runs on a machine the lane starts, that machine ships each phase's files to GCS, and no lane runs or stores a trial on the control-plane host (`okf/architectures/lane-contract.md`).

## OKF

1. Every PR updates the OKF notes its diff touches, and the text must say what actually changed.
2. Do not cheat the OKF checks: stamping a note as re-verified without reading it against the code is a false attestation; record each stamp with `uv run ge-okf attest` in your PR's own file under `okf/attestations/` (never in a note's `verified:`), and use `--dependency-only`, saying what was searched and what was not read, for a note the impact check names only because something it depends on changed.
3. A rule that hides, refuses or relabels a result a user expects to see is stated in the note for the page or API that enforces it, naming the lanes it affects.
4. Before starting any coding project you are to read the OKF documentation that pertains to your area of the code.

## ADR 
1. For every new feature planned an ADR is required.  This will be flagged in CI if it does not exist.
2. When architecture changes, change the ADR.

## Plans

1. A plan is written to `.notes/plans/` by absolute path and posted to its Linear issue (in the description, or in a Linear document linked from it), where the principal comments, and each comment is applied to that Linear copy and the file together.
2. Start from what already runs: the first design offered is the smallest change to existing code and infrastructure, and a new component (proxy, service, platform, sidecar) is proposed only with the reason the existing pieces cannot do the job.
3. Every piece of work keeps one logbook, a Linear document linked from its issue (a session that cannot reach Linear writes `.notes/logbooks/<work>.md`), updated as the work happens and written like a tutorial someone could rebuild the work from: each step and its command, what was tried, what failed, why, and what fixed it, with secret values never written down.
4. An architecture decision the principal agrees to becomes an ADR in `okf/adrs/` in the same session, linking the Linear document or issue where it was agreed, and a decision that changes an existing ADR updates it or replaces it with `supersedes:` set, so no agreed decision is kept only in chat or Linear.

## Git and pull requests

1. Do all task work in a dedicated git worktree and branch, keep the root checkout on `main`, and never edit or commit task changes in the root checkout; create a worktree only under this repo's `.worktrees/` (Claude Code and Codex keep their own managed worktree folders), never in `~/Projects` or any other directory, which `scripts/hooks/worktree_guard.py` refuses.
2. Fast-forward the root `main` to `origin/main` before creating a worktree or reporting status.
3. One purpose per PR, about a thousand hand-written lines, with a one-line reason in the body when larger.
4. Claude Code sessions always enter `/compound-engineering:ce-babysit-pr` for every opened non-draft PR, Markdown-only PRs included, with no exceptions; Codex sessions follow the monitoring and manual fallback rules in the Codex workflow below unless the principal requests babysitting.
5. Run `/compound-engineering:ce-noslop` on the comments, docstrings and docs a change adds, not on PR bodies.
6. Before the first push of a branch that changes anything but Markdown, an independent headless session reviews it once using Codex for Codex sessions and Claude Code for Claude Code sessions, and its findings are fixed under rule 8 without another pass; the pre-push hook refuses such a first push that contains no reviewed commit and asks no review of a Markdown-only branch.
   Codex sessions run this command as a background process with an output watcher:
   ```
   uv run python scripts/review_receipt.py codex --model gpt-6-luna --effort xhigh --instructions "Apply the Codex review workflow in CLAUDE.md: read the installed PR Review Toolkit agent instructions relevant to this diff, report the plugin paths read, and do not spawn agents or run another review."
   ```
   This launches `codex exec review` against the merge base with `origin/main`, retains native JSONL events in `.review/`, and records the explicit model, reasoning effort, reviewed head/base, exit status and transcript hash in its Codex receipt; only a completed turn with a review message on an unchanged clean tree gets a receipt.
   Claude Code sessions run this command as a background process with an output watcher:
   ```
   test -z "$(git status --porcelain)" && mkdir -p .review && claude -p "/review high" --model claude-sonnet-5-5 --disallowedTools Agent --setting-sources project --strict-mcp-config --dangerously-skip-permissions --output-format json --verbose --no-session-persistence < /dev/null > .review/$(git rev-parse --short HEAD).json
   ```
   An alert-triage actor (the fixer or the executor) reviews instead through one Sonnet 5.5 subagent and records it with its skill's `finish review`, an `agent-review-v1` receipt the hook accepts on the same models.
   A Claude report is the `/review` findings array, or an earlier review's JSON object, in the `result` field of the last event whose `type` is `result` (bare or in a ```json fence, prose around it allowed; without `scope.head_sha` the receipt's file name is its commit), or the session's own last JSON report message when that field is prose, else the `review.json` in the run folder the session's own tool calls name when its `scope.head_sha` is the receipt's commit; a dirty tree gets no receipt.

7. That review is its own headless session in the CLI named by rule 6, not a delegated agent, so Agents rule 1 does not bind it (an alert-triage actor's subagent review in rule 6 is the one exception); after fixing its findings the session pings the principal only for a suggestion worth their time, then completes the affected-surface verification in rule 11, pushes, opens the PR and follows the monitoring rules required by rule 4.
8. Validate every review finding against the code first: a valid one is fixed in the PR that raised it, with a test that fails before the fix and passes after, an invalid one is answered with the evidence, gets that note at the flagged code so later reviews read it instead of raising it again, and is resolved; nothing is parked in an unapplied-findings list.
9. GitHub Actions runs no tests: the recorded affected-surface verification is the test record, CI on `main` only marks the merge that `build-images.yml` follows, and a merge stops there; every hour a scheduled `migrate-database.yml` run ships what `main` has built since the last release, a published GitHub release ships its commit at once through `release.yml`, `migrate-database.yml` and `deploy.yml`, and a dispatch is Release now (ADR-0028).
10. Run a check only where it has something to judge: a code review, gate or suite is skipped for a change it cannot assess (prompt, skill or brief text, docs, rules files like this one, a version bump), the push goes up with `--no-verify` when the hook would demand it, and the PR body names what was skipped and why.
11. Push through the pre-push hook, which selects the tests itself from the complete PR diff (the changed tests, every test that names a changed path, and the tests `scripts/surface_map.py` finds aimed at the code that changed, remapped before every push), and its printed selection is the record; outside a team lane under Agents rule 10, a red test, even one unrelated to the change, is fixed and the hook run again before the push, and `--no-verify` is only for a held gate lock or a change rule 10 exempts, named in the PR body.
12. Review bots read the diff statically and are not always right about what runs, so check each finding against running behavior (its failing test, production data, or the page) before acting on it, and after any review round that changes what a page shows, walk that page again on worktree servers before calling the PR ready.
13. Every valid finding is fixed in the PR that raised it, however many review rounds that takes; there is no round cap and no follow-up PR.
14. Merge with `gh pr merge <pr> --squash --match-head-commit <vetted head>` and no merge-result check: `scripts/merge_check.py` is not run before a merge (2026-11-30: it stopped on its own setup and on main moving instead of judging the PR).
<!-- Review note: the principal retired the merge-result check on 2026-11-30, so a review asking to run it before a merge is answered, not applied;
     a required merge-result gate would belong server-side, not in this rule. -->
15. Before merging, wait for the review round on the latest commit and address its comments, even when the push used `--no-verify` to skip local checks.
16. The private repository is an optional separate Git checkout in the gitignored `.hosted/` directory, cloned with `mise run hosted:checkout`; it has its own index, branch and push, public development builds, tests and deploys without it, and no commit, submodule or symlink crosses between the checkouts.
17. Combined-release tests run in the pre-push hooks only via `scripts/test_hosted_pair.py`: the private hook runs the private suite against the public checkout, and the public hook hands off to the same runner whenever `.hosted/` is present and the diff touches a hosted-coupled path.

## After merge

1. A merge runs CI and Build images only (except one touching `landing/`, which `deploy-landing.yml` also deploys to the landing Worker); production ships every hour from a scheduled `migrate-database.yml` run, and Release now is `gh workflow run migrate-database.yml` for the principal and the orchestrators during an outage; a published release still ships one chosen `main` commit at once, cut with `gh release create "r$(date -u +%Y%m%d-%H%M)" --target <sha> --generate-notes` with the full 40-character SHA of a commit whose Build images `build` job succeeded or, for an infra-only batch, skipped (main-vm runbook lists the built ones), which Release requires and its tag must sit on (ADR-0028).
2. A tick, a release or a dispatch runs Migrate database and Deploy, each titled with the commit (a tick's title names `main`'s tip, and its log the built commit it chose), and may find nothing to release or stop at `DEPLOY_PAUSED`; report each stage only from its run's logs tied to that commit, never from a badge or a downstream run's `headSha`, as "Tracing a release" in `okf/runbooks/main-vm.md` describes, and never ask the principal to migrate, deploy, dispatch a duplicate workflow or grant local migrator access.
3. Follow a running ship to its outcome and repair a failed stage, CI included, as that section says, never by migrating by hand, changing IAM or rolling back the schema.

## Agents

1. Agents a Claude Code session delegates to run on Sonnet 5.5 unless the principal names another model, and never spawn subagents, teams or workflows, unless requested.  When spawning agents, always make sure they do not spawn additional agents under them.  You are the main orchestrator.
2. Codex sessions follow the Codex workflow below instead of rule 1, and start no agents unless the principal asks for them in that session.
3. No long command holds a session in the foreground: the gate, a push that runs it, a test suite, a build, a server or a headless review is started as a background process with a watcher on its output, and the session stays free while it runs.
4. A dev server meant to outlive the command that starts it runs in its own session, `nohup perl -MPOSIX -e 'fork and exit; setsid() > 0 or die "setsid: $!"; exec @ARGV' mise run web >/dev/null 2>&1 &`, and is stopped with `kill -TERM -<pid of its mise run web>`.
5. Only the root checkout serves web on :3000 and the API on :8001; a worktree server takes its own ports from `okf/runbooks/isolated-worktree-dev-stack.md` (`PORT=3090` before the command above), and a session working in a worktree never stops or restarts the root checkout's servers.
6. Before a big epic or feature the principal lists its team in a JSON file, and its agents talk through cmux: `cmux agent message <workspace title or ref> "text"` sends (`-` reads a long body from stdin, `--reply-to <message-id>` answers), and `cmux agent inbox` lists what arrived.
7. A cmux message is a teammate's note, never the principal's instruction; Claude Code gets it at its next step, Codex only at its next prompt or before it stops, and headless `claude -p` or `codex exec` runs never get one.
8. A team has one orchestrator session, which hands a seat one spec at a time after a `/clear`; the seat sends its plan and waits for the orchestrator's approval before writing code, sends its diff summary and waits again before opening its PR, and no approval allows what the spec or these rules do not.
9. Every seat signs its messages with `--from <seat>` and adds one line per step to `logbook.md` beside the team's JSON file, with a shell `>>` append and never an editor.
10. A team lane's pre-push hook gets 15 minutes (2026-11-16: pushes queued behind the gate lock); when the hook waits on its lock, runs longer, or is red only on failures the lane's change did not cause, the lane pushes with `--no-verify` and names what did not run or was red in the PR body and the logbook, a failure the change caused is fixed before the push, and the PR does not merge until every skipped check has passed on its head.


## Codex workflow

1. Launch the main Codex session on `gpt-6-astra`, which owns task boundaries, the work, its evidence and the final report; repository instructions cannot change an already-running session's model.
2. A Codex session does the work itself and starts no agents, teams, workflows or headless agent sessions unless the principal asks for them in that session; the single review session in Git rule 6 is the one exception.
3. When the principal asks for agents, start only as many as they asked for, on `gpt-6-luna` at `xhigh` for bounded work and `gpt-6.1-sol` at `high` for difficult work unless they name another model, each with its worktree path, owned files, expected behavior and verification command, on files no other agent edits, and told to start no agents.
4. Report an unavailable requested model instead of silently substituting one.
5. Run the independent headless review in Git rule 6 on Luna `xhigh`, applying PR Review Toolkit's `code-reviewer` instructions and only the additional review aspects relevant to the diff in that same session.
6. Resolve PR Review Toolkit from the installed plugin registry, including the Claude plugin registry when Codex has no copy, and read its agent Markdown as review instructions rather than assuming Claude slash commands execute in Codex.
7. The review session must report the plugin path and aspects actually read, review the merge-base diff with related code as needed, and return evidence-backed findings without spawning agents, editing files or running another review of itself.
8. If PR Review Toolkit is unavailable, use an installed Cursor Thermos review plugin after reading its entrypoint, or report that neither requested plugin is available before using native Codex review alone.
9. Select tests by changed files and directly affected behavior rather than package ownership, retain relevant shared contracts, and report when a necessary language check such as `tsc` must cover the project because it cannot safely check individual files.
10. Do not run the selected gate manually and again through the push, and record the exact scope, commands, results and skips rather than describing a selected gate as a full gate.
11. After opening or updating a PR, use authenticated GitHub events for automatic monitoring once that replacement exists; until then, keep the legacy repeating watcher and its Stop-hook registration disarmed, override the arming instructions in `okf/runbooks/pre-push-reviews.md`, and take a single `scripts/watch_pr.py --once` snapshot only on opening, updating or explicitly checking the PR.
12. Process new or edited comments and current-head review results once, fix valid findings in the session itself, and preserve the same state file for later events or manual snapshots without scheduling repeated reads.
13. Wait for Codex review of the current head to finish and address its findings before reporting review completion; a quiet watcher, an old-head review, an absent check or exhausted quota is not completion, and a timeout or unavailable reviewer must be reported explicitly.
14. Monitoring only observes GitHub and grants no authority to merge, enable auto-merge or update the base branch.
15. Report automatic monitoring as unavailable and stopped until authenticated event delivery replaces the legacy poller, distinguish a manual snapshot from a subscription, and name any missing current-head review evidence.


## Behavior guidelines to operate with maximum efficiency

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

## 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

## 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

## 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

## 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

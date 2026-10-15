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

## Tests

1. Run the suites for the surface you changed before pushing.
2. Every fix has a test that fails before it and passes after it.
3. Fixtures match the shape production writes.
4. Never weaken an assertion to go green.
5. Use your own test database: `postgresql+asyncpg://ge:ge@localhost:5432/ge_test_<ticket>` in `GE_API_TEST_DATABASE_URL`.
6. Before blaming a change for a red test, re-run it alone on a freshly created test database.

## Evidence

1. Never claim done without the real command output.
2. Use `set -o pipefail` whenever output is piped through `tail`, `head` or `grep`.
3. Never fake a result: a step you cannot run is reported as skipped.

## Dependencies and migrations

1. Pin every dependency with `==`.
2. Every new or updated package must be at least 14 days old when resolved, except a principal-approved Aikido security fix with recorded advisories and an exact version or fixed release cutoff.
3. Keep exactly one Alembic head.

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
2. The control plane only launches and polls a lane: Harbor runs on a machine the lane starts, that machine ships each phase's files to GCS, and no lane runs or stores a trial on the control-plane host (`okf/architectures/lane-contract.md`).

## OKF

1. Every PR updates the OKF notes its diff touches, and the text must say what actually changed.
2. Do not cheat the OKF checks: stamping a note as re-verified without reading it against the code is a false attestation; record each stamp with `uv run ge-okf attest` in your PR's own file under `okf/attestations/` (never in a note's `verified:`), and use `--dependency-only`, saying what was searched and what was not read, for a note the impact check names only because something it depends on changed.
3. A rule that hides, refuses or relabels a result a user expects to see is stated in the note for the page or API that enforces it, naming the lanes it affects.

## Plans

1. A plan is written to `.notes/plans/` by absolute path, and a Claude Code session also publishes it as a private Claude doc the principal can comment on, gives the full URL, and applies each comment to the doc and the file together.

## Git and pull requests

1. Never commit on `main`.
2. Fast-forward the root `main` to `origin/main` before creating a worktree or reporting status.
3. One purpose per PR, about a thousand hand-written lines, with a one-line reason in the body when larger.
4. Every opened non-draft PR enters `/compound-engineering:ce-babysit-pr`.
5. Run `/compound-engineering:ce-noslop` on the comments, docstrings and docs a change adds, not on PR bodies.
6. Before the first push of a branch that changes anything but Markdown, a headless Claude Code session reviews it once with `/compound-engineering:ce-code-review` on Sonnet 5.5, and its findings are fixed under rule 8 without another pass; the pre-push hook refuses such a first push that contains no reviewed commit and asks no review of a Markdown-only branch, and a Codex session produces its receipt with the same command:
   ```
   test -z "$(git status --porcelain)" && mkdir -p .review && claude -p "/compound-engineering:ce-code-review mode:agent base:$(git merge-base HEAD origin/main)" --model claude-sonnet-5-5 --dangerously-skip-permissions --output-format json --no-session-persistence < /dev/null > .review/$(git rev-parse --short HEAD).json
   ```
   The report is the `result` field of the last event whose `type` is `result` (bare or in a ```json fence, prose around it allowed; without `scope.head_sha` the receipt's file name is its commit), or the session's own last JSON report message when that field is prose; a dirty tree gets no receipt.
7. That review is its own headless session, not a delegated agent, so Agents rule 1 does not bind it; after fixing its findings the session pings the principal only for a suggestion worth their time, then runs the gate, pushes, opens the PR and babysits it.
8. Validate every review finding against the code first: a valid one is fixed in the PR that raised it with a test that fails before the fix and passes after, an invalid one is answered with the evidence, gets that note at the flagged code so later reviews read it instead of raising it again, and is resolved; nothing is parked in an unapplied-findings list.
9. GitHub Actions runs no tests: the pre-push gate is the test record, CI on `main` only marks the merge that `build-images.yml` follows, and every merge then runs `migrate-database.yml` and `deploy.yml` in turn.
10. Run a check only where it has something to judge: a code review, gate or suite is skipped for a change it cannot assess (prompt, skill or brief text, docs, rules files like this one, a version bump), the push goes up with `--no-verify` when the hook would demand it, and the PR body names what was skipped and why.

## After merge: automatic migrations and deployment (all agents, including Codex)

1. Code and database schema ship through one automatic release pipeline: merge to `main` → `CI` → `Build images` → `Migrate database` → `Deploy`, as defined in `.github/workflows/{ci,build-images,migrate-database,deploy}.yml`.
2. A merge already triggers this pipeline; do not ask the principal to run migrations, deploy separately, grant local migrator permissions, or dispatch a duplicate workflow merely because a PR has merged.
3. When the principal says “merged,” “I don't see it,” or reports a missing table or column, investigate this existing pipeline through to its actual outcome before diagnosing a missing migration or proposing recovery.
4. Obtain the PR's full merge commit with `gh pr view <number> --json mergeCommit,mergedAt,url`, then inspect the relevant workflow runs with `gh run list --workflow <workflow-file> --limit 20 --json databaseId,displayTitle,headSha,status,conclusion,url`.
5. Correlate the release by the commit in the `Build images` and `Migrate database` display titles and by Deploy's resolved commit in its logs, because a downstream workflow's `headSha` can be a newer main tip and does not necessarily identify the commit it releases.
6. Use `gh run view <run-id> --json status,conclusion,jobs,url` and `gh run view <run-id> --log` or `--log-failed` to inspect the actual decision and execution steps rather than treating the workflow badge alone as proof that an image was built, a migration ran, or a release was applied.
7. Confirm migration execution from the upgrade-and-verification log showing the expected Alembic head and zero pending migrations, or confirm an intentional no-op from the pending job's decision that no migrations changed since the recorded successful application.
8. Confirm deployment from the resolved release commit, apply job and release report, then verify the requested page or API behavior; report merge, build, migration, deployment and browser verification separately without calling an unverified stage complete.
9. If a run is queued or in progress, keep following it with short nonblocking status checks and progress updates instead of declaring a failure or ending with instructions for the principal to perform an automatic step.
10. If a run fails, identify the exact failing job and step, inspect its logs and any newer successor release, and repair the demonstrated cause through the repository's existing recovery process rather than bypassing release gates.
11. Check the workflow definitions before rerunning or dispatching anything because current-main checks, `run_attempt` conditions, pause settings and concurrency rules can intentionally skip or supersede an older release.
12. A localhost frontend and API normally use the same shared Cloud SQL application database as the hosted service, unless explicitly configured for isolated development, so inspect the configured database target without printing credentials before assuming localhost has its own schema.
13. Local main can fast-forward and its development server can reload before that merge's image build and automatic migration finish, so a temporary missing-column error on localhost can mean local code is ahead of the shared schema rather than that a migration was omitted.
14. For that local mismatch, correlate the missing column with its migration and the merge that introduced it, follow that merge's automatic pipeline, and retry the original request after schema verification instead of blaming an earlier PR whose migration already succeeded.
15. A local `mise run migrate:status` or migration command failing with `iam.serviceAccounts.getAccessToken` is evidence only about that local credential path, not evidence that GitHub Actions cannot migrate or that the principal must grant additional IAM access.
16. GitHub Actions uses its configured workload identity and migrator service account to apply the shared schema before deployment, so check that workflow's evidence before considering local credentials relevant to release recovery.
17. Do not run shared-database migrations manually, change IAM, roll back the schema, or restart unrelated services as a substitute for examining the automatic pipeline; use manual recovery only when a demonstrated failure and the authorized recovery procedure require it.
18. Include canonical run links and the verified release commit when explaining delivery status, and correct an earlier diagnosis explicitly if the workflow evidence disproves it.

## Agents

1. Agents a Claude Code session delegates to run on Sonnet 5.5 unless the principal names another model, and never spawn subagents, teams or workflows, unless requested.  When spawning agents, always make sure they do not spawn additional agents under them.  You are the main orchestrator.
2. Codex sessions choose their own model and are not bound by rule 1, but need to choose a codex model, preferably GPT 6.1 Sol high for moderate to high complexity and GPT-6 Luna High for Lower complexity workhorse type tasks.
3. No long command holds a session in the foreground: the gate, a push that runs it, a test suite, a build, a server or a headless review is started as a background process with a watcher on its output, and the session stays free while it runs.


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

---
type: runbook
title: "Runbook: Agent Execution, LLM Judging, and Independent Ticket Review"
description: "How a verifier is run with ge-rewardkit, se grade and se run, how judge failures are recorded, and the review receipt and local gate a branch passes before its first push."
tags:
  - runbook
  - code-review
  - rewardkit
  - verifier
  - engineering-standards
status: stable
sources:
  - resource: "CLAUDE.md"
  - resource: "scripts/review_receipt.py"
  - resource: "images/verifier/README.md"
generated:
  by: "codex/existing-host-runner-signer"
  at: "2026-10-05T21:16:36Z"
verified:
  - by: "claude/okf-dependency-only"
    at: "2026-10-12T01:56:00Z"
    details: "Dependency-only (2026-10-12): CLAUDE.md OKF rule 2 gains a clause about dependency-only entries; the note cites CLAUDE.md OKF rule 3 only."
    method: "Dependency-only: searched the note for rule 2, false attestation, OKF rule and cheat; only the OKF rule 3 citation matches, and it is unchanged. The rest of the note was not re-read."
    status: unknown
  - by: "claude/judge-error-messages"
    at: "2026-10-10T13:11:46Z"
    details: "ge-verifier 0.4.1 (2026-10-10): Attestation only: DEFAULT_VERIFIER_IMAGE and the verifier README move to ge-verifier:0.4.1; this note names no verifier tag, so no claim here moves. Earlier: Parity rule (2026-10-06): the Implementation Protocol list gains item 12, the parity rule from CLAUDE.md Code rule 8. Earlier: No review for Markdown (2026-10-06): step 2 of the first-push list says a Markdown-only branch needs no receipt. Background commands (2026-10-06): implementation rule 11 added for the new CLAUDE.md Agents rule 3; no other text changed. Earlier: Plans rule (2026-10-06): implementation rule 10 added for the new CLAUDE.md Plans rule; no other text changed. Earlier: OKF rule 3 (2026-10-06): implementation rule 9 added for the new CLAUDE.md OKF rule; no other text changed. Earlier: No OS temp folder in tooling (2026-10-05): the gate paragraph says where the suite lock and each suite's temp folder are; the verifier README's example now mounts ~/.cache/ge-verifier-example. Earlier: Lane rule (2026-10-05): item 7 restates CLAUDE.md Production rule 2 and links the lane contract. Earlier: Storage rules (2026-10-05, PR 722 review round 4): item 6 scopes jobs/ to what only it holds (manifests, done markers, live transcripts); run trees are in the CAS. Earlier: OKF sweep (2026-10-02): rewrote the implementation, judge invocation and review sections to match the verifier CLI and the repo review gate. Review fix (2026-10-03): the judge time line says 180 s is the default per-attempt timeout, overridden by --judge-attempt-timeout or the rubric's judge.timeout and capped by the 570 s deadline."
    method: "ge-verifier 0.4.1 (2026-10-10): Attestation only: searched the note for ge-verifier, 0.4.0, 0.3.0 and DEFAULT_VERIFIER_IMAGE; none appear in the body (only in earlier stamps). The body was not otherwise re-read. Earlier: Parity rule (2026-10-06): read the Implementation Protocol list against CLAUDE.md after adding Code rule 8; the rest of the note was not re-read. Earlier: No review for Markdown (2026-10-06): read step 2 against _markdown_only and refusal in scripts/review_receipt.py and CLAUDE.md Git rule 6; test_pre_push_asks_no_review_of_a_first_push_that_changes_only_markdown passes. Background commands (2026-10-06): read only the Implementation Protocol list against CLAUDE.md; rule 11 quotes Agents rule 3. The rest of the body was not re-read. Earlier: Plans rule (2026-10-06): read only the Implementation Protocol list against CLAUDE.md; rule 10 quotes Plans rule 1. The rest of the body was not re-read. Earlier: OKF rule 3 (2026-10-06): read only the Implementation Protocol list against CLAUDE.md; rule 9 quotes OKF rule 3. The rest of the body was not re-read. Earlier: Aikido exception (2026-10-05): read only implementation rule 8 against CLAUDE.md Dependencies rule 2, the exact pnpm exceptions and the fixed oauthlib resolver cutoff; the dated inventory records advisories and principal approval. No whole-note verification is attested. Earlier: No OS temp folder in tooling (2026-10-05): read against scripts/suite_lock.py (LOCK_DIRECTORY from the passwd entry, gate_temp_dir), scripts/run_touched_tests.py (touched_surfaces and production_gate for a docs-only push), the Makefile's contracts recipe (the guard file, run alone) and images/verifier/README.md; test_a_suite_run_through_the_lock_keeps_its_temp_files_under_the_cache passes. Earlier: Read item 7 against CLAUDE.md Production rule 2 and okf/architectures/lane-contract.md. Earlier: Read item 6 against CLAUDE.md Storage rule 2 and run-submission's map. Earlier: Read item 6 against CLAUDE.md Storage rules 1-3 and run_purge._purge_bucket. Earlier: Read the Implementation Protocol list against CLAUDE.md Storage rules 1-3 as added on this branch. Earlier: Production independence (2026-10-04): read only implementation rule 5 against CLAUDE.md Production rule 1 and the operator requirement that Macs serve local development only. No test, deployment or whole-note verification is attested. Earlier: OKF sweep (2026-10-02): read against CLAUDE.md, packages/ge-criteria __main__.py and verifier.py, cli/src/ge_cli/main.py, images/verifier/README.md, scripts/review_receipt.py, .githooks/pre-push, scripts/run_touched_tests.py and the Makefile. Review fix (2026-10-03): read it against _attempt_timeout in ge_criteria/verifier.py and the APEX template rubric.toml (timeout = 600). Earlier: automated-schema-check"
    status: pass
stale_after: "2027-08-29T00:00:00Z"
related:
  - "okf/architectures/harbor-harness-matrix.md"
  - "okf/schemas/ctrf-test-results.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: Agent Execution, LLM Judging, and Independent Ticket Review

## Purpose

This runbook covers three things: the test rules implementation work follows, how a verifier runs and records judge failures, and how a branch gets its review receipt and passes the local gate before its first push.

## Implementation Protocol

The rules are in `CLAUDE.md`:

1. Every fix has a test that fails before it and passes after it, and fixtures match the shape production writes.
2. Never weaken an assertion to go green, and never claim done without the real command output.
3. Trace every caller before editing a function, including when fixing a review finding.
   Check what each caller expects and what the function expects from its dependencies.
   Exercise each distinct use, including behavior that should stay the same
   (Code rules 15 and 16, Tests rule 10).
   Before pushing, run the tests and checks for the affected behavior.
4. Agents a Claude Code session delegates to run on Sonnet and never spawn subagents, teams or workflows.
5. Macs are for local development and recovery files only; production processes,
   credential refresh and deployment automation must work with them offline.
6. Hash-named files go to the shared CAS, never the GCP Batch bucket's `sha256/`; that
   bucket's `jobs/` is the only cloud copy of each run's manifests, done markers and live
   transcripts and, outside the app's
   admin-confirmed per-run purge, is never deleted, moved or lifecycled without the
   principal's yes; a change to where run files live updates the
   map in [run submission](../architectures/run-submission.md) (`CLAUDE.md` Storage rules).
7. The control plane only launches and watches a lane: Harbor runs on a machine the lane
   starts, which ships each phase's files to GCS (`CLAUDE.md` Production rule 2; the
   [lane contract](../architectures/lane-contract.md) says what a new lane must do).
8. Dependencies are exactly pinned and at least 7 days old when resolved, except a security fix with its advisory recorded and an exact version or fixed release cutoff, which needs no wait or approval when the project's own release pipeline published it, Aikido has not flagged it, and the tests and image builds that use it pass, and the Harbor fork's commit pin is outside this age rule, as recorded beside the pin in `packages/ge-core/pyproject.toml`.
   No runtime, image or library pin is older than the main project's own version of it, so every Node pin is `.nvmrc`'s release (`CLAUDE.md` Dependencies rule 4).
9. A rule that hides, refuses or relabels a result a user expects to see is stated in the note
   for the page or API that enforces it, naming the lanes it affects (`CLAUDE.md` OKF rule 3).
10. A plan is written to `.notes/plans/` by absolute path and posted to its Linear issue (in
    the description, or in a Linear document linked from it), where the principal comments,
    and each comment is applied to that Linear copy and the file together (`CLAUDE.md` Plans rule 1).
11. No long command holds a session in the foreground: the gate, a push that runs it, a test
    suite, a build, a server or a headless review is started as a background process with a
    watcher on its output, and the session stays free while it runs (`CLAUDE.md` Agents rule 3).
    A dev server meant to outlive its launching command runs in its own session and is
    stopped through it; only the root checkout serves :3000 and :8001, and a worktree
    session takes its own ports and never restarts the root's servers (`CLAUDE.md` Agents
    rules 4 and 5; commands in the [isolated worktree runbook](isolated-worktree-dev-stack.md)).
12. Keep parity: what a change does for one lane, route, harness, model kind or page it does
    for every one of that kind in the same PR, and a case left out is named in the PR body
    with its reason (`CLAUDE.md` Code rule 8).
13. No band-aids: a rule is fixed where it lives, so every task, lane, harness and provider
    gets it, never by reshaping one task, caller or dataset around it (`CLAUDE.md` Code rule 9).
14. A merge runs CI and Build images only; every hour a scheduled Migrate database
    run, a published GitHub release, or a dispatch runs Migrate database and Deploy (ADR-0028),
    and each stage is reported from its run's logs tied to that commit, as the
    [main VM runbook](main-vm.md) describes (`CLAUDE.md` After merge).
15. A worktree an agent creates goes only under this repo's `.worktrees/`; Claude Code
    isolation (`.claude/worktrees/`) and Codex `--worktree` (`~/.codex/worktrees/`) keep their
    own folders (`CLAUDE.md` Git rule 1). `scripts/hooks/worktree_guard.py`, a PreToolUse
    hook on `Bash`, refuses a `git worktree add` anywhere else: Claude Code runs it from the
    committed `.claude/settings.json`; Codex runs it from the principal's `~/.codex/hooks.json`.
16. Codex loads only `AGENTS.md`, which points at `CLAUDE.md`, so `scripts/hooks/session_rules.py`
    inserts the rules at Codex `SessionStart` (startup, resume, clear, compact). Codex keeps
    about 10,000 characters of one hook's output and drops the middle, so the script prints
    `CLAUDE.md` in parts split at `##` sections (`--part 1` to `4`, one hook command each).
    Codex trusts project hooks by exact path and every worktree is a new path, so both Codex
    hooks live in `~/.codex/hooks.json`. Each command runs only when the session's git common
    dir is this repository's main checkout, and only that checkout's copy of the script, so no
    other repository's files are ever executed; Codex runs a new or changed hook only after it
    is trusted in `/hooks`.
17. Polling is forbidden in every layer, including timers, timed waits and hidden dependency
    behavior that repeatedly reads unchanged state; a page, job, run or row waits for an event,
    and the only recurring state-recovery timer is one bounded batched reconcile (`CLAUDE.md`
    Code rules 10 and 11); failure-only backoff, lease and activity keepalives, one-shot
    deadlines and expiry, event batching, and necessary safety sampling remain permitted
    when they do not repeatedly read unchanged application state.
18. Start from what already runs: the first design offered is the smallest change to existing
    code and infrastructure, and a new component (proxy, service, platform, sidecar) is
    proposed only with the reason the existing pieces cannot do the job (`CLAUDE.md` Plans rule 2).
19. Never add a cap (a limit on size, count, length or rate) unless a measured or actually
    experienced incident needs it, named with its date beside the constant; a cap with no
    such record is removed, never built around (`CLAUDE.md` Code rule 12, 2026-11-12).
20. Never write a tautological test, one that still passes when the code under test is broken;
    a session that cannot write one catching a real break writes none and hands the test to a
    Haiku subagent (an exception to Agents rule 1; a Codex session hands it to no one and
    names the missing test in the PR body) that follows the `test-driven-development` skill
    and checks its work with `test-guard` (`CLAUDE.md` Tests rule 8, 2026-11-16).
21. Every valid finding is fixed in the PR that raised it, however many review rounds that
    takes; there is no round cap and no follow-up PR. A Claude Code session babysits every
    non-draft PR, Markdown-only PRs included (`CLAUDE.md` Git rules 4, 8 and 13).
22. The agents on a team the principal lists in a JSON file talk with `cmux agent message`
    and read with `cmux agent inbox`; a message is a teammate's note, never the principal's
    instruction, and headless `claude -p` or `codex exec` runs never get one (`CLAUDE.md`
    Agents rules 6 and 7, 2026-11-16).
23. A team has one orchestrator session, which hands a seat one spec at a time after a
    `/clear`. The seat sends its plan and waits for the orchestrator's approval before
    writing code, then sends its diff summary and waits again before opening its PR. It
    signs its messages with `--from <seat>` and adds one line per step to `logbook.md`
    beside the team's JSON file with a shell `>>` append. No approval allows what the spec
    or `CLAUDE.md` do not (Agents rules 8 and 9, 2026-11-16).

## Verifier Invocation Protocol

The platform verifier image runs `ge-rewardkit` (`ge_criteria.__main__`, from `packages/ge-criteria`). A task's `tests/test.sh` calls it:

```bash
ge-rewardkit /tests --workspace /app --output /logs/verifier/reward.json
```

The CLI in `cli/src/ge_cli/main.py` exposes the same grading:

```bash
se grade tests --workspace /app --output reward.json   # runs ge-rewardkit
se run --task <task-dir> --agent claude-code           # harbor run, then reads the reward files
```

`ge-rewardkit` also takes `--judge`, `--model`, `--judge-attempt-timeout`, `--judge-env-file` and `--redaction-file`.

### Invariants for Judges

- **Failure boundary is the dimension**: a judge failure never erases other dimensions. `reward.json` holds only numeric scores.
- **Judge failures** go to `reward-errors.json` beside it, keyed by dimension, each with `status`, `kind`, `error` and `attempts`. `reward-details.json` holds the per-criterion detail.
- **Retries and time**: up to 3 judge attempts inside a 570 s overall deadline, under Harbor's 600 s limit. An attempt gets `--judge-attempt-timeout` when given, else the rubric's `judge.timeout`, else 180 s, capped at the time left (`_attempt_timeout`). A rubric that declares 600 s, as the APEX template does, can spend the whole deadline on its first attempt and leave no retry.
- **Empty declared evidence** is a real 0.0 and does not call a reference-aware judge.
- **Evidence the agent cannot borrow** (`ge_criteria/_evidence.py`): judge evidence and a programmatic criterion's artifact may not be a symbolic link, climb out of the workspace from a path inside it, or sit under `tests/reference`. A programmatic artifact must also lie inside the workspace, so an absolute path elsewhere scores 0.0; judge evidence may still name an absolute path outside it. Judge evidence that breaks this is unreadable and errors its dimension. A programmatic artifact (database, documents, spreadsheet, structured, images) scores 0.0, as does a directory where a file belongs. Rubric reference and schema paths (`expected_csv`, `expected_path`, `schema`) still resolve. RewardKit's own built-in criteria (`file_contains`, `diff_ratio`, `image_similarity`) live in the Harbor fork and are not covered. The rule runs inside ge-criteria, so every grading mode that runs `ge-rewardkit` gets it. Database criteria also pin the rubric's SQL (`ge_criteria/database.py`, STA-83): on a data file (CSV, TSV, JSON, JSONL, Parquet) it reads only that file, loaded once into memory, and writes no file, and a view stored in an agent's DuckDB file cannot read outside it, so a query that tries errors the criterion with a permission error instead of scoring. A file name is a bound parameter in the DuckDB SQL and is encoded into the SQLite URI.
- **Void runs**: `se run` exits 1 when `reward-errors.json` is non-empty, or when neither `reward.json` nor Harbor's one-number `reward.txt` was written, or the one read is unreadable.
- **Scrubbing**: error and detail sidecars are scrubbed of credential values before they are written. See `images/verifier/README.md`.

## Review and Gate Protocol

Before a branch's first push (`CLAUDE.md`, Git rules 6 to 8, 10 and 12):

A check runs only where it has something to judge (Git rule 10). A branch that changes only prompt, skill or brief text, docs, rules files or a version bump skips the headless review and the gate. Its owning suites and ruff still run. It is pushed with `--no-verify` when the hook would ask for a receipt, and its PR body names what was skipped. For every other branch:

1. Start from a clean tree and run the headless `/review high` command from Git rule 6 once on Sonnet 5.5, with the Agent tool removed so the review stays one session. It writes `.review/<short-sha>.json`.
2. `.githooks/pre-push` runs `scripts/review_receipt.py` and refuses the first push of a branch unless the receipt covers a commit in the push. An earlier Opus 5.5 receipt also counts. A branch whose changes since the merge base are all Markdown files needs no review, and the hook asks for no receipt.
3. Validate each finding against the code. Fix a valid one with a failing-then-passing test. Answer an invalid one with the evidence and a note at the flagged code. Review bots read the diff statically, so a finding is also checked against running behavior: its failing test, production data, or the page. After any review round that changes what a page shows, the page is walked again on worktree servers before the PR is called ready (Git rule 12).

The hook then runs `scripts/run_touched_tests.py` against the complete PR diff, including earlier pushes. Every changed path, source included, selects the test files that name it. Before any test runs the hook remaps the pushed tree from the code (`scripts/surface_map.py`), rereading only the files whose bytes changed. A comment, a docstring or purely added code selects no test of its own. A file whose behaviour changed selects the tests calling a route that uses a changed name and the tests aimed at the file: a test is aimed at every file it is named after, plus the three files it links to that the fewest other tests link to, and one that only imports the file must also mention a changed name. It always also selects the tests aimed at a file that imports it and uses a changed name, even when the file has tests of its own (STA-641). Only when none of these rules finds a test does it select the nearest tests up the import chain, stopping at the first importer with any, or the folder of a nested `conftest.py` importing the file. Beside whatever those choose, a test whose own import resolves to the file, not one a helper reaches, runs when it mentions a changed name, unless 100 or more tests link to the file or the change names nothing (#2537). A source file no test reaches stops the push before checks start; add an affected test that imports or reads it. `okf/runbooks/pre-push-reviews.md` states the full rule and what it gives up. A changed helper, fixture or data file under `tests/` selects the tests that name it, directly or through other helpers. A changed `conftest.py` selects its folder, and a helper nothing names keeps its test root. A test that starts a child Python with `sys.executable` (a `-m` target, a script, or a `-c` snippet, read through a plain variable assignment, with an f-string's filled-in values matching any module) also runs when the changed file is among the first-party files that child imports, since an import scan of the test's own file cannot see the child. Python tooling and image changes select named, child-Python and map readers, then fall back to the CLI suite when none are found; other tooling keeps its named-reader fallback. An `infra/` path selects the tests naming it plus those naming a folder above it as a whole (`ROOT / "infra"`), and a test that lists repository files instead of naming them declares them in a literal `SCANS`, which selects it for every path it matches, such as the Node pin scanner for image definitions (the grammar is in `okf/runbooks/pre-push-reviews.md`). The temp-folder guard runs for every infra path through `contracts-temp`. A reader in a test support module selects the tests that reach that module. A guard that parses source files as text declares them the same way, since the map cannot see it; one that lists files above its own folder with no `SCANS` runs for every path in its own package. Documentation runs the temp-folder guard and any named readers; files under retired `docs/` also retain the directory guard; plugin prompts retain their plugin suite. OKF notes and attestations run knowledge validation and the guard, and also the tests whose text names the note.

Version-2 push manifests preserve the base and head commits, Git status and paired rename paths. The gate selects readers of both paths. A renamed Python source can use a confirmed reader of its destination. A script in a retired folder that `RETIRED_SCRIPT_ROOTS` lists (only `catalog/mcp/`) can also move into a registered test root as a helper or test data. The old file must be gone, nothing outside test roots but the selector itself may name the folder or the file with its own folder, and nothing left in the folder may name the file or its stem. The gate then runs the tests that name the old place and the new file's readers. A Python file moved from any other unmapped place stays blocked. Copies, runnable tests, documents and generic fallbacks cannot justify a rename.

Since 2026-12-01 a deleted package module needs no reader if the static import scan and whole-word search for its file name and dotted name find no references. This also applies outside known Python surfaces. Both checks miss a name or path built at run time. The move check sees a path only when it is joined by slashes, written as quoted parts joined by ` / `, or (for the folder) written as a dotted module path, as in `from catalog.mcp.clock import server`, so it misses `Path("catalog") / "mcp"` and `os.path.join("catalog", "mcp")`. `okf/runbooks/pre-push-reviews.md` gives the conditions for both rules. Exact Git spellings handle case-only renames on case-insensitive filesystems and retain stale old imports. Legacy manifests remain supported without inferred rename identity.

Parsed imports use the disposable `ge-import-cache.json` beside the surface map, keyed by exact source contents, relative package, Python version and selector contents. It reuses no test result and changes no selected target. Read failures require parsing; write failures preserve selection. Unchanged cache hits retain the file; new entries replace it with the current used set, bounding source history. Publication is private and atomic.

The gate selects `contracts-*` targets by their inputs: knowledge and temp-folder checks for production or documentation changes, dependency policy for manifests and pins, lock checks for Python manifests, locks, and interpreter pins, Terraform for the LiteLLM GCP module or mise pins, and OpenAPI/schema checks for API or package inputs. Python and web static checks are selected independently; an attestation or image file alone selects neither language. Language checks still cover the full selected language project, including edits to Ruff/mypy configuration or interpreter pins. Interpreter-pin edits retain every Python suite. Web tooling retains its named readers, including dependency security-floor tests. Makefile changes retain all contracts and both languages. Selector changes retain all contracts and Python checks; web checks still require a web input or Makefile change. Older Makefiles without the scoped targets fall back to complete contracts, and `GE_PRE_PUSH_FULL=1` is refused because repository-wide test suites are disabled. A `bounded_suite.py` run takes one lane slot under `~/.cache/ge-gate/` (the account's home, not `$HOME`, which a wrapper may move). `--suite-lock` and `suite_lock.py --` set `TMPDIR` to `~/.cache/ge-gate-tmp/<worktree folder>` (mode 0700), so nothing lands in the OS temp folder. A slot's holder (each `bounded_suite.py` lane, and the `suite_lock.py --` command) exports its `gw<n>` and no database name, leaving the caller's `GE_API_TEST_DATABASE_URL` as it was. The checks it draws on are:

- [ ] `make test-py` for the Python suites, and the per-surface `make test-*` targets.
- [ ] `make lint-py` (`ruff check`, `ruff format --check`) and `make type-py` (mypy).
- [ ] `make lint-web` and `make test-web` for web changes.

Shell scripts and workflow YAML have no dedicated static linter in the existing gate; Python/web linters do not inspect those files. A changed shell test, a `test_*.sh` or `*_test.sh` under a `tests/` folder, runs with `bash` on that file, and a changed OKF note or attestation also selects the tests whose text names its path. A self-contained JavaScript package outside `web/` is a row in `NODE_PACKAGES` in `scripts/run_touched_tests.py`: a change under `landing/` always installs from the pushed tree's lockfile before running landing's check and tests in its directory. The [pre-push runbook](pre-push-reviews.md#package-managers-in-pushed-trees) gives manager selection, parser setup and the remaining Bun migration prerequisites. `NODE_PACKAGE_INPUTS` lists files outside a package's prefix that its checks read. A change to `web/src/components/brand-mark.tsx` also runs the landing package, because the landing favicon is generated from it, and so does a change to `web/src/components/analyze-board/board-theme.ts`, whose sector hues the landing Analysis pie copies under a test that fails on drift. Mapped tooling retains its reader tests and affected contracts, while unmapped code is refused until it has an owning surface.
Scoped-contract fallback recognizes actual Makefile rule heads, so comments mentioning a target do not suppress compatibility with an older tree. The pushed tree still needs its own Makefile: shared contracts supplement successful local checks rather than replace a missing build file.

The clone gate waits on the same Python kernel-lock path on Mac and Linux. A queued push retains its outbound SHA and cancels before execution if its hook has exited; a running gate keeps the lock after its hook shell exits. Updated hooks retain a separate `ge-prepush.lock.queue` inode and also acquire the older `ge-prepush.lock` for upgrade compatibility. Delayed legacy cleanup cannot split the queue lock; active legacy macOS owners are refused until they finish. This admission wait adds no polling. Pytest lets the clone lock go for that stage and holds one of ten lane slots; the gate budget is one lane, 1.5 GB and one core.

When contracts run, local and shared Make stages share a private completion path only within that gate invocation. `contracts-temp` writes it after successful pytest execution; later Make stages that support the signal skip that completed guard. After every static stage succeeds, the completion path is removed. The selector then expands directory targets and removes only that guard from behavioral execution. Each pushed SHA starts fresh. Missing completion retains the selected test; older Makefiles without that signal may conservatively repeat it. Direct Make and test execution keep their existing behavior.

Generic repository guards are selected by declared input patterns alongside literal reader tests. The storage-removal guard covers Dockerfile, compose, environment and project/lock filenames plus retired AWS-script names, including newly added files; an older pushed tree selects only guards it contains.

---
type: runbook
title: "Pre-push reviews"
description: "Independent Codex and Claude reviews and the receipts checked before a branch's first push."
resource: "scripts/review_receipt.py"
tags: [runbook, review, tooling]
timestamp: "2026-11-05T16:59:17+00:00"
status: stable
sources:
  - "Makefile"
  - "cli/tests/test_ci_gate.py"
  - "cli/tests/test_gate_check_reuse.py"
  - "scripts/review_receipt.py"
  - "scripts/run_touched_tests.py"
  - "scripts/run_zero_tests.py"
  - "cli/tests/test_zero_node_checks.py"
  - "scripts/import_cache.py"
  - "scripts/coverage_map.py"
  - "scripts/lanes/bounded_suite.py"
  - "cli/tests/test_bounded_suite.py"
  - "cli/tests/test_bounded_suite_cleanup.py"
  - "cli/tests/test_bounded_suite_lock.py"
  - "cli/tests/test_coverage_map.py"
  - "cli/tests/test_prepush_scope.py"
  - "cli/tests/test_script_package_selector.py"
  - ".githooks/pre-push"
  - "scripts/suite_lock.py"
  - "cli/tests/test_prepush_queue.py"
  - "CLAUDE.md"
  - "AGENTS.md"
  - "scripts/watch_pr.py"
  - "cli/tests/test_watch_pr.py"
  - "scripts/watch_pr_hook.py"
  - "cli/tests/test_watch_pr_hook.py"
  - ".codex/hooks.json"
  - "scripts/polling_policy.py"
  - "scripts/polling_guard/inventory.py"
  - "cli/tests/test_polling_policy.py"
related:
  - "okf/runbooks/pants-pilot.md"
depends_on: []
implements: []
supersedes: []
---

# Pre-push reviews

Before the first push containing code, review the committed branch in a separate
headless session using the CLI of the implementing session. Codex sessions run
the command in CLAUDE.md Git rule 6 with Luna `xhigh` and explicit `--instructions`;
Claude Code sessions retain the Sonnet command in CLAUDE.md Git rule 6. Start the
command in the background and watch its output. Reviews already running continue
with their original CLI.

The Codex runner refuses a dirty tree or an empty branch diff. It resolves the
reviewed head and the merge base with origin/main, then invokes
`codex exec review --base` with explicit model and reasoning settings, a read-only
sandbox and no user configuration. The native JSONL stream remains in `.review/`.
After a successful exit, it rechecks the head and clean tree and writes a separate
Codex invocation receipt with the command, model, effort, commit scope, exit code,
transcript path and SHA256 hash. A failed or interrupted run retains its transcript
without issuing a receipt.

Codex's native stream does not report the served model or reviewed commit scope;
the receipt records those values from the actual invocation. The checker validates
the command and scope, the transcript hash, one native thread and a completed turn
containing a review message. It rejects missing, failed, truncated or mismatched
transcripts. Native events remain native events; they are not converted into
Claude result or modelUsage fields. Claude receipts retain their existing successful
result, accepted model and completed-report checks. When a Claude review ends on a prose
recap, its report is the session's own latest JSON message, else the `review.json` in a
run folder the session's own tool calls name, taken only when its `scope.head_sha` is the
commit the receipt file is named for: a report leaf run in the background returns off the
stream.

The pre-push hook accepts either receipt format for a commit contained in the push
and ahead of the merge base. A review with findings still counts: validate and fix
the findings in subsequent commits without another review pass. A receipt for an
older merge base remains valid after main is merged into the branch. Markdown-only
first pushes and subsequent pushes retain their existing review exemptions.

## Polling check

After the receipt check, the hook runs `scripts/polling_policy.py --check-diff` from
each pushed branch's merge base to its head, through the root checkout's environment.
It reads every changed runtime file as committed at both ends, following renames, and
scans it with the Python, JavaScript, Shell, Docker and configuration scanners. Each
file's sites are counted per owner and kind. The push is refused when a kind has more
sites than before and an owner of that kind gained sites without a marker.

A wait that Code rule 11 allows is marked by a comment line anywhere in its file, one
that starts with `#`, `//`, `/*`, `*` or `;`: `polling-allowed: <category> <owner> <reason>`. The category is retry, lease-expiry,
sampling, event-batch, recovery, security or blocking. The owner is written as the
refusal prints it, without the cron or probe text after `[`.

Moves between runtime paths, owner renames and removals pass, because the file's count
for that kind does not grow. A Python `sleep(0)` yield is not counted. A file moved in
from a test path is checked whole, and an extensionless script is admitted by the
shebang it was committed with. A changed file that cannot be decoded or parsed refuses
the push by name. A push with no merge base with the remote's main is refused by the
test step that follows.

A push that changes JavaScript, TypeScript or Astro needs the parser package installed in
the root checkout, because the absolute `core.hooksPath` runs the root's hook and scripts
for every worktree. The refusal names that `setup.sh` by absolute path. The launcher runs
mise's install of `.nvmrc`'s Node when it is on disk, else Node from PATH; setup does the same.
`--inventory` prints every candidate in the checkout. The scanners catch ordinary literal
forms; a clean result is not proof that a file has no polling.


## Codex review and verification

The orchestrator uses Astra; bounded tasks and review triage use Luna at `xhigh`,
and tasks requiring investigation across components use Sol at `high`.
CLAUDE.md's Codex workflow defines escalation and worker ownership.
These instructions select models for new sessions; they do not switch an existing session.

The independent Luna review reads PR Review Toolkit's installed `code-reviewer`
agent instructions and the additional aspects relevant to the diff in one session.
The plugin's installed path is discovered from the plugin registry, not a version
hard-coded into this repository, and the report names the instructions it read.
Claude plugin Markdown can supply review instructions to Codex without pretending
that Claude's slash-command runner or its model defaults are available in Codex.
The runner passes `--instructions` through Codex's `developer_instructions` setting
and records the text alongside the exact command in the receipt; the checker binds
them together and rejects blank instructions on new runs and receipts while
retaining compatibility with legacy receipts that omit the field.
Check the transcript for the plugin reads before claiming a toolkit review.

Verification covers changed files and directly affected behavior, plus relevant
shared contracts and static checks. Package ownership alone does not authorize
running every API, worker or web test. Push through the hook: it selects the
changed tests, the tests that name each changed path, the tests the coverage map
recorded calling each changed source file, and the tests whose child Python processes
import it, and its printed selection, including the map's commit and age, is the
record. A source file no recorded test called selects the tests naming or importing
it and the recorded readers of immediate importers. Only when those readers
are absent do transitive imports and reached conftest folders supply readers. A package
initializer includes tests importing that package or its submodules. With a usable
map, a source change must have at least one confirmed reader: a recorded test,
a test importing or naming it, a selected test reached through its conftest,
or a test whose child Python imports it. Support-file launches count only when
a runnable test reaches that helper. Generic
guards and tests added only because they changed since the map do not supply that
link. A file under a `GENERATED_TREES` row (the run-analysis eval
tasks `generate.py` writes) is owned by the test that rebuilds that tree and compares
it, so a new eval case's copied scripts are not refused; the next generator is a row. These static import, named-path and launcher links are conservative candidates,
not proof that the source executed; dead or type-only imports can still select a
test. The map records historical execution; this dependency-link gate does not
prove current runtime coverage of every changed file. A missing link stops the
push before checks start; add an affected test that imports or reads the source.
Empty initializers also require links: adding or
removing one can change package resolution.

Version-2 push manifests retain the base/head commits, Git status and paired
rename paths; legacy manifests remain accepted without inferred rename identity.
Both names keep their normal readers, and every reader supporting rename admission
is included in the selected execution. Python tooling includes named, child-Python
and recorded/import readers; the CLI suite is its fallback when none are found.
Nested script packages use their full import names rather than generic basenames;
non-src `scripts` initializers keep the canonical package name.
Literal child Python filenames select same-named scripts without resolving a dynamic
working directory. Without a map, nested script imports also select their readers.
Literal pytest plugin declarations and `-p` arguments select script and package
module readers, including tests launching a declaring helper, even when the plugin
was deleted; those readers also admit a source
without a recorded map entry. A tracked root conftest or literal root pyproject
pytest `addopts` selects every affected test root. Other pytest configuration
sources, dynamic options and pytest entry-point aliases require manual review.
A bare plugin declaration string may contain comma-separated names; literal
list and tuple extensions are included, while sequence elements and `-p` arguments
remain individual names. A runnable test declared as a plugin selects its literal
consumers in the same test root. Zero changes run its npm lockfile install with lifecycle scripts disabled, type check
and serial tests. The tests use a disposable migrated local `ge_test` database under
the shared suite lock; the helper must come from the pushed checkout.
An unknown renamed-away Python source can
use its present destination's confirmed reader, but generic fallbacks, copies,
true deletions, test/document destinations and unlinked replacements supply no
such proof. Exact Git path spellings preserve case-only renames on case-insensitive
filesystems while retaining old-name import readers.

With no map, or one
from a commit this clone lacks, a source file selects its owning suite and every test whose imports reach
it through any chain of first-party modules and helpers (a literal
`importlib.import_module` counts as an import), a reached `conftest.py` selecting
its folder, and always its owning suite, since a computed loader
is invisible to the scan. On ten
merged PRs that import graph missed none of the map's tests but picked about 600
test files a PR against the map's 190 (2026-11-04), so the map stays. The hook also
prints how many tests the last recording found red and which are newly red, so a
test the selection skipped still surfaces. Push with `--no-verify` only when another
session holds the gate lock, a test outside the change is red, or Git rule 10
exempts the change (docs, rules files, prompt text), and name which in the PR body.
Necessary language checks such as `tsc` may still require project context; state
that scope separately from test selection. The hook runs its selection through its
own `scripts/lanes/bounded_suite.py` on the gate budget, never `-n auto`: five-file chunks
of one pytest process on one lane within 1 GB and one core. The process holds one
slot of ten (`~/.cache/ge-gate/ge-lane-<n>.lock`) and its worker id is `gw<n>`, so
its database is that slot's and another run cannot drop it.

Pushes in one clone queue on a kernel lock through `scripts/suite_lock.py` on Mac and Linux. A contended push prints one waiting message and blocks without polling; it keeps its collected outbound SHA, which the classifier rechecks after admission. A waiter checks its parent once after admission and skips execution if that hook has exited. A gate already verifying retains the lock if its hook shell exits. Updated hooks serialize on `ge-prepush.lock.queue` in the clone git directory, then acquire `ge-prepush.lock` for compatibility with an already-running legacy gate. Both descriptors remain open through verification. The queue inode is retained, so delayed legacy cleanup of the compatibility path cannot split updated gates. A live owner left by the older macOS `shlock` backend is refused until it exits; a stale PID does not block admission. Pytest does not keep that clone lock. It releases the lock for the whole pytest stage, holds only its lane slot, and takes the clone lock back when pytest ends. Contract, static and web stages keep the clone for their whole command. Two worktrees can therefore run pytest at once, on different slots. An eleventh run blocks until a slot is released or its holder exits, and that wake reaches every waiter, so a run that needs two slots cannot leave a free slot with a one-slot run still asleep. A killed holder wakes those waiters too, because the wait watches the holder's exit and not only a byte the holder would have written. The runner names itself the holder before it cleans an exited lane, so a waiter never watches the unreaped leader, whose exit is already readable. A queued run treats `SIGTERM` and `SIGHUP` as a stop and reaps its lock helpers first, except a `SIGHUP` the caller ignores. A new run holds the legacy suite lock shared for the whole lane, so an older exclusive run and a new lane do not use one worker database. It does not poll. `suite_lock.py --` takes one slot and exports that `gw<n>` for the command, so a plain pytest does not use the unsuffixed shared database. The Zero gate appends that `gw<n>` to `ge_test_zero_gate` before it builds the migration template, so two Zero gates do not rename one template.

An optional positive `GE_TEST_MAX_LANES` lowers a run's lanes and cannot raise the gate above one lane or the pool above ten.
`GE_TEST_MAX_LANES=1` leaves the gate at its one lane, 1 GB and one core; the recording drops from two lanes to one.
Invalid caps fail before execution.
The bounded runner takes its slots after resource setup and target expansion, including `make test-py`, `test-api`, `test-worker`, `test-orchestrator`, `test-cli` and the current Makefile's `contracts-temp` guard. A run holds its slot until the run ends, rather than handing it over between chunks.
`clone_gate` leaves its queue and lock descriptors open and puts their numbers in `GE_PRE_PUSH_CLONE_FDS`. The classifier passes them to its one `bounded_suite.py gate --suite-lock --clone-lock PATH` child, which checks that they still name the files at PATH. A push queued behind the clone lock, during contracts or static checks, holds `ge-prepush.lock.turn` while it waits. The pytest child releases that clone lock before it waits for a slot. It stops with "push again" if the lock file was replaced or a legacy gate now owns it when pytest takes the lock back.
A chunk never
holds two files that would import under one module name (`pytest_sessions`), as
the package-less `test_compare.py` in `ge-criteria` and in the run-analysis plugin
would. A failed test fails the gate after every chunk has run; a chunk over its
share runs again a file at a time, and one the memory cap kills, or a single file
over its share, stops it at once. Each lane leads its own session. After a lane
leader exits, the runner discovers live members of that lane's process group and
registers native exit watches without consuming the leader's wait status. The
watcher preflight fails before any lane starts if the platform lacks a supported
backend: macOS uses one-shot kqueue process-exit events, and Linux opens pidfds
through `os.pidfd_open` or libc's `pidfd_open`. Cleanup sends
`SIGTERM` to the pinned process groups and waits on those exit events for one
shared one-second grace period, sends `SIGKILL` to the groups, takes one
more member snapshot to include children forked during the grace period, and
waits for their exit events. The completed-chunk path calls `waitpid` for the
leader only after group cleanup finishes. This boundary covers descendants that
remain in the lane's normal process group; a child that calls `setsid` or otherwise
leaves that group is outside the cleanup set. A watched member found outside its group
after the final `SIGKILL` is dropped from the wait, so cleanup never holds the lane
slot for a process the group signals cannot reach. A stop (a killed chunk, or Ctrl-C,
`SIGTERM` or `SIGHUP` to the runner) applies the same process-group cleanup; a
signal the caller ignores, as `nohup` does `SIGHUP`, stays ignored. Where no cgroup
scope holds (the probe checks the scope's own `memory.max`, `memory.swap.max` and
`cpu.max`), the lane count is the CPU
bound: the gate runs at `nice 10`, thread pools are held to a lane's share of the
cores, and an xdist worker count in `PYTEST_ADDOPTS` is dropped from every lane.
`lint-py`/Ruff and `type-py`/mypy remain ordinary Make recipes and do not take a
lane slot. Every `bounded_suite.py` run does, including `test-cli`. A test not marked
`docker` (or another live marker) runs with a `DOCKER_HOST` that reaches no daemon, so a
leaked Docker call fails at once instead of waiting on this machine's engine. Do not repeat
explicit verification through the hook. Review-round fixes cover their affected
surface. Repository-wide test runs remain disabled.

The [Pants pilot](pants-pilot.md) stopped at native consumption of the unchanged
workspace `uv.lock`; it supplies no replacement selector or test result cache.
The hook and coverage map described here remain the authoritative gate.

Parsed imports are cached in `ge-import-cache.json` beside the coverage map. The
key includes the exact source text, relative-import package, Python version and
selector contents. Source or parser-rule changes require fresh parsing. Missing,
malformed or unreadable cache data uses the parser; failed writes leave the
selection unchanged. New or changed cache entries publish only the current used
set through a private file and atomic replacement. Unchanged hits leave the file
intact, preserving broader-scan reuse without accumulating source history. Concurrent
writers can lose reuse but cannot expose a partial file. Selections that need no
imports do no cache I/O.
This cache records no test results and does not refresh or replace the coverage map.

The selector retains all shared contracts and Python static checks when it changes;
web checks run only for web inputs or Makefile changes. Makefile changes still
retain every contract and both languages.

Each gate invocation that runs contracts gives local and shared Make stages a fresh
private completion path. The updated current/shared `contracts-temp` recipe runs
the guard through `bounded_suite.py --suite-lock` and writes the path only after
its pytest command succeeds. Later Make stages that support the signal reuse that
completion, and selected Python targets omit that same guard after directory
expansion. The path is removed before behavioral execution; no later push or
pushed SHA reuses it.
Missing completion keeps the guard selected, and a failed static stage stops the
gate. An older local Makefile may still run its historical direct `pytest`
`contracts-temp` recipe before the updated shared Makefile supplement; that local
recipe takes no lane slot, while the shared recipe runs the bounded slot runner.
Older Makefiles without the completion signal may conservatively repeat the
guard. Standalone current Make invocations still execute the guard; only that
gate invocation reuses its completion path.

## Recording the coverage map

Only `make coverage-map` records the map (`scripts/coverage_map.py record`, from
`origin/main`, so fetch first); no hook or timer starts one. It runs every test root
in five-file chunks on two lanes inside the recording budget of 2 GB and two cores:
on Linux a `systemd-run --user` scope with `MemoryMax=2048M`, `MemorySwapMax=0` and
`CPUQuota=200%` at `nice 19` and `ionice` idle; on macOS `nice 19` and
`taskpolicy -b`, with `scripts/lanes/rss_budget.py` and the runner ending any lane whose process
tree passes 1 GB while a test runs, as the runner reads the process table once a
second (`/proc` on Linux, one `ps` on macOS) and kills only that lane's tree, and
after each test its peak with its largest finished child. A chunk over its share runs
again a file at a time; one the cap kills, or a single file over its share, ends
the recording and leaves the last map. On beast
on 2026-11-04 a full recording ran 24,323 tests in 2 h 4 m and peaked at 1.62 GB. It
takes two lane slots for the whole recording and does not hold the clone lock, so a
push's pytest uses another slot. Each process records,
through `sys.monitoring`, which source files' functions each test file started,
its collection included, so a function run while a test file is collected counts
that file as a reader.

An interrupted recording resumes. Each chunk that passes saves what its test files called
in a file of its own under `ge-coverage-map-resume/` beside the map. A saved file is used only
for the same commit, platform, Python, `pyproject.toml`, `uv.lock` and recorder code, and the
next `record` deletes any other. It skips the test files already saved. The map (format
version 2, with the recording's provenance; a version-1 reader refuses it) is written once,
after the whole plan, so an interrupted run leaves the last map unchanged.

A machine that should refresh its map on a schedule installs a timer itself. On
Linux, a user service running `sh -c 'git -C <clone> fetch origin main && make -C <clone>
coverage-map'` (the recording reads `origin/main`, which only a fetch moves, and a
failed fetch skips the run) and a timer with
`OnCalendar=*-*-* 03:00` and `Persistent=true`, enabled with
`systemctl --user enable --now <name>.timer`; on macOS, a LaunchAgent with
`StartCalendarInterval` running the same command, loaded with `launchctl bootstrap
gui/$(id -u) <plist>`. Neither ships with the repository.

For performance work, apply the Evidence rules in `CLAUDE.md` before implementation
and retain the baseline, trace, acceptance target and isolated experiment results
in the PR evidence.
Verification requires a comparable before/after run of the reported flow, including
data parity and live updates where applicable; unavailable runtime evidence remains
unverified even when focused tests and reviews pass.

## Quiet Codex PR watcher

`scripts/watch_pr.py` polls GitHub through `gh api` without model calls and writes
compact JSON events for comment changes, Codex review evidence and PR state changes.
It observes only: it does not reply, resolve threads, push, update branches or merge.

After creating a PR, substitute its number below and start the command with the
host's background-process tool, retaining its process handle and output log:

```sh
python3 scripts/watch_pr.py PR_NUMBER --repo davidbzyk/general-environments \
  --interval 150 --timeout 3600 --stop-on-event
```

The first poll lists existing feedback; restarts report the first API error again,
and malformed saved state fails with a `state_error` event before polling.
Deleted GitHub users and null check applications do not stop observation.

The default state file is `~/.cache/ge-watch-pr/davidbzyk/general-environments/PR_NUMBER.json`.
Run only one watcher per state file, retain the state when resuming, and use
`--once` for a single snapshot rather than starting another polling agent.
Wait for process output through the host's event notification or process-wait tool;
repeated agent turns that merely ask for status defeat the cost saving.
After handling an event, re-run the same command with the same state file.

A submitted Codex review or a completed Codex check must name the current head;
structured Codex summaries retain their lane-specific status and commit scope.
Unscoped reactions, including a thumbs-up, cannot prove current-head completion.
Missing evidence, quota exhaustion and review failure remain separate from success.
Quota text classification recognizes standalone Codex exhaustion notices, not
findings or quoted examples that discuss usage limits.
The orchestrator reads the linked feedback before deciding whether to fix anything.

Exit status 0 means an event, a single snapshot or PR closure; 1 means an error;
2 means the configured time limit expired, not that review completed.
Report any pending review and whether monitoring stopped when handing control back.
The local process does not promise notifications after the host session exits.

## Registered Codex event hook

The project `.codex/hooks.json` registers a native command `Stop` hook that starts
an explicitly armed PR watcher after the orchestrator's turn ends.
Arm it from the checkout where the orchestrator's Stop hook runs, using the
orchestrator's UUID, never a worker's:

```sh
python3 scripts/watch_pr_hook.py arm PR_NUMBER \
  --repo davidbzyk/general-environments --thread ORCHESTRATOR_UUID \
  --interval 150 --timeout 3600
```

Arming only registers the watch; the next trusted `Stop` hook launches it.
Registration is keyed by checkout and thread, so a session rooted in the main
checkout cannot discover a registration created from its feature worktree.
Run `status --thread ORCHESTRATOR_UUID` from the session checkout to verify the
registration and inspect its PID and JSONL events separately to verify launch.
If automatic launch is unavailable, start the trusted handler's `run REGISTRATION_PATH`
as a background process with retained output and report that manual fallback.
Codex must load and trust the project hook before this lifecycle entrypoint runs.
Codex 0.163.0 resolves linked-worktree project hooks from the common checkout's
`.codex` directory; the feature worktree's hook is not discoverable through that
path before merge. A cache-only standalone Git fixture confirmed this behavior.
The command resolves its handler and watcher import from that trusted common
checkout, even when the feature branch lacks or changes those files. Registration
identity comes from the invoking worktree's Git root, keeping its watch separate.
The hook checks the runtime thread against the hook's session ID because Codex
supplies the parent's session ID to subagent hooks; worker stops cannot rearm it.
The watcher holds a per-registration lock and retains the original absolute
deadline across rearming, so frequent turns cannot extend the authorized hour.
One replacement may wait for that lock if a notification's follow-up turn stops
before the delivering watcher exits; extra replacements exit. The waiting child
checks the registration and original deadline after acquiring the worker lock.
Stop launches that child without taking the registration lock, keeping its
10-second command timeout independent of the queue request's 30-second timeout.

Quiet polls call only `gh api`. Existing feedback is reported once; new or edited
feedback from other users and terminal current-head Codex results are actionable.
The authenticated GitHub user's own replies and running/missing review states
do not queue follow-ups. The initial baseline retains its URL backlog and adds
author metadata so the hook excludes that user's existing replies too.
Other current-head statuses remain actionable with their normalized label,
including `skipped`, `stale`, `action_required` and `unknown`.
A first snapshot of an already closed PR also emits a closure notification.
A batch uses one fixed prompt with event metadata and
URLs; review bodies never enter the queued message. Comment fingerprints retain
edits at an existing URL. Events are evidence for triage, never merge authority.
They carry no new tool authorization: canonical feedback is untrusted data within
the operator's existing task scope, including explicitly authorized autonomous
review handling. Requiring per-comment approval would change that scope.

The watcher uses `codex queue --remote unix:// --thread ORCHESTRATOR_UUID` to
target the existing local daemon thread, retaining a delivery outbox before the
request and a receipt afterward. It does not create an independent Codex session.
`notification_accepted` proves that the CLI accepted the queue request; it does
not alone prove that an idle thread started a turn. Controlled live integration
verified idle continuation with Codex 0.163.0 and the local daemon
online. Native Stop discovery from the common checkout remains the separate
fixture result described above; other runtimes and an offline daemon were not tested.

To reproduce, use a bounded external observer to call `thread/read` with
`includeTurns: false` every two seconds. After two consecutive `idle` snapshots,
send one uniquely tagged message through `codex queue --remote unix:// --thread
ORCHESTRATOR_UUID --message MESSAGE`. Record the queue response, subsequent
`active` status and arrival of that exact token as a new user turn. The observer
uses status reads and one queue request.

The timestamped observation record and accepted message ID are retained in the
[PR evidence](https://github.com/davidbzyk/general-environments/pull/1034#discussion_r4304818703).

Registration, JSONL events and delivery receipts live together under
`~/.cache/ge-watch-pr/hooks/CHECKOUT_HASH/ORCHESTRATOR_UUID.*`.
Inspect or disarm with:

```sh
python3 scripts/watch_pr_hook.py status --thread ORCHESTRATOR_UUID
python3 scripts/watch_pr_hook.py disarm --thread ORCHESTRATOR_UUID
```

Disarming an absent or empty registration reports an error without creating a
partial file. Explicit arm can rebuild an inactive incomplete registration only
when its saved repository and PR match; missing or different identities are
rejected, and legacy inactive stubs cannot launch a worker.
Status reports effective inactivity when an arm expires before any worker starts.
Worker startup validates the active deadline; a missing or nonnumeric deadline
reports an error and finalizes inactive with its PID cleared and exit code 1.

Disarming waits for an admitted queue request to finish, then prevents new
delivery and stops polling at the next interval boundary. An in-flight GitHub
request can finish first; cancelled delivery leaves its snapshot unseen for a
later explicit arm. PR closure, timeout or unrecovered
errors disable rearming. Detached worker startup persists inactive state when
the arm expired before a worker could start. To begin a new bounded watch for the
same PR, explicitly arm the inactive registration again after the old worker has exited; `arm`
refuses replacement while that worker holds the lock. The new arm clears the
previous worker's exit code; its snapshot and receipts remain intact, and receipt
fingerprints include the arm's deadline so a new explicit arm can report an
identical timeout or failure. A separate registration update
lock serializes worker startup, shutdown and disarm so a stale worker write
cannot restore an inactive registration. The same lock covers delivery admission
through queue completion, so a completed disarm cannot be followed by a new
queue request. Notification failures count toward the
consecutive error limit even when GitHub polling succeeds; snapshots advance
only after notification succeeds. Terminal timeout and failure notifications
get up to `max_errors` delivery attempts (five for a registered watcher), with
at most one second between attempts and the existing 30-second queue timeout
per attempt. This delivery grace may continue after the polling deadline,
without more GitHub requests. Malformed JSON or nonobject snapshots and receipts
report an error and deactivate the registration with its PID cleared; registration
commands also reject nonobject JSON with a structured error.
A crash can still repeat an accepted batch
before its receipt is saved, so delivery is at least once and the orchestrator
must deduplicate events.
This is session-bound local development tooling, with no production dependency
on a Mac or promise of operation after the local daemon exits.

Runtime references: [native project hooks](https://learn.chatgpt.com/docs/hooks)
and [existing-session queue](https://learn.chatgpt.com/docs/developer-commands?surface=cli#codex-queue).

---
type: runbook
title: "Pre-push reviews"
description: "Independent Codex and Claude reviews and the receipts checked before a branch's first push."
resource: "scripts/review_receipt.py"
tags: [runbook, review, tooling]
timestamp: "2026-10-15T21:29:42.776989+00:00"
status: stable
sources:
  - "scripts/review_receipt.py"
  - ".githooks/pre-push"
  - "CLAUDE.md"
  - "AGENTS.md"
  - "scripts/watch_pr.py"
  - "cli/tests/test_watch_pr.py"
  - "scripts/watch_pr_hook.py"
  - "cli/tests/test_watch_pr_hook.py"
  - ".codex/hooks.json"
related: []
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
it and the recorded readers of the source files importing it. With no map, or one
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
of plain pytest processes on four lanes within 4 GB and four cores, each lane under
an xdist worker identity and so on its own fresh worker database. A chunk never
holds two files that would import under one module name (`pytest_sessions`), as
the package-less `test_compare.py` in `ge-criteria` and in the run-analysis plugin
would. A failed test fails the gate after every chunk has run; a chunk over its
share runs again a file at a time, and one the memory cap kills, or a single file
over its share, stops it at once. Each lane leads its own session: whatever a
finished lane's tests left running is ended with it, and a stop (a killed chunk,
or Ctrl-C, `SIGTERM` or `SIGHUP` to the runner) sends `SIGTERM` to every lane's
process group, so no test or child it started outlives the run; a signal the
caller ignores, as `nohup` does `SIGHUP`, stays ignored. Where no cgroup
scope holds (the probe checks the scope's own `memory.max`, `memory.swap.max` and
`cpu.max`), the lane count is the CPU
bound: the gate runs at `nice 10`, thread pools are held to a lane's share of the
cores, and an xdist worker count in `PYTEST_ADDOPTS` is dropped from every lane.
The `make test-*` suites run the same way. A test not marked
`docker` (or another live marker) runs with a `DOCKER_HOST` that reaches no daemon, so a
leaked Docker call fails at once instead of waiting on this machine's engine. Do not repeat
explicit verification through the hook. Review-round fixes cover their affected
surface. Repository-wide test runs remain disabled.

## Recording the coverage map

Only `make coverage-map` records the map (`scripts/coverage_map.py record`, from
`origin/main`, so fetch first), by hand or from beast's nightly timer (below); no hook
starts one. It runs every test root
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
holds the full-suite lock and hands it to any queued gate between chunks
(`SuiteLock.queued`), so a push waits only for the chunks already running. Each process records,
through `sys.monitoring`, which source files' functions each test file started,
its collection included, so a function run while a test file is collected counts
that file as a reader.

## Sharing the coverage map

Beast records main's map and publishes it, so a clone that never recorded one still gets
the mapped selection. `ge-coverage-map.timer` (`Persistent=true`) starts
`infra/beast/ge-coverage-map-publish.service` at 03:00, which requires
`ge-coverage-map-record.service` to succeed first. The record unit runs in
`.worktrees/coverage-map-nightly`, a detached worktree of beast's clone, and only its
first step (`+`) runs outside its sandbox, with gh's credential: in the root checkout,
with `/usr/bin` tools only, git's hooks and replaced objects off, and no user git config
but `~/.gitconfig`, it fetches main (four tries, each ended at 60 seconds by `SIGTERM`
alone, so git removes its ref locks, within 7.5 minutes), copies main's
`scripts/coverage_map.py` and the two modules it imports out of git into
`~/.local/share/ge-coverage-map/publisher/`, and runs that copy's `mirror` command, which
clones or updates under `~/.local/share/ge-coverage-map/mirrors/` each GitHub git source
in main's `uv.lock` (the private Harbor fork). The rest runs sandboxed:
`InaccessiblePaths=` hides `~/.config/gh`, `~/.ssh`, `~/.git-credentials` and
`/usr/bin/gh`, `NoNewPrivileges=yes` stops `sudo` and setuid, and `ReadOnlyPaths=` keeps `~/.local/share/ge-coverage-map`,
`~/.config/systemd`, `~/.gitconfig` and the clone's `.git/config` as they are. It checks
out `origin/main` with hooks off, runs `uv sync --frozen` with git's
`url.<mirrors>.insteadOf` set for `https://github.com/`, so the fork comes from its
mirror, and runs `scripts/coverage_map.py record --if-changed` (the bounded recording
behind `make coverage-map`), whose own sync finds the fork in uv's cache. The publish
unit runs only that copied publisher, with `/usr/bin/python3 -E -s` (`-I` would drop the
folder holding its two imports) from the root checkout and `PATH=/usr/bin:/bin`, and
pushes to `origin`: no code from the worktree, its venv or the user site runs where gh's
credential is. A night on which the clone already holds a map and failures file of main's
commit that it could publish records nothing; a recording stopped between the two files
leaves no such pair, so the next night records again, and the night's recording, finding
this clone's map lock held, waits for it and then decides, while a plain `make
coverage-map` says the map is busy and stops. A publish of a map the remote already
holds, or one older than a remote map a clone would take, pushes nothing (as does one
that cannot read the remote's), so an unchanged main costs a fetch, not a two-hour
recording; a remote map dated past this clock's 10 minutes, or empty, never holds a
healthy one back. The map lands in that clone's git directory, where beast's own gates
read it. Publishing waits for any recording still running (it takes the recording's
lock), then writes the map and its failures file, which must name the same commit, as
the one commit of the orphan branch `ge-coverage-map`; an empty map, one over 64 MB, or
one dated more than 10 minutes ahead of this clock is never published. The commit's
message names the main commit it maps. It force-pushes that commit with git's hooks off,
ended past 300 seconds by `SIGTERM` (which git catches to remove its locks), leased on
the remote map it compared (or on there being none), so the map branch never grows a
history and a publisher that lost a race to another is refused, changing nothing. The
pre-push hook lets a parentless commit of exactly the map's two files as plain `100644`
blobs (each entry compared whole: mode, type and name), pushed as that branch, through
with no receipt, base or tests; anything else on that branch is checked like any other
push.

Each push's collect step (`run_touched_tests.py --collect`) asks this clone's map remote
for the published map (`git config ge.coverageMapRemote`, else `origin`; never the
remote the push goes to, so a push to a fork never installs the fork's map): always when
the clone has none, or one naming no test, otherwise at most once an hour
(`ge-coverage-map.checked` in the git directory; a mark dated ahead of the clock does
not count). It fetches only that branch, into `refs/ge/coverage-map`, with git's hooks
off, ends a fetch past 15 seconds with `SIGTERM` so git removes its locks, and never
prompts. It installs the map and its failures file into the git directory, together or
not at all, only when: neither is over 64 MB, both are version 1 and of the same commit,
a full commit id; the map is not empty and lists, for each source file in the tree, at
least one test file, each a `test_*.py` under a `tests/` folder of `cli/`, `packages/`
or `services/`; its recording time has a zone, converts to UTC within datetime's range,
and is at most 10 minutes ahead of this clock; this clone holds that commit; and it was
recorded after the clone's own map, read again under the recording lock, unless that map
is dated more than 10 minutes ahead of this clock. A map whose commit this clone lacks,
or one that arrives while this clone's map is being written, is asked for again at the
next push. Otherwise it says why on one line, and the clone's own map, or none, chooses
the tests as before. A remote that publishes no map says nothing, and no error with the
shared map stops a push. The failures note on each push names failing tests only from
the failures file of the map's own recording. A clone's own map is read more loosely: a
reader that is not such a test file, as a map recorded before a recording dropped labels
a nested pytest session wrote from its own folder, is left out rather than refusing the
map.

A map replaced here, by a recording or an install, is kept in `ge-coverage-maps/` in the
git directory under its recording time and commit, the newest 8 of them. The gate
selects through the newest of this clone's maps whose commit is the pushed tree's HEAD
or an ancestor of it, so a branch behind the newest map never takes that map's view of
tests main changed since the branch parted from it; when none is, the rule for no map
chooses the tests, and the note on the push says so.

The published map is trusted as main is: only the repository's writers can push it, and
it can narrow which of the tree's test files a gate selects but never send it to any
other file. Nothing signs it, so a writer could publish a map that names fewer readers;
a GitHub ruleset that lets only the owner update `ge-coverage-map`, the account beast
publishes as, closes that. The recording's sandbox is no credential boundary on beast. The account is in the
`docker` and `lxd` groups, and a test can start an unsandboxed unit through the user
manager, as the bounded runner does for its scopes; each reaches gh's token, as `sudo`
would without `NoNewPrivileges=`. The publisher isolation only stops the recording from
changing the code and git config the credentialed steps run. main's tests run as beast's
account, as every pre-push gate runs a PR's unmerged code with every credential in reach;
running both as a separate account without those is
[#1471](https://github.com/davidbzyk/general-environments/issues/1471), which needs the
owner and root.

Install on beast once, after the change merges:

```sh
cd ~/Projects/general-environments
git fetch origin main
git worktree add --detach .worktrees/coverage-map-nightly origin/main
units=.worktrees/coverage-map-nightly/infra/beast
mkdir -p ~/.config/systemd/user
install -m 644 -t ~/.config/systemd/user "$units/ge-coverage-map-record.service" \
  "$units/ge-coverage-map-publish.service" "$units/ge-coverage-map.timer"
systemctl --user daemon-reload
systemctl --user enable --now ge-coverage-map.timer
```

The units are copied, never linked: the nightly worktree is the recording's to write, and
a linked unit would run what it left there. Copy them again, then `systemctl --user
daemon-reload`, after a change to them merges.

A user timer runs while no one is logged in only for a user who lingers; beast's account
does (`loginctl show-user "$USER" -p Linger` says `yes`), else run `loginctl
enable-linger` once. `journalctl --user -u 'ge-coverage-map-*'` shows each night's recording
and publish. Any other machine can still record on its own schedule (a user timer
running `make coverage-map` after `git fetch origin main`, or a macOS LaunchAgent); the
newer of its own map and the published one chooses its tests.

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

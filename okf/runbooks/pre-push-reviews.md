---
type: runbook
title: "Pre-push reviews"
description: "Independent Codex and Claude reviews and the receipts checked before a branch's first push."
resource: "scripts/review_receipt.py"
tags: [runbook, review, tooling]
timestamp: "2026-12-15T07:21:33+00:00"
status: stable
sources:
  - "Makefile"
  - "cli/tests/test_ci_gate.py"
  - "cli/tests/test_ci_timeout_guard.py"
  - "cli/tests/test_contracts_terraform_socket.py"
  - "cli/tests/test_gate_check_reuse.py"
  - "cli/tests/parser_install.py"
  - "cli/tests/test_polling_parser_setup.py"
  - "scripts/polling_parser_install.py"
  - "scripts/repo_scans.py"
  - "scripts/review_receipt.py"
  - "scripts/run_touched_tests.py"
  - "scripts/test_hosted_pair.py"
  - "web/eslint.config.mjs"
  - "web/eslint-rules/tile-card.mjs"
  - "scripts/terraform_roots.py"
  - "scripts/compile_graph.py"
  - "scripts/run_zero_tests.py"
  - "cli/tests/test_zero_node_checks.py"
  - "scripts/import_cache.py"
  - "scripts/surface_map.py"
  - "packages/ge-okf/src/ge_okf/surface.py"
  - "scripts/lanes/bounded_suite.py"
  - "scripts/lanes/lane_plugin/rss_budget.py"
  - "scripts/lanes/lane_plugin/lane_share.py"
  - "scripts/lanes/lane_plugin/skip_report.py"
  - "cli/tests/test_bounded_suite.py"
  - "cli/tests/test_bounded_suite_cleanup.py"
  - "cli/tests/test_bounded_suite_lock.py"
  - "cli/tests/test_bounded_suite_skip_report.py"
  - "cli/tests/test_surface_map.py"
  - "cli/tests/test_prepush_scope.py"
  - "cli/tests/test_repo_scans.py"
  - "cli/tests/test_review_rebase.py"
  - "cli/tests/test_web_gate_selection.py"
  - "cli/tests/test_compile_graph.py"
  - "cli/tests/test_script_package_selector.py"
  - ".githooks/pre-push"
  - "scripts/suite_lock.py"
  - "scripts/gate_temp.py"
  - "cli/tests/test_gate_temp_group_probe.py"
  - "cli/tests/test_gate_temp_cleanup.py"
  - "cli/tests/test_prepush_queue.py"
  - "cli/tests/test_pre_push_fast.py"
  - "cli/tests/test_clone_handoff_mocked.py"
  - "cli/tests/test_repo_tooling.py"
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
  - "scripts/merge_check.py"
  - "cli/tests/test_merge_check_decisions.py"
  - "images/control-plane/Dockerfile"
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
Claude Code sessions run the `/review high` command in CLAUDE.md Git rule 6 on Sonnet
5.5. It removes the Agent tool so the review stays one session, and loads only project
settings so it starts without the user-level skill catalog. Start the
command in the background and watch its output. Reviews already running continue
with their original CLI.

The Codex runner refuses a dirty tree or an empty branch diff. It resolves the
reviewed head and the merge base with origin/main, then invokes
`codex exec review --base` with explicit model and reasoning settings, no sandbox and no
user configuration. Codex's read-only sandbox cannot start inside a container, where each
command failed and the review still ended as completed (2026-12-28). The native JSONL
stream remains in `.review/`.
After a successful exit, it rechecks the head and clean tree and writes a separate
Codex invocation receipt with the command, model, effort, commit scope, exit code,
transcript path and SHA256 hash. A failed or interrupted run retains its transcript
without issuing a receipt.

An alert-triage actor (2026-11-11, PR 1773) does not run either command. The fixer hands
the diff to its `reviewer` subagent, and the executor hands it to a Sonnet 5.5 Agent
subagent. Each then records the findings with its skill's `finish review` as an
`agent-review-v1` receipt in `.review/<head>.json`. The receipt holds the model, the head
and base SHAs, `status` and the `findings` array. `review_receipt.py` accepts it on the
same Sonnet or Opus 5.5 models, for a full head SHA that is not the merge base.

The hook judges a receipt with `scripts/review_receipt.py` from the pushing checkout,
because that checkout's `CLAUDE.md` decides what its session writes. A branch with no
copy of the script gets the one beside the hook.

A completed review still covers its rebased head when each head's changes against its
own merge base with the push's remote main have the same handwritten paths, modes and
whitespace-sensitive edits and three lines of surrounding context. Offsets can move;
changed context requires a new review. An edit moved between identical three-line
contexts can still match the receipt. Markdown is left out of the comparison, since a
Markdown-only push needs no review. Generated files from the selector's
generator-owned trees may differ only when that tree's generator test is selected for
the pushed head.

When the whole diffs differ (STA-476), every reviewed commit must reappear in the push
in the same order with the same edits under that comparison. Commits that change only
Markdown are skipped. A pushed commit that matches no reviewed commit is accepted when
it comes after the last reviewed commit, as a review fix does. Before that point, such
a commit is accepted only when the remote-tracking branch the push is stacked on
already holds it, as it holds a rebased parent's own commits. The hook passes the
pushed ref and remote (`GE_REVIEW_LOCAL_REF`, `GE_REVIEW_REMOTE`). The checker takes
the stacked branch from the branch's `gh-merge-base` setting, else from its upstream
while that names another branch on the pushed remote. Git sets that upstream when a
branch is cut from `origin/<parent>`, and `push -u` replaces it only after the hook has
run. With neither, or from an older hook, an unmatched commit before the last reviewed
one is refused. A push of `HEAD` is read as the branch HEAD names. The checker trusts
the stacked remote-tracking ref as last fetched, even when its branch was deleted on
the remote and never pruned. A child whose parent was squash-merged into main before
the child's first push is refused, because the parent's reviewed commits no longer
appear in the push. This commit match refuses a merge commit in either range. The
whole-diff match above does not, because it compares only the net edits, so a merge
that leaves them as reviewed brings in nothing unreviewed. A missing commit or a
failed comparison requires a new review. The existing rule also accepts a reviewed
commit still in the push and ahead of its base.
<!-- Review finding (PR 3597) shown invalid: "split the runbook before it crosses 1,000
lines" is the reviewer's own cap; Code rule 12 forbids a length cap with no recorded incident. -->
The generated-file exception requires the updated shared hook: an older hook does not
provide its test selection, so the first push of this change uses its reviewed head.

The hook hands every push to the `pre-push` task in the `mise.toml` beside it
(`mise run pre-push`), which finds the interpreter uv gives that checkout's
`.python-version` and runs the hook's checks with it from the pushing checkout, so none
of them runs on the calling shell's `python3` and PATH is left alone. For that push
the hook trusts the `mise.toml` of its own checkout, so a worktree needs no
`mise trust`, and installs none of its pinned tools. It refuses a push when mise is not
installed. mise forwards SIGTERM and SIGHUP to the hook, and a terminal's Ctrl-C reaches
it directly; a SIGINT sent to mise's process alone depends on mise's own Ctrl-C handler.

An SSH push needs a keepalive (#2496). git connects to the remote and reads its refs
before it runs the hook, then leaves that connection idle while the gate runs. GitHub
closes an idle SSH connection after about six minutes (361 s, measured 2026-11-21, where
`ServerAliveInterval=60` held one open for 900 s), so after a longer gate the hook
passed, git was killed by SIGPIPE writing the pack (exit 141, with no `failed to push
some refs` line), and nothing was pushed. The hook's first stage refuses a push to an SSH
URL (`ssh://`, `git+ssh://` or `user@host:path`, IPv6 hosts included), before mise or any
lane starts, when `scripts/ssh_keepalive.sh` finds no keepalive. For the ssh command git
runs (`GIT_SSH_COMMAND`, else `core.sshCommand`, else `GIT_SSH` when it is set, else `ssh`),
the check follows `GIT_SSH_VARIANT` or, when that is unset, `ssh.variant`. `auto` and an
unset variant keep basename detection. `ssh`, and any other value, is asked for `-G` as
OpenSSH. `simple`, `plink`, `putty` and `tortoiseplink` are not asked. A simple command is not passed by the default ssh config, including when its first word is not `ssh` (`env ssh -F <file>`): only a `ServerAliveInterval` written in that command counts. With no command set, that default ssh config still counts, and install-hooks does not replace it. A URL-form host
(`ssh://`, `git+ssh://` or `ssh+git://`) is percent-decoded before the host and port are
split, as git decodes it (`github%2ecom` is `github.com`, `%3a` is the port colon, `%00`
stays because git leaves it, a decoded newline is kept, including one at the end of
the host, and an encoded slash ends the
host: `localhost%2facme` is `localhost`, measured 2026-11-21); an scp-form host is not. Only the answer to `ssh -G [-p <port>] -- <host>` counts. That answer
reads the command's own `-F` and `-o` and the URL's port, and OpenSSH keeps the first
`ServerAliveInterval` it is given, so `-o ServerAliveInterval=0 -o ServerAliveInterval=60`
sends none and is refused. An interval counts only above zero and under that 361 s cutoff,
so `ServerAliveInterval=600` is refused too. A command whose first word is not `ssh`, such
as `env ssh -F <file>`, is asked for `-G` itself when the variant says to, so the file it
selects decides. git never asks `plink`, `putty` or `tortoiseplink`, and neither does the
check. The probe's process group is sent TERM at 5 s and KILL one second later if it is still
running (locking-wrapper stall, #2516, 2026-11-21: `ssh -G` took 0.008-0.010 s, and a
wrapper holding its lock never returned), so a program that ignores TERM cannot hold the
push. The deadline stays armed after the leader exits, including when it exits before
TERM, so a grandchild that still holds the probe's output is killed too. An empty group
is not signalled, because its id can be reused. SIGINT, SIGTERM or SIGHUP to the supervisor kills that group before the supervisor exits, and that signal status stops the check instead of starting another probe, so cancelling the push does not leave the probe running. The deadline is a perl process; when perl is not on PATH the script says so and
exits 2, and the hook and `make install-hooks` stop on that instead of treating it as a
missing keepalive. A signal status stops install-hooks the same way, before it writes
`core.sshCommand` or asks another URL. A probed `ssh` keeps that answer, including an empty one when the
deadline kills it. When the variant is not simple, an empty answer from a command whose first word is not `ssh`
is read by plain `ssh -G` with the first `ServerAliveInterval` the command's text
names and `-F /dev/null`, so OpenSSH reads its units (`10m` is 600 s and is refused). With
no interval in the text, OpenSSH's own config decides: on a host whose ssh reports 0,
`plink` is refused. `GIT_SSH` is one program path, which git runs only when neither command
is set and passes no shell words. Basename `ssh` is OpenSSH and is checked. Any other
basename is exec'd for `-G`. The refusal names the setting to change: `GIT_SSH_COMMAND` or
`core.sshCommand` when one is set, with `-o ServerAliveInterval=60` ahead of any interval
it has; a custom `GIT_SSH` is named, because install-hooks will not replace it; otherwise
`make install-hooks` or, for a URL no remote names,
`git config core.sshCommand 'ssh -o ServerAliveInterval=60'`. That target asks the same
script about every remote's push URL, without the shell's own `GIT_SSH_COMMAND` (which
outranks `core.sshCommand` and may be unset in the next shell). It sets `core.sshCommand`
to `ssh -o ServerAliveInterval=60` only when one URL has no keepalive, the clone has no
`core.sshCommand`, and no `GIT_SSH` other than OpenSSH is set. When that OpenSSH is
`GIT_SSH`, the value is that path plus the interval, shell-quoted when the path would
split, because git reads `core.sshCommand` as a shell command. The config does not switch to
whichever `ssh` is on `PATH`. A custom `GIT_SSH` is left
in place. A `simple` command whose first word is `ssh` is not judged by a default
`ssh -G`; only an interval written in the command counts. It warns when the probe would run and the resolved host's `controlmaster` is on (`true`,
`auto`, `ask` or `autoask`) and `controlpath` is set and not `none`: a running ControlMaster
keeps its own ServerAliveInterval, so that master has to be restarted with one set, and the
target never sets `ControlPath=none`. A `simple`, `plink`, `putty` or `tortoiseplink` variant
is not asked for `-G` by that warning. When the shell's own `GIT_SSH_COMMAND` still has no keepalive, the
target warns that it outranks `core.sshCommand` and names the same fix as the hook's
refusal. The target does not cover a push to a URL that is no remote; that push's refusal
gives the `git config` command above. A keepalive ssh_config already gives stays,
since a command-line one would override it, and a failed write fails the target. An HTTPS
push is not checked, because it sends the pack on a new request.

The gate runs every project `uv` command on the selected tree's own environment. For each
pushed revision it binds `UV_PROJECT_ENVIRONMENT` to that tree's absolute `.venv` (the
pushing checkout when it is clean at that SHA, else the detached worktree), whatever the
caller exported, and restores the caller's value afterwards. It refuses a `.venv` that is a
symlink, one pointing inside the tree too, before the tree's first `make` or `uv` command,
because `uv` follows the link and syncs the tree's editable installs into the venv it names.
The refusal names the link and its target and says to remove the link, then run `uv sync` in
the tree with `UV_PROJECT_ENVIRONMENT` unset; an absent `.venv` passes and `uv` creates it.
The hook's own `uv run --no-sync` and `--no-project` calls never sync the project and are
unchanged. A direct `uv run pytest <test-path>` relies on its checkout's own setup.

When HEAD is the pushed SHA and `git status` is empty, the gate reads the pushing checkout
itself, and `_pushed_tree` checks it once after the gate returns. If HEAD is no longer the
pushed SHA or `git status` is no longer empty, the push fails with a message that names what
moved and says to re-run the push. Every pushed revision whose checkout is reused gets the
check, in the gate and in the selected-tests listing; when a review check's listing fails,
its message is printed before the refusal. A bare path list, which only an older hook wrote,
names no pushed SHA to compare, so it runs in the checkout unchecked. The merge check never
reuses it, because the commit it tests is made by `git commit-tree` and no checkout is on it.
A gate that failed reports its own failure, not this one, because a failed gate raises before
the check runs, and a detached worktree of the pushed SHA is never checked. The user asked
for this fail-closed step on 2026-12-09 (STA-599). It has two limits: an edit made and
undone while the gate ran leaves HEAD and status as they were, so it is not seen; and an edit
made after the check, before the push leaves, is not seen either. A gate step that writes
an unignored file fails the push the same way and names the file; the Terraform contract did
that to four `.terraform.lock.hcl` files until it ran `init` with `-lockfile=readonly`.

The root, ge-core, ge-criteria and ge-okf pytest configurations load
`ge_core.pytest_target_guard`. With no named file or directory, it reports that no
test files were named and exits 5 before collection; a named path, including `.`, runs
normally. There is no project-specific opt-out; pytest's own plugin and configuration
overrides can disable it. This prevents an empty shell expansion from running the
configured testpaths or the current directory.

Codex's native stream does not report the served model or reviewed commit scope;
the receipt records those values from the actual invocation. The checker validates
the command and scope, the transcript hash, one native thread and a completed turn
containing a review message. It rejects missing, failed, truncated or mismatched
transcripts. Native events remain native events; they are not converted into
Claude result or modelUsage fields. Claude receipts retain their existing successful
result, accepted model and completed-report checks. The built-in `/review` ends in a JSON
array of findings, `[]` when there are none, with no status or scope, so that array is its
completed report and the receipt binds to the commit in its file name; an array of anything
else is refused. The array counts when it is the whole result, or else the newest fence
or array that opens a line and ends one, maybe across several lines or in inline code
(2026-11-23, PR 2711's two clean reviews wrote `` `[]` `` beside prose); an array
mid-sentence is prose, a `[]` inside another array is part of it, even one opened
mid-sentence or one that is not JSON (PR 2712 r5), though a lone `[` or `]` quoted
on one line pairs with no bracket outside its code span (Devin, PR 2712 r5); a span
is two whole backtick runs of one length on one line, found in order, and neither a
backtick inside a string, a prose one closed on its line included, nor one after an odd
backslash run opens one (PR 2726 r1-r3, r6), and a
`{}` in prose is no report; a result that is all JSON but no report,
`{}` included, is refused (PR 2712 r2). A session message that is all `{}` is that
session's last report, so no older one counts (PR 2712 r4).
<!-- Review finding declined (PR 2712 r3): dated, PR-cited notes are this runbook's
convention on main; the "timeless language" line is a plugin checklist, not a repo rule. -->
Receipts from the earlier
`ce-code-review` command keep the checks below. When a Claude review ends on a prose
recap, its report is the session's own latest JSON message or findings array (the newest
one, so an earlier `[]` never hides later findings), else the `review.json` in a
run folder the session's own tool calls name, taken only when its `scope.head_sha` is the
commit the receipt file is named for: a report leaf run in the background returns off the
stream. That folder's path may hold a `+`, which Claude Code puts in a worktree's name
where the branch has a slash, but no space.

The pre-push hook accepts each receipt format for a commit contained in the push
and ahead of the merge base, or for rebased changes or commits that match as described
above.
A review with findings still counts: validate and fix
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
the hook checkout. The refusal names that `setup.sh` by absolute path. The launcher runs
mise's install of `.nvmrc`'s Node when it is on disk, else Node from PATH; setup does the same.
Setup checks the pnpm version in the parser package, the same directory its install uses.
`--inventory` prints every candidate in the checkout. The scanners catch ordinary literal
forms; a clean result is not proof that a file has no polling.


## Tile layout

For changed application TSX files under `web/src/`, ESLint reports `tiles/tile-card` on repeated card surfaces such as a mapped `div` with `surface-card`. Use `Tile` inside `TileGrid` as described in `DESIGN.md`. The rule follows local components and render helpers. A plain `div` defined in another file can escape detection. The rule checks card markup and does not verify the ancestry of a `Tile`.

## Hosted pair handoff

After the public verification gate passes, `.githooks/pre-push` checks whether `$repo_root/.hosted/.git` and `scripts/test_hosted_pair.py` exist; when `.hosted/` is absent, standalone public pushes behave as before. The handoff runs only from a checkout that has `.hosted/`, so a push from a worktree without `.hosted/` skips the private suite. When `.hosted/` is present, the hook snapshots `$test_paths_file` into `$pair_paths_file` before `run_gate` unlinks the gate manifest, and after the gate passes it runs `scripts/test_hosted_pair.py --side public --paths-file "$pair_paths_file"` with `SE_CORE_DIR` and `SE_HOSTED_DIR`: if any changed public path matches `HOSTED_COUPLED_PREFIXES`, the runner executes the private checkout's full `ruff check .`, `mypy` (with core `MYPYPATH`) and `pytest` against each pushed commit group's snapshot via `_pushed_tree(sha)` (with `bound_environment` for core `mypy`/`pytest` and without `UV_PROJECT_ENVIRONMENT` for hosted `ruff`); otherwise it prints one skip line and exits 0. The private repository's pre-push hook invokes the same script with `--side private` (the default), snapshotting non-HEAD or dirty pushes before running the same checks, matching CLAUDE.md Git rule 17.

After these checks succeed, the runner executes `scripts/lint_hosted_web.py` if that file exists in the hosted tree being checked. It runs from that tree with `SE_CORE_DIR` pointing at the public tree under test. A nonzero exit stops the push.


## Codex review and verification

The main session uses Astra, does the work itself and starts no agents unless the
principal asks for them in that session (2026-12-07). Agents the principal asks for use
Luna at `xhigh` for bounded work and Sol at `high` for difficult work, and start none of
their own (CLAUDE.md's Codex workflow rules 2 and 3). The independent review below is
the one exception.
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

Before editing a function, look up its references and follow aliases, wrappers
and registered callbacks to the callers. Check how each caller uses the result,
handles exceptions and depends on side effects. Follow the result to its
destination, such as a stored row, an API response or a displayed score.
After the edit, verify each distinct use, including callers that should behave
as before. Repeat this when a review fix changes another function
(Code rules 15 and 16).

For example, if a regrade should omit the original agent’s cost, check where
the cost reader gets its inputs. A test that only inspects the top-level field
misses costs in individual steps. Pass both an original run and its regrade
through the reader and check that only the original retains that spend.

Verification covers changed files and directly affected behavior, plus relevant
shared contracts and static checks. Package ownership alone does not authorize
running every API, worker or web test. Push through the hook. Before any test runs it
remaps the pushed tree from the code (`scripts/surface_map.py`, under a second warm):
only tracked Python files whose bytes changed are read again, into
`ge-surface-map.json` in the git common directory.
The CI planner test supplies chosen readers and checks the exact matrix both with and
without a ge-okf reader, so an import alone does not force that suite into the plan.

Each changed source file is then compared with the push's base. A comment,
docstring, `__all__`, new function, new constant or new class changes no behaviour
and selects no test of its own. A new `__init__.py` selects the tests importing its
folder, which now run it first, and a deleted file selects every test still importing it. A field added to an existing class changes how that
class is built and names the class. So does a dunder or a method under a registering
decorator (any but `@property`, `@staticmethod` and the like), because existing code
reaches it unnamed. A new method that only overrides an inherited one is not seen: the
file alone cannot say that a base defines the name. A private helper counts as its
public callers, since no other file names it. A changed module constant counts as the
code and constants built from it, for the same reason, and a moved file counts as changed throughout.

The hook selects the changed tests, the tests that name each changed path, and the
tests whose child Python starts the file: its `-m` target, a script it runs, or what a
`-c` snippet imports. A changed shell test, a `test_*.sh` or `*_test.sh` file under a
`tests/` folder, runs with `bash` on that file. An OKF note or attestation also selects
the tests whose text names its path. A child importing the file further down only passes through it,
unless the file was deleted, which crashes every child importing it. The hook prints
the tests these rules add after the map's own selection. From the map, a file whose
behaviour changed adds:

1. Tests calling a route whose handler uses a changed name.
2. Tests aimed at the file. A test is aimed at every file it is named after, plus the three
   files it links to that the fewest other tests link to, leaving out any file 100 or more
   tests link to unless the test is named after it. A test that only imports the file must
   also mention a changed name.
3. For a package initializer, tests importing anything from that package.
4. Tests aimed at a file importing it that uses a changed name (STA-641). Before
   2026-12-09 these ran only when steps 1 to 3 found nothing, so a file with a test of
   its own skipped them: #3637 changed a function in `attempt_outcome.py` and merged a
   red test aimed at `cli_run_import.py`, which calls it. Replayed over the 60 merges to
   2026-12-08, the 18 that changed Python sources chose 2,275 test files from the map
   instead of 1,770 (+28.5%), and a median push 63.5 instead of 50.
5. Only if those find nothing: any test linking to the file, then the nearest importer
   with tests, one hop at a time, stopping at the first hop that has any. A nested
   `conftest.py` importing the file runs its folder; a test root's own conftest does
   not run the root.
6. Beside whatever the steps above chose (#2537): each test whose own import resolves
   to the file, not one a helper reaches, and that mentions a changed name, whatever its
   three rarest links are. A whole-file change, with no base or a moved file, includes
   direct importers even without changed names. A dotted name shared by two files resolves to only one;
   a file 100 or more tests link to, or a partial change that names nothing, adds none.

A computed dynamic import in a test or its support files is an unknown edge. That test
is selected for changes in its owning package source root and any statically imported
source roots. The map carries this edge through imported test helpers and applicable
`conftest.py` files without widening selection across unrelated packages.

Since 2026-11-21 the hook also runs the web tests, under `web/src` and `web/scripts`, whose text
names a changed file outside `web/`. A test names a file by its path (`services/api/openapi.json`)
or by the path an import uses, which leaves off a script's extension and an index file's name
(`services/zero/src/queries` for `queries.ts`). A name that goes on as a word, a `/` or a `-`
(`queries-extra`) is not a match, but one that goes on after a dot (`queries.tsx`, `queries.test.ts`)
is, which only runs one more test. Since 2026-11-26 a test that names a changed file's folder with a
trailing slash (`services/api/src/ge_api/docs_seed/`, read whole by the guide checks in
`docs-code.test.ts` and `docs-context.test.tsx`) is also selected. Those two tests also name the
manifest `services/api/src/ge_api/docs_seed.json` by path, so a push that only lists a new guide runs
them. `cli/tests/test_seed_guide_readers.py` checks the same decisions on mocked texts: a web
test naming the manifest and the `docs_seed/` folder is selected for either, a test naming one guide
is selected for that guide, and a media file selects none; a Python test naming a guide and a test
calling `load_seed_guides()` are selected for that guide, and a media file selects none. It feeds
`web_readers` and `touched_surfaces` small texts instead of listing the repository, which is what
put the deleted whole-tree guard at 8.6 s/test (STA-662). The old `SHARED_GUARD_INPUTS` row
(`web/*.test.*` and `services/api/tests/test_*.py`) is not restored: these tests read the texts they
write, so an edit to a real reader changes nothing they assert, and the row would run them on every
web or API test edit. The `GUIDE_READERS` row stays, and one test reads `services/api/tests`
and requires the files calling `load_seed_guides(` to equal that row, so a new caller or a
dropped row fails it. The selector reads shared-guard rows
for test files and OKF notes too, which no row matched before. A Python test outside
`services/api/tests` that reads a guide is not covered by the
deleted guard, so a test edit in another package does not run the guard's `tools` shard
(`test_ci_gate.py`). Before then, an edit to a guide alone ran none of its Python checks. The
tests that load every guide (`GUIDE_READERS`) now run from one `SHARED_GUARD_INPUTS` row matching the
manifest and `docs_seed/*.json` (`GUIDE_FILES`). `services/api/tests/test_sandboxes_triggers_guide.py`
is in `GUIDE_READERS` for its focused Triggers and Schedules guide checks, so a guide edit selects it
alongside the other guide readers. STA-107 deleted `test_credentials.py`, which spelled
its guide's path whole, and `test_docs_seed.py`, whose row also matched `docs_seed/media/*`, so an
edit to a guide video or image now selects no test. A guard row selects its test but, as for source files, does not take
the path off the hook's `no test surface` line. Only the file's own folder counts,
not a folder above it, so `docs_seed/sub/x.json` would select a test naming `docs_seed/sub/` and not
one naming `docs_seed/`. Naming another file in that folder is not a match, and a comment that ends a line on a folder path selects its test too, which only runs
one more test. They run on their own, with no lint of files nobody changed, and
the hook prints them as `web tests naming a changed file`. Each pushed tree's web tests are read
when that tree is scanned, and no snapshot is kept from one tree to the next. A web run for a push
that changes `web/` includes them. In a push that changes no `web/` file, a web test that reaches a
changed file only through another module it imports is not selected.
Before then a push that changed no `web/` file ran no web test, so a web test reading the API
contract or importing Zero's queries was skipped when only the API or Zero changed.

Since 2026-11-28 `web/vitest.config.mts` runs at most 16 workers on a machine with 32 threads or
more, for the hook and `pnpm test` alike. On a 32-thread box the default of 31 timed out tests
with the 5 s default limit in 4 of 4 full runs; 16 passed 4 of 4 and ran no slower. Since
2026-12-05 (STA-414) it caps `availableParallelism() <= 4` at 1 worker because 3 workers on a
4-core pinned trial container timed out 5 s reorder and 90 s `skill2env` tests under host load
(~1.8 effective cores) while 1 worker passed. Machines between 5 and 31 threads keep vitest's
default, and `VITEST_MAX_WORKERS`, which vitest applies itself, still sets the count.

Since 2026-12-23 the config also reads `GE_TEST_MAX_LANES`, for the hook and `pnpm test` alike: it
lowers the `vitest run` count above to one worker a lane and never raises it, and
`VITEST_MAX_WORKERS` still wins. A value of 0, or one that starts with no number, leaves the count as
it is. The limit is compared with `vitest run`'s default, so `pnpm test:watch` on 5 to 31 threads
with the variable exported can run more than watch's own default of half the threads; the hook runs
no watch.

Since 2026-12-23 (STA-1523) `web/vitest.setup.ts` gives Testing Library's `findBy` queries and
`waitFor` 3 s by default in place of 1 s, and a wait that names its own `timeout` keeps it. The first
mount in `benchmark-analyze.test.tsx` needed 0.9 to 2.6 s on a core shared with two busy loops.

Since 2026-12-26 that setup file also gives jsdom a `requestIdleCallback` that never runs. Once its
content shows, a benchmark page loads its Analyze tab's code when the browser is idle, or after 200 ms
where there is no idle callback; a custom benchmark's page loads its Task QA tab's too
(`web/src/components/lazy-tabs.tsx`). A test that drew such a page paid for that load part-way
through. A test about the load sets its own `requestIdleCallback`.

Since 2026-11-28 a push that changes `web/` runs one `vitest related --run` in place of the full web
suite. It is given the changed modules (every changed file under `web/src`, Markdown included, that
is not a test, and changed script, JSON and CSS files outside `web/`, because web code imports
`services/zero` and package data), every tracked module that opens files, the changed web tests, the
web tests naming a changed file outside `web/`, and every web test that opens files itself. A test or
module opens files when it imports Node's `fs`, `fs/promises`, `child_process` or `module`, or ESLint
or TypeScript, or uses `toMatchFileSnapshot` or `import.meta.glob`. vitest adds the tests whose
imports lead to any of those modules, so data a helper reads from disk still selects the helper's
tests. Vite configs, vitest's config and the modules it imports directly stay out, because vitest
reruns every test for one. A changed JSON file in `web/` outside `web/src` goes to `vitest related`
as a changed module, because a test reaches data by import or through a module that reads it. The
JSON that configures the build, TypeScript or the generated components (`WEB_SETTINGS_JSON`:
`package.json`, `tsconfig*.json`, `components.json`) is the exception and keeps the full suite. The
full suite runs when any other changed `web/` file outside `web/src` is neither a test nor Markdown
(package and lock files, the vitest config and setup, tsconfig, the Zero aliases, the Next config
and `web/scripts` tools are all there), when a changed module, in `web/` or outside it, was deleted
or renamed, since no import leads from a missing file, and when a web test was deleted or renamed
and no changed module narrows the run, so such a push never passes with no web test run. The hook
prints the changed modules, the modules that open files and the tests that open files. Detection
reads imports, so a file opened through a third-party package is not seen.

`ge-okf surface <base>` draws the same selection as graph nodes (`okf/surface.html`),
and `ge-okf graph` adds a layer linking each test to the files it is aimed at. The
hook prints what the push touched, what moved in each file, the tests chosen and how
many tests only pass through the code, and that printed selection is the record.
A bug visible only in a test that merely passes through the changed code is not caught
before the push, and no other automatic run covers those tests. When one gets past,
its real diff becomes a test in `cli/tests/test_surface_map.py` and the rule is fixed.

A source change must have at least one test reaching it: a link in the map, a test
importing or naming it, a nested conftest importing it, or a test whose child Python
imports it. The full import walk answers only that yes-or-no question, since from a
hub file it reaches 600 tests. Support-file launches count only when a runnable test
reaches that helper. Generic guards do not supply that link. A missing link stops the
push before checks start; add an affected test that imports or reads the source.
A guard that lists repository files declares which in a module-level literal `SCANS` and
lists them only through `scripts/repo_scans.py` (STA-708, 2026-12-09). The selector reads
that literal from each tracked test that has one, needing no map, so a documentation-only
selection still reads no import cache, and runs the guard for each changed path it matches,
with the same matcher. A pattern is repo-relative and matched one segment at a
time with `fnmatch`, so `*`, `?` and `[...]` never cross `/`; `**` spans any number of
folders (one or more at the end), a leading `!` excludes, and the last matching pattern
decides. A dict names groups, each matched on its own. A group may be a JSON source,
`{"json": file, "key": key}`, whose list of globs is the group: `cli/tests/test_repo_tooling.py`
reads the critical-flow globs from `okf/coverage-policy.json` this way, and
`cli/tests/test_repo_scans.py` checks that the policy's own matcher agrees on every one.
An edit to the source file selects the guard too, and a source the selector cannot read
selects the guard for every path, so the guard reports the fault. `scanned_files` lists
Git's tracked files (`untracked=True` adds unignored new ones) past any repository a hook
exports, and raises when Git fails, when the folder is not a checkout's root, or on a
missing source file or key or a value that is not a list of strings, never answering an
empty list. `scanned_blobs` answers the same tracked files with the mode and blob sha Git's
index records, as a tree read lists them, so `test_prompt_plugin_skill_layout.py` hashes no
file. A literal `SCANS` that is empty is outside the grammar, so its guard falls to the
fallback below. A guard that builds its cases at import, where no process may start, uses
`walked_files` (`test_member_lock_writers.py`, `test_migration_dml_guard.py`): it walks
only each pattern's literal folder, raises on a pattern with none, and is checked to list
what Git lists for both. A test that lists files above its own folder with no literal
`SCANS`, which the surface map's facts record, runs for every path in its own package
(`test_ci_gate.py`, `test_collection_spawns_nothing.py`, `test_deletion_openapi.py`, and
the benchmark-builder, code-review and run-analysis generator tests); its own folder holds
fixtures, which the selector reaches by name, and a guard with a row keeps only its row.
Rows in `SHARED_GUARD_INPUTS` (`scripts/run_touched_tests.py`) remain for inputs that are
not a file listing: the Harbor and guide readers, `test_suite_sibling_imports.py`,
`test_schema_revision.py`, the plugin-exec tests and the two image pins. Since 2026-11-10
that includes `cli/tests/test_gateway_runtime_pin.py`, which runs for a change to the gateway facade's
source, a workspace package's `src` or `pyproject.toml`, `images/gateway-runtime/` or
`uv.lock`, and fails when the pinned facade image was built from different source.
Since 2026-12-05 `cli/tests/test_litellm_proxy_pin.py` does the same for the production LiteLLM proxy image,
running for a change to `images/litellm-proxy/` or `infra/litellm/uv.lock` and failing when `litellm_image` was not built from them.
Since 2026-11-11 a `uv.lock` change also selects tests that compare the installed
Harbor with what GE records or reads from it; `HARBOR_READERS` now names nineteen (`test_gcp_batch_egress.py` since the 2026-12-19 pin move, `test_error_policy.py` since
issue 1863, `test_harbor_pin_criteria.py` since `STA-142`, `test_harbor_pin_cpus.py` since `STA-353`, `test_local_runner_environments.py` and `test_evaluation_config_runner_fields.py` since `STA-378`, and ge-cli-core's `test_publishable_files.py` since `STA-802`): a Harbor pin move changes the
lock, and no Harbor test names it. A package's `pyproject.toml` alone selects none of
them. They are listed in "Moving this repo's pin" in `okf/runbooks/harbor-update.md`.
Since 2026-11-24 a run-analysis `plugin.toml` or `src/` change selects both ge-core plugin-exec
tests (`test_plugin_exec.py` and `test_plugin_exec_integrity.py`) from one `SHARED_GUARD_INPUTS`
row, because both run the shipped `ra_report.py finish`; before then only the first was selected,
and #2598's attempt-contract change left the second red on main.
Since 2026-11-15 a new revision under `services/api/migrations/versions/` also selects
`services/api/tests/test_schema_revision.py`, which keeps `migrations/HEAD` equal to the scripts'
single head so two migration PRs conflict on that file. Before then a revision selected only
`test_migrations_report.py` and the owned `test_migrations.py`, and neither reads the file.
Since 2026-12-04 (`STA-307`), a revision change also selects
`services/api/tests/test_migration_dml_guard.py` (by its `SCANS` since STA-708) so unmarked DML,
`while` loops, and dynamic SQL fail pre-push even without schema changes (while pre-existing
revisions in `_DATED_MIGRATION_DML_ALLOWLIST` remain pinned by their total violation count).
Since 2026-12-04 (`STA-367`) a `ge_api` module change also selects
`services/api/tests/test_benchmark_access_marks_boards.py`, which pins who calls the follow
path that repoints benchmark members (`repoint_members`, `_follow`, `follow_pushed_version`):
a module gaining such a call is one no test names for it.
A file under an `OWNED_TREES` row is owned by that row's test: the run-analysis eval
tasks (the alert-triage eval tasks had a row from 2026-12-02 until they were deleted on 2026-12-06), by the
test that rebuilds and compares them, migrations by
`services/api/tests/test_migrations.py`, and since 2026-12-16 Zero sources under
`services/zero/src/` by `packages/ge-core/tests/test_build_hosted_image_script.py`, which strips
every one. The generated `services/zero/src/search-words.generated.ts` and
`scripts/search-words.generated.json` are `GENERATED_TREES` rows owned by
`services/api/tests/test_generate_search_words.py`, which rebuilds and compares both. A plugin
Python file nothing imports or names is
unmapped and fails the push, as any other source is, never the plugin's suite; the next
tree is a row. A file in a plugin folder
that is neither Python nor under its `tests/` — the manifest, a prompt, an asset — runs
that plugin's suite when the folder has one, unless an `OWNED_TREES` row names the one
test that owns it; since 2026-11-12 a folder with none, or with only helpers,
selects no suite, because pytest exits 4 or 5 on what cannot run; a data asset with no
runnable suite stays mapped, so it never turns the plan full, while a plugin's code still
fails closed. Since 2026-12-03 (STA-330)
that is the only plugin rule that names a suite from a path: a plugin's Python source
keeps the map's import selection as every other source does, and before then a manifest
edit ran only the CLI test that names `plugin.toml` and never the plugin's own suite. A
document inside a test root is test data too: it runs the tests that read it, else that
root when it can run, and a nested `tests` folder no registered root holds (a generated
eval task's own) is never selected. A file under `packages/plugins/shared/<name>/` is in no
plugin's folder, so since 2026-12-03 it runs the suite of each plugin whose `[skill] shared`
names it (`plugin_suites`), Markdown through `plugin_asset_suites` and Python through
`_tree_owners`; since 2026-12-04 both leave out a baking plugin whose suite is gone or
holds no tests (`runnable_plugin_suites`). These static links are
candidates, not proof that the source executed. Empty initializers also require
links: adding or removing one can change package resolution.

Version-2 push manifests retain the base/head commits, Git status and paired
rename paths; legacy manifests remain accepted without inferred rename identity.
Both names keep their normal readers, and every reader supporting rename admission
is included in the selected execution. Python tooling includes named, child-Python
and map readers; the CLI suite is its fallback when no test links to it.
Nested script packages use their full import names rather than generic basenames;
non-src `scripts` initializers keep the canonical package name.
A module under a folder a plugin manifest's `[skill] include` names (alert-triage's
`src/graph`, run-analysis's `src/scripts`) is also named from that folder, as the plugin's
tests and runner import it (`alert_triage.execute.pr_body`); before 2026-11-11 no import of
alert-triage's graph package linked to a test (`surface_map.include_roots`). The manifests are read
from the tree being mapped (`surface_map.mapping`, entered by `pick` and by `run_touched_tests`'
module maps), not the script's own checkout, because every worktree runs the root checkout's hook scripts.
Literal child Python filenames select same-named scripts without resolving a dynamic
working directory. Every `scripts/` folder gives its files the same `scripts.<name>`
module name: the repo root's, each plugin's `src/scripts/` and each eval task copy's. So a
filename or `*.py` glob in a test selects only the repo root's script of that name or one
inside the test's own package, the folder above its `tests/` (STA-482). Before this, the
`*.py` globs in `cli/tests/test_repo_tooling.py` and `test_polling_parser_setup.py`
selected both files for a change to any of 413 plugin and eval scripts. A test that runs another
package's script by file name, as ge-core's `test_plugin_exec.py` runs run-analysis's
`ra_report.py`, is no launcher of it; the hook's other rules still select it. `-m` targets and
`-c` imports are import names and still resolve anywhere. Literal pytest plugin
declarations and `-p` arguments select script
and package module readers, including tests launching a declaring helper, even when
the plugin was deleted. A tracked root conftest or literal root pyproject
pytest `addopts` selects every affected test root. Other pytest configuration
sources, dynamic options and pytest entry-point aliases require manual review.
A bare plugin declaration string may contain comma-separated names; literal
list and tuple extensions are included, while sequence elements and `-p` arguments
remain individual names. A runnable test declared as a plugin selects its literal
consumers in the same test root. Zero changes run its npm lockfile install with lifecycle scripts disabled, type check
and serial tests. The tests run under the shared suite lock, which caps how many heavy runs share the machine, and reach no database. The helper runs Zero's npm `test` script; `make coverage-zero` passes `--script test:coverage`, which runs the same suite under Node's coverage and writes lcov to the path in `ZERO_COVERAGE_LCOV` ([coverage map](coverage-map.md)). The check that `scripts/time_board_rebuild.py`'s database URL is local, a `ge_test*` name and free of a query or fragment is
`is_local_test_database` in `scripts/local_test_database.py`. Motion changes install
web's packages (its imports resolve from web), then its own lockfile, then run its type check and tests;
a change outside `motion/` runs motion's check when it touches a file motion's own tsc compiles.
`NODE_PACKAGE_GRAPHS["motion/"]` in `scripts/run_touched_tests.py` names the tsconfig and the install, and
`scripts/compile_graph.py` lists the graph with `motion/node_modules/.bin/tsc -p motion/tsconfig.json
--listFilesOnly`, once per pushed tree in each hook process (a push of several revisions lists it once per
revision's tree), in about a second. The graph also holds each listed declaration's
runtime module (`.d.mts` to `.mjs`) and the `package.json` and lockfile of each package a listed file sits in,
such as `web/pnpm-lock.yaml`. Only a changed `.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs` or
`.json` path, or a lockfile, reads the graph, a web one included, so a Python or Markdown push never starts tsc.
When motion's tsc is missing, as in a scratch tree the hook builds for a pushed commit, the hook first runs
only motion's own frozen install, the second step of motion's check,
which runs `make web/node_modules` before it; the graph needs no web install, as a tree with no `node_modules`
lists the same repository files as an installed one. When
that install or tsc fails or cannot start, motion's check runs, and the hook prints one line saying why (the
command's exit code and last error line, why it could not start, or that the install left no tsc). A pushed tree with no `motion/` folder, such as a
branch from before motion existed, never reads the graph and so never selects motion through it. A deleted path runs it too when the graph holds a file in the
same folder, to two levels (`web/src/`), since tsc skips an import of a missing file.

### Package managers in pushed trees

The STA-846 mixed-package hooks revision first dispatches selected Motion, landing and web
checks for either lock format. Each root uses Bun when its pushed tree has `bun.lock` alone.
A `pnpm-lock.yaml` takes precedence when both exist, and pnpm is the default with neither.
The gate runs either manager from that package's directory so Corepack can select pnpm's pin.
Bun runs package test scripts with `bun run test`, and the web gate runs the local ESLint and
Vitest binaries with Node on PATH. Make uses the web lock in its working directory for the
frozen install and for `test-web`, `coverage-web`, `build-web`, `lint-web` and `fmt`.
Under Bun, those targets call scripts with `bun run` and coverage calls `bun run vitest run`.
The Bun install also checks `bunfig.toml` freshness. A missing Zero manifest skips link enumeration.

With `make install-hooks`, the absolute `core.hooksPath` runs the root checkout's hook for every
worktree. Fast-forward that root `main` to pick up the mixed-package hooks. With relative
`.githooks`, update the pushing worktree. Run that hook checkout's
`scripts/polling_guard/parser/setup.sh` with `.nvmrc`'s Node and the manager it pins on PATH.
Before #3912, the parser uses pinned pnpm. Keep pnpm on PATH for older refs that still need it.

Land the mixed-package hooks and #3912 before migrating a client root. #3912 supplies the Bun
parser setup, dependency policy and selection for the new lock, config and pin files. Keep
the pnpm-shaped command registry through migration. Remove its conversion once all client
roots have moved and support for older pnpm refs is retired.

Landing's check and tests run for two web files it copies (`NODE_PACKAGE_INPUTS["landing/"]`): the brand mark
`web/src/components/brand-mark.tsx` and the sector hues `web/src/components/analyze-board/board-theme.ts`.
Every pnpm root (`web/`, `landing/`, `motion/`, `ramp-up/` and `scripts/polling_guard/parser/`) sets
`confirmModulesPurge: false` in its `pnpm-workspace.yaml`. These installs run with no TTY, so pnpm
recreates a `node_modules` whose recorded settings no longer match instead of aborting with
`ERR_PNPM_ABORTED_REMOVE_MODULES_DIR_NO_TTY`, as the Makefile's `web/node_modules` rule did in three gate runs
(#2498; `cli/tests/test_pnpm_modules_purge.py` runs each root's pinned pnpm against a stale `node_modules`).
That test reads the roots from git, so no test names a workspace file. Its `SCANS`
selects it for a change to any `pnpm-workspace.yaml`, a new root's included. `scanned_files` drops
git's repository-location variables (`GIT_INDEX_FILE`, `GIT_DIR` and the rest of ge-core's `_REPOSITORY_ENV`),
so a hook's exported index cannot hide the roots. It fails when git lists no workspace file, when git
cannot list the checkout's files (a skip before STA-708), and on a root whose workspace file pnpm cannot
read. It skips only when pnpm is not installed or the pinned pnpm cannot run at all.
A developer's own `pnpm install` in a terminal no longer asks before recreating `node_modules` either.
Each pytest testpath imports only modules its own folder holds, so the merge check's per-suite
collection cannot fail on a test that imports another suite's module, as the worker suite did
from #2920 until 2026-11-29. `services/worker/tests/test_suite_sibling_imports.py` reads every
testpath's imports, function-local ones included, and its `SHARED_GUARD_INPUTS` row selects it for
a service test or `pyproject.toml` change, not a package or cli test, which would add a worker lane. Helpers both suites use live in `ge_api.testing`.

A changed runnable Python test module also selects the runnable tests importing it
(STA-668), through test helpers and other tests: a bare or suite-relative name within its
own suite, a full path (`services.api.tests.test_x`) from any suite. Deletion and rename keep surviving old-name
readers; a module with no importer selects no additional suite. The same rule supplies
the gate's execution targets and pushed-head test evidence.
A renamed Python source on a known surface can use a confirmed reader of its
tracked destination. Exact Git paths preserve case-only renames on case-insensitive
filesystems and keep tests that import the old name.

A script in a retired folder that `RETIRED_SCRIPT_ROOTS` in
`scripts/run_touched_tests.py` lists (only `catalog/mcp/`) can also move into a
registered test root as a helper or test data. Git must record a rename, the old file
must be gone from disk, and the new file needs readers in that root, else the root's
runnable tests. No tracked file outside a registered test root may name the folder,
or the file with its own folder, as a whole word joined by slashes or as quoted parts
joined by ` / ` (`catalog/mcp`, `"catalog" / "mcp"`, `clock/server.py`,
`"clock" / "server.py"`), nor name the folder as a dotted module path (`catalog.mcp`),
as an import or `python -m` of a file in it by full module path does
(`from catalog.mcp.clock import server`). No file left in the folder may name the file or its stem
(`server.py`, `server`), which covers that folder's own launchers however they write
the path. Both searches skip Markdown, `okf/attestations/` and the selector itself,
whose `RETIRED_SCRIPT_ROOTS` row names the folder, and a search error blocks the move. A file the first search finds in a registered test root selects itself when
it is a runnable test, the tests reaching it when it is a helper, and its readers or
its root's tests when it is test data. A helper no test reaches blocks the move.
Tests naming the old path also run. Any other spelling of the folder is not seen,
such as `cd catalog && cd mcp`, `from catalog import mcp`, `Path("catalog") / "mcp"`,
`Path("catalog", "mcp")` or `os.path.join("catalog", "mcp")`, and neither is a path
built at run time.
A Python file moved from any other unmapped place stays blocked, and copies,
documents, runnable test destinations and unmapped replacements cannot justify a
rename.

The deletion rule also covers Python modules outside known surfaces.
A Python module the push deletes outright is admitted with no reader (2026-12-01) when the
push's own record gives the path Git's `D` status, no tracked Python
file anywhere in the repo still imports its old dotted name,
and no tracked file names its file name or that dotted name as a whole word
(`_gone_unread` in `scripts/run_touched_tests.py`). The search skips Markdown,
`okf/attestations/` and the generated `okf/diagrams/graph.html` (`WITHOUT_RECORDS`), none
of which runs a module, and a search that errors admits nothing. The graph page lists the
source files the notes cite; before the search skipped it (2026-12-23), a deleted module
stayed refused while the page still listed any file of the same name.
Searching the file name catches a command that reaches the file by any
path, `cd services/api && python src/pkg/name.py` included; the cost is that a module
sharing its file name with one still named stays refused. Before 2026-12-01 a module deleted together
with its only tests could not be pushed through the hook at all, since no test can import
a file that is gone. One that something still imports or names stays refused, as does the
old side of a rename or copy, and any path of a legacy manifest, which records no status.
A module outside any package is never admitted, because its bare name is too short to
search for. A module loaded by a name built at run time
(`importlib.import_module(f"{package}.{name}")`) is not seen, so its deletion is admitted.

Push with `--no-verify` only when another session holds the gate lock, Git rule 10
exempts the change (docs, rules files, prompt text), or a cmux team lane meets Agents
rule 10, and name which in the PR body. Outside a team lane a red test is never a reason
to bypass, even one unrelated to the change: fix it, run the hook again, then push. A
team lane's hook gets 15 minutes (Agents rule 10, 2026-11-16): when the hook waits on
its lock, runs longer, or is red only on failures the lane's change did not cause, the
lane pushes with `--no-verify` and names what did not run or was red in the PR body and
the team's logbook. A failure the change caused is still fixed before the push, in a
test file the change touched or not, and the PR does not merge until every skipped check
has passed on its head: in a later run of the hook, or in a manual start of `ci.yml`,
which runs the whole suite. The workflow sets no job or step timeout: Code rule 12 removed every cap that carried no dated incident (2026-11-24), and pytest's per-test `--timeout=60` is the hang guard that bounds a stuck test. `cli/tests/test_ci_timeout_guard.py` holds that rule: it reads both `.yml` and `.yaml`, every key form, and a shell `timeout` only at a command position in the step's own script — a line start, after `;`, `&`, `&&`, `||` or `|`, after `then`/`do`/`else`, behind a spelled subshell `( ... )`, and behind the wrappers `env`, `command`, `exec`, `nohup`, `sudo`, `time`, `xargs`, `nice`, `stdbuf`, `setsid` and `uv run`. Quoted prose, comments, here-document bodies, substitutions (`$(...)`, backticks, `${...}`), an inline `case` arm, a `[[ ... ]]` condition, arithmetic, a nested shell's `-c` string and `env -S` are manual-review boundaries; a form the reader cannot place (a quoted word before the command, a case pattern alternative, a glob argument) fails the guard for review, as does a here-document delimiter carrying an escape the guard does not decode, and a newline inside a quoted word starts no command; a quoted command word with plain text reads as that text, while an expansion word or a nested substitution quote stays a boundary. Necessary language checks such as `tsc` may still
require project context; state that scope separately from test selection. The hook
runs its selection through its own `scripts/lanes/bounded_suite.py` on the gate budget,
never `-n auto`: five-file chunks of one pytest process per lane, each lane within 1.5 GB (15 GB
across all ten slots) and one core. It takes one lane up to 25 test files and one more for each further 25,
up to four. It waits for the first lane's slot of ten
(`~/.cache/ge-gate/ge-lane-<n>.lock`) as before and takes the others only if they are
free at that moment, never waiting for one. That `~`, like the gate's temp folder
`~/.cache/ge-gate-tmp/<worktree>` (`gate_temp_dir`), is the account's home from the password
database, not `$HOME`, so a wrapper that moves `HOME` keeps one lock set per account;
`cli/tests/test_repo_tooling.py` expects that folder too (2026-12-13). Its memory and CPU scope is sized from the
slots free just before the run starts inside it, since the run takes its slots there.
A lane's worker id is `gw<n>`, the index of the slot it holds, and `slot_environment` in
`scripts/suite_lock.py` sets it for every slot holder: the push gate, `merge_check` and the
`suite_lock.py --` wrapper. A lane exports no database name and leaves the caller's
`GE_API_TEST_DATABASE_URL` as it was, because no suite creates a database any more: STA-107
removed the `database_url`, `migrated_database` and `session` fixtures with every test that
used them, STA-464 removed the Zero suite's temporary migrated copy, and STA-503 removed the
`ge_test_slot_u<euid>` URL the lanes used to export.

Pushes in one clone queue on a kernel lock through `scripts/suite_lock.py` on Mac and Linux. A contended push prints one waiting message and blocks without polling; it keeps its collected outbound SHA, which the classifier rechecks after admission. A waiter checks its parent once after admission and skips execution if that hook has exited. A gate already verifying retains the lock if its hook shell exits. Updated hooks serialize on `ge-prepush.lock.queue` in the clone git directory, then acquire `ge-prepush.lock` for compatibility with an already-running legacy gate. Both descriptors remain open through verification. The queue inode is retained, so delayed legacy cleanup of the compatibility path cannot split updated gates. A live owner left by the older macOS `shlock` backend is refused until it exits; a stale PID does not block admission. Pytest does not keep that clone lock. It releases the lock for the whole pytest stage and holds only its lane slot. The bounded runner does not take the lock back; the classifier does, before its next command after pytest (web checks, node package checks or the next group's tree). A push with no such command finishes without waiting behind other pushes for the lock, and a later group whose only command is the bounded runner does not retake it, because the runner would release it at once. Contract, static and web stages keep the clone for their whole command. Two worktrees can therefore run pytest at once, on different slots. An eleventh run blocks until a slot is released or its holder exits, and that wake reaches every waiter, so a run that needs two slots cannot leave a free slot with a one-slot run still asleep. A killed holder wakes those waiters too, because the wait watches the holder's exit and not only a byte the holder would have written. The runner names itself the holder before it cleans an exited lane, so a waiter never watches the unreaped leader, whose exit is already readable. A queued run treats `SIGTERM` and `SIGHUP` as a stop and reaps its lock helpers first, except a `SIGHUP` the caller ignores. A new run holds the legacy suite lock shared for the whole lane, so an older exclusive run and a new lane do not run together. It does not poll. `suite_lock.py --` takes one slot and exports that `gw<n>` for the command, leaving `GE_API_TEST_DATABASE_URL` as the caller set it.

The fast hook tests run its shell with mocked Git, interpreter and temporary-file
commands to check ref forwarding and the lock wrapper. Separate tests exercise the real
selector, runner and `clone_gate` with mocked I/O; the real contention tests remain in
`test_prepush_queue.py`. `test_clone_handoff_mocked.py` checks release and retake order,
descriptor forwarding, and pushed-tree selection and cleanup through mocked boundaries.
It does not prove real queued-process admission, OS descriptor inheritance, Git worktree
materialization or cross-process scheduling. When HEAD is the pushed SHA and the checkout
is clean, the gate reads that checkout and fails the push if it moved during the gate
(STA-599, above), which the same file tests with mocked Git and a stubbed gate. Any other
checkout is a detached worktree of the pushed SHA.

Each lock helper carries its own pipe. The waiter watches that pipe close in
`kqueue` on macOS or in the Linux descriptor wait, then reaps the helper.
A helper shares its slot's open file description. A scan that took fewer slots than it needs
therefore stops the helpers on those slots before it unlocks them. Unlocking first let a late helper
relock a slot that nothing then held (STA-412, 2026-12-05).
This preserves the caller's `SIGCHLD` handler, including Temporal's child reaper
when the suite lock is exercised inside pytest.

An optional positive `GE_TEST_MAX_LANES` lowers a run's lanes and cannot raise them above what its test files ask for or the pool above ten.
`GE_TEST_MAX_LANES=1` holds a gate to one lane, 1.5 GB and one core, and its web tests to one vitest worker.

Before its lanes start, the hook installs the parser once when a selected test file reaches `scripts/polling_guard/javascript.py` through the import graph (`install_polling_parser` in `scripts/run_touched_tests.py`). It calls `ensure_parser_installed` in `scripts/polling_parser_install.py`, which runs the pushed tree's `scripts/polling_guard/parser/setup.sh` only when a declared dependency is missing, has a manifest that cannot be read or names no version, or is not at its pinned version, or `pnpm-lock.yaml` differs from the lockfile pnpm last installed (`node_modules/.pnpm/lock.yaml`), and holds a lock on `setup.sh` while it checks and installs. A pushed tree that is not the clean checked-out HEAD is a temporary worktree with no parser `node_modules`, and on 2026-11-16 a lane that parsed JavaScript while another lane's test was installing the package failed with "Missing @typescript-eslint/parser". The test files that read the parser take one session fixture, `parser_setup` in `cli/tests/parser_install.py`, which calls the same function, so a run outside the gate still sets the package up, and a standalone run and a gate in the same checkout do not install over each other. Reader files mark the whole module, except `test_polling_policy.py`, which marks only the tests that start Node, so its Python-only tests install nothing. That file also takes `parser_launch_guard` from `cli/tests/parser_install.py`, an autouse fixture that fails a test which starts the Node worker without `parser_setup`, so an unmarked parsing test fails on any tree, and the reader check accepts per-test marks only in a module that imports it. Measured 2026-11-16: 15 reinstalls of a complete package beside a parse loop broke no parse, and the first install into a bare tree failed 19 of 20 parses.
Invalid caps fail before execution.
The bounded runner takes its slots after resource setup and target expansion, including `make test-py`, `test-api`, `test-worker`, `test-orchestrator`, `test-cli`, `test-trace-studio-local` and the current Makefile's `contracts-temp` guard. The Trace Studio target runs mocked Python and Node tests without starting its macOS fixture. A run holds its slot until the run ends, rather than handing it over between chunks.
`clone_gate` leaves its queue and lock descriptors open and puts their numbers in `GE_PRE_PUSH_CLONE_FDS`. The classifier passes them to its one `bounded_suite.py gate --suite-lock --clone-lock PATH` child, which checks that they still name the files at PATH. A push queued behind the clone lock, during contracts or static checks, holds `ge-prepush.lock.turn` while it waits. The pytest child releases that clone lock before it waits for a slot and leaves it released when it exits. The classifier calls `retake_clone` in `scripts/suite_lock.py` before its next command, and only after the runner exits zero. Retaking a lock the gate still holds would block on the `.turn` file, which a queued push holds while it waits for this gate. The classifier stops with "push again" if the lock file was replaced or a legacy gate now owns it when the lock is taken back. The gate removes its own temporary tree without the clone lock: the removal touches only that push's own worktree registration, and git takes its own locks for it.
A chunk never
holds two files that would import under one module name (`pytest_sessions`), as
two package-less test files with one basename would; `cli/tests/test_test_basenames.py`
refuses such a pair since STA-107 deleted the last three. A failed test fails the gate after every chunk has run. A chunk confirmed over
its share runs again a file at a time. A raw signal exit stops the gate and reports the
signal with `cause unknown`. A single file over its share also stops the gate.
A skipped test exits 0, as a passed one does, so each lane also loads
`scripts/lanes/lane_plugin/skip_report.py`: it appends a line for each
skipped test, with its file and reason, to the file the runner names for the chunk in
`GE_TEST_SKIPS_FILE`, naming the file selected, not the helper that called `pytest.skip`.
Each line is written as the skip is reported, so `--no-summary`, a lane over its share and a
lane the memory cap kills all keep the skips they had reported; a last line a kill cut short
is ignored, and any other line that is not JSON is an error. When the run ends the runner
prints how many tests skipped and a line for each file and reason, from each chunk's
final run; a file the file-by-file re-run stops before reaching keeps the skips its chunk's
first run reported. Output a test prints is never read as a skip. The exit
status does not change: a test that skips while running exits 0, a file skipped whole at
import (`importorskip`) exits 5 for its own chunk as a file that collects nothing does,
and the run exits 5 only when every chunk did. Where no cap holds the tree, `scripts/lanes/lane_plugin/rss_budget.py`
checks that share after each test against the lane's own peak (`VmHWM` on Linux, `ru_maxrss`
elsewhere) or its largest finished child's, whichever is larger and never their sum, since a
child starts at its launcher's peak. A lane's `PYTHONPATH` gets only `lane_plugin/`, whose
three files import nothing of the runner: under an absolute `core.hooksPath` the runner is the
root checkout's, and its own folder would load that checkout's `bounded_suite` and
`scripts.suite_lock` ahead of the tested tree's. Each lane leads its own session. After a lane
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
The hook and surface map described here remain the authoritative gate.

Parsed imports are cached in `ge-import-cache.json` beside the surface map. The
key includes the exact source text, relative-import package, Python version and
selector contents. Source or parser-rule changes require fresh parsing. Missing,
malformed or unreadable cache data uses the parser; failed writes leave the
selection unchanged. New or changed cache entries publish only the current used
set through a private file and atomic replacement. Unchanged hits leave the file
intact, preserving broader-scan reuse without accumulating source history. Concurrent
writers can lose reuse but cannot expose a partial file. Selections that need no
imports do no cache I/O.
This cache records no test results and does not refresh or replace the surface map.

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

`contracts-terraform` first runs the pushed tree's own `scripts/terraform_roots.py check`, the
check Deploy's `terraform` job runs on a release ([main VM runbook](main-vm.md)), so a
problem it finds, such as a file read the selection below cannot follow, fails the push instead
of Deploy; Deploy still runs it too. The tree's own script, called by relative path, judges
each tree by that tree's rules, never by a newer Makefile's. The target
then runs `init -backend=false -input=false -lockfile=readonly` and `test -no-color` in each root `infra/terraform-roots.toml` names
that holds a `.tftest.hcl` or `.tftest.json` file beside its `.tf` files or in `tests/`, in
registry order, as `scripts/terraform_roots.py tested` lists them; a root whose `tests/` holds
only fixtures is left out, because `terraform test` passes a root with no test file without running a test.
Because the contract initializes with `-lockfile=readonly`, it never writes `.terraform.lock.hcl` files
(and fails `terraform test` if the host platform's `h1:` hash is missing); a provider bump runs
`terraform providers lock -platform=linux_amd64 -platform=linux_arm64 -platform=darwin_amd64 -platform=darwin_arm64`
in the updated root so all four platforms stay checked in.
<!-- Review finding (local) shown invalid: on linux_arm64 with a missing h1 hash, `init -lockfile=readonly`
     warns and exits 0 (zh matches), and `terraform test` fails on the cached-package checksum mismatch. -->
The independent Cloud SQL backup root (STA-359) is included for its mock
provider plan tests even though it is exempt from Deploy; these tests
neither contact GCP nor apply infrastructure.
Terraform reads only files, so a folder named like a test, `.tf` or `.tf.json` file does not
make a root tested or make its parent a Terraform folder. An empty list exits red, so the target cannot pass by testing nothing. The shared hook also runs
this recipe in older pushed trees, whose own script has no `tested`, so that list comes from the
script beside the Makefile, with `--repo .`. Both calls go through `uv run --no-project`, so an
older tree's own `pyproject.toml` is never read or synced, and a tree with no registry runs
neither. The selector adds it for a `.tf`, `.tf.json`, `.tftest.hcl`,
`.tftest.json`, `.tfvars`, `.tfvars.json` or `.terraform.lock.hcl` file under `infra/`, for the
registry and that script, for `scripts/deploy_decide.py` (whose `GATEWAY_TREES` the check reads), and
for the mise pin. It also adds it for each file a tested root
reads, such as `infra/main-vm/startup.sh` or `infra/litellm/callbacks/`'s Python:
`terraform_roots.py`'s `reads` finds every `templatefile` or `file*` call (`file`, `fileset`,
`filemd5` and the rest) in the root's own `.tf` and `.tf.json` files whose path is a literal
`"${path.module}/<path>"`, and a change below a folder that `fileset` reads counts too. The
root's Terraform test files (`.tftest.hcl` and `.tftest.json`, in the root or its `tests/`)
count the same way, since `path.module` there is still the root. A call
counts where Terraform evaluates it, including inside a string's or heredoc's `${...}`, and
never in a comment or in a string's or heredoc's literal text. In a `.tf.json` or
`.tftest.json` file each JSON string is decoded first and read as a template, object keys
included, because Terraform reads an expression object's keys as templates. An escaped
quote therefore cannot hide a call's path. `reads` and `check` skip a variable's `default`
and `description` and an output's `description`, keys and values alike, because Terraform's
JSON syntax takes them literally (`LITERAL_JSON` lists them). A string JSON cannot decode is
skipped, since Terraform refuses that file. `check` refuses a read whose path is a symlink, holds
one or passes through a linked folder, since the selection matches changed paths at or below
the read and never follows a link to its target. For a `fileset` whose literal pattern has
one part (no `/` or `**`), only the paths that pattern selects in the folder count. A
matched link to a folder counts too. Terraform 1.17's `fileset` skips it today, but its
target can later become a file, which `fileset` reads while the pre-push selection sees
no change. A
comment beside the pattern argument does not hide the pattern. Any
other pattern counts the whole folder, which the check walks without following a link: one
that can reach a subfolder, one with a `[class]` or `{a,b}` set, or one that is not literal.
A path's `..` is resolved by name before the link check, as Terraform resolves it before
reading, so `${path.module}/link/../x` reads `<module>/x`.
The pushed tree's registry and
Terraform files decide, and a tree with no registry reads nothing. The selector reads the
roots only when no Terraform input or tooling file changed, so a pushed registry that TOML
cannot parse still selects the contract, whose `check` call then fails on it. A tree whose
reads cannot be listed, such as a registry entry with no `path` or a `.tf` file that is not
UTF-8, selects the contract too, so `check` reports the cause instead of the hook crashing.

Terraform's plugins listen on a unix socket made under `TMPDIR`, and macOS refuses a
socket path over 104 bytes. A gate's contracts folder is 83 bytes (with a `/Users/djb`
home) plus the worktree's folder name. Since #2526 that put
`contracts-terraform` over the limit for any worktree name of four characters or more,
and it failed with "Unrecognized remote plugin message" though the same tests pass in a
shell. For `contracts-terraform`, `tf-plan` and `tf-apply` the Makefile runs Terraform
with `PLUGIN_UNIX_SOCKET_DIR` set on the command itself to `~/.cache/ge-gate-tmp/contracts`
unless the caller set a non-empty one, in the environment or on the `make` command
line; an empty value counts as unset. The Makefile makes the folder in use before
Terraform runs when its path is absolute; Terraform resolves a relative path after
`-chdir`, so the caller makes that folder. `cli/tests/test_contracts_terraform_socket.py`
tests each of these cases. The gate's temp names are unchanged: the worktree's folder
name is the user's choice, so no name length is safe.

Zero's Cloud SQL proxy and driver socket tests instead make private socket directories
under `~/.cache/ge-zero-sockets` (STA-728, 2026-12-09); their paths no longer include
the gate's worktree name. The production socket directory is unchanged.

## Merge-result check

Git rule 14 stopped running this check before merges on 2026-11-30, so a merge
goes straight to `gh pr merge <pr> --squash --match-head-commit <vetted head>`. The
script stays for a run by hand: `uv run python scripts/merge_check.py <pr>`,
from a checkout of this repository, tests the PR on the branch it will land
on. The hook tests a branch head against that branch's own merge base, so two PRs
that each pass can still break main once both are squashed onto it (#2272 and
#2273, 2026-11-19). The check asks `gh pr view` for the PR's base branch, which is
main for all but stacked PRs, and resolves that branch and the PR's
`refs/pull/<pr>/head` with `git ls-remote`. It fetches each advertised commit by
SHA with `--no-write-fetch-head`, so concurrent checks cannot exchange results
through `FETCH_HEAD`, and a clone whose fetch refspec names only main can still
check a stacked PR. A missing ref or a server that refuses the SHA exits 2. A
head that already contains the branch is checked too, because a `--no-verify`
push skips the gate.

It builds the squash result with `git merge-tree` and checks it out detached in
the gate's temp folder, which `scripts/gate_temp.py` owns: each `ge-prepush-*` and
`ge-bounded-suite-*` folder carries an `owner.pid` marker and is removed on the way
out however the gate ends, SIGTERM, SIGINT and SIGHUP included, with `TMPDIR` and
pytest's numbered basetemps inside it; one bounded pass at gate start removes a
gate folder whose `owner.pid` names a dead process (one from a gate older than that
marker is left for an operator), and a registration this clone holds for a tree whose
folder is gone goes with it; a folder a live owner still holds is kept, a dead folder in
this root goes whichever clone registered its tree, and only a folder outside this root
is left to the clone that owns it; on a signal an earlier Python handler stops the children that write into
the folder and the context manager's own exit removes it afterwards, a stop sent to the gate alone
reaches each group the runner created once and only after that child's marker exists (inside a
gate the runner owns the command's group and a call passing a non-default `process_group` or
`start_new_session` is refused), a signal nobody
handles reaps every open scope first, an ignored signal leaves them in use, and a run
records its gate root so a scope opened after stepping into the pushed tree still
lands under it, and the bounded suite takes that root too; a folder still being built
is no leftover, and a killed owner's folder and its worktree stay while a lane or a
command it started still records a live pid under `lanes/` or `children/`, and a ps
state starting with Z or X has already exited. A signal-zero probe avoids a process-table
scan when the kernel says a group is absent or its ID cannot fit a PID; a possible group
or any other OS error still gets the scan, including the zombie check.
The group cleanup test checks a live child after its group leader exits.
`run_touched_tests._pushed_tree` also sets `TMPDIR` there for tier 1. The gate subprocess
inherits the caller's environment,
including `PATH`, at launch, then sets `TMPDIR` and Python's temp directory to the gate
scratch before importing or executing the merged gate. The one value it does not inherit is
`UV_PROJECT_ENVIRONMENT`: the check binds it to the merge tree's own `.venv` for tier 1 and
for the gate subprocess, whatever the caller exported, and a `.venv` symlink in the merge
tree exits 1. Its lanes take worker ids from the slots they hold,
like any gate's. A conflict (`git merge-tree` exit 1) exits 1 before
anything runs. It then runs this checkout's `scripts/polling_policy.py --check-diff` from the branch tip to
the merge result, as the hook does for a pushed range, and exits 1 when that
refuses new polling, since a `--no-verify` push skipped that check. The script sits
beside `merge_check.py`, and a missing one fails the check rather than skipping it.
The hook's
review-receipt check is not repeated, because a receipt belongs to the branch's
commits, which the merge does not change. Any other git or `gh` failure, such as an unknown PR number, exits
2 and names the command, as does a command that cannot start, such as `gh` missing
from `PATH`. Tier 1 imports the entry points named on the import line
of `images/control-plane/Dockerfile` from the merged source tree. Each wheel in that
image packs its whole `src/<package>` folder, so the same modules load, and the
wheels themselves are built and checked by Build images. It then runs
`pytest --collect-only` on each `testpaths` suite in its own run, so two suites'
test files with one basename could not fail one combined collection. A configured testpath that is not a directory fails tier 1 and is named in
the output. Collection needs no database and no `GE_` setting. Tier 2 takes the files where the merge result
differs from the branch tip, which is the PR's effect on that branch. An edit that
`git merge-tree` moved into a file the branch renamed counts at the new path, and
a deleted file still counts. Paths are carried losslessly, including whitespace.
It runs the merge result's own `scripts/run_touched_tests.py` and sibling modules
in a fresh subprocess rooted in that tree. A missing gate fails the check, as does
any module loaded from the launching checkout's scripts directory. It runs
`run_touched_tests.execute_gate` over those files, compared against the tip, so
the merge result gets the same selection, make targets, lint and static checks a push gets, and
exits 1 on anything the push would refuse. That includes a code file no test
imports or reads, which the gate refuses as unmapped code. It passes the gate git's
rename records for the same range (`run_touched_tests._diff_changes`, renames only),
as the hook's `execute_groups` does, so a module renamed together with its test
imports is not refused at its old path. The test runner takes
one lane per 25 test files, up to four, and `GE_TEST_MAX_LANES` lowers that limit.
A package outside that runner (`services/zero/`, `motion/`, `landing/`) runs its
own suite when one of those files is in it, through
`run_touched_tests.run_node_packages` as in the gate. A test that only the base
branch changed runs only when the map ties it to one of those files.

The check runs the PR's code on the merger's machine, with no sandbox, which is the
same trust as checking out the branch and running its tests. It refuses a PR from a
fork (`isCrossRepository` in `gh pr view`) before fetching anything, so it runs only
branches that collaborators of this private repository pushed here. The hook already
ran that code on their machines, and the next release deploys it to production.

After both tiers it asks `gh pr view` for the base branch again and fetches that
branch once more. If the PR was retargeted or its branch moved during the check,
the check exits 3 and asks for another run, because `--match-head-commit` pins the
head and not the base; it does not loop. A pass prints the
head it checked and `gh pr merge <pr> --squash --match-head-commit <head>`, so the
merge lands on that head. The check holds no lock, so another merge can still land
in the moment between a pass and the merge it guards.

`cli/tests/test_merge_check_decisions.py` runs the check's own decisions with Git, `gh`,
process, import and filesystem boundaries mocked, each test under a second: the base
and head it selects, its exits for a conflict, a fork, a retarget, a moved branch and a
failed tier or gate, the paths and environment it hands the merged gate, the embedded
runner's refusal of launcher-loaded modules, and the gate's rename and copy parsing, make,
web and package selection and refusal of unmapped code. Its process doubles raise
`CalledProcessError` on a failing exit under `check=True`, as `subprocess.run` does, and
the branch and tip are asserted read on each side of the gate. It does not establish real
`git merge-tree` results, a real child's `TMPDIR` and virtual-environment isolation,
dependency installation or suite execution.
The tests add no pre-merge gate.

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

After each push, wait for reviews of the new commit and read the comments
before merging. Group related fixes and check their callers together before
pushing again. Using `--no-verify` skips local checks only (Git rule 15).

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

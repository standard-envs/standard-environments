---
type: runbook
title: "Runbook: Harbor Update"
description: "Move the Harbor fork onto a new upstream release with scripts/harbor_update.py, re-patch what conflicts, and move this repo's pin to the result."
resource: "scripts/harbor_update.py"
tags:
  - runbook
  - harbor
  - fork
  - pin
  - upstream
timestamp: "2026-10-13T16:30:00Z"
status: stable
sources:
  - "scripts/harbor_update.py"
  - "scripts/harbor_branches.py"
  - "scripts/build_batch_runner_image.py"
  - "mise.toml"
related:
  - "okf/architectures/harbor-fork-chain.md"
  - "okf/runbooks/beast-wheel-validation.md"
depends_on: []
implements: []
supersedes: []
---

# Runbook: Harbor Update

Use this when upstream Harbor publishes a release. Nothing is ever pushed to
upstream: the fork's `upstream` remote has its push URL set to `DISABLED`.

## How the fork is laid out

For each upstream release the fork holds the upstream tag and one branch,
`patched/<tag>`: that tag plus our patches, one commit per patch. Old branches
are never deleted or force-pushed, so every commit this repo has pinned stays
reachable. A fix between releases is one pull request into the current
`patched/<tag>`.

The patch commits are the only record of what we changed and why. Each one ends
with three trailers, and the tool refuses a stack that has a commit without them:

```
antigravity-cli: deny web tools by default

Patch: agy-deny-web
Why: a task that forbids web access must not be graded on a run that browsed
Proof: tests/unit/agents/installed/test_antigravity_cli.py
```

A later fix to the same patch reuses its `Patch:` slug. The next update folds
it into that patch's commit, under the first commit's message. A fix that
edits a file some patch in between also edits stays a separate commit in its
original place, so the stack replays in the order it was written.

Merge every fork pull request by rebase. A squash merge writes GitHub's own
message and drops the trailers. A commit that landed without them gets a row in
`scripts/harbor_patch_trailers.toml`, keyed by its full commit. The row gives the
fork pull request the commit came from, plus `patch`, `why` and `proof`. The tool
reads a row only for a commit that carries none of the three trailers. The next
update writes the row's trailers into the replayed commit, so the new stack needs
no row. A blank line between those three lines and a later trailer, such as
`Co-Authored-By:`, ends the block git reads, so such a commit needs a row too.
The file holds the squash merges that landed without trailers, on
`patched/v0.25.0` (harbor-patches#95 to #125) and `patched/v0.28.0`
(harbor-patches#128 to #134, #136 to #146, #149 and #151), and twelve commits of
harbor-patches#150 with that blank line. A row is refused by name when it has no full commit,
when `pr` is not a number, or when `patch`, `why` or `proof` is missing, not text,
blank, or longer than one line. Each value becomes a trailer, and a trailer holds
one line. A registry that is not valid TOML is refused, naming the file and where
its syntax breaks.

A branch's upstream base is the commit its name gives. `patched/vX.Y.Z` stands
on upstream's tag `vX.Y.Z`, and `patched/at-<sha>` stands on the commit `<sha>`,
written in full as `update --at` names it. Every commit after that base is ours.
Because the base comes from the name, an upstream side branch that holds one of
our commits does not move a base or change which `patched/*` branch is newest. A
branch is refused by name when its name has neither form, when it does not hold
the commit its name gives, or when no upstream branch holds that commit, since a
base must be upstream code. A `patched/vX.Y.Z` branch is also refused when
upstream does not publish the tag `vX.Y.Z`, so a tag made locally or fetched from
the fork cannot mark our commits as a release. A `patched/at-` name carrying only part of its commit,
the form `update --at` wrote before, is refused the same way and must be renamed
with the full commit; the fork has no such branch. `status`, `pin`, `checkout`
and an `update` that starts a run fetch
upstream's branches and tags before they read a base, and drop each branch
upstream deleted. `update` refuses a target that no upstream branch holds before
it makes any branch, whether the target is a release tag's commit or an `--at`
commit. It also refuses, before making a branch, a target that neither holds nor
is held by each `patched/*` branch's base, since every later read would refuse
the new branch (see the ordering rule under "Moving an editable checkout"). A
local tag that differs from upstream's tag of the same name stops that fetch,
and git's refusal names the tag. A tag upstream withdrew stays in the checkout,
since git keeps fetched tags, so a base is trusted only while an upstream branch
still holds it.

When an update builds its replay queue, it takes every commit after the old
branch's base that the target does not hold. A commit the target holds, because
upstream took the stack as it was, is left out. A patch commit that upstream
holds only on a side branch, or merged after the release, is still queued. A
patch whose change the target holds under another commit replays empty and is
dropped as already in upstream.

`update <tag>` takes only a `vX.Y.Z` tag, because the branch it makes must name
its base. Any other tag is refused before a branch is made; `update --at <tag>`
stands on that tag's commit instead.

The name `upstream` is reserved for Harbor's own repository. In a checkout where
`upstream` names another remote, such as the fork, `status`, `pin`, `checkout` and
an `update` that starts a run stop with "`upstream` remote is not
https://github.com/harbor-framework/harbor.git" before they change anything.
`update --continue`, `--drop` and `--abort` act on the run already recorded and do
not check that remote. Rename the remote, then run the command again.

## Commands

All four run from this repo and work in a fork checkout, `~/Projects/harbor-patches`
unless `--fork <dir>` is given.

| Task | What it does |
|---|---|
| `mise run harbor:status` | Prints the newest upstream tag, the fork's newest `patched/*` and our pin. Exits 3 when the newest `patched/*` is not based on that tag or a later upstream commit, or when our pin is not its tip. |
| `mise run harbor:update [<tag>]` | Re-patches onto the newest upstream `vX.Y.Z` tag, or the one named. `--at <sha>` targets a commit on an upstream branch instead (a tag and `--at` together are refused); `--no-push` rehearses, and the run stays a rehearsal through every later `--continue` and `--drop`. A run refuses to start when its worktree path already exists, and one that cannot record itself removes the worktree and branches it made. |
| `mise run harbor:update --continue` | Resumes after a conflict has been re-patched and staged. |
| `mise run harbor:update --drop <slug> --reason "..."` | Leaves every queued commit of a patch out of the new stack, recording why. Commits of that patch already replayed earlier in the stack stay, and the pull request says so. |
| `mise run harbor:update --abort` | Removes the worktree and the two local branches of a run that has not been pushed; refuses once the refs are on the fork. |
| `mise run harbor:pin [<commit>]` | Moves this checkout's pin to a commit on a `patched/*` branch, by default the newest `patched/*` tip, and runs `uv lock`. If the lock fails, the pin lines go back. |
| `mise run harbor:checkout <path>` | Moves an editable Harbor checkout to the newest `patched/*` and runs `uv sync`. |

## What an update does

1. Adds the `upstream` remote if the checkout lacks it, and fetches its tags.
2. Creates `patched/<tag>` at the upstream tag and a worktree on `sync/<tag>`
   beside the checkout, in `harbor-patches-worktrees/`. It refuses to start
   when a local `sync/<tag>` already exists, and leaves that branch alone.
3. Replays the previous stack with `git cherry-pick`, patch by patch. A patch
   whose every commit replays empty is dropped as already in upstream. A patch
   whose replayed commit has no `Patch:` trailer, because the registry described
   it, gets that patch's three trailers added to its message.
4. Refuses a worktree with uncommitted changes, untracked files included: the gate
   would test them but the push would leave them out. Then runs the fork gate in
   the worktree: `uv sync --locked` (a patch that changes
   dependencies must commit its `uv.lock`), the unit suites under
   `tests/unit` and `packages/rewardkit/tests`, ruff on the Python files the
   stack changes, and both wheels built by `build_harbor_wheels`, the function
   the image builders use.
5. Pushes the tag, `patched/<tag>` and `sync/<tag>` to the fork in one atomic
   push and opens a pull request from `sync/<tag>` into `patched/<tag>`, unless
   no patch is left in the stack. Its diff is exactly our
   patch set and its body lists each patch as kept, rewritten or dropped.

Merge that pull request by rebase, not squash, so one commit per patch
survives. Then set the fork's default branch to `patched/<tag>`.

Until it merges, `patched/<tag>` is bare upstream and the stack lives on
`sync/<tag>`. `status`, `pin`, `checkout` and a later `update` all refuse that
branch and name the pull request to merge.

The command records the run in the fork checkout's git directory as
`ge-harbor-update.json`, which is how `--continue` finds it in a new process.

A pushing run refuses to start without `gh` on PATH. A red gate, a failed push or
a failed `gh pr create` ends the command with exit code 1 and names the command
that failed. The run stays recorded; fix the cause and run `--continue`. After the
push, `--continue` does not push again and opens no second pull request when one
from `sync/<tag>` is already open or merged.

## When a patch conflicts

The command stops with exit code 2 and prints the patch's slug, its `Why` and
`Proof`, the conflicted files, and the upstream commits that touched those
files since the previous base. Then either:

- re-patch in the worktree against the new upstream logic, `git add` the
  result, and run `mise run harbor:update --continue`; or
- run `mise run harbor:update --drop <slug> --reason "upstream #NNNN covers it"`
  when upstream's own change does the job.

A re-patched commit keeps its original message. If the reason or the proof
changed, amend the message before continuing.

## Moving this repo's pin

After the fork pull request merges, in a worktree of this repo:

```bash
mise run harbor:pin
```

It fetches upstream's branches and tags as `update` does, rewrites every
`pyproject.toml` line that pins the fork at the old commit, runs `uv lock`, and
prints the breaking entries upstream's `CHANGELOG.md` gained between the two
bases. Put those entries in the pull request's "Rules this sets for users" box.
The new commit must sit on a `patched/*` branch, above the base that branch's name
gives. A commit below the tip, as this repo's pin often is, is read against that
branch's base. A commit on no `patched/*` branch is refused before any file
changes, and the refusal names the commit. Its base could only be guessed. Pin a
commit from a `patched/*` branch instead. A branch's base itself is refused the
same way, since it carries none of our patches and pinning it would drop the
whole stack. A commit that two `patched/*` branches
hold above different bases is refused too, and the refusal names both branches. A commit that shares no history with the
current pin is also refused before any file changes. So is a stack holding a commit with neither
trailers nor a registry row, and the refusal names that commit. The rest is "Changing the pin" in the
[Harbor fork chain](../architectures/harbor-fork-chain.md): the images rebuild
their wheels from the new pin, and no image is published by hand.

A new worktree's `mise.toml` is not trusted, so `mise run` refuses there; the task
is `uv run python scripts/harbor_update.py pin`. Before pinning, list what the move
carries, since another session's patch may sit under yours:

```bash
git -C <fork checkout> log --oneline <current pin>..origin/patched/<tag>
```

A pin move changes only the pin lines and `uv.lock`, which no Harbor test names. The
push hook runs these nineteen on any `uv.lock` change (`HARBOR_READERS` in
`scripts/run_touched_tests.py`). Measured 2026-11-11 on two workers: 326 tests in
22 s for the first five in ge-core (`test_harbor_pin_artifacts.py` adds under a second;
`test_harbor_pin_refusals.py` ran 14 tests in 1.3 s on 2026-11-16, `test_error_policy.py` 62 in 0.2 s on 2026-11-14), 84 tests in 39 s for the roster.

| Test | What a red result means |
|---|---|
| `test_harness_launch_snapshot.py` | a CLI is started with a different command, env or config for a model name or key GE sends |
| `test_harness_registry_integrity.py` | a harness row's facts no longer match Harbor's source (a quoted line moved), so discovery would refuse the pin |
| `test_harbor_pin.py` | the pin lines, the lock and the installed Harbor disagree |
| `test_publishable_files.py` | `se push` no longer selects the files the installed Harbor's `Packager.collect_files` publishes: a root file, a content folder, a `.harborignore` scope or rule, link handling or the default ignores moved (STA-802) |
| `test_error_policy.py` | Harbor's error policy table (`harbor/models/trial/error_policy.py`) moved, was renamed or changed a row SE reads at runtime: which agent errors count their reward and which failures retry (issue 1863) |
| `test_gcp_batch_egress.py` | our egress sidecar image copies a file the pinned Harbor's sidecar context no longer carries, or misses one it added, so Build images fails (harbor-patches#141 removed `gost.yaml`) |
| `test_harbor_pin_artifacts.py` | the installed Harbor drops a sidecar's restored reward, no longer holds artifact paths inside the artifacts dir, follows a link swapped into a mounted entry (or skips a host fault as if it were one), or no longer hands a mounted verifier dir back before the reward is read, or a collect hook on `main` or a sidecar stops getting the type of the agent run's recorded error in `HARBOR_AGENT_EXCEPTION` (harbor-patches#114), or a Docker folder download writes an archive copy again or copies a folder whole after a full disk, or stops copying it whole after a pack fails for another cause (harbor-patches#115) |
| `test_harbor_pin_cpus.py` | a GE Docker environment no longer writes main's `cpuset` as wide as its quota, the pick stops avoiding the cores the engine reports running containers hold, two starts on one host pick cores or run `up` without the host flock, a task that leaves `pin_cpus` unset gets a `cpuset`, a task with no `cpus` fails to start or pins without a warning, or a fractional `cpus`, a Windows host or more cores than the host holds is not refused before `up` (harbor-patches#116, `STA-353`) |
| `test_harbor_pin_criteria.py` | RewardKit's 13 file-reading built-in criteria stop refusing symlinks, workspace escapes, `tests/reference`, or non-regular files, `file_not_exists` follows dangling symlinks, or `image_similarity` `path2` stops resolving references (harbor-patches#113, `STA-142`) |
| `test_harbor_pin_judge_cache.py` | RewardKit's own runner no longer grades parts that share a judge in one request, groups guarded parts that read different files, or sends individual criteria one cached prefix (harbor-patches#105) |
| `test_harbor_pin_multistep.py` | a multi-step `mean` no longer divides by the configured steps, so a chain stopped after 2 of 8 reads 1.0 (harbor-patches#109) |
| `test_harbor_pin_reasoning.py` | Antigravity reasoning and completion token totals no longer match the agent stream |
| `test_harbor_pin_refusals.py` | the installed Reward Kit no longer grades a part the provider refused as too large in halves or sends a refused system-only request again with a user turn, Codex has no home when the agent cannot enter `/installed-agent`, Claude Code starts under a task's `LD_PRELOAD`, a refusal is graded instead of scoring 0, a Claude Code run that ends after the fallback event does not raise the refusal, one that timed out after it stays a timeout, an Antigravity one-turn zero-token Gemini filter block does not raise `AgentSafetyRefusalError` and score 0 (harbor-patches#153), or a one-machine trial whose agent ran out of context or output tokens ends void instead of graded (harbor-patches#125) |
| `test_harbor_pin_regrade.py` | a regrade stops planning the verifier phase of a shared step under an allowlist (harbor-patches#104) |
| `test_harness_host_coverage.py` | a harness GE offers has no host coverage behind an allowlist |
| `test_launch_options.py` | the launch options Harbor declares no longer fit GE's policy |
| `test_agents_roster.py` | the launcher's roster no longer matches Harbor's agents and routes |
| `test_local_runner_environments.py` | a GE Docker environment no longer passes the installed Harbor's options check at job start, or Harbor renamed or dropped a constructor argument the runner writes (the 0.28 `stream` to `enable_ssh` rename, `STA-378`) |
| `test_evaluation_config_runner_fields.py` | a trial config the installed Harbor writes leaves its run without an evaluation identity, so no leaderboard gains it (0.28's `schema_version`, `override_error_policy` and `environment.record`, `STA-378`; 0.32's `atif_versions` and `atif_allow_major_conversion`, `STA-2155`) |

A launch snapshot diff is reviewed case by case, then rewritten with
`uv run python packages/ge-core/tests/test_harness_launch_snapshot.py`. The snapshot runs each
agent's `configure()` before `run()`, as Harbor 0.28's `setup()` does. On a move
within one upstream release nothing else is needed.

## When upstream's release moves

A new upstream release changes behavior in files our patches never touch, and that
merges with no conflict. The replay and the fork gate do not see it. At 0.25.0,
upstream changed how every model name is parsed: three gateway routes broke, the
fork gate was green, and every retained proof still admitted them. So a release
move adds three steps before this repo's pin pull request opens.

1. Keep the old pin beside the new one. Before the pin pull request merges, make a
   second worktree at `main`, which still holds the old pin, and check the Harbor it
   installs. It answers "did the update do this?" with one rerun:

   ```bash
   git fetch origin
   git worktree add --detach .worktrees/harbor-<old version>-baseline origin/main
   cd .worktrees/harbor-<old version>-baseline && uv sync --locked
   set -o pipefail
   uv pip freeze | grep '^harbor'   # the fork commit must be the old pin
   ```

2. Read the launch snapshot diff. Rewrite the fixture on the new pin and read every
   changed case; each one is something a CLI now receives differently. The fixture
   holds each gateway-routed harness with a slash-free alias and with a provider-led
   name, because a dropped first segment shows only with the second.

3. Run one real trial per gateway-routed harness, with a model name production
   routes use, on the task that needs no MCP server:

   ```bash
   se registry smoke-gateway --harness <name> \
     --task cli/example/gateway-smoke-hello \
     --model <a model recent production routes carry> \
     --record-dir <jobs folder> --record-tag <tag>
   ```

   computer-1 drives a desktop, which this task's image does not have; its trial
   uses `cli/example/demo-computer`. It was not run at the 0.25.0 move.

   `proven` requires `exception_info: null`, a valid verifier `reward == 1.0`, and
   positive token usage from `agent_result` or a single pre-revocation LiteLLM
   `key_usage` read; a failed or zero-token trial exits non-zero without recording
   a proof or copying into `--record-dir`, and names the failing check (`exception`,
   `reward`, or `tokens`) on stderr. Run a failing harness on the old pin before
   blaming the update.
   The old-pin trial uses the baseline worktree's own `se` and Harbor, so one release
   chooses the model name, runs the trial and checks the result. Run it from the root
   checkout, which holds `.env`, with its proofs kept out of the main ledger:

   ```bash
   B=<root>/.worktrees/harbor-<old version>-baseline
   GE_DATA_DIR=$HOME/.cache/ge-baseline-data \
   GE_RUNNER__HARBOR_BIN=$B/.venv/bin/harbor \
     mise exec -- $B/.venv/bin/se registry smoke-gateway --harness <name> \
     --task <root>/cli/example/gateway-smoke-hello \
     --model <the same model> --record-dir <jobs folder> --record-tag <tag>
   ```

A route that passes on the old pin and fails on the new one is fixed in the fork, so
the model names runs record do not change, and the pin moves to that commit. The pull
request body carries the trial table: harness, old pin, new pin.

## Moving an editable checkout

```bash
mise run harbor:checkout /mnt/HDD14TB/datasets/harbor
```

The command finds the fork by URL, so the fork's remote can have any name
except `upstream`, which is reserved (see above). It also adds the fetch-only
`upstream` remote if the checkout
lacks it, and fetches its branches and tags; the tags give each `patched/vX.Y.Z`
branch its base.
Branches are ordered by the base their names give, so a `patched/at-*` branch is
placed by the upstream commit in its name. Each base must hold the one before it.
Two branches on upstream commits neither of which holds the other, such as an
`--at` commit on a diverging upstream branch, are refused by name, since neither
is newer. Every command that reads the branches stops until one is deleted.
It refuses a checkout with uncommitted changes to tracked
files and leaves it where it is.

## The first stack

With no `patched/*` branch on the fork there is nothing to replay. The command
creates the branch and the worktree and stops. Build the stack there by hand;
`--continue` then checks the trailers, runs the gate and pushes. A patch left out of
the first stack is recorded with `--drop <slug> --reason "..."`, which on a first
run only records it.

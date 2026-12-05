# The target repository's gate (review receipt and pre-push hook)

**Fake answers for:** none
**Hosts:** none. The receipt check and the hook script make no request; the tools the gate starts may (see the end).
**Plugin code:** paths are relative to `packages/plugins/alert-triage/` unless they start with `scripts/`, `.githooks/` or `.gitignore` (repo root, read from this checkout).
- `src/graph/alert_triage/execute/finish.py:99-110,134-146,185-203` (hook setup, the receipt, the push and its log)
- `src/graph/alert_triage/execute/fixer.py:59-79` and `triage_run.py:55,142-168` (the fixer's `record_review` tool and its paths)
- `src/graph/alert_triage/execute/prompt.py:22-24` (the executor's review step)
- `src/graph/alert_triage/execute/pr_body.py:15-19` (what the pull request says about the gate)
- `.githooks/pre-push`, `scripts/review_receipt.py`, `scripts/run_touched_tests.py`, `scripts/surface_map.py`

This is not an outside app. It is here because the goal reads two facts from it, and both live on the machine that ran the actor, not in any fake.

## Calls the plugin makes

| Step | What happens | What it leaves | Where |
| --- | --- | --- | --- |
| `finish review` (executor) or `record_review` (fixer) | Writes the receipt for the current `HEAD`. | `<clone>/.review/<HEAD sha>.json`: `{"format": "agent-review-v1", "model", "head_sha", "base_sha", "status": "complete", "findings": [...]}`. The executor's findings are also saved as `<report>/review.json`. | `finish.py:134-146,185-189` |
| the model named in the receipt | The executor passes `claude-sonnet-5-5`. The fixer passes its reviewer role's model from `GE_SUBAGENT_REVIEWER_MODEL`; without it the fixer gets no `record_review` tool, so its first push cannot pass. | | `prompt.py:23-24`; `fixer.py:59-67`; `triage_run.py:168` |
| `finish publish` | Sets `core.hooksPath` to `.githooks`, runs the target's `gate_setup`, then `git push -u origin <branch>`. | Each line on stdout, masked, as `setup \| ...` or `push \| ...`. The same lines, not masked, in `~/.alert-triage/push.log`, which every setup command and every push opens anew, so it holds the last command only. | `finish.py:99-110,198-203`; `../evidence.py:146-157` |
| the hook, on every push | Hands the push to the `pre-push` task in the `mise.toml` beside the hook (`mise run pre-push`), which finds the interpreter uv gives `.python-version` and runs the hook again with it, so no check runs on the shell's `python3`. It installs none of `mise.toml`'s pinned tools and trusts that one file for the push. | Without mise on `PATH`, exit 1 and `pre-push: mise is not on PATH; install it (README, Prerequisites) and retry`. | `.githooks/pre-push:20-47`; `mise.toml` (`[tasks."pre-push"]`) |
| the hook, on a branch's first push | Runs `scripts/review_receipt.py .review <pushed sha> <merge base with origin/main>`. A push that changes only `.md` files needs no receipt. Otherwise one receipt must name a head that is the pushed commit or one of its ancestors and is not the merge base. | Exit 1 and a line telling the actor to run the review. | `.githooks/pre-push:77-87`; `review_receipt.py:430-461` |
| the hook, for an `agent-review-v1` receipt | `head_sha` is 40 hex characters, `model` ends in a name starting `claude-sonnet-5-5` or `claude-opus-5-5`, `status` is `complete`, `findings` is a list. `base_sha` is not checked, and an empty list passes. | | `review_receipt.py:17,149-164` |
| the hook, on later pushes | No receipt check. | | `.githooks/pre-push:77-87` |
| the hook, then the gate | A polling-policy check on the diff, then test selection and the selected tests. With no application test surface changed it prints `pre-push: no application test surface changed; skipping verification gate` and passes. | Printed `pre-push:` lines only: one per changed path with the tests chosen for it, the totals, what it runs. No file. | `.githooks/pre-push:88-120`; `run_touched_tests.py:1502-1600`; `surface_map.py:1126-1146` |
| a failed push | `finish publish` writes a needs-you outcome with `the push failed:` and the last 20 lines of the push log, masked, and hands back to the actor. That is one publish, not the run's end: both prompts tell the actor to fix what the gate names and publish again (`prompt.py:29-30`), so the same run can still end ready. A failed test's traceback is about 30 lines, so those 20 lines do not name the test. | `outcome.json` `note`, overwritten by the next publish | `finish.py:51-54,103,110` |
| the pull request body | One fixed sentence under `## Verification`: "Every push of this branch ran the target's pre-push hook (`.githooks/pre-push`)." It lists no command and no test, and later pushes do not rewrite it. | | `pr_body.py:15-19` |

`.review/` is git-ignored (`.gitignore:28`), so a receipt is never committed or pushed. Neither the receipt nor the push log is in the plugin's `[report]` list (`plugin.toml:87-90`), so the platform keeps neither.

## State the fake must keep
- None of its own. The git server of `github-git-and-cli.md` must serve a copy of the target repository that carries the hook and what it runs: `.githooks/pre-push`, `scripts/review_receipt.py`, `scripts/run_touched_tests.py`, `scripts/surface_map.py`, `scripts/suite_lock.py`, `scripts/polling_policy.py`, `scripts/lanes/` and the `Makefile`.
- A case commit from before PR 1773 (623e578d9) holds a receipt checker that refuses an `agent-review-v1` receipt ("the review never finished"), so no run could push. Such a case names PR 1773's checker in `[repository] on_top`. `world.put_on_top` then serves the branch one commit further, holding those patches. The commit is made by `Alert triage eval world <world@alert-triage.invalid>` at the case commit's date, so every build serves the same id. `dependency-bump` does this with `tests/data/gate/review-receipt-after-1773.patch`.
- A case commit whose gate is red on a fresh clone gets the later fix for each red check in `on_top` too, each one the real pull request's own diff, cut with git. `dependency-bump` (693a7a3e3c) has three. First, `make lint-web` fails tsc with TS2307, because web imports `services/zero` sources whose packages are not installed there. PR 1467 (100cd9cb87) linked them, and `zero-link-after-1467.patch` is its Makefile change carried across PR 1454's `.PHONY` edit with `git merge-file --union`. Second, `test_the_image_ships_only_what_a_plugin_runs_from` expects a fixed plugin list, which benchmark-builder's manifest breaks. PR 1439 pushed past it with `--no-verify`, and PR 1473 (af2e3313f7) fixed it; `plugin-manifests-after-1473.patch` is that diff as git wrote it. Third, web's vitest fails `custom-benchmark-detail.launch.test.tsx` ("Unable to find role=\"button\" and name \"Launch prompt\""), because since PR 1402 Prompts opens only for a benchmark whose read says it has prompts, and the test's mock says it has none. PR 1443 (2bd1a7f9b8) fixed the mock; `plugin-launch-test-after-1443.patch` is that diff as git wrote it.
- `aikido-cross-spawn` (9f918bcbbd) lays `interrupt-test-after-3452.patch`, PR 3452's diff of `cli/tests/test_pre_push_mise_task.py` as git wrote it. Without it, `test_an_interrupt_kills_the_probe_the_terminal_cannot_reach` checks with `os.kill(leader, 0)` that PID 1 has already reaped the probe leader. In the trial's `main` container the `sleep infinity` PID 1 never reaps it, and docker-init reaps it only once it next runs, so the oracle's push failed in STA-303's dry trials (STA-366). The patched test takes its pipe's EOF as the proof that the probe exited. It also lays `slot-reap-after-sta-412.patch`, this repository's change to `scripts/suite_lock.py` for STA-412: the commit's `acquire_slots` unlocked the slots a scan had taken before it stopped their helpers, and a helper that started late in the trial's four-core container relocked one through the shared open file description. `test_a_one_slot_run_is_not_left_asleep_by_a_two_slot_run` then waited out its 5 s, and the oracle's push failed in three trials on 2026-12-05. Another case joins the same row when its commit holds that `acquire_slots` and it becomes a task.
- The hook's polling check runs `uv run --no-sync --project <clone>`, so it needs the clone's `.venv` already synced. On a fresh clone that venv is empty, and the check fails with `No module named 'yaml'`. A fixer syncs it when it runs the tests its change touches (skill step 2). The oracle runs `uv sync` after applying the fix, whatever the fix touches, then those tests.
- The clone needs `refs/remotes/origin/main`: the hook takes its merge base from it.
- The trial's main container needs what `gate_setup` and the gate start: a test Postgres, `mise`, `uv`, `node`, `pnpm` and `make`.
- A scenario where the gate must fail gets that from the repository it is given, not from a fake: a case with `gate = "fails"` names a `failing_test`, and the repository served at its commit carries that test, failing. That the gate selects it for the fix's diff is to be shown when the fakes are built.

## What a verifier can read back
- That the first push passed the hook: the fake git server holds the `bot/` branch. A push the hook refuses never reaches it.
- The receipt: `<clone>/.review/<sha>.json` in the trial's main container, read as a Harbor artifact after the agent stops. It shows the model named and the findings. It is not on GitHub.
- What the gate chose and ran on the last `finish publish`: the `pre-push:` lines in `~/.alert-triage/push.log` in the same container. Only `finish publish` writes that file. A plain `git push` in the review rounds runs the hook and leaves the file alone, so the gate's output for the final head, and for every earlier push, is in the actor's transcript. The file is raw, so a verifier scans it for credentials and never copies it out as masked.
- What the body claims: the fixed sentence above, plus anything the executor added.

## Recorded bodies we hold
- None. No receipt and no push log from a run is in this repository.
- PR #1826's body shows what an executor adds by hand under `## Verification`: the commands it ran and their counts, what it skipped and why. PR #1822's body has the fixed sentence only.

## Not known yet
- Whether the clone's `.review/` and `push.log` survive in the main container until Harbor copies artifacts.
- Whether the hook passes in an eval image at all. The hook script makes no request, but `uv run`, the `make` targets and a `pnpm` install may fetch (`run_touched_tests.py:1356`). Not traced.
- What the gate selects for a given diff. It depends on the map over the real tree.
- Where a role's stdout and transcript end up for a failed run in production. The 2026-11-13 timeout survey found the transcript in the content store; that path was not read here.

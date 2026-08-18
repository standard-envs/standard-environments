---
id: 011
title: Prove `ng task init/validate/run/grade` against real Harbor, and name the four gate outcomes
spec: "§4, §3.4, §8.4b"
depends_on: [009]
estimate: M
---

## Context
The CLI exists and shells out correctly — `init`, `validate`, `run`, `grade`, `criteria
list`, `doctor` are all implemented in `cli/src/ng_cli/main.py`. What is missing is evidence:
every test in `cli/tests/` exercises help text, argument rejection, or the reward-file
reader, and none runs `harbor` at all. A thin wrapper's only real failure mode is
disagreeing with the tool it wraps, which is precisely what the current tests cannot catch.

## Scope
In:
- An integration test marked `@pytest.mark.harbor` (deselected by default, run explicitly)
  that does the full loop against real Harbor on a scaffolded task: `ng task init` →
  `ng task validate --skip-quality` → `ng run` → `ng grade`, asserting the gate reports
  nop 0.0 and oracle 1.0.
- Replace the pass/fail rendering in `_gate_runs` with the four §8.4b outcomes, each naming
  the defect rather than showing a red mark:
  - `nop > 0.0` → "criteria pass without any work — the task is not measuring anything"
  - `oracle < 1.0` → "the reference solution does not satisfy the criteria"
  - exceptions > 0 → "**void, not failed** — no reward file was produced"
  - all clear → "gradeable; quality checks are separate"
  Today the void case is caught but rendered as `run failed: …`, which reads as a score of
  zero to anyone scanning output (`main.py:250-258`).
- `ng task validate --json` emitting the same structured outcome the API stores (009's read
  model), so CI and the server agree on the vocabulary.
- `ng doctor` must check the Harbor version against the pin from 002 and say so.

Not in:
- `ng task submit` and `ng component publish` (§4). The upload route exists
  (`routers/bundles.py:38`) but submission is P1; note the gap rather than building it.
- The LLM quality check path beyond what `harbor check` already delegates.

## Acceptance
```
uv run pytest cli/tests -q                       # default: fast, no harbor
uv run pytest cli/tests -q -m harbor             # requires harbor + docker
```
The second run must include `test_full_loop_on_a_scaffolded_task` and pass, and must fail
(not skip) if `harbor` is on PATH at the wrong version.

```
cd $(mktemp -d) && uv run ng task init acme/demo && uv run ng task validate acme/demo --skip-quality --json
```
prints JSON containing `{"outcome": "passing", "nop_reward": 0.0, "oracle_reward": 1.0,
"exceptions": 0}` — and for a deliberately broken task (delete `solution/solve.sh`) prints
`{"outcome": "void", ...}` rather than an outcome of `oracle_below_one`.

## Notes
- Harbor shim: `cli/src/ng_cli/_harbor.py` (`harbor()`, `read_reward()`, `main_score()`).
  `main_score` deliberately raises rather than guessing which dimension is the score — keep
  that, and surface the raise as its own named outcome if it fires.
- Gate implementation to change: `cli/src/ng_cli/main.py:176` (`task_validate`), `:239`
  (`_gate_runs`), `:268` (`_score_with_agent`), `:292` (`_gate_quality`).
- Profile checks live in `cli/src/ng_cli/_profile.py` and are already unit-tested — leave them.
- 010 runs the same two rungs server-side; both must use one vocabulary, so land 009 first
  and have both read from it.

## Review

**`t011-rename` (rename-only pre-step, branch `t011-rename`).** Ruling R30 (`ge`, not `ng`)
applied across the repo. The ticket text above is a historical record and still says `ng` —
read every `ng_cli` / `uv run ng` in it as `ge_cli` / `uv run ge`. The paths in `## Notes`
are now `cli/src/ge_cli/_harbor.py`, `cli/src/ge_cli/main.py`, `cli/src/ge_cli/_profile.py`;
line numbers are unchanged.

What moved:
- Package `cli/src/ng_cli` -> `cli/src/ge_cli` (`git mv`), distribution `ng-cli` -> `ge-cli`,
  console script `ng` -> `ge`. `uv run ge --help` works; `uv run ng` no longer resolves.
- Profile table `[ng]` -> `[ge]` in the writer (`_profile.profile_block`), the reader
  (`_profile.check_profile`), and the `cli/example/demo-sheet` fixture. This closes the live
  bug in harvest §011 Q1: a bundle scaffolded by the CLI and ingested by our own server
  recorded `profile_version = NULL`, because `bundles.PROFILE_TABLE` is `"ge"`.
- Brand spellings outside the CLI: `ng-summary.json` -> `ge-summary.json`, gate tempdir
  prefix `ng-gate-` -> `ge-gate-`, apex world-image prefix `ng-apex-world-` ->
  `ge-apex-world-`, web UI title/localStorage namespace `ng.*`/`ng:*` -> `ge.*`/`ge:*`.
- `jsonpath-ng` is a third-party package and was deliberately left alone.

Not done here, deferred to the functional 011 round: harvest §011 Q1 recommends option (c),
a parser that *accepts* both `[ng]` and `[ge]` while emitting `[ge]`. This branch only moves
the writer and reader to `[ge]`; it adds no dual-read compatibility, because that is a
behaviour change rather than a rename. Any `task.toml` already on disk carrying `[ng]` now
fails `check_profile` instead of being silently dropped at ingest — louder, but still a
change in what an old bundle does.

Also fixed in passing: `packages/ge-core/src/ge_core/adapters/local_storage.py` failed
`ruff format --check` on `main` at `376a305` (verified by stashing this branch's diff and
re-running the gate). Whitespace only, no behaviour change — done because a red gate does
not land.

Evidence: `make check` -> `All checks passed!`, `217 files already formatted`,
`554 passed, 1 warning in 28.93s`.

**R31 bit, and it is worth recording.** The shared `ge_test` database was stamped to alembic
revision `007a1b2c3d4e` by the 007 worktree while this branch was verifying. That revision
exists in no other worktree, so every API and worker test errored at setup — 371 passed,
183 errors. Verified this is not the rename: a throwaway detached worktree at untouched
`main` (`376a305`) failed identically on `services/api/tests/test_bundles.py` at the same
moment. The gate result above was re-taken against an isolated scratch database
(`GE_API_TEST_DATABASE_URL=...ge_test_t011`, created and dropped around the run) on a
from-scratch `.venv`. R31 says revisit only if it actually bites; it bit.

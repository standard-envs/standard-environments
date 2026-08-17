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

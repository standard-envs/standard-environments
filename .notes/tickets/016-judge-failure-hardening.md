---
id: 016
title: Harden judge failures — a transient API error must not void the trial
spec: "§5.3a (must-fix), D13, §5.2a"
depends_on: [015]
estimate: M
---

## Context
The spike found that a judge API error voids the **entire trial**, not just its dimension:
rewardkit catches only `litellm.Timeout`, so auth, rate-limit, and overload errors propagate,
no reward files are written, and Harbor reports `RewardFileNotFoundError` — taking the
programmatic dimensions down with the judge. The spec marks this "must-fix before any scale
run", because at 480-task scale transient 429s would void whole trials. A second, subtler
failure was found in the corpus harness itself: a judge whose sandbox failed to initialise
returned well-formed **0.0 scores** with reasoning saying the files could not be read — a
grading failure wearing the costume of a real zero.

## Scope
In:
- Retry with backoff around judge invocation in the platform verifier image, covering
  rate-limit, overload, auth-transient, and connection errors — not just timeout. Bounded
  attempts, jittered, with the attempt count recorded in the output.
- On terminal judge failure, fail **that dimension** explicitly rather than letting the
  exception propagate: programmatic dimensions must still produce their reward files, and
  the judged dimension must be recorded as errored, not as 0.0.
- Blind-judge detection: if every criterion in a judged dimension scores 0.0 *and* the
  reasoning matches read-failure shapes ("sandbox failed", "could not be read", "permission
  denied", …), mark the dimension errored. The apex harness already implements exactly this
  in `tests/.lib/apex_finalize.py`; lift it into `ge-criteria` / the verifier image so it is
  not a per-corpus patch.
- Surface the distinction downstream: an errored dimension must reach `trial_rewards` (or an
  adjacent column) as errored, and must be excluded from metrics rather than averaged in as
  a zero.
- Decide and record whether the fix belongs upstream in rewardkit; if so, open the PR and
  note it (§1.6: "contribute upstream where it protects us").

Not in:
- Changing rewardkit's scoring semantics or aggregation modes.
- Failure-mode analysis (§8.4d) — different instrument, later phase.

## Acceptance
```
uv run pytest packages/ge-criteria/tests -q -k judge
```
includes:
- `test_transient_judge_error_is_retried_then_succeeds` — a stubbed judge failing twice with
  429 then succeeding yields the real score and records `attempts = 3`.
- `test_terminal_judge_error_does_not_void_programmatic_dimensions` — with the judge failing
  permanently, the programmatic dimension still writes its reward and the run does **not**
  raise `RewardFileNotFoundError`.
- `test_blind_judge_all_zero_with_read_failure_reasoning_is_errored_not_zero`.

And an integration check against the built image:
```
docker build -t ge-verifier:test -f images/verifier/Dockerfile .
docker run --rm -v $PWD/images/verifier/example:/tests ge-verifier:test
```
exits 0 and writes a `reward.json` for the programmatic dimensions even when the judge
credential is absent.

## Notes
- Verifier image: `images/verifier/Dockerfile` (pinned dependency set; ~1.17 GB built as
  `ge-verifier:0.1.0`). Example criteria tree: `images/verifier/example/tests/`.
- Prior art to lift, with its own explanation of the failure:
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/*/tests/.lib/apex_finalize.py`
  (the `blind` pattern list and the all-zero guard) and the codex sandbox policy block in
  `tests/test.sh`.
- Rewardkit reference: SPEC §5.2a names `docs/content/docs/rewardkit/judge-criteria.mdx` and
  `reward.py:_eval_criterion` in the Harbor repo. A criterion may return only `bool` or
  `float`; an errored dimension therefore cannot be expressed as a criterion return value and
  must be handled at the dimension level.

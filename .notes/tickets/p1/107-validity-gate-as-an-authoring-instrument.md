---
id: 107
title: The validity gate as an authoring instrument, not a submission verdict
spec: "§8.4b, §8.4b-i, §3.4, §5.3a, §5.3b"
depends_on: [010, 104]
estimate: L
---

## Context
§8.4b draws the distinction this ticket exists for: `nop` and `oracle` are "the authoring-
defect detector, not a model benchmark". Neither says anything about how good an agent is;
both say whether the *task itself* is coherent. Run them live in the workbench "so a
contributor watches the task become valid rather than discovering at submission that it
isn't."

Today the gate is a verdict. `ValidityGateResult`
(`services/api/src/ge_api/db/tables/tasks.py:189`) stores five booleans and two floats and a
generated `passed` column; `_write_gate` (`services/api/src/ge_api/services/bundles.py:444`)
deliberately leaves nop and oracle NULL because running them costs a metered trial; and
`open_submission` refuses outright when `passed` is false. The CLI has the full gate
(`cli/src/ng_cli/main.py:190`, `_gate_runs` at `:239`) but a contributor working in the web
app cannot reach it. 009 added the vocabulary for a void trial and 010 runs the gate
server-side — this ticket makes it something you author *against*.

The difference is not cosmetic. A red mark tells a contributor their task failed. §8.4b's
table tells them *which defect they have*, and the two produce very different next actions.

## Scope
In:
- `POST /tasks/{task_id}/gate` — run the gate on demand against the current draft, via 104's
  run path so it is metered and attributed like any other run. The nop and oracle rungs are
  two trials, not a special execution mode.
- Per-check streaming state. The gate is not one boolean arriving at the end: canary and
  schema resolve in milliseconds, `harbor tasks check` takes an LLM call, nop and oracle take
  real trials. Surface each as it lands, reusing 105's stream rather than inventing a second
  transport.
- **Each failure named as its defect**, using §8.4b's four rows as the exact vocabulary and
  009's read model (`not_run | nop_positive | oracle_below_one | void | passing`) as the
  source of truth. The UI renders the meaning, not the number:
  - `nop > 0.0` — "criteria pass without any work; the task is not measuring anything"
  - `oracle < 1.0` — "the reference solution does not satisfy the criteria; until this is
    resolved no agent can score full marks"
  - `exceptions > 0` — **void, not failed.** No reward file was produced. §5.3a is explicit
    that this is categorically different and 009 gave it columns; showing it as a 0.0 here
    would undo both.
- `harbor tasks check` (the eleven-check LLM quality gate) surfaced as live authoring
  feedback, per §5.3b: "our workbench should surface those checks as first-class authoring
  feedback rather than letting contributors discover them at review time." Each check
  reported individually with its own remedy — several of them ("tests/solution not in image",
  "test deps not in image", "no hardcoded solution", "anti-cheating measures") are exactly
  the anti-cheat checklist §5.3b says replaces a topology decision.
- Gate history per digest, so a contributor and later a reviewer can see whether a task got
  better or merely got resubmitted (§8.4f names gate history as a stored diagnostic; 110 owns
  the table, this ticket writes to it).
- The workbench's `gatePassed` (`web/src/app/(app)/tasks/[id]/workbench.tsx:60`) stops being
  derived from a fixture array and becomes real, including the three not-passing states,
  which today collapse into one.
- Cost honesty: running the gate spends money. The pre-flight estimate and the refusal path
  (104) apply, and the UI says what a gate run will cost before the click, not after.

Not in:
- Editing the bundle to fix what the gate reports (108).
- Failure-mode analysis (112). The gate answers "is this task gradeable"; it never answers
  "is this task fair". §8.4d is explicit that these are different instruments and this ticket
  must not blur them.
- Auto-fixing anything. A gate that repairs the task it is measuring is not a gate.

## Acceptance
```
uv run pytest services/api/tests/test_gate_authoring.py -q
```
passes, including:
- `test_gate_run_is_metered_like_any_run` — a gate run produces `job_submissions` and
  `cost_attribution` rows, not a privileged out-of-band execution.
- `test_nop_positive_reports_its_own_defect` — a task whose nop scores 0.4 yields outcome
  `nop_positive` with the §8.4b wording, and `passed = false`.
- `test_exception_reports_void_not_zero` — asserts the response distinguishes void from a
  0.0 score, reading the generated `passed` column back from Postgres rather than computing
  it in Python (the rule 009 established).
- `test_quality_checks_are_reported_individually` — eleven named results, not one boolean.
- `test_gate_history_accumulates_per_digest` — two gate runs on two digests of the same task
  leave two rows, joined by digest not by name.

```
cd web && pnpm test
```
includes a test that the three failing outcomes render as three distinct messages. A single
shared "gate failed" string is a failing test, because it is the exact regression this ticket
exists to prevent.

Manual: take a task from `datasets/data/harbor/apex-agents/tasks/`, break one criterion so
the oracle drops below 1.0, run the gate from the workbench, and confirm the message names
the oracle rung and not "validation failed".

## Notes
- Gate table and generated expression: `services/api/src/ge_api/db/tables/tasks.py:189-248`.
  The `COALESCE` comment at `:233` explains why NULL handling is spelled out — extend that
  reasoning, do not replace it.
- Gate writer: `services/api/src/ge_api/services/bundles.py:444` (`_write_gate`).
- CLI equivalent to keep in step: `cli/src/ng_cli/main.py:190` (`task_validate`), `:239`
  (`_gate_runs`), `:292` (`_gate_quality`, which delegates to `harbor check`). Two
  implementations of the same gate that disagree is worse than one that is inconvenient —
  if this ticket changes the gate's meaning, the CLI changes with it in the same PR.
- Submission choke point that consumes the result:
  `services/api/src/ge_api/services/review.py` (`open_submission`).
- §8.4b-i's five-layer model is the frame: this ticket is layers 2 and 3. Layer 4 is 112 and
  layer 5 is human review. The worked example there — a judge prompt containing the reference
  answer scoring a crashed agent 1.0 — is caught at layer 2 only by a `nop` run, never by an
  oracle run. That is a good test case to keep in the fixture set.

## Spec gap
§3.4 lists five gate requirements and §8.4b lists four outcomes, and they do not line up:
the four outcomes cover only the nop/oracle/exception axis, so a task that clears nop and
oracle but fails the canary or a quality check has no named outcome in either section. 009's
read model has the same shape. This ticket extends the vocabulary to cover them and the
extension is ours, not the spec's.

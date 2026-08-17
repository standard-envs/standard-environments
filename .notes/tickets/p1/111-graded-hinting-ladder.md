---
id: 111
title: Graded hinting — oracle plus L0–L3, n≥3 per rung, curve classified and stored
spec: "D19, §8.4e, §8.4f, §3.2"
depends_on: [104, 110]
estimate: L
---

## Context
§8.4e defines a five-rung ladder that answers a question the validity gate cannot: not "is
this task gradeable" but "is it *hard*, and where does the difficulty live". Oracle sits
below the hints because it is model-independent and settles mechanically what a hint can only
suggest — a max-hint failure proves only that this agent could not use that phrasing, and the
elicitation literature is emphatic that failure to elicit a capability is not evidence the
capability is absent. Hence the rule the spec states twice: a flat-at-floor curve with
oracle = 1.0 is **flagged for human review, never auto-rejected**.

The provenance note in §8.4e is explicit and belongs in every artifact this produces: **the
ladder is our own design. Do not attribute it to Tencent or to any other company.** The
published work it builds on — LHAW, the Agentic Benchmark Checklist, DCA-Bench,
Terminal-Bench 2.0 — runs the gradient the other way or uses hints for a different purpose.

§8.4e's implementation claim is that Harbor already carries the plumbing and "the mechanism
needs no Harbor change". **That is false in 0.21.0** — verified in source, and it is the
reason this ticket is an L rather than an M. See the spec gap.

## Scope
In:
- Hints as NG-profile bundle files: `hints/l1.md`, `hints/l2.md`, `hints/l3.md`. §8.4e:
  "hints live in the bundle, never in the agent's default context… a hint that leaks into a
  normal run silently destroys the task's measurement." So they version with the task, travel
  with the package, and are structurally incapable of reaching an L0 run.
- **A hint-injection mechanism that actually reaches the agent.** Harbor's `--hint` does not
  (below), so this is ours: the rung's text is composed into the instruction the agent
  receives for that run and nowhere else, with the composition recorded on the trial so a
  reviewer can see the exact prompt a rung used. Do not mutate `instruction.md` in the
  bundle — the bundle is the L0 task by definition.
- Rung orchestration through 104: oracle, L0, L1, L2, L3, each at **n ≥ 3** runs. §8.4e calls
  the statistical floor "a hard requirement, not a nicety" — with single runs you cannot
  distinguish a real non-monotonic curve from noise. Enforce it: a curve computed from fewer
  than 3 runs per rung is refused, not warned about.
- Curve classification into §8.4e's seven shapes, with each shape carrying its prescribed
  action verbatim from the spec's table:
  - `oracle_below_one` → blocker; nothing else on the ladder is interpretable until fixed
  - `baseline_passes` → blocker; the task measures nothing
  - `flat_ceiling` → too easy, leaked, or contaminated; zero discrimination
  - `flat_floor` **with oracle = 1.0** → **flag for human review, never auto-reject**
  - `monotonic` → promote
  - `step` → fine; label what the gating sub-problem measures
  - `non_monotonic` → instrument fault. Fix the instrument before drawing conclusions
- The two scalars §8.4e says matter more than the picture: rung-at-first-pass, and cross-agent
  variance at L2. Both stored per 110.
- Cost guardrails. Five rungs × n≥3 × models is the most expensive thing a contributor can
  start by accident. The pre-flight estimate and refusal path (104) apply, the estimate is
  shown per-rung before launch, and a partially-completed ladder is resumable rather than
  restarted.
- Authoring surface: launch the ladder from the workbench, watch rungs resolve, read the
  classified shape and its action. A curve is only useful if the person who can act on it
  sees it.
- Hints ship in the delivered package (§8.1a) and the curve is a sellable diagnostic (§8.4f).
  Whether hint *text* is included in a sale is a product decision, not this ticket's — record
  the flag, default to included, and say so in the PR.

Not in:
- Ablation-style rung *generation*. §8.4e admires LHAW's templated ablation (delete / vaguify
  / genericize × severity) as "more reproducible than hand-written hints, and worth stealing
  for rung generation" — worth doing, not this ticket. Hints are authored here.
- IRT residual modelling (§8.4e's third prior-art entry) and 2PL item discrimination. Both
  are named as future work in the spec itself.
- Composing the curve with failure attribution (112). §8.4e describes the pair as two
  independent instruments whose agreement is a stronger claim than either alone; that
  composition is 112's job once both exist.

## Acceptance
```
uv run pytest services/api/tests/test_hint_ladder.py -q
```
passes, including:
- `test_hint_reaches_the_agent_instruction` — the strongest test in this ticket. Run an L2
  rung against a probe task whose oracle solution requires the hinted fact, and assert the
  agent's received instruction contains the hint text. A test that only asserts we *passed*
  the hint somewhere would pass today against Harbor's inert kwarg.
- `test_l0_run_contains_no_hint` — the L0 instruction is byte-identical to the bundle's
  `instruction.md`. This is the measurement-destroying failure mode and deserves its own test.
- `test_curve_refuses_fewer_than_three_runs_per_rung` — refused, not warned.
- `test_flat_floor_with_passing_oracle_flags_for_review` — asserts the outcome is
  `needs_human_review` and explicitly **not** a rejection. The METR caveat, in test form.
- `test_non_monotonic_is_reported_as_instrument_fault` — not as an interesting task.
- `test_curve_joins_by_digest` — editing the task and re-gating leaves the old curve attached
  to the old digest and the new task with none (110's property, exercised here).

```
uv run pytest cli/tests/ -q -k hint
```
covers the profile validation: `hints/l1.md` present without `hints/l3.md` is a valid partial
ladder; a hint file outside `hints/` is refused; `instruction.md` containing hint text is not
something we can detect and the test says so rather than pretending.

Manual: run the full ladder on one apex task with a cheap model, and confirm the stored
`hint_curve_summaries` row carries a shape and the two scalars, and that the workbench renders
the action the spec's table prescribes.

## Notes
- **Harbor's hint plumbing, verified in 0.21.0** (`/Users/djb/Projects/datasets/harbor`):
  `src/harbor/cli/sweeps.py:36-44` declares `--hint` and `--hints-file`; `:104-107` and
  `:143-158` merge the value into `AgentConfig.kwargs` as `{"hint": …}`. Those two writes are
  the **only** occurrences of the `"hint"` key in the entire source tree
  (`rg --fixed-strings '"hint"' src/` → 2 hits, both writes; `rg 'self.hint' src/` → 0 hits).
  `AgentFactory.create_agent_from_name` (`src/harbor/agents/factory.py:87`) forwards kwargs to
  the agent constructor, and `BaseAgent.__init__`
  (`src/harbor/agents/base.py:68-80`) ends in `**kwargs` and discards what it does not name.
  So the hint is accepted and thrown away, silently.
- Harbor version pinned by P0 002: 0.21.0 (`pyproject.toml:3` in the Harbor checkout).
- Rung runs go through 104, not through `harbor sweeps`. Sweeps' actual purpose is dropping
  solved tasks across successive passes (§5.2b) — a different job from running one task at
  five rungs, and reaching for it here would mean fighting its drop semantics.
- Profile validation lives in `cli/src/ng_cli/_profile.py` (see `:244-262` for how the
  oracle/solution check is worded — match that register for the hint-file checks).
- §8.4e's prior-art links are all verified in the spec and belong in the feature's own docs,
  particularly the METR guideline behind the never-auto-reject rule.

## Spec gap
**§8.4e's central implementation claim is wrong.** The spec says "Harbor already carries the
plumbing… the mechanism needs no Harbor change — only the hint authoring, the sweep
orchestration, and the curve interpretation, all of which are ours." Verified above: `--hint`
sets an agent kwarg that no agent reads and `BaseAgent` swallows silently. Hint injection is
therefore a fourth thing that is ours, and it is the one with a real failure mode — an
injection bug is invisible, because a run with a discarded hint still produces a plausible
score. That is why the acceptance block leads with an end-to-end assertion on the received
instruction rather than on our call site.

Two smaller ones:
1. **No aggregation rule for n runs per rung** — mean, median, or pass rate. See 110's spec
   gap; it changes which curves classify as `flat_floor` versus `non_monotonic`, which changes
   whether a task is blocked or flagged.
2. **No definition of what a rung score is compared against across models.** §8.4e's shapes
   are drawn per model, but rung-at-first-pass and the flat-floor blocker read as
   task-level. The spec never says how per-model curves combine into one task verdict.

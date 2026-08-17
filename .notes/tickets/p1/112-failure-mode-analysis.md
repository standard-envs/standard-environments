---
id: 112
title: Failure-mode analysis — is the task at fault, or the agent?
spec: "D18, §8.4d, §8.4b-i layer 4, §8.4i, §8.4f"
depends_on: [013, 110]
estimate: L
---

## Context
§8.4d states the question nothing upstream answers: an agent scored 0.3 — is the model weak,
or is the task broken? `harbor analyze` grades a trajectory against criteria; the nop/oracle
gate proves a task is *gradeable*. Neither asks whether a task is fair, feasible, or
correctly calibrated, "and a benchmark whose failures are authoring artifacts measures
nothing while looking rigorous."

§8.4b-i sharpens why this belongs in the authoring loop rather than in review: layer 4 is
**the backstop for defects that look like success.** Gates catch tasks that fail wrongly;
only run-time diagnostics catch tasks that pass wrongly, which is the more dangerous class
because nothing complains. The worked example is a judge prompt containing the reference
answer that scored a crashed agent 1.0.

D18 is a decision, not a design. It names the taxonomy, the discriminator, the inputs, and
the four places it runs — and stops there. This ticket builds the first useful version and
is explicit about how much of it is ours to decide, because pretending otherwise would bury
those decisions in code.

## Scope
In:
- An analyzer over a **job** (many trials, ideally several models), not a single trial.
  §8.4d: "one trial cannot separate a weak model from a broken task, but a *spread* of models
  can." A request to analyze a single trial is answered with what one trial can support,
  labelled as such — never with a confident attribution.
- The three-bucket taxonomy exactly as §8.4d gives it, with its modes:
  - **task-attributable** — infeasible from the start state; criteria stricter than the
    instruction asks; instruction ambiguous; missing affordance; rubric measures something
    never requested; environment defect → revise and re-gate
  - **agent-attributable** — capability gap; premature stop; tool misuse; instruction drift;
    context loss → the task is working, this is signal
  - **harness-attributable** — timeout; container crash; credential failure; void trial
    (§5.3a) → not a score at all, **exclude from metrics**
- **Cross-model failure agreement as the discriminator.** Several agents failing the *same
  criterion in the same way* is task-attributable; different criteria in different ways is
  capability. Implemented over the per-criterion results 106 stores — this is why 106 comes
  first, and why "same way" is answerable at all rather than being an LLM's impression of two
  transcripts.
- Inputs per §8.4d, all of them: the task bundle (instruction, criteria, oracle, mounted
  apps), `reward-details.json` per-criterion outcomes, the nop/oracle gate results, and the
  score distribution across models. "Attribution is largely a function of comparing those —
  a criterion that oracle passes and every agent fails is very different from one oracle also
  struggles with."
- An LLM pass for the parts that need reading: whether the instruction admits several valid
  readings, whether a criterion asks for more than the instruction does. §8.4i notes this is
  "a coding-agent-shaped job — a natural fit for the Claude Agent SDK or the Claude Code
  harness running as a batch worker over trial artifacts, rather than a bespoke inference
  loop." Follow that. The deterministic comparisons above are computed, not asked.
- **A remediation, not just a bucket.** §8.4d's framing is "why the agent failed, and what
  would change to bring it on par." An attribution with no proposed change is half the
  instrument.
- Output persisted to 110's `failure_attributions`, joined by digest, and readable from the
  authoring surface and the trial view. §8.4i makes post-run analysis "a first-class action,
  not a background job" — watch it fail, then get told why.
- Harness-attributable trials excluded from metrics wherever a score is aggregated. This is
  the one bucket with a mechanical consequence and it must not stay advisory.

Not in:
- Benchmark-maintenance sweeps over a whole suite (§8.4d use 3) and buyer-facing presentation
  (use 4). Both need the analyzer to exist and be trusted first.
- `harbor analyze` integration. §8.4d: analyze is "one input to it, not a replacement", and
  its per-trajectory shape cannot carry the cross-trial inputs. Build ours as our own
  analyzer, **not** as a Harbor plugin, per the explicit build note.
- Composing attribution with the hint curve into a single verdict. §8.4e describes the pair
  as two independent instruments whose *agreement* is the strong claim; a combined score
  would destroy exactly that independence. Show both.

## Acceptance
```
uv run pytest services/api/tests/test_failure_analysis.py -q
```
passes, including:
- `test_same_criterion_same_way_is_task_attributable` — a fixture job where four models fail
  criterion 4 identically yields `task`, with the agreement figure recorded.
- `test_divergent_failures_are_agent_attributable` — same job shape, failures spread across
  criteria, yields `agent`.
- `test_void_trials_are_harness_attributable_and_excluded` — a voided trial (§5.3a, no reward
  file) is bucketed `harness` and does not appear in the score distribution the attribution
  was computed over. Assert the exclusion, not just the label.
- `test_single_trial_yields_a_hedged_result` — one trial in, no confident attribution out.
- `test_oracle_passing_criterion_that_all_agents_fail_is_flagged` — the §8.4d comparison
  stated as a test.
- `test_attribution_joins_by_digest` — 110's property, exercised: re-running against an
  edited task does not inherit the old attribution.

```
uv run pytest services/api/tests/test_failure_analysis.py -q -k determinism
```
includes `test_deterministic_inputs_are_computed_not_asked` — the cross-model agreement figure
is identical across two runs with the LLM pass stubbed out. If the discriminator moves when
the model is swapped, the instrument is not measuring what §8.4d says it measures.

Manual: run the layer-4 example from §8.4b-i — a task whose judge rubric contains the
reference answer — across three models and confirm the analyzer surfaces it as
task-attributable with a remediation naming the rubric.

## Notes
- Per-criterion results (the discriminator's substrate): 106's table. Dimension-level rewards
  are already flattened into `trial_rewards`
  (`services/api/src/ge_api/db/tables/harbor.py:238`), which is not fine-grained enough —
  "the same criterion in the same way" cannot be computed from a dimension score.
- Trial payloads and exception info: `services/api/src/ge_api/db/tables/harbor.py:139`
  (`Trial`); ingest at `services/api/src/ge_api/services/results.py:212`
  (`ingest_trial_result`), which already classifies incomplete trial directories rather than
  dropping them — that classification is the seed of the harness bucket.
- Gate results as an input: `services/api/src/ge_api/db/tables/tasks.py:189` plus 009's
  void columns.
- §8.4d's build note is a constraint, not advice: our own analyzer, inputs spanning multiple
  trials and the bundle, outside `harbor analyze`'s per-trajectory shape.
- DJB has a failure-modes analyzer at work that cannot leave (§8.4i). Ours is built fresh —
  do not ask for it, do not reproduce it from description.

## Spec gap
**D18 is the thinnest decision in the spec relative to what it asks for — two mentions, one
section — and this ticket has to invent most of the design.** Named explicitly rather than
resolved silently:

1. **No output schema.** The spec names buckets and modes but no record shape: no confidence,
   no evidence pointer, no remediation format. All invented here.
2. **"The same criterion in the same way" is undefined.** Same criterion id is mechanical;
   "the same way" is not. Same score? Same failure message? Same tool-call pattern? This
   ticket implements same-criterion-and-same-outcome-class and says so; the spec should say
   which it meant.
3. **No thresholds.** How many models constitute a spread, and what agreement fraction flips
   an attribution from agent to task. §8.4d says "several agents" and "a *spread* of models"
   and stops. These are the numbers that decide whether a contributor's task is called broken,
   so they belong in the spec, not in a constant in our code.
4. **No rule for disagreement between instruments.** §8.4e says a task failing across models
   *and* staying flat at L3 is "definitively task-attributable — two independent instruments
   agreeing". Nothing says what to do when they disagree, which will be the common case.
5. **No stated relationship to calibration.** §8.4d says the two pair up — calibration asks
   whether the grader is right, attribution whether the task is right — but a criterion whose
   judge disagrees with human GT is a plausible cause of a task-attributable failure, and the
   spec never says whether attribution should consume calibration as an input. It does not,
   here.

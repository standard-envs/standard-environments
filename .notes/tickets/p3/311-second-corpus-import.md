---
id: 311
title: Import a second corpus — prove the conversion path generalizes beyond apex
spec: "§8.6, §5.3e, §5.3d, §1.4 (adapters), §8.3"
depends_on: [006, 017]
estimate: L
---

## Context
P0's README states the correction that makes this ticket necessary: §5.3e "was written against
one corpus and says 'one shared image'; the real shape is **one imported image per corpus**,
plus platform images we maintain, plus images composed per contributor from an MCP selection.
Every dataset we convert adds at least one of the first kind." 017 added `image_origin` so the
schema can express that. Nothing has exercised it — there is exactly one corpus, its two images
are the only `imported` rows, and every generalization we have made about ingest is a
generalization from n=1.

The extensibility case is direct. §8.3 composes benchmark suites from accepted tasks and §8.6
makes apex the first suite; a benchmark drawn from a single converted dataset measures whatever
that dataset happened to measure. §1.4 also records that conversion is a **Harbor adapter** —
"~85 ship in `adapters/` and the contract is stable" — so the second corpus is where we find out
whether we built an apex importer or an importer.

## Scope
In:
- **Pick and convert one additional corpus** through the shipped Harbor adapter contract
  (`harbor adapter init`), not a bespoke script. If the adapter contract cannot express it, that
  finding is worth more than the corpus.
- **Its own imported image**, recorded with `image_origin = 'imported'` (017) and attributed to
  its corpus, resolved to a digest rather than a tag per §5.3e requirement 1, with the build
  context recorded per requirement 2 so it can be rebuilt rather than only pulled.
- **Contract certification of the new base image** (012). §5.3f item 4 allows a task that cannot
  fit the contract to declare its own image and hooks, "reviewed as a one-off rather than
  inheriting catalog certification" — so a corpus whose image fails certification is a documented
  outcome, not a blocker, but it is recorded as one rather than discovered later.
- **Manifest regeneration as part of the workflow.** P0 gap 1 found the missing "regenerate the
  manifest" step caused the entire apex drift. Whatever 003 invented is the step this corpus
  follows, and acceptance checks it *before* ingest rather than after.
- **Ingest by reference** (005), resumable and idempotent (006). The second corpus is the test
  that those two properties were built rather than fitted to apex's shape.
- **Per-corpus provenance end to end**: which corpus a task came from, which image it needs,
  which images a suite must ship — all queryable as joins, which is 017's stated purpose.
- **A conversion report recording what did not map cleanly.** The apex mapping in §8.6 —
  `prompt → instruction.md`, `task_input_files → environment/`, `gold_response → solution/`,
  `rubric → rewardkit judge TOML` — is the reference; every place the new corpus needs something
  else is a finding about the format, and those findings are the real deliverable.
- **Every converted task clears nop/oracle to count** (§8.6, §3.4), with void trials
  distinguished from zeros per 009.

Not in:
- Reviving `packages/ge-adapter-apex` beyond what the corpus needs. It is parked, and §8.6 is
  blunt that the apex mapping is "unverified speculation" to be re-derived from real output.
- A general import UI. CLI and pipeline only.
- Composing the new corpus into a benchmark suite (§8.3 — a different wave).

## Acceptance
```
uv run python -m ge_api.cli dataset ingest <corpus-path> --resume
```
completes, is re-runnable to a no-op, and reports counts: tasks ingested, digests matched against
the freshly regenerated manifest, exceptions.

```
psql -U ge -d ge -c "select image_origin, count(*) from environment_images group by 1"
```
returns `imported | 3` or more — the second corpus's image is present and distinguishable.

```
psql -U ge -d ge -c "select c.name, count(*) from tasks t join ... group by 1"
```
attributes every task to its corpus, and "which images does this suite need" returns the right
image per corpus without a grep.

```
uv run pytest services/api/tests/test_corpus_import.py -q
```
passes, including: an interrupted ingest resumes without duplicating rows; a task whose digest
disagrees with the manifest fails loudly rather than being ingested under the wrong digest; a
task that does not clear nop/oracle is recorded as not-counting rather than silently accepted.

A sample task from the new corpus runs end to end and grades — the same acceptance 015 used for
apex, on different bytes.

## Spec gap
**§8.6 describes converting one corpus and never describes a corpus *pipeline*.** Three questions
it does not answer, each of which someone will otherwise answer ad hoc on the second one: who
owns a converted corpus's tasks (a platform account, per D17's private-by-default, or nobody),
what visibility they land at (007 set apex to `benchmark` in a migration — a rule that belongs in
import rather than in a one-off), and what happens when the *upstream* corpus is revised after
ingest. §5.3d handles versioning for authored tasks via the approval seal and explicitly exempts
import: "Import needs none of this." That exemption is fine for a one-shot conversion and silent
about the v2 that the apex drift shows is the normal case, not the exotic one.

## Notes
- 003's manifest-regeneration step and 004's trust-and-spot-check policy are the two pieces this
  ticket consumes; if either was written apex-specifically, this is where that shows.
- `services/api/src/ge_api/services/ingest.py` and `results.py` already handle category-A
  payloads, promoted columns, and `trial_rewards` flattening, per P0's "more is already built
  than the brief assumed" note. Prove it against new bytes rather than rebuilding.
- `packages/ge-adapter-apex/` is parked; treat it as a reference for the shape of an adapter
  package, not as a base to fork.
- Corpus layouts for comparison when judging what a second corpus needs:
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/` (converted) and
  `datasets/data/mercor/apex-agents/` (source), per §8.6.

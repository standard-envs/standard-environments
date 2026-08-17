---
id: 109
title: Fork-to-learn — fork a proven task and read the parent-vs-fork diff
spec: "§8.4g, §8.4a, D20, D17"
depends_on: [008, 108]
estimate: M
---

## Context
§8.4g makes the pedagogical argument and it is the one that decides whether this wave's
authoring loop is usable by anyone new: "a new contributor's hardest problem is not writing
an instruction; it is knowing what a well-formed task looks like." The apex corpus supplies
480 references that already cleared nop/oracle. Forking the nearest one to your domain starts
you from something that demonstrably works.

And then: **"the instrument is the diff, not the copy."** A fork inherits its parent's digest
as lineage, so every diagnostic can be compared parent-to-fork. Change one thing, re-run,
watch which instrument moves. §8.4g's table is the specification of that loop — tighten a
criterion and the hint curve flattens or the oracle drops below 1.0; remove an app and
failure attribution flips to *missing affordance*.

The lineage column landed in P0 (008, `parent_digest` on tasks). Everything above it is
unbuilt: there is no fork endpoint, no diff view, and no comparison surface.

## Scope
In:
- `POST /tasks/{task_id}/fork` — copies the parent's bundle into a new draft owned by the
  caller, records `parent_digest`, and returns the new task. Reuses 108's draft machinery
  rather than a second copy path.
- **A fork is private (D17), always.** §7.1 states it as a rule easy to get wrong: "a fork
  inherits `private` regardless of its parent's state." Enforced in the query layer, tested
  against a `listed` parent, because that is the case where inheriting the parent's
  visibility would be a leak.
- **A fork never inherits diagnostics.** §8.4g calls showing a fork its parent's numbers "the
  single most misleading thing this feature could do." Diagnostics join by digest (§8.4f) and
  a fork is a new digest, so the property is structural — assert it anyway, because the
  tempting bug is a convenience join on task name or lineage.
- The comparison view: parent and fork side by side across the instruments that exist by the
  time this lands — bundle diff (instruction, criteria tree, task.toml, apps), gate results
  (107), per-criterion outcomes (106), and hint curve / attribution where present (110, 111,
  112). Where the fork has no diagnostic yet, the panel says "not measured" and offers the
  run; it never shows the parent's number in the fork's column.
- Comparison is **explicit and opt-in** (§8.4g): the fork's own record stands alone and the
  side-by-side is a view you open, not the default rendering of the task.
- Fork discovery from the benchmark and explorer surfaces — §8.4a puts "fork and tinker" on
  the benchmark task page, which is where a reader who has just understood a task wants it.
- Lineage is queryable in both directions: a task's parent, and a task's forks (admin and the
  parent's owner only — a contributor learning from a public benchmark task should not
  broadcast that they forked it).

Not in:
- Publishing a fork. §8.4g: "what *is* gated is publishing — a fork is a private draft until
  it goes through review like anything else." The review pipeline already exists and needs
  nothing from this ticket.
- Merging changes back to a parent. There is no such concept in the spec and inventing one
  would make lineage a graph we then have to reason about.
- Cross-fork leaderboards or "most forked" surfacing. Marketplace texture, P2 at the earliest.

## Acceptance
```
uv run pytest services/api/tests/test_fork.py -q
```
passes, including:
- `test_fork_of_a_listed_task_is_private` — parent `listed`, fork `private`. The one D17 rule
  most likely to be regressed by a well-meaning "inherit the parent's settings" change.
- `test_fork_records_parent_digest_not_parent_id` — lineage is the digest, so it still
  resolves after the parent is superseded by a new version.
- `test_fork_has_no_diagnostics` — parent carries a gate result and a hint curve; the fork's
  diagnostics query returns empty. Assert the query, not the absence of a copy step.
- `test_fork_visibility_hides_the_fork_from_the_parents_owner` — a contributor's fork of
  someone else's task is not visible to that someone else.
- `test_fork_bundle_is_byte_identical_to_parent_at_creation` — same digest as the parent
  until the first edit, which is what makes "what did you change?" answerable at all.

```
cd web && pnpm test
```
includes a comparison-view test that an unmeasured fork column renders "not measured" and
never the parent's value. Assert the rendered text; this is the §8.4g warning in test form.

Manual, the loop §8.4g describes: fork an apex task, tighten one criterion, run the gate
(107), and confirm the oracle result moves in the fork's column while the parent's is
unchanged.

## Notes
- Lineage column: added by P0 008 on `services/api/src/ge_api/db/tables/tasks.py` — read that
  ticket for the column's exact name and nullability before wiring the fork path.
- Visibility enforcement lives in the query layer per P0 007 and §7.1: "enforced in the query
  layer, not the UI, so a missing filter cannot leak a draft." A fork endpoint that filters in
  the route is the same mistake in a new place.
- Diagnostics join by digest — §8.4f, and 110 owns those tables. If 110 has not landed when
  this starts, the fork's diagnostics query is against gate history alone and the test above
  still holds.
- Draft creation reuses 108; `harbor_content_digest`
  (`services/api/src/ge_api/services/bundles.py:155`) is what makes the byte-identical
  assertion cheap.
- The corpus that makes this worth building: 480 apex bundles under
  `/Users/djb/Projects/datasets/data/harbor/apex-agents/tasks/`, ingested by P0 006.

## Spec gap
None that blocks this ticket. Worth recording: §8.4g says "scope note: forking plus the
parent-diff view is P1+", which is the only place the spec assigns this work a phase, and it
assigns it loosely. Also, §8.4g's diff table describes four instruments (hint curve, oracle,
L0 score, failure attribution) of which only the gate exists before 110–112 land — so the
comparison view ships progressively and its value is back-loaded onto those tickets.

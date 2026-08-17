---
id: 309
title: The `ge-authoring` skill — our specifics, layered on the existing plugin skills
spec: "§8.4j 'What we must still write', §8.4b-i layer 1, D16, §3.2, §3.4"
depends_on: [308]
estimate: M
---

## Context
§8.4j names this explicitly as an unbuilt deliverable: "a `ge-authoring` skill covering our
specifics — the NG profile, the five-verb contract, the validity gate, diagnostics — layered
on the existing plugin skills."

It is also load-bearing in a way that is easy to underrate. §8.4b-i makes quality a five-layer
system and puts skill knowledge at **layer 1**: "Known traps, before they are written — the
agent carries `debug-trial` and `design-verifier`." Layers 2 through 5 catch defects after
they exist; layer 1 is the only one that prevents them. The worked example in that section —
a judge prompt containing the reference answer, which scores a crashed agent 1.0 — is caught
at layer 1 "because the skill says to distrust a good score more than a bad one."

Harbor's `rewardkit` skill and the `archipelago-to-harbor` plugin cover the Harbor-generic
half. Nothing covers ours, and an agent that does not know the five-verb contract will
hand-write a `task.toml` that races on staging.

## Scope
In:
- **A skill package in the repo**, versioned with the code it describes, installed into
  authoring sessions (308) and available to contributors using their own agent locally.
- **Content, four areas, each tied to a defect it prevents:**
  - *The profile.* `[ge] profile_version`, the optional profile files (structured prompts,
    typed metadata, golden trajectory, hints), and the invariant that `instruction.md` stays
    mandatory as the flattened rendering so stock `harbor run` still works (§3.2). Note the
    `[ng]` versus `[ge]` spelling — P0's README gap 6 records that the spec says one and the
    repo says the other; the skill must state the repo's answer.
  - *The five-verb contract* (D16, §5.3f): what `entrypoint`, `stage`, `mcp <name>`, `collect`,
    and `import` are for, and the two non-obvious Harbor constraints behind them — that a
    task's `environment/` is uploaded only when `docker_image` is set *and* the directory has
    no Dockerfile, and that the healthcheck is the only hook late enough to see the upload and
    early enough to block the agent.
  - *The validity gate* (§3.4, §8.4b): the four outcomes and what each names as a defect,
    including that an exception is a **void** trial and not a zero (§5.3a, ticket 009).
  - *Verifier traps we have verified*, from §5.3a, because these are the ones that cost a day
    each: reward names come from the *directory*, not the TOML filename, and multiple TOMLs in
    one directory silently merge into an averaged score; `all_pass` treats "pass" as
    `value > 0`, so a likert 2/5 passes; `tests/` is the verifier image build context and is
    not uploaded at run time, so changing a criterion means a rebuild; aggregation defaults to
    `weighted_mean` while the docs example suggests otherwise; a criterion function returns
    `bool` or `float` and nothing else.
  - *Grading shape*: criteria subdirectories are named reward dimensions, `reward.toml`
    aggregates over them, `@criterion(shared=True)` is how a criterion is reused, and partial
    credit comes from registering parameterized criteria at different weights (§5.2a).
- **Anti-cheat as an authoring checklist**, per §5.3b: tests and solutions out of the agent
  image, no hardcoded solution, canary GUID present. The spec is emphatic that anti-cheat is
  "a task-authoring checklist enforced by the quality gate, not a container-topology decision",
  and the skill is where the checklist lives before the gate runs.
- **Tests that the skill is accurate**, not just present: each verified trap in the skill text
  has a corresponding assertion somewhere in the repo's suites, so a Harbor upgrade that
  changes one fails a build instead of leaving the skill quietly wrong.

Not in:
- Replacing Harbor's `rewardkit` or `create-task` skills. Layer on them; do not restate them.
  A skill that duplicates upstream text drifts from it.
- Diagnostics authoring guidance for hint ladders and failure-mode analysis (§8.4e, §8.4d) —
  those features are not built in this wave, and documenting an unbuilt surface teaches an
  agent to invoke things that do not exist.

## Acceptance
```
uv run pytest packages/ge-core/tests/test_authoring_skill.py -q
```
passes, asserting the skill file exists, parses, and that every verified-trap claim in it maps
to a named test elsewhere in the repo (the mapping is data, checked, not prose).

A behavioral check, run once and recorded in the ticket rather than in CI: give an agent the
same authoring task twice, once with the skill loaded and once without, and record whether the
skill-loaded run produces a bundle that clears `ng task validate` on the first attempt. This is
the standard with-skill versus baseline comparison; one run is not proof, but a skill that does
not change the outcome at all is not worth shipping.

```
uv run python -m ng_cli doctor
```
reports the skill as installed and names its version, alongside the Harbor and rewardkit
versions it was written against.

## Spec gap
§8.4j names the skill but not its **maintenance contract**. The verified traps in §5.3a are
pinned to Harbor 0.21.0; §3.1 warns that "format drift is a real operational risk" and requires
running the example suite against every upgrade. A skill full of version-specific traps is a
second thing that drifts on upgrade, and the spec's upgrade checklist does not mention it.
Proposal: add the skill to §3.1's pin-and-verify list, and record in the skill itself which
Harbor version each trap was verified against.

## Notes
- `cli/src/ng_cli/main.py:461` already has a `doctor` command — extend it rather than adding a
  parallel status surface.
- The gate vocabulary the skill teaches must match what `_gate_runs` and `_gate_quality`
  (`cli/src/ng_cli/main.py:239`, `:292`) actually emit. If the skill and the CLI describe the
  same failure differently, the CLI is right and the skill is a bug.
- Harbor's authoring skill is installable via `npx skills add harbor-framework/harbor --skill
  rewardkit` (§5.2a). Pin its version alongside ours so "which advice came from where" stays
  answerable.

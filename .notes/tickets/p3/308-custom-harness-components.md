---
id: 308
title: Custom agent harnesses — in the bundle that needs one, or in the registry
spec: "D7, §5.1, §8.4, VISION_RFC §4 (Harness), §7 item 2, §5.3c"
depends_on: [307]
estimate: M
---

## Context
D7 and §5.1 are a deliberate restraint: Harbor's built-in agents are the default, "there is no
platform-owned agent library", and the ~30-harness registry from the old codebase becomes zero
platform code. The escape hatch is narrow and named: "A custom harness ships inside the task
bundle that needs it, or (later) as a registry component (§8.4) that a bundle references by id."

The vision treats the same capability as a product surface. Contributors "can use standard
harnesses from a library or submit custom ones alongside their tasks — released open-source, or
offered as a paid add-on with the task itself" (§4), and a component-and-harness economy is one
of its four expansion paths (§7 item 2).

Neither path exists. A task bundle has nowhere to declare a harness it carries, and
`ComponentKind.HARNESS` is a value with no publishing or resolution behavior behind it. This
ticket builds both while keeping D7's bar intact — the point is that a custom harness is
possible and slightly inconvenient, not that it is easy.

## Scope
In:
- **Bundle-carried harness.** A profile-declared location inside the bundle for a harness the
  task needs, and the plumbing that makes `harbor run` use it. Primary path per §5.1, and it
  must not require the registry.
- **Registry-referenced harness.** A bundle may name `org/name@version` of a `kind = 'harness'`
  component; the runner resolves and verifies it by digest before the trial starts. Resolution
  failure is a pre-flight error, not a void trial — §5.3a's distinction between a void trial and
  a scored one applies here too, and 009 already made that distinction real in the gate.
- **A harness manifest** (307's per-kind schema): which Harbor agent contract it implements, its
  credential requirements per §5.3c, its model-selection surface, and whether it emits ATIF
  (§8.4i). A harness that does not emit ATIF is one the trajectory viewer cannot render, and
  knowing that at publish time beats discovering it at watch time.
- **Portability check at publish.** §3.1's invariant is that "any NG task must remain runnable
  by stock `harbor run`". Assert it: a task using a custom harness still validates, and if the
  harness is registry-referenced the package export (§8.1a) carries or resolves it, so a buyer
  can run what they bought.
- **Harnesses are reviewed like other executable components.** A harness runs with a
  contributor's credential and drives an agent; it is not a config file. It goes through 303 and
  304 before it can be `community`.
- **The "three times" rule, made measurable.** §5.1 says we revisit the no-library stance "only
  if the same custom harness appears three times". Make that a query — distinct tasks per
  harness component — and surface it. A policy nobody can measure is a policy nobody applies.
- **Credential eligibility, enforced.** §5.3c: the Anthropic OAuth token may be used **only**
  with the Claude Code harness. The publish path records which credential sources a harness may
  use; a run pairing an ineligible credential with a harness is refused before it starts, with
  the licensing reason, not a generic auth error.

Not in:
- Writing any harness ourselves. D7 is the point of this ticket, not an obstacle to it.
- Paid harness mechanics (310).
- The Claude Agent SDK path (§5.3c) — the spec keeps it out of scope "unless a specific task
  forces it", and no task has.

## Acceptance
```
ng component publish ./my-harness --kind harness --org <org> --name <name> --version 0.1.0
```
validates the harness manifest and refuses one declaring no Harbor agent contract.

A task bundle carrying its own harness passes `ng task validate` and runs:
```
ng run -t <task> -a bundle:<harness-name> -m <model>
```
and a task referencing a registry harness resolves it by digest, with a modified digest causing
a pre-flight failure that names the mismatch rather than a void trial.

```
uv run pytest services/api/tests/test_harness_components.py cli/tests/test_harness.py -q
```
passes, including: a task with a custom harness still satisfies §3.1's stock-Harbor invariant;
an Anthropic-OAuth credential paired with a non-Claude-Code harness is refused with the §5.3c
reason; a harness cannot reach `community` without clearing 304; the reuse counter reports 3 for
a harness referenced by three distinct tasks.

## Spec gap
**§5.1 says a custom harness may live "inside the task bundle" and the NG profile (§3.2) has no
slot for one.** The profile's four extensions are structured prompts, typed metadata, golden
trajectory, and marketplace metadata — no harness. So §5.1's primary path is unspecified at the
format level, which is the level that decides portability. Propose adding a profile-declared
harness path to §3.2 and stating what stock Harbor does when it encounters one: ignore it and
run the named agent, or fail loudly. Those are very different promises to make to a buyer.

Second: **§8.1a's package contents list omits harnesses.** A buyer receiving a task whose
harness is a registry component gets a bundle they cannot run. Either the package carries the
harness or the manifest resolves it — §8.1a should say which, since "runnable with stock Harbor
and no access to us" is the claim the whole section makes.

## Notes
- Harbor's installed-agent layer and its per-agent `api_key_envs` are the reference for what a
  harness contract looks like (§5.3c). Implement against it rather than inventing a wrapper —
  D11 says Harbor wins when the designs diverge.
- `packages/ge-core/src/ge_core/ports/runner.py` is the seam a resolved harness passes through;
  its docstring is clear that scheduling and scoring never move into it, and harness resolution
  should not either — resolve before the port, hand it a resolved reference.
- The old codebase's 1,304-line agent registry is the outcome this ticket exists to avoid. If
  the manifest starts growing per-harness special cases, that is the warning sign.

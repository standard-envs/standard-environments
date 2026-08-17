---
id: 217
title: The `ge-authoring` skill pack — baked, pinned, and version-recorded
spec: "D22, §8.4j ('what we must still write'), §5.2a (rewardkit skill), §8.4b-i (layer 1), §3.2, §5.3f, §3.4"
depends_on: [012]
estimate: M
---

## Context
§8.4j says the agent is "far more useful when it already knows this domain's traps" and names
the deliverable directly: "a `ge-authoring` skill covering our specifics — the NG profile, the
five-verb contract, the validity gate, diagnostics — layered on the existing plugin skills."

The existing skills are real and local, not aspirational. Verified:

- `/Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor/skills/` — `build-mcp-image`,
  `convert-benchmark`, `debug-trial`, `design-verifier`, `generate-dataset`.
- `/Users/djb/Projects/datasets/harbor/skills/` — `create-task`, `rewardkit`, `create-adapter`,
  `harbor-exec`, `publish`, `upload-parity-experiments`.

§8.4b-i makes this the *first* of five quality layers: "skill knowledge, while authoring —
known traps, before they are written." The worked example there is the judge that scored a
crashed agent 1.0, caught at layer 1 "because the skill says to distrust a good score more
than a bad one". So the skill pack is a quality mechanism, not documentation that happens to
live in a container — which is why it gets a ticket rather than a bullet inside 216.

Nothing exists in this repo: there is no `skills/` directory anywhere under
`general-environments`.

## Scope
In:
- **Write `ge-authoring`** as a skill in this repo (`skills/ge-authoring/SKILL.md` plus
  supporting files), covering what only we know:
  - the NG/GE profile (§3.2) and the `[ng]` vs `[ge]` spelling the repo actually uses —
    P0 gap 6 flags the divergence and the skill must teach whichever one is authoritative,
    not both;
  - the five-verb base image contract (§5.3f / D16) and what each verb exists to satisfy;
  - the validity gate (§3.4) including the void-versus-zero distinction (§5.3a, P0 009) —
    an exception is not a failing score and an author must not "fix" it as one;
  - the §5.3a verified constraints that bite authors immediately: reward names come from the
    *directory* not the TOML filename; `all_pass` treats any value > 0 as a pass, so it is
    near-tautological on likert; `tests/` is the verifier image build context and changing a
    criterion costs a docker build;
  - the anti-cheat authoring checklist (§5.3b) — tests and solutions out of the agent image,
    canary present, no hardcoded solution;
  - diagnostics (§8.4d–f) and what makes a task worth promoting.
- **A deterministic skill install**, baked into the sandbox image at build time. Not
  `npx skills add` at container start: 215's egress allowlist would have to permit a package
  registry for every session, the install would be a network dependency on the critical path,
  and two sessions a week apart would silently get different skills. Vendor the pinned skill
  sources into the image build context instead.
- **A pinned, recorded skill-set version.** One manifest naming every skill and its source
  commit, hashed; the resulting `skill_set_version` is stamped on the session record (216) so
  "which advice was this task authored under" is answerable a year later. This is the same
  reasoning that pins Harbor (002) and images by digest (§5.3e), applied to prompts.
- **A check that the pack is actually loaded**, run against the built image rather than
  assumed: each skill's entry file is present at the expected path, parses, and the agent's
  own skill discovery lists it.
- Licence and attribution review before vendoring third-party skills into an image
  contributors interact with (see gap).

Not in:
- The sandbox (215) or the session surface (216).
- Rewriting the Harbor or plugin skills. They are vendored and pinned, not forked — a fork is
  a maintenance obligation we would carry against an upstream that keeps moving.
- Teaching the agent our API. The container holds no platform credential (215) and has no API
  to call; a skill that implies otherwise would be actively misleading.

## Spec gap
1. **How skills reach the image is unspecified.** §5.2a suggests `npx skills add
   harbor-framework/harbor --skill rewardkit` for humans porting criteria, and §8.4j says the
   session runs "with the `archipelago-to-harbor` + Harbor skills loaded" without saying how.
   Baked-and-pinned is proposed here for the three reasons above; if the intent was
   install-at-start, that materially changes 215's allowlist and should be decided together.
2. **Redistribution of the plugin skills is unexamined.** `archipelago-to-harbor` is DJB's and
   lives outside this repo; Harbor's skills are upstream's. Vendoring both into an image that
   third-party contributors run — and that ships as part of a base image others may pull —
   is a licensing question nobody has asked. §5.3 already treats "license compatibility for
   commercial redistribution" as required research for catalog *apps*; skills need the same
   pass and get no mention.
3. **No spec section says who maintains the skill against a moving spec.** A skill that
   teaches the validity gate is wrong the day the gate changes, and wrong skills are worse
   than absent ones because layer 1 is where §8.4b-i expects defects to be caught. Proposed:
   the skill's manifest records the spec sections it encodes, and a CI check fails when those
   sections change — cheap, and it makes staleness visible instead of silent.

## Acceptance
```
uv run pytest tests/test_skill_pack.py -q
```
passing, including:
- `test_manifest_pins_every_skill_to_a_source_commit`.
- `test_skill_set_version_is_stable_for_identical_inputs` and changes when any skill changes —
  the same determinism property 001 asserts for the bundle packer.
- `test_ge_authoring_covers_required_topics` — asserts the skill text names the profile table,
  the five verbs, the gate's four outcomes including void, and the `tests/`-directory reward
  naming rule. A content test, because the failure mode is a skill that omits the trap.
- `test_spec_sections_recorded_in_manifest_still_exist` — the staleness canary from gap 3.

```
docker build -f images/sandbox/Dockerfile -t ge-sandbox:dev .
docker run --rm ge-sandbox:dev ge-skills list
```
lists `ge-authoring` plus the five plugin skills and the two Harbor skills we vendor
(`create-task`, `rewardkit`), each with its pinned commit, and exits 0.

```
docker run --rm --network none ge-sandbox:dev ge-skills verify
```
exits 0 **with networking disabled** — the proof that the pack is baked rather than fetched.

## Notes
- Skill sources, both verified present:
  `/Users/djb/Projects/PLUGINS/plugins/archipelago-to-harbor/skills/{build-mcp-image,convert-benchmark,debug-trial,design-verifier,generate-dataset}`
  and `/Users/djb/Projects/datasets/harbor/skills/{create-task,rewardkit,create-adapter,harbor-exec,publish,upload-parity-experiments}`.
- Image build precedent in this repo: `images/verifier/` — the platform verifier image (§5.2a)
  is the same pattern of "bake the heavy, slow, flaky things at build time", and its
  justification transfers verbatim.
- Profile-spelling divergence to resolve before writing the skill:
  `services/api/src/ge_api/services/bundles.py:71` names `ge_core` as the authority while
  SPEC §3.2 declares `[ng] profile_version`. P0 README gap 6.
- Gate semantics the skill teaches: `services/api/src/ge_api/db/tables/tasks.py:189`
  (`ValidityGateResult`, generated `passed` column) and 009's void-vs-zero distinction.
- The §5.3a findings table is the highest-value content in the whole pack — it is the list of
  things that cost a day each to discover.
- 216 stamps `skill_set_version` onto the session; keep the manifest's hash cheap to compute
  at session start.

---
id: 018
title: Build a task's agent image on demand from its MCP selection
spec: "D16, §5.3e, §5.3f, §8.4 (authoring)"
depends_on: [012, 017]
estimate: L
---

## Context
The authoring flow in §8.4 lets a contributor pick MCP servers from a selector or point at a
GitHub repo. Nothing turns that selection into a runnable container. Today the only path to
an agent image is the one apex took: a human wrote a Dockerfile and a `build.sh`, baked
eleven MCP servers in, and shipped 20.6 GB.

That does not survive contact with the product. A contributor who picks three MCPs should not
wait on a hand-written Dockerfile, and we should not accumulate one bespoke 20 GB image per
author. The build has to be a function of the selection.

The constraint that makes this tractable is D16: whatever we build must implement the same
five verbs, so a composed image is substitutable for `apex-agents-env` everywhere downstream
and `task.toml` generation does not branch on which image it got.

## Scope
In:
- **Build spec as data.** A task's image requirement is a normalized record — base image,
  ordered list of MCP components (each pinned to a registry component version or a git SHA),
  and any declared system packages. Category B, no jsonb blob. This is what the selector
  writes and what the builder reads.
- **Content-addressed build.** Digest the canonical serialization of the build spec; that
  digest is the image tag. Two contributors selecting the same three MCPs get the same
  image and the second build is a cache hit, not a rebuild. Without this, image count grows
  with task count and storage repeats the 005 mistake one layer up.
- **Layer ordering for cache reuse.** Base and system packages first, MCP servers last and
  each in its own layer, so adding a fourth MCP to a selection rebuilds one layer.
- **The five verbs come from the base**, not from each MCP: `entrypoint`, `stage`, `collect`,
  `import` ship in the `ge-minimal` base (012); composition only adds `mcp <name>` handlers.
  This is what keeps the contract from being re-implemented per selection.
- Run 012's contract checker on every composed image before it is usable, and record the
  result. A composed image that fails certification is a build failure, not a task failure.
- Record the image with `image_origin = 'composed'` (017) and pin its resolved digest.

Not in:
- The MCP selector UI, and the security review that gates a GitHub-sourced MCP into the
  public catalog (§5.4). This ticket assumes a selection has already been made and approved.
- Remote/registry push. Local daemon builds only; `registry_host` stays NULL and 017's
  portability signal correctly reports "not yet portable".

## Acceptance
```
uv run python -m ge_api.cli image compose --spec <fixture.toml>
```
builds an image, certifies it against the five verbs, and prints the build-spec digest and
the resolved image digest.

Running it twice on the same spec is a cache hit: the second run does not invoke `docker
build` and returns the same image digest. Changing one MCP version changes the build-spec
digest and produces a different image.

```
uv run pytest services/api/tests/test_image_compose.py -q
```
passes, including: identical specs in different field order produce the same digest
(canonical serialization); a spec naming an unknown MCP fails before any build starts; a
composed image failing contract certification is not recorded as usable.

An end-to-end check: a task authored against a two-MCP composed image runs through
`harbor run` and grades, using the same code path as an apex task.

## Notes
- Apex's `build.sh` and `environment/mcps/` are the reference for what a working MCP layout
  looks like: `/Users/djb/Projects/datasets/data/harbor/apex-agents/environment/`.
- Watch the base-image size. `ge-minimal` plus three MCPs should be small; if a composed
  image approaches apex's 20 GB, the base has absorbed something that belongs in a layer.
- The build-spec digest is the same idea as the bundle digest and should reuse its
  canonicalization discipline, not invent a second one.

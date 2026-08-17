---
id: 017
title: Image origin — distinguish imported, platform, and composed images
spec: "D16, §5.3e, §5.3f (amends)"
depends_on: [012]
estimate: S
---

## Context
§5.3e was written against a single corpus and says "one shared image". That generalizes
badly. Three distinct kinds of image are now in play and the schema cannot tell them apart:

1. **imported** — arrives with a converted corpus (`apex-agents-env:0.2.0`). We did not build
   it, we cannot rebuild it without the conversion, and its five-verb behaviour is whatever
   the converter happened to implement.
2. **platform** — ones we build and maintain (`ge-minimal`, and whatever base images the app
   catalog offers). Rebuildable from a context in this repo.
3. **composed** — built on demand from a contributor's MCP selection (018). Ephemeral in
   principle, cached by build-spec digest in practice.

Every future corpus adds at least one row of kind 1. Every authoring session may add one of
kind 3. Without the discriminator, "which images must I ship to run this suite" and "which
images are ours to patch when a CVE lands" are both unanswerable queries, and the app catalog
has nothing to filter on.

## Scope
In:
- `image_origin` enum (`imported` | `platform` | `composed`) on `environment_images`,
  `NOT NULL`, no default — every insert path must state which it is, because a defaulted
  value here is a wrong answer that looks like an answer.
- `corpus` / dataset attribution: nullable FK from an imported image to the corpus that
  brought it, so "what does the apex suite need" is a join, not a grep.
- Backfill the existing rows: apex's agent and grader images are `imported`.
- Amend §5.3e in SPEC.md — replace "one shared image" with "one shared image *per corpus*",
  and state the three origins.

Not in:
- Building any composed image (018).
- CVE scanning or patch workflow — origin is the field that makes it possible, not the work.

## Acceptance
```
psql -U ge -d ge -c "select image_origin, count(*) from environment_images group by 1"
```
returns `imported | 2` after backfill, and inserting a row without `image_origin` fails.

```
uv run pytest services/api/tests/test_environment_images.py -q
```
passes, including a test that asserts an image can be traced to its corpus and that a
`composed` image is *not* required to have one.

## Notes
- `EnvironmentImage` docstring (`services/api/src/ge_api/db/tables/catalog.py:333`) already
  argues why identity-and-provenance-only is right. Origin is the missing provenance axis.
- 012 certifies *capability* (the five verbs). This ticket records *lineage*. Both are needed:
  an imported image can be certified and still be unpatchable by us.

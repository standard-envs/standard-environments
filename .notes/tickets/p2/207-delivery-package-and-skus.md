---
id: 207
title: The delivered package — what is actually in the box, and which SKU bought it
spec: "§8.1a, §8.1, §5.3e, §2, §3.3"
depends_on: [005, 017, 206, 110]
estimate: L
---

## Context
§8.1a is unusually concrete about the product: a delivered package is a directory a buyer can
run with stock Harbor and **no access to us** — `dataset.toml` with a digest per task, one
Harbor bundle per task, the shared image build context, `images.toml` pinning image identity
by digest rather than tag, `diagnostics/<digest>.json`, and optionally `trajectories/`.
Three things make it runnable rather than merely readable: the bundles, the image identity
pinned by digest so the bytes they pull are the ones we measured, and the build context so
they can rebuild from source instead of trusting a registry.

None of it exists. There is an ingest direction and no egress: `ingest_dataset` reads a
`dataset.toml` (`services/api/src/ge_api/services/ingest.py:163`), and the only packing
primitive is `archive_dir` (`services/api/src/ge_api/services/bundles.py:501`, re-exported
from `ge_core`). Nothing assembles a package, and `images.toml` appears nowhere in the repo.

The SKU split is also §8.1a's: tasks; tasks plus diagnostics; tasks plus diagnostics plus
trajectories. "Anyone can sell task files; the diagnostics are what say the files measure
something" — so the SKU is not packaging trivia, it is the shape of the offer.

## Scope
In:
- `services/packaging.py` producing a package from a set of task versions plus a SKU:
  - `dataset.toml` — Harbor's manifest shape, name + sha256 per task, generated (never
    copied) so it cannot drift the way the corpus manifest did in 003.
  - `tasks/<slug>/` — each bundle materialised from storage. Must reproduce the byte-identical
    archive 005's round-trip test guarantees; a package assembled from referenced storage and
    one assembled from archived storage must not differ.
  - `environment/` — the shared image build context, and `images.toml` recording
    `reference`, `resolved_digest`, and `digest_source` from `environment_images`. A package
    that names a tag is refused: §5.3e is explicit that a tag can name different bytes next
    month and silently break the reproducibility guarantee the digest exists to provide.
  - `diagnostics/<digest>.json` per task version, from P1 110, joined by digest so a diagnostic
    can never describe a task that has since changed.
  - `trajectories/` — trial artifacts, only for the SKU that includes them, and only for
    platform-metered trials (§5.3c: a `byo_*` trial is ineligible for delivery).
- A `package_sku` enum (`tasks`, `tasks_diagnostics`, `tasks_diagnostics_trajectories`)
  recorded on whatever authorises the export — the grant's source and the listing's SKU —
  so what a buyer receives is a function of what they bought, checked server-side.
- Export routes: `POST /packages` (build, async, returns an id) and `GET /packages/{id}`
  (status + download). Entitlement-gated through 206; a task without a live
  `purchase`/`rfq_delivery` grant is never in a package, and a `sample` grant cannot export
  at all.
- Refusals that protect the guarantee, each a specific error: unresolved image digest,
  missing diagnostics for a SKU that promises them, a task version whose bundle cannot be
  materialised, any `byo_*` trajectory in a trajectory SKU.
- A verification step in the acceptance run: unpack the produced package in a scratch dir and
  run stock `harbor` against one task from it, proving "runnable with no access to us" is a
  tested claim rather than a sentence in the spec.

Not in:
- Shipping image bytes. The 20.6 GB image is pulled by digest, never packed (§5.3e).
- Producing or storing diagnostics (P1 110 owns the store; the instruments that fill it are the
  hint-curve and failure-analysis work, D19/D18).
- Payment, pricing per SKU, or the ledger postings (209).
- Cloud object storage. `ObjectStorage` already abstracts it; this is the local adapter path.

## Spec gap
**Who generates the sellable trajectories, and at whose cost.** §8.1a makes trajectories a
separate SKU and §5.3c forbids BYO-credential trials from anything delivery-bound, so a
contributor's own authoring runs — the cheap ones, the ones that exist — are exactly the ones
that cannot be sold. Producing a trajectory SKU therefore requires platform-metered runs that
nobody has been asked to pay for. Neither the spec nor the vision names the trigger (at
acceptance? at first sale? on demand per buyer?) or the payer. Ticket the mechanism, flag the
economics.

Second: §8.1a lists `diagnostics/<digest>.json` as a per-version artifact but never defines
its schema. P1 110 defines the export shape — consume it, do not re-derive it here, and if the
shape needs a change for packaging, change it there so one definition serves both.

## Acceptance
```
uv run pytest services/api/tests/test_packaging.py -q
```
passing, including:
- `test_package_contains_manifest_bundles_images_and_diagnostics` — structural assertion
  against §8.1a's tree.
- `test_dataset_toml_digests_match_recomputed_bundles` — the manifest is generated, and
  agrees with the bytes shipped beside it.
- `test_package_refuses_unpinned_image_tag`.
- `test_trajectory_sku_excludes_byo_credential_trials`.
- `test_sku_without_diagnostics_omits_the_directory` and
  `test_sku_promising_diagnostics_refuses_when_missing`.
- `test_sample_grant_cannot_export` and `test_ungranted_task_never_appears_in_a_package`.
- `test_package_bytes_identical_across_storage_modes` — the 005 guarantee, asserted at the
  package level.

```
uv run python -m ge_api.cli package export --listing <id> --out /tmp/pkg   # or the route
cd /tmp/pkg && harbor run -t tasks/<slug> -a oracle
```
scores 1.000 against the packaged task with no platform access — the honest test of "a buyer
can run this without us".

## Notes
- Packer and its determinism guarantee: `packages/ge-core/src/ge_core/adapters/local_storage.py:192`
  (`archive_dir`), re-exported at `services/api/src/ge_api/services/bundles.py:501`; 001 is
  the harness that pins it.
- Manifest reading side to mirror: `services/api/src/ge_api/services/ingest.py:163`
  (`DATASET_MANIFEST`), `:351` (task rows), `:369` (parser). Generation should share the model,
  not re-derive the format.
- Image identity: `EnvironmentImage` (`db/tables/catalog.py:333`) — `reference`,
  `resolved_digest`, `digest_source`, `resolved_on_host`; resolution logic in
  `services/api/src/ge_api/services/images.py` (its module docstring at ~:42 already argues
  the non-portability point this ticket enforces). 017 adds image origin, which is what tells
  a package whether the build context is ours to ship.
- Trial artifacts and their per-step reward flattening: `db/tables/harbor.py:139` (`Trial`),
  `:238` (`TrialReward`); ingest at `services/api/src/ge_api/services/results.py`.
- 005 decides how bundles are stored; this ticket consumes whichever representation it lands
  on and must not assume an archive is sitting in the blob store.

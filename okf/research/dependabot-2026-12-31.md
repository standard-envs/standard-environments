---
type: research
title: "Dependabot updates and npm security alerts, 2026-12-31"
description: "Eleven of thirteen open Dependabot pull requests land together with fixes for every npm security alert. HeroUI 3.2.9 followed the same day. Zero 1.13 is held back, and three pillow alerts have no fixed release."
tags: [security, dependencies, dependabot]
status: draft
sources:
  - id: dependabot-alerts
    resource: "https://github.com/standard-envs/standard-environments/security/dependabot"
  - id: security-floors
    resource: "cli/tests/test_aikido_dependency_floors.py"
  - id: web-lock
    resource: "web/pnpm-lock.yaml"
  - id: zero-lock
    resource: "services/zero/package-lock.json"
generated:
  by: "claude/merge-dependabot-prs"
  at: "2026-12-31T08:45:00Z"
---

# Dependabot updates and npm security alerts, 2026-12-31

## Updates

| Package | Where | To | Pull request |
| --- | --- | --- | --- |
| BlockNote core, react and ariakit | `web` | 0.58.0 | 5018, 5012, 5015 |
| mermaid | `web` | 13.0.0 | 5014 |
| jsdom | `web` tests | 31.3.0 | 5010 |
| `@google-cloud/cloud-sql-connector` | `services/zero` | 1.13.2 | 4999 |
| `@types/node`, TypeScript | `services/zero` | 26.6.12, 7.1.2 | 4998, 4997 |
| wrangler | `landing` | 4.176.2 | 4994 |
| `google-github-actions/auth` | workflows | 3.1.0 | 4992 |
| `actions/create-github-app-token` | workflows | 3.5.0 | 4991 |

## Security alerts

| Package | Fixed at | Where |
| --- | --- | --- |
| ws | 8.23.4 | `web`, `services/zero`, `landing`, `motion` |
| js-yaml | 4.3.3 | `web`, `motion`, the polling parser |
| minimatch 11 | 11.0.25 | `web`, `ramp-up`, the polling parser |
| `@isaacs/nonrecursive-glob-match` | 1.1.13 | `web`, `ramp-up`, the polling parser |
| `@grpc/grpc-js` | 1.14.6 or later | `web`, `landing` |

`landing` and `motion` override ws because miniflare and `@remotion/renderer` pin older copies.
minimatch 11.0.25 and nonrecursive-glob-match 1.1.13 were six days old. They fix GHSA-p9q2-3w37-w9wr,
GHSA-69rp-mmxg-f33g and GHSA-x3pc-7mcg-p4r2, carry build provenance from their own repositories, and
have no entry in Aikido's malware feed.

## HeroUI 3.2.9

`@heroui/react` and `@heroui/styles` moved to 3.2.9 together in a second pull request, because each react
release pins its own styles release (5001 raised styles alone). The lockfile already held `react-aria`
3.54.0, which 3.2.9 needs, so the earlier reason for waiting was wrong. The update drops 28 packages.

The release draws a 1px edge on default cards and fills tab tracks with a new `--fill` color. The app shows
neither: `task-sections.tsx` is its only HeroUI user, its cards are `secondary`, which get no edge, and it
has no HeroUI tabs. A default card or tabs added later would show both.

## Code that had to change

- **BlockNote 0.58** dropped the `showPreview` property of images and videos. Saved pages carry it and
  readers honor it, so `docs-editor-image.ts` declares it again. The editor's own preview button is gone.
- **mermaid 13** always draws labels as SVG text, so `docs-diagram.tsx` no longer turns HTML labels off.
- **jsdom 31.3** adds `matchMedia` over a fixed 1024 px screen, which put components in their narrow
  layout. The test setup removes it, as 31.0.1 had none.
- **TypeScript 7** has no JavaScript compiler API. Three Zero tests that parse source use Microsoft's
  `@typescript/typescript6` package instead. That package also takes over the `tsc` command with 6.0.3,
  so Zero's `type-check` script names TypeScript 7's compiler by path.

## Held back

| Package | Pull request | Why |
| --- | --- | --- |
| `@rocicorp/zero` 1.13.0 | 4993 | It refuses every backup Zero 1.12 made of our tables. |
| pillow | three alerts | No fixed release. |

Zero 1.13 was tried as a blue and green swap on Postgres 18.6, with both images, the full schema and
the production grants. Blue ran 1.12.0 and green 1.13.0. Green restored blue's backup, then exited with
`Primary key of table "stored_dataset_round_rows" has changed`. Zero 1.13 gives a table no primary key
when one of its key columns is unpublished, and that table's key holds `config_digest` and `round_pool`,
which `publication.json` leaves out. The same swap from 1.12.0 to 1.12.0 passed.

After the failure a restart of green, and a return to 1.12.0, exited too, because the reset flag was set.
Moving to 1.13 therefore needs a decision on that table's key or a planned full copy. It also
changes three other things:

- High-availability replication is on by default, where 1.12 left it off.
- The replication epoch is text instead of a number.
- The shard schema goes from version 32 to 40, which `in-place.ts` names.

The authorization proof in `services/zero/proof` passed on 1.13.0, unpatched and patched, once its version
and the hash of `view-syncer.js` were updated. Those edits are not kept.

## Checked

- Web: 12,750 tests, types, lint and the production build. Landing, motion, ramp-up and the polling
  parser: their checks, tests and builds.
- Zero: its tests on Linux, and its image for amd64.
- The web image's build stage for amd64.

Both images were built on a public Python image, because this session did not use the private registry.

## Not checked

- The web image's final stage, and any start in production.

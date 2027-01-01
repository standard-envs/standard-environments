---
type: runbook
title: "Runbook: Motion graphics from the app's own components"
description: "How motion/ renders short product videos with Remotion from the web app's real components and recorded API data, and how to re-render the How It Starts video that plays in the Benchmarks guide."
resource: "motion/remotion.config.ts"
tags:
  - runbook
  - motion
  - remotion
  - documentation
timestamp: "2026-11-10T21:00:00Z"
related:
  - "okf/architectures/docs-authoring.md"
  - "okf/architectures/campaigns.md"
covers:
  - "motion/package.json"
  - "motion/pnpm-lock.yaml"
  - "motion/pnpm-workspace.yaml"
  - "motion/.npmrc"
  - "motion/.gitignore"
  - "motion/remotion.config.ts"
  - "motion/tsconfig.json"
  - "motion/src/*.ts"
  - "motion/src/*.tsx"
  - "motion/src/*.css"
  - "motion/src/parts/*.tsx"
  - "motion/src/compositions/*.tsx"
  - "motion/src/stubs/*"
  - "motion/tests/*"
  - "motion/fixtures/*"
  - "motion/public/screens/*"
---

# Runbook: Motion graphics from the app's own components

`motion/` renders short videos with Remotion 4.0.551 from the web app's real components, so a
video shows the UI as it ships and a re-render picks up any UI change. `how-it-starts` (30 s) plays
in the Benchmarks guide's Start a campaign section; `landing-campaigns` (8 s, `1280×800`) renders
the single-setup RandomBench campaign loop (`WorkspaceHeader`, `CampaignSetupFields`,
`CampaignPledgeProgress`/`CampaignScoreboard`, `CampaignTaskGrid`) for `landing/public/assets/features/campaigns-v3.{mp4,webm}`
and `campaigns-v3-poster-{640w,v2}.webp`. Per the principal's 2026-11-18 direction to render the real `/campaigns/[id]`
top section without the height-shifting lower panels (`CampaignRunningNow`, `CampaignStandings`, `FinishBanner`)
and with a plain header action button in place of `EndCampaignAction`, `CampaignScoreboard` retains its in-app
`provisional` and `running now` status tokens while the 6 unrecorded converted-round fixture tasks stay `running`.

## How it is built

- `remotion.config.ts` aliases `@` to `web/src`, replaces `next/navigation` and `next/link` with
  the stand-ins in `src/stubs/`, and resolves modules from motion's `node_modules`, then web's; `tsconfig.json` includes `src`, `tests` and `remotion.config.ts`, resolves `@types/node` and `@types/react` from motion's own `devDependencies`, and enables `allowImportingTsExtensions` because `tests/*.test.mts` and transitive `services/zero/src/*.ts` imports carry `.ts` specifiers.
- A change to a web file motion imports must keep `pnpm run typecheck` and `pnpm test` green here: the pre-push hook runs
  them for those files (`okf/runbooks/pre-push-reviews.md`). `src/parts/setup-band.tsx` picks `benchmark`, `benchmarkOrg`,
  `datasetId` and `customBenchmarkId` from `recordedCampaign` in `src/fixture.ts` for the board's Benchmark button link.
- `src/style.css` imports `web/src/app/globals.css`, adds web's components as Tailwind sources and
  turns off CSS transitions and animations, because each scene is drawn from the frame number alone.
  `src/root.tsx` sets `data-theme="dark"` on the page, since HeroUI's theme is light without it.
- Data is recorded from dev's API into `fixtures/*.raw.json` and parsed with the app's own
  `campaignWireSchema`/`campaignFromWire` and `campaignTaskWireSchema`/`taskFromWire` (`src/fixture.ts`), so fixtures keep production's
  shape. Pages that need a server are screenshots in `public/screens/`, listed in `fixtures/screens.json`.
- `pnpm-workspace.yaml` copies web's 7-day `minimumReleaseAge` and its `confirmModulesPurge: false` (excluding `cross-spawn@7.1.2` for STA-260, Dave approved 2026-12-02), and `.npmrc` pins `.nvmrc`'s Node.
- Remotion's licence is free for companies of up to three employees; check it again before the
  company grows past that.

## Render and replace the docs video

1. Install: `cd web && pnpm install --frozen-lockfile`, then
   `cd ../motion && pnpm install --frozen-lockfile` (the board's imports resolve from web).
2. Check and render: `pnpm exec tsc --noEmit`, then
   `pnpm exec remotion render src/index.ts how-it-starts out/how-it-starts.mp4 --scale=1.5`
   (1920x1080; `out/` is ignored).
3. Re-encode for the guide, about 2.5 MB for 30 s:
   `ffmpeg -i out/how-it-starts.mp4 -vf scale=1280:-2 -c:v libx264 -crf 24 -preset slow -pix_fmt yuv420p -movflags +faststart -an <file>`.
4. Save it as `services/api/src/ge_api/docs_seed/media/<sha256>.mp4` (its SHA-256), delete the old
   file, point the `benchmarks-start-a-campaign-video` block in `docs_seed/benchmarks.json` at
   `/api/ge/docs/videos/<sha256>`, and after the merge run **Update and publish** from the reader
   sidebar, which stores the file and publishes the guide (`docs-authoring.md`).

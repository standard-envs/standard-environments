# General Environments coming-soon site

This is the standalone public page for `general-environments.ai`. It has no
application runtime or account signup. The teaser presents community benchmarks and
bespoke services for individuals, teams and businesses, joined by an evaluation,
analysis and reviewed-improvement loop. Section navigation stays on this page.
Developer sign-in links to
`https://dev.general-environments.ai/auth/sign-in`.

From the repository root, run `python3 -m http.server 3203 --directory landing/public`
and open `http://127.0.0.1:3203` to preview the page.

The link-preview image `public/assets/og-image.png` is a 1200×630 screenshot of
`og-image.html`, which stays outside `public/` so it is not deployed. Regenerate it
from `landing/` with
`chrome --headless --hide-scrollbars --allow-file-access-from-files --window-size=1200,630 --screenshot=public/assets/og-image.png og-image.html`.

Every owner merge to `main` that touches `landing/**` deploys it:
`.github/workflows/deploy-landing.yml` installs the lockfile's wrangler and runs
`wrangler deploy`, which uploads `public/` as Workers Static Assets using
`wrangler.jsonc`. The workflow needs, in the repository's `landing` environment, the
secret `CLOUDFLARE_API_TOKEN` (the "Edit Cloudflare Workers" template, scoped to this
account and the `general-environments.ai` zone) and the variable
`CLOUDFLARE_ACCOUNT_ID`. By hand from `landing/`: `corepack pnpm install --frozen-lockfile`,
then `corepack pnpm exec wrangler deploy`. A run that finds a newer `landing/` on `main`
steps aside for that change's own run.

Before moving the apex hostname:

1. Check that `https://dev.general-environments.ai/auth/sign-in` responds from
   the app. Its tunnel DNS and ingress are configured, but the VM must connect.
2. The apex CNAME to the tunnel is removed first; `routes` in `wrangler.jsonc` then
   attaches `general-environments.ai` as the Worker's custom domain on deploy.
   ADR-0011 decision 2 and the main-VM runbook record the routing.

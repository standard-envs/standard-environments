# General Environments coming-soon site

This is the standalone public page for `general-environments.ai`. It has no
application runtime or account signup. Developer sign-in links to
`https://dev.general-environments.ai/auth/sign-in`.

From the repository root, run `python3 -m http.server 3203 --directory landing/public`
and open `http://127.0.0.1:3203` to preview the page.

From `landing/`, `npx wrangler deploy` deploys `public/` as Cloudflare Workers
Static Assets using `wrangler.jsonc`. The command returns the Worker's
`workers.dev` address for review.

Before moving the apex hostname:

1. Check that `https://dev.general-environments.ai/auth/sign-in` responds from
   the app. Its tunnel DNS and ingress are configured, but the VM must connect.
2. The apex CNAME to the tunnel is removed first; `routes` in `wrangler.jsonc` then
   attaches `general-environments.ai` as the Worker's custom domain on deploy.
   ADR-0011 decision 2 and the main-VM runbook record the routing.

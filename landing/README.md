# Standard Environments public site

The public site for `standardenvs.com`: the landing page with its early-access
form, the About page, the blog and the contact page. It has no application runtime or account signup. Developer
sign-in links to `https://dev.standardenvs.com/auth/sign-in`. Astro builds it
from `src/` into `dist/`, which the `se-landing` Worker serves as static assets;
the Worker script itself answers `POST /api/contact` and `/api/blog-comments`, gates
`/blog/drafts/`, and fills the landing page's counts on `/` (see Counts below).

## Site analytics

`PUBLIC_GTM_ID` is a build-time setting. Deploy landing passes it from the GitHub
`landing` environment to Astro. Set it after STA-1816 configures manual page views and
restricts Tag Manager publishing to the owner. Changing or rotating `PUBLIC_GTM_ID` in
that environment does not trigger `deploy-landing.yml`, so the repository owner must
manually dispatch **Deploy landing** on `main` to publish the change.
An empty setting, draft pages, and the 404 page render neither the consent card nor
its footer control. HeadlessChrome and browsers with `navigator.webdriver` set to
true see neither control and load no tag.

Choose **Allow analytics** to send one page view per public document. The URL has
no query string or fragment, and the five standard campaign fields are sent separately.
The footer's **Analytics choices** reopens the card. Closing it puts focus on that
button. On phones the page adds space below the footer while the card is visible.
**No thanks** clears recognized analytics cookies accessible to the current site.
If the document loaded Google Tag Manager, it disables the started Analytics
properties and reloads. The app and the landing site use the same 180-day
`se_consent` cookie. Cloudflare Web Analytics continues counting visits without
cookies through its edge setting.

## Counts

The landing's three counts (open benchmarks, tasks you can fork, harnesses) are never in the
build. `index.astro` ships the strip hidden with empty `data-count` slots. On every request
for `/`, the Worker reads the `site-counts` key from its `COUNTS` KV binding (namespace
`ge-landing-counts`) and writes the numbers in (`worker/counts.ts`); it never calls the app.
It also writes the stored `updated_at`, the UTC day a count last moved, as "As of Nov 28, 2026"
into the empty `data-as-of` line under the strip, and leaves that line empty when the value has
no usable date.
The API writes that key. A change to a publication, a membership or a task's `benchmark`
visibility sends a Postgres notification; the API recounts its `site_counts` row once per
burst and pushes the row to KV when a count moved, and once at each start, when it also
records how many harnesses the Harnesses page lists (`GET /agents/catalog`). The push needs `GE_API_LANDING_KV_TOKEN`, a Cloudflare
token that can write KV; until it is set, or while a push fails, the key keeps its last value.
Before any value is stored, or when a stored count is missing, the Worker serves the page as
built, with no strip and no figure in the Create step's sentence.

## Benchmarks catalog

`/benchmarks/` is built with an empty `<main>`. On a request without `?listing=`, the Worker
reads the `site-benchmarks` key from the same `COUNTS` binding and writes the heading and one
card link per listed benchmark into it (`worker/benchmarks.ts`), so the list is in the HTML
before any script runs. The page's script adopts those cards and keeps them until Zero's rows
arrive. The API writes the key from the `card` parts a signed-out visitor reads: a trigger on
`public_benchmark_parts` sends the `site_counts` notification, and each pass pushes the cards
after the counts. A part that is not a whole `PublicCard` is left out. With no key, no listed
benchmark or a malformed value the Worker serves the page as built, and a `?listing=` results
page is always served as built.

## robots.txt, sitemap and llms.txt

`src/pages/robots.txt.ts` builds `/robots.txt`: every crawler may read every page, and a
`Sitemap:` line names `/sitemap.xml` at the site origin. The sitemap integration writes
`sitemap-index.xml` and `sitemap-0.xml` (blog drafts left out), and a build hook in
`astro.config.mjs` copies the index to `sitemap.xml`. `robots.txt` and `sitemap.xml` are
static files in `dist/`, and neither is in `run_worker_first`, the list of paths the Worker
runs first for, so the Worker does not run for them. `astro dev` serves `/robots.txt` but none
of the sitemap files, since only `astro build` writes them.

`src/pages/llms.txt.ts` builds `/llms.txt` at build time using `src/lib/llms.ts` and
`web/src/lib/public-docs.ts` (ADR-0113): a short summary of the product, main features, billing,
an optional open-benchmark count fetched from `${SITE_ORIGIN}/` (omitted when unavailable), setup
(`quickstart`), the remaining entries from `services/api/src/ge_api/docs_public.json`, public
pages, and Harbor's documentation. It is written to `dist/llms.txt` and is not in
`run_worker_first`, so the Worker does not run for it. There is no `llms-full.txt`.

`public/_headers` gives every file under `/_astro/` `Cache-Control: public, max-age=31536000, immutable`.
Astro puts a content hash in each of those file names, so a changed file is a new URL, and `/_astro` is not
in `run_worker_first`, so the assets layer applies the rule. Pages keep the headers they had. A path under
`/_astro/` that does not exist gets the 404 page with the same header, since `_headers` cannot match on status
(checked under `wrangler dev`, not yet on the deployed site).

## Preview

From `landing/`: `corepack pnpm install --frozen-lockfile`, then `corepack pnpm dev`
and open the URL it prints; drafts are open at `/blog/drafts/` there with no sign-in. To see the production build
with the Worker, run `corepack pnpm build`, then `corepack pnpm exec wrangler dev`.
`corepack pnpm check` type-checks pages and content; `corepack pnpm test` builds each
fixture under `tests/fixtures/` into `~/.cache/ge-landing-tests/` and checks the output.

## Writing

An article is a folder `src/content/articles/<slug>/` holding `index.mdx` and any CSV
or image files it uses; it is served at `/blog/<slug>/`. A lab note is one file
`src/content/notes/<slug>.md` (or `.mdx`) with a single result, served at
`/blog/notes/<slug>/`. Links in post prose stay inline, including links given the `button`
class; actions outside the post body retain their button styling.

Frontmatter is checked by `src/content.config.ts`:

```yaml
title: The title
dek: One sentence under the title and on cards.
published: 2026-10-21
status: draft          # draft (the default) or published
authors: [david]       # rows in src/content/authors.yaml
topics: [evaluations]  # rows in src/content/topics.yaml
series: { id: closing-loops, part: 2 }   # optional, rows in series.yaml
revisions:             # optional; the latest date shows as "Updated"
  - { date: 2026-10-30, note: Reran Round 2 with the fixed answer keys. }
reproduce: { repo: https://github.com/davidbzyk/code_review, commands: ["harbor run ..."] }
syndication: [{ site: Medium, url: https://medium.com/... }]
ogImage: /blog/og/<slug>.png   # optional share image under public/
```

- A **draft** is built only at `/blog/drafts/<slug>/` (a lab note at
  `/blog/drafts/notes/<slug>/`), listed at `/blog/drafts/`, marked "Draft, in progress"
  and `noindex`, and kept out of the index, topics, feed and sitemap. A draft shows the day
  it was built, not `published`. To publish, change `status` to `published` and set
  `published` to the publish day; to take a post back, set it to `draft`. Until a post is
  published, the build writes no blog, feed, RSS link or Blog link.
- A topic gets a page at `/blog/topics/<id>/` once it has a published post; drafts
  alone do not create one. A new topic, author or series is a row in its YAML file;
  naming one that is not there fails the build with the post and the name.
- Charts: put the CSV in the article folder, import it with `?raw`, and wrap one or more
  `Chart` components in a `Figure` with a caption and source (see the first article).
  `kind` is `bars`, `intervals` or `scatter`; keep a chart to three series.
  If a chart highlights a CSV row by label, keep the MDX highlight predicate in sync with that label.

## Share images and syndication

The site preview image `public/assets/og-image.png` is a 1200×630 screenshot of
`og-image.html`, which stays outside `public/` so it is not deployed. Regenerate it
from `landing/` with
`chrome --headless --hide-scrollbars --allow-file-access-from-files --window-size=1200,630 --screenshot=public/assets/og-image.png og-image.html`.
`landing/scripts/brand-favicon.mjs` generates the tab icon `public/favicon.svg` from
the app's brand mark. After a change to `web/src/components/brand-mark.tsx`, run
`node landing/scripts/brand-favicon.mjs` from the repository root.
`landing-build.test.mjs` fails while the icon is stale.
A post without `ogImage` uses that image; for its own, take the same kind of
screenshot into `public/blog/og/<slug>.png` and name it in frontmatter. Everything
under `public/` is served to anyone, drafts' images included, so add a post's image when
publishing it. A draft's CSVs are built into its gated page; images it imports from its
folder are emitted under hashed `/_astro/` names that no public page links to, not gated.

The blog is the canonical home. On Medium, use Import a story with the post's URL,
which sets the canonical link back to the blog, then add the Medium URL to the post's
`syndication`. For X, post the URL so the card uses the share image.

The first article, `evaluation-refinement-loops`, was exported from its Claude Doc
(`14fd8384-e2d6-4059-81e7-2e6530d339dd`) as Markdown and finished by hand: the three
chart embeds became `Chart` components fed by the CSVs beside it, code fences got a
language, and the doc's "Open items before publishing" notes were left out. The article
is now maintained in `index.mdx` and the CSVs beside it.

## Contact form

`/contact/` posts to `/api/contact` (`worker/contact.ts`), which checks the fields,
verifies Cloudflare Turnstile, sends one email with the visitor as reply-to, and
stores nothing. The email goes out over SMTP (`worker/smtp.ts`): the Worker logs in to
the Google Workspace mailbox `SMTP_USER` (`dave@standardenvs.com`; `info@` is its
alias, and Gmail refuses an alias's login with `535`) on
`smtp.gmail.com:465` and mails `CONTACT_TO` from `CONTACT_FROM`, all set in
`wrangler.jsonc`. Workers can open sockets on every port but 25, so no paid email
product is involved. Until both secrets are set, the endpoint answers 503. One-time setup:

1. Turnstile: the widget for `standardenvs.com` exists; its site key is
   `TURNSTILE_SITE_KEY` in `wrangler.jsonc` and its secret is the Worker secret
   `TURNSTILE_SECRET` (rotate with `corepack pnpm exec wrangler secret put TURNSTILE_SECRET`).
2. SMTP: signed in as `dave@standardenvs.com` with 2-Step Verification on, create an
   app password at <https://myaccount.google.com/apppasswords>, then store it with
   `corepack pnpm exec wrangler secret put SMTP_PASSWORD`, pasting the 16 letters without the
   spaces Google shows them with. Then list `CONTACT_FROM` under that mailbox's Gmail Settings,
   Accounts, "Send mail as", the setting that lets it send from the alias.
3. A Worker under a new `name` starts with no secrets. After its first deploy, put
   `TURNSTILE_SECRET`, `SMTP_PASSWORD` and `BLOG_DRAFT_SECRET` on it before any traffic is sent
   its way; until then the contact form and drafts answer 503.

When a send fails, the form tells the visitor to email `CONTACT_TO` if the mail server refused
outright (a 5xx reply, such as `535` for a rejected login) and offers a retry otherwise. The
server's reply is in the Worker log: `corepack pnpm exec wrangler tail se-landing`.

For a local run of the whole flow, Cloudflare's always-pass Turnstile test keys go in
an untracked `.dev.vars` (`TURNSTILE_SECRET=1x0000000000000000000000000000000AA`, plus
`SMTP_PASSWORD`) and the build:
`TURNSTILE_SITE_KEY=1x00000000000000000000AA corepack pnpm build`, then
`corepack pnpm exec wrangler dev`, which sends a real email through the mailbox.

## Drafts

Only admins and devs see drafts, through the app's sign-in. `/blog/drafts/*` runs the
Worker first (`worker/drafts.ts`): with a valid `ge_drafts` cookie it serves the page
privately; otherwise it redirects to `APP_ORIGIN/blog/draft-access`. That app route,
behind WorkOS sign-in, asks the API's `POST /blog/draft-access` for a twelve-hour
token, which the API signs only for the admin and dev roles. The route then sends the
browser to `/blog/drafts/_access?return=<path>#t=<token>`. The token sits after the `#`,
so no server, edge log or Referer header records it; that page posts it to the Worker,
which checks it and sets the cookie, scoped to `/blog/drafts`, for the token's remaining
life. Other roles see "Drafts are visible to
admins and devs only." The Worker refuses a POST or DELETE under `/blog/drafts/` unless the
browser marks it as coming from this site (`Sec-Fetch-Site: same-origin`, or a matching
`Origin` where a browser sends no `Sec-Fetch-Site`), so another site cannot set either
cookie or act with one; both handoff pages send same-origin referrers so that `Origin` is
kept.

One-time setup: generate one random value of at least 32 bytes
(`openssl rand -base64 48`) and store it twice. Set it as
`GE_API_BLOG_DRAFT_SIGNING_SECRET` in the API's runtime env (Secret Manager
`ge-main-control-plane-env`, `infra/main-vm/env.example`), and as the Worker secret with
`corepack pnpm exec wrangler secret put BLOG_DRAFT_SECRET`. Until both hold it, the API
answers 503, `/blog/drafts/` says drafts are not switched on, and comments cannot be
posted. For a local run, start
the API with the variable set, the web with `GE_PUBLIC_SITE_ORIGIN` pointing at
`wrangler dev`, and `wrangler dev --var BLOG_DRAFT_SECRET:<value> --var
APP_ORIGIN:<web origin>`. Reviews and comments also need the web's `GE_API_INTERNAL_URL` to
name that API, since the Worker reaches it through the app's `/api/blog/*` bridge.

### Review rounds

A draft's banner has a Review button for admins and devs. It opens a panel where the
author starts a round. A round pins every block of the page as built: paragraphs, list
items, headings, quotes, figure captions, tables and code. It also records the SHA-256 of
the post's source file and the build's commit, which the panel reads from the page's
`ge-draft-source` and `ge-build-commit` meta tags.
A post has one open round at a time. While a round is open, the panel's main box adds people
to it, one address per line, and each gets their own link. Starting the next round is a
separate step under Rounds: it closes the last one, and a reviewer left out of the new round
can still read their own comments but add no more.

Reviewers are email addresses with an optional name, one reviewer per address per post.
Nothing is emailed. Each reviewer row has a Copy link button, and the author sends the
link themselves. The link is `<site>/blog/drafts/_review#t=<token>`. The API signs the
token with the draft secret (audience `ge-blog-review`), and the token names the reviewer
and the draft. The link has no expiry. Revoke turns it off, and adding the same address
again turns the same link back on. Delete removes the reviewer and every comment they made.

Opening the link posts the token to the Worker (`worker/reviews.ts`). The Worker checks
the token's signature, that the draft still exists and that the API still knows the
reviewer. It then sets a `ge_review` cookie, scoped to that one draft's path, for 400
days. The reviewer sees the draft with a mark beside each block and a comment sheet (a
bottom sheet on a phone). They see only their own comments, labelled by round. A comment
whose block text has since changed moves to "On earlier text" with its quote. An author
who opens their own link sees the reviewer view, with a "Switch to author view" link.

Each reviewer reads the draft as it was built when they were added, and their copy does not
change when later commits deploy. Every build a draft is shared at becomes a numbered version
of that draft (version 1, 2, ...), stored in the app's database. When an author starts a round
or adds reviewers, the Worker reads the live draft's `ge-build-commit` and asks the API for
that build's version. On the build's first share it sends the API every file in
`blog/drafts/_review-assets.json` that the API does not have yet; that file is the build's
`/_astro/*` list, written by `astro.config.mjs` and kept private by the drafts gate. Files are
stored once by their hashed name, so a version reuses the files earlier versions stored. The
Worker then sends the page, with its `/_astro/` URLs pointed at `<draft>_review/files/<name>`, and the
API numbers the version. The page goes last, so a version always has its files. The share
answers 503 when any of this fails.
The API records the version on the reviewer's membership, and the reviewer's page is that
version, from the latest round they joined. Its files come from
`<draft>_review/files/<name>`, which the Worker answers from the API with the reviewer's link,
and its scripts import their chunks relatively, so those follow. The author panel shows which
version each reviewer reads, and the reviewer's banner names theirs. To show someone a newer
version, start the next round with them in it. A build made outside a git checkout is shared
live.

In the author view every reviewer's comments sit beside their blocks. The author can
resolve a comment, with an optional note, or reopen it. A resolved comment leaves the page
until "Show resolved" is on, and its reviewer sees "Resolved" with the note on their own
comment. The author can filter comments by reviewer and round and export them as CSV or
JSON, with each comment's `resolved_at` and `resolution`. In the CSV, a cell
that starts with `=`, `+`, `-`, `@`, a tab or a carriage return gets a leading `'`, so a
spreadsheet shows it as text instead of running it; the JSON keeps the text as written. The drafts list has a
Reviews index that lists each reviewed post and its rounds. Its round reader, at
`/blog/drafts/#round=<id>`, shows a round's pinned text with the comments under each
block. Publishing a post removes its draft page. After that, a reviewer's link shows
"This draft has been published." with the public link, and the Worker refuses new
comments with 410. The index keeps every round readable and exportable. An admin or dev API key reads the same
data through the app, for example `/api/ge/blog/reviews/rounds/<id>`.

## Comments

Every published post ends with a Comments section (`src/components/PostComments.astro`).
Anyone may read and post with no sign-in. A name is optional, and a blank one shows as
"Anonymous". Comments are shown oldest first, as plain text with no links. The Worker's
`/api/blog-comments` (`worker/comments.ts`) passes a read or a new comment on only when
its post is a built, published post page, so a renamed or unpublished post's comments stop
showing. It signs each new comment for that post with a 60-second token made with the
draft secret. The API stores a comment
only with that token, so a caller who reaches the app directly cannot post one, and the
visitor's own credentials are never forwarded. Admins and devs delete a comment for good from the drafts list (Reviews,
then Public comments on the post) or with `DELETE /blog/comments/<id>`.

The Worker refuses cross-site comment POSTs with 403 before reading the body, so another
site cannot spend a visitor's IP quota through their browser, including with `no-cors`
and `text/plain` JSON. It uses the draft APIs' `fromThisSite` policy: `Sec-Fetch-Site`
must be `same-origin` when present; otherwise `Origin` must exactly match the public
site's origin. Sibling hosts marked `same-site` are refused. Nonbrowser clients may post
with that matching `Origin`; headerless writes are refused. Reads remain public.
These headers prevent browser-driven quota abuse, but do not authenticate direct clients,
which can set their own headers and remain subject to the rate and capacity limits.

Public comments have these limits; draft reviews and author uploads keep their existing behavior:

- Worker, web bridge and API reject JSON bodies over 64 KiB with 413, counting streamed bytes even without an honest `Content-Length`.
- Names are optional and limited to 80 characters; comments must contain 1–5,000 characters after trimming, and post paths at most 512 (422 for invalid fields).
- Each client address may post five accepted comments per ten-minute window across posts, and each post accepts thirty per hour across clients; a window starts on its first accepted comment.
- A post keeps at most 1,000 comments; new writes get 409 until moderation frees space. Existing threads above the limit retain every comment, with paging access subject to the exceptional per-row display limit below; the author API can still delete any comment ID.
- The public page and moderation panel request `limit=50` from their first read and offer **Load more comments**. Paged reads cap `limit` at one hundred; `X-Next-Cursor` continues the oldest-first order through `cursor` (fifty rows when only a cursor is supplied), including when the previous page's last comment was deleted. A query-relative `Link` header also names the next API page across both bridges. Pages may contain fewer rows to keep their conservative serialized size within 2 MiB; SQL metadata sizing precedes loading immutable comment bodies.
- For older page scripts and API callers, a read with neither `limit` nor `cursor` still returns the complete array within 1,000 rows and a conservative 2 MiB JSON size ceiling. The database checks escaped text sizes before the API loads comment bodies. Larger legacy reads get 409 with an explicit pagination instruction and a first-page `Link`, so partial arrays are never silently presented as complete; request `limit=50` and follow the cursor to read and moderate every retained comment.

A single historical comment exceeding 2 MiB by itself gets an explicit 413 identifying its ID; its stored text is neither deleted nor truncated. The page and moderation panel keep the notice visible after later pages load and offer **Continue after oversized comment** to reach them; neither UI can display that exceptional row, and inspecting it requires direct database access. Normal historical public writes fit individually because the previous bridge capped entire input requests at 1 MiB. The public page shows “No comments yet” only after a successful terminal page confirms an empty thread; loading failures and skipped oversized comments never imply emptiness.

Rate windows live in Cloud SQL (`blog_comment_rates`); transaction advisory locks on the affected client and post coordinate API replicas without blocking unrelated comments. A concurrent write sharing either lock receives 429 and `Retry-After: 1` rather than waiting for the lock. Quota exhaustion returns 429 with `Retry-After` seconds until every exhausted window has expired. The form keeps typed text when a write is refused. Deleting a comment never refunds its rate quotas; accepted writes attempt a nonblocking cleanup of up to 100 expired windows.

The new Worker signs tokens for `ge-blog-comment-v2`; the new API requires a valid client claim and rejects older tokens that lack one. If the Worker and API are on different versions during deployment or rollback, posting is temporarily unavailable until both are upgraded; reads continue and typed text is retained. Until either upgrade, the old Worker and API keep their previous behavior. Older page scripts retain bounded full-array reads as described above.

The Worker HMACs the Cloudflare-provided `CF-Connecting-IP` into its signed client claim; neither the raw address nor caller-supplied identity headers reach the app. Missing or malformed edge identity fails closed with 503, with no development bypass. Unit tests explicitly supply synthetic edge headers; local preview without that edge identity can read comments but cannot post. Clients sharing an address share the client quota, and changing addresses can evade that quota, so the per-post rate and capacity remain the aggregate bounds. Rotating the draft secret also resets address identities; post quotas remain in the database. There is no approval queue or spam classifier.

## Deploy

Every owner merge to `main` that touches `landing/**`, `services/api/src/ge_api/docs_public.json`,
or `web/src/lib/public-docs.ts` deploys it:
`.github/workflows/deploy-landing.yml` installs the lockfile, runs `pnpm run check` and
`pnpm run build`, then `wrangler deploy`, which uploads `dist/` and the Worker script
using `wrangler.jsonc`. The workflow needs, in the repository's `landing` environment,
the secret `CLOUDFLARE_API_TOKEN` (the "Edit Cloudflare Workers" template, scoped to
this account and the `standardenvs.com` zone) and the variable
`CLOUDFLARE_ACCOUNT_ID`. By hand from `landing/`: `corepack pnpm install --frozen-lockfile`,
`corepack pnpm build`, then `corepack pnpm exec wrangler deploy`. A run that finds a
newer `landing/` on `main` steps aside for that change's own run.

Before moving the apex hostname:

1. Check that `https://dev.standardenvs.com/auth/sign-in` responds from
   the app. Its tunnel DNS and ingress are configured, but the VM must connect.
2. The apex CNAME to the tunnel is removed first; `routes` in `wrangler.jsonc` then
   attaches `standardenvs.com` as the Worker's custom domain on deploy.
   ADR-0011 decision 2 and the main-VM runbook record the routing.

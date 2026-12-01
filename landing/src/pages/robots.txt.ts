// The crawler rules at /robots.txt.
import type { APIRoute } from "astro";
import { SITE_ORIGIN } from "../lib/brand";

// Review finding shown invalid: `Allow: /` with no Disallow is deliberate. Draft pages are token-gated and carry noindex,
// so a Disallow would hide that tag from crawlers and publish their path. A GET to /api/contact gets 405, and one to
// /api/blog-comments gets 404 unless it names a published post.

/** Serves the rules that allow every crawler to read every page and name the sitemap at the site origin. */
export const GET: APIRoute = () =>
  new Response(`User-agent: *\nAllow: /\n\nSitemap: ${SITE_ORIGIN}/sitemap.xml\n`, {
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });

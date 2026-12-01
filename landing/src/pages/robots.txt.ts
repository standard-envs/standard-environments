// The crawler rules at /robots.txt.
import type { APIRoute } from "astro";
import { SITE_ORIGIN } from "../lib/brand";

/** Serves the rules that allow every crawler to read every page and name the sitemap at the site origin. */
export const GET: APIRoute = () =>
  new Response(`User-agent: *\nAllow: /\n\nSitemap: ${SITE_ORIGIN}/sitemap.xml\n`, {
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });

// Generates `/llms.txt` at build time from `docs_public.json` and the live open-benchmark count (ADR-0113).
import type { APIRoute } from "astro";
import { loadPublicDocsEntries, PUBLIC_SETUP_SLUG } from "../../../web/src/lib/public-docs";
import { APP_ORIGIN, SITE_NAME, SITE_ORIGIN } from "../lib/brand";
import { fetchBenchmarkCount, renderLlmsTxt } from "../lib/llms";
import { hasPublicBlog } from "../lib/posts";

/** Serves the short, generated `/llms.txt` summary and public guide index as plain UTF-8 text. */
export const GET: APIRoute = async () => {
  const [entries, hasBlog, benchmarkCount] = await Promise.all([
    loadPublicDocsEntries(),
    hasPublicBlog(),
    fetchBenchmarkCount(SITE_ORIGIN),
  ]);
  const body = renderLlmsTxt({
    siteName: SITE_NAME,
    siteOrigin: SITE_ORIGIN,
    appOrigin: APP_ORIGIN,
    entries,
    setupSlug: PUBLIC_SETUP_SLUG,
    hasBlog,
    benchmarkCount,
  });
  return new Response(body, {
    headers: { "Content-Type": "text/plain; charset=utf-8" },
  });
};

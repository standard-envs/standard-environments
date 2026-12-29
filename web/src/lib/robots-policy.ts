import { subscribe } from "node:diagnostics_channel";
import type { IncomingMessage, ServerResponse } from "node:http";

import { isValidPublicSlug, loadPublicDocsEntries } from "./public-docs";

const publicPaths = ["/docs", "/robots.txt", "/sitemap.xml", "/favicon.ico", "/icon", "/opengraph-image", "/_next/image"];

/** Match the raw path so redirects for noncanonical slashes keep their directive. */
function isPublicPath(path: string): boolean {
  if (publicPaths.includes(path)) return true;
  if (path.startsWith("/_next/static/")) return !path.endsWith("/") && !path.includes("//") && !path.includes("\\");
  if (!path.startsWith("/docs/")) return false;
  const slug = path.slice("/docs/".length);
  if (!isValidPublicSlug(slug)) return false;
  try {
    return loadPublicDocsEntries().some(/** Match an opted-in guide exactly. */ (entry) => entry.slug === slug);
  } catch {
    // Node reports subscriber exceptions as uncaught. Leave the route to report the manifest error.
    return false;
  }
}

/** Set only the indexing header on the Node response shared by both web builds. */
function applyRobotsPolicy(message: unknown) {
  const { request, response } = message as { request: IncomingMessage; response: ServerResponse };
  const path = request.url?.split("?", 1)[0] ?? "";
  if (!isPublicPath(path)) response.setHeader("X-Robots-Tag", "noindex, nofollow");
}

/** Attach the policy before any route can send headers. */
export function subscribeRobotsPolicy() {
  subscribe("http.server.request.start", applyRobotsPolicy);
}

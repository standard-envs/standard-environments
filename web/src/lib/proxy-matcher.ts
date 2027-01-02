/** Core path regex fragments excluded from `web/src/proxy.ts`, mirrored in its static literal matcher. */
export const CORE_PROXY_EXCLUSIONS = [
  "_next/static",
  "_next/image",
  "favicon.ico",
  "icon$",
  "opengraph-image$",
  "api/blog/",
  "api/slack/interactions$",
  "api/github/review-runners$",
  "api/github/repo-sources$",
  "api/internal/gateway/(?:saved-keys|record-switch)$",
  "api/internal/refinement/(?:jobs|notices|jobs/[0-9a-f-]{36}/(?:github-token|finish|notices|run|session|database|linear|mcp|eval-inputs|roles/[a-z0-9_-]+/(?:access|sign-in))|workflows/[0-9a-f-]{36}/(?:github-token|agent))$",
  "api/cli-proxy/[0-9a-f-]{36}/v1/[a-z_/]+$",
  "api/cli-proxy/[0-9a-f-]{36}/v1beta/models/[a-zA-Z0-9][a-zA-Z0-9._-]*:(?:generateContent|streamGenerateContent|countTokens)$",
  "api/ge/(?:harnesses/versions|mcp-catalog/servers|bundles|bundles/start-sheet|docs/images|docs/videos|skill-overlays|rounds/[^/]+/analyses|analyses|workflows/[^/]+/batches|refinement/eval-artifacts/(?:state-packs|state-items)/[^/]+/save|uploads/[^/]+/files/\\d+|sandbox-setups|sandbox-setups/[^/]+/revisions|sandboxes/[^/]+/carry-in)$",
] as const;

/** Build the Next.js negative-lookahead proxy matcher string from core and extra exclusions. */
export function buildProxyMatcher(extraExclusions: readonly string[] = []): string {
  const exclusions = [...CORE_PROXY_EXCLUSIONS, ...extraExclusions];
  return `/((?!${exclusions.join("|")}).*)`;
}

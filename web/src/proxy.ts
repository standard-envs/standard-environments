import { NextResponse } from "next/server";

import { SIGN_IN_UNAVAILABLE, workosEnabled } from "@/lib/auth-config";

/** Let the local development identity through; with OIDC configured, refuse, as this build signs nobody in. */
export function proxy() {
  if (!workosEnabled()) return NextResponse.next();
  // `/health` is refused too: a build that can serve nobody must not report healthy.
  // The production build has its own proxy, which lets the release's health probe through.
  return new NextResponse(SIGN_IN_UNAVAILABLE, {
    status: 503, headers: { "Cache-Control": "no-store", "Content-Type": "text/plain; charset=utf-8" },
  });
}

// Next buffers a proxied body and keeps only its first 10 MB, so the bridge's upload routes
// (`isUploadRoute`; a literal, as Next reads it at build time) skip the proxy and stream.
// The tab icon and link-preview card skip it (crawlers fetch them signed out), as does
// api/blog/, the public site's Worker, which presents its own token or none.
export const config = {
  // Slack and GitHub sign their deliveries; LiteLLM brings its own
  // token, and the refinement service and its jobs a Google identity.
  matcher: ["/((?!_next/static|_next/image|favicon.ico|icon$|opengraph-image$|api/blog/|api/slack/interactions$|api/github/review-runners$|api/github/repo-sources$|api/internal/gateway/(?:saved-keys|record-switch)$|api/internal/refinement/(?:jobs|notices|jobs/[0-9a-f-]{36}/(?:github-token|finish|notices|run|session|database|linear|mcp|eval-inputs|roles/[a-z0-9_-]+/(?:access|sign-in))|workflows/[0-9a-f-]{36}/(?:github-token|agent))$|api/cli-proxy/[0-9a-f-]{36}/v1/[a-z_/]+$|api/cli-proxy/[0-9a-f-]{36}/v1beta/models/[a-zA-Z0-9][a-zA-Z0-9._-]*:(?:generateContent|streamGenerateContent|countTokens)$|api/ge/(?:harnesses/versions|mcp-catalog/servers|bundles|bundles/start-sheet|docs/images|docs/videos|skill-overlays|rounds/[^/]+/analyses|analyses|workflows/[^/]+/batches|refinement/eval-artifacts/(?:state-packs|state-items)/[^/]+/save|uploads/[^/]+/files/\\d+|sandbox-setups|sandbox-setups/[^/]+/revisions|sandboxes/[^/]+/carry-in)$).*)"],
};

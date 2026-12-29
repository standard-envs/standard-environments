import type { NextConfig } from "next";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { zeroRuntimeAliases } from "./zero-runtime-aliases.mjs";

const webRoot = path.dirname(fileURLToPath(import.meta.url));
const apiProxy = process.env.GE_API_PROXY_URL?.replace(/\/$/, "");
const publicManifest = "../services/api/src/ge_api/docs_public.json";

const nextConfig: NextConfig = {
  env: { NEXT_PUBLIC_GE_AUTH_BACKEND: process.env.GE_IDENTITY__BACKEND ?? "dev_header" },
  // The hosted image runs `server.js` from a self-contained tree; local stays on `next start`.
  output: process.env.GE_WEB_STANDALONE === "1" ? "standalone" : undefined,
  // Public SSR docs read checked-in guide manifests and direct JSON files at request time.
  outputFileTracingIncludes: {
    "/sitemap.xml": [publicManifest],
    instrumentation: [publicManifest],
    "/docs": [
      "../services/api/src/ge_api/docs_seed.json",
      publicManifest,
      "../services/api/src/ge_api/docs_seed/*.json",
    ],
    "/docs/[slug]": [
      "../services/api/src/ge_api/docs_seed.json",
      publicManifest,
      "../services/api/src/ge_api/docs_seed/*.json",
    ],
  },
  outputFileTracingExcludes: {
    "/docs": ["../services/api/src/ge_api/docs_seed/media/**"],
    "/docs/[slug]": ["../services/api/src/ge_api/docs_seed/media/**"],
  },
  // Credential key policy is shared with ge-cli-core rather than duplicated in
  // the browser bundle. Make the monorepo the explicit Turbopack boundary so
  // that package-owned source remains resolvable in production builds.
  turbopack: {
    root: path.resolve(webRoot, ".."),
    resolveAlias: Object.fromEntries(Object.entries(zeroRuntimeAliases).map(([specifier, entry]) => [specifier, `./${path.relative(webRoot, entry)}`])),
  },
  /** Keep shared query builders on the same Zero runtime when webpack is selected. */
  webpack(config) {
    config.resolve.alias = { ...config.resolve.alias, ...Object.fromEntries(Object.entries(zeroRuntimeAliases).map(([specifier, entry]) => [`${specifier}$`, entry])) };
    return config;
  },
  // Isolated dev servers sit outside the API's narrow CORS allowlist.
  // This opt-in proxy keeps live reads same-origin.
  async rewrites() {
    return apiProxy
      ? [
          {
            source: "/__ge_api/:path*",
            destination: `${apiProxy}/:path*`,
          },
        ]
      : [];
  },
};

export default nextConfig;

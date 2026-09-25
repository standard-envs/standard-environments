import type { NextConfig } from "next";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = path.dirname(fileURLToPath(import.meta.url));
const apiProxy = process.env.GE_API_PROXY_URL?.replace(/\/$/, "");

const nextConfig: NextConfig = {
  env: { NEXT_PUBLIC_GE_AUTH_BACKEND: process.env.GE_IDENTITY__BACKEND ?? "dev_header" },
  // The hosted image runs `server.js` from a self-contained tree; local stays on `next start`.
  output: process.env.GE_WEB_STANDALONE === "1" ? "standalone" : undefined,
  // Credential key policy is shared with ge-core rather than duplicated in
  // the browser bundle. Make the monorepo the explicit Turbopack boundary so
  // that package-owned source remains resolvable in production builds.
  turbopack: {
    root: path.resolve(webRoot, ".."),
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

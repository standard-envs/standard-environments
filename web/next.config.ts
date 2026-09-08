import type { NextConfig } from "next";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = path.dirname(fileURLToPath(import.meta.url));
const apiProxy = process.env.GE_API_PROXY_URL?.replace(/\/$/, "");
const distDir = process.env.GE_P1_109_NEXT_DIST_DIR ?? ".next";
const tsconfigPath = process.env.GE_P1_109_NEXT_TSCONFIG;

const nextConfig: NextConfig = {
  env: { NEXT_PUBLIC_GE_AUTH_BACKEND: process.env.GE_IDENTITY__BACKEND ?? "dev_header" },
  distDir,
  typescript: tsconfigPath ? { tsconfigPath } : undefined,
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

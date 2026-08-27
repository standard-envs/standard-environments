import type { NextConfig } from "next";
import path from "node:path";
import { fileURLToPath } from "node:url";

const webRoot = path.dirname(fileURLToPath(import.meta.url));
const uiLabApiProxy = process.env.UI_LAB_API_PROXY_URL?.replace(/\/$/, "");

const nextConfig: NextConfig = {
  // Credential key policy is shared with ge-core rather than duplicated in
  // the browser bundle. Make the monorepo the explicit Turbopack boundary so
  // that package-owned source remains resolvable in production builds.
  turbopack: {
    root: path.resolve(webRoot, ".."),
  },
  // UI-lab previews run on ports outside the API's deliberately narrow CORS
  // allowlist. Opting into this at build time keeps the API private and lets
  // each isolated preview use the exact same live reads through its own origin.
  async rewrites() {
    return uiLabApiProxy
      ? [
          {
            source: "/__ui_lab_api/:path*",
            destination: `${uiLabApiProxy}/:path*`,
          },
        ]
      : [];
  },
};

export default nextConfig;

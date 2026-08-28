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
  // UI-lab previews sit outside the API's narrow CORS allowlist. This opt-in
  // keeps the API private while isolated previews use same-origin live reads.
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

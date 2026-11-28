import react from "@vitejs/plugin-react";
import { createRequire } from "node:module";
import { availableParallelism } from "node:os";
import { defineConfig } from "vitest/config";

import { zeroRuntimeAliases } from "./zero-runtime-aliases.mjs";

const authkitRequire = createRequire(import.meta.resolve("@workos-inc/authkit-nextjs"));
// 2026-11-28: 31 workers on a 32-thread box timed out 5 s tests in 4 of 4 full runs; 16 passed
// 4 of 4 and ran no slower. `vitest run` otherwise starts one worker under the thread count.
const MAX_WORKERS = 16;

// jsdom exercises component and data behavior without a browser server.
export default defineConfig({
  plugins: [react()],
  // Resolves the `@/*` alias from tsconfig.json, natively -- no plugin.
  resolve: {
    tsconfigPaths: true,
    alias: [
      ...Object.entries(zeroRuntimeAliases).map(([specifier, replacement]) => ({ find: new RegExp(`^${specifier}$`), replacement })),
      { find: "server-only", replacement: authkitRequire.resolve("server-only") },
    ],
  },
  test: {
    environment: "jsdom",
    server: { deps: { inline: ["@workos-inc/authkit-nextjs", "server-only"] } },
    setupFiles: ["./vitest.setup.ts"],
    include: ["src/**/*.test.ts", "src/**/*.test.tsx", "scripts/**/*.test.mjs"],
    exclude: ["node_modules/**", ".next/**"],
    restoreMocks: true,
    ...(process.env.VITEST_MAX_WORKERS
      ? { maxWorkers: Number(process.env.VITEST_MAX_WORKERS) }
      : availableParallelism() - 1 > MAX_WORKERS ? { maxWorkers: MAX_WORKERS } : {}),
  },
});

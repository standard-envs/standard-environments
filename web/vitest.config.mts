import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

/**
 * Unit and component tests only.
 *
 * `e2e/` is Playwright's and is excluded here, because both runners export a
 * global `test` and a suite picked up by the wrong one fails in a way that
 * reads like a broken import.
 *
 * jsdom rather than a real browser: everything under test is either pure
 * (`lib/`, `modules/layout.ts`, `data/client.ts`) or a component whose
 * behaviour is props-in / DOM-out. The things that genuinely need a browser --
 * routing, lazy chunks, layout -- are the e2e suite's job.
 *
 * `.mts` so the ESM in this file is loaded as ESM without making the whole
 * package `"type": "module"`, which Next's config files do not expect.
 */
export default defineConfig({
  plugins: [react()],
  // Resolves the `@/*` alias from tsconfig.json, natively -- no plugin.
  resolve: { tsconfigPaths: true },
  test: {
    environment: "jsdom",
    setupFiles: ["./vitest.setup.ts"],
    include: ["src/**/*.test.ts", "src/**/*.test.tsx", "scripts/**/*.test.mjs"],
    exclude: ["node_modules/**", ".next/**", "e2e/**"],
    restoreMocks: true,
  },
});

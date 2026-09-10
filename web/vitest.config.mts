import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// jsdom exercises component and data behavior without a browser server.
export default defineConfig({
  plugins: [react()],
  // Resolves the `@/*` alias from tsconfig.json, natively -- no plugin.
  resolve: { tsconfigPaths: true },
  test: {
    environment: "jsdom",
    setupFiles: ["./vitest.setup.ts"],
    include: ["src/**/*.test.ts", "src/**/*.test.tsx", "scripts/**/*.test.mjs"],
    exclude: ["node_modules/**", ".next/**"],
    restoreMocks: true,
  },
});

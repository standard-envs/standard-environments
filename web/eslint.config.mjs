import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,

  /**
   * Module boundary enforcement (SPEC §6.3.1).
   *
   * Modules are props-injected. They receive typed data and typed callbacks
   * from their host and have no other channel. The predecessor codebase gave
   * its 93 annotation views a shared context AND an importable API client;
   * 87 of them used the client and ignored the context, and the contract
   * stopped describing reality. A lint rule is the cheapest place to make
   * that impossible.
   *
   * Rationale in full: src/modules/README.md.
   */
  {
    files: ["src/modules/**/*.{ts,tsx}"],
    rules: {
      "no-restricted-imports": [
        "error",
        {
          patterns: [
            {
              group: ["@/data", "@/data/*", "**/data/client", "**/data/hooks"],
              message:
                "Modules must not reach the data layer. Declare the resource in ResourceMap and have the host inject it (src/modules/README.md).",
            },
            {
              group: ["@tanstack/react-query"],
              message:
                "Modules do not own queries or mutations. The host fetches; the module receives props.",
            },
            {
              group: ["next/navigation", "next/router", "next/link"],
              message:
                "Modules do not know what page they are on. Express navigation as a `ui.*` intent in ActionMap and let the host route it.",
            },
          ],
        },
      ],
    },
  },

  /**
   * Module tests are the host's harness, not modules.
   *
   * The boundary rule above exists so shipped module code cannot grow a
   * private data path. A test file ships nowhere: it needs the fixtures to
   * build the props a host would inject, and forbidding that would only mean
   * hand-copying `src/data/fixtures.ts` into `src/modules`, which is worse in
   * every way. Runtime imports in module source stay banned.
   */
  {
    files: ["src/modules/**/*.test.ts", "src/modules/**/*.test.tsx"],
    rules: { "no-restricted-imports": "off" },
  },

  globalIgnores([".next/**", "out/**", "build/**", "next-env.d.ts"]),
]);

export default eslintConfig;

import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

import tileCard from "./eslint-rules/tile-card.mjs";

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

  /**
   * No polling (CLAUDE.md Code rule 10): a page waits for the change it needs through
   * `useLiveSubjects` (src/lib/live-events.tsx), never a timer that re-reads the server.
   */
  {
    files: ["src/**/*.{ts,tsx}"],
    ignores: ["src/**/*.test.{ts,tsx}", "src/**/*.test-support.{ts,tsx}"],
    rules: {
      "no-restricted-syntax": [
        "error",
        {
          selector: "Property[key.name='refetchInterval']:not([value.value=false]):not([value.expression.value=false])",
          message: "No polling (CLAUDE.md Code rule 10): subscribe the query with useLiveSubjects instead of refetchInterval.",
        },
        {
          selector: "CallExpression:matches([callee.name='setInterval'], [callee.property.name='setInterval'])",
          message: "No polling (CLAUDE.md Code rule 10): a repeating timer re-reads state that has not changed; wait for its live event.",
        },
        {
          selector: ":matches(ForStatement, ForOfStatement, ForInStatement, WhileStatement, DoWhileStatement) NewExpression[callee.name='Promise'] CallExpression[callee.name='setTimeout']",
          message: "No polling (CLAUDE.md Code rule 10): a sleep inside a loop is a poll; wait with readUntil.",
        },
        {
          selector: ":matches(ForStatement, ForOfStatement, ForInStatement, WhileStatement, DoWhileStatement) CallExpression[callee.property.name=/^(refetch|refetchQueries)$/]",
          message: "No polling (CLAUDE.md Code rule 10): a re-read inside a loop is a poll; wait with readUntil.",
        },
      ],
    },
  },

  {
    files: ["src/**/*.tsx"],
    ignores: ["src/**/*.test.tsx", "src/**/*.test-support.tsx"],
    plugins: { tiles: { rules: { "tile-card": tileCard } } },
    rules: { "tiles/tile-card": "error" },
  },

  // Committed, generated declarations: Next.js writes next-env.d.ts, and credential-patterns-types.test.ts
  // writes credential-patterns.d.mts from tsc's output for the .mjs (`vitest -u`) and fails when they differ.
  globalIgnores([".next/**", "out/**", "build/**", "next-env.d.ts", "src/lib/credential-patterns.d.mts"]),
]);

export default eslintConfig;

// @vitest-environment node
import { Linter } from "eslint";
import { describe, expect, it } from "vitest";

import config from "../../eslint.config.mjs";

const linter = new Linter({ cwd: process.cwd() });

/** The no-polling messages ESLint reports for one source file under `src/`. */
function pollingFindings(code: string): string[] {
  return linter.verify(code, config, { filename: "src/lib/no-polling-probe.ts" })
    .filter((message) => message.ruleId === "no-restricted-syntax")
    .map((message) => message.message);
}

describe("the no-polling guard (CLAUDE.md Code rule 10)", () => {
  it.each([
    ["a refetchInterval", "export const query = { queryKey: ['x'], refetchInterval: 5_000 };"],
    ["a refetchInterval callback", "export const query = { queryKey: ['x'], refetchInterval: () => 1_000 };"],
    ["a setInterval", "export const timer = setInterval(() => undefined, 1_000);"],
    ["a window.setInterval", "export const timer = window.setInterval(() => undefined, 1_000);"],
    ["a sleep loop", "export async function wait() { while (true) { await new Promise((r) => setTimeout(r, 2_000)); } }"],
    ["a refetch loop", "export async function wait(q: { refetch(): Promise<void> }) { for (;;) { await q.refetch(); } }"],
  ])("refuses %s", (_name, code) => {
    const findings = pollingFindings(code);
    expect(findings).toHaveLength(1);
    expect(findings[0]).toMatch(/No polling/);
  });

  it("accepts a query that waits on live events and a one-shot deadline", () => {
    const code = [
      "export const query = { queryKey: ['x'], refetchInterval: false as const };",
      "export const deadline = setTimeout(() => undefined, 120_000);",
    ].join("\n");
    expect(pollingFindings(code)).toEqual([]);
  });
});

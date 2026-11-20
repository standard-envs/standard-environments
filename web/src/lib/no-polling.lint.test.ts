// @vitest-environment node
import { ESLint } from "eslint";
import { beforeAll, describe, expect, it } from "vitest";

const eslint = new ESLint({ cwd: process.cwd() });

/** The no-polling messages ESLint reports for one source file under `src/`. */
async function pollingFindings(code: string): Promise<string[]> {
  const [result] = await eslint.lintText(code, { filePath: "src/lib/no-polling-probe.ts" });
  return result.messages
    .filter((message) => message.ruleId === "no-restricted-syntax")
    .map((message) => message.message);
}

describe("the no-polling guard (CLAUDE.md Code rule 10)", () => {
  beforeAll(/** Load the shared ESLint configuration before timing individual cases. */ async () => {
    await pollingFindings("export const ready = true;");
  });
  it.each([
    ["a refetchInterval", "export const query = { queryKey: ['x'], refetchInterval: 5_000 };"],
    ["a refetchInterval callback", "export const query = { queryKey: ['x'], refetchInterval: () => 1_000 };"],
    ["a setInterval", "export const timer = setInterval(() => undefined, 1_000);"],
    ["a window.setInterval", "export const timer = window.setInterval(() => undefined, 1_000);"],
    ["a sleep loop", "export async function wait() { while (true) { await new Promise((r) => setTimeout(r, 2_000)); } }"],
    ["a refetch loop", "export async function wait(q: { refetch(): Promise<void> }) { for (;;) { await q.refetch(); } }"],
  ])("refuses %s", async (_name, code) => {
    const findings = await pollingFindings(code);
    expect(findings).toHaveLength(1);
    expect(findings[0]).toMatch(/No polling/);
  });

  it("accepts a query that waits on live events and a one-shot deadline", async () => {
    const code = [
      "export const query = { queryKey: ['x'], refetchInterval: false as const };",
      "export const deadline = setTimeout(() => undefined, 120_000);",
    ].join("\n");
    expect(await pollingFindings(code)).toEqual([]);
  });
});
